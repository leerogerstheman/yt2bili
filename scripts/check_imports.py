"""导入与集成自检。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

MODULES = [
    "yt2bili.config", "yt2bili.log", "yt2bili.state", "yt2bili.proxy",
    "yt2bili.sources", "yt2bili.download", "yt2bili.localize",
    "yt2bili.translator", "yt2bili.llm", "yt2bili.upload",
    "yt2bili.cleanup", "yt2bili.pipeline", "yt2bili.progress",
    "yt2bili.wbi", "yt2bili.runtime", "yt2bili.web.server",
    "yt2bili.daemon", "yt2bili.daemon_cli",
    "yt2bili.cli", "yt2bili.ui_main",
    "yt2bili.filters", "yt2bili.metainfo", "yt2bili.intent", "yt2bili.collections",
]


def main() -> int:
    import ast
    import importlib

    bad = 0
    for m in MODULES:
        try:
            importlib.import_module(m)
            print(f"  ✅ {m}")
        except Exception as e:  # noqa: BLE001
            bad += 1
            print(f"  ❌ {m}: {type(e).__name__}: {e}")
    print(f"\n{len(MODULES)-bad}/{len(MODULES)} 个模块导入正常")

    # ── 静态检查：用了标准库却忘了 import ──
    # 这类错只在运行到那行时才炸（NameError），
    # 之前 llm.py 就在重试路径里用了 time 却没 import，
    # LLM 一报错整条视频就崩了。
    print("\n静态检查（未导入却使用了的名字）：")
    root = Path(__file__).resolve().parent.parent
    pkg = root / "yt2bili"
    suspects = {
        "time", "json", "os", "re", "sys", "threading", "subprocess", "shutil",
        "base64", "mimetypes", "functools", "random", "hashlib", "sqlite3",
        "urllib", "requests", "traceback", "unicodedata", "datetime", "copy",
    }
    name_errors = 0
    for path in sorted(pkg.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except Exception as e:  # noqa: BLE001
            print(f"  ❌ {path.relative_to(root)} 解析失败: {e}")
            name_errors += 1
            continue
        imported: set[str] = set()
        used: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    imported.add((a.asname or a.name).split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                for a in node.names:
                    imported.add(a.asname or a.name)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                used.add(node.id)
        # 模块内自己定义的名字
        defined = {n.name for n in ast.walk(tree)
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
        defined |= {t.id for n in ast.walk(tree) if isinstance(n, ast.Assign)
                    for t in n.targets if isinstance(t, ast.Name)}
        missing = (used & suspects) - imported - defined
        if missing:
            name_errors += 1
            print(f"  ❌ {path.relative_to(root)} 用了没 import: {sorted(missing)}")
    if not name_errors:
        print("  ✅ 没有「用了没 import」的名字")
    bad += name_errors

    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
