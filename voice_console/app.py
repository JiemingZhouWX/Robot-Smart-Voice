"""实时语音控制台 —— 本机侧全部逻辑。

数据流：
    机器人麦克风 --WS(binary 16k PCM)--> 本机
       ├─ 电平/波形  -> 浏览器（实时显示收到的语音）
       ├─ 唤醒词引擎 -> 命中后开启模型会话
       └─ 实时模型会话（豆包 / 通义）--WS--> 云端
    云端回复音频 --24k PCM--> 本机 --WS(binary)--> 机器人扬声器

安全边界：本进程只搬运音频与文字，不向机器人下发任何运动指令。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import ipaddress
import json
import logging
import queue as thread_queue
import secrets
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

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

CONSOLE_VERSION = "8.3"

# 启动器固定监听本机回环的这个端口（与 launcher.py 的 PORT 保持一致）。
# 界面里只写 /launcher，由这里转发 —— 页面源码、悬浮提示里都不会出现
# 回环地址和端口，换机器、换端口也不用改前端。
LAUNCHER_PORT = 8771

# 机器人扬声器通路固定 24 kHz（agent.py 的 aplay -r 24000）。
# 欢迎语/提示音的时长计算统一走这个常量，不再手写 24000。
OUT_RATE = greeting_mod.AUDIO_RATE

# 音乐播放期间的语音打断词：放歌/配乐时本地 KWS 持续听这些词，
# 命中才停歌。词表特意避开歌词里常出现的字眼——"停"单字、"停下"这类
# 很容易撞歌词；"停止/暂停/别唱了"在歌曲里几乎不会唱到。
# 唯一来源搬到 actions.py，那边同时并进整句停止判定表，
# 加词只改一处，不会再出现"音乐里能停、动作里停不了"。
MUSIC_STOP_WORDS = action_policy.MUSIC_STOP_WORDS

# 二次确认的**本地**确认词：确认窗口里不等云端口述，本地 KWS 直接判定。
# 分两档，靠逐词 boosting 分数拉开灵敏度（见 wakeword.build_keywords_file）：
#   一档 2.0 —— 语义唯一，旁人闲聊几乎不会说到，命中即认；
#   二档 1.0 —— 同样是明确肯定，但"可以 / 好的 / 来吧"日常出现频率高，
#               要多一点证据才响，收到的是"宁可多听一遍"。
# 单字（好 / 行 / 对 / 嗯）**坚决不放**：环境里任何一声"嗯"都可能放动作，
# 它们仍然只走云端语义判定（actions.is_confirm 认，只是慢）。
CONFIRM_KWS_WORDS = ("确认", "开始", "确定", "收到")
CONFIRM_KWS_SOFT_WORDS = ("没问题", "可以", "好的", "执行", "来吧", "走起", "同意")
CONFIRM_KWS_SCORES = {word: 1.0 for word in CONFIRM_KWS_SOFT_WORDS}
CONFIRM_KWS_ALL = CONFIRM_KWS_WORDS + CONFIRM_KWS_SOFT_WORDS

# 本地命中后先按住这么久，等云端半句转写回来做"否决复核"。
# 拿到半句就立刻判、不必等满；一直等不到才按超时算通过。
CONFIRM_VETO_HOLD_S = 0.6


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("console")

cfg = Config()
music_mod.init(cfg)       # 音乐库要知道曲目目录在哪，必须在配置就绪后绑定
weather_mod.init(cfg)     # 天气要读 region 段，同样在配置就绪后绑定


def persona_text() -> str:
    """当前生效的人设 / 系统提示词。

    优先读 persona.text；旧配置里没有这一项时，退回当前模型的老字段
    models.<id>.instructions（Config 启动时已经做过一次迁移）。
    """
    text = str(cfg.get("persona", "text", default="") or "").strip()
    if text:
        return text
    pid = str(cfg.get("models", "active", default="doubao"))
    return str(cfg.get("models", pid, "instructions", default="") or "")


def voice_label(provider_id: str, value: str) -> str:
    """音色 ID → 界面上的名字（Vivi / 云舟 / 龙安千 / 许南川）。

    只用于运行日志与切换步骤这类给人看的文案；协议里永远发 ID。
    """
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
    """这个模型能不能唱歌？（catalog 里的 sing 字段，缺省按"能"处理）

    豆包开 `enable_music` 后能带旋律直接唱；千问那条实时链路没有对应参数，
    让它"唱"只会把词念出来。切换弹窗的提示与点歌的降级都读这一处，
    不要再按模型名写 if——以后加模型只改 catalog。
    """
    meta = catalog.get_provider(provider_id) or {}
    return bool(meta.get("sing", True))


app = FastAPI(title="实时语音控制台")

# 表情收敛：全程只用三种表情，其余一律停用（白名单是硬闸，
# 超出这里的名字在 set_face / /api/face / 机器人端都会被拒绝）
FACE_WHITELIST = {"awkward", "think", "dance"}

# 配置里的旧人设常写着"你只能聊天，不能执行任何动作"。这句话会直接让模型
# 否认自己的能力——用户问"你会跳舞吗"，它答"我是迎宾机器人，暂时不会跳舞"。
# 会话建立时统一抹掉，再补一段真实能力说明。
_DENIAL_PATTERNS = (
    "你只能聊天，不能执行任何动作。",
    "你只能聊天，不能执行任何动作",
    "不能执行任何动作。",
    "不能执行任何动作",
)

ACTION_HINT = (
    "\n\n【动作能力】你可以做这几个动作：鼓掌、挥手、握手、敬礼、跳舞。"
    "这些动作由系统替你执行：用户提出动作请求时，系统会自动接管并做一次安全确认，"
    "你不需要解释流程，也不要重复答应。"
    "如果用户问你会不会跳舞、会不会鼓掌，就自然回答“会的”，"
    "绝对不要说自己不能做动作、不要拒绝，也不要说自己只是聊天的机器人。"
)


def _with_action_hint(instructions: str) -> str:
    text = str(instructions or "")
    for pattern in _DENIAL_PATTERNS:
        text = text.replace(pattern, "")
    return text.rstrip() + ACTION_HINT

# ---------------------------------------------------------------------------
# 访问控制
#   * /api/*       需要"登录会话"（Cookie）或 Authorization: Bearer <令牌>
#   * /ws/console  需要同一个会话 Cookie（浏览器 WebSocket 能自动带 Cookie）
#   * /robot       机器人代理用 Authorization 头带令牌（不再放 URL）
# 令牌在首次启动时随机生成，落盘并收紧文件权限，可在界面上轮换。
# ---------------------------------------------------------------------------

SESSION_COOKIE = "vc_session"
SESSION_MAX_AGE = 7 * 24 * 3600
PUBLIC_API_PATHS = {"/api/auth/login", "/api/auth/status"}

# sid -> 过期时刻（time.monotonic）。原来是 set，只增不减、
# 永不过期：泄露过的 sid 永久有效，进程长跑还会缓慢增长。
# 有效期与浏览器 Cookie 的 max_age 对齐（7 天），到期即失效并被清理。
_sessions: dict[str, float] = {}
_sessions_lock = threading.Lock()
_login_fails: dict[str, list[float]] = {}


def _sweep_sessions_locked(now: float) -> None:
    for sid, expires in list(_sessions.items()):
        if expires <= now:
            _sessions.pop(sid, None)


def _mask_token(value: str) -> str:
    """日志里只留前4后4：够核对是哪一枚，又不足以拿去登录。

    launcher.token_from_log() 的正则只认 ≥16 位连续 URL-safe 字符，
    这里的省略号不在字符类里，所以脱敏串不会被误当成令牌。
    """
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
    """新建一个登录会话；顺手清扫过期会话（E1）。"""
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


# 登录限流从"每分钟 8 次"改成"递增冷却"，并给本机放行。
# 老实现的两个问题：窗口只有 60 秒，20 次 / 50 次这种长周期档位永远达不到；
# 而且没有人能恢复——隧道下所有请求的来源都是 127.0.0.1，有人把门拍烂，
# 你自己也进不去。现在改成三档冷却，冷却从"最后一次失败"起算。
_LOGIN_TIERS_DEFAULT: tuple[tuple[int, int], ...] = ((8, 60), (20, 600), (50, 3600))


def login_limit() -> dict[str, Any]:
    """读 server.login_limit。非法值一律退回默认，不让配置把门锁死。

    老 config.json 里没有这一段，取到空 dict 后照样按默认档位跑。
    """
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
    # tiers 已经按阈值升序，从最高档往下找第一个达标的：8 次没到 20 次时
    # 只有 60 秒档能命中，失败累积到 20 次立刻换成 600 秒，不用重算历史。
    for fails, secs in reversed(conf["tiers"]):
        if len(hits) >= fails:
            remain = int(secs - (now - hits[-1]))
            return remain if remain > 0 else 0
    return 0


def too_many_fails(client: str) -> bool:
    """旧名字保留：语义是"现在是不是还不能试"。"""
    return lock_seconds(client) > 0


def note_fail(client: str) -> int:
    """记一次失败，返回窗口内的累计次数。"""
    now = time.monotonic()
    window = login_limit()["window"]
    hits = [t for t in _login_fails.get(client, []) if now - t < window]
    hits.append(now)
    _login_fails[client] = hits
    return len(hits)


def clear_fails(client: str) -> None:
    """登录成功就把这个来源的失败记录抹掉（失败记录不随成功清掉的话，错了 7 次再成功也白搭）。"""
    _login_fails.pop(client, None)


def _is_loopback_host(host: str) -> bool:
    """来源地址是不是回环。

    `:ffff:127.0.0.1` 是 IPv6 写法的 IPv4 回环，先取回 ipv4_mapped 再判：
    这样判定只依赖地址本身，不依赖解释器怎么处理映射形式。
    """
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def loopback_exempt(request: Request) -> bool:
    """这次登录算不算"坐在电脑前的本人"。

    两个条件缺一不可：
      1. 请求没经过反向代理 —— cloudflared 下所有请求的源地址都是 127.0.0.1，
         不把这一条排掉，等于给隧道开了个不限流的后门；
      2. 源地址确实是回环（127.0.0.1 / :1 / :ffff:127.0.0.1）。

    来源伪造成回环是做不到的：TCP 握手要求 SYN-ACK 回到源地址，
    伪造成 127.0.0.1 就等于要求对端把包送回攻击者自己机器。
    """
    if request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for"):
        return False
    host = request.client.host if request.client else ""
    return _is_loopback_host(host)


def client_key(request: Request) -> str:
    """登录限流用的客户端标识。

    走 cloudflared / 其它反向代理时 request.client.host 全是 127.0.0.1，
    限流会退化成"全局"：任意一个人连续输错 8 次，合法用户一分钟内也进不来。
    `server.trust_proxy` 打开后才信任代理头（默认关闭，否则请求头可被伪造
    绕过限流）。只取第一跳，链式转发不追溯。
    """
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
    except Exception:  # noqa: BLE001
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
        # 只有本机确实启用了 HTTPS 才加 Secure；
        # 局域网明文 HTTP 下加了会导致登录后立刻掉线。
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
    """审计流水写入器。

    动作 / 音乐审计原来是每条记录在事件循环里 `open + write + close`，
    在"确认执行"的关键路径上多出一次同步 I/O。改成单线程队列：
    调用方只入队（O(1)、不阻塞），写盘在后台线程串行完成，顺序不变。
    """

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

# 后台任务统一登记。裸 create_task 不保存引用时，长任务理论上
# 可能被 GC，异常也只剩一句 "Task exception was never retrieved" 没人处理。
# 所有后台任务都走 spawn()：进集合、结束时回调记日志、取消不算异常。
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

        # 当前连接机器人：同一网络里可能同时有好几台机器人连着本机。
        # 通道仍然只有一条（self.robot 就是被选中的那一条），但"接入"和"选中"
        # 分开了 —— 没被选中的留在 _robots 里待接入，不踢它、也不给它发/收音频。
        # 若按"后来的顶掉前一台"处理，被顶的那台立刻重连、再把新的顶掉，两台
        # 一秒轮一次，用户看到的就是"第一台和第二台交替应答"。
        self._robots = robot_registry.Registry()
        # 机器人记录只在本次运行内有效。退出控制台后不保留在线/离线列表，
        # 下次启动以实际上线的机器人为准，因此 current 从空开始（第一台上线接管）。
        self.current_key = ""
        self._seen: list[dict[str, Any]] = []
        self._clear_legacy_robots()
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

        # 会话建立中的占位：35 秒的握手不再持 self._lock，
        # 用这两个字段防重入 + 判断"握手期间是否已被要求结束"。
        self._connecting = False
        self._session_epoch = 0
        # 非免唤醒模式下，会话建立失败后回到 listening 的时间点
        self._wake_retry_at = 0.0

        # KWS 推理专用单线程池：三路 ONNX 推理移出事件循环，
        # 单线程保证三路喂帧顺序与调用顺序一致。
        self._kws_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kws")

        # 云端输出采样率校验：回执明确写了别的采样率时置位，
        # 并拒绝把音频推给机器人（机器人固定 24 kHz）。
        self._audio_rate_mismatch = False
        self._audio_rate_warned = False

        self.wake = WakeWordEngine(
            words=cfg.get("wake", "words", default=[]),
            threshold=cfg.get("wake", "threshold", default=0.25),
            score=cfg.get("wake", "score", default=1.5),
        )

        # 音乐播放期间的"停止词"引擎：词表独立成文件
        # （data/keywords_stop.txt），不与唤醒词 keywords.txt 互相覆盖。
        # 阈值默认 0.25，比唤醒词（0.1）保守——宁可喊停多试一次，
        # 也不要歌里撞个词就把歌停了。加载放在放歌前（见 _start_music），
        # 麦克风回调里不重试，失败只提示一次。
        self._stop_kw = WakeWordEngine(
            words=list(cfg.get("music", "stop_words", default=MUSIC_STOP_WORDS)
                       or MUSIC_STOP_WORDS),
            threshold=float(cfg.get("music", "stop_threshold", default=0.25)),
            keywords_path=wakeword.KEYWORDS_PATH.with_name("keywords_stop.txt"),
        )

        # 二次确认的本地判定引擎：确认窗口里"确认/开始"这类短词由本地
        # KWS 直接认，不再等云端口述（实测播报完要 3~10 秒才听到"确认"）。
        # 阈值比唤醒词（0.1）保守得多：误命中会让机器人真的动起来，宁可多听一遍。
        # 词表分两档、「可以/好的」靠逐词 boosting 降一档灵敏度进来。
        # 加载同样放在后台（_ensure_confirm_kw），麦克风回调里只喂数据不加载。
        self._confirm_kw = WakeWordEngine(
            words=list(cfg.get("actions", "confirm_words", default=CONFIRM_KWS_ALL)
                       or CONFIRM_KWS_ALL),
            threshold=float(cfg.get("actions", "confirm_threshold", default=0.3)),
            scores=dict(CONFIRM_KWS_SCORES),
            keywords_path=wakeword.KEYWORDS_PATH.with_name("keywords_confirm.txt"),
        )
        # 开确认窗口那一刻的转写缓冲内容：复核时只需要"窗口内新说的那半句"，
        # 把窗口前的残留切掉，免得拿上一句里的"不"把这次确认废掉
        self._confirm_kw_base = ""

        # 免唤醒：不判唤醒词、始终保持会话；会话断了由 tick 自动重建
        self._hf_retry_at = 0.0
        self._hf_fails = 0

        # 点歌预判：半句听出点歌就先压住模型的抢答
        self._preempt_done = False       # 这一轮已经预判过了
        self._preempt_keep_buf = False   # 预判打断时别把半句转写落档（等 final）
        self._preempt_pending = False    # 预判之后还在等 final
        self._preempt_fired = False      # 等不到 final，已用半句兜底点过歌
        self._preempt_fired_at = 0.0     # 兜底点歌的时刻
        self._preempt_keep_at = 0.0      # 置 keep_buf 的时刻

        # 天气预判：和点歌同一个道理——模型没有实时天气数据，让它先开口
        # 就会答一句"今天天气挺好的"，我们再打断播真数据，听起来像它说错了。
        # 半句听出在问天气就先压住下行，final 到了直接念本地取到的天气。
        self._weather_preempt_done = False
        self._weather_hint_at = 0.0      # 上次提示"还没设地区"的时间，防连珠炮

        # 上行健康度：积压/丢帧/发送耗时，用来判断"是不是网络原因"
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

        # 对话全程记录：从"开启语音"起记录每一件事（唤醒词、欢迎语、用户与模型的话），
        # 页面刷新后依然可见，方便调试。role: user | assistant | event
        self.chat_records: deque[dict[str, Any]] = deque(maxlen=400)
        self._asst_partial = ""
        # 用户语音的 delta 累积：provider 被打断时可能只给 delta、不给 final，
        # 靠这份缓冲兜底落档，避免"我说了停，对话里却没有这句"
        self._speech_buf = ""
        self._chat_dup: tuple[str, float] = ("", 0.0)

        # 唤醒后的欢迎语
        self.greeting_pcm: bytes | None = None
        self.greeting_key: tuple[str, str, str] = ("", "", "")   # (provider, voice, text)
        self._greet_mute_until = 0.0     # 欢迎语播放期间，麦克风上行全部替换为静音帧

        # 当前表情（awkward / think / dance），只做屏显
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
        # 下行静音闸门：动作确认/执行期间丢弃模型返回的音频。
        # 不设这道闸门时，模型会对着"确认"两个字自说自话（"确认啥呀？"），
        # 而且极可能和确认播报、动作音效叠在一起，听起来像两个人在同时说话。
        self._down_gate_until = 0.0
        self._dance_task: asyncio.Task | None = None
        # 提示音（含离线 TTS）预计播完的时刻：用户抢在提示没说完时回答「确认」，
        # 要等它说完再应「好的」，否则两条声音会叠在一起
        self._prompt_playing_until = 0.0

        # 音乐库 / 点歌：播放任务、当前曲目、播放位置（秒）
        # 音乐和模型语音走同一条扬声器通路，所以播放期间必须把下行音频闸住，
        # 否则就是"歌曲 + 模型说话"两路声音糊在一起。
        # source=model-sing 的"虚拟曲目"没有推流任务：模型直接开口唱，
        # 它的音频本来就是正常下行，这里只借 music 状态复用停止词打断与前端进度条。
        self.music_task: asyncio.Task | None = None
        self.music: dict[str, Any] | None = None
        self.music_seq = 0
        self._sing_hint_logged = False
        # model-sing 的兜底看门狗：收尾不能只依赖 turn_done，
        # 云端因 cancel/错误不再发 response.done 时，music 会一直非空、
        # 后续每一句都被"音乐播放中"吞掉。
        self._sing_guard: asyncio.Task | None = None
        self._sing_started = 0.0
        self._sing_last_audio = 0.0
        self._sing_heard = False

        # 音乐播放中的语音打断：不用"音乐回采稳态之上的 RMS 突增"判断插话
        # （一有动静歌就停，太灵敏），改为本地 KWS 持续听
        # "停止"类指令词（见 MUSIC_STOP_WORDS），命中才停歌切倾听。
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
        # 公网模式下"机器人还没拿到最新地址"的挂起标记：切换时同步失败、
        # 看门狗重启隧道都会挂上，看门狗每 60 秒补试，成了就清掉
        self._tunnel_pending_sync = False

    # ---------------- 基础设施 ----------------
    def push_log(self, message: str, level: str = "info") -> None:
        item = {"t": time.strftime("%H:%M:%S"), "level": level, "msg": message}
        self._logs.append(item)
        log.info("[%s] %s", level, message)
        spawn(self.broadcast({"t": "log", "data": item}), "log-broadcast")

    async def _send_console(self, ws: WebSocket, payload: dict[str, Any]) -> None:
        """给单个浏览器发一帧，带超时。"""
        await asyncio.wait_for(ws.send_json(payload), timeout=0.5)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        """广播给所有浏览器：并发发送 + 单条 0.5 秒超时。

        以前是 for 循环串行 await send_json、没有超时：一个挂死/半开的标签页
        就能把模型下行（on_session_event 里的每个 delta）和 tick（静默超时、
        免唤醒保活、确认超时）一起拖住。现在并发发送，谁超时谁被摘掉，
        其余浏览器不受影响；调用方仍是 create_task 异步触发，不阻塞业务。
        """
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

    # ---------------- 对话记录 ----------------
    def _push_chat(self, role: str, text: str, tag: str = "",
                   broadcast: bool = True) -> None:
        """写一条对话记录并推给所有浏览器（服务端留档，刷新页面不丢）。

        broadcast=False 用于"已有实时流式广播"的会话文本（用户 final / 模型累计），
        只落档不重播，避免前端出现重复气泡；唤醒词、欢迎语、事件则直接广播。
        """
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
        """把"用户说了什么"落进对话记录，带 3 秒同文去重。

        正常路径（provider 给了 final 转写）已经落过档，这里再调用只会被去重挡掉；
        真正要救的是被打断、只来了 delta 的句子 —— 例如用户喊"停"之后我们立刻
        cancel 了模型的回复，豆包就不一定再发 completed 事件了。
        """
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
        """兜底：把只收到 delta、没等到 final 的用户语音补进对话记录。

        这里要广播 final —— 前端靠它把还在闪烁的"用户"气泡定稿；
        正常路径已经 final 过的句子会被 note_user_said 的 3 秒去重挡掉。
        """
        text = self._speech_buf.strip()
        self._speech_buf = ""
        if text:
            self.note_user_said(text, quiet=False)

    def snapshot(self) -> dict[str, Any]:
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
            # 当前连接机器人：界面的「当前连接机器人」面板整块读这一份，
            # 状态推送本来就跟着每次变化走，不需要再开一个轮询接口。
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
                # 手动填公网地址的功能已删，公网地址只来自自动隧道
                "url": self.tunnel.public_url,
                "ws": ws_url(self.tunnel.public_url),
                "console": f"{self.tunnel.public_url}/" if self.tunnel.public_url else "",
                "error": self.tunnel.error,
                "binary": bool(self.tunnel.binary()),
            },
            "lan_url": f"ws://{lan_ip()}:{cfg.get('server', 'port', default=8770)}/robot",
            # 机器人真正要连的地址由 link.mode 决定（局域网 / 公网）。
            # lan_url 保留原字段名与含义，老前端/脚本不受影响。
            "link": _link_snapshot(),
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

    # ---------------- 免唤醒 ----------------
    def _hands_free(self) -> bool:
        """免唤醒模式：不看唤醒词，始终保持"已唤醒"的会话。

        用户要的是"打开这个开关就当它一直醒着"：开关一开立刻建会话，
        静默超时不收会话，会话被云端断开/自己 closed 了由 tick 自动重建。
        关掉开关就回到原来的唤醒词流程（当前会话会结束，等下一次唤醒）。
        """
        return bool(cfg.get("wake", "hands_free", default=False))

    # 表情联动（只在服务端做，浏览器关掉表情也照常切换）
    #
    # 规则：
    #   * 待机 / 等唤醒词 / 关闭语音 / 出错        → awkward（默认表情）
    #   * 会话里（唤醒后、机器人不在说话时）      → think（思考）
    #   * 机器人说话（欢迎语/回答/播报/动作/唱歌） → dance（跳舞律动）
    # 其余表情（happy/listen/celebrate…）一律停用。
    # 注意：机器人端 agent 的 FaceKeeper 每 3 秒续期一次，否则桥接层的
    # manual_hold_sec（5 秒）一到就回落到运控状态机的映射脸。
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
        # 状态一变就把表情拨回该状态的默认值，会话内部的细分
        # （聆听 / 思考）由 on_session_event 进一步覆盖。
        # set_face 同名会直接返回，所以这里不做 state != old 判断也没副作用。
        # 注意不能加 `if self.robot is not None`：机器人不在线时也要把
        # self.face 记准，否则重连时 attach_robot 会把旧表情补发上屏。
        self.set_face(self.FACE_BY_STATE.get(state, "awkward"), f"state:{state}")

    # ---------------- 当前连接机器人 ----------------
    def _clear_legacy_robots(self) -> None:
        """清掉配置里遗留的机器人记录。

        只保留本次运行的内存列表：退出后既不记住选中的那台，也不保留离线条目，
        下次启动以实际上线的机器人为准。旧配置里残留的 current / known 会让人
        误以为"上次那台还在"，这里顺手清空一次。
        """
        legacy = cfg.get("robot", "known", default=[]) or []
        legacy_current = str(cfg.get("robot", "current", default="") or "")
        if legacy or legacy_current:
            cfg.update({"robot": {"current": "", "known": []}})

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
        """面板上方那句提示：说明当前由哪台机器人响应语音。

        面板提示属于灰色说明，句末不加句号（与「大标题 + 灰色小标题」同一条规则）。
        """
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
        """机器人连上来：先登记，等它的 hello 报上主机名再决定它是谁。

        不再"后来的顶掉前一台"：顶掉会让被顶的那台立刻重连，两台轮流
        抢通道。现在所有机器人留在列表里，只有被选中的那台拿通道；谁被选中
        由 robot.current 决定，只有用户手动切 / 选中的那台自己重连 / 首次使用
        这三种情况会变。
        """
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
            # 升级前的老 agent 可能没报主机名，选择被存成了 ip:<地址>；
            # 这一版它报了主机名，key 会变成 h:<主机名>。这里把"同一台"认出来，
            # 否则用户明明选着它，升级后却变成"选中的机器人不在线"。
            follows = robot_registry.should_follow(
                self.current_key, old_key, peer.ip, robot_registry.derive_key(info, peer.ip),
            )
            result = self._robots.identify(old_key, info, time.monotonic())
            peer = result.peer
            if result.replaced_ws is not None and result.replaced_ws is not ws:
                # 同一台机器人开了两条连接（旧的那条还没被判定超时）：留新的。
                with contextlib.suppress(Exception):
                    await result.replaced_ws.close(code=4000, reason="same robot reconnected")

            if follows and result.rekeyed:
                # 选中的这台换了标识（IP → 主机名），把本次运行的选择跟过去，
                # 否则列表里会出现"同一台机器人两条记录"。
                self.current_key = peer.key
            elif not robot_registry.is_probe(peer.ip, info) and robot_registry.needs_adopt(
                self.current_key, peer.key, self._known_keys()
            ):
                self.current_key = peer.key
                self.push_log(f"已把「{peer.name}」设为当前机器人")

            # 调试用的假机器人（回环 + 没报主机名）不进历史，免得真机上出现
            # 一条"机器人 127.0.0.1"的离线记录让人以为是真机
            if not robot_registry.is_probe(peer.ip, info):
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
        """手动切换当前机器人：断上一台 → 清语音会话 → 接新的一台。

        重复选同一台时直接返回（changed=false），**不动正在进行的会话** ——
        用户连点两下、或者页面自动重放一次请求，都不该把人家说到一半的对话掐掉。
        """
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
        """把语音彻底收干净：会话、音乐、动作、上行队列、采集开关。

        换机器人时必须走这一遍。少收一样就会出现"上一台把最后半句说完"、
        "旧会话的音频灌到新机器人喇叭上"这类串线现象。
        """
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
            if not robot_registry.is_probe(peer.ip, peer.info):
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
        """只发给"被选中的那台" —— 待接入的机器人一个字都收不到。

        这是"同一时间只有一台响应"的最后一道闸门：所有下行（语音、表情、
        动作、采集开关）都走这里，路由错了也不会串到第二台。
        """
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
                # 没有连接上下文（内部调用/探针）：只更新状态，不动选择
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
        """在 KWS 线程里跑一次推理。

        只喂**已就绪**的引擎，绝不在这里加载模型 —— 加载留在
        `_ensure_confirm_kw` / `_ensure_stop_kw` / `enable()` 的 to_thread 路径。
        单线程池保证三路喂帧顺序与调用顺序一致（流式 KWS 有状态，不能并发喂）。
        """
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
        # 二次确认的本地判定：播报刚说完就开口说「确认」，云端口述
        # 往往要好几秒才回来；这里用本地 KWS 直接把确认词认出来，立刻执行，
        # 云端 ASR 那条路完全保留（"好的 / 可以"这类仍由它判）。
        # 三个前提缺一不可：正在等确认、引擎就绪、**不在播报静音窗里**
        # ——提示词里就有"是否确认执行"，扬声器回采会把它自己听成"确认"。
        want_confirm = bool(
            self.enabled and self.state == "live"
            and self.pending_action is not None
            and cfg.get("actions", "confirm_local_kws", default=True)
            and self._confirm_kw.ready
            and now >= self._greet_mute_until
        )
        # 音乐播放中的语音打断：不再"一有声音就停"，而是让本地 KWS
        # 在放歌期间持续听"停止"类指令词，命中才停歌。麦克风回采的歌声本身
        # 不会命中词表（词表避开了歌词常用字眼），模型侧的歌词转写也不受影响。
        # 引擎在 _start_music 里预热过；没就绪就不喂，绝不在这里反复加载。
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
        """把一帧上行音频塞进发送队列；队列满了**丢旧留新**。

        原来是 put_nowait 直接抛 QueueFull 被忽略——丢的是**最新**那帧，
        队列里始终压着 1.28 秒前的旧音频，网络一抖就越积越旧，模型听到的
        是断断续续的过期声音（转写重复、听不到"确认"多半从这里来）。
        现在满了就先扔掉积压的前半段，保证送出去的是"现在"。
        """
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

    # ---------------- 唤醒流程 ----------------
    async def wake_flow(self, word: str) -> None:
        """唤醒后：欢迎语播放与模型会话建立**并行**进行。

        以前是串行的：欢迎语播完才开始连云端模型（握手 1~3 秒），
        用户在这段时间里说话没人听。现在两个步骤同时跑，
        欢迎语一播完（playback_done 收口静音窗口）就能立即对话。
        """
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
        """缓存命中（文本/音色/模型一致）返回 PCM，否则 None。

        修复：内存缓存按 (provider, voice, text) 做 key。以前切模型后
        内存里的旧音频不会失效，唤醒后播的还是上一个模型的音色——这就是
        "切了千问，欢迎语还是豆包声音" 的根源。
        """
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

    # ---------------- 语音动作（二次确认） ----------------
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
        """让机器人立刻闭嘴，并在 hold_s 秒内不再播模型的声音。

        动作走到"确认通过"这一步时，模型已经听见了用户那句"确认"，
        不掐断它就会一本正经地回一句"确认啥呀？"。以前这里只发 flush，
        模型的新音频照样往下推，于是和确认播报、动作音效叠成两个声音。

        **即使 hold_s=0 也留 0.25 秒闸门** —— response.cancel 生效前
        已经发出的那几帧会顺着管线流过来，不挡就会在点歌播报前面冒半句
        模型的话（这正是"先回答、再被打断"的残影）。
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
        """动作审计：一行一条 JSON，落在 data/actions.jsonl，便于事后追溯。

        只入队，写盘交给后台单线程，避免"确认执行"关键路径上
        多一次同步 open/write/close。
        """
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
        """每收到一句"用户说完了"的转写就走这里。

        顺序：停止 →（音乐播放中则忽略）→ 点歌 → 天气 → 二次确认 → 新动作。
        停止排最前，因为音乐和动作共用一套停止词，而且都不该走确认流程；
        "音乐播放中"的闸门也提到点歌前面：放歌期间只认停止指令。
        点歌排在天气前，因为"放一首雨天"里有"雨"字，先判点歌才不会当成问天气。
        """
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

        # 停止指令优先级最高，而且**不需要二次确认**：
        # 机器人正在跳舞、唱歌时还要先问一遍"是否确认停止"，那是安全问题。
        # 停止意图必须"音乐 + 动作"一起收 —— 以前只听 KWS 的路径只停歌，
        # 机器人会继续跳；现在两条路径都走这里/同一个收口。
        if action_policy.detect_stop(text):
            if self.music is not None:
                await self.stop_music("听到停止指令")
            # 动作开关关掉、但舞还在跳（配置中途改过）也要停
            if (action_conf["enabled"] or self._dance_task is not None
                    or time.monotonic() < self.action_busy_until):
                await self.stop_action("听到停止指令")
            return

        # 配乐播放中只认停止指令：普通说话一律不当作点歌/新动作。
        # 以前点歌判定在"音乐播放中"之前，麦克风把歌声转成歌词后，一句
        # "来一首…"就能把正在放的歌切掉 —— 用户听到的就是"随口说句话歌就没了"。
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
        """本地 KWS 命中确认词：走和云端判定完全一样的执行路径。

        补一道**否决复核**：KWS 只认字面，"不确认""先别开始""可以吗"
        里的"确认 / 开始 / 可以"照样会响，而它不看语义。所以命中后先按住
        `confirm_veto_hold_ms`（默认 0.6 秒），等云端那半句转写回来做复核：

          * 半句里有否定/疑问 → 撤销（按"没听清"处理，用户再说一次即可）；
          * 半句是肯定的     → 说明整句就是它，**立刻执行**，不必等满；
          * 一直等不到半句   → 超时按通过（与既定行为一致，不倒退）。

        代价最多 0.6 秒，换掉"喊'不确认'机器人却动了"这条最危险的路径。
        """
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
                break                       # 等不到转写：按既定行为执行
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

        # 3) 先应一声「好的」，再执行动作；动作全程 = 回答态（dance），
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
        """播放跳舞背景音乐：配置了曲目才放，播放失败不影响跳舞本身。

        - 没配 / 曲目被删 / 文件缺失 → 安静跳舞，只记日志，不播报；
        - 跳舞期间若恰好还有别的歌在放（罕见），先停掉再放配乐；
        - 结束时机交给 _send_stop：自动收尾、语音喊停、机器人离线都会停乐。
        """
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
        """下发停止：btn_1=1 让状态机从 dance 回到 normal（走路）。

        跳舞停，配乐也停：背景音乐只挂在跳舞上，自动收尾、
        语音喊停、机器人离线兜底都会走到这里。quiet=True 是因为喊停的
        路径在 on_user_utterance 里已经播过"已停止音乐"的对话事件，
        这里不用再刷一条。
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
        """执行前应一声「好的」，用当前音色，缓存命中时几乎零延迟。

        没有缓存时**不现场合成**——那要等十几秒，动作会卡住；
        改成后台补缓存，这一次直接执行动作。
        """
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
        """播报二次确认提示：**必须秒出声**。返回估计播报时长（秒），0 表示没播。

        以前这里是"缓存没有就现场合成"，而云端合成要新建一路实时会话、按实时节奏
        喂触发音频、等模型把整句说完，实测 13~28 秒。用户看到"动作请求"那行字之后
        要干等十几秒才听见提示，确认窗口也被这段等待吃掉了。

        现在的策略：
          * 命中缓存 → 直接播（唯一的高音质路径）
          * 未命中   → 云端会话在线时立刻用 `speak_text` 让模型念出来（
                       和点歌播报同一条通路，200~500ms 出声）；
                       会话不在线才退回机器人离线 TTS（⚠️ 它的订阅方在 bxi-voice 里，
                       被停后是哑的，只作最后兜底）。两种都同时后台合成落缓存。

        prefix 非空时（问句场景的「我会的」）按两段缓存拼接播放：
        安全提示那段和陈述句共用同一份音频，音色一致，也少合成一句长文本。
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
        """后台合成一句话并落缓存；已有缓存直接返回。

        合成走的是"新建一路实时会话 + 喂触发音频"，一次要几秒到十几秒，
        所以这里串行化：预热和现场兜底同时开两路只会互相抢额度、双双变慢。
        """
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
                pcm = await greeting_mod.synth_text(provider_id, model_cfg, text, loose=True)
            except Exception as exc:  # noqa: BLE001
                self.push_log(f"预生成「{text}」失败（使用时将重试）：{exc}", "warn")
                return False
            greeting_mod.save_prompt(provider_id, voice, text, pcm)
            self.push_log(f"已预生成播报：{text}")
            return True

    async def _prewarm_prompt(self) -> None:
        """后台把常用播报都合成好：每个动作的确认词 + 「好的」+「我会的」。

        确认词按动作分开，是为了让用户听清楚"确认执行哪一个"；
        "你会跳舞吗"这类问句播的是「我会的」+ 同一段安全提示（拼接播放），
        所以这里只需要多预热一句「我会的」，不用为问句再合成五句长文本。
        """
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
        """进程启动后就把动作播报预生成好。

        以前只在"会话建立后"预热，而一句要几秒到十几秒，用户往往在预热
        跑完前就说了"跳个舞"，于是又走回现场合成。这套系统是常驻的，
        启动时把缓存补齐，第一次交互就能命中。
        """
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

    # ---------------- 跨网隧道守夜 ----------------
    # 以前"切到公网后有时连得上、有时一直连不上"的三个来源，都在这里兜住：
    #   * cloudflared quick tunnel 是个临时进程，网络抖一下就悄悄退出，
    #     界面上的公网地址还挂着，机器人却再也没法连进来（没人发现）；
    #   * 控制台重启后 link.mode 还是 public，隧道却没人拉起来，机器人
    #     手里攥着上一次的旧地址干等；
    #   * 隧道重启后地址会变，机器人不同步新地址就是白搭。
    # 现在每 10 秒巡一遍：进程死了或地址探测不通就自动重启隧道
    # （QUIC 起不来 tunnel.start 内部会自动换 http2），地址变了就把
    # 新地址同步给机器人，全程不用再人肉重新切一次模式。
    TUNNEL_GUARD_INTERVAL = 10.0     # 巡检周期
    TUNNEL_PROBE_TIMEOUT = 8.0       # 每次探测的 HTTP 超时
    TUNNEL_HEAL_GAP = 60.0           # 两次恢复动作最小间隔（别去捶 cloudflared）
    TUNNEL_PROBE_MISSES = 2          # 连续探测不通几次才动手（防单次网络抖动误杀）

    async def _tunnel_watchdog(self) -> None:
        misses = 0
        last_heal = 0.0
        last_sync_try = 0.0
        sync_fails = 0   # 连续补同步失败次数（只用来压日志，别刷屏）
        # 隧道通了但机器人还没拿到新地址（切换时同步失败也会挂上这个标记，
        # 比如切公网那一刻机器人不在局域网 —— 它一回来就自动补上）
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
                        res = await _sync_robot_server(link["url"], lan_ip=link_sync_lan_ip())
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

    # ---------------- 音乐库 / 语音点歌 ----------------
    # 链路：用户说"唱首小星星" → music.detect_sing() → music.find() 命中曲库？
    #   命中 → 解码成 24k PCM，按实时节奏推给机器人扬声器（和模型语音同一条通路）
    #   未命中 → _sing_with_model()：注册 model-sing 虚拟曲目，让实时语音模型
    #            本人直接开口唱（豆包 enable_music；不再有本地合成缓存）
    MUSIC_CHUNK = 4800        # 100 ms @ 24 kHz / 单声道 / 16 bit

    def _music_cfg(self) -> dict[str, Any]:
        return {
            "enabled": bool(cfg.get("music", "enabled", default=True)),
            "announce": bool(cfg.get("music", "announce", default=True)),
            "sing_fallback": bool(cfg.get("music", "sing_fallback", default=True)),
        }

    def _audit_music(self, item: dict[str, Any]) -> None:
        """点歌审计：一行一条 JSON，落在 data/music.jsonl。"""
        _audit.write(MUSIC_LOG, item)

    async def _speak_local(self, text: str, tag: str = "music",
                           wait: bool = True, clear_gate: bool = False) -> float:
        """播报一句话（点歌 / 音乐场景专用）。返回估计时长。

        机器人原厂离线 TTS（/tts/say 的订阅方在 bxi-voice 里）被停掉后
        `say` 就成了"有字无声"——点歌播报只出字不出声。改走豆包官方
        speech_text_buffer 通道（speak_text）：直接指定文本让模型用当前音色
        说出来，音频走它自己的下行通路，和欢迎语/确认提示同一条扬声器链路，
        已实测可用（probe_speak_text_live.py）。会话不在线时退回 `say`
        （TTS 节点若哪天恢复仍可用）。

        防回授静音窗必须保留：播报期间把上行替换成静音，否则模型会把自己
        播的话转写成"用户输入"——播报词里有"唱歌"，不静音会连环触发点歌。
        和旧实现的两个区别：
          * **下行不闸**——模型的音频就是这句播报本身，闸了就没声了；
          * 静音窗多留 0.8s 富余，播完 agent 的 playback_done 会把它收口。

        clear_gate：`_down_gate_until` 以前同时承担"必须继续闭闸"
        和"立刻开闸"两种相反语义 —— `_answer_weather` 用 max() 铺 5 秒闸门，
        紧接着这里的 min(..., now) 把它清成立即开闸，天气链路的"压制模型抢答"
        实际只覆盖取数那几秒。现在**只有调用方明确要求时**才清闸
        （点歌/确认提示这类"播报本身就是模型音频"的路径），天气链路不再被清。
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

    # ---------------- 天气 ----------------
    def _weather_cfg(self) -> dict[str, Any]:
        return {
            "enabled": bool(cfg.get("weather", "enabled", default=True)),
            "city": str(cfg.get("region", "city", default="") or "").strip(),
        }

    def _should_preempt_weather(self, text: str) -> bool:
        """半句转写就看出在问天气？

        端到端模型自己也在听同一路麦克风。它没有实时天气数据，先开口就是
        "今天天气挺好的"这类凭感觉的回答；等我们拿到 final 再打断，用户听到的
        就是"先说错、再纠正"。所以和点歌一样，半句就先把下行压住。
        """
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
        """天气预判：让模型这一轮别出声。

        和点歌预判的区别：这里不做"半句兜底"。真等不到 final，模型自己答一句
        也只是不够准，不会有副作用；点歌那边等不到 final 会让整轮对话消失，
        所以才需要 safety net。
        """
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
        """半句转写就值得先压住模型吗？（详见 music.preempt_hint）"""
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
        """点歌预判：先让模型闭嘴，别让它抢在点歌播报前面唱两句。

        为什么需要预判：模型和我们听的是同一路麦克风，"唱一首恭喜发财"
        它自己也听见了；开着 enable_music 时它会**立刻开唱**，音频比云端
        转写先到机器人扬声器，等我们拿到 final 再 _hush()，用户听到的就是
        "机器人先回答/先唱一句 → 突然被打断 → 点歌播报"。

        所以这里不等 final：流式转写里一出现点歌触发词（"唱一首""放一下"
        "来一首"…）就先压住下行 0.6 秒 + 清掉机器人播放缓冲，
        真正定案仍然交给 final（_handle_sing），误判时只是这一轮少说一句话。
        """
        if self._preempt_done:
            return
        self._preempt_done = True
        self._preempt_keep_buf = True
        self._preempt_keep_at = time.monotonic()   # / B6：给 keep 标志加时效
        self._preempt_pending = True
        self._preempt_fired = False
        heard = (text or "").strip().replace("\n", " ")[-16:]
        self.push_log(f"从半句转写识别到点歌意图（「{heard}」），优先处理点歌请求")
        await self._hush(0.6)
        spawn(self._preempt_safety_net(), name="preempt-net")

    async def _preempt_safety_net(self) -> None:
        """预判之后一直等不到 final，就用已听到的半句直接点歌。

        为什么要这一层：预判会 `response.cancel` 打断模型这一轮，万一云端把
        **整个回合**（连输入转写一起）都收掉了，final 就永远不来了——
        用户听到的是"话被掐断、然后没动静"。这时候拿缓冲里的半句自己定案，
        宁可歌名短一截（匹配不上就走模型直接唱），也不能让这一轮凭空消失。

        判定用"转写停了一会儿"而不是固定 2.5 秒：用户可能在中途停一下
        （"唱一首……恭喜发财"），一拍到时间就抢跑会点错歌。
        转写 1.2 秒没有新增 = 这句话说完了；最多等 5 秒。
        """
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
        self._preempt_fired_at = time.monotonic()   # / B5：只对这一轮有效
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

        # query 为空 = "随便来一首"。以前拿空串去 find() 必然不命中，
        # 于是永远走 _sing_with_model("")（标题兜底成"小星星"），pick_default()
        # 只有 /api/music/play 在用 —— 与 docstring 和"曲库优先"的产品逻辑矛盾。
        # 现在空 query 直接从曲库挑一首（播放次数最多 → 最新），仍保持
        # "曲库优先、未命中才让模型唱"。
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
        """曲库未命中：把"唱歌"交给实时语音模型本人。

        为什么不需要注入文本：模型和转写走的是同一路麦克风音频，
        "唱一首小星星"这句话它自己也听见了。开启 enable_music（doubao.py
        的 session.create 扩展）后，它被要求唱歌时会真的带旋律开口，
        这里注入反而多余，还会和它正在生成的回复打架。

        这里只做三件事：
          1. 注册一个"虚拟曲目"（source=model-sing）——停止词打断、
             歌词转写忽略、前端"正在播放"条全部照旧复用；
          2. 演唱期间把麦克风上行替换成静音（audio 事件里滚动续窗）：
             歌声从扬声器回授进麦克风，模型容易把自己唱的歌当成
             "有人在唱"而停下来评论，静音上行就唱得完整；
          3. 模型这轮说完（turn_done）后收掉虚拟曲目、放开上行。

        会话不在线或不是豆包时退化为离线 TTS 说明（千问侧唱歌能力未验证，
        不硬唱；豆包会话没建立时也没有"模型本人"可唱）。
        """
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
        """model-sing 的兜底收尾。

        正常收尾仍然交给 turn_done；这里只处理"云端不再发结束事件"的情况：
        最长 90 秒，或最后一段音频之后 10 秒没有新音频。
        """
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
        """音乐播放中听到"停止"类指令：停歌 + 停动作，切回倾听模式。

        处理顺序有讲究：
          1. 先停音乐——清掉机器人端播放缓冲，把扬声器让出来；
          2. 再把动作一起收掉。以前这条路径只停歌，跳舞配乐里喊
             "停一下"会出现"歌停了、机器人还在跳"，得再喊一次才停；
          3. 再 interrupt 模型——放歌期间模型一直听着"歌词"，很可能正在
             生成一段莫名其妙的回应，不打断就会和用户抢话；
          4. 表情切聆听 + 广播 speech_started，前端把还没定稿的气泡收尾，
             视觉上回到"在听你说话"的状态。
        歌声引发的 ASR 误转写会停在对话记录里（"音乐播放中，忽略这句"），
        用户接下来说的话走正常对话流程。
        """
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
        """播放音乐库里的曲目（界面"试听"和语音点歌共用）。

        announce_text：播报文案。语音点歌是"机器人唱歌"的场景，说
        "为您播放"不像话，调用方传"给您唱一首《…》"；不传走默认的
        "好的，为你播放{title}，{artist}"（界面试听等播放器场景）。
        """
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
        self._cancel_sing_guard()        # / B4：停歌/停唱时看门狗一起收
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

    # _prewarm_sing 已随"小纤音色演唱缓存"一并退役——
    # 曲库未命中改为实时模型直接开口唱，无需任何预生成。

    # ---------------- 会话编排 ----------------
    MAX_UP_FAILS = 20      # 上行连续失败多少次就结束会话

    async def _pump_audio(self, session: Any) -> None:
        """上行发送循环。

        以前单帧 send_audio 抛异常就 return：上行管道自此**永久中断**，
        只留一行 warn 日志，UI 上 up_backlog 会一直涨但没人看，只能手点
        关闭/开启才能恢复。现在偶发失败继续发，连续失败 MAX_UP_FAILS 次
        就主动 end_session，交给上层（免唤醒保活 / 下一次唤醒）重建。
        队列策略（丢旧留新）没有动。
        """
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
        """建立会话；只在"检查 + 占位"时持锁。

        以前全程持 self._lock，包括最长 35 秒的 session.connect()：期间
        end_session（关闭语音、切模型、机器人掉线、tick 静默超时）全部排队，
        HTTP 请求也跟着挂住。现在握手在锁外，用 _connecting 防重入、
        _session_epoch 判断"握手期间是否已经被要求结束"。
        红线不变：同一时刻只允许一个会话。
        """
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
                self._cancel_sing_guard()     # / B4：会话没了，看门狗一起收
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
        """开不了语音时，把"为什么"说到能照着做。

        多台机器人共存时，只说"机器人未连接"会误导人：另一台明明在线，
        用户会以为是网络故障，实际是没切换过去。
        """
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

    # ---------------- 模型事件 ----------------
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
            # 模型开始出声：进入回答态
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
            # 新一句开始：点歌 / 天气预判重新起算
            self._preempt_done = False
            self._preempt_pending = False
            self._weather_preempt_done = False
            if self.music is not None:
                # 音乐正放着：这里的 speech_started 多半是扬声器回采或 VAD 尾事件，
                # 一旦按"用户插话"处理就会 flush 掉正在放的音乐（以前会突然静音）。
                return
            # 新一句开始：上一句若只来了 delta，先补进记录再往下走
            self._flush_speech_buf()
            if time.monotonic() < self._greet_mute_until:
                # 扬声器上正放着欢迎语或动作确认提示。这时的 speech_started
                # 多半是回采、或者上一句"你会跳舞吗"的 VAD 尾事件（事件比
                # final 转写晚到几百毫秒）。以前这里无条件 flush，结果
                # 播报刚念出"我会的"就被掐断，后半句和安全提示全丢了。
                # 播报期间上行本来就是静音帧，真插话也传不上去，
                # 所以这里直接忽略，让提示完整说完。
                return
            # 用户开口：进入倾听态（规则：倾听 = think；打断播报时也靠这一步）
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
            # 一轮结束：若整轮都没等到 final 转写，用累积的 delta 兜底落档。
            # 点歌预判打断的那一轮例外——用户还在说，等人说完的 final 再落档，
            # 否则对话里会留一句被切断的半句（"唱一首恭"）。
            # keep 标志加 10 秒时效。那一轮若没有 turn_done（被打断/
            # 取消），下一次 turn_done 会跳过 flush，白白丢掉一句用户话语的落档。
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

    # ---------------- 周期任务 ----------------
    async def tick_loop(self) -> None:
        tick = 0
        while True:
            await asyncio.sleep(0.04)
            tick += 1
            if self.consoles and tick % 2 == 0:
                # wave 每 2 个 tick 推一次（20 次/秒，原来 25 次/秒），
                # 去掉恒为真的 `tick % 1 == 0` 死条件。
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
                # 二次确认超时：即使没人说话也要自己作废，不能一直挂着
                if self.pending_action is not None and now > self.pending_action["deadline"]:
                    self._cancel_pending("超过确认时限")
                # think 就是倾听常态脸，不再需要"思考超时回落"；
                # 模型没回 / 网络断了屏上也一直是倾听该有的表情
                timeout = int(cfg.get("session", "idle_timeout_s", default=30) or 0)
                hands_free = self._hands_free()
                if self.state == "live" and timeout > 0 and not hands_free:
                    # 免唤醒模式**不自动收起**：用户要的就是"一直醒着"，
                    # 静默一会儿就把会话关了，下一次说话又要等重建——体验是断的
                    idle = time.monotonic() - self._last_user_activity
                    if idle > timeout:
                        await self.end_session(f"静默 {timeout} 秒自动收起")
                # 唤醒词模式也要能从 error 回来。
                # start_session 失败会把状态钉在 error，而 on_mic_frame 只在
                # listening 时才喂唤醒词 —— 一次网络抖动之后唤醒词彻底失效，
                # 只能手点"关闭/开启实时语音"。这里回到 listening 允许再次唤醒，
                # 并用 _wake_retry_at 让连续失败之间至少隔 8 秒。
                # 免唤醒模式有它自己的退避重建（_hf_retry_at），不受影响。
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
                # 免唤醒保活：会话被云端关闭 / 建立失败 / 用户说完结束语，
                # 都在这里自动重建，永远是"已唤醒"状态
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
    hub._boot_warm = spawn(hub._warm_on_boot(), name="boot-warm")
    # 公网模式守夜 —— 隧道死了自动拉、地址变了自动同步（详见 _tunnel_watchdog）
    hub._tunnel_guard = spawn(hub._tunnel_watchdog(), name="tunnel-guard")
    # 欢迎语落盘前用它复检"当前生效的模型/音色/文本"
    greeting_mod.set_key_hook(hub._greeting_key)
    # service.log 里可能留着历史明文令牌，权限收到当前用户
    harden_file(BASE_DIR / "data" / "service.log")
    port = cfg.get("server", "port", default=8770)
    token = current_token()
    bar = "=" * 62
    print(bar)
    print(f"  实时语音控制台   http://127.0.0.1:{port}")
    if cfg.token_rotated:
        print("  已生成新的访问令牌（旧的弱口令/默认值已作废）")
    print(f"  访问令牌: {_mask_token(token)}")
    print("  完整值见启动器令牌页，或 data/config.json 的 server.token")
    print(bar)


@app.on_event("shutdown")
async def _shutdown() -> None:
    for task in (getattr(hub, "_boot_warm", None), getattr(hub, "_tunnel_guard", None),
                 hub._prompt_warm_task):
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


# ---------------- HTTP 接口 ----------------
def mask_key(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "••••"
    return value[:3] + "••••••" + value[-4:]


async def _json_body(request: Request) -> dict[str, Any]:
    """读 JSON 请求体，非法 JSON / 非对象一律 400。

    以前 8 个接口直接 `await request.json()`：body 不是合法 JSON（或不是
    dict）时抛异常 → FastAPI 返回 500，前端只看到"服务器错误"。
    统一走这里，照抄 /api/region 等已经写对的兜底思路。
    """
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="请求体不是合法 JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return body


async def _read_body_limited(request: Request, limit: int) -> bytes | None:
    """流式读请求体并累计上限，超限返回 None。

    以前是 `await request.body()` 把整个请求体读进内存**之后**才校验大小：
    认证用户（或通过隧道进来的会话）发一个几百 MB 的 body 就能把进程打爆。
    这里先看 Content-Length，再按块读、边读边计数。
    """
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
    for name, model in list((data.get("models") or {}).items()):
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


def _clean_wake(wake: dict[str, Any]) -> dict[str, Any]:
    """唤醒词统一收口：去重去空白、开关由词表推导、阈值夹到 0.05~0.5。

    界面上已经没有「唤醒词总开关」了——有词就判唤醒，没词只能走免唤醒。
    两个开关（wake.enabled 与 wake.hands_free）同时存在只会互相打架：
    把唤醒词关掉后点开语音，实际行为就是进免唤醒，和顶栏那个按钮一模一样。
    阈值上限也从 0.9 收到 0.5：再往上基本喊不醒，现场只会以为"坏了"。
    """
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
        th = round(th / 0.05) * 0.05
        wake["threshold"] = round(min(0.5, max(0.05, th)), 2)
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
    # 确认词 / 停止词也一起重载。两份词表各有独立的 keywords 文件
    # （keywords_confirm.txt / keywords_stop.txt），互不覆盖；以前只重载唤醒词，
    # 用户改完确认词以为立刻生效，实际要重启进程。
    # 只在词表/阈值真的变了时重建，避免"保存天气设置"也把 KWS 打回未就绪。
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
    # 令牌只能走 /api/auth/rotate 轮换，普通配置保存不允许覆盖
    _save_config_patch(patch)
    new_host = str(cfg.get("robot", "host", default="") or "")
    if new_host != old_host:
        lan_ip(force=True)
        hub.push_log(f"机器人地址已改为 {new_host}（局域网地址与一键接入目标已同步）")
    hub.push_log("设置已保存")
    return JSONResponse({"ok": True, "state": hub.snapshot()})


@app.post("/api/actions/dance-music")
async def api_dance_music(request: Request) -> JSONResponse:
    """设置跳舞背景音乐。

    body: {"track_id": "mxxxxxx"}   空串 = 不配音乐
    保存即生效，下一次确认跳舞就会自动带上这首曲子。
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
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


# ---------------- 地区与天气 ----------------
@app.get("/api/region")
async def api_region() -> JSONResponse:
    """当前地区 + 天气缓存状态（页面打开时渲染栏目用）。"""
    return JSONResponse({"ok": True, **weather_mod.status()})


@app.post("/api/region")
async def api_region_save(request: Request) -> JSONResponse:
    """保存地区：清坐标 → 重新地理编码 → 写 config.json → 立刻试取一次天气。"""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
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

    source 是"这一次按哪个源取"。界面上的「立即刷新」会把下拉里当前
    选中的源带过来，不必先保存设置——以前固定读已保存的配置，选了 wttr.in
    再刷新，看到的还是 open-meteo，像是按钮没反应。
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
    except Exception:  # noqa: BLE001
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


# ---------------- 模型切换耗时预估 ----------------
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
    except Exception:  # noqa: BLE001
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
    """保存配置并自动完成"切换模型"全流程。

    步骤：保存 → 结束旧模型会话（若在对话中）→ 模型/音色变化时重新生成
    欢迎语（约 10~20 秒）→ 若原本在对话中，立即用新模型重建会话。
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
        # 旧字段名保留一个版本，避免老前端读到 undefined
        "instructions_changed": persona_changed,
        "steps": steps,
        "greeting": greeting_meta or greeting_mod.cache_info(),
        "elapsed_ms": elapsed_ms,
        "estimate": plan,
        "state": hub.snapshot(),
    })


# ---------------- QA 资料接口 ----------------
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


# ---------------- 音乐库接口 ----------------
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
    except Exception:  # noqa: BLE001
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


# ---------------------------------------------------------------------------
# 系统文件夹选择器
#   浏览器拿不到文件夹的绝对路径，选目录只能由本机进程弹窗完成。
#   放在子进程里跑：Tk 在非主线程里容易和事件循环互相卡住，隔离出去最省事，
#   超时也能直接把窗口收掉。界面只负责把返回值填进输入框，真正切换目录
#   仍然走 /api/music/dir —— 选错可以改，不会一动就去搬文件。
# ---------------------------------------------------------------------------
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
    """点歌测试：把一句话按语音链路的同一套逻辑走一遍（不喊唤醒词）。

    body: {"text": "唱一首小星星"}   按点歌意图处理；听不出意图就返回原因
          {"force_sing": true, "query": "小星星"}  跳过曲库，让实时语音模型直接唱
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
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
    """免唤醒开关：不用唤醒词，始终保持已唤醒的会话。

    * 打开：落盘 `wake.hands_free`；语音已开启就立刻建会话（不播欢迎语——
      免唤醒是"一直在对话"，每次唤醒都念欢迎语反而吵）；
      语音没开就只记配置，下次「开启实时语音」直接进对话。
    * 关闭：落盘；正在进行的会话结束，回到等唤醒词的状态。

    欢迎语：免唤醒打开时**不播**，但它仍然是"唤醒"流程的一部分，
    所以只跳过播报，不动 greeting 配置。
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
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
        # 失败路径也要关会话。以前只在成功分支 close：
        # connect() 里 _send(session_event) 抛 ConnectionClosed 时，底层 ws 会漏。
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
    except Exception:  # noqa: BLE001
        body = {}
    text = str(body.get("text") or "").strip() or str(
        cfg.get("session", "greeting_text", default="") or ""
    ).strip()
    if not text:
        return JSONResponse({"ok": False, "saved": False, "error": "欢迎语文本为空"})

    provider_id = cfg.get("models", "active", default="doubao")
    model_cfg = dict(cfg.get("models", provider_id, default={}) or {})

    # 文本先落盘（即使合成失败，配置也不丢）。
    # 同一个按钮叫「保存并生成」，那张卡片上的开关也一起存 ——
    # 界面上「保存设置」已经只留在语音模型页，这里不能留下存不了的设置。
    session_patch: dict[str, Any] = {"greeting_text": text}
    if isinstance(body.get("enabled"), bool):
        session_patch["greeting_enabled"] = body["enabled"]
    cfg.update({"session": session_patch})

    # Key 缺失只挡"生成"，不挡"保存"——文本和开关跟语音模型页的 Key
    # 是两件事，不能因为 Key 没填就把这一页的改动整个退回去。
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
    """收掉跨网隧道。was_running 告诉调用方刚才是否真的有隧道在跑
    （启动器「停止并退出」据此决定要不要在退出提示里提隧道）。"""
    was_running = bool(hub.tunnel.running or hub.tunnel.public_url)
    await hub.tunnel.stop()
    await hub.push_state()
    return JSONResponse({"ok": True, "was_running": was_running})


@app.get("/api/robot/url")
async def api_robot_url(request: Request) -> JSONResponse:
    """三条链路各自的地址 + 当前生效的那一条。

    lan / public 两个字段保持不变（老前端与脚本照旧读），新增 url / mode。
    """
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
        # 令牌不随配置下发 —— public_config() 早就定了"只走登录接口"，
        # 这里却明文返回长期令牌，任何已登录会话（含 Bearer）都能拿到。
        # 现在只回"配没配"+掩码；完整值走启动器令牌页 / /api/auth/rotate。
        "token_set": bool(token),
        "token_masked": _mask_token(token),
    })


@app.get("/api/robot/install")
async def api_robot_install() -> JSONResponse:
    """生成一段可直接粘到机器人终端的命令（令牌写在 600 权限文件里）。

    界面不再提供「复制接入命令」，这个端点保留给 API 调用方兜底：
    一键接入的前提是机器人上已有 ~/voice_link/install.sh，第一次部署
    用 robot_push.py / 手动上传 robot_voice 到 ~/voice_link/ 即可。
    """
    link = link_resolve()
    server = link["url"]
    if not server:
        return JSONResponse(
            {"ok": False, "error": link["error"] or "没有可用的连接地址"},
            status_code=400,
        )
    token = current_token()
    command = (
        "mkdir -p ~/voice_link && "
        f"printf '%s' '{token}' > ~/voice_link/token && chmod 600 ~/voice_link/token && "
        f"~/voice_link/install.sh {server}"
    )
    return JSONResponse({"ok": True, "command": command, "server": server, "mode": link["mode"]})


_pair_lock = asyncio.Lock()


@app.post("/api/robot/pair")
async def api_robot_pair(request: Request) -> JSONResponse:
    """一键接入：SSH 到机器人写令牌并重装语音服务。

    原「同步地址到机器人」并入这里 —— install.sh 本来就带着当前连接
    地址重装服务，一次把地址、访问令牌、SSH 信息全部落定，不再分两步点。

    安全边界：目标主机取自登录名（user@host），必须过 robotpair.validate_host
    体检；只执行 robotpair 里的固定命令，前端传什么都不会被拼进 shell；
    SSH 密码只存本机 config.json，永不回显。
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}

    # 只填登录名（user@host）。主机解析出来后立刻写回 robot.host，
    # 这样 lan_ip() 选网卡、局域网地址判断都跟着新机器人走，不再需要
    # 单独的「修改机器人地址」入口。
    user, host, problem = robotpair.parse_login(
        str(body.get("login") or ""),
        default_user=str(cfg.get("robot", "ssh_user", default="bxi") or "bxi"),
    )
    if problem:
        return JSONResponse({"ok": False, "error": problem}, status_code=400)
    port = body.get("port", cfg.get("robot", "ssh_port", default=22))
    remember = bool(body.get("remember", True))

    # 前端已按顶部 SSH 配置传密码；留空时沿用已存 / 本次暂存的
    password = str(body.get("password") or "") or _ssh_password()

    problem = robotpair.validate(host, port, user)
    if problem:
        return JSONResponse({"ok": False, "error": problem}, status_code=400)
    if not password:
        return JSONResponse({
            "ok": False,
            "error": "还没填 SSH 密码",
            "hint": "填一次就行，勾选「记住」下次不用再输。",
        }, status_code=400)
    if _pair_lock.locked():
        return JSONResponse({"ok": False, "error": "上一次接入尚未结束，请稍后再试"}, status_code=429)

    old_host = str(cfg.get("robot", "host", default="") or "").strip()
    if host != old_host:
        cfg.update({"robot": {"host": host}})
        hub.push_log(f"机器人地址已改为 {host}（来自登录名，局域网地址与接入目标已同步）")
    # 换网后地址缓存最多会旧 30 秒，直接写进机器人等于写一个连不上的地址。
    # 每次接入都强制重探一次（旧「同步地址」也是这么做的）。
    lan_ip(force=True)

    # 原「同步地址到机器人」并入本接口 —— 那个按钮每次保存都把电脑端地址
    # 复位成自动探测（pc_ip="")、端口跟随主服务（port=0）。这里保持同一语义：
    # 接入前先复位，免得配置里残留的手工地址被写进机器人，出现"接入成功、机器人离线"。
    was_manual = link_lan_manual()
    cfg.update({"link": {"lan": {"pc_ip": "", "port": 0}}})
    if was_manual:
        hub.push_log("连接地址已复位为自动探测（原手工地址不再生效）")

    # 接入时写进机器人的地址跟着"当前连接方式"走 —— 自动模式仍是
    # "有公网用公网、否则局域网"，与既有判断一致。
    link = link_resolve()
    ws = link["url"]
    if not ws:
        return JSONResponse({
            "ok": False,
            "error": link["error"] or "还没有可用的连接地址",
            "hint": "先在「接入方式与连接地址」里选好接入方式并确认本机地址，再接入。",
        }, status_code=400)

    async with _pair_lock:
        res = await asyncio.to_thread(
            robotpair.pair,
            host=host,
            port=int(port),
            user=user,
            password=password,
            ws_url=ws,
            token=current_token(),
            expected_fingerprint=str(cfg.get("robot", "ssh_fingerprint", default="") or ""),
            # 一键接入写的若已是 wss://<主机名>，机器人必须能解析这个名字。
            # 所以这里和「保存并同步」走同一条规矩：只有开了局域网 TLS 才带 --ip。
            lan_ip=link_sync_lan_ip(),
        )

    if res.get("ok"):
        patch: dict[str, Any] = {"robot": {
            "ssh_user": user,
            "ssh_port": int(port),
            "host": host,
            "ssh_remember": remember,
            # 只有成功才记指纹：指纹不匹配那次返回的是「看到的新值」，写回去等于放行中间人
            "ssh_fingerprint": res.get("fingerprint")
            or str(cfg.get("robot", "ssh_fingerprint", default="") or ""),
        }}
        # 记住才落盘，没勾选只留在进程内存（关掉启动器即失效）
        if remember:
            patch["robot"]["ssh_password"] = password
            _SSH_RUNTIME.update({"login": f"{user}@{host}", "password": ""})
        else:
            patch["robot"]["ssh_password"] = ""
            _SSH_RUNTIME.update({"login": f"{user}@{host}", "password": password})
        cfg.update(patch)
        hub.push_log(
            f"一键接入完成：{user}@{host}，地址与访问令牌已写入"
            + ("，机器人已连接到控制台" if res.get("connected") else "")
        )
    else:
        hub.push_log(f"一键接入失败：{res.get('error') or '未知原因'}", "warn")

    # 地址 / 令牌 / 主机都可能刚变，推一次状态让所有打开的页面同步
    await hub.push_state()
    return JSONResponse(res)


@app.post("/api/robot/provision")
async def api_robot_provision(request: Request) -> JSONResponse:
    """一键配置机器人：解析编号 → 补文件 → 写令牌
    → 装服务 → 体检。

    与 /api/robot/pair 的分工：pair 只写地址与令牌 + 重装服务，适合"机器人没换、
    只改了网络或令牌"；provision 面向**一台新机器**，会把 robot_voice 和表情资源补齐、
    按登录名里的编号写动作话题、顺手开 Linger，最后逐项体检。

    指纹策略在接口层收口：只有登录名里的主机地址与配置里不同（= 换了机器）才
    接受新指纹；同一个地址指纹变了仍然拒绝 —— 那是中间人信号，不能自动放行。
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}

    user, host, problem = robotpair.parse_login(
        str(body.get("login") or ""),
        default_user=str(cfg.get("robot", "ssh_user", default="bxi") or "bxi"),
    )
    if problem:
        return JSONResponse({"ok": False, "error": problem}, status_code=400)

    serial = robotpair.serial_from_host(host)
    if not serial:
        return JSONResponse({
            "ok": False,
            "error": "登录名里没有机器人编号，无法确定动作话题",
            "hint": "写成 用户名@elf3-<编号>.local（例如 bxi@elf3-82.local），"
                    "编号就是机器人机身号。",
        }, status_code=400)

    port = body.get("port", cfg.get("robot", "ssh_port", default=22))
    remember = bool(body.get("remember", True))
    password = str(body.get("password") or "") or _ssh_password()
    problem = robotpair.validate(host, port, user)
    if problem:
        return JSONResponse({"ok": False, "error": problem}, status_code=400)
    if not password:
        return JSONResponse({
            "ok": False,
            "error": "还没填 SSH 密码",
            "hint": "填一次就行，勾选「记住」下次不用再输。",
        }, status_code=400)
    if _pair_lock.locked():
        return JSONResponse({"ok": False, "error": "上一次配置尚未结束，请稍后再试"},
                            status_code=429)

    # 先落主机再算地址 —— lan_ip() 以 robot.host 为探测目标，换了机器人
    # 却沿用旧主机的探测结果，会把上一次网络的电脑地址写进新机器。顺序与接入一致。
    old_host = str(cfg.get("robot", "host", default="") or "").strip()
    if host != old_host:
        cfg.update({"robot": {"host": host}})
        hub.push_log(f"机器人地址已改为 {host}（来自登录名，局域网地址与配置目标已同步）")
    # 换网后缓存可能是上一个网络的地址，配置同样强制重探（与接入一致）
    lan_ip(force=True)

    was_manual = link_lan_manual()
    cfg.update({"link": {"lan": {"pc_ip": "", "port": 0}}})
    if was_manual:
        hub.push_log("连接地址已复位为自动探测（原手工地址不再生效）")

    link = link_resolve()
    ws = link["url"]
    if not ws:
        return JSONResponse({
            "ok": False,
            "error": link["error"] or "还没有可用的连接地址",
            "hint": "先在「接入方式与连接地址」里选好接入方式并确认本机地址。",
        }, status_code=400)

    same_machine = host.strip().lower() == old_host.lower()
    expected = (str(cfg.get("robot", "ssh_fingerprint", default="") or "")
                if same_machine else "")

    async with _pair_lock:
        res = await asyncio.to_thread(
            robotpair.provision,
            host=host,
            port=int(port),
            user=user,
            password=password,
            ws_url=ws,
            token=current_token(),
            expected_fingerprint=expected,
            lan_ip=link_sync_lan_ip(),
        )

    if res.get("ok"):
        patch: dict[str, Any] = {"robot": {
            "host": host,
            "ssh_user": user,
            "ssh_port": int(port),
            "ssh_remember": remember,
            # 只有成功才记指纹：失败那次返回的是"看到的新值"，写回去等于放行中间人
            "ssh_fingerprint": res.get("fingerprint") or expected,
        }}
        # 记住才落盘，没勾选只留在进程内存（关掉启动器即失效）
        if remember:
            patch["robot"]["ssh_password"] = password
            _SSH_RUNTIME.update({"login": f"{user}@{host}", "password": ""})
        else:
            patch["robot"]["ssh_password"] = ""
            _SSH_RUNTIME.update({"login": f"{user}@{host}", "password": password})
        cfg.update(patch)
        hub.push_log(
            f"新机器人配置完成：{user}@{host}（编号 {res.get('serial')}，"
            f"动作话题 {res.get('gateway')}，地址与访问令牌已写入）"
        )
    else:
        hub.push_log(f"新机器人配置失败：{res.get('error') or '未知原因'}", "warn")

    await hub.push_state()
    return JSONResponse(res)


# ---------------- 连接方式 ----------------
_link_lock = asyncio.Lock()

# SSH 信息在进程内的暂存。
#   未勾选「记住登录名和密码」时，登录名和密码只放这里、不落 config.json ——
#   控制台进程结束（启动器手动关闭）就随内存一起消失，符合"只在关闭前有效"。
#   login 为 None 表示本次启动还没有人填过；为 "" 表示刚点过「清空」。
_SSH_RUNTIME: dict[str, Any] = {"login": None, "password": ""}


def _ssh_login() -> str:
    """界面上回填用的登录名。

    只有两种情况才给出内容：
    * 本次运行里填过（保存 / 同步地址都会记下）—— 关掉启动器就随内存消失；
    * 勾选了「记住登录名和密码」（配置里 ssh_remember=True）—— 用用户名 + 机器人地址拼。
    都没满足就留空。以前这里无条件按地址拼，结果没勾选记住时重开启动器只有
    登录名还在、密码是空的，看着像"只记住了一半"。
    """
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
    return runtime or str(cfg.get("robot", "ssh_password", default="") or "")


def _ssh_remember() -> bool:
    return bool(cfg.get("robot", "ssh_remember", default=False))


def _robot_ssh() -> dict[str, Any]:
    """机器人 SSH 连接参数（只在本进程内用，接口不主动打印密码）。

    password 取"暂存 → 本机配置"里第一个有值的，未勾选记住时
    也能正常同步地址 / 切换接入方式；用完即走，不保留长连接。
    """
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
            # 界面只认登录名，user@host 一起给回去，省得前端自己拼
            "login": _ssh_login(),
            "ssh_user": ssh["user"],
            "ssh_port": ssh["port"],
            "ssh_password_set": bool(ssh["password"]),
            # 勾选「记住登录名和密码」后，打开控制台要把两框回填成
            # 已保存的样子（密码默认圆点）。接口本身在登录态后面，只有本机
            # 已登录的浏览器能拿到；不写日志、不进状态推送。
            "ssh_password": ssh["password"],
            "ssh_remember": _ssh_remember(),
        },
        "versions": {"console": CONSOLE_VERSION},
    })


@app.post("/api/link/mode")
async def api_link_mode(request: Request) -> JSONResponse:
    """切换连接方式（局域网 / 公网）。

    跨网隧道跟着模式走，界面上不再有独立的隧道开关：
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

    # 切换必须落到机器人身上才有意义：默认顺手同步一次（改 VOICE_SERVER + 重启）。
    # 明确传 sync=false 时只改本机配置，适合"先改配置、稍后统一同步"的场合。
    result: dict[str, Any] = {"ok": True, "mode": mode, "link": link, "tunnel": tunnel_info}
    if body.get("sync", True) and link["url"]:
        result |= await _sync_robot_server(link["url"], lan_ip=link_sync_lan_ip())
        sync = result.get("sync") or {}
        if not sync.get("ok"):
            result["warning"] = f"配置已切换，但同步到机器人失败：{sync.get('error') or '未知原因'}"
            if mode == "public":
                # 切公网那一刻机器人可能不在局域网（SSH 连不上）。挂起补同步，
                # 看门狗每 60 秒重试 —— 机器人一回到可连的状态就自动拿到新地址，
                # 不用再人肉重新切一次模式。
                hub._tunnel_pending_sync = True
        else:
            hub._tunnel_pending_sync = False
    await hub.push_state()
    return JSONResponse(result)


@app.post("/api/link/lan")
async def api_link_lan(request: Request) -> JSONResponse:
    """保存局域网地址，可选顺手同步到机器人。

    * login = SSH 登录名（user@host），主机写回 robot.host、用户写回
      robot.ssh_user —— 和「一键接入机器人」同一套解析，界面不用再去那边改；
    * password 留空 = 沿用已存密码，填了就更新（只落本机 config.json，永不回显）；
    * 电脑端 IP 恒为自动探测、端口恒跟随主服务，界面不再提供这两个输入框；
    * sync=true 时复用 SSH 通道改机器人端 VOICE_SERVER 并重启服务。

    pc_ip / port / robot_ip 三个字段保留给 API 调用方（探针）兜底，界面不传。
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
        user, host, problem = robotpair.parse_login(login, default_user=old_user)
        if problem:
            return JSONResponse({
                "ok": False, "saved": False, "error": f"登录名：{problem}",
                "hint": "格式是「用户名@机器人地址」，例如 bxi@elf3-119.local；只填主机名也行，用户名沿用上次的。",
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
            # 换了机器人就是换了台机器，旧指纹不能拿来比，重新走一次信任
            robot_patch["ssh_fingerprint"] = ""
        if user:
            robot_patch["ssh_user"] = user
    password = str(body.get("password") or "")
    # 勾选「记住登录名和密码」才落本机配置；没勾只留在进程内存，
    # 控制台进程结束（启动器手动关闭）即失效。不传该字段的老调用方按记住处理。
    remember = body.get("remember")
    remember = True if remember is None else bool(remember)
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
    # 只有在真的做了端口转发时，link.port 才该和 server.port 不一样；
    # 填错的表现是"地址看着对、机器人连不上"，所以这里主动提示一句。
    if port and port != int(cfg.get("server", "port", default=8770)):
        result["warning"] = (
            f"控制台实际监听 {cfg.get('server', 'port', default=8770)}，"
            f"你填的 {port} 只有在做了端口转发时才对"
        )
    if body.get("sync"):
        result |= await _sync_robot_server(link["url"], lan_ip=link_sync_lan_ip())
        result["ok"] = bool(result.get("sync", {}).get("ok"))
    await hub.push_state()
    return JSONResponse(result)


def _ssh_check_once(*, host: str, port: int, user: str, password: str,
                    expected_fingerprint: str) -> dict[str, Any]:
    """真实登录一次机器人并跑一条最小命令（线程池里跑，别堵事件循环）。

    只验「这条 SSH 信息能不能用」，不做任何改动；指纹沿用 robotpair.session
    的语义：配置里有指纹必须一致，没有就接受并记下来（成功后由调用方落配置）。
    """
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
    """按 body 里的登录名/密码真实登录一次机器人，只验证，不改任何配置。

    返回 (上下文, 错误响应)：错误响应非空时调用方直接把它返回给前端。
    指纹沿用 robotpair.session 的语义：同主机必须与已记录的一致，换主机时
    旧指纹不作数（新机器第一次见到的指纹由保存流程写入配置）。
    """
    login = str(body.get("login") or "").strip()
    password = str(body.get("password") or "")
    ssh = _robot_ssh()
    old_host, old_user, old_fp = ssh["host"], ssh["user"], ssh["fingerprint"]

    if login:
        user, host, problem = robotpair.parse_login(login, default_user=old_user or "bxi")
        if problem:
            return None, JSONResponse({
                "ok": False, "error": f"登录名：{problem}",
                "hint": "格式是「用户名@机器人地址」，例如 bxi@elf3-119.local；只填主机名也行，用户名沿用上次的。",
            }, status_code=400)
    else:
        user, host = old_user, old_host
    if not host:
        return None, JSONResponse({
            "ok": False, "error": "请先填写 SSH 登录名",
            "hint": "格式是「用户名@机器人地址」，例如 bxi@elf3-119.local。",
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
    """验证通过后保存 SSH 信息。

    * 记住 = 写本机 config.json，下次打开控制台回填；
    * 不记住 = 只放进程内存，控制台进程结束即失效；
    * 失败一律不动配置 —— 错密码不能把能用的旧配置顶掉。
    """
    ctx, err = await _ssh_verify(body)
    if err is not None:
        return err
    if remember is None:
        remember = bool(body.get("remember", False))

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
    """「确认连接」接口，保留给脚本调用；等价于保存并记住。"""
    body = await _json_body(request)
    return await _ssh_save_impl(body, remember=True)


async def _sync_robot_server(url: str, lan_ip: str = "") -> dict[str, Any]:
    """把目标地址写进机器人并重启服务（复用 SSH，不新增远端逻辑）。

    lan_ip：电脑的局域网地址，只在一个场合传 —— 局域网 TLS 开着、
    机器人要靠 /etc/hosts 把 elf3-console.local 指过来。install.sh 收到 --ip
    才会动 hosts；空串时远端行为与默认行为完全一致。
    """
    ssh = _robot_ssh()
    if not url:
        return {"sync": {"ok": False, "error": "当前链路没有可用地址，请先修复地址再同步"}}
    if not ssh["password"]:
        return {"sync": {"ok": False, "error": "尚未保存 SSH 密码",
                         "hint": "请在「机器人 SSH 配置」中填写密码并保存。"}}
    if _link_lock.locked():
        return {"sync": {"ok": False, "error": "上一次同步尚未结束，请稍后再试"}}
    async with _link_lock:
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
    result = await _sync_robot_server(link["url"], lan_ip=link_sync_lan_ip())
    await hub.push_state()
    sync = result.get("sync") or {}
    return JSONResponse({"ok": bool(sync.get("ok")), **result})


_LAN_CACHE: dict[str, Any] = {"ip": "", "ts": 0.0}


def _usable_lan_ip(ip: str) -> bool:
    """这个地址能不能当作"局域网里机器人连得到"的本机地址。

    要排掉的：
      * 127.0.0.0/8、链路本地、0.0.0.0    —— 本机/无效
      * 198.18.0.0/15                     —— 本机代理（Clash 等）虚拟网段
      * 100.64.0.0/10                     —— Tailscale / CGNAT：机器人连不到
    最后一条是现场事故的来源：本机装 Tailscale 并接管默认路由后，
    8.8.8.8 那条兜底会返回 100.x，一键接入写进机器人的地址在局域网里不通，
    表现是"接入成功、机器人一直离线"。
    """
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if addr.is_loopback or addr.is_link_local or addr.is_unspecified:
        return False
    for blocked in ("198.18.0.0/15", "100.64.0.0/10"):
        if addr in ipaddress.ip_network(blocked):
            return False
    return True


def lan_ip(force: bool = False) -> str:
    """取"通往机器人那块网卡"的本机地址，避免被 VPN/代理虚拟网卡带偏。

    结果缓存 30 秒：这个函数在每次状态推送里都会调用，不能每次都做名字解析。
    socket 用 with 管理，`connect` 抛 OSError 时也会关闭 ——
    以前断网/机器人不在线时每次调用漏一个 fd（snapshot 每次推状态都调它）。
    """
    import socket

    now = time.monotonic()
    if not force and _LAN_CACHE["ip"] and now - _LAN_CACHE["ts"] < 30:
        return str(_LAN_CACHE["ip"])

    targets = [
        cfg.get("robot", "host", default="10.168.11.11"),
        "8.8.8.8",
    ]
    for target in targets:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(1.0)
                sock.connect((target, 9))
                ip = sock.getsockname()[0]
            if ip and _usable_lan_ip(ip):
                _LAN_CACHE.update(ip=ip, ts=now)
                return ip
        except OSError:
            continue
    return _LAN_CACHE["ip"] or "127.0.0.1"


# ---------------- 连接方式 ----------------
# 机器人 → 本机这条腿走哪种网络，统一由 link.mode 决定。
# 这一组函数只做"选地址"，不改任何连接实现 —— 两条老链路的代码路径原样保留。


def link_conf() -> dict[str, Any]:
    return cfg.get("link", default={}) or {}


def link_lan_conf() -> dict[str, Any]:
    return link_conf().get("lan") or {}


def link_lan_host() -> str:
    """局域网模式下机器人该连的本机地址：手填优先，留空才自动探测。

    手动值是这个需求的落点：换网后 DHCP 给的本机地址变了，自动探测会跟着变，
    但机器人端已经写死的地址不会 —— 那种场合就该手填。
    """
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


def link_urls() -> dict[str, str]:
    """两条链路各自的 ws 地址（公网为空串表示没有公网地址）。

    link.lan.tls 打开后「局域网」给的是 wss://<主机名>:<tls_port>/robot
    （本机 Caddy 终结 TLS）。地址里用主机名不用 IP —— 证书 SAN 里只有主机名，
    换 IP 时只改机器人 /etc/hosts 那一行，证书不用重签。
    判断全在 netlink 里，这里只把 link.lan 整段交过去。
    """
    port = link_port()
    return {
        "lan": netlink.lan_url(link_lan_host(), port, link_lan_conf()),
        # 手动填公网地址的功能已删，公网地址只来自正在运行的自动隧道
        "public": ws_url(hub.tunnel.public_url),
    }


def link_resolve() -> dict[str, Any]:
    """按当前 mode 选出机器人要连的地址（含失败原因）。"""
    mode = str(link_conf().get("mode") or "")
    urls = link_urls()
    result = netlink.resolve(
        mode,
        lan_url=urls["lan"],
        public_url=urls["public"],
    )
    result["urls"] = urls
    result["configured"] = mode
    result["pc_lan_ip"] = link_lan_host()
    result["lan_manual"] = link_lan_manual()
    result["port"] = link_port()
    return result


def link_sync_lan_ip() -> str:
    """同步地址时要不要顺手在机器人 /etc/hosts 里写一行。

    只有开了局域网 TLS 才需要：证书 SAN 是主机名 elf3-console.local，机器人
    必须把这个名字解析到电脑的局域网地址。明文链路一律返回空串 —— 没开 TLS
    还去写 hosts，等于给每次同步平白加一步 sudo，多一个失败点。
    """
    enabled, _name, _port = netlink.lan_tls_conf(link_lan_conf())
    return link_lan_host() if enabled else ""


def _link_snapshot() -> dict[str, Any]:
    """状态快照里的轻量链路信息（纯计算，不碰网络 / SSH）。

    多一个 tls 块：界面靠它显示 wss / ws、证书 SAN、剩余天数、指纹。
    tlsinfo 自己按配置缓存 60 秒，每次推状态都读它也不会一直开文件。
    """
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


# ---------------- WebSocket ----------------
def robot_token(ws: WebSocket) -> str:
    """优先读 Authorization 头（不进日志），兼容旧的 ?token= 写法。"""
    header = ws.headers.get("authorization") or ""
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return ws.query_params.get("token", "")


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
    """控制台实际监听的地址。

    TLS 开着就不许留明文旁路：config 里的 0.0.0.0 是旧配置常见的默认值，
    照它绑下去局域网照样能直连 8770 —— 机器人或浏览器绕开 Caddy 就还原成明文，
    「都走 wss」等于白做。这种时候强制只听回环：对外只剩 8443 一个入口，
    本机调试、以及证书坏了要抢救，还是 http://127.0.0.1:8770 这一条路。
    手填了具体地址的（不是通配）就按填的来，那是人明确要的。
    """
    host = str(cfg.get("server", "host", default="0.0.0.0") or "")
    if netlink.lan_tls_conf(link_lan_conf())[0] and host in ("", "0.0.0.0", "::", "[::]"):
        return "127.0.0.1"
    return host


if __name__ == "__main__":
    host = bind_host()
    port = int(cfg.get("server", "port", default=8770))
    if host != str(cfg.get("server", "host", default="0.0.0.0") or ""):
        print(f"TLS 已启用：控制台只监听 {host}:{port}，对外请走 Caddy 8443", flush=True)
    uvicorn.run(app, host=host, port=port, log_level="info")
