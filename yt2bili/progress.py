"""实时进度中枢。

流水线跑在后台线程里，Web 控制台每 5 秒轮询一次状态 —— 这里把
「当前在哪个阶段、大概百分之多少、正在处理哪条视频」记录下来供前端展示。

线程安全：所有写操作都走同一把锁。
"""
from __future__ import annotations

import threading
import time

# 各阶段在整体里的权重（加起来约 1.0），用于把阶段进度换算成总百分比
STAGE_WEIGHTS = {
    "下载": 0.15,
    "转码": 0.15,
    "转写": 0.17,
    "翻译": 0.17,
    "标题简介": 0.04,
    "封面": 0.04,
    "投稿": 0.16,
    "字幕": 0.08,
    "合集": 0.02,
    "清理": 0.02,
}

STAGE_ORDER = ["下载", "转码", "转写", "翻译", "标题简介", "封面", "投稿", "字幕", "合集", "清理"]

STAGE_LABELS = {
    "下载": "下载视频",
    "转码": "转码 H.264+AAC",
    "转写": "Whisper 转写",
    "翻译": "翻译字幕",
    "标题简介": "汉化标题 + 简介 + 标签",
    "封面": "生成封面",
    "投稿": "上传到 B站",
    "字幕": "挂载字幕轨",
    "合集": "归集合集",
    "清理": "清理本地文件",
    "等待": "排队中",
}


class ProgressHub:
    """记录各任务的实时进度。"""

    MAX_ITEMS = 12

    def __init__(self) -> None:
        # 必须是**可重入**锁：update() 在持锁状态下会调 _new_item()，
        # 普通 Lock 不可重入 -> 直接死锁（守护进程会永久卡在第一条视频上）
        self._lock = threading.RLock()
        self._items: dict[str, dict] = {}

    # ── 写入 ────────────────────────────────────────────────────
    def _new_item(self, key: str, title: str = "", total: int | None = None) -> dict:
        """新建一条进度记录（不自己加锁，调用方负责）。"""
        now = time.time()
        return {
            "key": key,
            "title": title or key,
            "stage": "等待",
            "stage_label": STAGE_LABELS["等待"],
            "percent": 0,
            "detail": "",
            "video_id": "",
            "done": 0,
            "total": total,
            "state": "running",
            "started_at": now,
            "updated_at": now,
            "finished_at": None,
        }

    def start(self, key: str, title: str = "", total: int | None = None) -> None:
        with self._lock:
            self._items[key] = self._new_item(key, title, total)

    def set_total(self, key: str, total: int) -> None:
        with self._lock:
            it = self._items.get(key)
            if it is not None:
                it["total"] = total
                it["updated_at"] = time.time()

    def update(
        self,
        key: str,
        stage: str,
        *,
        detail: str = "",
        done: int | None = None,
        total: int | None = None,
        video_id: str = "",
        title: str = "",
    ) -> None:
        """更新进度。

        stage  —— 阶段名（见 STAGE_WEIGHTS）
        done/total —— 该阶段内部的完成数（可选，用来算更细的百分比）
        """
        with self._lock:
            it = self._items.get(key)
            if it is None:
                # 别在这里调 start()（它会再拿一次锁）—— 直接建记录
                it = self._new_item(key, title, total)
                self._items[key] = it

            it["stage"] = stage
            it["stage_label"] = STAGE_LABELS.get(stage, stage)
            it["detail"] = detail
            it["updated_at"] = time.time()
            if video_id:
                it["video_id"] = video_id
            if title:
                it["title"] = title
            if total is not None:
                it["total"] = total
            if done is not None:
                it["done"] = done

            # 总百分比 = 前面阶段权重 + 当前阶段内部进度 × 当前阶段权重
            base = 0.0
            for s in STAGE_ORDER:
                if s == stage:
                    break
                base += STAGE_WEIGHTS.get(s, 0)
            weight = STAGE_WEIGHTS.get(stage, 0.05)
            inner = 0.0
            if done is not None and total:
                inner = min(1.0, done / total)
            it["percent"] = round((base + weight * inner) * 100, 1)

    def finish(self, key: str, state: str = "done", detail: str = "") -> None:
        with self._lock:
            it = self._items.get(key)
            if it is None:
                return
            it["state"] = state
            it["detail"] = detail or it.get("detail", "")
            it["percent"] = 100.0 if state == "done" else it.get("percent", 0)
            it["finished_at"] = time.time()
            it["updated_at"] = time.time()

    def clear(self, key: str) -> None:
        with self._lock:
            self._items.pop(key, None)

    # ── 读取 ────────────────────────────────────────────────────
    def snapshot(self) -> list[dict]:
        with self._lock:
            # 只保留最近若干条，避免历史条目无限堆积
            if len(self._items) > self.MAX_ITEMS:
                finished = sorted(
                    (k for k, v in self._items.items() if v["state"] != "running"),
                    key=lambda k: self._items[k]["updated_at"],
                )
                for k in finished[: len(self._items) - self.MAX_ITEMS]:
                    self._items.pop(k, None)

            out = []
            for it in self._items.values():
                row = dict(it)
                row["elapsed"] = round(
                    (row.get("finished_at") or time.time()) - row["started_at"], 1
                )
                out.append(row)
            # 跑着的排前面
            out.sort(key=lambda r: (r["state"] != "running", -r["updated_at"]))
            return out

    def get(self, key: str) -> dict | None:
        with self._lock:
            it = self._items.get(key)
            return dict(it) if it else None


# 全局单例
HUB = ProgressHub()
