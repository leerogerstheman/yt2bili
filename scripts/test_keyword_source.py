"""实测关键词热点抓取。"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import sources  # noqa: E402

PROXY = "http://127.0.0.1:7890"

CASES = [
    {"query": "AI tools", "limit": 3, "window": "month",
     "min_views": 100000, "max_age_days": 60, "min_duration": 60},
    {"query": "科技评测", "limit": 3, "window": "month",
     "min_views": 10000, "max_age_days": 90},
]


def main() -> int:
    for cfg in CASES:
        print(f"\n=== 关键词「{cfg['query']}」 "
              f"window={cfg['window']} min_views={cfg.get('min_views',0)} "
              f"max_age={cfg.get('max_age_days',0)}天 ===")
        t0 = time.time()
        try:
            items = sources.discover_keywords(cfg, PROXY, known_ids=set())
            print(f"  用时 {time.time()-t0:.0f}s，命中 {len(items)} 条")
            for it in items:
                print(f"    · [{it.published or '?'}] {it.title[:56]}")
                print(f"      {it.url}")
        except Exception as e:  # noqa: BLE001
            print(f"  失败: {type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
