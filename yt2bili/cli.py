"""命令行入口。"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import log, upload
from .config import Config
from .download import ytdlp_probe
from .pipeline import Pipeline
from .proxy import ProxyManager
from .state import ALL_STATUS, StateStore


def _cfg(args) -> Config:
    cfg = Config.load(getattr(args, "config", None))
    for key in ("tid", "tags", "proxy_port"):
        val = getattr(args, key, None)
        if val is None:
            continue
        if key == "tid":
            cfg.set("upload.tid", val)
        elif key == "tags":
            cfg.set("upload.tags", val)
        elif key == "proxy_port":
            cfg.set("proxy.port", val)

    # 通用覆盖：--set upload.enabled=false
    for item in getattr(args, "set", None) or []:
        if "=" not in item:
            continue
        dotted, raw = item.split("=", 1)
        val = raw.strip()
        low = val.lower()
        if low in ("true", "false"):
            parsed = low == "true"
        elif low in ("null", "none"):
            parsed = None
        elif low.isdigit():
            parsed = int(val)
        else:
            parsed = val
        cfg.set(dotted.strip(), parsed)
    return cfg


# ── 各子命令 ──────────────────────────────────────────────────────────

def cmd_run(args) -> int:
    cfg = _cfg(args)
    log.setup(cfg.logdir)
    state = StateStore(cfg.db_path)
    pipe = Pipeline(cfg, state, interactive=True)
    stats = pipe.run(limit=args.limit)
    state.close()
    print(f"\n完成：新发现 {stats['discovered']}，成功 {stats['processed']}，失败 {stats['failed']}")
    return 0 if stats["failed"] == 0 else 1


def cmd_discover(args) -> int:
    cfg = _cfg(args)
    log.setup(cfg.logdir)
    state = StateStore(cfg.db_path)
    pipe = Pipeline(cfg, state, interactive=True)
    proxy = pipe.ensure_proxy()
    added = pipe.discover(proxy)
    state.close()
    if added:
        print(f"发现 {len(added)} 个新视频:")
        for vid in added:
            print(f"  {vid}")
    else:
        print("没有发现新视频")
    return 0


def cmd_process(args) -> int:
    cfg = _cfg(args)
    log.setup(cfg.logdir)
    state = StateStore(cfg.db_path)
    pipe = Pipeline(cfg, state, interactive=True)
    proxy = pipe.ensure_proxy()
    ok = pipe.process(args.video_id, proxy, resub=getattr(args, "resub", False),
                      force=getattr(args, "force", False), manual=True)
    state.close()
    return 0 if ok else 1


def cmd_process_url(args) -> int:
    """直接处理一个视频链接（不经频道订阅）。"""
    cfg = _cfg(args)
    log.setup(cfg.logdir)
    state = StateStore(cfg.db_path)
    pipe = Pipeline(cfg, state, interactive=True)

    vid = _video_id(args.url)
    rec = state.get_video(vid)
    if rec and rec.status in ("cleaned", "uploaded") and not args.force:
        print(f"这条已经处理过了（状态 {rec.status}，bvid={rec.bvid or '-'}）。")
        print("要重新投稿请加 --force。")
        state.close()
        return 0

    state.upsert_video(
        vid,
        status="discovered",
        title=rec.title if rec else None,
        url=args.url,
        channel_name=args.channel,
    )
    proxy = pipe.ensure_proxy()
    ok = pipe.process(vid, proxy, resub=args.resub, force=getattr(args, "force", False),
                      manual=True)
    state.close()
    return 0 if ok else 1


def _video_id(url: str) -> str:
    import re

    m = re.search(r"(?:v=|youtu\.be/|/shorts/)([\w-]{6,})", url)
    return m.group(1) if m else "manual"


def cmd_ui(args) -> int:
    """启动本地 Web 控制台。"""
    from yt2bili.web import serve

    cfg = _cfg(args)
    log.setup(cfg.logdir)
    serve(host=args.host, port=args.port, open_browser=args.open)
    return 0


def cmd_subtitle(args) -> int:
    """只重做字幕并挂到已投稿的稿件上（视频不动）。"""
    cfg = _cfg(args)
    log.setup(cfg.logdir)
    state = StateStore(cfg.db_path)
    pipe = Pipeline(cfg, state, interactive=True)
    proxy = pipe.ensure_proxy()
    ok = pipe.resub(args.video_id, proxy)
    state.close()
    return 0 if ok else 1


def cmd_subtitle_retry(args) -> int:
    """给「字幕没挂上」的已投稿件批量补传字幕。

    这些条目当初视频投出去了、字幕轨却上传失败（多半是稿件还在审核、
    pagelist 拿不到 cid），cleanup 于是把工作目录连同 subtitle.json 留了下来。
    以前只能手动改 scripts/retry_subtitle.py 里硬编码的 BVID —— 这里做成
    能反复跑的命令，不改一个字，隔几天重试一次都行。
    """
    import shutil

    cfg = _cfg(args)
    log.setup(cfg.logdir)
    state = StateStore(cfg.db_path)
    root = Path(cfg.workdir)
    cred_path = cfg.get("upload.credential_file") or cfg.get("credential_file")

    targets: list = []
    if root.exists():
        for d in sorted(root.iterdir()):
            if not d.is_dir():
                continue
            if not (d / "subtitle.json").exists():
                continue
            rec = state.get_video(d.name)
            # 只处理「已经投出去、有 bvid」的；还没投的走正常流程
            if rec is None or not rec.bvid:
                continue
            if (rec.status or "") not in ("cleaned", "uploaded", "published"):
                continue
            targets.append((d, rec))

    if not targets:
        print("没有待补传字幕的稿件（work 下没有「已投稿 + 有 subtitle.json」的目录）")
        state.close()
        return 0

    print(f"待补传 {len(targets)} 条：")
    for d, rec in targets:
        try:
            n = len(json.loads((d / "subtitle.json").read_text(encoding="utf-8")).get("body") or [])
        except Exception:  # noqa: BLE001
            n = -1
        print(f"  {d.name:<12} {rec.bvid:<14} {n:>5} 段  {(rec.title or '')[:40]}")

    if args.dry_run:
        print("\n--dry-run：只列出，没有上传。")
        state.close()
        return 0

    cred = upload.load_credential(cred_path) if cred_path else None
    if not cred:
        print(f"\n没有可用的 B站凭据（{cred_path}），先跑 yt2bili login")
        state.close()
        return 1

    limit = int(getattr(args, "limit", 0) or 0)
    if limit > 0:
        targets = targets[:limit]

    ok_n = fail_n = skip_n = 0
    for d, rec in targets:
        try:
            data = json.loads((d / "subtitle.json").read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ {d.name}  subtitle.json 读不出来：{e}")
            skip_n += 1
            continue
        print(f"  → {d.name}  {rec.bvid}  {len(data.get('body') or [])} 段 …", end=" ", flush=True)
        try:
            ok = upload.upload_subtitle(rec.bvid, data, cred=cred, lan="zh")
        except upload.SubtitleRejected as e:
            print(f"被 B 站拒收，不再重试（{e}）")
            fail_n += 1
            continue
        if not ok:
            print("失败（稿件可能已删 / 仍在审核）")
            fail_n += 1
            continue
        print("成功")
        ok_n += 1
        files = dict(rec.files or {})
        files.pop("workdir_keep", None)
        state.upsert_video(rec.video_id, files=files)
        if getattr(args, "cleanup", False):
            shutil.rmtree(d, ignore_errors=True)
            print(f"    已删除工作目录 {d.name}")

    print(f"\n完成：成功 {ok_n}，失败 {fail_n}，跳过 {skip_n}")
    if not getattr(args, "cleanup", False) and ok_n:
        print("（工作目录没删；加 --cleanup 可以在补传成功后顺手清掉）")
    state.close()
    return 0 if fail_n == 0 and skip_n == 0 else 1


def cmd_daemon(args) -> int:
    """常驻守护进程：定时发现 + 处理 + 自愈。"""
    from yt2bili.daemon import Daemon

    cfg = _cfg(args)
    log.setup(cfg.logdir)
    # 并发数 / 轮询间隔 / 运行时限：命令行优先，没给就读配置
    # （以前 --interval 写死默认 30，计划任务那条路径不传参，
    #   结果配置里的 daemon.interval=5 根本不生效，04:00 开工要等到 04:30）
    workers = getattr(args, "workers", None) or int(cfg.get("daemon.workers", 1) or 1)
    max_hours = getattr(args, "max_hours", None) or float(cfg.get("daemon.max_hours", 0) or 0)
    interval = getattr(args, "interval", None) or int(cfg.get("daemon.interval", 30) or 30)
    limit = getattr(args, "limit", None)
    if limit is None:
        limit = int(cfg.get("daemon.limit", 0) or 0) or None
    d = Daemon(cfg, interval=interval, limit=limit,
               once=args.once, min_free_gb=args.min_free_gb,
               workers=workers, max_hours=max_hours)
    try:
        return d.run()
    finally:
        d.close()


def cmd_plan(args) -> int:
    """查看今天的投稿名单（每天 04:00 生成）。"""
    from . import plan

    cfg = _cfg(args)
    p = plan.load(cfg)
    if not p:
        print("还没有名单：每天 04:00 由守护进程生成（或还没跑过 daemon）")
        return 0
    today = plan.day_key(cfg)
    stale = "" if p.get("day") == today else \
        f"  ⚠ 这是 {p.get('day')} 的旧名单，今天的还没生成"
    print(f"名单日期 {p.get('day')}{stale}")
    print(plan.summary(p))
    print("")
    labels = {"pending": "待投", "published": "已投", "dropped": "作废"}
    for i, it in enumerate(p.get("items") or [], 1):
        out = labels.get(str(it.get("outcome")), str(it.get("outcome")))
        title = (it.get("title") or "")[:44]
        note = it.get("note") or ""
        print(f"{i:>2}. [{out}] {it.get('section') or '未分栏':<8} "
              f"{it.get('bvid') or '':<12} {title}"
              + (f"  ({note})" if note else ""))
    return 0


def cmd_collections(args) -> int:
    """合集管理：列出 / 创建 / 把稿件加进合集。"""
    from yt2bili import collections as coll_mod

    cfg = _cfg(args)
    log.setup(cfg.logdir)
    cred = upload.load_credential(cfg.get("upload.credential_file"))
    if not cred:
        print("❌ 没有 B 站凭据，先跑 `yt2bili login`")
        return 1

    if args.create:
        cover = ""
        if args.cover:
            cover = coll_mod.upload_cover(cred, args.cover)
            if not cover:
                print("❌ 封面上传失败")
                return 1
            print(f"封面上传成功：{cover}")
        else:
            print("提示：没指定 --cover，用封面图片更合规（B 站要求合集必须有封面）")
        sid = coll_mod.create_collection(cred, args.create, args.desc or "", cover)
        if not sid:
            print("❌ 创建失败（可能是创建太频繁，等一会儿再试；"
                  "也可以在创作中心手动建）")
            return 1
        print(f"✅ 已创建合集「{args.create}」id={sid}（需人工审核后对外可见）")
        return 0

    if args.add:
        season = coll_mod.find_collection(cred, args.to)
        if not season:
            print(f"❌ 没有叫「{args.to}」的合集，先建一个")
            return 1
        import requests as _rq

        s = _rq.Session()
        s.headers.update({"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com/"})
        try:
            info = s.get(f"https://api.bilibili.com/x/web-interface/view?bvid={args.add}",
                         timeout=15).json()
            aid = int(info["data"]["aid"])
        except Exception as e:  # noqa: BLE001
            print(f"❌ 解析稿件失败: {e}")
            return 1
        cid = coll_mod.get_cid(cred, aid)
        ok = coll_mod.add_video(cred, int(season["id"]), aid, cid,
                                info["data"]["title"])
        print("✅ 已加入合集" if ok else "❌ 加入失败")
        return 0 if ok else 1

    items = coll_mod.list_collections(cred)
    if not items:
        print("账号下还没有合集。建一个：")
        print('  yt2bili collections --create "战锤" --cover F:\\yt2bili\\cover.jpg')
        return 0
    print(f"共 {len(items)} 个合集：")
    for c in items:
        state = "审核中" if c.get("state") == -6 else "正常"
        print(f"  id={c['id']:<10} 《{c['title']}》  {state}  "
              f"{c['ep_count']} 个视频  小节id={c['section_id']}")
    return 0


def cmd_smart(args) -> int:
    """智能采集：自然语言描述需求 -> 视频列表 -> 确认后入队。"""
    from yt2bili import sources as src_mod
    from yt2bili.filters import ContentFilter
    from yt2bili.intent import parse_intent
    from yt2bili.llm import LLMRefiner

    cfg = _cfg(args)
    log.setup(cfg.logdir)
    state = StateStore(cfg.db_path)
    known = state.known_video_ids()

    llm = LLMRefiner.from_config(cfg)
    intent = parse_intent(args.text, llm=llm)

    print("\n" + "=" * 70)
    print("需求解析")
    print("=" * 70)
    print(f"原话：{intent.source}")
    print(intent.describe())

    if not intent.search_query:
        print("\n❌ 没能理解出要找什么，换个说法试试（例如「最近一周播放量过万的 XX 视频」）")
        state.close()
        return 1

    proxy = f"http://{cfg.get('proxy.host','127.0.0.1')}:{cfg.get('proxy.port',7890)}"
    filt = ContentFilter.from_config(cfg)
    cfg_kw = intent.as_keyword_cfg(pool=int(args.pool or 0) or max(intent.limit * 6, 60))
    # 有时间窗就按上传日期排（服务端），再在客户端精确过滤；
    # 没时间窗才按播放量排序（两者在 YouTube 上互斥）
    cfg_kw["sort"] = "date" if intent.max_age_days else "views"

    print(f"\n🔎 检索：{cfg_kw['query']}   候选池 {cfg_kw['candidate_pool']}")
    print("⏳ 抓取中…（要拉每个候选的上传日期，会慢一点）\n")
    items = src_mod.discover_keywords(cfg_kw, proxy, known, filt=filt)

    if not items:
        print("❌ 没找到符合条件的视频。可以放宽条件再试：")
        print("   · 减少时间窗（10 天 -> 30 天）")
        print("   · 降低播放量门槛")
        print("   · 换个检索词（英文通常更准）")
        state.close()
        return 1

    print("=" * 70)
    print(f"找到 {len(items)} 条")
    print("=" * 70)
    for i, it in enumerate(items, 1):
        age = _age_text(it.published)
        dur = f"{it.duration // 60}:{it.duration % 60:02d}" if it.duration else "--:--"
        print(f"{i:2}. [{it.views:>9,} 播放 | {age:>7} | {dur}] {it.title[:56]}")
        print(f"    {it.channel_name}  {it.url}")
    print()

    if args.dry_run:
        print("（--dry-run：只是预览，没有加进队列）")
        state.close()
        return 0

    if not args.yes:
        try:
            answer = input(f"确认把这 {len(items)} 条加进采集队列？[y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n已取消")
            state.close()
            return 0
        if answer not in ("y", "yes", "是", "确认"):
            print("已取消，没有加进队列")
            state.close()
            return 0

    added = 0
    for it in items:
        state.upsert_video(
            it.video_id, status="discovered",
            channel_id=it.channel_id or "",
            channel_name=it.channel_name or "",
            title=it.title, url=it.url,
            meta={"discovered_by": f"智能采集:{intent.source}"},
        )
        known.add(it.video_id)
        added += 1
    state.close()
    print(f"✅ 已把 {added} 条加进队列（状态 discovered）。")
    print("   跑 `yt2bili run` 就会开始下载 → 本地化 → 投稿。")
    print("   或者直接 `yt2bili daemon`，守护进程会自动处理。")
    return 0


def _age_text(published: str) -> str:
    """YYYYMMDD -> 「N 天前」。"""
    from yt2bili.sources import _days_ago

    if not published:
        return "?"
    age = _days_ago(published)
    if age is None:
        return "?"
    if age == 0:
        return "今天"
    return f"{age} 天前"


def cmd_sources(args) -> int:
    """预览各个源会抓到什么（不投稿）。"""
    from yt2bili import sources as src_mod
    from yt2bili.filters import ContentFilter
    from yt2bili.state import StateStore

    cfg = _cfg(args)
    log.setup(cfg.logdir)
    state = StateStore(cfg.db_path)
    known = state.known_video_ids()
    state.close()
    proxy = f"http://{cfg.get('proxy.host','127.0.0.1')}:{cfg.get('proxy.port',7890)}"

    # 预览要和实际抓取用同一套规避规则，否则预览出来的会被真跑时拦掉
    filt = ContentFilter.from_config(cfg)
    print(f"\n规避规则：{filt.summary()}")

    print(f"\n=== 频道源（{len(cfg.channels)} 个）===")
    for ch in cfg.channels:
        flag = "启用" if ch.get("enabled", True) else "停用"
        print(f"  [{flag}] {ch.get('name')}  id={ch.get('id')}  "
              f"max={ch.get('max_items',3)}")
        if not ch.get("enabled", True) or not args.fetch:
            continue
        try:
            cid, items = src_mod.discover(ch, proxy, known,
                                          limit=int(ch.get("max_items", 3)), filt=filt)
            for it in items:
                print(f"      · {it.title[:56]}  {it.url}")
            if not items:
                print("      （没有新视频）")
        except Exception as e:  # noqa: BLE001
            print(f"      失败: {e}")

    kws = cfg.get("sources.keywords", []) or []
    print(f"\n=== 关键词源（{len(kws)} 个）===")
    for kw in kws:
        flag = "启用" if kw.get("enabled", True) else "停用"
        print(f"  [{flag}] 「{kw.get('query')}」  窗口={kw.get('window','month')}  "
              f"取={kw.get('limit',3)}  min_views={kw.get('min_views',0)}  "
              f"max_age={kw.get('max_age_days',0)}天")
        if not kw.get("enabled", True) or not args.fetch:
            continue
        try:
            items = src_mod.discover_keywords(kw, proxy, known, filt=filt)
            for it in items:
                who = it.channel_name or "?"
                print(f"      · [{it.published}] {it.title[:44]}  by {who[:18]}  {it.url}")
            if not items:
                print("      （没有匹配的）")
        except Exception as e:  # noqa: BLE001
            print(f"      失败: {e}")
    print()
    return 0


def cmd_health(args) -> int:
    """体检：代理 / 登录 / 模型 / 磁盘 / 心跳。"""
    from yt2bili import upload
    from yt2bili.proxy import ProxyManager
    from yt2bili.runtime import ml_status
    from yt2bili.state import StateStore

    cfg = _cfg(args)
    log.setup(cfg.logdir)
    ok = True

    print("\n环境体检")
    print("─" * 56)

    pm = ProxyManager(cfg)
    running = pm.port_open()
    print(f"  {'✅' if running else '❌'} 代理 {pm.proxy_url}  "
          f"{'运行中 ' + str(pm.current_node()) if running else '未运行'}")
    ok = ok and running

    cred = upload.load_credential(cfg.get("upload.credential_file"))
    logged = False
    if cred:
        try:
            logged = upload.check_login(cred)
        except Exception:  # noqa: BLE001
            logged = False
    print(f"  {'✅' if logged else '❌'} B站登录  "
          f"{'已登录 ' + cred.uname if logged and cred else '未登录'}")
    ok = ok and logged

    ml = ml_status()
    print(f"  {'✅' if ml['ok'] else '❌'} 本地化依赖  {ml['detail']}")
    ok = ok and ml["ok"]

    import shutil
    free = shutil.disk_usage(cfg.workdir).free / 1024 ** 3
    print(f"  {'✅' if free > 5 else '❌'} 磁盘  剩余 {free:.1f} GB")
    ok = ok and free > 5

    hb = Path(cfg.logdir) / "heartbeat.json"
    if hb.exists():
        try:
            data = json.loads(hb.read_text(encoding="utf-8"))
            age = time.time() - data.get("updated_at", 0)
            fresh = age < max(300, data.get("interval_sec", 30) * 60 * 2)
            print(f"  {'✅' if fresh else '⚠️ '} 守护进程  状态={data.get('state')}  "
                  f"轮次={data.get('cycles')}  {age:.0f} 秒前更新")
        except Exception as e:  # noqa: BLE001
            print(f"  ⚠️  守护进程  心跳文件读不出来: {e}")
    else:
        print("  ⚠️  守护进程  没在跑（没有心跳文件）")

    st = StateStore(cfg.db_path)
    counts: dict = {}
    for v in st.list_videos():
        counts[v.status] = counts.get(v.status, 0) + 1
    st.close()
    print(f"  ℹ️  稿件库  " + (", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "空"))
    print("─" * 56)
    print("全部正常" if ok else "有异常项，看上面标 ❌ 的")
    return 0 if ok else 1


def cmd_login(args) -> int:
    cfg = _cfg(args)
    log.setup(cfg.logdir)
    cred = upload.load_credential(cfg.get("upload.credential_file"))
    if cred and upload.check_login(cred) and not args.force:
        print(f"已登录：{cred.uname or cred.dede_user_id}")
        return 0
    upload.qr_login(cfg.get("upload.credential_file"))
    return 0


def cmd_pause(args) -> int:
    """请求暂停守护进程。

    暂停不是停止：进程还活着，只是不再接新活了。
    正在处理的那条视频会做完（已经下好的几 GB 不能白扔），
    之后队列原地不动，等着 resume。
    """
    cfg = _cfg(args)
    pf = Path(cfg.logdir) / "daemon.pause"
    try:
        pf.parent.mkdir(parents=True, exist_ok=True)
        pf.write_text("pause", encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print(f"写暂停标记失败: {e}")
        return 1
    print(f"已请求暂停（标记: {pf}）")
    print("正在处理的那条会做完，之后不再接新活")
    return 0


def cmd_resume(args) -> int:
    """恢复守护进程处理。"""
    cfg = _cfg(args)
    pf = Path(cfg.logdir) / "daemon.pause"
    try:
        if pf.exists():
            pf.unlink()
    except Exception as e:  # noqa: BLE001
        print(f"删暂停标记失败: {e}")
        return 1
    print("已恢复，守护进程会在 20 秒内继续处理队列")
    return 0


def cmd_status(args) -> int:
    cfg = _cfg(args)
    log.setup(cfg.logdir)
    state = StateStore(cfg.db_path)
    rows = state.list_videos()
    if not rows:
        print("暂无记录")
        return 0
    by_status: dict[str, int] = {}
    for r in rows:
        by_status[r.status] = by_status.get(r.status, 0) + 1
    print("状态统计: " + ", ".join(f"{k}={v}" for k, v in sorted(by_status.items())))
    print()
    print(f"{'video_id':<14}{'status':<12}{'bvid':<14}  标题")
    for r in rows[-args.limit:]:
        print(f"{r.video_id:<14}{r.status:<12}{(r.bvid or '-'):<14}  {(r.title or '')[:40]}")
    state.close()
    return 0


def cmd_tids(args) -> int:
    for item in upload.fetch_tids():
        print(f"{item.get('tid'):>6}  {item.get('name')}")
    return 0


def cmd_proxy(args) -> int:
    cfg = _cfg(args)
    log.setup(cfg.logdir)
    pm = ProxyManager(cfg)
    pm.ensure_running()
    print(f"代理: {pm.proxy_url}  控制器: {pm.controller}")
    print(f"当前节点: {pm.current_node()}")
    if args.sweep:
        url = args.video or "https://www.youtube.com/watch?v=aqz-KE-bpKQ"
        found = pm.sweep_for_ytdlp(url)
        if found:
            print(f"可用节点: {found}")
            return 0
        print("没有节点能跑通 yt-dlp")
        return 1
    pm.select_node(cfg.get("proxy.preferred_nodes") or [])
    print(f"已选择节点: {pm.current_node()}")
    return 0


def cmd_doctor(args) -> int:
    cfg = _cfg(args)
    log.setup(cfg.logdir)
    ok = True

    def check(label: str, fn) -> bool:
        nonlocal ok
        try:
            r = fn()
            print(f"  ✅ {label}: {r}")
            return True
        except Exception as e:  # noqa: BLE001
            print(f"  ❌ {label}: {e}")
            ok = False
            return False

    print("环境自检")
    print("─" * 50)

    import shutil
    import subprocess

    from .download import yt_dlp_cmd

    check("ffmpeg", lambda: subprocess.run(
        [str(Path(cfg.get("download.ffmpeg_dir")) / "ffmpeg.exe"), "-version"],
        capture_output=True, text=True, timeout=20).stdout.splitlines()[0])
    check("yt-dlp", lambda: subprocess.run(
        yt_dlp_cmd() + ["--version"],
        capture_output=True, text=True, timeout=60).stdout.strip() or "已安装")
    check("bilibili-api", lambda: __import__("bilibili_api") and "已安装")

    def _bili():
        import requests

        r = requests.get(
            "https://api.bilibili.com/x/web-interface/nav",
            headers={"User-Agent": upload.UA},
            timeout=10,
        )
        # 裸 UA 会被风控打成 412，所以这里必须带完整 UA
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        return f"HTTP {r.status_code} nav 正常"

    check("bilibili 可达", _bili)

    def _proxy():
        pm = ProxyManager(cfg)
        pm.ensure_running()
        return f"{pm.proxy_url} (节点: {pm.current_node()})"

    check("代理", _proxy)

    def _yt():
        pm = ProxyManager(cfg)
        pm.ensure_running()
        okp, info = ytdlp_probe("https://www.youtube.com/watch?v=aqz-KE-bpKQ", pm.proxy_url)
        return info if okp else f"不可用: {info}"

    check("yt-dlp 抓取", _yt)

    def _model():
        from huggingface_hub import snapshot_download

        try:
            p = Path(snapshot_download(cfg.get("localize.model"), local_files_only=True))
        except Exception:
            # snapshot 完整性校验可能因为缺 README 之类的小文件而失败，
            # 直接去缓存目录里找权重文件更靠谱
            repo = cfg.get("localize.model").replace("/", "--")
            base = Path.home() / ".cache/huggingface/hub" / f"models--{repo}"
            snaps = sorted(base.glob("snapshots/*"))
            if not snaps:
                raise RuntimeError("本地没有缓存该模型")
            p = snaps[-1]
        weights = list(p.glob("*.safetensors")) + list(p.glob("*.bin"))
        if not weights:
            raise RuntimeError(f"{p} 下没有找到模型权重")
        total = sum(f.stat().st_size for f in weights)
        return f"{weights[0].name} ({total/1024/1024:.0f} MB)"

    check("Whisper 模型", _model)

    cred = upload.load_credential(cfg.get("upload.credential_file"))
    print(f"  {'✅' if cred else '⚠️ '} B站登录: {'已凭据' if cred else '未登录（run 时会扫码）'}")

    print("─" * 50)
    print("全部通过" if ok else "存在未通过项")
    return 0 if ok else 1


def cmd_clean(args) -> int:
    cfg = _cfg(args)
    log.setup(cfg.logdir)
    state = StateStore(cfg.db_path)
    from . import cleanup

    removed = []
    for r in state.list_videos():
        if r.status not in ("uploaded", "cleaned"):
            continue
        wd = Path(cfg.workdir) / r.video_id
        files = {k: v for k, v in (r.files or {}).items() if v}
        removed += cleanup.cleanup_item(wd, files, cfg)
    state.close()
    print(f"清理了 {len(removed)} 个文件")
    for p in removed:
        print(f"  {p}")
    return 0


def cmd_watch(args) -> int:
    """定时循环：每 N 分钟跑一次。"""
    cfg = _cfg(args)
    log.setup(cfg.logdir)
    state = StateStore(cfg.db_path)
    pipe = Pipeline(cfg, state, interactive=True)
    while True:
        try:
            stats = pipe.run(limit=args.limit)
            log.info("本轮: 新发现 %d，成功 %d，失败 %d",
                     stats["discovered"], stats["processed"], stats["failed"])
        except Exception as e:  # noqa: BLE001
            log.error("本轮运行出错: %s", e)
        time.sleep(args.interval * 60)
    return 0


# ── 参数 ──────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    # 子解析器共用的一组参数。
    # 注意：这里用 SUPPRESS 做默认值 —— 否则子解析器的 None 会把主解析器
    # 已经收到的 -c/--set 覆盖掉（`yt2bili -c X daemon` 就会用错配置）。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-c", "--config", default=argparse.SUPPRESS,
                        help="配置文件路径")
    common.add_argument("--set", action="append", default=argparse.SUPPRESS,
                        metavar="KEY=VALUE",
                        help="临时覆盖配置项，可重复，如 --set upload.tid=188")

    p = argparse.ArgumentParser(
        prog="yt2bili",
        description="YouTube → 本地化 → B站投稿 → 清理 一体化流水线",
    )
    # 主解析器给真实默认值（子解析器不传时保持 None）
    p.add_argument("-c", "--config", default=None, help="配置文件路径")
    p.add_argument("--set", action="append", default=None, metavar="KEY=VALUE",
                   help="临时覆盖配置项，可重复，如 --set upload.tid=188")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("run", parents=[common], help="全流程：发现新视频并处理投稿")
    sp.add_argument("--limit", type=int, help="本次最多处理几条")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("discover", parents=[common], help="只从订阅频道发现新视频")
    sp.set_defaults(func=cmd_discover)

    sp = sub.add_parser("process", parents=[common], help="处理指定视频（video_id）")
    sp.add_argument("video_id")
    sp.add_argument("--resub", action="store_true", help="只重做字幕（复用转写缓存）")
    sp.add_argument("--force", action="store_true", help="忽略规避规则（黑名单里的也照做）")
    sp.set_defaults(func=cmd_process)

    sp = sub.add_parser("process-url", parents=[common], help="直接处理一个 YouTube 链接")
    sp.add_argument("url")
    sp.add_argument("--channel", default="手动", help="标记来源频道名")
    sp.add_argument("--force", action="store_true",
                    help="已处理过也强制重新投稿；也会忽略规避规则")
    sp.add_argument("--resub", action="store_true", help="只重做字幕（复用转写缓存）")
    sp.set_defaults(func=cmd_process_url)

    sp = sub.add_parser("subtitle", parents=[common],
                        help="只重做字幕并补传到已投稿的稿件")
    sp.add_argument("video_id")
    sp.set_defaults(func=cmd_subtitle)

    sp = sub.add_parser("subtitle-retry", parents=[common],
                        help="批量补传「字幕没挂上」的已投稿件（读 work/*/subtitle.json）")
    sp.add_argument("--dry-run", action="store_true", help="只列出待补传的，不上传")
    sp.add_argument("--limit", type=int, default=0, help="本次最多处理几条（0=全部）")
    sp.add_argument("--cleanup", action="store_true",
                    help="补传成功后删除该工作目录（字幕文件不再需要保留）")
    sp.set_defaults(func=cmd_subtitle_retry)

    sp = sub.add_parser("login", parents=[common], help="B站扫码登录")
    sp.add_argument("--force", action="store_true", help="强制重新扫码")
    sp.set_defaults(func=cmd_login)

    sp = sub.add_parser("status", parents=[common], help="查看处理状态")
    sp.add_argument("--limit", type=int, default=20)
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("plan", parents=[common],
                        help="查看今天的投稿名单（每天 04:00 定，投不出去的当场作废）")
    sp.set_defaults(func=cmd_plan)

    sp = sub.add_parser("pause", parents=[common],
                        help="暂停守护进程（不退出，只是不再接新活）")
    sp.set_defaults(func=cmd_pause)

    sp = sub.add_parser("resume", parents=[common], help="恢复守护进程处理")
    sp.set_defaults(func=cmd_resume)

    sp = sub.add_parser("tids", parents=[common], help="列出 B站分区")
    sp.set_defaults(func=cmd_tids)

    sp = sub.add_parser("proxy", parents=[common], help="代理管理")
    sp.add_argument("--sweep", action="store_true", help="扫描能跑通 yt-dlp 的节点")
    sp.add_argument("--video", help="探针视频 URL")
    sp.set_defaults(func=cmd_proxy)

    sp = sub.add_parser("doctor", parents=[common], help="环境自检")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("clean", parents=[common], help="清理已投稿视频的本地文件")
    sp.set_defaults(func=cmd_clean)

    sp = sub.add_parser("watch", parents=[common], help="定时循环执行")
    sp.add_argument("--interval", type=int, default=30, help="间隔分钟数")
    sp.add_argument("--limit", type=int, help="每轮最多处理几条")
    sp.set_defaults(func=cmd_watch)

    sp = sub.add_parser("ui", parents=[common], help="启动本地 Web 控制台")
    sp.add_argument("--host", default="127.0.0.1", help="监听地址（默认只监听本机）")
    sp.add_argument("--port", type=int, default=8765, help="端口")
    sp.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    sp.set_defaults(func=cmd_ui)

    sp = sub.add_parser("daemon", parents=[common],
                        help="常驻守护进程：定时发现 + 处理 + 自愈（无人值守用这个）")
    sp.add_argument("--interval", type=int, default=None,
                    help="每轮间隔分钟数（默认读配置 daemon.interval）")
    sp.add_argument("--limit", type=int, help="每轮最多处理几条")
    sp.add_argument("--workers", type=int, help="并行处理几个视频（默认读配置 daemon.workers）")
    sp.add_argument("--max-hours", type=float, help="连续运行多少小时后自动退出")
    sp.add_argument("--once", action="store_true", help="只跑一轮就退出")
    sp.add_argument("--min-free-gb", type=float, default=5.0, help="磁盘剩余低于这个值就跳过")
    sp.set_defaults(func=cmd_daemon)

    sp = sub.add_parser("sources", parents=[common], help="预览各源会抓到什么")
    sp.add_argument("--fetch", action="store_true", help="真的去抓一遍（会消耗代理流量）")
    sp.set_defaults(func=cmd_sources)

    sp = sub.add_parser("collections", parents=[common], help="合集管理：列出 / 创建 / 加稿件")
    sp.add_argument("--create", help="新建合集的名字")
    sp.add_argument("--desc", help="合集简介")
    sp.add_argument("--cover", help="合集封面图片路径")
    sp.add_argument("--add", help="要加进合集的稿件 bvid")
    sp.add_argument("--to", help="目标合集名字（配合 --add）")
    sp.set_defaults(func=cmd_collections)

    sp = sub.add_parser("smart", parents=[common],
                        help="智能采集：用自然语言描述需求，先出列表，确认后入队")
    sp.add_argument("text", help="需求描述，例如「10天内播放量过1K的高达视频，上限20个」")
    sp.add_argument("--dry-run", action="store_true", help="只预览列表，不入队")
    sp.add_argument("--yes", action="store_true", help="跳过确认，直接入队")
    sp.add_argument("--pool", type=int, help="候选池大小（默认按上限自动放大）")
    sp.set_defaults(func=cmd_smart)

    sp = sub.add_parser("health", parents=[common], help="体检：代理/登录/模型/磁盘/心跳")
    sp.set_defaults(func=cmd_health)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n已中断")
        return 130


if __name__ == "__main__":
    sys.exit(main())
