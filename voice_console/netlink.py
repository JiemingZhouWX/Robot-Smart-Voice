"""连接方式（局域网 / 公网）的统一选择与地址解析。

这一层只做「纯计算 + 校验」，不碰网络、不碰 SSH，方便单测：
  * mode 的合法值、显示名；
  * IP / 端口 / 掩码的体检（非法输入在保存前就挡掉，别等机器人连不上才发现）；
  * 给定两种链路各自的 ws 地址后，按当前 mode 挑出机器人真正要连的那一条；
  * 局域网链路给 ws 还是 wss：开了 TLS 就换成主机名，证书 SAN 才对得上。

默认 mode 是空串（"自动"）：有公网地址就公网、没有就局域网 —— 与
`public or lan` 的判断一致，所以老配置升级上来行为不变；只有用户在界面上
明确选了某一种，才由这里强制指定。
"""

from __future__ import annotations

import ipaddress
from typing import Any

# 界面上的两个可选项；空串是"自动"，不出现在按钮里，只作为初始值
MODES: tuple[str, ...] = ("lan", "public")
MODE_LABELS: dict[str, str] = {
    "": "自动",
    "lan": "局域网",
    "public": "公网",
}
VALID_MODES = ("", "lan", "public")


def clean_mode(value: Any) -> tuple[str, str]:
    """校验连接方式，返回 (mode, 错误文案)。"""
    text = str(value or "").strip().lower()
    if text in ("auto", "default"):
        text = ""
    if text not in VALID_MODES:
        return "", "连接方式只能是 局域网 / 公网"
    return text, ""


def valid_ipv4(value: Any) -> str:
    """校验点分十进制 IPv4，返回错误文案（空串表示通过）。"""
    text = str(value or "").strip()
    if not text:
        return "地址不能为空"
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return "地址不是合法的 IPv4（例如 192.168.44.2）"
    if addr.version != 4:
        return "只支持 IPv4 地址"
    if addr.is_multicast or addr.is_unspecified:
        return "这个地址不能用于主机通信"
    return ""


def clean_ip(value: Any, *, allow_empty: bool = False) -> tuple[str, str]:
    """规范化 IPv4，返回 (地址, 错误文案)。"""
    text = str(value or "").strip()
    if not text:
        return "", ("" if allow_empty else "地址不能为空")
    problem = valid_ipv4(text)
    if problem:
        return "", problem
    return text, ""


def valid_netmask(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "子网掩码不能为空"
    try:
        net = ipaddress.IPv4Network(f"0.0.0.0/{text}")
    except ValueError:
        # 也接受 /24 这种前缀写法
        try:
            prefix = int(text.lstrip("/"))
        except (TypeError, ValueError):
            return "子网掩码格式不正确（例如 255.255.255.0 或 24）"
        if not 8 <= prefix <= 30:
            return "子网前缀要在 8~30 之间"
        return ""
    if net.prefixlen < 8 or net.prefixlen > 30:
        return "子网前缀要在 8~30 之间"
    return ""


def valid_port(value: Any) -> tuple[int, str]:
    try:
        port = int(value)
    except (TypeError, ValueError):
        return 0, "端口必须是数字"
    if not (0 < port < 65536):
        return 0, "端口超出范围（1~65535）"
    return port, ""


def same_subnet(ip_a: str, ip_b: str, netmask: str = "255.255.255.0") -> bool:
    """两个地址在不在同一网段（蓝牙两端必须同网段才能直连）。"""
    try:
        net = ipaddress.IPv4Network(f"{ip_a}/{netmask}", strict=False)
        return ipaddress.ip_address(ip_b) in net
    except ValueError:
        return False


# 局域网 TLS 的默认值。和 settings.DEFAULT_CONFIG.link.lan 里的三个字段
# 一一对应；这里再写一遍是因为这一层要能脱离配置单独算地址（探针、命令行都用得上），
# 老 config.json 整段缺失时也不能算出空地址。
#   name 必须和控制台 data/caddy/Caddyfile 的站点地址、install.sh 里写进
#   /etc/hosts 的主机名三者一致 —— 证书 SAN 里就是它。
DEFAULT_TLS_NAME = "elf3-console.local"
DEFAULT_TLS_PORT = 8443


def as_bool(value: Any) -> bool:
    """把配置里的"布尔"当布尔看。

    config.json 是人手也能改的，写成字符串 "false" 时 `bool("false")` 是 True ——
    那等于悄悄把明文链路升级成了 TLS，机器人直接连不上。只认明确的真值。
    """
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def build_url(host: str, port: int, *, scheme: str = "ws") -> str:
    """拼机器人要连的地址。

    scheme 提成参数。原来硬编码 ws://，开了局域网 TLS 之后机器人连的是
    wss://<主机名>:<tls_port>/robot —— 地址里必须出现主机名，因为证书 SAN 里
    只有主机名，用 IP 会报 no alternative certificate subject name matches。
    默认值仍是 ws，老调用点一个字都不用改。
    """
    host = str(host or "").strip()
    if not host:
        return ""
    proto = "wss" if str(scheme or "").strip().lower() == "wss" else "ws"
    return f"{proto}://{host}:{int(port)}/robot"


def lan_tls_conf(lan: dict[str, Any] | None) -> tuple[bool, str, int]:
    """从 link.lan 里取出 (是否启用 TLS, 主机名, TLS 端口)。

    老 config.json 没有这三个字段时给默认值，tls=false 时后两个值不参与计算，
    行为与未开启 TLS 时一致（升级不要求装证书）。
    """
    conf = lan or {}
    enabled = as_bool(conf.get("tls"))
    name = str(conf.get("name") or "").strip().lower() or DEFAULT_TLS_NAME
    try:
        port = int(conf.get("tls_port") or 0)
    except (TypeError, ValueError):
        port = 0
    if not (0 < port < 65536):
        port = DEFAULT_TLS_PORT
    return enabled, name, port


def lan_url(host: str, port: int, lan: dict[str, Any] | None = None) -> str:
    """局域网链路给机器人连的地址。

    开了 TLS 走 wss://<主机名>:<tls_port>/robot（Caddy 终结 TLS），
    没开就是 ws://<地址>:<port>/robot，一个字节都不变。
    主机名留空时也不退回明文 —— 那会让人以为加密了其实没有。
    """
    enabled, name, tls_port = lan_tls_conf(lan)
    if enabled:
        return build_url(name, tls_port, scheme="wss")
    return build_url(host, port)


def resolve(
    mode: str,
    *,
    lan_url: str,
    public_url: str,
) -> dict[str, Any]:
    """按 mode 选出机器人要连的 ws 地址。

    lan_url 由调用方算好（含 IP 回退逻辑），public_url 是 `tunnel.ws_url()`
    的结果（空串表示没有公网地址）。返回：
      mode       实际生效的链路（自动模式下会落成 lan 或 public）
      auto       mode 是不是"自动"
      url        机器人要连的地址，空串表示这条链路还不可用
      error      不可用的原因（给人看的一句话）
      candidates 两条链路各自的地址，界面直接展示
    """
    chosen = str(mode or "")
    auto = chosen == ""
    error = ""
    url = ""

    if auto:
        if public_url:
            chosen = "public"
        else:
            chosen = "lan"

    if chosen == "public":
        url = public_url
        if not url:
            error = "公网地址为空：跨网隧道没有在运行，重新切换到公网模式即可自动开启隧道"
    else:
        chosen = "lan"
        url = lan_url
        if not url:
            error = "局域网地址还没拿到：检查本机网卡是否连着网络"

    return {
        "mode": chosen,
        "auto": auto,
        "url": url,
        "error": error,
        "candidates": {
            "lan": lan_url,
            "public": public_url,
        },
    }
