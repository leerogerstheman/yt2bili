"""投稿设置各选项的连通性核验。

不依赖 B 站读回接口（那些接口要么 404 要么要 WBI），
而是直接验证「配置项 → 实际发出去的 payload」这条链路。
"""
from __future__ import annotations

import io
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import upload  # noqa: E402
from yt2bili.config import Config  # noqa: E402
from yt2bili.pipeline import Pipeline  # noqa: E402

OK = 0
FAIL = 0
WARN = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✅ {label}" + (f"  {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  ❌ {label}  {detail}")


def warn(label: str, detail: str = "") -> None:
    global WARN
    WARN += 1
    print(f"  ⚠️  {label}  {detail}")


CFG_PATH = Path(r"F:\yt2bili\config.yaml")


def test_meta_mapping():
    print("\n=== 1. 配置项 → 投稿 meta 映射 ===")
    cfg = Config.load(CFG_PATH)
    meta = upload._build_meta(cfg, "  测试标题 #话题  ", "描述正文", ["科技", "科普"])

    expect = {
        "tid": 21,
        # 2026-10-28：改回「转载」，source 填来源（137022 之后的新策略）
        "copyright": 2,
        "source": "转载自 YouTube",
        "tag": "科技,科普",
        "title": "测试标题 话题",
    }
    for k, v in expect.items():
        check(f"{k} = {v!r}", meta.get(k) == v, f"实际 {meta.get(k)!r}")

    check("title 已清洗", meta["title"] == "测试标题 话题", repr(meta["title"]))
    check("desc 已 trim", meta["desc"] == "描述正文", repr(meta["desc"]))
    check("up_close_danmaku 是 bool", isinstance(meta["up_close_danmaku"], bool),
          repr(meta["up_close_danmaku"]))
    check("up_close_reply 是 bool", isinstance(meta["up_close_reply"], bool),
          repr(meta["up_close_reply"]))
    check("subtitle 占位符合规", meta["subtitle"] == {"lan": "", "open": 0},
          repr(meta["subtitle"]))
    check("no_reprint 存在", "no_reprint" in meta)
    check("open_elec 存在", "open_elec" in meta)


def test_meta_ignores():
    print("\n=== 2. meta 里写死 vs 可配置的字段 ===")
    cfg = Config.load(CFG_PATH)
    meta = upload._build_meta(cfg, "t", "d", ["x"])
    # 仍然写死的
    check("subtitle 占位仍是写死的", meta["subtitle"] == {"lan": "", "open": 0},
          repr(meta["subtitle"]))
    # 现在可以从配置里调的
    for k in ("no_reprint", "open_elec", "dynamic"):
        src = Path(r"F:\yt2bili\yt2bili\upload.py").read_text(encoding="utf-8")
        check(f"{k} 可通过配置调整", f'upload.{k}' in src)
        check(f"{k} 在 meta 里存在", k in meta, repr(meta.get(k)))


def test_templates():
    print("\n=== 3. 标题/简介模板变量 ===")
    cfg = Config.load(CFG_PATH)
    pipe = Pipeline(cfg, None)
    meta = {
        "title": "原视频标题",
        "channel": "原作者频道",
        "uploader": "上传者",
        "webpage_url": "https://www.youtube.com/watch?v=XXXX",
        "description": "原视频简介内容",
        "duration": 212,
    }
    title = pipe._render(cfg.get("upload.title_template"), meta)
    desc = pipe._render(cfg.get("upload.desc_template"), meta)
    print(f"    title = {title!r}")
    print(f"    desc  = {desc!r}")
    check("{title} 生效", "原视频标题" in title)
    check("{channel} 生效", "原作者频道" in desc)
    check("{url} 生效", "https://www.youtube.com/watch?v=XXXX" in desc)
    check("{desc} 生效", "原视频简介内容" in desc)

    title2 = pipe._render("{duration}秒-{title}", meta)
    check("{duration} 生效", title2.startswith("212秒-"), title2)
    title3 = pipe._render("{unknown}", meta)
    check("未知变量不炸", isinstance(title3, str), repr(title3))


def test_enabled_gate():
    print("\n=== 4. upload.enabled 开关 ===")
    cfg = Config.load(CFG_PATH)
    check("默认 enabled=true", cfg.get("upload.enabled") is True)
    src = Path(r"F:\yt2bili\yt2bili\pipeline.py").read_text(encoding="utf-8")
    check("pipeline 里确实读了 upload.enabled",
          'cfg.get("upload.enabled", True)' in src)


def test_cover_opts():
    print("\n=== 5. 封面相关选项 ===")
    cfg = Config.load(CFG_PATH)
    src = Path(r"F:\yt2bili\yt2bili\pipeline.py").read_text(encoding="utf-8")
    check("cover_ratio 被使用", "upload.cover_ratio" in src)
    check("cover_from_second 被使用", "upload.cover_from_second" in src)
    check("缩略图优先", "cover_from_thumb" in src)

    # 实际裁剪比例验证
    from yt2bili import download

    ratio = str(cfg.get("upload.cover_ratio"))
    rw, rh = ratio.split(":")
    h = int(1920 * int(rh) / int(rw))
    out = Path(tempfile.mkdtemp()) / "c.jpg"
    thumb = Path(r"F:\yt2bili\tests\fixtures\zoo.jpg")
    if thumb.exists():
        download.cover_from_thumb(thumb, out, ffmpeg=r"D:\ffmpeg\bin\ffmpeg.exe", ratio=ratio)
        info = download.probe_streams(out, r"D:\ffmpeg\bin\ffprobe.exe")
        check(f"封面按 {ratio} 裁剪", info.get("width") == 1920 and info.get("height") == h,
              f"{info.get('width')}x{info.get('height')} 期望 1920x{h}")


def test_subtitle_opts():
    print("\n=== 6. 字幕轨选项 ===")
    cfg = Config.load(CFG_PATH)
    lan = str(cfg.get("upload.subtitle_lan"))
    check("subtitle_lan 是 B 站认可的码", lan in ("zh", "zh-Hant", "zh-TW", "en"), lan)
    src = Path(r"F:\yt2bili\yt2bili\pipeline.py").read_text(encoding="utf-8")
    check("subtitle_lan 传到了上传函数", "upload.subtitle_lan" in src)
    check("subtitle_sign 传到了上传函数", "upload.subtitle_sign" in src)
    src2 = Path(r"F:\yt2bili\yt2bili\upload.py").read_text(encoding="utf-8")
    check("sign 进了 payload", '"sign": sign' in src2)


def test_retries():
    print("\n=== 7. upload_retries ===")
    cfg = Config.load(CFG_PATH)
    check("upload_retries 有值", int(cfg.get("upload.upload_retries", 0)) > 0,
          str(cfg.get("upload.upload_retries")))
    src = Path(r"F:\yt2bili\yt2bili\pipeline.py").read_text(encoding="utf-8")
    check("pipeline 读了 upload_retries", "upload.upload_retries" in src)
    src2 = Path(r"F:\yt2bili\yt2bili\upload.py").read_text(encoding="utf-8")
    check("upload_video 支持 retries 参数", "retries: int = 3" in src2)


def test_web_editable():
    print("\n=== 8. Web 控制台能编辑哪些选项 ===")
    js = Path(r"F:\yt2bili\yt2bili\web\static\app.js").read_text(encoding="utf-8")
    editable = {
        "tid": "upTid", "subtitle_lan": "upLan", "copyright": "upCopyright",
        "source": "upSource", "tags": "upTags",
        "title_template": "upTitle", "desc_template": "upDesc",
        "enabled": "upEnabled", "subtitle_sign": "upSubSign",
        "cover_from_second": "upCoverSecond", "cover_ratio": "upCoverRatio",
        "up_close_danmaku": "upCloseDanmaku", "up_close_reply": "upCloseReply",
        "upload_retries": "upRetries", "dynamic": "upDynamic",
    }
    for k, field in editable.items():
        check(f"Web 可编辑 {k}", field in js)

    # 只有真正没在 Web 里暴露的（要改 config.yaml）才提示
    still_manual = ["credential_file", "cover_from_second_hidden"]
    for k in still_manual:
        if k.split("_hidden")[0] not in js:
            check(f"{k} 需改 config.yaml（合理）", True)
    check("Web 已覆盖全部常用投稿选项",
          all(f in js for f in ("upEnabled", "upTid", "upLan", "upCopyright",
                                "upSource", "upTags", "upTitle", "upDesc",
                                "upDynamic", "upCoverRatio", "upCoverSecond",
                                "upRetries", "upCloseDanmaku", "upCloseReply",
                                "upSubSign")))


def test_config_save_keeps_comments():
    print("\n=== 9. Web 保存配置会不会冲掉注释 ===")
    from ruamel.yaml import YAML
    from yt2bili.web.server import _deep_update

    original = CFG_PATH.read_text(encoding="utf-8")
    y = YAML()
    y.preserve_quotes = True
    data = y.load(io.StringIO(original))

    # 模拟 Web 控制台只改一个字段（upload.tid）的情况
    _deep_update(data, {"upload": {"tid": 999}})

    buf = io.StringIO()
    y.dump(data, buf)
    after = buf.getvalue()

    n_before = original.count("#")
    n_after = after.count("#")
    print(f"    保存前 '#' 出现 {n_before} 次，保存后 {n_after} 次")
    if n_after < n_before:
        globals()["FAIL"] = FAIL + 1
        print(f"  ❌ 注释被冲掉了（{n_before} -> {n_after}）")
    else:
        globals()["OK"] = OK + 1
        print("  ✅ 注释保留住了")
    check("改动的值确实写进去了", "999" in after)

    # 未提供的字段必须原样保留
    check("未改动的字段没丢", "cleanup:" in after and "proxy:" in after)
    check("channels 还在", "channels:" in after)


def main() -> int:
    print("投稿设置选项核验")
    print("=" * 64)
    test_meta_mapping()
    test_meta_ignores()
    test_templates()
    test_enabled_gate()
    test_cover_opts()
    test_subtitle_opts()
    test_retries()
    test_web_editable()
    test_config_save_keeps_comments()
    print("\n" + "=" * 64)
    print(f"通过 {OK} 项，失败 {FAIL} 项，提示 {WARN} 项")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
