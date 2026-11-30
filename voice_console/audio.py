"""机器人单声道 s16le 音频的电平与提示音。"""

from __future__ import annotations

import math
import struct

import numpy as np

_FULL_SCALE = 32768.0


def peak(pcm: bytes) -> float:
    """峰值电平。判断"有没有人说话"比 RMS 直观，波形条用的就是它。"""
    if len(pcm) < 2:
        return 0.0
    samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2")
    return float(np.max(np.abs(samples))) / _FULL_SCALE


def make_chime(rate: int = 24000, kind: str = "up") -> bytes:
    """醒/睡的短提示音：up 上行两音，down 下行两音。"""
    if kind == "up":
        notes = [(660.0, 0.10), (990.0, 0.16)]
    elif kind == "down":
        notes = [(880.0, 0.10), (560.0, 0.16)]
    else:
        notes = [(760.0, 0.12)]

    frames: list[bytes] = []
    for freq, duration in notes:
        total = int(rate * duration)
        fade = max(1, int(rate * 0.012))     # 12ms 淡入淡出，避免爆音
        for i in range(total):
            env = min(1.0, i / fade, (total - i) / fade)
            value = int(11000 * env * math.sin(2 * math.pi * freq * i / rate))
            frames.append(struct.pack("<h", value))
    return b"".join(frames)
