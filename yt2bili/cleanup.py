"""清理：投稿成功后清掉本地中间文件。"""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from .log import get

log = get()


def cleanup_item(
    workdir: str | Path,
    files: dict,
    cfg,
    *,
    manifest_path: str | Path | None = None,
    record: dict | None = None,
) -> list[str]:
    """按配置删除本地文件，返回被删除的路径列表。"""
    workdir = Path(workdir)
    removed: list[str] = []

    if not cfg.get("cleanup.enabled", True):
        log.info("清理已关闭（cleanup.enabled=false），保留本地文件")
        return removed

    def kill(p: Path | None, label: str):
        if not p:
            return
        p = Path(p)
        if not p.exists():
            return
        try:
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
            removed.append(str(p))
            log.info("已删除 %s: %s", label, p.name)
        except Exception as e:  # noqa: BLE001
            log.warning("删除失败 %s: %s", p, e)

    if cfg.get("cleanup.delete_video", True):
        kill(files.get("video"), "视频")
        # 转码后的那个（通常最大，2~4GB）也得删。
        # 以前漏了它：正常路径工作目录整个被删所以看不出来，
        # 但「字幕没挂上、保留工作目录」那条路会把它一直留着 ——
        # 实测一条就占 2GB。
        kill(files.get("upload_video"), "转码视频")
    if cfg.get("cleanup.delete_audio", True):
        kill(files.get("audio"), "音频")
    keep = bool(files.get("workdir_keep"))
    if cfg.get("cleanup.delete_subtitle", True) and not keep:
        # 保留工作目录是为了稍后重传字幕，字幕文件本身必须留着
        kill(files.get("srt"), "字幕")
        kill(files.get("subtitle_json"), "字幕JSON")
    if cfg.get("cleanup.delete_cover", True):
        kill(files.get("cover"), "封面")
    if cfg.get("cleanup.delete_cover", True):
        kill(files.get("thumb"), "缩略图")
    if cfg.get("cleanup.delete_video", True):
        kill(files.get("info_json"), "元数据")

    if cfg.get("cleanup.delete_workdir", True) and workdir.exists():
        if files.get("workdir_keep"):
            log.info("保留工作目录（字幕未上传成功，需要重试）: %s", workdir)
        else:
            try:
                shutil.rmtree(workdir)
                removed.append(str(workdir))
                log.info("已删除工作目录: %s", workdir)
            except Exception as e:  # noqa: BLE001
                log.warning("删除工作目录失败 %s: %s", workdir, e)

    if cfg.get("cleanup.keep_manifest", True) and manifest_path and record:
        append_manifest(manifest_path, record)

    return removed


def purge_workdir(workdir: str | Path, cfg=None) -> bool:
    """把整个工作目录删掉 —— 用于「这条视频不会再投了」的场景。

    ⚠ 为什么需要它（2026-10-25）：
    有些跳过路径**根本不调** `cleanup_item`（候选过期、中断后被判语言白名单…），
    于是工作目录里的下载文件就一直占着磁盘。
    实测两条被跳过的视频白占了 2.7GB。

    尊重 `cleanup.delete_workdir` 的设置：用户说「别删」就不删。
    """
    if cfg is not None and not cfg.get("cleanup.delete_workdir", True):
        log.info("保留工作目录（cleanup.delete_workdir=false）: %s", workdir)
        return False
    p = Path(workdir)
    if not p.exists():
        return False
    try:
        shutil.rmtree(p)
        log.info("已删除工作目录（这条不会再投）: %s", p)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("删除工作目录失败 %s: %s", p, e)
        return False


def append_manifest(path: str | Path, record: dict,
                    log_path: str | Path | None = None) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    record = dict(record)
    record.setdefault("published_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    log.info("已记录投稿: %s -> %s", record.get("title", "")[:30], record.get("bvid", ""))
    # 投递日志的位置**跟着 manifest 走**（同级 logs/ 目录）。
    # ⚠️ 不能读全局配置里的固定路径 —— 单测用的也是同一个 config.yaml，
    #    那样单测会把假的记录写进真实的投递日志。
    if log_path is None:
        log_path = p.parent / "logs" / "delivery.log"
    append_delivery_log(record, log_path)


def append_delivery_log(record: dict, path: str | Path | None = None) -> None:
    """写一条人读的投递日志。

    published.jsonl 是给程序看的（一行一个 JSON），
    投递日志是给人看的：栏目、原视频链接、原标题、翻译标题、投递时间。
    """
    p = Path(path) if path else Path("D:/yt2bili/logs/delivery.log")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        sec = str(record.get("section") or "").strip() or "-"
        title_zh = str(record.get("title_zh") or record.get("title") or "")
        title_orig = str(record.get("title_orig") or "")
        views = int(record.get("source_views") or 0)
        channel = str(record.get("source_channel") or record.get("channel") or "")
        line = (
            f"{record.get('published_at', '')} | 栏目={sec} | {record.get('bvid', '')}"
            f" | 原标题: {title_orig}"
            f" | 译标题: {title_zh}"
            f" | 频道: {channel}"
            f" | 播放: {views:,}"
            f" | {record.get('source_url', '')}"
            f" | {record.get('url', '')}"
        )
        with p.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as e:  # noqa: BLE001
        log.warning("写投递日志失败（不影响）: %s", e)


def workdir_for(root: str | Path, video_id: str) -> Path:
    d = Path(root) / video_id
    d.mkdir(parents=True, exist_ok=True)
    return d
