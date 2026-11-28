"""本地 Web 控制台。

只监听 127.0.0.1，纯标准库实现（不引入额外依赖，方便打包成 exe）。
提供：配置管理、扫码登录、处理进度、任务触发、日志与投稿记录查看。
"""
from __future__ import annotations

import base64
import functools
import importlib.util
import json
import mimetypes
import os
import socket
import sys
import threading
import time
import traceback
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import notify, ratelimit, sections, upload
from ..config import Config
from ..log import get as get_logger
from ..progress import HUB
from ..state import StateStore

log = get_logger("web")

STATIC_DIR = Path(__file__).resolve().parent / "static"


# ── 后台任务 ──────────────────────────────────────────────────────────

class JobManager:
    """跑长任务（run / process-url），前端轮询状态。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}
        self._results: dict[str, dict] = {}

    def start(self, key: str, fn) -> bool:
        with self._lock:
            t = self._threads.get(key)
            if t and t.is_alive():
                return False
            self._results[key] = {"state": "running", "started_at": time.time()}

            def runner():
                try:
                    res = fn()
                    self._results[key] = {
                        "state": "done",
                        "finished_at": time.time(),
                        "result": res,
                    }
                except Exception as e:  # noqa: BLE001
                    log.exception("任务 %s 失败", key)
                    self._results[key] = {
                        "state": "failed",
                        "finished_at": time.time(),
                        "error": str(e),
                        "traceback": traceback.format_exc()[-2000:],
                    }

            th = threading.Thread(target=runner, daemon=True, name=f"job-{key}")
            self._threads[key] = th
            th.start()
            return True

    def get(self, key: str) -> dict:
        with self._lock:
            r = dict(self._results.get(key) or {"state": "idle"})
            t = self._threads.get(key)
            r["alive"] = bool(t and t.is_alive())
            return r

    def states(self) -> dict:
        with self._lock:
            return {k: dict(v) for k, v in self._results.items()}


JOBS = JobManager()
_LOGIN: dict = {"session": None, "started": 0}


# ── 辅助 ──────────────────────────────────────────────────────────────

def _cfg() -> Config:
    return Config.load()


def _deep_update(target, source) -> None:
    """就地深合并，保留 config.yaml 里的注释。

    关键：不能整段替换（比如 data['upload'] = {...}），
    那样会把该段里所有注释连同格式一起抹掉。
    """
    for k, v in (source or {}).items():
        cur = target.get(k) if hasattr(target, "get") else None
        if isinstance(v, dict) and isinstance(cur, dict):
            _deep_update(cur, v)
        else:
            target[k] = v


def _save_cfg(payload: dict) -> None:
    """按 payload 更新配置文件，保留注释（ruamel.yaml 往返）。"""
    from ruamel.yaml import YAML

    cfg = _cfg()
    path = Path(cfg.path)
    y = YAML()
    y.preserve_quotes = True
    y.indent(mapping=2, sequence=4, offset=2)
    with path.open("r", encoding="utf-8") as f:
        data = y.load(f)

    _deep_update(data, payload or {})

    backup = path.with_suffix(path.suffix + ".bak")
    backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    with path.open("w", encoding="utf-8") as f:
        y.dump(data, f)


def _pipeline(cfg: Config):
    from ..pipeline import Pipeline

    state = StateStore(cfg.db_path)
    return Pipeline(cfg, state, interactive=True), state


def _tail(path: Path, n: int = 200) -> list[str]:
    if not path.exists():
        return []
    try:
        data = path.read_bytes()
        text = data.decode("utf-8", errors="replace")
        lines = text.splitlines()
        return lines[-n:]
    except Exception:  # noqa: BLE001
        return []


_LOGIN_CACHE = {"at": 0.0, "ok": False, "account": None}
_LOGIN_TTL = 60  # 登录状态缓存 60 秒，别每次轮询都打一次 B 站


def _login_status(cred) -> tuple[bool, str | None]:
    """带缓存的登录检查。状态接口每 5 秒轮询一次，没必要每次都联网。"""
    now = time.time()
    if now - _LOGIN_CACHE["at"] < _LOGIN_TTL:
        return _LOGIN_CACHE["ok"], _LOGIN_CACHE["account"]
    ok = False
    account = None
    if cred:
        try:
            ok = upload.check_login(cred)
            account = cred.dede_user_id if ok else None
        except Exception:  # noqa: BLE001
            ok = False
    _LOGIN_CACHE.update({"at": now, "ok": ok, "account": account})
    return ok, account


def _pid_alive(pid: int) -> bool:
    """判断进程是否还活着。

    注意：Windows 上不能用 os.kill(pid, 0) —— 那是 TerminateProcess，
    会把进程真的杀掉。用 OpenProcess + GetExitCodeProcess 判断。
    """
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = ctypes.windll.kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
            )
            if not handle:
                return False
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(handle)
            return bool(ok) and code.value == STILL_ACTIVE
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _active_window_now(cfg: Config) -> dict:
    """现在在不在「运作时段」内（给界面显示用）。"""
    spec = str(cfg.get("daemon.active_hours", "") or "").strip()
    if not spec:
        return {"spec": "", "in_window": True, "text": "不限"}
    windows = ratelimit.parse_windows(spec)
    now = time.localtime()
    now_hour = now.tm_hour + now.tm_min / 60.0
    inside = ratelimit.in_windows(now_hour, windows)
    return {
        "spec": spec,
        "in_window": inside,
        "text": ratelimit.window_text(windows),
    }


def _daemon_status(cfg: Config) -> dict:
    """读心跳文件 + 探测进程，判断守护进程状态。"""
    hb_path = Path(cfg.logdir) / "heartbeat.json"
    pause_path = Path(cfg.logdir) / "daemon.pause"
    paused = pause_path.exists()
    window = _active_window_now(cfg)
    if not hb_path.exists():
        return {"running": False, "state": "stopped", "detail": "未运行",
                "paused": paused, "window": window}
    try:
        hb = json.loads(hb_path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return {"running": False, "state": "error", "detail": f"心跳读不出来: {e}",
                "paused": paused, "window": window}
    age = time.time() - float(hb.get("updated_at", 0))
    limit = max(300, int(hb.get("interval_sec", 30)) * 60 * 2)
    pid = int(hb.get("pid") or 0)
    alive = _pid_alive(pid)
    fresh = age < limit
    state = hb.get("state", "?") if alive else "stopped"
    if paused and alive:
        state = "paused"
    return {
        # 光看心跳不够：进程可能已经死了但心跳文件还是最后一次的内容
        "running": alive and fresh,
        "state": state,
        "detail": hb.get("detail", "") if alive else "进程已不在",
        "pid": pid,
        "pid_alive": alive,
        "cycles": hb.get("cycles", 0),
        "errors": hb.get("errors", 0),
        "age": round(age, 1),
        "interval": hb.get("interval_sec", 30),
        "stale": alive and not fresh,
        "paused": paused,
        "window": window,
    }


def _notify_test(cfg: Config) -> dict:
    """发一条测试通知 —— 用来确认 webhook 配对没有，不然等投稿了才发现推不出去。"""
    ok, why = notify.notify_available(cfg)
    if not ok:
        return {"ok": False, "reason": why}
    sent = notify.notify(cfg, "publish_ok",
                         title="这是一条测试通知", bvid="BV1TEST", video_id="test",
                         note="看到这条就说明 webhook 配好了")
    if not sent:
        return {"ok": False, "reason": "发送失败，看日志里的原因（多半是地址或格式不对）"}
    return {"ok": True, "detail": "测试通知已发送，去看看收没收到"}


def _daemon_pause(cfg: Config) -> dict:
    """请求暂停。

    暂停 ≠ 停止：进程还活着，只是不再接新活了。
    正在处理的那条视频会做完（已经下好的 3GB 不能白扔），
    之后队列原地不动，等着点恢复。
    """
    st = _daemon_status(cfg)
    pf = Path(cfg.logdir) / "daemon.pause"
    try:
        pf.parent.mkdir(parents=True, exist_ok=True)
        pf.write_text("pause", encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": f"写暂停标记失败: {e}"}
    if st.get("pid_alive"):
        log.info("收到暂停请求")
        return {"ok": True, "paused": True,
                "detail": "已请求暂停：正在处理的那条会做完，之后不再接新活"}
    # 守护进程没在跑也允许先标记：下次启动就处于暂停状态
    return {"ok": True, "paused": True,
            "detail": "守护进程没在跑，暂停标记已写下（下次启动会直接处于暂停状态）"}


def _daemon_resume(cfg: Config) -> dict:
    """恢复处理：把暂停标记删掉就行，守护进程 20 秒内会看到。"""
    pf = Path(cfg.logdir) / "daemon.pause"
    try:
        if pf.exists():
            pf.unlink()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": f"删暂停标记失败: {e}"}
    log.info("收到恢复请求")
    return {"ok": True, "paused": False, "detail": "已恢复，继续处理队列"}


def _daemon_start(cfg: Config, interval: int | None = None) -> dict:
    """拉起守护进程（独立进程）。没指定间隔就用配置里的 daemon.interval。"""
    st = _daemon_status(cfg)
    if st.get("running"):
        return {"ok": False, "reason": "已经在跑了", "status": st}

    if not interval:
        interval = int(cfg.get("daemon.interval", 30) or 30)

    import subprocess
    import sys

    # 停掉之前的停止标记
    try:
        (Path(cfg.logdir) / "daemon.stop").unlink()
    except Exception:  # noqa: BLE001
        pass

    cmd = [sys.executable, "-m", "yt2bili.daemon_cli", "--interval", str(interval)]
    log.info("拉起守护进程: %s", " ".join(cmd))
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(
        cmd,
        cwd=str(Path(__file__).resolve().parent.parent.parent),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
    )
    return {"ok": True}


def _daemon_stop(cfg: Config) -> dict:
    """停掉守护进程。

    写停止标记，守护进程自己优雅退出（Windows 上 os.kill(SIGTERM) 是硬杀，
    没法用信号）。**立即返回**，不等它退 —— 正在处理视频时可能要几分钟，
    干等着点按钮没反应。

    后台起一个宽限计时：60 秒还没退就强杀。强杀会把正在处理的视频丢在
    中间状态，不过下次启动会自动恢复（工作目录里的文件还在，能接着做）。
    """
    st = _daemon_status(cfg)
    pid = st.get("pid")
    if not pid or not st.get("pid_alive"):
        return {"ok": False, "reason": "守护进程没在跑"}

    stop_file = Path(cfg.logdir) / "daemon.stop"
    try:
        stop_file.write_text("stop", encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log.debug("写停止标记失败: %s", e)

    def _wait_and_kill():
        for _ in range(120):         # 宽限 60 秒
            time.sleep(0.5)
            if not _pid_alive(pid):
                log.info("守护进程 %s 已优雅退出", pid)
                return
        try:
            import subprocess

            # /T 连子孙一起杀：只杀守护进程的话，它拉起的 ffmpeg 会活下来
            # 继续往 work 目录写文件，下次重跑就撞车了
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=20)
            log.info("守护进程 %s 已强制结束（含子进程）", pid)
        except Exception as e:  # noqa: BLE001
            log.warning("强制结束守护进程 %s 失败: %s", pid, e)

    threading.Thread(target=_wait_and_kill, daemon=True,
                     name="stop-watch").start()
    return {"ok": True, "pid": pid, "requested": True,
            "detail": "已请求退出，正在处理中的视频做完就停（60 秒后仍不走会强制结束）"}


# ── 一键全停 / 全启 ────────────────────────────────────────────────
# 计划任务的名字（改成 cmd 包装过，见 install_task.ps1）
TASK_DAEMON = "yt2bili-daemon"
TASK_WATCHDOG = "yt2bili-watchdog"


def _task_set(name: str, enable: bool) -> tuple[bool, str]:
    """启用/禁用计划任务。

    用 schtasks 而不是 PowerShell —— 少起一个进程，也不用管理员的
    Set-ScheduledTask 权限（schtasks 改自己建的任务通常就行）。
    """
    import subprocess

    flag = "/ENABLE" if enable else "/DISABLE"
    try:
        r = subprocess.run(["schtasks", "/Change", "/TN", name, flag],
                           capture_output=True, text=True, timeout=30)
    except Exception as e:  # noqa: BLE001
        return False, f"{name}: 调用 schtasks 失败: {e}"
    if r.returncode != 0:
        return False, f"{name}: {(r.stderr or r.stdout or '').strip()}"
    return True, f"{name}: {'已启用' if enable else '已禁用'}"


def _stop_managed_proxy(cfg: Config) -> tuple[bool, str]:
    """停掉 yt2bili 专用的 mihomo 代理（不动你自己那个 Clash Verge）。

    认的是命令行里的 workdir —— 只有 `-d F:\\yt2bili\\proxy` 的那个是我们���。
    """
    workdir = str(cfg.get("proxy.workdir", "D:/yt2bili/proxy")).lower().replace("/", "\\")
    killed: list[int] = []
    try:
        import psutil
    except Exception:  # noqa: BLE001
        return False, "没有 psutil，停不了代理"
    try:
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                name = (p.info.get("name") or "").lower()
                if "mihomo" not in name:
                    continue
                cmd = " ".join(p.info.get("cmdline") or []).lower().replace("/", "\\")
                if workdir not in cmd:
                    continue          # 不是我们这个实例，别动
                p.kill()
                killed.append(int(p.info.get("pid") or 0))
            except Exception:  # noqa: BLE001
                continue
    except Exception as e:  # noqa: BLE001
        return False, f"停代理失败: {e}"
    if killed:
        return True, f"代理已停（pid {', '.join(str(x) for x in killed)}）"
    return True, "代理本来就没在跑"


def _daemon_stop_all(cfg: Config) -> dict:
    """一键停掉所有相关进程：守护进程 + 代理 + 计划任务。

    关键是**禁用计划任务**：只停进程的话，5 分钟后它自己又起来了，
    「全部停止」就白停了。
    """
    steps: list[str] = []

    # 1) 计划任务先禁用 —— 免得它在我们停的过程中又拉起一个
    ok_task, msg = _task_set(TASK_DAEMON, False)
    steps.append(msg)
    ok_wd, msg = _task_set(TASK_WATCHDOG, False)
    steps.append(msg)

    # 2) 守护进程优雅退出
    r = _daemon_stop(cfg)
    if r.get("ok"):
        steps.append("守护进程: " + str(r.get("detail") or "已请求退出"))
    else:
        steps.append("守护进程: " + str(r.get("reason") or "没在跑"))

    # 2.5) 无论如何都写上停止标记。
    #     守护进程可能正在启动途中（心跳还没写），或者刚好被拉起来 ——
    #     没有这个标记，它照样会跑起来。写了它就会读到并退出。
    stop_file = Path(cfg.logdir) / "daemon.stop"
    try:
        stop_file.parent.mkdir(parents=True, exist_ok=True)
        stop_file.write_text("stop", encoding="utf-8")
        steps.append("已写停止标记（就算守护进程正在启动也会退出）")
    except Exception as e:  # noqa: BLE001
        steps.append(f"写停止标记失败: {e}")

    # 3) 代理
    ok_px, msg = _stop_managed_proxy(cfg)
    steps.append(msg)

    log.info("一键全停: " + " / ".join(steps))
    return {"ok": ok_task and ok_wd and ok_px, "steps": steps,
            "detail": "全部停止已下达；Web 控制台保留，方便你随时点「全部启动」"}


def _daemon_start_all(cfg: Config) -> dict:
    """一键恢复：启用计划任务 + 拉起守护进程。"""
    steps: list[str] = []
    ok_task, msg = _task_set(TASK_DAEMON, True)
    steps.append(msg)
    ok_wd, msg = _task_set(TASK_WATCHDOG, True)
    steps.append(msg)

    # 清掉停止标记，否则启动后会立刻自己退出
    try:
        sf = Path(cfg.logdir) / "daemon.stop"
        if sf.exists():
            sf.unlink()
            steps.append("已清掉停止标记")
    except Exception as e:  # noqa: BLE001
        steps.append(f"清停止标记失败: {e}")

    r = _daemon_start(cfg)
    if r.get("ok"):
        steps.append("守护进程已拉起")
    else:
        steps.append("守护进程: " + str(r.get("reason") or "未知"))

    log.info("一键全启: " + " / ".join(steps))
    return {"ok": ok_task and ok_wd and bool(r.get("ok")), "steps": steps,
            "detail": "已全部启动"}


def _job_backfill(body: dict):
    """补档：把没投出去的补上。

    范围（body["scope"]）：
      failed   之前失败的
      pending  队列里排队没投的
      stuck    卡在中间状态的（downloading/downloaded/localizing/localized）
      all      上面三类全要（默认）

    ⚠️ uploading（投稿状态待确认）**只对账、绝不重投** ——
    那种情况可能 B 站已经收下了，重投就是重复投稿。
    """
    scope = str(body.get("scope") or "all").lower()
    limit = int(body.get("limit") or 0)
    cfg = _cfg()

    def work():
        pipe, state = _pipeline(cfg)
        try:
            proxy = pipe.ensure_proxy()
            picked: list = []

            # 1) uploading：只对账
            if scope in ("all", "stuck", "uploading"):
                for v in state.list_videos(["uploading"]):
                    bvid = _reconcile_one(cfg, state, v)
                    if bvid:
                        log.info("补档对账：%s 其实已投稿（%s），补记不重投",
                                 v.video_id, bvid)
                    else:
                        log.warning("补档对账：%s 查不到同源稿件，保持不重投，"
                                    "等人工确认: %s", v.video_id, (v.title or "")[:40])

            # 2) 其余的：重投
            if scope in ("all", "failed"):
                picked += list(state.list_videos(["failed"]))
            if scope in ("all", "pending"):
                picked += list(state.list_videos(["discovered"]))
            if scope in ("all", "stuck"):
                picked += list(state.list_videos(
                    ["downloading", "downloaded", "localizing", "localized"]))
            # uploading 已经在上面处理过了，别重复
            picked = [v for v in picked if v.status != "uploading"]
            if limit:
                picked = picked[:limit]

            ok = bad = 0
            for i, v in enumerate(picked, 1):
                HUB.update("run", "补档", detail=f"({i}/{len(picked)}) {v.video_id}",
                           video_id=v.video_id, title=v.title or v.video_id)
                try:
                    if pipe.process(v.video_id, proxy, job_key="run",
                                    ignore_quota=True, manual=True):
                        ok += 1
                    else:
                        bad += 1
                except Exception as e:  # noqa: BLE001
                    bad += 1
                    log.warning("补档 %s 失败: %s", v.video_id, e)
            msg = f"补档完成：成功 {ok} 条，失败 {bad} 条（共 {len(picked)} 条）"
            log.info(msg)
            return {"ok": True, "total": len(picked), "success": ok, "failed": bad,
                    "detail": msg}
        finally:
            state.close()

    HUB.start("run", title="补档")
    started = JOBS.start("run", work)
    if not started:
        return {"ok": False, "reason": "已经有任务在跑了（一次只跑一个），等它结束再试"}
    return {"ok": True, "started": True, "scope": scope,
            "job": JOBS.get("run")}


def _reconcile_one(cfg: Config, state, rec) -> str:
    """查 B 站看这条是不是已经投出去了，是就补记 bvid。返回 bvid 或空串。"""
    try:
        cred = upload.load_credential(cfg.get("upload.credential_file"))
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
        state.upsert_video(rec.video_id, status="cleaned", bvid=bvid)
        log.info("补记投稿: %s -> %s", rec.video_id, bvid)
        return bvid
    except Exception as e:  # noqa: BLE001
        log.debug("对账已投稿稿件失败（忽略）: %s", e)
        return ""


def _today_summary(cfg: Config) -> dict:
    """今日投递概览：发了多少、配额用得怎样、发了些什么。"""
    manifest = cfg.get("cleanup.manifest")
    recs = ratelimit.read_manifest(manifest)
    today = time.strftime("%Y-%m-%d")
    items = [r for r in recs if str(r.get("published_at", ""))[:10] == today]
    items.sort(key=lambda r: str(r.get("published_at", "")), reverse=True)
    return {
        "date": today,
        "count": len(items),
        "limit": int(cfg.get("upload.daily_limit", 0) or 0),
        "rolling_24h": ratelimit.published_last_24h(manifest),
        "rolling_limit": int(cfg.get("upload.rolling_24h_limit", 0) or 0),
        # 各栏目今天的配额水位
        "sections": sections.summary(cfg, manifest),
        "items": [
            {
                "title": str(r.get("title") or ""),
                "title_zh": str(r.get("title_zh") or ""),
                "title_orig": str(r.get("title_orig") or ""),
                "section": str(r.get("section") or ""),
                "bvid": str(r.get("bvid") or ""),
                "channel": str(r.get("channel") or ""),
                "views": int(r.get("source_views") or 0),
                "source_url": str(r.get("source_url") or ""),
                "at": str(r.get("published_at") or ""),
            }
            for r in items[:10]
        ],
    }


def _build_stamp() -> dict:
    """跑着的这份代码是啥时候的 —— 排查「改了没生效」用。"""
    try:
        ts = os.path.getmtime(__file__)
        return {"code": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
                "pkg": str(Path(__file__).resolve().parent.parent)}
    except Exception:  # noqa: BLE001
        return {}


def _status_payload(cfg: Config) -> dict:
    # 控制台自己也得知道惩罚状态文件在哪 ——
    # 守护进程把它写在 logs 下，Web 进程不告诉 ratelimit 就读不到，
    # 界面上会显示「没有冷却」，而实际正在冷却（误导）。
    ratelimit.set_penalty_file(Path(cfg.logdir) / "rate_limit.penalty")
    state = StateStore(cfg.db_path)
    try:
        videos = state.list_videos()
        counts: dict[str, int] = {}
        for v in videos:
            counts[v.status] = counts.get(v.status, 0) + 1
        # 补档统计：各类「没投出去的」有多少条
        backfill = {
            "failed": counts.get("failed", 0),
            "pending": counts.get("discovered", 0),
            "stuck": sum(counts.get(k, 0) for k in
                         ("downloading", "downloaded", "localizing", "localized")),
            "uploading": counts.get("uploading", 0),
        }
        recent = [
            {
                "video_id": v.video_id,
                "title": v.title,
                "status": v.status,
                "bvid": v.bvid,
                "channel": v.channel_name,
                "url": v.url,
                "error": v.error,
                "updated_at": v.updated_at,
                "subtitle_count": (v.meta or {}).get("subtitle_count"),
                "translation_chain": (v.meta or {}).get("translation_chain"),
            }
            for v in videos[-50:]
        ][::-1]
    finally:
        state.close()

    cred = upload.load_credential(cfg.get("upload.credential_file"))
    logged_in, account = _login_status(cred)

    from ..proxy import ProxyManager

    pm = ProxyManager(cfg)
    node = None
    try:
        if pm.port_open():
            node = pm.current_node()
    except Exception:  # noqa: BLE001
        pass

    nt_ok, nt_why = notify.notify_available(cfg)

    return {
        "videos": recent,
        "counts": counts,
        "logged_in": logged_in,
        "account": account,
        "proxy": {"url": pm.proxy_url, "node": node, "running": pm.port_open()},
        "jobs": JOBS.states(),
        "progress": HUB.snapshot() or _daemon_progress(cfg),
        "daemon": _daemon_status(cfg),
        "rate_limit": ratelimit.describe(cfg, cfg.get("cleanup.manifest")),
        "rate_penalty": {"remaining": ratelimit.penalty_remaining(),
                         "level": ratelimit.penalty_level()},
        "today": _today_summary(cfg),
        "backfill": backfill,
        "notify": {"ok": nt_ok, "reason": nt_why},
        "ml_ready": _ml_ready(),
        "version": _version(),
        "build": _build_stamp(),
    }


def _daemon_progress(cfg: Config) -> list[dict]:
    """守护进程的进度快照。

    进度中枢在守护进程自己的内存里，Web 控制台是另一个进程看不到；
    守护进程会写一份到 logs/progress.json，这里读出来。
    """
    p = Path(cfg.logdir) / "progress.json"
    try:
        if not p.exists():
            return []
        data = json.loads(p.read_text(encoding="utf-8"))
        items = data.get("items") or []
        # 只显示还在跑的
        return [i for i in items if i.get("state") == "running"]
    except Exception:  # noqa: BLE001
        return []


@functools.lru_cache(maxsize=1)
def _ml_ready() -> bool:
    """本地化依赖（torch 等）是否可用。

    ⚠ 别真的 `import torch`（2026-10-26 实测）：
    这个函数在**状态接口**里被调用，前端每次刷新面板都会走一遍。
    真的 import 会把 150MB+ 的 torch 拽进常驻内存 ——
    控制台进程的内存从 46MB 直接涨到 198MB，而且 torch 一旦进了
    sys.modules 就再也卸不掉。
    这里只用 find_spec 看「装没装」，零内存零延迟；
    再用 lru_cache 缓存结果，省得每次都扫一遍 sys.path。
    """
    if "torch" in sys.modules:          # 已经被别处 import 过了
        return True
    try:
        return importlib.util.find_spec("torch") is not None
    except Exception:  # noqa: BLE001
        return False


def _version() -> str:
    from .. import __version__

    return __version__


def _manifest() -> list[dict]:
    cfg = _cfg()
    p = Path(cfg.get("cleanup.manifest", "D:/yt2bili/published.jsonl"))
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
    return out[::-1]


# ── HTTP 处理 ────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "yt2bili"
    protocol_version = "HTTP/1.1"

    # ── 基础工具 ───────────────────────────────────────────────
    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self._send_bytes(body, "application/json; charset=utf-8", code)

    def _send_bytes(self, data: bytes, ctype: str, code=200):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            # 客户端已经断开了，响应写不进去 —— 无害，直接放弃
            log.debug("客户端已断开，放弃发送响应")
            self.close_connection = True

    def _read_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def _static(self, name: str):
        p = STATIC_DIR / name
        if not p.exists() or not p.is_file():
            self._send_json({"error": "not found"}, 404)
            return
        ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype == "application/javascript":
            ctype += "; charset=utf-8"
        self._send_bytes(p.read_bytes(), ctype)

    def log_message(self, fmt, *args):  # 静音默认访问日志
        pass

    # ── 路由 ───────────────────────────────────────────────────
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path
        try:
            if path == "/":
                return self._static("index.html")
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            if path == "/api/status":
                return self._send_json(_status_payload(_cfg()))
            if path == "/api/config":
                return self._send_json(_cfg().as_dict())
            if path == "/api/manifest":
                return self._send_json({"items": _manifest()})
            if path == "/api/tids":
                return self._send_json({"items": upload.fetch_tids()})
            if path == "/api/logs":
                n = int((q.get("tail") or ["200"])[0])
                cfg = _cfg()
                return self._send_json({
                    "lines": _tail(Path(cfg.logdir) / "yt2bili.log", n),
                })
            if path == "/api/login/qr":
                return self._login_qr()
            if path == "/api/login/status":
                return self._login_status()
            if path == "/api/proxy":
                cfg = _cfg()
                from ..proxy import ProxyManager

                pm = ProxyManager(cfg)
                return self._send_json({
                    "url": pm.proxy_url,
                    "running": pm.port_open(),
                    "node": pm.current_node() if pm.port_open() else None,
                    "nodes": pm.list_nodes() if pm.port_open() else [],
                })
            self._send_json({"error": "not found"}, 404)
        except Exception as e:  # noqa: BLE001
            log.exception("GET %s 失败", path)
            self._send_json({"error": str(e)}, 500)

    def do_POST(self):
        u = urlparse(self.path)
        path = u.path
        try:
            body = self._read_json()
            if path == "/api/config":
                return self._save_config(body)
            if path == "/api/run":
                return self._job_run(body)
            if path == "/api/process-url":
                return self._job_process_url(body)
            if path == "/api/clean":
                return self._job_clean(body)
            if path == "/api/proxy/sweep":
                return self._job_sweep(body)
            if path == "/api/login/qr":
                return self._login_start()
            if path == "/api/daemon/start":
                interval = int(body.get("interval", 30) or 30)
                return self._send_json(_daemon_start(_cfg(), interval))
            if path == "/api/daemon/stop":
                return self._send_json(_daemon_stop(_cfg()))
            if path == "/api/daemon/pause":
                return self._send_json(_daemon_pause(_cfg()))
            if path == "/api/daemon/resume":
                return self._send_json(_daemon_resume(_cfg()))
            if path == "/api/daemon/stop-all":
                return self._send_json(_daemon_stop_all(_cfg()))
            if path == "/api/daemon/start-all":
                return self._send_json(_daemon_start_all(_cfg()))
            if path == "/api/backfill":
                return self._send_json(_job_backfill(body or {}))
            if path == "/api/notify/test":
                return self._send_json(_notify_test(_cfg()))
            if path == "/api/subtitle":
                return self._send_json(self._job_subtitle(body or {}))
            if path == "/api/smart":
                return self._job_smart(body)
            self._send_json({"error": "not found"}, 404)
        except Exception as e:  # noqa: BLE001
            log.exception("POST %s 失败", path)
            self._send_json({"error": str(e)}, 500)

    def do_PUT(self):
        u = urlparse(self.path)
        if u.path == "/api/config":
            try:
                return self._save_config(self._read_json())
            except Exception as e:  # noqa: BLE001
                log.exception("PUT /api/config 失败")
                return self._send_json({"error": str(e)}, 500)
        self._send_json({"error": "not found"}, 404)

    def do_DELETE(self):
        u = urlparse(self.path)
        if u.path == "/api/credential":
            p = Path(_cfg().get("upload.credential_file"))
            if p.exists():
                p.unlink()
            return self._send_json({"ok": True})
        self._send_json({"error": "not found"}, 404)

    # ── 具体处理 ───────────────────────────────────────────────
    def _save_config(self, payload: dict):
        _save_cfg(payload)
        log.info("配置已更新（来自 Web 控制台）")
        return self._send_json({"ok": True, "config": _cfg().as_dict()})

    def _job_smart(self, body: dict):
        """智能采集：自然语言 -> 视频列表 -> （确认后）入队。

        抓取要拉每个候选的上传日期，比较慢，所以放后台跑，前端轮询状态。
        """
        text = (body.get("text") or "").strip()
        if not text:
            return self._send_json({"error": "先描述一下你想要什么视频"}, 400)
        confirm = bool(body.get("confirm"))
        cfg = _cfg()

        def work():
            from ..filters import ContentFilter
            from ..intent import parse_intent
            from ..llm import LLMRefiner
            from ..sources import discover_keywords

            llm = LLMRefiner.from_config(cfg)
            intent = parse_intent(text, llm=llm)
            kw = intent.as_keyword_cfg(pool=max(intent.limit * 6, 60))
            # 有时间窗就按上传日期排（服务端），再在客户端精确过滤
            kw["sort"] = "date" if intent.max_age_days else "views"
            proxy = (f"http://{cfg.get('proxy.host','127.0.0.1')}:"
                     f"{cfg.get('proxy.port',7890)}")
            items = discover_keywords(kw, proxy, set(), filt=ContentFilter.from_config(cfg))

            added = 0
            if confirm:
                st = StateStore(cfg.db_path)
                try:
                    for it in items:
                        st.upsert_video(
                            it.video_id, status="discovered",
                            channel_id=it.channel_id or "",
                            channel_name=it.channel_name or "",
                            title=it.title, url=it.url,
                            meta={"discovered_by": f"智能采集:{text}"},
                        )
                        added += 1
                finally:
                    st.close()

            return {
                "intent": {
                    "topic": intent.topic,
                    "search_query": intent.search_query,
                    "max_age_days": intent.max_age_days,
                    "min_views": intent.min_views,
                    "limit": intent.limit,
                    "skip_keywords": intent.skip_keywords,
                    "reason": intent.reason,
                    "source": intent.source,
                },
                "items": [
                    {
                        "video_id": it.video_id,
                        "title": it.title,
                        "channel": it.channel_name,
                        "url": it.url,
                        "views": it.views,
                        "published": it.published,
                        "duration": it.duration,
                    }
                    for it in items
                ],
                "added": added,
            }

        started = JOBS.start("smart", work)
        return self._send_json({"ok": started, "started": started})

    def _job_subtitle(self, body: dict):
        """只重做字幕并挂回已投稿的稿件（不重传视频）。

        竞品项目叫「单步重试」：字幕没挂上 / 挂错了的时候，
        不值得把整条视频重新下一遍转一遍。
        """
        video_id = str((body or {}).get("video_id") or "").strip()
        if not video_id:
            return {"ok": False, "reason": "缺 video_id"}
        cfg = _cfg()

        def work():
            pipe, state = _pipeline(cfg)
            try:
                proxy = pipe.ensure_proxy()
                ok = pipe.resub(video_id, proxy)
                return {"ok": ok, "video_id": video_id}
            finally:
                state.close()

        HUB.start("run", title=f"重做字幕 {video_id}")
        started = JOBS.start("run", work)
        if not started:
            return {"ok": False, "video_id": video_id,
                    "reason": "已经有任务在跑了（一次只跑一个），等它结束再试"}
        return {"ok": started, "started": started, "video_id": video_id,
                "job": JOBS.get("run")}

    def _job_run(self, body: dict):
        limit = body.get("limit")
        only_discover = bool(body.get("discoverOnly"))
        cfg = _cfg()

        def work():
            pipe, state = _pipeline(cfg)
            try:
                proxy = pipe.ensure_proxy()
                if only_discover:
                    added = pipe.discover(proxy)
                    return {"discovered": len(added), "ids": added}
                # run() 内部已经发现过一次了，别再单独 discover 一遍
                # （栏目发现有 30 分钟节流，重复调也只是白跑一趟检查）
                stats = pipe.run(limit=int(limit) if limit else None)
                return stats
            finally:
                state.close()

        HUB.start("run", title="批量运行")
        started = JOBS.start("run", work)
        return self._send_json({"ok": started, "job": JOBS.get("run")})

    def _job_process_url(self, body: dict):
        url = (body.get("url") or "").strip()
        if not url:
            return self._send_json({"error": "缺少 url"}, 400)
        cfg = _cfg()
        channel = body.get("channel") or "手动"

        def work():
            pipe, state = _pipeline(cfg)
            try:
                # 「仅本地处理」：跑完整流程但不投稿
                cfg.set("upload.enabled", bool(body.get("upload", True)))
                vid = _vid_from_url(url)
                rec = state.get_video(vid)
                if rec and rec.status in ("cleaned", "uploaded") and not body.get("force"):
                    return {"video_id": vid, "skipped": True,
                            "message": f"已处理过（{rec.status}, bvid={rec.bvid or '-'}）"}
                state.upsert_video(
                    vid, status="discovered",
                    title=rec.title if rec else None,
                    url=url, channel_name=channel,
                )
                proxy = pipe.ensure_proxy()
                ok = pipe.process(vid, proxy, job_key=f"process:{url}",
                                  manual=True)
                return {"video_id": vid, "ok": ok}
            finally:
                state.close()

        started = JOBS.start(f"process:{url}", work)
        HUB.start(f"process:{url}", title=_vid_from_url(url))
        return self._send_json({"ok": started, "job": JOBS.get(f"process:{url}")})

    def _job_clean(self, body: dict):
        cfg = _cfg()

        def work():
            from .. import cleanup

            state = StateStore(cfg.db_path)
            removed = []
            try:
                for r in state.list_videos():
                    if r.status not in ("uploaded", "cleaned"):
                        continue
                    wd = Path(cfg.workdir) / r.video_id
                    files = {k: v for k, v in (r.files or {}).items() if v}
                    removed += cleanup.cleanup_item(wd, files, cfg)
            finally:
                state.close()
            return {"removed": removed}

        started = JOBS.start("clean", work)
        HUB.start("clean", title="清理本地文件")
        return self._send_json({"ok": started, "job": JOBS.get("clean")})

    def _job_sweep(self, body: dict):
        cfg = _cfg()

        def work():
            from ..proxy import ProxyManager

            pm = ProxyManager(cfg)
            pm.ensure_running()
            url = body.get("video") or cfg.get("proxy.probe_video")
            found = pm.sweep_for_ytdlp(url)
            if found:
                pm._remember(found)
            return {"node": found}

        started = JOBS.start("sweep", work)
        HUB.start("sweep", title="扫描可用节点")
        return self._send_json({"ok": started, "job": JOBS.get("sweep")})

    def _login_start(self):
        cfg = _cfg()
        sess = upload.QRLoginSession(timeout=600)
        sess.start()
        _LOGIN["session"] = sess
        _LOGIN["started"] = time.time()
        return self._send_json({
            "url": sess.url,
            "qr_png_base64": base64.b64encode(sess.png).decode() if sess.png else None,
        })

    def _login_qr(self):
        sess = _LOGIN.get("session")
        if sess is None:
            return self._send_json({"state": "idle"})
        return self._send_json({
            "url": sess.url,
            "qr_png_base64": base64.b64encode(sess.png).decode() if sess.png else None,
        })

    def _login_status(self):
        sess = _LOGIN.get("session")
        if sess is None:
            return self._send_json({"state": "idle"})
        st = sess.poll()
        if st.get("state") == "expired":
            sess.start()
            st = {"state": "expired"}
        elif sess.maybe_rotate():
            st = {"state": "rotated"}
        if st.get("state") == "success" and sess.credential:
            upload.save_credential(
                _cfg().get("upload.credential_file"), sess.credential
            )
            log.info("Web 扫码登录成功 mid=%s", sess.credential.dede_user_id)
        return self._send_json(st)


def _vid_from_url(url: str) -> str:
    import re

    m = re.search(r"(?:v=|youtu\.be/|/shorts/)([\w-]{6,})", url)
    return m.group(1) if m else "manual"


def _say(msg: str) -> None:
    """安全地打印。windowed exe 里 stdout 可能是 None。"""
    try:
        print(msg)
    except Exception:  # noqa: BLE001
        pass


class QuietHTTPServer(ThreadingHTTPServer):
    """把「客户端提前断开」这类噪音吞掉。

    浏览器的轮询请求在切页/关标签时会被中断，这时 handler 线程往
    已断开的 socket 写数据会抛 ConnectionResetError(10054) /
    ConnectionAbortedError(10053)。socketserver 默认把整个 traceback
    打到 stderr，在 cmd 窗口里就是一串吓人的红字——其实无害。
    """

    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError, TimeoutError, socket.timeout)):
            log.debug("客户端断开连接（忽略）: %s", type(exc).__name__)
            return
        log.error("Web 服务处理请求出错: %s", exc, exc_info=exc)


def serve(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = False):
    """启动 Web 控制台。"""
    cfg = _cfg()
    cfg.logdir.mkdir(parents=True, exist_ok=True)

    srv = QuietHTTPServer((host, port), Handler)
    url = f"http://{host}:{port}/"
    log.info("Web 控制台已启动: %s", url)
    _say(f"\n  yt2bili 控制台已启动 → {url}")
    _say("  按 Ctrl+C 停止\n")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log.info("控制台已停止")
    finally:
        srv.server_close()
