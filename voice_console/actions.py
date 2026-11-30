"""语音动作：意图识别 + 二次确认策略。

设计原则（安全优先）：
  * 动作白名单写死在这里；机器人端 `agent.py` 还有一层同样的白名单，
    两侧都通过才可能真的动，改配置也绕不过去。
  * 识别到动作**不会立刻执行**，只发起"二次确认"；确认按**语义**判：
    确认 / 开始 / 确定 / 好的 / 可以 / 行 / 没问题 / 收到 … 都算答应，
    重复句（"开始开始""确认确认确认开始"）和夹语气词（"开始吧"）也认。
    但**否定、犹豫、推迟、疑问**（不要 / 别 / 取消 / 等会儿 / 吗 / 是否）一律否决，
    长句（>16 字）不自动执行——这些闸门是安全底线，别随手删。
  * 超时（默认 30 s）自动作废；执行后进入冷却，冷却期内不再受理新动作。
  * **停止指令不需要二次确认**——任何"停 / 别跳了 / 可以了"立即生效，
    这是安全动作，不能让它卡在确认流程里。

本模块只做纯文本判断，不碰网络与 ROS，方便直接跑单元测试。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

# 二次确认播报：实际播报时会拼上动作名（见 confirm_prompt）
CONFIRM_PROMPT = "请确保周围环境安全，是否确认执行"
# 用户是"你会跳舞吗"这种询问时，先答这一句，再接安全提示（两段音频拼接）
QUESTION_ACK = "我会的"
# 二次确认的核心词。判定按"意思"走，不再要求整句只由这两个词组成，
# 但纯重复/混排（"确认确认确认开始"）仍然走第一档，长度不限。
CONFIRM_WORDS = ("确认", "开始")

# 明确表示"就这么办"的说法：只要短句里出现就算确认（顺序随意、可夹语气词）。
# 刻意**不放单字**——"好像不错""好久没见"里的"好"不能算同意；
# 单字（好 / 行 / 对 …）只在整句就是它时才认（见 CONFIRM_SINGLE）。
CONFIRM_PHRASES = CONFIRM_WORDS + (
    "确定", "没问题", "好的", "可以", "执行", "走起", "来吧", "上吧",
    "收到", "同意", "是的", "对的", "对啊", "没错", "必须的", "ok",
)

# 整句就是其中一个（或同一个字重复）时算确认："好""嗯嗯""对对"
CONFIRM_SINGLE = ("好", "行", "对", "嗯", "是", "中", "成", "ok", "okay")

# 语气词：人多时一句应答常夹着"吧 / 啊 / 啦 / 呀 / 哦"（"开始吧""确认啊"），
# 语义不变，匹配前整句抹掉（不限句末，因为夹在重复词中间也会出现）
_CONFIRM_TAIL = ("吧", "啊", "啦", "呀", "哦")

# 否决词：出现任何一个就不算确认。否定、犹豫、推迟都在这里，
# 优先级高于肯定词——"不要开始""等会儿开始""开始聊别的"都必须拒掉。
_CONFIRM_VETO = (
    "不", "别", "否", "取消", "算了", "稍等", "等会", "等一下", "等等",
    "待会", "过会", "还没", "没空",
)

# 疑问句不算确认（"可以吗""准备好了吗""是否开始"）
_CONFIRM_QUESTION = ("吗", "嘛", "呢", "是否", "要不要", "需不需要", "啥", "什么")

# 长句不自动执行：确认窗口里的一句话应该很短，长句基本是在聊天
_CONFIRM_MAX_LEN = 16

# 供日志 / 提示复用
CONFIRM_HINT = "「确认」/「开始」等明确肯定答复"

# 字段名对应机器人 ControlIntent 的按键槽位：
#   com.bxi.basic_actions/mod.yaml
#     dance  -> btn_5 = 1      （normal → dance，持续状态，需再发 normal 才停）
#     normal -> btn_1 = 1      （从 dance 回到走路）
#     applause=5  hello=6  lie_down=8  -> btn_10
#   com.local.actions/mod.yaml
#     salute -> btn_10 = 33
#   com.local.handshake/mod.yaml
#     handshake -> btn_10 = 30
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
    # 跳舞是**持续状态**：btn_5=1 进去，必须再发 btn_1=1（normal）才停。
    # 所以这里额外带 hold_s —— 服务端到点自动收，避免机器人一直跳。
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

# 停止动作：发 normal 事件，把机器人从 dance 拉回走路状态。
# 不属于可"发起"的动作，只能由停止指令触发，因此不进 ACTIONS。
STOP_ACTION: dict[str, Any] = {
    "id": "stop",
    "label": "停止",
    "field": "btn_1",
    "value": 1,
    "duration_s": 3.0,
}

# 停止指令的判定刻意做得**窄**：宁可漏判（用户再说一遍），也不能因为句子里
# 出现一个"停"字就把机器人喊停 —— "我们聊聊停车的项目"不该让它停下来。
#   1. 整句就是下面这些词；
#   2. 或句子里明确出现"别跳 / 不要跳 / 别动"这类祈使短语。
#
# 放歌/演唱期间本地 KWS 的停止词表也放在这里，成为**唯一来源**。
# 以前 app.MUSIC_STOP_WORDS 与这张表各存一份，加词要改两处，
# 漏一处就出现"音乐里能停、动作里停不了"。
# 刻意避开歌词常用字眼：不收"停"单字、不收"别放"（"别放弃"会误停）。
MUSIC_STOP_WORDS = (
    "停止", "停止播放", "停止音乐", "停止唱歌",
    "停歌", "停一下", "暂停", "暂停一下", "别唱了",
)

_STOP_EXACT = {
    "停", "停下", "停一下", "停下来", "停住", "停止", "别动", "别动了", "不要动",
    "别跳", "别跳了", "不要跳", "不要跳了", "不跳了", "先别跳",
    "可以了", "够了", "结束", "结束吧", "收工",
    # 音乐 / 唱歌专用：点歌是持续播放，必须能一句话停住
    "别唱了", "不要唱了", "不唱了", "别唱", "不要唱", "停一下歌", "把歌停了",
    "关掉音乐", "关音乐", "停止播放", "别放了", "安静",
    # 暂停与"停止唱歌"这类同义说法。暂停在语音里就是"别放了"——
    # 机器人没有"暂停后接着放"的播放器能力，一律按停止处理。
    "暂停", "暂停一下", "暂停音乐", "暂停歌曲", "暂停唱歌",
    "停止唱歌", "停止音乐", "停止歌曲", "停歌", "停一下音乐",
    "不要放了", "别放歌", "不放了",
} | set(MUSIC_STOP_WORDS)
_STOP_CONTAINS = (
    "别跳", "不要跳", "不跳了", "先别跳", "别动", "不要动",
    # 唱歌 / 音乐：只有明确说"别唱 / 不要唱 / 停止播放"才算，避免"合唱团"误判
    "别唱", "不要唱", "不唱了", "停止播放", "关掉音乐", "关音乐", "把歌停了",
    # 覆盖"停止唱歌""暂停一下歌"这类变形；"暂停"两个字太短，
    # 只进整句匹配，避免"暂停键"之类的词误触发；"别放"不进包含匹配，
    # 否则"别放弃"也会把歌/舞喊停
    "停止唱", "暂停唱", "停止音乐", "暂停音乐", "停歌", "不放了",
)

# 否定 / 取消类前置词：出现即视为"不要做"，连确认都不发起。
# 注意：只在**没有**命中停止指令时才生效（"不要跳了"是停止，不是取消）。
_NEGATIONS = (
    "不要", "不用", "不需要", "别", "不许", "不准", "禁止",
    "取消", "停止", "先别", "别给我", "不要你", "不想",
)

# 纯能力询问（"你会鼓掌吗"）也当作动作请求：
# 以前这里直接 return None，把话交给模型，模型就会回答"我是迎宾机器人，
# 不会跳舞"——这正是 2.0 里"问它会不会跳舞、它就否认"的原因。
# 现在改为照常发起二次确认，播报时用疑问句的措辞（见 confirm_prompt）。

# 归一化时丢掉的字符：空白、中英文标点、连接符
_STRIP = re.compile(
    r"[\s\u3000，。！？、,.!?;；:：~～…\-—_\"'“”‘’（）()\[\]【】<>《》]+"
)

# 疑问句尾：用于把确认播报从"是否确认执行"换成"要现在跳一段吗"
_QUESTION_TAIL = ("吗", "么", "嘛", "呢")

# 繁体确认词归一（少数 ASR 会吐繁体：確認 / 開始）
_TRAD = str.maketrans({"確": "确", "認": "认", "開": "开"})


def normalize(text: str) -> str:
    """去掉空白与标点，全角转半角，用于严格比较确认词。"""
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", str(text)).translate(_TRAD)
    return _STRIP.sub("", text)


def _is_confirm_sequence(word: str) -> bool:
    """整串是不是若干个「确认」/「开始」拼起来的（顺序随意、重复随意）。

    正则 `^(?:确认|开始)+$` 的等价实现，但刻意写成逐词消耗，方便以后加词：
    `开始确认开始开始` / `确认确认确认开始` / `确认确认` 都算。
    """
    i, n = 0, len(word)
    while i < n:
        for w in CONFIRM_WORDS:
            if word.startswith(w, i):
                i += len(w)
                break
        else:
            return False
    return True


def is_confirm(text: str) -> bool:
    """这句话是不是在答应执行动作（二次确认通过）。

    三档，从严到宽：

      1. **整句只由「确认」「开始」拼成**（重复、混排随意，如"开始开始"、
         "确认确认确认开始"）→ 直接通过，不限长度；
      2. **短句（≤16 字）里出现明确的肯定说法**（确认 / 开始 / 确定 / 好的 /
         可以 / 没问题 / 收到 / 是的 …）→ 通过；单字"好 / 行 / 对 / 嗯 / 是"
         只在整句就是它（或它自己重复）时才算；
      3. **否决优先**：句子里有否定、犹豫、推迟、疑问（不要 / 别 / 取消 /
         等会儿 / 吗 / 是否 …）→ 一律不通过。

    为什么放宽：人多、噪声大时 ASR 会把应答吐成"好的开始吧""那就开始"
    "确认一下""嗯嗯"这类说法，只认两个字会让现场反复取消动作。
    代价是接受面变宽，所以**否决 + 疑问 + 长句不执行**这三道闸必须留着。
    """
    text = text or ""
    # 原句带问号的一律按提问处理（ASR 常会补标点，"来吧来吧？"不是指令）
    if any(ch in text for ch in ("?", "？")):
        return False

    raw = normalize(text)                 # 去空白/标点，语气词还在
    word = raw
    for filler in _CONFIRM_TAIL:          # 再把语气词抹掉，用于纯词序列判定
        word = word.replace(filler, "")
    if not word:
        return False

    # 第一档：纯确认词序列（重复 / 混排），长度不限
    if _is_confirm_sequence(word):
        return True

    # 否决 / 疑问优先于任何肯定词
    if any(q in raw for q in _CONFIRM_QUESTION):
        return False
    if any(v in raw for v in _CONFIRM_VETO):
        return False
    if len(raw) > _CONFIRM_MAX_LEN:       # 长句基本是在聊天，不自动执行
        return False

    low = word.lower()
    if low in CONFIRM_SINGLE:
        return True
    if len(set(low)) == 1 and low[0] in CONFIRM_SINGLE:  # "嗯嗯""对对""好好"
        return True
    # 肯定说法按**未抹语气词**的整句找，这样"那就来吧""上吧"这种才认得出
    both = (low, raw.lower())
    return any(p in s for p in CONFIRM_PHRASES for s in both)


def looks_negative(text: str) -> bool:
    """这句话里有没有"否定 / 犹豫 / 疑问"的味道。

    专供**本地确认词旁路**复核：KWS 只按字面命中，"不确认""先别开始"
    "还没开始呢""可以吗"里的"确认 / 开始 / 可以"照样会响，而它本身不看语义。
    命中之后用这句半截转写复核一次，有否定味道就撤销，宁可多问一遍。

    注意这里只做"警惕"，不做"确认"——肯定判定仍然只认 is_confirm()。
    """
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
    """是不是"停 / 别跳了 / 可以了"这类停止指令。

    停止**优先于一切**：即使句子里带"不要""停止"这类否定词，也是停止指令。
    判定刻意做窄（整句匹配 + 明确的祈使短语），避免"停车""停业"这类词误触发。
    """
    compact = _compact(text)
    if not compact or len(compact) > 12:
        return False
    if compact in _STOP_EXACT:
        return True
    for kw in _STOP_CONTAINS:
        if kw in compact:
            return True
    return False


def is_question(text: str) -> bool:
    """粗判疑问句：用于挑确认播报的措辞。"""
    compact = _compact(text)
    return bool(compact) and compact.endswith(_QUESTION_TAIL)


def detect(text: str) -> str | None:
    """从一句话里识别动作 id；识别不到返回 None。

    规则：
      1. 归一化后为空 → None
      2. 命中停止指令 → None（停止由 detect_stop 单独处理，不走确认）
      3. 含否定词 → None（"不要鼓掌"不发起确认）
      4. 命中多个动作时取**最先出现**的那个，一次只做一件事
    """
    compact = _compact(text)
    if not compact:
        return None
    if detect_stop(compact):
        return None

    for word in _NEGATIONS:
        if word in compact:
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
    """二次确认的播报词。

    question=True 表示用户是"你会跳舞吗"这种询问，开头先答一句"我会的"，
    但**安全提示必须照念**：只回"要现在给你跳舞吗"听着像闲聊，
    真到要动的时候用户反而没听到"请确保周围环境安全"。

    播报时这两段是分开缓存的（`QUESTION_ACK` + 本体），拼接播放——
    这样问句和陈述句共用同一段安全提示音频，音色统一，也少合成一句话。
    """
    item = ACTIONS.get(aid)
    label = item["label"] if item else aid
    body = f"{CONFIRM_PROMPT}{label}"
    if question:
        return f"{QUESTION_ACK}。{body}"
    return body


def spec(action_id: str) -> dict[str, Any] | None:
    return ACTIONS.get(action_id)


def label(action_id: str) -> str:
    if action_id == STOP_ACTION["id"]:
        return STOP_ACTION["label"]
    item = ACTIONS.get(action_id)
    return item["label"] if item else action_id


def catalog() -> list[dict[str, Any]]:
    """给前端/日志用的动作清单（不含关键词细节）。"""
    return [
        {
            "id": aid,
            "label": spec["label"],
            "duration_s": spec["duration_s"],
            "keywords": list(spec["keywords"]),
        }
        for aid, spec in ACTIONS.items()
    ]
