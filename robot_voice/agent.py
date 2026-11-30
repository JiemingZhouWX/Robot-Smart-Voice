#!/usr/bin/env python3
"""ELF3 机器人端语音代理。

职责边界（刻意做得很窄）：
  1. 用 arecord 采集麦克风 16 kHz PCM，原样通过 WebSocket 送到本机
  2. 把本机回传的 24 kHz PCM 交给 aplay 播放
  3. 可选：把表情名转成 /head_face/set 显示指令（纯屏显，不涉及任何运动）
  4. 执行本机确认过的**固定动作**（鼓掌 / 挥手 / 握手 / 敬礼 / 跳舞），
     通过网关的 /control/intent 下发，走 control_safety_node 的安全链路

本程序不做语音识别、不做唤醒判断、不解析语义。动作意图与二次确认全部在电脑上完成，
机器人这边只认这些动作名 + 固定按键值，其余一律拒绝——即使电脑端被误用也动不了。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import queue
import re
import select
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import websockets

# VERSION 与控制台保持一致，现场用它核对两端是不是同一版。
# 动作话题不写死编号：环境变量 → ros2 topic list 自动探测 → 默认值，三级回落。
VERSION = "8.3"
MIC_RATE = 16000
MIC_FRAME_BYTES = 640          # 20 ms @ 16 kHz mono s16le
SPK_RATE = 24000

# 三表情规则（用户指定）：全程只用 awkward / think / dance，
# 其余表情一律停用——白名单是最后一道闸，电脑端发别的名字会被直接拒绝。
#   awkward = 待机/默认   think = 倾听（回答前后）   dance = 回答/动作/唱歌
FACE_WHITELIST = {"awkward", "think", "dance"}

# 只开放这几个动作，字段与取值来自机器人上的 mod 定义：
#   com.bxi.basic_actions/mod.yaml
#     applause -> btn_10 = 5
#     hello    -> btn_10 = 6
#     dance    -> btn_5  = 1   （normal → dance，持续状态）
#     normal   -> btn_1  = 1   （dance → normal，用来停止跳舞）
#   com.local.actions/mod.yaml      salute    -> btn_10 = 33
#   com.local.handshake/mod.yaml    handshake -> btn_10 = 30
ACTION_FIELDS: dict[str, tuple[str, int]] = {
    "applause": ("btn_10", 5),
    "hello": ("btn_10", 6),
    "handshake": ("btn_10", 30),
    "salute": ("btn_10", 33),
    "dance": ("btn_5", 1),
    "stop": ("btn_1", 1),
}
# 动作时长（秒）：执行期间拒绝新指令，避免连续触发把机器人叠在半空中
ACTION_COOLDOWN = {
    "applause": 5.0,
    "hello": 5.0,
    "handshake": 8.0,
    "salute": 9.0,
    "dance": 14.0,
    "stop": 0.0,
}
# 持续动作的安全上限：万一电脑端没发停止指令，到点自己回 normal
ACTION_HOLD_LIMIT = 30.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("voice-agent")


class _StderrDrain:
    """持续排空子进程的 stderr。

    为什么必须有它：`arecord` / `aplay` 的 stderr 是**管道**，Linux 管道缓冲
    默认 64 KB。以前只在进程退出后 `proc.stderr.read()` 读一次，运行期从不读，
    于是设备不稳时（ALSA overrun、USB 重连、采样率不匹配）子进程会写满管道、
    阻塞在 write 上，接着 `arecord` 不再产帧 —— 现场表现就是"机器人进程还在、
    但没有声音"，而且 `self.ok` 仍是 True，控制台完全看不出异常。

    这里起一条常驻线程逐行读走（丢弃内容、只留最后一行做诊断），
    日志按 LOG_EVERY 秒限流，避免刷屏。
    """

    LOG_EVERY = 10.0

    def __init__(self, proc: subprocess.Popen, tag: str) -> None:
        self.proc = proc
        self.tag = tag
        self.count = 0
        self._last = ""
        self._lock = threading.Lock()
        self._last_log = 0.0
        self._thread = threading.Thread(
            target=self._run, name=f"stderr-{tag}", daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        stream = self.proc.stderr
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                text = raw.decode("utf-8", "replace").strip()
                if not text:
                    continue
                with self._lock:
                    self.count += 1
                    self._last = text
                now = time.monotonic()
                if now - self._last_log >= self.LOG_EVERY:
                    self._last_log = now
                    log.warning("%s stderr：%s", self.tag, text[:200])
        except Exception:  # noqa: BLE001 - 排空线程绝不能把主流程带崩
            pass
        finally:
            with contextlib.suppress(Exception):
                stream.close()

    def tail(self) -> str:
        """最后一行 stderr（进程异常退出时用来解释原因）。"""
        with self._lock:
            return self._last


class Capture:
    """arecord 子进程采集，按 20 ms 一帧产出。

    默认**不开采**：只有电脑端发来 {"type":"capture","on":true} 才启动 arecord。
    关闭时立即终止进程，麦克风不再被占用，也不会有任何音频上行。
    """

    def __init__(self, device: str, loop: asyncio.AbstractEventLoop,
                 out: asyncio.Queue[bytes]) -> None:
        self.device = device
        self.loop = loop
        self.out = out
        self.proc: subprocess.Popen | None = None
        self._stop = threading.Event()
        self._active = threading.Event()
        self._thread: threading.Thread | None = None
        self._stderr: _StderrDrain | None = None
        self.ok = False

    # 连续这么久没有一帧音频就认为 arecord 卡住了，重建子进程。
    # 20 ms 一帧、即使全静音也会持续产帧，5 秒空白只可能是管道/设备出问题。
    STALL_SEC = 5.0

    @property
    def active(self) -> bool:
        return self._active.is_set()

    def set_active(self, on: bool) -> None:
        if on:
            if self._active.is_set():
                return
            self._active.set()
            log.info("采集已开启（%s）", self.device)
        else:
            if not self._active.is_set():
                return
            self._active.clear()
            self._kill_proc()
            log.info("采集已停止，麦克风释放")
            try:
                self.loop.call_soon_threadsafe(self._drain)
            except RuntimeError:
                pass

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="capture", daemon=True)
        self._thread.start()

    def _spawn(self) -> subprocess.Popen:
        cmd = [
            "arecord", "-q", "-D", self.device,
            "-f", "S16_LE", "-r", str(MIC_RATE), "-c", "1", "-t", "raw", "-",
        ]
        log.info("启动采集：%s", " ".join(cmd))
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, bufsize=0)
        # 必须挂排空线程：stderr 管道写满会把 arecord 卡死在 write 上（A1）
        self._stderr = _StderrDrain(proc, "arecord")
        return proc

    def _kill_proc(self) -> None:
        proc, self.proc = self.proc, None
        self.ok = False
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass

    def _drain(self) -> None:
        while True:
            try:
                self.out.get_nowait()
            except asyncio.QueueEmpty:
                return

    def _run(self) -> None:
        while not self._stop.is_set():
            if not self._active.is_set():
                self.ok = False
                time.sleep(0.12)
                continue

            try:
                proc = self._spawn()
                self.proc = proc
            except Exception as exc:  # noqa: BLE001
                log.error("无法启动 arecord：%s", exc)
                time.sleep(3)
                continue

            time.sleep(0.2)
            if proc.poll() is not None:
                err = self._stderr.tail() if self._stderr is not None else ""
                log.error("arecord 立即退出（设备 %s 不可用）：%s", self.device, err[:300])
                self.ok = False
                self._stderr = None
                time.sleep(3)
                continue

            self.ok = True
            log.info("采集已就绪：%s", self.device)
            assert proc.stdout is not None
            while not self._stop.is_set() and self._active.is_set():
                frame = self._read_exact(proc.stdout, MIC_FRAME_BYTES)
                if len(frame) < MIC_FRAME_BYTES:
                    # 读不满一帧：设备被拔掉，或者卡在 stderr 上（A1 的排空线程
                    # 已经消除后者）。连续 STALL_SEC 没有任何字节时重建子进程，
                    # 而不是让采集线程永远挂在 read 上。
                    if self._active.is_set() and not self._stop.is_set():
                        log.warning(
                            "采集无数据超过 %.0f 秒，重建 arecord（设备 %s）",
                            self.STALL_SEC, self.device,
                        )
                    break
                try:
                    self.loop.call_soon_threadsafe(self._offer, frame)
                except RuntimeError:
                    break
            self.ok = False
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                pass
            if self.proc is proc:
                self.proc = None
            self._stderr = None
            time.sleep(0.3)

    @classmethod
    def _read_exact(cls, stream, size: int) -> bytes:
        """管道 read(n) 可能短读，必须攒够一帧，否则会误判设备掉线。

        加一个"完全没数据"的等待上限（STALL_SEC）。有数据就继续攒，
        连续 STALL_SEC 一个字节都没有才返回已有的半帧 —— 调用方据此重建
        arecord。分帧尺寸（640 字节）与攒帧逻辑本身没有变。
        """
        buf = bytearray()
        while len(buf) < size:
            if os.name == "posix":
                try:
                    ready, _, _ = select.select([stream], [], [], cls.STALL_SEC)
                except (OSError, ValueError):
                    ready = [stream]      # 不能 select 就退回阻塞读
                if not ready:
                    return bytes(buf)
            chunk = stream.read(size - len(buf))
            if not chunk:
                break
            buf.extend(chunk)
        return bytes(buf)

    def _offer(self, frame: bytes) -> None:
        if self.out.full():
            try:
                self.out.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self.out.put_nowait(frame)
        except asyncio.QueueFull:
            pass

    def stop(self) -> None:
        self._stop.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


class Playback:
    """aplay 子进程播放，支持随时清空缓冲（打断播报）。"""

    # 一波音频写完后等这么久还没有新帧，就认为这一波播完了：
    # aplay 缓冲上限 200ms（-B 200000），0.25s 足够它把尾音播干净
    DRAIN_IDLE_SEC = 0.25

    def __init__(self, device: str) -> None:
        self.device = device
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=400)
        self._proc: subprocess.Popen | None = None
        self._stderr: _StderrDrain | None = None
        self._lock = threading.Lock()
        self._busy = False
        # 播放波结束回调（playback 线程内调用，返回 None）；
        # Agent 用它向电脑端回报 playback_done
        self.on_drain = None
        self._thread = threading.Thread(target=self._run, name="playback", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _spawn(self) -> subprocess.Popen | None:
        cmd = [
            "aplay", "-q", "-D", self.device,
            "-f", "S16_LE", "-r", str(SPK_RATE), "-c", "1", "-t", "raw", "-",
            "-B", "200000", "-F", "40000",
        ]
        try:
            log.info("启动播放：%s", " ".join(cmd))
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            # 同上：不排空 stderr，aplay 告警一多就会卡住写入（A1）
            self._stderr = _StderrDrain(proc, "aplay")
            return proc
        except Exception as exc:  # noqa: BLE001
            log.error("无法启动 aplay：%s", exc)
            return None

    def _sink(self, item: bytes | None) -> None:
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._proc = self._spawn()
            proc = self._proc
        if proc is None or proc.stdin is None:
            return
        try:
            proc.stdin.write(item)
            proc.stdin.flush()
        except (BrokenPipeError, ValueError):
            with self._lock:
                self._proc = None

    def _run(self) -> None:
        while True:
            try:
                # 播放中给一个短的等待窗：窗内没有新帧 = 这一波推完了
                item = self._queue.get(timeout=self.DRAIN_IDLE_SEC if self._busy else None)
            except queue.Empty:
                self._busy = False
                if self.on_drain is not None:
                    with contextlib.suppress(Exception):
                        self.on_drain()
                continue
            if item is None:
                break
            self._busy = True
            self._sink(item)

    def write(self, pcm: bytes) -> None:
        if not pcm:
            return
        try:
            self._queue.put_nowait(pcm)
        except queue.Full:
            self.flush()

    def flush(self) -> None:
        """清空播放队列并重启 aplay，用于用户插话时立即闭嘴。"""
        drained = 0
        while True:
            try:
                self._queue.get_nowait()
                drained += 1
            except queue.Empty:
                break
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        if drained:
            log.info("已清空播报缓冲（%d 块）", drained)

    def stop(self) -> None:
        # 原来的阻塞 put(None) 在关机瞬间队列满时会卡住整个
        # _shutdown（aplay 已不再消费）。这里只投"尽力送达"的停止标记。
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        with self._lock:
            if self._proc is not None:
                try:
                    self._proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
                self._proc = None


def ros_shell(inner: str, timeout: float = 12.0) -> tuple[bool, str]:
    """在 ROS 环境里跑一条 ros2 命令，返回 (成功, 说明)。

    关键：先 `set -a` 引入网关自己的 env.conf。这台机器上的 ROS 节点用的是
    CycloneDDS + 自定义 DDS 配置，只对齐 ROS_DOMAIN_ID / RMW 是不够的——
    新建进程会看不见任何节点，`ros2 topic pub` 一直等订阅者直到超时。
    套用 systemd 的 EnvironmentFile（不打印任何内容）就正常了。
    """
    env_file = os.getenv("VOICE_ROS_ENV_FILE", "/opt/bxi/bxi_rc_ros2/env.conf")
    env = dict(os.environ)
    setup = ""
    if env_file:
        setup = f"set -a; . {env_file} >/dev/null 2>&1; set +a; "
    setup += (
        "source /opt/ros/humble/setup.bash >/dev/null 2>&1; "
        "source /opt/bxi/bxi_rc_ros2/setup.bash >/dev/null 2>&1; "
    )
    cmd = ["bash", "-c", setup + inner]
    try:
        proc = subprocess.run(cmd, env=env, timeout=timeout,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.TimeoutExpired:
        return False, f"ros2 命令超时（{timeout:.0f}s）：没有节点接收，检查 DDS 环境"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)

    out = (proc.stdout or b"").decode("utf-8", "replace").strip()
    err = (proc.stderr or b"").decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        return False, (err or out or f"退出码 {proc.returncode}")[:300]
    return True, (out or err)[:300]


# ---------------------------------------------------------------------------
# 动作话题：机器人编号就在网关话题名里
#   /robot_elf3_119_gateway/control/intent  ← 119 是这台机器人的编号
# v6.x 之前这里是写死的字符串，换一台同型号机器人（编号 82 / 112 …）之后
# 动作全部"确认了但不动"，日志里是 ros2 等订阅者等到 12 秒超时。
# 现在三级回落：
#   1. 环境变量 VOICE_ROS_GATEWAY —— 控制台「一键配置机器人」按登录名解析
#      出编号后写进 voice-agent.service，这是正常路径；
#   2. `ros2 topic list` 实时探测（进程内缓存 10 分钟，探测失败不写缓存）；
#   3. 老默认值兜底并打警告 —— 行为与 v6.x 完全一致，不会比原来更差。
DEFAULT_GATEWAY_TOPIC = "/robot_elf3_119_gateway/control/intent"
GATEWAY_RE = re.compile(r"^(/robot_[A-Za-z0-9_]+_gateway)/control/intent$")
GATEWAY_TTL = 600.0
_GATEWAY_CACHE: dict[str, Any] = {"topic": "", "ts": 0.0}


def gateway_topic() -> str:
    """当前机器人该往哪个网关话题发动作。"""
    env_value = (os.getenv("VOICE_ROS_GATEWAY") or "").strip()
    if env_value:
        return env_value
    now = time.monotonic()
    if _GATEWAY_CACHE["topic"] and now - _GATEWAY_CACHE["ts"] < GATEWAY_TTL:
        return str(_GATEWAY_CACHE["topic"])
    ok, out = ros_shell("ros2 topic list", timeout=10.0)
    if ok:
        found = [line.strip() for line in out.splitlines()
                 if GATEWAY_RE.match(line.strip())]
        if found:
            topic = sorted(found)[0]
            _GATEWAY_CACHE.update(topic=topic, ts=now)
            log.info("动作话题自动探测到 %s", topic)
            return topic
    log.warning("没探测到网关动作话题，暂时回落到 %s"
                "（换过机器人就在服务里配 VOICE_ROS_GATEWAY）", DEFAULT_GATEWAY_TOPIC)
    return DEFAULT_GATEWAY_TOPIC


def run_action(name: str) -> tuple[bool, str]:
    """触发一个本体动作。

    走和手机 App 完全相同的入口：/control/intent → control_safety_node →
    /control/final → /motion_commands，不绕过安全节点直连 /motion_commands。

    每个动作对应 ControlIntent 里不同的按键槽位：鼓掌/挥手/握手/敬礼在 btn_10，
    跳舞在 btn_5，停下（normal 事件）在 btn_1。
    """
    field_value = ACTION_FIELDS.get(name)
    if field_value is None:
        return False, f"未授权的动作：{name}"
    field, value = field_value
    payload = (
        '{header: {frame_id: ""}, session_id: "voice-link", user_id: "voice-link", '
        'user_label: "voice", cmd_vel: {linear: {x: 0.0, y: 0.0, z: 0.0}, '
        'angular: {x: 0.0, y: 0.0, z: 0.0}}, mode: 0, source: 0, '
        f'heartbeat_only: false, height_des: 0.0, {field}: {value}}}'
    )
    inner = (
        f"ros2 topic pub --once {gateway_topic()} "
        f"gateway_interfaces/msg/ControlIntent '{payload}'"
    )
    ok, detail = ros_shell(inner, timeout=12.0)
    log.info("动作下发 %s（%s=%d）：%s", name, field, value, "成功" if ok else detail)
    return ok, detail


def say_text(text: str) -> tuple[bool, str]:
    """用机器人自带的离线 TTS 播一句话（云端合成失败时的兜底）。

    整条 ros2 命令以前是 `'{{data: "{text}"}}'` 单引号拼接，
    文本里只要有一个 `'` 就会跳出 shell 引号 —— 而 text 可以来自 ASR 歌名，
    等于用户说一句话就能决定机器人端 shell 的内容。
    现在把文本交给 json.dumps 生成 YAML 双引号标量（转义规则与 JSON 一致），
    整段 payload 再交给 shlex.quote，任何引号/反斜杠都不会逃出参数边界。
    140 字截断与空白折叠保持不变（防超长 YAML）。
    """
    clean = " ".join(str(text or "").split())[:140]
    if not clean:
        return False, "空文本"
    payload = "{data: " + json.dumps(clean, ensure_ascii=False) + "}"
    inner = (
        "ros2 topic pub --once /tts/say std_msgs/msg/String "
        + shlex.quote(payload)
    )
    return ros_shell(inner, timeout=10.0)


def quiet_original_voice() -> None:
    """停掉原厂 bxi-voice。

    它是运控启动脚本（xbox 启动定义）顺带拉起的**另一个语音助手**：有自己的唤醒词、
    自己的豆包会话、自己的离线 TTS（带男声模型）。两套一起跑的结果就是——
    同一句话两个声音同时出来，还会互相抢麦克风。

    它只是运控的子进程，停掉不影响走路和平衡；下次重启机器人程序会再被拉起，
    所以每次启动都检查一遍。确实要保留它就加 --keep-original-voice。
    """
    try:
        found = subprocess.run(
            ["pgrep", "-af", "bxi-voice"],
            capture_output=True, text=True, timeout=5,
        )
    except Exception as exc:  # noqa: BLE001
        log.info("检查原厂语音助手失败：%s", exc)
        return

    pids: list[int] = []
    for line in (found.stdout or "").splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2 or "pgrep" in parts[1]:
            continue
        if "bxi-voice" not in parts[1]:
            continue
        try:
            pids.append(int(parts[0]))
        except ValueError:
            continue

    if not pids:
        log.info("原厂语音助手未在运行，无需处理")
        return

    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            continue
    log.warning(
        "已停用原厂语音助手（%s），避免两套语音链路同时出声",
        ",".join(str(p) for p in pids),
    )


def display_face(name: str) -> tuple[bool, str]:
    """只往头部屏的显示话题发一条字符串，不碰任何运动话题。

    这里刻意不打日志：调用方是 FaceKeeper，每几秒续一次，
    成功/失败都由它按"变化才说"的规则记录，否则日志会被刷屏。
    """
    if name not in FACE_WHITELIST:
        return False, f"未授权的表情名：{name}"
    inner = (
        "ros2 topic pub --once /head_face/set std_msgs/msg/String "
        f"\"{{data: '{name}'}}\""
    )
    return ros_shell(inner, timeout=8.0)


class FaceKeeper:
    """把"当前该显示的表情"持续顶在头部屏上。

    为什么需要它：`/head_face/set` 只是**临时**覆盖。桥接节点
    （elf3_face_bridge）默认只保持 `manual_hold_sec`（5 秒），到点就回落到
    运控状态机的 `normal → friendly`——在用户眼里就是一张没精神的沮丧脸。
    表情下发本身没失败，只是"过期"了。

    所以这里每 3 秒把当前表情重发一次，用 5 秒的保持窗口自然衔接：
      * 没开语音时（agent 开机就在跑）也一直是待机的无奈尴尬脸；
      * 对话中的倾听（think）能一直挂着，直到静默关闭；
      * 电脑端断开（不在对话中）自动回到待机表情。
    """

    KEEPALIVE_SEC = 3.0     # 必须明显小于桥接层的 manual_hold_sec（5 秒）
    ERROR_LOG_SEC = 30.0    # 一直失败时不要每 3 秒报一次

    def __init__(self, initial: str = "awkward") -> None:
        self._desired = initial if initial in FACE_WHITELIST else "awkward"
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="face-keeper", daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def set(self, name: str) -> None:
        """切换表情。同名重复调用忽略；不同名立刻下发，不等下一个心跳。"""
        if name not in FACE_WHITELIST:
            log.warning("拒绝未授权的表情名：%s", name)
            return
        with self._lock:
            same = name == self._desired
            self._desired = name
        if not same:
            self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _run(self) -> None:
        last_ok = ""
        last_err_at = 0.0
        while not self._stop.is_set():
            with self._lock:
                name = self._desired
            # 从"开始下发"起算周期：单次 ros2 CLI 约 1 秒，若从结束起算，
            # 实际周期会变成 4 秒多，离 5 秒的 hold 只剩不到 1 秒余量。
            started = time.monotonic()
            ok, detail = display_face(name)
            now = time.monotonic()
            if ok:
                if name != last_ok:
                    log.info("表情已下发（仅屏显）：%s", name)
                    last_ok = name
                last_err_at = 0.0
            elif now - last_err_at > self.ERROR_LOG_SEC:
                # 机器人刚开机时 ROS 环境可能还没就绪，这里会自己重试
                log.warning("表情下发失败：%s（每 %.0f 秒重试）", detail, self.KEEPALIVE_SEC)
                last_err_at = now
            self._wake.wait(max(0.5, self.KEEPALIVE_SEC - (now - started)))
            self._wake.clear()


def ws_connect(url: str, headers: dict[str, str]):
    """兼容 websockets 新旧版本的请求头参数名。"""
    import inspect

    params = inspect.signature(websockets.connect).parameters
    if "additional_headers" in params:      # websockets >= 13
        return websockets.connect(url, max_size=None, ping_interval=20,
                                  open_timeout=12, additional_headers=headers)
    return websockets.connect(url, max_size=None, ping_interval=20,
                              open_timeout=12, extra_headers=headers)


class Agent:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.loop: asyncio.AbstractEventLoop | None = None
        self.mic_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=40)
        self.capture: Capture | None = None
        self.playback = Playback(args.speaker)
        # 这一波播放结束就回报电脑端：电脑端把欢迎语/提示的
        # 静音窗口立即收口，机器人播完即可收音。旧电脑端不认识这条
        # 消息会直接忽略，协议向后兼容。
        self.playback.on_drain = self._on_playback_drained
        # 默认表情就是待机的无奈尴尬脸：没连上电脑端、没开语音时也是它
        self.face = FaceKeeper("awkward")
        self.ws = None
        self.connected = False
        self.action_busy_until = 0.0
        self._auto_stop_task: asyncio.Task | None = None

    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.capture = Capture(self.args.mic, self.loop, self.mic_queue)
        self.capture.start()
        self.playback.start()
        self.face.start()

        backoff = 1.0
        while True:
            try:
                await self._session()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except websockets.exceptions.InvalidStatus as exc:
                code = getattr(exc.response, "status_code", "?")
                log.error("电脑端拒绝连接（HTTP %s）：访问令牌不匹配或已轮换。", code)
                log.error("把最新令牌写入 %s 后重启服务即可。",
                          Path(__file__).resolve().with_name("token"))
                backoff = 20.0
            except websockets.exceptions.ConnectionClosed as exc:
                code = exc.rcvd.code if exc.rcvd else None
                if code == 4003:
                    log.error("电脑端拒绝了令牌（4003）。请更新 %s 后重启服务。",
                              Path(__file__).resolve().with_name("token"))
                    backoff = 20.0
                else:
                    log.warning("连接中断：%s", exc)
            except Exception as exc:  # noqa: BLE001
                log.warning("连接中断：%s", exc)
            self.connected = False
            log.info("%.0f 秒后重连 %s", backoff, self.args.server)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 1.8, 10.0)

    async def _session(self) -> None:
        # 令牌走 Authorization 头，不进 URL、不进访问日志
        headers = {"Authorization": f"Bearer {self.args.token}"} if self.args.token else {}
        log.info("连接控制台：%s", self.args.server)

        async with ws_connect(self.args.server, headers) as ws:
            self.ws = ws
            self.connected = True
            await ws.send(json.dumps({
                "type": "hello",
                "info": {
                    "mic": self.args.mic,
                    "speaker": self.args.speaker,
                    "version": VERSION,
                    "host": os.uname().nodename,
                    "capturing": bool(self.capture and self.capture.active),
                    "actions": sorted(ACTION_FIELDS),
                },
            }, ensure_ascii=False))
            log.info("已连接控制台，等待电脑端开启采集")

            sender = asyncio.create_task(self._sender(ws), name="sender")
            try:
                async for message in ws:
                    if isinstance(message, (bytes, bytearray)):
                        self.playback.write(bytes(message))
                    else:
                        await self._on_control(message)
            finally:
                sender.cancel()
                self.ws = None
                # 和电脑端断了就说明不在对话里：屏幕回到待机的无奈尴尬脸
                self.face.set("awkward")

    async def _sender(self, ws) -> None:
        try:
            while True:
                frame = await self.mic_queue.get()
                if not self.capture or not self.capture.ok:
                    continue
                await ws.send(frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("推流结束：%s", exc)

    def _on_playback_drained(self) -> None:
        """Playback 线程回调：这一波音频播完了，通知电脑端（跨线程投递）。"""
        loop = self.loop
        if loop is None or loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(self._send_playback_done(), loop)

    async def _send_playback_done(self) -> None:
        if self.ws is None:
            return
        try:
            await self.ws.send(json.dumps({"type": "playback_done"}))
        except Exception:  # noqa: BLE001
            pass

    async def _on_control(self, raw: str) -> None:
        """控制帧入口：整体兜底，任何一帧坏了都只丢这一帧。

        以前这里没有 try/except：`hold_s` 传个非数字会 ValueError，帧是数组
        会 AttributeError，异常穿透 `_session()` 的 async for，整条连接关闭
        再重连（1~20 秒）。现在解析失败只记日志返回，连接保持。
        """
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(msg, dict):
            log.warning("忽略非对象控制帧：%.80s", raw)
            return
        try:
            await self._dispatch_control(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("控制帧处理失败（type=%s）：%s", msg.get("type"), exc)

    async def _dispatch_control(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "capture":
            on = bool(msg.get("on"))
            if self.capture is not None:
                self.capture.set_active(on)
            await self._report_capture()
        elif kind == "flush":
            # terminate + wait 最坏阻塞 1 秒，不能放在事件循环里，
            # 否则这 1 秒的麦克风帧全堆在队列里随后被丢。
            await asyncio.to_thread(self.playback.flush)
        elif kind == "face":
            # 交给 FaceKeeper：它负责立刻上屏 + 每 3 秒续期，
            # 否则桥接层的 5 秒 hold 一过就掉回状态机的 friendly 脸
            self.face.set(str(msg.get("name", "")))
        elif kind == "action":
            await self._handle_action(msg)
        elif kind == "say":
            text = str(msg.get("text", ""))
            threading.Thread(target=say_text, args=(text,), daemon=True).start()
        elif kind == "ping":
            if self.ws is not None:
                await self.ws.send(json.dumps({"type": "status", "info": {"rssi": None}}))

    @staticmethod
    def _as_float(value: Any, default: float = 0.0) -> float:
        """控制帧里的数值字段一律走这里：类型写错就用默认值，绝不抛异常。"""
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    async def _handle_action(self, msg: dict) -> None:
        """只认白名单里的动作，且带冷却；结果回报给电脑端。"""
        name = str(msg.get("name") or "")
        request_id = str(msg.get("request_id") or "")
        hold_s = self._as_float(msg.get("hold_s"), 0.0)
        now = time.monotonic()

        # 停止永远优先：哪怕正在冷却、机器人正在跳舞，也必须让它立刻停
        if name == "stop":
            self._cancel_auto_stop()
            self.action_busy_until = 0.0
            ok, detail = await asyncio.to_thread(run_action, name)
            await self._report_action(name, ok, detail, request_id)
            return

        if now < self.action_busy_until:
            await self._report_action(name, False, "上一个动作还在执行", request_id)
            return
        if name not in ACTION_FIELDS:
            log.warning("拒绝未授权的动作：%s", name)
            await self._report_action(name, False, "不在动作白名单内", request_id)
            return

        self.action_busy_until = now + ACTION_COOLDOWN.get(name, 8.0) + 1.0
        ok, detail = await asyncio.to_thread(run_action, name)
        await self._report_action(name, ok, detail, request_id)
        # 持续动作（跳舞）加一层兜底：电脑端断线没发停止，自己也得回 normal
        if ok and hold_s > 0:
            self._schedule_auto_stop(min(hold_s, ACTION_HOLD_LIMIT) + 4.0)

    def _schedule_auto_stop(self, delay: float) -> None:
        self._cancel_auto_stop()
        self._auto_stop_task = asyncio.create_task(self._auto_stop_later(delay))

    def _cancel_auto_stop(self) -> None:
        task, self._auto_stop_task = self._auto_stop_task, None
        if task is not None and not task.done():
            task.cancel()

    async def _auto_stop_later(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        log.warning("%.0f 秒内没收到停止指令，自动回 normal（防止一直跳）", delay)
        await asyncio.to_thread(run_action, "stop")
        self.action_busy_until = 0.0

    async def _report_action(self, name: str, ok: bool, detail: str,
                             request_id: str) -> None:
        if self.ws is None:
            return
        try:
            await self.ws.send(json.dumps({
                "type": "action_result",
                "name": name,
                "ok": bool(ok),
                "error": "" if ok else detail,
                "detail": detail,
                "request_id": request_id,
            }, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass

    async def _report_capture(self) -> None:
        if self.ws is None:
            return
        try:
            await self.ws.send(json.dumps({
                "type": "status",
                "info": {"capturing": bool(self.capture and self.capture.active)},
            }))
        except Exception:  # noqa: BLE001
            pass


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ELF3 机器人端语音代理")
    parser.add_argument("--server", default=os.getenv("VOICE_SERVER", ""),
                        help="ws://电脑IP:8770/robot 或 wss://公网地址/robot")
    parser.add_argument("--token", default="")
    parser.add_argument("--token-file", default=os.getenv("VOICE_TOKEN_FILE", ""),
                        help="令牌文件路径，默认与本脚本同目录的 token")
    parser.add_argument("--mic", default=os.getenv("VOICE_MIC", "default"))
    parser.add_argument("--speaker", default=os.getenv("VOICE_SPEAKER", "default"))
    parser.add_argument("--keep-original-voice", action="store_true",
                        help="保留原厂 bxi-voice 语音助手（默认停掉，避免两个声音一起说）")
    parser.add_argument("--selftest", action="store_true", help="本地录放自检")
    args = parser.parse_args()
    args.token = resolve_token(args)
    if not args.server and not args.selftest:
        parser.error("必须提供 --server（或设置 VOICE_SERVER 环境变量）")
    return args


def resolve_token(args: argparse.Namespace) -> str:
    """令牌优先从文件读（600 权限），避免出现在进程参数/环境里。

    顺序：--token-file / VOICE_TOKEN_FILE / 同目录 token 文件 → 环境变量 → --token
    """
    candidates = []
    if getattr(args, "token_file", ""):
        candidates.append(args.token_file)
    candidates.append(str(Path(__file__).resolve().with_name("token")))
    for path in candidates:
        try:
            text = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            log.info("已从 %s 读取访问令牌", path)
            return text
    env_token = os.getenv("VOICE_TOKEN", "").strip()
    if env_token:
        return env_token
    return getattr(args, "token", "") or ""


def selftest() -> int:
    """录 3 秒再放 3 秒，确认麦克风和扬声器都能用。"""
    print("录制 3 秒…")
    rec = subprocess.run(
        ["arecord", "-q", "-D", os.getenv("VOICE_MIC", "default"),
         "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "raw", "-d", "3", "/tmp/selftest.pcm"],
        capture_output=True,
    )
    if rec.returncode != 0:
        print("录制失败：", rec.stderr.decode("utf-8", "replace"))
        return 1
    size = os.path.getsize("/tmp/selftest.pcm")
    print(f"录到 {size} 字节，回放中…")
    subprocess.run(
        ["aplay", "-q", "-D", os.getenv("VOICE_SPEAKER", "default"),
         "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "raw", "/tmp/selftest.pcm"]
    )
    print("自检完成")
    return 0


def main() -> int:
    args = parse_args()
    if args.selftest:
        return selftest()

    agent = Agent(args)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    if not args.keep_original_voice:
        quiet_original_voice()

    def _shutdown(*_args):
        log.info("收到退出信号")
        if agent.capture:
            agent.capture.stop()
        agent.playback.stop()
        agent.face.stop()
        for task in asyncio.all_tasks(loop):
            task.cancel()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        loop.run_until_complete(agent.run())
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        loop.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
