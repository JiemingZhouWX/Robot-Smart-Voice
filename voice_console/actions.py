"""ELF3 语音动作白名单、确认词和停止指令。"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

# 实际播报时后面会拼上动作名
CONFIRM_PROMPT = "请确保周围环境安全，是否确认执行"
# 用户问"你会跳舞吗"时先答这一句，安全提示照样要念
QUESTION_ACK = "我会的"
CONFIRM_WORDS = ("确认", "开始")

# 短句里出现就算答应，顺序随意、可夹语气词。
# 刻意不放单字——"好像不错""好久没见"里的"好"不是同意。
CONFIRM_PHRASES = CONFIRM_WORDS + (
    "确定", "没问题", "好的", "可以", "执行", "走起", "来吧", "上吧",
    "收到", "同意", "是的", "对的", "对啊", "没错", "必须的", "ok",
)

# 整句就是其中一个（或同一个字重复）时才算："好""嗯嗯""对对"
CONFIRM_SINGLE = ("好", "行", "对", "嗯", "是", "中", "成", "ok", "okay")

# 语气词：句末常带"吧 / 啊 / 啦"，匹配纯词序列时先抹掉
_CONFIRM_TAIL = ("吧", "啊", "啦", "呀", "哦")

# 否决词优先级高于肯定词："不要开始""等会儿开始""开始聊别的"都要拒掉
_CONFIRM_VETO = (
    "不", "别", "否", "取消", "算了", "稍等", "等会", "等一下", "等等",
    "待会", "过会", "还没", "没空",
)

_CONFIRM_QUESTION = ("吗", "嘛", "呢", "是否", "要不要", "需不需要", "啥", "什么")

# 确认窗口里的一句话应该很短，长句基本是在聊天
_CONFIRM_MAX_LEN = 16

CONFIRM_HINT = "「确认」/「开始」等明确肯定答复"

# 字段名对应机器人 ControlIntent 的按键槽位（见各动作模块的 mod.yaml）：
#   dance  btn_5=1（持续状态，要再发 normal 才停）；normal btn_1=1；
#   applause=5  hello=6  lie_down=8 走 btn_10；salute=33、handshake=30 也是 btn_10。
ACTIONS: dict[str, dict[str, Any]] = {
    "applause": {
        "label": "鼓掌",
        "field": "btn_10",
        "value": 5,
        "duration_s": 5.0,
        "keywords": (
            "鼓掌", "鼓个掌", "鼓鼓掌", "鼓一下掌", "鼓下掌",
            "拍手", "拍拍手", "拍一下手", "掌声", "来点掌声", "给点掌声",
            "欢迎一下", "鼓掌欢迎",
        ),
    },
    "hello": {
        "label": "挥手",
        "field": "btn_10",
        "value": 6,
        "duration_s": 5.0,
        "keywords": (
            "挥手", "挥挥手", "挥个手", "挥一下手",
            "招手", "招招手", "招个手",
            "打个招呼", "打声招呼", "打招呼",
        ),
    },
    "handshake": {
        "label": "握手",
        "field": "btn_10",
        "value": 30,
        "duration_s": 8.0,
        "keywords": ("握手", "握个手", "握一下手", "握握手", "握下手"),
    },
    "salute": {
        "label": "敬礼",
        "field": "btn_10",
        "value": 33,
        "duration_s": 9.0,
        "keywords": ("敬礼", "敬个礼", "敬一下礼", "行个礼", "行礼", "敬个军礼"),
    },
    # 跳舞进去以后不会自己停，hold_s 到点由服务端收
    "dance": {
        "label": "跳舞",
        "field": "btn_5",
        "value": 1,
        "duration_s": 12.0,
        "hold_s": 12.0,
        "keywords": (
            "跳舞", "跳个舞", "跳支舞", "跳一支舞", "跳一段", "跳一段舞",
            "来段舞", "来支舞", "来一段舞", "舞一段", "跳一下舞",
            "蹦个迪", "扭两下", "扭一扭", "跳起来",
        ),
    },
}

ACTION_IDS = tuple(ACTIONS)

# 停止动作只由停止指令触发，不能"发起"，所以不进 ACTIONS
STOP_ACTION: dict[str, Any] = {
    "id": "stop",
    "label": "停止",
    "field": "btn_1",
    "value": 1,
    "duration_s": 3.0,
}

# 放歌期间的本地停止词表，和动作共用这一份，加词只改这里。
# 不收"停"单字、不收"别放"——"别放弃"会把歌停掉。
MUSIC_STOP_WORDS = (
    "停止", "停止播放", "停止音乐", "停止唱歌",
    "停歌", "停一下", "暂停", "暂停一下", "别唱了",
)

# 停止判定做得窄：宁可漏判让用户再说一遍，也不能因为句子里有个"停"字就停
_STOP_EXACT = {
    "停", "停下", "停一下", "停下来", "停住", "停止", "别动", "别动了", "不要动",
    "别跳", "别跳了", "不要跳", "不要跳了", "不跳了", "先别跳",
    "可以了", "够了", "结束", "结束吧", "收工",
    "别唱了", "不要唱了", "不唱了", "别唱", "不要唱", "停一下歌", "把歌停了",
    "关掉音乐", "关音乐", "停止播放", "别放了", "安静",
    # 机器人没有"暂停后接着放"的能力，暂停一律按停止处理
    "暂停", "暂停一下", "暂停音乐", "暂停歌曲", "暂停唱歌",
    "停止唱歌", "停止音乐", "停止歌曲", "停歌", "停一下音乐",
    "不要放了", "别放歌", "不放了",
} | set(MUSIC_STOP_WORDS)
_STOP_CONTAINS = (
    "别跳", "不要跳", "不跳了", "先别跳", "别动", "不要动",
    "别唱", "不要唱", "不唱了", "停止播放", "关掉音乐", "关音乐", "把歌停了",
    # "暂停"两个字太短，只进整句匹配，免得"暂停键"误触发
    "停止唱", "暂停唱", "停止音乐", "暂停音乐", "停歌", "不放了",
)

# 出现即视为"不要做"，连确认都不发起；命中停止指令时不适用（那是停止）
_NEGATIONS = (
    "不要", "不用", "不需要", "别", "不许", "不准", "禁止",
    "取消", "停止", "先别", "别给我", "不要你", "不想",
)

# 空白、中英文标点、连接符，归一化时全去掉
_STRIP = re.compile(
    r"[\s\u3000，。！？、,.!?;；:：~～…\-—_\"'“”‘’（）()\[\]【】<>《》]+"
)

_QUESTION_TAIL = ("吗", "么", "嘛", "呢")

# 少数 ASR 会吐繁体
_TRAD = str.maketrans({"確": "确", "認": "认", "開": "开"})

_PURE_CONFIRM = re.compile(r"(?:确认|开始)+")


def normalize(text: str) -> str:
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", str(text)).translate(_TRAD)
    return _STRIP.sub("", text)


def is_confirm(text: str) -> bool:
    """整句先处理重复的确认词，再对短应答检查否定、迟疑和疑问。"""
    text = text or ""
    if any(ch in text for ch in ("?", "？")):
        return False

    raw = normalize(text)
    word = raw
    for filler in _CONFIRM_TAIL:
        word = word.replace(filler, "")
    if not word:
        return False

    if _PURE_CONFIRM.fullmatch(word):
        return True

    if any(q in raw for q in _CONFIRM_QUESTION):
        return False
    if any(v in raw for v in _CONFIRM_VETO):
        return False
    if len(raw) > _CONFIRM_MAX_LEN:
        return False

    low = word.lower()
    if low in CONFIRM_SINGLE:
        return True
    if len(set(low)) == 1 and low[0] in CONFIRM_SINGLE:
        return True
    # 肯定说法按未抹语气词的整句找，"那就来吧""上吧"才认得出
    both = (low, raw.lower())
    return any(p in s for p in CONFIRM_PHRASES for s in both)


def looks_negative(text: str) -> bool:
    """本地关键词也会命中「不确认」，需用转写复核。"""
    text = text or ""
    if any(ch in text for ch in ("?", "？")):
        return True
    raw = normalize(text)
    if not raw:
        return False
    if any(q in raw for q in _CONFIRM_QUESTION):
        return True
    return any(v in raw for v in _CONFIRM_VETO)


def _compact(text: str) -> str:
    return _STRIP.sub("", unicodedata.normalize("NFKC", str(text or "")))


def detect_stop(text: str) -> bool:
    """是不是"停 / 别跳了 / 可以了"这类停止指令。"""
    compact = _compact(text)
    if not compact or len(compact) > 12:
        return False
    if compact in _STOP_EXACT:
        return True
    return any(kw in compact for kw in _STOP_CONTAINS)


def is_question(text: str) -> bool:
    compact = _compact(text)
    return bool(compact) and compact.endswith(_QUESTION_TAIL)


def detect(text: str) -> str | None:
    """识别动作 id；识别不到返回 None。命中多个时取最先出现的那个。"""
    compact = _compact(text)
    if not compact:
        return None
    if detect_stop(compact):
        return None
    if any(word in compact for word in _NEGATIONS):
        return None

    best: tuple[int, str] | None = None
    for aid, spec in ACTIONS.items():
        for kw in spec["keywords"]:
            pos = compact.find(kw)
            if pos < 0:
                continue
            if best is None or pos < best[0]:
                best = (pos, aid)
            break
    return best[1] if best else None


def confirm_prompt(aid: str, question: bool = False) -> str:
    """确认播报词。问句和陈述句共用同一段安全提示，只是前面多一句"我会的"。"""
    item = ACTIONS.get(aid)
    label = item["label"] if item else aid
    body = f"{CONFIRM_PROMPT}{label}"
    return f"{QUESTION_ACK}。{body}" if question else body


def spec(action_id: str) -> dict[str, Any] | None:
    return ACTIONS.get(action_id)


def label(action_id: str) -> str:
    if action_id == STOP_ACTION["id"]:
        return STOP_ACTION["label"]
    item = ACTIONS.get(action_id)
    return item["label"] if item else action_id


def catalog() -> list[dict[str, Any]]:
    """给前端和日志用的动作清单，不含关键词以外的内部字段。"""
    return [
        {
            "id": aid,
            "label": item["label"],
            "duration_s": item["duration_s"],
            "keywords": list(item["keywords"]),
        }
        for aid, item in ACTIONS.items()
    ]
