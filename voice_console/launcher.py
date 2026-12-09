"""ELF3 本机启动器管理控制台进程，在回环地址提供服务与令牌页面。"""

from __future__ import annotations

import ipaddress
import json
import mimetypes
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
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse
from urllib.request import ProxyHandler, Request, build_opener

from netlink import lan_tls_conf
from tlsinfo import verified_peer

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CONFIG_PATH = DATA_DIR / "config.json"
LOG_PATH = DATA_DIR / "service.log"
LAUNCHER_LOG = DATA_DIR / "launcher.log"
UI_DIR = BASE_DIR / "launcher"

LAUNCHER_VERSION = "1.0"
# 界面上只留一个版本号，取 app.py 的 CONSOLE_VERSION（前 8 KB 足够），
# 按 mtime 缓存，避免在启动器中导入控制台服务。
CONSOLE_APP = BASE_DIR / "app.py"
HOST = "127.0.0.1"
PORT = 8771
DEFAULT_CONSOLE_PORT = 8770
READY_TIMEOUT = 45.0
VERSION_HEADER_CHARS = 8192
# 启动器的接口只收很小的 JSON（最多几个字段）。超过这个长度直接 413，
# 不再"读一半、留一半"。
MAX_POST_BYTES = 4096

# 只认本机名，挡 DNS rebinding：恶意网页可以把自己的域名解析到 127.0.0.1，
# 浏览器认为同源就能 fetch 启动器接口，监听回环地址挡不住，Host 头才挡得住。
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
    if value.startswith("["):                     # [::1]:8771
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


# 日志（pythonw 没有控制台，一切落到 data/launcher.log）
_log_lock = threading.Lock()


def log(message: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}\n"
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with _log_lock, LAUNCHER_LOG.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


# 主服务探测
def console_port() -> int:
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        port = int((data.get("server") or {}).get("port") or DEFAULT_CONSOLE_PORT)
        return port if 0 < port < 65536 else DEFAULT_CONSOLE_PORT
    except (OSError, ValueError, TypeError):
        return DEFAULT_CONSOLE_PORT


def console_url() -> str:
    return f"http://127.0.0.1:{console_port()}/"


# 避免导入 app.py 时初始化音频和配置。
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
            head = fh.read(VERSION_HEADER_CHARS)
    except OSError:
        return LAUNCHER_VERSION
    match = re.search(r'^CONSOLE_VERSION\s*=\s*"([0-9][^"]*)"', head, re.MULTILINE)
    value = match.group(1) if match else LAUNCHER_VERSION
    _version_cache["mtime"] = stat.st_mtime
    _version_cache["value"] = value
    return value


def console_up(timeout: float = 0.8) -> bool:
    """仅认本产品当前版本的服务，避免复用端口上的其他应用。"""
    try:
        with _opener.open(f"{console_url()}openapi.json", timeout=timeout) as resp:
            schema = json.load(resp)
        info = schema.get("info") if isinstance(schema, dict) else None
        return (isinstance(info, dict) and info.get("title") == "实时语音控制台"
                and info.get("version") == LAUNCHER_VERSION)
    except (OSError, ValueError, HTTPException):
        return False


def console_authed(cookie_header: str) -> bool:
    """只转发控制台会话 Cookie，过期状态由控制台判断。"""
    sid = ""
    for part in (cookie_header or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == SESSION_COOKIE and value:
            sid = value.strip()
            break
    if not sid or not console_up(0.6):
        return False
    request = Request(f"{console_url()}api/auth/status",
                      headers={"Cookie": f"{SESSION_COOKIE}={sid}"})
    try:
        with _opener.open(request, timeout=0.6) as resp:
            return bool(json.loads(resp.read().decode("utf-8")).get("authed"))
    except Exception:  # noqa: BLE001
        return False


# 由启动器持有 Caddy 子进程，以便退出时关闭本机 TLS 监听。
def _caddy_candidates() -> list[Path]:
    out: list[Path] = []
    env_value = (os.getenv("ELF3_CADDY") or "").strip().strip('"')
    if env_value:
        out.append(Path(env_value))
    out += [
        BASE_DIR / "tools" / "caddy.exe",
        BASE_DIR.parent / "runtime" / "caddy" / "caddy.exe",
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
CADDY_BOOT_TIMEOUT = 12.0
PROCESS_STOP_TIMEOUT = 6.0


def _lan_tls_settings() -> tuple[bool, str, int]:
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    link = data.get("link") if isinstance(data, dict) else None
    lan = link.get("lan") if isinstance(link, dict) else None
    return lan_tls_conf(lan if isinstance(lan, dict) else None)


def tls_enabled() -> bool:
    return _lan_tls_settings()[0]


def _caddy_site_name(name: str) -> str:
    # Caddy 在解析配置前替换环境变量，只传入校验过的 ASCII 站点名。
    try:
        site = name.encode("idna").decode("ascii")
    except UnicodeError:
        return ""
    hostname = site.removesuffix(".")
    labels = hostname.split(".")
    if len(labels) == 4 and all(label.isdecimal() for label in labels):
        try:
            ipaddress.IPv4Address(hostname)
        except ValueError:
            return ""
    if len(hostname) > 253 or not all(
        re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label) for label in labels
    ):
        return ""
    return site


def port_up(port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((HOST, port), timeout=timeout):
            return True
    except OSError:
        return False


def caddy_up(timeout: float = 0.35) -> bool:
    enabled, name, port = _lan_tls_settings()
    if not enabled:
        return False
    try:
        verified_peer(name, port, root=DATA_DIR / "tls", timeout=timeout)
        return True
    except (OSError, ValueError):
        return False


def start_caddy() -> dict:
    enabled, tls_name, tls_port = _lan_tls_settings()
    if not enabled:
        return {"ok": True, "skipped": True}
    site_name = _caddy_site_name(tls_name)
    if not site_name:
        return {"ok": False, "error": "局域网 TLS 主机名无效，请检查 link.lan.name"}
    if port_up(tls_port):
        if caddy_up():
            return {"ok": True, "reused": True}
        return {"ok": False, "error": f"端口 {tls_port} 已被占用，无法验证本安装目录的 TLS 证书"}
    if not CADDY_BIN.is_file():
        return {"ok": False, "error": "缺少加密服务组件，无法启用链路加密访问"}
    if not CADDY_CONF.is_file():
        return {"ok": False, "error": "缺少加密服务配置，无法启用链路加密访问"}

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        sink = open(CADDY_LOG, "ab", buffering=0)
    except OSError:
        sink = subprocess.DEVNULL
    env = os.environ.copy()
    env["ELF3_TLS_DIR"] = (DATA_DIR / "tls").as_posix()
    env["ELF3_CONSOLE_PORT"] = str(console_port())
    env["ELF3_TLS_NAME"] = site_name
    env["ELF3_TLS_PORT"] = str(tls_port)
    try:
        proc = subprocess.Popen(
            [str(CADDY_BIN), "run", "--config", str(CADDY_CONF)],
            cwd=str(BASE_DIR),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=sink,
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

    deadline = time.monotonic() + CADDY_BOOT_TIMEOUT
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            log(f"Caddy 退出，返回码 {proc.returncode}；看 {CADDY_LOG}")
            return {"ok": False,
                    "error": f"加密服务启动后立刻退出（返回码 {proc.returncode}），请查看本机日志"}
        if caddy_up(0.4):
            with S.lock:
                S.caddy = proc
            log(f"Caddy 已就绪（PID {proc.pid}，{tls_port}）")
            return {"ok": True}
        time.sleep(0.3)

    with suppress(OSError):
        proc.kill()
    log("等 Caddy 就绪超时")
    return {"ok": False, "error": f"加密服务超过 {int(CADDY_BOOT_TIMEOUT)} 秒没有就绪"}


def _stop_owned_process(proc: subprocess.Popen, label: str) -> str:
    if proc.poll() is not None:
        return ""
    try:
        if os.name == "nt":
            killed = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=PROCESS_STOP_TIMEOUT,
            )
            if killed.returncode and proc.poll() is None:
                return f"{label}仍在运行（taskkill 返回 {killed.returncode}），请重试"
        else:
            proc.terminate()
        proc.wait(timeout=PROCESS_STOP_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        if proc.poll() is None:
            return f"无法确认{label}已停止：{exc}"
    return ""


def stop_caddy() -> dict:
    """只停止由本启动器拉起的加密服务。"""
    with S.lock:
        proc = S.caddy
    if proc is None:
        return {"ok": True, "idle": True}
    error = _stop_owned_process(proc, "加密服务")
    if error:
        log(error)
        return {"ok": False, "error": error}
    with S.lock:
        if S.caddy is proc:
            S.caddy = None
    log("Caddy 已停止")
    return {"ok": True}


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
    """读取启动器退出时需要处理的连接模式。"""
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        mode = (data.get("link") or {}).get("mode")
        return "public" if mode == "public" else "lan"
    except (OSError, ValueError, TypeError, AttributeError):
        return "lan"


def close_tunnel_if_public() -> dict:
    """停止主进程前先请求控制台关闭公网隧道，失败仍继续退出。"""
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


# 输出过滤：只留错误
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


# 状态机：idle → starting → running / failed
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
            # 公网模式退出时先收隧道。
            "link_mode": link_mode(),
            "console": {"port": console_port(), "url": console_url()},
            "tls": {"enabled": tls_enabled(),
                    "caddy": caddy_up()},
            # 与控制台同一个版本号，界面上不再出现第二个版本
            "version": console_version(),
        }


def probe(authed: bool = False) -> dict:
    """页面加载时先问一句：是不是已经在跑了？"""
    with S.lock:
        phase, proc = S.phase, S.proc
    if phase in ("starting", "failed"):
        return snapshot(authed)
    if console_up(0.4):
        token = read_token()
        with S.lock:
            if S.phase == phase and S.proc is proc:
                S.phase = "running"
                S.token = token
                S.steps = {"spawn": True, "ready": True, "token": bool(S.token)}
        return snapshot(authed)
    with S.lock:
        if S.phase == phase == "running" and S.proc is proc:
            S.phase = "idle"
            S.token = ""
            S.steps = {"spawn": False, "ready": False, "token": False}
    return snapshot(authed)


def mark_failed(message: str, *, proc: subprocess.Popen | None = None) -> None:
    with S.lock:
        if proc is not None and (S.proc is not proc or S.phase != "starting"):
            return
        S.phase = "failed"
        S.message = message
        S.elapsed = round(time.time() - S.since, 1)
        if not S.errors:
            S.errors.append("没有捕获到错误行。可打开 data/service.log 查看完整输出。")


def _wait_ready(proc: subprocess.Popen) -> None:
    deadline = time.time() + READY_TIMEOUT
    while time.time() < deadline:
        time.sleep(0.35)
        with S.lock:
            if S.proc is not proc or S.phase != "starting":
                return
        collect_errors()
        shell_exited = False
        if not console_up(0.6):
            code = proc.poll()
            if code is None:
                continue
            # run.bat 的 pause 在后台可能读到 EOF，外壳退出后再探测一次。
            time.sleep(0.7)
            collect_errors()
            if not console_up(0.8):
                mark_failed(
                    "run.bat 执行结束，但服务没有起来（常见原因：端口已被占用）"
                    if code == 0 else f"run.bat 退出码 {code}，服务没有起来",
                    proc=proc,
                )
                log(f"启动失败，退出码 {code}")
                return
            shell_exited = True

        token = read_token()
        with S.lock:
            if S.proc is not proc or S.phase != "starting":
                return
            S.phase = "running"
            S.token = token
            S.message = ""
            S.elapsed = round(time.time() - S.since, 1)
            S.steps = {"spawn": True, "ready": True, "token": bool(token)}
        log("主服务已就绪（run.bat 外壳已退出）" if shell_exited else f"主服务已就绪，令牌长度 {len(token)}")
        return
    mark_failed(f"等待服务就绪超过 {int(READY_TIMEOUT)} 秒", proc=proc)
    log("等待就绪超时")


def launch() -> dict:
    """耗时探测前先记录 starting，避免前端轮询读到旧的待机状态。"""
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
        running = console_up(1.2)
        if not running and port_up(console_port()):
            message = f"控制台端口 {console_port()} 已被其他服务占用，请先关闭占用该端口的程序"
            push_error(message)
            mark_failed(message)
            log(message)
            return {"ok": False, "phase": "failed", "error": message}

        # Caddy 失败时本地管理页仍需可用，以便查看错误并修正配置。
        caddy = start_caddy()
        if not caddy.get("ok"):
            message = "局域网加密服务未就绪：" + str(caddy.get("error") or "未知原因")
            push_error(message)
            log(message)

        if running:
            token = read_token()
            with S.lock:
                S.phase = "running"
                S.token = token
                S.message = ""
                S.ours = S.proc is not None and S.proc.poll() is None
                S.elapsed = 0.0
                S.steps = {"spawn": True, "ready": True, "token": bool(token)}
            log("主服务已在运行，直接复用")
            return {"ok": True, "phase": "running", "reused": True}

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
        env["ELF3_LAUNCHER_CADDY"] = "1"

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
            # 子进程已经继承了这个句柄，父进程必须关掉，否则每启动一次漏一个 fd；
            # Windows 上还会一直独占 service.log，日志既不能轮转也不能删除。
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
    """and_quit 用于界面的「停止并退出」操作。"""
    with S.lock:
        proc, ours = S.proc, S.ours
    if not ours or proc is None:
        return {"ok": False, "error": "控制台不是由启动器拉起的，请在启动它的窗口里关闭"}
    if proc.poll() is not None and console_up(0.3):
        return {"ok": False, "error": "启动器的子进程已退出，请在运行控制台的窗口中关闭服务"}
    # 公网模式下先把跨网隧道收干净再停服务；结果随返回值带给界面，
    # 成功在退出提示里说明，失败给出明确原因。
    tunnel = close_tunnel_if_public()
    error = _stop_owned_process(proc, "控制台")
    if error:
        log(error)
        return {"ok": False, "error": error}
    deadline = time.monotonic() + PROCESS_STOP_TIMEOUT
    while console_up(0.3):
        if time.monotonic() >= deadline:
            return {"ok": False, "error": "启动进程已结束，但控制台仍在响应，请在原窗口确认"}
        time.sleep(0.15)

    with S.lock:
        S.phase = "idle"
        S.token = ""
        S.errors = []
        S.message = ""
        S.steps = {"spawn": False, "ready": False, "token": False}
    log("主服务已停止")
    caddy = stop_caddy()
    if not caddy["ok"]:
        return {"ok": False, "error": f"控制台已停止。{caddy['error']}", "tunnel": tunnel}
    with S.lock:
        S.ours = False
        S.proc = None
    return {"ok": True, "quitting": and_quit, "tunnel": tunnel}


def quit_launcher(force: bool = False) -> dict:
    """服务由其他进程启动时，前端需让用户确认仅退出启动器。"""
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
    elif not force and console_up(0.3):
        return {
            "ok": False,
            "blocked": True,
            "error": "控制台仍在运行，且不是由本启动器拉起（退出后只能到原窗口关闭）",
        }

    if not stopped:
        caddy = stop_caddy()
        if not caddy["ok"]:
            return caddy
    return {"ok": True, "stopped": stopped, "tunnel": tunnel}


# HTTP 服务
class Handler(BaseHTTPRequestHandler):
    server_version = f"elf3-launcher/{LAUNCHER_VERSION}"
    protocol_version = "HTTP/1.1"
    _control_lock = threading.Lock()

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        return   # 启动器自己的访问日志没人看，别写了

    # -- 访问闸门 --
    _reveal_lock = threading.Lock()
    _reveal_last = 0.0

    def _guard(self) -> bool:
        """仅接受本机 Host，POST 还需前端自定义头。"""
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
        token = read_token()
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
        if self.close_connection and "Connection" not in (extra or {}):
            self.send_header("Connection", "close")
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
        elif path in ("/api/launch", "/api/stop", "/api/quit"):
            self._control(path, payload)
        else:
            self._json({"ok": False, "error": "unknown endpoint"}, 404)

    def _control(self, path: str, payload: dict) -> None:
        with self._control_lock:
            if getattr(self.server, "launcher_exiting", False):
                self._json({"ok": False, "error": "启动器正在退出"}, 409)
                return
            if path == "/api/launch":
                result = launch()
            elif path == "/api/stop":
                result = stop(and_quit=bool(payload.get("quit")))
            else:
                result = quit_launcher(bool(payload.get("force")))

            exiting = bool(result.get("ok") and (path == "/api/quit" or result.get("quitting")))
            stopped = result.get("ok") and (path == "/api/stop" or result.get("stopped"))
            state = snapshot(False if stopped else self._authed())
            if exiting:
                self.server.launcher_exiting = True
                self.close_connection = True
            try:
                self._json({**result, "state": state})
                self.wfile.flush()
            finally:
                if exiting:
                    # 此处在请求线程内，完整回执写入套接字后再结束主线程的 serve_forever。
                    self.server.shutdown()


def already_running() -> bool:
    try:
        with _opener.open(f"http://{HOST}:{PORT}/api/ping", timeout=0.6) as resp:
            status = json.load(resp)
        return (isinstance(status, dict) and status.get("ok") is True
                and status.get("app") == "elf3-launcher" and status.get("version") == LAUNCHER_VERSION)
    except Exception:  # noqa: BLE001
        return False


def harden_log_files() -> None:
    """启动时将本地服务日志的读取权限收紧至当前用户。"""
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
        if port_up(PORT):
            raise OSError(f"端口 {PORT} 已被其他服务占用")
        srv = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as exc:
        message = f"启动器无法监听 {HOST}:{PORT}。请检查本机端口占用。\n{exc}"
        log(message)
        if sys.platform == "win32" and sys.stderr is None:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, message, "机器人智能语音交互与行为管理软件", 0x10)
        else:
            print(message, file=sys.stderr)
        raise SystemExit(1) from exc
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
