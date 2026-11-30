"""局域网 TLS 的证书体检。

控制台自己不终结 TLS（那是 Caddy 的活，它还留在 127.0.0.1 明文上），但界面要
显示 SAN、剩余天数、指纹 —— 排查"连不上是不是证书过期了"时，这三个数
比翻日志快得多。

只读 Caddy 的存储目录（voice_console/data/tls），不引任何第三方依赖：
  * 证书文件用 glob 找（certificates/**/*.crt），不猜 Caddy 的内部层级，
    它换版本改了目录结构这里也不会瞎；只认叶子，不碰根证与中间证；
  * 解析用标准库的 ssl._ssl._test_decode_cert —— 和 ssl 模块同一个 OpenSSL
    解码器，只是没公开。取不到就老实说取不到，不自己手撸 DER；
  * 指纹自己算：PEM 去掉头尾、base64 解码成 DER，再 sha256。

tls internal 的叶子证书有效期很短（Caddy 会自动续），所以"剩余天数"小是正常的，
不是故障。真正要盯的是它变成负数。

状态快照每次推送都会读这一份，所以按配置缓存 60 秒 —— 每 40ms 去 glob 一次
目录不值当；叶子证书 12 小时才换一次，60 秒的陈旧窗口看不出来。

这里还顺手管一件"安全检查"：私钥（`*.key`）收紧到只有当前用户可读，
一小时最多一次、扔后台线程。Caddy 续期会新建 key 文件，权限会退回默认值，
所以一次性 chmod 是不够的。
"""

from __future__ import annotations

import base64
import hashlib
import re
import ssl
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from settings import harden_file

DATA_DIR = Path(__file__).resolve().parent / "data"
TLS_DIR = DATA_DIR / "tls"
# Caddy 把签发的叶子证书放在 <storage>/certificates/<签发者>/<SAN>/ 下，
# 自建 CA 的根证与中间证在 <storage>/pki/ 下。两种层级都认：
# 只取叶子，绝不会顺手把 root.crt / intermediate.crt 当成叶子读。
CERT_GLOBS = ("certificates/**/*.crt", "pki/certificates/**/*.crt")

# 缓存条目：key 变了（换证书 / 换配置）或超过 TTL 就重新解析
_CACHE: dict[str, Any] = {"key": None, "ts": 0.0, "value": {}}
CACHE_TTL = 60.0

# 私钥收紧的节流：续期会新建 key 文件，权限退回默认值，所以不能只在装好之后
# 跑一次；又不值得每次体检都跑（Windows 上 icacls 一次几十毫秒）。
_HARDEN: dict[str, float] = {"ts": 0.0}
HARDEN_INTERVAL = 3600.0


def cert_file(root: Path = TLS_DIR) -> Path | None:
    """找当前在用的叶子证书。多个候选时取最近写入的那个（续期后就是这个）。"""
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
    """证书的 SHA-256 指纹（大写十六进制，不带冒号）。

    和 `openssl x509 -fingerprint -sha256 -in <file>` 是同一个值，只是这里省掉冒号。
    只取**第一段** PEM：Caddy 写出来的 .crt 是整条链（叶子 + 中间证），
    把两段一起解码再哈希，算出来的东西谁都不认识。
    """
    text = path.read_text(encoding="ascii", errors="ignore")
    matched = re.search(
        r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", text, re.S
    )
    if not matched:
        raise ValueError("证书文件里没有 PEM 段")
    der = base64.b64decode("".join(matched.group(1).split()))
    return hashlib.sha256(der).hexdigest().upper()


def _decode(path: Path) -> dict[str, Any]:
    """解出 SAN 与到期时间。取不到就抛，让调用方去说人话。"""
    decode = getattr(getattr(ssl, "_ssl", None), "_test_decode_cert", None)
    if decode is None:      # 极少数发行版把私有 API 拿掉了
        raise RuntimeError("这个 Python 解不了证书（ssl._test_decode_cert 不可用）")
    return decode(str(path))


def _san_list(decoded: dict[str, Any]) -> list[str]:
    """证书里的 DNS 名。IP 类的 SAN 记成 "IP:1.2.3.4"，一眼能看出证书是给谁的。"""
    names: list[str] = []
    for kind, value in decoded.get("subjectAltName") or ():
        if kind == "DNS":
            names.append(str(value))
        elif kind == "IP Address":
            names.append(f"IP:{value}")
    return names


def _remaining(not_after: str) -> tuple[int, int]:
    """(剩余整天, 剩余小时)。

    tls internal 的叶子证书只有 12 小时（Caddy 默认，到期前自动续），
    只报"整天"会一路显示 0 天，看着像坏了。解析失败给 (0, 0)。
    """
    try:
        when = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z")
    except (TypeError, ValueError):
        return 0, 0
    delta = when.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)
    total = int(delta.total_seconds())
    return total // 86400, total // 3600


def _local_text(not_after: str) -> str:
    """到期时间按本机时区显示：运维看的是墙上时钟，不是 GMT。"""
    try:
        when = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z")
    except (TypeError, ValueError):
        return ""
    return when.replace(tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")


def harden_keys(root: Path = TLS_DIR) -> int:
    """把所有私钥收紧到只有当前用户可读（需求里的 0600）。

    Caddy 新建 key 文件时继承上级目录的默认权限：Windows 上 `Authenticated
    Users` 能改，等于本机任何账户都能读走 CA 私钥（那玩意能冒充控制台）。
    POSIX 上 chmod 0600，Windows 上 icacls 去掉继承，都复用 settings.harden_file。
    Caddy 每 12 小时续期一次叶子证书、会新建 key，所以这件事得反复做。
    """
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
    """一小时最多收紧一次，而且扔到后台线程 —— 状态推送不能被 icacls 卡住。"""
    now = time.monotonic()
    if now - _HARDEN["ts"] < HARDEN_INTERVAL:
        return
    _HARDEN["ts"] = now
    threading.Thread(target=harden_keys, args=(root,), daemon=True,
                     name="tls-harden").start()


def summary(
    *,
    enabled: bool,
    name: str,
    tls_port: int,
    root: Path = TLS_DIR,
) -> dict[str, Any]:
    """给状态快照用的证书摘要。

    返回的键是前端契约，别随手改名：
      enabled     这次局域网链路是不是走 TLS
      url         机器人该连的地址（没启用时是空串）
      cert        证书文件在不在（Caddy 还没起过就是 false）
      san         证书里的 DNS 名列表
      days        剩余整天数（负数 = 已过期）
      hours       剩余小时数（叶子只有 12 小时，界面上不足一天时用它）
      not_after   到期时间（本机时区，给人看）
      fingerprint SHA-256 完整 64 位十六进制（不再截前 8 位，
                  界面负责按访问令牌同款样式掩码显示）
      error       拿不到证书/解不开时的一句话
    """
    # 缓存键不用文件 mtime：每次推状态都 glob 一遍目录不值当。叶子证书 12 小时
    # 一换，60 秒的陈旧窗口看不出来；要立刻见新证书就重启控制台。
    key = (str(root), bool(enabled), str(name), int(tls_port))

    now = time.monotonic()
    if _CACHE["key"] == key and now - _CACHE["ts"] < CACHE_TTL:
        return dict(_CACHE["value"])

    path = cert_file(root)
    if path is not None:
        # 顺手收紧私钥权限（一小时最多一次，跑在后台线程里）
        _harden_soon(root)
    out: dict[str, Any] = {
        "enabled": bool(enabled),
        "name": str(name or ""),
        "port": int(tls_port),
        "url": f"wss://{name}:{int(tls_port)}/robot" if enabled else "",
        "cert": bool(path),
        "san": [],
        "days": 0,
        "hours": 0,
        "not_after": "",
        "fingerprint": "",
        "error": "",
    }
    if path is None:
        if enabled:
            out["error"] = "还没找到证书，请重启控制台让加密服务重新签发。"
        _CACHE.update(key=key, ts=now, value=dict(out))
        return out

    try:
        decoded = _decode(path)
        out["san"] = _san_list(decoded)
        out["days"], out["hours"] = _remaining(str(decoded.get("notAfter") or ""))
        out["not_after"] = _local_text(str(decoded.get("notAfter") or ""))
        out["fingerprint"] = fingerprint(path)
    except Exception as exc:  # noqa: BLE001
        # 证书文件在但解不开：照样把路径级的信息给出去，别让整个快照挂掉
        out["error"] = f"证书解析失败：{str(exc)[:80]}"

    _CACHE.update(key=key, ts=now, value=dict(out))
    return dict(out)
