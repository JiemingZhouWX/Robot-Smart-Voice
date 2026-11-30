"""实时语音模型工厂。

安全约束：这里只构造"纯对话"会话，不注册任何工具/函数调用，
因此模型没有任何途径触发机器人动作。
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from .base import VoiceSession
from .doubao import DoubaoSession
from .qwen import QwenSession

SESSION_CLASSES: dict[str, type[VoiceSession]] = {
    "doubao": DoubaoSession,
    "qwen": QwenSession,
}

# 允许下发给模型的配置字段白名单。tools / enable_search 等敏感字段一律不透传。
# 补上 enable_music —— doubao.py 读 self.cfg.get("enable_music", True)，
# 而 self.cfg 是这里过滤后的 safe 字典；缺了它，models.doubao.enable_music=false
# 永远被静默丢弃，"只说话不唱歌"的配置改了也不生效。
ALLOWED_KEYS = {
    "api_key", "workspace_id", "region", "voice", "speed", "loudness",
    "instructions", "speech_rate", "vad_mode", "silence_ms",
    "enable_speech_emotion", "max_history_turns", "input_language",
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
