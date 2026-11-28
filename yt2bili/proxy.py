"""代理管理：拉起独立 mihomo 实例、挑选可用节点、失败自动换节点。

为什么不复用 Clash Verge 主实例：它把 external-controller 关掉了（只剩命名管道），
脚本没法调度节点。本项目自己起一个实例，互不干扰。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .download import ytdlp_probe
from .log import get

log = get()

WINDOWS = os.name == "nt"

# 探针视频：YouTube 第一个视频，19 秒、稳定、体积小，用来判断节点是否真能下载
DEFAULT_PROBE_VIDEO = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


class ProxyManager:
    def __init__(self, cfg):
        self.cfg = cfg
        self.mode = cfg.get("proxy.mode", "managed")
        self.host = cfg.get("proxy.host", "127.0.0.1")
        self.port = int(cfg.get("proxy.port", 7890))
        self.controller = cfg.get("proxy.controller", "http://127.0.0.1:9099").rstrip("/")
        self.secret = cfg.get("proxy.secret", "yt2bili")
        self.mihomo_path = cfg.get("proxy.mihomo_path", r"E:\Clash Verge\verge-mihomo.exe")
        self.workdir = Path(cfg.get("proxy.workdir", "D:/yt2bili/proxy"))
        self._proc: subprocess.Popen | None = None

    # ── URL ───────────────────────────────────────────────────────
    @property
    def proxy_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    # ── 控制器 ────────────────────────────────────────────────────
    def _api(self, path: str, method: str = "GET", payload: dict | None = None, timeout: int = 20):
        req = urllib.request.Request(
            f"{self.controller}{path}",
            method=method,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Authorization": f"Bearer {self.secret}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", errors="replace")
        return json.loads(body) if body.strip() else {}

    def controller_alive(self) -> bool:
        try:
            self._api("/version", timeout=5)
            return True
        except Exception:  # noqa: BLE001
            return False

    def port_open(self) -> bool:
        try:
            with socket.create_connection((self.host, self.port), timeout=3):
                return True
        except OSError:
            return False

    # ── 生命周期 ──────────────────────────────────────────────────
    def ensure_running(self) -> None:
        """确保代理可用；managed 模式下必要时拉起 mihomo。"""
        if self.port_open():
            log.info("代理已在运行: %s", self.proxy_url)
            return
        if self.mode != "managed":
            raise RuntimeError(
                f"外部代理 {self.proxy_url} 不可用。请先启动它，或把 proxy.mode 改成 managed。"
            )
        self._start_mihomo()

    def _start_mihomo(self) -> None:
        exe = Path(self.mihomo_path)
        if not exe.exists():
            raise FileNotFoundError(f"找不到 mihomo: {exe}")
        cfgfile = self.workdir / "config.yaml"
        if not cfgfile.exists():
            raise FileNotFoundError(
                f"找不到代理配置 {cfgfile}，先运行 python proxy/build_standalone.py 生成。"
            )
        self.workdir.mkdir(parents=True, exist_ok=True)
        log.info("启动 mihomo: %s", exe)
        if WINDOWS:
            flags = 0
            kwargs = {"creationflags": flags}
        else:
            kwargs = {"start_new_session": True}
        self._proc = subprocess.Popen(
            [str(exe), "-d", str(self.workdir), "-f", str(cfgfile)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **kwargs,
        )
        for _ in range(40):
            time.sleep(0.5)
            if self.port_open() and self.controller_alive():
                log.info("mihomo 已就绪 (pid=%s, %s)", self._proc.pid, self.proxy_url)
                return
        raise RuntimeError("mihomo 启动超时")

    # ── 节点 ──────────────────────────────────────────────────────
    def list_nodes(self) -> list[str]:
        data = self._api("/proxies")
        return list(data.get("proxies", {}).get("AUTO", {}).get("all", []))

    def current_node(self) -> str | None:
        try:
            return self._api("/proxies/AUTO").get("now")
        except Exception:  # noqa: BLE001
            return None

    def switch_node(self, name: str) -> None:
        self._api("/proxies/AUTO", "PUT", {"name": name})
        log.info("切换节点 -> %s", name)

    def test_node(self, name: str, url: str = "https://www.youtube.com/generate_204", timeout_ms: int = 8000):
        q = urllib.parse.urlencode({"url": url, "timeout": timeout_ms})
        path = f"/proxies/{urllib.parse.quote(name, safe='')}/delay?{q}"
        try:
            r = self._api(path, timeout=timeout_ms / 1000 + 10)
            return int(r.get("delay", 0))
        except Exception:  # noqa: BLE001
            return None

    def select_node(self, prefer: list[str] | None = None, probe_url: str | None = None) -> str:
        """选一个真正能跑通 yt-dlp 的节点。

        只看延迟是不够的：很多节点能连 generate_204，但出口 IP 被 YouTube
        判为机器人，一取元数据就被拦。所以这里用 yt-dlp 探针做最终验证。
        """
        prefer = prefer or []
        nodes = self.list_nodes()
        if not nodes:
            raise RuntimeError("代理里没有任何节点")

        probe = probe_url or DEFAULT_PROBE_VIDEO

        # 1) 手动指定的节点优先，但要过探针
        for name in prefer:
            if name in nodes:
                self.switch_node(name)
                ok, info = ytdlp_probe(probe, self.proxy_url)
                if ok:
                    log.info("使用指定节点 %s", name)
                    self._remember(name)
                    return name
                log.warning("指定节点 %s 不可用: %s", name, info)

        # 2) 上次用的好节点，先验证一下
        last = self._recall()
        if last and last in nodes:
            self.switch_node(last)
            ok, info = ytdlp_probe(probe, self.proxy_url)
            if ok:
                log.info("沿用上次可用节点 %s", last)
                return last
            log.info("上次节点 %s 已失效，重新扫描", last)

        # 3) 扫描
        found = self.sweep_for_ytdlp(probe)
        if found:
            self._remember(found)
            return found

        # 4) 全都不行 → 多半是节点入口 IP 过期了。
        #    服务商换入口后，配置里 hosts 钉死的旧 IP 就废了，
        #    表现为「代理端口通、但一取数据就 SSL EOF」。
        #    重新解析一遍域名、钉住当前 IP，热加载后再试一次。
        if self.cfg.get("proxy.auto_refresh_config", True):
            log.warning("所有节点都不可用，重新生成代理配置（入口 IP 可能过期）…")
            if self.refresh_config():
                found = self.sweep_for_ytdlp(probe)
                if found:
                    self._remember(found)
                    return found
        raise RuntimeError("没有任何节点能跑通 yt-dlp")

    # ── 配置自愈 ──────────────────────────────────────────────────
    def refresh_config(self) -> bool:
        """重新生成代理配置并让 mihomo 热加载。

        节点入口 IP 会变。配置里 hosts 钉死的旧 IP 一过期，
        所有节点都会超时 —— 2026-10-24 就是这么让整条流水线停摆的。
        这里重新解析域名，把当前能通的 IP 钉回去，再热加载。
        """
        from . import proxy_conf

        try:
            ctrl_port = int(self.controller.rsplit(":", 1)[-1])
        except Exception:  # noqa: BLE001
            ctrl_port = 9099
        ok, msg = proxy_conf.refresh(
            self.workdir,
            mixed_port=self.port,
            ctrl_port=ctrl_port,
            secret=self.secret,
        )
        if not ok:
            log.warning("代理配置刷新失败: %s", msg)
            return False
        cfgfile = self.workdir / "config.yaml"
        try:
            self._api("/configs?force=true", "PUT", {"path": str(cfgfile)}, timeout=30)
        except Exception as e:  # noqa: BLE001
            log.warning("mihomo 热加载新配置失败: %s", e)
            return False
        log.info("代理配置已刷新并热加载: %s", msg)
        return True

    # ── 记住可用节点 ──────────────────────────────────────────────
    def _state_file(self) -> Path:
        return Path(self.workdir) / "selected.json"

    def _remember(self, name: str) -> None:
        try:
            p = self._state_file()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"node": name, "at": time.strftime("%Y-%m-%d %H:%M:%S")}),
                         encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            log.debug("记录节点失败: %s", e)

    def _recall(self) -> str | None:
        try:
            p = self._state_file()
            if not p.exists():
                return None
            return json.loads(p.read_text(encoding="utf-8")).get("node")
        except Exception:  # noqa: BLE001
            return None

    def sweep_for_ytdlp(self, video_url: str, limit: int = 0, top: int = 30) -> str | None:
        """逐个节点跑 yt-dlp 探针，绕开 YouTube 的机器人验证。

        很多节点能连通 generate_204，但出口 IP 已被 YouTube 标记为机器人，
        只有少数节点能真正取到视频元数据。
        """
        from concurrent.futures import ThreadPoolExecutor

        nodes = self.list_nodes()

        # 延迟测试并行跑（每个节点最多 8 秒，串行要几分钟）
        def _d(name: str):
            return self.test_node(name), name

        with ThreadPoolExecutor(max_workers=12) as ex:
            delays = list(ex.map(_d, nodes))
        alive = sorted([d for d in delays if d[0] is not None], key=lambda x: x[0])
        log.info("延迟可用节点 %d/%d，开始跑 yt-dlp 探针…", len(alive), len(nodes))

        if limit:
            alive = alive[:limit]
        elif len(alive) > top:
            alive = alive[:top]

        for d, name in alive:
            self.switch_node(name)
            ok, info = ytdlp_probe(video_url, self.proxy_url)
            if ok:
                log.info("找到可用节点 %s (%sms): %s", name, d, info)
                return name
            log.info("  节点 %-22s %5sms  不可用: %s", name, d, info)
        return None

    def reselect_if_broken(self, video_url: str) -> str | None:
        """下载报机器人验证时，换个节点重试。"""
        if not self.cfg.get("proxy.auto_reselect", True):
            return None
        log.warning("疑似被 YouTube 机器人验证拦截，尝试换节点…")
        found = self.sweep_for_ytdlp(video_url)
        if found:
            log.info("已切换到可用节点 %s", found)
        return found
