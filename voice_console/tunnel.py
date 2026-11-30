"""跨网络方案：一条从机器人主动外连到本机的加密隧道。

本机没有公网 IP 也能用，因为方向是"机器人 → 外网 → 本机"，只需出站连接。
只有一种：cloudflared quick tunnel（零配置，自动生成 https 地址，
每次开启地址都会变，变完由看门狗自动同步给机器人）。不提供手动填写公网地址。
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
TOOLS_DIR = BASE_DIR / "tools"
URL_RE = re.compile(r"https://(?!api\.|admin\.|www\.|docs\.)[-a-z0-9]+\.trycloudflare\.com")


def find_cloudflared() -> str | None:
    exe = "cloudflared.exe" if sys.platform == "win32" else "cloudflared"
    local = TOOLS_DIR / exe
    if local.exists():
        return str(local)
    found = shutil.which("cloudflared")
    return found


class Tunnel:
    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self.public_url = ""
        self.error = ""
        self.running = False
        # start/stop 全部串行化。以前两条 start 并发（手动切换 + 重试）
        # 会起两个 cloudflared、互相覆盖 _proc/_reader，状态一团糟。
        self._lock = asyncio.Lock()

    def binary(self) -> str | None:
        return find_cloudflared()

    def alive(self) -> bool:
        """cloudflared 进程还活着吗；从没起过进程视为 True。"""
        return self._proc is None or self._proc.returncode is None

    async def start(self, local_port: int) -> dict[str, Any]:
        """起一条 quick tunnel，拿到公网地址就算成功。

        两处稳定性修复：
        * 默认协议（QUIC，走 UDP）起不来时自动换 --protocol http2（走 TCP）
          再试一次 —— 不少现场网络掐 UDP，QUIC 隧道时好时坏，这正是
          "切了公网有时连得上有时连不上"的来源之一；
        * 超时/失败把进程收干净再返回，不再留下孤儿 cloudflared ——
          孤儿会在后台悄悄把 public_url 补上，把状态搅乱。
        """
        async with self._lock:
            if self.running and self.public_url and self.alive():
                return {"ok": True, "url": self.public_url}
            await self._kill()
            binary = self.binary()
            if not binary:
                return {
                    "ok": False,
                    "error": "未检测到 cloudflared",
                    "hint": (
                        "安装方式：winget install --id Cloudflare.cloudflared "
                        "或把 cloudflared.exe 放到 voice_console/tools/ 目录。"
                    ),
                }
            result: dict[str, Any] = {"ok": False, "error": "隧道启动超时", "hint": "检查网络后重试"}
            for protocol in ("", "http2"):
                result = await self._start_once(binary, local_port, protocol)
                if result.get("ok"):
                    return result
                log.info("隧道（%s）没起来：%s", protocol or "quic", result.get("error"))
            return result

    async def _start_once(self, binary: str, local_port: int, protocol: str) -> dict[str, Any]:
        self.error = ""
        args = [binary, "tunnel", "--url", f"http://127.0.0.1:{local_port}", "--no-autoupdate"]
        if protocol:
            args += ["--protocol", protocol]
        self._proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self._reader = asyncio.create_task(self._read_output())
        for _ in range(60):
            await asyncio.sleep(0.5)
            if self.public_url:
                self.running = True
                return {"ok": True, "url": self.public_url}
            if self._proc.returncode is not None:
                break
        if not self.public_url:
            await self._kill()
            self.running = False
            return {"ok": False, "error": self.error or "隧道启动超时", "hint": "检查网络后重试"}
        # URL 在最后一拍才到：也算成功，进程继续跑
        self.running = True
        return {"ok": True, "url": self.public_url}

    async def _kill(self) -> None:
        """收掉 reader 与进程（不判状态，可重复调用）。"""
        if self._reader is not None:
            self._reader.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._reader
            self._reader = None
        if self._proc is not None:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=5)
            except Exception:  # noqa: BLE001
                with suppress(Exception):
                    self._proc.kill()
            self._proc = None

    async def _read_output(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                line = await self._proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                match = URL_RE.search(text)
                if match and not self.public_url:
                    self.public_url = match.group(0)
                    log.info("隧道已建立：%s", self.public_url)
                elif "ERR" in text or "error" in text.lower():
                    self.error = text[:200]
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)

    async def stop(self) -> None:
        async with self._lock:
            self.running = False
            self.public_url = ""
            await self._kill()


def ws_url(public_url: str) -> str:
    if not public_url:
        return ""
    base = public_url.replace("https://", "wss://").replace("http://", "ws://").rstrip("/")
    return base + "/robot"
