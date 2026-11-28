"""磁盘清理：删掉「确定没用了」的东西。

⚠ 原则（2026-10-25）
------------------
只删**确定**没用的，每一类都写清楚为什么能删。
以下一律**不碰**：
  · .venv（Python 环境）
  · dist/（两个 exe：守护进程 + Web 控制台都在用）
  · proxy/*.dat、proxy/*.mmdb（mihomo 分流要用的 geo 数据库）
  · state.db、published.jsonl、config.yaml、credentials.json
  · work/<video_id>/（还在等补传字幕的条目）
  · logs/ 里正在写的正式日志（yt2bili.log / taskdaemon.log / delivery.log …）

用法：
    python scripts\\cleanup_disk.py           # 预演，只报告
    python scripts\\cleanup_disk.py --apply   # 真删
"""
from __future__ import annotations

import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def dir_size(p: Path) -> int:
    if not p.exists():
        return 0
    if p.is_file():
        try:
            return p.stat().st_size
        except OSError:
            return 0
    total = 0
    for f in p.rglob("*"):
        try:
            if f.is_file() and not f.is_symlink():
                total += f.stat().st_size
        except OSError:
            continue
    return total


def human(n: float) -> str:
    for u in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024:
            return f"{n:,.1f} {u}"
        n /= 1024
    return f"{n:,.1f} TB"


# ── 可以删的（每项写清楚为什么）────────────────────────────────────
GROUPS: list[tuple[str, str, list[Path]]] = []


def collect() -> list[tuple[str, str, list[Path]]]:
    out: list[tuple[str, str, list[Path]]] = []

    # 1) PyInstaller 中间产物：下次打包会重新生成
    b = ROOT / "build"
    if b.exists():
        out.append(("打包中间产物 build/", "下次 build_exe.py 会重新生成", [b]))

    # 2) Python 字节码缓存
    pyc = [d for d in ROOT.rglob("__pycache__")
           if ".venv" not in d.parts and "build" not in d.parts and "dist" not in d.parts]
    if pyc:
        out.append(("__pycache__", "Python 会自己重新编译", pyc))

    # 3) work 目录里的调试残留（不是 video_id 命名的条目）
    work = ROOT / "work"
    junk = []
    if work.exists():
        for d in work.iterdir():
            if d.is_file() and d.name != "state.db.bak":
                junk.append(d)
    if junk:
        out.append(("work/ 下的散文件", "调试用的临时 wav 等，不是视频条目", junk))

    # 4) 根目录误创建的空文件
    weird = [ROOT / "1", ROOT / "$null"]
    weird = [w for w in weird if w.exists()]
    if weird:
        out.append(("根目录的误创建文件", "当初手滑 redirection 出来的空文件", weird))

    # 5) logs 里的临时 / 调试日志
    logs = ROOT / "logs"
    tmp_logs: list[Path] = []
    if logs.exists():
        patterns = ("_ui", "_d1", "_d2", "_d3", "_d4", "_f.log", "_t.log", "_t_",
                    "hf_dl", "_disk", "_slimdb", "_bak", "_verify_db", "_dbstat",
                    "_metakeys", "_regression", "official_ids", "bili_login_qr")
        for f in logs.iterdir():
            if not f.is_file():
                continue
            if any(f.name.startswith(p) or f.name == p for p in patterns):
                tmp_logs.append(f)
    if tmp_logs:
        out.append(("logs/ 临时调试日志", "排障时留下的，正式日志不在这份名单里", tmp_logs))

    # 6) 状态库备份（瘦身已验证过，可以扔了）
    baks = [ROOT / "state.db.bak", ROOT / "work" / "state.db.bak"]
    baks = [b for b in baks if b.exists()]
    if baks:
        out.append(("state.db 备份", "瘦身+VACUUM 已验证过 165 条记录完好", baks))

    return out


def main() -> int:
    apply = "--apply" in sys.argv
    groups = collect()

    total = 0
    print("=" * 72)
    print("可清理的内容")
    print("=" * 72)
    for title, why, paths in groups:
        size = sum(dir_size(p) for p in paths)
        total += size
        print(f"\n  {title}   —— {human(size)}")
        print(f"    为什么能删：{why}")
        for p in paths[:12]:
            print(f"      · {p.relative_to(ROOT)}")
        if len(paths) > 12:
            print(f"      · … 还有 {len(paths) - 12} 个")

    print("\n" + "=" * 72)
    print(f"合计可回收：{human(total)}")
    print("=" * 72)

    if not apply:
        print("\n（这是预演，加 --apply 才真的删）")
        return 0

    freed = 0
    for title, _why, paths in groups:
        for p in paths:
            sz = dir_size(p)
            try:
                if p.is_dir():
                    shutil.rmtree(p)
                else:
                    p.unlink()
                freed += sz
                print(f"  已删 {p.relative_to(ROOT)}  ({human(sz)})")
            except Exception as e:  # noqa: BLE001
                print(f"  ❗ 删不掉 {p}: {e}")
    print(f"\n✅ 共回收 {human(freed)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
