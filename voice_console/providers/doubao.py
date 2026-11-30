"""豆包 · 端到端实时语音 3.0（Seeduplex）。

协议要点：
  * 地址 wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue
  * 鉴权头 X-Api-Key
  * 建会话用 session.create，模型号固定 1.2.6.1
  * 输入 16 kHz PCM，输出 24 kHz pcm_s16le
  * 下行事件名与 OpenAI Realtime 不同：response.output_audio.delta / response.output_text.delta
  * 依赖上行音频保活：麦克风静音时必须发 input_audio_mute.commit
  * 唱歌能力：session.create 顶层 extension.dialog.extra.enable_music，
    开启后模型被要求唱歌时会真的带旋律唱（官方协议：专有能力统一走 extension 透传，
    结构与官方 python3.7_duplex_demo 一致）。官方提示唱歌效果最好的音色是
    Vivi 2.0 / 小何 2.0 / 云舟 2.0 / 小天 2.0（见火山引擎「音色列表」文档），
    其他音色也会唱，效果以实测为准。
"""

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
                    # ⚠️ 注意：voice / speed / loudness 属于 audio.output，
                    # 不是 session 顶层。放在顶层服务端会静默忽略，永远用官方
                    # 默认音色——表现就是"界面上换了音色、存也存住了，说话还是
                    # 原来那个声音"。官方 session.create 示例即此结构。
                    "output": {
                        "format": {"type": "pcm_s16le", "rate": 24000},
                        "voice": self.cfg.get("voice") or "zh_female_vv_uranus_bigtts",
                        "speed": int(self.cfg.get("speed", 0) or 0),
                        "loudness": int(self.cfg.get("loudness", 0) or 0),
                    },
                },
            },
        }
        # 唱歌能力：enable_music 走顶层 extension（官方专有能力透传通道），
        # 开启后模型从曲库检索唱歌数据辅助演唱。默认开启，models.doubao.enable_music
        # 可关（false = 只说话不唱歌）。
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
                # 豆包 echo 里不一定带 model/voice，缺省用已知值兜底
                payload = event.get("session") or {}
                self.declared_rate = self._declared_rate(payload)
                await self.emit({
                    "type": "session_info",
                    "model": str(payload.get("model") or self.MODEL_ID),
                    "voice": str(payload.get("voice") or self.cfg.get("voice") or ""),
                    # 把回执里声明的输出采样率一并上报，由 app 校验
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
            # status_code=20000002 表示模型识别到用户退出意图
            if str(event.get("status_code", "")) == "20000002":
                await self.emit({"type": "user_exit"})
            await self.emit({"type": "assistant_speaking", "speaking": False})
            return

        if etype == "response.output_text.delta":
            text = event.get("delta") or ""
            if text:
                await self.emit({"type": "assistant_text", "text": text, "mode": "append"})
            return

        if etype in ("conversation.item.input_audio_transcription.started",):
            await self.emit({"type": "speech_started"})
            return

        if etype == "conversation.item.input_audio_transcription.delta":
            text = event.get("delta") or ""
            if text:
                await self.emit({"type": "user_text", "text": text, "mode": "append"})
            return

        if etype == "conversation.item.input_audio_transcription.completed":
            # 豆包的最终转写字段叫 text（不是 transcript），两者都兼容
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

    async def mute(self) -> None:
        """麦克风静音时告知服务端，避免上行超时。

        说明：当前**未启用** —— 静音是用"发静音帧"实现的（上行仍按
        20 ms 节奏送数据），这条 input_audio_mute.commit 是豆包官方的保活手段，
        留着是给"完全停发上行"的方案备用。启用前需要实测它是否会截断当前轮。
        """
        try:
            await self._send({"type": "input_audio_mute.commit"})
        except Exception:  # noqa: BLE001
            pass

    async def unmute(self) -> None:
        """解除静音（当前未启用，见 mute() 的说明）。"""
        try:
            await self._send({"type": "input_audio_unmute.commit"})
        except Exception:  # noqa: BLE001
            pass

    async def speak_text(self, text: str) -> None:
        """直接指定文本让模型说出来（官方 speech_text_buffer 通道）。

        这是官方协议里"流式打招呼，或不需要模型闲聊结果、希望直接指定文本
        合成音频"的专用事件（与官方 duplex demo 的 send_greeting 同构）：
        纯 TTS 输出，不触发模型回复、不进对话轮。点歌/音乐播报用它替代
        机器人离线 TTS（/tts/say 的订阅方在 bxi-voice 里，被停后 say 无声），
        音色就是小纤当前的云端音色，走模型正常下行通路。
        """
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
