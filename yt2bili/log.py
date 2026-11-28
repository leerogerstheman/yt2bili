"""日志：控制台 + 单文件滚动。

setup() 配置的是 root logger，所以任何 get_logger("xxx") 拿到的子 logger
都会继承到同样的 handler —— 否则用独立 logger 名字的模块（daemon/web）
日志会直接丢掉。
"""
from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

_CONFIGURED = False


def setup(logdir: str | Path, name: str = "yt2bili", level: int = logging.INFO) -> logging.Logger:
    """配置根 logger，返回名为 name 的子 logger。"""
    global _CONFIGURED
    logdir = Path(logdir)
    logdir.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    if not _CONFIGURED:
        root.setLevel(level)
        # 日期必须带上：日志是追加的同一个文件，会横跨好几天。
        # 只有时分秒的话，隔天看日志根本分不清是哪天的条目 ——
        # 按时间戳筛日志会捞出前几天的记录，分析结论直接错掉。
        fmt = logging.Formatter(
            "%(asctime)s [%(levelname)-7s] %(name)s: %(message)s",
            datefmt="%m-%d %H:%M:%S"
        )
        # 打包成无控制台窗口的 exe 时 stdout 可能是 None
        if sys.stdout is not None:
            console = logging.StreamHandler(sys.stdout)
            console.setFormatter(fmt)
            root.addHandler(console)

        fh = RotatingFileHandler(
            logdir / "yt2bili.log", maxBytes=8 * 1024 * 1024, backupCount=3,
            encoding="utf-8",
        )
        fh.setFormatter(fmt)
        root.addHandler(fh)
        _CONFIGURED = True

    return logging.getLogger(name)


def get(name: str = "yt2bili") -> logging.Logger:
    return logging.getLogger(name)
