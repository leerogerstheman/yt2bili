#!/usr/bin/env python
"""pixiv 每日产物 → B站直投适配器（只上传 + 记账，不碰 YouTube 那条 Pipeline）。

为什么不走 yt2bili 的 Pipeline（实测，2026-10-28）：
  · `videos` 表以 YouTube video_id 为主键，本地 mp4 没有入口；
  · prepare 阶段两道闸连 force 都不绕：
      - filters.languages = ["en","ja"] → 中文标题直接判掉
      - official.py 的品牌表里就有 原神 / 崩坏 / 星穹铁道 / 明日方舟，再叠
        PV|预告|trailer 正则 → 排行榜标题会被当"官方物料"拒收
  · desc_template 会把 {url} {channel}（YouTube 链接和原频道）塞进简介，
    upload.source 又是"转载自 YouTube" —— 对 pixiv 稿件全是错的署名。

为什么仍然复用它的 ratelimit + published.jsonl：
  B站的 137022 是**按账号**计频控的，这批稿子和现有 45 条/天的流水共用同一个
  credentials.json。另记一本账等于没账，两边各自以为还有余量就会一起撞墙。

默认 dry-run：只打印将要提交的元数据和额度余量，一个请求都不发。加 --publish 才真投。
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]          # F:\yt2bili
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from yt2bili import cleanup, config as cfg_mod, ratelimit, upload  # noqa: E402

PIXIV_ROOT = Path(r"F:\PixivOutput\daily")


def games_order() -> dict:
    """从 daily_pixiv.json 读游戏顺序：日更在前、三日批在后，投递照这个顺序走。"""
    try:
        cfg = json.loads(Path(r"F:\PixivCrawler\daily_pixiv.json").read_text(encoding="utf-8"))
        return {g["key"]: i for i, g in enumerate(cfg.get("games") or [])}
    except Exception:  # noqa: BLE001
        return {}
DESC_LIMIT = 2000          # _build_meta 里截断到这个数
TITLE_LIMIT = 80           # sanitize_title 的上限
TAG_LIMIT = 10

# B站的两个分区接口（upload.fetch_tids 里那两个 URL）现在都返回 404，所以
# `yt2bili tids` 打出来的永远是那份 32 行内置表 —— 里面没有绘画/同人类子分区。
# 21（生活-日常）是这条流水已经投出 200+ 稿、确认有效的值。要换分区必须先实测
# 确认 tid（投稿页抓一次真实请求），别照抄网上的数字。
TID_DEFAULT = 21

# 标签走中文词：B站的流量入口是站内搜索，pixiv 那边的日文 tag 在这里没用。
GAME_TAGS = {
    "genshin": ["原神", "米哈游"],
    "hsr": ["崩坏星穹铁道", "星穹铁道", "米哈游"],
    "wuthering": ["鸣潮", "库洛游戏"],
    "arknights": ["明日方舟", "鹰角"],
    "endfield": ["明日方舟终末地", "明日方舟", "鹰角"],
    "zzz": ["绝区零", "米哈游"],
    "ba": ["蔚蓝档案", "悠星"],
}
COMMON_TAGS = ["pixiv", "同人插画", "插画", "绘师"]

# 2026-10-31：B站的「版本激励计划 / UP主应援计划」是靠**活动话题标签**参与的，
# 投稿时把活动名当标签带上，创作中心才会把稿件算进该活动。活动名就是活动页
# 的 <title>，换版本时只改这里。
#   hsr      崩坏星穹铁道4.6版本激励计划   .../blackboard/era/69JWJC4sscgLPETi.html
#   zzz      绝区零3.3版本激励计划        .../blackboard/era/QKyBzxCD0fdT6vGH.html
#   endfield 明日方舟：终末地UP主应援计划-丹青渡 .../blackboard/era/hProYF7NSH5CPvi7.html
# 创作激励走「话题」（topic_id），不是投稿标签。
# 之前把活动名写进 tag 是错的：标签挂上去了，但不计入活动参与（2026-11-05 用户指出）。
# 数据来源：GET https://member.bilibili.com/x/vupre/web/topic/type?type_id=21&ps=200
# 合集（B站 season）：用户 2026-11-05 手工建好 9 个，投稿时带上 season_id 直接进合集。
# 数据来自 GET /x2/creative/web/seasons?pn=1&ps=30&draft=1&source=0
SEASON_IDS = {
    "genshin":   9502777,   # 原神
    "hsr":       9502794,   # 星铁
    "arknights": 9502803,   # 明日方舟
    "ba":        9502832,   # 蔚蓝档案
    "r1999":     9502850,   # 重返未来1999
    "zzz":       9502824,   # 绝区零
    "nte":       9502876,   # 异环
    "wuthering": 9502860,   # 鸣潮
    "endfield":  9502891,   # 终末地
    "hi3":       9502933,   # 崩坏三（2026-11-05 用户补建）
}

_at_base_memo = None

ACTIVITY_TOPICS = {
    "genshin":   {"name": "原神至冬二创",               "topic_id": 1345926, "mission_id": 4073493},
    "arknights": {"name": "明日方舟创作者应援计划",       "topic_id": 8314,    "mission_id": 4072804},
    "zzz":       {"name": "绝区零UP主激励计划",          "topic_id": 1200649, "mission_id": 4072086},
    "hsr":       {"name": "崩坏：星穹铁道创作者激励计划", "topic_id": 1032671, "mission_id": 4072127},
    "wuthering": {"name": "鸣潮创作激励计划",            "topic_id": 1200073, "mission_id": 4071242},
    # 终末地：主话题取自活动页（topic_id 1325166）；该分区子话题共用 mission 4071745。
    # 为稳妥只带 topic_id，不带 mission_id（mission 与主话题的对应关系未实测）
    "endfield":  {"name": "明日方舟终末地创作者应援计划", "topic_id": 1325166, "mission_id": 4071745},
    # 1999 有两个话题同属 mission 4072917：
    #   活动话题 = 版本话题（当前的 4.1），普通话题 = 创作者激励计划
    #   能直接发的是前者；后者要靠 topic_detail 才能一起挂上（未实现）
    "r1999":     {"name": "重返未来4.1版本", "topic_id": 1350683, "mission_id": 4072917,
                  "regular_name": "重返未来1999创作者激励计划", "regular_topic_id": 1050207},
    # 异环：三个话题同属 mission 4072870，选「创作激励」那个。
    # 「1.5版本创作激励」带版本号 → 活动话题（和 1999 的 4.1版本 同类）；
    # 攻略/二创征集不符合我们的内容形态。
    "nte":       {"name": "异环1.5版本创作激励", "topic_id": 1350517, "mission_id": 4072870},
    # 蔚蓝档案、崩坏3：当前没有对应创作激励活动
}


# pixiv 走独立账号时，账本是 published_pixiv.jsonl（不是主号的 published.jsonl）。
# 2026-11-03 踩过：这里写死 published.jsonl，导致 has_pending 永远 True →
# pick_day 永远返回最老批次 → 那批早已投完 → 兜底任务每天空转、新批次发不出去。
LEDGER_PATH = Path(r"F:\yt2bili\published_pixiv.jsonl")


def has_pending(batch_dir: Path) -> bool:
    """这一批还有没有没投出去的稿。

    先看显式标记：采集时的钩子投不出去会写 _pending_publish.json，
    这是最可信的信号（不依赖账本对不上这种隐式推断）。
    再退回账本 diff。
    """
    if not batch_dir.exists():
        return False
    # 标记里 bili=true 表示「B站 缺」，bili=false 表示「B站 已投、只是抖音缺」。
    # 之前只要看到标记就判「这批还没投完」，结果 11-03 有一条只剩抖音的旧标记，
    # 让 pick_day 永远停在 11-03，11-04 的新批次投不出去（2026-11-05 发现）。
    for mk in batch_dir.glob("*/_pending_publish.json"):
        try:
            _m = json.loads(mk.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return True          # 读不懂就当它缺，宁可多投一次
        if _m.get("bili") is not False:
            return True          # 缺 B站，或老格式（没有 bili 字段）
    ledger = LEDGER_PATH
    if not ledger.exists():
        return True
    done = set()
    for line in ledger.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        vid = str(r.get("video_id") or "")
        if vid.startswith(f"pixiv-{batch_dir.name}-"):
            done.add(vid)
    return any((m.parent / "manifest.json").exists() and
               f"pixiv-{batch_dir.name}-{m.parent.name}" not in done
               for m in batch_dir.glob("*/manifest.json"))


def pick_day(root: Path, day: str | None) -> str:
    """没给 --day 就取「今天之前、且已跑完的」最新批次。

    必须满足两个条件：
      1. 日期早于今天 —— 当天那批 09:00 才开始跑，10:00 投递时还没出完；
      2. 有 _batch_done.json —— 否则会把只出了两三个 manifest 的半成品投出去。
    老批次没有标记时，退而用「3 小时没再改动过」判断。
    """
    if day:
        return day
    from datetime import date, timedelta

    today = date.today().isoformat()
    # 只认最近 2 天内的批次：更早的是历史遗留（当时还没接投递），
    # 否则「最老优先」会把 5 天前的旧内容先发出去。
    cutoff = (date.today() - timedelta(days=2)).isoformat()
    done = sorted(p.name for p in root.glob("2*")
                  if cutoff <= p.name < today
                  and (p / "_batch_done.json").exists()
                  and not (p / "_skip_publish.json").exists())
    if done:
        # 最老的待发批次优先：新批次一直冒出来，旧批次会被饿死在队列里
        for name in done:
            if has_pending(root / name):
                return name
        return done[-1]
    cands = [p.name for p in root.glob("2*")
             if p.name < today and any(p.glob("*/manifest.json"))
             and time.time() - p.stat().st_mtime > 3 * 3600]
    if not cands:
        raise SystemExit(f"{root} 下没有「今天之前且已跑完」的批次（今天那批可能还在跑）")
    return sorted(cands)[-1]


def _release_slot(day: str, game: str) -> None:
    """上传失败时把已分配的槽位还回去。

    不还的话，10:00 这种被占住却没人发的空洞会一直留在 slot_alloc.json 里，
    后面的稿件只能往后排（2026-11-05 踩到）。
    """
    try:
        if r"F:\PixivCrawler" not in sys.path:
            sys.path.insert(0, r"F:\PixivCrawler")
        import slot_alloc
        slot_alloc.release(str(day), f"pixiv-{day}-{game}")
        slot_alloc.release(str(day), f"pixiv-{day}-{game}-birthday")
        slot_alloc.release(str(day), f"pixiv-{day}-{game}-release")
        slot_alloc.release(str(day), f"pixiv-{day}-{game}-launch")
    except Exception:  # noqa: BLE001
        pass


def bgm_line(man: dict) -> str:
    """简介里的 BGM 一行。manifest 的 bgm 是 "+" 拼起来的文件名，去掉扩展名更好读。"""
    raw = str(man.get("bgm") or "").strip()
    if not raw:
        return ""
    names = []
    for n in raw.split("+"):
        n = re.sub(r"\.(mp3|m4a|flac|wav|aac)$", "", n.strip(), flags=re.I).strip()
        if n:
            names.append(n)
    if not names:
        return ""
    return "BGM：" + " / ".join(names) + "\n"


def build_desc(man: dict, article: Path | None) -> str:
    """简介 = 说明头 + 全部作品署名清单（直接吃 文章.txt，去掉它的首行标题）。

    清单本身就是要给画师署名，所以不做"智能生成"，也不留空。
    """
    title = man.get("title") or ""
    span = ""
    if int(man.get("window_days") or 1) > 1:
        span = f"（{man.get('window_start')} ~ {man.get('window_end')}）"
    head = (
        f"{title}{span}\n\n"
        "图源 pixiv，图片排序按点赞数排序选出。"
        "版权归原作者所有，作品与画师对照见下方清单。\n"
        + bgm_line(man) + "\n"
    )
    lines: list[str] = []
    if article and article.exists():
        body = article.read_text(encoding="utf-8").splitlines()
        lines = [ln.strip() for ln in body[1:] if ln.strip()]     # 首行是标题
        lines = [re.sub(r"\s*\|\s*❤\d+\s*$", "", ln) for ln in lines]   # 不显示点赞数
    if not lines:
        for r in man.get("top") or []:
            lines.append(f"{r.get('rank')}. {r.get('title')} | {r.get('author')}")
    tail = f"\n\n作品清单（{len(lines)} 条）：\n"
    budget = DESC_LIMIT - len(head) - len(tail) - 40               # 给截断标注留位子
    kept: list[str] = []
    used = 0
    for ln in lines:
        if used + len(ln) + 1 > budget:
            break
        kept.append(ln)
        used += len(ln) + 1
    dropped = len(lines) - len(kept)
    desc = head + tail + "\n".join(kept)
    if dropped:
        desc += f"\n……其余 {dropped} 条见视频内标注"
    return desc[:DESC_LIMIT]


def character_tags(man: dict, limit: int = 2) -> list[str]:
    """角色中文名：直接复用 PixivCrawler 那边的抽取逻辑（共用 character_alias.json）。"""
    try:
        import sys as _sys
        if r"F:\PixivCrawler" not in _sys.path:
            _sys.path.insert(0, r"F:\PixivCrawler")
        import douyin_publish as _dy
        return _dy.character_tags(man, limit=limit)
    except Exception:  # noqa: BLE001
        return []


# ---------------------------------------------------------------- 生日特辑 ----
BIRTHDAY_TAGS_CN = {
    "genshin": ["原神", "二次元", "同人图"],
    "hsr": ["崩坏星穹铁道", "二次元", "同人图"],
    "arknights": ["明日方舟", "二次元", "同人图"],
    "ba": ["蔚蓝档案", "二次元", "同人图"],
    "zzz": ["绝区零", "二次元", "同人图"],
    "wuthering": ["鸣潮", "二次元", "同人图"],
}


KIND_WORD_CN = {"birthday": "生日特辑", "release": "实装纪念", "launch": "开服纪念"}
KIND_TAG_CN = {"birthday": "生日", "release": "实装", "launch": "开服"}


def date_kind(man: dict) -> str:
    k = str(man.get("date_kind") or "")
    if k in KIND_WORD_CN:
        return k
    return "birthday" if str(man.get("basis") or "official") == "official" else "release"


def is_birthday(man: dict) -> bool:
    return str(man.get("kind") or "") == "birthday"


GAME_CN = {
    "genshin": "原神", "hsr": "崩坏星穹铁道", "arknights": "明日方舟",
    "ba": "蔚蓝档案", "zzz": "绝区零", "wuthering": "鸣潮",
    "endfield": "明日方舟终末地", "hi3": "崩坏3", "r1999": "重返未来1999",
    "nte": "异环",
}


TOPIC_MISSION_CACHE = Path(r"F:\PixivCrawler\logs\topic_mission_cache.json")


def resolve_mission(topic_id: int, configured: int = 0) -> int:
    """用 topic/info 接口把话题对应的 mission_id 查出来（带磁盘缓存）。

    2026-11-05 发现：活动页 HTML 里只有 topic_id，没有 mission_id；
    但 /x/vupre/web/topic/info?topic_id= 会直接返回 mission_id。
    配置里填错了也不会静默失败 —— 以接口返回为准。
    """
    if not topic_id:
        return int(configured or 0)
    cache = {}
    if TOPIC_MISSION_CACHE.exists():
        try:
            cache = json.loads(TOPIC_MISSION_CACHE.read_text(encoding="utf-8"))
        except ValueError:
            cache = {}
    hit = cache.get(str(topic_id))
    if hit:
        return int(hit)
    try:
        import urllib.request
        c = json.loads(Path(r"F:\yt2bili\credentials_pixiv.json").read_text(encoding="utf-8"))
        ck = (f'SESSDATA={c["sessdata"]}; bili_jct={c["bili_jct"]}')
        req = urllib.request.Request(
            f"https://member.bilibili.com/x/vupre/web/topic/info?topic_id={int(topic_id)}",
            headers={"User-Agent": "Mozilla/5.0", "Cookie": ck,
                     "Referer": "https://member.bilibili.com/platform/upload/video/frame"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = (json.loads(r.read().decode("utf-8", "replace")).get("data") or {})
        mid = int(data.get("mission_id") or 0)
        if mid:
            cache[str(topic_id)] = mid
            TOPIC_MISSION_CACHE.parent.mkdir(parents=True, exist_ok=True)
            TOPIC_MISSION_CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1),
                                           encoding="utf-8")
            return mid
    except Exception:  # noqa: BLE001
        pass
    return int(configured or 0)


def _game_cn(man: dict) -> str:
    """生日特辑的 game_name 里存的是角色名，游戏名要从 game_key 反查。"""
    if str(man.get("kind") or "") == "birthday":
        return GAME_CN.get(str(man.get("game_key") or ""), str(man.get("game_name") or ""))
    return str(man.get("game_name") or "").strip()


def _md(man: dict) -> tuple[int, int]:
    """取生日的月-日。manifest 里 birthday 是 MM-DD，date 是 YYYY-MM-DD，两种都兼容。"""
    raw = str(man.get("birthday") or man.get("date") or man.get("window_end") or "")
    if len(raw) == 5 and raw[2] == "-":
        return int(raw[:2]), int(raw[3:])
    if len(raw) >= 10:
        return int(raw[5:7]), int(raw[8:10])
    return 1, 1

def birthday_bili_title(man: dict) -> str:
    """生日特辑标题：日期 · 游戏 · 角色 + 生日特辑/实装纪念 + 数量。"""
    md = _md(man)
    name = str(man.get("display_name") or man.get("game_name") or "").strip()
    word = KIND_WORD_CN[date_kind(man)]
    n = len(man.get("top") or [])
    game = _game_cn(man)
    tail = f"pixiv 精选{n}张同人图"
    return f"{md[0]}月{md[1]}日·{game}｜{name}{word}｜{tail}"


def birthday_bili_tags(man: dict) -> list[str]:
    """生日特辑标签：游戏 + 激励计划 + 角色名 + 生日/实装 + 通用。"""
    key = str(man.get("game_key") or "")
    name = str(man.get("display_name") or "").strip()
    word = KIND_TAG_CN[date_kind(man)]
    out: list[str] = []
    names = [x.strip() for x in name.replace("＆", "&").split("&") if x.strip()]
    for t in [_game_cn(man), *BIRTHDAY_TAGS_CN.get(key, []), *names, word,
              "pixiv", "同人插画", "插画", "绘师"]:
        s = str(t or "").strip()
        if s and s not in out:
            out.append(s)
    return out[:TAG_LIMIT]


def birthday_bili_desc(man: dict, article: Path | None) -> str:
    """生日特辑简介：说明 + 画师清单。"""
    mm, dd = _md(man)
    game = _game_cn(man)
    name = str(man.get("display_name") or "").strip()
    n = len(man.get("top") or [])
    kind = date_kind(man)
    if kind == "birthday":
        opening = f"今天是{name}的生日。"
    elif kind == "launch":
        opening = f"{mm}月{dd}日是{game}的开服日，也是{name}与大家见面的起点。"
    else:
        opening = f"{name}于{mm}月{dd}日首次实装上线。"
    head = (f"{mm}月{dd}日 · {game} · {name}{KIND_WORD_CN[kind]}\n\n"
            f"{opening}从 pixiv 挑了过去一年里最受欢迎的 {n} 张同人图，"
            f"按点赞数与时间加权排序。\n"
            f"图源 pixiv，版权归原作者所有，作品与画师对照见下方清单。\n"
            + bgm_line(man) + "\n")
    lines: list[str] = []
    if article and article.exists():
        body = article.read_text(encoding="utf-8").splitlines()
        lines = [ln.strip() for ln in body[1:] if ln.strip()]
        lines = [re.sub(r"\s*\|\s*❤\d+\s*$", "", ln) for ln in lines]
    if not lines:
        for r in man.get("top") or []:
            lines.append(f"{r.get('rank')}. {r.get('title')} | {r.get('author')}")
    tail = f"\n\n作品清单（{len(lines)} 条）：\n"
    budget = DESC_LIMIT - len(head) - len(tail) - 40
    kept, used = [], 0
    for ln in lines:
        if used + len(ln) + 1 > budget:
            kept.append(f"… 其余 {len(lines) - len(kept)} 条见评论区")
            break
        kept.append(ln)
        used += len(ln) + 1
    return head + tail.lstrip("\n") + "\n".join(kept)


def build_tags(man: dict) -> list[str]:
    key = str(man.get("game_key") or "")
    out: list[str] = []
    for t in [man.get("game_name"), *GAME_TAGS.get(key, []), *COMMON_TAGS]:
        s = str(t or "").strip()
        if s and s not in out:
            out.append(s)
    # 活动话题（版本话题，如「重返未来4.1版本」）走 topic_id + mission_id；
    # 常驻话题（如「重返未来1999创作者激励计划」）B站 那边就是个标签，按标签发即可。
    _at = ACTIVITY_TOPICS.get(key) or {}
    if _at.get("regular_name") and _at["regular_name"] not in out:
        out.insert(1 if out else 0, _at["regular_name"])
    # 角色中文名插在厂商后面，最多 2 个，保证不超过 10 个上限
    for ch in character_tags(man, limit=2):
        if ch and ch not in out:
            idx = 2 if len(out) > 2 else len(out)
            out.insert(idx, ch)
    return out[:TAG_LIMIT]


class MetaCfg:
    """_build_meta 只按点路径读 upload.*，这里给它一份 pixiv 专用覆盖。"""

    def __init__(self, base, overrides: dict):
        self._base = base
        self._over = overrides

    def get(self, dotted: str, default=None):
        if dotted in self._over:
            return self._over[dotted]
        return self._base.get(dotted, default)


def already(manifest_path: Path, key: str) -> dict | None:
    for rec in ratelimit.read_manifest(manifest_path):
        if rec.get("video_id") == key:
            return rec
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="把 PixivCrawler 的每日产物投到 B站")
    ap.add_argument("--day", help="批次末日 YYYY-MM-DD（默认：最新一个有 manifest 的批次）")
    ap.add_argument("--root", default=str(PIXIV_ROOT))
    ap.add_argument("--games", help="只投指定游戏 key，逗号分隔")
    ap.add_argument("--dirs", help="只投这些目录名（如 zzz_奥菲丝），逗号分隔")
    ap.add_argument("--config", help="yt2bili 的 config.yaml（默认自动查找）")
    ap.add_argument("--tid", type=int, default=TID_DEFAULT, help=f"分区 tid（默认 {TID_DEFAULT}）")
    ap.add_argument("--interval-min", type=int, default=0,
                    help="两条之间的最小间隔（0 = 用 config 的 upload.min_interval_minutes）")
    ap.add_argument("--max-wait-min", type=int, default=60, help="等闸最多等多久，超了就留着下次")
    ap.add_argument("--limit", type=int, default=0, help="本次最多投几条（0 = 不限）")
    ap.add_argument("--publish", action="store_true", help="真投递（默认只 dry-run）")
    ap.add_argument("--at", help="定时发布时间 HH:MM（今天；已过则明天）。不传=立即发布")
    ap.add_argument("--at-base", help="补投专用：当晚起点 HH:MM，同批每条 +45 分钟（不改常规 10:00 槽位）")
    ap.add_argument("--auto-slot", action="store_true",
                    help="自动取当天下一个空闲槽位（10:00/10:45/…/14:30），用满则立即发布")
    ap.add_argument("--force", action="store_true",
                    help="账本里记过的也重投。⚠️ 真会重投：upload_video 自己不做查重，"
                         "B站可能收两份")
    args = ap.parse_args()

    cfg = cfg_mod.Config.load(args.config)

    # pixiv 投的是另一个 B站 号（阿纳海姆医疗器械），所以凭据、账本、频控冷却
    # 都要和油管那套分开 —— 同一个号共用一本账是对的，不同号共用就会互相吃额度。
    cred_path = (os.environ.get("PIXIV_BILI_CRED")
                 or cfg.get("upload.credential_file_pixiv")
                 or cfg.get("upload.credential_file"))
    separate_acct = str(cred_path) != str(cfg.get("upload.credential_file"))
    if separate_acct:
        ratelimit.set_penalty_file(Path(cfg.logdir) / "rate_limit_pixiv.penalty")
        manifest_path = str(Path(cfg.get("cleanup.manifest")).with_name("published_pixiv.jsonl"))
    else:
        ratelimit.set_penalty_file(Path(cfg.logdir) / "rate_limit.penalty")
        manifest_path = cfg.get("cleanup.manifest")
    global LEDGER_PATH
    LEDGER_PATH = Path(manifest_path)
    cred = upload.load_credential(cred_path)

    root = Path(args.root)
    day = pick_day(root, args.day)
    only = {k.strip() for k in args.games.split(",")} if args.games else None

    if args.publish and cred is None:
        print("[!] 凭据读不到，投不了：", cred_path)
        return 2

    only_dirs = {x.strip() for x in args.dirs.split(",")} if getattr(args, "dirs", None) else None
    order = games_order()
    mfs = sorted(root.glob(f"{day}/*/manifest.json"),
                 key=lambda m: (order.get(m.parent.name, 99), m.parent.name))
    items = []
    for mf in mfs:
        man = json.loads(mf.read_text(encoding="utf-8"))
        if only and man.get("game_key") not in only:
            continue
        if only_dirs and mf.parent.name not in only_dirs:
            continue
        items.append((mf, man))
    if not items:
        print(f"[!] {day} 下没有可投批次（--games {only}）")
        return 2

    gap = args.interval_min or int(cfg.get("upload.min_interval_minutes", 6) or 6)
    print(f"[i] 批次 {day}｜候选 {len(items)} 条｜模式 {'真投' if args.publish else 'DRY-RUN'}")
    print(f"[i] 限频：间隔 {gap} 分｜pixiv 日额度 "
          f"{cfg.get('pixiv_upload.daily_limit', 8)}"
          f"｜滚动24h {cfg.get('upload.rolling_24h_limit')}｜账本 {manifest_path}")
    _desc = ratelimit.describe(cfg, manifest_path)
    if separate_acct:
        # describe() 是从 cfg 里读 upload.publish_hours 的，但 pixiv 号不吃那个窗口，
        # 打印出来会误导，这里去掉
        _desc = re.sub(r"；时段 [^；]+", "", _desc)
    print(f"[i] {_desc}")

    sent = done_before = failed = pending = 0
    hit_limit = False
    for idx, (mf, man) in enumerate(items):
        _kind = str(man.get("kind") or "")
        # key 加类型后缀：生日特辑(day=生日当日)和同一天的日常日榜共用
        # pixiv-<day>-<game> 会互相顶掉（2026-11-06 丝柯克特辑顶掉了原神日榜）。
        key = f"pixiv-{day}-{man.get('game_key')}" + (f"-{_kind}" if _kind else "")
        video = Path(str(man.get("video_path") or (mf.parent / f"video_{man.get('game_name')}.mp4")))
        cover = Path(str(man.get("cover_path") or (mf.parent / "cover.jpg")))

        # ── 自定义元数据通路（2026-11-10，x2video 资讯速报接入）──
        # kind="x2video" 的批次自带标题/简介/标签（manifest 的 meta 字段），
        # 绕开 build_desc/build_tags——那两个是给 pixiv 同人图写的，
        # 头部会写死「图源 pixiv」，对资讯视频是错误署名。
        _cust = man.get("meta") if str(man.get("kind") or "") == "x2video" else None
        if _cust and isinstance(_cust, dict):
            title = upload.sanitize_title(str(_cust.get("title") or ""), TITLE_LIMIT)
            desc = str(_cust.get("desc") or "")[:DESC_LIMIT]
            tags = [str(t).strip() for t in (_cust.get("tags") or []) if str(t).strip()][:10]
            source = str(man.get("source_url") or "https://www.bilibili.com/")
        else:
            _raw_title = birthday_bili_title(man) if is_birthday(man) else str(man.get("title") or "")
            title = upload.sanitize_title(_raw_title, TITLE_LIMIT)
            # 生日特辑有专门的简介模板；之前这里无条件用 build_desc，
            # 导致生日稿的简介开头是 manifest 里的内部标题（写着 TOP30），
            # 而实际发了 50 张。2026-11-04 用户发现并指出。
            desc = (birthday_bili_desc(man, mf.parent / "文章.txt")
                    if is_birthday(man) else build_desc(man, mf.parent / "文章.txt"))
            tags = birthday_bili_tags(man) if is_birthday(man) else build_tags(man)
            top = (man.get("top") or [{}])[0]
            source = str(top.get("page_url") or "https://www.pixiv.net/")

        print("\n──────────────────────────────────────────")
        print(f"  {key}")
        print(f"    标题   {title}  ({len(title)}字/{TITLE_LIMIT})")
        print(f"    简介   {len(desc)}字/{DESC_LIMIT}")
        print(f"    标签   {', '.join(tags)}")
        print(f"    分区   tid={args.tid}｜自制(1)｜来源={source}")
        print(f"    视频   {video}  "
              f"{'OK %.1fMB' % (video.stat().st_size / 1048576) if video.exists() else '[!] 文件不在'}")
        print(f"    封面   {cover}  {'OK' if cover.exists() else '[!] 文件不在'}")

        if not args.force and already(manifest_path, key):
            print("    -> 账本里已有，跳过（--force 才重投）")
            done_before += 1
            continue
        if not video.exists() or not cover.exists():
            print("    -> 缺文件，跳过")
            failed += 1
            continue
        if not args.publish:
            print("    -> DRY-RUN，没发请求")
            pending += 1
            continue

        meta_cfg = MetaCfg(cfg, {
            "upload.tid": args.tid,
            "upload.copyright": 1,
            "upload.source": source,
            "upload.dynamic": "",
        })
        deadline = time.time() + args.max_wait_min * 60
        blocked = False
        while True:
            ok, why = ratelimit.check(
                manifest_path,
                daily_limit=int(cfg.get("upload.daily_limit", 0) or 0),
                rolling_24h_limit=int(cfg.get("upload.rolling_24h_limit", 0) or 0),
                # 额度分账（2026-11-01）：pixiv 只数自己那批（默认 8 条/天），
                # 不吃 yt2bili 的自动额度；滚动 24 小时总闸门仍然共享（B站按账号算）
                auto_daily_limit=int(cfg.get("pixiv_upload.daily_limit", 8) or 8),
                auto_prefix="pixiv-",
                min_interval_minutes=gap,
                # 时段限制是给油管那个号设的（避让 pixiv 的上午投稿）；
                # pixiv 自己就是上午投，而且号不同，所以不吃这个窗口。
                publish_hours=("" if separate_acct
                               else str(cfg.get("upload.publish_hours", "") or "")),
            )
            if ok:
                break
            if time.time() > deadline:
                print(f"    -> 闸没过，留着下次投：{why}")
                blocked = True
                break
            print(f"    等闸：{why}（30 秒后复查，最多再等 {int(deadline - time.time())} 秒）")
            time.sleep(30)
        if blocked:
            pending += 1
            continue

        res = None
        try:
            dtime = 0
            _at = getattr(args, "at", None)
            if not _at and getattr(args, "auto_slot", False):
                # 兜底/补投也要按槽位发，不能"上传即发布"打乱节奏
                try:
                    if r"F:\PixivCrawler" not in sys.path:
                        sys.path.insert(0, r"F:\PixivCrawler")
                    import slot_alloc
                    # B站 要求 dtime ≥ 当前时间 + 2 小时（错误码 21173），
                    # margin 必须给 120 分钟，否则分配到的槽会被接口拒掉
                    _slot = slot_alloc.alloc(str(day), key,
                                             margin_min=125)
                    if _slot:
                        _at = _slot
                        print(f"    -> 自动分配槽位 {_slot}")
                    else:
                        print("    -> 今天的槽位已满，立即发布")
                except Exception as _exc:  # noqa: BLE001
                    print(f"    [warn] 槽位分配失败：{type(_exc).__name__}: {_exc}")
            if not _at and getattr(args, "at_base", None):
                # 一次性补投：当晚起点 + 一条一档（45 分钟），不动常规 10:00 槽位。
                # B站要求 dtime ≥ now+2h（21173），起点会被推到下限以后。
                # ⚠ 起点（尤其推到 now+2h 之后的版本）只在第一条时算一次并记住 ——
                #   之前每条都按当时的 now 重算，越后面的条目起点被越推越晚，
                #   出过崩坏3 被排到 11-08 01:00 的错（2026-11-07 用户发现）。
                if _at_base_memo is None:
                    _h2, _m2 = str(args.at_base).split(":")
                    _b0 = datetime.now().replace(hour=int(_h2), minute=int(_m2), second=0, microsecond=0)
                    _floor = datetime.now() + timedelta(minutes=130)
                    if _b0 < _floor:
                        _b0 = _floor + timedelta(minutes=15 - (_floor.minute % 15))
                        print(f"    [i] 起点 {args.at_base} 在 now+2h 之内，推迟到 {_b0:%H:%M} 起")
                    globals()['_at_base_memo'] = _b0
                _step = (_at_base_memo + timedelta(minutes=45 * idx)).strftime("%H:%M")
                _at = _step
            if _at:
                _hh, _mm = str(_at).split(":")
                _ts = datetime.now().replace(hour=int(_hh), minute=int(_mm), second=0, microsecond=0)
                if _ts <= datetime.now():
                    _ts += timedelta(days=1)
                dtime = int(_ts.timestamp())
                print(f"    -> B站定时发布：{_ts:%Y-%m-%d %H:%M}")
            _topic = ACTIVITY_TOPICS.get(str(man.get("game_key") or "")) or {}
            if _topic:
                _mid = resolve_mission(int(_topic.get("topic_id") or 0),
                                       int(_topic.get("mission_id") or 0))
                if _mid and _mid != int(_topic.get("mission_id") or 0):
                    print(f"    [i] mission_id 以接口为准：{_topic.get('mission_id')} → {_mid}")
                _topic = {**_topic, "mission_id": _mid}
            if _topic:
                _extra = (f"｜普通话题 #{_topic['regular_name']}# (未发送)"
                          if _topic.get("regular_topic_id") and
                          _topic.get("regular_name") != _topic.get("name") else "")
                print(f"    话题   #{_topic['name']}# (topic_id={_topic['topic_id']}){_extra}")
            _season = int(SEASON_IDS.get(str(man.get("game_key") or "")) or 0)
            if _season:
                print(f"    合集   season_id={_season}")
            res = upload.upload_video(video, cred=cred, title=title, desc=desc, tags=tags,
                                      cfg=meta_cfg, cover_path=cover,
                                      retries=int(cfg.get("upload.upload_retries", 3) or 3),
                                      dtime=dtime,
                                      topic_id=int(_topic.get("topic_id") or 0),
                                      mission_id=int(_topic.get("mission_id") or 0),
                                      season_id=_season)
        except upload.RateLimitError as exc:
            _release_slot(str(day), mf.parent.name)
            secs = ratelimit.penalize()
            print(f"    [!] 撞到 B站投稿频控，冷却 {secs // 60} 分钟；其余批次留给下次：{exc}")
            hit_limit = True
            pending += len(items) - idx - 1
            break
        except Exception as exc:  # noqa: BLE001
            _release_slot(str(day), mf.parent.name)
            # 单条稿件失败（文件损坏、凭据过期、B站校验不过）不能让剩下 6 条跟着陪葬。
            # 不记账，所以下次重跑还会再来一遍。
            print(f"    [!] 投稿异常，跳过这一条（不记账）：{type(exc).__name__}: {exc}")
            failed += 1
            continue

        if not res or not res.get("bvid"):
            print("    [!] 投稿没返回 bvid，不记账（避免以为投过了）")
            failed += 1
            continue
        cleanup.append_manifest(manifest_path, {
            "video_id": key,
            "section": "pixiv同人",
            "title": title,
            "title_zh": title,
            "source_url": key,
            "source_channel": f"pixiv·{man.get('game_name')}",
            "channel": str(cfg.get("upload.channel_name", "") or ""),
            "bvid": res.get("bvid"),
            "aid": res.get("aid"),
            "auto": True,
            "copyright": 2,
            "source": source,
            "url": f"https://www.bilibili.com/video/{res.get('bvid')}",
            "subtitle_uploaded": False,
        })
        sent += 1
        print(f"    ✔ 已投 bvid={res.get('bvid')}")
        # ── 自动加入合集 ──
        # 2026-11-06 验证：投稿 meta 里的 season_id 字段会被 B 站忽略；
        # 真正生效的是投完后调 /x2/creative/web/season/section/episodes/add
        # （搬运项目 yt2bili/collections.py 早就实现了：要带 cid）。
        if _season:
            try:
                _sys_path_ok = True
                if r"F:\yt2bili" not in sys.path:
                    sys.path.insert(0, r"F:\yt2bili")
                from yt2bili import collections as _cc
                _aid2 = int(res.get("aid") or 0)
                if _aid2:
                    _cid2 = _cc.get_cid(cred, _aid2)
                    _ok2 = _cc.add_video(cred, int(_season), _aid2, _cid2, title) if _cid2 else False
                    print(f"    合集   {'✅ 已加入' if _ok2 else '⏳ 已挂起，公开缓存延迟后可见'}")
            except Exception as _e:
                print(f"    [i] 合集步骤失败（不影响稿件本身）: {_e}")

        # 投成功了就把早上的「待补投」标记删掉
        try:
            (mf.parent / "_pending_publish.json").unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        if args.limit and sent >= args.limit:
            left = len(items) - idx - 1
            print(f"[i] 达到 --limit {args.limit}，停在这里（还有 {left} 条留给下次）")
            pending += left
            break

    print(f"\n===== 投出 {sent} 条｜账本里有 {done_before} 条｜本次没投出去 {pending} 条"
          f"｜失败 {failed} 条 =====")
    if hit_limit:
        print("[i] 撞到过账号级频控，剩下的下次再来（冷却已写 "
              f"{Path(cfg.logdir) / 'rate_limit.penalty'}）")
    if args.publish and pending and not failed and not sent:
        print("[i] 一条都没投出去，但只是闸没过：改时间再跑或加大 --max-wait-min")
    if not args.publish:
        print("[i] DRY-RUN：没发任何请求。加 --publish 才真投（建议第一次配 --limit 1）")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
