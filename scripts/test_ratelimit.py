"""投稿限频 / 择时的单测。

三道闸：
  · daily_limit           一天最多投几条
  · min_interval_minutes  两次投稿至少隔多久
  · publish_hours         只在什么时段投

关键行为：不满足条件时是「这轮不投」，而不是「跳过这条视频」——
队列要原地留着，下轮再试。
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import ratelimit  # noqa: E402

OK = 0
FAIL = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✅ {label}" + (f"  {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  ❌ {label}  {detail}")


def _write_manifest(path: Path, records: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records),
                    encoding="utf-8")


def test_windows() -> None:
    print("\n[1] 发布时间窗口解析")
    w = ratelimit.parse_windows("09:00-23:00")
    check("单个窗口", w == [(9.0, 23.0)], str(w))

    w = ratelimit.parse_windows("09:00-12:00,14:00-23:00")
    check("多段窗口", w == [(9.0, 12.0), (14.0, 23.0)], str(w))

    w = ratelimit.parse_windows("23:00-02:00")
    check("跨零点拆两段", w == [(23.0, 24.0), (0.0, 2.0)], str(w))

    check("空 = 不限制", ratelimit.parse_windows("") is None)
    check("看不懂的忽略", ratelimit.parse_windows("abc") is None)

    w = ratelimit.parse_windows("09:00-23:00")
    check("窗口内", ratelimit.in_windows(12.0, w) is True)
    check("窗口外", ratelimit.in_windows(23.5, w) is False)
    check("没有窗口 = 一直可以", ratelimit.in_windows(3.0, None) is True)


def test_daily_limit(tmp: Path) -> None:
    print("\n[2] 每日上限")
    mf = tmp / "m1.jsonl"
    today = time.strftime("%Y-%m-%d")
    _write_manifest(mf, [
        {"published_at": f"{today} 10:00:00", "bvid": "a"},
        {"published_at": f"{today} 11:00:00", "bvid": "b"},
        {"published_at": "2020-01-01 09:00:00", "bvid": "c"},
    ])
    check("今天投了 2 条", ratelimit.published_today(mf) == 2, str(ratelimit.published_today(mf)))

    ok, why = ratelimit.check(mf, daily_limit=5)
    check("没到上限可以投", ok is True, why)

    ok, why = ratelimit.check(mf, daily_limit=2)
    check("到上限就停", ok is False, why)
    check("说清楚为什么停", "上限" in why, why)

    ok, why = ratelimit.check(mf, daily_limit=0)
    check("上限 0 = 不限", ok is True, why)


def test_min_interval(tmp: Path) -> None:
    print("\n[3] 最小间隔")
    mf = tmp / "m2.jsonl"
    now = time.time()
    recent = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 600))
    _write_manifest(mf, [{"published_at": recent, "bvid": "a"}])

    ok, why = ratelimit.check(mf, min_interval_minutes=30)
    check("10 分钟前投过，间隔 30 分钟 -> 停", ok is False, why)
    check("说清楚差多少", "分钟" in why, why)

    ok, why = ratelimit.check(mf, min_interval_minutes=5)
    check("间隔只要 5 分钟 -> 可以", ok is True, why)

    mf2 = tmp / "m3.jsonl"
    _write_manifest(mf2, [])
    ok, why = ratelimit.check(mf2, min_interval_minutes=60)
    check("一条都没投过 -> 可以", ok is True, why)


def test_combined(tmp: Path) -> None:
    print("\n[4] 三道闸一起看（固定时间，不依赖墙上时钟）")
    mf = tmp / "m4.jsonl"
    # 固定在 2026-01-15 12:00（落在 09:00-23:00 之内）
    now = time.mktime(time.strptime("2026-01-15 12:00:00", "%Y-%m-%d %H:%M:%S"))
    _write_manifest(mf, [{"published_at": "2026-01-15 10:00:00", "bvid": "a"}])

    ok, why = ratelimit.check(mf, daily_limit=1, min_interval_minutes=0,
                               publish_hours="09:00-23:00", now=now)
    check("上限先拦下", ok is False and "上限" in why, why)

    ok, why = ratelimit.check(mf, daily_limit=0, min_interval_minutes=0,
                               publish_hours="03:00-04:00", now=now)
    check("时段也能拦下", ok is False and "时段" in why, why)

    ok, why = ratelimit.check(mf, daily_limit=0, min_interval_minutes=0,
                               publish_hours="", now=now)
    check("都不设就随便投", ok is True, why)

    ok, why = ratelimit.check(mf, daily_limit=0, min_interval_minutes=180,
                               publish_hours="", now=now)
    check("最小间隔也能拦下", ok is False and "间隔" in why, why)


def test_describe(tmp: Path) -> None:
    print("\n[5] 给界面看的说明")
    from yt2bili.config import Config
    mf = tmp / "m5.jsonl"
    today = time.strftime("%Y-%m-%d")
    _write_manifest(mf, [{"published_at": f"{today} 10:00:00", "bvid": "a"}])
    cfg = Config.load(overrides={
        "upload.daily_limit": 3,
        "upload.min_interval_minutes": 60,
        "upload.publish_hours": "09:00-23:00",
    })
    txt = ratelimit.describe(cfg, mf)
    check("写了今日条数", "今日已投 1 条" in txt, txt)
    check("写了上限", "上限 3" in txt, txt)
    check("写了时段", "09:00-23:00" in txt, txt)


def test_rolling_24h(tmp: Path) -> None:
    print("\n[14] 滚动 24 小时上限（B 站真正的限制）")
    mf = tmp / "m24.jsonl"
    now = time.time()
    recs = []
    # 造 59 条：30 条在窗口内、29 条在 25 小时前（窗口外）
    for i in range(30):
        t = now - 3600 * 5 - i * 60
        recs.append({"published_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)),
                     "bvid": f"in{i}"})
    for i in range(29):
        t = now - 3600 * 25 - i * 60
        recs.append({"published_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)),
                     "bvid": f"out{i}"})
    mf.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs), encoding="utf-8")

    n24 = ratelimit.published_last_24h(mf, now)
    check("窗口内 30 条 / 窗口外 29 条", n24 == 30, str(n24))
    check("窗口外的旧稿不计入（自然日模型会算成 59）", n24 != 59, str(n24))

    ok, why = ratelimit.check(mf, rolling_24h_limit=55, now=now)
    check("30 < 55 可以投", ok is True, why)
    ok, why = ratelimit.check(mf, rolling_24h_limit=25, now=now)
    check("30 >= 25 拦下", ok is False, why)
    check("说清楚是滚动窗口", "滚动 24 小时" in why, why)


def test_deleted_not_counted(tmp: Path) -> None:
    print("\n[?] 已经被用户在 B 站删掉的稿：不再占额度")
    mf = tmp / "deleted.jsonl"
    now = time.time()
    recs = []
    for i in range(5):
        recs.append({"published_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 3600)),
                     "bvid": f"keep{i}", "section": "热点"})
    # 其中 2 条被用户删了
    recs[0]["deleted"] = True
    recs[1]["deleted"] = True
    mf.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs), encoding="utf-8")

    n24 = ratelimit.published_last_24h(mf, now)
    check("滚动 24 小时只算没删的 3 条", n24 == 3, str(n24))
    ntoday = ratelimit.published_today(mf, now)
    check("今天也只算 3 条", ntoday == 3, str(ntoday))

    from yt2bili import sections

    c = sections.counts_today(mf)
    check("栏目计数也只算 3 条", c.get("热点") == 3, str(c))

    # 但记录本身要保留 —— 查重还靠它挡住重复投稿
    from yt2bili.upload import _local_manifest_match

    bvid = _local_manifest_match("", "热点标题")
    check("记录还在（查重不靠它就可能重复投稿）",
          len(mf.read_text(encoding="utf-8")) > 0)
    _ = bvid


def test_auto_quota_vs_manual(tmp: Path) -> None:
    print("\n[?] 自动额度 vs 人工额度：自动不能把额度吃光")
    mf = tmp / "autoq.jsonl"
    now = time.time()
    recs = []
    # 45 条自动 + 5 条人工，全是今天
    for i in range(45):
        recs.append({"published_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                     "bvid": f"auto{i}", "auto": True})
    for i in range(5):
        recs.append({"published_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                     "bvid": f"man{i}", "auto": False})
    mf.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs), encoding="utf-8")

    check("自动 45 条", ratelimit.published_auto_today(mf, now) == 45,
          str(ratelimit.published_auto_today(mf, now)))
    check("总量 50 条", ratelimit.published_last_24h(mf, now) == 50,
          str(ratelimit.published_last_24h(mf, now)))

    # 自动：撞自动额度 → 拦
    ok, why = ratelimit.check(mf, auto_daily_limit=45, rolling_24h_limit=55, now=now)
    check("自动投到 45 条后被拦", ok is False, why)
    check("说清楚是自动额度", "自动" in why, why)

    # 人工：不占自动额度 → 还能投（总量 50 < 55）
    ok, why = ratelimit.check(mf, auto_daily_limit=0, rolling_24h_limit=55, now=now)
    check("人工不受自动额度限制", ok is True, why)

    # 人工把总量也填满 → 拦
    for i in range(10):
        recs.append({"published_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                     "bvid": f"man2{i}", "auto": False})
    mf.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs), encoding="utf-8")
    ok, why = ratelimit.check(mf, auto_daily_limit=0, rolling_24h_limit=55, now=now)
    check("人工把总量填到 55 也被拦", ok is False, why)
    check("说清楚是滚动窗口", "滚动 24 小时" in why, why)

    # 老记录没有 auto 字段 → 当成自动（保守，宁可少投）
    mf2 = tmp / "legacy.jsonl"
    mf2.write_text(json.dumps({"published_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                               "bvid": "legacy1"}), encoding="utf-8")
    check("老记录（没 auto 字段）算自动", ratelimit.published_auto_today(mf2, now) == 1)


def test_local_gate_not_penalized() -> None:
    """只有真的撞到 B 站才加档，本地闸门不能自己给自己加刑。

    2026-10-28 实测：本地惩罚冷却期间两条在飞的视频各调了一次 penalize，
    档位从 5 抬到 6，冷却时间从 8 小时续到 16 小时（封顶后 8 小时）。
    """
    print("\n[8] 本地闸门 vs 真频控（决定要不要 penalize）")
    from yt2bili import upload

    real = upload.RateLimitError(
        "接口返回错误代码：137022，信息：投稿过于频繁，请稍后再试。")
    check("真 137022 → 要加档", upload.is_rate_limited(real) is True)

    local_penalty = upload.RateLimitError(
        "刚撞到 B 站投稿频控，还要等 476 分 51 秒")
    check("本地冷却 → 不加档", upload.is_rate_limited(local_penalty) is False)

    local_quota = upload.RateLimitError(
        "今天自动已经投了 45 条，达到自动额度 45（剩下的留给人工手动）")
    check("额度满 → 不加档", upload.is_rate_limited(local_quota) is False)

    local_interval = upload.RateLimitError(
        "距上次投稿才 2 分钟，不到间隔 4 分钟")
    check("间隔不够 → 不加档", upload.is_rate_limited(local_interval) is False)

    cdn = upload.RateLimitError("HTTP 406 Not Acceptable")
    check("406（CDN 拒分片）→ 加档", upload.is_rate_limited(cdn) is True)


def main() -> int:
    print("=== 投稿限频 / 择时 ===")
    test_windows()
    with tempfile.TemporaryDirectory(prefix="yt2bili_rate_") as td:
        tmp = Path(td)
        test_daily_limit(tmp)
        test_min_interval(tmp)
        test_combined(tmp)
        test_describe(tmp)
    with tempfile.TemporaryDirectory(prefix="yt2bili_roll24_") as td:
        test_rolling_24h(Path(td))
    with tempfile.TemporaryDirectory(prefix="yt2bili_del_") as td:
        test_deleted_not_counted(Path(td))
    with tempfile.TemporaryDirectory(prefix="yt2bili_autoq_") as td:
        test_auto_quota_vs_manual(Path(td))
    test_local_gate_not_penalized()
    print(f"\n结果：{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
