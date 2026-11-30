"""音频小工具：电平计算、提示音合成。

全部输入输出都是 16 bit 小端单声道 PCM 裸流。
"""

from __future__ import annotations

import math
import struct

import numpy as np


def rms_level(pcm: bytes) -> float:
    """归一化 RMS 电平，0.0 ~ 1.0。

    说明：当前**没有调用点** —— 波形与电平用的是 peak()（峰值更能反映
    "有没有人说话"）。保留它是给离线探针/以后做 VAD 用，不是死代码清理对象。
    """
    if len(pcm) < 2:
        return 0.0
    samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.float32)
    if samples.size == 0:
        return 0.0
    rms = float(np.sqrt(np.mean(np.square(samples))))
    # -60 dBFS 映射到 0，满量程映射到 1
    level = rms / 32768.0
    if level <= 0.001:
        return 0.0
    db = 20.0 * math.log10(level)
    return max(0.0, min(1.0, (db + 60.0) / 60.0))


def peak(pcm: bytes) -> float:
    if len(pcm) < 2:
        return 0.0
    samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2")
    if samples.size == 0:
        return 0.0
    return float(np.max(np.abs(samples))) / 32768.0


def make_chime(rate: int = 24000, kind: str = "up") -> bytes:
    """生成一段短提示音，用于"已进入唤醒态/已退出"的听觉反馈。"""
    if kind == "up":
        notes = [(660.0, 0.10), (990.0, 0.16)]
    elif kind == "down":
        notes = [(880.0, 0.10), (560.0, 0.16)]
    else:
        notes = [(760.0, 0.12)]

    frames: list[bytes] = []
    for freq, duration in notes:
        total = int(rate * duration)
        fade = max(1, int(rate * 0.012))
        for i in range(total):
            env = min(1.0, i / fade, (total - i) / fade)
            value = int(11000 * env * math.sin(2 * math.pi * freq * i / rate))
            frames.append(struct.pack("<h", value))
    return b"".join(frames)


def silence(ms: int, rate: int = 16000) -> bytes:
    """生成静音帧。

    说明：当前**没有调用点** —— 上行静音的写法是 `b"\\x00" * len(frame)`
    （长度跟着原帧走，采样率变了也不用改）。这个函数留给离线探针使用。
    改采样率时记得两处语义一致。
    """
    return b"\x00\x00" * int(rate * ms / 1000)
