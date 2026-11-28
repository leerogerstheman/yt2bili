"""常驻守护进程：24 小时无人值守。

每轮做四件事：
  1. 体检（代理 / 登录 / 磁盘 / 模型），有问题先自愈
  2. 从所有源发现新内容（频道 / 关键词）
  3. 处理队列
  4. 写心跳

看门狗（Windows 计划任务）读心跳文件判断进程是否还活着。
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import sys
import threading
import time
from pathlib import Path

from . import cleanup, notify, pipeline, plan, ratelimit, sections, sources, upload
from .config import Config
from .filters import ContentFilter
from .log import get as get_logger
from .progress import HUB
from .state import STATUS_SKIPPED, StateStore

log = get_logger("daemon")


class Daemon:
    def __init__(self, cfg: Config, *, interval: int = 30, limit: int | None = None,
                 once: bool = False, min_free_gb: float = 5.0,
                 workers: int = 1, max_hours: float = 0.0):
        self.cfg = cfg
        self.interval = max(1, int(interval))
        self.limit = limit
        self.once = once
        self.min_free_gb = min_free_gb
        # 并发处理数：共享一份 Whisper 模型，转写那段串行，其余并行
        self.workers = max(1, int(workers))
        # 连续运行多少小时后就自己退出（0 = 不限）
        self.max_hours = float(max_hours or 0)
        # 自动额度投满后是否直接退出（默认 true，释放 GPU 显存给别的进程）
        self.quit_on_daily_full = bool(
            cfg.get("daemon.quit_on_daily_full", True))
        # ── 每日名单 ──────────────────────────────────────────────
        # 开启后：每天 04:00 把当天的 45 条一次性定下来，之后只投这份名单；
        # 名单里投不出去的直接作废，不结转到第二天。见 yt2bili/plan.py。
        self.plan_enabled = plan.enabled(cfg)
        self.plan_size = plan.size(cfg)
        self._plan: dict | None = plan.load(cfg) if self.plan_enabled else None
        self._plan_lock = threading.Lock()
        # 名单投完的标记：看门狗若把进程拉起来，别重复跑一遍「次日备货」。
        # 内容就是名单的日期（plan day），换天自动失效。
        self.plan_done_file = Path(cfg.logdir) / "plan.done"
        self.state = StateStore(cfg.db_path)
        self.heartbeat_path = Path(cfg.logdir) / "heartbeat.json"
        self.progress_path = Path(cfg.logdir) / "progress.json"
        self.stop_file = Path(cfg.logdir) / "daemon.stop"
        self.pause_file = Path(cfg.logdir) / "daemon.pause"
        self._filter = ContentFilter.from_config(cfg)
        self._stop = threading.Event()
        self._paused = threading.Event()
        self.cycles = 0
        self.errors = 0
        self.last_error = ""
        self._started = time.time()
        # 本次启动的基准时刻：停止标记要比它新才算数
        self._boot_at = self._started
        # 启动瞬间标记文件的样子。之后只认「被改写过」的标记。
        # 基线取自 __init__（比 run() 更早），避免把「启动瞬间刚写下的
        # 停止请求」误当成历史残留吞掉。
        self._known_marker_mtime = self._marker_mtime()
        self._stopped_by_marker = False
        self._last_cycle = 0.0
        self._hb_state = "idle"
        self._hb_detail = ""

    # ── 单实例锁 ──────────────────────────────────────────────────
    def _acquire_lock(self) -> bool:
        """保证同一时间只有一个守护进程。

        为什么需要：`Stop-ScheduledTask` 只会杀掉 exe 那一层，
        真正干活的 python 是它的孙子进程，会活下来。这时候再启动一份，
        就变成两个守护进程抢同一个队列 —— 轻则心跳互相覆盖，
        重则同一条视频被投两次。

        用操作系统文件锁：进程一死锁自动释放，不存在「上次崩溃留下
        一个死锁文件」的问题。
        """
        lock_path = Path(self.cfg.logdir) / "daemon.lock"
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(lock_path, "a+b")
        except Exception as e:  # noqa: BLE001
            log.warning("打不开锁文件 %s（%s），不启用单实例保护", lock_path, e)
            return True

        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:  # pragma: no cover - Windows 之外的兜底
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False

        self._lock_fh = fh   # 保住引用，别让它被垃圾回收把锁释放了
        return True

    def _release_lock(self) -> None:
        fh = getattr(self, "_lock_fh", None)
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except Exception:  # noqa: BLE001
            pass
        try:
            fh.close()
        except Exception:  # noqa: BLE001
            pass
        self._lock_fh = None

    # ── 生命周期 ────────────────────────────────────────────────
    def install_signals(self) -> None:
        def _handler(signum, frame):  # noqa: ANN001
            log.info("收到信号 %s，准备退出…", signum)
            self._stop.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handler)
            except Exception:  # noqa: BLE001
                pass

    def stop(self) -> None:
        self._stop.set()

    # ── 心跳 ────────────────────────────────────────────────────
    def write_heartbeat(self, state: str = "idle", detail: str = "") -> None:
        now = time.time()
        data = {
            "pid": os.getpid(),
            "state": state,
            "detail": detail,
            "cycles": self.cycles,
            "errors": self.errors,
            "last_error": self.last_error,
            "interval_sec": self.interval,
            "updated_at": now,
            "updated_at_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "started_at": self._started,
            "last_cycle_at": self._last_cycle,
        }
        try:
            self.heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.heartbeat_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.heartbeat_path)   # 原子替换，看门狗不会读到半个文件
        except Exception as e:  # noqa: BLE001
            log.debug("写心跳失败: %s", e)

    def write_progress(self) -> None:
        """把进度快照写到文件，让 Web 控制台能看到守护进程在忙什么。

        进度中枢在守护进程自己的内存里，Web 控制台是另一个进程，
        看不到；写一份到磁盘两边就都能读了。
        """
        try:
            items = HUB.snapshot()
            data = {
                "updated_at": time.time(),
                "items": items,
            }
            self.progress_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.progress_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.progress_path)
        except Exception as e:  # noqa: BLE001
            log.debug("写进度快照失败: %s", e)

    def _heartbeat_loop(self) -> None:
        """两轮之间也持续更新心跳。

        否则间隔 30 分钟时，看门狗会以为进程死了。
        同时在这里感知停止标记，让退出更及时。
        """
        while not self._stop.is_set():
            # 暂停状态由标记文件决定，这里顺手同步（最多 20 秒延迟）
            if self._sync_pause():
                self._hb_state = "paused"
                self._hb_detail = ("已暂停：等手上这条做完" if self._busy()
                                   else "已暂停：队列原地不动")
            elif self._hb_state == "paused":
                self._hb_state = "running"
                self._hb_detail = ("已恢复：等手上这条做完就继续" if self._busy()
                                   else "已恢复，继续处理队列")
            self.write_heartbeat(self._hb_state, self._hb_detail)
            self.write_progress()
            if self._stop_requested():
                self._stop.set()
                return
            self._stop.wait(20)

    # ── 体检与自愈 ──────────────────────────────────────────────
    def check_disk(self) -> bool:
        """检查磁盘剩余空间。

        工作目录可能还不存在（全新安装、或被人删了），这时 shutil.disk_usage
        会直接抛 FileNotFoundError 把整轮搞崩 —— 先把它建出来再建父目录，
        实在不行就退到最近一个存在的祖先目录去查。
        """
        try:
            target = Path(self.cfg.workdir)
        except Exception:  # noqa: BLE001
            return True

        path = target
        for _ in range(8):
            if path.exists():
                break
            parent = path.parent
            if parent == path:
                break
            path = parent

        try:
            target.mkdir(parents=True, exist_ok=True)
        except Exception:  # noqa: BLE001
            pass

        try:
            free = shutil.disk_usage(path).free / 1024 ** 3
        except Exception as e:  # noqa: BLE001
            log.warning("查磁盘剩余空间失败（%s），本轮不做空间检查", e)
            return True

        if free < self.min_free_gb:
            log.error("磁盘剩余 %.1f GB 低于阈值 %.1f GB，跳过本轮", free, self.min_free_gb)
            self._cleanup_stale_workdirs()
            return False
        return True

    def _cleanup_stale_workdirs(self) -> None:
        """清理 N 天没动过的工作目录，防止磁盘被吃光。"""
        days = int(self.cfg.get("daemon.stale_workdir_days", 3))
        root = Path(self.cfg.workdir)
        if not root.exists():
            return
        now = time.time()
        for d in root.iterdir():
            if not d.is_dir():
                continue
            try:
                age = (now - d.stat().st_mtime) / 86400
            except OSError:
                continue
            if age > days:
                shutil.rmtree(d, ignore_errors=True)
                log.info("清理过期工作目录: %s（%.1f 天没动）", d.name, age)

    def _cleanup_orphan_workdirs(self) -> int:
        """清理「早就投完了、但本地文件还留着」的工作目录。

        对账补记那条路以前不删文件（今天修了），但历史积累的还在 ——
        实测一天就漏了 5 个目录、8.5GB，全是视频文件占的。
        原来的 stale_workdir 清理只在磁盘低于阈值时才触发，是救火阀不是
        常规清理，所以这些垃圾会一直背着。

        这里只删大文件（视频/音频/封面/元数据），字幕文件留着 ——
        那些视频的字幕多半还没挂上，留着才能用「重做字幕」补传。
        空壳目录（小文件那些）等 stale_workdir_days 到期统一清掉。
        """
        root = Path(self.cfg.workdir)
        if not root.exists():
            return 0
        n = 0
        for d in sorted(root.iterdir()):
            if not d.is_dir():
                continue
            try:
                rec = self.state.get_video(d.name)
            except Exception:  # noqa: BLE001
                continue
            if rec is None or (rec.status or "") not in ("cleaned", "uploaded"):
                continue
            files = dict(rec.files or {})
            if not files:
                # 状态库里的文件已经清空了（正常投稿路径清完会把 files 置空），
                # 说明只剩个空壳目录，直接删
                shutil.rmtree(d, ignore_errors=True)
                n += 1
                log.info("清理已投稿视频的残留工作目录: %s", d.name)
                continue
            self._cleanup_reconciled(rec, rec.bvid or "")
            n += 1
        if n:
            log.info("清理了 %d 个已投稿视频的残留工作目录", n)
        return n

    def check_proxy(self) -> str | None:
        """代理不通就自愈：重启 mihomo → 换节点 → 重新生成配置。

        ⚠️ 光看端口通不通是不够的：节点入口 IP 过期时，端口一直开着，
        但一取数据就 SSL EOF（2026-10-24 整个流水线就是这么停摆的，
        而当时这里报的是「代理正常」）。所以必须真跑一次探针。
        """
        from .proxy import ProxyManager

        pm = ProxyManager(self.cfg)
        probe = self.cfg.get("proxy.probe_video")
        if not pm.port_open():
            log.warning("代理端口不通，尝试重启 mihomo…")
            try:
                pm.ensure_running()
            except Exception as e:  # noqa: BLE001
                log.error("重启 mihomo 失败: %s", e)
                return None
            if not pm.port_open():
                log.error("代理重启后仍不通")
                return None
            log.info("代理已恢复")

        # select_node 内部会：先试上次的节点 → 不行就全量扫描 →
        # 还不行就重新解析节点入口 IP 并热加载配置 → 再扫一次。
        try:
            node = pm.select_node([], probe)
        except Exception as e:  # noqa: BLE001
            log.error("代理探针全挂了（换节点 + 重新生成配置都试过）: %s", e)
            notify.notify(self.cfg, "proxy_fail",
                          error=f"代理不可用：{e}")
            return None
        return node

    def check_login(self) -> bool:
        cred = upload.load_credential(self.cfg.get("upload.credential_file"))
        if not cred:
            log.error("没有 B 站凭据，请先运行 yt2bili login")
            return False
        try:
            return upload.check_login(cred)
        except Exception:  # noqa: BLE001
            return False

    # ── 发现 ────────────────────────────────────────────────────
    def discover(self, proxy: str | None) -> list[str]:
        """从所有源发现新视频，返回新增的 video_id 列表。"""
        known = self.state.known_video_ids()
        added: list[str] = []

        for ch in self.cfg.channels:
            if self._stop.is_set():
                log.info("收到停止请求，不再继续找频道源")
                break
            if not ch.get("enabled", True):
                continue
            name = ch.get("name") or ch.get("id")
            try:
                cid, items = sources.discover(
                    ch, proxy, known, limit=int(ch.get("max_items", 3)),
                    filt=self._filter,
                )
            except Exception as e:  # noqa: BLE001
                log.error("频道源 %s 发现失败: %s", name, e)
                continue
            for it in items:
                # 来源标记：频道 RSS 条目在流水线里要做时长/直播门禁
                #（关键词源、栏目在发现阶段就带时长过滤，不用再探）。
                # 覆盖 meta 会抹掉别的来源写的字段，先合并再写回。
                probe_rec = self.state.get_video(it.video_id)
                merged = dict(probe_rec.meta or {}) if probe_rec else {}
                merged["discovered_by"] = "channel"
                self.state.upsert_video(
                    it.video_id, status="discovered",
                    channel_id=cid, channel_name=name,
                    title=it.title, url=it.url,
                    meta=merged,
                )
                added.append(it.video_id)
                known.add(it.video_id)
            if items:
                log.info("频道源 %s 发现 %d 条新视频", name, len(items))
                self.state.upsert_subscription(
                    cid, channel_name=name, last_video_id=items[0].video_id
                )

        # 栏目：配置了 sections 就以栏目为主（旧的关键词源让位给栏目，
        # 不然同一个视频会被两个来源各发现一次）。
        # ⚠️ 守护进程有自己的 discover()，不会走 pipeline.discover()，
        #    所以这里必须显式接上 —— 漏了这一步，栏目功能等于没生效。
        if sections.load_rules(self.cfg):
            from .pipeline import Pipeline

            pipe = Pipeline(self.cfg, self.state)
            for name, items in pipe.discover_sections(proxy, known):
                for it in items:
                    self.state.upsert_video(
                        it.video_id, status="discovered",
                        channel_id=it.channel_id or "",
                        channel_name=it.channel_name or "",
                        title=it.title, url=it.url,
                        meta={"discovered_by": it.source, "section": name,
                              "views": it.views},
                    )
                    added.append(it.video_id)
            if added:
                log.info("栏目发现共 %d 条新视频", len(added))
            return added

        kw_items = sources.discover_keyword_sources(
            self.cfg.get("sources.keywords", []) or [], proxy, known, filt=self._filter,
            should_stop=self._stop.is_set,
        )
        for it in kw_items:
            # 记真实创作者（规避规则要靠它判断），来源写在 meta 里
            self.state.upsert_video(
                it.video_id, status="discovered",
                channel_id=it.channel_id or "",
                channel_name=it.channel_name or it.source,
                title=it.title, url=it.url,
                meta={"discovered_by": it.source},
            )
            added.append(it.video_id)
            known.add(it.video_id)
        if kw_items:
            log.info("关键词源发现 %d 条新视频", len(kw_items))

        return added

    # ── 处理 ────────────────────────────────────────────────────
    def _daily_full(self) -> tuple[bool, str]:
        """今天自动额度是否已投满。

        只查 auto_daily_limit（自动投的），不管频控/时段。
        返回 (投满了没, 原因文字)。
        """
        try:
            auto_limit = int(self.cfg.get("upload.auto_daily_limit", 0) or 0)
            if not auto_limit or auto_limit <= 0:
                return False, ""
            manifest = self.cfg.get("cleanup.manifest")
            n = ratelimit.published_auto_today(manifest)
            if n >= auto_limit:
                return True, (f"今天自动已经投了 {n} 条，达到自动额度 {auto_limit}")
            return False, ""
        except Exception as e:  # noqa: BLE001
            log.warning("自动额度检查出错（当作未满）: %s", e)
            return False, ""

    def _rate_gate(self) -> tuple[bool, str]:
        """投稿限频 / 择时闸门。

        B 站对同一账号的投稿频率有隐性限制，连着猛投会被限流。
        这里判断「现在该不该投」，不该投就让队列原地等着，
        下一轮再试 —— 而不是硬投上去碰运气。
        """
        try:
            return ratelimit.check(
                self.cfg.get("cleanup.manifest"),
                daily_limit=int(self.cfg.get("upload.daily_limit", 0) or 0),
                rolling_24h_limit=int(self.cfg.get("upload.rolling_24h_limit", 0) or 0),
                min_interval_minutes=int(self.cfg.get("upload.min_interval_minutes", 0) or 0),
                publish_hours=str(self.cfg.get("upload.publish_hours", "") or ""),
                # 额度分账（2026-11-01）：pixiv 的稿子算它自己那一份
                exclude_prefix="pixiv-",
            )
        except Exception as e:  # noqa: BLE001
            log.warning("限频检查出错（当作不限）: %s", e)
            return True, "限频检查出错，按不限处理"

    def _wait_rate_window(self, max_wait: int = 900) -> str:
        """等限频窗口开了再继续。

        返回空串 = 可以继续了；返回文字 = 为什么停下来了（原因要分清，
        别把「等超时了」说成「收到停止请求」，看日志的人会白忙活）。
        """
        t0 = time.time()
        while time.time() - t0 < max_wait:
            if self._stop.is_set():
                return "收到停止请求"
            if self._sync_pause():
                return "已暂停"
            ok, _ = self._rate_gate()
            if ok:
                return ""
            self._stop.wait(15)
        return f"等了 {max_wait // 60} 分钟，限频窗口还没开"

    # ── 每日名单 ────────────────────────────────────────────────
    def _save_plan(self) -> None:
        if self._plan:
            plan.save(self.cfg, self._plan)

    def _close_plan(self, p: dict, reason: str) -> int:
        """旧名单作废：还没投的直接标 skipped，绝不结转到第二天。"""
        n = 0
        for it in plan.pending(p):
            vid = str(it.get("video_id") or "")
            rec = self.state.get_video(vid) if vid else None
            if rec is not None and not rec.bvid:
                self.state.upsert_video(vid, status=STATUS_SKIPPED, error=reason)
                n += 1
            plan.mark(p, vid, "dropped", note=reason)
        p["closed"] = True
        p["closed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        p["close_reason"] = reason
        self._plan = p
        self._save_plan()
        if n:
            log.info("旧名单作废 %d 条（%s）", n, reason)
        return n

    def _abandon_day_for_rate_limit(self) -> None:
        """连撞两次投稿频控 → 当天剩余名单全部作废，收工。

        2026-11-01 实锤：那天从 07:56 的 30 分钟一路滚到 16:12 的 8 小时，
        中间撞了 25 次，还把共用同一本账的 pixiv 一起拖死。
        撞第二次就说明账号已经在处罚区了，继续试只会加刑 ——
        当天收工、明天再来，是这个账号最省血的做法。
        """
        p = self._plan
        left = plan.pending(p) if p else []
        for it in left:
            vid = str(it.get("video_id") or "")
            rec = self.state.get_video(vid) if vid else None
            if rec is not None and not rec.bvid:
                self.state.upsert_video(vid, status=STATUS_SKIPPED,
                                        error="连撞投稿频控，当天收工")
            plan.mark(p, vid, "dropped",
                      note=f"连撞 {ratelimit.strikes_today()} 次投稿频控，当天收工")
        if p:
            p["closed"] = True
            p["closed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            p["close_reason"] = "投稿频控"
            self._save_plan()
        log.warning("连续第 %d 次撞投稿频控：今天剩余 %d 条作废，收工（明天再来）",
                    ratelimit.strikes_today(), len(left))
        # 落一条告警（也是 DSH 那边轮询 alerts.jsonl 的依据）
        notify.notify(self.cfg, "rate_limit_stop",
                      error=f"连续 {ratelimit.strikes_today()} 次 137022，"
                            f"今天剩余 {len(left)} 条作废")
        self._mark_plan_done()

    def _ensure_plan(self) -> bool:
        """确保「今天」有名单；没有就现在生成。返回名单是否可用。"""
        if not self.plan_enabled:
            return True
        day = plan.day_key(self.cfg)
        cur = self._plan or plan.load(self.cfg)
        if cur and cur.get("day") == day and cur.get("items"):
            # 今天已经有名单（含已关闭的）：不再重建
            self._plan = cur
            return True
        if cur and cur.get("day") != day:
            self._close_plan(cur, f"换日（{day}），未投完的名单作废，不结转")

        cands = self.state.list_videos(["discovered"])
        picked = plan.select_items(
            cands, sections.load_rules(self.cfg), self.plan_size,
            fill_gap=bool(self.cfg.get("sections.fill_gap", True)))
        if not picked:
            log.info("今日名单还建不起来：候选池空着，等下一轮补货")
            return False
        self._plan = plan.new_plan(self.cfg, day, picked, limit=self.plan_size)
        self._save_plan()
        # 新的一天从 0 开始数频控次数
        ratelimit.reset_strikes()
        log.info("今日名单已定（%s）：%s", day, plan.summary(self._plan))
        return True

    def _plan_pending(self) -> list:
        """名单里还没结论、且状态可以继续做的条目（保持名单顺序）。"""
        if not self._plan:
            return []
        out = []
        changed = False
        with self._plan_lock:
            for it in plan.pending(self._plan):
                vid = str(it.get("video_id") or "")
                rec = self.state.get_video(vid) if vid else None
                if rec is None:
                    plan.mark(self._plan, vid, "dropped", note="状态库里没有这条")
                    changed = True
                    continue
                verdict = plan.settle(self.cfg, self._plan, rec)
                if verdict in ("pending", "retry"):
                    out.append(rec)
                else:
                    changed = True
            if changed:
                self._save_plan()
        return out

    def _record_plan(self, video_id: str) -> None:
        """一条视频处理完：把结果写回名单。投不出去的直接作废。"""
        if not (self.plan_enabled and self._plan):
            return
        with self._plan_lock:
            it = plan.item_of(self._plan, video_id)
            if not it or it.get("outcome") != "pending":
                return
            rec = self.state.get_video(video_id)
            if rec is None:
                plan.mark(self._plan, video_id, "dropped", note="状态库里没有这条")
                self._save_plan()
                return
            verdict = plan.settle(self.cfg, self._plan, rec)
            if verdict == "retry":
                # 频控/时段不是这条视频的问题：放回候选状态，名单里继续等
                log.info("名单里 %s 这轮没投出去（频控/时段），留着下轮再试", video_id)
                self.state.upsert_video(video_id, status="discovered",
                                        error=rec.error)
            elif verdict == "dropped":
                log.warning("名单作废 %s（不结转次日）：%s",
                            video_id, (rec.error or "")[:100])
            elif verdict == "published":
                log.info("名单投出 %s（%s）", video_id, rec.bvid or "")
            self._save_plan()

    def _plan_finished(self) -> bool:
        if not (self.plan_enabled and self._plan):
            return False
        # 必须先确认「这份名单是今天的」。少了这一步，换日之后守护进程
        # 会把昨天已经投完的名单当成今天的，直接走 _prep_for_next_day()
        # 把 plan.done 写成今天的日期然后退出 —— 结果是当天一条都投不出去，
        # 而且之后每小时的重启都会看到「今天已经补过货了」继续空转。
        # 2026-10-31 实锤：今天 0 条投稿，plan.done=2026-10-31，名单还停在 10-30。
        if str(self._plan.get("day") or "") != plan.day_key(self.cfg):
            return False
        return plan.done(self._plan)

    def _plan_done_marked(self) -> bool:
        try:
            return self.plan_done_file.read_text(
                encoding="utf-8").strip() == plan.day_key(self.cfg)
        except Exception:  # noqa: BLE001
            return False

    def _mark_plan_done(self) -> None:
        try:
            self.plan_done_file.parent.mkdir(parents=True, exist_ok=True)
            self.plan_done_file.write_text(plan.day_key(self.cfg), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            log.warning("写「名单已投完」标记失败（不影响）: %s", e)

    def _prep_for_next_day(self) -> None:
        """名单投完后补一次发现，给第二天备货，然后退出释放显存。"""
        if self._plan_done_marked():
            log.info("今天已经补过货了（%s），不再重复发现", self.plan_done_file)
            return
        try:
            if not self.check_proxy():
                return
            if not self.check_login():
                return
            max_pending = int(self.cfg.get("daemon.max_pending", 0) or 0)
            if not max_pending:
                max_pending = max(4, self.workers * 4)
            queued = len(self.state.list_videos(["discovered"]))
            if queued >= max_pending:
                log.info("候选池已有 %d 条（上限 %d），不用再补", queued, max_pending)
                self._mark_plan_done()
                return
            added = self.discover(
                proxy=f"http://{self.cfg.get('proxy.host', '127.0.0.1')}:"
                      f"{self.cfg.get('proxy.port', 7890)}")
            log.info("为次日备货：新发现 %d 条，候选池共 %d 条",
                     len(added), len(self.state.list_videos(["discovered"])))
        except Exception as e:  # noqa: BLE001
            log.warning("次日备货失败（不影响退出）: %s", e)
        finally:
            # 不管成没成都要落标记：否则看门狗一拉起来就再跑一遍发现，
            # 5 分钟一次，等于拿 YouTube 搜索页当心跳用。
            self._mark_plan_done()

    def process_queue(self, proxy: str | None) -> tuple[int, int]:
        from .pipeline import Pipeline

        pipe = Pipeline(self.cfg, self.state)
        # 每日名单模式下：只投今天的名单，不重试名单外的失败视频。
        # （名单里的条目失败/被过滤 → 当场作废，不结转到第二天）
        ignore_quota = False
        on_done = None
        if self.plan_enabled:
            pending = self._plan_pending()
            if not pending:
                return 0, 0
            # 名单在生成时已经按栏目配额排过；运行时不再用「今日已投数」
            # 二次卡它，否则「缺额从别的栏目补」的那部分会被自己的配额挡住。
            ignore_quota = True
            on_done = self._record_plan
        else:
            max_attempts = int(self.cfg.get("retry.max_attempts", 3))
            failed_first: list = []
            if self.cfg.get("retry.retry_failed", True):
                for v in self.state.list_videos(["failed"]):
                    if (v.attempts or 0) < max_attempts:
                        failed_first.append(v)
                    else:
                        log.warning("放弃重试 %s（已失败 %d 次）: %s",
                                    v.video_id, v.attempts or 0, (v.error or "")[:80])
                if failed_first:
                    # 合成一行就行。以前每条失败视频都把旧错误原样重打一遍，
                    # 一天下来两千多行噪音，而且写着「重试失败的视频」其实
                    # 根本轮不到它们（可能被限频闸门挡住了）。
                    log.info("待重试 %d 条失败视频: %s",
                             len(failed_first),
                             "、".join(v.video_id for v in failed_first[:6])
                             + ("…" if len(failed_first) > 6 else ""))
            # 栏目轮转 + 栏目内按播放量降序：
            #   用户要的是「每个栏目取当日候选里热度最高的若干条」，
            #   所以同栏目里最热的先投，栏目之间轮流来 ——
            #   不然「热点」这种宽泛栏目会把别的栏目的名额吃光。
            rules = sections.load_rules(self.cfg)
            discovered = sections.rank_pending(
                self.state.list_videos(["discovered"]), rules)
            # 栏目配额已经投满的直接剔掉，别白占本轮名额
            # （视频留在队列里，明天配额重置了再投）
            discovered = [v for v in discovered if pipe.section_has_room(v)]

            # 失败的排最前面：它们数量少、又是最可能卡住或反复出错的，
            # 排在队列末尾的话，一轮下来几十条新视频都轮完了才轮到它。
            # 有每轮上限时只给它们留一小份名额 ——
            # 不然失败视频一多，栏目就一个都轮不到了。
            retry_budget = len(failed_first)
            if self.limit:
                retry_budget = max(1, self.limit // 4)
            pending = failed_first[:retry_budget] + discovered

        ok = bad = 0
        if not pending:
            return ok, bad

        # 2026-11-01 解耦：投稿时段没开时，**继续把稿件处理好**（下载/转码/转写/封面），
        # 只是不投 —— 上传那一步会被 _do_upload 的闸门挡下，文件保留，等窗口开了
        # 直接续投。这样凌晨的 GPU 时间能用在刀刃上，不用整轮傻等。
        # 已经处理完的条目跳过，免得每轮把 20 条重新走一遍。
        #
        # ⚠️ 2026-11-03 实锤：这段必须放在 `pending[:limit]` **之前**。
        #    原来先切 7 条再过滤，第二轮切到的还是那 7 条（都已处理完）→
        #    "7 条都已处理完" 一直循环，后面 13 条永远轮不到，一整天卡在 7/20。
        if not self._publish_window_open():
            todo = [v for v in pending if not self._is_processed(v)]
            ready = len(pending) - len(todo)
            if not todo:
                # 都处理完了：不在这儿干等，交给主循环的间隔控制节奏。
                log.info("投稿时段还没开，%d 条稿件都已处理完，等窗口开了再投", ready)
                return ok, bad
            log.info("投稿时段还没开：本轮先处理 %d 条（%d 条已就绪，等窗口开）",
                     len(todo), ready)
            pending = todo

        if self.limit:
            pending = pending[: self.limit]
        if not pending:
            return ok, bad

        if self.workers <= 1 or len(pending) == 1:
            for v in pending:
                if self._stop.is_set():
                    log.info("收到停止请求，不再处理剩下的 %d 条", len(pending))
                    break
                # 直接读标记文件，不等心跳线程同步 —— 暂停要立刻生效，
                # 否则这 20 秒里还能滑进一批新活
                if self._sync_pause():
                    log.info("已暂停，剩下 %d 条先不处理", len(pending))
                    break
                if self.quit_on_daily_full:
                    full, why = self._daily_full()
                    if full:
                        log.info("%s，剩下 %d 条本轮不再处理", why, len(pending))
                        break
                ok_rate, why = self._rate_gate()
                if not ok_rate and self._publish_window_open():
                    # 窗口开着却过不去 = 被额度/惩罚/最小间隔挡的，老实等。
                    # 「还没到最小间隔」是正常节奏，不该发告警（每天 20 次会淹没真正的警报）。
                    log.info("限频：%s，等一会儿再继续", why)
                    if "不到间隔" not in why:
                        notify.notify(self.cfg, "rate_limit", error=why)
                    reason = self._wait_rate_window()
                    if reason:
                        log.info("限频等待结束（%s），这轮先到这", reason)
                        break
                HUB.update("run", "等待", title=v.title or v.video_id, video_id=v.video_id)
                good = pipe.process(v.video_id, proxy, job_key="run",
                                    ignore_quota=ignore_quota)
                if good:
                    ok += 1
                else:
                    bad += 1
                if on_done:
                    on_done(v.video_id)
            return ok, bad

        # 并行处理：共享同一份 Whisper 模型，转写那段在 pipeline 里加锁串行，
        # 下载/转码/翻译/上传这些网络密集的环节各跑各的。
        log.info("并行处理 %d 条视频（%d 个工作线程）", len(pending), self.workers)
        from concurrent.futures import ThreadPoolExecutor

        def _one(v) -> bool:
            HUB.update("run", "等待", title=v.title or v.video_id, video_id=v.video_id)
            try:
                return pipe.process(v.video_id, proxy, job_key="run",
                                    ignore_quota=ignore_quota)
            except Exception as e:  # noqa: BLE001
                log.exception("处理 %s 出错", v.video_id)
                self.errors += 1
                return False
            finally:
                # 名单结论要在异常/返回之后都落一次，别让这条一直挂在待投里
                if on_done:
                    on_done(v.video_id)

        with ThreadPoolExecutor(max_workers=self.workers,
                                thread_name_prefix="worker") as pool:
            # 一批一批地提交（每批 workers 条），
            # 这样「停止」请求最迟在一个批次之间就能生效，
            # 不会把整队都排进线程池
            for i in range(0, len(pending), self.workers):
                if self._stop.is_set():
                    log.info("收到停止请求，剩下 %d 条不处理了", len(pending) - i)
                    break
                if self._paused.is_set() or self._sync_pause():
                    log.info("已暂停，剩下 %d 条先不处理", len(pending) - i)
                    break
                # 批次之间检查自动额度：投满就不再往下转录（省 GPU）
                if self.quit_on_daily_full:
                    full, why = self._daily_full()
                    if full:
                        log.info("%s，剩下 %d 条本轮不再处理", why, len(pending) - i)
                        break
                ok_rate, why = self._rate_gate()
                if not ok_rate and self._publish_window_open():
                    # 窗口开着却过不去 = 被额度/惩罚/最小间隔挡的，老实等。
                    # 「还没到最小间隔」是正常节奏，不该发告警（每天 20 次会淹没真正的警报）。
                    log.info("限频：%s，等一会儿再继续", why)
                    if "不到间隔" not in why:
                        notify.notify(self.cfg, "rate_limit", error=why)
                    reason = self._wait_rate_window()
                    if reason:
                        log.info("限频等待结束（%s），这轮先到这", reason)
                        break
                chunk = pending[i:i + self.workers]
                for f in [pool.submit(_one, v) for v in chunk]:
                    if f.result():
                        ok += 1
                    else:
                        bad += 1
        return ok, bad

    # ── 残留进程清理 ──────────────────────────────────────────────
    def _kill_orphan_workers(self) -> int:
        """杀掉上次没收拾干净的 ffmpeg / yt-dlp 子进程。

        守护进程被强杀时，它拉起的 ffmpeg 不会跟着退（父进程没了它照跑），
        会继续往 work 目录里写 upload.mp4。新实例再转码一次，
        两个 ffmpeg 同时写一个文件 → 出来的 mp4 全是坏的：
        H.264 报「Invalid NAL unit size」，音频解码错误率 99%，
        表现出来像「抽音频失败：Sample rate index 不匹配」，
        根子却是文件被两个进程写坏了。

        启动时扫一遍：命令行里带本项目 work 目录的 ffmpeg / yt-dlp
        一定是上一轮残留的（此刻当前实例还没开始干活）。
        """
        killed = 0
        try:
            import psutil
        except Exception:  # noqa: BLE001
            return 0
        try:
            work = str(Path(self.cfg.workdir).resolve()).lower()
        except Exception:  # noqa: BLE001
            work = str(self.cfg.workdir).lower()
        me = os.getpid()
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                pid = p.info.get("pid")
                if not pid or pid == me:
                    continue
                name = (p.info.get("name") or "").lower()
                if not (name.startswith("ffmpeg") or "yt-dlp" in name):
                    continue
                cmd = " ".join(p.info.get("cmdline") or []).lower()
                if work and work not in cmd:
                    continue
                # 自己拉起的不动（理论上启动时还没有，保险起见）
                if any(par.pid == me for par in p.parents()):
                    continue
                p.kill()
                killed += 1
                log.info("清理残留 %s 进程 pid=%d", name, pid)
            except Exception:  # noqa: BLE001
                continue
        if killed:
            log.warning("清理了 %d 个残留的 ffmpeg / yt-dlp 进程（上一轮没收拾干净）",
                        killed)
        return killed

    # ── 中断恢复 ──────────────────────────────────────────────────
    def recover_stale(self) -> int:
        """把上次中断留下的「处理中」视频放回队列。

        ⚠️ uploading 绝对不能重投 —— 这是重复投稿的头号根因。
        守护进程是在「把状态设成 uploading」和「把 bvid 记下来」之间
        被杀/被重启的，这个窗口里视频**极可能已经投出去了**。
        以前这里不管三七二十一都改回 discovered，新实例就会再投一遍。
        实测一天里投重了 4 条，每一条的前一秒都是一次守护进程重启，
        重启前的日志全是「恢复中断的视频 xxx（uploading -> discovered）」。

        宁可漏投（人手动重投）也不能重投：B站的删稿接口全是 404，
        重投出来的重复稿只能人去创作中心手动删。

        所以 uploading 只有一条路：对账。
          · B站查得到同源稿件 → 补记 bvid、标记 cleaned，不重投
          · 查不到              → 状态原样留着，绝不重投，告警等人确认
        """
        # 这些状态都还没走到投稿那一步，重做最多浪费一次下载，安全
        retryable = ["downloading", "downloaded", "localizing", "localized"]
        n = 0
        # ⚠️ 两段要各自 try：以前合成一个 try，uploading 段一抛异常，
        #    后面「还没投稿的放回队列」整段就不执行了 —— 卡住的视频永远出不来。
        #    （2026-10-25 实测踩过：一个 NameError 让整段恢复逻辑静默失效。）
        try:
            # 1) uploading：只对账，绝不重投
            for v in self.state.list_videos(["uploading"]):
                bvid = self._reconcile_published(v)
                if bvid:
                    log.info("中断的视频 %s 其实已经投稿了（%s），补记不重投",
                             v.video_id, bvid)
                    continue
                # 语言白名单：标题是中文/非英文日文的，本来就不该搬。
                # 直接标跳过 —— 不然它会永远卡在 uploading，每轮都告警一次。
                # ⚠️ 2026-11-03 的教训在恢复路径同样适用：v.title 在汉化后
                #    已经是中文标题，拿它判断会把日文/英文好稿误判成中文
                #    （2026-11-07 又踩了一次）。判断必须用原文标题。
                try:
                    meta_title = str((v.meta or {}).get("title") or "")
                except Exception:  # noqa: BLE001
                    meta_title = ""
                lang_reason = self._lang_reason(meta_title or v.title or "")
                if lang_reason:
                    self.state.upsert_video(
                        v.video_id, status=STATUS_SKIPPED, error=lang_reason)
                    # ⚠ 这一条以前只改状态、不清文件 —— 工作目录里的下载视频
                    #    就一直占着磁盘（实测一条 1.3GB，两条 2.7GB）。
                    #    它不会投了，直接把目录清掉。
                    cleanup.purge_workdir(Path(self.cfg.workdir) / v.video_id,
                                          self.cfg)
                    log.info("中断的视频 %s 命中语言白名单，直接跳过: %s",
                             v.video_id, lang_reason)
                    continue
                log.warning(
                    "上传状态待确认 %s：B站查不到同源稿件，保持 uploading 不重投"
                    "（确认没投出去后手动置为 discovered 可重跑）: %s",
                    v.video_id, (v.title or "")[:40])
        except Exception as e:  # noqa: BLE001
            log.warning("恢复 uploading 视频失败: %s", e)

        try:
            # 2) 还没投稿的：放回队列重做
            for v in self.state.list_videos(retryable):
                self.state.upsert_video(v.video_id, status="discovered")
                n += 1
                log.info("恢复中断的视频 %s（%s -> discovered）: %s",
                         v.video_id, v.status, (v.title or "")[:40])
        except Exception as e:  # noqa: BLE001
            log.warning("恢复中断视频失败: %s", e)
        return n

    def _lang_reason(self, title: str) -> str:
        """标题语言不在白名单里就返回原因（白名单为空 = 不限制）。"""
        try:
            from .filters import ContentFilter

            f = ContentFilter.from_config(self.cfg)
            if not f.languages:
                return ""
            return f.check_language(title) or ""
        except Exception:  # noqa: BLE001
            return ""

    def _reconcile_published(self, rec) -> str:
        """查 B 站看这条是不是已经投出去了，是就补记 bvid。"""
        try:
            from . import upload

            cred = upload.load_credential(self.cfg.get("upload.credential_file"))
            if not cred:
                return ""
            meta = rec.meta or {}
            source_url = meta.get("webpage_url") or meta.get("original_url") or ""
            title = str(meta.get("title_zh") or meta.get("title") or "")
            channel = str(meta.get("channel") or meta.get("uploader") or "")
            if not source_url and not title:
                return ""
            bvid = upload.find_existing_archive(source_url, cred, title=title,
                                                channel=channel)
            if not bvid:
                return ""
            self.state.upsert_video(rec.video_id, status="cleaned", bvid=bvid)
            log.info("补记投稿: %s -> %s", rec.video_id, bvid)
            self._cleanup_reconciled(rec, bvid)
            return bvid
        except Exception as e:  # noqa: BLE001
            log.debug("对账已投稿稿件失败（忽略）: %s", e)
            return ""

    def _cleanup_reconciled(self, rec, bvid: str) -> None:
        """对账补记之后收拾本地文件和投稿记录。

        ⚠️ 这段以前是漏的 —— 只改了状态库，文件一直留着。
        每有一条视频在「B 站已收稿、进程被杀」的窗口里中断，
        就会永久残留 1~4GB 的工作目录；published.jsonl 也少一条
        （限频的「今日已投几条」会少算）。实测一天就漏了 5 个目录、8.5GB。

        字幕文件要留着 —— 那条视频的字幕多半还没挂上，
        留着才能用「重做字幕」补传（workdir_keep 就是干这个的）。
        """
        try:
            wd = Path(self.cfg.workdir) / rec.video_id
            files = dict(rec.files or {})
            files["workdir_keep"] = "1"      # 保留字幕文件和工作目录
            meta = dict(rec.meta or {})
            manifest = self.cfg.get("cleanup.manifest")
            already = any(m.get("video_id") == rec.video_id
                           for m in ratelimit.read_manifest(manifest))
            record = {
                "video_id": rec.video_id,
                "title": meta.get("title_zh") or meta.get("title") or rec.title or "",
                "title_orig": meta.get("title") or "",
                "source_url": rec.url,
                "channel": rec.channel_name,
                "bvid": bvid,
                "aid": None,
                "url": f"https://www.bilibili.com/video/{bvid}",
                "subtitle_uploaded": False,
                "reconciled": True,       # 标记：这条是对账补记的
            }
            cleanup.cleanup_item(
                wd, files, self.cfg,
                manifest_path=manifest,
                record=None if already else record,
            )
            if not already:
                log.info("已补记投稿记录: %s -> %s", rec.video_id, bvid)
        except Exception as e:  # noqa: BLE001
            log.warning("对账补记后清理失败（不影响）: %s", e)

    # ── 运作时段 ──────────────────────────────────────────────────
    def _active_window(self) -> tuple[bool, str]:
        """现在在不在「运作时段」内。

        和 `upload.publish_hours` 的区别：
          · publish_hours = **投稿**时刻（只挡最后那一步）
          · active_hours  = **整个流水线**何时工作
            （不发现、不下载、不转码、不投稿，整轮直接跳过）

        格式一样："03:00-06:00"，多段用逗号隔，支持跨零点（23:00-02:00）。
        """
        spec = str(self.cfg.get("daemon.active_hours", "") or "")
        if not spec.strip():
            return True, ""
        windows = ratelimit.parse_windows(spec)
        now = time.localtime()
        now_hour = now.tm_hour + now.tm_min / 60.0
        if not ratelimit.in_windows(now_hour, windows):
            txt = ratelimit.window_text(windows)
            return False, f"不在运作时段（{txt}），待命中"
        return True, ""

    def _publish_window_open(self) -> bool:
        """现在在不在**投稿**时段（只看 upload.publish_hours，不看额度和惩罚）。"""
        spec = str(self.cfg.get("upload.publish_hours", "") or "")
        if not spec.strip():
            return True
        windows = ratelimit.parse_windows(spec)
        now = time.localtime()
        return ratelimit.in_windows(now.tm_hour + now.tm_min / 60.0, windows)

    def _release_vram_if_idle(self) -> bool:
        """当天的稿件都处理完了（只差投稿）就放掉 Whisper 的显存。

        新的日程是「凌晨处理、白天投稿」，中间有几小时空转；
        1.6GB 的模型一直占着，用户那边常驻的 Stable Diffusion 就没地方站。
        下次真要转写会重新加载（10~60 秒）。
        """
        try:
            from .pipeline import release_transcriber_vram

            if self.plan_enabled and self._plan:
                left = [v for v in self._plan_pending() if not self._is_processed(v)]
                if left:
                    return False
            return release_transcriber_vram()
        except Exception as e:  # noqa: BLE001
            log.warning("释放显存检查失败（忽略）: %s", e)
            return False

    def _is_processed(self, rec) -> bool:
        """这条视频的本地工序（下载/转码/转写/封面）是不是已经做完了。

        判据是「投稿用的成片还在磁盘上」—— 处理完但还没投出去的稿件会停在
        failed 状态、文件保留，下一轮不该重新下载转写一遍。
        """
        try:
            files = (rec.files or {}) if rec is not None else {}
            p = files.get("upload_video")
            return bool(p and Path(p).exists())
        except Exception:  # noqa: BLE001
            return False

    # ── 主循环 ──────────────────────────────────────────────────
    def run_once(self) -> dict:
        detail = ""
        self._hb_state = "running"
        self._hb_detail = "本轮处理中"
        try:
            if self._sync_pause():
                # 暂停：既不发现新内容，也不接新活，就在这儿等着
                # （这不算一轮，cycles 不加）
                self._hb_state = "paused"
                self._hb_detail = ("已暂停：等手上这条做完" if self._busy()
                                   else "已暂停：队列原地不动")
                self.write_heartbeat(self._hb_state, self._hb_detail)
                return {"ok": True, "reason": "已暂停"}
            # 运作时段：不在窗口内就整轮什么都不做
            # （这也不算一轮，cycles 不加）
            ok_hours, why_hours = self._active_window()
            if not ok_hours:
                self._hb_state = "idle"
                self._hb_detail = why_hours
                self.write_heartbeat(self._hb_state, self._hb_detail)
                return {"ok": True, "reason": why_hours}
            self.cycles += 1
            if not self.check_disk():
                self._hb_state, self._hb_detail = "degraded", "磁盘空间不足"
                self.write_heartbeat(self._hb_state, self._hb_detail)
                return {"ok": False, "reason": "磁盘空间不足"}

            node = self.check_proxy()
            if not node:
                self.errors += 1
                self.last_error = "代理不可用"
                self._hb_state, self._hb_detail = "degraded", "代理不可用"
                self.write_heartbeat(self._hb_state, self._hb_detail)
                return {"ok": False, "reason": "代理不可用"}

            if not self.check_login():
                self.errors += 1
                self.last_error = "B站未登录"
                self._hb_state, self._hb_detail = "degraded", "B站未登录"
                self.write_heartbeat(self._hb_state, self._hb_detail)
                # 通知：登录失效是必须马上知道的事（得人去扫码）
                notify.notify(self.cfg, "login_fail",
                              error="B站登录失效，需要重新扫码登录")
                return {"ok": False, "reason": "B站未登录"}

            # 队列已经有不少待处理的就先别再找了：
            # 每轮发现十几条、每轮只处理得掉两条，队列只会越堆越长，
            # 最后磁盘和工作目录都撑不住。
            max_pending = int(self.cfg.get("daemon.max_pending", 0) or 0)
            if not max_pending:
                max_pending = max(4, self.workers * 4)
            queued = len(self.state.list_videos(["discovered"]))
            added: list[str] = []

            # 每日名单模式下，今天的名单已经定下来、而且还没投完时，
            # 发现对今天没有任何帮助 —— 只会在每轮开头白等几十分钟。
            # （2026-10-28 实测：一次发现被卡死的 yt-dlp 探测拖了 2 小时，
            #   当天一条都投不出去。发现只该用于「生成名单」和「次日备货」。）
            skip_discovery = False
            if (self.plan_enabled and self._plan
                    and self._plan.get("day") == plan.day_key(self.cfg)
                    and plan.pending(self._plan)):
                skip_discovery = True
                log.info("今日名单还有 %d 条待投，这轮跳过发现"
                         "（发现只用于生成名单/次日备货）",
                         len(plan.pending(self._plan)))

            if skip_discovery:
                pass
            elif queued >= max_pending:
                log.info("队列里还有 %d 条（上限 %d），这轮先不找新的",
                         queued, max_pending)
            else:
                added = self.discover(
                    proxy=f"http://{self.cfg.get('proxy.host','127.0.0.1')}:"
                          f"{self.cfg.get('proxy.port',7890)}")

            if self._stop.is_set():
                # 发现阶段就收到停止请求：不再往下处理，
                # 否则这一轮要等视频全部做完才退，点「停止」像没反应
                log.info("收到停止请求，本轮不再处理视频")
                self._hb_state, self._hb_detail = "stopped", "收到停止请求"
                self.write_heartbeat(self._hb_state, self._hb_detail)
                return {"ok": True, "reason": "收到停止请求"}

            # 每日名单：先补货（上面的发现），再把今天的名单定下来。
            # 定下来之后，今天只投名单里的；名单外的候选留到明天重新排。
            if self.plan_enabled and not self._ensure_plan():
                self._hb_state = "idle"
                self._hb_detail = "今日名单待生成（候选池空着）"
                self.write_heartbeat(self._hb_state, self._hb_detail)
                return {"ok": True, "reason": "今日名单待生成"}

            ok, bad = self.process_queue(
                proxy=f"http://{self.cfg.get('proxy.host','127.0.0.1')}:{self.cfg.get('proxy.port',7890)}"
            )
            freed = self._release_vram_if_idle()
            detail = f"发现 {len(added)}，成功 {ok}，失败 {bad}"
            if freed:
                detail += "；已释放 Whisper 显存"
            if self.plan_enabled and self._plan:
                detail += f"；名单 {plan.summary(self._plan)}"
            if bad:
                self.errors += bad
            self._hb_state, self._hb_detail = "ok", detail
            self.write_heartbeat(self._hb_state, self._hb_detail)
            return {"ok": True, "discovered": len(added), "ok": ok, "bad": bad}
        except Exception as e:  # noqa: BLE001
            self.errors += 1
            self.last_error = str(e)[:300]
            log.exception("本轮运行异常")
            self._hb_state, self._hb_detail = "error", str(e)[:200]
            self.write_heartbeat(self._hb_state, self._hb_detail)
            return {"ok": False, "reason": str(e)[:200]}

    def _marker_mtime(self) -> float | None:
        """停止标记文件的修改时间；没有文件返回 None。"""
        try:
            if not self.stop_file.exists():
                return None
            return self.stop_file.stat().st_mtime
        except Exception:  # noqa: BLE001
            return None

    def _stop_requested(self) -> bool:
        """检查停止标记文件（Windows 上 SIGTERM 是硬杀，用文件做优雅退出）。

        ⚠️ 只认「本次启动之后」新写下的标记。
        上一次手动停止残留的 daemon.stop 会让新进程一启动就退出 ——
        而计划任务和看门狗拉起的正是这种情况，结果就是永远不干活、
        心跳一直是 stopped、看门狗反复重拉也拉不起来。

        判定看的是「标记文件有没有被改写」，而不是「比启动时刻新」：
        文件系统时间戳有十几毫秒的量化，跟 time.time() 直接比会漏判；
        而且「启动前就存在的标记」和「启动后写的标记」在时间比较下
        根本分不开（同一刻度内会误判）。
        """
        mtime = self._marker_mtime()
        if mtime is None:
            return False
        known = self._known_marker_mtime
        if known is None:
            # 启动时根本没有标记，现在有了 -> 一定是新的停止请求
            return True
        # 标记被重写过 -> 新的停止请求
        return mtime != known

    def _clear_stop_marker(self) -> None:
        """退出时清掉自己用掉的停止标记，别留给下一轮。"""
        try:
            if self.stop_file.exists():
                self.stop_file.unlink()
        except Exception:  # noqa: BLE001
            pass

    # ── 暂停 / 恢复 ──────────────────────────────────────────────
    def _pause_requested(self) -> bool:
        """有没有暂停请求。

        用标记文件跨进程通信：Web 控制台是另一个进程，发不了信号
        （Windows 上 os.kill 是硬杀），只能靠文件。

        语义是「文件在 = 暂停」，删掉 = 恢复。
        这里跟停止标记故意不一样：停止标记只认「本次启动之后」新写的，
        否则残留的 daemon.stop 会让新进程一启动就退出；
        而暂停是用户明确表达的意图，进程重启后继续保持暂停才对，
        恢复的时候把标记删掉就行。
        """
        try:
            return self.pause_file.exists()
        except Exception:  # noqa: BLE001
            return False

    def _sync_pause(self) -> bool:
        """同步暂停状态，返回现在是不是暂停着。"""
        want = self._pause_requested()
        if want and not self._paused.is_set():
            self._paused.set()
            log.info("收到暂停请求：不再接新活了（正在处理的那条会做完）")
        elif not want and self._paused.is_set():
            self._paused.clear()
            if self._busy():
                log.info("收到恢复请求：等手上这批做完就继续")
            else:
                log.info("收到恢复请求：继续处理队列")
        return self._paused.is_set()

    def is_paused(self) -> bool:
        """对外的暂停状态查询（Web 控制台用）。"""
        return self._paused.is_set() or self._pause_requested()

    def _busy(self) -> bool:
        """手上还有没有活在做。

        暂停/恢复是「批次边界」生效的：手上这一批做完，队列循环才会
        去看标记。所以「已恢复」和「真的开始干了」之间可能差好几分钟
        （一条 20 分钟的视频）。状态里得说清楚，不然用户以为按钮没生效。
        """
        try:
            for it in HUB.snapshot():
                if it.get("state") == "running":
                    return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def run(self) -> int:
        self.install_signals()
        # 单实例：已经有守护进程在跑就别再起一份
        if not self._acquire_lock():
            # 注意别写心跳 —— 正在跑的那个实例也在写，抢不到锁的这份
            # 一旦把心跳覆盖成「locked」，看门狗会误判成死了
            # 这是**正常情况**（计划任务又触发了一次，已有实例在跑），
            # 不是故障 —— 所以是 info 而不是 error，不然日志里每轮一条看着像坏了。
            log.info("已经有守护进程在跑，本次不再启动（锁文件 %s）",
                     Path(self.cfg.logdir) / "daemon.lock")
            return 2
        # 本次启动的基准时刻（停止标记判定用）
        self._boot_at = time.time()
        if self.stop_file.exists():
            log.info("发现历史停止标记（启动前就有，忽略）: %s", self.stop_file)
        log.info("守护进程启动：每 %d 分钟一轮，pid=%d", self.interval, os.getpid())
        if self.workers > 1:
            log.info("并行工作线程：%d", self.workers)
        if self.max_hours > 0:
            log.info("连续运行上限：%.1f 小时，到点自动退出", self.max_hours)
        log.info("心跳文件: %s", self.heartbeat_path)
        # 把「上次投稿时间」从账本读回来，重启后不会贴脸连投（137022）
        try:
            pipeline.seed_last_submit(self.cfg)
        except Exception as e:  # noqa: BLE001
            log.debug("补读上次投稿时间失败: %s", e)
        # 先收拾上一轮残留的 ffmpeg / yt-dlp，再做中断恢复 ——
        # 不然残留进程还在往 work 目录写文件，恢复出来的视频会被写坏
        self._kill_orphan_workers()
        # 上次中断留下的中间状态，放回队列
        recovered = self.recover_stale()
        if recovered:
            log.info("已恢复 %d 条中断的视频", recovered)
        # 已经投完但本地文件还留着的工作目录（对账补记漏清理留下的）
        self._cleanup_orphan_workdirs()
        self.write_heartbeat("starting", "启动中")

        hb = threading.Thread(target=self._heartbeat_loop, daemon=True, name="heartbeat")
        hb.start()

        deadline = (self._started + self.max_hours * 3600) if self.max_hours > 0 else 0
        while not self._stop.is_set():
            if deadline and time.time() >= deadline:
                log.info("已达运行上限（%.1f 小时），自动退出", self.max_hours)
                break
            if self._stop_requested():
                self._stopped_by_marker = True
                log.info("收到停止标记，退出")
                break
            # 每日名单投完 → 补一次发现给次日备货，然后退出释放显存。
            # （放在「自动额度投满」前面：名单可能因为失败/过滤而少于 45 条，
            #   但名单本身已经全部有结论了，没必要再空转等额度）
            if self._plan_finished():
                log.info("今日名单已全部处理完：%s", plan.summary(self._plan))
                self._prep_for_next_day()
                self._hb_state = "idle"
                self._hb_detail = "今日名单已投完，已退出"
                self.write_heartbeat(self._hb_state, self._hb_detail)
                break
            # 自动额度投满 → 直接退出，释放 GPU 显存给别的进程
            # （2026-10-27 加：投满后主进程只是不再投稿，但 CUDA 上下文
            #   还挂着 ~4GB；这台 3060 上还有 x2red 在等显存）
            if self.quit_on_daily_full:
                full, why = self._daily_full()
                if full:
                    log.info("自动额度已投满（%s），退出守护进程释放显存", why)
                    self._hb_state = "idle"
                    self._hb_detail = why + "，已退出"
                    self.write_heartbeat(self._hb_state, self._hb_detail)
                    break
            t0 = time.time()
            res = self.run_once()
            self._last_cycle = time.time()
            if self.once:
                break
            # 连撞两次投稿频控 → 当天收工（别把惩罚从 8 小时继续往上推）
            if self.plan_enabled and ratelimit.strikes_today() >= 2:
                self._abandon_day_for_rate_limit()
                self._hb_state = "idle"
                self._hb_detail = "投稿频控连续命中，当天收工"
                self.write_heartbeat(self._hb_state, self._hb_detail)
                break
            # 本轮刚好把名单最后几条做完：不用再等一个 interval 才退出
            if self._plan_finished():
                log.info("今日名单已全部处理完：%s", plan.summary(self._plan))
                self._prep_for_next_day()
                self._hb_state = "idle"
                self._hb_detail = "今日名单已投完，已退出"
                self.write_heartbeat(self._hb_state, self._hb_detail)
                break
            # 睡到下一轮；中途收到退出信号或停止标记就立刻醒
            waited = 0.0
            slept_paused = False
            while waited < self.interval * 60 and not self._stop.is_set():
                if self._stop_requested():
                    self._stopped_by_marker = True
                    break
                if self._sync_pause():
                    # 暂停中：每 2 秒看一眼标记，恢复了能立刻醒，
                    # 不用干等满一个 interval（默认 5 分钟）
                    slept_paused = True
                    self._stop.wait(2)
                    waited += 2
                    continue
                if slept_paused:
                    # 刚从暂停里出来：马上开下一轮
                    log.info("已恢复，立即开始下一轮")
                    break
                self._stop.wait(min(5, self.interval * 60 - waited))
                waited += 5
            if self._stopped_by_marker:
                log.info("收到停止标记，退出")
                break
            log.info("本轮用时 %.0f 秒：%s", time.time() - t0, res.get("reason") or "正常")

        if self._stopped_by_marker:
            # 用掉了就清掉，别把标记留给下一次启动
            self._clear_stop_marker()
        self._release_lock()
        self.write_heartbeat("stopped", "已退出")
        log.info("守护进程已停止")
        return 0

    def close(self) -> None:
        self._release_lock()
        try:
            self.state.close()
        except Exception:  # noqa: BLE001
            pass
