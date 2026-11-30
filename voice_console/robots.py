"""在线机器人与历史选择。只有当前选中的连接参与语音。"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

HOST_PREFIX = "h:"
IP_PREFIX = "ip:"
# hello 之前的临时 key，? 开头不会和真实 key 撞上
PENDING_PREFIX = "?"

# 界面上最多保留这么多台的历史记录，再多就只是把列表拉长
KNOWN_LIMIT = 12


def clean_text(value: Any) -> str:
    return str(value or "").strip()


def normalize_host(value: Any) -> str:
    """主机名大小写和 .local 后缀不影响设备身份。"""
    text = clean_text(value).lower()
    return re.sub(r"\.local$", "", text)


def derive_key(info: dict[str, Any] | None, ip: str = "") -> str:
    """主机名跨网段保持稳定，缺少主机名的连接用当前网络地址标识。"""
    host = normalize_host((info or {}).get("host"))
    if host:
        return HOST_PREFIX + host
    addr = clean_text(ip)
    return IP_PREFIX + addr if addr else ""


def display_name(info: dict[str, Any] | None, key: str = "", ip: str = "") -> str:
    info = info or {}
    for name in ("name", "host"):
        text = clean_text(info.get(name))
        if text:
            return text
    addr = clean_text(ip)
    if addr:
        return f"机器人 {addr}"
    if key.startswith(IP_PREFIX):
        return "机器人 " + key[len(IP_PREFIX):]
    return "机器人"


def key_label(key: str) -> str:
    key = clean_text(key)
    for prefix in (HOST_PREFIX, IP_PREFIX):
        if key.startswith(prefix):
            return key[len(prefix):]
    return "" if key.startswith(PENDING_PREFIX) else key


def is_local(ip: str) -> bool:
    return clean_text(ip).lower() in (
        "127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1",
    )


def is_placeholder_peer(ip: str, info: dict[str, Any] | None) -> bool:
    """未上报主机名的回环连接不能接管现场设备。"""
    return is_local(ip) and not normalize_host((info or {}).get("host"))


@dataclass
class Peer:
    key: str
    ws: Any = None
    ip: str = ""
    info: dict[str, Any] = field(default_factory=dict)
    since: float = 0.0
    last_seen: float = 0.0
    hello: bool = False

    @property
    def name(self) -> str:
        return display_name(self.info, self.key, self.ip)

    @property
    def host(self) -> str:
        return normalize_host(self.info.get("host"))

    @property
    def version(self) -> str:
        return clean_text(self.info.get("version"))


@dataclass
class Identified:
    peer: Peer
    rekeyed: bool = False
    replaced_ws: Any = None


def needs_adopt(current: str, key: str, known: Iterable[str] = ()) -> bool:
    """已有选择即使离线也保留，只自动接管没有历史记录的选择。"""
    key = clean_text(key)
    if not key:
        return False
    current = clean_text(current)
    if not current:
        return True
    if current == key:
        return False
    return current not in {clean_text(item) for item in (known or ())}


class Registry:
    """在线机器人的登记表。同一时刻只有一个 active。"""

    def __init__(self) -> None:
        self._peers: dict[str, Peer] = {}
        self._seq = 0
        self.active_key = ""

    def all(self) -> list[Peer]:
        return list(self._peers.values())

    def count(self) -> int:
        return len(self._peers)

    def get(self, key: str) -> Peer | None:
        return self._peers.get(clean_text(key))

    def by_ws(self, ws: Any) -> Peer | None:
        if ws is None:
            return None
        for peer in self._peers.values():
            if peer.ws is ws:
                return peer
        return None

    @property
    def active(self) -> Peer | None:
        return self._peers.get(self.active_key)

    def attach(self, ws: Any, ip: str = "", now: float | None = None) -> Peer:
        """新连接先挂个临时 key，等 hello 报上主机名再定身份。"""
        self._seq += 1
        addr = clean_text(ip) or "x"
        key = f"{PENDING_PREFIX}{addr}#{self._seq}"
        peer = Peer(key=key, ws=ws, ip=clean_text(ip), since=now or time.monotonic())
        self._peers[key] = peer
        return peer

    def identify(
        self,
        peer_key: str,
        info: dict[str, Any] | None,
        now: float | None = None,
    ) -> Identified:
        """hello 到了：换成稳定 key。同一台又开了一条连接时，旧的交给调用方关。"""
        peer = self._peers.pop(peer_key, None)
        if peer is None:
            raise KeyError(peer_key)
        peer.info = dict(info or {})
        peer.hello = True
        peer.last_seen = now or time.monotonic()
        new_key = derive_key(peer.info, peer.ip) or peer_key
        replaced_ws = None
        old = self._peers.get(new_key)
        if old is not None and old is not peer:
            # 留着新的，旧的把 ws 置空：它的收尾逻辑按 ws 查不到自己，不会误删新连接
            replaced_ws = old.ws
            old.ws = None
        peer.key = new_key
        self._peers[new_key] = peer
        if self.active_key in (peer_key, new_key):
            self.active_key = new_key
        return Identified(peer=peer, rekeyed=new_key != peer_key, replaced_ws=replaced_ws)

    def drop(self, key: str) -> Peer | None:
        peer = self._peers.pop(clean_text(key), None)
        if peer is not None and self.active_key == peer.key:
            self.active_key = ""
        return peer


    def set_active(self, key: str) -> Peer | None:
        """key 不在线就落空，由调用方解释"选了但没连上"。"""
        key = clean_text(key)
        self.active_key = key if key in self._peers else ""
        return self.active

    def listing(self, known: Iterable[dict[str, Any]] = ()) -> list[dict[str, Any]]:
        """在线的前排，离线但见过的排后面。"""
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for peer in sorted(self._peers.values(), key=lambda p: (p.since or 0.0)):
            seen.add(peer.key)
            rows.append({
                "key": peer.key,
                "name": peer.name,
                "ip": peer.ip,
                "host": peer.host,
                "version": peer.version,
                "online": True,
                "active": peer.key == self.active_key,
                "ready": peer.hello,
                "since": round(peer.since, 1),
                "last_seen": "",
            })
        for item in known or ():
            if not isinstance(item, dict):
                continue
            key = clean_text(item.get("key"))
            if not key or key in seen:
                continue
            seen.add(key)
            rows.append({
                "key": key,
                "name": clean_text(item.get("name")) or key_label(key),
                "ip": clean_text(item.get("ip")),
                "host": clean_text(item.get("host")),
                "version": clean_text(item.get("version")),
                "online": False,
                "active": False,
                "ready": False,
                "since": 0,
                "last_seen": clean_text(item.get("last_seen")),
            })
        return rows


def should_follow(current: str, old_key: str, new_key: str) -> bool:
    """hello 补齐主机名时，让选中的连接继续使用其正式标识。"""
    current = clean_text(current)
    return bool(current) and current == clean_text(old_key) and current != clean_text(new_key)


def merge_known(
    known: Iterable[dict[str, Any]] | None,
    peer: Peer,
    stamp: str = "",
    keep: str = "",
) -> tuple[list[dict[str, Any]], bool]:
    """淘汰历史记录时保留用户当前选中的设备。"""
    rows = [
        dict(item) for item in (known or ())
        if isinstance(item, dict) and clean_text(item.get("key"))
    ]
    fresh = {
        "key": peer.key,
        "name": peer.name,
        "host": peer.host,
        "ip": peer.ip,
        "version": peer.version,
        "last_seen": clean_text(stamp) or time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    out: list[dict[str, Any]] = []
    hit = False
    for row in rows:
        if clean_text(row.get("key")) == peer.key:
            hit = True
            merged = dict(row)
            # 空值不覆盖旧值：设备号一时读不到时别把历史抹成空串
            for name, value in fresh.items():
                if value not in ("", None):
                    merged[name] = value
            out.append(merged)
        else:
            out.append(row)
    if not hit:
        out.append(fresh)
    out.sort(key=lambda item: clean_text(item.get("last_seen")))
    trimmed = out[-KNOWN_LIMIT:]
    keep = clean_text(keep)
    if keep and keep not in {clean_text(item.get("key")) for item in trimmed}:
        pinned = next((item for item in out if clean_text(item.get("key")) == keep), None)
        if pinned is not None:
            trimmed = [pinned] + trimmed[-(KNOWN_LIMIT - 1):]
    return trimmed, trimmed != rows
