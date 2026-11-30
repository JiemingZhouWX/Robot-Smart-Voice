"""豆包双工实时语音协议。"""

from __future__ import annotations

import uuid
from typing import Any

from .base import VoiceSession


class DoubaoSession(VoiceSession):
    id = "doubao"
    display_name = "豆包 · Seeduplex"
    audio_out_rate = 24000
    supports_text_inject = False
    MODEL_ID = "1.2.6.1"

    def _url(self) -> str:
        return "wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue"

    def _headers(self) -> dict[str, str]:
        return {
            "X-Api-Key": self.cfg["api_key"],
            "X-Api-Connect-Id": str(uuid.uuid4()),
        }

    def _session_event(self) -> dict[str, Any]:
        event: dict[str, Any] = {
            "type": "session.create",
            "session": {
                "model": self.MODEL_ID,
                "instructions": self.cfg.get("instructions", ""),
                "audio": {
                    "input": {"format": {"type": "pcm", "rate": 16000}},
                    # voice / speed / loudness 属于 audio.output。放 session 顶层
                    # 服务端会静默忽略，表现是"换了音色、存也存住了，声音没变"。
                    "output": {
                        "format": {"type": "pcm_s16le", "rate": 24000},
                        "voice": self.cfg.get("voice") or "zh_female_vv_uranus_bigtts",
                        "speed": int(self.cfg.get("speed", 0) or 0),
                        "loudness": int(self.cfg.get("loudness", 0) or 0),
                    },
                },
            },
        }
        # enable_music 走顶层 extension，专有能力都从这里透传
        event["extension"] = {
            "asr": {},
            "tts": {},
            "dialog": {
                "extra": {
                    "enable_music": bool(self.cfg.get("enable_music", True)),
                },
            },
        }
        return event

    async def handle_event(self, event: dict[str, Any]) -> None:
        etype = str(event.get("type", ""))

        if etype in ("session.created", "session.updated"):
            self._ready.set()
            if etype == "session.created":
                payload = event.get("session") or {}
                self.declared_rate = self._declared_rate(payload)
                await self.emit({
                    "type": "session_info",
                    # 回执里不一定带 model/voice，缺省用已知值兜底
                    "model": str(payload.get("model") or self.MODEL_ID),
                    "voice": str(payload.get("voice") or self.cfg.get("voice") or ""),
                    "rate": self.declared_rate,
                })
            return

        if etype == "session.closed":
            await self.emit({"type": "remote_closed"})
            return

        if etype == "response.output_audio.delta":
            pcm = self._decode_audio(event.get("delta") or "")
            if pcm:
                await self.emit({"type": "audio", "pcm": pcm})
            return

        if etype == "response.output_audio.started":
            await self.emit({"type": "assistant_speaking", "speaking": True})
            return

        if etype == "response.output_audio.done":
            # 20000002 = 模型识别到用户想结束
            if str(event.get("status_code", "")) == "20000002":
                await self.emit({"type": "user_exit"})
            await self.emit({"type": "assistant_speaking", "speaking": False})
            return

        if etype == "response.output_text.delta":
            text = event.get("delta") or ""
            if text:
                await self.emit({"type": "assistant_text", "text": text, "mode": "append"})
            return

        if etype == "conversation.item.input_audio_transcription.started":
            await self.emit({"type": "speech_started"})
            return

        if etype == "conversation.item.input_audio_transcription.delta":
            text = event.get("delta") or ""
            if text:
                await self.emit({"type": "user_text", "text": text, "mode": "append"})
            return

        if etype == "conversation.item.input_audio_transcription.completed":
            # 豆包的最终转写字段叫 text，部分回执用 transcript，两个都认
            await self.emit({
                "type": "user_text",
                "text": event.get("text") or event.get("transcript") or "",
                "mode": "final",
            })
            return

        if etype in ("conversation.item.input_audio_transcription.failed",
                     "response.function_call_arguments.done"):
            await self.emit({"type": "log", "message": f"服务端事件：{etype}"})
            return

        if etype == "response.done":
            await self.emit({"type": "turn_done"})
            return

        if etype == "error":
            err = event.get("error") or event
            message = err.get("message") or str(event.get("message") or err)
            code = err.get("code") or event.get("code") or ""
            await self.emit({
                "type": "error",
                "message": f"[{code}] {message}" if code else str(message),
                "fatal": False,
            })
            return


    async def speak_text(self, text: str) -> None:
        """通过当前音色直接播报，不创建对话轮次。"""
        clean = " ".join(str(text or "").split())[:200]
        if not clean:
            return
        speech_id = uuid.uuid4().hex
        await self._send({
            "type": "speech_text_buffer.append",
            "speech_id": speech_id,
            "text": clean,
        })
        await self._send({
            "type": "speech_text_buffer.commit",
            "speech_id": speech_id,
            "text": "",
        })
