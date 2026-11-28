"""元数据瘦身：别把 yt-dlp 的原始 info.json 整个塞进状态库。

⚠ 踩过的坑（2026-10-25）
------------------------
`download()` 以前把 `<video_id>.info.json` **整个**返回成 meta，
状态库原样存下来。而 yt-dlp 的 info.json 里有这么几个巨无霸：

    automatic_captions   1085 万字符 —— 各语言的自动字幕轨清单
    formats               44 万字符 —— 所有可用格式
    thumbnails            4655 字符
    heatmap               7237 字符

结果：**165 条视频记录把 state.db 撑到 331 MB**（正常应该几百 KB）。
而且每次读一条记录都要搬运这 10MB 的 JSON，SQLite 直接变慢。

现在只留真正用得到的字段（见 `KEEP`），其余整个丢掉。
"""
from __future__ import annotations

import json
from typing import Any

# yt-dlp 的原始大字段 —— 一个都不要
_FAT_KEYS: frozenset[str] = frozenset({
    "automatic_captions",   # 各语言字幕轨清单（10MB+）
    "subtitles",            # 同上
    "formats",              # 所有可用格式（400KB+）
    "requested_formats",
    "fragments",
    "heatmap",
    "_format_sort_fields",
    "http_headers",
    "manifest_url",
    "player_url",
    "dash_manifest",
    "hls_manifest",
    "_type",
    "_version",
    "duration_string",
})

# 这些字段要留着（代码里真的在用），写在这里当文档
KEEP = (
    "title", "uploader", "uploader_id", "channel", "channel_id",
    "description", "duration", "language", "upload_date", "timestamp",
    "release_timestamp", "webpage_url", "original_url", "view_count",
    "like_count", "comment_count", "categories", "tags", "extractor",
    "extractor_key", "id", "availability", "is_live", "live_status",
    # 本项目自己塞进去的
    "title_zh", "summary_zh", "smart_tags", "subtitle_engine",
    "subtitle_count", "subtitle_language", "refined_by_llm",
    "section", "discovered_by", "views",
)

# 单字段最大保留长度（简介留 4000 够生成智能简介了）
_MAX_DESC = 4000
# 整条 meta 的上限：超过就把最大的键一个个丢掉
_MAX_TOTAL = 256 * 1024


def slim_meta(info: dict | None) -> dict:
    """把 yt-dlp 的 info.json 裁成只留有用的字段。"""
    if not isinstance(info, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in info.items():
        if k in _FAT_KEYS:
            continue
        if k == "description" and isinstance(v, str):
            v = v[:_MAX_DESC]
        elif k == "thumbnails" and isinstance(v, list):
            # 只留最大的一张
            v = ([max(v, key=lambda t: (t.get("width") or 0) * (t.get("height") or 0))]
                 if v else [])
        out[k] = v

    # 兜底：万一还有没预料到的大字段，按大小逐个丢掉最大的
    if _size(out) > _MAX_TOTAL:
        while out and _size(out) > _MAX_TOTAL:
            biggest = max(out, key=lambda k: _size({k: out[k]}))
            out.pop(biggest, None)
    return out


def _size(d: dict) -> int:
    try:
        return len(json.dumps(d, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        return 0
