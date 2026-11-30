"""通义 Qwen-Audio-3.1-Realtime-Flash（阿里云百炼）。

协议要点：
  * 地址 wss://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime?model=...
    未填业务空间时退回公共域名 dashscope.aliyuncs.com
  * 鉴权头 Authorization: Bearer <API Key>
  * 建会话用 session.update，音频格式是 session 顶层的 input_audio_format / output_audio_format
  * 输入 16 kHz PCM，输出 24 kHz PCM
  * 下行事件名走 OpenAI 风格：response.audio.delta / response.audio_transcript.delta
"""

from __future__ import annotations

from typing import Any

from .base import VoiceSession


class QwenSession(VoiceSession):
    id = "qwen"
    display_name = "通义 · Qwen-Audio-3.1-Realtime-Flash"
    audio_out_rate = 24000
    supports_text_inject = True
    MODEL_ID = "qwen-audio-3.1-realtime-flash"

    def _url(self) -> str:
        cfg = self.cfg
        workspace = (cfg.get("workspace_id") or "").strip()
        region = (cfg.get("region") or "cn-beijing").strip()
        if workspace:
            return (
                f"wss://{workspace}.{region}.maas.aliyuncs.com"
                f"/api-ws/v1/realtime?model={self.MODEL_ID}"
            )
        if region == "ap-southeast-1":
            host = "dashscope-intl.aliyuncs.com"
        else:
            host = "dashscope.aliyuncs.com"
        return f"wss://{host}/api-ws/v1/realtime?model={self.MODEL_ID}"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.cfg['api_key']}",
            "user-agent": "elf3-voice-console/1.0",
        }

    def _session_event(self) -> dict[str, Any]:
        cfg = self.cfg
        # 轮次检测固定为智能判停（语义 + 声学），静音判停、情绪增强、
        # 上下文轮数一律走默认值。这三项以前放在界面上，但只有 server_vad 才吃
        # silence_ms，改错组合还会让云端判停变迟钝；现在只保留一条稳妥策略，
        # 想调只能改这里（界面不再暴露，也不再读旧配置里的同名键）。
        turn_detection: dict[str, Any] = {
            "type": "smart_turn_v2",
            "threshold": 0.5,
            "silence_duration_ms": 700,
        }
        session: dict[str, Any] = {
            "modalities": ["text", "audio"],
            "voice": cfg.get("voice") or "longanqian_v3.1",
            "instructions": cfg.get("instructions", ""),
            "speech_rate": float(cfg.get("speech_rate", 1.0) or 1.0),
            "enable_speech_emotion": True,
            "max_history_turns": 20,
            "input_audio_format": "pcm",
            # 输出采样率由服务端固定为 24 kHz；协议里只声明容器 "pcm"，
            # 所以本类的 audio_out_rate = 24000 就是这条通路的约定值。
            # app 侧会用云端回执里的 rate 做校验，不一致就拒绝把音频推给机器人
            # （机器人端 aplay 固定 -r 24000，改不了）。
            "output_audio_format": "pcm",
            "turn_detection": turn_detection,
            # 安全策略：不下发 tools，也不开联网搜索
        }
        lang = (cfg.get("input_language") or "zh").strip()
        if lang:
            session["input_audio_transcription"] = {"language": lang}
        return {"type": "session.update", "session": session}

    async def handle_event(self, event: dict[str, Any]) -> None:
        etype = str(event.get("type", ""))

        if etype in ("session.created", "session.updated"):
            self._ready.set()
            if etype == "session.created":
                # 把云端 echo 的会话参数往外报，前端据此展示"云端确认的模型/音色"
                payload = event.get("session") or {}
                self.declared_rate = self._declared_rate(payload)
                await self.emit({
                    "type": "session_info",
                    "model": str(payload.get("model") or self.MODEL_ID),
                    "voice": str(payload.get("voice") or self.cfg.get("voice") or ""),
                    # 能取到就上报，取不到为 None（不视为错误）
                    "rate": self.declared_rate,
                })
            if etype == "session.updated":
                await self.emit({"type": "log", "message": "会话配置已生效"})
            return

        if etype == "response.audio.delta":
            pcm = self._decode_audio(event.get("delta") or "")
            if pcm:
                await self.emit({"type": "audio", "pcm": pcm})
            return

        if etype == "response.created":
            await self.emit({"type": "assistant_speaking", "speaking": True})
            return

        if etype == "response.audio.done":
            await self.emit({"type": "assistant_speaking", "speaking": False})
            return

        if etype in ("response.audio_transcript.delta", "response.text.delta"):
            text = event.get("delta") or ""
            if text:
                await self.emit({"type": "assistant_text", "text": text, "mode": "append"})
            return

        if etype == "conversation.item.input_audio_transcription.delta":
            text = event.get("text") or ""
            stash = event.get("stash") or ""
            if text or stash:
                # Qwen 的 delta 给的是"已确定文本 + 未确定暂存"，按整行替换处理
                await self.emit({
                    "type": "user_text",
                    "text": text,
                    "stash": stash,
                    "mode": "replace",
                })
            return

        if etype == "conversation.item.input_audio_transcription.completed":
            await self.emit({
                "type": "user_text",
                "text": event.get("transcript") or event.get("text") or "",
                "mode": "final",
            })
            return

        if etype == "input_audio_buffer.speech_started":
            await self.emit({"type": "speech_started"})
            return

        if etype == "response.done":
            status = (event.get("response") or {}).get("status")
            await self.emit({"type": "turn_done", "status": status})
            return

        if etype == "error":
            err = event.get("error") or {}
            kind = err.get("type") or ""
            code = err.get("code") or ""
            message = err.get("message") or str(event)
            await self.emit({
                "type": "error",
                "message": f"{kind}/{code} {message}".strip(),
                "fatal": kind == "server_error",
            })
            return
