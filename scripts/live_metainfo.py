"""真实 API 验证：标题汉化 + 智能简介。

用配置里真实的 LLM Key 跑一遍，看看实际产出的质量和结构。
（不打印 Key）

Usage: python scripts/live_metainfo.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili.config import Config  # noqa: E402
from yt2bili.llm import LLMRefiner  # noqa: E402
from yt2bili.metainfo import MetadataLocalizer  # noqa: E402

# 真实抓到的英文标题
TITLES = [
    "These Are the Best AI Tools in 2026",
    "iPhone Duo Launch Review: The Two Screens",
    "RTX Spark性能解析：本地AI、創作、遊戲，我全都要？| 笔吧评测室",
]

# 仿真的中文字幕流（真实科技评测的口语风格）
SUBTITLES = "\n".join([
    "大家好，今天我们聊聊本地跑大模型到底需要什么硬件。",
    "首先是最多人问的显卡，显存是绕不开的第一道坎。",
    "1080P 的卡只能跑小模型，大一点就得往上加。",
    "其次是内存，模型加载的时候会先吃一部分内存。",
    "很多人忽略了一点，内存不够会直接卡在加载阶段。",
    "再说散热，笔记本连续跑满功耗十几分钟就降频。",
    "我实测下来，风扇转速拉满以后温度还是能压住的。",
    "然后是硬盘，模型文件动辄几十 G，读写速度也影响加载。",
    "最后说结论：先把显卡选对，内存宁可多花点也别省。",
    "如果你预算有限，我建议先把钱花在显卡上。",
])


def main() -> int:
    cfg = Config.load()
    llm = LLMRefiner.from_config(cfg)
    if not llm:
        print("❌ 没读到 LLM 配置（localize.llm.api_key 为空）")
        return 1
    print(f"✅ 用模型：{llm.model} @ {llm.base_url}\n")

    loc = MetadataLocalizer.from_config(cfg, llm=llm)

    print("=" * 70)
    print("标题汉化")
    print("=" * 70)
    for t in TITLES:
        out = loc.localize_title(t)
        print(f"\n原：{t}")
        print(f"中：{out or '(没生成，保留原文)'}")

    print("\n" + "=" * 70)
    print("智能简介")
    print("=" * 70)
    desc = loc.generate_description(
        title="How to Run AI on Your Own PC in 2026",
        subtitle_text=SUBTITLES,
        original_desc="A practical guide to local AI hardware.",
        channel="普普通通Tony大叔",
        duration=600,
    )
    print(desc or "(没生成)")

    print("\n" + "=" * 70)
    print(f"简介长度：{len(desc)} 字")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
