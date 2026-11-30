"""选择局域网或公网回连地址，并生成机器人使用的 WebSocket URL。"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any

MODES: tuple[str, ...] = ("lan", "public")
MODE_LABELS: dict[str, str] = {
    "lan": "局域网",
    "public": "公网",
}

ROUTE_PROBE_PORT = 9
EXCLUDED_LAN_NETWORKS = tuple(map(ipaddress.IPv4Network, ("198.18.0.0/15", "100.64.0.0/10")))

DEFAULT_LAN_TLS = True
DEFAULT_TLS_NAME = "elf3-console.local"
DEFAULT_TLS_PORT = 8443


def _usable_lan_ip(ip: str) -> bool:
    """排除回环、链路本地以及代理和 Tailscale 的虚拟网段。"""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if (addr.version != 4 or addr.is_loopback or addr.is_link_local
            or addr.is_unspecified or addr.is_multicast):
        return False
    return all(addr not in network for network in EXCLUDED_LAN_NETWORKS)


def detect_pc_ip(robot_host: str) -> str:
    """多网卡优先使用到机器人的路由；UDP connect 不发送数据包。"""
    targets = [robot_host, "8.8.8.8"] if robot_host else ["8.8.8.8"]
    for target in targets:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(1.0)
                sock.connect((target, ROUTE_PROBE_PORT))
                ip = sock.getsockname()[0]
            if ip and _usable_lan_ip(ip):
                return ip
        except OSError:
            continue
    return ""


def clean_mode(value: Any) -> tuple[str, str]:
    """校验连接方式，返回 (mode, 错误文案)。"""
    text = str(value or "").strip().lower()
    if text not in MODES:
        return "", "连接方式只能是 局域网 / 公网"
    return text, ""


def valid_ipv4(value: Any) -> str:
    """点分十进制 IPv4 体检，返回错误文案（空串表示通过）。"""
    text = str(value or "").strip()
    if not text:
        return "地址不能为空"
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return "请输入有效的 IPv4 地址"
    if addr.version != 4:
        return "只支持 IPv4 地址"
    if addr.is_multicast or addr.is_unspecified:
        return "这个地址不能用于主机通信"
    return ""


def clean_ip(value: Any, *, allow_empty: bool = False) -> tuple[str, str]:
    text = str(value or "").strip()
    if not text:
        return "", ("" if allow_empty else "地址不能为空")
    problem = valid_ipv4(text)
    return ("", problem) if problem else (text, "")


def valid_port(value: Any) -> tuple[int, str]:
    try:
        port = int(value)
    except (TypeError, ValueError):
        return 0, "端口必须是数字"
    if not (0 < port < 65536):
        return 0, "端口超出范围（1~65535）"
    return port, ""


def build_url(host: str, port: int, *, scheme: str = "ws") -> str:
    host = str(host or "").strip()
    if not host:
        return ""
    proto = "wss" if str(scheme or "").strip().lower() == "wss" else "ws"
    return f"{proto}://{host}:{int(port)}/robot"


def lan_tls_conf(lan: dict[str, Any] | None) -> tuple[bool, str, int]:
    """读取 TLS 开关、站点主机名和监听端口。"""
    conf = lan or {}
    enabled = conf.get("tls", DEFAULT_LAN_TLS) is True
    name = str(conf.get("name") or "").strip().lower() or DEFAULT_TLS_NAME
    try:
        port = int(conf.get("tls_port") or 0)
    except (TypeError, ValueError):
        port = 0
    if not (0 < port < 65536):
        port = DEFAULT_TLS_PORT
    return enabled, name, port


def lan_url(host: str, port: int, lan: dict[str, Any] | None = None) -> str:
    """加密链路使用证书主机名，换网后只需同步 IP。"""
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
    """无法识别的本地配置按出厂局域网模式取地址。"""
    chosen = "public" if mode == "public" else "lan"
    error = ""
    if chosen == "public":
        url = public_url
        if not url:
            error = "公网地址为空：跨网隧道没有在运行，重新切换到公网模式即可自动开启隧道"
    else:
        url = lan_url
        if not url:
            error = "局域网地址还没拿到：检查本机网卡是否连着网络"

    return {
        "mode": chosen,
        "auto": False,
        "url": url,
        "error": error,
        "candidates": {
            "lan": lan_url,
            "public": public_url,
        },
    }
