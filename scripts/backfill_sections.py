"""一次性迁移：给栏目功能上线前发现的视频补上栏目。

栏目功能上线前，队列里的视频是靠「关键词源」找到的，没有栏目归属。
它们会照常投递，但**不计入任何栏目的每日配额**，等于白占 B 站的滚动额度。

这里按标题匹配各栏目的查询词来归类：
  · 命中某个栏目的查询词 → 归到那个栏目
  · 都命中不了 → 归到「热点」（本来就是泛热点的内容）

用法：python scripts\backfill_sections.py [--dry]
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import sections  # noqa: E402
from yt2bili.config import Config  # noqa: E402
from yt2bili.state import StateStore  # noqa: E402

DRY = "--dry" in sys.argv
DEFAULT_SECTION = "热点"


def main() -> int:
    cfg = Config.load()
    rules = sections.load_rules(cfg)
    if not rules:
        print("没启用栏目，没什么可迁的")
        return 0
    st = StateStore(cfg.db_path)
    changed = 0
    for rec in st.list_videos(["discovered"]):
        if sections.section_of(rec):
            continue
        title = rec.title or ""
        hit = None
        for r in rules:
            q = sections.match_query(title, None, r["queries"])
            if q:
                hit = r["name"]
                break
        sec = hit or DEFAULT_SECTION
        mark = "命中" if hit else "兜底"
        print(f"  {rec.video_id}  [{mark}-> {sec}]  {title[:50]}")
        if not DRY:
            meta = dict(rec.meta or {})
            meta["section"] = sec
            st.upsert_video(rec.video_id, meta=meta)
        changed += 1
    st.close()
    print(f"\n{'（试运行）' if DRY else ''}共处理 {changed} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
