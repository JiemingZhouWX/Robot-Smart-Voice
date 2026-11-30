"""读取 Caddy 的局域网证书，向控制台报告指纹与有效期。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import socket
import ssl
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from settings import harden_file

DATA_DIR = Path(__file__).resolve().parent / "data"
TLS_DIR = DATA_DIR / "tls"
ROOT_CA = Path("pki/authorities/local/root.crt")
CERT_GLOBS = ("certificates/**/*.crt", "pki/certificates/**/*.crt")

_last_check: tuple[tuple[bool, str, int, Path], dict[str, Any]] | None = None
CACHE_TTL = 5.0
RETRY_INTERVAL = 1.0

# 续期会生成新私钥，避免每次状态推送都调用 icacls。
_HARDEN: dict[str, float] = {"ts": 0.0}
HARDEN_INTERVAL = 3600.0


def cert_file(root: Path = TLS_DIR) -> Path | None:
    """找当前在用的叶子证书，多个候选取最近写入的那个（续期后就是它）。"""
    found: list[Path] = []
    for pattern in CERT_GLOBS:
        try:
            found += [p for p in root.glob(pattern) if p.is_file()]
        except OSError:
            continue
    if not found:
        return None
    try:
        return max(found, key=lambda p: p.stat().st_mtime)
    except OSError:
        return None


def fingerprint(path: Path) -> str:
    """Caddy 的 PEM 文件可能包含整条链，指纹只取第一张证书。"""
    text = path.read_text(encoding="ascii", errors="ignore")
    matched = re.search(
        r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", text, re.S
    )
    if not matched:
        raise ValueError("证书文件里没有 PEM 段")
    der = base64.b64decode("".join(matched.group(1).split()))
    return hashlib.sha256(der).hexdigest().upper()


def _decode(path: Path) -> dict[str, Any]:
    decode = getattr(getattr(ssl, "_ssl", None), "_test_decode_cert", None)
    if decode is None:
        raise RuntimeError("这个 Python 解不了证书（ssl._test_decode_cert 不可用）")
    return decode(str(path))


def verified_peer(name: str, port: int, *, root: Path = TLS_DIR,
                  timeout: float = 0.5) -> tuple[dict[str, Any], str]:
    # 使用机器人将收到的根证书作相同校验，避免把其他程序的监听端口误认成 Caddy。
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=str(root / ROOT_CA))
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        with context.wrap_socket(sock, server_hostname=name) as tls:
            cert = tls.getpeercert()
            der = tls.getpeercert(binary_form=True)
            if not cert or not der:
                raise ssl.SSLError("加密服务未提供证书")
            return cert, hashlib.sha256(der).hexdigest().upper()


def _san_list(decoded: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for kind, value in decoded.get("subjectAltName") or ():
        if kind == "DNS":
            names.append(str(value))
        elif kind == "IP Address":
            names.append(f"IP:{value}")
    return names


def harden_keys(root: Path = TLS_DIR) -> int:
    """定期收紧新生成的 Caddy 私钥权限。"""
    count = 0
    try:
        keys = [p for p in root.glob("**/*.key") if p.is_file()]
    except OSError:
        return 0
    for path in keys:
        try:
            harden_file(path)
            count += 1
        except OSError:
            continue
    return count


def _harden_soon(root: Path) -> None:
    """一小时最多一次，扔后台线程，别让 icacls 卡住状态推送。"""
    now = time.monotonic()
    if now - _HARDEN["ts"] < HARDEN_INTERVAL:
        return
    _HARDEN["ts"] = now
    threading.Thread(target=harden_keys, args=(root,), daemon=True,
                     name="tls-harden").start()


def _certificate_status(enabled: bool, name: str, tls_port: int) -> dict[str, Any]:
    return {
        "enabled": bool(enabled),
        "name": str(name or ""),
        "port": int(tls_port),
        "url": f"wss://{name}:{int(tls_port)}/robot" if enabled else "",
        "cert": False,
        "san": [],
        "days": 0,
        "hours": 0,
        "not_after": "",
        "fingerprint": "",
        "error": "",
    }


def _read_certificate_status(enabled: bool, name: str, tls_port: int, root: Path) -> dict[str, Any]:
    out = _certificate_status(enabled, name, tls_port)
    try:
        decoded = {}
        if enabled:
            decoded, out["fingerprint"] = verified_peer(name, tls_port, root=root)
        else:
            path = cert_file(root)
            if path:
                decoded, out["fingerprint"] = _decode(path), fingerprint(path)
        if decoded:
            out["cert"] = True
            out["san"] = _san_list(decoded)
            expiry = ssl.cert_time_to_seconds(decoded["notAfter"])
            seconds = int(expiry - time.time())
            out["days"], out["hours"] = seconds // 86400, seconds // 3600
            out["not_after"] = datetime.fromtimestamp(expiry, timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
            _harden_soon(root)
    except FileNotFoundError:
        out["error"] = "本机加密服务尚未生成根证书，请检查启动器的加密服务日志。"
    except ssl.SSLError:
        out["error"] = f"端口 {tls_port} 的 TLS 握手或证书校验失败，请检查站点名称和本机证书。"
    except OSError:
        out["error"] = f"无法连接本机加密端口 {tls_port}，请检查启动器的加密服务日志。"
    except (ValueError, KeyError, RuntimeError) as exc:
        out["error"] = f"证书解析失败：{str(exc)[:80]}"

    return out


def summary(*, enabled: bool, name: str, tls_port: int, root: Path = TLS_DIR) -> dict[str, Any]:
    # 语音与浏览器共用事件循环；读快照时不做握手或磁盘 I/O。
    if _last_check and _last_check[0] == (enabled, name, tls_port, root):
        return dict(_last_check[1])
    return _certificate_status(enabled, name, tls_port)


async def monitor(lan_settings: Callable[[], tuple[bool, str, int]],
                  on_change: Callable[[], Awaitable[None]], *, root: Path = TLS_DIR) -> None:
    global _last_check
    try:
        while True:
            site = lan_settings()
            key = (*site, root)
            status = await asyncio.to_thread(_read_certificate_status, *site, root)
            if site != lan_settings():
                continue
            if _last_check != (key, status):
                _last_check = (key, status)
                await on_change()
            await asyncio.sleep(RETRY_INTERVAL if status["error"] else CACHE_TTL)
    finally:
        _last_check = None
