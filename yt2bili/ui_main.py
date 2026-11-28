"""yt2bili 控制台版入口（打包成无黑框窗口的 exe）。

启动本地 Web 服务并自动打开浏览器；关掉浏览器页面不会停服务，
需要停服务就关掉这个进程。
"""
from __future__ import annotations

import os
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path

# 作为脚本直接运行时，包的父目录不在 sys.path 里
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ERROR_LOG = Path(r"F:\yt2bili\logs\yt2bili-ui.error.log")


def _fix_stdio() -> None:
    """打包成 windowed exe 后 stdout/stderr 是 None，
    print() 会直接抛 AttributeError 把进程干掉，所以先接到 devnull。"""
    if sys.stdout is None:
        try:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        except Exception:
            pass
    if sys.stderr is None:
        try:
            sys.stderr = open(os.devnull, "w", encoding="utf-8")
        except Exception:
            pass
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


def _dump_error(exc: BaseException) -> None:
    """启动失败也要留下痕迹，否则无黑框窗口里什么都看不到。"""
    try:
        ERROR_LOG.parent.mkdir(parents=True, exist_ok=True)
        with ERROR_LOG.open("a", encoding="utf-8") as f:
            f.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
            f.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    _fix_stdio()

    from yt2bili import runtime

    runtime.ensure_ml_runtime(module="yt2bili.ui_main")

    from yt2bili import log
    from yt2bili.config import Config

    try:
        log.setup(Config.load().logdir, name="yt2bili-ui")
    except Exception:  # noqa: BLE001
        pass

    from yt2bili.web.server import serve

    host = "127.0.0.1"
    port = 8765
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == "--port" and i + 1 < len(argv):
            try:
                port = int(argv[i + 1])
            except ValueError:
                pass
        elif a == "--host" and i + 1 < len(argv):
            host = argv[i + 1]
    open_browser = "--no-open" not in argv

    def launcher():
        time.sleep(0.8)
        try:
            webbrowser.open(f"http://{host}:{port}/")
        except Exception:  # noqa: BLE001
            pass

    if open_browser:
        threading.Thread(target=launcher, daemon=True).start()

    serve(host=host, port=port, open_browser=False)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001
        _dump_error(exc)
        raise
