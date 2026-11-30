"""配置持久化。默认值 + 深合并，前端只提交自己那一段也不会冲掉别的设置。"""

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

from netlink import DEFAULT_LAN_TLS, DEFAULT_TLS_NAME, DEFAULT_TLS_PORT

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CONFIG_PATH = DATA_DIR / "config.json"

def new_access_token() -> str:
    return secrets.token_urlsafe(24)


def harden_file(path: Path) -> None:
    """只留当前用户可读。POSIX 用 0600，Windows 走 icacls；失败不影响主流程。"""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    if sys.platform != "win32":
        return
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
        # 启动时为每个安装目录生成独立令牌。
        "token": "",
        # cloudflared 后面所有请求都来自 127.0.0.1，登录限流会退化成全局，
        # 打开后改用 CF-Connecting-IP / X-Forwarded-For 的第一跳做客户端标识。
        # 只在确实挂了可信代理时打开，否则请求头可伪造。
        "trust_proxy": False,
        # 本机启用 HTTPS 时会话 Cookie 加 Secure；明文局域网下加了会登录即掉
        "tls": False,
        # 累计失败次数 → 冷却秒数，取命中的最高一档，从最后一次失败起算。
        # 本机来源（且没带代理头）不计数，免得公网被拍烂时自己也进不去。
        "login_limit": {
            "window": 3600,
            "tiers": [[8, 60], [20, 600], [50, 3600]],
        },
    },
    "robot": {
        # 机器人地址，用于判断本机走哪块网卡；也是 SSH 目标
        "host": "",
        "ssh_port": 22,
        "ssh_user": "bxi",
        "ssh_password": "",
        "ssh_remember": False,
        "ssh_fingerprint": "",
        "mic_device": "default",
        "speaker_device": "default",
        # 当前连接哪一台不落盘：退出后就忘，下次以实际上线的机器人为准
    },
    "region": {
        "province": "",
        "city": "",
        "district": "",
        # 坐标由 weather 模块地理编码后回填，填一次就不用再解析中文地名
        "lat": 0.0,
        "lon": 0.0,
        "source": "",
        "updated": "",
    },
    "weather": {
        "enabled": True,
        "source": "open-meteo",
        "ttl_minutes": 10,
        "detail": True,
    },
    "persona": {
        "text": DEFAULT_PERSONA,
    },
    "models": {
        "active": "doubao",
        "doubao": {
            "api_key": "",
            # Vivi 2.0 在官方的唱歌音色名单里，开 enable_music 效果最稳
            "voice": "zh_female_vv_uranus_bigtts",
            "speed": 0,
            "loudness": 0,
            "enable_music": True,
        },
        "qwen": {
            "api_key": "",
            "workspace_id": "",
            "region": "cn-beijing",
            "voice": "longanqian_v3.1",
            "speech_rate": 1.0,
            "input_language": "zh",
        },
    },
    "wake": {
        "enabled": True,
        "words": ["小纤小纤"],
        "threshold": 0.1,
        "score": 1.5,
        # 免唤醒：不判唤醒词，开语音即进会话，断线也会自动重建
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
    "actions": {
        "enabled": True,
        "confirm_timeout_s": 30,
        "prompt_text": "请确保周围环境安全，是否确认执行",
        "ack_text": "好的",
        # 跳舞是持续状态，到点由服务端发停止，不然会一直跳下去
        "dance_hold_s": 12,
        "dance_music_id": "",
        "prompt_voice_fallback": True,
        # 确认窗口里用本机 KWS 直接认这几个词，不用等云端口述。
        # 单字（好/行/对/嗯）不要加，环境里一声"嗯"就可能放出动作。
        "confirm_local_kws": True,
        "confirm_words": ["确认", "开始", "确定", "收到",
                          "没问题", "可以", "好的", "执行", "来吧", "走起", "同意"],
        "confirm_threshold": 0.3,
        # 本地命中后按住这么久，等云端的半句转写回来做否决复核
        "confirm_veto_hold_ms": 600,
    },
    "music": {
        "enabled": True,
        "dir": "data/music",
        # 0.62 是"歌名被包含"和"发音相近"之间的经验值
        "match_threshold": 0.62,
        "sing_fallback": True,
        "max_upload_mb": 40,
        "announce": True,
        "barge_in": True,
        "stop_words": ["停止", "停止播放", "停止音乐", "停止唱歌",
                       "停歌", "停一下", "暂停", "暂停一下", "别唱了"],
        "stop_threshold": 0.25,
    },
    "link": {
        "mode": "lan",
        "lan": {
            "pc_ip": "",
            "port": 0,
            "robot_ip": "",
            "tls": DEFAULT_LAN_TLS,
            "name": DEFAULT_TLS_NAME,
            "tls_port": DEFAULT_TLS_PORT,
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
        self.load()
        self.ensure_token()

    def load(self) -> dict[str, Any]:
        with self._lock:
            if self.path.exists():
                try:
                    stored = json.loads(self.path.read_text(encoding="utf-8"))
                    self._data = _deep_merge(DEFAULT_CONFIG, stored)
                except (OSError, json.JSONDecodeError):
                    self._data = copy.deepcopy(DEFAULT_CONFIG)
            return copy.deepcopy(self._data)

    def ensure_token(self) -> bool:
        current = str((self._data.get("server") or {}).get("token") or "")
        if len(current) >= 24:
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
        """返回配置中的容器副本，防止调用方绕过配置锁修改内容。"""
        node: Any = self._data
        for key in keys:
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        if isinstance(node, (dict, list)):
            return copy.deepcopy(node)
        return node
