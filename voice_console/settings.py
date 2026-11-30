"""配置持久化：全部逻辑跑在本机，配置也保存在本机。

默认值 + 深度合并，避免前端只提交部分字段时把其它配置冲掉。
"""

from __future__ import annotations

import copy
import json
import os
import secrets
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CONFIG_PATH = DATA_DIR / "config.json"

# 旧的默认口令，出现即视为不安全，启动时强制轮换
LEGACY_TOKENS = {"", "elf3-voice", "changeme"}


def new_access_token() -> str:
    """32 位 URL 安全随机串（熵 144 bit），用于 API / 机器人通道鉴权。"""
    return secrets.token_urlsafe(24)


def harden_file(path: Path) -> None:
    """把含密钥的文件收紧到"只有当前用户可读"。

    POSIX 用 0600；Windows 用 icacls 去掉继承、只授权当前账户。
    任何一步失败都不影响主流程（换机器/受限环境时不能因此起不来）。
    """
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    if sys.platform == "win32":
        user = os.environ.get("USERNAME") or ""
        if not user:
            return
        try:
            subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
                capture_output=True, timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass


# 统一人设：两个模型共用一段系统提示词，界面上只有一个入口
# 「人设与资料」。配置里仍可能按模型存着 models.<id>.instructions，启动时会
# 把当前模型那一份迁到这里（见 Config._migrate_locked）。
DEFAULT_PERSONA = (
    "你是纤意坊的迎宾机器人小纤，正在店里和顾客面对面聊天。"
    "回答要口语化、简短，通常一到两句话，不要使用列表和 Markdown。"
    "你能做鼓掌、挥手、握手、敬礼、跳舞几个动作，由系统代为执行。"
    "顾客请你唱歌、而曲库里没有这首歌时，你就直接开口把歌唱完，"
    "唱歌不受'一到两句话'的限制。"
)

DEFAULT_CONFIG: dict[str, Any] = {
    "server": {
        "host": "0.0.0.0",
        "port": 8770,
        # 机器人与浏览器共用的访问令牌；留空表示不校验（仅限完全可信的局域网）
        "token": "elf3-voice",
        # 反向代理 / 隧道：cloudflared 后面所有请求的来源都是 127.0.0.1，
        # 登录限流会退化成"全局"——任意一个人连续输错 8 次，合法用户一分钟内也
        # 进不来。打开这个开关后，登录限流改用 CF-Connecting-IP / X-Forwarded-For
        # 的第一跳做客户端标识。只在**确实**挂了可信代理时打开，否则请求头可伪造。
        "trust_proxy": False,
        # 本机启用 HTTPS 时置 true：会话 Cookie 会加 Secure。
        # 默认 false —— 项目定位是可信局域网明文 HTTP，加了 Secure 反而登录不上。
        "tls": False,
        # 登录限流：从"每分钟 8 次"改成"递增冷却"。
        #   window  统计窗口（秒）。原来只有 60 秒，20 次 / 50 次两档永远达不到。
        #   tiers   [累计失败次数, 冷却秒数]，取命中的最高一档；冷却从"最后一次失败"起算。
        #           默认 8 次→60 秒、20 次→600 秒、50 次→3600 秒。
        #   本机来源（127.0.0.1 / :1 / :ffff:127.0.0.1）且没带代理头的不计数、不冷却 ——
        #   这样任何人在公网把门拍烂，你都能在电脑前立刻进去处理；隧道后面所有请求
        #   源地址都是回环，靠"有没有 CF-Connecting-IP / X-Forwarded-For"把两者分开。
        #   老 config.json 没有这一段时按这里的默认值跑。
        "login_limit": {
            "window": 3600,
            "tiers": [[8, 60], [20, 600], [50, 3600]],
        },
    },
    "robot": {
        "host": "10.168.11.11",       # 机器人 IP，用来判断本机该走哪块网卡（写 IP 避免每次解析）
        # 一键接入：控制台用 SSH 登进机器人写令牌、重装服务。
        # 密码只存在本机 config.json（已收紧到当前用户），接口永远不回显。
        "ssh_port": 22,
        "ssh_user": "bxi",
        "ssh_password": "",
        # 「记住登录名和密码」勾选后为 true —— 密码落本机配置，
        # 每次打开控制台回填；不勾选时密码只放进程内存，关掉启动器即失效。
        "ssh_remember": False,
        "ssh_fingerprint": "",        # 首次接入记下主机指纹，之后变了就拒绝
        "mic_device": "default",     # 走 PulseAudio，USB 麦克风由系统默认源提供
        "speaker_device": "default",  # 头部扬声器
        # 当前连接机器人：同一网络里可能有好几台机器人同时在跑，
        # 通道只留一条，由运行中的 Hub 记住"用户选的是哪一台"。
        # current / known 不再写入配置：退出控制台后不保留在线与离线记录，
        # 下次启动以实际上线的机器人为准，第一台上线的自动接管。
        # 换机器人不用改 robot.host —— 那个仍是一键接入 / SSH 的目标，两者不冲突。
    },
    # 地区与天气：机器人摆在哪座城市。天气问答、以后的门店信息都读这一份。
    #   province / city / district 是人填的；lat / lon 由 weather 模块做地理编码后
    #   回填（填一次就一直用，避免每次提问都去解析中文城市名）。
    #   source: manual=界面保存（自动识别只回填输入框，保存后同样记 manual）；空串=还没设置。
    "region": {
        "province": "",
        "city": "",
        "district": "",
        "lat": 0.0,
        "lon": 0.0,
        "source": "",
        "updated": "",
    },
    # 天气播报：对话里问"今天天气怎么样"时，用这里的数据源取数并念出来。
    #   source       open-meteo（默认）/ wttr
    #   ttl_minutes  缓存有效期，只取 10 / 20 / 30 三档（weather.TTL_CHOICES）
    #   detail       播报里带湿度、体感这类细节
    #   取数失败时沿用最近一次结果，不会因为网络抖一下就答不上来。
    "weather": {
        "enabled": True,
        "source": "open-meteo",
        "ttl_minutes": 10,
        "detail": True,
    },
    # 人设 / 系统提示词：不再按模型分开存，切模型不用重填
    "persona": {
        "text": "",
    },
    "models": {
        "active": "doubao",
        "doubao": {
            "api_key": "",
            "voice": "zh_female_vv_uranus_bigtts",
            "speed": 0,
            "loudness": 0,
            # 唱歌能力：session.create 顶层 extension.dialog.extra.enable_music。
            # 开启后用户让小纤唱歌，模型会带旋律直接开口唱（官方推荐音色：
            # Vivi 2.0 / 小何 2.0 / 云舟 2.0 / 小天 2.0，其他音色效果以实测为准）。
            "enable_music": True,
        },
        "qwen": {
            "api_key": "",
            "workspace_id": "",
            "region": "cn-beijing",
            "voice": "longanqian_v3.1",
            "speech_rate": 1.0,
            # 轮次检测、静音判停、情绪增强、上下文轮数固定走默认值，
            # 由 providers/qwen.py 写死，不再落到配置里（旧配置的同名键会被忽略）。
            "input_language": "zh",
        },
    },
    "wake": {
        "enabled": True,
        "words": ["小纤小纤"],
        "threshold": 0.1,
        "score": 1.5,
        # 免唤醒：打开后不判唤醒词，始终保持"已唤醒"的会话——
        # 开语音即进对话，静默不收起，会话被云端断开也会自动重建。
        # 界面顶栏的「免唤醒」开关直接改这一项，保存配置不会覆盖它。
        "hands_free": False,
    },
    "session": {
        "idle_timeout_s": 30,
        "chime": True,
        "greet": False,
        "pc_playback": False,
        "auto_face": True,
        "greeting_enabled": True,
        "greeting_text": "你好呀！欢迎来到纤意坊，我是小纤，随时为您效劳哦",
    },
    # 语音动作：鼓掌 / 挥手 / 握手 / 敬礼 / 跳舞，且必须二次确认。
    # prompt_text 是确认播报的前缀（默认会自动拼上动作名，如"是否确认执行跳舞"）；
    # ack_text 是确认通过后、动作开始前应的那一声；
    # dance_hold_s 是跳舞的持续时间，到点自动停止（跳舞是持续状态，不会自己停）。
    # dance_music_id 是跳舞的背景音乐曲目 id（音乐库里挑一首，空串 = 不配乐）：
    #   仅挂在"跳舞"这一支动作上——确认通过、起舞的同时自动开播，跳完自动停；
    #   其它动作（鼓掌/挥手/握手/敬礼）不受影响。
    "actions": {
        "enabled": True,
        "confirm_timeout_s": 30,
        "prompt_text": "请确保周围环境安全，是否确认执行",
        "ack_text": "好的",
        "dance_hold_s": 12,
        "dance_music_id": "",
        "prompt_voice_fallback": True,
        # 二次确认的本地判定：确认窗口里用本机 KWS 直接认这几个词，
        # 命中就立刻执行，不必等云端口述（实测播报完要 3~10 秒才听到"确认"）。
        # 云端 ASR 那条路完全保留：本地没命中的说法仍由 actions.is_confirm 判。
        # 误命中会让机器人真的动，所以词表分两档：
        #   前四个「确认/开始/确定/收到」是语义唯一的，给常规灵敏度；
        #   后面「没问题/可以/好的/执行/来吧/走起/同意」日常口语里出现得多，
        #         在 keywords 文件里降一档 boosting，多点证据才响。
        # 单字（好/行/对/嗯）不要加进来——环境里任何一声"嗯"都可能放出动作。
        "confirm_local_kws": True,
        "confirm_words": ["确认", "开始", "确定", "收到",
                          "没问题", "可以", "好的", "执行", "来吧", "走起", "同意"],
        "confirm_threshold": 0.3,
        # 本地命中后按住多久等云端半句转写做否决复核：
        # "不确认""先别开始""可以吗"里的确认词本地会按字面响，靠这段复核撤销。
        # 拿到半句就立刻判，不必等满；一直等不到才按时长算通过。
        "confirm_veto_hold_ms": 600,
    },
    # 音乐库 / 语音点歌：
    #   dir            曲目原文件目录（默认 data/music，可改到任意磁盘路径）
    #   match_threshold 歌名匹配门槛，0.62 是"包含关系"与"相似度"之间的经验值
    #   sing_fallback  曲库没命中时，让实时语音模型直接开口唱；
    #                  关掉则只语音说明"曲库里没有"，不唱）
    #   announce       播放/演唱前先说一句话（语音点歌是"给您唱一首《…》"，
    #                  界面试听是"好的，为你播放《…》"）
    #   barge_in       会话中放歌/配乐时，本地 KWS 听到 stop_words 里的
    #                  "停止"类词就停歌切倾听；
    #                  关掉后放歌期间完全不监听，只能等歌放完或从界面停止
    #   stop_words     放歌期间本地监听的停止词表（保存配置后自动重载）
    #   stop_threshold 停止词命中阈值，0.25 比唤醒词（0.1）保守，防歌曲撞词
    "music": {
        "enabled": True,
        "dir": "data/music",
        "match_threshold": 0.62,
        "sing_fallback": True,
        "max_upload_mb": 40,
        "announce": True,
        "barge_in": True,
        "stop_words": ["停止", "停止播放", "停止音乐", "停止唱歌",
                       "停歌", "停一下", "暂停", "暂停一下", "别唱了"],
        "stop_threshold": 0.25,
    },
    # 连接方式：机器人 → 本机这条腿走哪种网络。
    #   mode  ""       = 跟随原有规则（有公网地址就走公网，否则局域网）——默认值，
    #                    不改既有行为，老配置文件升级后完全照旧；
    #         "lan"    = 只走局域网（机器人连本机网卡地址）；
    #         "public" = 只走公网（跨网隧道自动建立，没有手动填地址）。
    # lan.pc_ip   本机在局域网里的地址；留空 = 自动探测（同 lan_ip()）。
    # lan.port    0 = 用 server.port。
    # lan.robot_ip 机器人端地址，保存时同步进 robot.host（SSH 目标 + 一键接入用）。
    # 蓝牙 PAN 链路不提供（两端代码均已移除）。
    "link": {
        "mode": "",
        "lan": {
            "pc_ip": "",
            "port": 0,
            "robot_ip": "",
            # 局域网 TLS：机器人 → 控制台这条腿改走 wss，由本机的 Caddy
            # 终结（tls internal），控制台自己仍只监听 127.0.0.1 明文 —— 所以
            # 探针、本机调试、证书坏了从回环进去救，全都不受影响。
            #   tls       默认 false：行为与未开启 TLS 时一字不差。老 config.json 没有这
            #             三个字段时按这里的默认值跑，升级不强制装证书。
            #   name      证书 SAN 里的主机名（Caddyfile 的站点地址、install.sh 写进
            #             机器人 /etc/hosts 的名字都是它，三处必须一致）。用它而不是
            #             用 IP：换网络时只改机器人 hosts 那一行，证书不用重签。
            #   tls_port  Caddy 监听端口。刻意不占 80/443 —— 不用管理员权限，
            #             也不跟本机别的东西抢端口。
            # 这个开关只认 data/config.json（/api/config 不收 lan 段），改完重启控制台。
            "tls": False,
            "name": "elf3-console.local",
            "tls_port": 8443,
        },
    },
}


def _deep_merge(base: dict, patch: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


class Config:
    """线程安全的配置容器。"""

    def __init__(self, path: Path = CONFIG_PATH) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._data = copy.deepcopy(DEFAULT_CONFIG)
        self.token_rotated = False
        # 老配置没有 robot.ssh_remember 这个字段，迁移前先看原始文件，
        # 不能看合并后的 _data（默认值会把它补齐，永远判断成"已有"）。
        self._stored_has_ssh_remember = self._raw_has_key("robot", "ssh_remember")
        self.load()
        self._migrate_persona()
        self._migrate_paths()
        self._migrate_wake()
        self._migrate_ssh_remember()
        self.ensure_token()

    def _raw_has_key(self, section: str, key: str) -> bool:
        """原始 config.json 里有没有这个字段（读不到就当有，不动文件）。"""
        try:
            stored = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return True
        if not isinstance(stored, dict):
            return True
        section_data = stored.get(section)
        if not isinstance(section_data, dict):
            return False
        return key in section_data

    def _migrate_ssh_remember(self) -> None:
        """把"存过密码"的老配置补成 ssh_remember=true。

        不补的话，升级后界面会显示成"未勾选记住"，用户点一次保存就会按
        未勾选把密码从 config.json 里清掉 —— 等于升级把密码弄丢了。
        """
        if self._stored_has_ssh_remember:
            return
        with self._lock:
            robot = self._data.setdefault("robot", {})
            robot["ssh_remember"] = bool(str(robot.get("ssh_password") or ""))
            self._persist_locked()

    def load(self) -> dict[str, Any]:
        with self._lock:
            if self.path.exists():
                try:
                    stored = json.loads(self.path.read_text(encoding="utf-8"))
                    self._data = _deep_merge(DEFAULT_CONFIG, stored)
                except (OSError, json.JSONDecodeError):
                    self._data = copy.deepcopy(DEFAULT_CONFIG)
            return copy.deepcopy(self._data)

    def _migrate_persona(self) -> None:
        """从「每个模型一份 instructions」迁到「统一 persona.text」。

        只做一次：persona.text 为空时，把当前生效模型那份提示词搬过来，
        没有就落默认人设。顺带清掉早期版本误写进配置文件的掩码字段。
        """
        with self._lock:
            dirty = False
            persona = self._data.setdefault("persona", {})
            if not str(persona.get("text") or "").strip():
                models = self._data.get("models") or {}
                pid = str(models.get("active") or "doubao")
                legacy = ((models.get(pid) or {}).get("instructions") or "").strip()
                persona["text"] = legacy or DEFAULT_PERSONA
                dirty = True
            for model in (self._data.get("models") or {}).values():
                if not isinstance(model, dict):
                    continue
                for stray in ("api_key_masked", "has_key"):
                    if stray in model:
                        model.pop(stray, None)
                        dirty = True
            if dirty:
                self._persist_locked()

    def _migrate_paths(self) -> None:
        """把散落在程序目录外的资源收回包内。

        以前 music.dir 存的是绝对路径（E:\\WorkBuddy_Workspace\\Robot\\music）。
        整包拷到另一台电脑、或换盘符之后，这个路径不存在，曲目会全部变成
        「文件缺失」，而且界面上看不出来是哪一步坏的。

        迁移只做最安全的一种：旧路径**确实不存在**、包内 data/music 存在时，
        改回相对路径 data/music。旧路径还在就一个字都不动 —— 用户可能真的把
        音乐库放在 NAS 或移动硬盘上。

        还有一种情况：旧路径存在、但就是包内的 data/music（旧配置把绝对路径
        存了进去），也改回相对形式。目录内容不变，只是让整包拷贝后仍然有效。
        """
        with self._lock:
            music = self._data.get("music") or {}
            raw = str(music.get("dir") or "").strip()
            if not raw:
                return
            path = Path(os.path.expandvars(os.path.expanduser(raw)))
            if not path.is_absolute():
                return
            bundled = BASE_DIR / "data" / "music"
            if path.exists():
                try:
                    same = path.resolve() == bundled.resolve()
                except OSError:
                    same = False
                if not same:
                    return
            elif not bundled.is_dir():
                return
            music["dir"] = "data/music"
            self._data["music"] = music
            self._persist_locked()

    def _migrate_wake(self) -> None:
        """唤醒词总开关下线，旧配置按词表校正一次。

        旧界面允许"留着唤醒词、把开关关掉"。关掉之后点开语音其实进的是免唤醒模式
        （和顶栏那个按钮完全同一个行为），所以那个开关跟 `hands_free` 是重复的。
        新界面只保留一种语义：**有词就判唤醒，没词只能走免唤醒**。这里把旧的
        `enabled` 按词表重算一遍，免得升级后"看着有唤醒词、喊了没反应"。

        阈值同理：范围从 0.05~0.9 收到 0.05~0.5，旧值超出范围时滑杆根本表示不出来
        （界面会显示 0.50，引擎却在用 0.90）。夹一次并落盘，之后界面与引擎一致。
        """
        with self._lock:
            wake = self._data.get("wake")
            if not isinstance(wake, dict):
                return
            words = [str(w) for w in (wake.get("words") or []) if str(w).strip()]
            want = bool(words)
            dirty = False
            if bool(wake.get("enabled", want)) != want:
                wake["enabled"] = want
                dirty = True
            try:
                th = float(wake.get("threshold", 0.1))
            except (TypeError, ValueError):
                th = 0.1
            fixed = round(min(0.5, max(0.05, th)) / 0.05) * 0.05
            fixed = round(fixed, 2)
            if abs(fixed - th) > 1e-9:
                wake["threshold"] = fixed
                dirty = True
            if dirty:
                self._data["wake"] = wake
                self._persist_locked()

    def ensure_token(self) -> bool:
        """没有令牌、或仍是旧的弱口令，就生成一个新的并落盘。"""
        current = str((self._data.get("server") or {}).get("token") or "")
        if current not in LEGACY_TOKENS and len(current) >= 24:
            return False
        self._data.setdefault("server", {})["token"] = new_access_token()
        self._persist_locked()
        self.token_rotated = True
        return True

    def rotate_token(self) -> str:
        token = new_access_token()
        with self._lock:
            self._data.setdefault("server", {})["token"] = token
            self._persist_locked()
        return token

    def _persist_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        harden_file(self.path)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._data = _deep_merge(self._data, patch)
            self._persist_locked()
            return copy.deepcopy(self._data)

    def get(self, *keys: str, default: Any = None) -> Any:
        """读配置。

        dict / list 一律返回**深拷贝**，调用方原地修改不会污染
        运行中的配置（以前只有 snapshot() 拷贝，public_config() 能安全 pop
        全靠调用者自觉）。标量（str / int / float / bool / None）直接返回 ——
        这是每帧、每次状态推送都在走的热路径，不能为了安全给它加拷贝。
        """
        node: Any = self._data
        for key in keys:
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        if isinstance(node, (dict, list)):
            return copy.deepcopy(node)
        return node
