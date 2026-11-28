"""守护进程独立入口：python -m yt2bili.daemon_cli

Web 控制台用它拉起后台守护进程。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main() -> int:
    ap = argparse.ArgumentParser(prog="yt2bili-daemon")
    ap.add_argument("-c", "--config", default=None)
    ap.add_argument("--interval", type=int, default=30, help="每轮间隔分钟数")
    ap.add_argument("--limit", type=int, help="每轮最多处理几条")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--min-free-gb", type=float, default=5.0)
    ap.add_argument("--workers", type=int, default=0,
                    help="并行处理几个视频（0 = 读配置 daemon.workers）")
    ap.add_argument("--max-hours", type=float, default=0.0,
                    help="连续运行多少小时后自动退出（0 = 不限）")
    args = ap.parse_args()

    # 复用 cli 里的实现，避免两个入口的参数逻辑跑偏
    from yt2bili.cli import cmd_daemon

    return cmd_daemon(args)


if __name__ == "__main__":
    raise SystemExit(main())
