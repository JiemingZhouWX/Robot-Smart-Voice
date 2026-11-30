#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""将本机局域网地址同步到已配对的机器人。"""

from __future__ import annotations

import ipaddress
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VOICE = ROOT / "voice_console"
sys.path.insert(0, str(VOICE))

try:
    import netlink
    import robotpair
    import tlsinfo
    from netlink import detect_pc_ip
    from settings import Config
except (ImportError, OSError, SyntaxError) as exc:
    print(f"已跳过地址同步，控制台模块加载失败：{exc}")
    sys.exit(1)


DEFAULT_CONSOLE_PORT = 8770


def main() -> int:
    cfg = Config()
    host = str(cfg.get("robot", "host", default="") or "").strip()
    password = str(cfg.get("robot", "ssh_password", default="") or "")
    if not host or not password:
        print("未配置机器人，已跳过地址同步。")
        return 0

    if cfg.get("link", "mode", default="lan") == "public":
        print("当前使用公网隧道，其回连地址由控制台启动后同步。")
        return 0
    lan_conf = cfg.get("link", "lan", default={}) or {}
    try:
        link_port = int(lan_conf.get("port") or 0) or int(cfg.get("server", "port", default=DEFAULT_CONSOLE_PORT))
    except (TypeError, ValueError):
        link_port = DEFAULT_CONSOLE_PORT
    # 多网卡现场会指定机器人能访问的地址，与控制台的局域网设置保持一致。
    pc_ip = str(lan_conf.get("pc_ip") or "").strip() or detect_pc_ip(host)
    if netlink.valid_ipv4(pc_ip) or ipaddress.IPv4Address(pc_ip).is_loopback:
        print("未获取到本机局域网地址，已跳过同步。请检查网络连接。")
        return 0

    tls_on, tls_name, tls_port = netlink.lan_tls_conf(lan_conf)
    if tls_on:
        try:
            tlsinfo.verified_peer(tls_name, tls_port)
        except (OSError, ValueError):
            print("本机加密服务尚未就绪。打开控制台后点击「一键接入机器人」同步加密配置。")
            return 0
    url = netlink.lan_url(pc_ip, link_port, lan_conf)
    res = robotpair.set_server(
        host=host,
        port=cfg.get("robot", "ssh_port", default=22) or 22,
        user=str(cfg.get("robot", "ssh_user", default="bxi") or "bxi"),
        password=password,
        ws_url=url,
        expected_fingerprint=str(cfg.get("robot", "ssh_fingerprint", default="") or ""),
        lan_ip=pc_ip if url.startswith("wss://") else "",
    )
    if res.get("ok"):
        print(f"已向机器人 {host} 同步控制台地址：{url}")
        return 0
    print(f"机器人地址同步失败：{res.get('error') or '未返回错误详情'}")
    if res.get("hint"):
        print(res["hint"])
    return 1


if __name__ == "__main__":
    sys.exit(main())
