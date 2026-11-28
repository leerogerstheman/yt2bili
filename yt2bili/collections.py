"""合集（season）：投稿后自动归档。

B 站合集接口在创作中心的 `/x2/creative/web/season/*` 命名空间：

| 用途 | 接口 |
|---|---|
| 合集列表 | `GET  /x2/creative/web/seasons?pn=1&ps=30` |
| 创建合集 | `POST /x2/creative/web/season/add`（title/desc/cover/csrf） |
| 加稿件进合集 | `POST /x2/creative/web/season/section/episodes/add`（JSON：sectionId + episodes[]） |
| 合集小节内容 | `GET  /x2/creative/web/season/section?id={合集ID}` |
| aid 反查合集 | `GET  /x2/creative/web/season/aid?id={aid}` |
| 查稿件 cid | `GET  /x/web/archive/videos?aid={aid}` |
| 上传合集封面 | `POST /x/vu/web/cover/up`（base64 图片） |

两个要注意的点：

* **创建合集需要封面**，且创建会走**人工审核**（state=-6 审核中）；
  但**往已有合集里加视频不触发审核**，视频立刻可见。
* 合集标题官方建议不超过 16 字、别用表情和特殊符号。
"""
from __future__ import annotations

import base64
import mimetypes
import re
import time
from pathlib import Path
from typing import Any

import requests

from .log import get

log = get()

BASE = "https://member.bilibili.com/x2/creative/web"
COVER_UP = "https://member.bilibili.com/x/vu/web/cover/up"

REFERER = "https://member.bilibili.com/platform/upload/video/frame"

# ── 建合集的熔断 ────────────────────────────────────────────────
# B 站对「新建合集」有账号级配额，实测报错：
#     code=20082「您创建的合集个数太多了」
# 配额没恢复之前，每条视频都会白上传一次封面再失败一次 ——
# 封面是真传上去了（占 B 站空间），合集还是建不出来。
# 所以报了就熔断几小时，别再试了。
#
# 用户手动在创作中心把合集建好之后不受影响：
# 归档流程是先 find_collection 查、查到了就直接用，根本走不到这里。
_CREATE_BLOCKED_UNTIL = 0.0
_CREATE_COOLDOWN_SEC = 6 * 3600
_CREATE_BLOCK_FILE: Path | None = None


def set_block_file(path: str | Path | None) -> None:
    """告诉模块熔断状态存在哪。

    熔断状态必须落盘，不能只放内存 ——
    守护进程每 2.8 小时（max_hours）会重启一次，
    内存里的变量一归零，冷却期就白设了：
    每次重启都会再去试一次、白上传一次封面。
    """
    global _CREATE_BLOCK_FILE, _CREATE_BLOCKED_UNTIL
    _CREATE_BLOCK_FILE = Path(path) if path else None
    _CREATE_BLOCKED_UNTIL = 0.0
    if _CREATE_BLOCK_FILE and _CREATE_BLOCK_FILE.exists():
        try:
            _CREATE_BLOCKED_UNTIL = float(
                _CREATE_BLOCK_FILE.read_text(encoding="utf-8").strip())
        except Exception:  # noqa: BLE001
            _CREATE_BLOCKED_UNTIL = 0.0


def _block_until() -> float:
    """当前熔断到什么时候（读一次落盘的状态）。"""
    global _CREATE_BLOCKED_UNTIL
    if _CREATE_BLOCKED_UNTIL <= 0 and _CREATE_BLOCK_FILE and _CREATE_BLOCK_FILE.exists():
        try:
            _CREATE_BLOCKED_UNTIL = float(
                _CREATE_BLOCK_FILE.read_text(encoding="utf-8").strip())
        except Exception:  # noqa: BLE001
            _CREATE_BLOCKED_UNTIL = 0.0
    return _CREATE_BLOCKED_UNTIL


def _set_block_until(ts: float) -> None:
    global _CREATE_BLOCKED_UNTIL
    _CREATE_BLOCKED_UNTIL = ts
    if _CREATE_BLOCK_FILE:
        try:
            _CREATE_BLOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
            _CREATE_BLOCK_FILE.write_text(str(int(ts)), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            log.warning("写熔断状态失败（不影响）: %s", e)


def create_blocked() -> bool:
    """现在是不是在「不能建合集」的冷静期。"""
    return time.time() < _block_until()


def create_blocked_for() -> int:
    """还剩多少秒不能建（0 = 不在冷静期）。"""
    return max(0, int(_block_until() - time.time()))


def _session(cred: Any) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
        "Referer": REFERER,
        "Origin": "https://member.bilibili.com",
    })
    cookies = {"SESSDATA": cred.sessdata}
    if getattr(cred, "bili_jct", ""):
        cookies["bili_jct"] = cred.bili_jct
    if getattr(cred, "buvid3", ""):
        cookies["buvid3"] = cred.buvid3
    s.cookies.update(cookies)
    return s


def _csrf(cred: Any) -> str:
    return getattr(cred, "bili_jct", "") or ""


# ── 读 ────────────────────────────────────────────────────────────────

def list_collections(cred: Any) -> list[dict]:
    """列出账号的合集。

    返回 [{id, title, desc, cover, state, section_id, ep_count}, ...]
    """
    s = _session(cred)
    try:
        r = s.get(f"{BASE}/seasons", params={"pn": 1, "ps": 50}, timeout=15)
        data = r.json()
    except Exception as e:  # noqa: BLE001
        log.warning("取合集列表失败: %s", e)
        return []
    if data.get("code") != 0:
        log.warning("取合集列表失败: code=%s msg=%s", data.get("code"), data.get("message"))
        return []

    out: list[dict] = []
    for item in (data.get("data") or {}).get("seasons") or []:
        if not isinstance(item, dict):
            continue
        season = item.get("season") or {}
        sections = ((item.get("sections") or {}).get("sections") or [])
        # 默认小节是「正片」，取第一个
        section_id = 0
        for sec in sections:
            if isinstance(sec, dict) and sec.get("id"):
                section_id = int(sec["id"])
                break
        out.append({
            "id": int(season.get("id") or 0),
            "title": season.get("title") or "",
            "desc": season.get("desc") or "",
            "cover": season.get("cover") or "",
            "state": season.get("state"),
            "season_status": ((item.get("checkin") or {}).get("season_status")),
            "section_id": section_id,
            "ep_count": len(item.get("part_episodes") or []),
        })
    return out


def find_collection(cred: Any, title: str) -> dict | None:
    """按标题找合集（忽略大小写和首尾空白）。"""
    want = (title or "").strip().casefold()
    if not want:
        return None
    for c in list_collections(cred):
        if (c.get("title") or "").strip().casefold() == want:
            return c
    return None


def get_cid(cred: Any, aid: int) -> int:
    """查稿件第一 P 的 cid（加进合集要用）。"""
    s = _session(cred)
    try:
        r = s.get("https://member.bilibili.com/x/web/archive/videos",
                  params={"aid": int(aid)}, timeout=15)
        data = r.json()
    except Exception as e:  # noqa: BLE001
        log.warning("查稿件 cid 失败: %s", e)
        return 0
    if data.get("code") != 0:
        log.warning("查稿件 cid 失败: code=%s msg=%s", data.get("code"), data.get("message"))
        return 0
    videos = (data.get("data") or {}).get("videos") or []
    for v in videos:
        if isinstance(v, dict) and v.get("cid"):
            return int(v["cid"])
    return 0


def collection_of_archive(cred: Any, aid: int) -> dict | None:
    """查这个稿件已经在哪个合集里（没有则 None）。"""
    s = _session(cred)
    try:
        r = s.get(f"{BASE}/season/aid", params={"id": int(aid)}, timeout=15)
        data = r.json()
    except Exception:  # noqa: BLE001
        return None
    if data.get("code") != 0:
        return None
    season = (data.get("data") or {})
    if not season.get("id"):
        return None
    return {"id": int(season["id"]), "title": season.get("title") or ""}


# ── 写 ────────────────────────────────────────────────────────────────

def upload_cover(cred: Any, image_path: str | Path) -> str:
    """上传合集封面，返回封面 URL。

    B 站要的是「上传封面处获取」的永久 URL，不是本地图片路径。
    """
    p = Path(image_path)
    if not p.exists():
        return ""
    try:
        raw = p.read_bytes()
    except Exception as e:  # noqa: BLE001
        log.warning("读封面失败: %s", e)
        return ""
    if not raw:
        return ""
    mime = mimetypes.guess_type(p.name)[0] or "image/jpeg"
    b64 = base64.b64encode(raw).decode()

    s = _session(cred)
    # 实测：B 站要的是 form 字段 + 完整 data URI
    #      （JSON、裸 base64、multipart 全都不行）
    candidates = [
        ({"cover": f"data:{mime};base64,{b64}"}, {}),
        ({"cover": b64}, {}),
        ({"cover": f"data:{mime};base64,{b64}"},
         {"Content-Type": "application/json"}),
    ]
    for body, headers in candidates:
        try:
            r = s.post(COVER_UP, params={"csrf": _csrf(cred)},
                       data=body, headers=headers, timeout=30)
            data = r.json()
        except Exception as e:  # noqa: BLE001
            log.warning("上传封面失败: %s", e)
            continue
        if data.get("code") == 0:
            url = (data.get("data") or {}).get("url") or (data.get("data") or "")
            if isinstance(url, dict):
                url = url.get("url") or ""
            if url:
                log.info("合集封面上传成功: %s", url)
                return str(url)
        log.warning("上传封面返回 code=%s msg=%s", data.get("code"), data.get("message"))
    return ""


def create_collection(cred: Any, title: str, desc: str = "",
                      cover_url: str = "") -> int:
    """创建合集，返回合集 ID（失败返回 0）。

    创建会走人工审核，合集在审核通过前对外不可见，
    但往里面加视频不受影响。
    """
    title = (title or "").strip()[:16]
    if not title:
        return 0
    if create_blocked():
        log.info("合集「%s」暂时建不了（配额限制中，还剩 %d 分钟），跳过",
                 title, create_blocked_for() // 60)
        return 0
    s = _session(cred)
    form = {
        "title": title,
        "desc": desc or "",
        "cover": cover_url or "",
        "season_price": "0",
        "csrf": _csrf(cred),
    }
    try:
        r = s.post(f"{BASE}/season/add", data=form, timeout=30)
        data = r.json()
    except Exception as e:  # noqa: BLE001
        log.warning("创建合集失败: %s", e)
        return 0
    if data.get("code") != 0:
        log.warning("创建合集失败: code=%s msg=%s", data.get("code"), data.get("message"))
        if str(data.get("code")) == "20082":
            # 配额用完了 —— 熔断，别每条视频都白传一次封面
            _set_block_until(time.time() + _CREATE_COOLDOWN_SEC)
            log.warning("B 站限制新建合集数量（code=20082），%d 小时内不再尝试；"
                        "可以在创作中心手动建好，之后会自动恢复",
                        _CREATE_COOLDOWN_SEC // 3600)
        return 0
    season_id = int(data.get("data") or 0)
    log.info("已创建合集「%s」id=%s（需人工审核后对外可见）", title, season_id)
    return season_id


def add_video(cred: Any, season_id: int, aid: int, cid: int, title: str) -> bool:
    """把稿件加进合集（加进第一个小节）。"""
    if not season_id or not aid or not cid:
        log.warning("加合集参数不全: season=%s aid=%s cid=%s", season_id, aid, cid)
        return False
    # 小节 id：优先从合集列表里拿，拿不到就用 season/section 查
    section_id = _section_id(cred, season_id)
    if not section_id:
        log.warning("找不到合集 %s 的小节，跳过", season_id)
        return False

    s = _session(cred)
    body = {
        "sectionId": int(section_id),
        "episodes": [{
            "aid": int(aid),
            "cid": int(cid),
            "title": (title or "")[:80],
            "charging_pay": 0,
        }],
    }
    try:
        r = s.post(f"{BASE}/season/section/episodes/add",
                   params={"csrf": _csrf(cred)}, json=body, timeout=30)
        data = r.json()
    except Exception as e:  # noqa: BLE001
        log.warning("加合集失败: %s", e)
        return False
    if data.get("code") != 0:
        log.warning("加合集失败: code=%s msg=%s", data.get("code"), data.get("message"))
        return False
    log.info("已加入合集（season=%s aid=%s）", season_id, aid)
    return True


def switch_video(cred: Any, aid: int, season_id: int | None,
                 section_id: int | None, title: str = "") -> bool:
    """把稿件**移动**到另一个合集 / 小节（一步到位，不用先移出）。

    `POST /x2/creative/web/season/switch`，`season_id=null` 表示从合集中移除，
    `section_id=null` 表示从小节中移除。

    ⚠️ 为什么需要它（2026-11-01）：
    B 站一个稿件**只能属于一个合集**，往第二个合集里加会返回
    `code=20080「当前稿件已存在在合集中」`。而 `.../section/episodes/del`
    这个路径是 404（不存在的接口），所以「先移出再加」根本走不通 ——
    换合集只有 switch 这一条路。
    """
    if not aid:
        return False
    s = _session(cred)
    body = {
        "aid": int(aid),
        "season_id": int(season_id) if season_id else None,
        "section_id": int(section_id) if section_id else None,
        "title": (title or "")[:80],
    }
    try:
        r = s.post(f"{BASE}/season/switch",
                   params={"csrf": _csrf(cred)}, json=body, timeout=30)
        data = r.json()
    except Exception as e:  # noqa: BLE001
        log.warning("移动合集失败: %s", e)
        return False
    if data.get("code") != 0:
        log.warning("移动合集失败: code=%s msg=%s", data.get("code"), data.get("message"))
        return False
    log.info("已移动合集（aid=%s → season=%s section=%s）", aid, season_id, section_id)
    return True


def remove_video(cred: Any, season_id: int, aid: int, cid: int = 0) -> bool:
    """把稿件从合集里移出（season_id/section_id 都传 null）。"""
    return switch_video(cred, aid, None, None)


def _section_id(cred: Any, season_id: int) -> int:
    """取合集第一个小节的 id。"""
    for c in list_collections(cred):
        if c.get("id") == int(season_id):
            if c.get("section_id"):
                return int(c["section_id"])
            break
    s = _session(cred)
    try:
        r = s.get(f"{BASE}/season/section", params={"id": int(season_id)}, timeout=15)
        data = r.json()
    except Exception:  # noqa: BLE001
        return 0
    if data.get("code") != 0:
        return 0
    sec = (data.get("data") or {}).get("section") or {}
    return int(sec.get("id") or 0)


def delete_collection(cred: Any, season_id: int) -> bool:
    """删除合集（测试用）。"""
    s = _session(cred)
    try:
        r = s.post(f"{BASE}/season/del",
                   data={"id": int(season_id), "csrf": _csrf(cred)}, timeout=30)
        data = r.json()
    except Exception as e:  # noqa: BLE001
        log.warning("删除合集失败: %s", e)
        return False
    if data.get("code") != 0:
        log.warning("删除合集失败: code=%s msg=%s", data.get("code"), data.get("message"))
        return False
    return True


# ── 归类 ──────────────────────────────────────────────────────────────

def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).casefold()


class CollectionRouter:
    """按内容把视频路由到对应合集。

    规则来自配置：

        collections:
          enabled: true
          rules:
            - name: "暴雪相关"
              match: ["炉石", "hearthstone", "守望先锋", "overwatch"]
              sections: ["暴雪的炉石和OW"]    # 栏目直通（可选）
            - name: "动漫相关"
              sections: ["二次元动漫"]
              match: ["anime", "manga"]
          match_desc: false
          auto_create: true

    匹配依据：**栏目名**（最强）→ 中文标题 + 智能标签（+ 可选简介 + 来源标记）。
    第一条命中的规则生效。
    """

    def __init__(self, cfg: Any = None):
        self.enabled = False
        self.auto_create = True
        self.match_desc = False
        self.rules: list[dict] = []
        if cfg is not None:
            self.load(cfg)

    def load(self, cfg: Any) -> None:
        sec = {}
        if hasattr(cfg, "section"):
            sec = cfg.section("collections")
        elif isinstance(cfg, dict):
            sec = cfg.get("collections") or {}

        self.enabled = bool(sec.get("enabled", False))
        self.auto_create = bool(sec.get("auto_create", True))
        self.match_desc = bool(sec.get("match_desc", False))

        rules: list[dict] = []
        for raw in (sec.get("rules") or []):
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or "").strip()
            if not name:
                continue
            match = [_norm(x) for x in (raw.get("match") or []) if str(x).strip()]
            src = [_norm(x) for x in (raw.get("source_contains") or []) if str(x).strip()]
            # 栏目直通：栏目名是人工策展的强信号，命中就不用再看标题/标签了
            secs = [_norm(x) for x in (raw.get("sections") or []) if str(x).strip()]
            rules.append({"name": name, "match": match,
                          "source_contains": src, "sections": secs})
        self.rules = rules

    @property
    def active(self) -> bool:
        return self.enabled and bool(self.rules)

    def route(self, title: str, tags: list[str] | None = None,
              desc: str = "", source: str = "", section: str = "") -> str | None:
        """返回该去的合集名；没有命中的规则返回 None。

        规则是「与」关系：一条规则里写了来源条件和关键词，两者都要满足。
        规则按顺序取**第一条**命中的，所以把「具体主题」写在前面、
        「热点兜底」写在后面，炉石视频就会进炉石合集而不是热点合集。

        `section` 是采集栏目名（战锤与微缩模型 / 二次元游戏 …）。栏目是人工
        策展的分类，比标题里的关键词可靠得多：某条视频属于哪个栏目，就直接
        进对应合集，不再要求标题里出现「战锤」「高达」这些词 —— 否则像
        "I spent 350 hours and painted my best ever miniature" 这种标题
        一条都归不进去。
        """
        if not self.active:
            return None
        title_n = _norm(title)
        tags_n = [_norm(t) for t in (tags or []) if t]
        desc_n = _norm(desc) if self.match_desc else ""
        src_n = _norm(source)
        sec_n = _norm(section)

        for rule in self.rules:
            # 栏目直通（优先级最高，命中即返回）。
            # 用「包含」而不是全等：栏目名改过好几次（战锤 → 战锤与微缩模型、
            # 原神与二次元游戏 → 二次元游戏），老稿件 meta 里存的还是旧名，
            # 全等匹配会让它们全部掉到关键词匹配去，容易归错。
            secs = rule.get("sections") or []
            if secs and sec_n:
                for s in secs:
                    if len(s) >= 2 and (s in sec_n or sec_n in s):
                        return rule["name"]

            # 来源条件（可选）
            srcs = rule.get("source_contains") or []
            if srcs and not any(s in src_n for s in srcs):
                continue
            keys = rule.get("match") or []
            if not keys:
                # 没写关键词 = 只看来源条件
                if srcs:
                    return rule["name"]
                continue
            hit = False
            for k in keys:
                if not k:
                    continue
                if k in title_n:
                    hit = True
                    break
                if any(k in t for t in tags_n):
                    hit = True
                    break
                if desc_n and k in desc_n:
                    hit = True
                    break
            if hit:
                return rule["name"]
        return None
