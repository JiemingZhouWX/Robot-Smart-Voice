"""实时语音模型的公共骨架。

两家协议都遵循 Realtime 事件语义，差异只在：地址、鉴权头、会话建立事件名、
字段路径、以及下行事件命名。子类只需填这几处。
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import os
import re
import time
import uuid
from typing import Any, Awaitable, Callable

import websockets

log = logging.getLogger(__name__)

OnEvent = Callable[[dict[str, Any]], Awaitable[None]]


def _status_of(exc: BaseException) -> int | None:
    """从 websockets 各版本异常里取出 HTTP 状态码。"""
    for attr in ("status_code",):
        code = getattr(exc, attr, None)
        if isinstance(code, int):
            return code
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    return code if isinstance(code, int) else None


async def ws_connect(url: str, headers: dict[str, str], timeout: float = 25.0):
    """兼容 websockets 新旧版本的请求头关键字，并把失败原因翻成人话。

    代理：websockets >= 14 默认会读取 HTTPS_PROXY / ALL_PROXY 环境变量。
    豆包在境内，走本机代理时常表现为 "timed out during opening handshake"
    （代理接受了 TCP 却不转发），所以这里默认强制直连。
    确实需要代理时，设环境变量 VOICE_WS_PROXY=http://127.0.0.1:7890。
    """
    params = inspect.signature(websockets.connect).parameters
    kwargs: dict[str, Any] = {
        "max_size": None,
        "ping_interval": 20,
        "open_timeout": timeout,
    }
    if "additional_headers" in params:
        kwargs["additional_headers"] = headers
    else:  # websockets < 13
        kwargs["extra_headers"] = headers

    if "proxy" in params:  # websockets >= 14
        kwargs["proxy"] = os.environ.get("VOICE_WS_PROXY") or None

    started = time.monotonic()
    try:
        return await websockets.connect(url, **kwargs)
    except TimeoutError as exc:
        ms = int((time.monotonic() - started) * 1000)
        raise RuntimeError(
            f"握手超时（{ms} ms / 上限 {timeout:.0f}s）：TCP、TLS 或 WebSocket 升级没有在时限内完成。"
            "这不是 API Key 的问题（Key 错误会立刻返回 HTTP 401）。"
            "多为网络到该域名抖动，或系统代理 / VPN 拦截了 wss；可稍后重试。"
        ) from exc
    except OSError as exc:
        ms = int((time.monotonic() - started) * 1000)
        raise RuntimeError(f"无法建立连接（{ms} ms）：{exc}。请检查本机网络与 DNS。") from exc
    except Exception as exc:  # noqa: BLE001
        status = _status_of(exc)
        if status in (401, 403):
            raise RuntimeError(
                f"鉴权失败（HTTP {status}）：API Key 无效、已过期，"
                "或该账号尚未开通「端到端实时语音」服务。请到火山引擎控制台核对。"
            ) from exc
        if status == 404:
            raise RuntimeError(
                f"接口不存在（HTTP {status}）：{url} 可能已变更，"
                "或当前账号没有该模型的访问权限。"
            ) from exc
        if status is not None:
            raise RuntimeError(f"服务端拒绝握手（HTTP {status}）：{exc}") from exc
        raise


class VoiceSession:
    """一次实时语音会话。子类实现协议差异。"""

    id = "base"
    display_name = "base"

    # 子类覆盖
    audio_out_rate = 24000
    supports_text_inject = True

    def __init__(self, cfg: dict[str, Any], on_event: OnEvent) -> None:
        self.cfg = cfg
        self.on_event = on_event
        self._ws = None
        self._recv_task: asyncio.Task | None = None
        self._closed = False
        self._ready = asyncio.Event()
        self._sent_bytes = 0
        self._recv_frames = 0
        # 云端 session.created 里声明的输出采样率；取不到为 None
        self.declared_rate: int | None = None

    # ---------- 子类实现 ----------
    def _url(self) -> str:
        raise NotImplementedError

    def _headers(self) -> dict[str, str]:
        raise NotImplementedError

    def _session_event(self) -> dict[str, Any]:
        raise NotImplementedError

    # ---------- 生命周期 ----------
    async def connect(self) -> None:
        self._ws = await ws_connect(self._url(), self._headers())
        await self._send(self._session_event())
        self._recv_task = asyncio.create_task(self._recv_loop(), name=f"{self.id}-recv")
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=15.0)
        except asyncio.TimeoutError as exc:
            await self.close()
            raise RuntimeError("会话建立超时：服务端未返回会话就绪事件") from exc

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001 - 关闭链路不应抛错
                pass
        if self._recv_task is not None:
            self._recv_task.cancel()
            try:
                await self._recv_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._recv_task = None

    # ---------- 上行 ----------
    async def _send(self, payload: dict[str, Any]) -> None:
        if self._ws is None:
            raise RuntimeError("会话未连接")
        payload.setdefault("event_id", "evt_" + uuid.uuid4().hex[:16])
        await self._ws.send(json.dumps(payload, ensure_ascii=False))

    async def send_audio(self, pcm: bytes) -> None:
        if self._ws is None or self._closed:
            return
        self._sent_bytes += len(pcm)
        await self._send({
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(pcm).decode("ascii"),
        })

    async def send_text(self, text: str) -> None:
        if not self.supports_text_inject:
            return
        await self._send({
            "type": "conversation.item.create",
            "item": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": text}],
            },
        })
        await self._send({"type": "response.create"})

    async def interrupt(self) -> None:
        """打断当前播报（用户插话 / 人工点击打断）。"""
        if self._ws is None or self._closed:
            return
        try:
            await self._send({"type": "response.cancel"})
        except Exception:  # noqa: BLE001
            pass

    # ---------- 下行 ----------
    async def _recv_loop(self) -> None:
        assert self._ws is not None
        try:
            async for raw in self._ws:
                if isinstance(raw, (bytes, bytearray)):
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    log.warning("[%s] 非 JSON 帧: %.120s", self.id, raw)
                    continue
                self._recv_frames += 1
                await self.handle_event(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if not self._closed:
                await self.on_event({"type": "error", "message": f"接收中断：{exc}", "fatal": True})

    async def handle_event(self, event: dict[str, Any]) -> None:
        raise NotImplementedError

    # ---------- 工具 ----------
    async def emit(self, payload: dict[str, Any]) -> None:
        await self.on_event(payload)

    @staticmethod
    def _declared_rate(payload: dict[str, Any]) -> int | None:
        """从会话回执里取"云端实际的输出采样率"。

        两家协议的嵌套不一样，这里做一处宽容解析：
          * 对象：audio.output.format.rate / sample_rate
          * 字符串：output_audio_format（如 "pcm" / "pcm_24000"）里的数字
        取不到返回 None —— 拿不到**不等于**格式错，只有明确写了别的数字，
        才由 app 侧告警并拒绝把音频推给机器人（机器人固定按 24 kHz 播放，
        16 kHz 的流会表现为"音调变高、语速变快"，而且没有任何报错）。
        """
        if not isinstance(payload, dict):
            return None
        candidates = [
            ((payload.get("audio") or {}).get("output") or {}).get("format"),
            payload.get("output_audio_format"),
            payload.get("format"),
        ]
        for item in candidates:
            rate: Any = None
            if isinstance(item, dict):
                rate = item.get("rate") or item.get("sample_rate")
            elif isinstance(item, str):
                nums = re.findall(r"\d{4,6}", item)
                rate = nums[-1] if nums else None
            if rate:
                try:
                    return int(rate)
                except (TypeError, ValueError):
                    continue
        return None

    @staticmethod
    def _decode_audio(delta: str) -> bytes:
        try:
            return base64.b64decode(delta)
        except (ValueError, TypeError):
            return b""
