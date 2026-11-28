"""实网验证：真去 YouTube 搜一遍，看官方频道是不是被当场挡下。

只做「发现」，不下载不投稿。

用法：python scripts\\verify_official_live.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import official, sources  # noqa: E402
from yt2bili.config import Config  # noqa: E402
from yt2bili.filters import ContentFilter  # noqa: E402

QUERIES = [
    {"query": "overwatch", "enabled": True, "limit": 25, "min_views": 0,
     "max_age_days": 60, "min_duration": 0, "max_duration": 0,
     "candidate_pool": 40, "window": "month"},
    {"query": "hearthstone official trailer", "enabled": True, "limit": 25,
     "min_views": 0, "max_age_days": 60, "min_duration": 0, "max_duration": 0,
     "candidate_pool": 40, "window": "month"},
]


def main() -> int:
    cfg = Config.load()
    proxy = f"{cfg.get('proxy.host')}:{cfg.get('proxy.port')}"
    filt = ContentFilter.from_config(cfg)
    print(f"代理: {proxy}   官方排除开关: {filt.block_official}")

    bad = 0
    for q in QUERIES:
        print(f"\n════ 搜索「{q['query']}」 ════")
        # 先不过滤，看看原始结果里有几个官方号
        raw = sources.discover_keywords(q, proxy, set(), filt=None)
        hits = [it for it in raw
                if official.is_official(channel_name=it.channel_name,
                                       channel_id=it.channel_id,
                                       title=it.title)]
        print(f"  原始候选 {len(raw)} 条，其中官方内容 {len(hits)} 条：")
        for it in hits:
            reason = official.is_official(channel_name=it.channel_name,
                                          channel_id=it.channel_id,
                                          title=it.title)
            print(f"    ✂ {it.channel_name!r}  {it.title[:48]}  → {reason}")

        # 走完整过滤（发现阶段）
        kept = sources.discover_keywords(q, proxy, set(), filt=filt)
        kept_official = [it for it in kept
                         if official.is_official(channel_name=it.channel_name,
                                                channel_id=it.channel_id,
                                                title=it.title)]
        print(f"  过滤后剩 {len(kept)} 条")
        if kept_official:
            bad += len(kept_official)
            print(f"  ❗❗ 漏网 {len(kept_official)} 条：")
            for it in kept_official:
                print(f"      - {it.channel_name!r} {it.title[:48]}")
        else:
            print("  ✅ 一条官方内容都没漏网")
        print("  留下的前 6 条：")
        for it in kept[:6]:
            print(f"    · {it.views:>10,}  {it.channel_name!r:<28} {it.title[:44]}")

    print("\n" + "=" * 60)
    print("结论：" + ("✅ 发现阶段官方内容全部被挡下" if bad == 0
                      else f"❗❗ 漏了 {bad} 条"))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
