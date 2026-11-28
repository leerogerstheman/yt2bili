#!/usr/bin/env python
"""yt2bili 入口：python yt2bili.py <命令>

输出统一走 UTF-8。Windows 上 stdout 被重定向到管道时 Python 会退回用
系统 ANSI 编码（中文系统是 GBK），而终端往往是 UTF-8，中文就会乱码，
所以这里强制 reconfig。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

from yt2bili.cli import main  # noqa: E402
from yt2bili import runtime  # noqa: E402

if __name__ == "__main__":
    # 打包成 exe 后，本地化依赖（torch）不在进程内，转交外部 python 执行
    runtime.ensure_ml_runtime(module="yt2bili")
    sys.exit(main())
