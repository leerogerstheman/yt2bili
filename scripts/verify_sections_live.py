"""部署后验证：真跑一轮栏目发现，看选片、官方频道排除、排序对不对。

只做「发现」，不下载不投稿 —— 安全。

用法：python scripts\verify_sections_live.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import sections  # noqa: E402
from yt2bili.config import Config  # noqa: E402
from yt2bili.pipeline import Pipeline  # noqa: E402
from yt2bili.state import StateStore  # noqa: E402


def main() -> int:
    cfg = Config.load()
    state = StateStore(cfg.db_path)
    pipe = Pipeline(cfg, state)

    proxy = pipe.ensure_proxy()
    print(f"代理: {proxy}")

    rules = sections.load_rules(cfg)
    print(f"栏目数: {len(rules)}")
    for r in rules:
        print(f"  · {r['name']} 配额={r['daily_limit']} 查询词={len(r['queries'])} "
              f"最低播放={r['min_views']}")

    known = state.known_video_ids()
    queued = state.list_videos(["discovered"])
    print(f"\n已知视频 {len(known)} 条，队列里 {len(queued)} 条待处理")

    found = pipe._discover_sections(proxy, known, queued)

    print("\n──── 各栏目选片结果 ────")
    ok = True
    for name, items in found:
        print(f"\n【{name}】选中 {len(items)} 条")
        for it in items:
            official = sections.is_official_channel(it.channel_name, next(
                (r for r in rules if r["name"] == name), {}))
            flag = "❗官方频道没排除!" if official else ""
            print(f"  · {it.views:>10,} 播放  {it.channel_name!r:<30} "
                  f"{it.title[:52]}{flag}")
            if official:
                ok = False
        # 栏目内必须按播放量降序
        views = [i.views for i in items]
        if views != sorted(views, reverse=True):
            print("  ❗栏目内没有按播放量降序")
            ok = False

    print("\n结论：" + ("✅ 栏目发现正常（官方频道已排除、按热度排序）"
                        if ok else "❌ 有问题，见上面标记"))
    state.close()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
