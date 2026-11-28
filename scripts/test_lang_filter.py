"""语言白名单（只搬英文/日文）的测试。

重点：日文有汉字，不能只看汉字判中文。

Usage: python scripts\\test_lang_filter.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import langdetect  # noqa: E402
from yt2bili.config import Config  # noqa: E402
from yt2bili.filters import ContentFilter  # noqa: E402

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


def test_title_lang() -> None:
    print("\n[1] 标题语言判定")
    cases = [
        # (标题, 期望语言)
        ("【實測】iPhone 18 Pro 一個月使用體驗！續航散熱表現如何？", "zh"),
        ("足夠精緻但不夠完美，iPhone Duo全面評測！", "zh"),
        ("华为Mate 90 Pro Max 评测：这次真的不一样", "zh"),
        ("【神撃】时报の黒騎士", "ja"),
        ("初音ミクのオリジナル曲PV", "ja"),
        ("【初投稿】ホロライブのゲーム実況", "ja"),
        ("Hearthstone's NEWEST Mechanic is INSANE", "en"),
        ("I Tried 100+ AI Tools. These 7 Are the Best", "en"),
        ("Warhammer 40,000: Dawn of War IV Official Trailer", "en"),
        ("Gundam Barbatos MG 1/100 | ASMR BUILD | Bandai", "en"),
        ("Hololive 中文直播回放", "zh"),          # 汉字在中间也是中文标题
        ("東京 Godfrey レビュー", "ja"),           # 有假名 = 日文
        ("", "other"),
        ("12345", "other"),
    ]
    for title, want in cases:
        got = langdetect.title_lang(title)
        check(f"「{title[:26]}」→ {want}", got == want, f"实际 {got}")

    print("\n[2] 白名单判定")
    check("中文标题被挡", langdetect.check_title_lang(
        "华为Mate 90 Pro Max 评测", ["en", "ja"]) is not None)
    check("日文标题放行", langdetect.check_title_lang(
        "【神撃】时报の黒騎士", ["en", "ja"]) is None)
    check("英文标题放行", langdetect.check_title_lang(
        "Hearthstone's NEWEST Mechanic", ["en", "ja"]) is None)
    check("说不清的放行", langdetect.check_title_lang(
        "12345", ["en", "ja"]) is None)
    check("白名单为空 = 不限制", langdetect.check_title_lang(
        "华为Mate 90 Pro Max 评测", []) is None)
    check("只允许英文 → 日文被挡", langdetect.check_title_lang(
        "【神撃】时报の黒騎士", ["en"]) is not None)
    check("只允许日文 → 英文被挡", langdetect.check_title_lang(
        "Hearthstone mechanic", ["ja"]) is not None)

    print("\n[3] 音轨语言（标题判不出来的兜底）")
    check("zh-Hans 被挡", langdetect.check_meta_lang("zh-Hans", ["en", "ja"]) is not None)
    check("zh 被挡", langdetect.check_meta_lang("zh", ["en", "ja"]) is not None)
    check("ja 放行", langdetect.check_meta_lang("ja", ["en", "ja"]) is None)
    check("en 放行", langdetect.check_meta_lang("en", ["en", "ja"]) is None)
    check("空语言不判", langdetect.check_meta_lang("", ["en", "ja"]) is None)
    check("不限制时不判", langdetect.check_meta_lang("zh", []) is None)

    print("\n[4] 语言列表规整")
    check("逗号串", langdetect.normalize_langs("en,ja") == ["en", "ja"])
    check("空格分隔", langdetect.normalize_langs("en ja") == ["en", "ja"])
    check("别名 jp", langdetect.normalize_langs("jp,en") == ["ja", "en"])
    check("去重", langdetect.normalize_langs("en,en,ja") == ["en", "ja"])
    check("空 = 不限制", langdetect.normalize_langs("") == [])
    check("列表形式", langdetect.normalize_langs(["en", "ja"]) == ["en", "ja"])


def test_filter_integration() -> None:
    print("\n[5] 接进规避规则")
    with tempfile.TemporaryDirectory(prefix="yt2bili_lang_") as td:
        cfg = Config.load(overrides={
            "state.db": str(Path(td) / "s.db"),
            "filters.languages": ["en", "ja"],
        })
        f = ContentFilter.from_config(cfg)
        check("白名单读到了", f.languages == ["en", "ja"], str(f.languages))
        check("active 变成真（光语言也算规则）", f.active is True)
        check("中文标题命中", f.check(title="华为Mate 90 Pro Max 评测") is not None)
        check("日文标题不命中", f.check(title="【神撃】时报の黒騎士") is None)
        check("check_language 只判语言", f.check_language("华为Mate 评测") is not None)
        check("check_language 放行英文", f.check_language("Hearthstone review") is None)

        cfg2 = Config.load(overrides={
            "state.db": str(Path(td) / "s2.db"),
            "filters.languages": [],
            # 官方排除默认开着，会让 active 一直为真 ——
            # 这里只测「语言规则为空」，所以把官方排除也关掉。
            "filters.block_official_channels": False,
        })
        f2 = ContentFilter.from_config(cfg2)
        check("不限制时 active 为假（不浪费开销）", f2.active is False)


def main() -> int:
    print("=== 语言白名单 ===")
    test_title_lang()
    test_filter_integration()
    print(f"\n结果：{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
