"""download.run_cmd 的超时与「连子孙一起杀」测试。

背景（2026-10-25 真实事故）：
一个视频在 CDN 上卡住，yt-dlp 挂死不退；
`subprocess.run(capture_output=True, timeout=...)` 超时后只杀**直接子进程**，
孙子进程仍持有 stdout 管道 → communicate() 永远等不到 EOF → 守护进程被拖死 32 分钟。

所以 run_cmd 必须做到：
  1. 超时后抛 TimeoutExpired
  2. 超时后**孙子进程也不剩**（不能留孤儿）
  3. 正常退出时 stdout/stderr 照常拿得到
  4. 超时后父进程不会卡在 communicate() 上

Usage: python scripts\\test_run_cmd.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili.download import run_cmd  # noqa: E402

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


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def main() -> int:
    print("=== run_cmd 超时与进程树 ===\n")

    print("[1] 正常执行：能拿到 stdout / stderr")
    py = sys.executable
    r = run_cmd([py, "-c", "import sys; print('OUT'); print('ERR', file=sys.stderr)"],
                timeout=30)
    check("退出码 0", r.returncode == 0, str(r.returncode))
    check("stdout 拿到了", "OUT" in (r.stdout or ""), repr((r.stdout or "")[:40]))
    check("stderr 拿到了", "ERR" in (r.stderr or ""), repr((r.stderr or "")[:40]))

    print("\n[2] 非零退出码也要如实返回")
    r = run_cmd([py, "-c", "import sys; sys.exit(3)"], timeout=30)
    check("退出码是 3", r.returncode == 3, str(r.returncode))

    print("\n[3] 超时：抛 TimeoutExpired，而且不卡住")
    t0 = time.time()
    raised = False
    try:
        run_cmd([py, "-c", "import time; time.sleep(120)"], timeout=3)
    except subprocess.TimeoutExpired:
        raised = True
    except Exception as e:  # noqa: BLE001
        print(f"     意外异常: {type(e).__name__}: {e}")
    dt = time.time() - t0
    check("抛了 TimeoutExpired", raised)
    check("没有卡住（<15 秒返回）", dt < 15, f"{dt:.1f}s")

    print("\n[4] 超时后孙子进程也不能留（这是事故的根因）")
    # 子进程再拉一个孙子，祖孙都 sleep
    code = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(120)\n"
    )
    t0 = time.time()
    grandchild_pid = None
    try:
        run_cmd([py, "-c", code], timeout=4)
    except subprocess.TimeoutExpired:
        pass
    dt = time.time() - t0
    # run_cmd 的输出拿不到了（超时会抛），所以用另一种方式拿孙子 pid：
    # 跑一次不超时但很快退出的版本，把 pid 写到临时文件
    marker = Path(os.environ.get("TEMP", ".")) / f"yt2bili_gc_{os.getpid()}.txt"
    if marker.exists():
        marker.unlink()
    code2 = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "open(r'%s', 'w').write(str(child.pid))\n"
        "time.sleep(120)\n"
    ) % marker
    try:
        run_cmd([py, "-c", code2], timeout=4)
    except subprocess.TimeoutExpired:
        pass
    time.sleep(1.5)
    if marker.exists():
        grandchild_pid = int(marker.read_text().strip())
        marker.unlink()
    check("拿到孙子的 pid", grandchild_pid is not None, str(grandchild_pid))
    if grandchild_pid:
        still = alive(grandchild_pid)
        check("孙子进程被一起干掉了（没留孤儿）", not still,
              f"pid {grandchild_pid} {'还活着' if still else '已清理'}")
        if still:
            try:
                subprocess.run(["taskkill", "/PID", str(grandchild_pid), "/T", "/F"],
                               capture_output=True, timeout=20)
            except Exception:  # noqa: BLE001
                pass

    print(f"\n结果：{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
