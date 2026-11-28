"""官方频道 / 官方内容排除的测试。

背景（2026-10-25）：用户反馈「选取的视频里仍然有官方的内容，是 overwatch 相关的，
被投诉锁定了」。老实现只认「频道名完全相等」或「以官方名开头 + 官方尾巴」，
所以「PlayOverwatch」一条都没挡住。

Usage: python scripts\\test_official.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import official, sections  # noqa: E402
from yt2bili.filters import ContentFilter  # noqa: E402

OK = 0
FAIL = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✅ {label}")
    else:
        FAIL += 1
        print(f"  ❌ {label}  {detail}")


# ── 真实出现过的官方频道（2026-10-25 从状态库/投递日志里查出来的）────
OFFICIAL_CHANNELS = [
    ("PlayOverwatch", "UClOf1XXinvZsy4wKPAkro2A"),
    ("PlayOverwatch and Blizzard Entertainment", ""),
    ("Honkai: Star Rail", "UC2PeMPA8PAOp-bynLoCeMLA"),
    ("原神-Genshin-公式", "UCAVR6Q0YgYa8xwz8rdg9Mrg"),
    ("Arknights Official - Yostar", "UCR0J2NYGuC8epsa1O4DMmXQ"),
    # 2026-11-01：Blizzard Guides 已确认是**玩家 clips 聚合号**（不是官方），
    # 从内置名单移除了 —— 它的「Overwatch MOST VIEWED Twitch Clips」正是要搬的内容。
    # 这里改成「必须不命中」的断言，见下方 NOT_OFFICIAL。
    ("Netflix Anime", "UCBSs9x2KzSLhyyA9IKct4YA"),
    ("GUNDAM CHANNEL INTL", "UCejtUitnpnf8Be-v5NuDSLw"),
    ("Bandai Namco Entertainment America", "UC_ntXHv-XdKCD7CPynVvnQw"),
    ("Warhammer 40,000", "UCm4UYMFMVFKtZBi9uk4HSCg"),
    ("Warhammer 40,000 and Warhammer", ""),
    ("明日方舟：終末地", "UCHgbMCAmdjqCQy38-_KlODg"),
    ("アズールレーン", "UCnUzafAtfncBzTml2muIUEQ"),
    ("《鬥陣特攻》", ""),                # 繁中官方号
]

# 确认是个人 UP 的，**不能**被误伤
PERSONAL_CHANNELS = [
    # 2026-11-01：Blizzard Guides 是玩家 clips 聚合号，从官方名单移出，
    # 必须走「不命中」这条路（它的 OW Twitch Clips 是我们要的内容）。
    ("Blizzard Guides", "UCkC7aJat8Bh4kz4hgx0Thdw"),
    ("Shadybunny", "UCb1UDLJOk4n7qZa-Y0z7Yig"),
    ("Rarran", "UCrWJQayN_0HTwgxsuqYMVIA"),
    ("Hearthstone Films", "UC8ywHpMbMrZr7WSkpIPrSTg"),
    ("Gunpla Unc", "UCiJ34elXDaEiDDEaoKuKhew"),
    ("Gunpla meli", "UCQahpyU6b2HM0wW-wgUpfDQ"),
    ("YouSeeGundam", "UC6s1tczl1_qgqqrF3rdA_DTg"),
    ("Mecha Gaikotsu", "UCowMgqWFV83mFHLKo32_O4w"),
    ("GameGasm", "UC7eHWbD_a7h4dE-QPZDjiwg"),
    ("MovieGasm.com", "UCwBV-eg1dAkzrdjqJfyEj0w"),
    ("RegisHearthbin", "UCFXdUTuxat1uoM6WypjhqUQ"),
    ("RoboKast", "UCh0nhnxAGwwpnU5MwcIHsQQ"),
    ("Flats", "UCulXXKKrC3LjQpxGNPNMFPA"),
    ("Cyx", "UCPIGuerr7kAIA3VjkYD6UQ"),
    ("Zaxsefei", "UCdpd5OyNcpj1iInvCveh50Q"),
    ("Rogue Hobbies", "UCZFMEGh_q-fpvT2btEeq-1cA"),
    ("PancreasNoWork", "UCgleHPPvl9LD7jU2G-XNWw"),
    ("Lore Horse", "UCl5ss0kdz67cuC1xSSJ7S2g"),
    ("Kekvin", "UCZeg9exMnJRe1WK9KyE0DQ"),
]


def test_channel_layer() -> None:
    print("\n[1] 官方频道：ID / handle / 名字 三条路都要能挡住")
    for name, cid in OFFICIAL_CHANNELS:
        by_name = official.match_channel(channel_name=name) is not None
        check(f"按名字挡住「{name}」", by_name)
        if cid:
            by_id = official.match_channel(channel_name="随便什么", channel_id=cid) is not None
            check(f"按 ID 挡住 {cid}", by_id)

    print("  —— handle 那条路 ——")
    for handle in ("@PlayOverwatch", "@GenshinImpact"):
        check(f"handle {handle} 命中",
              official.match_channel(uploader_id=handle) is not None)
    # 2026-11-01：@blizzardguides 是玩家聚合号，必须不命中
    check("handle @blizzardguides 不命中",
          official.match_channel(uploader_id="@blizzardguides") is None)

    print("  —— 大小写 / 全角 不影响 ——")
    check("小写名字也命中",
          official.match_channel(channel_name="playoverwatch") is not None)
    check("全角 Overwatch 也命中",
          official.match_channel(channel_name="Ｏｖｅｒｗａｔｃｈ") is not None)


def test_no_false_positive() -> None:
    print("\n[2] 个人 UP 不能被误伤")
    for name, cid in PERSONAL_CHANNELS:
        check(f"「{name}」不算官方",
              official.match_channel(channel_name=name, channel_id=cid) is None)

    print("  —— 只带品牌词、没有官方标志的，也不算 ——")
    for name in ("Hearthstone Films", "Gunpla Unc", "Gunpla meli", "YouSeeGundam",
                 "Overwatch DAILY", "Overwatch clips", "炉石盒子", "老酒馆的炉石教学",
                 "原神UP主", "某某的提瓦特日常", "arknights 攻略", "碧蓝航线 捡垃圾",
                 "暴雪游戏解说", "炉石传说卡牌分析"):
        check(f"「{name}」不算官方",
              official.match_channel(channel_name=name) is None)


def test_brand_marker() -> None:
    print("\n[3] 品牌 + 官方标志 = 官方")
    for name in ("Arknights Official - Yostar", "原神-Genshin-公式",
                 "GUNDAM CHANNEL INTL", "Bandai Namco Entertainment America",
                 "Hearthstone 官方", "Hearthstone Official",
                 "Arknights Global", "HoYoverse"):
        check(f"「{name}」算官方",
              official.match_channel(channel_name=name) is not None)


def test_title_layer() -> None:
    print("\n[4] 标题层：官方物料也要挡（个人 UP 转载官方片源）")
    cases = [
        ("WARHAMMER 40,000：战争黎明4官方预告片", True),
        ("《Warhammer 40,000: Dawn of War IV》官方预告片", True),
        ("《机动战士高达 Hathaway》官方预告", True),
        ("WARHAMMER 40,000: Dawn of War IV Official Trailer", True),
        ("Honkai: Star Rail Official Teaser", True),
        ("Ver.7.1「冥府へのレクイエム」予告番組", True),
        ("Persona 3 Reload联动PV｜Arknights", True),
        ("WARHAMMER 40,000 2026新预告：动力锤与铁锤", True),
        ("《Overwatch》第5季：铁律 doctrines 预告", True),
    ]
    for title, want in cases:
        got = official.match_title(title) is not None
        check(f"「{title[:38]}」→ 官方物料={want}", got == want, f"实际 {got}")

    print("  —— 二次创作（个人做的官方片源解析）不能算官方物料 ——")
    for title in ("The Newest Gundam is Fighting Aliens? Mobile Suit Gundam RG "
                  "XARX-ZERO Trailer Analysis: The Biggest...",
                  "Overwatch Trailer Analysis | Reaction",
                  "原神角色PV解析：这波为什么强",
                  "Warhammer 40,000 预告片解说"):
        got = official.match_title(title) is not None
        check(f"「{title[:36]}…」不是官方物料", got is False, f"实际 {got}")

    print("  —— 普通游戏视频不能被当成官方物料 ——")
    for title in ("炉石最“毒”的卡组", "他们公布了《Hearthstone》新角色 Monk",
                  "完美球饰品！Hearthstone 战棋解说", "我玩了《Total War: Warhammer 40,000》",
                  "因拒绝我的信仰而挨揍｜Warhammer 40k：星际战士2",
                  "MGSD Aerial全测评：Gundam最可爱模型线",
                  "组装全新RX-78-2高达EXCEED模型TRINITY｜完整扭蛋ASMR",
                  "这套装让我不玩高达了", "HG、MG、RG、PG，哪种高达适合你？",
                  "为何大家都在弃玩《Honkai: Star Rail》？",
                  "只用Vesna能打败原神吗？", "10款你可能不知道的免费AI工具",
                  "完整AI大师课", "These Are the Best AI Tools in 2026"):
        got = official.match_title(title) is not None
        check(f"「{title[:38]}」不是官方物料", got is False, f"实际 {got}")


def test_extra_list() -> None:
    print("\n[5] 用户附加名单")
    extra = ["UCZZZZZZZZZZZZZZZZZZZZZZ", "@SomeOfficialGame", "My Official Channel"]
    check("附加 ID 命中",
          official.match_channel(channel_id="UCZZZZZZZZZZZZZZZZZZZZZZ", extra=extra) is not None)
    check("附加 handle 命中",
          official.match_channel(uploader_id="@someofficialgame", extra=extra) is not None)
    check("附加名字命中",
          official.match_channel(channel_name="my official channel", extra=extra) is not None)
    check("没加的名字不命中",
          official.match_channel(channel_name="别的频道", extra=extra) is None)
    check("附加名单是空的也不炸",
          official.match_channel(channel_name="随便", extra=None) is None)


def test_filter_integration() -> None:
    print("\n[6] 接进规避规则")
    f = ContentFilter({"filters": {}})
    check("默认开着官方排除", f.block_official is True)
    check("官方频道被拦下",
          f.check(channel_name="PlayOverwatch") is not None)
    check("官方物料被拦下",
          f.check(title="WARHAMMER 40,000 官方预告片") is not None)
    check("个人号放行", f.check(channel_name="Shadybunny") is None)

    f2 = ContentFilter({"filters": {"block_official_channels": False}})
    check("关掉之后不再拦官方频道",
          f2.check(channel_name="PlayOverwatch") is None)
    check("关掉之后也不再拦官方物料",
          f2.check(title="WARHAMMER 40,000 官方预告片") is None)

    f3 = ContentFilter({"filters": {"official_channels": ["UCZZZZZZZZZZZZZZZZZZZZZZ"]}})
    check("附加名单生效",
          f3.check(channel_id="UCZZZZZZZZZZZZZZZZZZZZZZ") is not None)


def test_sections_integration() -> None:
    print("\n[7] 接进栏目规则")
    rule = {"name": "守望先锋与炉石",
            "exclude_channels": ["Hearthstone", "炉石", "Overwatch"]}
    check("栏目里也能挡住 PlayOverwatch",
          sections.is_official_channel("PlayOverwatch", rule) is True)
    check("栏目里也能挡住原神官方号",
          sections.is_official_channel("原神-Genshin-公式", rule) is True)
    check("带频道 ID 的也能挡",
          sections.is_official_channel("随便什么", rule,
                                       "UClOf1XXinvZsy4wKPAkro2A") is True)
    check("个人号不挡",
          sections.is_official_channel("Hearthstone Films", rule) is False)
    check("排除名单里写了 UC ID 的按 ID 挡",
          sections.is_official_channel("随便", {
              "name": "x", "exclude_channels": ["UCZZZZZZZZZZZZZZZZZZZZZZ"]},
              "UCZZZZZZZZZZZZZZZZZZZZZZ") is True)
    check("排除名单里的 UC ID 对不上就不挡",
          sections.is_official_channel("随便", {
              "name": "x", "exclude_channels": ["UCZZZZZZZZZZZZZZZZZZZZZZ"]},
              "UCYYYY000000000000000000") is False)


def test_pipeline_force() -> None:
    print("\n[8] 手动强投（force）也不能绕过官方排除")
    from yt2bili.config import Config
    from yt2bili.pipeline import Pipeline
    from yt2bili.state import StateStore

    tmp = Path(tempfile.mkdtemp(prefix="yt2bili_official_"))
    try:
        cfg = Config(
            {
                "filters": {},
                "state": {"db": str(tmp / "s.db")},
                "workdir": str(tmp / "work"),
                "logdir": str(tmp / "logs"),
                "upload": {"enabled": False},
                "cleanup": {"enabled": True},
            },
            tmp / "config.yaml",
        )
        st = StateStore(cfg.db_path)
        st.upsert_video(
            "vidOFFICIAL01", status="discovered",
            channel_id="UClOf1XXinvZsy4wKPAkro2A", channel_name="PlayOverwatch",
            title="普通标题", url="https://www.youtube.com/watch?v=vidOFFICIAL01",
        )
        pipe = Pipeline(cfg, st)
        ok = pipe.process("vidOFFICIAL01", None, force=True)
        rec = st.get_video("vidOFFICIAL01")
        check("process 不算失败", ok is True)
        check("状态是 skipped", (rec.status if rec else "") == "skipped",
              f"status={rec.status if rec else '-'}")
        check("原因写的是官方", "官方" in (rec.error or ""), repr(rec.error))
        leftovers = list((tmp / "work").glob("**/*.mp4"))
        check("没有下载", not leftovers, f"剩 {len(leftovers)} 个")
        st.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    print("=== 官方频道 / 官方内容排除 ===")
    test_channel_layer()
    test_no_false_positive()
    test_brand_marker()
    test_title_layer()
    test_extra_list()
    test_filter_integration()
    test_sections_integration()
    test_pipeline_force()
    print(f"\n结果：{OK} 通过 / {FAIL} 失败\n")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
