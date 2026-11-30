"""控制台可选的实时模型、音色和参数。"""

from __future__ import annotations

from typing import Any

DOUBAO_VOICES = [
    # Vivi 2.0 在官方的唱歌音色名单里，开 enable_music 效果最稳
    {"value": "zh_female_vv_uranus_bigtts", "label": "Vivi", "meta": "女声"},
    {"value": "zh_male_m191_uranus_bigtts", "label": "云舟", "meta": "男声"},
]

QWEN_VOICES = [
    {"value": "longanqian_v3.1", "label": "龙安千", "meta": "女声"},
    {"value": "xunanchuan_v3.1", "label": "许南川", "meta": "男声"},
]

PROVIDERS: list[dict[str, Any]] = [
    {
        "id": "doubao",
        "name": "豆包 · 端到端实时语音 Seeduplex",
        "short": "豆包 Seeduplex",
        "vendor": "火山引擎",
        "tag": "全双工 S2S",
        "sing": True,
        "doc": "https://www.volcengine.com/docs/DoubaoVoice/endtoend-realtime-voice-full-duplex-version",
        "api": "https://console.volcengine.com/speech/new/setting/apikeys?ResourceID=volc.speech.dialog&projectName=default",
        "api_hint": "火山引擎控制台 · 语音技术 API Key 页面",
        "fields": [
            {"key": "api_key", "label": "API Key", "type": "password",
             "placeholder": "粘贴 API Key", "required": True},
        ],
        "params": [
            {"key": "voice", "label": "音色", "type": "voices",
             "options": DOUBAO_VOICES},
            # 豆包协议里的 speed 是 -50~100；store=percent 表示界面值 1.0
            # 对应后端 0、1.5 对应 50，保存时前端换算。
            {"key": "speed", "label": "语速倍率", "type": "rate", "min": 0.5,
             "max": 2.0, "step": 0.1, "default": 1.0, "store": "percent"},
        ],
        "fixed": [
            {"label": "上行音频", "value": "PCM 16 kHz / 单声道"},
            {"label": "下行音频", "value": "PCM 24 kHz"},
        ],
    },
    {
        "id": "qwen",
        "name": "通义 Qwen-Audio-3.1-Realtime-Flash",
        "short": "Qwen-Audio-3.1",
        "vendor": "阿里云百炼",
        "tag": "实时语音对话",
        # 千问这条实时链路没有 enable_music，让它唱只会把词念出来
        "sing": False,
        # 资料库的要点提炼也读 models.qwen.api_key，与当前用哪个语音模型无关，
        # 所以这一项在界面上始终标成必填
        "required": True,
        "required_note": "资料库要点提炼也用它",
        "doc": "https://docs.bailian.console.aliyun.com/zh/model-studio/fun-audiochat-realtime-websocket-api",
        "api": "https://bailian.console.aliyun.com/cn-beijing/model/settings/api-key",
        "api_hint": "阿里云百炼控制台 · 华北2（北京）API-KEY 页面",
        "fields": [
            {"key": "api_key", "label": "API Key", "type": "password",
             "placeholder": "粘贴 API Key", "required": True,
             "hint": "语音对话与资料库要点提炼共用此 Key"},
        ],
        "params": [
            {"key": "voice", "label": "音色", "type": "voices",
             "options": QWEN_VOICES},
            {"key": "speech_rate", "label": "语速倍率", "type": "rate", "min": 0.5,
             "max": 2.0, "step": 0.1, "default": 1.0},
            # 轮次检测、静音判停、情绪增强、上下文轮数由 providers/qwen.py 写死
        ],
        "fixed": [
            {"label": "上行音频", "value": "PCM 16 kHz / 单声道"},
            {"label": "下行音频", "value": "PCM 24 kHz"},
        ],
    },
]


def get_provider(pid: str) -> dict[str, Any] | None:
    for p in PROVIDERS:
        if p["id"] == pid:
            return p
    return None
