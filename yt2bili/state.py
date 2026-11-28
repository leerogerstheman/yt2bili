"""状态库：记录每条视频的处理进度，支持断点续跑。"""
from __future__ import annotations

import json
import functools
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

# 状态流转：discovered → downloading → downloaded → localizing → localized
#           → uploading → uploaded → cleaned ；任何一步失败写 failed
STATUS_DISCOVERED = "discovered"
STATUS_DOWNLOADING = "downloading"
STATUS_DOWNLOADED = "downloaded"
STATUS_LOCALIZING = "localizing"
STATUS_LOCALIZED = "localized"
STATUS_UPLOADING = "uploading"
STATUS_UPLOADED = "uploaded"
STATUS_CLEANED = "cleaned"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"   # 被规避规则挡下（创作者黑名单 / 特别话题）

ALL_STATUS = (
    STATUS_DISCOVERED, STATUS_DOWNLOADING, STATUS_DOWNLOADED, STATUS_LOCALIZING,
    STATUS_LOCALIZED, STATUS_UPLOADING, STATUS_UPLOADED, STATUS_CLEANED, STATUS_FAILED,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    video_id    TEXT PRIMARY KEY,
    channel_id  TEXT,
    channel_name TEXT,
    title       TEXT,
    url         TEXT,
    status      TEXT NOT NULL,
    bvid       TEXT,
    aid        INTEGER,
    error       TEXT,
    files       TEXT,
    meta        TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT,
    updated_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_videos_status ON videos(status);
CREATE INDEX IF NOT EXISTS idx_videos_channel ON videos(channel_id);

CREATE TABLE IF NOT EXISTS subscriptions (
    channel_id    TEXT PRIMARY KEY,
    channel_name  TEXT,
    last_video_id TEXT,
    last_fetch    TEXT,
    extra         TEXT
);
"""

# 老库升级：加 attempts 列
_MIGRATIONS = [
    "ALTER TABLE videos ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
]


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclass
class VideoRecord:
    video_id: str
    status: str
    channel_id: str | None = None
    channel_name: str | None = None
    title: str | None = None
    url: str | None = None
    bvid: str | None = None
    aid: int | None = None
    error: str | None = None
    files: dict = field(default_factory=dict)
    meta: dict = field(default_factory=dict)
    attempts: int = 0
    created_at: str = ""
    updated_at: str = ""

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "VideoRecord":
        return cls(
            video_id=row["video_id"],
            status=row["status"],
            channel_id=row["channel_id"],
            channel_name=row["channel_name"],
            title=row["title"],
            url=row["url"],
            bvid=row["bvid"],
            aid=row["aid"],
            error=row["error"],
            files=json.loads(row["files"] or "{}"),
            meta=json.loads(row["meta"] or "{}"),
            attempts=(row["attempts"] or 0) if "attempts" in row.keys() else 0,
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
        )


def _locked(fn):
    """串行化 SQLite 访问。

    守护进程会用多个线程同时处理不同视频、共用同一个 StateStore，
    SQLite 的连接对象默认不允许跨线程使用。
    """
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


class StateStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 守护进程会用多个线程同时处理不同视频，SQLite 连接默认不允许跨线程，
        # 所以关掉这个检查并自己加锁串行化所有访问。
        self.conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.conn.executescript(_SCHEMA)
        for stmt in _MIGRATIONS:
            try:
                self.conn.execute(stmt)
            except sqlite3.OperationalError:
                pass  # 列已存在
        self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # ── videos ───────────────────────────────────────────────────
    @_locked
    def upsert_video(
        self,
        video_id: str,
        *,
        status: str | None = None,
        channel_id: str | None = None,
        channel_name: str | None = None,
        title: str | None = None,
        url: str | None = None,
        bvid: str | None = None,
        aid: int | None = None,
        error: str | None = None,
        files: dict | None = None,
        meta: dict | None = None,
        attempts: int | None = None,
    ) -> None:
        cur = self.conn.execute("SELECT * FROM videos WHERE video_id = ?", (video_id,))
        row = cur.fetchone()
        # ⚠ 存进去之前先瘦身：yt-dlp 的 info.json 里有 automatic_captions
        #    这种 10MB 级的字段，原样存会把 state.db 撑到几百 MB
        #    （实测 165 条记录 = 331MB）。
        from .metaslim import slim_meta

        meta_json = json.dumps(slim_meta(meta), ensure_ascii=False) if meta is not None else None
        if row is None:
            self.conn.execute(
                """INSERT INTO videos
                   (video_id, channel_id, channel_name, title, url, status, bvid, aid,
                    error, files, meta, attempts, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    video_id, channel_id, channel_name, title, url,
                    status or STATUS_DISCOVERED, bvid, aid, error,
                    json.dumps(files or {}, ensure_ascii=False),
                    meta_json or "{}",
                    attempts or 0,
                    _now(), _now(),
                ),
            )
        else:
            rec = VideoRecord.from_row(row)
            if status is not None:
                rec.status = status
            rec.channel_id = channel_id if channel_id is not None else rec.channel_id
            rec.channel_name = channel_name if channel_name is not None else rec.channel_name
            rec.title = title if title is not None else rec.title
            rec.url = url if url is not None else rec.url
            rec.bvid = bvid if bvid is not None else rec.bvid
            rec.aid = aid if aid is not None else rec.aid
            rec.error = error
            rec.files = files if files is not None else rec.files
            rec.meta = meta if meta is not None else rec.meta
            if attempts is not None:
                rec.attempts = attempts
            self.conn.execute(
                """UPDATE videos SET channel_id=?, channel_name=?, title=?, url=?, status=?,
                   bvid=?, aid=?, error=?, files=?, meta=?, attempts=?, updated_at=?
                   WHERE video_id=?""",
                (
                    rec.channel_id, rec.channel_name, rec.title, rec.url, rec.status,
                    rec.bvid, rec.aid, rec.error,
                    json.dumps(rec.files, ensure_ascii=False),
                    # 这里也瘦身：老库里存的还是胖 meta，
                    # 每次更新顺手清一次（meta=None 时 rec.meta 是库里的旧值）
                    meta_json if meta_json is not None
                    else json.dumps(slim_meta(rec.meta), ensure_ascii=False),
                    rec.attempts, _now(), video_id,
                ),
            )
        self.conn.commit()

    @_locked
    def get_video(self, video_id: str) -> VideoRecord | None:
        cur = self.conn.execute("SELECT * FROM videos WHERE video_id = ?", (video_id,))
        row = cur.fetchone()
        return VideoRecord.from_row(row) if row else None

    @_locked
    def list_videos(self, statuses: Iterable[str] | None = None) -> list[VideoRecord]:
        if statuses:
            statuses = list(statuses)
            q = ",".join("?" * len(statuses))
            cur = self.conn.execute(f"SELECT * FROM videos WHERE status IN ({q}) ORDER BY created_at", statuses)
        else:
            cur = self.conn.execute("SELECT * FROM videos ORDER BY created_at")
        return [VideoRecord.from_row(r) for r in cur.fetchall()]

    @_locked
    def claim_video(self, video_id: str, statuses: Iterable[str]) -> bool:
        """原子地「抢」一条待处理视频。

        守护进程和 Web 控制台的「立即运行一轮」可能同时盯上同一条视频，
        两条流水线一起下载、一起投稿就是重复投稿。
        这里用一条带条件的 UPDATE 抢占：谁先把状态改掉谁拿到，
        另一个直接跳过。

        返回 True = 抢到了，可以处理；False = 别人已经在处理。
        """
        statuses = list(statuses)
        if not statuses:
            return False
        q = ",".join("?" * len(statuses))
        cur = self.conn.execute(
            f"UPDATE videos SET status=?, updated_at=? WHERE video_id=? AND status IN ({q})",
            [STATUS_DOWNLOADING, _now(), video_id, *statuses],
        )
        self.conn.commit()
        return cur.rowcount > 0

    @_locked
    def delete_video(self, video_id: str) -> None:
        self.conn.execute("DELETE FROM videos WHERE video_id = ?", (video_id,))
        self.conn.commit()

    # ── subscriptions ────────────────────────────────────────────
    @_locked
    def get_subscription(self, channel_id: str) -> sqlite3.Row | None:
        cur = self.conn.execute("SELECT * FROM subscriptions WHERE channel_id = ?", (channel_id,))
        return cur.fetchone()

    @_locked
    def upsert_subscription(
        self,
        channel_id: str,
        *,
        channel_name: str | None = None,
        last_video_id: str | None = None,
        extra: dict | None = None,
    ) -> None:
        row = self.get_subscription(channel_id)
        if row is None:
            self.conn.execute(
                "INSERT INTO subscriptions (channel_id, channel_name, last_video_id, last_fetch, extra) VALUES (?,?,?,?,?)",
                (channel_id, channel_name, last_video_id, _now(), json.dumps(extra or {}, ensure_ascii=False)),
            )
        else:
            self.conn.execute(
                "UPDATE subscriptions SET channel_name=?, last_video_id=?, last_fetch=?, extra=? WHERE channel_id=?",
                (
                    channel_name if channel_name is not None else row["channel_name"],
                    last_video_id if last_video_id is not None else row["last_video_id"],
                    _now(),
                    json.dumps(extra or {}, ensure_ascii=False),
                    channel_id,
                ),
            )
        self.conn.commit()

    @_locked
    def known_video_ids(self) -> set[str]:
        cur = self.conn.execute("SELECT video_id FROM videos")
        return {r["video_id"] for r in cur.fetchall()}
