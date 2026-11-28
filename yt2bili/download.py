"""下载与转码。

B站只接受 H.264 + AAC，YouTube 现在大量分发 AV1 + Opus，
所以下载完必须转一次码，否则投稿会被拒。
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .log import get

log = get()

_YTDLP_CMD: list[str] | None = None


def _kill_tree(pid: int) -> None:
    """把一个进程**连它的子孙**一起杀掉。

    Windows 上必须用 taskkill /T —— 普通的 kill 只杀直接子进程，
    它的孙子（比如 yt-dlp 再拉起来的 python）会变成孤儿继续挂着。
    """
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=30)
            return
        except Exception:  # noqa: BLE001
            pass
    try:
        os.kill(pid, signal.SIGKILL)
    except Exception:  # noqa: BLE001
        pass


def run_cmd(cmd: list[str], timeout: int | None = None,
            cwd: str | None = None) -> subprocess.CompletedProcess:
    """跑子进程，带超时；超了就连子孙一起杀。

    ⚠️ 为什么不用 `subprocess.run(capture_output=True, timeout=...)`：
    超时只会杀**直接子进程**，而孙子进程仍然持有 stdout 管道，
    communicate() 就永远等不到 EOF —— 整个父进程被挂死。
    2026-10-25 实测：一个视频在 CDN 上卡住，守护进程被拖死 32 分钟，
    心跳停更、队列全停。

    所以这里：输出重定向到临时文件（不继承管道）+ 超时用 taskkill /T 杀整棵树。
    """
    out_f = tempfile.NamedTemporaryFile(prefix="yt2bili_out_", suffix=".log",
                                        delete=False)
    err_f = tempfile.NamedTemporaryFile(prefix="yt2bili_err_", suffix=".log",
                                        delete=False)
    try:
        proc = subprocess.Popen(cmd, stdout=out_f, stderr=err_f, cwd=cwd)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            log.error("子进程超时（%s 秒），连子孙一起杀: %s",
                      timeout, " ".join(cmd[:3]))
            _kill_tree(proc.pid)
            try:
                proc.wait(timeout=20)
            except Exception:  # noqa: BLE001
                pass
            raise
        out_f.flush()
        err_f.flush()
        out = Path(out_f.name).read_bytes().decode("utf-8", errors="replace")
        err = Path(err_f.name).read_bytes().decode("utf-8", errors="replace")
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    finally:
        for f in (out_f, err_f):
            try:
                f.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                os.unlink(f.name)
            except Exception:  # noqa: BLE001
                pass


def yt_dlp_cmd() -> list[str]:
    """返回调用 yt-dlp 的命令前缀。

    打包成 exe 后 sys.executable 指向自己，不能用 `-m yt_dlp`；
    得找一个装了 yt_dlp 的外部 python，或者直接用 PATH 上的 yt-dlp。
    """
    global _YTDLP_CMD
    if _YTDLP_CMD is not None:
        return list(_YTDLP_CMD)

    from .runtime import python_with

    py = python_with("yt_dlp")
    if py and py != sys.executable:
        _YTDLP_CMD = [py, "-m", "yt_dlp"]
    else:
        from shutil import which

        exe = which("yt-dlp")
        _YTDLP_CMD = [exe] if exe else [sys.executable, "-m", "yt_dlp"]
    return list(_YTDLP_CMD)


def ytdlp_probe(video_url: str, proxy: str | None = None) -> tuple[bool, str]:
    """用 yt-dlp 探针测试当前节点能否真正取到视频元数据。

    仅能连通 generate_204 不够——出口 IP 常被 YouTube 判为机器人。
    """
    cmd = yt_dlp_cmd() + [
        "--no-warnings", "--skip-download", "--socket-timeout", "15",
        "--print", "%(title)s|%(duration)s",
    ]
    if proxy:
        cmd += ["--proxy", proxy]
    cmd.append(video_url)
    try:
        r = run_cmd(cmd, timeout=90)
        out = [l for l in (r.stdout or "").splitlines() if l.strip()]
        if out and "|" in out[-1]:
            return True, out[-1][:100]
        err = [l for l in (r.stderr or "").splitlines() if l.strip()]
        msg = err[-1][:120] if err else "empty output"
        if "Sign in to confirm" in msg or "bot" in msg.lower():
            msg = "BOT-CHECK"
        return False, msg
    except subprocess.TimeoutExpired:
        return False, "timeout"
    except FileNotFoundError:
        return False, "yt-dlp not found"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def _sanitize(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name[:120] or "video"


def probe_metadata(video_url: str, proxy: str | None = None) -> dict:
    """只取元数据、不下载。

    用来在真正下载之前先知道这条视频的创作者是谁 ——
    规避规则（创作者黑名单）要在下 67MB 之前就拦下来。
    """
    cmd = yt_dlp_cmd() + ["--skip-download", "--no-warnings", "--dump-json"]
    if proxy:
        cmd += ["--proxy", proxy]
    cmd.append(video_url)
    try:
        r = run_cmd(cmd, timeout=120)
    except Exception as e:  # noqa: BLE001
        log.warning("取元数据失败: %s", e)
        return {}
    if r.returncode != 0:
        tail = (r.stderr or "").strip().splitlines()[-1:] or [""]
        log.warning("取元数据失败 (code=%s): %s", r.returncode, tail[0][:120])
        return {}
    try:
        data = json.loads(r.stdout or "{}")
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def download(
    video_url: str,
    outdir: str | Path,
    *,
    ffmpeg_dir: str | None = None,
    fmt: str | None = None,
    proxy: str | None = None,
    cookies_from_browser: str | None = None,
    cookies_file: str | None = None,
    timeout: int = 1800,
) -> dict:
    """下载视频。返回 {'video': Path, 'meta': dict}。"""
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    cmd = yt_dlp_cmd() + ["--no-warnings", "--newline", "--no-part"]
    # 卡住的网络连接要有兜底：否则节点在 CDN 上挂死，守护进程也跟着挂死
    cmd += ["--socket-timeout", "30", "--retries", "5"]
    if proxy:
        cmd += ["--proxy", proxy]
    if ffmpeg_dir:
        cmd += ["--ffmpeg-location", str(ffmpeg_dir)]
    if cookies_file:
        cmd += ["--cookies", str(cookies_file)]
    if cookies_from_browser:
        cmd += ["--cookies-from-browser", cookies_from_browser]
    cmd += ["-f", fmt or "bv*[height<=1080]+ba/b[height<=1080]/best"]
    cmd += ["--merge-output-format", "mp4"]
    cmd += ["--write-info-json", "--write-thumbnail", "--convert-thumbnails", "jpg"]
    cmd += ["-o", str(outdir / "%(id)s.%(ext)s")]
    cmd.append(video_url)

    log.info("下载: %s", video_url)
    # 卡死要有兜底：节点在 CDN 上挂死时（2026-10-25 实测挂了 32 分钟），
    # 没有超时就会把整个守护进程拖死。超时后连子孙一起杀，交给下一轮重试。
    proc = run_cmd(cmd, timeout=timeout)
    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or "").splitlines()[-8:])
        raise RuntimeError(f"yt-dlp 失败 (code={proc.returncode}):\n{tail}")

    meta_path = outdir / f"{_video_id(video_url)}.info.json"
    meta: dict = {}
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            meta = {}
    # ⚠ 立刻瘦身：info.json 里有 automatic_captions 这种 10MB 级的字段，
    #    原样返回会一路存进状态库（实测把 state.db 撑到 331MB）。
    from .metaslim import slim_meta

    meta = slim_meta(meta)

    videos = sorted(outdir.glob("*.mp4"))
    if not videos:
        videos = sorted(outdir.glob("*.webm")) + sorted(outdir.glob("*.mkv"))
    if not videos:
        raise RuntimeError(f"下载完成但没找到视频文件: {outdir}")

    video = max(videos, key=lambda p: p.stat().st_size)
    thumbs = sorted(outdir.glob("*.jpg"))
    return {
        "video": video,
        "meta": meta,
        "thumb": thumbs[0] if thumbs else None,
        "info_json": meta_path if meta_path.exists() else None,
    }


def _video_id(url: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/|/shorts/)([\w-]{6,})", url)
    return m.group(1) if m else "video"


def transcode(
    src: str | Path,
    dst: str | Path,
    *,
    ffmpeg: str | Path,
    encoder: str = "h264_nvenc",
    crf: int = 20,
    preset: str = "p5",
    audio_bitrate: str = "192k",
    pix_fmt: str = "yuv420p",
    max_height: int | None = None,
    copy_video: bool = False,
) -> Path:
    """转成 B站可收的 H.264 + AAC。

    copy_video=True 时视频流直接 copy（源已是 H.264 就没必要重编），
    只重编音频 —— 这是最省时间的一档。
    """
    src, dst = Path(src), Path(dst)
    cmd = [str(ffmpeg), "-y", "-i", str(src)]
    vf = None
    if max_height and not copy_video:
        # 只在超过上限时缩放：高度取 min(上限, 原高)，宽度自动（-2 = 偶数）
        # 注意：copy 视频流时不能加滤镜，否则 ffmpeg 直接报错
        vf = f"scale=-2:min({max_height}\\,ih)"
    if copy_video:
        cmd += ["-c:v", "copy"]
    elif encoder == "h264_nvenc":
        cmd += ["-c:v", "h264_nvenc", "-preset", preset, "-cq", str(crf), "-b:v", "0"]
    else:
        cmd += ["-c:v", "libx264", "-preset", preset, "-crf", str(crf)]
    if vf:
        cmd += ["-vf", vf]
    cmd += ["-c:a", "aac", "-b:a", audio_bitrate]
    if not copy_video:
        cmd += ["-pix_fmt", pix_fmt]
    # 先写临时文件，成功后再原子改名。
    # 直接往 dst 写的话，守护进程被杀后残留的 ffmpeg 会和新实例的 ffmpeg
    # 同时写同一个文件 —— 出来的 mp4 是坏的（H.264 NAL 全烂、AAC 解码
    # 错误率 99%），表现为「抽音频失败：Sample rate index 不匹配」，
    # 其实是文件被写坏了，不是音频参数有问题。
    tmp = dst.with_name(f"{dst.stem}.part{os.getpid()}{dst.suffix}")
    cmd += ["-movflags", "+faststart", str(tmp)]

    log.info("转码 -> %s (%s)", dst.name,
             "视频 copy + 音频重编" if copy_video else encoder)
    proc = run_cmd(cmd, timeout=1800)
    if proc.returncode != 0 or not tmp.exists():
        tail = "\n".join((proc.stderr or "").splitlines()[-10:])
        try:
            tmp.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"转码失败:\n{tail}")
    os.replace(tmp, dst)
    log.info("转码完成: %.1f MB", dst.stat().st_size / 1024 / 1024)
    return dst


def extract_audio(
    src: str | Path,
    dst: str | Path,
    *,
    ffmpeg: str | Path,
    sample_rate: int = 16000,
) -> Path:
    """抽出 16k 单声道 wav 供 Whisper 使用。"""
    src, dst = Path(src), Path(dst)
    # 同样先写临时文件再改名：半截的 wav 被 Whisper 读到会直接崩
    tmp = dst.with_name(f"{dst.stem}.part{os.getpid()}{dst.suffix}")
    cmd = [
        str(ffmpeg), "-y",
        # 容忍源文件里个别损坏的包（真实 YouTube 文件偶尔有），
        # 不然整条视频会因为一个坏包直接失败
        "-err_detect", "ignore_err",
        "-i", str(src),
        "-vn", "-ac", "1", "-ar", str(sample_rate), "-f", "wav", str(tmp),
    ]
    proc = run_cmd(cmd, timeout=900)
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 1024:
        tail = "\n".join((proc.stderr or "").splitlines()[-8:])
        try:
            tmp.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"抽音频失败:\n{tail}")
    os.replace(tmp, dst)
    return dst


def probe_duration(path: str | Path, ffprobe: str | Path | None = None) -> float:
    """探测媒体时长（秒）。失败返回 0。

    字幕不能超出视频长度（B站会整条拒收，code=79014），
    所以需要一个可信的视频时长来裁字幕。
    """
    fp = Path(ffprobe) if ffprobe else Path("ffprobe")
    cmd = [
        str(fp), "-v", "error", "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", str(path),
    ]
    try:
        proc = run_cmd(cmd, timeout=30)
    except Exception:  # noqa: BLE001
        return 0.0
    if proc.returncode != 0:
        return 0.0
    try:
        return float((proc.stdout or "").strip())
    except Exception:  # noqa: BLE001
        return 0.0


def probe_streams(path: str | Path, ffprobe: str | Path | None = None) -> dict:
    """探测视频/音频编码、分辨率。返回 {'video_codec','audio_codec','width','height'}。"""
    import json as _json

    fp = Path(ffprobe) if ffprobe else Path("ffprobe")
    cmd = [
        str(fp), "-v", "error", "-print_format", "json",
        "-show_streams", str(path),
    ]
    try:
        r = run_cmd(cmd, timeout=60)
        data = _json.loads(r.stdout or "{}")
    except Exception as e:  # noqa: BLE001
        log.debug("探测编码失败 %s: %s", path, e)
        return {}

    out: dict = {}
    for st in data.get("streams") or []:
        if st.get("codec_type") == "video" and "video_codec" not in out:
            out["video_codec"] = st.get("codec_name")
            out["width"] = st.get("width")
            out["height"] = st.get("height")
        elif st.get("codec_type") == "audio" and "audio_codec" not in out:
            out["audio_codec"] = st.get("codec_name")
    return out


def probe_transcode_need(
    src: str | Path,
    *,
    ffprobe: str | Path | None = None,
    max_height: int = 1080,
) -> dict:
    """判断视频/音频各自要不要动。

    已经是 H.264 + AAC 且分辨率不超限 → 两边都 copy（只换容器）
    视频已是 H.264 但音频是 Opus    → 视频 copy，只重编音频（省掉最贵的一步）
    视频不是 H.264                → 整个重编
    """
    info = probe_streams(src, ffprobe)
    vc = (info.get("video_codec") or "").lower()
    ac = (info.get("audio_codec") or "").lower()
    h = info.get("height") or 0

    video_ok = vc == "h264"
    audio_ok = ac == "aac"
    size_ok = not (max_height and h and h > max_height)

    reasons = []
    if not vc:
        reasons.append("探测不到视频编码")
    elif not video_ok:
        reasons.append(f"视频编码 {vc}（B站只收 H.264）")
    if ac and not audio_ok:
        reasons.append(f"音频编码 {ac}（B站只收 AAC）")
    if not size_ok:
        reasons.append(f"分辨率 {h}p 超过上限 {max_height}p")

    if video_ok and audio_ok and size_ok:
        mode = "copy"
    elif video_ok and size_ok:
        mode = "audio_only"
    else:
        mode = "full"

    return {
        "mode": mode,
        "video_codec": vc,
        "audio_codec": ac,
        "height": h,
        "reasons": reasons,
    }


def needs_transcode(src: str | Path, *, ffprobe: str | Path | None = None,
                    max_height: int = 1080) -> tuple[bool, str]:
    """（兼容旧接口）返回 (是否需要转码, 原因)。"""
    r = probe_transcode_need(src, ffprobe=ffprobe, max_height=max_height)
    if r["mode"] == "copy":
        return False, f"源已是 {r['video_codec'].upper()}/{r['audio_codec'].upper()} {r['height']}p，直接 remux"
    if r["mode"] == "audio_only":
        return True, "；".join(r["reasons"]) + "（视频可 copy，只重编音频）"
    return True, "；".join(r["reasons"]) or "需要转码"


def remux(src: str | Path, dst: str | Path, *, ffmpeg: str | Path) -> Path:
    """不重编码，只换容器（-c copy）。"""
    src, dst = Path(src), Path(dst)
    cmd = [
        str(ffmpeg), "-y", "-i", str(src),
        "-c", "copy", "-movflags", "+faststart", str(dst),
    ]
    log.info("免转码重封装 -> %s", dst.name)
    r = run_cmd(cmd, timeout=600)
    if r.returncode != 0 or not dst.exists():
        tail = "\n".join((r.stderr or "").splitlines()[-8:])
        raise RuntimeError(f"重封装失败:\n{tail}")
    log.info("重封装完成: %.1f MB", dst.stat().st_size / 1024 / 1024)
    return dst


def _crop_filter(width: int, height: int) -> str:
    """标准裁剪配方：先等比放大填满，再裁掉溢出部分。

    注意不能写 scale=W:-2:force_original_aspect_ratio=increase ——
    -2（自动高度）和 force_original_aspect_ratio 会互相冲突，
    ffmpeg 直接报 "Invalid argument"。
    """
    return (f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height}")


def cover_from_thumb(
    thumb: str | Path,
    dst: str | Path,
    *,
    ffmpeg: str | Path,
    ratio: str = "16:10",
    width: int = 1920,
) -> Path:
    """用 YouTube 官方缩略图做封面（比抽帧好看得多），裁成目标比例。"""
    thumb, dst = Path(thumb), Path(dst)
    vw, vh = 16, 10
    try:
        rw, rh = ratio.split(":")
        vw, vh = int(rw), int(rh)
    except Exception:  # noqa: BLE001
        pass

    cmd = [
        str(ffmpeg), "-y", "-i", str(thumb),
        "-vf", _crop_filter(width, int(width * vh / vw)),
        "-q:v", "3", str(dst),
    ]
    r = run_cmd(cmd, timeout=600)
    if r.returncode != 0 or not dst.exists():
        tail = "\n".join((r.stderr or "").splitlines()[-6:])
        raise RuntimeError(f"缩略图转封面失败:\n{tail}")
    return dst


def grab_cover(
    src: str | Path,
    dst: str | Path,
    *,
    ffmpeg: str | Path,
    at_second: float = 3.0,
    ratio: str = "16:10",
    width: int = 1920,
) -> Path:
    """抽一帧做封面，按 ratio 裁剪。"""
    src, dst = Path(src), Path(dst)
    vw, vh = (16, 10)
    try:
        rw, rh = ratio.split(":")
        vw, vh = int(rw), int(rh)
    except Exception:  # noqa: BLE001
        pass

    cmd = [
        str(ffmpeg), "-y", "-ss", str(at_second), "-i", str(src),
        "-vframes", "1",
        "-vf", _crop_filter(width, int(width * vh / vw)),
        "-q:v", "3", str(dst),
    ]
    proc = run_cmd(cmd, timeout=600)
    if proc.returncode != 0 or not dst.exists():
        # 退一步：不裁剪直接抽帧
        cmd = [str(ffmpeg), "-y", "-ss", str(at_second), "-i", str(src), "-vframes", "1", "-q:v", "3", str(dst)]
        proc = run_cmd(cmd, timeout=600)
        if proc.returncode != 0 or not dst.exists():
            tail = "\n".join((proc.stderr or "").splitlines()[-6:])
            raise RuntimeError(f"抽封面失败:\n{tail}")
    return dst
