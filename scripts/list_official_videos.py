"""列出已投稿里被判为「官方频道 / 官方物料」的稿件。

用途：这些稿是版权投诉的主要来源（B 站的删稿接口从本机调不通，只能手动删）。
跑一次就知道该在创作中心删哪几条。

用法：python scripts\\list_official_videos.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import official  # noqa: E402

MANIFEST = Path("published.jsonl")


def main() -> int:
    if not MANIFEST.exists():
        print(f"找不到 {MANIFEST}")
        return 1

    rows: list[dict] = []
    for line in MANIFEST.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:  # noqa: BLE001
            continue

    hits = []
    for r in rows:
        ch = str(r.get("channel") or "")
        title = str(r.get("title") or "")
        reason = official.is_official(channel_name=ch, title=title)
        if reason:
            hits.append((str(r.get("bvid") or ""), ch, title, reason,
                         str(r.get("source_url") or "")))

    # 同一个 bvid 可能出现多次（历史重投），去重
    seen: dict[str, tuple] = {}
    for h in hits:
        seen.setdefault(h[0], h)

    print(f"已投稿 {len(rows)} 条，其中判为官方内容的有 {len(seen)} 条：\n")
    for i, (bvid, ch, title, reason, url) in enumerate(seen.values(), 1):
        print(f"[{i:2}] {bvid}  频道：{ch}")
        print(f"     标题：{title[:64]}")
        print(f"     原因：{reason}")
        print(f"     源：{url}")
        print(f"     删稿：https://member.bilibili.com/platform/upload-manager/frame")
        print()

    print("=" * 60)
    print("B 站的删稿接口从本机调不通（全部 404），")
    print("请到创作中心的「稿件管理」里手动删上面这几条。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
