"""只将控制台允许的语音参数传给实时会话。"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from .base import VoiceSession
from .doubao import DoubaoSession
from .qwen import QwenSession

SESSION_CLASSES: dict[str, type[VoiceSession]] = {
    "doubao": DoubaoSession,
    "qwen": QwenSession,
}

ALLOWED_KEYS = {
    "api_key", "workspace_id", "region", "voice", "speed", "loudness",
    "instructions", "speech_rate", "input_language",
    # 漏了它 doubao.py 里 enable_music 永远是默认值，"只说话不唱歌"改了不生效
    "enable_music",
}


def build_session(
    provider_id: str,
    model_cfg: dict[str, Any],
    on_event: Callable[[dict[str, Any]], Awaitable[None]],
) -> VoiceSession:
    cls = SESSION_CLASSES.get(provider_id)
    if cls is None:
        raise ValueError(f"未知的实时语音模型：{provider_id}")
    safe = {k: v for k, v in (model_cfg or {}).items() if k in ALLOWED_KEYS}
    if not safe.get("api_key"):
        raise ValueError("未配置 API Key")
    return cls(safe, on_event)
