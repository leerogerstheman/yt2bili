"""B站投稿：扫码登录 → 上传视频 → 提交稿件 → 上传字幕轨。

bilibili-api 9.x 不再内置登录模块，这里直接走 passport 的二维码接口，
扫码一次后把凭据落到本地 credentials.json，之后免登录。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

import requests

from .log import get

log = get()

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

# B 站的投稿频控错误码：137022「投稿过于频繁，请稍后再试」
RATE_LIMIT_CODE = "137022"


class RateLimitError(RuntimeError):
    """撞到了 B 站的投稿频控。

    跟普通上传失败不一样：隔几秒重试没用，还是撞墙，
    只是白白浪费一次分片上传。得等一段时间再投。
    """


def is_rate_limited(err: Exception) -> bool:
    """这个错误是不是「服务端现在不让你投」。

    两种表现，同一个病根：
      · 137022「投稿过于频繁」—— 提交稿件那一步被业务层拒
      · 406 Not Acceptable      —— 上传分片那一步被 CDN 拒
    实测（2026-10-23）：137022 集中在 06 点，406 全部集中在紧接着的
    07 点，代理节点全程没换 —— 是账号被限流后越来越严，不是网络抖动。

    两种都不能立刻重试：重试一次就是整个视频重传一遍（几 GB 流量），
    而服务端明确说了「现在不行」。
    """
    text = str(err)
    if RATE_LIMIT_CODE in text or "投稿过于频繁" in text:
        return True
    return "406" in text and "Not Acceptable" in text

# bilibili-api 默认发 "User-Agent: Mozilla/5.0"，会被 B 站风控拦成 412。
# 这里给相关模块的 request() 包一层，补上完整浏览器头。
_PATCHED = False


def _patch_bili_headers() -> None:
    global _PATCHED
    if _PATCHED:
        return
    _PATCHED = True

    import bilibili_api.video as bv
    import bilibili_api.video_uploader as vu

    def wrap(orig):
        async def new_request(method: str, url: str, **kwargs):
            headers = dict(kwargs.get("headers") or {})
            headers.setdefault("User-Agent", UA)
            headers.setdefault("Referer", "https://www.bilibili.com")
            headers.setdefault("Origin", "https://www.bilibili.com")
            headers.setdefault("Accept", "application/json, text/plain, */*")
            kwargs["headers"] = headers
            return await orig(method, url, **kwargs)

        return new_request

    vu.request = wrap(vu.request)
    bv.request = wrap(bv.request)
    log.debug("已注入完整浏览器请求头")

QR_GENERATE = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
QR_POLL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
SPI = "https://api.bilibili.com/x/frontend/finger/spi"
NAV = "https://api.bilibili.com/x/web-interface/nav"

# 二维码有效期约 3 分钟，这里留点余量主动换码
QR_TTL = 150


@dataclass
class Credential:
    sessdata: str
    bili_jct: str
    buvid3: str = ""
    dede_user_id: str = ""
    uname: str = ""

    def to_dict(self) -> dict:
        return {
            "sessdata": self.sessdata,
            "bili_jct": self.bili_jct,
            "buvid3": self.buvid3,
            "dede_user_id": self.dede_user_id,
            "uname": self.uname,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Credential":
        return cls(
            sessdata=d.get("sessdata", ""),
            bili_jct=d.get("bili_jct", ""),
            buvid3=d.get("buvid3", ""),
            dede_user_id=d.get("dede_user_id", ""),
            uname=d.get("uname", ""),
        )


# ── 凭据存取 ──────────────────────────────────────────────────────────

def load_credential(path: str | Path) -> Credential | None:
    p = Path(path)
    if not p.exists():
        return None
    try:
        return Credential.from_dict(json.loads(p.read_text(encoding="utf-8")))
    except Exception as e:  # noqa: BLE001
        log.warning("凭据文件读取失败: %s", e)
        return None


def save_credential(path: str | Path, cred: Credential) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cred.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except Exception:  # noqa: BLE001
        pass
    log.info("凭据已保存到 %s", p)


def check_login(cred: Credential | None) -> bool:
    if not cred or not cred.sessdata:
        return False
    try:
        r = requests.get(
            NAV,
            cookies={"SESSDATA": cred.sessdata, "bili_jct": cred.bili_jct, "buvid3": cred.buvid3},
            headers={"User-Agent": UA},
            timeout=15,
        )
        data = r.json()
        if data.get("code") == 0:
            log.info("登录状态有效：%s (mid=%s)", data["data"]["uname"], data["data"]["mid"])
            return True
        log.warning("登录已失效: %s", data.get("message"))
        return False
    except Exception as e:  # noqa: BLE001
        log.warning("登录检查异常: %s", e)
        return False


# ── 扫码登录 ──────────────────────────────────────────────────────────

class QRLoginSession:
    """可被外部驱动的扫码登录会话。

    CLI 的 qr_login() 和 Web 控制台共用这一份实现，
    区别只是前者阻塞轮询，后者每次调用 poll() 拿一次状态。
    """

    def __init__(self, timeout: int = 300):
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {"User-Agent": UA, "Referer": "https://passport.bilibili.com/"}
        )
        self.key: str | None = None
        self.url: str | None = None
        self.png: bytes | None = None
        self.created_at = 0.0
        self.scanned = False
        self.credential: Credential | None = None
        self.deadline = time.time() + timeout

    def start(self) -> dict:
        """生成一张新二维码。"""
        r = self.session.get(QR_GENERATE, timeout=20).json()
        if r.get("code") != 0:
            raise RuntimeError(f"获取二维码失败: {r}")
        self.url = r["data"]["url"]
        self.key = r["data"]["qrcode_key"]
        self.png = _render_qr_bytes(self.url)
        self.created_at = time.time()
        self.scanned = False
        return {"qrcode_key": self.key, "url": self.url}

    def poll(self) -> dict:
        """轮询一次，返回状态字典。"""
        if self.key is None:
            return {"state": "idle"}
        if self.credential is not None:
            return {"state": "success", "dede_user_id": self.credential.dede_user_id}

        try:
            d = self.session.get(
                QR_POLL, params={"qrcode_key": self.key}, timeout=20
            ).json()
        except Exception as e:  # noqa: BLE001
            return {"state": "error", "message": str(e)}

        code = (d.get("data") or {}).get("code")
        if code == 0:
            cred = _extract_credential(self.session, d, self.key)
            if not cred:
                return {"state": "error", "message": "扫码成功但没能提取凭据"}
            self.credential = cred
            return {"state": "success", "dede_user_id": cred.dede_user_id}
        if code == 86090:
            self.scanned = True
            return {"state": "scanned"}
        if code == 86038:
            return {"state": "expired"}
        if code == 86101:
            self.scanned = False
            return {"state": "waiting"}
        return {"state": "waiting", "code": code}

    def maybe_rotate(self) -> bool:
        """超过 TTL 就换一张新码。返回是否已换。"""
        if self.credential is not None:
            return False
        if self.scanned:
            return False
        if time.time() - self.created_at > QR_TTL:
            self.start()
            return True
        return False


def qr_login(path: str | Path, *, timeout: int = 300) -> Credential:
    """命令行版扫码登录：阻塞直到成功。"""
    sess = QRLoginSession(timeout=timeout)
    sess.start()
    log.info("=" * 64)
    log.info("请用 B站 App 扫码登录：")
    log.info("  %s", sess.url)
    if sess.png:
        log.info("  二维码图片: %s", QR_PNG_PATH)
    log.info("扫码后记得在 App 上点「确认登录」")
    log.info("=" * 64)

    while time.time() < sess.deadline:
        time.sleep(2)
        st = sess.poll()
        if st["state"] == "success":
            save_credential(path, sess.credential)
            log.info("扫码成功 ✅  账号 mid=%s", sess.credential.dede_user_id)
            return sess.credential
        if st["state"] == "expired":
            log.warning("二维码已过期，自动换一张…")
            sess.start()
        elif st["state"] == "scanned" and not sess.scanned:
            log.info("已扫码，请在 App 上点「确认登录」…")
        sess.maybe_rotate()

    raise TimeoutError("扫码超时")


def _extract_credential(session: requests.Session, data: dict, qrcode_key: str) -> Credential | None:
    """从扫码成功的返回里提取凭据。

    B站这套接口的返回格式变过好几种，所以做多路兜底：
      1. data.url 查询串（注意可能被 HTML 转义成 &amp;）
      2. 轮询响应的 Set-Cookie
      3. 会话 cookie jar
      4. refresh_token 换一次 token
    """
    payload = data.get("data", {}) or {}
    url = payload.get("url") or ""

    q: dict[str, list[str]] = {}
    if url:
        cleaned = url.replace("&amp;", "&").replace("&#38;", "&")
        q = urllib.parse.parse_qs(urllib.parse.urlparse(cleaned).query)

    def pick(*names: str) -> str:
        for n in names:
            for src in (q, session.cookies.get_dict()):
                if n in src and src[n]:
                    return str(src[n])
        return ""

    sessdata = pick("SESSDATA")
    bili_jct = pick("bili_jct")
    dede = pick("DedeUserID")
    buvid3 = pick("buvid3")

    # 4) refresh_token 兜底
    if not sessdata and payload.get("refresh_token"):
        try:
            t = session.get(
                "https://passport.bilibili.com/x/passport-login/web/qrcode/token",
                params={
                    "qrcode_key": qrcode_key,
                    "refresh_token": payload["refresh_token"],
                },
                timeout=20,
            ).json()
            turl = (t.get("data", {}) or {}).get("url", "")
            if turl:
                tq = urllib.parse.parse_qs(
                    urllib.parse.urlparse(turl.replace("&amp;", "&")).query
                )
                sessdata = tq.get("SESSDATA", [""])[0]
                bili_jct = bili_jct or tq.get("bili_jct", [""])[0]
                dede = dede or tq.get("DedeUserID", [""])[0]
        except Exception as e:  # noqa: BLE001
            log.debug("refresh_token 换取失败: %s", e)

    if not sessdata:
        return None
    if not buvid3:
        buvid3 = _fetch_buvid3(session)

    return Credential(
        sessdata=sessdata,
        bili_jct=bili_jct,
        buvid3=buvid3,
        dede_user_id=dede,
    )


def _fetch_buvid3(session: requests.Session) -> str:
    try:
        d = session.get(SPI, timeout=10).json()
        return d.get("data", {}).get("b_3", "")
    except Exception:  # noqa: BLE001
        return ""


QR_PNG_PATH = Path(__file__).resolve().parent.parent / "logs" / "bili_login_qr.png"


def _render_qr_bytes(url: str) -> bytes | None:
    """把二维码渲染成 PNG 字节，方便直接塞进网页。"""
    try:
        import io

        import qrcode

        out = QR_PNG_PATH
        out.parent.mkdir(parents=True, exist_ok=True)
        img = qrcode.make(url)
        img.save(out)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    except Exception as e:  # noqa: BLE001
        log.debug("二维码渲染失败: %s", e)
        return None


def _render_qr(url: str) -> str | None:
    """把二维码渲染成 PNG 文件，返回路径。"""
    data = _render_qr_bytes(url)
    return str(QR_PNG_PATH) if data else None


# ── 投稿 ──────────────────────────────────────────────────────────────

def sanitize_title(title: str, limit: int = 80) -> str:
    """清洗标题。

    YouTube 标题经常带 emoji、话题标签、全角空格、换行，直接提交到 B 站
    可能触发审核或显示异常。这里统一处理成「干净的一行」。
    """
    t = (title or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    # 去掉话题标签的 # 号（B站标题里 # 容易触发敏感词）
    # 注意不能连带吃掉后面的空格，否则相邻词会粘连
    t = re.sub(r"[#＃]", "", t)
    # 合并连续空白（含全角空格）
    t = re.sub(r"[\s　]+", " ", t).strip()
    # 去掉控制字符和常见装饰符号
    t = "".join(ch for ch in t if ch == "\n" or ord(ch) >= 32)
    t = t.strip(" -–—_|｜·•·")
    if len(t) > limit:
        t = t[:limit].rstrip(" -–—_|｜·•")
    return t or "未命名视频"


def _same_source(desc: str, vtitle: str, vauthor: str, *,
                 source_url: str = "", title: str = "",
                 channel: str = "") -> bool:
    """判断「已存在的稿件」是不是同一个源视频。

    1) 源链接 —— 最可靠的判据。现在的简介模板把 {url} 放在第 30 字，
       B 站只截断到 255 字，所以链接不会丢。
    2) 回退：按标题认 —— 只对「旧版简介模板」的稿有效。那时候 {url}
       排在简介最后，被 255 字截断掉了。

    ⚠️ 这里有个静默漏投的坑：创作中心接口的 author 字段是空的，
    所以以前只要标题一样就认成同源。而标题被截到 80 字，
    两个不同视频的前 80 字完全可能撞车 → 第二条被悄悄跳过，
    表现为「队列里有视频但就是投不出去」。

    漏投比多投糟（多投还能删，漏投就是丢内容），所以收紧：
    只有当简介里**一个 YouTube 链接都没有**时才认标题 ——
    有别的链接就说明这是另一个视频。
    """
    if source_url and source_url in desc:
        return True
    if title and vtitle:
        a = sanitize_title(title, 80)
        b = sanitize_title(vtitle, 80)
        if a == b:
            others = re.findall(
                r"https?://(?:www\.|m\.)?(?:youtube\.com|youtu\.be)/[^\s，。）)]+",
                desc)
            if not others:
                log.debug("按标题判定同源（简介里没有源链接，旧版模板）: %s", vtitle)
                return True
            log.debug("标题相同但简介里是别的链接，不算同源: %s", vtitle)
    return False


def _local_manifest_match(source_url: str, title: str) -> str | None:
    """先查本地的 published.jsonl —— 零网络开销，而且不受 B 站分页窗口限制。

    ⚠️ 踩过的坑（2026-10-25）：B 站创作中心的稿件列表接口只能分页翻，
    稿件攒到 116 条时，3 页 × 30 = 90 条**装不下**，早期投的稿件滑出窗口，
    查重就查不到 → 同一视频重投时会被当成新稿 → 重复投稿。
    本地 manifest 记着每一条成功投稿的 source_url / title，先查它最靠谱。
    """
    try:
        from .config import Config

        manifest = Config.load().get("cleanup.manifest")
        if not manifest or not Path(manifest).exists():
            return None
        want_title = sanitize_title(title, 80) if title else ""
        for line in Path(manifest).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            bvid = str(r.get("bvid") or "")
            if not bvid:
                continue
            if source_url:
                if str(r.get("source_url") or "") == source_url:
                    log.info("本地记录里已有同源稿件: %s", bvid)
                    return bvid
                continue
            if want_title and str(r.get("title") or ""):
                if sanitize_title(str(r.get("title")), 80) == want_title:
                    log.info("本地记录里已有同标题稿件: %s", bvid)
                    return bvid
    except Exception as e:  # noqa: BLE001
        log.debug("查本地投稿记录失败（忽略）: %s", e)
    return None


def find_existing_archive(
    source_url: str,
    cred: Credential,
    *,
    title: str = "",
    channel: str = "",
    limit_pages: int = 10,
) -> str | None:
    """查已投稿列表里有没有同源视频，有就返回 bvid（尽力而为，查不到就返回 None）。

    主要是防重复投稿：万一服务端已经收到稿件但响应丢了，
    重试时就不该再投一遍。

    ⚠️ 踩过的坑（实测投重了 4 条才定位到）：
    * 老的 `x/space/arc/search` 要 WBI 签名，而且**经常返回 -799 限流**，
      查不到就等于这道防线形同虚设。
      所以优先用创作中心的 `x2/creative/web/archives/sp`（不要签名、不限流）。
    * 那个接口返回的简介被截断到 255 字符，源链接在简介后半段会被切掉，
      所以匹配要用**两条线**：简介里的 URL，或者「标题 + 频道名」。
    * 创作中心接口只能分页翻，稿件多了老稿件就滑出窗口查不到 ——
      所以先查本地 manifest（2026-10-25 加上，之前的重复投稿就是这么来的）。
    """
    if not source_url and not title:
        return None

    # 0) 本地记录先查：最快、最准，没有分页窗口这个坑
    hit = _local_manifest_match(source_url, title)
    if hit:
        return hit

    def _author_match(vauthor: str, want: str) -> bool:
        a = (vauthor or "").strip().casefold()
        w = (want or "").strip().casefold()
        if not a or not w:
            return False
        return a == w or w in a or a in w

    def _match(desc: str, vtitle: str, vauthor: str) -> bool:
        return _same_source(desc, vtitle, vauthor, source_url=source_url,
                            title=title, channel=channel)

    # 1) 创作中心的稿件列表（不需要 WBI 签名，实测不会被限流）
    try:
        from .collections import _session

        s = _session(cred)
        for pn in range(1, limit_pages + 1):
            r = s.get("https://member.bilibili.com/x2/creative/web/archives/sp",
                      params={"pn": pn, "ps": 30}, timeout=15)
            data = r.json()
            if data.get("code") != 0:
                break
            items = (data.get("data") or {}).get("arc_audits") or []
            if not items:
                break
            for it in items:
                a = it.get("Archive") or {}
                if _match(a.get("desc") or "", a.get("title") or "", a.get("author") or ""):
                    log.info("发现已存在的同源稿件: %s", a.get("bvid"))
                    return a.get("bvid")
    except Exception as e:  # noqa: BLE001
        log.debug("查创作中心稿件列表失败（忽略）: %s", e)

    # 2) 兜底：老的 WBI 接口（要签名，可能 -799）
    try:
        from . import wbi

        s = requests.Session()
        s.headers.update({"User-Agent": UA, "Referer": "https://www.bilibili.com/"})
        mixin = wbi.fetch_mixin_key(s)
        if not mixin:
            return None
        for pn in range(1, limit_pages + 1):
            params = wbi.sign(
                {"mid": cred.dede_user_id, "ps": 30, "pn": pn, "order": "pubdate"},
                mixin,
            )
            r = s.get(
                "https://api.bilibili.com/x/space/arc/search",
                params=params,
                cookies={"SESSDATA": cred.sessdata, "buvid3": cred.buvid3 or ""},
                timeout=15,
            )
            data = r.json()
            if data.get("code") != 0:
                return None
            vlist = ((data.get("data") or {}).get("list") or {}).get("vlist") or []
            if not vlist:
                break
            for v in vlist:
                if _match(v.get("description") or "", v.get("title") or "",
                          v.get("author") or ""):
                    log.info("发现已存在的同源稿件: %s", v.get("bvid"))
                    return v.get("bvid")
    except Exception as e:  # noqa: BLE001
        log.debug("查已投稿列表失败（忽略）: %s", e)
    return None


def _build_meta(cfg, title: str, desc: str, tags: list[str],
                topic_id: int = 0, mission_id: int = 0, season_id: int = 0) -> dict:
    tag = ",".join(t.strip() for t in tags if t.strip())
    meta = {
        "title": sanitize_title(title, 80),
        "desc": (desc or "").strip()[:2000],
        "tag": tag,
        "tid": int(cfg.get("upload.tid", 21)),
        "copyright": int(cfg.get("upload.copyright", 2)),
        "source": cfg.get("upload.source", "") or "",
        "dynamic": cfg.get("upload.dynamic", "") or "",
        "subtitle": {"lan": "", "open": 0},
        "no_reprint": int(cfg.get("upload.no_reprint", 0)),
        "open_elec": int(cfg.get("upload.open_elec", 0)),
        "up_close_danmaku": bool(cfg.get("upload.up_close_danmaku", False)),
        "up_close_reply": bool(cfg.get("upload.up_close_reply", False)),
    }
    # 创作激励是「话题」不是标签：B站 只认 topic_id/act_id，光在 tag 里写活动名不算参与。
    # （2026-11-05 用户指出）
    if topic_id:
        meta["topic_id"] = int(topic_id)
    if mission_id:
        meta["mission_id"] = int(mission_id)
    # 合集：投稿时带上 season_id，稿件直接进对应合集（2026-11-05 用户建了 9 个）
    if season_id:
        meta["season_id"] = int(season_id)
    return meta


def _run(coro):
    """跑协程，并留一个 event loop 给 bilibili-api 的 atexit 清理用。

    直接用 asyncio.run() 的话它结束时会清掉当前 loop，
    bilibili_api 在 atexit 里再 get_event_loop() 就会抛
    "There is no current event loop"。
    """
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        # ⚠️ 必须在 loop 关掉**之前**把会话关掉。
        # bilibili-api 把 aiohttp 会话按 event loop 存在 __session_pool 里，
        # loop 一关，sess.close() 就 await 不了了，会话只能等 GC，
        # 然后打一串 "Unclosed client session" 的 ERROR —— 每投一条漏一条，
        # 24 小时跑下来攒出一堆假报错，还白占着 keep-alive 连接。
        try:
            _close_bili_session(loop)
        except Exception:  # noqa: BLE001
            pass
        try:
            loop.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            asyncio.set_event_loop(asyncio.new_event_loop())
        except Exception:  # noqa: BLE001
            pass


def _close_bili_session(loop=None) -> None:
    """显式关掉 bilibili-api 的 aiohttp 会话，并摘掉它自己的 atexit 清理。

    传 loop 就只关那个 loop 上的会话（必须在它还活着的时候关）；
    不传就扫整个池子，把已经没救的（loop 已关）也清掉。

    不这么做的话：会话一直悬着到解释器退出，atexit 里那个清理任务
    建了却从没被 run 起来，上传用的 keep-alive 连接在进程收尾时被远程
    RST，Windows 就抛 "ConnectionResetError: [WinError 10054]"。
    """
    import atexit

    import bilibili_api.utils.network as bn

    pool = getattr(bn, "__session_pool", None)
    if isinstance(pool, dict):
        for lp, sess in list(pool.items()):
            if loop is not None and lp is not loop:
                continue
            if lp.is_running():
                # 这个 loop 正在跑 —— 说明别的线程正在用它上传。
                # 这时候去关它会抛 "This event loop is already running"，
                # 关不掉不说，还可能把人家的连接搞坏；
                # 而且会话是跟着 loop 一起死的，交给它自己关就行。
                continue
            try:
                if lp.is_closed():
                    # loop 已经关了，会话就关不掉了（await 不了 close()）。
                    # 只能交给兜底清理，但先记一笔，方便定位是谁建的这个会话。
                    log.warning("aiohttp 会话绑在已关闭的 loop 上，关不掉: %s", sess)
                else:
                    lp.run_until_complete(sess.close())
            except Exception as e:  # noqa: BLE001
                log.warning("关 aiohttp 会话失败（%s）: %s", type(e).__name__, e)
            finally:
                pool.pop(lp, None)

    # 它自己的 atexit 清理就别再跑一遍了
    try:
        atexit.unregister(getattr(bn, "__clean", None))
    except Exception:  # noqa: BLE001
        pass


def _install_session_tracker() -> None:
    """装一个 aiohttp 会话探针。

    会话泄漏（Unclosed client session）只在被 GC 回收的那一刻才暴露，
    而那时候已经没法知道它是在哪儿建的了 —— 只能猜。
    这里记下每个会话的创建位置，等它被回收时再打出来，一次就对上了。

    只在真的要漏的时候才打日志，正常情况一声不吭。
    """
    try:
        import traceback

        import aiohttp
    except Exception:  # noqa: BLE001
        return
    if getattr(aiohttp.ClientSession, "_yt2bili_tracked", False):
        return

    origin: dict[int, str] = {}

    def _init(self, *a, **kw):
        try:
            origin[id(self)] = "".join(traceback.format_stack()[-10:])
        except Exception:  # noqa: BLE001
            pass
        return _orig_init(self, *a, **kw)

    def _del(self, *a, **kw):
        try:
            if not getattr(self, "closed", True):
                log.warning("aiohttp 会话被 GC 回收时还没关！\n创建位置：\n%s",
                            origin.get(id(self), "（没记录到）"))
        except Exception:  # noqa: BLE001
            pass
        return _orig_del(self, *a, **kw)

    _orig_init = aiohttp.ClientSession.__init__
    _orig_del = getattr(aiohttp.ClientSession, "__del__", None)
    aiohttp.ClientSession.__init__ = _init
    if _orig_del is not None:
        aiohttp.ClientSession.__del__ = _del
    aiohttp.ClientSession._yt2bili_tracked = True


_install_session_tracker()


def _close_leftover_sessions() -> int:
    """把还活着的 aiohttp 会话揪出来关掉（兜底）。

    bilibili-api 把会话按 event loop 存在 __session_pool 里，正常路径
    已经在 _run_async 里关掉了。但凡是有会话是在协程之外建的
    （拿到的 loop 跟 _run_async 用的不是同一个），就会漏掉 ——
    等 GC 回收时 aiohttp 会打一串 "Unclosed client session" 的 ERROR。
    一天几百条投稿，错误日志就被假报错淹了，真出问题都看不见。

    所以这里兜底扫一遍：谁还开着就关谁。
    """
    closed = 0
    try:
        import gc

        import aiohttp
    except Exception:  # noqa: BLE001
        return 0
    try:
        objs = gc.get_objects()
    except Exception:  # noqa: BLE001
        return 0
    for obj in objs:
        try:
            if not isinstance(obj, aiohttp.ClientSession) or obj.closed:
                continue
            loop = getattr(obj, "_loop", None)
            if loop is not None and loop.is_running():
                # 正在被别的线程用着（并发上传）。去关它会抛
                # "This event loop is already running"，关不掉还会把
                # 人家的连接搞坏，最后只能等 GC 回收时打 Unclosed 报错。
                # 它的主人线程会在 upload 结束时自己关掉它。
                continue
            if loop is not None and not loop.is_closed():
                loop.run_until_complete(obj.close())
            else:
                # loop 已经没了，只能把底层连接直接断掉
                conn = getattr(obj, "_connector", None)
                if conn is not None:
                    conn.close()
            closed += 1
        except Exception as e:  # noqa: BLE001
            log.warning("兜底关 aiohttp 会话失败（%s）: %s", type(e).__name__, e)
            continue
    if closed:
        log.info("兜底关掉 %d 个残留的 aiohttp 会话", closed)
    return closed


def upload_video(
    video_path: str | Path,
    *,
    cred: Credential,
    title: str,
    desc: str,
    tags: list[str],
    cfg,
    cover_path: str | Path | None = None,
    retries: int = 3,
    dtime: int = 0,
    topic_id: int = 0,
    mission_id: int = 0,
    season_id: int = 0,
    on_progress=None,
) -> dict:
    """上传视频并提交稿件，返回 {'bvid','aid'}。

    分片上传失败时服务端不会生成稿件（提交是最后一步），所以整体重试是安全的。

    `dtime` > 0 时走 B 站的**定时发布**：稿件审核通过后不会立刻上线，
    而是等到这个时间戳（秒）再放出。0 = 审核通过立即发布。
    """
    from bilibili_api.video_uploader import VideoUploader, VideoUploaderPage

    _patch_bili_headers()
    meta = _build_meta(cfg, title, desc, tags, topic_id=topic_id,
                       mission_id=mission_id, season_id=season_id)
    if dtime and int(dtime) > 0:
        meta["dtime"] = int(dtime)
        log.info("定时发布：%s", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(dtime))))
    page = VideoUploaderPage(path=str(video_path), title=meta["title"],
                             description=meta["desc"][:2000])
    api_cred = _to_api_credential(cred)
    uploader = VideoUploader(
        pages=[page],
        meta=meta,
        credential=api_cred,
        cover_path=str(cover_path) if cover_path else None,
    )

    async def on_progress(data):
        # bilibili-api 的事件派发要求 handler 是协程
        if isinstance(data, dict) and "progress" in data:
            p = data["progress"]
            if isinstance(p, int):
                if p % 10 == 0:
                    log.info("上传进度 %d%%", p)
                if on_progress:
                    try:
                        on_progress(p)
                    except Exception:  # noqa: BLE001
                        pass

    uploader.add_event_listener("AFTER_CHUNK", on_progress)

    log.info("开始投稿：%s", meta["title"])
    last_err: Exception | None = None
    try:
        for attempt in range(1, max(1, retries) + 1):
            try:
                result = _run(uploader.start())
                log.info("投稿完成：bvid=%s aid=%s", result.get("bvid"), result.get("aid"))
                return result
            except Exception as e:  # noqa: BLE001
                last_err = e
                # B 站的频控（137022「投稿过于频繁」）重试没有意义 ——
                # 隔几秒再撞一次还是撞墙，只是白白浪费一次分片上传。
                # 直接抛出去，让上层拉长投稿间隔。
                if is_rate_limited(e):
                    log.warning("撞到 B 站投稿频控（%s），不再重试，交给限频逻辑处理", e)
                    raise RateLimitError(str(e)) from e
                log.warning("上传失败（第 %d/%d 次）: %s", attempt, retries, e)
                if attempt < retries:
                    wait = 5 * attempt
                    log.info("%d 秒后重试…", wait)
                    time.sleep(wait)
        raise RuntimeError(f"上传失败（重试 {retries} 次）: {last_err}")
    finally:
        # 关掉 aiohttp 会话，否则进程退出时会抛 ConnectionResetError
        _close_bili_session()
        n = _close_leftover_sessions()
        if n:
            log.debug("兜底关掉 %d 个残留的 aiohttp 会话", n)


def fetch_cid(bvid: str, page: int = 1, wait_seconds: int = 300) -> int:
    """取指定分P 的 cid。page 从 1 开始（网页上的第几个P）。

    刚提交的稿件需要一点时间才能被查到（B站要转码+建索引，通常 1~3 分钟），
    所以这里会轮询等待，而不是查一次就放弃。
    """
    deadline = time.time() + max(0, wait_seconds)
    last_err = ""
    while True:
        r = requests.get(
            "https://api.bilibili.com/x/player/pagelist",
            params={"bvid": bvid},
            headers={"User-Agent": UA, "Referer": f"https://www.bilibili.com/video/{bvid}"},
            timeout=20,
        )
        try:
            data = r.json()
            pages = data.get("data") or []
        except Exception as e:  # noqa: BLE001
            pages = []
            last_err = str(e)

        if pages:
            idx = max(0, page - 1)
            if idx >= len(pages):
                raise RuntimeError(f"{bvid} 只有 {len(pages)} 个分P，取不到第 {page} 个")
            return int(pages[idx]["cid"])

        if time.time() >= deadline:
            raise RuntimeError(
                f"拿不到 {bvid} 的分P信息（稿件可能还在处理中）：{last_err or 'pagelist 无数据'}"
            )
        log.info("等待稿件 %s 可查询…（还有 %d 秒）", bvid, int(deadline - time.time()))
        time.sleep(10)


class SubtitleRejected(RuntimeError):
    """B 站**明确拒收**这份字幕（超限 / 语言码非法）。

    这类错误重传多少次结果都一样 —— 2026-10-31 实测：同一份字幕连重试 5 次、
    每轮守护进程启动再重试 5 次，18 次 79014 一次都没成功过，只留下 9 个
    永远清不掉的工作目录。所以调用方收到这个异常应当**直接放弃字幕**、
    把工作目录清掉，而不是留着等下次重试。
    """


def upload_subtitle(
    bvid: str,
    subtitle_data: dict,
    *,
    cred: Credential,
    lan: str = "zh",
    sign: bool = False,
    retries: int = 5,
    page: int = 1,
    wait_seconds: int = 300,
) -> bool:
    """上传字幕轨到指定稿件。

    这里没走 bilibili-api：它会检查响应 Content-Type 是否含 application/json，
    而 B站这个接口返回 text/plain（内容却是 JSON），会直接抛 "substring not found"。

    400/500 这类临时故障会重试；79014（字幕超限）、79011（语言码非法）属于
    「这份字幕本身就不行」，直接抛 `SubtitleRejected`，不浪费重试。
    """
    url = "https://api.bilibili.com/x/v2/dm/subtitle/draft/save"
    headers = {
        "User-Agent": UA,
        "Referer": f"https://www.bilibili.com/video/{bvid}",
        "Origin": "https://www.bilibili.com",
    }
    cookies = {
        "SESSDATA": cred.sessdata,
        "bili_jct": cred.bili_jct,
        "buvid3": cred.buvid3 or "",
    }

    cid = None
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            if cid is None:
                cid = fetch_cid(bvid, page, wait_seconds=wait_seconds)
                log.info("字幕目标 cid=%s", cid)
            payload = {
                "type": 1,
                "oid": cid,
                "lan": lan,
                "data": json.dumps(subtitle_data, ensure_ascii=False),
                "submit": True,
                "sign": sign,
                "bvid": bvid,
                "csrf": cred.bili_jct,
            }
            r = requests.post(url, data=payload, headers=headers, cookies=cookies, timeout=30)
            try:
                res = r.json()
            except Exception:  # noqa: BLE001
                raise RuntimeError(f"响应不是 JSON: {r.status_code} {r.text[:160]}")

            if res.get("code") == 0:
                log.info("字幕轨上传成功（%s, %d 条）", lan, len(subtitle_data.get("body", [])))
                return True

            code = res.get("code")
            msg = res.get("message") or res.get("msg") or ""
            last_err = RuntimeError(f"code={code} {msg}")

            # 这两类错误是「这份字幕本身不合规」，重试没有任何意义：
            #   79014 字幕超过限制（B 站整份拒收）
            #   79011 语言码不被接受（配置写错，重试也还是错）
            # 直接抛给调用方，由它放弃字幕 + 清目录。
            if code == 79014:
                body = subtitle_data.get("body") or []
                chars = sum(len(str(x.get("content") or "")) for x in body
                            if isinstance(x, dict))
                log.warning("字幕被 B 站拒收（79014 字幕超过限制）：%d 条 / %d 字，"
                            "不再重试（重传多少次都一样）", len(body), chars)
                raise SubtitleRejected(f"code={code} {msg}")
            if code == 79011:
                raise SubtitleRejected(
                    f"语言码 {lan} 不被 B站接受（79011）。可用值：zh / zh-Hant / zh-TW / en"
                )

            log.warning("字幕上传失败（第 %d/%d 次）: %s", attempt, retries, last_err)
            if attempt < retries:
                time.sleep(4 * attempt)
        except SubtitleRejected:
            raise
        except Exception as e:  # noqa: BLE001
            last_err = e
            log.warning("字幕上传异常（第 %d/%d 次）: %s", attempt, retries, e)
            if attempt < retries:
                time.sleep(4 * attempt)

    log.error("字幕轨最终失败: %s", last_err)
    return False


def _to_api_credential(cred: Credential):
    from bilibili_api import Credential as ApiCredential

    return ApiCredential(
        sessdata=cred.sessdata,
        bili_jct=cred.bili_jct,
        buvid3=cred.buvid3 or None,
    )


# B站的分区列表接口已经不对外开放了（几个候选地址都 404），
# 这里内置一份常用分区表，保证 `yt2bili tids` 始终能用。
# 一级分区 + 几个高频二级分区。
BUILTIN_TIDS = [
    (1, "动画"), (13, "番剧"), (153, "国创"),
    (3, "音乐"), (129, "舞蹈"), (4, "游戏"),
    (36, "知识"), (201, "知识-科学科普"), (207, "知识-社科·法律·心理"),
    (124, "知识-社科·经济"), (163, "知识-社科·教育"),
    (188, "科技"), (231, "科技-计算机技术"), (230, "科技-软件应用"),
    (232, "科技-科工机械"), (233, "科技-极客DIY"),
    (234, "运动"), (223, "汽车"), (164, "健身"),
    (160, "生活"), (21, "生活-日常"), (138, "生活-动物圈"),
    (211, "美食"), (76, "美食-美食制作"), (212, "美食-美食侦探"),
    (5, "娱乐"), (181, "影视"), (177, "纪录片"),
    (202, "资讯"), (119, "鬼畜"), (155, "时尚"), (217, "动物圈"),
]


def fetch_tids() -> list[dict]:
    """拉取 B站分区列表（接口不可用时回退到内置表）。"""
    for url in (
        "https://api.bilibili.com/x/videocontent/web/tags/type/list",
        "https://member.bilibili.com/x/vupublish/web/type/list",
    ):
        try:
            r = requests.get(
                url,
                headers={"User-Agent": UA, "Referer": "https://www.bilibili.com/"},
                timeout=12,
            )
            if r.status_code != 200:
                continue
            data = r.json()
            if data.get("code") == 0 and data.get("data"):
                return data["data"]
        except Exception:  # noqa: BLE001
            continue

    log.info("分区接口不可用，使用内置分区表")
    return [{"tid": t, "name": n} for t, n in BUILTIN_TIDS]
