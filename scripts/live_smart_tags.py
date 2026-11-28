"""智能标签实测：拿 YouTube 搜索结果的前 N 条视频跑一遍标签生成。

用法：
    python scripts/live_smart_tags.py                     # 默认炉石前 10 条
    python scripts/live_smart_tags.py "hearthstone" 10
    python scripts/live_smart_tags.py "炉石传说" 10 --desc  # 带上原简介

流程（和生产流水线一致）：
    搜索结果 -> 剔掉频道条目 -> 汉化标题 -> 推荐标签 -> 合并固定标签
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from urllib.parse import quote_plus

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import metainfo, sources  # noqa: E402
from yt2bili.config import Config  # noqa: E402
from yt2bili.filters import is_video_id  # noqa: E402
from yt2bili.llm import LLMRefiner  # noqa: E402

DEFAULT_QUERY = "hearthstone"
DEFAULT_COUNT = 10


def main() -> int:
    query = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_QUERY
    count = int(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_COUNT
    use_desc = "--desc" in sys.argv

    cfg = Config.load()
    llm = LLMRefiner.from_config(cfg)
    if not llm:
        print("❌ 没读到 LLM 配置")
        return 1

    loc = metainfo.MetadataLocalizer.from_config(cfg, llm=llm)
    static_tags = [str(t) for t in (cfg.get("upload.tags", []) or [])]
    tag_count = int(cfg.get("metadata.tag_count", 8) or 8)

    url = (f"https://www.youtube.com/results?search_query={quote_plus(query)}"
           f"&sp={sources.SP_SORT_VIEWS}")
    print(f"🔎 搜索：{query}    模型：{llm.model}    固定标签：{static_tags}\n")

    print("⏳ 抓搜索结果…")
    raw = sources._ytdlp_flat(url, "http://127.0.0.1:7890", max(count * 2, 12))
    videos = [it for it in raw if is_video_id(str(it.get("id") or ""))]
    videos = videos[:count]
    print(f"   共 {len(videos)} 条视频（已剔除频道条目）\n")

    rows = []
    t_all = time.time()
    for i, it in enumerate(videos, 1):
        vid = it.get("id")
        title_en = it.get("title") or ""
        channel = it.get("channel") or it.get("uploader") or ""
        desc = it.get("description") or ""

        t0 = time.time()
        title_zh = loc.localize_title(title_en)
        tags = loc.generate_tags(
            title=title_zh or title_en,
            channel=channel,
            subtitle_text="",
            original_desc=desc if use_desc else "",
            count=tag_count,
        )
        merged = metainfo.sanitize_tags(static_tags + tags, limit=10)
        dt = time.time() - t0

        rows.append((title_en, title_zh, channel, tags, merged, dt))
        print(f"[{i}/{len(videos)}] {title_en[:62]}")
        print(f"    频道 : {channel}")
        print(f"    中文 : {title_zh or '(保留原文)'}")
        print(f"    标签 : {'、'.join(tags) if tags else '(没生成)'}")
        print(f"    最终 : {'、'.join(merged)}")
        print(f"    用时 : {dt:.1f}s\n")

    print("=" * 74)
    print("汇总")
    print("=" * 74)
    all_tags = []
    for _, _, _, tags, _, _ in rows:
        all_tags.extend(tags)
    uniq = []
    for t in all_tags:
        if t not in uniq:
            uniq.append(t)
    print(f"共 {len(rows)} 条视频，标签去重后 {len(uniq)} 个：")
    print("、".join(uniq))
    print(f"\n总耗时 {time.time() - t_all:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
