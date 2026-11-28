"""自检：投递数对账 + 稿件可见性。

为什么加（2026-11-02）：pixiv 那边的 `pixiv_guard.ps1` 有两条我们一直没做的检查，
都是"投完之后"才暴露的问题：

  B. **投递数对账** —— 当天名单说投了 N 条，账本里真的有 N 条吗？
     差的那几条去哪了（作废 / 失败 / 卡住）？
  E. **稿件可见性** —— 最近几天的稿件在 B 站还在不在？
     版权投诉被删、审核退回、账号被限制，日志里都是"投稿成功"，
     但观众点进去是 404。

用法：
    python scripts/selfcheck.py            # 检查（有问题会写 alerts.jsonl）
    python scripts/selfcheck.py --dry      # 只打印，不落告警
    python scripts/selfcheck.py --days 3   # 稿件可见性往前查几天

结果同时写 `logs/health_status.json`（覆盖式快照，给巡检/人看）。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from yt2bili import config as cfg_mod, notify, plan, ratelimit  # noqa: E402

CONFIG = ROOT / "config.yaml"
BILI_VIEW = "https://api.bilibili.com/x/web-interface/view"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
           "Referer": "https://www.bilibili.com"}


def check_plan(cfg) -> tuple[dict, list[dict]]:
    """名单 vs 账本对账。返回 (摘要, 问题列表)。"""
    day = plan.day_key(cfg)
    p = plan.load(cfg)
    summary: dict = {"day": day, "plan_day": (p or {}).get("day")}
    problems: list[dict] = []

    if not p or p.get("day") != day:
        summary["note"] = "今天没有名单（还没到点生成或已换日），跳过对账"
        return summary, problems

    items = p.get("items") or []
    counts: dict[str, int] = {}
    for it in items:
        counts[str(it.get("outcome") or "pending")] = counts.get(str(it.get("outcome") or "pending"), 0) + 1
    summary.update({"total": len(items), "counts": counts})

    manifest = cfg.get("cleanup.manifest")
    today_rows = [r for r in ratelimit.read_manifest(manifest)
                  if str(r.get("published_at") or "").startswith(day)]
    # 只拿「名单里那几条」的账本记录来对账。
    # 人工补投 / 探测投稿（auto=False、不在名单里）不算 ——
    # 2026-11-02 实测：那天有一条手动试投，账本 4 条、名单 3 条，
    # 被误报成「投递数对不上」。
    plan_ids = {str(it.get("video_id") or "") for it in items}
    in_plan = [r for r in today_rows if str(r.get("video_id") or "") in plan_ids]
    summary["manifest_today"] = len(in_plan)
    manual = len(today_rows) - len(in_plan)
    if manual:
        summary["manifest_manual"] = manual

    if counts.get("published", 0) != len(in_plan):
        problems.append({
            "title": "投递数对不上",
            "msg": f"名单里投出 {counts.get('published', 0)} 条，"
                   f"账本里属于这份名单的只有 {len(in_plan)} 条"
                   f"（另有 {manual} 条不在名单内）",
        })

    pending = counts.get("pending", 0)
    # 18:10 跑的时候投稿窗口（11:00-23:00）还没关，还有几条待投是**正常的**，
    # 这时候报"名单还没投完"纯属噪音（2026-11-03 实测）。只在窗口关了之后才算问题。
    window_closed = True
    hours = str(cfg.get("upload.publish_hours", "") or "").strip()
    if hours:
        try:
            from yt2bili import ratelimit as _rl

            windows = _rl.parse_windows(hours)
            lt = time.localtime()
            now_hour = lt.tm_hour + lt.tm_min / 60.0
            window_closed = not _rl.in_windows(now_hour, windows)
        except Exception:  # noqa: BLE001
            window_closed = True
    if pending and window_closed:
        problems.append({
            "title": "名单还没投完",
            "msg": f"投稿窗口已关，名单里还有 {pending} 条没投（换日会作废，不结转）",
        })
    return summary, problems


def check_visibility(cfg, days: int = 2, limit: int = 40) -> tuple[list[dict], int]:
    """最近 N 天的稿件在 B 站还在不在。返回 (问题列表, 检查条数)。"""
    try:
        import requests
    except Exception:  # noqa: BLE001
        return [{"title": "可见性检查跳过", "msg": "没装 requests"}], 0

    manifest = cfg.get("cleanup.manifest")
    cutoff = time.time() - days * 86400
    rows = []
    for r in ratelimit.read_manifest(manifest):
        raw = str(r.get("published_at") or "")
        try:
            ts = time.mktime(time.strptime(raw, "%Y-%m-%d %H:%M:%S"))
        except Exception:  # noqa: BLE001
            continue
        if ts >= cutoff and r.get("bvid") and not r.get("deleted"):
            # 2026-11-12：档位还没到的稿件根本不该查 —— 刚投出去的一瞬间
            # B 站返回 62002（审核中/未放出），一查一个"不可见"，纯噪音。
            # （11-12 08:10 就误报了当天 06:33 投、09:00 才上线的那条。）
            try:
                slot = str(r.get("publish_at") or "")
                if slot:
                    slot_ts = time.mktime(time.strptime(slot, "%Y-%m-%d %H:%M:%S"))
                    if slot_ts > time.time() + 300:      # 留 5 分钟余量
                        continue
            except Exception:  # noqa: BLE001
                pass
            rows.append(r)

    rows = rows[-limit:]
    problems: list[dict] = []
    checked = 0
    for r in rows:
        bvid = str(r["bvid"])
        try:
            resp = requests.get(BILI_VIEW, params={"bvid": bvid},
                                headers=HEADERS, timeout=15).json()
        except Exception as e:  # noqa: BLE001
            problems.append({"title": "可见性检查失败", "msg": f"{bvid} 请求异常：{str(e)[:80]}"})
            continue
        checked += 1
        code = resp.get("code")
        # 62003 =「稿件已审核通过，等待发布中」—— 定时发布的稿件上线前就是这个码，
        # 属于**正常状态**，不是不可见（2026-11-03 实测：18:10 一跑，当天还没到点的
        # 4 条全被报成"不可见"，纯噪音）。
        # 62002 =「稿件不可见」—— 刚投出去还在审核时也返回这个码，
        # 所以「投出去不到 2 小时」的稿件同样跳过，避免把审核中等成被打回
        # （2026-11-12 实测：06:33 投、09:00 上线的稿件在 08:10 被误报）。
        if code == 62003:
            continue
        if code == 62002:
            try:
                age = time.time() - time.mktime(
                    time.strptime(str(r.get("published_at") or ""), "%Y-%m-%d %H:%M:%S"))
            except Exception:  # noqa: BLE001
                age = 0
            if age < 2 * 3600:
                continue
        if code != 0:
            problems.append({
                "title": "稿件不可见",
                "msg": f"{bvid}（{str(r.get('title') or '')[:24]}）"
                       f"code={code} {resp.get('message')}",
            })
            continue
        data = resp.get("data") or {}
        state = data.get("state")
        # state: 0 正常；-6 审核中；-100 已删除；其它负数多为不可见
        if state not in (0,):
            problems.append({
                "title": "稿件状态异常",
                "msg": f"{bvid}（{str(r.get('title') or '')[:24]}）state={state} "
                       f"{data.get('state_desc') or ''}".strip(),
            })
        time.sleep(0.25)      # 别把公开接口打急了
    return problems, checked


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=2, help="稿件可见性往前查几天（默认 2）")
    ap.add_argument("--dry", action="store_true", help="只打印，不写告警")
    args = ap.parse_args()

    cfg = cfg_mod.Config.load(CONFIG)
    plan_sum, problems = check_plan(cfg)
    vis_problems, checked = check_visibility(cfg, days=args.days)
    problems += vis_problems

    result = {
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "plan": plan_sum,
        "visibility_checked": checked,
        "problems": problems,
    }
    out = Path(cfg.logdir) / "health_status.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    if not args.dry:
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[自检] {result['checked_at']}")
    print(f"  名单：{plan_sum.get('counts') or plan_sum.get('note')}"
          f"｜账本今天 {plan_sum.get('manifest_today', '-')} 条")
    print(f"  可见性：检查 {checked} 条稿件（往前 {args.days} 天）")

    if not problems:
        print("  ✅ 没有发现问题")
        return 0

    print(f"  ❌ {len(problems)} 个问题：")
    for p in problems:
        print(f"     · {p['title']}：{p['msg']}")
        if not args.dry:
            notify.alert(cfg, p["title"], p["msg"])
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
