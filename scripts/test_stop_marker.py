"""守护进程停止标记的单测。

背景：Web 控制台的「停止守护进程」会往 logs/daemon.stop 写一个标记文件，
守护进程读到它就优雅退出。但这个文件**不会被清理**，于是：

    用户手动停一次  ->  标记文件残留
    -> 计划任务 / 看门狗拉起守护进程  ->  一启动就读到标记 -> 立刻退出
    -> 心跳永远是 stopped  ->  看门狗反复重拉  ->  永远不干活

修法：启动时记住标记文件的样子（mtime），之后只认「被改写过」的标记。
不用「比启动时刻新」来比较，因为文件系统时间戳有十几毫秒的量化，
跟 time.time() 直接比会漏判，同一刻度内又会误判。

Usage: python scripts/test_stop_marker.py
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili.daemon import Daemon  # noqa: E402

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


def make_daemon(tmp_logdir: Path) -> Daemon:
    """造一个只用到停止标记逻辑的 Daemon（不碰 state.db / 网络）。"""
    d = Daemon.__new__(Daemon)          # 绕开 __init__ 里的 StateStore 建库
    d.stop_file = tmp_logdir / "daemon.stop"
    d._boot_at = time.time()
    d._known_marker_mtime = d._marker_mtime()
    d._stopped_by_marker = False
    return d


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="yt2bili_stop_"))
    try:
        print("\n[1] 没有标记文件 -> 不该请求停止")
        d = make_daemon(tmp)
        check("无标记时 _stop_requested 为假", d._stop_requested() is False)

        print("\n[2] 历史残留标记（启动前就在）-> 必须忽略")
        d = make_daemon(tmp)
        d.stop_file.write_text("stop", encoding="utf-8")
        old = time.time() - 3600
        os.utime(d.stop_file, (old, old))
        d._known_marker_mtime = d._marker_mtime()   # 启动瞬间就看到了它
        check("旧标记被忽略", d._stop_requested() is False,
              f"标记比启动早 {time.time() - old:.0f} 秒")
        check("旧标记文件仍在（没被偷偷删掉）", d.stop_file.exists())

        print("\n[3] 启动后新写下标记（启动时还没有）-> 必须生效")
        d = make_daemon(tmp)
        d.stop_file.write_text("stop", encoding="utf-8")
        check("新标记被识别", d._stop_requested() is True)

        print("\n[4] 启动后把已有的标记重写一遍 -> 必须生效")
        d = make_daemon(tmp)
        d.stop_file.write_text("stop", encoding="utf-8")
        d._known_marker_mtime = d._marker_mtime()
        check("重写前被忽略", d._stop_requested() is False)
        time.sleep(0.05)
        d.stop_file.write_text("stop again", encoding="utf-8")
        check("重写后被识别", d._stop_requested() is True)

        print("\n[5] 残留标记 + 重写，时间戳被改回更早 -> 仍然算改写过")
        d = make_daemon(tmp)
        d.stop_file.write_text("stop", encoding="utf-8")
        d._known_marker_mtime = d._marker_mtime()
        os.utime(d.stop_file, (d._known_marker_mtime - 10, d._known_marker_mtime - 10))
        check("时间戳被改也识别为新请求", d._stop_requested() is True)

        print("\n[6] 退出时清掉自己用掉的标记 -> 不留给下一轮")
        d = make_daemon(tmp)
        d.stop_file.write_text("stop", encoding="utf-8")
        d._stopped_by_marker = True
        d._clear_stop_marker()
        check("标记已被清理", not d.stop_file.exists())

        print("\n[7] 基线取自 __init__：启动瞬间写的标记不会被吞掉")
        d = make_daemon(tmp)              # 此刻没有标记 -> 基线 None
        d.stop_file.write_text("stop", encoding="utf-8")
        check("启动后立刻写的标记能识别", d._stop_requested() is True)

        print("\n[8] 基线取自 __init__：启动前就有的标记不会被误判")
        d = make_daemon(tmp)
        d.stop_file.write_text("stop", encoding="utf-8")
        d._known_marker_mtime = d._marker_mtime()
        check("启动前就有的标记被忽略", d._stop_requested() is False)

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n结果：{OK} 通过 / {FAIL} 失败\n")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
