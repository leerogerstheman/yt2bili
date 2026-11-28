"""每日投稿名单（当日计划）。

背景（2026-10-27 定）：
    以前是「滚动队列 + 每轮现选」——早上没有名单，白天边发现边投，
    投到什么算什么。用户要的是**每天 04:00 把当天的 45 条一次性定下来**，
    之后只投这份名单；名单里投不出去的（失败 / 被过滤 / 当天没轮到）
    直接作废，不结转到第二天。

所以要区分两个概念：
    · 候选池（status=discovered）—— 为**以后**的名单备货，可以随时增减
    · 当日名单（logs/daily_plan.json）—— 今天**只**投这里面的，定下来就不变

名单按「栏目配额优先，缺额从别的栏目补」生成：
    第一轮：按栏目顺序轮流各取 1 条，直到各栏目取满自己的 daily_limit；
    第二轮：还不够 45 条就从剩下的候选里按播放量从高到低补满。
"""
from __future__ import annotations

import json
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from . import sections
from .log import get as get_logger

log = get_logger("plan")

PLAN_VERSION = 1
DEFAULT_HOUR = 4


# ── 基本参数 ────────────────────────────────────────────────────
def enabled(cfg: Any) -> bool:
    return bool(cfg.get("plan.enabled", False))


def hour(cfg: Any) -> float:
    """每天几点切日 / 生成名单（默认 04:00）。"""
    raw = cfg.get("plan.hour", DEFAULT_HOUR)
    if raw is None or raw == "":
        return float(DEFAULT_HOUR)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(DEFAULT_HOUR)


def size(cfg: Any) -> int:
    """名单条数。0 = 用 upload.auto_daily_limit。"""
    try:
        n = int(cfg.get("plan.size", 0) or 0)
    except (TypeError, ValueError):
        n = 0
    if n > 0:
        return n
    try:
        return int(cfg.get("upload.auto_daily_limit", 0) or 0) or 45
    except (TypeError, ValueError):
        return 45


# ── 名单文件 ────────────────────────────────────────────────────
def path_for(cfg: Any) -> Path:
    return Path(cfg.logdir) / "daily_plan.json"


def day_key(cfg: Any, now: float | None = None) -> str:
    """当前属于「哪一天的名单」。

    04:00 之前算前一天 —— 这样凌晨 03:59 启动时不会把昨天的名单当成
    今天的重新生成。和 daemon.active_hours 的 04:00 对齐。
    """
    now = time.time() if now is None else now
    dt = datetime.fromtimestamp(now)
    h = hour(cfg)
    if dt.hour + dt.minute / 60.0 + dt.second / 3600.0 < h:
        dt -= timedelta(days=1)
    return dt.strftime("%Y-%m-%d")


def load(cfg: Any) -> dict | None:
    p = path_for(cfg)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        log.warning("读每日名单失败（当作没有）: %s", e)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        log.warning("每日名单格式不对（当作没有）: %s", p)
        return None
    return data


def save(cfg: Any, data: dict) -> None:
    p = path_for(cfg)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(p)
    except Exception as e:  # noqa: BLE001
        log.error("写每日名单失败: %s", e)


# ── 选名单 ──────────────────────────────────────────────────────
def select_items(candidates: Iterable, rules: list[dict] | None,
                 limit: int, *, fill_gap: bool = True) -> list:
    """从候选池里选出今天的名单。

    candidates 是 state.list_videos(["discovered"]) 的记录（有序更好，
    但这里会自己排序）。

    fill_gap=False 时**严格按栏目配额**选：某个栏目候选不够就少排几条，
    不从别的栏目借名额（2026-10-30 分区定成 10/5/5/5/5 之后默认这样）。
    """
    buckets: dict[str, list] = defaultdict(list)
    skipped_no_section = 0
    for v in candidates or []:
        sec = sections.section_of(v)
        if not sec:
            # 2026-10-27 策略 A：没有栏目的候选不进名单。
            # 它们通常是频道 RSS 抓来的，既没有播放量也没有时长，
            # 排不进「热度」也占不住栏目配额，放进名单只能是盲盒补位。
            skipped_no_section += 1
            continue
        buckets[sec].append(v)
    if skipped_no_section:
        log.info("选名单：跳过 %d 条无栏目的候选", skipped_no_section)
    for vs in buckets.values():
        vs.sort(key=sections.views_of, reverse=True)

    rules = rules or []
    order = [str(r.get("name") or "") for r in rules if r.get("name")]
    # 只有配置里有的栏目参加第一轮轮转；配置外的栏目、以及没有栏目的
    # 老视频（频道 RSS 抓来的那批）都放到第二轮补位，别抢配额。
    quotas = {str(r.get("name") or ""): int(r.get("daily_limit") or 0)
              for r in rules if r.get("name")}

    picked: list = []
    used: Counter = Counter()
    seen: set[str] = set()
    limit = max(1, int(limit or 1))

    # 第一轮：栏目轮转，尊重各栏目每日配额
    while len(picked) < limit:
        progressed = False
        for name in order:
            if len(picked) >= limit:
                break
            q = quotas.get(name, 0)
            if q and used[name] >= q:
                continue
            b = buckets.get(name) or []
            while b and b[0].video_id in seen:
                b.pop(0)
            if not b:
                continue
            v = b.pop(0)
            picked.append(v)
            used[name] += 1
            seen.add(v.video_id)
            progressed = True
        if not progressed:
            break

    # 第二轮：缺额从剩下的候选里补满（有栏目的按播放量优先，
    # 栏目功能上线前的老视频放最后 —— 它们通常很旧，别挤掉新候选）
    # fill_gap=False（默认）时跳过这一轮：栏目配额就是硬上限。
    if fill_gap and len(picked) < limit:
        rest: list = []
        extra: list = []
        for name, b in buckets.items():
            (extra if not name else rest).extend(b)
        rest.sort(key=sections.views_of, reverse=True)
        extra.sort(key=sections.views_of, reverse=True)
        for v in rest + extra:
            if len(picked) >= limit:
                break
            if v.video_id in seen:
                continue
            picked.append(v)
            seen.add(v.video_id)

    return picked


def new_plan(cfg: Any, day: str, picked: list, *, limit: int) -> dict:
    items = []
    for v in picked:
        items.append({
            "video_id": v.video_id,
            "section": sections.section_of(v),
            "title": (v.title or "")[:120],
            "views": sections.views_of(v),
            # pending / published / dropped
            "outcome": "pending",
            "bvid": "",
            "note": "",
            "finished_at": "",
        })
    return {
        "version": PLAN_VERSION,
        "day": day,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "size": int(limit),
        "closed": False,
        "closed_at": "",
        "close_reason": "",
        "items": items,
    }


# ── 名单查询 / 更新 ──────────────────────────────────────────────
def item_of(plan: dict, video_id: str) -> dict | None:
    if not plan:
        return None
    for it in plan.get("items") or []:
        if it.get("video_id") == video_id:
            return it
    return None


def has(plan: dict, video_id: str) -> bool:
    return item_of(plan, video_id) is not None


def pending(plan: dict) -> list[dict]:
    return [it for it in (plan or {}).get("items") or []
            if it.get("outcome") == "pending"]


def counts(plan: dict) -> Counter:
    return Counter(str(it.get("outcome") or "pending")
                   for it in (plan or {}).get("items") or [])


def done(plan: dict) -> bool:
    """名单全部有结论了（投出去或作废）。空名单算没完成。"""
    if not plan or not plan.get("items"):
        return False
    return not pending(plan)


def mark(plan: dict, video_id: str, outcome: str, *,
         bvid: str = "", note: str = "") -> None:
    it = item_of(plan, video_id)
    if not it:
        return
    if it.get("outcome") in ("published", "dropped") and outcome == "pending":
        return          # 已有结论的不回退
    it["outcome"] = outcome
    it["bvid"] = bvid or it.get("bvid") or ""
    it["note"] = (note or "")[:300]
    it["finished_at"] = datetime.now().isoformat(timespec="seconds")


# 这些错误是账号节奏问题，不是这条视频的问题 —— 名单里继续等，不作废
RATE_HINTS = (
    "频控", "投稿过于频繁", "投稿频控", "间隔", "时段",
    "滚动 24", "额度", "排队", "稍后重试",
)


def settle(cfg: Any, p: dict, rec: Any) -> str:
    """按状态库里的记录，给名单里的这条下结论。

    返回：
        published  已经投出去了（写回 bvid）
        dropped    投不出去（失败/被过滤）→ 当场作废，不结转次日
        retry      频控/时段问题 → 不是这条的错，名单里继续等
        pending    还在处理中/中断了 → 下一轮接着做
    """
    vid = str(getattr(rec, "video_id", "") or "")
    if not vid:
        return "pending"
    status = str(getattr(rec, "status", "") or "")
    bvid = str(getattr(rec, "bvid", "") or "")
    err = str(getattr(rec, "error", "") or "")

    if bvid or status in ("uploaded", "cleaned"):
        mark(p, vid, "published", bvid=bvid)
        return "published"
    if status == "failed":
        if any(h in err for h in RATE_HINTS):
            return "retry"
        mark(p, vid, "dropped", note=err or "投稿失败")
        return "dropped"
    if status == "skipped":
        mark(p, vid, "dropped", note=err or "被规避规则过滤")
        return "dropped"
    if status in ("discovered", "downloading", "downloaded",
                  "localizing", "localized", "uploading"):
        return "pending"
    # 状态库里已经被清理掉的、或其它意外状态：这条不可能再投了
    mark(p, vid, "dropped", note=f"状态 {status}")
    return "dropped"


def summary(plan: dict) -> str:
    if not plan:
        return "没有名单"
    c = counts(plan)
    sec = Counter(str(it.get("section") or "未分栏")
                  for it in plan.get("items") or [])
    parts = "、".join(f"{k} {v}" for k, v in sec.items())
    return (f"共 {len(plan.get('items') or [])} 条（投出 {c.get('published', 0)}，"
            f"作废 {c.get('dropped', 0)}，待投 {c.get('pending', 0)}）；{parts}")
