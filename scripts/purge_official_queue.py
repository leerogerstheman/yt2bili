"""清掉队列里残留的官方内容（新排除规则上线前发现的）。

发现阶段已经挡不住了（它们早就在队列里），
所以这里手动把它们标成 skipped，把栏目 backlog 名额让出来。

用法：python scripts\\purge_official_queue.py [--apply]
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import official  # noqa: E402
from yt2bili.config import Config  # noqa: E402
from yt2bili.state import STATUS_SKIPPED, StateStore  # noqa: E402


def main() -> int:
    apply = "--apply" in sys.argv
    cfg = Config.load()
    st = StateStore(cfg.db_path)
    queued = st.list_videos(["discovered"])
    hits = []
    for v in queued:
        reason = official.is_official(
            channel_name=v.channel_name, channel_id=v.channel_id, title=v.title)
        if reason:
            hits.append((v, reason))

    print(f"队列 {len(queued)} 条，其中官方内容 {len(hits)} 条\n")
    for v, reason in hits:
        print(f"  {v.video_id}  {v.channel_name!r}")
        print(f"      {v.title[:64]}")
        print(f"      -> {reason}")
        if apply:
            st.upsert_video(v.video_id, status=STATUS_SKIPPED,
                            error=f"官方内容（清理残留队列）：{reason}",
                            files={}, meta=dict(v.meta or {}))
    if apply and hits:
        print(f"\n✅ 已把 {len(hits)} 条标成 skipped")
    elif hits:
        print("\n（这是预演，加 --apply 才真的改）")
    st.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
