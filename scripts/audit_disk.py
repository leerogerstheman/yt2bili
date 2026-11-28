"""空间盘点：看看 yt2bili 每个目录占了多少，以及哪些是「可以删的」。

只看不删 —— 删什么由 scripts/cleanup_disk.py 决定。
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent


def dir_size(p: Path) -> int:
    total = 0
    if not p.exists():
        return 0
    if p.is_file():
        try:
            return p.stat().st_size
        except OSError:
            return 0
    for f in p.rglob("*"):
        try:
            if f.is_file() and not f.is_symlink():
                total += f.stat().st_size
        except OSError:
            continue
    return total


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:,.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:,.1f} PB"


print("=" * 72)
print(f"项目根：{ROOT}")
print("=" * 72)

total = dir_size(ROOT)
print(f"\n【总计】{human(total)}\n")

print("【一级目录】")
rows = []
for d in sorted(ROOT.iterdir()):
    if d.name in (".venv", ".git"):
        continue
    rows.append((dir_size(d), d))
for size, d in sorted(rows, reverse=True):
    pct = (size / total * 100) if total else 0
    bar = "█" * int(pct / 2)
    print(f"  {human(size):>12}  {pct:5.1f}%  {bar:<30} {d.name}")

print("\n【.venv（Python 环境，不算垃圾）】")
print(f"  {human(dir_size(ROOT / '.venv'))}")

print("\n【work 目录：按条目】")
work = ROOT / "work"
items = []
if work.exists():
    for d in work.iterdir():
        if d.is_dir():
            items.append((dir_size(d), d))
    for size, d in sorted(items, reverse=True):
        print(f"  {human(size):>12}  {d.name}")
print(f"  —— 共 {len(items)} 个条目，{human(sum(s for s, _ in items))}")

print("\n【logs 目录：按文件】")
logs = ROOT / "logs"
if logs.exists():
    for f in sorted(logs.iterdir(), key=lambda x: x.stat().st_size if x.exists() else 0,
                    reverse=True):
        if not f.is_file():
            continue
        st = f.stat()
        age = (time.time() - st.st_mtime) / 86400
        print(f"  {human(st.st_size):>12}  {age:6.1f} 天前  {f.name}")

print("\n【dist / build（打包产物）】")
for name in ("dist", "build"):
    p = ROOT / name
    if p.exists():
        for d in sorted(p.iterdir()):
            if d.is_dir():
                print(f"  {human(dir_size(d)):>12}  {name}/{d.name}")
            else:
                print(f"  {human(d.stat().st_size):>12}  {name}/{d.name}")

print("\n【__pycache__ 汇总】")
pyc = 0
n = 0
for d in ROOT.rglob("__pycache__"):
    if ".venv" in d.parts or "build" in d.parts or "dist" in d.parts:
        continue
    pyc += dir_size(d)
    n += 1
print(f"  {n} 个目录，{human(pyc)}")

print("\n【根目录零散文件】")
for f in sorted(ROOT.iterdir()):
    if f.is_file():
        st = f.stat()
        age = (time.time() - st.st_mtime) / 86400
        print(f"  {human(st.st_size):>12}  {age:6.1f} 天前  {f.name}")

print("\n【D 盘总览】")
try:
    usage = os.statvfs("D:\\") if os.name != "nt" else None
except Exception:  # noqa: BLE001
    usage = None
if usage is None:
    import shutil
    du = shutil.disk_usage("F:\\")
    print(f"  已用 {human(du.used)}  剩余 {human(du.free)}  总 {human(du.total)}")
