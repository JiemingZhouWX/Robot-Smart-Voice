#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安装收尾：把这台电脑现在的局域网地址同步给机器人。

安装器装完直接跑它，不需要控制台先启动，也不需要浏览器登录态。
复用控制台的配置和 robotpair.set_server，和界面「保存并同步」走同一条路：
推根证书 → 改 voice-agent.service → 必要时改机器人 /etc/hosts → 重启服务。

机器人还没配过时不提示失败，只是跳过。
"""

from __future__ import annotations

import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VOICE = ROOT / "voice_console"
sys.path.insert(0, str(VOICE))

try:
    import netlink          # noqa: E402
    import robotpair        # noqa: E402
    from settings import Config  # noqa: E402
except Exception as exc:  # noqa: BLE001
    print(f"跳过：控制台模块导入失败（{exc}）")
    sys.exit(0)


def detect_pc_ip(robot_host: str) -> str:
    """取通往机器人那块网卡的本机地址。与 app.lan_ip() 同一套办法。"""
    for target in (robot_host, "8.8.8.8"):
        if not target:
            continue
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(1.0)
                sock.connect((target, 9))
                ip = sock.getsockname()[0]
            if ip and not ip.startswith(("127.", "169.254.")):
                return ip
        except OSError:
            continue
    return ""


def main() -> int:
    cfg = Config()
    host = str(cfg.get("robot", "host", default="") or "").strip()
    password = str(cfg.get("robot", "ssh_password", default="") or "")
    if not host or not password:
        print("跳过：还没有配置机器人（先在控制台点「一键配置机器人」）")
        return 0

    lan_conf = cfg.get("link", "lan", default={}) or {}
    try:
        link_port = int(lan_conf.get("port") or 0) or int(cfg.get("server", "port", default=8770))
    except (TypeError, ValueError):
        link_port = 8770
    tls_on = netlink.lan_tls_conf(lan_conf)[0]
    pc_ip = detect_pc_ip(host)
    if not pc_ip:
        print("跳过：探测不到本机局域网地址（是不是没连 Wi-Fi / 网线？）")
        return 0

    url = netlink.lan_url(pc_ip, link_port, lan_conf)
    print(f"机器人：{host}")
    print(f"本机地址：{pc_ip}" + ("（局域网 TLS）" if tls_on else ""))
    print(f"目标地址：{url}")

    res = robotpair.set_server(
        host=host,
        port=int(cfg.get("robot", "ssh_port", default=22) or 22),
        user=str(cfg.get("robot", "ssh_user", default="bxi") or "bxi"),
        password=password,
        ws_url=url,
        expected_fingerprint=str(cfg.get("robot", "ssh_fingerprint", default="") or ""),
        # 只有 wss 才需要改机器人 /etc/hosts 那一行
        lan_ip=pc_ip if tls_on else "",
    )
    for step in res.get("steps") or []:
        mark = "OK" if step.get("ok") else "XX"
        detail = f" · {step.get('detail')}" if step.get("detail") else ""
        print(f"  [{mark}] {step.get('label')}{detail}")
    if res.get("ok"):
        print("地址同步完成，机器人会自动重连。")
        return 0
    print(f"地址同步未完成：{res.get('error') or '未知原因'}")
    if res.get("hint"):
        print(f"  建议：{res['hint']}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
