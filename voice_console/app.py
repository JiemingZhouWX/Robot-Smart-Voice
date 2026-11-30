"""ELF3 本机控制台连接浏览器、机器人音频和云端实时语音服务。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import ipaddress
import json
import logging
import os
import queue as thread_queue
import secrets
import shlex
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

import actions as action_policy
import audio as audio_utils
import catalog
import greeting as greeting_mod
import music as music_mod
import netlink
import qa
import robotpair
import robots as robot_registry
import switchplan
import tlsinfo
import wakeword
import weather as weather_mod
from providers import build_session
from settings import Config, harden_file
from tunnel import Tunnel, ws_url
from wakeword import WakeWordEngine

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
ACTION_LOG = BASE_DIR / "data" / "actions.jsonl"
MUSIC_LOG = BASE_DIR / "data" / "music.jsonl"

CONSOLE_VERSION = "1.0"

# 浏览器从 /launcher 跳回本机启动器。
LAUNCHER_PORT = 8771

# 机器人按 24 kHz 播放欢迎语和提示音。
OUT_RATE = greeting_mod.AUDIO_RATE

# 与动作模块共用停止词，避免把歌词里的单个“停”识别为口令。
MUSIC_STOP_WORDS = action_policy.MUSIC_STOP_WORDS

# 日常应答词使用较低的识别权重，减少误触发。
CONFIRM_KWS_WORDS = ("确认", "开始", "确定", "收到")
CONFIRM_KWS_SOFT_WORDS = ("没问题", "可以", "好的", "执行", "来吧", "走起", "同意")
CONFIRM_KWS_SCORES = {word: 1.0 for word in CONFIRM_KWS_SOFT_WORDS}
CONFIRM_KWS_ALL = CONFIRM_KWS_WORDS + CONFIRM_KWS_SOFT_WORDS

# 给云端转写留出否决本地识别结果的时间。
CONFIRM_VETO_HOLD_S = 0.6


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("console")

cfg = Config()
music_mod.init(cfg)
weather_mod.init(cfg)


def persona_text() -> str:
    return str(cfg.get("persona", "text", default="") or "").strip()


def voice_label(provider_id: str, value: str) -> str:
    """音色 ID 换成人看的名字，只用在日志和提示里；协议里永远发 ID。"""
    if not value:
        return "默认"
    meta = catalog.get_provider(provider_id) or {}
    for param in meta.get("params") or []:
        if param.get("key") != "voice":
            continue
        for option in param.get("options") or []:
            if option.get("value") == value:
                return str(option.get("label") or value)
    return value


def provider_sings(provider_id: str) -> bool:
    """千问链路没有 enable_music，切换提示和点歌降级共用模型目录中的能力标记。"""
    meta = catalog.get_provider(provider_id) or {}
    return bool(meta.get("sing", True))


app = FastAPI(title="实时语音控制台", version=CONSOLE_VERSION)

FACE_WHITELIST = {"awkward", "think", "dance"}

ACTION_HINT = (
    "\n\n【动作能力】你可以做这几个动作：鼓掌、挥手、握手、敬礼、跳舞。"
    "这些动作由系统替你执行：用户提出动作请求时，系统会自动接管并做一次安全确认，"
    "你不需要解释流程，也不要重复答应。"
    "如果用户问你会不会跳舞、会不会鼓掌，就自然回答“会的”，"
    "绝对不要说自己不能做动作、不要拒绝，也不要说自己只是聊天的机器人。"
)


def _with_action_hint(instructions: str) -> str:
    text = str(instructions or "")
    return text.rstrip() + ACTION_HINT


SESSION_COOKIE = "vc_session"
SESSION_MAX_AGE = 7 * 24 * 3600
PUBLIC_API_PATHS = {"/api/auth/login", "/api/auth/status"}

# 服务端会话与浏览器 Cookie 同时过期。
_sessions: dict[str, float] = {}
_sessions_lock = threading.Lock()
_login_fails: dict[str, list[float]] = {}


def _sweep_sessions_locked(now: float) -> None:
    for sid, expires in list(_sessions.items()):
        if expires <= now:
            _sessions.pop(sid, None)


def _mask_token(value: str) -> str:
    """日志和界面仅显示令牌的首尾字符。"""
    if len(value) <= 8:
        return "…"
    return f"{value[:4]}…{value[-4:]}"


def current_token() -> str:
    return str(cfg.get("server", "token", default="") or "")


def token_matches(value: str) -> bool:
    expected = current_token()
    if not expected or not value:
        return False
    return hmac.compare_digest(value.encode("utf-8"), expected.encode("utf-8"))


def open_session() -> str:
    """新建会话，顺手清扫过期的。"""
    sid = secrets.token_urlsafe(24)
    now = time.monotonic()
    with _sessions_lock:
        _sweep_sessions_locked(now)
        _sessions[sid] = now + SESSION_MAX_AGE
    return sid


def drop_session(sid: str) -> None:
    with _sessions_lock:
        _sessions.pop(sid, None)


def session_ok(sid: str | None) -> bool:
    if not sid:
        return False
    now = time.monotonic()
    with _sessions_lock:
        expires = _sessions.get(sid)
        if expires is None:
            return False
        if expires <= now:
            _sessions.pop(sid, None)
            return False
        return True


def is_authed(request: Request) -> bool:
    if session_ok(request.cookies.get(SESSION_COOKIE)):
        return True
    header = request.headers.get("authorization") or ""
    if header.lower().startswith("bearer "):
        return token_matches(header[7:].strip())
    return False


# 累计失败次数 -> 冷却秒数，从最后一次失败起算。
# 窗口给到 1 小时，长周期档位才可能命中；本机来源单独放行，
# 否则隧道下（源地址全是 127.0.0.1）有人把门拍烂，自己也进不去。
_LOGIN_TIERS_DEFAULT: tuple[tuple[int, int], ...] = ((8, 60), (20, 600), (50, 3600))


def login_limit() -> dict[str, Any]:
    """读 server.login_limit；非法值退回默认，不让一处填错把门锁死。"""
    conf = cfg.get("server", "login_limit", default={}) or {}
    try:
        window = int(conf.get("window") or 3600)
    except (TypeError, ValueError):
        window = 3600
    tiers: list[tuple[int, int]] = []
    for item in conf.get("tiers") or ():
        try:
            fails, secs = int(item[0]), int(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if fails > 0 and secs > 0:
            tiers.append((fails, secs))
    tiers.sort()
    return {"window": max(window, 60), "tiers": tiers or list(_LOGIN_TIERS_DEFAULT)}


def lock_seconds(client: str) -> int:
    """还要等多少秒才能再试；0 表示现在就可以试。"""
    conf = login_limit()
    now = time.monotonic()
    hits = [t for t in _login_fails.get(client, []) if now - t < conf["window"]]
    if hits:
        _login_fails[client] = hits
    else:
        _login_fails.pop(client, None)      # 顺手清条目，别让字典只增不减
    # 从最高档往下找第一个达标的，失败累积到下一档就自动换更长的冷却
    for fails, secs in reversed(conf["tiers"]):
        if len(hits) >= fails:
            remain = int(secs - (now - hits[-1]))
            return remain if remain > 0 else 0
    return 0


def note_fail(client: str) -> int:
    """记一次失败，返回窗口内的累计次数。"""
    now = time.monotonic()
    window = login_limit()["window"]
    hits = [t for t in _login_fails.get(client, []) if now - t < window]
    hits.append(now)
    _login_fails[client] = hits
    return len(hits)


def clear_fails(client: str) -> None:
    """登录成功就把这个来源的失败记录抹掉，否则错了 7 次之后再成功，冷却还挂着。"""
    _login_fails.pop(client, None)


def _is_loopback_host(host: str) -> bool:
    """也识别 IPv4 映射地址，例如 ::ffff:127.0.0.1。"""
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def loopback_exempt(request: Request) -> bool:
    """反向代理也会从回环地址连入，只有直接来自本机的请求才能豁免限流。"""
    if request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for"):
        return False
    host = request.client.host if request.client else ""
    return _is_loopback_host(host)


def client_key(request: Request) -> str:
    """反向代理下连接地址相同，仅在显式信任代理时使用其第一跳地址。"""
    if bool(cfg.get("server", "trust_proxy", default=False)):
        for header in ("cf-connecting-ip", "x-forwarded-for"):
            value = request.headers.get(header)
            if value:
                return value.split(",")[0].strip() or "?"
    return request.client.host if request.client else "?"


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and path not in PUBLIC_API_PATHS:
        if not is_authed(request):
            return JSONResponse(
                {"ok": False, "error": "未登录或令牌失效", "code": "login_required"},
                status_code=401,
            )
    response = await call_next(request)
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/api/auth/login")
async def api_login(request: Request) -> JSONResponse:
    client = client_key(request)
    local = loopback_exempt(request)
    if not local:
        wait = lock_seconds(client)
        if wait:
            log.warning("登录冷却中（%s）：还需 %s 秒", client, wait)
            return JSONResponse(
                {"ok": False, "error": f"尝试过于频繁，请 {wait} 秒后再试", "retry_after": wait},
                status_code=429,
                headers={"Retry-After": str(wait)},
            )
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        body = {}
    if not token_matches(str(body.get("token", "")).strip()):
        if local:
            # 本机不计数、不拖延：能在本机跑脚本的人直接读 config.json 就有了，
            # 拦他没有任何收益，只会让"被锁在门外"变成真的。
            return JSONResponse({"ok": False, "error": "访问令牌不正确"}, status_code=401)
        count = note_fail(client)
        # 指数退避（上限 2 秒）：隧道下即使 trust_proxy 没开，
        # 攻击者也会被拖慢，而不是只把合法用户挡在门外。
        await asyncio.sleep(min(0.4 * (2 ** min(count - 1, 3)), 2.0))
        return JSONResponse({"ok": False, "error": "访问令牌不正确"}, status_code=401)

    clear_fails(client)
    sid = open_session()
    response = JSONResponse({"ok": True})
    response.set_cookie(
        SESSION_COOKIE, sid, max_age=SESSION_MAX_AGE,
        httponly=True, samesite="lax", path="/",
        # 只有确实启用 HTTPS 才加 Secure，明文局域网下加了会登录即掉线
        secure=bool(cfg.get("server", "tls", default=False)),
    )
    log.info("控制台登录成功（%s）", client)
    return response


@app.post("/api/auth/logout")
async def api_logout(request: Request) -> JSONResponse:
    sid = request.cookies.get(SESSION_COOKIE)
    if sid:
        drop_session(sid)
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@app.get("/api/auth/status")
async def api_auth_status(request: Request) -> JSONResponse:
    return JSONResponse({"authed": is_authed(request)})


@app.post("/api/auth/rotate")
async def api_auth_rotate(request: Request) -> JSONResponse:
    token = cfg.rotate_token()
    keep = request.cookies.get(SESSION_COOKIE)
    with _sessions_lock:
        _sessions.clear()
        if keep:
            # 发起轮换的这个会话保持登录，其它会话全部失效
            _sessions[keep] = time.monotonic() + SESSION_MAX_AGE
    hub.push_log("访问令牌已轮换，其他会话已失效")
    return JSONResponse({"ok": True, "token": token})


class _AuditWriter:
    """按入队顺序写审计日志，避免磁盘延迟阻塞语音确认。"""

    def __init__(self) -> None:
        self._queue: thread_queue.Queue[tuple[Path, dict[str, Any]] | None] = (
            thread_queue.Queue()
        )
        self._thread = threading.Thread(target=self._run, name="audit", daemon=True)
        self._thread.start()

    def write(self, path: Path, item: dict[str, Any]) -> None:
        record = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), **item}
        self._queue.put((path, record))

    def _run(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            path, record = job
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as fp:
                    fp.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError:
                pass

    def stop(self) -> None:
        self._queue.put(None)


_audit = _AuditWriter()

# 后台任务统一走 spawn()：持有引用、结束时记异常、取消不算异常。
# 裸 create_task 不保存引用可能被 GC，出错也只剩一句没人看的警告。
_BACKGROUND_TASKS: set[asyncio.Task] = set()


def spawn(coro, name: str = "") -> asyncio.Task:
    task = asyncio.create_task(coro, name=name or None)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_background_done)
    return task


def _background_done(task: asyncio.Task) -> None:
    _BACKGROUND_TASKS.discard(task)
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        log.warning("后台任务 %s 异常：%r", task.get_name(), exc)


class Hub:
    """机器人通道 + 模型会话 + 浏览器通道的唯一编排点。"""

    def __init__(self) -> None:
        self.robot: WebSocket | None = None
        self.robot_info: dict[str, Any] = {}
        self.robot_since = 0.0
        self.consoles: set[WebSocket] = set()

        # 同一网络里可能有好几台机器人连着，但通道只有一条（self.robot）。
        # 没被选中的留在 _robots 里待接入：不踢、也不收发音频。
        self._robots = robot_registry.Registry()
        # 选择只在本次运行内有效，current 从空开始，第一台上线自动接管
        self.current_key = ""
        self._seen: list[dict[str, Any]] = []
        self._robot_lock = asyncio.Lock()

        self.enabled = False
        self.state = "idle"          # idle | listening | connecting | live | error
        self.last_error = ""
        self.session: Any = None
        self.session_provider = ""
        self.session_model = ""      # 云端确认的模型号（session.created echo）
        self.session_voice = ""      # 云端确认的音色
        self.session_started = 0.0
        self.connect_ms = 0

        # 握手最长 35 秒，不持锁；用这两个字段防重入、判断期间是否被要求结束
        self._connecting = False
        self._session_epoch = 0
        # 会话建立失败后，回到 listening 的时间点
        self._wake_retry_at = 0.0

        # KWS 推理专用单线程池：ONNX 推理移出事件循环，单线程保证喂帧顺序
        self._kws_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kws")

        # 回执里写了别的采样率时置位，并拒绝推给机器人（它固定 24 kHz）
        self._audio_rate_mismatch = False
        self._audio_rate_warned = False

        self.wake = WakeWordEngine(
            words=cfg.get("wake", "words", default=[]),
            threshold=cfg.get("wake", "threshold", default=0.25),
            score=cfg.get("wake", "score", default=1.5),
        )

        # 停止词独立一份关键词文件，不覆盖唤醒词。
        # 阈值比唤醒词保守：宁可喊停多试一次，也不要歌里撞个词就停。
        self._stop_kw = WakeWordEngine(
            words=list(cfg.get("music", "stop_words", default=MUSIC_STOP_WORDS)
                       or MUSIC_STOP_WORDS),
            threshold=float(cfg.get("music", "stop_threshold", default=0.25)),
            keywords_path=wakeword.KEYWORDS_PATH.with_name("keywords_stop.txt"),
        )

        # 确认词由本地 KWS 直接认，不等云端口述（实测要 3~10 秒）。
        # 阈值保守：误命中会让机器人真的动；加载放后台，回调里只喂数据。
        self._confirm_kw = WakeWordEngine(
            words=list(cfg.get("actions", "confirm_words", default=CONFIRM_KWS_ALL)
                       or CONFIRM_KWS_ALL),
            threshold=float(cfg.get("actions", "confirm_threshold", default=0.3)),
            scores=dict(CONFIRM_KWS_SCORES),
            keywords_path=wakeword.KEYWORDS_PATH.with_name("keywords_confirm.txt"),
        )
        # 开窗时的转写位置：复核只看窗口内新说的半句，
        # 免得拿上一句里的"不"把这次确认废掉
        self._confirm_kw_base = ""

        # 免唤醒：不判唤醒词，会话断了由 tick 重建
        self._hf_retry_at = 0.0
        self._hf_fails = 0

        # 点歌预判：半句听出点歌就先压住模型的抢答
        self._preempt_done = False       # 这一轮已经预判过了
        self._preempt_keep_buf = False   # 预判打断时别把半句转写落档（等 final）
        self._preempt_pending = False    # 预判之后还在等 final
        self._preempt_fired = False      # 等不到 final，已用半句兜底点过歌
        self._preempt_fired_at = 0.0     # 兜底点歌的时刻，过期作废
        self._preempt_keep_at = 0.0      # 置 keep_buf 的时刻，过期作废

        # 天气也做预判：模型没有实时数据，先开口就会说错，再打断播真数据
        # 听起来更怪。半句听出在问天气就先压下行，final 到了直接念本地数据。
        self._weather_preempt_done = False
        self._weather_hint_at = 0.0      # 上次提示"还没设地区"的时间，防连珠炮

        # 上行健康度：积压、丢帧、发送耗时，用来看是不是网络原因
        self._up_dropped = 0
        self._up_warn_at = 0.0
        self._up_send_ms = 0.0

        self.mic_wave: deque[float] = deque([0.0] * 96, maxlen=96)
        self.spk_level = 0.0
        self.mic_level = 0.0
        self.rx_frames = 0
        self.rx_bytes = 0
        self.tx_bytes = 0
        self.turns = 0
        self.last_rtt_ms = 0

        # 对话全程记录，刷新页面不丢；role: user | assistant | event
        self.chat_records: deque[dict[str, Any]] = deque(maxlen=400)
        self._asst_partial = ""
        # 被打断时可能只有 delta 没有 final，这里兜底落档
        self._speech_buf = ""
        self._chat_dup: tuple[str, float] = ("", 0.0)

        # 唤醒后的欢迎语
        self.greeting_pcm: bytes | None = None
        self.greeting_key: tuple[str, str, str] = ("", "", "")   # (provider, voice, text)
        self._greet_mute_until = 0.0     # 欢迎语播放期间，麦克风上行全部替换为静音帧

        # 当前表情，只做屏显
        self.face = "awkward"
        self.face_since = time.monotonic()

        # 语音动作：待确认的请求 / 冷却时间 / 提示语预热状态
        self.pending_action: dict[str, Any] | None = None
        self.action_busy_until = 0.0
        self.action_seq = 0
        self._prompt_warm_task: asyncio.Task | None = None
        # 提示播报序号：确认请求被取消/替换后，迟到的合成结果不许再插进来播
        self._prompt_seq = 0
        # 云端合成串行化：预热和现场兜底同时开两路会互相抢额度，反而更慢
        self._synth_lock = asyncio.Lock()
        # 确认和执行期间丢弃模型下行音频，否则模型会对着"确认"自说自话，
        # 还会和确认播报叠在一起
        self._down_gate_until = 0.0
        self._dance_task: asyncio.Task | None = None
        # 提示音（含离线 TTS）预计播完的时刻：用户抢在提示没说完时回答「确认」，
        # 要等它说完再应「好的」，否则两条声音会叠在一起
        self._prompt_playing_until = 0.0

        # 音乐和模型语音走同一条扬声器，播放期间必须闸住下行。
        # source=model-sing 是虚拟曲目：模型直接唱，这里只借状态复用
        # 停止词打断和前端进度条，没有推流任务。
        self.music_task: asyncio.Task | None = None
        self.music: dict[str, Any] | None = None
        self.music_seq = 0
        self._sing_hint_logged = False
        # 收尾不能只等 turn_done：云端 cancel 后可能不再发 response.done，
        # music 一直非空，后面每句都会被"音乐播放中"吞掉
        self._sing_guard: asyncio.Task | None = None
        self._sing_started = 0.0
        self._sing_last_audio = 0.0
        self._sing_heard = False

        # 放歌时用本地 KWS 听停止词，命中才停；RMS 突增太灵敏，早有取舍。
        # _barge_lock 防止同一句"停止"在停歌过程中重复触发。
        self._barge_lock = False

        self._lock = asyncio.Lock()
        self._up_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=64)
        self._pump: asyncio.Task | None = None
        self._tick: asyncio.Task | None = None
        self._last_user_activity = time.monotonic()
        self._user_end_at = 0.0
        self._first_text_seen = False
        self._retrigger_guard = 0.0
        self._logs: deque[dict[str, Any]] = deque(maxlen=300)
        self.tunnel = Tunnel()
        self._tunnel_guard: asyncio.Task | None = None
        # "机器人还没拿到最新公网地址"的挂起标记，看门狗每 60 秒补试一次
        self._tunnel_pending_sync = False

    # 基础设施
    def push_log(self, message: str, level: str = "info") -> None:
        item = {"t": time.strftime("%H:%M:%S"), "level": level, "msg": message}
        self._logs.append(item)
        log.info("[%s] %s", level, message)
        spawn(self.broadcast({"t": "log", "data": item}), "log-broadcast")

    async def _send_console(self, ws: WebSocket, payload: dict[str, Any]) -> None:
        """给单个浏览器发一帧，带超时。"""
        await asyncio.wait_for(ws.send_json(payload), timeout=0.5)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        """各浏览器独立超时，避免单个断线页面阻塞音频转发。"""
        if not self.consoles:
            return
        targets = list(self.consoles)
        results = await asyncio.gather(
            *(self._send_console(ws, payload) for ws in targets),
            return_exceptions=True,
        )
        for ws, result in zip(targets, results):
            if isinstance(result, BaseException):
                self.consoles.discard(ws)

    # 对话记录
    def _push_chat(self, role: str, text: str, tag: str = "",
                   broadcast: bool = True) -> None:
        """流式文本已推送时只留档，避免浏览器重复显示。"""
        text = (text or "").strip()
        if not text:
            return
        item = {
            "t": time.strftime("%H:%M:%S"),
            "role": role,          # user | assistant | event
            "text": text,
            "tag": tag,           # wake=唤醒词 greet=欢迎语 空=普通对话
        }
        self.chat_records.append(item)
        if broadcast:
            spawn(self.broadcast({
                "t": "asr",
                "data": {"role": role, "text": text, "mode": "final", "tag": tag},
            }))

    def push_chat_event(self, text: str) -> None:
        """系统事件（开启/结束/错误等）也进对话时间线，方便调试。"""
        self._push_chat("event", text)

    def note_user_said(self, text: str, tag: str = "", quiet: bool = True) -> bool:
        """只收到流式转写的轮次也要归档，短时间内的重复文本只记一次。"""
        text = (text or "").strip()
        if not text:
            return False
        now = time.monotonic()
        last_text, last_at = self._chat_dup
        if text == last_text and now - last_at < 3.0:
            return False
        self._chat_dup = (text, now)
        self._push_chat("user", text, tag=tag, broadcast=not quiet)
        return True

    def _flush_speech_buf(self) -> None:
        """把只收到 delta 的语音补成 final，前端靠它把闪烁的气泡定稿。"""
        text = self._speech_buf.strip()
        self._speech_buf = ""
        if text:
            self.note_user_said(text, quiet=False)

    def snapshot(self) -> dict[str, Any]:
        link = _link_snapshot()
        return {
            "enabled": self.enabled,
            "state": self.state,
            "face": self.face,
            "hands_free": self._hands_free(),
            "pending_action": (
                {
                    "id": self.pending_action["id"],
                    "label": self.pending_action["label"],
                    "left_s": max(0, int(self.pending_action["deadline"] - time.monotonic())),
                }
                if self.pending_action else None
            ),
            "provider": self.session_provider,
            "session_model": self.session_model,
            "session_voice": self.session_voice,
            "config_provider": cfg.get("models", "active", default="doubao"),
            "console_version": CONSOLE_VERSION,
            "last_error": self.last_error,
            "robot_online": self.robot is not None,
            "robot_info": self.robot_info,
            "robot_since": self.robot_since,
            "robots": self.robots_payload(),
            "wake": self.wake.status(),
            "kws": {
                "confirm": self._confirm_kw.status(),
                "stop": self._stop_kw.status(),
            },
            "metrics": {
                "rx_frames": self.rx_frames,
                "rx_kb": round(self.rx_bytes / 1024, 1),
                "tx_kb": round(self.tx_bytes / 1024, 1),
                "turns": self.turns,
                "rtt_ms": self.last_rtt_ms,
                "connect_ms": self.connect_ms,
                "uptime_s": int(time.monotonic() - self.session_started) if self.session_started else 0,
                # 上行健康度：backlog 是还没发出去的音频（20ms/帧），
                # dropped 累计被丢的帧（>0 说明网络跟不上，识别会断字）
                "up_backlog": self._up_queue.qsize(),
                "up_dropped": self._up_dropped,
                "up_send_ms": round(self._up_send_ms, 1),
            },
            "tunnel": {
                "running": self.tunnel.running,
                "url": self.tunnel.public_url,
                "ws": ws_url(self.tunnel.public_url),
                "console": f"{self.tunnel.public_url}/" if self.tunnel.public_url else "",
                "error": self.tunnel.error,
                "binary": bool(self.tunnel.binary()),
            },
            "lan_url": link["lan_url"],
            "link": link,
            "music": self.music_snapshot(),
            # 天气只放两个轻量字段：完整状态（含缓存与当前温度）走 /api/weather，
            # 不能塞进每 40ms 就可能推一次的状态快照里
            "weather": {
                "enabled": bool(cfg.get("weather", "enabled", default=True)),
                "city": str(cfg.get("region", "city", default="") or ""),
            },
        }

    def music_snapshot(self) -> dict[str, Any]:
        """正在播放的音乐（前端底部的"正在播放"条用它）。"""
        if not self.music:
            return {"playing": False}
        total = float(self.music.get("duration") or 0)
        pos = float(self.music.get("position") or 0)
        # model-sing（模型直接演唱）没有推流任务：只要虚拟曲目还在就视为播放中
        playing = (self.music_task is not None and not self.music_task.done()) or (
            self.music.get("source") == "model-sing"
        )
        return {
            "playing": bool(playing),
            "id": self.music.get("id", ""),
            "title": self.music.get("title", ""),
            "artist": self.music.get("artist", ""),
            "source": self.music.get("source", "library"),   # library | model-sing
            "position": round(min(pos, total), 1),
            "duration": round(total, 1),
            "reason": self.music.get("reason", ""),
        }

    async def push_state(self) -> None:
        await self.broadcast({"t": "state", "data": self.snapshot()})

    # 免唤醒
    def _hands_free(self) -> bool:
        """免唤醒模式在断线后自动重建会话。"""
        return bool(cfg.get("wake", "hands_free", default=False))

    # 浏览器关闭时仍需切换表情；FaceKeeper 每三秒续期以覆盖桥接层的五秒保持期。
    FACE_BY_STATE = {
        "idle": "awkward",
        "listening": "awkward",    # 已开语音、等唤醒词：默认表情
        "connecting": "dance",     # 被唤醒，欢迎语播报：机器人说话
        "live": "think",           # 会话建立，进入倾听/思考
        "error": "awkward",
    }
    FACE_NAMES = {"awkward", "think", "dance"}

    def set_face(self, name: str, reason: str = "") -> None:
        """切换机器人表情（纯屏显）。同名重复调用直接忽略。"""
        if name not in self.FACE_NAMES:
            return
        if name == self.face:
            return
        self.face = name
        self.face_since = time.monotonic()
        if (
            cfg.get("session", "auto_face", default=True)
            and self.robot is not None
        ):
            spawn(self.send_robot({"type": "face", "name": name}))
        spawn(self.broadcast({
            "t": "face", "data": {"name": name, "reason": reason},
        }))

    def set_state(self, state: str, error: str = "") -> None:
        self.state = state
        if error:
            self.last_error = error
        spawn(self.push_state())
        # 状态一变就把表情拨回默认值，会话内的细分由 on_session_event 覆盖。
        # 机器人不在线时也要记准 self.face，否则重连会把旧表情补上屏。
        self.set_face(self.FACE_BY_STATE.get(state, "awkward"), f"state:{state}")

    # 当前连接机器人
    def _known_rows(self) -> list[dict[str, Any]]:
        """本次运行期间见过的机器人（仅内存，退出即清空）。"""
        return [dict(item) for item in self._seen]

    def _known_keys(self) -> set[str]:
        return {str(item.get("key") or "") for item in self._known_rows()}

    def _remember(self, peer: robot_registry.Peer) -> None:
        """记进本次运行的历史：掉线后列表里还看得到它，但绝不写进配置。"""
        self._seen, _ = robot_registry.merge_known(
            self._seen, peer, time.strftime("%Y-%m-%d %H:%M:%S"),
            keep=self.current_key,
        )

    def robots_payload(self) -> dict[str, Any]:
        """给界面/接口的当前连接机器人快照（纯内存 + 配置读取，不碰网络）。"""
        known = self._known_rows()
        rows = self._robots.listing(known)
        selected = self._robots.get(self.current_key)
        if selected is not None:
            name = selected.name
        else:
            row = next(
                (item for item in rows if str(item.get("key") or "") == self.current_key),
                None,
            )
            name = str((row or {}).get("name") or "")
            if not name and self.current_key:
                name = robot_registry.key_label(self.current_key)
        return {
            "current": self.current_key,
            "current_name": name,
            "current_online": selected is not None,
            "picked": bool(self.current_key),
            "online": self._robots.count(),
            "list": rows,
            "hint": self._robots_hint(name, selected is not None),
        }

    def _robots_hint(self, current_name: str, online: bool) -> str:
        """根据当前选中的机器人生成设备面板提示。"""
        if not self.current_key:
            if self._robots.count() == 0:
                return "当前没有在线的机器人"
            return "尚未指定当前机器人，请在下方列表中选择一台机器人"
        if online:
            return f"当前由「{current_name}」响应语音"
        return (
            f"「{current_name or '机器人'}」当前离线，语音暂不可用，"
            "请切换至其他在线的机器人"
        )

    async def _send_ws(self, ws: Any, payload: Any) -> bool:
        """往指定连接发一帧，失败只吞掉（换机器人时对面可能正在断线）。"""
        if ws is None:
            return False
        try:
            if isinstance(payload, (bytes, bytearray)):
                await ws.send_bytes(bytes(payload))
            else:
                await ws.send_json(payload)
            return True
        except Exception:  # noqa: BLE001
            return False

    async def attach_robot(self, ws: WebSocket, ip: str = "") -> None:
        """收到 hello 后才确定设备身份，未选中机器人的连接仍然保留。"""
        async with self._robot_lock:
            self._robots.attach(ws, ip, time.monotonic())
            self.push_log(f"机器人已接入（{ip or '地址未知'}），等待上报身份")
            await self.push_state()

    async def _on_hello(self, ws: WebSocket, info: dict[str, Any]) -> None:
        """身份确认：换稳定 key → 决定它是当前机器人还是待接入。"""
        async with self._robot_lock:
            peer = self._robots.by_ws(ws)
            if peer is None:
                return
            old_key = peer.key
            # hello 确认设备身份后，已选中的临时连接切换到稳定标识。
            follows = robot_registry.should_follow(
                self.current_key, old_key, robot_registry.derive_key(info, peer.ip),
            )
            result = self._robots.identify(old_key, info, time.monotonic())
            peer = result.peer
            if result.replaced_ws is not None and result.replaced_ws is not ws:
                # 同一台机器人开了两条连接（旧的那条还没被判定超时）：留新的。
                with contextlib.suppress(Exception):
                    await result.replaced_ws.close(code=4000, reason="same robot reconnected")

            if follows and result.rekeyed:
                self.current_key = peer.key
            elif not robot_registry.is_placeholder_peer(peer.ip, info) and robot_registry.needs_adopt(
                self.current_key, peer.key, self._known_keys()
            ):
                self.current_key = peer.key
                self.push_log(f"已把「{peer.name}」设为当前机器人")

            # 本机调试连接（回环 + 没报主机名）不进历史，免得列表里出现
            # 一条"机器人 127.0.0.1"的离线记录让人以为是真机
            if not robot_registry.is_placeholder_peer(peer.ip, info):
                self._remember(peer)
            if peer.key == self.current_key:
                await self._activate(peer.key)
            else:
                await self._standby(peer)

            self.push_log(
                f"「{peer.name}」上报：麦克风 {peer.info.get('mic', '?')} / "
                f"扬声器 {peer.info.get('speaker', '?')} / "
                f"版本 {peer.info.get('version', '?')}"
            )
            await self.push_state()

    async def _activate(self, key: str) -> None:
        """把这条连接变成通道唯一出口：self.robot 指向它，补采集开关与表情。"""
        peer = self._robots.set_active(key)
        if peer is None:
            self.robot = None
            self.robot_info = {}
            self.robot_since = 0.0
            return
        self.robot = peer.ws
        self.robot_info = dict(peer.info)
        self.robot_since = peer.since
        self.push_log(f"当前连接机器人：{peer.name}（{peer.ip or '地址未知'}）")
        # 采集开关按电脑这边真实状态下发：语音没开就别让机器人开着麦克风
        await self._send_ws(peer.ws, {"type": "capture", "on": bool(self.enabled)})
        # 重连/换人之后补一次表情，避免屏上停在上一台的状态
        await self._send_ws(peer.ws, {"type": "face", "name": self.face})
        if not self.enabled:
            await self._send_ws(peer.ws, {"type": "flush"})

    async def _standby(self, peer: robot_registry.Peer) -> None:
        """非当前机器人：连接保留（不踢，踢了就会重连打架），但彻底静音。"""
        await self._send_ws(peer.ws, {"type": "capture", "on": False})
        await self._send_ws(peer.ws, {"type": "flush"})
        current = self._robots.active
        who = f"「{current.name}」" if current is not None else "（尚未指定）"
        self.push_log(
            f"「{peer.name}」已接入，处于待接入状态；当前响应语音的机器人为{who}，"
            "本机不参与语音交互"
        )

    async def select_robot(self, key: str) -> dict[str, Any]:
        """重复选择同一台机器人时保留正在进行的语音会话。"""
        key = str(key or "").strip()
        async with self._robot_lock:
            peer = self._robots.get(key)
            known = self._known_rows()
            if peer is None and key not in {str(item.get("key") or "") for item in known}:
                return {
                    "ok": False,
                    "error": "该机器人不在可用列表中，请刷新页面后重试",
                    "state": self.snapshot(),
                }
            if key == self.current_key:
                online = peer is not None
                return {
                    "ok": True,
                    "changed": False,
                    "online": online,
                    "message": (
                        "该机器人已是当前机器人，无需重复切换"
                        if online else "已选择该机器人，正在等待其上线"
                    ),
                    "state": self.snapshot(),
                }

            previous = self._robots.active
            previous_name = previous.name if previous is not None else ""
            await self._release_voice("切换机器人")
            self.current_key = key

            if peer is not None:
                await self._activate(key)
                self.push_log(
                    f"已切换当前机器人：{previous_name or '（无）'} → {peer.name}"
                )
                self.push_chat_event(
                    f"已切换至机器人「{peer.name}」。上一台机器人的语音已断开，"
                    "请重新开启实时语音。"
                )
                await self.push_state()
                return {
                    "ok": True,
                    "changed": True,
                    "online": True,
                    "message": f"已切换到「{peer.name}」",
                    "state": self.snapshot(),
                }

            # 选了一台离线的：记下来等它上线，绝不自动挑一台在线的顶替
            self.robot = None
            self.robot_info = {}
            self.robot_since = 0.0
            self._robots.set_active("")
            self.set_state("idle")
            row = next((item for item in known if str(item.get("key")) == key), {})
            name = str(row.get("name") or "") or robot_registry.key_label(key) or "机器人"
            self.push_log(f"已选中「{name}」，该机器人当前不在线", "warn")
            self.push_chat_event(f"已选择机器人「{name}」，其上线后将自动接入")
            await self.push_state()
            return {
                "ok": True,
                "changed": True,
                "online": False,
                "message": f"已选择「{name}」，其上线后将自动接入",
                "state": self.snapshot(),
            }

    async def _release_voice(self, reason: str) -> None:
        """切换设备前清空音频、采集和动作状态，防止旧会话串到新设备。"""
        if self.music is not None:
            await self.stop_music(reason, quiet=True)
        was_live = self.enabled or self.session is not None or self._connecting
        self.enabled = False
        if was_live:
            await self.end_session(reason)
        # 先停采集，再冲掉扬声器里还没播完的残留，最后把脸拨回待机
        await self.send_robot({"type": "capture", "on": False})
        await self.send_robot({"type": "flush"})
        await self.send_robot({"type": "face", "name": "awkward"})
        self._greet_mute_until = 0.0
        self._retrigger_guard = 0.0
        self._barge_lock = False
        self._up_dropped = 0
        for engine in (self.wake, self._stop_kw, self._confirm_kw):
            with contextlib.suppress(Exception):
                engine.reset()
        self.set_state("idle")

    async def detach_robot(self, ws: WebSocket | None = None) -> None:
        """连接断开。只有"被选中的那台"断开才收语音，其余只更新列表。"""
        async with self._robot_lock:
            peer = self._robots.by_ws(ws) if ws is not None else self._robots.active
            if peer is None:
                # 已经被同 key 的新连接顶掉：新连接还在，什么都不用收
                await self.push_state()
                return
            was_active = peer.key == self._robots.active_key
            self._robots.drop(peer.key)
            if not robot_registry.is_placeholder_peer(peer.ip, peer.info):
                self._remember(peer)
            if not was_active:
                self.push_log(f"机器人「{peer.name}」已离线（非当前机器人）")
                await self.push_state()
                return
            self.robot = None
            self.robot_info = {}
            self.robot_since = 0.0
            self.push_log(f"当前机器人「{peer.name}」连接已断开", "warn")
            await self.stop_music("机器人离线", quiet=True)
            self.enabled = False
            await self.end_session("机器人离线")
            self.set_state("idle")
            self.push_chat_event(
                f"机器人「{peer.name}」已离线，语音已停止。"
                "其他在线机器人不会自动接管，请在「当前连接机器人」列表中切换。"
            )
            await self.push_state()

    async def send_robot(self, payload: Any) -> None:
        """机器人下行消息只路由到当前选中设备。"""
        ws = self.robot
        if ws is None:
            return
        ok = await self._send_ws(ws, payload)
        if ok:
            if isinstance(payload, (bytes, bytearray)):
                self.tx_bytes += len(payload)
        else:
            self.push_log("向机器人发送失败", "warn")

    async def _robot_loop(self, ws: WebSocket) -> None:
        while True:
            message = await ws.receive()
            if message.get("type") == "websocket.disconnect":
                break
            data = message.get("bytes")
            if data:
                # 只有"被选中的那台"的麦克风能上行。待接入的机器人就算采集
                # 没关掉（老 agent、控制帧丢了），它的声音也在这一步被丢掉，
                # 绝不会混进当前会话里。
                if ws is not self.robot:
                    continue
                await self.on_mic_frame(data)
                continue
            text = message.get("text")
            if text:
                await self.on_robot_control(text, ws)

    async def on_robot_control(self, text: str, ws: WebSocket | None = None) -> None:
        try:
            msg = json.loads(text)
        except json.JSONDecodeError:
            return
        kind = msg.get("type")
        peer = self._robots.by_ws(ws) if ws is not None else None
        if kind == "hello":
            if ws is None:
                # 没有连接上下文（内部调用）：只更新状态，不动选择
                self.robot_info = dict(msg.get("info") or {})
                await self.push_state()
                return
            await self._on_hello(ws, dict(msg.get("info") or {}))
        elif kind == "status":
            info = dict(msg.get("info") or {})
            if peer is not None:
                peer.info.update(info)
                peer.last_seen = time.monotonic()
                if peer.key == self._robots.active_key:
                    self.robot_info = dict(peer.info)
            else:
                self.robot_info.update(info)
            await self.push_state()
        elif kind == "log":
            who = peer.name if peer is not None else "机器人"
            self.push_log(f"[{who}] {msg.get('msg', '')}", msg.get("level", "info"))
        elif kind == "playback_done":
            # 机器人扬声器把这一波播完了（agent 端队列空 + 0.25s 无新帧，
            # aplay ≤200ms 缓冲也已播出）。静音窗口立即收口，只留一点回采尾音余量
            # ——播报一停就能收音，不用再等固定余量走完。
            self._greet_mute_until = min(
                self._greet_mute_until, time.monotonic() + 0.2,
            )
        elif kind == "action_result":
            name = str(msg.get("name") or "")
            label = action_policy.label(name)
            ok = bool(msg.get("ok"))
            request_id = str(msg.get("request_id") or "")
            if ok:
                self.push_log(f"机器人已受理动作「{label}」（{request_id}）")
                self.push_chat_event(f"机器人开始执行「{label}」")
            else:
                err = str(msg.get("error") or "未知原因")
                self.push_log(f"动作「{label}」下发失败：{err}", "error")
                self.push_chat_event(f"动作「{label}」执行失败：{err}")
            self._audit_action({
                "action": name,
                "label": label,
                "request_id": request_id,
                "result": "ok" if ok else "failed",
                "error": str(msg.get("error") or ""),
            })

    def _kws_tick(self, frame: bytes, want_confirm: bool, want_stop: bool,
                  want_wake: bool) -> dict[str, str | None]:
        """单线程按输入顺序送帧，只使用后台已加载的引擎。"""
        out: dict[str, str | None] = {}
        if want_confirm:
            out["confirm"] = self._confirm_kw.feed(frame)
        if want_stop:
            out["stop"] = self._stop_kw.feed(frame)
        if want_wake:
            out["wake"] = self.wake.feed(frame)
        return out

    async def on_mic_frame(self, frame: bytes) -> None:
        self.rx_frames += 1
        self.rx_bytes += len(frame)
        level = audio_utils.peak(frame)
        self.mic_level = level
        self.mic_wave.append(level)

        now = time.monotonic()
        # 提示音本身含有「确认」，需等静音窗口结束再接受本地关键词。
        want_confirm = bool(
            self.enabled and self.state == "live"
            and self.pending_action is not None
            and cfg.get("actions", "confirm_local_kws", default=True)
            and self._confirm_kw.ready
            and now >= self._greet_mute_until
        )
        # 放歌时只识别预热好的停止词引擎，避免将扬声器回采当作打断。
        want_stop = bool(
            self.enabled and self.state == "live" and self.music is not None
            and cfg.get("music", "barge_in", default=True)
            and self._stop_kw.ready and not self._barge_lock
        )
        # 免唤醒模式：不跑唤醒词引擎，会话由 tick 保证一直在线；
        # 万一还在 listening（刚开语音、会话正在建），这里也不用判唤醒词。
        want_wake = bool(
            self.enabled and self.state == "listening"
            and cfg.get("wake", "enabled", default=True)
            and not self._hands_free()
            and self.wake.ready
            and now - self._retrigger_guard >= 1.0
        )

        hits: dict[str, str | None] = {}
        if want_confirm or want_stop or want_wake:
            # 三路 sherpa-onnx 推理不再占着事件循环线程。
            # 20 ms 一帧、每帧两三次推理 + GIL，会把这一帧的预算吃光，
            # 表现为帧堆积、up_backlog 上涨、转写断字。
            try:
                hits = await asyncio.get_running_loop().run_in_executor(
                    self._kws_pool, self._kws_tick, frame,
                    want_confirm, want_stop, want_wake,
                )
            except Exception as exc:  # noqa: BLE001
                self.push_log(f"本地唤醒词推理失败：{exc}", "warn")

        word = hits.get("confirm")
        if word:
            self._confirm_kw.reset()
            self.push_log(f"本地确认词命中「{word}」，立即执行（无需等待云端转写）")
            spawn(self._confirm_by_kws(word), "confirm-kws")

        word = hits.get("stop")
        if word:
            self._barge_lock = True       # 停歌过程中不再重复触发
            spawn(self._music_barge_in(word), "music-barge")

        if not self.enabled:
            return

        if self.state == "live" and self.session is not None:
            if now < self._greet_mute_until:
                # 欢迎语还在机器人扬声器上播着：上行全部替换成静音，
                # 避免麦克风把"自己播的欢迎语"当成用户说话回传给模型
                frame = b"\x00" * len(frame)
            self._push_up(frame)
            return

        word = hits.get("wake")
        if word:
            self._retrigger_guard = now
            self.push_log(f"唤醒命中：{word}")
            await self.broadcast({"t": "wake", "data": {"word": word}})
            self._push_chat("user", word, tag="wake")
            spawn(self.wake_flow(word), "wake-flow")

    def _push_up(self, frame: bytes) -> None:
        """队列满时丢最旧一帧，以免上行延迟持续累积。"""
        queue = self._up_queue
        if queue.full():
            drop = max(1, queue.qsize() // 2)
            dropped = 0
            for _ in range(drop):
                try:
                    queue.get_nowait()
                    dropped += 1
                except asyncio.QueueEmpty:
                    break
            self._up_dropped += dropped
            now = time.monotonic()
            if now - self._up_warn_at > 10.0:
                self._up_warn_at = now
                self.push_log(
                    f"上行拥塞：积压已满，累计丢弃 {self._up_dropped} 帧"
                    f"（约 {self._up_dropped * 0.02:.1f}s 音频，网络抖动），语音识别可能出现断字",
                    "warn",
                )
        try:
            queue.put_nowait(frame)
        except asyncio.QueueFull:
            self._up_dropped += 1

    # 唤醒流程
    async def wake_flow(self, word: str) -> None:
        """欢迎语播放和云端握手并行，避免握手期间错过用户开口。"""
        session_task = spawn(
            self.start_session(reason=f"唤醒词「{word}」")
        )
        await self.play_greeting()
        with contextlib.suppress(Exception):
            await session_task

    def _greeting_text(self) -> str:
        return str(cfg.get("session", "greeting_text", default="") or "").strip()

    def _greeting_key(self) -> tuple[str, str, str]:
        provider_id = cfg.get("models", "active", default="doubao")
        model_cfg = cfg.get("models", provider_id, default={}) or {}
        return (
            str(provider_id),
            str(model_cfg.get("voice") or ""),
            self._greeting_text(),
        )

    def _load_greeting_cache(self) -> bytes | None:
        """音色也是缓存键的一部分，同一文本切换音色后要重新加载。"""
        key = self._greeting_key()
        if self.greeting_pcm is not None:
            if self.greeting_key == key:
                return self.greeting_pcm
            # 模型/音色/文本变了：内存缓存作废，按新 key 重新走磁盘校验
            self.push_log(
                f"模型或音色已切换（{self.greeting_key[0]}/{self.greeting_key[1] or '默认'} "
                f"→ {key[0]}/{key[1] or '默认'}），原欢迎语缓存已失效"
            )
            self.greeting_pcm = None
            self.greeting_key = ("", "", "")
        hit = greeting_mod.load_greeting(key[0], key[1], key[2])
        if hit:
            self.greeting_pcm, _meta = hit
            self.greeting_key = key
            return self.greeting_pcm
        return None

    async def play_greeting(self) -> None:
        if not cfg.get("session", "greeting_enabled", default=True):
            return
        text = self._greeting_text()
        if not text:
            return

        pcm = self._load_greeting_cache()
        if pcm is None:
            # 没有可用缓存：现场合成一次（约十几秒），成功后落盘复用
            self.push_chat_event("欢迎语还没有生成，正在合成，请稍等…")
            provider_id = cfg.get("models", "active", default="doubao")
            model_cfg = dict(cfg.get("models", provider_id, default={}) or {})
            if not model_cfg.get("api_key"):
                self.push_log("未配置 API Key，跳过欢迎语", "warn")
                return
            try:
                meta = await greeting_mod.synth_greeting(provider_id, model_cfg, text)
            except Exception as exc:  # noqa: BLE001
                self.push_log(f"欢迎语合成失败：{exc}", "warn")
                self.push_chat_event(f"欢迎语合成失败：{exc}")
                return
            if meta.get("discarded"):
                # 合成这十几秒里模型/音色被切走了：缓存里的还是旧音频，
                # 这一轮宁可不开场，也不能用错音色。
                self.push_log("欢迎语合成期间模型或音色被切换，本次结果已丢弃，下次唤醒重新生成", "warn")
                return
            self.greeting_pcm = greeting_mod.GREETING_PCM.read_bytes()
            self.greeting_key = self._greeting_key()
            pcm = self.greeting_pcm    # 回填局部变量：下面算时长/下发用的还是它
            self.push_log(
                f"欢迎语已生成（{meta['duration_s']}s，音色 {meta['voice']}），下次唤醒时播放"
            )

        if not pcm:
            # 合成成功但音频为空：直接放弃这轮，别让 assert 把整个唤醒 task 打崩
            self.push_log("欢迎语音频为空，跳过播放", "warn")
            return
        duration = len(pcm) / 2 / OUT_RATE
        # 静音窗口 = 欢迎语全长 + 收尾余量
        self._greet_mute_until = time.monotonic() + duration + 0.4
        await self.send_robot(pcm)
        if cfg.get("session", "pc_playback", default=False):
            await self.broadcast({
                "t": "pcm",
                "data": {"rate": OUT_RATE, "b64": base64.b64encode(pcm).decode()},
            })
        self._push_chat("assistant", text, tag="greet")
        self.push_log(f"欢迎语播放中（{duration:.1f}s）")

    # 语音动作（二次确认）
    def _action_cfg(self) -> dict[str, Any]:
        return {
            "enabled": bool(cfg.get("actions", "enabled", default=True)),
            "timeout_s": float(cfg.get("actions", "confirm_timeout_s", default=30) or 30),
            "prompt": str(
                cfg.get("actions", "prompt_text", default=action_policy.CONFIRM_PROMPT)
                or action_policy.CONFIRM_PROMPT
            ),
            # 二次确认通过后先应一声，再执行动作
            "ack": str(cfg.get("actions", "ack_text", default="好的") or "好的"),
            # 跳舞这类持续动作的自动停止时间
            "dance_hold_s": float(cfg.get("actions", "dance_hold_s", default=12) or 12),
        }

    def _model_identity(self) -> tuple[str, dict[str, Any], str]:
        provider_id = cfg.get("models", "active", default="doubao")
        model_cfg = dict(cfg.get("models", provider_id, default={}) or {})
        return provider_id, model_cfg, str(model_cfg.get("voice") or "")

    def _confirm_text(self, aid: str) -> str:
        """确认播报的正文：默认模板拼动作名，用户改过模板则沿用自定义前缀。

        问句场景的「我会的」不用拼进来——播放时它是单独一段音频（见 _play_prompt）。
        """
        conf = self._action_cfg()
        base = conf["prompt"]
        if base == action_policy.CONFIRM_PROMPT:
            return action_policy.confirm_prompt(aid, False)
        spec = action_policy.spec(aid)
        return f"{base}{spec['label'] if spec else aid}"

    def _ack_text(self) -> str:
        return self._action_cfg()["ack"]

    async def _hush(self, hold_s: float = 0.0) -> None:
        """让机器人闭嘴，并在 hold_s 秒内不再播模型音频。

            即使 hold_s=0 也留 0.25 秒闸门：cancel 生效前已经发出的几帧会顺着
            管线流过来，不挡就会在播报前面冒半句模型的话。
        """
        if self.session is not None:
            with contextlib.suppress(Exception):
                await self.session.interrupt()
        await self.send_robot({"type": "flush"})
        self._down_gate_until = max(
            self._down_gate_until, time.monotonic() + max(0.25, hold_s)
        )
        self._flush_asst_partial()

    def _audit_action(self, item: dict[str, Any]) -> None:
        """排队写入动作审计，语音确认流程无需等待磁盘。"""
        _audit.write(ACTION_LOG, item)

    def _cancel_pending(self, reason: str) -> None:
        if self.pending_action is None:
            return
        label = self.pending_action.get("label", "")
        self.pending_action = None
        self.push_log(f"动作「{label}」已取消：{reason}", "warn")
        self.push_chat_event(f"动作「{label}」已取消（{reason}）")
        spawn(self.push_state())

    async def on_user_utterance(self, text: str) -> None:
        """停止指令优先；点歌先于天气，以免把歌名里的「雨」识别成天气问题。"""
        # 保险：这句话必须先出现在实时对话里，再谈要不要当成指令
        self.note_user_said(text)
        # 预判兜底标志只对"紧接着的那条 final"有效。这里无条件
        # 先取走并清零 —— 即使这条 final 没被判成点歌，标志也不会粘住，
        # 下一次正常点歌不会被静默丢弃。时间戳再加一道过期保护。
        preempt_fired = self._preempt_fired and (
            time.monotonic() - self._preempt_fired_at < 8.0
        )
        self._preempt_fired = False
        action_conf = self._action_cfg()
        music_conf = self._music_cfg()

        # 停止指令优先级最高，不需要二次确认：跳舞时还要先问一遍"是否确认停止"
        # 本身就是安全问题。音乐和动作要一起收，只停歌会留下机器人继续跳。
        if action_policy.detect_stop(text):
            if self.music is not None:
                await self.stop_music("听到停止指令")
            # 动作开关关掉、但舞还在跳（配置中途改过）也要停
            if (action_conf["enabled"] or self._dance_task is not None
                    or time.monotonic() < self.action_busy_until):
                await self.stop_action("听到停止指令")
            return

        # 配乐播放中只认停止指令。麦克风会把歌声转成歌词，里面出现"来一首"
        # 就把正在放的歌切掉，用户听到的是"随口说句话歌就没了"。
        # 想换歌先说停，再说"唱一首…"。
        if self.music is not None:
            # 音乐播放期间麦克风会把歌声一并收进去，ASR 出来的歌词不该触发任何动作。
            heard = (text or "").strip().replace("\n", " ")[:14]
            self.push_log(f"音乐播放中，已忽略该指令（识别到「{heard}」）")
            return

        # 点歌不受"动作开关"约束：它只出声、不动身体
        if music_conf["enabled"]:
            sing = music_mod.detect_sing(text)
            if sing is not None:
                if preempt_fired:
                    # 预判兜底已经用半句点过歌了，迟到的那条 final 不再重复播
                    self.push_log("预判逻辑已处理本轮请求，忽略迟到的整句转写")
                    return
                await self._handle_sing(sing)
                return

        # 天气：只出声、不动身体，所以不受"动作开关"约束。
        # 位置讲究：放在待确认流程之前——用户插一句"今天天气怎么样"，不该把正在
        # 等的动作确认废掉；但有待确认动作时让位，否则播报的静音窗会把"确认"吞掉。
        if self._weather_cfg()["enabled"] and self.pending_action is None:
            wintent = weather_mod.detect(text)
            if wintent is not None:
                await self._answer_weather(wintent)
                return

        if not action_conf["enabled"]:
            return

        if self.pending_action is not None:
            if time.monotonic() > self.pending_action["deadline"]:
                self._cancel_pending("超过确认时限")
            elif action_policy.is_confirm(text):
                await self._execute_pending()
                return
            else:
                heard = (text or "").strip().replace("\n", " ")[:14]
                # 只要不是"明确肯定"（确认/开始/好的/可以/行…）就按不通过处理
                self._cancel_pending(
                    f"未听到{action_policy.CONFIRM_HINT}（听到「{heard}」）"
                )

        if time.monotonic() < self.action_busy_until:
            self.push_chat_event("上一个动作还在执行，这次先不受理")
            return

        aid = action_policy.detect(text)
        if aid:
            await self._ask_action_confirm(aid, question=action_policy.is_question(text))

    async def _ensure_confirm_kw(self) -> bool:
        """后台加载"确认词"KWS（首次建 ONNX 会话要一两秒，不能堵事件循环）。"""
        if self._confirm_kw.ready:
            return True
        try:
            ok = await asyncio.to_thread(self._confirm_kw.ensure_loaded)
        except Exception as exc:  # noqa: BLE001
            self._confirm_kw.error = str(exc)
            ok = False
        if ok:
            self.push_log(
                f"确认词本地判定已就绪：{'、'.join(self._confirm_kw.loaded_words)}"
            )
        else:
            self.push_log(
                f"确认词本地判定不可用（{self._confirm_kw.error or '加载失败'}），"
                "改为按云端转写判断，响应略有延迟",
                "warn",
            )
        return ok

    async def _confirm_by_kws(self, word: str) -> None:
        """本地关键词可能命中否定句，短暂等待云端转写复核。"""
        pending = self.pending_action
        if pending is None:
            return
        if time.monotonic() > pending["deadline"]:
            self._cancel_pending("超过确认时限")
            return

        seq = pending.get("seq")
        base = self._confirm_kw_base
        hold_ms = float(cfg.get("actions", "confirm_veto_hold_ms",
                                default=CONFIRM_VETO_HOLD_S * 1000) or 0)
        give_up_at = time.monotonic() + max(0.0, hold_ms / 1000.0)
        while True:
            if self.pending_action is None or self.pending_action.get("seq") != seq:
                return                      # 这期间已被取消/超时/换了动作
            heard = self._speech_buf.strip()
            if base and heard.startswith(base):
                heard = heard[len(base):].strip()
            if heard:
                if action_policy.looks_negative(heard):
                    self._cancel_pending(
                        f"本地听到「{word}」，但整句是否定（听到「{heard[:14]}」）"
                    )
                    return
                break                       # 半句肯定 → 确认无疑，马上执行
            if time.monotonic() >= give_up_at:
                break                       # 等不到转写，按超时通过
            await asyncio.sleep(0.06)

        await self._execute_pending()

    async def _ask_action_confirm(self, aid: str, question: bool = False) -> None:
        spec = action_policy.spec(aid)
        if spec is None:
            return
        # 音乐正占着扬声器：确认播报必须干净，先把歌停掉再说
        if self.music is not None:
            await self.stop_music("动作请求打断音乐")
        conf = self._action_cfg()
        timeout = max(5.0, conf["timeout_s"])
        # 问句先答「我会的」，再念安全提示；两段分开缓存，播放时拼接。
        # 只回"要现在给你跳舞吗"用户根本听不到"请确保周围环境安全"。
        body = self._confirm_text(aid)
        prefix = ""
        if question and conf["prompt"] == action_policy.CONFIRM_PROMPT:
            prefix = action_policy.QUESTION_ACK
        prompt = f"{prefix}。{body}" if prefix else body
        self._prompt_seq += 1
        seq = self._prompt_seq
        self.pending_action = {
            "id": aid,
            "label": spec["label"],
            "prompt": prompt,
            "seq": seq,
            # 真正的确认窗口在提示播完之后才起算，见下面的 deadline 重设：
            # 冷启动时提示要现合成，若从"识别到动作"就开始倒计时，
            # 用户听到提示时往往只剩几秒，甚至还没播完就已经作废了。
            "deadline": time.monotonic() + timeout,
            "asked_at": time.monotonic(),
        }
        # 否决复核只看"窗口内新说的半句"
        self._confirm_kw_base = self._speech_buf.strip()
        self.push_log(f"语音动作：识别到「{spec['label']}」，等待二次确认")
        self.push_chat_event(
            f"动作请求：{spec['label']} · 只有回答{action_policy.CONFIRM_HINT}才执行，"
            f"{int(timeout)} 秒内有效"
        )
        await self.push_state()
        # 用户还没听到"是否确认执行"之前，别让本地确认词引擎抢先命中
        # （这几十毫秒里他刚说完动作名，环境噪声不该把动作直接放出去）
        self._greet_mute_until = max(self._greet_mute_until, time.monotonic() + 0.3)

        # 先掐掉模型正在说的话，避免和确认播报重叠
        await self._hush(0.0)
        # 确认窗口一开就把本地确认词引擎备好（后台加载，不卡住播报）。
        # 加载好了这段时间内说「确认」就是本地命中、立刻执行；
        # 没加载完/加载失败就还是云端转写那条路，行为不倒退。
        if cfg.get("actions", "confirm_local_kws", default=True) and not self._confirm_kw.ready:
            spawn(self._ensure_confirm_kw(), name="confirm-kw-warm")
        else:
            self._confirm_kw.reset()      # 新窗口 = 新识别流，别带着上一轮的尾巴
        if self.pending_action is None or self.pending_action.get("seq") != seq:
            return
        played_s = await self._play_prompt(body, seq, prefix=prefix)

        # 等提示真的播完，再起算完整的确认窗口
        if played_s > 0:
            await asyncio.sleep(played_s)
        if self.pending_action is not None and self.pending_action.get("seq") == seq:
            self.pending_action["deadline"] = time.monotonic() + timeout
            self.push_log(
                f"确认窗口重新计时：{int(timeout)} 秒内回答{action_policy.CONFIRM_HINT}有效"
            )
            await self.push_state()

    async def _execute_pending(self) -> None:
        pending, self.pending_action = self.pending_action, None
        if not pending:
            return
        spec = action_policy.spec(pending["id"])
        if spec is None:
            return
        conf = self._action_cfg()
        hold = float(spec.get("hold_s") or 0.0)
        if pending["id"] == "dance":
            hold = max(3.0, conf["dance_hold_s"])
        busy = hold if hold > 0 else float(spec["duration_s"])
        # 冷却：动作时长 + 2 秒，期间不再受理新动作，防止连点式误触
        self.action_busy_until = time.monotonic() + busy + 2.0
        self.action_seq += 1
        request_id = f"act{self.action_seq}"

        # 1) 让模型闭嘴，并屏蔽它的下行音频。
        #    用户那句"确认"同样会被模型听见，不拦就会生成"确认啥呀？"这种回复，
        #    和确认播报、动作音效叠在一起，听起来就像两个人在同时说话。
        #    gate 只盖住这一轮回复（5 秒），不覆盖整个动作——
        #    否则用户在看跳舞时问话，会一句都听不到。
        await self._hush(5.0)

        # 2) 用户可能在提示还没说完时就答了「确认」：等提示音收尾再应「好的」，
        #    否则确认播报和「好的」会叠成两个人同时说话
        wait = self._prompt_playing_until - time.monotonic()
        if 0 < wait <= 6.0:
            await asyncio.sleep(wait)

        # 3) 先应一声「好的」，再执行动作；动作全程是回答态 dance，
        #    动作时长结束后落回倾听（think），期间用户插话 / 模型开口会提前覆盖
        self.set_face("dance", "执行动作")
        await self._play_ack()

        self.push_log(f"二次确认通过，执行动作「{spec['label']}」（{request_id}）")
        self.push_chat_event(f"已确认，执行「{spec['label']}」")
        await self.send_robot({
            "type": "action",
            "name": pending["id"],
            "field": spec["field"],
            "value": spec["value"],
            "label": spec["label"],
            "request_id": request_id,
            "hold_s": hold,
        })
        self._audit_action({
            "action": pending["id"],
            "label": spec["label"],
            "field": spec["field"],
            "value": spec["value"],
            "request_id": request_id,
            "result": "sent",
        })
        await self.push_state()

        # 动作时长走完，表情从 dance 落回倾听（think）。
        # 期间用户插话（→ think）、模型开口（→ dance）都会提前覆盖，这里只兜底。
        spawn(self._face_after_busy(busy + 2.0), name="face-after-action")

        # 4) 持续动作（跳舞）到点自动收，绝不能让它一直跳下去
        if hold > 0:
            self._dance_task = spawn(
                self._auto_stop(spec["label"], hold), name="auto-stop"
            )

        # 5) 跳舞专属：确认通过、起舞的同一时刻把配置的背景音乐放起来。
        #    只挂在"跳舞"这一支动作上，鼓掌/挥手/握手/敬礼一律不放。
        if pending["id"] == "dance":
            spawn(self._play_dance_music(), name="dance-music")

    async def _face_after_busy(self, delay: float) -> None:
        """动作结束后把表情从 dance 落回倾听（think），只兜底不抢戏。"""
        await asyncio.sleep(max(2.0, delay))
        if self.state == "live" and self.face == "dance" and self.music is None:
            self.set_face("think", "动作结束，回到倾听")

    async def _play_dance_music(self) -> dict[str, Any] | None:
        """配乐缺失时仍执行跳舞，停止动作时一并收尾。"""
        track_id = str(cfg.get("actions", "dance_music_id", default="") or "").strip()
        if not track_id or self.robot is None:
            return None
        track = music_mod.get_track(track_id)
        if track is None or not track.get("exists"):
            self.push_log("跳舞配乐文件不存在或缺失，本次不播放配乐", "warn")
            return None
        try:
            pcm = await asyncio.to_thread(music_mod.load_pcm, track)
        except Exception as exc:  # noqa: BLE001
            self.push_log(f"跳舞配乐《{track.get('title')}》加载失败：{exc}", "warn")
            return None
        if not pcm:
            return None
        if self.music is not None:
            await self.stop_music("切换跳舞配乐", quiet=True)
        # 确认到起舞之间用户可能已经又说了话：动作执行期间下行闸门开着，
        # 配乐从起舞时刻起按实时节奏推，播完整闸到曲终
        await self._start_music(pcm, {
            "id": track.get("id", ""),
            "title": track.get("title") or "跳舞配乐",
            "artist": track.get("artist") or "",
            "source": "library",
            "reason": "跳舞背景音乐",
        })
        self.push_log(f"跳舞开始，自动播放配乐《{track.get('title')}》")
        self.push_chat_event(f"跳舞配乐：《{track.get('title')}》")
        self._audit_music({
            "kind": "play", "id": track.get("id"), "title": track.get("title"),
            "reason": "跳舞配乐", "result": "ok",
        })
        music_mod.note_played(str(track.get("id") or ""))
        await self.push_state()
        return track

    async def _auto_stop(self, label: str, hold: float) -> None:
        """持续动作到点自动停止（跳舞专用）。"""
        try:
            await asyncio.sleep(hold)
        except asyncio.CancelledError:
            return
        self._dance_task = None
        self.action_busy_until = 0.0
        self.push_log(f"「{label}」已达到设定时长（{hold:.0f}s），自动结束")
        await self._send_stop(f"{label}到时自动结束")

    async def stop_action(self, reason: str) -> bool:
        """立即停止当前动作：撤销待确认、取消自动收尾、下发 normal 事件。"""
        if self.pending_action is not None:
            self._cancel_pending(f"收到停止指令（{reason}）")
        if self._dance_task is not None:
            self._dance_task.cancel()
            self._dance_task = None
        self.action_busy_until = 0.0
        return await self._send_stop(reason)

    async def _send_stop(self, reason: str) -> bool:
        """下发停止：btn_1=1 让状态机从 dance 回到 normal。

            quiet=True 给已经播过提示的调用方用，不再刷第二条对话事件。
        """
        stop = action_policy.STOP_ACTION
        self.action_seq += 1
        request_id = f"act{self.action_seq}"
        if self.music is not None:
            await self.stop_music(f"动作结束（{reason}）", quiet=True)
        await self._hush(2.0)
        await self.send_robot({
            "type": "action",
            "name": stop["id"],
            "field": stop["field"],
            "value": stop["value"],
            "label": stop["label"],
            "request_id": request_id,
            "hold_s": 0,
        })
        self.push_log(f"已发送停止指令（{reason}）")
        self.push_chat_event(f"已停止动作（{reason}）")
        self._audit_action({
            "action": stop["id"],
            "label": stop["label"],
            "field": stop["field"],
            "value": stop["value"],
            "request_id": request_id,
            "result": "sent",
        })
        await self.push_state()
        return True

    async def _play_ack(self) -> bool:
        """缺少应答缓存时后台补齐，避免动作等待云端合成。"""
        text = self._ack_text()
        if not text:
            return False
        provider_id, _model_cfg, voice = self._model_identity()
        pcm = greeting_mod.load_prompt(provider_id, voice, text)
        if pcm is None:
            spawn(self._warm_one(provider_id, voice, text))
            self.push_log("「好的」暂无缓存，本次直接执行动作，后台补生成")
            return False
        duration = len(pcm) / 2 / OUT_RATE
        self._greet_mute_until = max(
            self._greet_mute_until, time.monotonic() + duration + 0.3
        )
        await self.send_robot(pcm)
        self._push_chat("assistant", text, tag="action")
        return True

    async def _play_prompt(self, text: str, seq: int | None = None,
                           prefix: str = "") -> float:
        """播报确认提示，返回估计时长（秒），0 表示没播。

            缓存命中直接播；没命中且在会话里就用 speak_text（200~500ms 出声）；
            都不行才退回机器人离线 TTS，同时后台合成落缓存。prefix 非空时按
            两段拼接（问句先答「我会的」）。
        """
        if seq is not None and seq != self._prompt_seq:
            return 0.0
        text = (text or "").strip()
        prefix = (prefix or "").strip()
        if not text and not prefix:
            return 0.0
        segments = [t for t in (prefix, text) if t]
        display = f"{prefix}。{text}" if prefix and text else (text or prefix)

        provider_id, model_cfg, voice = self._model_identity()
        pcms = [greeting_mod.load_prompt(provider_id, voice, t) for t in segments]
        if any(pcm is None for pcm in pcms):
            # 缓存没命中时先走模型播报（speak_text）——`say` 已经是哑的，
            # 还用它当首选就会出现"看到动作请求那行字、却什么都没听见"。
            if self.session is not None and self.state == "live":
                played = await self._speak_local(
                    display, tag="action", wait=False, clear_gate=True,
                )
                if played > 0:
                    self._prompt_playing_until = max(
                        self._prompt_playing_until, time.monotonic() + played,
                    )
                    if model_cfg.get("api_key"):
                        for t in segments:
                            spawn(self._warm_one(provider_id, voice, t))
                    return played
            self._push_chat("assistant", display, tag="action")
            played = await self._say_fallback(display)
            if model_cfg.get("api_key"):
                for t in segments:
                    spawn(self._warm_one(provider_id, voice, t))
            return played

        gap = b"\x00\x00" * int(OUT_RATE * 0.12)      # 两段之间留 120 ms 呼吸
        pcm = gap.join(pcms)  # type: ignore[arg-type]
        duration = len(pcm) / 2 / OUT_RATE
        # 提示音播放期间把上行音频静音，避免模型把"自己说的话"当成用户输入；
        # 同时屏蔽下行音频，防止模型对这句话生成应答和我们抢扬声器
        self._greet_mute_until = max(
            self._greet_mute_until, time.monotonic() + duration + 0.25,
        )
        self._down_gate_until = max(
            self._down_gate_until, time.monotonic() + duration + 0.6,
        )
        self._prompt_playing_until = max(
            self._prompt_playing_until, time.monotonic() + duration,
        )
        await self.send_robot(pcm)
        self._push_chat("assistant", display, tag="action")
        self.push_log(f"确认提示播报中（{duration:.1f}s）")
        return duration

    async def _say_fallback(self, text: str) -> float:
        """云端合成不可用时，让机器人用本地离线 TTS 把提示念出来。

        返回估计的播报时长（秒），0 表示没播。
        """
        if not cfg.get("actions", "prompt_voice_fallback", default=True):
            self.push_log("确认提示没有音频，且离线播报已关闭", "warn")
            return 0.0
        duration = 0.22 * len(text) + 0.6
        self._greet_mute_until = max(
            self._greet_mute_until, time.monotonic() + duration,
        )
        self._prompt_playing_until = max(
            self._prompt_playing_until, time.monotonic() + duration,
        )
        # 离线 TTS 走的是机器人自己的播放通道，和模型音频是两条路；
        # 不挡下行的话，模型对"跳个舞"的回复会和提示音一起响
        self._down_gate_until = max(
            self._down_gate_until, time.monotonic() + duration,
        )
        await self.send_robot({"type": "say", "text": text})
        self.push_log(f"确认提示使用机器人离线 TTS 播报（约 {duration:.1f}s）")
        return duration

    async def _warm_one(self, provider_id: str, voice: str, text: str) -> bool:
        """串行合成短提示，避免预热与现场兜底竞争云端配额。"""
        if greeting_mod.load_prompt(provider_id, voice, text):
            return True
        async with self._synth_lock:
            # 等锁期间别人可能已经合成好了
            if greeting_mod.load_prompt(provider_id, voice, text):
                return True
            _pid, model_cfg, _voice = self._model_identity()
            if not model_cfg.get("api_key"):
                return False
            try:
                pcm = await greeting_mod.synth_text(provider_id, model_cfg, text)
            except Exception as exc:  # noqa: BLE001
                self.push_log(f"预生成「{text}」失败（使用时将重试）：{exc}", "warn")
                return False
            greeting_mod.save_prompt(provider_id, voice, text, pcm)
            self.push_log(f"已预生成播报：{text}")
            return True

    async def _prewarm_prompt(self) -> None:
        """不同动作分别缓存确认词，问句共享「我会的」前缀。"""
        conf = self._action_cfg()
        if not conf["enabled"]:
            return
        provider_id, model_cfg, voice = self._model_identity()
        if not model_cfg.get("api_key"):
            return
        texts: list[str] = []
        for text in (self._ack_text(), action_policy.QUESTION_ACK):
            if text and text not in texts:
                texts.append(text)
        for aid in action_policy.ACTION_IDS:
            text = self._confirm_text(aid)
            if text and text not in texts:
                texts.append(text)
        ready = 0
        for text in texts:
            if await self._warm_one(provider_id, voice, text):
                ready += 1
            await asyncio.sleep(0.25)
        self.push_log(f"动作播报已就绪（{ready}/{len(texts)} 句）")

    async def _warm_on_boot(self) -> None:
        """服务启动时补齐提示缓存，以便首次动作确认能直接播报。"""
        await asyncio.sleep(5.0)
        try:
            # 先加载确认词 KWS（一两秒、纯本地），再去合成播报——
            # 合成一句要几秒到十几秒，放在前面会把 KWS 拖到很晚
            if cfg.get("actions", "confirm_local_kws", default=True):
                await self._ensure_confirm_kw()
            await self._prewarm_prompt()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.push_log(f"启动预生成播报失败（不影响正常使用）：{exc}", "warn")

    # 跨网隧道守夜
    # 公网模式三个坑：quick tunnel 进程会悄悄退出、控制台重启后没人拉起
    # 隧道、隧道重启后地址会变。每 10 秒巡一遍：进程死或地址不通就重启，
    # 地址变了同步给机器人。
    TUNNEL_GUARD_INTERVAL = 10.0     # 巡检周期
    TUNNEL_PROBE_TIMEOUT = 8.0       # 每次探测的 HTTP 超时
    TUNNEL_HEAL_GAP = 60.0           # 两次恢复动作最小间隔（别去捶 cloudflared）
    TUNNEL_PROBE_MISSES = 2          # 连续探测不通几次才动手（防单次网络抖动误杀）

    async def _tunnel_watchdog(self) -> None:
        misses = 0
        last_heal = 0.0
        last_sync_try = 0.0
        sync_fails = 0   # 连续补同步失败次数（只用来压日志，别刷屏）
        # 隧道通了但机器人还没拿到新地址：切公网那一刻它可能不在局域网，
        # 这个标记留着，一回来就自动补上
        self._tunnel_pending_sync = False
        while True:
            await asyncio.sleep(self.TUNNEL_GUARD_INTERVAL)
            try:
                if str(link_conf().get("mode") or "") != "public":
                    continue
                if _link_lock.locked():
                    continue   # 正在切模式 / 同步地址，别插手
                now = time.monotonic()
                tunnel = self.tunnel
                if not tunnel.alive():
                    if tunnel.running or tunnel.public_url:
                        self.push_log("跨网隧道进程已退出，正在自动恢复…", "warn")
                    await tunnel.stop()   # 清掉挂着的旧地址，下面统一走"没在运行"分支
                url = tunnel.public_url or ""
                if tunnel.running and url:
                    if await self._probe_tunnel(url):
                        misses = 0
                    else:
                        misses += 1
                        log.info("隧道探测不通（%d/%d）：%s", misses, self.TUNNEL_PROBE_MISSES, url)
                        if misses >= self.TUNNEL_PROBE_MISSES and now - last_heal >= self.TUNNEL_HEAL_GAP:
                            self.push_log("跨网隧道探测失败，正在自动重启…", "warn")
                            await self._heal_tunnel()
                            last_heal = time.monotonic()
                            misses = 0
                            if tunnel.public_url:
                                self._tunnel_pending_sync = True
                            continue
                elif not tunnel.running:
                    if now - last_heal >= self.TUNNEL_HEAL_GAP:
                        self.push_log("跨网隧道不在运行，正在自动开启…")
                        started = await tunnel.start(int(cfg.get("server", "port", default=8770)))
                        last_heal = time.monotonic()
                        if started.get("ok"):
                            self.push_log(f"跨网隧道已自动开启：{tunnel.public_url}")
                            self._tunnel_pending_sync = True
                        else:
                            self.push_log(
                                f"跨网隧道自动开启失败：{started.get('error') or '未知原因'}，稍后重试",
                                "warn")
                            continue
                # 新地址 / 上次没同步成 → 补同步给机器人（60 秒最多试一次）
                if self._tunnel_pending_sync and time.monotonic() - last_sync_try >= self.TUNNEL_HEAL_GAP:
                    ssh = _robot_ssh()
                    if not ssh["host"] or not ssh["password"]:
                        self._tunnel_pending_sync = False   # 机器人还没接入过，没东西可同步，别刷屏
                        continue
                    link = link_resolve()
                    if link["url"]:
                        last_sync_try = time.monotonic()
                        res = await _sync_robot_server(link["url"], lan_ip=link_sync_lan_ip(link))
                        sync = res.get("sync") or {}
                        if sync.get("ok"):
                            self._tunnel_pending_sync = False
                            sync_fails = 0
                            self.push_log("机器人端公网地址已自动同步")
                        else:
                            sync_fails += 1
                            # 机器人不在局域网时每次 SSH 都会失败，日志只报第 1 次和之后每 10 次
                            if sync_fails == 1 or sync_fails % 10 == 0:
                                self.push_log(
                                    f"机器人端公网地址同步失败（第 {sync_fails} 次）："
                                    f"{sync.get('error') or '未知原因'}，机器人可连接后将自动补同步",
                                    "warn")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("隧道看门狗巡检异常（不影响服务）：%s", exc)

    async def _probe_tunnel(self, url: str) -> bool:
        """隔着 Cloudflare 探一下隧道通不通：有任何 HTTP 响应（含 401/404）都算活。"""
        try:
            import httpx

            async with httpx.AsyncClient(timeout=self.TUNNEL_PROBE_TIMEOUT, follow_redirects=False) as cli:
                await cli.get(url)
            return True
        except Exception:  # noqa: BLE001
            return False

    async def _heal_tunnel(self) -> None:
        await self.tunnel.stop()
        started = await self.tunnel.start(int(cfg.get("server", "port", default=8770)))
        if started.get("ok"):
            self.push_log(f"跨网隧道已重启：{self.tunnel.public_url}")
        else:
            self.push_log(f"跨网隧道重启失败：{started.get('error') or '未知原因'}，稍后重试", "warn")

    # 音乐库 / 语音点歌
    # 命中曲库就解码成 24k PCM 推给扬声器；没命中交给模型本人唱，
    # 注册一个 model-sing 虚拟曲目复用播放状态。
    MUSIC_CHUNK = 4800        # 100 ms @ 24 kHz / 单声道 / 16 bit

    def _music_cfg(self) -> dict[str, Any]:
        return {
            "enabled": bool(cfg.get("music", "enabled", default=True)),
            "announce": bool(cfg.get("music", "announce", default=True)),
            "sing_fallback": bool(cfg.get("music", "sing_fallback", default=True)),
        }

    def _audit_music(self, item: dict[str, Any]) -> None:
        """点歌审计：一行一条 JSON，落在 data/music.jsonl，异步写。"""
        _audit.write(MUSIC_LOG, item)

    async def _speak_local(self, text: str, tag: str = "music",
                           wait: bool = True, clear_gate: bool = False) -> float:
        """播报一句话（点歌 / 音乐场景），返回估计时长。

            走 speak_text，音频从正常下行出声；会话不在线才退回 /tts/say。
            播报期间上行换成静音，否则模型会把自己的话转写成用户输入——
            播报词里有"唱歌"，不静音会连环触发点歌。clear_gate 只在"播报本身
            就是模型音频"的路径上清闸，天气链路的闸门不受影响。
        """
        text = (text or "").strip()
        if not text or self.robot is None:
            return 0.0
        duration = min(0.22 * len(text) + 0.6, 12.0)
        session = self.session
        can_speak = (
            session is not None and self.state == "live"
            and getattr(session, "speak_text", None) is not None
        )
        if can_speak:
            # 播报就是要出声。点歌前预判压住的那 0.6 秒闸门如果还挂着，
            # 这句播报会被自己闸掉，变成"没有播报直接放歌" —— 但只在
            # clear_gate=True 的调用点清，避免把天气链路的闸门一起清掉。
            if clear_gate:
                self._down_gate_until = min(self._down_gate_until, time.monotonic())
            self._greet_mute_until = max(
                self._greet_mute_until, time.monotonic() + duration + 0.8,
            )
            try:
                await session.speak_text(text)
            except Exception as exc:  # noqa: BLE001
                self.push_log(f"模型播报失败，退回离线 TTS：{exc}", "warn")
                await self.send_robot({"type": "say", "text": text})
        else:
            self._greet_mute_until = max(
                self._greet_mute_until, time.monotonic() + duration + 0.2,
            )
            self._down_gate_until = max(
                self._down_gate_until, time.monotonic() + duration + 0.2,
            )
            await self.send_robot({"type": "say", "text": text})
        self._push_chat("assistant", text, tag=tag)
        self.push_log(f"播报：{text}")
        if wait:
            await asyncio.sleep(duration)
        return duration

    # 天气
    def _weather_cfg(self) -> dict[str, Any]:
        return {
            "enabled": bool(cfg.get("weather", "enabled", default=True)),
            "city": str(cfg.get("region", "city", default="") or "").strip(),
        }

    def _should_preempt_weather(self, text: str) -> bool:
        """在收到完整转写前抑制模型回答，以免其先播出未经查询的天气。"""
        if self._weather_preempt_done:
            return False
        if self.state != "live" or self.session is None:
            return False
        if not self._weather_cfg()["enabled"]:
            return False
        if self.music is not None or self.pending_action is not None:
            # 放歌 / 等确认：这两条流程优先，天气不抢
            return False
        return weather_mod.detect(text) is not None

    async def _preempt_weather_reply(self, text: str) -> None:
        """天气预判只抑制当前回复，等待完整转写再查询。"""
        if self._weather_preempt_done:
            return
        self._weather_preempt_done = True
        heard = (text or "").strip().replace("\n", " ")[-16:]
        self.push_log(f"从半句转写识别到天气问题（「{heard}」），优先处理天气请求")
        await self._hush(0.5)

    async def _answer_weather(self, intent: dict[str, Any]) -> dict[str, Any]:
        """查天气并念出来。语音链路与 /api/weather/speak 共用这一条。"""
        if not self._weather_cfg()["enabled"]:
            return {"ok": False, "error": "天气播报已关闭"}
        # 取数最长 5 秒（weather 模块自己的超时）。这期间闸住下行，
        # 免得模型抢在我们前面把"今天天气不错"说完。
        self._down_gate_until = max(self._down_gate_until, time.monotonic() + 5.0)
        try:
            res = await asyncio.wait_for(
                asyncio.to_thread(weather_mod.answer, intent=intent), timeout=6.0
            )
        except asyncio.TimeoutError:
            res = {"ok": False, "error": "天气服务超时",
                   "text": "天气服务有点慢，等一下再问我一次吧。"}
        except Exception as exc:  # noqa: BLE001
            self.push_log(f"天气查询失败：{exc}", "warn")
            res = {"ok": False, "error": str(exc),
                   "text": "天气服务暂时连不上，稍后再问我一次吧。"}

        text = str(res.get("text") or "").strip()
        if not text:
            text = "天气服务暂时连不上，稍后再问我一次吧。"
        if res.get("ok"):
            weather = res.get("weather") or {}
            self.push_log(
                f"天气已获取：{(res.get('place') or {}).get('label', '')} · "
                f"{weather.get('text', '')} {weather.get('temp', '')}°C"
                f"（{weather.get('source', '')}"
                + ("，缓存" if weather.get("cached") else "") + "）"
            )
        else:
            self.push_log(f"天气获取失败：{res.get('error')}", "warn")
            # 没设地区只提示一次，别每次问都念一遍设置步骤
            self._weather_hint_at = time.monotonic()

        # 天气文案比点歌播报长（70 字上下 ≈ 15 秒），上行静音窗按最长一句给足，
        # 否则最后几秒会把扬声器的声音又收进麦克风。_speak_local 只会取 max。
        self._greet_mute_until = max(self._greet_mute_until, time.monotonic() + 20.0)
        # wait=False：播完没有后续动作要做，静音窗已经按整句时长铺好，
        # 不必占着一个 task 干等十几秒
        await self._speak_local(text, tag="weather", wait=False)
        return res

    def _should_preempt_music(self, text: str) -> bool:
        """半句转写就值得先压住模型吗，判定见 music.preempt_hint。"""
        if self._preempt_done:
            return False
        if self.state != "live" or self.session is None:
            return False
        if not self._music_cfg()["enabled"]:
            return False
        if self.music is not None or self.pending_action is not None:
            return False
        return music_mod.preempt_hint(text)

    async def _preempt_music_reply(self, text: str) -> None:
        """点歌转写未完成时先暂停模型下行，防止模型提前开唱。"""
        if self._preempt_done:
            return
        self._preempt_done = True
        self._preempt_keep_buf = True
        self._preempt_keep_at = time.monotonic()   # 给 keep 标志加时效
        self._preempt_pending = True
        self._preempt_fired = False
        heard = (text or "").strip().replace("\n", " ")[-16:]
        self.push_log(f"从半句转写识别到点歌意图（「{heard}」），优先处理点歌请求")
        await self._hush(0.6)
        spawn(self._preempt_safety_net(), name="preempt-net")

    async def _preempt_safety_net(self) -> None:
        """模型取消可能丢失 final，转写停顿后允许用已收到的点歌文本。"""
        deadline = time.monotonic() + 5.0
        last_text = self._speech_buf
        last_change = time.monotonic()
        while time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            if not self._preempt_pending:
                return
            if self._speech_buf != last_text:
                last_text = self._speech_buf
                last_change = time.monotonic()
            elif time.monotonic() - last_change >= 1.2:
                break
        if not self._preempt_pending:
            return
        self._preempt_pending = False
        text = self._speech_buf.strip()
        if not text:
            return
        intent = music_mod.detect_sing(text)
        if intent is None:
            self.push_log("预判后未等到最终转写，且未识别到歌名，本次点歌已取消", "warn")
            return
        self.push_log(f"未等到最终转写，按已识别内容「{text}」执行点歌")
        self._preempt_fired = True
        self._preempt_fired_at = time.monotonic()   # 只对这一轮有效
        await self._handle_sing(intent)

    async def _handle_sing(self, intent: dict[str, Any]) -> dict[str, Any]:
        """语音点歌的总入口：命中曲库就放，没命中就让模型直接唱。返回处理摘要。"""
        conf = self._music_cfg()
        if not conf["enabled"]:
            return {"mode": "off", "message": "音乐库已关闭"}
        if self.robot is None:
            self.push_log("机器人未连接，点歌请求已记录，待连接后播放", "warn")
            self.push_chat_event("点歌失败：机器人未连接")
            return {"mode": "none", "message": "机器人未连接"}

        query = str(intent.get("query") or "").strip()
        if intent.get("kind") == "question":
            count = music_mod.stats()["count"]
            pid = str(cfg.get("models", "active", default="doubao"))
            if provider_sings(pid):
                text = (f"我会唱歌呀，曲库里现在有{count}首歌，你想听哪一首？"
                        if count else "我会唱歌呀，你点一首，我唱给你听。")
            else:
                # 千问这条链路没有开唱能力：不能答应"我会唱歌"，否则点了歌下不来台
                name = (catalog.get_provider(pid) or {}).get("short") or pid
                text = (f"曲库里有的歌我能放给您听，但{name}唱不了歌；"
                        "换回豆包，我就能亲自唱给您听。")
            await self._hush(0.0)
            await self._speak_local(text, clear_gate=True)
            return {"mode": "question", "query": query, "message": text}

        # query 为空 = "随便来一首"，直接从曲库挑（播放次数最多 → 最新），
        # 不能拿空串去 find()，那样必然不命中，最后总是让模型唱。
        if query:
            hit = music_mod.find(query)
        else:
            default_track = music_mod.pick_default()
            hit = (
                {"track": default_track, "score": 1.0, "how": "默认曲目",
                 "near": None, "candidates": []}
                if default_track else
                {"track": None, "score": 0.0, "how": "", "near": None, "candidates": []}
            )
        if hit["track"]:
            track = hit["track"]
            title = track.get("title") or track.get("file") or ""
            self.push_log(
                f"点歌「{query or '随便一首'}」→ 命中曲库《{title}》"
                f"（{hit['how']} {hit['score']:.2f}）"
            )
            if hit.get("candidates") and len(hit["candidates"]) > 1:
                names = " / ".join(str(c.get("title")) for c in hit["candidates"])
                self.push_log(f"相近候选：{names}（取评分最高的一项）")
            self.push_chat_event(f"点歌命中曲库：《{title}》")
            # 播报按"唱歌"人设来：用户说的是"唱"，回"为您播放"像播放器，
            # 这里明确说"给您唱一首"；歌手信息留在日志和对话事件里
            result = await self.play_track(
                track, reason=f"语音点歌「{query or '随便一首'}」",
                announce_text=f"好的，给您唱一首《{title}》",
            )
            return {
                "mode": "library",
                "query": query,
                "title": title,
                "score": hit["score"],
                "how": hit["how"],
                "ok": bool(result.get("ok")),
                "error": result.get("error", ""),
            }

        near = hit.get("near")
        if near:
            self.push_log(
                f"点歌「{query}」未达匹配阈值（最接近《{near.get('title')}》"
                f" {hit['score']:.2f}），改用实时模型直接演唱"
            )
        else:
            self.push_log(f"点歌「{query or '随便一首'}」曲库未命中，改用实时模型直接演唱")

        if not conf["sing_fallback"]:
            await self._hush(0.0)
            await self._speak_local(
                f"曲库里没有《{query}》，要不要换一首？" if query else "你点一首吧，我唱给你听",
                clear_gate=True,
            )
            return {"mode": "none", "query": query, "message": "曲库未命中，且已关闭模型直接演唱"}

        # 当前模型不支持唱歌（千问）：曲库命中上面已经处理，这里只剩"让小纤现唱"。
        # 不拦的话它会一本正经地把歌词念一遍，听起来像故障；改成说清楚 + 给出路。
        pid = str(cfg.get("models", "active", default="doubao"))
        if not provider_sings(pid):
            name = (catalog.get_provider(pid) or {}).get("short") or pid
            text = (f"现在用的是{name}，它唱不了歌。曲库里的歌我可以放给您听，"
                    "想让我亲自唱，换回豆包就可以了。")
            self.push_log(f"{name} 不支持唱歌，本次点歌改为语音说明", "warn")
            self.push_chat_event(f"点歌未成：《{query}》需要小纤现唱，但{name}不支持唱歌")
            await self._hush(0.0)
            await self._speak_local(text, tag="music", clear_gate=True)
            return {"mode": "unsupported", "query": query, "message": text,
                    "provider": pid}

        return await self._sing_with_model(query, score=hit.get("score"))

    async def _sing_with_model(self, query: str, score: float | None = None) -> dict[str, Any]:
        """实时模型已经收到麦克风输入；演唱期间送静音帧以防回授。"""
        provider_id, _model_cfg, voice = self._model_identity()
        title = query or "小星星"
        if self.session is None or self.state != "live" or provider_id != "doubao":
            await self._hush(0.0)
            if provider_id != "doubao":
                text = f"曲库里没有{title}，现在这个声音还不会唱，换豆包的嗓子我就能唱啦"
            else:
                text = f"曲库里没有{title}，你从曲库里点一首吧"
            await self._speak_local(text, clear_gate=True)
            return {"mode": "none", "query": query, "message": "实时会话不在线，已语音说明"}

        if self.music is not None:
            await self.stop_music("切换演唱", quiet=True)
        self.music_seq += 1
        seq = self.music_seq
        self.music = {
            "id": f"model-sing:{seq}",
            "title": title,
            "artist": "小纤",
            "source": "model-sing",
            "reason": f"点歌「{query or '随便一首'}」曲库未命中，模型直接演唱",
            "duration": 0.0,      # 模型唱多久未知，前端进度条按 0 处理
            "position": 0.0,
            "seq": seq,
        }
        # 新一轮"演唱识别流"：上一段攒下的 KWS 状态别带过来；停止词引擎
        # 没热好就在后台补载（_start_music 是放歌前同步预热，这里不堵事件循环）
        self._stop_kw.reset()
        self._barge_lock = False
        if cfg.get("music", "barge_in", default=True) and not self._stop_kw.ready:
            spawn(self._ensure_stop_kw(), name="stop-kw-warm")
        # 演唱期间上行静音：先给一个初始窗口，模型音频事件里滚动续期（+2s），
        # turn_done / stop_music 时收口
        self._greet_mute_until = max(self._greet_mute_until, time.monotonic() + 3.0)
        # 收尾不能只依赖 turn_done —— 云端因 cancel/错误不再发
        # response.done 时，music 会一直非空，后续每一句都被"音乐播放中"吞掉。
        # 注册虚拟曲目的同时起看门狗，到点无条件收尾。
        self._sing_started = time.monotonic()
        self._sing_last_audio = self._sing_started
        self._sing_heard = False
        self._start_sing_guard(seq)
        self.push_log(f"曲库未命中，改由 {provider_id} 直接演唱《{title}》")
        self.push_chat_event(f"曲库没有，小纤直接开口唱《{title}》")
        if not self._sing_hint_logged:
            self._sing_hint_logged = True
            self.push_log(
                "豆包唱歌能力已开启（enable_music）；官方提示唱歌效果最好的音色是 "
                "Vivi 2.0 / 小何 2.0 / 云舟 2.0 / 小天 2.0，"
                f"当前音色 {voice or '默认'} 效果以实测为准"
            )
        self._audit_music({"kind": "model-sing", "title": title,
                           "query": query, "result": "ok"})
        await self.push_state()
        return {"mode": "model-sing", "query": query, "title": title, "score": score,
                "message": "已交给实时语音模型直接演唱"}

    # model-sing 看门狗参数
    SING_GUARD_MAX_S = 90.0      # 一轮演唱最长按 90 秒算
    SING_GUARD_IDLE_S = 10.0     # 最后一段音频之后 10 秒没有新音频 = 唱完

    def _start_sing_guard(self, seq: int) -> None:
        self._cancel_sing_guard()
        self._sing_guard = spawn(self._sing_watchdog(seq), name="sing-guard")

    def _cancel_sing_guard(self) -> None:
        task, self._sing_guard = self._sing_guard, None
        if task is not None and not task.done():
            task.cancel()

    async def _sing_watchdog(self, seq: int) -> None:
        """云端缺少 turn_done 时，按演唱时长和最后一帧音频收尾。"""
        try:
            while True:
                await asyncio.sleep(1.0)
                if self.music is None or self.music.get("seq") != seq:
                    return
                now = time.monotonic()
                if now - self._sing_started > self.SING_GUARD_MAX_S:
                    self.push_log("演唱超过 90 秒仍未收到结束事件，按演唱结束处理", "warn")
                    await self._model_sing_finished()
                    return
                if self._sing_heard and now - self._sing_last_audio > self.SING_GUARD_IDLE_S:
                    self.push_log("演唱音频已停止 10 秒，按演唱结束处理", "warn")
                    await self._model_sing_finished()
                    return
        except asyncio.CancelledError:
            raise

    async def _model_sing_finished(self) -> None:
        """模型唱完（turn_done 或看门狗）：收掉虚拟曲目，把麦克风上行还回去。"""
        if self.music is None or self.music.get("source") != "model-sing":
            return                      # 已经收过（或换成别的曲目了），幂等
        self._cancel_sing_guard()
        item, self.music = self.music or {}, None
        self._greet_mute_until = min(self._greet_mute_until, time.monotonic() + 0.3)
        title = item.get("title") or "曲目"
        self.push_log(f"《{title}》演唱完毕")
        self.push_chat_event(f"小纤唱完了《{title}》")
        self._audit_music({"kind": "model-sing", "title": title, "result": "finished"})
        self.set_face(self.FACE_BY_STATE.get(self.state, "awkward"), "演唱结束")
        await self.push_state()

    async def _ensure_stop_kw(self) -> bool:
        """在后台线程加载停止词引擎（首次要建 ONNX 会话，不能堵事件循环）。"""
        try:
            return await asyncio.to_thread(self._stop_kw.ensure_loaded)
        except Exception as exc:  # noqa: BLE001
            self._stop_kw.error = str(exc)
            return False

    async def _start_music(self, pcm: bytes, item: dict[str, Any]) -> None:
        """开始推流：记录当前曲目 + 起一个按实时节奏推送的任务。"""
        # 放歌前确保停止词引擎就绪：首次加载要一两秒，绝不能堵在麦克风回调里。
        # 加载失败（模型缺失等）只提示一次，放歌照常，只是没法语音打断。
        if cfg.get("music", "barge_in", default=True) and not self._stop_kw.ready:
            if await self._ensure_stop_kw():
                self.push_log(f"停止词引擎就绪：{'、'.join(self._stop_kw.loaded_words)}")
            else:
                self.push_log(
                    f"停止词引擎不可用（{self._stop_kw.error or '加载失败'}），"
                    "音乐播放期间无法语音打断，可从界面停止",
                    "warn",
                )
        self.music_seq += 1
        seq = self.music_seq
        data = dict(item)
        data["seq"] = seq
        data["duration"] = len(pcm) / 2 / music_mod.AUDIO_RATE
        data["position"] = 0.0
        self.music = data
        # 新曲目 = 新的识别流：上一首歌期间攒下的 KWS 状态别带过来
        self._stop_kw.reset()
        self._barge_lock = False
        self.music_task = spawn(self._music_loop(pcm, seq), name="music")
        self.set_face("dance", "音乐播放")

    async def _music_barge_in(self, word: str = "") -> None:
        """跳舞配乐被打断时，动作与音乐一并停止。"""
        stopped = await self.stop_music(f"听到「{word}」" if word else "听到停止指令")
        if not stopped:
            self._barge_lock = False
            return
        # 中间任何一步抛异常（_hush / broadcast）都必须复位
        # _barge_lock，否则它会永久为 True → 停止词彻底失灵（只能点界面停止）。
        try:
            self.push_chat_event("听到停止指令，音乐已停下，小纤在听")
            if self._dance_task is not None or time.monotonic() < self.action_busy_until:
                await self.stop_action(
                    f"听到「{word}」" if word else "听到停止指令"
                )
            if self.session is not None:
                await self._hush(0.0)
            self._flush_speech_buf()
            self.set_face("think", "听到停止指令，切回倾听")
            await self.broadcast({"t": "vad", "data": {"event": "speech_started"}})
        finally:
            self._barge_lock = False

    async def play_track(self, track: dict[str, Any], reason: str = "",
                         announce: bool | None = None,
                         announce_text: str | None = None) -> dict[str, Any]:
        """界面试听和语音点歌共用播放流程，调用方可指定开场播报。"""
        if self.robot is None:
            return {"ok": False, "error": "机器人未连接，无法播放"}
        if self.music is not None:
            await self.stop_music("切换曲目", quiet=True)
        try:
            pcm = await asyncio.to_thread(music_mod.load_pcm, track)
        except Exception as exc:  # noqa: BLE001
            message = str(exc) or "解码失败"
            self.push_log(f"曲目《{track.get('title')}》无法播放：{message}", "error")
            return {"ok": False, "error": message}
        if not pcm:
            return {"ok": False, "error": "解码后没有声音"}

        await self._hush(0.0)
        want_announce = self._music_cfg()["announce"] if announce is None else announce
        if want_announce:
            if not announce_text:
                title = track.get("title") or ""
                artist = track.get("artist") or ""
                who = f"{title}" + (f"，{artist}" if artist else "")
                announce_text = f"好的，为你播放{who}"
            await self._speak_local(announce_text, wait=True, clear_gate=True)

        await self._start_music(
            pcm,
            {
                "id": track.get("id", ""),
                "title": track.get("title") or track.get("file") or "曲目",
                "artist": track.get("artist") or "",
                "source": "library",
                "reason": reason or "手动播放",
            },
        )
        duration = len(pcm) / 2 / music_mod.AUDIO_RATE
        self.push_log(
            f"播放《{track.get('title')}》（{duration:.1f}s，{reason or '手动播放'}）"
        )
        self.push_chat_event(
            f"播放音乐：《{track.get('title')}》" + (f"（{reason}）" if reason else "")
        )
        music_mod.note_played(str(track.get("id") or ""))
        self._audit_music({
            "kind": "play", "id": track.get("id"), "title": track.get("title"),
            "duration_s": round(duration, 1), "reason": reason, "result": "ok",
        })
        await self.push_state()
        return {"ok": True, "track": track, "duration_s": round(duration, 1)}

    async def _music_loop(self, pcm: bytes, seq: int) -> None:
        """按实时节奏把 PCM 推给机器人（不节流会把机器人播放队列冲爆）。"""
        started = time.monotonic()
        total = len(pcm) / 2 / music_mod.AUDIO_RATE
        self._down_gate_until = max(self._down_gate_until, started + total + 0.6)
        sent = 0
        next_push = started
        ok = False
        try:
            while sent < len(pcm):
                if self.music is None or self.music.get("seq") != seq:
                    return
                chunk = pcm[sent:sent + self.MUSIC_CHUNK]
                await self.send_robot(chunk)
                sent += len(chunk)
                now = time.monotonic()
                self.music["position"] = min(total, sent / 2 / music_mod.AUDIO_RATE)
                self._last_user_activity = now
                if now >= next_push:
                    await self.push_state()
                    next_push = now + 0.9
                delay = (started + sent / 2 / music_mod.AUDIO_RATE) - now
                if delay > 0:
                    await asyncio.sleep(min(0.25, delay))
            ok = True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.push_log(f"音乐推流中断：{exc}", "error")
        finally:
            if ok and self.music is not None and self.music.get("seq") == seq:
                await self._music_finished()

    async def _music_finished(self) -> None:
        item, self.music = self.music or {}, None
        self.music_task = None
        self._down_gate_until = time.monotonic()
        title = item.get("title") or "曲目"
        self.push_log(f"《{title}》播放完毕")
        self.push_chat_event(f"音乐播放完毕：《{title}》")
        self.set_face(self.FACE_BY_STATE.get(self.state, "awkward"), "音乐结束")
        await self.push_state()

    async def stop_music(self, reason: str = "", quiet: bool = False) -> bool:
        """立即停止音乐：取消推流 + 让机器人清空播放缓冲。"""
        task, self.music_task = self.music_task, None
        item, self.music = self.music, None
        self._cancel_sing_guard()        # 停歌/停唱时看门狗一起收
        self._down_gate_until = time.monotonic()
        # 模型演唱期间上行是静音窗：停止时立刻收口，把麦克风还给用户
        self._greet_mute_until = min(self._greet_mute_until, time.monotonic() + 0.2)
        self._stop_kw.reset()
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await self.send_robot({"type": "flush"})
        if item is None:
            return False
        if item.get("source") == "model-sing" and self.session is not None:
            # 模型还在唱：光清空机器人播放缓冲不够，它的音频还在源源不断
            # 生成，必须 cancel 它这轮回复，否则歌会"复活"继续唱
            with contextlib.suppress(Exception):
                await self.session.interrupt()
        title = item.get("title") or "曲目"
        if not quiet:
            self.push_log(f"已停止《{title}》（{reason}）")
            self.push_chat_event(f"已停止音乐《{title}》")
        self._audit_music({
            "kind": "stop", "id": item.get("id"), "title": title,
            "position_s": round(float(item.get("position") or 0), 1),
            "reason": reason, "result": "ok",
        })
        self.set_face(self.FACE_BY_STATE.get(self.state, "awkward"), "音乐停止")
        await self.push_state()
        return True

    # 会话编排
    MAX_UP_FAILS = 20      # 上行连续失败多少次就结束会话

    async def _pump_audio(self, session: Any) -> None:
        """连续发送失败才结束会话，单帧失败留给下一帧恢复。"""
        fails = 0
        try:
            while True:
                frame = await self._up_queue.get()
                if session is not self.session:
                    return
                try:
                    started = time.monotonic()
                    await session.send_audio(frame)
                    # 上行发送耗时（毫秒，指数滑动平均）：这一项飙起来就是
                    # 云端/网络在堵，紧接着就会出现丢帧和识别断字
                    ms = (time.monotonic() - started) * 1000.0
                    self._up_send_ms = (
                        ms if self._up_send_ms <= 0 else self._up_send_ms * 0.8 + ms * 0.2
                    )
                    fails = 0
                except Exception as exc:  # noqa: BLE001
                    fails += 1
                    self.push_log(
                        f"上行音频发送失败（{fails}/{self.MAX_UP_FAILS}）：{exc}",
                        "warn",
                    )
                    if fails >= self.MAX_UP_FAILS:
                        self.push_log("上行连续失败，结束会话等待重建", "error")
                        spawn(self.end_session("上行中断"), "uplink-broken")
                        return
        except asyncio.CancelledError:
            raise

    async def start_session(self, reason: str = "") -> None:
        """只在检查和占位时持锁，慢速握手期间仍可关闭语音或切换模型。"""
        async with self._lock:
            if self.session is not None or self._connecting:
                return
            provider_id = cfg.get("models", "active", default="doubao")
            model_cfg = dict(cfg.get("models", provider_id, default={}) or {})
            if not model_cfg.get("api_key"):
                self.set_state("error", f"{provider_id} 未配置 API Key")
                self.push_log("未配置 API Key，无法开启会话", "error")
                return
            self._connecting = True
            epoch = self._session_epoch

        try:
            # QA 资料要点追加在人设提示词后面：回答参考要点，不照读
            base_instructions = _with_action_hint(persona_text())
            composed = qa.compose_instructions(base_instructions)
            model_cfg["instructions"] = composed
            if composed != base_instructions:
                context = qa.build_context()
                self.push_log(
                    f"已注入 QA 资料要点（{len(context)} 字，"
                    f"{qa.stats()['ready']} 篇文档），回答时参考"
                )
            self.set_state("connecting")
            self.push_log(f"正在建立会话（{reason or '手动'}）")
            started = time.monotonic()
            try:
                session = build_session(provider_id, model_cfg, self.on_session_event)
                await asyncio.wait_for(session.connect(), timeout=35)
            except Exception as exc:  # noqa: BLE001
                message = str(exc) or exc.__class__.__name__
                self.set_state("error", message)
                self.push_log(f"会话建立失败：{message}", "error")
                await self.send_robot({"type": "flush"})
                return

            async with self._lock:
                stale = (
                    epoch != self._session_epoch
                    or not self.enabled
                    or self.robot is None
                )
                rate_mismatch = False
                if not stale:
                    # 会话建立后校验云端声明的输出采样率
                    # 与本 provider 的 audio_out_rate（= 机器人固定 24 kHz）。
                    declared = getattr(session, "declared_rate", None)
                    expected = int(getattr(session, "audio_out_rate", OUT_RATE) or OUT_RATE)
                    if declared:
                        try:
                            rate_mismatch = int(declared) != expected
                        except (TypeError, ValueError):
                            rate_mismatch = False
                    self.session = session
                    self.session_provider = provider_id
                    # 新会话：采样率校验重新起算（A8）
                    self._audio_rate_mismatch = rate_mismatch
                    self._audio_rate_warned = False
                self._connecting = False

            if stale:
                # 握手这 35 秒里语音被关掉 / 机器人掉线 / 会话已被重建：
                # 这条连接不该留下，否则会凭空多一条在后台跑的云端会话。
                with contextlib.suppress(Exception):
                    await session.close()
                self.push_log(
                    "会话建立完成时已不再需要（语音已关闭或机器人离线），结果已丢弃",
                    "warn",
                )
                return

            # session.created 的云端回执在 connect() 期间已写入 session_model/session_voice，
            # 这里只对"没上报 session_info 的 provider"用本地配置兜底音色
            if not self.session_voice:
                self.session_voice = str(model_cfg.get("voice") or "")
            self.connect_ms = int((time.monotonic() - started) * 1000)
            self.session_started = time.monotonic()
            self._last_user_activity = time.monotonic()
            self._first_text_seen = False
            self._asst_partial = ""
            self._wake_retry_at = 0.0       # 成功即清掉失败重试时间点（B1）
            self._flush_queue()
            self._pump = spawn(self._pump_audio(session), name="uplink")
            self.wake.reset()
            self.set_state("live")
            self.push_log(f"会话已建立，握手 {self.connect_ms} ms")
            if self._audio_rate_mismatch:
                self.push_log(
                    f"云端声明的输出采样率 {getattr(session, 'declared_rate', '?')} Hz 与约定 "
                    f"{getattr(session, 'audio_out_rate', OUT_RATE)} Hz 不一致："
                    "机器人端 aplay 固定 24 kHz，这段音频会变调，已停止向机器人推流",
                    "error",
                )
            # 后台把每个动作的确认词和一句「好的」都合成好，第一次用就不用等
            if self._prompt_warm_task is None or self._prompt_warm_task.done():
                self._prompt_warm_task = spawn(
                    self._prewarm_prompt(), name="prompt-warm",
                )
            self.push_chat_event(
                f"已连接{provider_id}，开始连续对话（静默 "
                f"{int(cfg.get('session', 'idle_timeout_s', default=30) or 0)} 秒后自动收起）"
            )
            if cfg.get("session", "greet", default=False):
                with contextlib.suppress(Exception):
                    await session.send_text("你好")
        finally:
            # 异常路径也不能把占位标志留下（否则再也建不了会话）
            if self._connecting:
                async with self._lock:
                    self._connecting = False

    async def end_session(self, reason: str = "") -> None:
        async with self._lock:
            # 让正在握手的那次 start_session 作废
            # （它会看到 epoch 变了，关闭刚建好的连接而不是留下一条野会话）
            self._session_epoch += 1
            session = self.session
            self.session = None
            self.session_provider = ""
            self.session_model = ""
            self.session_voice = ""
            self.session_started = 0.0
            # 会话没了就别再让"点歌预判兜底"在 2.5 秒后凭空放歌
            self._preempt_pending = False
            self._preempt_fired = False
            self._preempt_done = False
            if self._pump is not None:
                self._pump.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._pump
                self._pump = None
            self._flush_queue()
            self._flush_speech_buf()
            self._flush_asst_partial()
            if session is not None:
                with contextlib.suppress(Exception):
                    await session.close()
                self.push_log(f"会话已结束{('：' + reason) if reason else ''}")
                self.push_chat_event(f"会话已结束{('（' + reason + '）') if reason else ''}，等待下一次唤醒")
            # "模型正在唱"的虚拟曲目跟着会话一起失效：会话没了就不存在演唱了，
            # 静音窗同步收口，等唤醒期间麦克风保持灵敏（唤醒词还能听见）
            if self.music is not None and self.music.get("source") == "model-sing":
                self.music = None
                self._cancel_sing_guard()     # 会话没了，看门狗一起收
                self._greet_mute_until = min(self._greet_mute_until, time.monotonic() + 0.2)
                self._stop_kw.reset()
                self._barge_lock = False
            # 会话结束时还没确认的动作一律作废，避免下次唤醒后"凭空"执行
            if self.pending_action is not None:
                self._cancel_pending("会话已结束")
            # 机器人还在跳舞就必须收住——会话结束不等于动作可以一直跑下去
            if self._dance_task is not None:
                self._dance_task.cancel()
                self._dance_task = None
                await self._send_stop("会话结束")
            if self.enabled:
                self.set_state("listening")
            await self.push_state()

    def _flush_asst_partial(self) -> None:
        """把流式累计的模型回复落进对话记录（实时气泡已由流式广播更新，不再重播）。"""
        text = self._asst_partial.strip()
        self._asst_partial = ""
        if text:
            self._push_chat("assistant", text, broadcast=False)

    def _flush_queue(self) -> None:
        while not self._up_queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._up_queue.get_nowait()

    def _no_robot_reason(self) -> str:
        """区分当前机器人掉线与其他设备在线，便于用户切换选中设备。"""
        payload = self.robots_payload()
        name = payload.get("current_name") or ""
        if self.current_key and self._robots.count() > 0:
            return (
                f"「{name or '机器人'}」当前离线，语音暂不可用，"
                "请切换至其他在线的机器人。"
            )
        if self.current_key:
            return (
                f"「{name or '机器人'}」当前离线，语音暂不可用；"
                "该机器人上线后将自动接入。"
            )
        if self._robots.count() > 0:
            return "机器人正在连接，请稍后重试；也可在「当前连接机器人」列表中选择一台。"
        return "当前没有已连接的机器人，请先启动机器人端语音代理。"

    async def enable(self) -> dict[str, Any]:
        if self.robot is None:
            return {"ok": False, "error": self._no_robot_reason()}
        if self.enabled:
            return {"ok": True, "state": self.snapshot()}
        if self.session is not None:
            await self.end_session("重新开启")
        self.enabled = True
        self.last_error = ""
        # 隐私：只有真正开启时才让机器人开始采集，否则麦克风不工作
        await self.send_robot({"type": "capture", "on": True})
        await asyncio.sleep(0.15)
        if cfg.get("session", "chime", default=True):
            await self.send_robot(audio_utils.make_chime(OUT_RATE, "up"))
            await asyncio.sleep(0.05)
        if cfg.get("wake", "enabled", default=True) and not self._hands_free():
            ok = self.wake.ensure_loaded()
            if not ok:
                self.push_log(f"唤醒词不可用：{self.wake.error}", "warn")
                self.push_chat_event(f"唤醒词不可用：{self.wake.error}")
            self.set_state("listening")
            words = "、".join(self.wake.loaded_words or self.wake.words) or "（未配置）"
            self.push_log("语音已开启，等待唤醒词")
            self.push_chat_event(f"语音已开启，等待唤醒词「{words}」，全程对话从此处开始记录")
        else:
            # 免唤醒模式：不判唤醒词，直接建会话并一直保持
            self.set_state("listening")
            self._hf_retry_at = 0.0
            self.push_log("语音已开启（免唤醒模式），无需唤醒词，可直接对话")
            self.push_chat_event("语音已开启（免唤醒模式），直接说话就能对话")
            spawn(self.start_session(reason="免唤醒模式"))
        return {"ok": True, "state": self.snapshot()}

    async def disable(self) -> dict[str, Any]:
        if not self.enabled:
            self.set_state("idle")
            return {"ok": True, "state": self.snapshot()}
        self.enabled = False
        await self.stop_music("语音关闭", quiet=True)
        await self.end_session("手动关闭")
        # 关闭即停采集，机器人的麦克风不再上传任何音频；同时清掉没播完的残留
        await self.send_robot({"type": "capture", "on": False})
        await self.send_robot({"type": "flush"})
        if cfg.get("session", "chime", default=True):
            await self.send_robot(audio_utils.make_chime(OUT_RATE, "down"))
        self.set_state("idle")
        await self.push_state()
        self.push_log("已关闭")
        self.push_chat_event("语音已关闭")
        return {"ok": True, "state": self.snapshot()}

    # 模型事件
    async def on_session_event(self, event: dict[str, Any]) -> None:
        kind = event.get("type")

        if kind == "audio":
            pcm = event.get("pcm") or b""
            if not pcm:
                return
            if self._audio_rate_mismatch:
                # 云端回执明确写了别的采样率（比如 16 kHz），
                # 直接推给机器人就是"音调变高、语速变快"，还没有任何报错。
                # 这里拒绝推流，只提示一次。
                if not self._audio_rate_warned:
                    self._audio_rate_warned = True
                    self.push_log(
                        "云端输出采样率与约定（24000 Hz）不一致，已停止向机器人送音频；"
                        "请在模型配置里确认输出格式",
                        "error",
                    )
                return
            if time.monotonic() < self._down_gate_until:
                # 动作流程正占着扬声器：模型对"确认"这个词的回复直接丢弃，
                # 既不播也不进对话气泡——否则会冒出"确认啥呀？"这种莫名其妙的话
                return
            if self.music is not None and self.music.get("source") == "model-sing":
                # 模型演唱中：歌声会从扬声器回授进麦克风，模型听到
                # 容易以为"有人在唱"而停下来。上行静音窗滚动续期，
                # 音频流停了窗口自然过期，麦克风还给别人。
                self._greet_mute_until = max(
                    self._greet_mute_until, time.monotonic() + 2.0,
                )
                self._last_user_activity = time.monotonic()
                # 看门狗据此判断"最后一段音频之后多久没声音"
                self._sing_heard = True
                self._sing_last_audio = time.monotonic()
            # 模型开始出声：机器人说话 = dance
            self.set_face("dance", "模型回答中")
            self.spk_level = max(audio_utils.peak(pcm), self.spk_level * 0.6)
            await self.send_robot(pcm)
            if cfg.get("session", "pc_playback", default=False):
                await self.broadcast({
                    "t": "pcm",
                    "data": {"rate": OUT_RATE, "b64": base64.b64encode(pcm).decode()},
                })
            if self._user_end_at and not self._first_text_seen:
                self._first_text_seen = True
                self.last_rtt_ms = int((time.monotonic() - self._user_end_at) * 1000)
                await self.push_state()
            return

        if kind == "user_text":
            text = str(event.get("text", ""))
            mode = event.get("mode", "append")
            # 累积流式转写：provider 被打断时不一定会补 final，
            # 这份缓冲是"用户到底说了什么"的最后一道保险
            if mode == "replace":
                self._speech_buf = text
            elif mode == "append":
                self._speech_buf += text
            if mode != "final" and self._speech_buf:
                # 点歌预判：半句听出点歌就先压住模型的下行音频，
                # 别等它自己唱起来再打断（详见 _preempt_music_reply）
                if self._should_preempt_music(self._speech_buf):
                    spawn(
                        self._preempt_music_reply(self._speech_buf),
                        name="preempt-music",
                    )
                # 天气预判：点歌没命中才轮到它——"放一首雨天"里也有"雨"字
                elif self._should_preempt_weather(self._speech_buf):
                    spawn(
                        self._preempt_weather_reply(self._speech_buf),
                        name="preempt-weather",
                    )
            if mode in ("final",):
                full = text.strip() or self._speech_buf.strip()
                self._speech_buf = ""
                self._preempt_done = False
                self._preempt_pending = False
                self._weather_preempt_done = False
                self._last_user_activity = time.monotonic()
                self._user_end_at = time.monotonic()
                self._first_text_seen = False
                self.turns += 1
                # 落档：用户说完整的话（含唤醒后的每一句）；实时流已有广播，只落档
                if full:
                    self.note_user_said(full)
                # 用户说完了、模型还没开口 —— 这段时间是"思考中"
                self.set_face("think", "等待回答")
                # 动作意图 / 二次确认都在后台处理：播报可能耗时，
                # 不能卡在 provider 的接收循环里
                if full:
                    spawn(self.on_user_utterance(full))
            await self.broadcast({
                "t": "asr",
                "data": {
                    "role": "user",
                    "text": text,
                    "stash": event.get("stash", ""),
                    "mode": mode,
                },
            })
            return

        if kind == "assistant_text":
            if time.monotonic() < self._down_gate_until:
                return
            self._asst_partial += event.get("text", "") or ""
            await self.broadcast({
                "t": "asr",
                "data": {"role": "assistant", "text": event.get("text", ""), "mode": "append"},
            })
            return

        if kind == "speech_started":
            self._last_user_activity = time.monotonic()
            # 新一句开始，点歌和天气预判重新起算
            self._preempt_done = False
            self._preempt_pending = False
            self._weather_preempt_done = False
            if self.music is not None:
                # 音乐正放着：这里的 speech_started 多半是回采或 VAD 尾事件，
                # 按"用户插话"处理会把正在放的歌 flush 掉。
                return
            # 新一句开始：上一句若只来了 delta，先补进记录再往下走
            self._flush_speech_buf()
            if time.monotonic() < self._greet_mute_until:
                # 播报期间的 speech_started 多半是回采或上一句的 VAD 尾事件。
                # 上行本来就是静音帧，真插话也传不上去，直接忽略让提示说完；
                # 无条件 flush 会把"我会的"后半句和安全提示一起掐掉。
                return
            # 用户开口：倾听 = think，打断播报也走这一步
            self.set_face("think", "用户开口")
            # 用户插话：立刻清空机器人端播放缓冲，避免"抢话"重叠
            await self.send_robot({"type": "flush"})
            self._flush_asst_partial()
            await self.broadcast({"t": "vad", "data": {"event": "speech_started"}})
            return

        if kind == "assistant_speaking":
            # 播报中 = 回答（dance）；播报结束回到倾听（think）
            if event.get("speaking", False):
                self.set_face("dance", "播报中")
            else:
                self.set_face("think", "播报结束，回到倾听")
                if self.music is not None and self.music.get("source") == "model-sing":
                    # 模型唱完了一波：静音窗快速收口（若它接着唱，
                    # 下一个 audio 事件会把窗口重新续上）
                    self._greet_mute_until = min(
                        self._greet_mute_until, time.monotonic() + 0.4,
                    )
            await self.broadcast({"t": "speaking", "data": {"on": event.get("speaking", False)}})
            return

        if kind == "turn_done":
            self._last_user_activity = time.monotonic()
            # 被打断的点歌保留转写等待 final；超过十秒未收尾时恢复常规归档。
            if self._preempt_keep_buf and (
                time.monotonic() - self._preempt_keep_at < 10.0
            ):
                self._preempt_keep_buf = False
            else:
                self._preempt_keep_buf = False
                self._flush_speech_buf()
            self._flush_asst_partial()
            self._preempt_done = False
            self._weather_preempt_done = False
            if self.music is not None and self.music.get("source") == "model-sing":
                # 模型这一轮（含演唱）说完了：收掉虚拟曲目，麦克风还给别人。
                # 若它分了多轮唱，中间这轮收掉也不影响——歌词转写本就不触发动作。
                await self._model_sing_finished()
            self.set_face("think", "本轮结束，继续倾听")
            await self.broadcast({"t": "vad", "data": {"event": "turn_done"}})
            return

        if kind == "session_info":
            # 云端在 session.created 里 echo 的真实模型号与音色，展示用
            self.session_model = str(event.get("model") or "")
            if event.get("voice"):
                self.session_voice = str(event.get("voice"))
            # 校验云端回执里的输出采样率。机器人端 aplay 固定
            # -r 24000，16 kHz 的流会"音调变高、语速变快"且没有任何报错。
            # 只有回执**明确写了**别的数字才拦；取不到（None）不视为错误。
            rate = event.get("rate")
            if rate is not None:
                try:
                    declared = int(rate)
                except (TypeError, ValueError):
                    declared = 0
                if declared and declared != OUT_RATE:
                    self._audio_rate_mismatch = True
                    self.push_log(
                        f"云端输出采样率 {declared} Hz 与本机约定 {OUT_RATE} Hz 不一致："
                        "机器人固定按 24000 Hz 播放，这段音频会变调，已停止推流",
                        "error",
                    )
                else:
                    self._audio_rate_mismatch = False
            self.push_log(
                f"云端会话确认：模型 {self.session_model or '?'} · "
                f"音色 {self.session_voice or '?'}（{self.session_provider}）"
            )
            await self.push_state()
            return

        if kind == "user_exit":
            self.push_log("模型识别到结束语，会话已主动结束")
            spawn(self.end_session("模型判定对话结束"))
            return

        if kind == "remote_closed":
            spawn(self.end_session("服务端关闭会话"))
            return

        if kind == "error":
            message = event.get("message", "未知错误")
            self.push_log(f"模型错误：{message}", "error")
            self.last_error = message
            await self.broadcast({"t": "error", "data": {"message": message}})
            if event.get("fatal"):
                spawn(self.end_session("模型侧致命错误"))
            return

        if kind == "log":
            self.push_log(f"模型：{event.get('message', '')}")

    # 周期任务
    async def tick_loop(self) -> None:
        tick = 0
        while True:
            await asyncio.sleep(0.04)
            tick += 1
            if self.consoles and tick % 2 == 0:
                await self.broadcast({
                    "t": "wave",
                    "data": {
                        "mic": round(self.mic_level, 3),
                        "spk": round(self.spk_level, 3),
                        "wave": [round(v, 3) for v in list(self.mic_wave)[-96:]],
                        "state": self.state,
                    },
                })
            self.spk_level *= 0.72
            if tick % 25 == 0:
                now = time.monotonic()
                if self.pending_action is not None and now > self.pending_action["deadline"]:
                    self._cancel_pending("超过确认时限")
                timeout = int(cfg.get("session", "idle_timeout_s", default=30) or 0)
                hands_free = self._hands_free()
                if self.state == "live" and timeout > 0 and not hands_free:
                    # 免唤醒模式跨空闲时段保持会话。
                    idle = time.monotonic() - self._last_user_activity
                    if idle > timeout:
                        await self.end_session(f"静默 {timeout} 秒自动收起")
                # 唤醒失败后退避重试，免唤醒使用独立的重连时间。
                if (
                    self.enabled and not hands_free and self.robot is not None
                    and self.state == "error" and self.session is None
                    and now >= self._wake_retry_at
                ):
                    self._wake_retry_at = now + 8.0
                    self.set_state("listening")
                    self.push_log(
                        "会话建立失败，已恢复待唤醒状态，可重新唤醒", "warn",
                    )
                if self.enabled and hands_free and self.robot is not None:
                    if self.session is None and self.state in ("listening", "error"):
                        if now >= self._hf_retry_at:
                            self._hf_fails = getattr(self, "_hf_fails", 0) + 1
                            delay = min(60.0, 5.0 * (2 ** min(self._hf_fails - 1, 4)))
                            self._hf_retry_at = now + delay
                            spawn(
                                self.start_session(reason="免唤醒保活"),
                                name="handsfree-keepalive",
                            )
                    elif self.session is not None:
                        self._hf_fails = 0


hub = Hub()


@app.on_event("startup")
async def _startup() -> None:
    hub._tick = spawn(hub.tick_loop(), name="tick")
    hub._tls_monitor = spawn(
        tlsinfo.monitor(lambda: netlink.lan_tls_conf(link_lan_conf()), hub.push_state),
        name="lan-tls",
    )
    hub._boot_warm = spawn(hub._warm_on_boot(), name="boot-warm")
    hub._tunnel_guard = spawn(hub._tunnel_watchdog(), name="tunnel-guard")
    greeting_mod.set_key_hook(hub._greeting_key)
    # 服务日志中可能包含本机设备与连接信息。
    harden_file(BASE_DIR / "data" / "service.log")
    port = cfg.get("server", "port", default=8770)
    token = current_token()
    bar = "=" * 62
    print(bar)
    print(f"  实时语音控制台   http://127.0.0.1:{port}")
    if cfg.token_rotated:
        print("  已为本机生成访问令牌")
    print(f"  访问令牌: {_mask_token(token)}")
    print("  完整值见启动器令牌页，或 data/config.json 的 server.token")
    print(bar)


@app.on_event("shutdown")
async def _shutdown() -> None:
    for task in (getattr(hub, "_boot_warm", None), getattr(hub, "_tunnel_guard", None),
                 getattr(hub, "_tls_monitor", None), hub._prompt_warm_task):
        if task is not None and not task.done():
            task.cancel()
    await hub.stop_music("进程退出", quiet=True)
    await hub.end_session("进程退出")
    await hub.tunnel.stop()
    if hub._tick:
        hub._tick.cancel()
    # KWS 线程池与审计写线程随进程一起收（不 join，避免退出被拖住）
    with contextlib.suppress(Exception):
        hub._kws_pool.shutdown(wait=False, cancel_futures=True)
    with contextlib.suppress(Exception):
        _audit.stop()


def mask_key(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "••••"
    return value[:3] + "••••••" + value[-4:]


async def _json_body(request: Request) -> dict[str, Any]:
    """请求必须是 JSON 对象，解析失败统一返回 HTTP 400。"""
    try:
        body = await request.json()
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(status_code=400, detail="请求体不是合法 JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return body


async def _read_body_limited(request: Request, limit: int) -> bytes | None:
    """分块累计实际大小，支持没有 Content-Length 的上传。"""
    declared = request.headers.get("content-length")
    if declared:
        try:
            if int(declared) > limit:
                return None
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def public_config() -> dict[str, Any]:
    data = cfg.snapshot()
    for model in (data.get("models") or {}).values():
        if isinstance(model, dict) and "api_key" in model:
            model["api_key_masked"] = mask_key(model.get("api_key", ""))
            model["has_key"] = bool(model.get("api_key"))
            model.pop("api_key", None)
    server = data.get("server") or {}
    server.pop("token", None)          # 令牌只走登录接口，绝不随配置下发
    server["token_set"] = True
    robot = data.get("robot") or {}
    if isinstance(robot, dict):
        # SSH 密码和一键接入有关，同样只回「有没有」，绝不回显
        robot["ssh_password_set"] = bool(robot.get("ssh_password"))
        robot.pop("ssh_password", None)
    return data


@app.get("/api/bootstrap")
async def api_bootstrap() -> JSONResponse:
    return JSONResponse({
        "config": public_config(),
        "catalog": catalog.PROVIDERS,
        "state": hub.snapshot(),
        "logs": list(hub._logs)[-60:],
        "chat": list(hub.chat_records)[-200:],
        "greeting": greeting_mod.cache_info(),
        "qa_stats": qa.stats(),
        "faces": sorted(FACE_WHITELIST),
        "weather": weather_mod.status(),
    })


WAKE_THRESHOLD_STEP = 0.05
WAKE_THRESHOLD_MAX = 0.5


def _clean_wake(wake: dict[str, Any]) -> dict[str, Any]:
    """根据词表设置启用状态，并按界面灵敏度刻度对齐阈值。"""
    if "words" in wake:
        words: list[str] = []
        for raw in wake.get("words") or []:
            word = str(raw or "").strip()
            if word and word not in words:
                words.append(word)
        wake["words"] = words
        wake["enabled"] = bool(words)
    if "threshold" in wake:
        try:
            th = float(wake.get("threshold"))
        except (TypeError, ValueError):
            th = float(cfg.get("wake", "threshold", default=0.1) or 0.1)
        th = round(th / WAKE_THRESHOLD_STEP) * WAKE_THRESHOLD_STEP
        wake["threshold"] = round(min(WAKE_THRESHOLD_MAX, max(WAKE_THRESHOLD_STEP, th)), 2)
    return wake


def _save_config_patch(patch: dict[str, Any]) -> None:
    """公共配置保存：剥离令牌与掩码 Key，落盘并重载本地词表引擎。"""
    server_patch = patch.get("server")
    if isinstance(server_patch, dict):
        server_patch.pop("token", None)
    models = patch.get("models") or {}
    for name, model in list(models.items()):
        if not isinstance(model, dict):
            continue
        # 前端显式声明"这个 Key 要清空 / 没动过"，
        # 不再靠字符串里有没有 "••" 猜（换掩码字符就会静默把 Key 清掉）。
        if model.pop("api_key_clear", False):
            model["api_key"] = ""        # 显式清除：落盘空串
            model.pop("api_key_unchanged", None)
            continue
        if model.pop("api_key_unchanged", False):
            model.pop("api_key", None)   # 没动过：保留原值
            continue
        key = model.get("api_key")
        if key is None or key == "" or "••" in str(key):
            model.pop("api_key", None)
    wake_patch = patch.get("wake")
    if isinstance(wake_patch, dict):
        _clean_wake(wake_patch)
    weather_before = cfg.get("weather", default={}) or {}
    cfg.update(patch)

    # 换了数据源或缓存时长：把上一次的结果作废，下一次提问重新取。
    # 只在真的变了时清，否则每次点"保存配置"都会把缓存白白丢掉。
    if isinstance(patch.get("weather"), dict) and (cfg.get("weather", default={}) or {}) != weather_before:
        weather_mod.invalidate()

    wake_cfg = cfg.get("wake", default={}) or {}
    hub.wake.reload(
        words=wake_cfg.get("words") or [],
        threshold=wake_cfg.get("threshold", 0.25),
        score=wake_cfg.get("score", 1.5),
    )
    # 确认词、停止词各有独立的 keywords 文件，保存后一起重载；
    # 只在词表或阈值真的变了时重建，免得保存天气设置也把 KWS 打回未就绪。
    actions_cfg = cfg.get("actions", default={}) or {}
    confirm_words = list(actions_cfg.get("confirm_words") or CONFIRM_KWS_ALL)
    confirm_threshold = float(actions_cfg.get("confirm_threshold", 0.3) or 0.3)
    if (confirm_words != hub._confirm_kw.words
            or confirm_threshold != hub._confirm_kw.threshold):
        hub._confirm_kw.reload(
            words=confirm_words,
            threshold=confirm_threshold,
            score=1.5,
            scores=dict(CONFIRM_KWS_SCORES),
        )
        if cfg.get("actions", "confirm_local_kws", default=True) and hub.state == "live":
            spawn(hub._ensure_confirm_kw(), "confirm-kw-reload")

    music_cfg = cfg.get("music", default={}) or {}
    stop_words = list(music_cfg.get("stop_words") or MUSIC_STOP_WORDS)
    stop_threshold = float(music_cfg.get("stop_threshold", 0.25) or 0.25)
    if (stop_words != hub._stop_kw.words
            or stop_threshold != hub._stop_kw.threshold):
        hub._stop_kw.reload(
            words=stop_words,
            threshold=stop_threshold,
            score=1.5,
        )
        if cfg.get("music", "barge_in", default=True) and hub.state == "live":
            spawn(hub._ensure_stop_kw(), "stop-kw-reload")

    if hub.state == "listening":
        hub.wake.ensure_loaded()


@app.post("/api/config")
async def api_config(request: Request) -> JSONResponse:
    patch = await _json_body(request)
    # robot.host 是一键接入的 SSH 目标 + lan_ip() 的网卡判断依据：
    # 允许改，但必须过格式校验，且变更后立刻刷新网卡缓存（不用重启控制台）
    robot_patch = patch.get("robot") if isinstance(patch, dict) else None
    if isinstance(robot_patch, dict) and "host" in robot_patch:
        host = str(robot_patch.get("host") or "").strip()
        problem = robotpair.validate_host(host)
        if problem:
            return JSONResponse({"ok": False, "error": problem}, status_code=400)
        robot_patch["host"] = host
    old_host = str(cfg.get("robot", "host", default="") or "")
    # link 段只接受 mode，地址类字段一律走 /api/link/lan 等专用接口
    # （那里有 IP / 掩码 / 端口体检，不能从通用保存接口绕过去）
    link_patch = patch.get("link") if isinstance(patch, dict) else None
    if isinstance(link_patch, dict):
        if "mode" in link_patch:
            mode, problem = netlink.clean_mode(link_patch.get("mode"))
            if problem:
                return JSONResponse({"ok": False, "error": problem}, status_code=400)
            link_patch["mode"] = mode
        link_patch.pop("lan", None)
    _save_config_patch(patch)
    new_host = str(cfg.get("robot", "host", default="") or "")
    if new_host != old_host:
        lan_ip(force=True)
        hub.push_log(f"机器人地址已改为 {new_host}（局域网地址与一键接入目标已同步）")
    hub.push_log("设置已保存")
    return JSONResponse({"ok": True, "state": hub.snapshot()})


@app.post("/api/actions/dance-music")
async def api_dance_music(request: Request) -> JSONResponse:
    """设置跳舞背景音乐，只挂在"跳舞"这支动作上。

    body: {"track_id": "mxxxxxx"}   空串 = 不配音乐
    保存即生效，下一次确认跳舞就会自动带上这首曲子。
    """
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        body = {}
    track_id = str(body.get("track_id") or "").strip()
    title = ""
    if track_id:
        track = music_mod.get_track(track_id)
        if track is None or not track.get("exists"):
            return JSONResponse(
                {"ok": False, "error": "曲目不存在或文件已缺失"}, status_code=404
            )
        title = str(track.get("title") or "")
    cfg.update({"actions": {"dance_music_id": track_id}})
    if track_id:
        hub.push_log(f"跳舞配乐已设置：《{title}》")
    else:
        hub.push_log("跳舞配乐已关闭")
    await hub.push_state()
    return JSONResponse({"ok": True, "track_id": track_id, "title": title})


@app.get("/api/region")
async def api_region() -> JSONResponse:
    """当前地区 + 天气缓存状态（页面打开时渲染栏目用）。"""
    return JSONResponse({"ok": True, **weather_mod.status()})


@app.post("/api/region")
async def api_region_save(request: Request) -> JSONResponse:
    """保存地区：清坐标 → 重新地理编码 → 写 config.json → 立刻试取一次天气。"""
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        body = {}
    res = await asyncio.to_thread(weather_mod.set_region, body)
    region = res.get("region") or {}
    if res.get("ok"):
        hub.push_log(f"地区已更新：{region.get('label') or '未设置'}")
        if res.get("text"):
            hub.push_chat_event(f"地区已设为 {region.get('label')}：{res['text']}")
    else:
        hub.push_log(f"地区保存失败：{res.get('error')}", "warn")
    await hub.push_state()
    return JSONResponse(res)


@app.post("/api/region/locate")
async def api_region_locate() -> JSONResponse:
    """按本机公网 IP 粗定位：只回填输入框，等用户确认后再保存。"""
    return JSONResponse(await asyncio.to_thread(weather_mod.locate_by_ip))


@app.get("/api/weather")
async def api_weather(refresh: int = 0, source: str = "") -> JSONResponse:
    """当前地区的天气（带缓存）。refresh=1 强制联网再取一次。

    source 是这一次按哪个源取：界面的「立即刷新」把下拉里选中的源带过来，
    不必先保存设置，否则选了 wttr.in 再刷新，看到的还是 open-meteo。
    """
    data, err = await asyncio.to_thread(
        weather_mod.fetch, bool(refresh), source or None
    )
    payload: dict[str, Any] = {
        "ok": bool(data), "error": err, "status": weather_mod.status(),
    }
    if data:
        place = weather_mod.region()
        payload["weather"] = weather_mod.slim(data)
        payload["text"] = weather_mod.compose(
            weather_mod.detect("今天天气怎么样"), data, place
        )
        if data.get("stale"):
            payload["error"] = err
    return JSONResponse(payload)


@app.post("/api/weather/speak")
async def api_weather_speak(request: Request) -> JSONResponse:
    """让小纤把天气念一遍：和语音链路共用 _answer_weather 这一条通道。"""
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        body = {}
    text = str(body.get("text") or "").strip()
    intent = weather_mod.detect(text) or weather_mod.detect("今天天气怎么样")
    if intent is None:
        return JSONResponse({"ok": False, "error": "没听出在问天气"}, status_code=400)
    if hub.robot is None:
        return JSONResponse({"ok": False, "error": "机器人没连上，等它上线再试"})
    res = await hub._answer_weather(intent)
    return JSONResponse({
        "ok": bool(res.get("ok")),
        "text": res.get("text", ""),
        "error": res.get("error", ""),
    })


# 模型切换耗时预估
def _switch_preview(patch: dict[str, Any]) -> dict[str, Any]:
    """只看待保存的 patch、不落盘：这次切换到底动了什么。"""
    models_before = cfg.snapshot().get("models") or {}
    old_active = str(models_before.get("active") or "doubao")
    old_voice = str((models_before.get(old_active) or {}).get("voice") or "")
    old_persona = persona_text()

    incoming = patch.get("models") or {}
    new_active = str(incoming.get("active") or old_active)
    new_model = incoming.get(new_active) or {}
    before_model = models_before.get(new_active) or {}
    new_voice = str(new_model.get("voice") or before_model.get("voice") or "")
    new_persona = str((patch.get("persona") or {}).get("text")
                      or old_persona).strip()

    # 前端把掩码串原样发回来时不能当成真 Key
    key = str(new_model.get("api_key") or "")
    if not key or "••" in key:
        key = str(before_model.get("api_key") or "")
    return {
        "provider_changed": new_active != old_active,
        "voice_changed": new_voice != old_voice,
        "persona_changed": new_persona != old_persona.strip(),
        "old_active": old_active,
        "new_active": new_active,
        "new_voice": new_voice,
        "has_key": bool(key),
    }


@app.post("/api/models/estimate")
async def api_models_estimate(request: Request) -> JSONResponse:
    """切换前估算耗时：分项 + 区间，历史样本越多越准。不写配置。"""
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        body = {}
    diff = _switch_preview(body)
    plan = switchplan.estimate(
        provider_changed=diff["provider_changed"],
        voice_changed=diff["voice_changed"],
        persona_changed=diff["persona_changed"],
        live=hub.state == "live",
        greet_enabled=bool(cfg.get("session", "greeting_enabled", default=True)),
        has_key=diff["has_key"],
    )
    plan.update({
        "provider_changed": diff["provider_changed"],
        "voice_changed": diff["voice_changed"],
        "persona_changed": diff["persona_changed"],
        "to": diff["new_active"],
        "to_voice": diff["new_voice"],
    })
    return JSONResponse(plan)


@app.post("/api/models/apply")
async def api_models_apply(request: Request) -> JSONResponse:
    """保存配置并切换模型。

        步骤：保存 → 结束旧会话 → 模型或音色变了就重新生成欢迎语（十几秒）
        → 原本在对话中就立刻用新配置重建会话。
    """
    body = await _json_body(request)
    t0 = time.monotonic()          # 计时用：这次切换用户实际等了多久
    models_before = cfg.snapshot().get("models") or {}
    old_active = str(models_before.get("active") or "doubao")
    old_voice = str((models_before.get(old_active) or {}).get("voice") or "")
    old_persona = persona_text()

    _save_config_patch(body)

    models_after = cfg.snapshot().get("models") or {}
    new_active = str(models_after.get("active") or "doubao")
    new_voice = str((models_after.get(new_active) or {}).get("voice") or "")
    new_persona = persona_text()

    provider_changed = new_active != old_active
    voice_changed = new_voice != old_voice
    persona_changed = new_persona != old_persona
    steps: list[str] = []
    was_live = hub.state == "live"

    if hub.session is not None and (provider_changed or voice_changed or persona_changed):
        await hub.end_session("配置已更新")
        steps.append("已结束旧模型的会话")

    # 欢迎语内存缓存作废；磁盘缓存按 (provider, voice, text) 自动校验
    hub.greeting_pcm = None
    hub.greeting_key = ("", "", "")

    if provider_changed or voice_changed or persona_changed:
        short = (catalog.get_provider(new_active) or {}).get("short") or new_active
        steps.append(f"已切换到 {short}（音色 {voice_label(new_active, new_voice)}）")
        if provider_changed and not provider_sings(new_active):
            # 弹窗里提示过一次，执行完的步骤列表里再留一条，事后翻日志也能看到
            steps.append(f"注意：{short} 不支持唱歌，曲库未命中的点歌会改成语音说明")

    greeting_meta = None
    greeting_ms = 0
    if (provider_changed or voice_changed) and cfg.get("session", "greeting_enabled", default=True):
        text = str(cfg.get("session", "greeting_text", default="") or "").strip()
        model_cfg = dict(cfg.get("models", new_active, default={}) or {})
        provider_meta = catalog.get_provider(new_active)
        short = provider_meta["short"] if provider_meta else new_active
        if text and model_cfg.get("api_key"):
            steps.append(f"正在用 {short} 的音色重新生成欢迎语（约 10~20 秒）…")
            try:
                t_greet = time.monotonic()
                greeting_meta = await greeting_mod.synth_greeting(new_active, model_cfg, text)
                greeting_ms = int((time.monotonic() - t_greet) * 1000)
                if greeting_meta.get("discarded"):
                    # 这十几秒里配置又被改了一次，结果已丢弃
                    steps.append("欢迎语生成期间配置又被切换，本次结果已丢弃（唤醒时会重新生成）")
                else:
                    hub.greeting_pcm = None        # 下次唤醒直接从磁盘加载新音频
                    hub.greeting_key = (new_active, new_voice, text)
                    steps.append(
                        f"欢迎语已重新生成（{greeting_meta['duration_s']}s，"
                        f"音色 {voice_label(new_active, str(greeting_meta.get('voice') or new_voice))}）"
                    )
            except Exception as exc:  # noqa: BLE001
                steps.append(f"欢迎语生成失败：{exc}（唤醒时会自动重试）")

    if was_live and hub.enabled and hub.robot is not None:
        steps.append("正在用新模型重建会话…")
        spawn(hub.start_session(reason="配置已更新"))
    elif hub.enabled:
        steps.append("下次唤醒即使用新模型")
    else:
        steps.append("语音未开启，下次开启即使用新模型")

    hub.push_log(
        f"模型切换完成：{old_active} → {new_active}"
        + ("，音色已更新" if voice_changed else "")
        + ("，人设提示词已更新" if persona_changed else "")
    )
    await hub.push_state()

    # 实测落档：下一次切换的预估就用这些样本校准
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    switchplan.record({
        "total_ms": elapsed_ms,
        "greeting_ms": greeting_ms,
        "connect_ms": hub.connect_ms,
        "provider_changed": provider_changed,
        "voice_changed": voice_changed,
        "persona_changed": persona_changed,
        "live": was_live,
        "greeting": bool(greeting_meta),
    })
    plan = switchplan.estimate(
        provider_changed=provider_changed,
        voice_changed=voice_changed,
        persona_changed=persona_changed,
        live=was_live,
        greet_enabled=bool(cfg.get("session", "greeting_enabled", default=True)),
        has_key=bool((cfg.get("models", new_active, default={}) or {}).get("api_key")),
    )
    hub.push_log(
        f"切换耗时 {elapsed_ms / 1000:.1f}s"
        + (f"（其中欢迎语 {greeting_ms / 1000:.1f}s）" if greeting_ms else "")
        + f"，下次同类切换预估 {plan['blocking']:.0f}s"
    )
    return JSONResponse({
        "ok": True,
        "provider_changed": provider_changed,
        "voice_changed": voice_changed,
        "persona_changed": persona_changed,
        "steps": steps,
        "greeting": greeting_meta or greeting_mod.cache_info(),
        "elapsed_ms": elapsed_ms,
        "estimate": plan,
        "state": hub.snapshot(),
    })


# QA 资料接口
async def _qa_summarize_task(doc_id: str, name: str) -> None:
    try:
        result = await qa.summarize(doc_id)
        if result.get("status") == "ready":
            hub.push_log(
                f"QA 要点已生成：{name}（{len(result.get('summary') or '')} 字，"
                f"用 {qa.SUMMARIZER_MODEL_NAME}）"
            )
            hub.push_chat_event(f"QA 资料「{name}」要点已生成，回答顾客问题时会参考")
        else:
            hub.push_log(f"QA 要点提炼失败：{name} · {result.get('error')}", "warn")
    except Exception as exc:  # noqa: BLE001
        hub.push_log(f"QA 要点提炼异常：{name} · {exc}", "warn")


@app.get("/api/qa/list")
async def api_qa_list() -> JSONResponse:
    return JSONResponse({"ok": True, "docs": qa.list_docs(), "stats": qa.stats()})


@app.post("/api/qa/upload")
async def api_qa_upload(request: Request) -> JSONResponse:
    """原始字节上传：文件名放 ?name=（前端 encodeURIComponent），正文为文件内容。

    不用 multipart，省掉 python-multipart 依赖；上传后后台提炼要点，
    前端轮询 /api/qa/list 直到 ready / failed。
    """
    raw_name = request.query_params.get("name") or "未命名.txt"
    # 先按 Content-Length / 流式累计判限，再落内存
    limit = qa.MAX_FILE_BYTES
    data = await _read_body_limited(request, limit)
    if data is None:
        return JSONResponse(
            {"ok": False, "error": f"文件超过 {limit // 1024 // 1024}MB 上限"},
            status_code=413,
        )
    try:
        doc = qa.save_upload(raw_name, data)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    hub.push_log(f"QA 文档已上传：{doc['name']}（{doc['chars']} 字），开始提炼要点")
    spawn(_qa_summarize_task(doc["id"], doc["name"]))
    return JSONResponse({"ok": True, "doc": doc})


@app.post("/api/qa/{doc_id}/toggle")
async def api_qa_toggle(doc_id: str, request: Request) -> JSONResponse:
    body = await _json_body(request)
    try:
        doc = qa.set_enabled(doc_id, bool(body.get("enabled", True)))
    except FileNotFoundError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    hub.push_log(f"QA 文档{'已启用' if doc['enabled'] else '已停用'}：{doc['name']}")
    return JSONResponse({"ok": True, "doc": doc})


@app.post("/api/qa/{doc_id}/resummarize")
async def api_qa_resummarize(doc_id: str) -> JSONResponse:
    docs = {d["id"]: d for d in qa.list_docs()}
    doc = docs.get(doc_id)
    if not doc:
        return JSONResponse({"ok": False, "error": "文档不存在"}, status_code=404)
    spawn(_qa_summarize_task(doc_id, doc["name"]))
    return JSONResponse({"ok": True})


@app.post("/api/qa/{doc_id}/summary")
async def api_qa_update_summary(doc_id: str, request: Request) -> JSONResponse:
    """手工保存整理后的要点。改完立刻参与回答，不用重新提炼。"""
    body = await _json_body(request)
    try:
        doc = qa.update_summary(doc_id, str(body.get("summary") or ""))
    except FileNotFoundError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    hub.push_log(f"QA 要点已手动修改：{doc.get('name')}（{len(doc.get('summary') or '')} 字）")
    return JSONResponse({"ok": True, "doc": doc, "stats": qa.stats()})


@app.delete("/api/qa/{doc_id}")
async def api_qa_delete(doc_id: str) -> JSONResponse:
    try:
        qa.delete(doc_id)
    except FileNotFoundError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    hub.push_log(f"QA 文档已删除：{doc_id}")
    return JSONResponse({"ok": True})


# 音乐库接口
def _music_payload() -> dict[str, Any]:
    """列表页要的全部信息：曲目、统计、匹配规则。"""
    return {
        "tracks": music_mod.list_tracks(),
        "stats": music_mod.stats(),
        "rules": music_mod.describe_rules(),
        "state": hub.music_snapshot(),
        "limits": {
            "max_mb": int(float(cfg.get("music", "max_upload_mb", default=40) or 40)),
            "formats": music_mod.FORMAT_LABEL,
            "exts": list(music_mod.ALLOWED_EXTS),
        },
    }


@app.get("/api/music/list")
async def api_music_list() -> JSONResponse:
    return JSONResponse({"ok": True, **_music_payload()})


@app.post("/api/music/upload")
async def api_music_upload(request: Request) -> JSONResponse:
    """原始字节上传：文件名放 ?name=（前端 encodeURIComponent），正文是文件本身。

    和 QA 上传一样不用 multipart，省掉 python-multipart 依赖；
    解码校验放在线程里跑，避免几十 MB 的文件卡住事件循环。
    """
    raw_name = request.query_params.get("name") or "未命名.wav"
    # 上限与 music.save_upload 一致（music.max_upload_mb），先判后读
    limit = int(float(cfg.get("music", "max_upload_mb", default=40) or 40) * 1024 * 1024)
    data = await _read_body_limited(request, limit)
    if data is None:
        return JSONResponse(
            {"ok": False, "error": f"文件超过 {limit // 1024 // 1024}MB 上限"},
            status_code=413,
        )
    if not data:
        return JSONResponse({"ok": False, "error": "文件是空的"}, status_code=400)
    try:
        track = await asyncio.to_thread(music_mod.save_upload, raw_name, data)
    except music_mod.MusicError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        log.warning("音乐上传失败：%s", exc)
        return JSONResponse({"ok": False, "error": f"上传失败：{exc}"}, status_code=500)
    hub.push_log(
        f"音乐库已添加曲目：《{track['title']}》（{track['duration_text']} / {track['size_mb']} MB）"
    )
    hub.push_chat_event(f"音乐库新增《{track['title']}》")
    await hub.push_state()
    return JSONResponse({"ok": True, "track": track, **_music_payload()})


@app.delete("/api/music/track/{track_id}")
async def api_music_delete(track_id: str) -> JSONResponse:
    if hub.music and str(hub.music.get("id") or "") == track_id:
        await hub.stop_music("曲目被删除")
    try:
        track = music_mod.delete(track_id)
    except FileNotFoundError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    except music_mod.MusicError as exc:
        # 文件删不掉时不删索引，让用户知道是谁占着文件
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    hub.push_log(f"曲目已删除：《{track.get('title')}》")
    return JSONResponse({"ok": True, **_music_payload()})


@app.post("/api/music/track/{track_id}")
async def api_music_update(track_id: str, request: Request) -> JSONResponse:
    """改歌名 / 歌手——点歌匹配只看这两个字段。

    路径刻意带 /track/ 前缀：`/api/music/{track_id}` 会把 /api/music/play、
    /api/music/sing 这类固定路径也吃掉（FastAPI 按声明顺序匹配），
    结果点歌接口全被当成"改曲目"处理。
    """
    body = await _json_body(request)
    try:
        track = music_mod.update_track(track_id, {
            "title": body.get("title"),
            "artist": body.get("artist"),
        })
    except FileNotFoundError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    hub.push_log(f"曲目信息已更新：《{track['title']}》"
                 + (f" · {track['artist']}" if track.get("artist") else ""))
    return JSONResponse({"ok": True, "track": track, **_music_payload()})


@app.post("/api/music/play")
async def api_music_play(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        body = {}
    track_id = str(body.get("id") or "")
    if track_id:
        track = music_mod.get_track(track_id)
        if track is None:
            return JSONResponse({"ok": False, "error": "曲目不存在"}, status_code=404)
    else:
        track = music_mod.pick_default()
        if track is None:
            return JSONResponse({"ok": False, "error": "音乐库还是空的，先上传一首"})
    result = await hub.play_track(track, reason="界面试听")
    return JSONResponse({**result, "state": hub.music_snapshot()})


@app.post("/api/music/stop")
async def api_music_stop() -> JSONResponse:
    stopped = await hub.stop_music("界面停止")
    return JSONResponse({"ok": True, "stopped": stopped, "state": hub.music_snapshot()})


# 系统文件夹选择器
#   浏览器拿不到绝对路径，只能本机弹窗。Tk 放子进程里跑，避免和事件循环
#   互相卡住；选完只填输入框，真正切目录仍走 /api/music/dir。
_PICK_DIR_SCRIPT = r"""
import json
import os
import sys

# 高分屏适配必须赶在创建窗口之前：Tk 不声明 DPI 感知时，Windows 缩放
# （125%/150%）会把整个对话框按低分辨率渲染再拉伸，看着发糊。
# 只影响这个一次性子进程，主服务和别的窗口都不受牵连。
if sys.platform == "win32":
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

try:
    import tkinter
    from tkinter import filedialog
except Exception:
    print(json.dumps({"ok": False, "error": "no-gui"}))
    raise SystemExit(0)

start = sys.argv[1] if len(sys.argv) > 1 else ""
try:
    root = tkinter.Tk()
except Exception:
    # 没有图形会话（远程登录、服务账号）时别抛栈，交给上层给一句人话
    print(json.dumps({"ok": False, "error": "no-gui"}))
    raise SystemExit(0)
root.withdraw()
try:
    root.attributes("-topmost", True)
except Exception:
    pass
kwargs = {"title": "选择音乐存放文件夹", "mustexist": True}
if start and os.path.isdir(start):
    kwargs["initialdir"] = start
try:
    path = filedialog.askdirectory(**kwargs)
finally:
    try:
        root.destroy()
    except Exception:
        pass
print(json.dumps({"ok": True, "path": path or ""}, ensure_ascii=False))
"""

_PICK_DIR_LOCK = asyncio.Lock()
PICK_DIR_TIMEOUT = 300.0


@app.post("/api/music/pick-dir")
async def api_music_pick_dir() -> JSONResponse:
    """弹出系统文件夹选择窗口，回传绝对路径。

    取消时返回 ok=True + path=""：前端保持输入框原值，也不弹错误提示。
    窗口已经开着就 409，避免连点叠出好几个对话框。
    """
    if _PICK_DIR_LOCK.locked():
        return JSONResponse({"ok": False, "error": "选择窗口已经打开了"}, status_code=409)
    async with _PICK_DIR_LOCK:
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-X", "utf8", "-c", _PICK_DIR_SCRIPT,
                 music_mod.dir_display()],
                capture_output=True,
                timeout=PICK_DIR_TIMEOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            return JSONResponse({"ok": False, "error": "选择窗口超时，请重试"}, status_code=504)
        except OSError as exc:
            log.warning("打开文件夹选择器失败：%s", exc)
            return JSONResponse({"ok": False, "error": "无法打开文件夹选择窗口"}, status_code=500)

    lines = (proc.stdout or b"").decode("utf-8", "replace").strip().splitlines()
    try:
        data = json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError:
        data = {}
    if not data.get("ok"):
        log.warning("文件夹选择器不可用：%s",
                    (proc.stderr or b"")[-400:].decode("utf-8", "replace"))
        return JSONResponse(
            {"ok": False, "error": "当前环境无法打开文件夹选择窗口，请直接填写路径"},
            status_code=501,
        )
    return JSONResponse({"ok": True, "path": data.get("path") or ""})


@app.post("/api/music/dir")
async def api_music_dir(request: Request) -> JSONResponse:
    body = await _json_body(request)
    target = str(body.get("dir") or "")
    move = bool(body.get("move", True))
    try:
        result = await asyncio.to_thread(music_mod.set_dir, target, move)
    except music_mod.MusicError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    hub.push_log(f"音乐目录已切换：{result.get('dir_abs') or result['dir']}（移动 {result['moved']} 首曲目）")
    return JSONResponse({
        "ok": True,
        "moved": result["moved"],
        "tracks_moved": result["tracks"],
        **_music_payload(),
    })


@app.post("/api/music/scan")
async def api_music_scan() -> JSONResponse:
    try:
        result = await asyncio.to_thread(music_mod.scan)
    except music_mod.MusicError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    if result["added"]:
        hub.push_log(f"扫描导入 {len(result['added'])} 首曲目")
    else:
        hub.push_log("扫描完成：未发现新的音频文件")
    return JSONResponse({"ok": True, "added": result["added"],
                         "skipped": result["skipped"], **_music_payload()})


@app.post("/api/music/cache/clear")
async def api_music_cache_clear() -> JSONResponse:
    try:
        result = await asyncio.to_thread(music_mod.clear_cache)
    except music_mod.MusicError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    hub.push_log(f"解码缓存已清理（释放 {result['freed_mb']} MB）")
    return JSONResponse({"ok": True, "cleared": result, **_music_payload()})


@app.post("/api/music/sing")
async def api_music_sing(request: Request) -> JSONResponse:
    """点歌直调：把一句话按语音链路的同一套逻辑走一遍（不喊唤醒词）。

    body: {"text": "唱一首小星星"}   按点歌意图处理；听不出意图就返回原因
          {"force_sing": true, "query": "小星星"}  跳过曲库，让实时语音模型直接唱
    """
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        body = {}

    if body.get("force_sing"):
        if hub.robot is None:
            return JSONResponse({"ok": False, "error": "机器人未连接，先接入再试"})
        info = await hub._sing_with_model(str(body.get("query") or ""))
        return JSONResponse({"ok": True, **info, "state": hub.music_snapshot()})

    text = str(body.get("text") or "").strip()
    if not text:
        return JSONResponse({"ok": False, "error": "先说一句话，例如「唱一首小星星」"})
    # 先判意图再判在线：句子本身听不出点歌，和机器人有没有连上无关，
    # 先报"没听出点歌意图"才是用户想知道的
    intent = music_mod.detect_sing(text)
    if intent is None:
        return JSONResponse({
            "ok": False,
            "error": "这句话里没听出点歌意图，试试「唱一首小星星」或「来首歌」",
        })
    if hub.robot is None:
        return JSONResponse({"ok": False, "error": "机器人未连接，先接入再试"})
    info = await hub._handle_sing(intent)
    return JSONResponse({"ok": True, "intent": intent, **info,
                         "state": hub.music_snapshot()})


@app.get("/api/robots")
async def api_robots() -> JSONResponse:
    """同一网络里可用的机器人列表 + 当前选中的那台。

    列表来源：配置成连接本控制台的机器人（各自跑着 agent，连上来就能看见）。
    没配到这台电脑上的机器人不会出现在这里 —— 它也接不了这台电脑的语音。
    """
    return JSONResponse({"ok": True, **hub.robots_payload()})


@app.post("/api/robots/select")
async def api_robots_select(request: Request) -> JSONResponse:
    """切换当前连接机器人：断上一台、清语音会话、接新的一台。"""
    body = await _json_body(request)
    result = await hub.select_robot(str(body.get("key") or ""))
    return JSONResponse(result, status_code=200 if result.get("ok") else 400)


@app.post("/api/voice/start")
async def api_start() -> JSONResponse:
    return JSONResponse(await hub.enable())


@app.post("/api/voice/stop")
async def api_stop() -> JSONResponse:
    return JSONResponse(await hub.disable())


@app.post("/api/voice/toggle")
async def api_toggle() -> JSONResponse:
    if hub.enabled:
        return JSONResponse(await hub.disable())
    return JSONResponse(await hub.enable())


@app.post("/api/voice/hands-free")
async def api_hands_free(request: Request) -> JSONResponse:
    """免唤醒开关。

        打开时立刻建会话但不播欢迎语（免唤醒是"一直在对话"，每次都念反而吵）；
        关闭时会话结束，回到等唤醒词。
    """
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        body = {}
    on = bool(body.get("on"))
    cfg.update({"wake": {"hands_free": on}})
    hub._hf_retry_at = 0.0
    hub._hf_fails = 0
    steps: list[str] = []

    if on:
        hub.push_log("免唤醒模式已开启：无需唤醒词，保持连续对话")
        hub.push_chat_event("已开启免唤醒模式，直接说话就能对话")
        if hub.enabled and hub.robot is not None:
            if hub.session is None:
                if hub.state == "listening":
                    await hub.start_session(reason="开启免唤醒")
                steps.append("正在建立会话")
            else:
                steps.append("会话已在线")
        elif not hub.enabled:
            steps.append("语音未开启，点「开启实时语音」后直接进对话")
        else:
            steps.append("机器人未连接")
    else:
        hub.push_log("免唤醒模式已关闭：恢复唤醒词唤醒")
        hub.push_chat_event("已关闭免唤醒，请用唤醒词唤醒小纤")
        if hub.session is not None:
            await hub.end_session("关闭免唤醒")
            steps.append("会话已结束，等待唤醒词")
        else:
            steps.append("等待唤醒词")

    await hub.push_state()
    return JSONResponse({
        "ok": True,
        "hands_free": on,
        "steps": steps,
        "state": hub.snapshot(),
        "config": public_config(),
    })


@app.post("/api/interrupt")
async def api_interrupt() -> JSONResponse:
    if hub.session is not None:
        with contextlib.suppress(Exception):
            await hub.session.interrupt()
    await hub.send_robot({"type": "flush"})
    return JSONResponse({"ok": True})


@app.post("/api/test")
async def api_test(request: Request) -> JSONResponse:
    body = await _json_body(request)
    provider_id = body.get("provider") or cfg.get("models", "active", default="doubao")
    overrides = body.get("model") or {}
    model_cfg = dict(cfg.get("models", provider_id, default={}) or {})
    for key, value in overrides.items():
        if value not in (None, "") and "••" not in str(value):
            model_cfg[key] = value
    if not model_cfg.get("api_key"):
        return JSONResponse({"ok": False, "error": "未填写 API Key"})

    events: list[str] = []

    async def collector(event: dict[str, Any]) -> None:
        if event.get("type") == "error":
            events.append(str(event.get("message")))

    started = time.monotonic()
    session: Any = None
    try:
        session = build_session(provider_id, model_cfg, collector)
        await asyncio.wait_for(session.connect(), timeout=35)
        elapsed = int((time.monotonic() - started) * 1000)
        # 文案统一，不再按模型加专属后缀（原来豆包会带「Seeduplex 全双工通道」）
        detail = "会话已建立，服务端确认正常"
        hub.push_log(f"{provider_id} 连接测试成功：{elapsed} ms")
        return JSONResponse({"ok": True, "ms": elapsed, "detail": detail})
    except Exception as exc:  # noqa: BLE001
        elapsed = int((time.monotonic() - started) * 1000)
        message = str(exc) or exc.__class__.__name__
        hub.push_log(f"{provider_id} 连接测试失败：{message}", "error")
        return JSONResponse({"ok": False, "ms": elapsed, "error": message})
    finally:
        # 失败路径也要关会话：connect() 里发 session_event 抛错时，
        # 只在成功分支 close 会把底层 ws 漏掉。
        if session is not None:
            with contextlib.suppress(Exception):
                await session.close()


@app.post("/api/wake/test")
async def api_wake_test(request: Request) -> JSONResponse:
    """保存唤醒词配置并立刻生效（编译进本地 KWS 引擎），返回加载状态。

    之前这个接口只做"临时验证"，用户在界面里改了词不点保存配置就不会生效，
    刷新页面又回到旧词——现在点一次按钮即保存 + 编译 + 应用。
    """
    body = await _json_body(request)
    words = body.get("words") or cfg.get("wake", "words", default=[])
    if isinstance(words, str):
        words = [w.strip() for w in words.replace("，", ",").split(",") if w.strip()]
    words = [w.strip() for w in (words or []) if w and w.strip()]
    # 开关由词表决定（界面上的总开关已并入「免唤醒」），阈值夹到 0.05~0.5
    wake_patch = _clean_wake({
        "words": words,
        "threshold": body.get("threshold", cfg.get("wake", "threshold", default=0.1)),
    })
    words = wake_patch["words"]
    threshold = float(wake_patch["threshold"])
    enabled = bool(wake_patch["enabled"])
    score = float(body.get("score", cfg.get("wake", "score", default=1.5)))

    cfg.update({
        "wake": {
            "enabled": enabled,
            "words": words,
            "threshold": threshold,
            "score": score,
        }
    })
    hub.wake.reload(words=words, threshold=threshold, score=score)
    ok = hub.wake.ensure_loaded()
    await hub.push_state()
    return JSONResponse({
        "ok": ok,
        "saved": True,
        "words": hub.wake.loaded_words,
        "error": hub.wake.error,
        "detail": "唤醒词已保存并生效，可直接说话测试" if ok else "",
    })


@app.post("/api/greeting/synth")
async def api_greeting_synth(request: Request) -> JSONResponse:
    """用当前模型与音色重新合成欢迎语（约 10~20 秒），缓存后每次唤醒即刻播放。"""
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        body = {}
    text = str(body.get("text") or "").strip() or str(
        cfg.get("session", "greeting_text", default="") or ""
    ).strip()
    if not text:
        return JSONResponse({"ok": False, "saved": False, "error": "欢迎语文本为空"})

    provider_id = cfg.get("models", "active", default="doubao")
    model_cfg = dict(cfg.get("models", provider_id, default={}) or {})

    # 先保存设置，合成失败时仍能保留现场输入。
    session_patch: dict[str, Any] = {"greeting_text": text}
    if isinstance(body.get("enabled"), bool):
        session_patch["greeting_enabled"] = body["enabled"]
    cfg.update({"session": session_patch})

    if not model_cfg.get("api_key"):
        return JSONResponse(
            {"ok": False, "saved": True,
             "error": f"{provider_id} 未配置 API Key，欢迎语已保存但没生成"}
        )

    started = time.monotonic()
    try:
        meta = await greeting_mod.synth_greeting(provider_id, model_cfg, text)
    except Exception as exc:  # noqa: BLE001
        hub.push_log(f"欢迎语合成失败：{exc}", "error")
        return JSONResponse({"ok": False, "saved": True, "error": str(exc)})
    if meta.get("discarded"):
        # 合成期间模型/音色被切走了，结果已丢弃，不能报成功
        hub.push_log("欢迎语合成期间模型或音色被切换，本次结果已丢弃", "warn")
        return JSONResponse({
            "ok": False,
            "saved": True,
            "error": "合成期间模型或音色被切换，本次结果已丢弃，请重试",
            "meta": meta,
        })
    hub.greeting_pcm = None     # 让下次唤醒重新从磁盘加载
    elapsed = int((time.monotonic() - started) * 1000)
    hub.push_log(f"欢迎语已重新生成（{meta['duration_s']}s / {elapsed} ms）")
    return JSONResponse({"ok": True, "saved": True, "meta": meta})


@app.post("/api/face")
async def api_face(request: Request) -> JSONResponse:
    body = await _json_body(request)
    name = str(body.get("name", "")).strip()
    if name not in FACE_WHITELIST:
        return JSONResponse({"ok": False, "error": "不在允许的表情白名单内"})
    if hub.robot is None:
        return JSONResponse({"ok": False, "error": "机器人未连接"})
    await hub.send_robot({"type": "face", "name": name})
    return JSONResponse({"ok": True})


@app.post("/api/tunnel/start")
async def api_tunnel_start() -> JSONResponse:
    result = await hub.tunnel.start(int(cfg.get("server", "port", default=8770)))
    await hub.push_state()
    return JSONResponse(result)


@app.post("/api/tunnel/stop")
async def api_tunnel_stop() -> JSONResponse:
    """收掉跨网隧道。was_running 告诉调用方刚才是否真的有隧道在跑，
    启动器「停止并退出」据此决定退出提示里要不要提隧道。"""
    was_running = bool(hub.tunnel.running or hub.tunnel.public_url)
    await hub.tunnel.stop()
    await hub.push_state()
    return JSONResponse({"ok": True, "was_running": was_running})


@app.get("/api/robot/url")
async def api_robot_url(request: Request) -> JSONResponse:
    """返回局域网与公网地址、所选连接模式和令牌掩码。"""
    link = link_resolve()
    token = current_token()
    return JSONResponse({
        "lan": link["urls"]["lan"],
        "public": link["urls"]["public"],
        "url": link["url"],
        "mode": link["mode"],
        "configured": link["configured"],
        "auto": link["auto"],
        "error": link["error"],
        "token_set": bool(token),
        "token_masked": _mask_token(token),
    })


@app.get("/api/robot/install")
async def api_robot_install() -> JSONResponse:
    """供已上传机器人程序的现场终端生成安装命令。"""
    link = link_resolve()
    server = link["url"]
    if not server:
        return JSONResponse(
            {"ok": False, "error": link["error"] or "没有可用的连接地址"},
            status_code=400,
        )
    hosts_ip = link_sync_lan_ip(link)
    install = f"bash ~/voice_link/install.sh {shlex.quote(server)}"
    if link["mode"] == "public" and server.startswith("wss://"):
        install = "ELF3_PUBLIC_WSS=1 " + install
    if hosts_ip:
        try:
            ca = robotpair.local_ca_pem()
        except robotpair.RobotError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        # 与 SFTP 接入使用相同的待验证证书，脚本校验成功后再替换旧根证书。
        token = shlex.quote(current_token())
        command = (
            'mkdir -p ~/voice_link && (umask 077 && ca=$(mktemp ~/voice_link/.root.XXXXXX) && '
            """trap 'rm -f -- "$ca" "${token_file:-}"' EXIT && """
            'token_file=$(mktemp ~/voice_link/.token.XXXXXX) && '
            f"""printf '%s' {token} > "$token_file" && printf '%s' {shlex.quote(ca)} > "$ca" && """
            f'ELF3_LAN_CA="$ca" ELF3_LAN_TOKEN="$token_file" {install} --ip {shlex.quote(hosts_ip)})'
        )
    else:
        command = (
            "mkdir -p ~/voice_link && "
            f"printf '%s' {shlex.quote(current_token())} > ~/voice_link/token && chmod 600 ~/voice_link/token && "
            + install
        )
    return JSONResponse({"ok": True, "command": command, "server": server, "mode": link["mode"]})


_link_lock = asyncio.Lock()


@app.post("/api/robot/pair")
async def api_robot_pair(request: Request) -> JSONResponse:
    return await _connect_robot(request, provision=False)


@app.post("/api/robot/provision")
async def api_robot_provision(request: Request) -> JSONResponse:
    return await _connect_robot(request, provision=True)


async def _connect_robot(request: Request, *, provision: bool) -> JSONResponse:
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        body = {}
    if not isinstance(body, dict):
        body = {}
    user, host, problem = robotpair.parse_login(str(body.get("login") or ""))
    if problem:
        return JSONResponse({"ok": False, "error": problem}, status_code=400)
    if provision and not robotpair.serial_from_host(host):
        return JSONResponse({
            "ok": False, "error": "登录名里没有机器人编号，无法确定动作话题",
            "hint": "写成 用户名@elf3-<编号>.local，编号就是机器人机身号。",
        }, status_code=400)
    port = body.get("port", cfg.get("robot", "ssh_port", default=22))
    problem = robotpair.validate(host, port, user)
    if problem:
        return JSONResponse({"ok": False, "error": problem}, status_code=400)
    password = str(body.get("password") or "") or _ssh_password()
    if not password:
        return JSONResponse({
            "ok": False, "error": "还没填 SSH 密码",
            "hint": "填一次就行，勾选「记住」下次不用再输。",
        }, status_code=400)
    if _link_lock.locked():
        action = "配置" if provision else "接入"
        return JSONResponse({"ok": False, "error": f"上一次{action}尚未结束，请稍后再试"},
                            status_code=429)

    async with _link_lock:
        # 换机器人时先按新目标选网卡，成功后才一起保存主机名和 SSH 指纹。
        pc_ip = lan_ip(force=True, robot_host=host)
        was_manual = link_lan_manual()
        cfg.update({"link": {"lan": {"pc_ip": "", "port": 0}}})
        if was_manual:
            hub.push_log("连接地址已复位为自动探测（原手工地址不再生效）")
        link = link_resolve(pc_ip=pc_ip)
        if not link["url"]:
            return JSONResponse({
                "ok": False, "error": link["error"] or "还没有可用的连接地址",
                "hint": "先在「接入方式与连接地址」里选好接入方式并确认本机地址。",
            }, status_code=400)
        hosts_ip = link_sync_lan_ip(link)
        tls_error = await _robot_tls_error(link["url"], hosts_ip)
        if tls_error:
            return JSONResponse({"ok": False, "error": tls_error}, status_code=409)

        old_host = str(cfg.get("robot", "host", default="") or "").strip()
        expected = str(cfg.get("robot", "ssh_fingerprint", default="") or "")
        if provision and host.lower() != old_host.lower():
            expected = ""
        res = await asyncio.to_thread(
            robotpair.provision if provision else robotpair.pair,
            host=host, port=int(port), user=user, password=password,
            ws_url=link["url"], token=current_token(),
            expected_fingerprint=expected, lan_ip=hosts_ip,
        )
        if res.get("ok"):
            remember = body.get("remember") is True
            cfg.update({"robot": {
                "host": host, "ssh_user": user, "ssh_port": int(port),
                "ssh_fingerprint": res.get("fingerprint") or expected,
                "ssh_remember": remember, "ssh_password": password if remember else "",
            }})
            _SSH_RUNTIME.update(login=f"{user}@{host}", password="" if remember else password)
            if provision:
                hub.push_log(f"新机器人配置完成：{user}@{host}（编号 {res.get('serial')}，"
                             f"动作话题 {res.get('gateway')}，地址与访问令牌已写入）")
            else:
                hub.push_log(f"一键接入完成：{user}@{host}，地址与访问令牌已写入"
                             + ("，机器人已连接到控制台" if res.get("connected") else ""))
        else:
            action = "新机器人配置" if provision else "一键接入"
            hub.push_log(f"{action}失败：{res.get('error') or '未知原因'}", "warn")

    await hub.push_state()
    return JSONResponse(res)


# 未勾选记住时只在进程内保存。login 为 None 表示尚未输入，空串表示已清空。
_SSH_RUNTIME: dict[str, Any] = {"login": None, "password": ""}


def _ssh_login() -> str:
    """登录名优先取本次输入，仅在勾选记住时回填磁盘值。"""
    value = _SSH_RUNTIME.get("login")
    if value is not None:
        return str(value)
    if not _ssh_remember():
        return ""
    host = str(cfg.get("robot", "host", default="") or "").strip()
    if not host:
        return ""
    user = str(cfg.get("robot", "ssh_user", default="bxi") or "bxi")
    return f"{user}@{host}"


def _ssh_password() -> str:
    """真正去连机器人时用的密码：先看本进程暂存，再看本机配置。"""
    runtime = str(_SSH_RUNTIME.get("password") or "")
    if runtime:
        return runtime
    return str(cfg.get("robot", "ssh_password", default="") or "") if _ssh_remember() else ""


def _ssh_remember() -> bool:
    return cfg.get("robot", "ssh_remember", default=False) is True


def _robot_ssh() -> dict[str, Any]:
    """密码优先取本次输入，供本进程下次同步复用。"""
    return {
        "host": str(cfg.get("robot", "host", default="") or "").strip(),
        "port": int(cfg.get("robot", "ssh_port", default=22) or 22),
        "user": str(cfg.get("robot", "ssh_user", default="bxi") or "bxi"),
        "password": _ssh_password(),
        "fingerprint": str(cfg.get("robot", "ssh_fingerprint", default="") or ""),
    }


@app.get("/api/link")
async def api_link() -> JSONResponse:
    """连接方式的完整状态：两条候选地址 + 当前生效 + SSH 登录信息。"""
    link = link_resolve()
    ssh = _robot_ssh()
    lan_conf = link_lan_conf()
    return JSONResponse({
        "ok": True,
        "mode": link["configured"],
        "effective": link["mode"],
        "auto": link["auto"],
        "url": link["url"],
        "error": link["error"],
        "urls": link["urls"],
        "pc_lan_ip": link["pc_lan_ip"],
        "lan_manual": link["lan_manual"],
        "port": link["port"],
        "server_port": int(cfg.get("server", "port", default=8770)),
        "lan": {
            "pc_ip": str(lan_conf.get("pc_ip") or ""),
            "port": int(lan_conf.get("port") or 0),
            "robot_ip": ssh["host"],
            "login": _ssh_login(),
            "ssh_user": ssh["user"],
            "ssh_port": ssh["port"],
            "ssh_password_set": bool(ssh["password"]),
            # 登录后的 SSH 设置页回填密码，广播快照不包含此字段。
            "ssh_password": ssh["password"],
            "ssh_remember": _ssh_remember(),
        },
        "versions": {"console": CONSOLE_VERSION},
    })


@app.post("/api/link/mode")
async def api_link_mode(request: Request) -> JSONResponse:
    """切换连接方式（局域网 / 公网）。

    跨网隧道跟着模式走，界面上没有独立的隧道开关：
    * 切公网且当前没有公网地址时，自动启动隧道；起不来就拒绝切换，
      免得把一条正在工作的链路切成一条通不了的链路；
    * 切局域网时自动收掉隧道（只有公网模式下才可能有隧道在跑）。
    """
    body = await _json_body(request)
    mode, problem = netlink.clean_mode(body.get("mode"))
    if problem:
        return JSONResponse({"ok": False, "error": problem}, status_code=400)

    tunnel_info: dict[str, Any] = {}
    if mode == "public":
        link = link_resolve()
        if not link["urls"]["public"]:
            started = await hub.tunnel.start(int(cfg.get("server", "port", default=8770)))
            link = link_resolve()
            if not link["urls"]["public"]:
                reason = str(started.get("error") or "隧道启动超时")
                hub.push_log(f"跨网隧道启动失败：{reason}")
                return JSONResponse({
                    "ok": False,
                    "error": "跨网隧道没有建立起来，连接方式保持不变",
                    "hint": str(started.get("hint") or "请检查本机网络后重试。"),
                    "tunnel": {"action": "start", "ok": False, "error": reason},
                }, status_code=409)
            tunnel_info = {"action": "start", "ok": True, "url": hub.tunnel.public_url}

    if mode == "lan":
        was_running = bool(hub.tunnel.running or hub.tunnel.public_url)
        await hub.tunnel.stop()
        if was_running:
            hub.push_log("已切换到局域网，跨网隧道同步关闭")
        tunnel_info = {"action": "stop", "ok": True, "was_running": was_running}

    cfg.update({"link": {"mode": mode}})
    link = link_resolve()
    label = netlink.MODE_LABELS.get(mode, mode)
    hub.push_log(f"接入方式已切换：{label}（机器人连接 {link['url'] or '—'}）")

    # sync=false 允许现场先保存连接方式，稍后再重启机器人服务。
    result: dict[str, Any] = {"ok": True, "mode": mode, "link": link, "tunnel": tunnel_info}
    if body.get("sync", True) and link["url"]:
        result |= await _sync_robot_server(link["url"], lan_ip=link_sync_lan_ip(link))
        sync = result.get("sync") or {}
        if not sync.get("ok"):
            result["warning"] = f"配置已切换，但同步到机器人失败：{sync.get('error') or '未知原因'}"
            if mode == "public":
                # 跨网时 SSH 可能暂时不可达，等机器人回到局域网再补同步。
                hub._tunnel_pending_sync = True
        else:
            hub._tunnel_pending_sync = False
    await hub.push_state()
    return JSONResponse(result)


@app.post("/api/link/lan")
async def api_link_lan(request: Request) -> JSONResponse:
    """保存局域网地址，可选顺手同步到机器人。

        登录名写回 robot.host / robot.ssh_user；密码留空表示沿用已存的；
        电脑端 IP 恒为自动探测，端口跟随主服务。sync=true 时复用 SSH 改
        机器人端 VOICE_SERVER 并重启服务。
    """
    body = await _json_body(request)
    pc_ip, problem = netlink.clean_ip(body.get("pc_ip"), allow_empty=True)
    if problem:
        return JSONResponse({"ok": False, "error": f"电脑端地址：{problem}"}, status_code=400)

    raw_port = body.get("port", 0)
    port = 0
    if str(raw_port).strip() not in ("", "0", "None"):
        port, problem = netlink.valid_port(raw_port)
        if problem:
            return JSONResponse({"ok": False, "error": f"端口：{problem}"}, status_code=400)

    old_host = str(cfg.get("robot", "host", default="") or "").strip()
    old_user = str(cfg.get("robot", "ssh_user", default="bxi") or "bxi")

    login = str(body.get("login") or "").strip()
    robot_ip = str(body.get("robot_ip") or "").strip()
    user, host = "", ""
    if login:
        user, host, problem = robotpair.parse_login(login)
        if problem:
            return JSONResponse({
                "ok": False, "saved": False, "error": f"登录名：{problem}",
                "hint": "格式是「用户名@机器人地址」，主机名可填写 elf3-<机身编号>.local。",
            }, status_code=400)
    elif robot_ip:
        problem = robotpair.validate_host(robot_ip)
        if problem:
            return JSONResponse({"ok": False, "saved": False, "error": f"机器人地址：{problem}"},
                                status_code=400)
        host, user = robot_ip, old_user

    patch: dict[str, Any] = {"link": {"lan": {"pc_ip": pc_ip, "port": port}}}
    robot_patch: dict[str, Any] = {}
    if host:
        if host != old_host:
            robot_patch["host"] = host
            # 指纹对应 SSH 主机，换设备时重新配对。
            robot_patch["ssh_fingerprint"] = ""
        if user:
            robot_patch["ssh_user"] = user
    password = str(body.get("password") or "")
    remember = body.get("remember") is True
    robot_patch["ssh_remember"] = remember
    if password:
        if remember:
            robot_patch["ssh_password"] = password
        else:
            robot_patch["ssh_password"] = ""
            _SSH_RUNTIME["password"] = password
    if host:
        _SSH_RUNTIME["login"] = f"{user or old_user}@{host}"
    if robot_patch:
        patch["robot"] = robot_patch
    cfg.update(patch)
    lan_ip(force=True)
    if host and host != old_host:
        hub.push_log(f"机器人地址已改为 {user or old_user}@{host}（来自局域网地址）")
    link = link_resolve()
    hub.push_log(
        f"局域网地址已保存：电脑端 {link['pc_lan_ip']}，机器人端 "
        f"{f'{user}@{host}' if host else _robot_ssh()['host'] or '未设置'}"
    )

    ssh = _robot_ssh()
    result: dict[str, Any] = {
        "ok": True, "saved": True, "link": link,
        "lan": {
            "pc_ip": pc_ip, "port": port,
            "login": _ssh_login(),
            "robot_ip": ssh["host"],
            "ssh_password_set": bool(ssh["password"]),
        },
    }
    # 保留现场端口转发配置，提醒确认映射关系。
    if port and port != int(cfg.get("server", "port", default=8770)):
        result["warning"] = (
            f"控制台实际监听 {cfg.get('server', 'port', default=8770)}，"
            f"你填的 {port} 只有在做了端口转发时才对"
        )
    if body.get("sync"):
        result |= await _sync_robot_server(link["url"], lan_ip=link_sync_lan_ip(link))
        result["ok"] = bool(result.get("sync", {}).get("ok"))
    await hub.push_state()
    return JSONResponse(result)


def _ssh_check_once(*, host: str, port: int, user: str, password: str,
                    expected_fingerprint: str) -> dict[str, Any]:
    """在线程池内验证 SSH 凭据并返回本次握手指纹。"""
    with robotpair.session(
        host, port=port, user=user, password=password,
        expected_fingerprint=expected_fingerprint, timeout=8.0,
    ) as (client, seen):
        code, out, err = robotpair._run(client, "echo ok", timeout=10.0)
        if code != 0 or out.strip() != "ok":
            return {
                "ok": False,
                "error": "SSH 能登录，但远端命令没有正常返回",
                "hint": robotpair._brief(err or out, 200),
            }
        return {"ok": True, "fingerprint": seen}


async def _ssh_verify(body: dict[str, Any]) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """同一主机沿用已保存指纹，切换主机时重新核对。"""
    login = str(body.get("login") or "").strip()
    password = str(body.get("password") or "")
    ssh = _robot_ssh()
    old_host, old_user, old_fp = ssh["host"], ssh["user"], ssh["fingerprint"]

    if login:
        user, host, problem = robotpair.parse_login(login)
        if problem:
            return None, JSONResponse({
                "ok": False, "error": f"登录名：{problem}",
                "hint": "格式是「用户名@机器人地址」，主机名可填写 elf3-<机身编号>.local。",
            }, status_code=400)
    else:
        user, host = old_user, old_host
    if not host:
        return None, JSONResponse({
            "ok": False, "error": "请先填写 SSH 登录名",
            "hint": "格式是「用户名@机器人地址」，主机名可填写 elf3-<机身编号>.local。",
        }, status_code=400)

    pwd = password or ssh["password"]
    if not pwd:
        return None, JSONResponse({
            "ok": False, "error": "请先填写 SSH 密码",
            "hint": "密码只保存在本机，不会写入日志。",
        }, status_code=400)

    expected_fp = old_fp if host == old_host else ""
    async with _link_lock:
        try:
            res = await asyncio.to_thread(
                _ssh_check_once, host=host, port=ssh["port"], user=user,
                password=pwd, expected_fingerprint=expected_fp,
            )
        except robotpair.RobotError as exc:
            hub.push_log(f"SSH 连接失败：{user}@{host} · {exc}", "warn")
            return None, JSONResponse({"ok": False, "error": str(exc), "hint": exc.hint})
        except Exception as exc:  # noqa: BLE001
            hub.push_log(f"SSH 连接异常：{user}@{host} · {exc}", "warn")
            return None, JSONResponse({"ok": False, "error": str(exc)[:160]})

    if not res.get("ok"):
        hub.push_log(
            f"SSH 连接失败：{user}@{host} · {res.get('error') or '远端命令执行失败'}", "warn"
        )
        return None, JSONResponse({"ok": False, **res})

    return {
        "user": user,
        "host": host,
        "password": pwd,
        "fingerprint": str(res.get("fingerprint") or ""),
        "old_host": old_host,
        "old_user": old_user,
        "old_fp": old_fp,
    }, None


async def _ssh_save_impl(body: dict[str, Any], *, remember: bool | None = None) -> JSONResponse:
    """验证成功才替换原凭据，未勾选记住时仅在进程内保留。"""
    ctx, err = await _ssh_verify(body)
    if err is not None:
        return err
    if remember is None:
        remember = body.get("remember") is True

    login = f"{ctx['user']}@{ctx['host']}"
    patch: dict[str, Any] = {
        "host": ctx["host"],
        "ssh_user": ctx["user"],
        "ssh_remember": remember,
    }
    if ctx["host"] != ctx["old_host"]:
        patch["ssh_fingerprint"] = ctx["fingerprint"]
    elif ctx["fingerprint"] and ctx["fingerprint"] != ctx["old_fp"]:
        patch["ssh_fingerprint"] = ctx["fingerprint"]
    if remember:
        patch["ssh_password"] = ctx["password"]
        _SSH_RUNTIME.update({"login": login, "password": ""})
    else:
        patch["ssh_password"] = ""          # 不记住就不落盘
        _SSH_RUNTIME.update({"login": login, "password": ctx["password"]})
    cfg.update({"robot": patch})
    if ctx["host"] != ctx["old_host"]:
        lan_ip(force=True)                  # 换了机器人，本机该走哪块网卡要重算

    hub.push_log(
        f"SSH 连接成功：{login}，信息已保存（{'已记住密码' if remember else '仅本次运行有效'}）"
    )
    await hub.push_state()
    return JSONResponse({
        "ok": True,
        "login": login,
        "host": ctx["host"],
        "user": ctx["user"],
        "remember": remember,
        "saved": True,
        "ssh_password_set": True,
        "fingerprint_set": bool(ctx["fingerprint"]),
    })


@app.post("/api/link/ssh/save")
async def api_link_ssh_save(request: Request) -> JSONResponse:
    """保存 SSH 信息：先真实登录一次机器人验通，再按「记住」决定落盘还是留内存。"""
    body = await _json_body(request)
    return await _ssh_save_impl(body)


@app.post("/api/link/ssh/test")
async def api_link_ssh_test(request: Request) -> JSONResponse:
    """测试 SSH 连接：只验连通性，不写配置、不建立常驻连接。"""
    body = await _json_body(request)
    ctx, err = await _ssh_verify(body)
    if err is not None:
        return err
    return JSONResponse({
        "ok": True,
        "login": f"{ctx['user']}@{ctx['host']}",
        "host": ctx["host"],
        "user": ctx["user"],
        "fingerprint_set": bool(ctx["fingerprint"]),
    })


@app.post("/api/link/ssh/clear")
async def api_link_ssh_clear() -> JSONResponse:
    """清空 SSH 登录名和密码：内存与配置一起清，机器人地址保留。"""
    _SSH_RUNTIME.update({"login": "", "password": ""})
    cfg.update({"robot": {"ssh_password": "", "ssh_remember": False}})
    hub.push_log("SSH 登录信息已清空，机器人地址已保留")
    await hub.push_state()
    return JSONResponse({"ok": True, "saved": True})


@app.post("/api/link/ssh/check")
async def api_link_ssh_check(request: Request) -> JSONResponse:
    """「确认连接」接口，留给脚本调用；等价于保存并记住。"""
    body = await _json_body(request)
    return await _ssh_save_impl(body, remember=True)


async def _sync_robot_server(url: str, lan_ip: str = "") -> dict[str, Any]:
    """局域网 TLS 下需要同步电脑 IP，以便机器人解析证书中的主机名。"""
    ssh = _robot_ssh()
    if not url:
        return {"sync": {"ok": False, "error": "当前链路没有可用地址，请先修复地址再同步"}}
    if not ssh["password"]:
        return {"sync": {"ok": False, "error": "尚未保存 SSH 密码",
                         "hint": "请在「机器人 SSH 配置」中填写密码并保存。"}}
    if _link_lock.locked():
        return {"sync": {"ok": False, "error": "上一次同步尚未结束，请稍后再试"}}
    async with _link_lock:
        tls_error = await _robot_tls_error(url, lan_ip)
        if tls_error:
            return {"sync": {"ok": False, "error": tls_error}}
        res = await asyncio.to_thread(
            robotpair.set_server,
            host=ssh["host"], port=ssh["port"], user=ssh["user"],
            password=ssh["password"], ws_url=url,
            expected_fingerprint=ssh["fingerprint"],
            lan_ip=lan_ip,
        )
    if res.get("ok"):
        hub.push_log(f"机器人端地址已同步：{url}")
    else:
        hub.push_log(f"同步机器人地址失败：{res.get('error') or '未知原因'}", "warn")
    return {"sync": res}


@app.post("/api/link/sync")
async def api_link_sync() -> JSONResponse:
    """把当前生效的连接地址同步到机器人端。"""
    link = link_resolve()
    result = await _sync_robot_server(link["url"], lan_ip=link_sync_lan_ip(link))
    await hub.push_state()
    sync = result.get("sync") or {}
    return JSONResponse({"ok": bool(sync.get("ok")), **result})


LAN_IP_CACHE_SECONDS = 30
_LAN_CACHE: dict[str, Any] = {"host": "", "ip": "", "ts": 0.0}


def lan_ip(force: bool = False, *, robot_host: str | None = None) -> str:
    """优先探测通往机器人的路由，缓存结果供状态推送复用。"""
    now = time.monotonic()
    if robot_host is None:
        robot_host = str(cfg.get("robot", "host", default="") or "").strip()
    if (not force and _LAN_CACHE["host"] == robot_host and _LAN_CACHE["ip"]
            and now - _LAN_CACHE["ts"] < LAN_IP_CACHE_SECONDS):
        return str(_LAN_CACHE["ip"])

    ip = netlink.detect_pc_ip(robot_host) or "127.0.0.1"
    _LAN_CACHE.update(host=robot_host, ip=ip, ts=now)
    return ip




def link_conf() -> dict[str, Any]:
    return cfg.get("link", default={}) or {}


def link_lan_conf() -> dict[str, Any]:
    return link_conf().get("lan") or {}


def link_lan_host() -> str:
    """手填地址优先，避免换网后自动探测结果与机器人配置不符。"""
    manual = str(link_lan_conf().get("pc_ip") or "").strip()
    return manual or lan_ip()


def link_lan_manual() -> bool:
    return bool(str(link_lan_conf().get("pc_ip") or "").strip())


def link_port() -> int:
    """控制台监听端口：link.lan.port 优先（0 = 跟随 server.port）。"""
    try:
        port = int(link_lan_conf().get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    return port or int(cfg.get("server", "port", default=8770))


def link_urls(pc_ip: str | None = None) -> dict[str, str]:
    """局域网 TLS 使用证书上的主机名，公网地址来自当前隧道。"""
    port = link_port()
    return {
        "lan": netlink.lan_url(pc_ip if pc_ip is not None else link_lan_host(), port, link_lan_conf()),
        "public": ws_url(hub.tunnel.public_url),
    }


def link_resolve(*, pc_ip: str | None = None) -> dict[str, Any]:
    """按当前 mode 选出机器人要连的地址（含失败原因）。"""
    mode = str(link_conf().get("mode") or "")
    if pc_ip is None:
        pc_ip = link_lan_host()
    urls = link_urls(pc_ip)
    result = netlink.resolve(
        mode,
        lan_url=urls["lan"],
        public_url=urls["public"],
    )
    result["urls"] = urls
    result["configured"] = result["mode"]
    result["pc_lan_ip"] = pc_ip
    # 手工指定的专网地址仍可用；自动选网卡失败时不能把回环地址写入机器人。
    if (result["mode"] == "lan" and result["url"].startswith("wss://")
            and (netlink.valid_ipv4(pc_ip) or ipaddress.IPv4Address(pc_ip).is_loopback)):
        result["url"] = ""
        result["error"] = "没有可供机器人回连的局域网 IPv4 地址，请检查电脑与机器人的网络连接。"
    result["lan_manual"] = link_lan_manual()
    result["port"] = link_port()
    return result


def link_sync_lan_ip(link: dict[str, Any]) -> str:
    if link["mode"] == "lan" and link["url"].startswith("wss://"):
        return link["pc_lan_ip"]
    return ""


async def _robot_tls_error(url: str, hosts_ip: str) -> str:
    if not hosts_ip:
        return ""
    try:
        endpoint = urlsplit(url)
        if not endpoint.hostname or not endpoint.port:
            raise ValueError("局域网 WSS 地址缺少主机名或端口")
        await asyncio.to_thread(tlsinfo.verified_peer, endpoint.hostname, endpoint.port)
    except (OSError, ValueError) as exc:
        return f"无法验证控制台的局域网加密连接，请检查启动器里的加密服务：{exc}"
    return ""


def _link_snapshot() -> dict[str, Any]:
    """界面状态推送复用证书摘要缓存。"""
    res = link_resolve()
    tls_on, tls_name, tls_port = netlink.lan_tls_conf(link_lan_conf())
    return {
        "mode": res["mode"],
        "configured": res["configured"],
        "auto": res["auto"],
        "url": res["url"],
        "error": res["error"],
        "lan_url": res["urls"]["lan"],
        "public_url": res["urls"]["public"],
        "pc_lan_ip": res["pc_lan_ip"],
        "lan_manual": res["lan_manual"],
        "port": res["port"],
        "tls": tlsinfo.summary(enabled=tls_on, name=tls_name, tls_port=tls_port),
    }


def robot_token(ws: WebSocket) -> str:
    """机器人使用 Authorization Bearer 认证，令牌不会进入 URL。"""
    header = ws.headers.get("authorization") or ""
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return ""


@app.websocket("/robot")
async def ws_robot(ws: WebSocket) -> None:
    if not token_matches(robot_token(ws)):
        log.warning("拒绝了一个未通过鉴权的机器人连接")
        await ws.close(code=4003)
        return
    await ws.accept()
    # 连上来先登记，不等于是当前机器人：它的 hello 报上主机名之后才定身份
    ip = ws.client.host if ws.client else ""
    await hub.attach_robot(ws, ip)
    try:
        await hub._robot_loop(ws)
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001
        log.warning("机器人通道异常：%s", exc)
    finally:
        # 按 ws 找登记项：同一台机器人重连时旧连接的收尾不能误删新连接
        await hub.detach_robot(ws)


@app.websocket("/ws/console")
async def ws_console(ws: WebSocket) -> None:
    # 浏览器 WebSocket 会自动带上同源的会话 Cookie，不需要把令牌塞进 URL
    if not session_ok(ws.cookies.get(SESSION_COOKIE)):
        await ws.close(code=4003)
        return
    await ws.accept()
    hub.consoles.add(ws)
    await ws.send_json({"t": "state", "data": hub.snapshot()})
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        pass
    finally:
        hub.consoles.discard(ws)


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/launcher")
async def open_launcher(request: Request) -> RedirectResponse:
    """跳到启动器。前端只认 /launcher 这个相对地址。

    ?view=token 原样带过去：登录页的「查看访问令牌」还是一步落到令牌页。
    """
    query = request.url.query
    target = f"http://127.0.0.1:{LAUNCHER_PORT}/"
    return RedirectResponse(target + (f"?{query}" if query else ""), status_code=303)


def bind_host() -> str:
    """启用 TLS 时通配监听地址改为回环，保留显式指定的地址。"""
    host = str(cfg.get("server", "host", default="0.0.0.0") or "")
    if netlink.lan_tls_conf(link_lan_conf())[0] and host in ("", "0.0.0.0", "::", "[::]"):
        return "127.0.0.1"
    return host


if __name__ == "__main__":
    host = bind_host()
    port = int(cfg.get("server", "port", default=8770))
    tls_enabled = netlink.lan_tls_conf(link_lan_conf())[0]
    manage_caddy = tls_enabled and os.getenv("ELF3_LAUNCHER_CADDY") != "1"
    if manage_caddy:
        import launcher
        status = launcher.start_caddy()
        if not status.get("ok"):
            log.error("局域网加密服务启动失败：%s", status.get("error"))
    try:
        if tls_enabled and host not in ("127.0.0.1", "localhost"):
            # 保留旧配置指定的监听地址，同时给 Caddy 和启动器提供 IPv4 回环入口。
            family = socket.AF_INET6 if ":" in host else socket.AF_INET
            with contextlib.ExitStack() as sockets:
                explicit = sockets.enter_context(socket.create_server((host, port), family=family))
                listeners = [explicit]
                if explicit.getsockname()[0] != "127.0.0.1":
                    listeners.append(sockets.enter_context(socket.create_server(("127.0.0.1", port))))
                uvicorn.Server(uvicorn.Config(app, log_level="info")).run(sockets=listeners)
        else:
            uvicorn.run(app, host=host, port=port, log_level="info")
    finally:
        if manage_caddy:
            launcher.stop_caddy()
