#!/usr/bin/env python3
"""ELF3 机器人端语音代理。"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import inspect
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

VERSION = "1.0"
MIC_RATE = 16000
MIC_FRAME_BYTES = 640          # 20 ms @ 16 kHz mono s16le
SPK_RATE = 24000
MIC_QUEUE_FRAMES = 40
PLAYBACK_QUEUE_BLOCKS = 400
ALSA_BUFFER_US = 200_000
ALSA_PERIOD_US = 40_000
LOCAL_TTS_MAX_CHARS = 140
AUTH_RETRY_SEC = 20.0

FACE_WHITELIST = {"awkward", "think", "dance"}

# 按键值来自机器人已部署的 basic_actions、actions 和 handshake 模组。
ACTION_FIELDS: dict[str, tuple[str, int]] = {
    "applause": ("btn_10", 5),
    "hello": ("btn_10", 6),
    "handshake": ("btn_10", 30),
    "salute": ("btn_10", 33),
    "dance": ("btn_5", 1),
    "stop": ("btn_1", 1),
}
ACTION_COOLDOWN = {
    "applause": 5.0,
    "hello": 5.0,
    "handshake": 8.0,
    "salute": 9.0,
    "dance": 14.0,
    "stop": 0.0,
}
# 电脑端断线后，持续动作仍须限时退出。
ACTION_HOLD_LIMIT = 30.0
ACTION_COOLDOWN_DEFAULT = 8.0
ACTION_COOLDOWN_MARGIN = 1.0
AUTO_STOP_MARGIN = 4.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("voice-agent")


class _StderrDrain:
    """持续读取 ALSA 的 stderr，防止设备反复告警写满管道后阻塞音频。"""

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
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(OSError, ValueError):
                stream.close()

    def tail(self) -> str:
        with self._lock:
            return self._last


class Capture:
    """收到控制台采集指令后才占用麦克风。"""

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

    # 静音时仍会产帧，连续无数据表示采集设备或管道失去响应。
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
        self._stderr = _StderrDrain(proc, "arecord")
        return proc

    def _kill_proc(self) -> None:
        proc, self.proc = self.proc, None
        self.ok = False
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1)
            except Exception:
                try:
                    proc.kill()
                except Exception:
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
            except Exception as exc:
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
            except Exception:
                pass
            if self.proc is proc:
                self.proc = None
            self._stderr = None
            time.sleep(0.3)

    @classmethod
    def _read_exact(cls, stream, size: int) -> bytes:
        """管道可能短读，停滞时把已有字节交回采集线程。"""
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

    # 空闲窗口稍长于 aplay 的 200 ms 缓冲，避免尾音尚未播完就恢复采音。
    DRAIN_IDLE_SEC = 0.25

    def __init__(self, device: str) -> None:
        self.device = device
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=PLAYBACK_QUEUE_BLOCKS)
        self._proc: subprocess.Popen | None = None
        self._stderr: _StderrDrain | None = None
        self._lock = threading.Lock()
        self._busy = False
        self.on_drain = None
        self._thread = threading.Thread(target=self._run, name="playback", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _spawn(self) -> subprocess.Popen | None:
        cmd = [
            "aplay", "-q", "-D", self.device,
            "-f", "S16_LE", "-r", str(SPK_RATE), "-c", "1", "-t", "raw", "-",
            "-B", str(ALSA_BUFFER_US), "-F", str(ALSA_PERIOD_US),
        ]
        try:
            log.info("启动播放：%s", " ".join(cmd))
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            self._stderr = _StderrDrain(proc, "aplay")
            return proc
        except Exception as exc:
            log.error("无法启动 aplay：%s", exc)
            return None

    def _sink(self, item: bytes) -> None:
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
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if drained:
            log.info("已清空播报缓冲（%d 块）", drained)

    def stop(self) -> None:
        # 关闭时播放器可能已经退出，满队列上不可阻塞。
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        with self._lock:
            if self._proc is not None:
                try:
                    self._proc.terminate()
                except Exception:
                    pass
                self._proc = None


def ros_shell(inner: str, timeout: float = 12.0) -> tuple[bool, str]:
    """继承网关的 CycloneDDS 配置，保证命令能发现同域订阅者。"""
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
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return False, str(exc)

    out = (proc.stdout or b"").decode("utf-8", "replace").strip()
    err = (proc.stderr or b"").decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        return False, (err or out or f"退出码 {proc.returncode}")[:300]
    return True, (out or err)[:300]


GATEWAY_RE = re.compile(r"^(/robot_[A-Za-z0-9_]+_gateway)/control/intent$")
GATEWAY_TTL = 600.0
_GATEWAY_CACHE: dict[str, Any] = {"topic": "", "ts": 0.0}


def gateway_topic() -> str:
    env_value = (os.getenv("VOICE_ROS_GATEWAY") or "").strip()
    if env_value:
        if GATEWAY_RE.fullmatch(env_value):
            return env_value
        log.warning("VOICE_ROS_GATEWAY 不是有效的网关动作话题")
        return ""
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
    log.warning("未发现网关动作话题，请检查运控服务或设置 VOICE_ROS_GATEWAY")
    return ""


def run_action(name: str) -> tuple[bool, str]:
    """动作须经过网关的 control_safety_node。"""
    field_value = ACTION_FIELDS.get(name)
    if field_value is None:
        return False, f"未授权的动作：{name}"
    topic = gateway_topic()
    if not topic:
        return False, "网关动作话题不可用，请检查运控服务或设置 VOICE_ROS_GATEWAY"
    field, value = field_value
    payload = (
        '{header: {frame_id: ""}, session_id: "voice-link", user_id: "voice-link", '
        'user_label: "voice", cmd_vel: {linear: {x: 0.0, y: 0.0, z: 0.0}, '
        'angular: {x: 0.0, y: 0.0, z: 0.0}}, mode: 0, source: 0, '
        f'heartbeat_only: false, height_des: 0.0, {field}: {value}}}'
    )
    inner = (
        f"ros2 topic pub --once {topic} "
        f"gateway_interfaces/msg/ControlIntent '{payload}'"
    )
    ok, detail = ros_shell(inner, timeout=12.0)
    log.info("动作下发 %s（%s=%d）：%s", name, field, value, "成功" if ok else detail)
    return ok, detail


def say_text(text: str) -> tuple[bool, str]:
    """将识别文本作为单个 ROS 消息参数交给本地 TTS。"""
    clean = " ".join(str(text or "").split())[:LOCAL_TTS_MAX_CHARS]
    if not clean:
        return False, "空文本"
    payload = "{data: " + json.dumps(clean, ensure_ascii=False) + "}"
    inner = (
        "ros2 topic pub --once /tts/say std_msgs/msg/String "
        + shlex.quote(payload)
    )
    return ros_shell(inner, timeout=10.0)


def quiet_original_voice() -> None:
    """原厂助手由启动脚本拉起，会与语音代理争用同一个麦克风。"""
    try:
        found = subprocess.run(
            ["pgrep", "-af", "bxi-voice"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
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
    if name not in FACE_WHITELIST:
        return False, f"未授权的表情名：{name}"
    inner = (
        "ros2 topic pub --once /head_face/set std_msgs/msg/String "
        f"\"{{data: '{name}'}}\""
    )
    return ros_shell(inner, timeout=8.0)


class FaceKeeper:
    """头屏手动表情只保持五秒，代理需要定期续期。"""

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
            # 发送耗时也计入周期，给屏幕的手动保持窗口留出余量。
            started = time.monotonic()
            ok, detail = display_face(name)
            now = time.monotonic()
            if ok:
                if name != last_ok:
                    log.info("表情已下发（仅屏显）：%s", name)
                    last_ok = name
                last_err_at = 0.0
            elif now - last_err_at > self.ERROR_LOG_SEC:
                log.warning("表情下发失败：%s（每 %.0f 秒重试）", detail, self.KEEPALIVE_SEC)
                last_err_at = now
            self._wake.wait(max(0.5, self.KEEPALIVE_SEC - (now - started)))
            self._wake.clear()


def ws_connect(url: str, headers: dict[str, str]):
    """兼容 websockets 不同版本的请求头参数名。"""
    params = inspect.signature(websockets.connect).parameters
    header_arg = "additional_headers" if "additional_headers" in params else "extra_headers"
    return websockets.connect(url, max_size=None, ping_interval=20,
                              open_timeout=12, **{header_arg: headers})


class Agent:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.loop: asyncio.AbstractEventLoop | None = None
        self.mic_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=MIC_QUEUE_FRAMES)
        self.capture: Capture | None = None
        self.playback = Playback(args.speaker)
        # 电脑端收到播放完成回报后恢复采音。
        self.playback.on_drain = self._on_playback_drained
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
                backoff = AUTH_RETRY_SEC
            except websockets.exceptions.ConnectionClosed as exc:
                code = exc.rcvd.code if exc.rcvd else None
                if code == 4003:
                    log.error("电脑端拒绝了令牌（4003）。请更新 %s 后重启服务。",
                              Path(__file__).resolve().with_name("token"))
                    backoff = AUTH_RETRY_SEC
                else:
                    log.warning("连接中断：%s", exc)
            except Exception as exc:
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
        except Exception as exc:
            log.warning("推流结束：%s", exc)

    def _on_playback_drained(self) -> None:
        loop = self.loop
        if loop is None or loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(self._send_playback_done(), loop)

    async def _send_playback_done(self) -> None:
        if self.ws is None:
            return
        try:
            await self.ws.send(json.dumps({"type": "playback_done"}))
        except Exception:
            pass

    async def _on_control(self, raw: str) -> None:
        """单条错误控制帧不能中断语音连接。"""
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
        except Exception as exc:
            log.warning("控制帧处理失败（type=%s）：%s", msg.get("type"), exc)

    async def _dispatch_control(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "capture":
            on = bool(msg.get("on"))
            if self.capture is not None:
                self.capture.set_active(on)
            await self._report_capture()
        elif kind == "flush":
            # 等待 aplay 退出可能阻塞，麦克风推流仍须继续。
            await asyncio.to_thread(self.playback.flush)
        elif kind == "face":
            self.face.set(str(msg.get("name", "")))
        elif kind == "action":
            await self._handle_action(msg)
        elif kind == "say":
            text = str(msg.get("text", ""))
            threading.Thread(target=say_text, args=(text,), daemon=True).start()
        elif kind == "ping":
            if self.ws is not None:
                await self.ws.send(json.dumps({"type": "status", "info": {"rssi": None}}))

    async def _handle_action(self, msg: dict) -> None:
        name = str(msg.get("name") or "")
        request_id = str(msg.get("request_id") or "")
        try:
            hold_s = float(msg.get("hold_s"))
        except (TypeError, ValueError):
            hold_s = 0.0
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

        self.action_busy_until = (
            now + ACTION_COOLDOWN.get(name, ACTION_COOLDOWN_DEFAULT) + ACTION_COOLDOWN_MARGIN
        )
        ok, detail = await asyncio.to_thread(run_action, name)
        await self._report_action(name, ok, detail, request_id)
        # 持续动作（跳舞）加一层兜底：电脑端断线没发停止，自己也得回 normal
        if ok and hold_s > 0:
            self._schedule_auto_stop(min(hold_s, ACTION_HOLD_LIMIT) + AUTO_STOP_MARGIN)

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
        except Exception:
            pass

    async def _report_capture(self) -> None:
        if self.ws is None:
            return
        try:
            await self.ws.send(json.dumps({
                "type": "status",
                "info": {"capturing": bool(self.capture and self.capture.active)},
            }))
        except Exception:
            pass


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=f"ELF3 机器人端语音代理 {VERSION}")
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
    """配对产生的令牌文件优先于服务环境变量和前台参数。"""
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


SELFTEST_SEC = 3
SELFTEST_PCM = "/tmp/selftest.pcm"


def selftest() -> int:
    print(f"录制 {SELFTEST_SEC} 秒…")
    rec = subprocess.run(
        ["arecord", "-q", "-D", os.getenv("VOICE_MIC", "default"),
         "-f", "S16_LE", "-r", str(MIC_RATE), "-c", "1", "-t", "raw",
         "-d", str(SELFTEST_SEC), SELFTEST_PCM],
        capture_output=True,
    )
    if rec.returncode != 0:
        print("录制失败：", rec.stderr.decode("utf-8", "replace"))
        return 1
    size = os.path.getsize(SELFTEST_PCM)
    print(f"录到 {size} 字节，回放中…")
    subprocess.run(
        ["aplay", "-q", "-D", os.getenv("VOICE_SPEAKER", "default"),
         "-f", "S16_LE", "-r", str(MIC_RATE), "-c", "1", "-t", "raw", SELFTEST_PCM]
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
