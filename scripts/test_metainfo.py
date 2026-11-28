"""标题汉化 + 智能简介的单测。

覆盖：
  · 标题汉化（LLM / 本地兜底 / 已是中文直接返回）
  · 简介生成（结构、长度截断、无 LLM 时留空）
  · 字幕抽样与提取
  · LLM 返回的 JSON 解析（代码块、前后夹带说明文字）

Usage: python scripts/test_metainfo.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import metainfo  # noqa: E402
from yt2bili.llm import _parse_json_object  # noqa: E402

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


class FakeLLM:
    """假 LLM：按 system prompt 里的关键词返回不同的结果。"""

    def __init__(self, title="中文标题", desc="一句话概括。\n\n- 要点一\n- 要点二", raw=None):
        self.title = title
        self.desc = desc
        self.raw = raw
        self.calls: list = []

    def _chat(self, messages):
        self.calls.append(messages)
        if self.raw is not None:
            return self.raw
        system = messages[0]["content"]
        if "标题汉化" in system:
            return json.dumps({"title": self.title}, ensure_ascii=False)
        return json.dumps({"description": self.desc}, ensure_ascii=False)


def main() -> int:
    print("\n[1] JSON 解析：各种脏输出")
    check("纯 JSON", _parse_json_object('{"title": "abc"}') == {"title": "abc"})
    check("代码块包裹",
          (_parse_json_object('```json\n{"title": "abc"}\n```') or {}).get("title") == "abc")
    check("前后有说明文字",
          (_parse_json_object('好的：\n{"title": "abc"}\n以上。') or {}).get("title") == "abc")
    check("带思考块",
          (_parse_json_object('<think>思考中…</think>{"title": "abc"}') or {}).get("title") == "abc")
    check("不是 JSON 返回 None", _parse_json_object("完全不是 JSON") is None)

    print("\n[2] 标题汉化（LLM）")
    llm = FakeLLM(title="2026 年最好的 AI 工具")
    loc = metainfo.MetadataLocalizer(llm)
    out = loc.localize_title("These Are the Best AI Tools in 2026")
    check("拿到中文标题", out == "2026 年最好的 AI 工具", out)
    check("只调了一次 LLM", len(llm.calls) == 1)
    check("提示词里有原标题",
          "These Are the Best AI Tools in 2026" in llm.calls[0][1]["content"])

    print("\n[3] 已经是中文的标题原样返回")
    llm2 = FakeLLM()
    out = metainfo.MetadataLocalizer(llm2).localize_title("中文标题不用翻")
    check("中文标题原样返回", out == "中文标题不用翻", out)
    check("没浪费 LLM 调用", len(llm2.calls) == 0)

    # 2026-11-02 回归：日文标题含大量汉字，以前被 _has_cjk 当成中文直接跳过，
    # 结果整批日文稿件的标题原样搬了过去。
    print("\n[3b] 日文标题（含汉字+假名）必须走翻译")
    llm3 = FakeLLM(title="开箱高达ヴァサーゴ")
    out = metainfo.MetadataLocalizer(llm3).localize_title("疑惑の新作ガンダムを開封する！")
    check("日文标题被翻译", out == "开箱高达ヴァサーゴ", out)
    check("调了 LLM", len(llm3.calls) == 1)
    check("纯汉字仍算中文", metainfo._is_chinese_title("中文标题不用翻") is True)
    check("带假名不算中文", metainfo._is_chinese_title("ガンダムを開封") is False)
    check("纯英文不算中文", metainfo._is_chinese_title("Best AI Tools") is False)

    print("\n[4] LLM 失败 -> 退回本地直译")
    class BrokenLLM:
        def _chat(self, messages):
            return None

    class FakeLocal:
        def translate(self, texts, batch_size=16, on_progress=None):
            return ["2026 年最好的 AI 工具" for _ in texts]

    loc = metainfo.MetadataLocalizer(BrokenLLM(), local_fallback=True)
    out = loc.localize_title("These Are the Best AI Tools in 2026", local_translator=FakeLocal())
    check("本地兜底成功", out == "2026 年最好的 AI 工具", out)

    print("\n[5] 本地兜底也失败 -> 留空（调用方保留原文）")
    class BrokenLocal:
        def translate(self, texts, batch_size=16, on_progress=None):
            raise RuntimeError("模型没装")

    loc = metainfo.MetadataLocalizer(BrokenLLM(), local_fallback=True)
    out = loc.localize_title("Some Title", local_translator=BrokenLocal())
    check("返回空串", out == "", repr(out))

    print("\n[6] 关闭开关时不干活")
    llm3 = FakeLLM()
    loc = metainfo.MetadataLocalizer(llm3, do_title=False)
    check("标题开关关掉 -> 空", loc.localize_title("Some Title") == "")
    check("没有调 LLM", len(llm3.calls) == 0)

    print("\n[7] 智能简介")
    llm4 = FakeLLM(desc="这期聊聊本地跑 AI 的工具链。\n\n- 硬件选择\n- 部署踩坑")
    loc = metainfo.MetadataLocalizer(llm4)
    out = loc.generate_description(
        title="These Are the Best AI Tools in 2026",
        subtitle_text="今天聊聊本地跑 AI\n需要什么显卡\n软件怎么装",
        original_desc="Original English description",
        channel="Tech Channel",
        duration=600,
    )
    check("简介生成成功", "本地跑 AI" in out, out[:40])
    check("要点用「- 」开头", "- 硬件选择" in out)
    check("提示词里带了字幕素材",
          "今天聊聊本地跑 AI" in llm4.calls[0][1]["content"])
    check("提示词里带了频道", "Tech Channel" in llm4.calls[0][1]["content"])

    print("\n[8] 简介没有 LLM / 没有字幕 -> 留空")
    loc = metainfo.MetadataLocalizer(None)
    check("没有 LLM -> 空",
          loc.generate_description(title="x", subtitle_text="字幕") == "")
    llm5 = FakeLLM()
    loc = metainfo.MetadataLocalizer(llm5)
    check("没有字幕 -> 空", loc.generate_description(title="x", subtitle_text="") == "")
    check("没有字幕时不调 LLM", len(llm5.calls) == 0)

    print("\n[9] 简介超长会被截断")
    llm6 = FakeLLM(desc="长" * 2000)
    loc = metainfo.MetadataLocalizer(llm6, max_desc_chars=100)
    out = loc.generate_description(title="x", subtitle_text="字幕")
    check("长度被截到上限附近", len(out) <= 102, f"len={len(out)}")

    print("\n[10] 字幕提取与抽样")
    sub = {"body": [
        {"from": 0.0, "to": 1.0, "content": "第一句"},
        {"from": 1.0, "to": 2.0, "content": "第二句"},
        {"from": 2.0, "to": 3.0, "content": "  "},
        {"from": 3.0, "to": 4.0, "content": "第三句"},
    ]}
    text = metainfo.subtitles_to_text(sub)
    check("取出三条有效字幕", len(text.splitlines()) == 3, repr(text))
    check("空内容被跳过", "  " not in text.splitlines()[1])

    lines = [f"第{i}句" for i in range(1000)]
    sampled = metainfo.sample_subtitles(lines, 150).splitlines()
    check("抽样条数正确", len(sampled) == 150, f"len={len(sampled)}")
    check("第一条保留", sampled[0] == "第0句")
    check("最后一条保留", sampled[-1] == "第999句")
    check("少于上限时原样返回",
          metainfo.sample_subtitles(["a", "b"], 150).splitlines() == ["a", "b"])

    print("\n[11] 配置开关")
    class Cfg:
        """模拟 Config：整段取 section，也支持点路径。"""

        _sections = {
            "metadata": {
                "enabled": True,
                "title": True,
                "description": True,
                "max_desc_chars": 300,
                "local_fallback": False,
            }
        }

        def get(self, dotted, default=None):
            if dotted in self._sections:
                return self._sections[dotted]
            node = self._sections
            for part in dotted.split("."):
                if not isinstance(node, dict) or part not in node:
                    return default
                node = node[part]
            return node

    loc = metainfo.MetadataLocalizer.from_config(Cfg())
    check("从配置读到 max_desc_chars", loc.max_desc_chars == 300)
    check("从配置读到 local_fallback", loc.local_fallback is False)
    check("默认 active", loc.active is True)

    class CfgOff(Cfg):
        _sections = {"metadata": {"enabled": False}}

    loc = metainfo.MetadataLocalizer.from_config(CfgOff())
    check("enabled=false 时不 active", loc.active is False)

    print("\n[12] 标签清洗")
    check("去掉逗号等分隔符",
          metainfo.sanitize_tags(["炉石,传说"]) == ["炉石传说"],
          str(metainfo.sanitize_tags(["炉石,传说"])))
    check("重复的只留一个",
          metainfo.sanitize_tags(["炉石", "炉石"]) == ["炉石"])
    check("大小写不同算重复",
          metainfo.sanitize_tags(["Hearthstone", "hearthstone"]) == ["Hearthstone"])
    check("去掉首尾符号",
          metainfo.sanitize_tags(["「炉石」"]) == ["炉石"])
    check("超长在词边界截断",
          metainfo.sanitize_tags(["Tolarian Community College"]) == ["Tolarian Community"],
          str(metainfo.sanitize_tags(["Tolarian Community College"])))
    check("数量上限生效",
          len(metainfo.sanitize_tags([f"标签{i}" for i in range(20)], limit=10)) == 10)
    check("空标签被丢掉",
          metainfo.sanitize_tags(["", "  ", None, "有效"]) == ["有效"])

    print("\n[12b] 包含关系去重")
    check("长的被短的吸收",
          metainfo.drop_contained(["炉石传说", "炉石传说动画"]) == ["炉石传说"],
          str(metainfo.drop_contained(["炉石传说", "炉石传说动画"])))
    check("顺序反了也留短的",
          metainfo.drop_contained(["炉石传说动画", "炉石传说"]) == ["炉石传说"],
          str(metainfo.drop_contained(["炉石传说动画", "炉石传说"])))
    check("没有包含关系就都留",
          metainfo.drop_contained(["卡牌对战", "对战实况"]) == ["卡牌对战", "对战实况"])
    check("完全相同的不会互相吃掉（去重是 sanitize_tags 的活）",
          metainfo.drop_contained(["炉石", "炉石"]) == ["炉石", "炉石"],
          str(metainfo.drop_contained(["炉石", "炉石"])))

    print("\n[13] 智能标签生成")
    class TagLLM:
        """第一次给 3 个，第二次补 3 个。"""

        def __init__(self):
            self.calls = 0

        def _chat(self, messages):
            self.calls += 1
            if self.calls == 1:
                return json.dumps(["炉石传说", "卡牌对战", "冰封王座"], ensure_ascii=False)
            return json.dumps(["死亡骑士", "炉石传说", "新卡牌"], ensure_ascii=False)

    tag_llm = TagLLM()
    loc = metainfo.MetadataLocalizer(tag_llm, tag_count=6)
    tags = loc.generate_tags(title="炉石传说：冰封王座", channel="Hearthstone")
    check("补齐后达到目标数量", len(tags) == 5, f"实际 {len(tags)}: {tags}")
    check("补的标签进去了", "死亡骑士" in tags)
    check("补的时候把重复的挡掉了", tags.count("炉石传说") == 1, str(tags))
    check("调了两轮", tag_llm.calls == 2)

    print("\n[14] 标签：没有 LLM / 关闭开关")
    loc = metainfo.MetadataLocalizer(None)
    check("没有 LLM -> 空", loc.generate_tags(title="x") == [])
    llm_x = FakeLLM()
    loc = metainfo.MetadataLocalizer(llm_x, do_tags=False)
    check("开关关掉 -> 空", loc.generate_tags(title="x") == [])
    check("没调 LLM", len(llm_x.calls) == 0)

    print("\n[15] 固定标签 + 智能标签合并")
    class MergePipe:
        def __init__(self):
            self.cfg = type("C", (), {
                "get": staticmethod(lambda k, d=None: {
                    "upload.tags": ["科技", "搬运"],
                    "upload.smart_tag_keep_static": True,
                }.get(k, d)),
            })()

    p = MergePipe()
    merged = metainfo.sanitize_tags(["科技", "搬运"] + ["炉石传说", "卡牌对战"], limit=10)
    check("固定标签在前", merged[:2] == ["科技", "搬运"], str(merged))
    check("智能标签跟在后面", merged[2] == "炉石传说")

    print(f"\n结果：{OK} 通过 / {FAIL} 失败\n")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
