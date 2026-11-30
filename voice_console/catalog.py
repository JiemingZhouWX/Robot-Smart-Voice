"""模型目录：前端据此自动渲染"可选功能参数"，新增模型只改这里。

每个参数都带 type，前端按 type 渲染控件：
  select / range / switch / text / textarea (带 custom 表示允许自定义输入)
"""

from __future__ import annotations

from typing import Any

# 音色清单：每个模型只留两个常用音色，label 是名字，meta 只用「男声 / 女声」。
# 不再有"默认音色"这个概念——界面上只把当前选中的那个标成「当前」。
# 需要清单外 / 复刻音色时直接改 data/config.json 的 models.<id>.voice（界面不再提供输入框）。
DOUBAO_VOICES = [
    # Vivi 2.0 在官方「唱歌保证名单」内（Vivi / 小何 / 云舟 / 小天 四音色之一），
    # 比爽快思思更适合开着 enable_music 的现网配置。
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
        # 唱歌能力：会话开 enable_music 后模型能带旋律直接开口唱
        # （官方对音色另有要求，见 settings.py 注释）。界面切换提示、点歌降级都读这一项，
        # 别再按模型名写 if —— 以后加模型只改这里。
        "sing": True,
        "doc": "https://www.volcengine.com/docs/DoubaoVoice/endtoend-realtime-voice-full-duplex-version",
        "api": "https://console.volcengine.com/speech/new/setting/apikeys?ResourceID=volc.speech.dialog&projectName=default",
        "api_hint": "火山引擎控制台 · 语音技术 API Key 页面",
        # 豆包这条只留输入框和 [粘贴][清除]，下面不再挂任何说明 ——
        # 它没有"另一个功能也在用这个 Key"要交代的事。占位仍与千问一致。
        "fields": [
            {"key": "api_key", "label": "API Key", "type": "password",
             "placeholder": "粘贴 API Key", "required": True},
        ],
        "params": [
            {"key": "voice", "label": "音色", "type": "voices",
             "options": DOUBAO_VOICES},
            # 两种模型统一成「倍率」滑杆（0.5× / 1.0× / 2.0×）。
            # 豆包协议里的 speed 是 -50~100 的整数，store="percent" 表示
            # 界面值 1.0 对应后端 0、1.5 对应 50，保存时由前端换算回去。
            # step 真正生效——滑杆只在 0.5/0.6/…/2.0 这些点上停靠，
            # 拖到两档之间会回吸，键盘方向键也是一档一跳。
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
        # 唱歌能力：千问这条实时链路**没有** enable_music 类参数——官方能力矩阵
        # 只有文本/音频进出、Function Call、联网搜索、声音复刻，让它"唱"只会把词念出来。
        # 界面据此在切换时提示，点歌时改成语音说明，不要在这条链路上做唱歌需求。
        "sing": False,
        # 资料库「要点提炼」直接用 models.qwen.api_key（见 qa.py），
        # 和当前选哪个语音模型无关。界面上必须把千问标成必填 ——
        # 以前换回豆包后这一页看着"不填也行"，结果上传文档一直提炼失败。
        "required": True,
        "required_note": "资料库要点提炼也用它",
        "doc": "https://docs.bailian.console.aliyun.com/zh/model-studio/fun-audiochat-realtime-websocket-api",
        "api": "https://bailian.console.aliyun.com/cn-beijing/model/settings/api-key",
        "api_hint": "阿里云百炼控制台 · 华北2（北京）API-KEY 页面",
        "fields": [
            {"key": "api_key", "label": "API Key", "type": "password",
             "placeholder": "粘贴 API Key", "required": True,
             # 千问这一句只说"还有谁在用"，不再交代 Key 从哪来、存哪。
             # 豆包没有这条，是为了不让没有共用的模型凭空多一行字。
             "hint": "语音对话与资料库要点提炼共用此 Key"},
        ],
        "params": [
            {"key": "voice", "label": "音色", "type": "voices",
             "options": QWEN_VOICES},
            {"key": "speech_rate", "label": "语速倍率", "type": "rate", "min": 0.5,
             "max": 2.0, "step": 0.1, "default": 1.0},
            # 轮次检测固定 smart_turn_v2（语义+声学判停），静音判停 700 ms、
            # 情绪增强开、上下文 20 轮全部走默认值，界面不再暴露（见 providers/qwen.py）。
        ],
        "fixed": [
            {"label": "上行音频", "value": "PCM 16 kHz / 单声道"},
            {"label": "下行音频", "value": "PCM 24 kHz"},
        ],
    },
]

PROVIDER_IDS = [p["id"] for p in PROVIDERS]


def get_provider(pid: str) -> dict[str, Any] | None:
    for p in PROVIDERS:
        if p["id"] == pid:
            return p
    return None


def param_defaults(pid: str) -> dict[str, Any]:
    """模型参数的默认值，用于首次打开页面时补齐。

    注意 rate 类型的 default 是「倍率」（1.0 = 原速），而豆包协议存的是
    -50~100 的 speed（store="percent"），这里要换算成落盘值，别把 1.0
    直接写进 models.doubao.speed（那会变成 1.01 倍速）。
    """
    out: dict[str, Any] = {}
    p = get_provider(pid)
    if not p:
        return out
    for item in p["params"]:
        if "default" in item:
            value = item["default"]
            if item.get("type") == "rate" and item.get("store") == "percent":
                value = int(round((float(value) - 1) * 100))
            out[item["key"]] = value
        elif item["type"] in ("select", "voices") and item.get("options"):
            out[item["key"]] = item["options"][0]["value"]
        elif item["type"] == "switch":
            out[item["key"]] = False
        elif item["type"] == "textarea":
            out[item["key"]] = ""
        elif item["type"] == "text":
            out[item["key"]] = ""
    return out
