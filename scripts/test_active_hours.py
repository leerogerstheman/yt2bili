"""「一键全停/全启」和「运作时段」的测试。

两个功能：
  1. daemon.active_hours —— 整条流水线只在指定时段工作
  2. Web 上一键全停 / 全启（守护进程 + 代理 + 计划任务）

Usage: python scripts\\test_active_hours.py
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import ratelimit  # noqa: E402
from yt2bili.config import Config  # noqa: E402
from yt2bili.daemon import Daemon  # noqa: E402
from yt2bili.web import server  # noqa: E402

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


def test_windows() -> None:
    print("\n[1] 时段解析（复用投稿时段那套）")
    w = ratelimit.parse_windows("03:00-06:00")
    check("解析出 1 个窗口", w is not None and len(w) == 1, str(w))
    check("03:00 在窗口内", ratelimit.in_windows(3.0, w))
    check("02:59 不在窗口内", not ratelimit.in_windows(2.98, w))
    check("05:59 在窗口内", ratelimit.in_windows(5.98, w))
    check("06:00 不在窗口内（结束是开区间）", not ratelimit.in_windows(6.0, w))
    check("12:00 不在窗口内", not ratelimit.in_windows(12.0, w))

    w2 = ratelimit.parse_windows("23:00-02:00")
    check("跨零点拆成两段", w2 is not None and len(w2) == 2, str(w2))
    check("跨零点：23:30 在窗口内", ratelimit.in_windows(23.5, w2))
    check("跨零点：01:00 在窗口内", ratelimit.in_windows(1.0, w2))
    check("跨零点：12:00 不在窗口内", not ratelimit.in_windows(12.0, w2))

    check("空 = 不限制", ratelimit.parse_windows("") is None)
    check("不限时永远为真", ratelimit.in_windows(3.0, None))


def test_active_window() -> None:
    print("\n[2] 守护进程的运作时段判断")
    with tempfile.TemporaryDirectory(prefix="yt2bili_hours_") as td:
        cfg = Config.load(overrides={
            "state.db": str(Path(td) / "s.db"),
            "logdir": str(Path(td) / "logs"),
            # ⚠ 必须显式清空：全局 config.yaml 里现在配了真实的运作时段
            #    （2026-10-26 用户定的 04:00-12:00），不覆盖的话
            #    「没配时段就是全天可跑」这条断言会被真实配置带偏。
            "daemon.active_hours": "",
        })
        d = Daemon(cfg)
        d.state.close()

        # 没配 = 全天
        ok, why = d._active_window()
        check("没配时段就是全天可跑", ok is True, why)

        # 配一个肯定不在里面的窗口（按当前时间倒推）
        now = time.localtime()
        spec = ""
        for h in range(24):
            cand = f"{h:02d}:00-{(h + 1) % 24:02d}:00"
            if h == (now.tm_hour - 1) % 24:
                continue
            if not ratelimit.in_windows(now.tm_hour + now.tm_min / 60.0,
                                         ratelimit.parse_windows(cand)):
                spec = cand
                break
        cfg2 = Config.load(overrides={
            "state.db": str(Path(td) / "s2.db"),
            "logdir": str(Path(td) / "logs2"),
            "daemon.active_hours": spec,
        })
        d2 = Daemon(cfg2)
        d2.state.close()
        ok, why = d2._active_window()
        check(f"当前时刻不在 {spec} → 不许跑", ok is False, why)
        check("原因里带上了时段", spec.split("-")[0] in why, why)

        # 覆盖当前时刻的窗口 → 允许跑
        h = now.tm_hour
        spec2 = f"{h:02d}:00-{(h + 1) % 24:02d}:00"
        cfg3 = Config.load(overrides={
            "state.db": str(Path(td) / "s3.db"),
            "logdir": str(Path(td) / "logs3"),
            "daemon.active_hours": spec2,
        })
        d3 = Daemon(cfg3)
        d3.state.close()
        ok, why = d3._active_window()
        check(f"当前时刻在 {spec2} → 允许跑", ok is True, why)


def test_stop_all() -> None:
    print("\n[3] 一键全停 / 全启")
    with tempfile.TemporaryDirectory(prefix="yt2bili_stopall_") as td:
        cfg = Config.load(overrides={
            "state.db": str(Path(td) / "s.db"),
            "logdir": str(Path(td) / "logs"),
            "proxy.workdir": str(Path(td) / "proxy"),
        })
        # 计划任务名可配（测试时不真动系统任务，用假的名字）
        old_daemon, old_wd = server.TASK_DAEMON, server.TASK_WATCHDOG
        calls: list[tuple[str, bool]] = []

        def fake_task_set(name, enable):
            calls.append((name, enable))
            return True, f"{name}: {'已启用' if enable else '已禁用'}"

        server.TASK_DAEMON = "test-daemon"
        server.TASK_WATCHDOG = "test-watchdog"
        server._task_set = fake_task_set
        # 别在测试里真的拉起守护进程
        server._daemon_start = lambda cfg: {"ok": True, "detail": "（测试桩）"}
        try:
            r = server._daemon_stop_all(cfg)
            check("全停返回了步骤清单", isinstance(r.get("steps"), list) and r["steps"],
                  str(r.get("steps")))
            check("计划任务被禁用了",
                  ("test-daemon", False) in calls and ("test-watchdog", False) in calls,
                  str(calls))
            check("代理也被停了（步骤里有代理）",
                  any("代理" in s for s in r["steps"]), str(r["steps"]))
            check("写了停止标记", (Path(td) / "logs" / "daemon.stop").exists())

            calls.clear()
            r2 = server._daemon_start_all(cfg)
            check("全启返回了步骤清单", isinstance(r2.get("steps"), list) and r2["steps"],
                  str(r2.get("steps")))
            check("计划任务被启用了",
                  ("test-daemon", True) in calls and ("test-watchdog", True) in calls,
                  str(calls))
            check("停止标记被清掉了",
                  not (Path(td) / "logs" / "daemon.stop").exists())
        finally:
            server.TASK_DAEMON, server.TASK_WATCHDOG = old_daemon, old_wd


def test_window_in_status() -> None:
    print("\n[4] 状态接口带运作时段信息")
    with tempfile.TemporaryDirectory(prefix="yt2bili_win_") as td:
        cfg = Config.load(overrides={
            "state.db": str(Path(td) / "s.db"),
            "logdir": str(Path(td) / "logs"),
            "daemon.active_hours": "03:00-06:00",
        })
        w = server._active_window_now(cfg)
        check("返回了时段规格", w.get("spec") == "03:00-06:00", str(w))
        check("返回了是否在窗口内", isinstance(w.get("in_window"), bool))
        check("显示了时段文本", "03:00" in (w.get("text") or ""), str(w.get("text")))

        cfg2 = Config.load(overrides={
            "state.db": str(Path(td) / "s2.db"),
            "logdir": str(Path(td) / "logs2"),
            "daemon.active_hours": "",      # 同上：显式清空，别受真实配置影响
        })
        w2 = server._active_window_now(cfg2)
        check("没配就是不限", w2.get("spec") == "" and w2.get("in_window") is True, str(w2))


def test_ml_ready_no_torch() -> None:
    print("\n[5] 状态接口的 ml_ready 检测不能真 import torch")
    import sys

    from yt2bili.web import server

    # 这个函数在状态接口里被调用，前端每次刷新面板都走一遍。
    # 真 import torch 会把 150MB+ 拽进常驻内存（实测 46MB → 198MB）。
    ok = server._ml_ready()
    check("返回 True（torch 装了）", ok is True, str(ok))
    check("没有把 torch 拽进 sys.modules", "torch" not in sys.modules,
          "torch 已被载入")
    check("有缓存（不会每次都扫 sys.path）",
          hasattr(server._ml_ready, "cache_clear"))


def main() -> int:
    print("=== 运作时段 / 一键全停 ===")
    test_windows()
    test_active_window()
    test_stop_all()
    test_window_in_status()
    test_ml_ready_no_torch()
    print(f"\n结果：{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
