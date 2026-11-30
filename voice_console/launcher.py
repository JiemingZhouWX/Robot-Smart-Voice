"""实时语音控制台 —— 启动器

把 run.bat 收进浏览器里，别再对着黑窗口抄令牌：

    双击「打开控制台.bat」
        → 浏览器自动弹出启动器（127.0.0.1:8771）
        → 一级菜单：启动 / 停止服务，服务在跑时可进入令牌页
        → 二级菜单：点一下才显示令牌，10 秒后自动隐藏，复制后返回继续启停
        → 「打开控制台」进入 8770 登录页，粘贴令牌进主页
        → 没登录过时先落到令牌页，停在那儿等复制；已登录（7 天会话）直接进控制台

设计边界（很重要，别越界）：
* 只监听 127.0.0.1:8771，不对外暴露，也不参与主服务的鉴权体系。
* /api/status 不下发明文令牌，只回 token_set；要值必须点一下，
  走 POST /api/token/reveal（要求 Host 是回环名 + X-Requested-With）。
  监听回环挡不住 DNS rebinding，Host 校验才挡得住，别把这两条去掉。
* console_authed 只把浏览器带来的 vc_session 转给控制台公开接口核对，
  用来决定「要不要先落令牌页」；它不是鉴权，也不缓存会话内容。
* 主服务的 stdout/stderr 全部写进 data/service.log，只有「错误行」回传前端，
  正常输出不下发——这样界面上永远不会出现一串没人看的 INFO。
* 主服务是独立进程：启动器被关掉、崩掉，都不影响已经在跑的控制台。
* 不改主服务的登录流程、鉴权、握手协议；登录页仍要手动粘贴令牌。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import suppress
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse
from urllib.request import ProxyHandler, Request, build_opener
import mimetypes

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CONFIG_PATH = DATA_DIR / "config.json"
LOG_PATH = DATA_DIR / "service.log"
LAUNCHER_LOG = DATA_DIR / "launcher.log"
UI_DIR = BASE_DIR / "launcher"

LAUNCHER_VERSION = "2.1.3"
# 启动器页脚不再显示自己那一枚版本号 —— 界面上只留一个版本号，就是控制台的。
# 直接读 app.py 的 CONSOLE_VERSION（前 8 KB 足够），按 mtime 缓存；读不到才退回
# LAUNCHER_VERSION，宁可显示旧号也不显示空白。
CONSOLE_APP = BASE_DIR / "app.py"
HOST = "127.0.0.1"
PORT = 8771
DEFAULT_CONSOLE_PORT = 8770
READY_TIMEOUT = 45.0
# 启动器的接口只收很小的 JSON（最多几个字段）。超过这个长度直接 413，
# 不再"读一半、留一半"。
MAX_POST_BYTES = 4096

# 安全边界：只认本机名，挡住 DNS rebinding。
# 恶意网页可以把自己的域名重新解析到 127.0.0.1，浏览器此时认为「同源」，
# 于是能 fetch 启动器的接口——监听回环地址挡不住这一招，Host 头才挡得住。
ALLOWED_HOSTNAMES = {"127.0.0.1", "localhost", "[::1]", "::1"}
CLIENT_HEADER = "X-Requested-With"
CLIENT_HEADER_VALUE = "elf3-launcher"

# 控制台的登录会话 Cookie（app.py 的 SESSION_COOKIE）。Cookie 不区分端口，
# 所以浏览器访问 8771 时也会把它带过来；启动器只把它转给控制台的公开接口核对，
# 用来判断「访问令牌到底输过没有」，不读、不解析、不落盘会话内容。
SESSION_COOKIE = "vc_session"


def host_allowed(header: str, port: int) -> bool:
    """Host 头必须是回环名（可带本机端口），其余一律拒绝。"""
    value = (header or "").strip().lower()
    if not value:
        return False
    if value.startswith("["):                     # [:1]:8771
        name, _, rest = value.partition("]")
        name += "]"
        port_part = rest[1:] if rest.startswith(":") else ""
    else:
        name, sep, port_part = value.rpartition(":")
        if not sep:                               # 没写端口
            name, port_part = value, ""
    if port_part and port_part != str(port):
        return False
    return name in ALLOWED_HOSTNAMES

# 本机有系统代理（127.0.0.1:xxxxx），探测本机端口必须绕开代理，否则连不上
_opener = build_opener(ProxyHandler({}))
_opener.addheaders = [("User-Agent", f"elf3-launcher/{LAUNCHER_VERSION}")]

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ---------------------------------------------------------------------------
# 日志（pythonw 没有控制台，一切落到 data/launcher.log）
# ---------------------------------------------------------------------------
_log_lock = threading.Lock()


def log(message: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}\n"
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with _log_lock:
            with open(LAUNCHER_LOG, "a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 主服务探测
# ---------------------------------------------------------------------------
def console_port() -> int:
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        port = int((data.get("server") or {}).get("port") or DEFAULT_CONSOLE_PORT)
        return port if 0 < port < 65536 else DEFAULT_CONSOLE_PORT
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return DEFAULT_CONSOLE_PORT


def console_url() -> str:
    return f"http://127.0.0.1:{console_port()}/"


# 页面底部那枚版本号跟控制台（app.py 的 CONSOLE_VERSION）走。
# 读文件头部而不是 import app：import 会把 aiohttp 整个应用拉起来，启动器不该背这个。
_version_cache = {"mtime": -1.0, "value": LAUNCHER_VERSION}


def console_version() -> str:
    try:
        stat = CONSOLE_APP.stat()
    except OSError:
        return LAUNCHER_VERSION
    if _version_cache["mtime"] == stat.st_mtime:
        return _version_cache["value"]
    try:
        with CONSOLE_APP.open("r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(8192)
    except OSError:
        return LAUNCHER_VERSION
    match = re.search(r'^CONSOLE_VERSION\s*=\s*"([0-9][^"]*)"', head, re.MULTILINE)
    value = match.group(1) if match else LAUNCHER_VERSION
    _version_cache["mtime"] = stat.st_mtime
    _version_cache["value"] = value
    return value


def console_up(timeout: float = 0.8) -> bool:
    """/api/auth/status 是公开接口，返回 200 即视为主服务就绪。"""
    try:
        with _opener.open(f"{console_url()}api/auth/status", timeout=timeout) as resp:
            return int(getattr(resp, "status", 0) or 0) == 200
    except Exception:  # noqa: BLE001 —— 连不上就是没起来，不需要区分原因
        return False


def console_authed(cookie_header: str) -> bool:
    """这台浏览器在控制台登录过吗（即"访问令牌已输入"）。

    会话本身就是服务端内存里的，Cookie 有没有过期只有控制台自己知道，
    所以把 vc_session 原样转给 /api/auth/status 核一遍，别的 Cookie 一个都不带。
    控制台没起来 / 没登录 / 时间对不上，一律按「没登录」处理 ——
    最坏结果只是多点一次令牌页，不会把一个没登录的人当成已登录。
    """
    sid = ""
    for part in (cookie_header or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == SESSION_COOKIE and value:
            sid = value.strip()
            break
    if not sid:
        return False
    request = Request(f"{console_url()}api/auth/status",
                      headers={"Cookie": f"{SESSION_COOKIE}={sid}"})
    try:
        with _opener.open(request, timeout=0.6) as resp:
            return bool(json.loads(resp.read().decode("utf-8")).get("authed"))
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# 局域网 TLS：Caddy 也归启动器管
# ---------------------------------------------------------------------------
# 为什么不让 bat 去起 Caddy：bat 里 `start` 出来的窗口，启动器既不知道 PID、
# 也没法收掉 —— 点「停止并退出」之后 8443 还在听，机器人在那儿空转 502。
# 归启动器管之后，启停是一个整体：一键起（Caddy + 控制台），一键收（全下）。
# Caddy 不再依赖打包文件夹外面的 .workbuddy/bin。
# 查找顺序（第一个存在的就用）：
#   1. 环境变量 ELF3_CADDY —— 手工指定，排障时用；
#   2. voice_console/tools/caddy.exe —— 随程序一起打包，整包拷贝即自带；
#   3. <包根>/runtime/caddy/caddy.exe —— 一键安装器可能落在这里；
#   4. <仓库根>/.workbuddy/bin/caddy.exe —— 开发机老布局，保持兼容；
#   5. PATH 里的 caddy。
def _caddy_candidates() -> list[Path]:
    out: list[Path] = []
    env_value = (os.getenv("ELF3_CADDY") or "").strip().strip('"')
    if env_value:
        out.append(Path(env_value))
    out += [
        BASE_DIR / "tools" / "caddy.exe",
        BASE_DIR.parent / "runtime" / "caddy" / "caddy.exe",
        BASE_DIR.parent / ".workbuddy" / "bin" / "caddy.exe",
    ]
    found = shutil.which("caddy")
    if found:
        out.append(Path(found))
    return out


def find_caddy() -> Path:
    candidates = _caddy_candidates()
    for path in candidates:
        if path.is_file():
            return path
    return candidates[0] if candidates else BASE_DIR / "tools" / "caddy.exe"


CADDY_BIN = find_caddy()
CADDY_CONF = DATA_DIR / "caddy" / "Caddyfile"
CADDY_LOG = DATA_DIR / "caddy.log"
CADDY_PORT = 8443          # 只用于探活，真正的监听地址在 Caddyfile 里
CADDY_BOOT_TIMEOUT = 12.0


def tls_enabled() -> bool:
    """config.json 里的 link.lan.tls。读不到就当没开（与未开启 TLS 时一致）。"""
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return bool(((data.get("link") or {}).get("lan") or {}).get("tls"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return False


def port_up(port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((HOST, port), timeout=timeout):
            return True
    except OSError:
        return False


def caddy_up(timeout: float = 0.35) -> bool:
    return port_up(CADDY_PORT, timeout)


def start_caddy() -> dict:
    """TLS 开着就把 Caddy 拉起来；已经有人起着就直接复用。"""
    if not tls_enabled():
        return {"ok": True, "skipped": True}
    if caddy_up():
        log("Caddy 已在运行，复用")
        return {"ok": True, "reused": True}
    if not CADDY_BIN.is_file():
        return {"ok": False, "error": "缺少加密服务组件，无法启用链路加密访问"}
    if not CADDY_CONF.is_file():
        return {"ok": False, "error": "缺少加密服务配置，无法启用链路加密访问"}

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        sink = open(CADDY_LOG, "ab", buffering=0)
    except OSError:
        sink = subprocess.DEVNULL
    # 证书目录不再写死在 Caddyfile 里（那是绝对路径，换电脑就废），
    # 改由这里注入；Caddyfile 里的 {$ELF3_TLS_DIR:./data/tls} 负责兜底。
    env = os.environ.copy()
    env["ELF3_TLS_DIR"] = str(DATA_DIR / "tls")
    try:
        proc = subprocess.Popen(
            [str(CADDY_BIN), "run", "--config", str(CADDY_CONF)],
            cwd=str(BASE_DIR),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=sink,
            # 证书自动续期的信息全在这份日志里，排查 TLS 先看它
            stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW,
        )
    except OSError as exc:
        log(f"Caddy 启动失败：{exc}")
        return {"ok": False, "error": "加密服务启动失败，请稍后重试"}
    finally:
        if hasattr(sink, "close"):
            with suppress(OSError):
                sink.close()

    deadline = time.time() + CADDY_BOOT_TIMEOUT
    while time.time() < deadline:
        if caddy_up(0.4):
            with S.lock:
                S.caddy = proc
            log(f"Caddy 已就绪（PID {proc.pid}，8443）")
            return {"ok": True}
        if proc.poll() is not None:
            log(f"Caddy 退出，返回码 {proc.returncode}；看 {CADDY_LOG}")
            return {"ok": False,
                    "error": f"加密服务启动后立刻退出（返回码 {proc.returncode}），请查看本机日志"}
        time.sleep(0.3)

    with suppress(OSError):
        proc.kill()
    log("等 Caddy 就绪超时")
    return {"ok": False, "error": f"加密服务超过 {int(CADDY_BOOT_TIMEOUT)} 秒没有就绪"}


def stop_caddy() -> dict:
    """收掉 Caddy。只认自己起的那个，别人起的动管理口。"""
    with S.lock:
        proc, ours = S.caddy, S.caddy is not None
    if ours and proc is not None:
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, creationflags=CREATE_NO_WINDOW, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            log(f"停 Caddy 失败：{exc}")
        with S.lock:
            S.caddy = None
        # 等端口真的松手，否则紧接着的"重启"会撞端口
        for _ in range(20):
            if not caddy_up(0.2):
                break
            time.sleep(0.2)
        log("Caddy 已停止")
        return {"ok": True}

    if caddy_up(0.3):
        # 不是本启动器起的（比如手工 caddy run）：走管理口收，收不掉就不硬杀
        try:
            subprocess.run([str(CADDY_BIN), "stop"], capture_output=True,
                           timeout=8, creationflags=CREATE_NO_WINDOW, check=False)
            log("Caddy（非本启动器起的）已通过管理口停止")
            return {"ok": True}
        except (OSError, subprocess.SubprocessError) as exc:
            log(f"外部 Caddy 停止失败：{exc}")
            return {"ok": False, "error": str(exc)}
    return {"ok": True, "idle": True}


def read_token() -> str:
    """令牌以 data/config.json 为准（主服务启动时可能刚轮换过）。"""
    for _ in range(8):
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            token = str((data.get("server") or {}).get("token") or "").strip()
            if token:
                return token
        except (OSError, json.JSONDecodeError):
            pass
        time.sleep(0.12)
    return ""


def link_mode() -> str:
    """config.json 里的 link.mode（空串=自动 / lan / public），退出提示要用。"""
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return str(((data.get("link") or {}).get("mode")) or "").strip()
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return ""


def ensure_default_mode() -> None:
    """首次进入控制台时，连接方式默认落成局域网。

    老配置里 link.mode 是空串（自动：有公网地址优先公网）。隧道随
    公网模式自动开关，「自动」失去了存在的场景 —— 从来没在界面上选过模式的
    配置，第一次由启动器拉起控制台时固定成局域网；用户明确选过
    （lan / public）的配置一个字都不动。调用时机放在确认控制台未运行之后，
    避免和运行中的控制台写配置打架。
    """
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return
    link = data.get("link")
    if not isinstance(link, dict):
        link = {}
    if str(link.get("mode") or "").strip() != "":
        return
    link["mode"] = "lan"
    data["link"] = link
    try:
        CONFIG_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        log("连接方式从未设置，默认使用局域网")
    except OSError as exc:
        log(f"写入默认连接方式失败：{exc}")


def close_tunnel_if_public() -> dict:
    """公网模式下，停控制台之前先收跨网隧道。

    隧道进程（cloudflared）是控制台的子进程，taskkill /T 理论上会一并收掉；
    但走控制台自己的 /api/tunnel/stop 退得更干净（terminate + wait）。
    失败不拦退出 —— 停服务时子进程仍会被收掉，只是界面要给一句明确提示。
    """
    if link_mode() != "public":
        return {"attempted": False}
    token = read_token()
    if not token or not console_up(0.4):
        # 控制台不在 / 没读到令牌：隧道多半已随上次停止收掉，没必要拦着退出
        return {"attempted": False}
    request = Request(
        f"{console_url()}api/tunnel/stop",
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with _opener.open(request, timeout=8) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        return {
            "attempted": True,
            "ok": bool(body.get("ok")),
            "was_running": bool(body.get("was_running")),
        }
    except Exception as exc:  # noqa: BLE001
        log(f"收跨网隧道失败：{exc}")
        return {"attempted": True, "ok": False, "error": str(exc)[:120]}


# 日志里的令牌是脱敏的（前4…后4），所以只认 ≥16 位的完整令牌：
# 脱敏串带省略号，字符类里没有 … ，匹配不出来也就不会被当成令牌用。
TOKEN_RE = re.compile(r"访问令牌[:：]\s*([A-Za-z0-9_-]{16,})")


def token_from_log() -> str:
    try:
        text = LOG_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    hits = TOKEN_RE.findall(text)
    return hits[-1] if hits else ""


# ---------------------------------------------------------------------------
# 输出过滤：只留错误
# ---------------------------------------------------------------------------
ERROR_RE = re.compile(
    r"traceback|error|critical|fatal|exception|errno|failed|refused|denied|"
    r"cannot|can't|could not|not found|no module named|not recognized|"
    r"错误|失败|异常|拒绝|无法|找不到|未找到|被占用|已被占用|不可用|崩溃|拒绝连接",
    re.IGNORECASE,
)

# 这些是 conda activate 的固定噪声，不是真错误，别吓人
NOISE = (
    "The system cannot find the path specified",
    "系统找不到指定的路径",
    "Press any key to continue",
    "请按任意键继续",
)

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def interesting(line: str) -> bool:
    text = ANSI_RE.sub("", line).strip()
    if not text:
        return False
    if any(item in text for item in NOISE):
        return False
    return bool(ERROR_RE.search(text))


def push_error(line: str) -> None:
    text = ANSI_RE.sub("", line).strip()[:400]
    with S.lock:
        if text not in S.errors:
            S.errors.append(text)
            del S.errors[:-12]


def collect_errors() -> None:
    """只读本次启动新增的日志，按行边界切，避免半行乱码。"""
    try:
        size = LOG_PATH.stat().st_size
    except OSError:
        return
    with S.lock:
        start = S.log_pos
    if size <= start:
        return
    try:
        with open(LOG_PATH, "rb") as fh:
            fh.seek(start)
            chunk = fh.read(size - start)
    except OSError:
        return
    cut = chunk.rfind(b"\n")
    if cut < 0:
        return
    complete = chunk[: cut + 1]
    with S.lock:
        S.log_pos = start + len(complete)
    for raw in complete.decode("utf-8", "replace").splitlines():
        if interesting(raw):
            push_error(raw)


# ---------------------------------------------------------------------------
# 状态机：idle → starting → running / failed
# ---------------------------------------------------------------------------
class State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.phase = "idle"
        self.token = ""
        self.errors: list[str] = []
        self.message = ""
        self.proc: subprocess.Popen | None = None
        self.ours = False          # 是否由本启动器拉起（决定能不能 stop）
        # Caddy 同样是孩子：只收自己起的那个，别人的留给别人
        self.caddy: subprocess.Popen | None = None
        self.log_pos = 0
        self.since = 0.0
        self.elapsed = 0.0
        self.steps = {"spawn": False, "ready": False, "token": False}


S = State()


def snapshot(authed: bool = False) -> dict:
    with S.lock:
        if S.phase == "starting" and S.since:
            elapsed = round(time.time() - S.since, 1)
        else:
            elapsed = S.elapsed
        return {
            "phase": S.phase,
            # 状态接口不再带明文令牌，只给「有没有」。
            # 想拿到值必须走 POST /api/token/reveal（带自定义头，跨站发不出来）。
            "token_set": bool(S.token),
            # 这台浏览器在控制台有没有有效会话（令牌输过没）。
            # 只影响「打开控制台」要不要先落令牌页，不参与任何鉴权判断。
            "console_authed": bool(authed),
            "errors": list(S.errors),
            "message": S.message,
            "steps": dict(S.steps),
            "elapsed": elapsed,
            "ours": S.ours,
            # 连接方式（lan / public / 空=自动），退出提示据此说明隧道
            "link_mode": link_mode(),
            "console": {"port": console_port(), "url": console_url()},
            # 界面不需要它，但排障时要一眼看出「TLS 到底该开不该开、Caddy 活着没」
            "tls": {"enabled": tls_enabled(),
                    "caddy": S.caddy is not None or caddy_up(0.05)},
            # 与控制台同一个版本号，界面上不再出现第二个版本
            "version": console_version(),
        }


def probe(authed: bool = False) -> dict:
    """页面加载时先问一句：是不是已经在跑了？"""
    with S.lock:
        phase = S.phase
    if phase in ("starting", "failed"):
        return snapshot(authed)
    if console_up(0.4):
        token = read_token()
        with S.lock:
            S.phase = "running"
            S.token = token or S.token
            S.steps = {"spawn": True, "ready": True, "token": bool(S.token)}
        return snapshot(authed)
    with S.lock:
        if S.phase == "running":
            S.phase = "idle"
            S.token = ""
            S.steps = {"spawn": False, "ready": False, "token": False}
    return snapshot(authed)


def mark_failed(message: str) -> None:
    with S.lock:
        S.phase = "failed"
        S.message = message
        S.elapsed = round(time.time() - S.since, 1)
        if not S.errors:
            S.errors.append("没有捕获到错误行。可打开 data/service.log 查看完整输出。")


def _wait_ready(proc: subprocess.Popen) -> None:
    deadline = time.time() + READY_TIMEOUT
    while time.time() < deadline:
        time.sleep(0.35)
        collect_errors()
        if console_up(0.6):
            token = read_token() or token_from_log()
            with S.lock:
                S.phase = "running"
                S.token = token
                S.message = ""
                S.elapsed = round(time.time() - S.since, 1)
                S.steps = {"spawn": True, "ready": True, "token": bool(token)}
            log(f"主服务已就绪，令牌长度 {len(token)}")
            return
        code = proc.poll()
        if code is not None:
            # 父 cmd 退出：可能只是 pause 拿到 EOF，再确认一次
            time.sleep(0.7)
            collect_errors()
            if console_up(0.8):
                token = read_token() or token_from_log()
                with S.lock:
                    S.phase = "running"
                    S.token = token
                    S.message = ""
                    S.elapsed = round(time.time() - S.since, 1)
                    S.steps = {"spawn": True, "ready": True, "token": bool(token)}
                log("主服务已就绪（run.bat 外壳已退出）")
                return
            mark_failed(
                "run.bat 执行结束，但服务没有起来（常见原因：端口已被占用）"
                if code == 0 else f"run.bat 退出码 {code}，服务没有起来"
            )
            log(f"启动失败，退出码 {code}")
            return
    mark_failed(f"等待服务就绪超过 {int(READY_TIMEOUT)} 秒")
    log("等待就绪超时")


def launch() -> dict:
    """拉起控制台服务。

    状态在函数入口就落成 starting，再去做「起 Caddy / 探端口 / 拉 run.bat」
    这些几百毫秒到一两秒的活。以前要等这些做完才置位，页面 600 ms 一次的轮询
    会在这段空档里读到 idle，按钮就闪回一次「启动」，再跳回「启动中」。
    """
    with S.lock:
        if S.phase == "starting":
            return {"ok": True, "phase": "starting"}
        S.phase = "starting"
        S.errors = []
        S.message = "正在启动…"
        S.token = ""
        S.since = time.time()
        S.elapsed = 0.0
        S.steps = {"spawn": False, "ready": False, "token": False}

    try:
        # TLS 开着就先起 Caddy —— 机器人连的是 8443，控制台只管回环。
        # 起不来也不拦着控制台：本机还能用，错误写到页面上，别让人连日志都看不到。
        caddy = start_caddy()
        if not caddy.get("ok"):
            push_error("局域网 TLS 没起来：" + str(caddy.get("error") or "未知原因"))

        # 不直接相信 S.phase == "running"：服务可能已经退了，用一次真实探测确认
        if console_up(1.2):
            token = read_token()
            with S.lock:
                S.phase = "running"
                S.token = token
                S.errors = []
                S.message = ""
                S.ours = False
                S.elapsed = 0.0
                S.steps = {"spawn": True, "ready": True, "token": bool(token)}
            log("主服务已在运行，直接复用")
            return {"ok": True, "phase": "running", "reused": True}

        # 确认控制台没在跑之后、拉起之前，把没选过的连接方式落成局域网
        ensure_default_mode()

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        try:
            stat = LOG_PATH.stat()
            start_pos = stat.st_size
        except OSError:
            start_pos = 0

        with S.lock:
            S.log_pos = start_pos

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"   # 输出重定向到文件时默认 locale 编码，必须钉死
        env["PYTHONUNBUFFERED"] = "1"

        try:
            sink = open(LOG_PATH, "ab", buffering=0)
        except OSError:
            sink = subprocess.DEVNULL

        try:
            proc = subprocess.Popen(
                ["cmd", "/c", "run.bat"],
                cwd=str(BASE_DIR),
                stdin=subprocess.DEVNULL,
                stdout=sink,
                stderr=subprocess.STDOUT,
                env=env,
                creationflags=CREATE_NO_WINDOW,
            )
        except OSError as exc:
            with S.lock:
                S.errors = [f"无法执行 run.bat：{exc}"]
            mark_failed("run.bat 启动失败")
            log(f"Popen 失败：{exc}")
            return {"ok": False, "phase": "failed", "error": str(exc)}
        finally:
            # 子进程已经继承了这个句柄，父进程必须关掉。
            # 以前每次"启动服务"漏一个 fd；Windows 上还会一直独占 service.log，
            # 日志既不能轮转也不能删除。
            if hasattr(sink, "close"):
                with suppress(OSError):
                    sink.close()

        with S.lock:
            S.proc = proc
            S.ours = True
            S.steps["spawn"] = True

        log(f"已拉起 run.bat，PID {proc.pid}")
        threading.Thread(target=_wait_ready, args=(proc,), daemon=True).start()
        return {"ok": True, "phase": "starting"}
    except Exception as exc:  # noqa: BLE001
        # 入口已经把状态置成 starting；这里必须收尾，否则按钮会一直转下去
        with S.lock:
            S.errors = [f"启动器内部错误：{exc}"]
        mark_failed("启动器内部错误")
        log(f"launch 异常：{exc}")
        return {"ok": False, "phase": "failed", "error": str(exc)}


def stop(and_quit: bool = False) -> dict:
    """停掉控制台服务。

    and_quit=True 时顺带把启动器自己送走——界面上的圆形「停止并退出」就是一次调用，
    省得停完服务还得再找地方关窗口。
    """
    with S.lock:
        proc, ours = S.proc, S.ours
    if not ours or proc is None:
        return {"ok": False, "error": "控制台不是由启动器拉起的，请在启动它的窗口里关闭"}
    # 公网模式下先把跨网隧道收干净再停服务；结果随返回值带给界面，
    # 成功在退出提示里说明，失败给出明确原因。
    tunnel = close_tunnel_if_public()
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                creationflags=CREATE_NO_WINDOW,
                check=False,
            )
        else:
            proc.terminate()
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": f"停止失败：{exc}"}

    for _ in range(20):
        if not console_up(0.3):
            break
        time.sleep(0.3)

    with S.lock:
        S.phase = "idle"
        S.token = ""
        S.errors = []
        S.message = ""
        S.ours = False
        S.proc = None
        S.steps = {"spawn": False, "ready": False, "token": False}
    # 控制台一走，8443 就只剩 502，留着 Caddy 只会让机器人空转。
    # 启停当成一个整体：起就一起起，停就一起停。
    stop_caddy()
    log("主服务已停止")
    if and_quit:
        threading.Thread(target=_exit_soon, daemon=True).start()
    return {"ok": True, "quitting": and_quit, "tunnel": tunnel}


def _exit_soon(delay: float = 0.8) -> None:
    """等 HTTP 响应先发出去，再结束进程。

    pythonw 没有控制台，也没有需要收尾的资源（服务已先停掉），
    直接 os._exit 比 serve_forever + shutdown 更干脆，不会残留线程。
    """
    time.sleep(delay)
    log("启动器退出（界面触发）")
    os._exit(0)


def quit_launcher(force: bool = False) -> dict:
    """一步全清：先停控制台服务，再退出启动器自己。

    force=False 时，若服务在跑但不是本启动器拉起的，会拒绝并回 blocked，
    让界面再确认一次——否则退出后就只能去任务管理器收尾了。
    """
    with S.lock:
        proc, ours = S.proc, S.ours
    stopped = False
    tunnel: dict = {}
    if ours and proc is not None:
        result = stop()
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error") or "停止服务失败"}
        stopped = True
        tunnel = result.get("tunnel") or {}
    elif console_up(0.3) and not force:
        return {
            "ok": False,
            "blocked": True,
            "error": "控制台仍在运行，且不是由本启动器拉起（退出后只能到原窗口关闭）",
        }

    # 走到这里没停过控制台（已经是停的 / force 强退）：Caddy 还是要收，
    # 否则启动器退出了，8443 还挂着，下次起会撞端口。
    if not stopped:
        stop_caddy()

    threading.Thread(target=_exit_soon, daemon=True).start()
    return {"ok": True, "stopped": stopped, "tunnel": tunnel}


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = f"elf3-launcher/{LAUNCHER_VERSION}"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        return   # 启动器自己的访问日志没人看，别写了

    # -- 访问闸门 --
    _reveal_lock = threading.Lock()
    _reveal_last = 0.0

    def _guard(self) -> bool:
        """两道闸：Host 必须是回环名；POST 必须带自定义头。

        自定义头会让浏览器先发 CORS 预检，而本服务不返回任何 CORS 头，
        预检必然失败——跨站请求连发都发不出去，顺带把 CSRF 也挡了。
        """
        host = self.headers.get("Host", "")
        if not host_allowed(host, self.server.server_port):
            log(f"拒绝非回环 Host：{host!r} {self.command} {self.path}")
            self._json({"ok": False, "error": "forbidden host"}, 403)
            return False
        if self.command == "POST":
            if (self.headers.get(CLIENT_HEADER) or "").strip() != CLIENT_HEADER_VALUE:
                log(f"拒绝缺少 {CLIENT_HEADER} 的写请求：{self.path}")
                self._json({"ok": False, "error": "missing client header"}, 403)
                return False
        return True

    def _reveal_token(self) -> None:
        """用户点了才给明文令牌。Host / 自定义头已在 _guard 里验过。"""
        now = time.monotonic()
        with Handler._reveal_lock:
            if now - Handler._reveal_last < 1.0:
                self._json({"ok": False, "error": "点得有点快，稍等一下"}, 429)
                return
            Handler._reveal_last = now
        token = read_token() or S.token
        if not token:
            self._json({"ok": False, "error": "没读到访问令牌，请重启控制台后再试"}, 404)
            return
        log(f"令牌已在前端揭示（{len(token)} 位）")
        self._json({"ok": True, "token": token, "length": len(token)})

    # -- 工具 --
    def _authed(self) -> bool:
        """这次请求带来的控制台会话还算数吗（给前端决定要不要先落令牌页）。"""
        return console_authed(self.headers.get("Cookie", ""))

    def _send(self, code: int, body: bytes, ctype: str,
              extra: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data: dict, code: int = 200) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _file(self, name: str) -> None:
        rel = unquote(name).lstrip("/") or "index.html"
        target = (UI_DIR / rel).resolve()
        # 字符串前缀判断会把 .../launcher_backup/x 也放进来，
        # 必须按路径父子关系判断。
        try:
            inside = target.is_relative_to(UI_DIR.resolve())
        except (AttributeError, ValueError):
            inside = str(target).startswith(str(UI_DIR.resolve()) + os.sep)
        if not inside or not target.is_file():
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self._send(200, target.read_bytes(), ctype)

    # -- 路由 --
    def do_GET(self) -> None:  # noqa: N802
        if not self._guard():
            return
        path = urlparse(self.path).path
        if path == "/api/ping":
            self._json({"ok": True, "app": "elf3-launcher", "version": LAUNCHER_VERSION})
        elif path == "/api/status":
            self._json({"ok": True, "state": probe(self._authed())})
        elif path in ("/", "/index.html"):
            self._file("index.html")
        elif path.startswith("/static/"):
            self._file(path[8:])
        else:
            self._file(path)

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard():
            return
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        # HTTP/1.1 长连接下只读 4096 字节会把剩余字节留成下一个
        # 请求的起始行，后续请求全部错位。超限直接 413 并关闭连接。
        if length > MAX_POST_BYTES:
            self.close_connection = True
            body = json.dumps({"ok": False, "error": "请求体过大"}, ensure_ascii=False).encode("utf-8")
            self._send(413, body, "application/json; charset=utf-8",
                       {"Connection": "close"})
            return
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}

        if path == "/api/token/reveal":
            self._reveal_token()
        elif path == "/api/launch":
            result = launch()
            self._json({"ok": True, "state": snapshot(self._authed()), **result})
        elif path == "/api/stop":
            result = stop(and_quit=bool(payload.get("quit")))
            self._json({**result, "state": snapshot(self._authed())})
        elif path == "/api/quit":
            result = quit_launcher(bool(payload.get("force")))
            self._json({**result, "state": snapshot(self._authed())})
        else:
            self._json({"ok": False, "error": "unknown endpoint"}, 404)


def already_running() -> bool:
    # app 标识沿用 elf3-launcher：更早的启动器进程可能还在跑，改名会认不出来进而抢端口
    try:
        with _opener.open(f"http://{HOST}:{PORT}/api/ping", timeout=0.6) as resp:
            return json.loads(resp.read().decode("utf-8")).get("app") == "elf3-launcher"
    except Exception:  # noqa: BLE001
        return False


def harden_log_files() -> None:
    """日志里可能留着历史明文令牌，权限收到当前用户。

    服务启动/停止、日志轮转都不走这里，所以 app.py 启动时也会再收紧一次；
    这里只是把启动器自己那两份先兜住，失败一律不影响启动。
    """
    try:
        from settings import harden_file
    except Exception:  # noqa: BLE001 —— 拿不到工具函数就跳过，不能因此起不来
        return
    for path in (LOG_PATH, LAUNCHER_LOG):
        try:
            if path.exists():
                harden_file(path)
        except Exception:  # noqa: BLE001
            pass


def main() -> None:
    log(f"启动器启动（v{LAUNCHER_VERSION}）")
    harden_log_files()
    if already_running():
        log("已有启动器在跑，直接开浏览器")
        webbrowser.open(f"http://{HOST}:{PORT}/")
        return
    try:
        srv = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as exc:
        log(f"端口 {PORT} 绑定失败：{exc}")
        raise SystemExit(1)
    srv.daemon_threads = True
    threading.Timer(0.5, lambda: webbrowser.open(f"http://{HOST}:{PORT}/")).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        log("启动器退出")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 —— pythonw 下异常无处可看，必须落盘
        import traceback

        log("启动器崩溃：" + "".join(traceback.format_exception(exc)))
        sys.exit(1)
