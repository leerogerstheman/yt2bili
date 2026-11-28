"""投稿限频与择时。

B 站对同一账号的投稿频率有隐性限制 —— 连着猛投会被限流，严重了封号。
同类项目（ytb2bili 等）都把这块叫「智能调度避免频控」。

我们之前只有一个 interval 循环，没有这三道闸：
  · 一天最多投几条      → daily_limit
  · 两次投稿至少隔多久  → min_interval_minutes
  · 只在什么时段投稿    → publish_hours

任意一条不满足，就**这一轮不投**（队列原地留着，下轮再试），
而不是硬投上去碰运气。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .log import get

log = get()


# ── 发布时间窗口 ────────────────────────────────────────────────
def parse_windows(spec: str) -> list[tuple[float, float]] | None:
    """解析 "09:00-23:00" / "09:00-12:00,14:00-23:00"。

    返回 None 表示不限制。每个窗口是 (开始小时, 结束小时)，
    支持跨零点（23:00-02:00 会拆成两段处理）。
    """
    spec = (spec or "").strip()
    if not spec:
        return None
    out: list[tuple[float, float]] = []
    for part in spec.replace("；", ",").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" not in part:
            log.warning("发布时间窗口写法看不懂，忽略了: %r", part)
            continue
        a, _, b = part.partition("-")
        try:
            ah, am = (int(x) for x in a.strip().split(":"))
            bh, bm = (int(x) for x in b.strip().split(":"))
        except Exception:  # noqa: BLE001
            log.warning("发布时间窗口写法看不懂，忽略了: %r", part)
            continue
        start = ah + am / 60.0
        end = bh + bm / 60.0
        if start == end:
            out.append((0.0, 24.0))
        elif start < end:
            out.append((start, end))
        else:
            # 跨零点，拆两段
            out.append((start, 24.0))
            out.append((0.0, end))
    return out or None


def in_windows(now_hour: float, windows: list[tuple[float, float]] | None) -> bool:
    if not windows:
        return True
    return any(a <= now_hour < b for a, b in windows)


def window_text(windows: list[tuple[float, float]] | None) -> str:
    if not windows:
        return "不限"
    return ",".join(f"{a:02.0f}:{round((a % 1) * 60):02d}-{b:02.0f}:{round((b % 1) * 60):02d}"
                    for a, b in windows)


# ── 投稿记录 ────────────────────────────────────────────────────
def read_manifest(manifest_path: str | Path) -> list[dict]:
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


def published_today(manifest_path: str | Path, now: float | None = None) -> int:
    """今天已经投了几条。"""
    now = now or time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    return sum(1 for r in read_manifest(manifest_path)
               if str(r.get("published_at") or "")[:10] == today
               and not r.get("deleted"))


def published_last_24h(manifest_path: str | Path, now: float | None = None) -> int:
    """滚动 24 小时内投了几条。

    ⚠️ B 站真正的限制是**滚动 24 小时**，不是自然日。
    实测（2026-10-22/23）：
      · 10-22 单日投了 34 条 —— 没事
      · 10-23 06:27 投出滚动窗口里的第 59 条 —— 成功
      · 06:28 起每一次尝试都是窗口里的第 60 条 —— 全被拒
    自然日模型解释不了（10-23 才投了 25 条就被拒），
    滚动 1 小时/1 分钟也解释不了（成功过 15 条/小时、5 条/分钟）。
    只有「滚动 24 小时 ≤ 59」能对上每一次被拒的时刻。
    """
    now = now or time.time()
    lo = now - 24 * 3600
    n = 0
    for r in read_manifest(manifest_path):
        # 已经被用户在 B 站删掉的稿，不该再占额度
        # （对账脚本会给它打 deleted 标记，见 scripts/reconcile_published.py）
        if r.get("deleted"):
            continue
        s = str(r.get("published_at") or "")[:19]
        try:
            t = time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S"))
        except Exception:  # noqa: BLE001
            continue
        if lo <= t <= now:
            n += 1
    return n


def published_auto_today(manifest_path: str | Path, now: float | None = None,
                         prefix: str | None = None,
                         exclude_prefix: str | None = None) -> int:
    """今天**自动**投了几条（人工手动的不算）。

    ⚠ 为什么单独算（2026-10-26）：
    用户要「自动每天投 45 条，**另外**留一批额度给人工手动用」。
    自动和手动共用一个总闸门的话，自动会把额度吃光，人工就没得用了。
    所以要分两把尺子：
      · auto_daily_limit —— 自动的每日额度（只数自动投的）
      · rolling_24h_limit —— 总量闸门（自动 + 人工一起算）
    记录里用 `auto` 字段区分；老记录没这个字段 → 当作自动（保守，宁可少投）。

    2026-11-01 加 `prefix` / `exclude_prefix`：让**不同来源各算各的日额度**。
    yt2bili 的稿件 video_id 是 YouTube ID，pixiv 的是 `pixiv-...`，
    所以 pixiv 用 prefix="pixiv-"、yt2bili 用 exclude_prefix="pixiv-" 就能分账，
    滚动 24 小时总闸门仍然共享（B 站是按账号算的）。
    """
    now = now or time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    n = 0
    for r in read_manifest(manifest_path):
        if str(r.get("published_at") or "")[:10] != today:
            continue
        if r.get("deleted"):
            continue
        if not r.get("auto", True):
            continue
        vid = str(r.get("video_id") or "")
        if prefix and not vid.startswith(prefix):
            continue
        if exclude_prefix and vid.startswith(exclude_prefix):
            continue
        n += 1
    return n


def last_published_at(manifest_path: str | Path) -> float:
    """最近一次投稿的时间戳（没有则 0）。"""
    best = 0.0
    for rec in read_manifest(manifest_path):
        ts = str(rec.get("published_at") or "")
        try:
            t = time.mktime(time.strptime(ts[:19], "%Y-%m-%d %H:%M:%S"))
        except Exception:  # noqa: BLE001
            continue
        best = max(best, t)
    return best


# ── 总闸门 ──────────────────────────────────────────────────────
def check(manifest_path: str | Path, *,
          daily_limit: int = 0,
          rolling_24h_limit: int = 0,
          auto_daily_limit: int = 0,
          min_interval_minutes: int = 0,
          publish_hours: str = "",
          auto_prefix: str | None = None,
          exclude_prefix: str | None = None,
          now: float | None = None) -> tuple[bool, str]:
    """现在能不能投稿。返回 (能不能, 原因)。

    原因会写进日志/通知，方便知道「为什么没投」。

    `auto_daily_limit` 是**自动投递**单独的每日额度（只数自动投的，
    人工手动的不算）—— 用来给人工留一批额度。

    `auto_prefix` / `exclude_prefix` 让不同来源各算各的日额度
    （pixiv 用 "pixiv-"，yt2bili 用 exclude_prefix="pixiv-"）。
    滚动 24 小时那道闸门**不分账**，因为 B 站是按账号算的。
    """
    now = now or time.time()

    # 自适应惩罚优先：刚撞过频控，冷却时间比固定间隔管用
    remain = penalty_remaining()
    if remain > 0:
        return False, f"刚撞到 B 站投稿频控，还要等 {remain // 60} 分 {remain % 60} 秒"

    windows = parse_windows(publish_hours)
    now_hour = time.localtime(now).tm_hour + time.localtime(now).tm_min / 60.0
    if not in_windows(now_hour, windows):
        return False, f"现在不在投稿时段（{window_text(windows)}）"

    # 自动投递的每日额度（给人工留余量用的那把尺子）
    if auto_daily_limit and auto_daily_limit > 0:
        na = published_auto_today(manifest_path, now,
                                  prefix=auto_prefix, exclude_prefix=exclude_prefix)
        if na >= auto_daily_limit:
            return False, (f"今天自动已经投了 {na} 条，达到自动额度 {auto_daily_limit}"
                           f"（剩下的留给人工手动）")

    # 滚动 24 小时 —— B 站真正的限制（实测第 60 条开始被拒）
    if rolling_24h_limit and rolling_24h_limit > 0:
        n24 = published_last_24h(manifest_path, now)
        if n24 >= rolling_24h_limit:
            return False, (f"滚动 24 小时内已投 {n24} 条，达到上限 {rolling_24h_limit}"
                           f"（B 站第 60 条起就会拒）")

    if daily_limit and daily_limit > 0:
        n = published_today(manifest_path, now)
        if n >= daily_limit:
            return False, f"今天已经投了 {n} 条，达到上限 {daily_limit}"

    if min_interval_minutes and min_interval_minutes > 0:
        last = last_published_at(manifest_path)
        if last:
            gap = (now - last) / 60.0
            if gap < min_interval_minutes:
                return False, (f"距上次投稿才 {gap:.0f} 分钟，"
                               f"不到间隔 {min_interval_minutes} 分钟")

    return True, "可以投稿"


def describe(cfg: Any, manifest_path: str | Path) -> str:
    """给 Web 控制台/日志看的一句话说明。"""
    daily = int(cfg.get("upload.daily_limit", 0) or 0)
    roll = int(cfg.get("upload.rolling_24h_limit", 0) or 0)
    gap = int(cfg.get("upload.min_interval_minutes", 0) or 0)
    win = str(cfg.get("upload.publish_hours", "") or "")
    n = published_today(manifest_path)
    n24 = published_last_24h(manifest_path)
    txt = (f"今日已投 {n} 条")
    if daily:
        txt += f" / 自然日上限 {daily}"
    if roll:
        txt += f"；滚动 24 小时 {n24} / {roll}"
    if gap:
        txt += f"；最小间隔 {gap} 分钟"
    if win:
        txt += f"；时段 {win}"
    pen = penalty_remaining()
    if pen > 0:
        txt += f"；⚠ 频控冷却中，还剩 {pen // 60} 分 {pen % 60} 秒"
    return txt


# ── 自适应频控惩罚 ──────────────────────────────────────────────
# 撞到 B 站的投稿频控（137022「投稿过于频繁」）之后，
# 光靠固定间隔不够 —— 速率一高还是会撞。
# 这里改成「撞一次就往后推一次」，越撞等越久（指数退避），
# 投成功了再慢慢把惩罚降回来。
#
# 状态要落盘：守护进程每 2.8 小时重启一次，内存里的惩罚一归零就白撞了。
_PENALTY_UNTIL = 0.0
_PENALTY_LEVEL = 0
_PENALTY_FILE: Path | None = None
# 第一次撞：等 30 分钟。实测 B 站的频控窗口很长
# （2026-10-23 06:28 首次 137022，连续 2 小时 11 分钟都没解除），
# 所以起步就得给够，不然隔 10 分钟再撞一次纯属白等。
_PENALTY_BASE_SEC = 1800     # 第一次撞：等 30 分钟
_PENALTY_MAX_SEC = 8 * 3600  # 最多等 8 小时（实测日配额用尽时会长到这个量级）
# 按「窗口衰减」算出来的等待可以比指数退避更长（窗口里堆了几十条时，
# 真要等到它们陆续过期），但也不能无限等 —— 封顶 12 小时。
_PENALTY_WINDOW_MAX_SEC = 12 * 3600

# 今天撞了几次真·137022（只算 B 站真拒的，不算本地闸门）。
# 为什么不用惩罚等级代替：投成功一次 relax() 会减一档，"连撞两次"的语义就乱了。
# 这个计数只活在内存里 —— 进程重启就归零，代价是重启后可能多撞两次，
# 但惩罚等级本身还是落盘的，不会真的失控。
_STRIKES_TODAY = 0


def note_strike() -> int:
    """记一次真·频控，返回今天的累计次数。"""
    global _STRIKES_TODAY
    _STRIKES_TODAY += 1
    return _STRIKES_TODAY


def strikes_today() -> int:
    return _STRIKES_TODAY


def reset_strikes() -> None:
    """新的一天开始（生成名单时）归零。"""
    global _STRIKES_TODAY
    _STRIKES_TODAY = 0


def set_penalty_file(path: str | Path | None) -> None:
    """告诉模块惩罚状态存在哪。"""
    global _PENALTY_FILE, _PENALTY_UNTIL, _PENALTY_LEVEL
    _PENALTY_FILE = Path(path) if path else None
    _PENALTY_UNTIL = 0.0
    _PENALTY_LEVEL = 0
    if _PENALTY_FILE and _PENALTY_FILE.exists():
        try:
            raw = _PENALTY_FILE.read_text(encoding="utf-8").strip().split()
            if len(raw) >= 2:
                _PENALTY_UNTIL = float(raw[0])
                _PENALTY_LEVEL = int(raw[1])
        except Exception:  # noqa: BLE001
            _PENALTY_UNTIL = 0.0
            _PENALTY_LEVEL = 0


def _write_penalty() -> None:
    if not _PENALTY_FILE:
        return
    try:
        _PENALTY_FILE.parent.mkdir(parents=True, exist_ok=True)
        _PENALTY_FILE.write_text(f"{int(_PENALTY_UNTIL)} {_PENALTY_LEVEL}", encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log.warning("写频控惩罚状态失败（不影响）: %s", e)


def wait_until_window_below(manifest_path: str | Path, cap: int,
                            window_hours: int = 24) -> int:
    """算「滚动窗口里的投稿数降到 cap 以下」还要多少秒。

    为什么要它（2026-11-01 实锤）：撞了 137022 之后只等固定时长是没用的 ——
    窗口还没衰减完就重试，必然再撞，惩罚翻倍。那天从 07:56 的 30 分钟一路
    滚到 16:12 的 8 小时，中间撞了 25 次，还把共用同一本账的 pixiv 拖死。

    这里直接读账本的时间戳：要让数量从 n 降到 cap，得让最老的 (n-cap) 条
    过期，也就是第 (n-cap) 条的时间戳 + 24 小时。
    """
    if cap <= 0:
        return 0
    try:
        rows = read_manifest(manifest_path)
    except Exception:  # noqa: BLE001
        return 0
    now = time.time()
    horizon = now - window_hours * 3600
    stamps: list[float] = []
    for r in rows:
        raw = str(r.get("published_at") or "")
        try:
            t = time.mktime(time.strptime(raw, "%Y-%m-%d %H:%M:%S"))
        except Exception:  # noqa: BLE001
            continue
        if t > horizon:
            stamps.append(t)
    n = len(stamps)
    if n <= cap:
        return 0
    stamps.sort()
    k = n - cap                      # 需要过期掉这么多条
    if k <= 0 or k > len(stamps):
        return 0
    boundary = stamps[k - 1]         # 第 k 条（最老的 k 条里最新的那条）
    return max(0, int(boundary + window_hours * 3600 - now)) + 60


def penalize(manifest_path: str | Path | None = None, safe_cap: int = 0) -> int:
    """撞到频控了：把冷却往后推。返回这次要等多少秒。

    `manifest_path` + `safe_cap` 都给的时候，等待时长取两者较大值：
      · 指数退避（30 分钟 × 2ⁿ⁻¹，封顶 8 小时）
      · **滚动窗口真的降到 safe_cap 以下所需的时间**
    只靠前者远远不够 —— 窗口没衰减完就重试，等于自己给自己加刑。
    """
    global _PENALTY_UNTIL, _PENALTY_LEVEL
    _PENALTY_LEVEL = min(_PENALTY_LEVEL + 1, 8)
    note_strike()
    secs = min(_PENALTY_BASE_SEC * (2 ** (_PENALTY_LEVEL - 1)), _PENALTY_MAX_SEC)
    if manifest_path and safe_cap > 0:
        need = wait_until_window_below(manifest_path, safe_cap)
        if need > secs:
            log.warning("滚动 24 小时要到 %d 分钟后才降到 %d 条，按这个等",
                        need // 60, safe_cap)
            secs = min(need, _PENALTY_WINDOW_MAX_SEC)
    _PENALTY_UNTIL = time.time() + secs
    _write_penalty()
    log.warning("撞到 B 站投稿频控，%d 秒内不再投稿（连续第 %d 次）", secs, _PENALTY_LEVEL)
    return secs


def relax() -> None:
    """投成功了：惩罚降一档，慢慢恢复。"""
    global _PENALTY_LEVEL, _PENALTY_UNTIL
    if _PENALTY_LEVEL > 0:
        _PENALTY_LEVEL -= 1
        _write_penalty()


def penalty_remaining() -> int:
    """因为频控还要等多少秒（0 = 不用等）。"""
    return max(0, int(_PENALTY_UNTIL - time.time()))


def penalty_level() -> int:
    """当前惩罚档位（连续撞了几次）。"""
    return _PENALTY_LEVEL

