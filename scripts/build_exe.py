"""打包 exe。

Usage:
    python scripts/build_exe.py            # 打包（会先清 dist/build）
    python scripts/build_exe.py --clean    # 只清理
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "yt2bili.spec"
DIST = ROOT / "dist"
BUILD = ROOT / "build"


def clean() -> None:
    for p in (DIST, BUILD):
        if p.exists():
            print(f"清理 {p}")
            shutil.rmtree(p, ignore_errors=True)


def main() -> int:
    if "--clean" in sys.argv:
        clean()
        return 0

    clean()
    specs = [("yt2bili", ROOT / "yt2bili.spec"),
             ("yt2bili-ui", ROOT / "yt2bili-ui.spec")]
    for label, spec in specs:
        print(f"\n=== 打包 {label} ===")
        t0 = time.time()
        cmd = [
            sys.executable, "-m", "PyInstaller",
            str(spec),
            "--noconfirm",
            "--clean",
            "--log-level", "WARN",
        ]
        r = subprocess.run(cmd, cwd=str(ROOT))
        if r.returncode != 0:
            print(f"打包 {label} 失败")
            return r.returncode
        print(f"{label} 完成，耗时 {time.time()-t0:.0f}s")

    print("\n产物：")
    for label in ("yt2bili", "yt2bili-ui"):
        p = DIST / label / f"{label}.exe"
        if p.exists():
            print(f"  {p}  ({p.stat().st_size/1024/1024:.1f} MB)")
    print("\n注意：exe 依赖外部 Python 环境的 torch/transformers，")
    print("     首次运行会自动找到 F:\\yt2bili\\.venv 或 D:\\Python312。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
