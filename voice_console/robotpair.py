"""通过固定的 SSH 运维命令接入 ELF3 并同步连接配置。"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import ipaddress
import posixpath
import re
import shlex
import ssl
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
# 机器人地址：IPv4 / 主机名 / mDNS 名。不允许路径、端口、协议片段。
HOST_RE = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9.-]{0,251}[a-zA-Z0-9])?$")
LINK_DIR = "voice_link"
INSTALL_REL = f"{LINK_DIR}/install.sh"
USER_BUS = "export XDG_RUNTIME_DIR=/run/user/$(id -u); "
VOICE_ACTIVE = USER_BUS + "systemctl --user is-active voice-agent"
VOICE_JOURNAL = (
    USER_BUS + 'invocation=$(systemctl --user show voice-agent -p InvocationID --value) && '
    'test -n "$invocation" && journalctl --user "_SYSTEMD_INVOCATION_ID=$invocation" '
    '--no-pager -n 40'
)


def validate_host(host: str) -> str:
    """只接受可交给 SSH 客户端的主机名或 IPv4 地址。"""
    value = str(host or "").strip()
    if not value:
        return "机器人地址不能为空"
    if len(value) > 253 or not HOST_RE.match(value):
        return "地址只能包含字母、数字、点、连字符（IP 或主机名）"
    return ""


# 登录名 user@host：用户段不允许 @ 和空白，主机段复用 HOST_RE 的骨架
LOGIN_RE = re.compile(r"^([A-Za-z0-9._-]+)@([a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,251}[a-zA-Z0-9])?)$")


def parse_login(login: str) -> tuple[str, str, str]:
    value = str(login or "").strip()
    if not value:
        return "", "", "登录名不能为空"
    matched = LOGIN_RE.fullmatch(value)
    if not matched:
        return "", "", "登录名格式：用户名@机器人地址"
    user, host = matched.groups()
    user = user.lower()
    problem = validate_host(host)
    if problem:
        return "", "", problem
    if not USER_RE.fullmatch(user):
        return "", "", "用户名只能是小写字母、数字、下划线、连字符"
    return user, host, ""


def available() -> bool:
    """paramiko 在不在。缺了不崩，接口会把这句原样带给用户。"""
    try:
        import paramiko  # noqa: F401
    except Exception:
        return False
    return True


def fingerprint(key: Any) -> str:
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


class FingerprintMismatch(Exception):
    def __init__(self, expected: str, seen: str) -> None:
        super().__init__(f"主机指纹不匹配：期望 {expected}，实际 {seen}")
        self.expected = expected
        self.seen = seen


class _PinPolicy:
    """连接指纹必须在发送 SSH 密码前核对。"""

    def __init__(self, expected: str = "") -> None:
        self.expected = expected
        self.seen = ""

    def missing_host_key(self, client: Any, hostname: str, key: Any) -> None:
        seen = fingerprint(key)
        self.seen = seen
        if self.expected and self.expected != seen:
            raise FingerprintMismatch(self.expected, seen)


def _run(client: Any, command: str, timeout: float = 20.0,
         stdin_text: str = "") -> tuple[int, str, str]:
    """通过标准输入提供 sudo 密码，避免密码进入远端进程参数。"""
    stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
    if stdin_text:
        try:
            stdin.write(stdin_text)
            stdin.flush()
        finally:
            stdin.channel.shutdown_write()
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    code = stdout.channel.recv_exit_status()
    return code, out, err


def _brief(text: str, limit: int = 600) -> str:
    lines = [line.rstrip() for line in (text or "").splitlines() if line.strip()]
    return "\n".join(lines[-8:])[:limit]


def pair(
    *,
    host: str,
    port: int = 22,
    user: str = "bxi",
    password: str,
    ws_url: str,
    token: str,
    expected_fingerprint: str = "",
    timeout: float = 30.0,
    lan_ip: str = "",
) -> dict[str, Any]:
    """每个已执行的接入步骤都会写入返回结果。"""
    steps: list[dict[str, Any]] = []
    result: dict[str, Any] = {
        "ok": False,
        "steps": steps,
        "active": False,
        "connected": False,
        "fingerprint": "",
        "log": "",
        "error": "",
        "hint": "",
    }

    def done(label: str, detail: str = "") -> None:
        steps.append({"label": label, "ok": True, "detail": detail})

    def fail(label: str, error: str, detail: str = "") -> dict[str, Any]:
        steps.append({"label": label, "ok": False, "detail": detail})
        result["error"] = error
        return result

    if not available():
        result["error"] = "控制台环境缺 paramiko"
        result["hint"] = "在 voice_console 环境执行：pip install paramiko"
        return result

    if not USER_RE.match(user or ""):
        result["error"] = "用户名不合法（只能小写字母、数字、下划线、连字符）"
        return result
    if not (0 < int(port) < 65536):
        result["error"] = "SSH 端口不合法"
        return result
    if not password:
        result["error"] = "SSH 密码为空"
        return result
    # 局域网 TLS 时顺手把主机名写进机器人 /etc/hosts，空串表示不动它
    lan, problem = lan_ip_arg(lan_ip)
    if problem:
        result["error"] = problem
        return result

    import paramiko  # 到这里才导入，缺依赖的情况上面已经返回了

    policy = _PinPolicy(expected_fingerprint)
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(policy)

    try:
        client.connect(
            host, port=int(port), username=user, password=password,
            timeout=8.0, banner_timeout=10.0, auth_timeout=10.0,
            allow_agent=False, look_for_keys=False,
        )
    except FingerprintMismatch as exc:
        result["fingerprint"] = exc.seen
        result["error"] = "主机指纹变了，已中止"
        result["hint"] = (
            f"上次记录 {exc.expected}，这次是 {exc.seen}。"
            "换过机器就清掉 data/config.json 里的 robot.ssh_fingerprint；"
            "没换过则可能是中间人，先查网络。"
        )
        steps.append({"label": "校验主机指纹", "ok": False, "detail": "不匹配，已中止"})
        return result
    except paramiko.AuthenticationException:
        return fail("登录机器人", "SSH 登录名或密码不正确，请重新输入")
    except (TimeoutError, OSError) as exc:
        return fail("连接机器人", f"连不上 {host}:{port}", str(exc)[:120])
    except Exception as exc:
        return fail("连接机器人", str(exc)[:160])

    result["fingerprint"] = policy.seen
    done("登录机器人", f"{user}@{host}:{port}")

    try:
        code, out, err = _run(client, f"mkdir -p ~/{LINK_DIR} && chmod 700 ~/{LINK_DIR}")
        if code != 0:
            return fail("准备目录", _brief(err) or f"mkdir 返回 {code}")
        home = _run(client, "printf %s \"$HOME\"")[1].strip() or f"/home/{user}"
        required = ("install.sh", "offline_install.py", "requirements.txt")
        check = " && ".join(f"test -f ~/{LINK_DIR}/{name}" for name in required)
        if _run(client, check)[0] != 0:
            result["hint"] = "先点「一键配置机器人」同步完整程序，再重试接入。"
            return fail("检查机器人端程序", "机器人端安装文件不完整")

        dep_ok, dep_detail = ensure_dependency(client, home)
        if not dep_ok:
            return fail("机器人端依赖", "依赖没装成", dep_detail)
        done("机器人端依赖", dep_detail)

        # 裸机没登录过时 /run/user/<uid> 不存在，systemctl --user 连不上 bus。
        # 先开 Linger 再装服务；失败不阻断（install.sh 会给出具体错误）。
        linger_ok, linger_detail = _ensure_linger(client, user, password)
        done("后台常驻（Linger）" if linger_ok else "后台常驻（Linger，未成功）", linger_detail)

        serial = serial_from_host(host)
        code, out, err = _install_voice_service(
            client, home, ws_url, lan, gateway_topic_for(serial) if serial else "",
            password, timeout, done, token=token,
        )
        if code != 0:
            return fail("安装语音服务", _brief(err) or _brief(out) or f"install.sh 返回 {code}")

        _, active_out, _ = _run(client, VOICE_ACTIVE)
        active = active_out.strip() == "active"
        result["active"] = active
        if not active:
            return fail("启动语音服务", f"服务状态：{active_out.strip() or '未知'}")
        done("安装并启动服务", "语音服务已启动")

        _, logs, _ = _run(client, VOICE_JOURNAL)
        result["log"] = _brief(logs, 900)
        connected = "已连接控制台" in logs
        result["connected"] = connected
        if connected:
            done("校验连接", "机器人已连上控制台")
        else:
            steps.append({
                "label": "校验连接",
                "ok": False,
                "detail": "服务起来了，但日志里还没看到「已连接控制台」",
            })
        result["ok"] = True
        if not connected:
            result["hint"] = "看下方日志：若是 403，说明控制台里的令牌和刚写入的不一致，先轮换再接入。"
        return result
    except RobotError as exc:
        result["hint"] = exc.hint
        return fail("配置机器人链路", str(exc))
    except Exception as exc:
        return fail("执行接入", str(exc)[:160])
    finally:
        try:
            client.close()
        except Exception:
            pass


class RobotError(Exception):
    """带用户可读原因的 SSH 失败（message 直接展示，hint 是下一步建议）。"""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


@contextlib.contextmanager
def session(
    host: str,
    *,
    port: Any = 22,
    user: str = "bxi",
    password: str,
    expected_fingerprint: str = "",
    timeout: float = 8.0,
):
    """为一次机器人运维操作建立校验主机指纹的 SSH 会话。"""
    if not available():
        raise RobotError("缺少 SSH 依赖 paramiko", "请在控制台的 Python 环境中安装 paramiko。")
    problem = validate_host(host)
    if problem:
        raise RobotError(problem)
    try:
        value = int(port)
    except (TypeError, ValueError):
        raise RobotError("SSH 端口必须是数字")
    if not (0 < value < 65536):
        raise RobotError("SSH 端口超出范围")
    if not USER_RE.match(user or ""):
        raise RobotError("用户名只能是小写字母、数字、下划线、连字符")
    if not password:
        raise RobotError("SSH 密码为空", "请在控制台填写机器人登录密码。")

    import paramiko

    policy = _PinPolicy(expected_fingerprint)
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(policy)
    try:
        client.connect(
            host, port=value, username=user, password=password,
            timeout=timeout, banner_timeout=max(10.0, timeout), auth_timeout=max(10.0, timeout),
            allow_agent=False, look_for_keys=False,
        )
    except FingerprintMismatch as exc:
        raise RobotError(
            "SSH 主机指纹不匹配，连接已中止",
            f"已记录 {exc.expected}，本次返回 {exc.seen}。请核实机器人身份；"
            "仅在确认设备已更换后清除 data/config.json 中的 robot.ssh_fingerprint。",
        )
    except paramiko.AuthenticationException:
        raise RobotError("SSH 登录名或密码不正确，请重新输入")
    except (TimeoutError, OSError) as exc:
        raise RobotError(f"无法连接机器人 {host}:{value}", str(exc)[:120])
    except Exception as exc:
        raise RobotError(str(exc)[:160])
    try:
        yield client, policy.seen
    finally:
        try:
            client.close()
        except Exception:
            pass


WS_RE = re.compile(r"^wss?://[A-Za-z0-9](?:[A-Za-z0-9._-]*)(?::\d{1,5})?(?:/[A-Za-z0-9._~%/-]*)?$")


def lan_ip_arg(lan_ip: str) -> tuple[str, str]:
    """空地址保留机器人原有 hosts 记录。"""
    value = str(lan_ip or "").strip()
    if not value:
        return "", ""
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return "", "电脑端地址不是合法 IP，无法同步到机器人"
    if addr.version != 4:
        return "", "只支持 IPv4 地址"
    return value, ""


def _install_cmd(install: str, url: str, lan_ip: str, gateway: str = "", *,
                 ca_file: str = "", token_file: str = "") -> str:
    """非交互 SSH 需要显式提供用户级 systemd 的运行目录。"""
    install_env = ""
    if ca_file:
        install_env = f"ELF3_LAN_CA={shlex.quote(ca_file)} "
    elif url.startswith("wss://") and not lan_ip:
        install_env = "ELF3_PUBLIC_WSS=1 "
    if token_file:
        install_env += f"ELF3_LAN_TOKEN={shlex.quote(token_file)} "
    cmd = USER_BUS + install_env + f"bash {install} {shlex.quote(url)}"
    if lan_ip:
        cmd += f" --ip {shlex.quote(lan_ip)} --sudo-stdin"
    if gateway:
        cmd += f" --gateway {shlex.quote(gateway)}"
    return cmd


CA_REL = ("data", "tls", "pki", "authorities", "local", "root.crt")


def local_ca() -> Path | None:
    """控制台的根证书（公开部分）。没启用 TLS 时这个文件本来就不存在。"""
    path = Path(__file__).resolve().parent.joinpath(*CA_REL)
    return path if path.is_file() else None


def local_ca_pem() -> str:
    ca = local_ca()
    if ca is None:
        raise RobotError("控制台尚未生成局域网根证书", "查看启动器的链路加密状态，待证书就绪后重试。")
    try:
        # 重新编码为单张公开证书，不把 PEM 文件里的其他内容带到机器人上。
        payload = ca.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----", payload):
            raise ValueError("需要单张 PEM 证书")
        payload = ssl.DER_cert_to_PEM_cert(ssl.PEM_cert_to_DER_cert(payload))
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=payload)
    except (ValueError, OSError) as exc:
        raise RobotError("控制台根证书无法读取或解析", "查看控制台加密服务日志后重试。") from exc

    return payload


def _push_ca(client: Any, home: str) -> str:
    """仅传当前控制台的公开根证书，中断上传时旧证书仍可用。"""
    payload = local_ca_pem()
    # 两台电脑可能同时配对同一机器人；候选证书不能共用临时文件名。
    remote = posixpath.join(home, LINK_DIR, f".root-{uuid4().hex}.crt")
    try:
        with client.open_sftp() as sftp:
            try:
                with sftp.file(remote, "wb") as stream:
                    stream.write(payload.encode("ascii"))
                sftp.chmod(remote, 0o644)
            except Exception:
                with contextlib.suppress(OSError):
                    sftp.remove(remote)
                raise
    except Exception as exc:
        raise RobotError("无法将局域网根证书写入机器人", "检查 SSH 连接、程序目录权限和磁盘空间后重试。") from exc
    return remote


def _install_voice_service(client: Any, home: str, url: str, lan_ip: str, gateway: str,
                           password: str, timeout: float, done: Callable[[str, str], None], *,
                           token: str | None = None, files_synced: bool = False) -> tuple[int, str, str]:
    if url.startswith("wss://") and not files_synced:
        # 已接入的机器人可能仍用只支持固定证书主机名的安装脚本。
        try:
            with client.open_sftp() as sftp:
                _put_file(client, sftp, VOICE_DIR / "install.sh", posixpath.join(home, INSTALL_REL), 0o755)
        except Exception as exc:
            raise RobotError("无法同步机器人的语音服务安装脚本", "检查机器人安装目录的写权限后重试。") from exc
    pending_ca = ""
    pending_token = ""
    try:
        if lan_ip and url.startswith("wss://"):
            pending_ca = _push_ca(client, home)
            done("推送根证书", "已上传，安装服务前将校验证书与主机名")
        if token is not None:
            token_path = posixpath.join(home, LINK_DIR, "token")
            if pending_ca:
                pending_token = f"{token_path}.{uuid4().hex}.tmp"
            if not _write_token(client, pending_token or token_path, token):
                raise RobotError("写入访问令牌失败", "检查机器人安装目录的权限及可用空间。")
            done("写入访问令牌", "已上传临时令牌，链路验证通过后生效" if pending_token else f"{token_path}（600）")
        cmd = _install_cmd(f"~/{INSTALL_REL}", url, lan_ip, gateway, ca_file=pending_ca, token_file=pending_token)
        return _run(client, cmd, timeout=timeout, stdin_text=f"{password}\n" if lan_ip else "")
    finally:
        if pending_ca or pending_token:
            with contextlib.suppress(Exception):
                with client.open_sftp() as sftp:
                    for path in (pending_ca, pending_token):
                        if path:
                            with contextlib.suppress(FileNotFoundError):
                                sftp.remove(path)


def set_server(
    *,
    host: str,
    port: Any = 22,
    user: str = "bxi",
    password: str,
    ws_url: str,
    expected_fingerprint: str = "",
    timeout: float = 40.0,
    lan_ip: str = "",
) -> dict[str, Any]:
    """复用机器人安装脚本更新服务地址，并保留已有令牌。"""
    steps: list[dict[str, Any]] = []
    result: dict[str, Any] = {"ok": False, "steps": steps, "error": "", "hint": "", "log": ""}

    url = str(ws_url or "").strip()
    if not url:
        return {**result, "error": "未指定控制台连接地址"}
    if not WS_RE.match(url):
        return {**result, "error": "地址格式不正确（只接受 ws:// 或 wss:// 开头的连接地址）"}
    lan, problem = lan_ip_arg(lan_ip)
    if problem:
        return {**result, "error": problem}

    def done(label: str, detail: str = "") -> None:
        steps.append({"label": label, "ok": True, "detail": detail})

    try:
        with session(host, port=port, user=user, password=password,
                     expected_fingerprint=expected_fingerprint) as (client, _seen):
            done("登录机器人", f"{user}@{host}:{port}")

            code, _, _ = _run(client, f"test -f ~/{INSTALL_REL}")
            if code != 0:
                return {
                    **result,
                    "error": f"机器人缺少安装脚本 ~/{INSTALL_REL}",
                    "hint": "请在控制台使用「一键接入机器人」安装语音服务后重试。",
                }

            home = _run(client, 'printf %s "$HOME"')[1].strip() or f"/home/{user}"
            serial = serial_from_host(host)
            code, out, err = _install_voice_service(
                client, home, url, lan, gateway_topic_for(serial) if serial else "",
                password, timeout, done,
            )
            if code != 0:
                return {**result, "error": _brief(err) or _brief(out) or f"install.sh 返回 {code}"}
            done("写入服务地址", "已同步到机器人" + ("（局域网加密地址）" if lan else ""))

            _, active_out, _ = _run(client, VOICE_ACTIVE)
            active = active_out.strip() == "active"
            if not active:
                return {**result, "error": f"机器人语音服务未启动，当前状态：{active_out.strip() or '未知'}"}
            done("重启语音服务", "语音服务已启动")

            _, logs, _ = _run(client, VOICE_JOURNAL)
            result["log"] = _brief(logs, 700)
            result["connected"] = "已连接控制台" in logs
            done("校验连接", "日志里已出现「已连接控制台」" if result["connected"]
                 else "服务已重启，连接日志稍后出现")
            result["ok"] = True
            return result
    except RobotError as exc:
        steps.append({"label": "同步机器人地址", "ok": False, "detail": str(exc)})
        return {**result, "error": str(exc), "hint": exc.hint}


def validate(host: str, port: Any, user: str) -> str:
    """参数体检，返回错误文案（空串表示通过）。接口层先调这个，别等连上去才发现。"""
    if not host:
        return "没有配置机器人地址（robot.host）"
    if not USER_RE.match(user or ""):
        return "用户名只能是小写字母、数字、下划线、连字符"
    try:
        value = int(port)
    except (TypeError, ValueError):
        return "SSH 端口必须是数字"
    if not (0 < value < 65536):
        return "SSH 端口超出范围"
    return ""


# 一键配置机器人
VOICE_DIR = Path(__file__).resolve().parent.parent / "robot_voice"

SERIAL_RE = re.compile(r"^elf3-(\d{1,4})(?:\.local)?$", re.IGNORECASE)
GATEWAY_FMT = "/robot_elf3_{serial}_gateway/control/intent"

# 机器人端程序：每次配置都覆盖，保证两端同一版本
VOICE_FILES: tuple[tuple[str, int], ...] = (
    ("agent.py", 0o644),
    ("install.sh", 0o755),
    ("requirements.txt", 0o644),
    ("run.sh", 0o755),
    ("offline_install.py", 0o644),
)
FACE_SCRIPTS = {".sh", ".py"}

# 机器人端离线依赖。客户现场常常没有外网，缺 websockets 时 agent 直接起不来，
# 所以把 wheel 一起带上去装。
VENDOR_DIR = VOICE_DIR / "vendor"
ROBOT_REQ = VOICE_DIR / "requirements.txt"
PY_MIN = (3, 10)  # websockets 16.1.1 的 Requires-Python 是 >=3.10，别往下放


def _robot_pins() -> list[str]:
    """读机器人端 requirements.txt 的 name==version 行。"""
    if not ROBOT_REQ.is_file():
        return []
    pins: list[str] = []
    for raw in ROBOT_REQ.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line and "==" in line:
            pins.append(line)
    return pins


def _python_ok(text: str) -> bool:
    try:
        parts = tuple(int(x) for x in str(text or "").split(".")[:2])
    except ValueError:
        return False
    return len(parts) == 2 and parts >= PY_MIN


def serial_from_host(host: str) -> str:
    """只从 ELF3 主机名提取编号，IP 地址不足以确定动作话题。"""
    matched = SERIAL_RE.match(str(host or "").strip())
    return matched.group(1) if matched else ""


def gateway_topic_for(serial: str) -> str:
    return GATEWAY_FMT.format(serial=serial)


def _put_file(client: Any, sftp: Any, local: Path, remote: str, mode: int,
              overwrite: bool = True) -> bool:
    """返回是否上传了文件，现场专用资源可设置为仅补缺。"""
    try:
        st = sftp.stat(remote)
        if not overwrite:
            return False
        if st.st_size == local.stat().st_size:
            with sftp.file(remote, "rb") as installed:
                if installed.read() == local.read_bytes():
                    return False
    except OSError:
        pass
    pending = f"{remote}.{uuid4().hex}.tmp"
    try:
        sftp.put(str(local), pending)
        sftp.chmod(pending, mode)
        # 原子替换，避免另一个 SSH 会话读到只上传了一半的脚本或离线包。
        replace = "-f" if overwrite else "-n"
        code, _, error = _run(client, f"mv {replace} -- {shlex.quote(pending)} {shlex.quote(remote)}")
        if code:
            raise OSError(_brief(error) or f"无法安装 {local.name}")
    finally:
        with contextlib.suppress(OSError):
            sftp.remove(pending)
    return True


def _upload_assets(client: Any, home: str) -> dict[str, int]:
    """同步发布包里的程序，保留现场定制的表情表与设备规则。"""
    counts = {"voice": 0, "face": 0, "face_kept": 0}
    link_dir = posixpath.join(home, LINK_DIR)
    face_dir = posixpath.join(home, "elf3_face")
    # 程序目录里放 token（600）与根证书，目录本身也要收紧到 700：
    # 首次建目录默认是 755，只在 pair() 里 chmod 管不到这条路径。
    _run(client, f"mkdir -p {shlex.quote(link_dir)} {shlex.quote(face_dir)} && "
                 f"chmod 700 {shlex.quote(link_dir)}")
    sftp = client.open_sftp()
    try:
        for name, mode in VOICE_FILES:
            src = VOICE_DIR / name
            if not src.is_file():
                continue
            if _put_file(client, sftp, src, posixpath.join(link_dir, name), mode):
                counts["voice"] += 1
        face_src = VOICE_DIR / "face"
        if face_src.is_dir():
            for path in sorted(face_src.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(face_src).as_posix()
                if rel.startswith("backups/") or "__pycache__" in rel:
                    continue
                mode = 0o755 if path.suffix in FACE_SCRIPTS else 0o644
                remote = posixpath.join(face_dir, rel)
                parent = posixpath.dirname(remote)
                if parent and parent != face_dir:
                    _run(client, f"mkdir -p {shlex.quote(parent)}")
                managed = path.suffix in FACE_SCRIPTS or path.suffix == ".service"
                if _put_file(client, sftp, path, remote, mode, overwrite=managed):
                    counts["face"] += 1
                else:
                    counts["face_kept"] += 1
    finally:
        sftp.close()
    return counts


def _upload_vendor(client: Any, home: str) -> int:
    """机器人已保存同名 wheel 时跳过传输。"""
    if not VENDOR_DIR.is_dir():
        return 0
    wheels = sorted(VENDOR_DIR.glob("*.whl"))
    if not wheels:
        return 0
    remote_dir = posixpath.join(home, LINK_DIR, "vendor")
    _run(client, f"mkdir -p {shlex.quote(remote_dir)}")
    sent = 0
    sftp = client.open_sftp()
    try:
        for path in wheels:
            if _put_file(client, sftp, path, posixpath.join(remote_dir, path.name), 0o644,
                         overwrite=False):
                sent += 1
    finally:
        sftp.close()
    return sent


def ensure_dependency(client: Any, home: str, timeout: float = 300.0) -> tuple[bool, str]:
    """通过随包 wheel 安装机器人依赖。"""
    script = posixpath.join(home, LINK_DIR, "offline_install.py")
    vendor_remote = posixpath.join(home, LINK_DIR, "vendor")
    req_remote = posixpath.join(home, LINK_DIR, "requirements.txt")

    if not _robot_pins():
        return True, "没有需要补装的依赖"
    sent = _upload_vendor(client, home)
    cmd = (f"python3 {shlex.quote(script)} --vendor {shlex.quote(vendor_remote)} "
           f"--requirements {shlex.quote(req_remote)}")
    code, out, err = _run(client, cmd, timeout=timeout)
    text = out or err
    if code == 0:
        result = ""
        for line in (out or "").splitlines():
            if line.startswith("RESULT="):
                result = line.split("=", 1)[1].strip()
        prefix = f"上传 {sent} 个离线 wheel，" if sent else ""
        return True, prefix + (result or "依赖已就位")
    missing = [line for line in (text or "").splitlines() if line.startswith("RESULT=fail")]
    detail = missing[0][len("RESULT=fail"):].strip() if missing else _brief(text, 200)
    return False, detail or f"offline_install.py 返回 {code}"


# 一次 SSH 把体检做完：每行 KEY=VALUE，本地解析，避免多次往返。
# 覆盖 pip、发行版/架构、arecord+aplay、声卡数量、音频组、systemd --user、
# sudo 是否免密、磁盘余量、agent 版本 —— 不在这里报，就只能等"配完没声音"。
INSPECT_CMD = (
    "set +e; "
    "printf 'PY=%s\\n' \"$(python3 -c 'import sys;print(sys.version.split()[0])' 2>/dev/null || echo none)\"; "
    "printf 'WS=%s\\n' \"$(python3 -c 'import websockets;print(websockets.__version__)' 2>/dev/null || echo none)\"; "
    "printf 'PIP=%s\\n' \"$(python3 -m pip --version 2>/dev/null | cut -d' ' -f2 || echo none)\"; "
    "printf 'OS=%s\\n' \"$(. /etc/os-release 2>/dev/null; printf %s \"$PRETTY_NAME\")\"; "
    "printf 'ARCH=%s\\n' \"$(uname -m)\"; "
    "printf 'ALSA=%s\\n' \"$(command -v arecord >/dev/null 2>&1 && command -v aplay >/dev/null 2>&1 "
    "&& echo yes || echo no)\"; "
    "printf 'CARDS=%s\\n' \"$(arecord -l 2>/dev/null | grep -c '^card')\"; "
    "printf 'AUDIOGRP=%s\\n' \"$(id -nG 2>/dev/null | grep -qw audio && echo yes || echo no)\"; "
    "printf 'SYSUSER=%s\\n' \"$(systemctl --user is-system-running 2>/dev/null || echo unknown)\"; "
    "printf 'SUDO=%s\\n' \"$(sudo -n true 2>/dev/null && echo nopasswd || echo password)\"; "
    "printf 'FREE_MB=%s\\n' \"$(df -Pm \"$HOME\" 2>/dev/null | awk 'NR==2{print $4}')\"; "
    "printf 'AGENT_VER=%s\\n' \"$(grep -m1 '^VERSION' \"$HOME/voice_link/agent.py\" 2>/dev/null "
    "| tr -cd '0-9.')\"; "
    "printf 'LINGER=%s\\n' \"$(loginctl show-user \"$(id -un)\" -p Linger 2>/dev/null | cut -d= -f2)\"; "
    "printf 'FACE_MAP=%s\\n' \"$(test -f \"$HOME/elf3_face/expression_map.json\" && echo yes || echo no)\"; "
    "printf 'FACE_EN=%s\\n' \"$(systemctl is-enabled elf3-face 2>/dev/null || echo missing)\"; "
    "printf 'FACE_ACT=%s\\n' \"$(systemctl is-active elf3-face 2>/dev/null || echo inactive)\"; "
    "printf 'TTYHEAD=%s\\n' \"$(test -e /dev/ttyHEAD && echo yes || echo no)\"; "
    "printf 'UDEV=%s\\n' \"$(test -f /etc/udev/rules.d/99-bxi-dev.rules && echo yes || echo no)\"; "
    "printf 'ORIG=%s\\n' \"$(pgrep -af '[b]xi-voice' 2>/dev/null | head -1 | cut -c1-60)\"; "
    "printf 'AGENT=%s\\n' \"$(test -f \"$HOME/voice_link/agent.py\" && echo yes || echo no)\"; "
    "printf 'AGENT_EN=%s\\n' \"$(systemctl --user is-enabled voice-agent 2>/dev/null "
    "|| echo missing)\"; "
    "printf 'TOKEN=%s\\n' \"$(test -s \"$HOME/voice_link/token\" && echo yes || echo no)\"; "
    "printf 'GW=%s\\n' \"$(bash -c 'set -a; . /opt/bxi/bxi_rc_ros2/env.conf >/dev/null 2>&1; "
    "set +a; source /opt/ros/humble/setup.bash >/dev/null 2>&1; "
    "source /opt/bxi/bxi_rc_ros2/setup.bash >/dev/null 2>&1; timeout 8 ros2 topic list 2>/dev/null' "
    "| grep -c 'gateway/control/intent')\""
)


def inspect(client: Any) -> dict[str, str]:
    _, out, _ = _run(client, INSPECT_CMD, timeout=40)
    data: dict[str, str] = {}
    for line in (out or "").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            data[key.strip()] = value.strip()
    return data


def _sudo(client: Any, command: str, password: str, timeout: float = 90.0) -> tuple[int, str, str]:
    """用 sudo 跑一条固定命令，密码走 stdin（不出现在 ps / 日志里）。"""
    return _run(client, f"sudo -S -p '' bash -c {shlex.quote(command)}",
                timeout=timeout, stdin_text=f"{password}\n")


def _ensure_linger(client: Any, user: str, password: str) -> tuple[bool, str]:
    """启用 Linger，让用户级服务在无人登录时也能运行。"""
    _, out, _ = _run(client, f"loginctl show-user {shlex.quote(user)} -p Linger 2>/dev/null")
    if "Linger=yes" in (out or ""):
        return True, "已是 yes"
    code, fail_out, _ = _sudo(client, f"loginctl enable-linger {shlex.quote(user)}", password, 30)
    if code != 0:
        return False, _brief(fail_out) or "开启失败（sudo 密码与 SSH 密码是否相同？）"
    _, check, _ = _run(client, f"loginctl show-user {shlex.quote(user)} -p Linger 2>/dev/null")
    if "Linger=yes" in (check or ""):
        return True, "已开启（重启后服务自己起来）"
    return False, "命令执行了但状态仍不是 yes"


def provision(
    *,
    host: str,
    port: Any = 22,
    user: str = "bxi",
    password: str,
    ws_url: str,
    token: str,
    expected_fingerprint: str = "",
    lan_ip: str = "",
    install_face: bool = True,
) -> dict[str, Any]:
    """部署同型号机器人，保留每个步骤的结果供控制台显示。"""
    steps: list[dict[str, Any]] = []
    result: dict[str, Any] = {
        "ok": False, "steps": steps, "error": "", "hint": "", "log": "",
        "checks": [], "connected": False, "fingerprint": "",
        "serial": "", "gateway": "", "face_installed": False,
    }

    def done(label: str, detail: str = "") -> None:
        steps.append({"label": label, "ok": True, "detail": detail})

    def note(label: str, detail: str = "", ok: bool = False) -> None:
        steps.append({"label": label, "ok": ok, "detail": detail})

    serial = serial_from_host(host)
    if not serial:
        return {
            **result,
            "error": "登录名里没有机器人编号，无法确定动作话题",
            "hint": "登录名要写成 用户名@elf3-<编号>.local，"
                    "编号就是机器人机身号。",
        }
    gateway = gateway_topic_for(serial)
    result["serial"] = serial
    result["gateway"] = gateway

    url = str(ws_url or "").strip()
    if not url:
        return {**result, "error": "还没有可用的连接地址", "hint": "先确认「连接方式」里的局域网地址。"}
    if not WS_RE.match(url):
        return {**result, "error": "地址格式不正确（只接受 ws:// 或 wss:// 开头的连接地址）"}
    lan, problem = lan_ip_arg(lan_ip)
    if problem:
        return {**result, "error": problem}
    if not (VOICE_DIR / "agent.py").is_file():
        return {**result, "error": "安装包不完整（缺少机器人端程序），请重新解压完整安装包",
                "hint": "请重新解压完整安装包，保留 robot_voice 目录。"}

    try:
        with session(host, port=port, user=user, password=password,
                     expected_fingerprint=expected_fingerprint) as (client, seen):
            result["fingerprint"] = seen
            done("登录机器人", f"{user}@{host}:{port}")

            home = _home(client)
            counts = _upload_assets(client, home)
            detail = []
            if counts["voice"]:
                detail.append(f"程序 {counts['voice']} 个")
            if counts["face"]:
                detail.append(f"表情资源 {counts['face']} 个")
            if counts["face_kept"]:
                detail.append(f"表情资源已在位 {counts['face_kept']} 个")
            done("同步机器人端文件", "、".join(detail) or "都已在位")

            dep_ok, dep_detail = ensure_dependency(client, home)
            note("机器人端依赖", dep_detail, dep_ok)
            if not dep_ok:
                return {**result, "error": "机器人端依赖没装成",
                        "hint": f"{dep_detail}；安装包里的 robot_voice/vendor 要在位"
                                "（重做一次打包即可带上）。"}

            linger_ok, linger_detail = _ensure_linger(client, user, password)
            note("后台常驻（Linger）", linger_detail, linger_ok)

            code, out, err = _install_voice_service(
                client, home, url, lan, gateway, password, 90.0, done, token=token, files_synced=True,
            )
            if code != 0:
                note("安装语音服务", _brief(err) or _brief(out) or f"install.sh 返回 {code}")
                return {**result, "error": "安装语音服务失败",
                        "hint": "看上面的 install.sh 输出；常见原因是 sudo 密码与 SSH 密码不同。"}
            done("安装语音服务", f"{url} · {gateway}")

            info = inspect(client)
            result["checks"] = _checks(info, gateway)
            for item in result["checks"]:
                steps.append({"label": item["label"], "ok": item["ok"],
                              "detail": item["detail"]})

            if install_face:
                face_ok = _ensure_face(client, info, home, password, done, note,
                                       files_changed=bool(counts["face"]))
                result["face_installed"] = face_ok

            _, active_out, _ = _run(client, VOICE_ACTIVE)
            active = active_out.strip() == "active"
            note("语音服务状态", active_out.strip() or "未知", active)
            _, logs, _ = _run(client, VOICE_JOURNAL)
            result["log"] = _brief(logs, 900)
            connected = "已连接控制台" in logs
            result["connected"] = connected
            note("校验连接", "机器人已连上控制台" if connected
                 else "服务已重启，日志里还没看到连接记录（等 3~5 秒看顶栏）", connected)

            result["ok"] = bool(active)
            if not active:
                result["error"] = "语音服务没起来"
                result["hint"] = "看下方日志；403 = 令牌不一致，先轮换令牌再配置一次。"
            elif not connected:
                result["hint"] = "服务在跑但还没连上：检查电脑防火墙是否放行 8443。"
            return result
    except RobotError as exc:
        steps.append({"label": "配置机器人", "ok": False, "detail": str(exc)})
        return {**result, "error": str(exc), "hint": exc.hint}
    except Exception as exc:
        steps.append({"label": "配置机器人", "ok": False, "detail": str(exc)[:160]})
        return {**result, "error": str(exc)[:160]}


def _home(client: Any) -> str:
    return _run(client, 'printf %s "$HOME"')[1].strip() or "/home/bxi"


def _write_token(client: Any, remote: str, token: str) -> bool:
    try:
        sftp = client.open_sftp()
        try:
            with sftp.file(remote, "wb") as fh:
                fh.write((token or "").encode("utf-8"))
            sftp.chmod(remote, 0o600)
        finally:
            sftp.close()
        return True
    except Exception:
        return False


def local_agent_version() -> str:
    """本机这份 agent.py 的版本号（体检时和机器人上报的版本比）。"""
    path = VOICE_DIR / "agent.py"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    match = re.search(r'^VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1) if match else ""


def _checks(info: dict[str, str], gateway: str) -> list[dict[str, Any]]:
    """把体检输出转换为控制台展示的检查项。"""
    py = info.get("PY", "none")
    ws = info.get("WS", "none")
    gw = info.get("GW", "0")
    cards = info.get("CARDS", "")
    free = info.get("FREE_MB", "")
    want = local_agent_version()
    have = info.get("AGENT_VER", "") or ""

    out: list[dict[str, Any]] = [
        {"label": "Python 运行时", "ok": py != "none" and _python_ok(py),
         "detail": f"{py}（需要 {PY_MIN[0]}.{PY_MIN[1]}+）" if py != "none" else "没有 python3"},
        {"label": "websockets 依赖", "ok": ws != "none",
         "detail": ws if ws != "none" else "缺失（用包内离线 wheel 补装）"},
        {"label": "系统与架构", "ok": True,
         "detail": f"{info.get('OS') or '未知系统'} · {info.get('ARCH') or '?'} · pip {info.get('PIP') or '无'}"},
        {"label": "录音放音工具", "ok": info.get("ALSA") == "yes",
         "detail": "arecord / aplay 在位" if info.get("ALSA") == "yes"
                   else "缺 alsa-utils（arecord/aplay），录不到也放不出"},
        {"label": "录音设备", "ok": bool(cards) and cards.isdigit() and int(cards) > 0,
         "detail": f"检测到 {cards} 个录音设备" if cards else "arecord -l 没有输出"},
        {"label": "音频组权限", "ok": info.get("AUDIOGRP") == "yes",
         "detail": "当前用户在 audio 组" if info.get("AUDIOGRP") == "yes"
                   else "不在 audio 组，麦克风会没权限（需管理员加组后重新登录）"},
        {"label": "后台服务环境", "ok": (info.get("SYSUSER") or "") in ("running", "degraded"),
         "detail": f"systemd 用户实例 {info.get('SYSUSER') or '未知'}"},
        {"label": "开机自启", "ok": info.get("AGENT_EN") == "enabled",
         "detail": f"voice-agent {info.get('AGENT_EN') or '未注册'}"
                   + ("" if info.get("AGENT_EN") == "enabled" else "（重启后不会自己起来）")},
        {"label": "后台常驻（Linger）", "ok": info.get("LINGER") == "yes",
         "detail": "Linger=yes（退出登录后服务仍在跑）" if info.get("LINGER") == "yes"
                   else "没开 Linger：SSH 断开后服务可能被 systemd 收掉"},
        {"label": "sudo 方式", "ok": True,
         "detail": "免密 sudo" if info.get("SUDO") == "nopasswd"
                   else "需要密码（配置时用 SSH 密码喂给 install.sh）"},
        {"label": "磁盘空间", "ok": bool(free) and free.isdigit() and int(free) > 200,
         "detail": f"家目录剩余 {free} MB" if free else "读不到"},
        {"label": "机器人端程序", "ok": info.get("AGENT") == "yes",
         "detail": f"agent.py 在位（v{have or '?'}）" if info.get("AGENT") == "yes"
                   else "缺 agent.py"},
        {"label": "两端版本一致", "ok": bool(want) and have == want,
         "detail": f"机器人 v{have or '?'} · 控制台 v{want or '?'}"
                   + ("（一致）" if have == want else "（已重新上传，重启服务后生效）")},
        {"label": "访问令牌文件", "ok": info.get("TOKEN") == "yes",
         "detail": "token 在位" if info.get("TOKEN") == "yes" else "缺 token"},
        {"label": "动作话题", "ok": gw not in ("0", ""),
         "detail": f"{gateway}（话题列表里有 {gw} 条 gateway/control/intent）"
                   if gw not in ("0", "") else
                   f"{gateway} 尚未出现：运控/网关没起来时正常，起机后再看"},
        {"label": "表情资源", "ok": info.get("FACE_MAP") == "yes",
         "detail": "expression_map.json 在位" if info.get("FACE_MAP") == "yes"
                   else "缺 expression_map.json（下一步会补）"},
        {"label": "原厂语音 bxi-voice", "ok": True,
         "detail": (info.get("ORIG") or "未在运行")[:80]},
    ]
    return out


def _ensure_face(client: Any, info: dict[str, str], home: str, password: str,
                 done, note, *, files_changed: bool) -> bool:
    """表情桥：服务没装就装，装了没起就重启；udev 规则缺了补上。"""
    face_home = posixpath.join(home, "elf3_face")
    if info.get("UDEV") != "yes":
        code, out, _ = _sudo(
            client,
            f"cp {shlex.quote(face_home)}/udev/99-bxi-dev.rules /etc/udev/rules.d/ && "
            "udevadm control --reload-rules && udevadm trigger",
            password, 45)
        note("安装屏幕串口规则", "已安装" if code == 0 else _brief(out), code == 0)

    enabled = info.get("FACE_EN") == "enabled"
    active = info.get("FACE_ACT") == "active"
    if enabled and active and not files_changed:
        done("表情桥服务", "elf3-face 已在运行")
        return True

    face_home_arg = shlex.quote(face_home)
    code, out, _ = _sudo(client, f"cd {face_home_arg} && FACE_HOME={face_home_arg} bash install_service.sh",
                         password, 120)
    if code == 0:
        done("表情桥服务", "已安装并启动（elf3-face）")
    else:
        note("表情桥服务", _brief(out) or "安装失败（可能缺 sudo 权限）", False)
    _, act, _ = _run(client, "systemctl is-active elf3-face")
    return act.strip() == "active"
