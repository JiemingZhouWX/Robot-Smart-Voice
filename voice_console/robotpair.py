"""一键接入：控制台通过 SSH 把令牌写到机器人并重装语音服务。

设计边界（很重要，别越界）：
* **只执行本文件里的固定命令**，接口层不接受任何用户提供的命令字符串——
  否则这个接口就成了「用控制台当跳板执行任意命令」的放大器。
* 目标主机来自**登录名（user@host）**，不要求先单独配 robot.host；
  但主机必须过 `validate_host` 体检（不允许路径、端口、协议片段），
  且只用作 paramiko 的连接参数，永远不会被拼进 shell。
* 首次接入记下主机指纹，之后指纹变了直接拒绝——握手阶段就断，密码不会发出去，
  命令一条都不会执行。

远端要的东西：SSH 可登录、`~/voice_link/install.sh` 已存在（第一次接入前要先把
robot_voice 上传到机器人 `~/voice_link/`，install.sh 必须在里面）。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import ipaddress
import posixpath
import re
import shlex
from pathlib import Path
from typing import Any

USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
# 机器人地址：IPv4 / 主机名 / mDNS 名（elf3-119.local）。不允许路径、端口、协议片段。
HOST_RE = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9.-]{0,251}[a-zA-Z0-9])?$")
LINK_DIR = "voice_link"
INSTALL_REL = "voice_link/install.sh"


def validate_host(host: str) -> str:
    """机器人地址体检，返回错误文案（空串表示通过）。

    这个值决定 lan_ip() 用哪块网卡判断、一键接入 SSH 登哪台机器，
    改它必须走受控入口（/api/config 里先过这里）。
    """
    value = str(host or "").strip()
    if not value:
        return "机器人地址不能为空"
    if len(value) > 253 or not HOST_RE.match(value):
        return "地址只能包含字母、数字、点、连字符（IP 或主机名）"
    return ""


# 登录名 user@host：用户段不允许 @ 和空白，主机段复用 HOST_RE 的骨架
LOGIN_RE = re.compile(r"^([A-Za-z0-9._-]+)@([a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,251}[a-zA-Z0-9])?)$")


def parse_login(login: str, default_user: str = "bxi") -> tuple[str, str, str]:
    """把「登录名」拆成 (user, host, 错误文案)。

    界面只让用户填登录名和密码（例如 bxi@elf3-82.local），
    主机地址跟着登录名走，不再单独配。规则：
    * 有 @：必须整体匹配 LOGIN_RE，主机段再过一遍 validate_host；
    * 无 @：整串当主机名，用户名沿用 default_user（已存的 ssh_user）。
    """
    value = str(login or "").strip()
    if not value:
        return "", "", "登录名不能为空"
    if "@" in value:
        matched = LOGIN_RE.match(value)
        if not matched:
            return "", "", "登录名格式：用户名@机器人地址（例如 bxi@elf3-82.local）"
        user = matched.group(1).lower()
        host = matched.group(2)
        problem = validate_host(host)
        if problem:
            return "", "", problem
        if not USER_RE.match(user):
            return "", "", "用户名只能是小写字母、数字、下划线、连字符"
        return user, host, ""
    problem = validate_host(value)
    if problem:
        return "", "", problem
    return str(default_user or "bxi").strip(), value, ""


def available() -> bool:
    """paramiko 在不在。缺了不崩，接口会把这句原样带给用户。"""
    try:
        import paramiko  # noqa: F401
    except Exception:  # noqa: BLE001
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
    """首次接受并记下指纹；配置里有指纹时必须一致。

    这个方法在**认证之前**被调用，所以指纹不符时密码还没发出去。
    """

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
    """跑一条远端命令，返回 (退出码, stdout, stderr)。

    stdin_text：写进远端 stdin 再关掉写端。install.sh 的 --sudo-stdin
    靠它拿 sudo 密码 —— 走 stdin 而不是参数，远端 `ps` 里看不到密码。
    """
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
    """执行一次接入，返回逐步骤结果。

    任何一步失败都立刻返回，`steps` 里能看出卡在哪。
    """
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

    def done(label: str, gen: str = "") -> None:
        steps.append({"label": label, "ok": True, "detail": gen})

    def fail(label: str, error: str, gen: str = "") -> dict[str, Any]:
        steps.append({"label": label, "ok": False, "detail": gen})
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
    except Exception as exc:  # noqa: BLE001
        return fail("连接机器人", str(exc)[:160])

    result["fingerprint"] = policy.seen
    done("登录机器人", f"{user}@{host}:{port}")

    try:
        code, out, err = _run(client, f"mkdir -p ~/{LINK_DIR} && chmod 700 ~/{LINK_DIR}")
        if code != 0:
            return fail("准备目录", _brief(err) or f"mkdir 返回 {code}")
        home = _run(client, "printf %s \"$HOME\"")[1].strip() or f"/home/{user}"
        token_path = posixpath.join(home, f"{LINK_DIR}/token")

        # 用 SFTP 写，令牌不会出现在远端进程参数里（printf 方式会短暂可见）
        sftp = client.open_sftp()
        try:
            with sftp.file(token_path, "wb") as fh:
                fh.write(token.encode("utf-8"))
            sftp.chmod(token_path, 0o600)
        finally:
            sftp.close()
        done("写入访问令牌", f"{token_path}（600，{len(token)} 位）")

        install = f"~/{INSTALL_REL}"
        exists_code, _, _ = _run(client, f"test -f {install}")
        if exists_code != 0:
            result["hint"] = ("机器人上还没有语音服务：先点「一键配置机器人」补齐机器人端程序，"
                          "再重试接入")
            return fail("安装语音服务", f"机器人上没有 {install}")

        # 一键接入也可能碰上"程序在位、依赖没装"的机器人，
        # 这里顺手补一次。机器人端还是旧程序、没有 offline_install.py 时跳过并说明，
        # 不阻断接入 —— 旧程序本来也不依赖这一步。
        script = posixpath.join(home, f"{LINK_DIR}/offline_install.py")
        if _run(client, f"test -f {shlex.quote(script)}")[0] == 0:
            dep_ok, dep_detail = ensure_dependency(client, home)
            if dep_ok:
                done("机器人端依赖", dep_detail)
            else:
                return fail("机器人端依赖", "依赖没装成", dep_detail)
        else:
            done("机器人端依赖", "机器人端程序是旧版，跳过（点「一键配置机器人」会补齐）")

        # 裸机没登录过时 /run/user/<uid> 不存在，systemctl --user 连不上 bus。
        # 先开 Linger 再装服务；失败不阻断（install.sh 会给出具体错误）。
        linger_ok, linger_detail = _ensure_linger(client, user, password)
        done("后台常驻（Linger）" if linger_ok else "后台常驻（Linger，未成功）", linger_detail)

        if lan:
            # 根证书先落地：install.sh 看到 root.crt 才会给 unit 加 SSL_CERT_FILE
            ca_remote = _push_ca(client, home)
            done("推送根证书", ca_remote or "没找到控制台的根证书，跳过")

        # 非交互 SSH 默认没有 XDG_RUNTIME_DIR，systemctl --user 会连不上 bus
        # 顺手把动作话题按机器人编号写好，省得换机后动作全超时
        cmd = _install_cmd(install, ws_url, lan,
                           gateway_topic_for(serial_from_host(host))
                           if serial_from_host(host) else "")
        code, out, err = _run(client, cmd, timeout=timeout,
                              stdin_text=f"{password}\n" if lan else "")
        if code != 0:
            return fail("安装语音服务", _brief(err) or _brief(out) or f"install.sh 返回 {code}")

        active_code, active_out, _ = _run(client, "systemctl --user is-active voice-agent")
        active = active_out.strip() == "active"
        result["active"] = active
        if not active:
            return fail("启动语音服务", f"服务状态：{active_out.strip() or '未知'}")
        done("安装并启动服务", "语音服务已启动")

        _, logs, _ = _run(
            client,
            "export XDG_RUNTIME_DIR=/run/user/$(id -u); "
            "journalctl --user -u voice-agent --since '90 seconds ago' --no-pager "
            "2>/dev/null | tail -40",
        )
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
    except Exception as exc:  # noqa: BLE001
        return fail("执行接入", str(exc)[:160])
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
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
    """开一条受控 SSH 会话，yield (client, 本次看到的主机指纹)。

    新增：接入机器人与改服务地址都要连机器人，把连接 +
    指纹校验这段收在一处。语义与 pair() 里的那段完全一致：
      * 指纹不符 → 抛 RobotError，密码不会发出去；
      * 认证失败 / 连不上 → 抛 RobotError，文案直接能给人看。
    """
    if not available():
        raise RobotError("控制台环境缺 paramiko", "在 voice_console 环境执行：pip install paramiko")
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
        raise RobotError("SSH 密码为空", "填一次就行，勾选「记住」下次不用再输。")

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
            "主机指纹变了，已中止",
            f"上次记录 {exc.expected}，这次是 {exc.seen}。换过机器就清掉 "
            "data/config.json 里的 robot.ssh_fingerprint；没换过则可能是中间人，先查网络。",
        )
    except paramiko.AuthenticationException:
        raise RobotError("SSH 登录名或密码不正确，请重新输入")
    except (TimeoutError, OSError) as exc:
        raise RobotError(f"连不上 {host}:{value}", str(exc)[:120])
    except Exception as exc:  # noqa: BLE001
        raise RobotError(str(exc)[:160])
    try:
        yield client, policy.seen
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


WS_RE = re.compile(r"^wss?://[A-Za-z0-9](?:[A-Za-z0-9._-]*)(?::\d{1,5})?(?:/[A-Za-z0-9._~%/-]*)?$")


def lan_ip_arg(lan_ip: str) -> tuple[str, str]:
    """校验要传给 install.sh --ip 的地址，返回 (地址, 错误文案)。

    这个值会拼进远端命令行，除了 shlex.quote 之外再加一道格式检查：
    只收 IPv4 点分十进制，别的（空、域名、带空格的东西）一律挡在本地。
    空串是合法输入 —— 表示"不碰机器人 /etc/hosts"，明文链路就一直走这条。
    """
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


def _install_cmd(install: str, url: str, lan_ip: str, gateway: str = "") -> str:
    """拼远端 install.sh 调用：地址在前，--ip / --gateway 只在需要时追加。

    非交互 SSH 默认没有 XDG_RUNTIME_DIR，systemctl --user 会连不上 bus。
    gateway：动作话题里带机器人编号，换机器必须跟着换；空串表示不写，
    由 agent.py 用 ros2 topic list 自动探测。
    """
    cmd = (
        "export XDG_RUNTIME_DIR=/run/user/$(id -u); "
        f"bash {install} {shlex.quote(url)}"
    )
    if lan_ip:
        # --sudo-stdin：写 /etc/hosts 要 root，而机器人往往没配免密 sudo。
        # 密码由 _run 的 stdin_text 喂进去，不进命令行参数。
        cmd += f" --ip {shlex.quote(lan_ip)} --sudo-stdin"
    if gateway:
        # install.sh 自己会用正则再校验一遍，这里再 quote 一次防参数注入
        cmd += f" --gateway {shlex.quote(gateway)}"
    return cmd


CA_REL = ("data", "tls", "pki", "authorities", "local", "root.crt")


def local_ca() -> Path | None:
    """控制台的根证书（公开部分）。没启用 TLS 时这个文件本来就不存在。"""
    path = Path(__file__).resolve().parent.joinpath(*CA_REL)
    return path if path.is_file() else None


def _push_ca(client: Any, home: str) -> str:
    """把根证书传到 ~/voice_link/root.crt，返回远端路径（失败给空串）。

    agent 那边靠 SSL_CERT_FILE 只认这一张（install.sh 写进 unit）。传不过去就
    返回空串，install.sh 会因为文件不存在而不写那一行 —— 宁可当作"没证书"，
    也不要留一个指向空文件的变量。
    """
    ca = local_ca()
    if ca is None:
        return ""
    remote = posixpath.join(home, LINK_DIR, "root.crt")
    try:
        payload = ca.read_bytes()
        sftp = client.open_sftp()
        try:
            with sftp.file(remote, "wb") as fh:
                fh.write(payload)
            sftp.chmod(remote, 0o644)
        finally:
            sftp.close()
    except Exception:  # noqa: BLE001
        return ""
    return remote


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
    """把机器人端服务的目标地址改成 ws_url 并重启。

    换网络（局域网换了 IP / 公网域名变了）之后，机器人得知道往哪连。
    这里复用机器人上现成的 install.sh：它本来就会重写 voice-agent.service
    的 Environment=VOICE_SERVER 并 restart，令牌从 ~/voice_link/token 读，
    不再重复一套 systemd 逻辑。

    lan_ip：传了就让 install.sh 顺手把 /etc/hosts 里那行
    "elf3-console.local → 电脑地址" 换掉。只有局域网 TLS 才需要 —— 证书 SAN
    是主机名，机器人得解析得到它。空串时命令行与默认行为一字不差。
    """
    steps: list[dict[str, Any]] = []
    result: dict[str, Any] = {"ok": False, "steps": steps, "error": "", "hint": "", "log": ""}

    url = str(ws_url or "").strip()
    if not url:
        return {**result, "error": "还没有可用的连接地址"}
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
                    "error": f"机器人上没有 ~/{INSTALL_REL}",
                    "hint": "先用「一键接入机器人」装好语音服务，再回来同步地址。",
                }

            if lan:
                # 先把根证书推过去：install.sh 只有在目录里看到 root.crt 才会给
                # unit 加 SSL_CERT_FILE。放前面才能保证这次重启就用上。
                ca_remote = _push_ca(client, _run(client, 'printf %s "$HOME"')[1].strip()
                                     or f"/home/{user}")
                done("推送根证书", ca_remote or "没找到控制台的根证书，跳过")

            # 非交互 SSH 没有 XDG_RUNTIME_DIR，systemctl --user 会连不上 bus
            # 同步地址时也把动作话题带上，避免把 provision 写好的
            # VOICE_ROS_GATEWAY 冲掉（否则只能退到自动探测）。
            gw = gateway_topic_for(serial_from_host(host)) if serial_from_host(host) else ""
            cmd = _install_cmd(f"~/{INSTALL_REL}", url, lan, gw)
            code, out, err = _run(client, cmd, timeout=timeout,
                                  stdin_text=f"{password}\n" if lan else "")
            if code != 0:
                return {**result, "error": _brief(err) or _brief(out) or f"install.sh 返回 {code}"}
            done("写入服务地址", "已同步到机器人" + ("（局域网加密地址）" if lan else ""))

            _, active_out, _ = _run(client, "systemctl --user is-active voice-agent")
            active = active_out.strip() == "active"
            if not active:
                return {**result, "error": f"服务没起来：{active_out.strip() or '未知'}"}
            done("重启语音服务", "语音服务已启动")

            _, logs, _ = _run(
                client,
                "export XDG_RUNTIME_DIR=/run/user/$(id -u); "
                "journalctl --user -u voice-agent --since '30 seconds ago' --no-pager "
                "2>/dev/null | tail -20",
            )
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


# ---------------------------------------------------------------------------
# 一键配置机器人
# ---------------------------------------------------------------------------
# 和「一键接入」的区别：接入只写令牌 + 重装服务；配置把新机器人从"裸机"带到
# "能跟控制台说话、能做动作、能显示表情"的完整状态：
#   * 从登录名解析机器人编号（bxi@elf3-119.local → 119），推出动作话题；
#   * 自动处理主机指纹（换机器时不再要求手改 config.json）；
#   * 缺什么补什么：agent.py / install.sh / 表情桥 / udev 规则 / Linger；
#   * 最后做一遍体检并把结果逐条回给前端。
# 安全边界与 pair() 完全一致：只执行本文件里的固定命令，参数一律 quote。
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

# 机器人端离线依赖。机器人在客户现场常常没有外网，缺 websockets 时
# 以前只会在体检里点一颗红点，然后 agent 起不来。现在把 wheel 一起带上去装。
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
    """从机器人地址里取编号：elf3-119.local → 119，取不到返回空串。

    只认 elf3-<数字>(.local) 这一种形状。以前有人把 IP 填进来，也能靠
    「最后一段数字」猜，但猜错就会把动作发到别的机器人上，所以这里不猜。
    """
    matched = SERIAL_RE.match(str(host or "").strip())
    return matched.group(1) if matched else ""


def gateway_topic_for(serial: str) -> str:
    return GATEWAY_FMT.format(serial=serial)


def _put_file(sftp: Any, local: Path, remote: str, mode: int,
              overwrite: bool = True) -> bool:
    """上传一个文件，返回是否真的传了（内容大小相同视为已是最新）。"""
    try:
        st = sftp.stat(remote)
        if not overwrite:
            return False
        if int(getattr(st, "st_size", 0) or 0) == local.stat().st_size:
            return False
    except OSError:
        pass
    sftp.put(str(local), remote)
    try:
        sftp.chmod(remote, mode)
    except OSError:
        pass
    return True


def _upload_assets(client: Any, home: str) -> dict[str, int]:
    """把包内的 robot_voice 资源补齐到机器人。

    * ~/voice_link/*  每次覆盖（程序要跟着控制台走）；
    * ~/elf3_face/*   **只补缺**，绝不覆盖 —— 那台机器上可能已经调过表情映射。
    """
    counts = {"voice": 0, "face": 0, "face_kept": 0}
    link_dir = posixpath.join(home, LINK_DIR)
    face_dir = posixpath.join(home, "elf3_face")
    # 程序目录里放 token（600）与根证书，目录本身也要收紧到 700 ——
    # 以前只靠 pair() 里的 chmod，走「一键配置」首次建目录时是默认 755。
    _run(client, f"mkdir -p {shlex.quote(link_dir)} {shlex.quote(face_dir)} && "
                 f"chmod 700 {shlex.quote(link_dir)}")
    sftp = client.open_sftp()
    try:
        for name, mode in VOICE_FILES:
            src = VOICE_DIR / name
            if not src.is_file():
                continue
            if _put_file(sftp, src, posixpath.join(link_dir, name), mode):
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
                if _put_file(sftp, path, remote, mode, overwrite=False):
                    counts["face"] += 1
                else:
                    counts["face_kept"] += 1
    finally:
        sftp.close()
    return counts


def _upload_vendor(client: Any, home: str) -> int:
    """把 robot_voice/vendor 的 wheel 传到机器人 ~/voice_link/vendor。

    overwrite=False：同名文件已在位就不再传（版本钉死了，重传没有意义）。
    """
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
            if _put_file(sftp, path, posixpath.join(remote_dir, path.name), 0o644,
                         overwrite=False):
                sent += 1
    finally:
        sftp.close()
    return sent


def ensure_dependency(client: Any, home: str, timeout: float = 300.0) -> tuple[bool, str]:
    """确保机器人上装好 requirements.txt 里钉的包，**全程离线**。

    以前体检只报「websockets 缺失」的红点，然后就卡在"服务起不来"——
    客户现场的机器人没有外网，现场也没人能在机器人上 pip 装包。
    现在把 wheel 传上去，由机器人本地的 offline_install.py 自己装
    （pip --user 优先，pip 不可用就解压 wheel 到用户 site-packages）。
    """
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


# 一次 SSH 把体检做完：每行 KEY=VALUE，解析在本地做，避免多次往返。
# 体检还覆盖：pip 在不在、发行版/架构、arecord+aplay、声卡数量、音频组、
# systemd --user、sudo 是否免密、家目录剩余空间、机器人端 agent 版本号。
# 这些以前全靠"配完发现没声音"反推，现在配置时就能看见。
# systemd --user、sudo 是否免密、家目录剩余空间、机器人端 agent 版本。
# 这些以前全靠"配完发现没声音"反推，现在配置前就能看见。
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


def _sudo(client: Any, command: str, password: str, timeout: float = 90.0) -> tuple[int, str]:
    """用 sudo 跑一条固定命令，密码走 stdin（不出现在 ps / 日志里）。"""
    return _run(client, f"sudo -S -p '' bash -c {shlex.quote(command)}",
                timeout=timeout, stdin_text=f"{password}\n")


def _ensure_linger(client: Any, user: str, password: str) -> tuple[bool, str]:
    """确保用户级 systemd 在没人登录时也在跑（开机常驻）。

    必须在装服务**之前**做：裸机第一次配置时，这个用户可能从开机起就没登录过，
    /run/user/<uid> 根本不存在，install.sh 里的 `systemctl --user` 连 bus 都
    连不上，整个安装直接失败。`loginctl enable-linger` 会让 systemd 在开机时
    就把这个目录和用户实例拉起来 —— 顺带保证重启之后语音服务自己回来。
    """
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
    """把一台同型号机器人配置到可用状态。

    expected_fingerprint 传空串表示"这是新机器，先接受并记下指纹"——调用方
    （app.py）只在主机地址与配置里不同的时候这样做；同一个地址指纹变了仍然
    硬失败，那是中间人信号，不能自动放行。
    """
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
            "hint": "登录名要写成 用户名@elf3-<编号>.local（例如 bxi@elf3-82.local），"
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
                "hint": "打包不完整：重做一次 dist 目录（tools/build_dist.py）。"}

    try:
        with session(host, port=port, user=user, password=password,
                     expected_fingerprint=expected_fingerprint) as (client, seen):
            result["fingerprint"] = seen
            done("登录机器人", f"{user}@{host}:{port}")

            # 1) 补齐机器人端程序与表情资源
            counts = _upload_assets(client, _home(client))
            detail = []
            if counts["voice"]:
                detail.append(f"程序 {counts['voice']} 个")
            if counts["face"]:
                detail.append(f"表情资源 {counts['face']} 个")
            if counts["face_kept"]:
                detail.append(f"表情资源已存在 {counts['face_kept']} 个（未覆盖）")
            done("同步机器人端文件", "、".join(detail) or "都已在位")

            # 2) 令牌：SFTP 写，600，不进进程参数
            home = _home(client)
            token_path = posixpath.join(home, f"{LINK_DIR}/token")
            if not _write_token(client, token_path, token):
                note("写入访问令牌", f"{token_path} 写不进去（磁盘满 / 权限？）", False)
                return {**result, "error": "写入访问令牌失败",
                        "hint": "确认机器人磁盘没满、登录用户对安装目录有写权限。"}
            done("写入访问令牌", f"{token_path}（600）")

            # 3) 机器人端依赖：裸机没装 websockets 时在这里补齐。
            #    必须在装服务之前 —— 服务起来了但 import 失败，日志只会给一行
            #    ModuleNotFoundError，现场看不出是缺依赖。
            dep_ok, dep_detail = ensure_dependency(client, home)
            note("机器人端依赖", dep_detail, dep_ok)
            if not dep_ok:
                return {**result, "error": "机器人端依赖没装成",
                        "hint": f"{dep_detail}；安装包里的 robot_voice/vendor 要在位"
                                "（重做一次打包即可带上）。"}

            # 4) 后台常驻：裸机没登录过时 /run/user/<uid> 不存在，服务根本装不上。
            #    这一步要在装服务之前，失败也继续（install.sh 会给出更具体的错）。
            linger_ok, linger_detail = _ensure_linger(client, user, password)
            note("后台常驻（Linger）", linger_detail, linger_ok)

            # 5) 根证书（局域网 TLS 才需要）
            if lan:
                ca_remote = _push_ca(client, home)
                done("推送根证书", ca_remote or "没有找到控制台根证书，跳过")

            # 6) 重装服务：地址 + 动作话题 + hosts 一起写
            cmd = _install_cmd(f"~/{INSTALL_REL}", url, lan, gateway)
            code, out, err = _run(client, cmd, timeout=90.0,
                                  stdin_text=f"{password}\n" if lan else "")
            if code != 0:
                note("安装语音服务", _brief(err) or _brief(out) or f"install.sh 返回 {code}")
                return {**result, "error": "安装语音服务失败",
                        "hint": "看上面的 install.sh 输出；常见原因是 sudo 密码与 SSH 密码不同。"}
            done("安装语音服务", f"{url} · {gateway}")

            # 7) 体检
            info = inspect(client)
            result["checks"] = _checks(info, gateway)
            for item in result["checks"]:
                steps.append({"label": item["label"], "ok": item["ok"],
                              "detail": item["detail"]})

            # 8) 表情桥：资源已在，缺服务就装
            if install_face:
                face_ok = _ensure_face(client, info, home, password, steps, done, note)
                result["face_installed"] = face_ok

            # 9) 服务状态 + 连接日志
            _, active_out, _ = _run(client, "systemctl --user is-active voice-agent")
            active = active_out.strip() == "active"
            note("语音服务状态", active_out.strip() or "未知", active)
            _, logs, _ = _run(
                client,
                "export XDG_RUNTIME_DIR=/run/user/$(id -u); "
                "journalctl --user -u voice-agent --since '90 seconds ago' --no-pager "
                "2>/dev/null | tail -30",
            )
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
    except Exception as exc:  # noqa: BLE001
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
    except Exception:  # noqa: BLE001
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
    """把体检结果翻译成人话。ok=False 的条目会显示成红点，但不中止流程。

    把「能不能真的跑起来」的前提条件都列出来：解释器版本、录音放音
    工具、声卡、音频组、systemd 用户实例、sudo 方式、磁盘余量、两端版本。
    以前只报 Python/websockets 三项，剩下全靠现场试。
    """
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
                 steps: list[dict[str, Any]], done, note) -> bool:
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
    if enabled and active:
        done("表情桥服务", "elf3-face 已在运行")
        return True

    code, out, _ = _sudo(client, f"cd {face_home} && bash install_service.sh", password, 120)
    if code == 0:
        done("表情桥服务", "已安装并启动（elf3-face）")
    else:
        note("表情桥服务", _brief(out) or "安装失败（可能缺 sudo 权限）", False)
    _, act, _ = _run(client, "systemctl is-active elf3-face")
    return act.strip() == "active"
