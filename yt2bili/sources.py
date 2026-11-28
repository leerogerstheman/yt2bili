"""频道订阅：通过 YouTube RSS 发现新视频。"""
from __future__ import annotations

import re
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote, quote_plus

import requests

from .download import run_cmd
from .filters import ContentFilter, is_video_id
from .log import get

log = get()

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"

# YouTube 搜索结果的服务端过滤参数（sp）。
#
# ⚠️ 重要：YouTube 搜索里的「上传日期」和「按播放量排序」是**同一个下拉框**，
# 两者互斥。sp=日期+排序 的组合会让日期条件直接失效（实测会混进几年前的老视频）。
# 所以这里分开用：要么只给日期过滤，要么只给播放量排序。
SP_SORT_VIEWS = "CAMSAhAB"
# 上传日期过滤（实测取值见 scripts/diagnostics/probe_sp.py）
# 注意：这些是**服务端粗筛**，精确的日期过滤在客户端做（max_age_days）。
SP_DATE = {
    "hour": "EgIIAQ==",      # 最近一小时
    "today": "EgQIAhAB",     # 今天（实测 0~1 天）
    "week": "EgQIBRAB",      # 最近一周（实测会带出少量更早的）
    "month": "EgQIBRAB",     # 最近一月（同上，取更宽的一档）
    "year": "EgQIDRAB",      # 今年（实测 0~386 天）
}


@dataclass
class FeedItem:
    video_id: str
    title: str
    published: str
    url: str
    channel_id: str = ""      # 创作者的频道 ID（UC...）
    channel_name: str = ""    # 创作者名字
    uploader_id: str = ""     # 创作者的 @handle
    source: str = ""          # 来源标记（频道名 / 关键词:xxx）
    views: int = 0            # 播放量
    duration: int = 0         # 时长（秒）


def _session(proxy: str | None) -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    if proxy:
        s.proxies = {"http": proxy, "https": proxy}
    return s


def resolve_channel_id(channel: str, proxy: str | None = None) -> str:
    """把 @handle / 自定义 URL / UC ID 统一解析成 UC 开头的频道 ID。"""
    channel = channel.strip()
    if channel.startswith("UC") and len(channel) == 24:
        return channel

    s = _session(proxy)
    if channel.startswith("http"):
        url = channel
    else:
        handle = channel.lstrip("@")
        url = f"https://www.youtube.com/@{quote(handle)}"

    log.info("解析频道 ID: %s", url)
    try:
        r = s.get(url, timeout=30)
        r.raise_for_status()
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            raise RuntimeError(
                f"找不到频道「{channel}」。请确认 handle 拼写，"
                f"或在频道页复制频道 ID（UC 开头 24 位字符）"
            ) from e
        raise
    m = re.search(r'"(?:channelId|externalId)"\s*:\s*"(UC[\w-]{22})"', r.text)
    if not m:
        m = re.search(r'<meta itemprop="identifier" content="(UC[\w-]{22})"', r.text)
    if not m:
        raise RuntimeError(f"无法从 {url} 解析频道 ID（页面结构可能变了）")
    return m.group(1)


def fetch_feed(channel_id: str, proxy: str | None = None) -> list[FeedItem]:
    """拉取频道 RSS，返回最新在前。"""
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    s = _session(proxy)
    r = s.get(url, timeout=30)
    r.raise_for_status()

    root = ET.fromstring(r.content)
    items: list[FeedItem] = []
    for entry in root.findall("atom:entry", NS):
        vid_el = entry.find("yt:videoId", NS)
        title_el = entry.find("atom:title", NS)
        pub_el = entry.find("atom:published", NS)
        if vid_el is None or not vid_el.text:
            continue
        items.append(
            FeedItem(
                video_id=vid_el.text,
                title=(title_el.text or "") if title_el is not None else "",
                published=(pub_el.text or "") if pub_el is not None else "",
                url=f"https://www.youtube.com/watch?v={vid_el.text}",
            )
        )
    return items


def discover(
    channel_cfg: dict,
    proxy: str | None,
    known_ids: set[str],
    limit: int = 5,
    filt: ContentFilter | None = None,
) -> tuple[str, list[FeedItem]]:
    """返回 (channel_id, 新视频列表)。已处理过的会跳过。"""
    channel_id = resolve_channel_id(str(channel_cfg.get("id")), proxy)
    feed = fetch_feed(channel_id, proxy)

    name = str(channel_cfg.get("name") or channel_cfg.get("id") or "")
    skip_keywords = [k.lower() for k in (channel_cfg.get("skip_keywords") or [])]

    # 规避规则：整个频道被拉黑，就一整条频道都不碰
    if filt is not None and filt.active:
        reason = filt.check(channel_id=channel_id, channel_name=name)
        if reason:
            log.info("跳过频道「%s」：%s", name, reason)
            return channel_id, []

    fresh: list[FeedItem] = []
    for item in feed:
        if item.video_id in known_ids:
            continue
        if skip_keywords and any(k in item.title.lower() for k in skip_keywords):
            log.info("跳过（命中过滤词）: %s", item.title)
            continue
        if filt is not None and filt.active:
            reason = filt.check(
                title=item.title, channel_id=channel_id, channel_name=name,
            )
            if reason:
                log.info("跳过（%s）: %s", reason, item.title)
                continue
        fresh.append(item)
        if len(fresh) >= limit:
            break
    return channel_id, fresh


# ── 关键词源 ─────────────────────────────────────────────────────────

def _ytdlp_flat(url: str, proxy: str | None, limit: int) -> list[dict]:
    """用 yt-dlp 抽取搜索结果（flat 模式，快）。"""
    import json as _json
    import subprocess
    import sys

    cmd = [sys.executable, "-m", "yt_dlp", "--flat-playlist", "--no-warnings",
           "--playlist-items", f"1:{limit}", "--dump-json"]
    if proxy:
        cmd += ["--proxy", proxy]
    cmd.append(url)
    try:
        with _DATE_FETCH_SEM:
            r = run_cmd(cmd, timeout=180)
    except Exception as e:  # noqa: BLE001
        log.warning("yt-dlp 抽取失败: %s", e)
        return []
    out = []
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            out.append(_json.loads(line))
        except Exception:  # noqa: BLE001
            continue
    return out


# 全局并发闸：同时最多跑这么多个「取上传日期」的 yt-dlp 子进程。
# 6 个关键词源并行、每个源又分 4 批取日期 = 24 个 yt-dlp 同时打同一个代理，
# 会把代理压垮、全部卡死 —— 结果是发现阶段永远结束不了，一轮视频都处理不了。
_DATE_FETCH_SEM = threading.Semaphore(4)


def _upload_dates(video_ids: list[str], proxy: str | None,
                  batch_size: int = 8, timeout: int = 75,
                  workers: int = 4) -> dict[str, str]:
    """批量取上传日期（flat 模式拿不到，得单独取）。

    分批 + 并行，但**全局并发受闸门限制**（见 _DATE_FETCH_SEM）：
    yt-dlp 要逐个抓元信息（约 2.3 秒/条），
    一次塞上百个 URL 必然超时（实测 120 条一批 -> 300 秒超时，
    日期全丢，日期过滤直接失效，等于没筛）。
    每批单独算超时，某批失败只影响那批。

    ⚠️ 批次再超时就**对半拆开重试**（2026-10-24 实测：25 条一批 120 秒
    超时，日期全丢 → 整轮一个候选都发现不了）。拆到 1 条还失败才算真失败。

    ⚠️ 单批超时从 240 秒降到 75 秒（2026-10-28）：某个视频元数据卡死时，
    240 秒 × 每条 = 一轮发现被拖到 2 小时，当天名单一条都投不出去。
    拆到单条还卡 75 秒就放弃这条的日期（服务端已按日期粗筛过，缺日期
    的候选仍然保留，不会整批丢）。
    """
    import subprocess
    import sys
    from concurrent.futures import ThreadPoolExecutor

    ids = [v for v in (video_ids or []) if v]
    if not ids:
        return {}

    def _run(chunk: list[str]) -> subprocess.CompletedProcess | None:
        cmd = [sys.executable, "-m", "yt_dlp", "--skip-download", "--no-warnings",
               "--socket-timeout", "20", "--retries", "3",
               "--print", "%(id)s\t%(upload_date)s"]
        if proxy:
            cmd += ["--proxy", proxy]
        # ⚠️ 必须传完整 URL，不能传裸 id：
        #    YouTube 视频 ID 可能以 "-" 开头（如 -Dm-7u930DI），
        #    裸 id 会被 click 当成命令行选项，整条命令直接报错退出，
        #    结果是这一批的日期全丢（日期过滤形同虚设）。
        cmd += [f"https://www.youtube.com/watch?v={v}" for v in chunk]
        try:
            with _DATE_FETCH_SEM:
                # 用 download.run_cmd：超时会**连子孙一起杀**。
                # 直接用 subprocess.run 的 capture_output 的话，
                # 孙子进程还持有 stdout 管道 → 永远等不到 EOF → 挂死。
                return run_cmd(cmd, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        except Exception as e:  # noqa: BLE001
            log.warning("取上传日期失败: %s", e)
            return None

    def _one_batch(chunk: list[str]) -> dict[str, str]:
        r = _run(chunk)
        if r is None:
            # 超时了：对半拆开再试，别整批丢掉
            if len(chunk) > 1:
                mid = len(chunk) // 2
                out = _one_batch(chunk[:mid])
                out.update(_one_batch(chunk[mid:]))
                return out
            log.warning("取上传日期超时（%s，代理太慢）", chunk[0] if chunk else "?")
            return {}
        out: dict[str, str] = {}
        for line in (r.stdout or "").splitlines():
            if "\t" in line:
                vid, date = line.split("\t", 1)
                if vid.strip():
                    out[vid.strip()] = date.strip()
        return out

    batches = [ids[i:i + batch_size] for i in range(0, len(ids), batch_size)]
    out: dict[str, str] = {}
    try:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for part in pool.map(_one_batch, batches):
                out.update(part)
    except Exception as e:  # noqa: BLE001
        log.warning("批量取上传日期异常: %s", e)
    return out


def _days_ago(ymd: str) -> int | None:
    """把 YYYYMMDD 换算成多少天前。"""
    try:
        from datetime import datetime, timezone

        d = datetime.strptime(ymd, "%Y%m%d").replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - d).days
    except Exception:  # noqa: BLE001
        return None


def _search_url(query: str, window: str = "", sort_views: bool = True) -> str:
    """拼搜索结果 URL。

    window 和 sort_views 不能同时生效（YouTube 的限制），
    所以调用方要自己决定用哪个。
    """
    parts: list[str] = []
    if window and window in SP_DATE:
        parts.append(SP_DATE[window])
    if sort_views:
        parts.append(SP_SORT_VIEWS)
    url = f"https://www.youtube.com/results?search_query={quote_plus(query)}"
    if parts:
        url += "&sp=" + quote_plus(",".join(parts))
    return url


def discover_keywords(
    keyword_cfg: dict,
    proxy: str | None,
    known_ids: set[str],
    filt: ContentFilter | None = None,
) -> list[FeedItem]:
    """按关键词抓「该关键词下最热」的视频。

    流程：服务端按上传时间粗筛 + 按播放量排序 → flat 拿播放量 →
    取前 N 个候选 → 补齐真实上传日期 → 客户端按天数/播放量精确过滤。
    """
    query = str(keyword_cfg.get("query") or "").strip()
    if not query:
        return []

    limit = int(keyword_cfg.get("limit", 3))
    window = str(keyword_cfg.get("window", "month"))
    min_views = int(keyword_cfg.get("min_views", 0) or 0)
    max_age = int(keyword_cfg.get("max_age_days", 0) or 0)
    recent_hours = int(keyword_cfg.get("recent_hours", 0) or 0)
    min_dur = int(keyword_cfg.get("min_duration", 0) or 0)
    max_dur = int(keyword_cfg.get("max_duration", 0) or 0)
    skip_kw = [k.lower() for k in (keyword_cfg.get("skip_keywords") or [])]

    # 排序方式：默认按播放量；指定了 sort: date 就按上传时间（新→旧）
    sort_mode = str(keyword_cfg.get("sort", "views")).lower()
    pool = int(keyword_cfg.get("candidate_pool", 0) or 0) or max(limit * 3, 10)

    # 有时间窗又按日期排 -> 用服务端日期过滤；否则按播放量排序。
    # 两者互斥，只能选一个。
    if sort_mode == "date":
        url = _search_url(query, window, sort_views=False)
    else:
        url = _search_url(query, window, sort_views=True)

    # 服务端是否**只**按上传日期过滤过。
    # sort=views 时 sp 里同时带日期和播放量排序，日期条件会失效
    # （实测混进几年前的老视频），所以那种情况不算服务端过滤过。
    server_filtered = bool(window and window in SP_DATE and sort_mode == "date")

    raw = _ytdlp_flat(url, proxy, pool)
    if not raw:
        log.warning("关键词「%s」没搜到结果", query)
        return []

    # 先按播放量粗排，取前若干个候选
    def _views(it: dict) -> int:
        try:
            return int(it.get("view_count") or 0)
        except Exception:  # noqa: BLE001
            return 0

    if sort_mode != "date":
        raw.sort(key=_views, reverse=True)

    # 搜索结果里频道和视频混着，频道条目的 id 是 24 位 UC...，
    # 当成视频塞进队列，后面下载必然失败 —— 这里先剔掉。
    channels = [it for it in raw if not is_video_id(str(it.get("id") or ""))]
    if channels:
        log.info("关键词「%s」剔除了 %d 个频道条目", query, len(channels))
    raw = [it for it in raw if is_video_id(str(it.get("id") or ""))]

    candidates = [it for it in raw
                  if it.get("id") and it.get("id") not in known_ids][:pool]
    if not candidates:
        return []

    # 候选里可能有重复（搜索结果偶尔会重复推同一条）
    seen_ids: set[str] = set()
    deduped = []
    for it in candidates:
        vid = it.get("id")
        if not vid or vid in seen_ids:
            continue
        seen_ids.add(vid)
        deduped.append(it)
    if len(deduped) != len(candidates):
        log.info("关键词「%s」去掉了 %d 条重复候选", query, len(candidates) - len(deduped))
    candidates = deduped

    # 补真实上传日期（分批并行取）
    dates = _upload_dates([it["id"] for it in candidates], proxy)
    missing = len(candidates) - len(dates)
    if missing:
        log.warning("关键词「%s」有 %d/%d 条没取到上传日期",
                    query, missing, len(candidates))

    out: list[FeedItem] = []
    for it in candidates:
        vid = it.get("id")
        title = it.get("title") or ""
        if not vid or vid in known_ids:
            continue
        if skip_kw and any(k in title.lower() for k in skip_kw):
            continue

        channel_id = str(it.get("channel_id") or "")
        channel_name = str(it.get("channel") or it.get("uploader") or "")
        uploader_id = str(it.get("uploader_id") or "")

        # 规避规则：创作者 / 特别话题
        if filt is not None and filt.active:
            reason = filt.check(
                title=title, channel_id=channel_id,
                channel_name=channel_name, uploader_id=uploader_id,
            )
            if reason:
                log.info("关键词「%s」跳过（%s）: %s", query, reason, title)
                continue

        views = _views(it)
        if min_views and views < min_views:
            continue
        dur = int(it.get("duration") or 0)
        if min_dur and dur and dur < min_dur:
            continue
        if max_dur and dur and dur > max_dur:
            continue
        age = _days_ago(dates.get(vid, "")) if dates.get(vid) else None
        if max_age:
            if age is None:
                # 日期取不到就不能算「在窗口内」。
                # 但如果**服务端已经按上传日期过滤过**（window），
                # 那它就是权威的粗筛结果 —— 别因为逐条取日期失败
                # 把整轮候选全丢掉（2026-10-24 实测：一次取日期超时，
                # 整轮一个都发现不了）。
                if not server_filtered:
                    continue
            elif age > max_age:
                continue
        if recent_hours:
            # recent_hours: 只保留最近 N 小时内上传的视频（"24h 热度"精筛）。
            # 上传日期精度只到天（YYYYMMDD），所以按 24h 向上取整换算天数。
            import math
            recent_days = max(1, math.ceil(recent_hours / 24))
            if age is None:
                if not server_filtered:
                    continue
            elif age > recent_days:
                continue
        out.append(FeedItem(
            video_id=vid,
            title=title,
            published=dates.get(vid, ""),
            url=f"https://www.youtube.com/watch?v={vid}",
            channel_id=channel_id,
            channel_name=channel_name,
            uploader_id=uploader_id,
            views=views,
            duration=dur,
        ))
        if len(out) >= limit and sort_mode != "date":
            break

    if sort_mode == "date":
        # 服务端是按日期排的（为了覆盖到「最近 N 天」的视频），
        # 这里按播放量重排再取前 limit —— 用户要的「最热的那些」
        out.sort(key=lambda it: it.views, reverse=True)
        out = out[:limit]

    log.info("关键词「%s」命中 %d 条（候选 %d）", query, len(out), len(candidates))
    return out


def discover_keyword_sources(
    keyword_cfgs: list[dict],
    proxy: str | None,
    known_ids: set[str],
    filt: ContentFilter | None = None,
    should_stop: Any = None,
) -> list[FeedItem]:
    """跑所有启用的关键词源，返回命中的视频（带真实创作者信息）。

    频道源和关键词源用同一套规避规则，行为保持一致。
    各个关键词源之间并行跑 —— 全是网络密集的活，串行的话一轮光发现
    就要十几分钟，守护进程大部分时间都耗在等搜索上。

    should_stop 是个可调用对象（返回 True 表示该停了），
    守护进程用它来响应「停止」请求。
    """
    from concurrent.futures import ThreadPoolExecutor

    cfgs = [k for k in (keyword_cfgs or [])
            if isinstance(k, dict) and k.get("enabled", True)
            and str(k.get("query") or "").strip()]

    def _one(kw: dict) -> list[FeedItem]:
        if should_stop is not None and should_stop():
            return []
        query = str(kw.get("query") or "").strip()
        try:
            items = discover_keywords(kw, proxy, known_ids, filt=filt)
        except Exception as e:  # noqa: BLE001
            log.error("关键词源「%s」发现失败: %s", query, e)
            return []
        for it in items:
            it.source = f"关键词:{query}"
        return items

    if not cfgs:
        return []
    if len(cfgs) == 1:
        return _one(cfgs[0])

    out: list[FeedItem] = []
    with ThreadPoolExecutor(max_workers=min(4, len(cfgs)),
                            thread_name_prefix="src") as pool:
        for items in pool.map(_one, cfgs):
            out.extend(items)
    return out
