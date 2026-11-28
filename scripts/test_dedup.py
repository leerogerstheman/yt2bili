"""防重复投稿的单测。

背景：实跑时发现 4 条视频被投了两次（本地只记了最后一个 bvid）。
根因有两层：
  1. 远端查同源用的 `x/space/arc/search` 接口**一直返回 -799 限流**，
     这道防线等于没有 —— 现在改用创作中心的接口。
  2. 进程在「B 站已收到稿件」和「本地记下 bvid」之间被杀，
     重启后就会重投 —— 现在启动恢复时会先跟 B 站对账。

这里测的是「认得出同源稿件」这个能力本身。

Usage: python scripts/test_dedup.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import upload  # noqa: E402
from yt2bili.config import Config  # noqa: E402
from yt2bili.upload import load_credential  # noqa: E402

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


def main() -> int:
    cfg = Config.load()
    cred = load_credential(cfg.get("upload.credential_file"))
    if not cred:
        print("❌ 没有凭据")
        return 1

    print("\n[1] 已投过的稿件要能认出来（按标题 + 频道）")
    got = upload.find_existing_archive(
        "https://www.youtube.com/watch?v=1w29tJV9b-A", cred,
        title="华为Mate 90 Pro Max 评测：真正的一镜到底", channel="华为")
    check("认出了已存在的稿件", bool(got), str(got))

    print("\n[2] 新模板：源链接必须落在简介的前 255 字内")
    # B 站把简介截断到 255 字符，源链接被切掉就查不到同源稿件了
    from yt2bili.pipeline import Pipeline  # noqa: E402

    cfg2 = Config.load()
    pipe = Pipeline(cfg2, None) if False else None
    meta = {
        "title": "华为Mate 90 Pro Max 评测：真正的一镜到底",
        "title_zh": "华为Mate 90 Pro Max 评测：真正的一镜到底",
        "webpage_url": "https://www.youtube.com/watch?v=1w29tJV9b-A",
        "summary": "很长的智能简介" * 20,
        "channel": "某频道",
        "description": "原视频简介",
    }
    tpl = cfg2.get("upload.desc_template", "")
    desc = tpl.format(
        title=meta["title_zh"], title_orig=meta["title"], url=meta["webpage_url"],
        summary=meta["summary"], channel=meta["channel"], desc=meta["description"],
        duration="100",
    )
    pos = desc.find(meta["webpage_url"])
    check("源链接出现在简介里", pos >= 0, f"位置 {pos}")
    check("源链接在前 255 字内（B 站只给这么多）", 0 <= pos < 255, f"位置 {pos}")

    print("\n[3] 长标题要用「投稿后实际显示的」那份去比对（会截断到 80 字）")
    long_title = ("「邦尼評測」三星 Galaxy Z Fold8 超完整評測！第八代「摺疊手機」的真實評價！"
                  "寬摺疊體驗究竟如何？（色域色準 效能續航 高通8 Elite Gen 5 相機功能 三星摺疊手機值不值得買？")
    short = upload.sanitize_title(long_title, 80)
    check("原始标题超过 80 字", len(long_title) > 80, str(len(long_title)))
    got_s = upload.find_existing_archive(
        "https://www.youtube.com/watch?v=-RBPSqXUmxo", cred, title=short,
        channel="邦尼幫你 3C 科技")
    check("用截断后的标题能认出来", bool(got_s), str(got_s))
    got_l = upload.find_existing_archive(
        "https://www.youtube.com/watch?v=-RBPSqXUmxo", cred, title=long_title,
        channel="邦尼幫你 3C 科技")
    check("用未截断的标题也能认出来（比对时两边都过一遍 sanitize_title）",
          got_l == got_s, f"{got_l} vs {got_s}")

    print("\n[4] 不该把没投过的当成投过")
    got3 = upload.find_existing_archive(
        "https://www.youtube.com/watch?v=zzzzzzzzzzz", cred,
        title="这个标题根本没投过xyz123", channel="某频道")
    check("没投过的返回 None", got3 is None, str(got3))

    print("\n[5] 认得出同一条的两份重复（都指向同一个 bvid 即可）")
    got4 = upload.find_existing_archive(
        "https://www.youtube.com/watch?v=1w29tJV9b-A", cred,
        title="华为Mate 90 Pro Max 评测：真正的一镜到底", channel="华为")
    check("重复的那条也认得出", bool(got4), str(got4))

    print("\n[6] 流水线护栏：本地已记 bvid 就直接跳过，不碰网络")
    from yt2bili.pipeline import Pipeline  # noqa: E402
    from yt2bili.state import StateStore  # noqa: E402

    st = StateStore(cfg.db_path)
    st.upsert_video("dedup_test_001", status="uploaded", bvid="BV1TESTDEDUP01",
                     title="测试", channel_name="测试频道",
                     meta={"webpage_url": "https://www.youtube.com/watch?v=dedup_test_001"})
    pipe = Pipeline(cfg, st)
    res = pipe._do_upload("dedup_test_001", {}, {
        "webpage_url": "https://www.youtube.com/watch?v=dedup_test_001",
        "title": "测试", "title_zh": "测试", "channel": "测试频道",
    })
    check("直接返回已有 bvid", (res or {}).get("bvid") == "BV1TESTDEDUP01", str(res))
    check("标记为 skipped（没上传）", (res or {}).get("skipped") is True, str(res))
    st.delete_video("dedup_test_001")
    st.close()

    print("\n[7] 同源判定：不能因为标题撞车就漏投")
    from yt2bili.upload import _same_source

    url_a = "https://www.youtube.com/watch?v=AAAAAAAAAAA"
    url_b = "https://www.youtube.com/watch?v=BBBBBBBBBBB"

    check("源链接在简介里 -> 同源",
          _same_source("转载自 YouTube\n标题\n\n" + url_a, "标题", "",
                       source_url=url_a, title="标题") is True)
    check("源链接不在 -> 不同源",
          _same_source("转载自 YouTube\n标题\n\n" + url_b, "标题", "",
                       source_url=url_a, title="标题") is False)
    check("标题相同 + 简介里没有链接 -> 同源（旧版模板）",
          _same_source("转载自 YouTube\n标题\n\n一些简介文字", "标题", "",
                       source_url=url_a, title="标题") is True)
    check("标题相同 + 简介里是别的链接 -> 不同源（防漏投）",
          _same_source("转载自 YouTube\n标题\n\n" + url_b, "标题", "",
                       source_url=url_a, title="标题") is False)
    check("标题不同 -> 不同源",
          _same_source("随便什么简介", "另一个标题", "",
                       source_url=url_a, title="标题") is False)

    print(f"\n结果：{OK} 通过 / {FAIL} 失败\n")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
