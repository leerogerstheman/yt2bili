"""元数据瘦身的测试。

背景：yt-dlp 的 info.json 里有 `automatic_captions` 这种 10MB 级的字段，
原样存进状态库，把 state.db 撑到了 331MB（165 条记录）。
实测一条视频的 automatic_captions 是 1085 万字符。

Usage: python scripts\\test_metaslim.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili.metaslim import slim_meta  # noqa: E402

OK = 0
FAIL = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✅ {label}")
    else:
        FAIL += 1
        print(f"  ❌ {label}  {detail}")


def test_drops_fat() -> None:
    print("\n[1] 大字段要整个丢掉")
    info = {
        "title": "某个视频",
        "channel": "某个UP主",
        "channel_id": "UCxxx",
        "uploader_id": "@someone",
        "duration": 600,
        "language": "en",
        "description": "简介",
        "webpage_url": "https://youtube.com/watch?v=x",
        "view_count": 1234,
        "automatic_captions": {lang: [{"ext": "vtt", "url": "x" * 100}] * 50
                                 for lang in ("en", "ja", "zh-Hans", "de", "fr",
                                              "es", "ru", "ko", "pt", "it")},
        "formats": [{"format_id": str(i), "url": "y" * 200} for i in range(200)],
        "thumbnails": [{"width": 120, "height": 90, "url": "a"},
                       {"width": 1280, "height": 720, "url": "b"}],
        "heatmap": [{"time": 1, "count": 2}] * 500,
        "http_headers": {"User-Agent": "x"},
    }
    out = slim_meta(info)
    check("automatic_captions 没了", "automatic_captions" not in out)
    check("formats 没了", "formats" not in out)
    check("heatmap 没了", "heatmap" not in out)
    check("http_headers 没了", "http_headers" not in out)
    check("title 留着", out.get("title") == "某个视频")
    check("channel 留着", out.get("channel") == "某个UP主")
    check("channel_id 留着", out.get("channel_id") == "UCxxx")
    check("duration 留着", out.get("duration") == 600)
    check("language 留着", out.get("language") == "en")
    check("view_count 留着", out.get("view_count") == 1234)
    check("webpage_url 留着", out.get("webpage_url") == "https://youtube.com/watch?v=x")
    check("thumbnails 只留最大的一张",
          isinstance(out.get("thumbnails"), list) and len(out["thumbnails"]) == 1
          and out["thumbnails"][0].get("url") == "b",
          str(out.get("thumbnails")))


def test_keeps_project_keys() -> None:
    print("\n[2] 本项目自己塞进去的字段要留着")
    out = slim_meta({
        "title": "t", "title_zh": "译名", "summary_zh": "简介",
        "smart_tags": ["炉石", "卡牌"], "section": "守望先锋与炉石",
        "discovered_by": "栏目:守望先锋与炉石", "subtitle_engine": "whisper",
        "subtitle_count": 120, "refined_by_llm": True, "language": "ja",
        "views": 999,
    })
    for k in ("title_zh", "summary_zh", "smart_tags", "section", "discovered_by",
              "subtitle_engine", "subtitle_count", "refined_by_llm", "language",
              "views"):
        check(f"{k} 留着", k in out)


def test_size_guard() -> None:
    print("\n[3] 兜底：没预料到的大字段也不让无限膨胀")
    out = slim_meta({
        "title": "t",
        "weird_huge": "z" * (2 * 1024 * 1024),
        "another_huge": "y" * (2 * 1024 * 1024),
    })
    size = len(json.dumps(out, ensure_ascii=False))
    check(f"整条 meta 控制在 256KB 内（实际 {size}）", size <= 256 * 1024, str(size))
    check("title 还在", out.get("title") == "t")


def test_description_cap() -> None:
    print("\n[4] 简介截断到 4000 字")
    out = slim_meta({"description": "x" * 20000})
    check("简介被截断", len(out["description"]) == 4000, str(len(out["description"])))


def test_edge() -> None:
    print("\n[5] 边界")
    check("None 返回空 dict", slim_meta(None) == {})
    check("非 dict 返回空 dict", slim_meta("不是 dict") == {})
    check("空 dict 返回空 dict", slim_meta({}) == {})


def main() -> int:
    print("=== 元数据瘦身 ===")
    test_drops_fat()
    test_keeps_project_keys()
    test_size_guard()
    test_description_cap()
    test_edge()
    print(f"\n结果：{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
