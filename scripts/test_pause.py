"""一键暂停 / 恢复的回归测试。

暂停 ≠ 停止：
  · 停止 = 进程退出，靠 daemon.stop 标记
  · 暂停 = 进程还活着，只是不再接新活，靠 daemon.pause 标记
正在处理的那条视频会做完（已经下好的几 GB 不能白扔），
之后队列原地不动，等着点恢复。

跨进程通信靠标记文件：Web 控制台是另一个进程，发不了信号
（Windows 上 os.kill 是硬杀），只能靠文件。

Usage: python scripts/test_pause.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili.config import Config  # noqa: E402
from yt2bili.daemon import Daemon  # noqa: E402
from yt2bili.state import StateStore  # noqa: E402

OK = 0
FAIL = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✅ {label}" + (f"  {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  ❌ {label}  {detail}")


def _mk_cfg(tmp: Path) -> Config:
    return Config.load(overrides={
        "logdir": str(tmp / "logs"),
        "state.db": str(tmp / "state.db"),
        "workdir": str(tmp / "work"),
    })


def test_marker_semantics(tmp: Path) -> None:
    print("\n[1] 标记文件：存在 = 暂停，删掉 = 恢复")
    cfg = _mk_cfg(tmp)
    d = Daemon(cfg)
    check("一开始没有暂停标记", not d._pause_requested())
    check("一开始不是暂停状态", not d.is_paused())

    d.pause_file.parent.mkdir(parents=True, exist_ok=True)
    d.pause_file.write_text("pause", encoding="utf-8")
    check("标记在 -> 要暂停", d._pause_requested())
    check("同步后进入暂停", d._sync_pause() is True)
    check("对外也报告暂停", d.is_paused())

    d.pause_file.unlink()
    check("标记删了 -> 不再暂停", not d._pause_requested())
    check("同步后恢复", d._sync_pause() is False)
    check("对外也报告已恢复", not d.is_paused())


def test_run_once_skips_when_paused(tmp: Path) -> None:
    print("\n[2] 暂停时 run_once 直接返回，不做发现也不接新活")
    cfg = _mk_cfg(tmp)
    d = Daemon(cfg)
    called = []
    d.check_disk = lambda: called.append("disk") or True
    d.check_proxy = lambda: called.append("proxy") or "node"
    d.check_login = lambda: called.append("login") or True
    d.discover = lambda **kw: called.append("discover") or []
    d.process_queue = lambda **kw: called.append("process") or (0, 0)

    d.pause_file.parent.mkdir(parents=True, exist_ok=True)
    d.pause_file.write_text("pause", encoding="utf-8")
    res = d.run_once()
    check("返回「已暂停」", res.get("reason") == "已暂停", str(res.get("reason")))
    check("体检/发现/处理一个都没跑", not called, str(called))
    check("心跳状态是 paused", d._hb_state == "paused", d._hb_state)


def test_queue_stops_when_paused(tmp: Path) -> None:
    print("\n[3] 队列处理到一半收到暂停：立刻停下，剩下的不碰")
    cfg = _mk_cfg(tmp)
    db = tmp / "q.db"
    st = StateStore(str(db))
    for i in range(4):
        st.upsert_video(f"v{i}", status="discovered", title=f"v{i}")
    st.close()

    d = Daemon(cfg)
    d.state = StateStore(str(db))
    order: list[str] = []

    class _FakePipe:
        def __init__(self, *a, **k):
            pass

        def section_has_room(self, rec):
            # 栏目配额：假的管线一律放行
            return True

        def process(self, vid, proxy=None, job_key=None):
            order.append(vid)
            return True

    import yt2bili.pipeline as pl
    orig = pl.Pipeline
    pl.Pipeline = _FakePipe
    try:
        # 一条都没处理就收到暂停
        d._paused.set()
        d.process_queue(proxy=None)
        check("暂停时一条都不处理", not order, str(order))
    finally:
        pl.Pipeline = orig
    st2 = StateStore(str(db))
    st2.close()
    d.state.close()


def test_web_api(tmp: Path) -> None:
    print("\n[4] Web 控制台的暂停 / 恢复接口")
    from yt2bili.web import server as ws

    cfg = _mk_cfg(tmp)
    pf = Path(cfg.logdir) / "daemon.pause"

    r = ws._daemon_pause(cfg)
    check("暂停接口返回 ok", r.get("ok") is True, str(r)[:80])
    check("暂停标记写出来了", pf.exists())
    check("状态里报告 paused", ws._daemon_status(cfg).get("paused") is True)

    r = ws._daemon_resume(cfg)
    check("恢复接口返回 ok", r.get("ok") is True, str(r)[:80])
    check("暂停标记删掉了", not pf.exists())
    check("状态里不再报 paused", ws._daemon_status(cfg).get("paused") is False)


def test_cli_subcommands() -> None:
    print("\n[5] CLI 也有 pause / resume")
    from yt2bili import cli

    p = cli.build_parser()
    for name in ("pause", "resume"):
        args = p.parse_args([name])
        check(f"{name} 子命令可用", callable(getattr(args, "func", None)),
              str(getattr(args, "func", None)))


def main() -> int:
    print("=== 一键暂停 / 恢复 ===")
    with tempfile.TemporaryDirectory(prefix="yt2bili_pause_") as td:
        tmp = Path(td)
        test_marker_semantics(tmp)
        test_run_once_skips_when_paused(tmp)
        test_queue_stops_when_paused(tmp)
        test_web_api(tmp)
    test_cli_subcommands()
    print(f"\n结果：{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
