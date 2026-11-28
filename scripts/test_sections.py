"""栏目（sections）的单测。

重点三件事：
  1. 官方频道要能认出来（游戏 PV、官方公告不要）
  2. **不能误伤 UP 主**（频道名里带游戏名的不一定是官方）
  3. 每日配额按栏目各算各的
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Windows 控制台默认 GBK，打不出 ✅/❌ 会直接 UnicodeEncodeError
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

from yt2bili import sections  # noqa: E402
from yt2bili.config import Config  # noqa: E402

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


RULE = {
    "name": "守望先锋与炉石",
    "daily_limit": 15,
    "queries": ["hearthstone", "overwatch"],
    "min_views": 0,
    "max_age_days": 0,
    "min_duration": 0,
    "max_duration": 0,
    "skip_keywords": [],
    "exclude_channels": ["Hearthstone", "炉石", "炉石传说", "Overwatch", "暴雪"],
}


def test_official_channel() -> None:
    print("\n[1] 官方频道识别")
    for name in ("Hearthstone", "炉石", "炉石传说", "Overwatch", "暴雪"):
        check(f"「{name}」是官方", sections.is_official_channel(name, RULE) is True)
    check("「Hearthstone 官方」是官方",
          sections.is_official_channel("Hearthstone 官方", RULE) is True)
    check("「Hearthstone Official」是官方",
          sections.is_official_channel("Hearthstone Official", RULE) is True)
    print("  —— 下面这些是 UP 主，不能被误伤 ——")
    for name in ("炉石盒子", "老酒馆的炉石教学", "Overwatch  clips", "小 hearthstone 玩家",
                 "暴雪游戏解说", "炉石传说卡牌分析"):
        check(f"「{name}」不是官方",
              sections.is_official_channel(name, RULE) is False)
    check("空频道名不算官方", sections.is_official_channel("", RULE) is False)


def test_official_genshin() -> None:
    print("\n[2] 原神/二次元的官方号")
    rule = {
        "name": "原神与二次元",
        "exclude_channels": ["Genshin Impact", "Genshin", "原神", "miHoYo",
                              "崩坏", "Arknights", "少女前线", "Azur Lane"],
    }
    for name in ("Genshin Impact", "原神", "miHoYo", "崩坏", "Arknights",
                 "少女前线", "Azur Lane"):
        check(f"「{name}」是官方", sections.is_official_channel(name, rule) is True)
    for name in ("原神UP主", "某某的提瓦特日常", "arknights 攻略", "碧蓝航线 捡垃圾"):
        check(f"「{name}」不是官方",
              sections.is_official_channel(name, rule) is False)


def test_counts_and_remaining(tmp: Path) -> None:
    print("\n[3] 每日配额按栏目各算各的")
    mf = tmp / "m.jsonl"
    today = time.strftime("%Y-%m-%d")
    yest = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
    recs = []
    for i in range(3):
        recs.append({"published_at": f"{today} 10:0{i}:00", "section": "热点",
                     "bvid": f"a{i}"})
    recs.append({"published_at": f"{today} 11:00:00", "section": "守望先锋与炉石",
                 "bvid": "b0"})
    recs.append({"published_at": f"{yest} 12:00:00", "section": "热点", "bvid": "z0"})
    mf.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs), encoding="utf-8")

    counts = sections.counts_today(mf)
    check("热点今天 3 条", counts.get("热点") == 3, str(counts))
    check("守望先锋与炉石今天 1 条", counts.get("守望先锋与炉石") == 1, str(counts))
    check("昨天的稿不计入", counts.get("热点") == 3)
    check("热点还剩 12", sections.remaining(mf, "热点", 15) == 12,
          str(sections.remaining(mf, "热点", 15)))
    check("守望先锋还剩 14", sections.remaining(mf, "守望先锋与炉石", 15) == 14)
    check("limit=0 表示不限", sections.remaining(mf, "热点", 0) > 1000)
    check("没投过的栏目剩满额", sections.remaining(mf, "高达与拼装模型", 15) == 15)


def test_load_rules_and_query() -> None:
    print("\n[4] 配置解析与关键词命中")
    cfg = Config.load(overrides={
        "sections.enabled": True,
        "sections.rules": [
            {"name": "热点", "daily_limit": 15, "queries": ["AI tools"]},
            {"name": "高达与拼装模型", "daily_limit": 15, "queries": ["gunpla", "高达"],
             "exclude_channels": ["Gundam"]},
        ],
    })
    rules = sections.load_rules(cfg)
    check("读到 2 个栏目", len(rules) == 2, str(len(rules)))
    check("栏目名对", rules[0]["name"] == "热点")
    check("配额读到了", rules[0]["daily_limit"] == 15)
    check("查询词读到了", rules[1]["queries"] == ["gunpla", "高达"], str(rules[1]["queries"]))
    check("命中查询词", sections.match_query("最新 gunpla 制作", None, ["gunpla"]) == "gunpla")
    check("没命中", sections.match_query("随便什么", None, ["gunpla"]) is None)
    check("标签也能命中",
          sections.match_query("标题无关", ["Gundam"], ["gundam"]) == "gundam")

    off = Config.load(overrides={"sections.enabled": False})
    check("关掉就没有栏目", sections.load_rules(off) == [])


def test_rank_pending() -> None:
    print("\n[5] 队列排序：栏目轮转 + 栏目内按热度")
    def mk(vid, sec, views):
        return SimpleNamespace(video_id=vid,
                               meta={"section": sec, "views": views})
    items = [
        mk("a", "热点", 100),
        mk("b", "热点", 900),
        mk("c", "热点", 500),
        mk("d", "守望先锋与炉石", 50),
        mk("e", "原神与二次元", 70),
        mk("f", "", 999),          # 栏目功能上线前排进来的老视频
    ]
    rules = [{"name": "热点"}, {"name": "守望先锋与炉石"}, {"name": "原神与二次元"}]
    out = sections.rank_pending(items, rules)
    ids = [o.video_id for o in out]
    check("栏目轮转取（每栏目先出最热的）", ids[:3] == ["b", "d", "e"], str(ids))
    check("栏目内按热度降序", ids[3] == "c" and ids[4] == "a", str(ids))
    check("没栏目的接在最后", ids[-1] == "f", str(ids))
    check("一条都没丢", sorted(ids) == sorted(["a", "b", "c", "d", "e", "f"]), str(ids))


def test_expire_and_quota(tmp: Path) -> None:
    print("\n[6] 候选保质期 + 栏目配额闸门")
    from yt2bili.pipeline import Pipeline
    from yt2bili.state import STATUS_DISCOVERED, STATUS_SKIPPED, StateStore

    mf = tmp / "m.jsonl"
    mf.write_text("", encoding="utf-8")
    cfg = Config.load(overrides={
        "state.db": str(tmp / "s.db"),
        "cleanup.manifest": str(mf),
        "logdir": str(tmp / "logs"),
        "sections.enabled": True,
        "sections.candidate_max_age_days": 2,
        "sections.rules": [{"name": "热点", "daily_limit": 2, "queries": ["x"]}],
    })
    state = StateStore(cfg.db_path)
    pipe = Pipeline(cfg, state)

    state.upsert_video("old1", status=STATUS_DISCOVERED, title="五天前的候选",
                        url="https://youtu.be/old1",
                        meta={"section": "热点", "views": 999999})
    state.upsert_video("new1", status=STATUS_DISCOVERED, title="刚发现的候选",
                        url="https://youtu.be/new1",
                        meta={"section": "热点", "views": 888888})
    old_ts = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat(timespec="seconds")
    state.conn.execute("UPDATE videos SET created_at=? WHERE video_id=?",
                       (old_ts, "old1"))
    state.conn.commit()

    queued = state.list_videos([STATUS_DISCOVERED])
    alive = pipe._expire_candidates(queued)
    check("过期的候选被踢出队列",
          [v.video_id for v in alive] == ["new1"], str([v.video_id for v in alive]))
    check("过期标记成 skipped（不是失败，不算重复投稿）",
          state.get_video("old1").status == STATUS_SKIPPED,
          state.get_video("old1").status)

    rec = state.get_video("new1")
    check("配额还有名额", pipe.section_has_room(rec) is True)
    recs = [{"published_at": time.strftime("%Y-%m-%d %H:%M:%S"), "section": "热点",
             "bvid": f"x{i}"} for i in range(2)]
    mf.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs),
                  encoding="utf-8")
    check("配额满了就没名额了", pipe.section_has_room(rec) is False)
    check("没有栏目的视频不受栏目配额限制",
          pipe.section_has_room(SimpleNamespace(meta={})) is True)

    state.close()


def test_pick_queries_and_state(tmp: Path) -> None:
    print("\n[7] 查询词轮转 + 节流状态")
    qs = ["a", "b", "c", "d", "e"]
    got, cur = sections.pick_queries(qs, 0, 2)
    check("从头取 2 个", got == ["a", "b"], str(got))
    got2, cur2 = sections.pick_queries(qs, cur, 2)
    check("接着轮转", got2 == ["c", "d"], str(got2))
    got3, cur3 = sections.pick_queries(qs, cur2, 2)
    check("绕回开头", got3 == ["e", "a"], str(got3))
    check("游标一直有效", cur3 == 1, str(cur3))
    check("取的比总数多也不越界",
          sections.pick_queries(qs, 3, 99)[0] == ["d", "e", "a", "b", "c"],
          str(sections.pick_queries(qs, 3, 99)[0]))
    check("空查询词返回空", sections.pick_queries([], 0, 2) == ([], 0))

    sp = tmp / "sec_state.json"
    check("状态文件不存在时返回空", sections.load_discovery_state(sp) == {})
    sections.save_discovery_state(sp, {"热点": {"last": 123.0, "cursor": 2}})
    st = sections.load_discovery_state(sp)
    check("状态能存能读", st.get("热点", {}).get("cursor") == 2, str(st))
    check("坏文件不炸", sections.load_discovery_state(
        tmp / "bad.json") == {})


def test_daemon_discovery_uses_sections(tmp: Path) -> None:
    print("\n[8] 守护进程的发现必须走栏目（它有自己的 discover()）")
    from yt2bili import daemon as daemon_mod
    from yt2bili import sources as sources_mod
    from yt2bili.state import StateStore

    (tmp / "dm.jsonl").write_text("", encoding="utf-8")
    cfg = Config.load(overrides={
        "state.db": str(tmp / "d.db"),
        "cleanup.manifest": str(tmp / "dm.jsonl"),
        "logdir": str(tmp / "logs"),
        "sections.enabled": True,
        "sections.discovery_interval_minutes": 0,
        "sections.rules": [{"name": "热点", "daily_limit": 15, "queries": ["x"]}],
    })
    d = daemon_mod.Daemon(cfg)
    d.state.close()
    d.state = StateStore(cfg.db_path)

    class _It:
        video_id = "vidSec1"
        channel_id = "UC123"
        channel_name = "某个UP主"
        title = "标题"
        url = "https://youtu.be/vidSec1"
        views = 12345
        duration = 300
        source = ""

    called = {"kw": False, "sec": False}

    def fake_discover_keywords(kw, proxy, known, filt=None, **kw2):
        called["sec"] = True
        it = _It()
        it.source = f"栏目:{kw.get('query')}"
        return [it]

    def fake_discover_keyword_sources(*a, **k):
        called["kw"] = True
        return []

    orig_kw = sources_mod.discover_keywords
    orig_kws = sources_mod.discover_keyword_sources
    sources_mod.discover_keywords = fake_discover_keywords
    sources_mod.discover_keyword_sources = fake_discover_keyword_sources
    try:
        added = d.discover(proxy=None)
    finally:
        sources_mod.discover_keywords = orig_kw
        sources_mod.discover_keyword_sources = orig_kws

    check("走了栏目发现", called["sec"] is True, str(called))
    check("没走旧的关键词源", called["kw"] is False, str(called))
    check("新视频进了队列", "vidSec1" in added, str(added))
    rec = d.state.get_video("vidSec1")
    check("记录了栏目",
          rec is not None and rec.meta.get("section") == "热点",
          str(rec.meta if rec else None))
    d.state.close()


def main() -> int:
    print("=== 栏目 ===")
    test_official_channel()
    test_official_genshin()
    test_load_rules_and_query()
    test_rank_pending()
    with tempfile.TemporaryDirectory(prefix="yt2bili_sec_") as td:
        test_counts_and_remaining(Path(td))
        test_expire_and_quota(Path(td))
        test_pick_queries_and_state(Path(td))
        test_daemon_discovery_uses_sections(Path(td))
    print(f"\n结果：{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
