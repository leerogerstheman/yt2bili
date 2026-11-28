"""内容规避规则（创作者 / 特别话题）的单测。

覆盖：
  · 归一化（全角/半角、大小写、多余空白、零宽字符）
  · 创作者黑名单：频道 ID、@handle、频道名关键字
  · 特别话题黑名单：标题、简介、正则
  · 规则读取的容错（逗号分隔字符串、非法正则）
  · 发现阶段：频道条目剔除、创作者/话题拦截
  · 处理阶段：兜底拦截（不下载就拦下）

Usage: python scripts/test_filters.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import sources  # noqa: E402
from yt2bili.filters import ContentFilter, is_video_id  # noqa: E402

OK = 0
FAIL = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✅ {label}" + (f"  {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  ❌ {label}  {detail}")


def make_filter(**rules) -> ContentFilter:
    return ContentFilter({"filters": rules})


def main() -> int:
    print("\n[1] 空规则 -> 不生效")
    f = make_filter()
    check("默认开着官方排除 -> active 为真", f.active is True)
    f = make_filter(block_official_channels=False)
    check("关掉官方排除后 active 为假", f.active is False)
    check("check 返回 None", f.check(title="随便什么视频") is None)

    print("\n[2] 频道 ID 精确匹配")
    f = make_filter(blocked_channels=["UCAfjft9lL5fMFf6PEUfksPg"])
    check("命中同一个频道",
          f.check(channel_id="UCAfjft9lL5fMFf6PEUfksPg") is not None)
    check("大小写不同也命中",
          f.check(channel_id="ucafjft9lL5fMFf6PEUfksPg") is not None)
    check("别的频道不命中",
          f.check(channel_id="UCT1YrR_CLpwosODYagzhm7Q") is None)

    print("\n[3] @handle 匹配")
    f = make_filter(blocked_channels=["@zhongwenze"])
    check("命中 handle",
          f.check(uploader_id="@zhongwenze", channel_name="钟文泽") is not None)
    check("大小写不敏感",
          f.check(uploader_id="@ZhongWenZe") is not None)
    check("别的 handle 不命中", f.check(uploader_id="@someone") is None)

    print("\n[4] 频道名 / 创作者关键字")
    f = make_filter(blocked_channels=["三人行数码评测"])
    check("频道名包含则命中",
          f.check(channel_name="三人行数码评测") is not None)
    check("名字不同不命中",
          f.check(channel_name="小白评测") is None)

    f = make_filter(blocked_creators=["钟文泽"])
    check("创作者关键字命中",
          f.check(channel_name="钟文泽") is not None)
    check("创作者关键字不误伤",
          f.check(channel_name="钟文泽的其他频道") is not None)
    check("无关创作者不命中",
          f.check(channel_name="极客湾") is None)

    print("\n[5] 特别话题：标题")
    f = make_filter(blocked_topics=["sponsored", "广告"])
    check("英文标题命中",
          f.check(title="This video is Sponsored by X") is not None)
    check("中文标题命中",
          f.check(title="【广告】某手机开箱") is not None)
    check("无关标题不命中",
          f.check(title="iPhone 深度评测") is None)

    print("\n[6] 特别话题：简介")
    f = make_filter(blocked_descriptions=["affiliate link"])
    check("简介命中",
          f.check(title="正常标题", description="Use my AFFILIATE LINK") is not None)
    check("简介没命中",
          f.check(title="正常标题", description="普通简介") is None)

    print("\n[7] 归一化：全角 / 大小写 / 空白 / 零宽")
    f = make_filter(blocked_topics=["AI 工具"])
    check("全角「ＡＩ 工具」被命中",
          f.check(title="今天聊聊 ＡＩ 工具") is not None)
    check("半角也命中", f.check(title="今天聊聊 AI 工具") is not None)
    f2 = make_filter(blocked_topics=["ai  工具"])
    check("规则里多个空格照样命中", f2.check(title="AI 工具") is not None)
    f3 = make_filter(blocked_topics=["评测"])
    check("标题里的零宽字符不挡匹配",
          f3.check(title="深度\u200b评测") is not None)

    print("\n[8] 正则")
    f = make_filter(blocked_patterns=[r"patreon|赞助"])
    check("正则命中标题", f.check(title="Support me on Patreon") is not None)
    check("正则命中简介",
          f.check(title="正常标题", description="本文由赞助商提供") is not None)
    check("正则不命中", f.check(title="正常标题") is None)

    print("\n[9] 规则读取的容错")
    f = make_filter(blocked_topics="广告,恰饭，赞助")
    check("逗号分隔的字符串能读成多条",
          f.check(title="恰饭视频") is not None and f.check(title="广告视频") is not None)
    f = make_filter(blocked_patterns=["[unclosed"], block_official_channels=False)
    check("非法正则被忽略且不崩", f.active is False)
    check("非法正则不会误伤", f.check(title="任何标题") is None)

    print("\n[10] 视频 ID 判定（区分搜索结果里的频道条目）")
    check("11 位视频 ID 是视频", is_video_id("aPSbZbOzB4s") is True)
    check("UC 开头的频道 ID 不是视频", is_video_id("UCAfjft9lL5fMFf6PEUfksPg") is False)
    check("空串不是视频", is_video_id("") is False)

    print("\n[11] 发现阶段：关键词源剔除频道条目 + 拦截黑名单创作者")
    fake_raw = [
        {"id": "UCAfjft9lL5fMFf6PEUfksPg", "title": "某人频道", "channel": "某人频道",
         "channel_id": "UCAfjft9lL5fMFf6PEUfksPg", "uploader": "某人频道",
         "uploader_id": "@someone", "view_count": 999999, "duration": 600},
        {"id": "aPSbZbOzB4s", "title": "These Are the Best AI Tools in 2026",
         "channel": "Tech Channel", "channel_id": "UCTECH0000000000000000",
         "uploader": "Tech Channel", "uploader_id": "@techchannel",
         "view_count": 500000, "duration": 600},
        {"id": "bLOCKEDvideo1", "title": "一个被拉黑的频道的视频",
         "channel": "垃圾营销号", "channel_id": "UCBLOCKED000000000000000",
         "uploader": "垃圾营销号", "uploader_id": "@spam",
         "view_count": 800000, "duration": 600},
        {"id": "cTOPICvideo001", "title": "本期是广告合作",
         "channel": "正常频道", "channel_id": "UCNORMAL000000000000000",
         "uploader": "正常频道", "uploader_id": "@normal",
         "view_count": 400000, "duration": 600},
    ]
    orig_flat, orig_dates = sources._ytdlp_flat, sources._upload_dates
    sources._ytdlp_flat = lambda *a, **k: list(fake_raw)
    sources._upload_dates = lambda ids, proxy=None: {i: "20260101" for i in ids}
    try:
        kw_cfg = {"query": "测试", "enabled": True, "limit": 10,
                  "min_views": 0, "max_age_days": 0, "min_duration": 0, "max_duration": 0}
        items = sources.discover_keywords(kw_cfg, None, set())
        ids = [it.video_id for it in items]
        check("频道条目被剔除", "UCAfjft9lL5fMFf6PEUfksPg" not in ids)
        check("正常视频留下", "aPSbZbOzB4s" in ids)
        check("带上真实创作者", items[0].channel_name == "Tech Channel",
              f"channel_name={items[0].channel_name}")

        f = make_filter(blocked_channels=["UCBLOCKED000000000000000"])
        items = sources.discover_keywords(kw_cfg, None, set(), filt=f)
        ids = [it.video_id for it in items]
        check("黑名单创作者的视频被拦下", "bLOCKEDvideo1" not in ids)

        f = make_filter(blocked_topics=["广告"])
        items = sources.discover_keywords(kw_cfg, None, set(), filt=f)
        ids = [it.video_id for it in items]
        check("话题命中的视频被拦下", "cTOPICvideo001" not in ids)
        check("没命中的照常留下", "aPSbZbOzB4s" in ids)

        f = make_filter(blocked_creators=["垃圾营销号"])
        items = sources.discover_keywords(kw_cfg, None, set(), filt=f)
        check("按创作者名也能拦",
              "bLOCKEDvideo1" not in [it.video_id for it in items])

        print("\n[12] 发现阶段：整个频道被拉黑 -> 一条都不抓")
        captured: dict = {}

        def fake_resolve(cid, proxy=None):
            captured["cid"] = cid
            return "UCBLOCKED000000000000000"

        orig_resolve, orig_feed = sources.resolve_channel_id, sources.fetch_feed
        sources.resolve_channel_id = fake_resolve
        sources.fetch_feed = lambda cid, proxy=None: [
            sources.FeedItem("vID00000001", "标题", "", "https://x", "UCBLOCKED000000000000000", "垃圾号"),
        ]
        try:
            f = make_filter(blocked_channels=["UCBLOCKED000000000000000"])
            cid, got = sources.discover({"id": "@x", "name": "垃圾号"}, None, set(), filt=f)
            check("被拉黑的频道返回空", got == [])
        finally:
            sources.resolve_channel_id, sources.fetch_feed = orig_resolve, orig_feed
    finally:
        sources._ytdlp_flat, sources._upload_dates = orig_flat, orig_dates

    print("\n[13] 处理阶段兜底：命中规则的视频不下载，直接标 skipped")
    import shutil
    import tempfile

    from yt2bili.config import Config
    from yt2bili.pipeline import Pipeline
    from yt2bili.state import StateStore

    tmp = Path(tempfile.mkdtemp(prefix="yt2bili_flt_"))
    try:
        cfg = Config(
            {
                "filters": {"blocked_channels": ["UCBLOCKED000000000000000"]},
                "state": {"db": str(tmp / "s.db")},
                "workdir": str(tmp / "work"),
                "logdir": str(tmp / "logs"),
                "upload": {"enabled": False},
                "cleanup": {"enabled": True},
            },
            tmp / "config.yaml",
        )
        st = StateStore(cfg.db_path)
        st.upsert_video(
            "vid000000001", status="discovered",
            channel_id="UCBLOCKED000000000000000", channel_name="垃圾号",
            title="普通标题", url="https://www.youtube.com/watch?v=vid000000001",
        )
        pipe = Pipeline(cfg, st)
        ok = pipe.process("vid000000001", None)
        rec = st.get_video("vid000000001")
        check("process 不算失败", ok is True)
        check("状态变成 skipped", (rec.status if rec else "") == "skipped",
              f"status={rec.status if rec else '-'}")
        check("记下了跳过原因", "黑名单" in (rec.error or ""), repr(rec.error))
        leftovers = list((tmp / "work").glob("**/*.mp4"))
        check("没有下载任何视频", not leftovers, f"剩 {len(leftovers)} 个")
        st.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n结果：{OK} 通过 / {FAIL} 失败\n")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
