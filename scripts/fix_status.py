"""把「已投稿 + 字幕已补传」的视频状态纠正成 cleaned。

背景：resub 补传字幕后状态留在 localized，守护进程启动时
recover_stale 看到 localized 就把它改回 discovered ——
已经投过的视频又被塞回队列（投稿前有 bvid 护栏挡着，
但白下载白转写一遍，而且工作目录一直留着不清理）。

Usage: python scripts/fix_status.py [video_id ...]
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili.config import Config  # noqa: E402

DEFAULT_IDS = [
    "g22Z__ShvVY", "OziPzkYn__U", "zp8tFojJzEM", "r-MPiu0E4W4", "HT5Ucvm0RSw",
]


def main() -> int:
    cfg = Config.load()
    ids = sys.argv[1:] or DEFAULT_IDS
    c = sqlite3.connect(str(cfg.db_path))
    c.row_factory = sqlite3.Row
    for vid in ids:
        r = c.execute("SELECT video_id,status,bvid FROM videos WHERE video_id=?",
                      (vid,)).fetchone()
        if r is None:
            print(f"  {vid}: 不在库里")
            continue
        if r["bvid"]:
            c.execute("UPDATE videos SET status='cleaned' WHERE video_id=?", (vid,))
            print(f"  {vid}: {r['status']} -> cleaned  (bvid={r['bvid']})")
        else:
            print(f"  {vid}: {r['status']}  (没有 bvid，跳过)")
    c.commit()
    print("\n当前状态分布：")
    for row in c.execute("SELECT status, count(*) n FROM videos GROUP BY status"):
        print(f"  {row['status']}: {row['n']}")
    c.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
