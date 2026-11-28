"""pixiv → B站 直投适配器的单测（不联网、不投稿）。

这批稿件是**公开发到账号上**的，所以钉死三件事：
  · 元数据不超平台上限（标题 80 / 简介 2000 / 标签 10）
  · 简介被截断时只能断在行边界，署名清单不能出现半条作品
  · 记账与去重按 video_id（pixiv-<批次日>-<游戏>），别按标题 —— 标题会重
另外验证 dry-run 是真空跑：真投稿函数被打成炸弹，误触发就直接红。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from yt2bili import cleanup, ratelimit, upload  # noqa: E402

spec = importlib.util.spec_from_file_location("upload_pixiv", ROOT / "scripts" / "upload_pixiv.py")
up = importlib.util.module_from_spec(spec)
spec.loader.exec_module(up)

OK = 0
FAIL = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  OK   {label}" + (f" -> {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  [!]  {label}  {detail}")


def _art(dirpath: Path, lines: list[str]) -> Path:
    p = dirpath / "文章.txt"
    p.write_text("\n".join(lines), encoding="utf-8")
    return p


def test_desc_limits() -> None:
    print("\n[1] 简介：上限、行边界、截断标注")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        man = {"title": "10月26日~28日pixiv崩坏星穹铁道图片排行榜", "game_key": "hsr",
               "game_name": "崩坏星穹铁道", "window_days": 3,
               "window_start": "2026-10-26", "window_end": "2026-10-28"}
        # 200 行长标题，逼它截断
        lines = ["标题行"] + [f"{i}. {'作品名' + 'x' * 40} | 画师{i} | ❤{999 - i}"
                              for i in range(1, 201)]
        _art(tmp, lines)
        d = up.build_desc(man, tmp / "文章.txt")
        check("简介不超 2000 字", len(d) <= 2000, f"{len(d)} 字")
        check("截断只断在行边界", all(ln.strip().endswith(("❤", "见视频内标注")) or "|" in ln
                                     for ln in d.splitlines()[-3:] if ln.strip()),
              repr(d.splitlines()[-1][:40]))
        check("半条作品不漏", " | 画师" not in d.splitlines()[-1] or
              d.splitlines()[-1].count("|") == 2, repr(d.splitlines()[-1][:60]))
        check("标了还剩几条", "其余" in d and "条见视频内标注" in d)
        check("跨日批次写清区间", "2026-10-26 ~ 2026-10-28" in d)

        short = ["标题行", "1. 短短短 | 画师A | ❤12", "2. 短短短 | 画师B | ❤9"]
        _art(tmp, short)
        d2 = up.build_desc(man, tmp / "文章.txt")
        check("放得下就不加截断标注", "其余" not in d2)
        check("署名清单一条不少", "画师A" in d2 and "画师B" in d2 and d2.count("| 画师") == 2)

        d3 = up.build_desc({**man, "window_days": 1, "window_start": None,
                            "window_end": None}, tmp / "不存在的.txt")
        check("文章.txt 不在时退回 manifest.top（这里无 top 也不崩）",
              len(d3) <= 2000 and "pixiv" in d3)


def test_tags_and_title() -> None:
    print("\n[2] 标签与标题上限")
    tags = up.build_tags({"game_key": "arknights", "game_name": "明日方舟", "title": "t"})
    check("标签不超 10", len(tags) <= 10, f"{len(tags)} 个")
    check("首个标签是游戏名", tags[0] == "明日方舟", tags[0])
    check("带 pixiv 且无重复", "pixiv" in tags and len(tags) == len(set(tags)), str(tags))
    unknown = up.build_tags({"game_key": "nope", "game_name": "某游戏", "title": "t"})
    check("没配标签表的游戏也能出标签", unknown[0] == "某游戏" and "pixiv" in unknown, str(unknown))
    long = upload.sanitize_title("标" * 200, up.TITLE_LIMIT)
    check("超长标题被压到 80 以内", len(long) <= 80, f"{len(long)} 字")


def test_meta_cfg_override() -> None:
    print("\n[3] MetaCfg：只覆盖 upload.* 里点名的键")

    class Base:
        def get(self, k, d=None):
            return {"upload.tid": 21, "upload.copyright": 2, "upload.source": "转载自 YouTube",
                    "upload.no_reprint": 0}.get(k, d)

    m = up.MetaCfg(Base(), {"upload.source": "https://www.pixiv.net/artworks/1"})
    check("转载来源换成 pixiv 原页", m.get("upload.source") == "https://www.pixiv.net/artworks/1")
    check("没点名的键照旧走配置", m.get("upload.no_reprint") == 0)
    check("缺键回默认值", m.get("upload.nope", "d") == "d")


def test_dedupe() -> None:
    print("\n[4] 去重按 video_id，不按标题")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "published.jsonl"
        p.write_text(json.dumps({"video_id": "abc", "title": "同名标题"}, ensure_ascii=False) + "\n",
                     encoding="utf-8")
        check("同 video_id 认定已投", up.already(p, "abc") is not None)
        check("标题相同不算投过", up.already(p, "pixiv-2026-10-27-genshin") is None)


def test_dry_run_makes_no_request() -> None:
    print("\n[5] dry-run 绝不碰投稿函数")
    batch = up.PIXIV_ROOT
    # 产物目录是 daily/<批次日>/<游戏key>/manifest.json
    if not any(batch.glob("*/*/manifest.json")):
        print("  (跳过：work/daily 下没有批次)")
        return
    day = up.pick_day(batch, None)
    real = upload.upload_video

    def boom(*a, **k):
        raise AssertionError("dry-run 里竟然调用了 upload_video")

    upload.upload_video = boom
    argv = sys.argv[:]
    try:
        sys.argv = ["upload_pixiv.py", "--day", day, "--games", "genshin"]
        rc = up.main()
        check("dry-run 正常退出", rc == 0, f"rc={rc}")
    finally:
        sys.argv = argv
        upload.upload_video = real


def test_one_bad_item_does_not_kill_queue() -> None:
    """一条稿件炸了（凭据过期、B站校验不过），剩下 6 条照投，且不记账。"""
    print("\n[6] 单条投稿失败不影响后续，也不误记账")
    batch = up.PIXIV_ROOT
    day = up.pick_day(batch, None)
    games = [mf.parent.name for mf in sorted(batch.glob(f"{day}/*/manifest.json"))][:2]
    if len(games) < 2:
        print("  (跳过：可用批次不足 2 个游戏)")
        return
    if upload.load_credential(up.cfg_mod.Config.load().get("upload.credential_file")) is None:
        print("  (跳过：读不到 B站凭据)")
        return

    real_upload, real_check = upload.upload_video, ratelimit.check
    real_append = cleanup.append_manifest
    calls: list[str] = []

    def explode(video_path, *, title, **kw):
        calls.append(title)
        raise RuntimeError("模拟投稿失败")

    def open_gate(*a, **k):          # 不让限频把这条测试变成 30 秒一轮的等待
        return True, "测试放行"

    def no_append(*a, **k):
        raise AssertionError("失败了还记账？")

    argv = sys.argv[:]
    try:
        upload.upload_video = explode
        ratelimit.check = open_gate
        cleanup.append_manifest = no_append
        sys.argv = ["upload_pixiv.py", "--day", day, "--games", ",".join(games), "--publish"]
        rc = up.main()
        check("两条都尝试过（没被第一条带崩）", len(calls) == 2, f"{len(calls)} 次：{calls}")
        check("失败时退出码非 0", rc == 1, f"rc={rc}")
    finally:
        sys.argv = argv
        upload.upload_video = real_upload
        ratelimit.check = real_check
        cleanup.append_manifest = real_append


def main() -> int:
    print("=" * 52)
    print("upload_pixiv.py 单测（不联网）")
    print("=" * 52)
    test_desc_limits()
    test_tags_and_title()
    test_meta_cfg_override()
    test_dedupe()
    test_dry_run_makes_no_request()
    test_one_bad_item_does_not_kill_queue()
    print(f"\n结果：{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
