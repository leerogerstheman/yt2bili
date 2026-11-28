"""python -m yt2bili 入口。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

from yt2bili.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
