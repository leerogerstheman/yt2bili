"""总控流水线：发现 → 下载 → 转码 → 本地化 → 投稿 → 清理。"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from . import cleanup, collections, download, llm, localize, metainfo, notify, plan, progress, ratelimit, sections, sources, translator, upload
from .filters import ContentFilter
from .log import get
from .proxy import ProxyManager
from .state import (
    STATUS_CLEANED,
    STATUS_DISCOVERED,
    STATUS_DOWNLOADED,
    STATUS_DOWNLOADING,
    STATUS_FAILED,
    STATUS_LOCALIZED,
    STATUS_LOCALIZING,
    STATUS_SKIPPED,
    STATUS_UPLOADED,
    STATUS_UPLOADING,
    StateStore,
)

log = get()


# ── 懒加载 ────────────────────────────────────────────────────
# 进程内共享的转写器。
# 6GB 显存只装得下一份 Whisper（fp16 约 1.6GB 权重 + 推理激活）。
# 以前是每个 Pipeline 实例自己加载：守护进程每轮队列 new 一个 Pipeline，
# Web 控制台每跑一个任务也 new 一个 —— 等于每轮都把模型从磁盘读一遍，
# 显存占用还会随进程数叠加。改成进程内单例：一个进程只留一份模型。
_TRANSCRIBER: localize.Transcriber | None = None
_TRANSCRIBER_KEY: tuple = ()
_TRANSCRIBER_LOCK = threading.Lock()


def _shared_transcriber(cfg) -> localize.Transcriber:
    """进程内共享的转写器。

    6GB 显存只装得下一份 Whisper（fp16 约 1.6GB 权重 + 推理激活）。
    以前是每个 Pipeline 实例自己加载：守护进程每轮队列 new 一个 Pipeline，
    Web 控制台每跑一个任务也 new 一个 —— 等于每轮都把模型从磁盘读一遍，
    显存占用还会随进程数叠加。改成进程内单例：一个进程只留一份模型。

    配置里的模型/设备改了的话会重新加载（不然改了也不生效）。
    """
    global _TRANSCRIBER, _TRANSCRIBER_KEY
    key = (
        cfg.get("localize.engine", "transformers"),
        cfg.get("localize.model", "openai/whisper-large-v3-turbo"),
        cfg.get("localize.device", "cuda"),
        cfg.get("localize.compute_type", "float16"),
    )
    if _TRANSCRIBER is None or _TRANSCRIBER_KEY != key:
        with _TRANSCRIBER_LOCK:
            if _TRANSCRIBER is None or _TRANSCRIBER_KEY != key:
                _TRANSCRIBER = localize.Transcriber(
                    engine=key[0], model=key[1], device=key[2], compute_type=key[3],
                )
                _TRANSCRIBER_KEY = key
    return _TRANSCRIBER


def release_transcriber_vram() -> bool:
    """把进程内共享的 Whisper 模型放掉，给别的程序腾显存。

    守护进程把当天稿件都处理完之后调一次（2026-11-02 加）：
    新的日程是凌晨处理、中午才开始投稿，中间有几小时空转，
    1.6GB 模型不该一直占着 —— 用户那边常驻着 Stable Diffusion（约 3.4GB）。
    下次要用会重新加载（约 10~60 秒）。
    """
    t = _TRANSCRIBER
    if t is None:
        return False
    try:
        t.release_vram()
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("释放 Whisper 显存失败（忽略）: %s", e)
        return False


# ── 投稿节流 ────────────────────────────────────────────────────
# B 站的频控（137022「投稿过于频繁」）是按「短时间内的投稿数」算的。
# 两个工作线程并行处理时，两条视频经常在同一分钟里完成、连着投出去 ——
# 实测 2026-10-23 06:28 就因为这个连撞 28 次频控，36 分钟一条没投上。
#
# 所以「最小间隔」必须在真正投稿的那一刻生效，而且所有线程串行：
# 一条投完，下一条要等到间隔满足才允许投。
_SUBMIT_LOCK = threading.Lock()
_LAST_SUBMIT_TS = 0.0


def seed_last_submit(cfg) -> float:
    """启动时把「上次投稿时间」从账本读回来。

    2026-11-08 加：_LAST_SUBMIT_TS 是进程内全局，重启后归零 —— 于是重启
    后的第一条会「立刻」投出，和重启前的上一条只隔几分钟。实测过两次
    （11-06 14:26、11-07 05:14），B 站对这种连投很敏感（137022）。
    启动时从 published.jsonl 最近的记录里补回来，重启就不会贴脸连投。
    """
    global _LAST_SUBMIT_TS
    best = 0.0
    try:
        path = Path(cfg.get("upload.manifest") or "F:/yt2bili/published.jsonl")
        if path.exists():
            tail = path.read_text(encoding="utf-8").splitlines()[-40:]
            for line in tail:
                line = line.strip()
                if not line:
                    continue
                try:
                    ts = json.loads(line).get("published_at")
                    t = time.mktime(time.strptime(str(ts), "%Y-%m-%d %H:%M:%S"))
                except Exception:  # noqa: BLE001
                    continue
                best = max(best, t)
    except Exception as e:  # noqa: BLE001
        log.debug("读取上次投稿时间失败: %s", e)
    if best:
        _LAST_SUBMIT_TS = best
        log.info("上次投稿时间（从账本补回）: %s",
                 time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(best)))
    return _LAST_SUBMIT_TS


def next_publish_slot(cfg) -> int:
    """算这条稿件的**定时发布**时间戳；返回 0 表示不定时（审核过就发）。

    网格：每天 `upload.publish_start`（默认 07:30）起，每隔
    `upload.publish_gap_minutes`（默认 30 分钟）一个档位，依次分配。

    游标落盘 `logs/publish_slots.json`（{"day": "...", "slot": k}）：
    换天归零，守护进程重启后不会把同一条稿子排到同一个档位。

    还要满足 B 站对定时发布的最小提前量（`upload.publish_min_lead_minutes`，
    默认 120 分钟）：处理得慢的时候，档位会自动往后顺延，但**间隔不变**。
    """
    if not bool(cfg.get("upload.schedule_publish", False)):
        return 0
    start = str(cfg.get("upload.publish_start", "07:30") or "07:30")
    gap = int(cfg.get("upload.publish_gap_minutes", 30) or 30) * 60
    lead = int(cfg.get("upload.publish_min_lead_minutes", 120) or 120) * 60
    # 多留 3 分钟缓冲。B 站是按**它收到提交的那一刻**算「距发布时间 ≥2 小时」，
    # 而档位是提交前算好的、传完还要几十秒 —— 贴着 2 小时整会被拒：
    #   21173 发布时间离当前时间必须≥2小时且≤15天
    # 2026-11-03 实测踩到过一次（20:30 算出的档位 22:30，传完就变成差 2 小时 0 分）。
    lead += 180
    if gap <= 0:
        return 0
    try:
        hh, mm = (int(x) for x in start.split(":")[:2])
    except Exception:  # noqa: BLE001
        hh, mm = 7, 30

    now = time.time()
    day = time.strftime("%Y-%m-%d")
    base = time.mktime(time.strptime(f"{day} {hh:02d}:{mm:02d}:00", "%Y-%m-%d %H:%M:%S"))

    path = Path(cfg.logdir) / "publish_slots.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        state = {}
    last = int(state.get("slot", -1)) if state.get("day") == day else -1

    # 最早能用的档位：从「现在 + 提前量」向上取整到网格
    delta = now + lead - base
    k_min = 0 if delta <= 0 else int((delta + gap - 1) // gap)
    k = max(k_min, last + 1, 0)
    slot_ts = int(base + k * gap)

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"day": day, "slot": k}), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log.warning("写定时发布游标失败（不影响投稿）: %s", e)
    return slot_ts


class Pipeline:
    def __init__(self, cfg, state: StateStore, *, interactive: bool = False):
        self.cfg = cfg
        self.state = state
        # 交互式（人在终端前操作）vs 无人值守（守护进程）。
        # 交互式遇到登录失效会弹二维码让人扫；无人值守不能干等着 ——
        # 以前守护进程会阻塞 5 分钟等扫码，队列里每条视频都白等 5 分钟。
        self.interactive = interactive
        self.proxy = ProxyManager(cfg)
        # 合集创建的熔断状态落盘，守护进程重启后接着熔断
        # （不然每次重启都会白上传一次封面 —— max_hours 一到就重启）
        collections.set_block_file(Path(cfg.logdir) / "collection.block")
        # 频控惩罚也落盘：重启后不能忘了刚撞过频控
        ratelimit.set_penalty_file(Path(cfg.logdir) / "rate_limit.penalty")
        # 今天撞了几次 B 站投稿频控（只算真的 137022，不算本地闸门）。
        # daemon 用它决定「连撞两次就当天收工」（2026-11-01 加）。
        self.rate_limit_hits = 0
        self._progress = progress.HUB
        self._filter = ContentFilter.from_config(cfg)
        self._refiner: llm.LLMRefiner | None = None
        self._refiner_checked = False
        self._translator = None
        self._translator_chain = "local"
        self._metainfo = None
        self._router = None
        # GPU 锁：转写（Whisper）这段必须串行，显卡装不下多个模型实例
        self._gpu_lock = threading.Lock()

    # ── 代理 ──────────────────────────────────────────────────────
    def ensure_proxy(self) -> str:
        self.proxy.ensure_running()
        if self.proxy.mode == "managed":
            prefer = self.cfg.get("proxy.preferred_nodes") or []
            self.proxy.select_node(prefer, self.cfg.get("proxy.probe_video"))
        return self.proxy.proxy_url

    # ── 发现 ──────────────────────────────────────────────────────
    def discover_sections(self, proxy: str | None,
                          known: set[str]) -> list[tuple[str, list]]:
        """按栏目发现视频（公开入口，守护进程也走这个）。

        栏目发现要过两道闸：
          · 候选保质期（太老的作废）
          · 每个栏目的队列上限 + 每日配额
        """
        queued = self._expire_candidates(
            list(self.state.list_videos([STATUS_DISCOVERED])))
        return self._discover_sections(proxy, known, queued)

    def _skip_cleanup(self, wd, files: dict, rec) -> None:
        """跳过一条视频时收拾本地文件。

        ⚠ 坑（2026-10-25）：**已经投过的**视频目录不能删 ——
        那是留给「重做字幕」补传用的（实测字幕没挂上的会一直留着）。
        但**没投过**的跳过，工作目录里的下载文件就是白占磁盘，
        实测一条就 1.3GB。
        """
        files = dict(files)
        if rec is not None and rec.bvid:
            files["workdir_keep"] = "1"     # 已投过：留着字幕好补传
            cleanup.cleanup_item(wd, files, self.cfg)
            return
        cleanup.cleanup_item(wd, files, self.cfg)
        cleanup.purge_workdir(wd, self.cfg)

    def _expire_candidates(self, queued: list) -> list:
        """太老的候选直接作废，让这一轮重新去发现更新的、更热的。

        用户要的是「**当日**候选里热度最高的那些」，所以候选池要天天换：
        超过 candidate_max_age_days 还躺在队列里的，标记跳过（不算失败），
        不然早晚会投出一条三周前的老片。

        返回没被作废的那些。
        """
        days = int(self.cfg.get("sections.candidate_max_age_days", 0) or 0)
        if days <= 0:
            return list(queued or [])
        cutoff = time.time() - days * 86400
        alive: list = []
        for v in queued or []:
            created = str(v.created_at or "")
            ts = 0.0
            try:
                ts = datetime.fromisoformat(created).timestamp()
            except Exception:  # noqa: BLE001
                ts = 0.0
            if ts and ts >= cutoff:
                alive.append(v)
                continue
            self.state.upsert_video(
                v.video_id,
                status=STATUS_SKIPPED,
                error=f"候选过期（超过 {days} 天没轮上）",
            )
            # 作废了就不会再投，工作目录里的下载文件是白占磁盘的
            cleanup.purge_workdir(Path(self.cfg.workdir) / v.video_id, self.cfg)
            log.info("候选过期，丢弃 %s（%s，入队 %s）",
                     v.video_id, (v.title or "")[:40], created)
        return alive

    def section_has_room(self, rec) -> bool:
        """这个栏目今天还有名额吗（没栏目的不限）。"""
        sec = sections.section_of(rec)
        if not sec:
            return True
        rule = next((r for r in sections.load_rules(self.cfg)
                     if r["name"] == sec), None)
        if not rule or not rule["daily_limit"]:
            return True
        left = sections.remaining(
            self.cfg.get("cleanup.manifest"), sec, rule["daily_limit"])
        return left > 0

    def _discover_sections(self, proxy: str | None, known: set[str],
                           queued: list | None = None) -> list[tuple[str, list]]:
        """按栏目发现视频。

        每个栏目：
          · 有自己的查询词（油管搜索，不看个人浏览记录）
          · 按播放量排序取最热的（"热度最高"）
          · 排除该栏目的官方频道
          · 今天的配额满了就不再发现（留给明天）
          · 队列里已经堆够了就不再发现（不然队列越堆越长）
        """
        rules = sections.load_rules(self.cfg)
        if not rules:
            return []
        manifest = self.cfg.get("cleanup.manifest")
        per_round = max(1, int(self.cfg.get("sections.per_round", 3) or 3))
        backlog_cap = max(1, int(self.cfg.get("sections.backlog_per_section", 6) or 6))
        # 节流：每个栏目最短多久搜一次（同一轮里 28 个查询词全搜太猛，
        # 很容易被 YouTube 限流；历史实测一天几十次搜索是安全的）
        min_gap = max(0, int(self.cfg.get("sections.discovery_interval_minutes", 0) or 0))
        # 一轮查几个查询词（剩下的用游标轮着来）
        per_pass = max(1, int(self.cfg.get("sections.queries_per_pass", 2) or 2))
        state_path = Path(self.cfg.logdir) / "section_discovery.json"
        state = sections.load_discovery_state(state_path)
        now = time.time()
        queued = list(queued or [])
        out: list[tuple[str, list]] = []
        for rule in rules:
            name = rule["name"]
            left = sections.remaining(manifest, name, rule["daily_limit"])
            queued_n = sum(1 for v in queued if sections.section_of(v) == name)
            # 2026-11-08 修（池子饿死的根因）：
            # 原来「当天配额投满就 continue」——于是晚上备货时两个栏目都判成
            # 「已投满」，一条都不发现，池子在「投满即停发现」的循环里越用越少
            # （实测 11-08 晚池子只剩 5 条，而明天要排 10 条）。
            # 现在：配额投满后不再彻底停，而是把「队列目标」降到够明天一天用
            # （daily_limit），投满当天不影响给次日备货。
            backlog_target = backlog_cap if left > 0 else max(int(rule["daily_limit"] or 0), 1)
            if queued_n >= backlog_target:
                why = "今天已投满、次日已备够" if left <= 0 else f"上限 {backlog_target}"
                log.info("栏目「%s」队列里已有 %d 条（%s），这轮不再发现",
                         name, queued_n, why)
                continue
            st = state.get(name) or {}
            last = float(st.get("last") or 0)
            if min_gap and now - last < min_gap * 60:
                log.info("栏目「%s」%d 分钟内刚搜过，这轮跳过",
                         name, int((min_gap * 60 - (now - last)) / 60) + 1)
                continue
            # 栏目可以自己覆盖每轮入队条数（2026-10-30 加）：
            # 二次元游戏 10 条/天，但全局 per_round 是 5，一轮最多只留 5 条，
            # 实测一次能命中 16 条却丢掉 11 条。rule 里写 per_round 就按它来。
            cap = int(rule.get("per_round") or per_round)
            want = min(cap, backlog_target - queued_n)
            qs, cursor = sections.pick_queries(
                rule["queries"], int(st.get("cursor") or 0), per_pass)
            if not qs:
                continue
            picked: list = []
            for q in qs:
                kw = {
                    "query": q,
                    # 要 want*4 条再过滤：官方频道往往霸占播放量榜首，
                    # 只要 want 条的话，过滤完可能一条都不剩。
                    "limit": want * 4,
                    # 服务端按上传日期粗筛（window），客户端再按播放量排。
                    # ⚠️ 不能用 sort=views：YouTube 的 sp 里「日期过滤 + 按播放量排序」
                    #    会互相抵消，日期条件直接失效，混进几年前的老视频。
                    "sort": "date",
                    "window": rule["window"],
                    "candidate_pool": max(40, want * 8),
                    "min_views": rule["min_views"],
                    "max_age_days": rule["max_age_days"],
                    "recent_hours": rule.get("recent_hours", 0),
                    "min_duration": rule["min_duration"],
                    "max_duration": rule["max_duration"],
                    "skip_keywords": rule["skip_keywords"],
                }
                try:
                    items = sources.discover_keywords(
                        kw, proxy, known, filt=self._filter)
                except Exception as e:  # noqa: BLE001
                    log.error("栏目「%s」查询「%s」失败: %s", name, q, e)
                    continue
                for it in items:
                    if sections.is_official_channel(
                            it.channel_name, rule, it.channel_id):
                        log.info("栏目「%s」跳过官方频道: %s", name, it.channel_name)
                        continue
                    it.source = f"栏目:{name}"
                    picked.append(it)
            # 合并各查询词的结果，按播放量取前 N
            # 去重：同一条视频常被两个查询词同时命中（2026-10-30 实测
            # gunpla 与 ガンプラ、overwatch 与 overwatch 2 都会返回同一条），
            # 不去重的话一条视频会占掉两个候选名额，名单里还会出现重复项。
            uniq: dict[str, object] = {}
            for it in picked:
                uniq.setdefault(it.video_id, it)
            picked = list(uniq.values())
            picked.sort(key=lambda x: getattr(x, "views", 0) or 0, reverse=True)
            picked = picked[:want]
            for it in picked:
                known.add(it.video_id)
            state[name] = {"last": now, "cursor": cursor}
            if picked:
                log.info("栏目「%s」选中 %d 条（最热 %s 播放，查询词 %s）",
                         name, len(picked), picked[0].views, "、".join(qs))
            out.append((name, picked))
        sections.save_discovery_state(state_path, state)
        return out

    def discover(self, proxy: str | None) -> list[str]:
        """从订阅频道 + 关键词源拉取新视频，返回新增的 video_id 列表。"""
        known = self.state.known_video_ids()
        added: list[str] = []

        enabled = [c for c in self.cfg.channels if c.get("enabled", True)]
        if not enabled and not self.cfg.get("sources.keywords"):
            log.warning("=" * 60)
            log.warning("还没有启用任何订阅频道，暂无新视频可抓取。")
            log.warning("编辑 %s，在 channels 里填上频道 id 并把 enabled 改成 true：",
                        self.cfg.path)
            for c in self.cfg.channels:
                log.warning("    - %s  (id=%s, enabled=%s)",
                            c.get("name"), c.get("id"), c.get("enabled", True))
            log.warning("也可以直接处理单个链接：yt2bili process-url <youtube-url>")
            log.warning("=" * 60)
            return added

        for ch in enabled:
            name = ch.get("name") or ch.get("id")
            try:
                channel_id, items = sources.discover(
                    ch, proxy, known, limit=int(ch.get("max_items", 3)),
                    filt=self._filter,
                )
            except Exception as e:  # noqa: BLE001
                log.error("频道 %s 发现失败: %s", name, e)
                continue

            log.info("频道 %s (%s) 发现 %d 个新视频", name, channel_id, len(items))
            for item in items:
                self.state.upsert_video(
                    item.video_id,
                    status=STATUS_DISCOVERED,
                    channel_id=channel_id,
                    channel_name=name,
                    title=item.title,
                    url=item.url,
                )
                added.append(item.video_id)
                known.add(item.video_id)

            if items:
                self.state.upsert_subscription(
                    channel_id, channel_name=name, last_video_id=items[0].video_id
                )
            else:
                self.state.upsert_subscription(channel_id, channel_name=name)

        # 栏目发现：配置了 sections 就以它为主（旧的关键词源让位给栏目，
        # 不然同一个视频会被两个来源各发现一次）
        sec_rules = sections.load_rules(self.cfg)
        if sec_rules:
            for name, items in self.discover_sections(proxy, known):
                for item in items:
                    self.state.upsert_video(
                        item.video_id,
                        status=STATUS_DISCOVERED,
                        channel_id=item.channel_id or "",
                        channel_name=item.channel_name or "",
                        title=item.title,
                        url=item.url,
                        meta={"discovered_by": item.source, "section": name,
                              "views": item.views},
                    )
                    added.append(item.video_id)
            if added:
                log.info("栏目发现共 %d 条新视频", len(added))
            return added

        # 关键词源（热点）：记真实创作者，来源写在 meta 里
        kw_items = sources.discover_keyword_sources(
            self.cfg.get("sources.keywords", []) or [], proxy, known, filt=self._filter,
        )
        for item in kw_items:
            self.state.upsert_video(
                item.video_id,
                status=STATUS_DISCOVERED,
                channel_id=item.channel_id or "",
                channel_name=item.channel_name or item.source,
                title=item.title,
                url=item.url,
                meta={"discovered_by": item.source},
            )
            added.append(item.video_id)
            known.add(item.video_id)
        if kw_items:
            log.info("关键词源发现 %d 个新视频", len(kw_items))

        return added

    # ── 单条处理 ──────────────────────────────────────────────────
    def _blocked_reason(self, rec, meta: dict, proxy: str | None) -> str | None:
        """判断这条视频是否命中规避规则，命中返回原因。"""
        if not self._filter.active:
            return None

        need_creator = bool(
            self._filter.channel_ids or self._filter.channel_names or self._filter.creators
        )
        need_desc = bool(self._filter.descriptions or self._filter.patterns)

        channel_id = rec.channel_id or str(meta.get("channel_id") or "")
        channel_name = rec.channel_name or ""
        # 和语言白名单同理：优先用**原文标题**。rec.title 在汉化后会被写进中文标题，
        # 拿它去匹配黑名单/关键词会把"已翻译过的好稿子"误杀。
        title = str(meta.get("title") or rec.title or "")
        description = str(meta.get("description") or "")

        # 手动 process-url 的记录里没有真实创作者，先探一次元数据（只取信息不下载）
        if (not channel_id) and channel_name in ("", "手动") and rec.url:
            probe = download.probe_metadata(rec.url, proxy)
            if probe:
                meta["channel_id"] = probe.get("channel_id") or ""
                meta["channel"] = probe.get("channel") or probe.get("uploader") or ""
                meta["uploader"] = probe.get("uploader") or ""
                meta["uploader_id"] = probe.get("uploader_id") or ""
                if need_desc:
                    meta["description"] = str(probe.get("description") or "")[:4000]
                channel_id = str(meta.get("channel_id") or "")
                channel_name = str(meta.get("channel") or meta.get("uploader") or "")
                description = str(meta.get("description") or "")
                title = title or str(probe.get("title") or "")

        return self._filter.check(
            title=title,
            channel_id=channel_id,
            channel_name=channel_name,
            uploader_id=str(meta.get("uploader_id") or ""),
            description=description,
        )

    def _official_reason(self, rec, meta: dict, proxy: str | None) -> str | None:
        """官方频道 / 官方物料判定。

        **不受 force 影响** —— 跟语言白名单一个道理：
        官方内容被版权投诉 → 稿件被锁 → 账号受影响，
        这不该被「手动强过规避规则」覆盖
        （2026-10-25 用户反馈官方 Overwatch 内容被投诉锁定）。
        """
        if not self._filter.block_official:
            return None
        from . import official

        channel_id = rec.channel_id or str(meta.get("channel_id") or "")
        channel_name = rec.channel_name or str(
            meta.get("channel") or meta.get("uploader") or "")
        uploader_id = str(meta.get("uploader_id") or "")
        title = str(meta.get("title") or rec.title or "")

        # 手动贴的链接：记录里没有创作者，先探一次元信息
        if (not channel_id) and (not channel_name) and rec.url:
            probe = download.probe_metadata(rec.url, proxy)
            if probe:
                channel_id = str(probe.get("channel_id") or "")
                channel_name = str(probe.get("channel") or probe.get("uploader") or "")
                uploader_id = str(probe.get("uploader_id") or "")
                title = title or str(probe.get("title") or "")

        return official.is_official(
            channel_name=channel_name, channel_id=channel_id,
            uploader_id=uploader_id, title=title,
            extra=self._filter.official_extra,
        )

    def _rss_long_reason(self, rec, meta: dict, proxy: str | None) -> str | None:
        """频道 RSS 来源的视频：时长上限 / 直播跳过。

        只对打了 discovered_by=channel 标记的条目生效 —— 关键词源、
        栏目在发现阶段已经过时长过滤，人工贴的链接更是用户自己的选择，
        都不该在这里被拦。
        """
        discovered_by = str((rec.meta or {}).get("discovered_by")
                            if isinstance(rec.meta, dict) else "")
        if discovered_by != "channel":
            return None

        # 全局默认在 config: rss.max_duration_minutes / rss.min_duration_minutes；
        # 每个频道可用自己的 max_duration_minutes 覆盖（min 只有全局一档）
        default_min = int(self.cfg.get("rss.max_duration_minutes", 120) or 0)
        default_low = int(self.cfg.get("rss.min_duration_minutes", 1) or 0)
        per_min = default_min
        for ch in (self.cfg.channels or []):
            if str(ch.get("name") or "") == str(rec.channel_name or ""):
                per_min = int(ch.get("max_duration_minutes", default_min) or 0)
                break
        if per_min <= 0:
            return None

        # meta 里已经有探测结果（重试/断点续跑）就不重复探
        dur = float(meta.get("duration") or 0)
        live = bool(meta.get("is_live"))
        status = str(meta.get("live_status") or "")
        if not (dur or live or status):
            probe = download.probe_metadata(rec.url, proxy)
            if probe:
                dur = float(probe.get("duration") or 0)
                live = bool(probe.get("is_live"))
                status = str(probe.get("live_status") or "")
                for k in ("duration", "is_live", "live_status"):
                    if probe.get(k) is not None:
                        meta[k] = probe[k]
            else:
                # 探测失败（机器人验证 / 网络抖动）就放行：
                # 时长门禁宁可漏过一条，不能把整条队列卡死在探测上
                log.debug("频道条目 %s 元数据探测失败，放行", rec.video_id)
                return None

        if live or status in ("is_live", "is_upcoming"):
            return f"正在直播/未开播，跳过（{status or 'live'}）"
        if dur and default_low and dur < default_low * 60:
            return f"时长 {int(dur)} 秒，低于频道下限 {default_low} 分钟（Shorts）"
        if dur and dur > per_min * 60:
            return f"时长 {int(dur // 60)} 分钟，超过频道上限 {per_min} 分钟"
        return None

    def process(self, video_id: str, proxy: str | None, resub: bool = False,
                job_key: str | None = None, force: bool = False,
                ignore_quota: bool = False, manual: bool = False) -> bool:
        """manual=True 表示是**人工手动**触发的（贴链接 / 补档）。

        区别只在投稿额度上：人工不占「自动每日额度」，
        所以自动把 45 条投完后，人工还能用剩下的滚动窗口额度。
        """
        # 每日名单模式：自动投递只投当天名单里的；名单外的候选今天不碰
        # （它们留在候选池里，明天重新排）。人工/补档/重做字幕不受限制。
        if plan.enabled(self.cfg) and not manual and not resub and not force:
            p = plan.load(self.cfg)
            if (p and p.get("day") == plan.day_key(self.cfg)
                    and not p.get("closed") and not plan.has(p, video_id)):
                log.info("跳过 %s：不在今日名单里（当天不投，留到明天重排）",
                         video_id)
                return True

        rec = self.state.get_video(video_id)
        if rec is None:
            log.error("未知视频 %s", video_id)
            return False

        wd = cleanup.workdir_for(self.cfg.workdir, video_id)
        files: dict = dict(rec.files or {})
        meta: dict = dict(rec.meta or {})

        # 栏目配额：这个栏目今天投满了就**不碰这条**，它留在队列里明天再投。
        # （在 claim 之前查，状态不动，不会被当成失败）
        # ignore_quota=True 是「补档」用的：配额满了也要把漏的补上。
        # ⚠️ 只无视**栏目配额**，B 站的限频闸门照旧 —— 那个碰了会被拒。
        sec = str(meta.get("section") or "").strip()
        if sec and not resub and not ignore_quota:
            rule = next((r for r in sections.load_rules(self.cfg)
                         if r["name"] == sec), None)
            if rule and rule["daily_limit"]:
                left = sections.remaining(
                    self.cfg.get("cleanup.manifest"), sec, rule["daily_limit"])
                if left <= 0:
                    log.info("栏目「%s」今天已投满 %d 条，这条留着明天再投",
                             sec, rule["daily_limit"])
                    return True

        if resub:
            # 只重做字幕这一步，转写结果走缓存
            files.pop("subtitle_json", None)
            files.pop("srt", None)
            log.info("强制重做字幕（转写结果优先复用缓存）")

        pkey = job_key or f"video:{video_id}"
        vtitle = (rec.title or "").strip() or video_id

        # 抢占：守护进程和 Web 的「立即运行一轮」可能同时盯上同一条视频。
        # 用一条带条件的 UPDATE 原子抢占，抢不到就说明别人已经在处理。
        if (rec.status or "") in (STATUS_DISCOVERED, STATUS_FAILED):
            if not self.state.claim_video(video_id, [STATUS_DISCOVERED, STATUS_FAILED]):
                log.info("跳过 %s：已有进程在处理这条", video_id)
                self._progress.finish(pkey, "done", "已有进程在处理")
                return True

        if job_key:
            # 批量运行时用同一个进度条，标题跟着当前视频走
            self._progress.update(pkey, "等待", video_id=video_id,
                                  title=vtitle, detail=vtitle)
        else:
            self._progress.start(pkey, title=vtitle, total=1)
            self._progress.update(pkey, "等待", video_id=video_id,
                                  title=vtitle, detail=vtitle)

        try:
            # 0) 规避规则：放在下载之前 —— 白下 67MB 再扔掉太亏
            if self._filter.active and not force:
                reason = self._blocked_reason(rec, meta, proxy)
                if reason:
                    log.info("跳过 %s：%s", video_id, reason)
                    self._skip_cleanup(wd, files, rec)
                    self.state.upsert_video(
                        video_id, status=STATUS_SKIPPED, error=reason,
                        files={}, meta=meta,
                    )
                    self._progress.finish(pkey, "done", f"已跳过：{reason}")
                    notify.notify(self.cfg, "skip",
                                  title=str(meta.get("title") or rec.title or "")[:80],
                                  video_id=video_id, error=reason)
                    return True

            # 0.5) 语言白名单：只搬英文/日文之类。
            #      **不受 force 影响** —— force 的语义是「手动强过规避规则」，
            #      但用户设了「只搬英文日文」，手动贴个中文链接进来也不该搬。
            #
            # ⚠️ 2026-11-03 实锤：必须用**原文标题**（meta["title"]）判断，
            #    不能用 rec.title —— 那个字段在汉化之后会被写成中文标题，
            #    于是「处理完但还没投出去」的稿件在下一轮重试时被当成中文稿丢掉。
            #    那天 20 条里 18 条就是这么没的（18:00 前处理完，11:00 开投时全被筛掉）。
            if self._filter.languages:
                reason = self._filter.check_language(
                    str(meta.get("title") or rec.title or ""))
                if reason:
                    log.info("跳过 %s：%s", video_id, reason)
                    self._skip_cleanup(wd, files, rec)
                    self.state.upsert_video(
                        video_id, status=STATUS_SKIPPED, error=reason,
                        files={}, meta=meta,
                    )
                    self._progress.finish(pkey, "done", f"已跳过：{reason}")
                    notify.notify(self.cfg, "skip",
                                  title=str(meta.get("title") or rec.title or "")[:80],
                                  video_id=video_id, error=reason)
                    return True

            # 0.6) 官方频道 / 官方物料：同样**不受 force 影响**。
            #      版权投诉是账号级风险，不能被「手动强过规避规则」覆盖。
            reason = self._official_reason(rec, meta, proxy)
            if reason:
                log.info("跳过 %s：%s", video_id, reason)
                self._skip_cleanup(wd, files, rec)
                self.state.upsert_video(
                    video_id, status=STATUS_SKIPPED, error=reason,
                    files={}, meta=meta,
                )
                self._progress.finish(pkey, "done", f"已跳过：{reason}")
                notify.notify(self.cfg, "skip",
                              title=str(meta.get("title") or rec.title or "")[:80],
                              video_id=video_id, error=reason)
                return True

            # 0.7) 频道 RSS 长视频 / 直播门禁。
            #      关键词源、栏目在发现阶段就带时长过滤；频道 RSS 不带，
            #      主播几小时的直播回放会原样进队列 —— 下载 + 转码 +
            #      转写能把流水线卡死大半天，必须在下载前拦住。
            #      判据靠 0.3 秒学费的一次元数据探测（~3 秒/条），
            #      结果顺手记回 meta，后面阶段不用再探。
            #      ① 不受 force 影响：这是资源保护，不是规避规则；
            #      ② 探测失败就放行（宁可多搬，不能把队列卡死在探测上）。
            if not files.get("video"):
                reason = self._rss_long_reason(rec, meta, proxy)
                if reason:
                    log.info("跳过 %s：%s", video_id, reason)
                    self._skip_cleanup(wd, files, rec)
                    self.state.upsert_video(
                        video_id, status=STATUS_SKIPPED, error=reason,
                        files={}, meta=meta,
                    )
                    self._progress.finish(pkey, "done", f"已跳过：{reason}")
                    notify.notify(self.cfg, "skip",
                                  title=str(meta.get("title") or rec.title or "")[:80],
                                  video_id=video_id, error=reason)
                    return True

            # 1) 下载
            if files.get("video") and not Path(files["video"]).exists():
                # 状态库记着文件在，磁盘上却没了（被清过、被手删过、
                # 上次跑崩了留下半成品）。这时必须重新下载，
                # 不然后面每一步都会拿着一个不存在的路径去调 ffmpeg。
                log.warning("下载文件不在了，重新下载: %s", files.get("video"))
                files.pop("video", None)
            if not files.get("video"):
                self.state.upsert_video(video_id, status=STATUS_DOWNLOADING, files=files, meta=meta)
                self._progress.update(pkey, "下载", detail="正在下载视频…", video_id=video_id)
                files = self._do_download(rec, wd, proxy, files, meta)
                meta.update(files.pop("_meta", {}) or {})
                # 音轨语言是中文的不要搬（标题是英文、内容其实是中文的情况靠这条兜底）。
                # 放在转码之前：转码最贵，能省就省。
                if self._filter.languages:
                    reason = self._filter.check_language(
                        str(meta.get("title") or rec.title or ""),
                        str(meta.get("language") or ""))
                    if reason:
                        log.info("跳过 %s：%s", video_id, reason)
                        self._skip_cleanup(wd, files, rec)
                        self.state.upsert_video(
                            video_id, status=STATUS_SKIPPED, error=reason,
                            files={}, meta=meta,
                        )
                        self._progress.finish(pkey, "done", f"已跳过：{reason}")
                        notify.notify(self.cfg, "skip",
                                      title=str(meta.get("title") or "")[:80],
                                      video_id=video_id, error=reason)
                        return True
                self.state.upsert_video(
                    video_id, status=STATUS_DOWNLOADED, files=files, meta=meta,
                    title=meta.get("title") or rec.title,
                )
                log.info("下载完成: %s", files.get("video"))

            # 2) 转码（B站只收 H.264 + AAC）
            if files.get("upload_video") and not Path(files["upload_video"]).exists():
                log.warning("转码产物不在了，重新转码: %s", files.get("upload_video"))
                files.pop("upload_video", None)
            if not files.get("upload_video"):
                self._progress.update(pkey, "转码", detail="转码为 H.264 + AAC…", video_id=video_id)
                files = self._do_transcode(files, wd, meta)
                self.state.upsert_video(video_id, status=STATUS_DOWNLOADED, files=files, meta=meta)

            # 3) 本地化
            # 2026-11-07 用户决定：B 站有自己的 AI 字幕（含翻译），
            #   不再自产/翻译/上传字幕轨 —— 整条链路（Whisper → 翻译 → 上传）停掉，
            #   只保留标题汉化。想恢复把 localize.transcribe 改回 true 即可。
            if not bool(self.cfg.get("localize.transcribe", True)):
                log.info("字幕链路已关闭（localize.transcribe=false），跳过转写/翻译/挂字幕")
            elif not files.get("subtitle_json"):
                self.state.upsert_video(video_id, status=STATUS_LOCALIZING, files=files, meta=meta)
                self._progress.update(pkey, "转写", detail="Whisper 转写中…", video_id=video_id)
                files = self._do_localize(files, wd, meta, pkey=pkey)
                self.state.upsert_video(video_id, status=STATUS_LOCALIZED, files=files, meta=meta)

            # 4) 封面：优先用 YouTube 官方缩略图，抽帧只作兜底
            if not files.get("cover"):
                self._progress.update(pkey, "封面", detail="生成封面…", video_id=video_id)
                files = self._make_cover(files, wd)
                self.state.upsert_video(video_id, files=files)

            # 4.5) 标题汉化 + 智能简介（拿中文字幕当素材）
            self._progress.update(pkey, "标题简介", detail="汉化标题、生成简介…", video_id=video_id)
            self._do_metadata(files, meta, pkey=pkey, video_id=video_id)
            self.state.upsert_video(
                video_id, files=files, meta=meta,
                title=meta.get("title_zh") or meta.get("title") or rec.title,
            )

            # 5) 投稿
            if not self.cfg.get("upload.enabled", True):
                log.info("upload.enabled=false —— 停在投稿前，本地文件保留")
                self.state.upsert_video(
                    video_id, status=STATUS_LOCALIZED, files=files, meta=meta,
                    title=meta.get("title_zh") or meta.get("title") or rec.title,
                )
                self._progress.finish(pkey, "done", "已处理（未投稿）")
                return True

            self.state.upsert_video(video_id, status=STATUS_UPLOADING, files=files, meta=meta)
            self._progress.update(pkey, "投稿", detail="上传到 B站…", video_id=video_id)
            result = self._do_upload(video_id, files, meta, pkey=pkey, manual=manual)
            if not result:
                # _do_upload 失败时已经写好了状态、具体原因，也发过通知了。
                # 这里**不要**再抛异常 —— 抛出去会被下面的通用 except 覆盖成
                # 一句「投稿失败」，attempts 还会 +1。后果是 plan.settle 认不出
                # 「频控 / 不在投稿时段 / 额度」这类**可以重试**的原因，
                # 会把这条当成真失败直接作废（2026-11-01 解耦时发现的坑）。
                log.info("投稿这一步没成功（原因见上），这条留着下轮再试")
                return False

            # 6) 字幕轨
            self._progress.update(pkey, "字幕", detail="挂载字幕轨…", video_id=video_id)
            sub_ok, sub_rejected = self._do_subtitle(result.get("bvid"), files)

            # 7) 合集归档（按内容自动归类）
            self._progress.update(pkey, "合集", detail="归集合集…", video_id=video_id)
            collection = self._add_to_collection(result, meta, files)

            # 8) 清理
            self._progress.update(pkey, "清理", detail="删除本地文件…", video_id=video_id)
            self.state.upsert_video(
                video_id, status=STATUS_UPLOADED, bvid=result.get("bvid"), aid=result.get("aid"),
                files=files, meta=meta,
            )
            record = {
                "video_id": video_id,
                # 栏目（按主题分栏，各有配额）
                "section": str(meta.get("section") or ""),
                # 投递出去的标题（汉化后的）+ 原标题
                "title": meta.get("title_zh") or meta.get("title") or rec.title,
                "title_zh": meta.get("title_zh") or "",
                "title_orig": meta.get("title") or "",
                # 原视频：链接 + 频道 + 播放量
                "source_url": rec.url,
                "source_channel": rec.channel_name or "",
                "source_views": int(meta.get("views") or 0),
                "channel": rec.channel_name,
                "bvid": result.get("bvid"),
                "aid": result.get("aid"),
                # 自动还是人工（自动额度和人工额度分开算）
                "auto": not manual,
                # 投稿类型：1=自制 / 2=转载（2026-10-28 起默认转载，记进 manifest
                # 方便回头核对「这条到底按什么类型投的」）
                "copyright": int(self.cfg.get("upload.copyright", 2) or 2),
                "source": str(self.cfg.get("upload.source", "") or ""),
                "url": f"https://www.bilibili.com/video/{result.get('bvid')}",
                "subtitle_uploaded": sub_ok,
                "subtitle_engine": meta.get("subtitle_engine", ""),
                "subtitle_segments": int(meta.get("subtitle_count") or 0),
                "refined_by_llm": bool(meta.get("refined_by_llm")),
                "collection": collection,
                # 定时发布：真正上线的时间（空 = 审核过就发）
                "publish_at": result.get("publish_at") or "",
            }
            if (Path(self.cfg.workdir).parent / "subtitles" / f"{result.get('bvid')}.json").exists():
                # 字幕已经另存、等放出后再补 —— 工作目录不用留
                log.info("字幕待补（稿件还没放出），工作目录正常清理")
                cleanup_files = files
            elif not bool(self.cfg.get("localize.transcribe", True)):
                # 字幕整条链路已经停用，「没挂上字幕」是设计如此，不保留目录
                log.info("字幕链路已关闭，工作目录正常清理")
                cleanup_files = files
            elif not sub_ok and not sub_rejected:
                # 临时性失败（网络 / 稿件还没处理完）：留着工作目录方便之后重试，
                # 否则字幕文件会被 delete_workdir 一起删掉
                log.warning("字幕轨未上传成功，保留本地工作目录以便重试")
                cleanup_files = dict(files)
                cleanup_files["workdir_keep"] = "1"
            elif sub_rejected:
                # B 站明确拒收这份字幕 —— 留着目录只会每轮重试一次、永远失败
                log.warning("字幕被 B 站拒收，不再保留工作目录（直接清理）")
                cleanup_files = files
            else:
                cleanup_files = files

            cleanup.cleanup_item(
                wd, cleanup_files, self.cfg,
                manifest_path=self.cfg.get("cleanup.manifest"),
                record=record,
            )
            self.state.upsert_video(video_id, status=STATUS_CLEANED, files={}, meta=meta)
            log.info("✅ 完成：%s -> https://www.bilibili.com/video/%s", video_id, result.get("bvid"))
            # 通知：无人值守时这是唯一的结果出口
            ratelimit.relax()      # 投成功了，频控惩罚降一档
            if result.get("skipped"):
                notify.notify(self.cfg, "skip",
                              title=record["title"], bvid=result.get("bvid"),
                              video_id=video_id, error="之前已投过，没重复投")
            else:
                notify.notify(self.cfg, "publish_ok",
                              title=record["title"], bvid=result.get("bvid"),
                              video_id=video_id, channel=record.get("channel") or "",
                              url=record.get("url") or "",
                              subtitle=("已挂字幕" if sub_ok else "字幕没挂上"),
                              collection=collection or "")
            self._progress.finish(
                pkey, "done",
                f"完成 → {result.get('bvid')}" + ("" if sub_ok else "（字幕未挂上）"),
            )
            return True

        except upload.RateLimitError as e:
            # 撞到 B 站投稿频控（137022）。这不是这条视频有问题，
            # 是账号的投稿节奏太密 —— 硬撞只会连续失败，
            # 交给自适应限频：拉长间隔，越撞等越久。
            #
            # ⚠️ 2026-10-28 修：只有**真的**撞到 B 站（137022 / 406）才加档。
            # 如果是本地闸门（惩罚冷却还没结束、不在投稿时段、额度满了）
            # 抛上来的 RateLimitError，说明这次根本没发请求 ——
            # 再调 penalize() 等于自己给自己加刑：
            # 实测一天里被本地冷却从 5 级抬到 6 级（8 小时），越等越久。
            if upload.is_rate_limited(e):
                # 惩罚已经在 _do_upload 的锁内落过账了（见那里的注释），这里只补日志。
                log.warning("这条没投出去（B 站频控）：%s", e)
            else:
                log.info("本地闸门还没放开（%s），这条留着下轮再试", e)
            self.state.upsert_video(
                video_id, status=STATUS_FAILED, error=str(e)[:500],
                files=files, meta=meta,
                # 不加 attempts：频控不是这条视频的问题，
                # 不能因为账号节奏太密就把它的重试次数用光
                attempts=(rec.attempts or 0),
            )
            self._progress.finish(pkey, "failed", "撞到投稿频控，稍后重试")
            # 「不在投稿时段」是现在的**正常流程**（凌晨处理、中午才投），
            # 每条都会走到这里 —— 发告警只会在每天早上一口气刷 20 条假警报。
            if "不在投稿时段" not in str(e):
                notify.notify(self.cfg, "rate_limit",
                              title=str(meta.get("title_zh") or meta.get("title")
                                        or rec.title or "")[:80],
                              video_id=video_id, error=str(e)[:200])
            return False

        except Exception as e:  # noqa: BLE001
            log.exception("处理 %s 失败", video_id)
            self.state.upsert_video(
                video_id, status=STATUS_FAILED, error=str(e)[:500],
                files=files, meta=meta, attempts=(rec.attempts or 0) + 1,
            )
            self._progress.finish(pkey, "failed", str(e)[:200])
            notify.notify(self.cfg, "publish_fail",
                          title=str(meta.get("title_zh") or meta.get("title")
                                    or rec.title or "")[:80],
                          video_id=video_id, channel=rec.channel_name or "",
                          error=str(e)[:300])
            return False

    # ── 各步骤实现 ────────────────────────────────────────────────
    def _ffmpeg(self) -> Path:
        d = self.cfg.get("download.ffmpeg_dir", "D:\\ffmpeg\\bin")
        return Path(d) / "ffmpeg.exe"

    def _ffprobe(self) -> Path:
        d = self.cfg.get("download.ffmpeg_dir", "D:\\ffmpeg\\bin")
        return Path(d) / "ffprobe.exe"

    def _do_download(self, rec, wd, proxy, files, meta) -> dict:
        url = rec.url
        fmt = self.cfg.get("download.format")
        ffmpeg_dir = self.cfg.get("download.ffmpeg_dir")
        last_err = None
        for attempt in range(2):
            try:
                out = download.download(
                    url, wd,
                    ffmpeg_dir=ffmpeg_dir,
                    fmt=fmt,
                    proxy=proxy,
                    cookies_from_browser=self.cfg.get("download.cookies_from_browser"),
                    cookies_file=self.cfg.get("download.cookies_file"),
                    timeout=int(self.cfg.get("download.timeout_minutes", 30) or 30) * 60,
                )
            except Exception as e:  # noqa: BLE001
                last_err = e
                if "BOT-CHECK" in str(e) or "Sign in to confirm" in str(e):
                    log.warning("YouTube 机器人验证拦截，尝试换节点…")
                    found = self.proxy.reselect_if_broken(url)
                    if found:
                        continue
                break

            files["video"] = str(out["video"])
            files["thumb"] = str(out["thumb"]) if out.get("thumb") else None
            files["info_json"] = str(out["info_json"]) if out.get("info_json") else None
            files["_meta"] = out.get("meta") or {}
            m = out.get("meta") or {}
            files["title"] = m.get("title")
            files["duration"] = m.get("duration")
            return files

        raise last_err or RuntimeError("下载失败")

    def _do_transcode(self, files, wd, meta) -> dict:
        tc = self.cfg.get("download.transcode", {}) or {}
        if not tc.get("enabled", True):
            files["upload_video"] = files["video"]
            return files

        src = Path(files["video"])
        dst = wd / "upload.mp4"
        ffprobe = Path(self.cfg.get("download.ffmpeg_dir", "D:\\ffmpeg\\bin")) / "ffprobe.exe"
        max_h = int(self.cfg.get("download.max_height", 1080) or 0)

        need = download.probe_transcode_need(src, ffprobe=ffprobe, max_height=max_h)
        mode = need["mode"]
        if mode == "copy":
            log.info("免转码：源已是 %s/%s %sp，直接 remux",
                     need["video_codec"].upper(), need["audio_codec"].upper(), need["height"])
            download.remux(src, dst, ffmpeg=self._ffmpeg())
        elif mode == "audio_only":
            log.info("视频已是 H.264（%sp），只重编音频：%s",
                     need["height"], "；".join(need["reasons"]))
            download.transcode(
                src, dst,
                ffmpeg=self._ffmpeg(),
                encoder=tc.get("encoder", "h264_nvenc"),
                crf=int(tc.get("crf", 20)),
                preset=str(tc.get("preset", "p5")),
                audio_bitrate=str(tc.get("audio_bitrate", "192k")),
                max_height=max_h or None,
                copy_video=True,
            )
        else:
            log.info("需要整体转码：%s", "；".join(need["reasons"]))
            download.transcode(
                src, dst,
                ffmpeg=self._ffmpeg(),
                encoder=tc.get("encoder", "h264_nvenc"),
                crf=int(tc.get("crf", 20)),
                preset=str(tc.get("preset", "p5")),
                audio_bitrate=str(tc.get("audio_bitrate", "192k")),
                pix_fmt=str(tc.get("pix_fmt", "yuv420p")),
                max_height=max_h or None,
            )
        files["upload_video"] = str(dst)
        files["transcoded"] = mode != "copy"
        files["transcode_mode"] = mode
        return files

    def resub(self, video_id: str, proxy: str | None) -> bool:
        """只重做字幕并挂到已投稿的稿件上（不重传视频）。

        ⚠️ 字幕文件还在的话**不重新转写**。
        重做字幕的目的是「字幕没挂上」，不是「字幕内容不对」——
        重新转写一遍要重新下载、重新跑 Whisper、重新翻译，
        代价是几十分钟 GPU 加一堆流量，而真正要做的只是再调一次字幕接口。
        而且本地视频/音频可能已经被清理掉了，重转写根本跑不起来。
        """
        rec = self.state.get_video(video_id)
        if rec is None:
            log.error("未知视频 %s", video_id)
            return False
        if not rec.bvid:
            log.error("%s 还没投稿过，没有 bvid", video_id)
            return False

        wd = cleanup.workdir_for(self.cfg.workdir, video_id)
        files: dict = dict(rec.files or {})
        meta: dict = dict(rec.meta or {})

        # 1) 字幕文件还在？直接拿去补传，不重新转写
        sj = files.get("subtitle_json")
        if not (sj and Path(sj).exists()):
            sj = wd / "subtitle.json"
        if sj and Path(sj).exists():
            log.info("复用已有的字幕文件（不重新转写）: %s", sj)
            files["subtitle_json"] = str(sj)
            files.pop("srt", None)
        else:
            # 2) 没有字幕文件 —— 才需要重新下载 + 转写
            log.info("本地没有字幕文件，重新下载并转写")
            if not files.get("upload_video"):
                log.info("本地没有视频了，重新下载用于转写")
                out = download.download(
                    rec.url, wd,
                    ffmpeg_dir=self.cfg.get("download.ffmpeg_dir"),
                    fmt=self.cfg.get("download.format"),
                    proxy=proxy,
                )
                files["video"] = str(out["video"])
                files["thumb"] = str(out["thumb"]) if out.get("thumb") else None
                meta.update(out.get("meta") or {})
            files.pop("subtitle_json", None)
            files.pop("srt", None)
            files = self._do_localize(files, wd, meta)
        self.state.upsert_video(video_id, status=STATUS_LOCALIZED, files=files, meta=meta)

        ok, rejected = self._do_subtitle(rec.bvid, files)
        # 状态要写回「已投稿」。以前留着 localized，
        # 守护进程下次启动 recover_stale 看到 localized 就把它改回 discovered ——
        # 已经投过的视频又被塞回队列（好在投稿前有 bvid 护栏挡着，
        # 但白下载白转写一遍）。
        self.state.upsert_video(video_id, status=STATUS_CLEANED, files=files, meta=meta)
        if ok:
            log.info("✅ 字幕已补传到 %s", rec.bvid)
        elif rejected:
            # B 站明确拒收：留着目录只会下次再试再失败，直接清掉
            log.warning("字幕被 B 站拒收，清理本地工作目录（不再保留待重试）: %s", wd)
            cleanup.purge_workdir(wd, self.cfg)
        else:
            log.error("❌ 字幕补传失败")
        return ok

    def _make_cover(self, files: dict, wd) -> dict:
        """做封面。YouTube 官方缩略图质量远高于随机抽帧，优先用它。"""
        ratio = str(self.cfg.get("upload.cover_ratio", "16:10"))
        thumb = files.get("thumb")
        if thumb and Path(thumb).exists():
            try:
                files["cover"] = str(
                    download.cover_from_thumb(
                        thumb, wd / "cover.jpg",
                        ffmpeg=self._ffmpeg(), ratio=ratio,
                    )
                )
                log.info("封面使用 YouTube 官方缩略图")
                return files
            except Exception as e:  # noqa: BLE001
                log.warning("缩略图做封面失败，改用抽帧: %s", e)

        try:
            files["cover"] = str(
                download.grab_cover(
                    files["upload_video"], wd / "cover.jpg",
                    ffmpeg=self._ffmpeg(),
                    at_second=float(self.cfg.get("upload.cover_from_second", 3)),
                    ratio=ratio,
                )
            )
            log.info("封面使用第 %s 秒抽帧",
                     self.cfg.get("upload.cover_from_second", 3))
        except Exception as e:  # noqa: BLE001
            log.warning("封面生成失败（不影响投稿）: %s", e)
        return files

    def _do_localize(self, files, wd, meta, pkey: str | None = None) -> dict:
        audio = files.get("audio")
        if not audio:
            src = files.get("upload_video") or files.get("video")
            if not src:
                raise RuntimeError("没有可用于提取音频的视频文件")
            audio = str(download.extract_audio(
                src, wd / "audio.wav", ffmpeg=self._ffmpeg()
            ))
            files["audio"] = audio

        # 原始转写缓存：调译文/重切字幕时不用再跑一遍 Whisper
        tpath = wd / "transcript.json"
        engine = meta.get("subtitle_engine", "")
        lang = meta.get("subtitle_language", "")
        en_texts: list[str] = []
        en_times: list[tuple[float, float]] = []
        if tpath.exists():
            cached = json.loads(tpath.read_text(encoding="utf-8"))
            en_texts = [s["text"] for s in cached["segments"]]
            en_times = [(s["start"], s["end"]) for s in cached["segments"]]
            engine = cached.get("engine", engine)
            lang = cached.get("language", lang)
            log.info("复用缓存的转写结果（%d 段）", len(en_texts))
        else:
            # GPU 段串行：显卡只有 6GB，Whisper 大模型只装得下一份，
            # 多个线程共用同一个转写器，转写本身排队，其它环节照常并行。
            with self._gpu_lock:
                tr = self._get_transcriber()
                tscript = tr.transcribe(
                    audio,
                    language=self.cfg.get("localize.language"),
                )
            en_texts = [s.text for s in tscript.segments]
            en_times = [(s.start, s.end) for s in tscript.segments]
            engine = tscript.engine
            lang = tscript.language
            tpath.write_text(json.dumps({
                "engine": engine,
                "language": lang,
                "segments": [{"start": s, "end": e, "text": t}
                             for (s, e), t in zip(en_times, en_texts)],
            }, ensure_ascii=False, indent=1), encoding="utf-8")
            files["transcript"] = str(tpath)

        # 翻译：Whisper 只能译成英文，中文必须外挂翻译模型
        # 翻译前先把太短的片段合并成完整句子，LLM 译出来的断行才自然
        merge_segs = localize.merge_for_translation(
            [localize.Segment(start=s, end=e, text=t)
             for (s, e), t in zip(en_times, en_texts)],
            min_display=float(self.cfg.get("localize.subtitle_min_display", 2.5)),
            max_duration=float(self.cfg.get("localize.subtitle_max_duration", 8.0)),
        )
        if len(merge_segs) != len(en_texts):
            log.info("翻译前合并：%d 段 -> %d 段", len(en_texts), len(merge_segs))
        en_texts = [s.text for s in merge_segs]
        en_times = [(s.start, s.end) for s in merge_segs]

        # 译文缓存：调字幕切分规则时不用再调一次 API
        translator, chain = self._get_translator()
        tpath_zh = wd / "translated.json"
        cached = None
        if tpath_zh.exists():
            c = json.loads(tpath_zh.read_text(encoding="utf-8"))
            if len(c.get("segments") or []) == len(en_texts):
                zh_texts = [s["zh"] for s in c["segments"]]
                chain = c.get("chain", chain)
                cached = True
                log.info("复用缓存的译文（%d 条）", len(zh_texts))

        if not cached:
            zh_texts = translator.translate(
                en_texts,
                on_progress=(
                    lambda d, t: self._progress.update(
                        pkey, "翻译", done=d, total=t, detail=f"翻译 {d}/{t}")
                ) if pkey else None,
            )
            tpath_zh.write_text(json.dumps({
                "chain": chain,
                "segments": [{"start": s, "end": e, "en": en, "zh": zh}
                             for (s, e), en, zh in zip(en_times, en_texts, zh_texts)],
            }, ensure_ascii=False, indent=1), encoding="utf-8")
            files["translated"] = str(tpath_zh)

        llm = self._get_refiner()
        mode = str(self.cfg.get("localize.llm.mode", "translate"))
        if llm and chain == "local" and mode == "refine":
            log.info("本地翻译完成，交给 LLM 精修…")
            zh_texts = llm.polish(
                zh_texts,
                progress=lambda done, total: log.info("  精修 %d/%d", done, total),
            )
            chain = "local+llm"

        segs = [localize.Segment(start=s, end=e, text=t)
                for (s, e), t in zip(en_times, zh_texts)]
        for seg, en, zh in zip(segs, en_texts, zh_texts):
            seg.original = en
            seg.text = zh.strip() or en

        # 字幕不能超出视频长度：Whisper 时间戳会漂移，
        # 超了 B站会整条拒收（79014「字幕超过限制」）
        dur = self._media_duration(files)
        if dur:
            clipped = localize.clamp_segments(segs, dur)
            if clipped:
                log.warning("字幕超出视频时长（%.1f 秒），裁掉 %d 条", dur, clipped)

        # 清洗：去重复幻觉、切分过长句、合并碎片、约束时长
        raw_n = len(segs)
        segs = localize.clean_subtitles(
            segs,
            max_chars=int(self.cfg.get("localize.subtitle_max_chars", 30)),
            min_duration=float(self.cfg.get("localize.subtitle_min_duration", 0.8)),
            max_duration=float(self.cfg.get("localize.subtitle_max_duration", 8.0)),
            min_display=float(self.cfg.get("localize.subtitle_min_display", 2.5)),
        )
        if raw_n != len(segs):
            log.info("字幕清洗：%d 段 -> %d 段", raw_n, len(segs))

        srt_path = wd / "subtitle.srt"
        srt_path.write_text(localize.to_srt(segs), encoding="utf-8")
        json_path = wd / "subtitle.json"
        json_path.write_text(
            json.dumps(localize.to_bilibili_json(segs), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        files["srt"] = str(srt_path)
        files["subtitle_json"] = str(json_path)
        files["subtitle_segments"] = len(segs)
        meta["subtitle_engine"] = engine
        meta["subtitle_language"] = lang
        meta["subtitle_count"] = len(segs)
        meta["translation_chain"] = chain
        meta["refined_by_llm"] = chain in ("llm", "local+llm")
        log.info("字幕生成完成：%d 段（翻译链路 %s）", len(segs), chain)
        return files

    def _wait_submit_slot(self, manual: bool = False) -> None:
        """等一个「可以投稿」的时段。

        检查两件事：
          1. 限频 / 择时闸门（每日上限、投稿时段、频控惩罚）
          2. 距上次投稿的最小间隔

        不满足就抛 RateLimitError，让上层把这条视频留到下轮
        （而不是硬投上去撞墙）。
        """
        global _LAST_SUBMIT_TS
        min_min = float(self.cfg.get("upload.min_interval_minutes", 0) or 0)
        max_wait = float(self.cfg.get("upload.max_wait_minutes", 30) or 30) * 60
        deadline = time.time() + max_wait
        manifest = self.cfg.get("cleanup.manifest")
        while True:
            ok, why = ratelimit.check(
                manifest,
                daily_limit=int(self.cfg.get("upload.daily_limit", 0) or 0),
                rolling_24h_limit=int(self.cfg.get("upload.rolling_24h_limit", 0) or 0),
                # 人工手动不占自动额度（2026-10-26：自动每天 45 条，
                # 另外留一批给人工 —— 共用一把尺子的话自动会把额度吃光）
                auto_daily_limit=(0 if manual
                                  else int(self.cfg.get("upload.auto_daily_limit", 0) or 0)),
                min_interval_minutes=0,     # 间隔在这儿自己管
                publish_hours=str(self.cfg.get("upload.publish_hours", "") or ""),
                # 额度分账：pixiv 的稿子有它自己的日额度，不占这边的
                exclude_prefix="pixiv-",
            )
            if not ok:
                raise upload.RateLimitError(why)
            if min_min <= 0:
                return
            need = _LAST_SUBMIT_TS + min_min * 60 - time.time()
            if need <= 0:
                return
            if time.time() > deadline:
                raise upload.RateLimitError(
                    f"等了 {max_wait / 60:.0f} 分钟还没轮到投稿（间隔 {min_min} 分钟）")
            # 等间隔的时候日志里会安静 20 多分钟，巡检容易误以为卡死。
            # 先打一行说清楚在等什么（2026-11-03 加）。
            if not getattr(self, "_slot_wait_logged", False):
                nxt = time.strftime("%H:%M:%S", time.localtime(_LAST_SUBMIT_TS + min_min * 60))
                log.info("等最小间隔：%d 分钟后（%s）再投下一条", int(need // 60) + 1, nxt)
                self._slot_wait_logged = True
            time.sleep(min(need, 5))

    def _do_upload(self, video_id, files, meta, pkey: str | None = None,
                    manual: bool = False) -> dict | None:
        cred_path = self.cfg.get("upload.credential_file")
        cred = upload.load_credential(cred_path)
        if not cred or not upload.check_login(cred):
            allow_qr = self.interactive or bool(self.cfg.get("upload.auto_qr_login", False))
            if not allow_qr:
                # 无人值守：绝不能阻塞着等扫码。
                # 以前这里直接 qr_login()，会死等 5 分钟然后抛超时，
                # 队列里每条视频都白等 5 分钟。改成直接失败 + 通知。
                notify.notify(self.cfg, "login_fail", video_id=video_id,
                              error="B站登录失效，需要重新扫码登录")
                raise RuntimeError("B站登录失效（无人值守模式不等待扫码）")
            log.info("未登录或登录失效，开始扫码登录…")
            cred = upload.qr_login(cred_path)
            upload.check_login(cred)

        # 本地已经记过 bvid —— 之前投过了，绝不能再投一遍。
        # 这比查 B 站快也可靠（查 B 站可能限流、可能查不到）。
        rec = self.state.get_video(video_id)
        if rec is not None and rec.bvid:
            log.info("这条之前已投稿（%s），跳过重复投稿", rec.bvid)
            return {"bvid": rec.bvid, "aid": rec.aid, "skipped": True}

        source_url = meta.get("webpage_url") or meta.get("original_url") or ""
        title = self._render(self.cfg.get("upload.title_template", "{title}"), meta)
        desc = self._render(self.cfg.get("upload.desc_template", "{title}\n\n{url}"), meta)
        tags = self._collect_tags(meta)
        channel = str(meta.get("channel") or meta.get("uploader") or "")

        # 防重复投稿：服务端可能已经收到稿件但响应丢了（重试场景）
        # ⚠️ 要用**投稿后实际显示的标题**去比对：上传时标题会被
        #    sanitize_title 截断到 80 字，用未截断的比对不上。
        if source_url or title:
            existing = upload.find_existing_archive(
                source_url, cred,
                title=upload.sanitize_title(title, 80),
                channel=channel,
            )
            if existing:
                log.info("检测到同源稿件已存在，跳过重复投稿: %s", existing)
                return {"bvid": existing, "aid": None, "skipped": True}

        # 投稿节流：全局串行 + 强制最小间隔。
        # 不加这个锁，两个工作线程会在同一分钟里各投一条 —— B 站直接
        # 137022「投稿过于频繁」，今天已经因此连撞 28 次、36 分钟没投出去。
        global _LAST_SUBMIT_TS
        with _SUBMIT_LOCK:
            self._wait_submit_slot(manual=manual)
            # 定时发布：给它排一个档位（07:30 起每 30 分钟一条）。
            # ENV 里显式关掉时返回 0，退回「审核过就发」。
            slot = next_publish_slot(self.cfg)
            try:
                result = upload.upload_video(
                    files["upload_video"],
                    cred=cred,
                    title=title,
                    desc=desc,
                    tags=tags,
                    cfg=self.cfg,
                    cover_path=files.get("cover"),
                    retries=int(self.cfg.get("upload.upload_retries", 3)),
                    dtime=slot,
                    on_progress=(
                        lambda p: self._progress.update(
                            pkey, "投稿", done=p, total=100, detail=f"上传中 {p}%")
                    ) if pkey else None,
                )
            except upload.RateLimitError as e:
                # ⚠ 惩罚必须在**锁内**落账。
                # 放到锁外面（原来在 _do_upload 的 except 里）会有个几毫秒的空窗：
                # 锁已经释放、惩罚还没写，另一个工作线程正好在这时通过闸门、
                # 又撞一次 —— 惩罚直接跳两级。
                # 2026-11-02 05:09 实测：两条相隔 12 秒连撞，1 级直接变 2 级。
                if upload.is_rate_limited(e):
                    roll_cap = int(self.cfg.get("upload.rolling_24h_limit", 0) or 0)
                    safe_cap = max(0, roll_cap - 3) if roll_cap else 0
                    secs = ratelimit.penalize(
                        self.cfg.get("cleanup.manifest"), safe_cap=safe_cap)
                    self.rate_limit_hits += 1
                    log.warning("撞到 B 站投稿频控，%d 秒内不再投稿（今天第 %d 次）：%s",
                                secs, self.rate_limit_hits, e)
                raise
            if result is not None and slot:
                result["dtime"] = int(slot)
                result["publish_at"] = time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime(int(slot)))
            # 记下真正建稿的时刻 —— 下一条要等它之后 min_interval 分钟
            if result and not result.get("skipped"):
                _LAST_SUBMIT_TS = time.time()
            return result
    def _media_duration(self, files: dict) -> float:
        """要投稿的那个视频的真实时长（秒）。"""
        path = files.get("upload_video") or files.get("video")
        if not path or not Path(path).exists():
            return 0.0
        return download.probe_duration(path, ffprobe=self._ffprobe())

    def _stash_subtitle(self, bvid: str, data: dict) -> None:
        """把暂时挂不上的字幕另存到 work 同级目录，等稿件放出后再补。

        存的是已经裁好/截断过的最终数据，补的时候直接传，不用重新处理。
        """
        try:
            d = Path(self.cfg.workdir).parent / "subtitles"
            d.mkdir(parents=True, exist_ok=True)
            p = d / f"{bvid}.json"
            p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            log.info("字幕已另存: %s", p)
        except Exception as e:  # noqa: BLE001
            log.warning("另存字幕失败（不影响投稿）: %s", e)

    def _do_subtitle(self, bvid: str | None, files: dict) -> tuple[bool, bool]:
        """挂字幕轨。

        返回 `(是否成功, 是否被 B 站永久拒收)`。
        第二种情况（SubtitleRejected：79014 字幕超限 / 79011 语言码非法）重试
        没有意义，调用方应当直接放弃字幕并清理工作目录。
        """
        if not bool(self.cfg.get("localize.transcribe", True)):
            return False, False   # 字幕链路已关：不上挂字幕轨（B 站有自己的 AI 字幕）
        if not bvid or not files.get("subtitle_json"):
            return False, False
        cred = upload.load_credential(self.cfg.get("upload.credential_file"))
        if not cred:
            return False, False
        data = json.loads(Path(files["subtitle_json"]).read_text(encoding="utf-8"))
        # 兜底 1：超出视频长度的裁掉（Whisper 时间戳会漂移）
        dur = self._media_duration(files)
        if dur:
            data, dropped = localize.clamp_subtitles(data, dur)
            if dropped:
                log.warning("字幕超出视频时长（%.1f 秒），裁掉 %d 条", dur, dropped)
        # 兜底 2：单条过长的硬截断（B 站整条拒收，79014）
        data, long_n = localize.truncate_long_subtitles(data)
        if long_n:
            log.warning("有 %d 条单条字幕过长，已截断（B 站会整条拒收）", long_n)

        # 定时发布的稿件，在**放出之前**是查不到分P的：
        #   pagelist → 404「啥都木有」，view → 62003「等待发布中」
        # 而字幕接口要的是 cid（分P 的 id），拿不到就挂不上。
        # 所以先探一次（不等），拿不到就把字幕另存，等稿件放出后再补。
        # 2026-11-02 实测：加了 dtime 之后每条都会走到这条分支。
        try:
            upload.fetch_cid(bvid, wait_seconds=0)
        except Exception:  # noqa: BLE001
            log.info("稿件还没放出（定时发布），字幕先存着，等发布后再补: %s", bvid)
            self._stash_subtitle(bvid, data)
            return False, False

        try:
            ok = upload.upload_subtitle(
                bvid, data,
                cred=cred,
                lan=str(self.cfg.get("upload.subtitle_lan", "zh-Hans")),
                sign=bool(self.cfg.get("upload.subtitle_sign", False)),
                wait_seconds=60,
            )
            return ok, False
        except upload.SubtitleRejected as e:
            log.warning("字幕轨被 B 站拒收，直接放弃这条字幕（不重试、不留目录）: %s", e)
            return False, True

    # ── 合集归档 ──────────────────────────────────────────────────
    def _get_collection_router(self) -> collections.CollectionRouter:
        if self._router is None:
            self._router = collections.CollectionRouter(self.cfg)
        return self._router

    def _add_to_collection(self, result: dict, meta: dict, files: dict) -> str:
        """按内容把稿件归到对应合集，返回合集名（没归类返回空串）。

        失败绝不阻断投稿 —— 合集只是归档，稿件该发还是要发。
        """
        router = self._get_collection_router()
        if not router.active:
            return ""

        name = router.route(
            title=str(meta.get("title_zh") or meta.get("title") or ""),
            tags=list(meta.get("smart_tags") or []),
            desc=str(meta.get("description") or ""),
            source=str(meta.get("discovered_by") or ""),
            # 栏目名（战锤与微缩模型 / 二次元游戏 …）：合集规则的 sections 字段吃这个
            section=str(meta.get("section") or ""),
        )
        if not name:
            log.info("没命中合集规则，不归档")
            return ""

        aid = result.get("aid")
        bvid = result.get("bvid")
        if not aid:
            log.info("没有 aid，跳过合集归档")
            return ""

        cred = upload.load_credential(self.cfg.get("upload.credential_file"))
        if not cred:
            return ""

        # 已经在别的合集里了就不重复加
        cur = collections.collection_of_archive(cred, int(aid))
        if cur and cur.get("title") == name:
            log.info("稿件已经在合集「%s」里", name)
            return name

        season = collections.find_collection(cred, name)
        if not season:
            if not router.auto_create:
                log.info("合集「%s」不存在（auto_create=false），不归档", name)
                return ""
            if collections.create_blocked():
                # B 站限制建合集数量（20082），配额没恢复就别试了 ——
                # 试一次要白上传一张封面，最后还是建不出来
                log.info("合集「%s」暂时建不了（配额限制中），这条先不入合集", name)
                return ""
            cover = ""
            if files.get("cover"):
                cover = collections.upload_cover(cred, files["cover"])
            season_id = collections.create_collection(cred, name, "", cover)
            if not season_id:
                log.warning("合集「%s」创建失败，这条先不入合集（可以手动建好再跑一次）", name)
                return ""
            season = {"id": season_id, "title": name, "section_id": 0}

        cid = collections.get_cid(cred, int(aid))
        if not cid:
            log.warning("拿不到 cid，跳过合集归档")
            return ""
        title = str(meta.get("title_zh") or meta.get("title") or "")
        if collections.add_video(cred, int(season["id"]), int(aid), cid, title):
            log.info("已归入合集「%s」: %s", name, bvid)
            meta["collection"] = name
            return name
        return ""

    def _collect_tags(self, meta: dict) -> list[str]:
        """固定标签 + 智能标签。

        B 站一个稿件最多 10 个标签，超了会被截，所以智能标签要排在
        固定标签后面（固定标签是「搬运」「科普」这种必留的）。
        """
        static = [str(t) for t in (self.cfg.get("upload.tags", []) or [])]
        smart = [str(t) for t in (meta.get("smart_tags") or [])]
        keep_static = bool(self.cfg.get("upload.smart_tag_keep_static", True))

        if not smart:
            return metainfo.sanitize_tags(static, limit=10)
        if not keep_static:
            return metainfo.sanitize_tags(smart, limit=10)

        merged = metainfo.sanitize_tags(static + smart, limit=10)
        log.info("投稿标签（固定 %d + 智能 %d）: %s",
                 len(static), len(smart), "、".join(merged))
        return merged

    @staticmethod
    def _clean_desc(text: str) -> str:
        """去掉 YouTube 自动附加的「相关视频链接」行（整行只有一个 URL）。

        YouTube 的自动简介末尾会列一串其它视频的链接，搬到 B 站是噪音。
        """
        if not text:
            return ""
        out = []
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("http") and " " not in s:
                continue
            out.append(line)
        return "\n".join(out).strip()

    def _render(self, template: str, meta: dict) -> str:
        title_zh = str(meta.get("title_zh") or "").strip()
        title_orig = str(meta.get("title") or "")
        vals = {
            # {title} 优先用汉化后的标题，没有就退回原标题
            "title": title_zh or title_orig,
            "title_zh": title_zh or title_orig,
            "title_orig": title_orig,
            "channel": meta.get("channel") or meta.get("uploader") or "",
            "url": meta.get("webpage_url") or meta.get("original_url") or "",
            "desc": self._clean_desc(meta.get("description") or "")[:500],
            "summary": str(meta.get("summary_zh") or "").strip(),
            "duration": str(int(meta.get("duration") or 0)),
        }
        try:
            out = template.format(**vals)
        except Exception:  # noqa: BLE001
            return template
        # 空段落（比如没生成简介）会留下多余空行，收一下
        out = re.sub(r"[ \t]+\n", "\n", out)
        out = re.sub(r"\n{3,}", "\n\n", out)
        return out.strip()

    # ── 懒加载 ────────────────────────────────────────────────────
    def _get_transcriber(self) -> localize.Transcriber:
        # 进程内单例：一个进程只留一份 Whisper 模型（显存就那么多）
        return _shared_transcriber(self.cfg)

    def _get_refiner(self) -> llm.LLMRefiner | None:
        if not self._refiner_checked:
            self._refiner = llm.LLMRefiner.from_config(self.cfg)
            self._refiner_checked = True
            if self._refiner:
                log.info("已启用 LLM：%s (%s)", self._refiner.model, self._refiner.base_url)
        return self._refiner

    def _get_translator(self):
        if self._translator is None:
            self._translator, self._translator_chain = translator.build_translator(self.cfg)
        return self._translator, self._translator_chain

    def _get_metainfo(self) -> metainfo.MetadataLocalizer:
        if self._metainfo is None:
            self._metainfo = metainfo.MetadataLocalizer.from_config(
                self.cfg, llm=self._get_refiner(),
            )
        return self._metainfo

    # ── 标题汉化 + 智能简介 ──────────────────────────────────────
    def _do_metadata(self, files: dict, meta: dict, pkey: str | None = None,
                     video_id: str = "") -> dict:
        """汉化标题 + 根据中文字幕写简介。

        结果写进 meta 缓存（title_zh / summary_zh），
        投稿失败重试时不会重复调 LLM。
        """
        localizer = self._get_metainfo()
        if not localizer.active:
            return files

        title = str(meta.get("title") or "")

        # 标题
        if not meta.get("title_zh"):
            zh = localizer.localize_title(title)
            if zh:
                meta["title_zh"] = zh
                log.info("中文标题：%s", zh)
            else:
                meta["title_zh"] = ""

        # 简介（要拿字幕当素材）
        subtitle_sample = ""
        if not meta.get("summary_zh"):
            sub_path = files.get("subtitle_json")
            text = ""
            if sub_path and Path(sub_path).exists():
                try:
                    data = json.loads(Path(sub_path).read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    data = {}
                text = metainfo.subtitles_to_text(data)
            lines = [ln for ln in text.splitlines() if ln.strip()]
            subtitle_sample = metainfo.sample_subtitles(lines, 150)
            if subtitle_sample:
                desc = localizer.generate_description(
                    title=title,
                    subtitle_text=subtitle_sample,
                    original_desc=str(meta.get("description") or ""),
                    channel=str(meta.get("channel") or meta.get("uploader") or ""),
                    duration=int(meta.get("duration") or 0),
                )
                if desc:
                    meta["summary_zh"] = desc
                    log.info("智能简介已生成（%d 字）", len(desc))

        # 标签：中文标题 + 字幕 + 频道 -> 几个具体的中文标签
        if not meta.get("smart_tags"):
            tags = localizer.generate_tags(
                title=str(meta.get("title_zh") or title),
                channel=str(meta.get("channel") or meta.get("uploader") or ""),
                subtitle_text=subtitle_sample,
                original_desc=str(meta.get("description") or ""),
            )
            if tags:
                meta["smart_tags"] = tags
                log.info("智能标签：%s", "、".join(tags))

        if pkey:
            self._progress.update(
                pkey, "标题简介",
                detail=f"标题{'已汉化' if meta.get('title_zh') else '保留原文'}"
                       f"，简介{'已生成' if meta.get('summary_zh') else '跳过'}"
                       f"，标签{len(meta.get('smart_tags') or [])}个",
                video_id=video_id,
            )
        return files

    # ── 批量 ──────────────────────────────────────────────────────
    def run(self, limit: int | None = None) -> dict:
        stats = {"discovered": 0, "processed": 0, "failed": 0, "retried": 0}
        proxy = self.ensure_proxy()

        added = self.discover(proxy)
        stats["discovered"] = len(added)
        log.info("发现 %d 个新视频", len(added))

        max_attempts = int(self.cfg.get("retry.max_attempts", 3))
        retry_failed = bool(self.cfg.get("retry.retry_failed", True))

        # 每日名单模式：只投今天的名单（和守护进程同一份），
        # 不重试名单外的失败视频；名单外的候选今天不碰。
        if plan.enabled(self.cfg):
            p = plan.load(self.cfg)
            if not p or p.get("day") != plan.day_key(self.cfg):
                log.warning("还没有今日名单（等 04:00 生成），这次只发现、不投稿")
                self._progress.finish("run", "done", "今日名单还没生成")
                return stats
            pending = []
            for it in plan.pending(p):
                rec = self.state.get_video(str(it.get("video_id") or ""))
                if rec is not None:
                    pending.append(rec)
            if limit:
                pending = pending[:limit]
            for v in pending:
                ok = self.process(v.video_id, proxy, job_key="run",
                                  ignore_quota=True)
                if ok:
                    stats["processed"] += 1
                else:
                    stats["failed"] += 1
                rec2 = self.state.get_video(v.video_id)
                if rec2 is not None:
                    verdict = plan.settle(self.cfg, p, rec2)
                    if verdict == "retry":
                        self.state.upsert_video(
                            v.video_id, status=STATUS_DISCOVERED,
                            error=rec2.error)
                plan.save(self.cfg, p)
            self._progress.finish(
                "run", "done",
                f"完成：成功 {stats['processed']}，失败 {stats['failed']}")
            return stats

        pending = list(self.state.list_videos([STATUS_DISCOVERED]))
        retries: list = []

        # 之前失败的也捞回来重试（上限 attempts）
        if retry_failed:
            for v in self.state.list_videos([STATUS_FAILED]):
                if (v.attempts or 0) < max_attempts:
                    log.info("重试失败的视频 %s（第 %d 次）: %s",
                             v.video_id, (v.attempts or 0) + 1, (v.error or "")[:80])
                    retries.append(v)
                    stats["retried"] += 1
                else:
                    log.warning("放弃重试 %s（已失败 %d 次）: %s",
                                v.video_id, v.attempts or 0, (v.error or "")[:80])

        # 栏目轮转 + 栏目内按播放量降序：
        #   「每个栏目取当日候选里热度最高的若干条」——同栏目里最热的先投，
        #   栏目之间轮流来，不然「热点」这种宽泛栏目会把别的栏目名额吃光。
        pending = sections.rank_pending(pending, sections.load_rules(self.cfg))
        # 栏目配额已经投满的直接剔掉，别白占本轮名额（视频留在队列里，明天再投）
        pending = [v for v in pending if self.section_has_room(v)]
        pending += retries

        if limit:
            pending = pending[:limit]

        for vid in pending:
            ok = self.process(vid.video_id, proxy, job_key="run")
            if ok:
                stats["processed"] += 1
            else:
                stats["failed"] += 1
        self._progress.finish("run", "done", f"完成：成功 {stats['processed']}，失败 {stats['failed']}")
        return stats
