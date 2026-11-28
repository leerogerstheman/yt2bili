"""把状态库里的胖记录瘦身，并回收数据库空间。

⚠ 为什么需要（2026-10-25）
------------------------
`download()` 以前把 yt-dlp 的 info.json 整个存进 meta，
其中 `automatic_captions`（各语言字幕轨清单）一个字段就 1085 万字符。
结果 165 条视频记录把 state.db 撑到 **331 MB**（正常几百 KB）。

现在：
  1. 写进库之前先瘦身（yt2bili/metaslim.py）
  2. 这个脚本把**已有的**胖记录清一遍 + VACUUM 回收空间

用法：python scripts\\slim_state_db.py [--apply]
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili.config import Config  # noqa: E402
from yt2bili.metaslim import slim_meta  # noqa: E402


def human(n: float) -> str:
    for u in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024:
            return f"{n:,.1f} {u}"
        n /= 1024
    return f"{n:,.1f} TB"


def main() -> int:
    apply = "--apply" in sys.argv
    cfg = Config.load()
    db = Path(cfg.db_path)
    size_before = db.stat().st_size

    con = sqlite3.connect(str(db))
    cur = con.cursor()
    cur.execute("SELECT video_id, meta FROM videos")
    rows = cur.fetchall()

    before = sum(len(m or "") for _, m in rows)
    changed = 0
    after = 0
    for vid, meta in rows:
        try:
            d = json.loads(meta or "{}")
        except Exception:  # noqa: BLE001
            d = {}
        slim = slim_meta(d)
        blob = json.dumps(slim, ensure_ascii=False)
        after += len(blob)
        if blob != (meta or ""):
            changed += 1
            if apply:
                cur.execute("UPDATE videos SET meta=? WHERE video_id=?", (blob, vid))

    print(f"记录数        : {len(rows)}")
    print(f"meta 总字符   : {human(before)} -> {human(after)}")
    print(f"需要瘦身的    : {changed} 条")
    print(f"数据库文件    : {human(size_before)}")

    if apply and changed:
        con.commit()
        print("\n已更新，VACUUM 回收空间…")
        con.execute("VACUUM")
        con.commit()
        size_after = db.stat().st_size
        print(f"数据库文件    : {human(size_before)} -> {human(size_after)}")
        print(f"省下          : {human(size_before - size_after)}")
    elif changed:
        print("\n（这是预演，加 --apply 才真的改）")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
