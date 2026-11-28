"""栏目（sections）：把投递按主题分栏，各自有独立配额和选片规则。

需求（2026-10-24 初版，2026-10-30 调整分区为 5 档、共 30 条/天）：
  · 二次元游戏       10 条/天（原神 / 星铁 / 明日方舟 等合并）
  · 暴雪的炉石和 OW   5 条/天
  · 二次元动漫        5 条/天
  · 高达与拼装模型    5 条/天
  · 战锤与微缩模型    5 条/天
  · 游戏/二次元类不投递**官方频道**的视频（官方 PV、公告那些不要）
  · 每个栏目取当日候选里**热度最高**的若干条（热度 = YouTube 播放量）
  · 投递日志要记原视频链接、原标题、翻译标题、投递时间等

三条防重复：
  1. 同一 video_id 只入队一次（state.known_video_ids）
  2. 栏目配额满了就不再发现新视频（也不会超投）
  3. 已投过的稿件在投稿前会被本地 bvid 护栏 + 远端同源查询挡下
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from .log import get

log = get()

# 频道名里带这些尾巴的，多半是官方号
_OFFICIAL_TAILS = ("官方", "official", "channel", "animation", "动画", "pv", "trailer")


def _norm(text: Any) -> str:
    """归一化：去空白和标点、转小写。"""
    s = str(text or "")
    s = re.sub(r"[\s\-_·・.,，、:：;；!！?？'\"“”‘’()（）\[\]【】/\\|]+", "", s)
    return s.casefold()


def _window_for(max_age_days: int) -> str:
    """按「最多多少天」推出 YouTube 服务端的上传日期过滤档位。

    服务端过滤是粗筛（实测：week/month 实际会带出少量更早的），
    精确的天数过滤还在客户端做。但服务端先挡一道，
    逐条取上传日期失败时也不至于把候选全丢掉。
    """
    d = int(max_age_days or 0)
    if d <= 0:
        return ""
    if d <= 1:
        return "today"
    if d <= 7:
        return "week"
    if d <= 31:
        return "month"
    return "year"


def load_rules(cfg: Any) -> list[dict]:
    """读配置里的栏目规则（按配置顺序，后面的兜底）。"""
    if not bool(cfg.get("sections.enabled", False)):
        return []
    raw = cfg.get("sections.rules", []) or []
    out: list[dict] = []
    for r in raw:
        if not isinstance(r, dict):
            continue
        name = str(r.get("name") or "").strip()
        if not name:
            continue
        # 栏目可以临时停用：enabled: false 时既不发现、也不进名单配额
        # （2026-11-01 加：临时把日总量降到 20 时，直接停掉战锤/暴雪两档，
        #   不用整段注释掉配置）
        if r.get("enabled") in (False, 0, "false", "False", "no", "0"):
            continue
        max_age = int(r.get("max_age_days", 0) or 0)
        out.append({
            "name": name,
            "daily_limit": int(r.get("daily_limit", 0) or 0),
            # 可选：本栏目每轮最多入队几条（0 = 用全局 sections.per_round）
            "per_round": int(r.get("per_round", 0) or 0),
            "queries": [str(q).strip() for q in (r.get("queries") or []) if str(q).strip()],
            "min_views": int(r.get("min_views", 0) or 0),
            "max_age_days": max_age,
            "recent_hours": int(r.get("recent_hours", 0) or 0),
            "min_duration": int(r.get("min_duration", 0) or 0),
            "max_duration": int(r.get("max_duration", 0) or 0),
            "skip_keywords": [str(k).casefold() for k in (r.get("skip_keywords") or [])],
            "exclude_channels": [str(c) for c in (r.get("exclude_channels") or []) if str(c).strip()],
            # 服务端上传日期过滤档位（不填就按 max_age_days 推）
            "window": str(r.get("window") or "").strip() or _window_for(max_age),
        })
    return out


def is_official_channel(channel_name: str, rule: dict, channel_id: str = "") -> bool:
    """这个频道是不是该栏目的官方号。

    匹配的是**频道名**（不是视频标题）—— 否则「炉石盒子」这种 UP 主
    也会被误伤。

    两层判定：
      1. **内置官方名单**（yt2bili/official.py）：频道 ID / @handle / 频道名
         精确匹配 + 「品牌词 + 官方标志词」。
         这层是必须的 —— 2026-10-25 用户发现官方内容照样被选走：
         配置里写「Overwatch」挡不住真实频道名「PlayOverwatch」。
      2. **栏目自己的排除名单**（rule["exclude_channels"]）：
         归一化后完全相等，或者「以它开头 + 官方尾巴（官方/official/…）」。
         也支持直接写 UC 频道 ID。
    """
    from . import official

    if official.match_channel(channel_name=channel_name, channel_id=channel_id):
        return True

    name = _norm(channel_name)
    if not name:
        return False
    for raw in rule.get("exclude_channels") or []:
        raw = str(raw).strip()
        if not raw:
            continue
        # 直接写 UC 频道 ID 的，按 ID 精确匹配
        if raw.startswith("UC") and len(raw) >= 20:
            if raw == str(channel_id or "").strip():
                return True
            continue
        off = _norm(raw)
        if not off:
            continue
        if name == off:
            return True
        if name.startswith(off):
            tail = name[len(off):]
            if tail in _OFFICIAL_TAILS:
                return True
    return False


def match_query(title: str, tags: list[str] | None, queries: list[str]) -> str | None:
    """标题/标签命中哪个查询词（返回命中的那个词）。"""
    hay = " ".join([str(title or "")] + [str(t) for t in (tags or [])]).casefold()
    for q in queries or []:
        ql = str(q).casefold()
        if ql and ql in hay:
            return q
    return None


def _read_manifest(manifest_path: str | Path) -> list[dict]:
    p = Path(manifest_path)
    if not p.exists():
        return []
    out: list[dict] = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        return []
    return out


def counts_today(manifest_path: str | Path, date: str | None = None) -> dict[str, int]:
    """各栏目今天各投了几条。"""
    date = date or time.strftime("%Y-%m-%d")
    out: dict[str, int] = {}
    for r in _read_manifest(manifest_path):
        if str(r.get("published_at") or "")[:10] != date:
            continue
        # 已经被用户从 B 站删掉的稿不算（对账脚本会打 deleted 标记）
        if r.get("deleted"):
            continue
        sec = str(r.get("section") or "").strip()
        if not sec:
            continue
        out[sec] = out.get(sec, 0) + 1
    return out


def remaining(manifest_path: str | Path, name: str, limit: int,
              date: str | None = None) -> int:
    """这个栏目今天还能投几条（limit=0 = 不限）。"""
    if not limit or limit <= 0:
        return 9999
    return max(0, limit - counts_today(manifest_path, date).get(name, 0))


def summary(cfg: Any, manifest_path: str | Path,
            date: str | None = None) -> list[dict]:
    """给界面/日志看：每个栏目的今日用量。"""
    counts = counts_today(manifest_path, date)
    out = []
    for r in load_rules(cfg):
        name = r["name"]
        limit = r["daily_limit"]
        used = counts.get(name, 0)
        out.append({
            "name": name,
            "used": used,
            "limit": limit,
            "left": (limit - used) if limit else None,
            "queries": r["queries"],
        })
    return out


# ── 发现节流状态 ──────────────────────────────────────────────────
def load_discovery_state(path: str | Path) -> dict:
    """读「各栏目上次什么时候搜过」的记录。"""
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_discovery_state(path: str | Path, data: dict) -> None:
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log.debug("写栏目发现状态失败: %s", e)


def _has_latin(q: str) -> bool:
    """这个查询词里有没有拉丁字母（英文词）。

    中文查询词在 YouTube 上返回的基本都是中文区内容，而流水线只搬英文、
    日文标题 —— 纯中文词几乎必然 0 命中（2026-10-30 实测：「酒馆战棋」
    40 条候选、标题全是中文；「高达」「万代」同理）。所以每一轮至少要
    带一个拉丁词兜底，否则游标落在一串中文词上就是整轮白跑。
    """
    return any("a" <= c.lower() <= "z" for c in str(q or ""))


def pick_queries(queries: list[str], cursor: int, count: int) -> tuple[list[str], int]:
    """从查询词里轮转取 count 个，返回 (取到的词, 下一个游标)。

    一次全查完太猛了：栏目加起来 28 个查询词，一轮全搜等于
    每 5 分钟扫 28 次 YouTube 搜索页，很容易被限流。
    所以每次只查其中几个，用游标轮着来，每个词都能轮到。
    """
    qs = [str(q) for q in (queries or []) if str(q).strip()]
    if not qs:
        return [], 0
    count = max(1, min(int(count or 1), len(qs)))
    start = int(cursor or 0) % len(qs)
    picked = [qs[(start + i) % len(qs)] for i in range(count)]
    if not any(_has_latin(q) for q in picked):
        # 兜底：这一轮全是中文词，就用最近的拉丁词替换最后一个。
        # 游标仍按原计划前进，轮转节奏不受影响。
        for off in range(len(qs)):
            cand = qs[(start + count + off) % len(qs)]
            if _has_latin(cand) and cand not in picked:
                picked[-1] = cand
                break
    return picked, (start + count) % len(qs)


# ── 队列排序 ──────────────────────────────────────────────────────
def section_of(rec: Any) -> str:
    """这条视频属于哪个栏目（从 meta 里读）。"""
    meta = getattr(rec, "meta", None)
    if not isinstance(meta, dict):
        return ""
    return str(meta.get("section") or "").strip()


def views_of(rec: Any) -> int:
    """这条视频的播放量 —— 栏目里的「热度」就是它。"""
    meta = getattr(rec, "meta", None)
    if not isinstance(meta, dict):
        return 0
    try:
        return int(meta.get("views") or 0)
    except Exception:  # noqa: BLE001
        return 0


def rank_pending(pending: list, rules: list[dict] | None = None) -> list:
    """排序待处理队列：**栏目轮转 + 栏目内按播放量降序**。

    用户要的是「每个栏目取**当日候选**里**热度最高**的若干条」，所以：
      · 同一栏目里最热的排前面 —— 当日最热的那批先投
      · 栏目之间轮流取 —— 否则「热点」这种宽泛栏目会把别的栏目的名额吃光
    """
    buckets: dict[str, list] = {}
    for v in pending or []:
        buckets.setdefault(section_of(v), []).append(v)
    for vs in buckets.values():
        vs.sort(key=views_of, reverse=True)

    # 没栏目的（栏目功能上线前排进来的老视频）接在最后，
    # 不然它会占掉某个栏目的轮转名额。
    extra = buckets.pop("", [])

    order = [str(r.get("name") or "") for r in (rules or [])]
    keys = [k for k in order if k in buckets]
    keys += [k for k in buckets if k not in order]

    out: list = []
    i = 0
    while True:
        added = False
        for k in keys:
            vs = buckets[k]
            if i < len(vs):
                out.append(vs[i])
                added = True
        if not added:
            break
        i += 1
    out.extend(extra)
    return out

