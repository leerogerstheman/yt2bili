"""生成 yt2bili 专用的 mihomo 配置（独立端口 + 可控 API）。

为什么要单独一个 mihomo 实例：
Clash Verge 主实例关掉了 external-controller（只走命名管道），
脚本没法调度它；这里从它的合并配置里抽出节点，另起一个实例，
用 HTTP API 做节点健康检查与自动切换。

⚠️ **不要**把节点入口域名钉死成 IP，也不要把节点域名的解析指向 DoH：
  · 钉死的 IP 在服务商换入口后全体失效（2026-11-07、11-14 各停摆一次，
    表现都是「端口通、延迟测试 0/44、gstatic 502」）；
  · DoH 本身要过代理，代理又要先解析入口域名 —— 鸡生蛋死循环。
现状：hosts 留空，入口域名走普通 UDP DNS（nameserver-policy 按
proxies 里实际出现的 server 域名现生成）。
"""
from __future__ import annotations

import re
from pathlib import Path

# Clash Verge 合并配置的位置（Windows）
CLASH_VERGE_DIR = Path.home() / (
    "AppData/Roaming/io.github.clash-verge-rev.clash-verge-rev"
)

# 只用可达的国内 DNS；8.8.8.8 / 1.1.1.1 在境内不可达，
# 留着会让每次解析空等到 5s 超时（表现为 "dns resolve failed: context deadline exceeded"）。
DNS_NAMESERVERS = ["223.5.5.5", "119.29.29.29"]


def find_clash_verge_config() -> Path | None:
    """找 Clash Verge 的合并配置文件。"""
    for name in ("clash-verge.yaml", "clash-verge-rev.yaml"):
        p = CLASH_VERGE_DIR / name
        if p.exists():
            return p
    return None


def extract_block(text: str, key: str) -> str:
    """取出一级 key 下的 YAML 文本块（保持原始缩进）。"""
    lines = text.split("\n")
    out: list[str] = []
    inside = False
    for ln in lines:
        if re.match(rf"^{key}:", ln):
            inside = True
            out.append(ln)
            continue
        if inside:
            if ln.strip() == "":
                out.append(ln)
                continue
            if not ln.startswith((" ", "\t", "-")):
                break
            out.append(ln)
    while out and out[-1].strip() == "":
        out.pop()
    return "\n".join(out)


def resolve_via_doh(host: str) -> list[str]:
    """用 DoH 查 A 记录。"""
    out: list[str] = []
    for base in DOH_NAMESERVERS:
        try:
            url = f"{base}?{urllib.parse.urlencode({'name': host, 'type': 'A'})}"
            req = urllib.request.Request(
                url, headers={"accept": "application/dns-json"})
            with urllib.request.urlopen(req, timeout=12) as r:
                data = json.loads(r.read().decode("utf-8", errors="replace"))
            ans = [a.get("data") for a in (data.get("Answer") or [])
                   if a.get("type") == 1 and a.get("data")]
            if ans:
                return ans
        except Exception:  # noqa: BLE001
            continue
    return out


def resolve_ip(host: str) -> str | None:
    """解析节点入口域名：先 DoH，再系统 DNS。"""
    ips = resolve_via_doh(host)
    if ips:
        return ips[0]
    try:
        return socket.gethostbyname(host)
    except Exception:  # noqa: BLE001
        return None


def build_config(src: Path, *, mixed_port: int, ctrl_port: int,
                 secret: str) -> str:
    """生成 mihomo 配置文本。"""
    raw = src.read_bytes().decode("utf-8", errors="replace")
    proxies = extract_block(raw, "proxies")
    if not proxies:
        raise RuntimeError(f"从 {src} 里没提取到 proxies")

    names = re.findall(r"^- name:\s*(.+)$", proxies, re.M)
    names = [n.strip().strip("'\"") for n in names]
    if not names:
        raise RuntimeError("没解析出节点名")

    servers = sorted(set(re.findall(r"^\s+server:\s*(.+)$", proxies, re.M)))
    servers = [s.strip().strip("'\"") for s in servers]
    # 2026-11-14：不再把入口域名钉成 IP。
    # 服务商换入口后，钉死的旧 IP 会让**所有节点**超时（11-07、11-14 各栽一次，
    # 表现都是「端口通、延迟测试 0/44、gstatic 502」）。Verge 不钉 IP 就没事 ——
    # 现在改成让 mihomo 自己在运行时解析，hosts 留空。
    hosts: dict[str, str] = {}

    group_members = "\n".join(f'    - "{n}"' for n in names)
    groups = (
        "proxy-groups:\n"
        "  - name: AUTO\n"
        "    type: select\n"
        "    proxies:\n"
        f"{group_members}\n"
    )
    rules = (
        "rules:\n"
        "  - DOMAIN-SUFFIX,youtube.com,AUTO\n"
        "  - DOMAIN-SUFFIX,youtube,AUTO\n"
        "  - DOMAIN-SUFFIX,googlevideo.com,AUTO\n"
        "  - DOMAIN-SUFFIX,ggpht.com,AUTO\n"
        "  - DOMAIN-SUFFIX,gstatic.com,AUTO\n"
        "  - DOMAIN-SUFFIX,googleapis.com,AUTO\n"
        "  - MATCH,AUTO\n"
    )
    dns = (
        "dns:\n"
        "  enable: true\n"
        "  ipv6: false\n"
        "  enhanced-mode: fake-ip\n"
        "  fake-ip-range: 198.18.0.1/16\n"
        "  timeout: 3000\n"
        "  nameserver:\n" + "".join(f"    - {ns}\n" for ns in DNS_NAMESERVERS) +
        "\n"
        "proxy-server-nameserver:\n" + "".join(f"  - {ns}\n" for ns in DNS_NAMESERVERS) +
        "default-nameserver:\n" + "".join(f"  - {ns}\n" for ns in DNS_NAMESERVERS) +
        "\n"
        "fake-ip-filter:\n"
        "  - '*.lan'\n"
        "  - 'localhost'\n"
        "\n"
        "nameserver-policy:\n"
        # 节点入口域名用**普通 UDP DNS** 解析（不能指向 DoH：DoH 本身要过代理，
        # 代理又要先解析入口域名，鸡生蛋 —— 11-14 就是这个死循环）。
        # 域名列表也从 proxies 里现取，不再用写死的那批（早就换服务商了）。
        + "".join(
            f"  '{s}':\n" + "".join(f"    - {ns}\n" for ns in DNS_NAMESERVERS)
            for s in servers if s and not re.match(r"^[0-9.]+$", s)
        )
    )
    head = (
        f"mixed-port: {mixed_port}\n"
        f"external-controller: 127.0.0.1:{ctrl_port}\n"
        f"secret: {secret}\n"
        "allow-lan: false\n"
        "mode: rule\n"
        "log-level: warning\n"
        "ipv6: false\n"
        "unified-delay: true\n"
    )
    return head + dns + proxies + "\n" + groups + rules


def refresh(workdir: Path, *, mixed_port: int, ctrl_port: int,
            secret: str, src: Path | None = None) -> tuple[bool, str]:
    """重新生成配置写进 workdir。返回 (成功, 说明)。"""
    src = src or find_clash_verge_config()
    if not src or not src.exists():
        return False, f"找不到 Clash Verge 配置（{CLASH_VERGE_DIR}）"
    try:
        text = build_config(src, mixed_port=mixed_port, ctrl_port=ctrl_port,
                            secret=secret)
    except Exception as e:  # noqa: BLE001
        return False, f"生成配置失败: {e}"
    out = Path(workdir) / "config.yaml"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    return True, f"已更新 {out}"
