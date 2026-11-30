"""当前连接机器人：一台电脑同一时刻只让一台机器人响应语音。

现场问题：同一网络里两台已配置的机器人同时在线，点「开启实时语音」之后
第一台和第二台交替应答。根因不在语音链路，而在通道的接管方式：

    若只留"最后连上来的那一条"，后来的会把前一条 close 掉；
    机器人端断了就重连（1 秒起、×1.8、最长 10 秒，成功一次就把退避重置成 1 秒）。
    于是两台互相把对方踢下线，差不多一秒轮一次，谁在说话全看谁刚重连上。

这一层把「接入」和「选中」拆开：

  * 所有在线的机器人都登记进 Registry，列表随时可看；
  * 同一时刻只有一台是 active —— 它的麦克风才会上行、音频才会下发；
  * 其余进「待接入」：连接保留（不踢，踢了就会重连打架）、采集关闭、
    上行帧在服务端直接丢弃；
  * 谁当 active 只由三件事决定：用户手动切、选中的那台自己重连、
    第一次使用（还没选过 / 配置里存的是别的电脑留下的 key）。

选中的机器人掉线时**绝不自动改选别人** —— 那正是"交替响应"的来源。宁可
界面上摆一句"当前机器人离线"，也不要替用户做决定。

纯计算：不 import asyncio / fastapi / paramiko，websocket 只当不透明对象持有，
所以可以脱离服务器在探针里把各种边界（重连、重复 hello、离线、改名）跑一遍。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

# key 的两种来源：主机名（稳定，跨网络不变）和 IP（拿不到主机名时兜底）。
# 前缀写进 key 里，是为了升级老配置时一眼能看出"这条是 IP 兜底、可能已过期"。
HOST_PREFIX = "h:"
IP_PREFIX = "ip:"
# hello 之前的临时 key。带 ? 开头，永远不可能和真实 key 撞上。
PENDING_PREFIX = "?"

# 配置里最多记多少台机器人：现场一个门店不会超过这个数，
# 留太多只会让配置越滚越大、界面越拉越长。
KNOWN_LIMIT = 12


def clean_text(value: Any) -> str:
    return str(value or "").strip()


def normalize_host(value: Any) -> str:
    """主机名规范化：小写、去掉 .local 后缀。

    机器人端上报的是 `os.uname().nodename`，现场有人手工改过 /etc/hostname
    成 `ELF3-119.local` 之类，不规范化就会变成两个 key、列表里出现两台同名机器。
    """
    text = clean_text(value).lower()
    text = re.sub(r"\.local$", "", text)
    return text


def derive_key(info: dict[str, Any] | None, ip: str = "") -> str:
    """从 hello 上报的信息里算出这台机器人的稳定标识。

    优先主机名：ELF3 的主机名是出厂/装机时写死的（elf3-119 / elf3-112），
    换网段、换 Wi-Fi 都不变，正好用来做"同一台"的判断。IP 会变，只在拿不到
    主机名（老 agent、异常上报）时兜底。
    """
    host = normalize_host((info or {}).get("host"))
    if host:
        return HOST_PREFIX + host
    addr = clean_text(ip)
    if addr:
        return IP_PREFIX + addr
    return ""


def display_name(info: dict[str, Any] | None, key: str = "", ip: str = "") -> str:
    """给人看的名字：机器人自己报的名字 → 主机名 → 地址 → 兜底。"""
    info = info or {}
    for field_name in ("name", "host"):
        text = clean_text(info.get(field_name))
        if text:
            return text
    addr = clean_text(ip)
    if addr:
        return f"机器人 {addr}"
    if key.startswith(IP_PREFIX):
        return "机器人 " + key[len(IP_PREFIX):]
    return "机器人"


def key_label(key: str) -> str:
    """把 key 还原成一句能看懂的话（只在没有更好信息时用）。"""
    key = clean_text(key)
    if key.startswith(HOST_PREFIX):
        return key[len(HOST_PREFIX):]
    if key.startswith(IP_PREFIX):
        return key[len(IP_PREFIX):]
    if key.startswith(PENDING_PREFIX):
        return ""
    return key


def is_local(ip: str) -> bool:
    """这个连接是不是从本机回环来的。"""
    return clean_text(ip).lower() in (
        "127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1",
    )


def is_probe(ip: str, info: dict[str, Any] | None) -> bool:
    """本机回环 + 连主机名都没报：这是调试用的假机器人，不是真机。

    为什么单独拎出来：真机一定会上报 `host`（os.uname().nodename），而各种
    自检脚本、老探针连上来只发一个 `{"type":"hello"}` 甚至只带个 `mic`。
    这类连接如果参与"第一台上线自动接管"，一次自检就能把用户真实的选择挤掉，
    下次开机界面显示"选中的机器人不在线"——现场根本想不到是自检干的。
    所以：不接管、不写历史；用户真想选它，列表里点一下照样能选。
    """
    return is_local(ip) and not normalize_host((info or {}).get("host"))


@dataclass
class Peer:
    """一条机器人连接。ws 只持有不解释，便于纯计算层复用。"""

    key: str
    ws: Any = None
    ip: str = ""
    info: dict[str, Any] = field(default_factory=dict)
    since: float = 0.0
    last_seen: float = 0.0
    hello: bool = False          # 有没有上报身份（false = 还在 pending）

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
    """identify() 的结果：换完 key 的连接 + 被顶掉的旧连接。"""

    peer: Peer
    rekeyed: bool = False
    replaced_ws: Any = None


def needs_adopt(current: str, key: str, known: Iterable[str] = ()) -> bool:
    """这台机器人刚上线，要不要直接把它定为当前机器人。

    只在两种情况下"替用户做主"，且都是幂等的（选完就落盘，不会再来一次）：

      1. 还没选过（首次使用、或者用户从没点过）；
      2. 存着的 key 在这台电脑上**从来没出现过**（换电脑、重装、机器人重做过
         系统导致主机名变了）。这种情况如果不接管，界面会一直停在"当前机器人
         不在线"，而列表里明明有一台在跑，用户点一下才能用——多绕一步。

    已经选过、而且是见过的 key：一律不动。掉线就显示掉线，等用户自己切。
    """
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

    # ---------------- 查询 ----------------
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

    # ---------------- 登记 ----------------
    def attach(self, ws: Any, ip: str = "", now: float | None = None) -> Peer:
        """新连接先按 IP 挂一个临时 key，等 hello 报上主机名再定身份。"""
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
        """hello 到了：算出稳定 key，必要时把 pending key 迁过去。

        同一台机器人又开了一条连接（旧 socket 还没被判定超时）时，新连接顶上，
        旧的那条交还给调用方去 close —— 不在这里关，是因为这一层不碰 I/O。
        """
        peer = self._peers.pop(peer_key, None)
        if peer is None:
            raise KeyError(peer_key)
        info = dict(info or {})
        peer.info = info
        peer.hello = True
        peer.last_seen = now or time.monotonic()
        new_key = derive_key(info, peer.ip) or peer_key
        replaced_ws = None
        old = self._peers.get(new_key)
        if old is not None and old is not peer:
            # 同一个 key 已经有一条连接：留新的，旧的标记成"已被顶掉"。
            # 把 old.ws 置空，旧连接的收尾逻辑 by_ws 就查不到它，不会误删新连接。
            replaced_ws = old.ws
            old.ws = None
        peer.key = new_key
        self._peers[new_key] = peer
        if self.active_key == peer_key or self.active_key == new_key:
            self.active_key = new_key
        return Identified(peer=peer, rekeyed=new_key != peer_key, replaced_ws=replaced_ws)

    def drop(self, key: str) -> Peer | None:
        peer = self._peers.pop(clean_text(key), None)
        if peer is not None and self.active_key == peer.key:
            self.active_key = ""
        return peer

    def detach(self, ws: Any) -> Peer | None:
        """连接断开：按 ws 找回登记项再摘掉。

        用 ws 而不是 key 来定位 —— 同一台机器人重连时 key 不变，但旧连接
        的收尾不能把新连接一起删掉。
        """
        peer = self.by_ws(ws)
        if peer is None:
            return None
        return self.drop(peer.key)

    def set_active(self, key: str) -> Peer | None:
        """指定 active。key 不在线就落成空（"选了但没连上"由调用方表达）。"""
        key = clean_text(key)
        self.active_key = key if key in self._peers else ""
        return self.active

    # ---------------- 列表 ----------------
    def listing(self, known: Iterable[dict[str, Any]] = ()) -> list[dict[str, Any]]:
        """给界面的列表：在线的排前面，离线但见过的排后面。"""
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


def should_follow(current: str, old_key: str, ip: str, new_key: str) -> bool:
    """这台机器人换了标识，当前选择要不要跟着走。

    典型场景：老 agent 不报主机名，选择被存成 ip:192.168.1.51；升级后它报了
    主机名，key 变成 h:elf3-119。不跟着走的话，用户明明选着这台机器人，
    升级完界面却显示"选中的机器人不在线"，还得再点一次。

    只认"同一台"的两种证据：key 没变（pending → 稳定 key 的那一跳），
    或者旧 key 就是这台机器人 IP 对应的那个。
    """
    current = clean_text(current)
    if not current or clean_text(new_key) == clean_text(old_key):
        return False
    ip_key = IP_PREFIX + clean_text(ip) if clean_text(ip) else ""
    return current in {clean_text(old_key), ip_key}


def merge_known(
    known: Iterable[dict[str, Any]] | None,
    peer: Peer,
    stamp: str = "",
    keep: str = "",
) -> tuple[list[dict[str, Any]], bool]:
    """把一台机器人记进"见过"的历史，返回 (新列表, 有没有变化)。

    历史的作用只有一个：机器人关机了界面上还能看到它、点得到它，
    而不是"列表忽然空了，只能等它重新上线才知道它叫什么"。

    keep 是当前选中的 key：历史满了要淘汰时，绝不能把当前这台挤出去 ——
    一旦被挤掉，下次它上线就会被当成"没见过的 key"，反而可能触发重新接管。
    """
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
            # 空值不覆盖旧值：机器人换了屏幕设备、版本号一时读不到时，
            # 别把历史里记着的信息抹成空串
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
