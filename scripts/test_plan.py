"""「每日名单」的离线测试。

覆盖：
  1. 换日时刻（04:00 前后算哪一天）
  2. 选名单：栏目配额优先 + 缺额从别的栏目补
  3. 名单落盘 / 标记 / 完成判定
  4. 结果归类：已投 / 作废 / 频控重试 / 处理中
  5. 守护进程接入：生成名单、投完作废旧名单（不结转次日）

Usage: python scripts\\test_plan.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import plan  # noqa: E402
from yt2bili.config import Config  # noqa: E402
from yt2bili.daemon import Daemon  # noqa: E402
from yt2bili.state import StateStore, VideoRecord  # noqa: E402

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


def rec(vid: str, section: str, views: int, status: str = "discovered",
        bvid: str = "", error: str = "") -> VideoRecord:
    return VideoRecord(
        video_id=vid, status=status, title=f"title-{vid}", bvid=bvid,
        error=error, meta={"section": section, "views": views},
    )


def test_day_key() -> None:
    print("\n[1] 换日时刻")
    cfg = Config({"plan": {"hour": 4}})
    d = lambda s: plan.day_key(cfg, now=datetime.strptime(s, "%Y-%m-%d %H:%M:%S").timestamp())
    check("03:59 还算前一天", d("2026-10-28 03:59:00") == "2026-10-27", d("2026-10-28 03:59:00"))
    check("04:00 算新一天", d("2026-10-28 04:00:00") == "2026-10-28", d("2026-10-28 04:00:00"))
    check("中午还是当天", d("2026-10-28 12:30:00") == "2026-10-28")
    check("23:59 还是当天", d("2026-10-28 23:59:00") == "2026-10-28")
    cfg2 = Config({"plan": {"hour": 0}})
    check("hour=0 时按自然日", plan.day_key(cfg2, now=datetime.strptime(
        "2026-10-28 00:10:00", "%Y-%m-%d %H:%M:%S").timestamp()) == "2026-10-28")


def test_select() -> None:
    print("\n[2] 选名单：配额优先 + 缺额补满")
    rules = [{"name": "A", "daily_limit": 2},
             {"name": "B", "daily_limit": 2}]
    cands = [rec("a1", "A", 100), rec("a2", "A", 90),
             rec("a3", "A", 80), rec("a4", "A", 70),
             rec("b1", "B", 10), rec("b2", "B", 9)]
    picked = plan.select_items(cands, rules, 4)
    ids = [v.video_id for v in picked]
    check("总数按上限", len(picked) == 4, str(ids))
    check("配额内各取 2 条", ids.count("a1") + ids.count("a2") == 2 and
          "b1" in ids and "b2" in ids, str(ids))
    check("栏目内按播放量优先", "a1" in ids and "a4" not in ids, str(ids))

    # 缺额从别的栏目补：A 只有 1 条，B 只有 1 条，C 有 3 条（C 没配额）
    cands2 = [rec("a1", "A", 100), rec("b1", "B", 10),
              rec("c1", "C", 500), rec("c2", "C", 400), rec("c3", "C", 300)]
    picked2 = plan.select_items(cands2, rules, 4)
    ids2 = [v.video_id for v in picked2]
    check("缺额用其它栏目补满", len(picked2) == 4, str(ids2))
    check("补位按播放量从高到低", ids2[2:] == ["c1", "c2"], str(ids2))

    # 无栏目的老视频（频道 RSS）一律不进名单（策略 A）
    cands3 = [rec("x", "", 99999)] + [rec(f"a{i}", "A", 100 - i) for i in range(4)]
    picked3 = plan.select_items(cands3, rules, 3)
    check("无栏目老视频不抢名额", "x" not in [v.video_id for v in picked3],
          str([v.video_id for v in picked3]))
    picked4 = plan.select_items(cands3, rules, 6)
    check("名额够也不收无栏目的",
          [v.video_id for v in picked4] == ["a0", "a1", "a2", "a3"],
          str([v.video_id for v in picked4]))
    check("只有无栏目候选时名单为空",
          plan.select_items([rec("x", "", 1), rec("y", "", 2)], rules, 10) == [])

    check("空候选返回空", plan.select_items([], rules, 10) == [])


def test_store() -> None:
    print("\n[3] 名单落盘 / 标记 / 完成")
    with tempfile.TemporaryDirectory(prefix="yt2bili_plan_") as td:
        cfg = Config({"plan": {"enabled": True, "hour": 4, "size": 3},
                      "logdir": td})
        items = plan.select_items(
            [rec("a", "A", 1), rec("b", "B", 2), rec("c", "C", 3)],
            [{"name": "A", "daily_limit": 0}, {"name": "B", "daily_limit": 0},
             {"name": "C", "daily_limit": 0}], 3)
        p = plan.new_plan(cfg, "2026-10-28", items, limit=3)
        plan.save(cfg, p)
        loaded = plan.load(cfg)
        check("能读回来", loaded is not None and len(loaded["items"]) == 3)
        check("初始待投 3 条", len(plan.pending(loaded)) == 3)
        check("没投完不算完成", not plan.done(loaded))

        plan.mark(loaded, "a", "published", bvid="BV1xx")
        check("标记后不再待投", len(plan.pending(loaded)) == 2)
        plan.mark(loaded, "b", "dropped", note="测试作废")
        plan.mark(loaded, "c", "dropped")
        check("全部有结论=完成", plan.done(loaded))
        check("summary 统计正确",
              "投出 1" in plan.summary(loaded) and "作废 2" in plan.summary(loaded),
              plan.summary(loaded))

        # 重复 mark 不会把已有结论改回 pending
        plan.mark(loaded, "a", "pending")
        check("结论不回退", plan.item_of(loaded, "a")["outcome"] == "published")

        check("空名单不算完成", not plan.done({"items": []}))
        check("没有名单 summary 兜底", plan.summary(None) == "没有名单")


def test_settle() -> None:
    print("\n[4] 结果归类")
    p = plan.new_plan(Config({"plan": {}}), "2026-10-28",
                      [rec("v", "A", 1)], limit=1)
    check("已投出去 → published",
          plan.settle(None, p, rec("v", "A", 1, status="cleaned", bvid="BV1")) == "published")
    p = plan.new_plan(Config({"plan": {}}), "2026-10-28", [rec("v", "A", 1)], limit=1)
    check("频控失败 → retry（不作废）",
          plan.settle(None, p, rec("v", "A", 1, status="failed",
                                   error="撞到 B 站投稿频控，还要等 30 分")) == "retry")
    p = plan.new_plan(Config({"plan": {}}), "2026-10-28", [rec("v", "A", 1)], limit=1)
    check("普通失败 → dropped",
          plan.settle(None, p, rec("v", "A", 1, status="failed", error="下载失败")) == "dropped")
    p = plan.new_plan(Config({"plan": {}}), "2026-10-28", [rec("v", "A", 1)], limit=1)
    check("被过滤 → dropped",
          plan.settle(None, p, rec("v", "A", 1, status="skipped", error="标题是中文")) == "dropped")
    p = plan.new_plan(Config({"plan": {}}), "2026-10-28", [rec("v", "A", 1)], limit=1)
    check("处理中 → pending",
          plan.settle(None, p, rec("v", "A", 1, status="localizing")) == "pending")


def test_daemon() -> None:
    print("\n[5] 守护进程接入")
    with tempfile.TemporaryDirectory(prefix="yt2bili_plan_d_") as td:
        td = Path(td)
        db = td / "state.db"
        cfg = Config({
            "plan": {"enabled": True, "hour": 4, "size": 4},
            "sections": {"enabled": True, "rules": [
                {"name": "A", "daily_limit": 2},
                {"name": "B", "daily_limit": 2},
            ]},
            "daemon": {"max_pending": 20},
            "upload": {"auto_daily_limit": 45},
            "logdir": str(td / "logs"),
            "workdir": str(td / "work"),
            "state": {"db": str(db)},
        })
        (td / "logs").mkdir()
        d = Daemon(cfg, interval=1, workers=1)
        state = d.state
        state.upsert_video("a1", status="discovered", meta={"section": "A", "views": 100})
        state.upsert_video("a2", status="discovered", meta={"section": "A", "views": 90})
        state.upsert_video("a3", status="discovered", meta={"section": "A", "views": 80})
        state.upsert_video("b1", status="discovered", meta={"section": "B", "views": 10})
        state.upsert_video("b2", status="discovered", meta={"section": "B", "views": 9})
        state.upsert_video("b3", status="discovered", meta={"section": "B", "views": 8})

        check("名单能生成", d._ensure_plan() is True)
        check("名单条数=4", len(d._plan["items"]) == 4, str([i["video_id"] for i in d._plan["items"]]))
        check("名单文件已落盘", plan.path_for(cfg).exists())
        check("重复调用不会重建", d._ensure_plan() and len(d._plan["items"]) == 4)

        # 第 1 条已经投出去 → 名单里算 published，不再排
        first = d._plan["items"][0]["video_id"]
        state.upsert_video(first, status="cleaned", bvid="BV1test")
        pending = d._plan_pending()
        check("已投出的从待投里剔除", len(pending) == 3, str([v.video_id for v in pending]))
        check("已投出的标记 published",
              plan.item_of(d._plan, first)["outcome"] == "published")

        # 收盘：剩下的直接作废，且状态库标 skipped（不结转次日）
        rest = [v.video_id for v in pending]
        d._close_plan(d._plan, "当日名单未投完，不结转")
        check("名单已关闭", d._plan.get("closed") is True)
        check("全部有结论=完成", plan.done(d._plan))
        check("剩余条目 dropped",
              all(plan.item_of(d._plan, x)["outcome"] == "dropped" for x in rest))
        statuses = [state.get_video(x).status for x in rest]
        check("状态库标 skipped", all(s == "skipped" for s in statuses), str(statuses))
        disc = {v.video_id for v in state.list_videos(["discovered"])}
        check("作废的不回流候选池", not (set(rest) & disc), str(set(rest) & disc))

        d.close()


def test_run_exits_when_plan_done() -> None:
    print("\n[6] 名单投完：直接退出，且不重复补货")
    with tempfile.TemporaryDirectory(prefix="yt2bili_plan_r_") as td:
        td = Path(td)
        (td / "logs").mkdir()
        cfg = Config({
            "plan": {"enabled": True, "hour": 4, "size": 1},
            "sections": {"enabled": True, "rules": [
                {"name": "A", "daily_limit": 1}]},
            "daemon": {"max_pending": 20, "active_hours": ""},
            "upload": {"auto_daily_limit": 45},
            "logdir": str(td / "logs"),
            "workdir": str(td / "work"),
            "state": {"db": str(td / "state.db")},
        })
        d = Daemon(cfg, interval=1)
        d.state.upsert_video("a1", status="discovered",
                             meta={"section": "A", "views": 1})
        check("能生成名单", d._ensure_plan() is True)
        d.state.upsert_video("a1", status="cleaned", bvid="BVdone")
        d._plan_pending()
        check("名单已完成", d._plan_finished() is True)

        calls: list = []
        d.discover = lambda proxy=None: (calls.append(1), [])[1]
        d._mark_plan_done()
        rc = d.run()
        check("run() 正常退出", rc == 0, str(rc))
        check("今天已补过货就不再发现", calls == [], str(calls))
        hb = json.loads((td / "logs" / "heartbeat.json").read_text(encoding="utf-8"))
        check("心跳收尾为 stopped", hb.get("state") == "stopped", str(hb.get("state")))
        d.close()


def main() -> int:
    test_day_key()
    test_select()
    test_store()
    test_settle()
    test_daemon()
    test_run_exits_when_plan_done()
    print(f"\n合计 {OK} 通过，{FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
