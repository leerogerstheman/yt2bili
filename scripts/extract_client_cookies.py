"""从 B 站 PC 客户端的 Chromium Cookie 库里提取登录态。

Chromium 在 Windows 上用 DPAPI + AES-GCM 加密 Cookie：
  · key 在 `Local State` 的 os_crypt.encrypted_key（本身被 DPAPI 包了一层）
  · 每个 Cookie 的 encrypted_value 前缀 v10 = AES-256-GCM，v20 = app-bound（新方案）

⚠ 安全约束（重要）
  · **绝不打印 cookie 的值**，只打印名字和长度
  · 值只写进本项目的 credentials.json（用户自己的账号、自己的机器）
  · 需要的话可以单独导出到环境变量，不落盘明文

用法：
    python scripts\\extract_client_cookies.py            # 只看有什么 cookie
    python scripts\\extract_client_cookies.py --apply    # 把 SESSDATA 写进 credentials.json
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from ctypes import wintypes
from pathlib import Path

APPDATA = Path(os.environ.get("APPDATA", ""))
BASE = APPDATA / "bilibili"
COOKIE_DB = BASE / "Network" / "Cookies"
LOCAL_STATE = BASE / "Local State"


# ── DPAPI ────────────────────────────────────────────────────────
class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_unprotect(data: bytes) -> bytes:
    """调 Windows 的 CryptUnprotectData 解 DPAPI。"""
    in_blob = _DATA_BLOB(len(data), ctypes.cast(
        ctypes.create_string_buffer(data), ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, 0, 0x01,
            ctypes.byref(out_blob)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


def get_aes_key() -> bytes | None:
    """从 Local State 里取出 AES 主密钥。"""
    if not LOCAL_STATE.exists():
        return None
    try:
        st = json.loads(LOCAL_STATE.read_text(encoding="utf-8"))
        blob = base64.b64decode(st["os_crypt"]["encrypted_key"])
    except Exception as e:  # noqa: BLE001
        print(f"  读 Local State 失败: {e}")
        return None
    if blob[:5] != b"DPAPI":
        return None
    key = _dpapi_unprotect(blob[5:])
    return key[5:] if len(key) > 5 else key          # 去掉 AES-256-CBC 的 'AES\0\0' 前缀


# ── AES-GCM ──────────────────────────────────────────────────────
def _aes_gcm(key: bytes, nonce: bytes, blob: bytes, aad: bytes | None = None) -> bytes:
    """AES-256-GCM 解密（Chromium v10 格式）。"""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return AESGCM(key).decrypt(nonce, blob, aad)


def decrypt_value(key: bytes, enc: bytes) -> tuple[str, str]:
    """返回 (明文, 状态)。状态说明为什么解不出来。"""
    if not enc:
        return "", "空"
    if enc[:3] == b"v10" and len(enc) > 3:
        try:
            nonce = enc[3:15]
            data = enc[15:]
            return _aes_gcm(key, nonce, data, None).decode("utf-8", "replace"), "ok"
        except Exception as e:  # noqa: BLE001
            return "", f"AES-GCM 解密失败({type(e).__name__})"
    if enc[:3] == b"v20":
        return "", "v20 app-bound 加密（需要 Chromium 自身来解）"
    return "", f"未知格式 {enc[:3]!r}"


def read_cookies() -> list[dict]:
    """复制一份 Cookie 库出来读（避免锁住正在运行的客户端）。"""
    if not COOKIE_DB.exists():
        return []
    tmp = Path(tempfile.mkdtemp(prefix="bili_cookies_")) / "Cookies"
    shutil.copy2(COOKIE_DB, tmp)
    con = sqlite3.connect(str(tmp))
    cur = con.cursor()
    try:
        cur.execute("SELECT host_key, name, value, encrypted_value FROM cookies")
        rows = cur.fetchall()
    except Exception as e:  # noqa: BLE001
        print(f"  读 cookie 库失败: {e}")
        rows = []
    con.close()
    shutil.rmtree(tmp.parent, ignore_errors=True)
    return [{"host": h, "name": n, "value": v, "enc": e} for h, n, v, e in rows]


def main() -> int:
    apply = "--apply" in sys.argv
    print(f"客户端数据目录: {BASE}")
    print(f"Cookie 库: {COOKIE_DB}")
    if not COOKIE_DB.exists():
        print("❌ 找不到 Cookie 库 —— 客户端可能还没登录过")
        return 1

    cookies = read_cookies()
    if not cookies:
        print("❌ Cookie 库是空的")
        return 1
    print(f"共 {len(cookies)} 条 cookie\n")

    key = get_aes_key()
    if key is None:
        print("❌ 拿不到 AES 主密钥（Local State 缺失或格式变了）")
    else:
        print(f"✅ AES 主密钥拿到了（{len(key)} 字节）\n")

    wanted = ("SESSDATA", "bili_jct", "buvid3", "buvid4", "DedeUserID",
              "DedeUserID__ckMd5", "sid", "bili_ticket", "bili_ticket_ts")
    found: dict[str, str] = {}
    print("【关键 cookie】")
    for c in cookies:
        val = c["value"]
        status = "明文"
        if not val and c["enc"]:
            if key:
                val, status = decrypt_value(key, c["enc"])
            else:
                status = "无法解密"
        if c["name"] in wanted:
            print(f"  {c['name']:<18} host={c['host'][:28]:<30} 长度={len(val):<5} {status}")
            if val:
                found[c["name"]] = val

    if "SESSDATA" not in found:
        print("\n⚠ 没有解出 SESSDATA —— 客户端可能没登录，或用的是 v20 app-bound 加密")
        return 2

    print(f"\n✅ 解出了 {len(found)} 个关键 cookie（值不回显）")

    if not apply:
        print("（加 --apply 才写进 credentials.json）")
        return 0

    # ── 写进 credentials.json ────────────────────────────────────
    root = Path(__file__).resolve().parent.parent
    cred_path = root / "credentials.json"
    if not cred_path.exists():
        print(f"❌ 找不到 {cred_path}")
        return 1
    cred = json.loads(cred_path.read_text(encoding="utf-8"))
    backup = cred_path.with_suffix(".json.bak")
    shutil.copy2(cred_path, backup)

    old_sess = str(cred.get("sessdata") or "")
    changed = False
    for k, v in found.items():
        field = {"SESSDATA": "sessdata", "bili_jct": "bili_jct", "buvid3": "buvid3",
                 "buvid4": "buvid4", "DedeUserID": "dede_user_id"}.get(k)
        if field and cred.get(field) != v:
            cred[field] = v
            changed = True
    if not changed:
        print("credentials.json 已经是最新，没改")
        return 0
    cred_path.write_text(json.dumps(cred, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"✅ 已更新 credentials.json（旧 SESSDATA 长度 {len(old_sess)} → 新 {len(found['SESSDATA'])}）")
    print(f"   备份: {backup.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
