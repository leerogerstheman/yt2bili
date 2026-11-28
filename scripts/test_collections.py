"""合集归类规则的单测。

覆盖：
  · 按标题匹配
  · 按智能标签匹配
  · 按来源匹配（关键词源 = 热点）
  · 规则顺序：具体主题优先于热点兜底
  · 开关与空规则

Usage: python scripts/test_collections.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili.collections import CollectionRouter, _norm  # noqa: E402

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


def make_router(**kw) -> CollectionRouter:
    cfg = {
        "enabled": True,
        "auto_create": True,
        "match_desc": False,
        "rules": [
            {"name": "炉石", "match": ["炉石", "hearthstone", "卡牌"]},
            {"name": "拼装模型", "match": ["高达", "gundam", "gunpla", "拼装"]},
            {"name": "热点", "source_contains": ["关键词"]},
        ],
    }
    cfg.update(kw)
    return CollectionRouter({"collections": cfg})


def main() -> int:
    print("\n[1] 关闭时什么都不做")
    r = make_router(enabled=False)
    check("enabled=false -> 不 active", r.active is False)
    check("不会路由", r.route(title="炉石传说", tags=["炉石"]) is None)

    print("\n[2] 没规则也不做")
    r = make_router(rules=[])
    check("空规则 -> 不 active", r.active is False)
    check("不会路由", r.route(title="炉石传说") is None)

    print("\n[3] 按标题匹配")
    r = make_router()
    check("标题含炉石 -> 炉石",
          r.route(title="炉石传说：冰封王座预告片") == "炉石")
    check("标题含高达 -> 拼装模型",
          r.route(title="高达模型拼装教程") == "拼装模型")
    check("无关标题 -> 不归类",
          r.route(title="今天聊聊天气") is None)

    print("\n[4] 按智能标签匹配")
    check("标签含炉石 -> 炉石",
          r.route(title="最新卡牌平衡改动", tags=["炉石传说", "卡牌对战"]) == "炉石")
    check("标签含高达 -> 拼装模型",
          r.route(title="一个视频", tags=["高达", "gunpla"]) == "拼装模型")
    check("标签不含 -> 不归类",
          r.route(title="一个视频", tags=["科普", "音乐"]) is None)

    print("\n[5] 按来源匹配（热点兜底）")
    check("关键词源 -> 热点",
          r.route(title="随便什么视频", tags=["科普"], source="关键词:科技评测") == "热点")
    check("频道源 -> 不归类",
          r.route(title="随便什么视频", tags=["科普"], source="示例频道") is None)

    print("\n[6] 规则顺序：具体主题优先于热点兜底")
    check("关键词源来的炉石视频 -> 炉石（不是热点）",
          r.route(title="炉石卡牌新版本", tags=["炉石"],
                  source="关键词:炉石") == "炉石")
    check("关键词源来的高达视频 -> 拼装模型（不是热点）",
          r.route(title="高达拼装", tags=["高达"],
                  source="关键词:模型") == "拼装模型")

    print("\n[7] 大小写与空白")
    check("英文大小写不敏感",
          r.route(title="Hearthstone new expansion", tags=[]) == "炉石")
    check("标签里的空格不影响",
          r.route(title="x", tags=["Hearthstone Card Game"]) == "炉石")

    print("\n[8] 简介参与匹配（默认关）")
    r = make_router()
    check("默认不用简介",
          r.route(title="无关标题", tags=[], desc="讲的是炉石卡牌") is None)
    r2 = make_router(match_desc=True)
    check("开了之后简介也算",
          r2.route(title="无关标题", tags=[], desc="讲的是炉石卡牌") == "炉石")

    print("\n[9] 一条规则同时写来源和关键词（与关系）")
    r = CollectionRouter({"collections": {
        "enabled": True,
        "rules": [
            {"name": "限定合集", "match": ["炉石"], "source_contains": ["关键词"]},
        ],
    }})
    check("两个条件都满足才命中",
          r.route(title="炉石", source="关键词:x") == "限定合集")
    check("只满足关键词不命中",
          r.route(title="炉石", source="频道") is None)
    check("只满足来源不命中",
          r.route(title="别的", source="关键词:x") is None)

    print("\n[10] 没有 name 的规则被忽略")
    r = CollectionRouter({"collections": {
        "enabled": True,
        "rules": [{"match": ["炉石"]}, {"name": "", "match": ["x"]}],
    }})
    check("无名规则被跳过", r.route(title="炉石") is None)

    print("\n[11] 归一化函数")
    check("去空白+小写", _norm("  Hearthstone  ") == "hearthstone")
    check("空值安全", _norm(None) == "")

    print("\n[12] 建合集熔断：B 站限额后别再白试")
    import yt2bili.collections as C

    orig_until = C._CREATE_BLOCKED_UNTIL
    C._CREATE_BLOCKED_UNTIL = 0.0
    try:
        check("一开始不在冷静期", C.create_blocked() is False)

        # 伪造一个 20082 的响应
        class _Resp:
            @staticmethod
            def json():
                return {"code": 20082, "message": "您创建的合集个数太多了。", "data": None}

        class _Sess:
            calls = 0

            def post(self, *a, **k):
                _Sess.calls += 1
                return _Resp()

        orig_session = C._session
        C._session = lambda cred: _Sess()
        try:
            sid = C.create_collection(object(), "热点", "", "http://cover")
            check("20082 时创建失败", sid == 0, str(sid))
            check("进入熔断状态", C.create_blocked() is True)
            check("剩余冷却时间 > 0", C.create_blocked_for() > 0,
                  f"{C.create_blocked_for()} 秒")

            calls_before = _Sess.calls
            sid2 = C.create_collection(object(), "炉石", "", "http://cover")
            check("熔断期内直接返回、不发请求", sid2 == 0 and _Sess.calls == calls_before,
                  f"调用了 {_Sess.calls - calls_before} 次")
        finally:
            C._session = orig_session
    finally:
        C._CREATE_BLOCKED_UNTIL = orig_until

    print("\n[13] 熔断状态要落盘（守护进程重启后接着熔断）")
    import tempfile
    with tempfile.TemporaryDirectory(prefix="yt2bili_colblk_") as td:
        bf = Path(td) / "collection.block"
        C.set_block_file(None)
        check("没设文件时不在冷却期", C.create_blocked() is False)

        # 伪造一次 20082
        class _Resp:
            @staticmethod
            def json():
                return {"code": 20082, "message": "您创建的合集个数太多了。", "data": None}

        class _Sess:
            def post(self, *a, **k):
                return _Resp()

        orig_session = C._session
        C._session = lambda cred: _Sess()
        try:
            C.set_block_file(bf)
            C.create_collection(object(), "热点", "", "http://cover")
        finally:
            C._session = orig_session
        check("落盘了", bf.exists(), str(bf.exists()))

        # 模拟守护进程重启：内存归零，重新读文件
        C._CREATE_BLOCKED_UNTIL = 0.0
        C.set_block_file(bf)
        check("重启后仍然在冷却期（不再白传封面）", C.create_blocked() is True)
        check("剩余时间 > 0", C.create_blocked_for() > 0,
              f"{C.create_blocked_for()} 秒")
        C.set_block_file(None)
        C._CREATE_BLOCKED_UNTIL = 0.0

    print(f"\n结果：{OK} 通过 / {FAIL} 失败\n")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
