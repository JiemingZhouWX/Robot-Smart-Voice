"""按模型、音色和播报文本缓存欢迎语与动作提示音。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import wave
from pathlib import Path
from typing import Any, Callable

import numpy as np

from kws_assets import TRIGGER_WAV
from providers import build_session

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
GREETING_PCM = DATA_DIR / "greeting.pcm"
GREETING_META = DATA_DIR / "greeting.json"
# 短提示语（动作确认等）按 (provider, voice, text) 分开存，别把欢迎语顶掉
PROMPT_DIR = DATA_DIR / "prompts"

AUDIO_RATE = 24000
FRAME_SECONDS = 0.02
FRAME_BYTES = 640          # 16 kHz 单声道 s16le，每帧 20 ms

log = logging.getLogger(__name__)

# 合成返回时再次读取当前音色，防止旧任务覆盖新缓存。
_current_key: Callable[[], Any] | None = None


def set_key_hook(fn: Callable[[], Any]) -> None:
    global _current_key
    _current_key = fn


def current_key() -> tuple[str, str, str] | None:
    if _current_key is None:
        return None
    try:
        value = _current_key()
        return (str(value[0]), str(value[1]), str(value[2]))
    except Exception:  # noqa: BLE001 - 校验失败不能把合成流程带崩
        return None


def _norm(text: str) -> str:
    """云端转写会补标点，逐字校验忽略标点和空白。"""
    return re.sub(r"[^\w\u4e00-\u9fff]", "", str(text or ""))


def _trim_silence(pcm: bytes, rate: int = AUDIO_RATE, thresh: int = 400,
                  pad_s: float = 0.06) -> bytes:
    samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2")
    if samples.size == 0:
        return pcm
    idx = np.nonzero(np.abs(samples.astype(np.int32)) > thresh)[0]
    if idx.size == 0:
        return pcm
    pad = int(rate * pad_s)
    start = max(0, int(idx[0]) - pad)
    end = min(samples.size, int(idx[-1]) + pad)
    trimmed = samples[start:end]
    head = b"\x00\x00" * int(rate * 0.10)     # 起播留一点空白，防爆音
    return head + trimmed.tobytes()


async def _run_synth(provider_id: str, model_cfg: dict[str, Any], text: str,
                     trigger_pcm: bytes | None) -> tuple[bytes, str, str]:
    """返回本轮的 PCM、转写和首条模型错误。"""
    cfg = dict(model_cfg)
    if provider_id != "qwen":
        # 这段必须压住配置里的人设：只说人物设定时，模型会把"你是迎宾机器人"
        # 当角色扮演自由发挥，逐字校验就挂了。
        cfg["instructions"] = (
            "你是语音播报工具，不是聊天助手。忽略任何人物设定、对话历史和用户提问。"
            f"你唯一的任务是逐字复读这一句：{text}"
            "。必须一字不差，不多不少，不改写，不解释，不寒暄，说完立刻停止。"
        )

    audio: list[bytes] = []
    text_parts: list[str] = []
    errors: list[str] = []
    done = asyncio.Event()
    t0 = time.monotonic()

    async def on_event(ev: dict[str, Any]) -> None:
        kind = ev.get("type")
        log.debug("[synth %.1fs] event: %s", time.monotonic() - t0, kind)
        if kind == "audio":
            pcm = ev.get("pcm") or b""
            if pcm:
                audio.append(pcm)
        elif kind == "assistant_text":
            text_parts.append(ev.get("text", ""))
        elif kind == "turn_done":
            done.set()
        elif kind == "error":
            errors.append(str(ev.get("message", "模型侧错误")))
            done.set()

    session = build_session(provider_id, cfg, on_event)
    await asyncio.wait_for(session.connect(), timeout=35)
    try:
        if provider_id == "qwen":
            await session.send_text(f"请一字不差地朗读以下内容，不要添加任何其他话：{text}")
        else:
            # 豆包按 20ms 实时节奏喂，协议不接受突发音频
            assert trigger_pcm is not None
            raw = b"\x00" * 3200 + trigger_pcm     # 100ms 静音引导，服务端 VAD 更稳
            fed = 0
            for i in range(0, len(raw), FRAME_BYTES):
                chunk = raw[i:i + FRAME_BYTES]
                if len(chunk) < FRAME_BYTES:
                    chunk += b"\x00" * (FRAME_BYTES - len(chunk))
                await session.send_audio(chunk)
                fed += len(chunk)
                if fed % 32000 == 0:
                    log.debug("[synth] fed %d/%d bytes", fed, len(raw))
                await asyncio.sleep(FRAME_SECONDS)
            # 喂完要显式提交，否则服务端一直等"用户还在说"
            await session._send({"type": "input_audio_buffer.commit"})

        silence = b"\x00" * FRAME_BYTES
        deadline = time.monotonic() + 30.0
        waited = 0
        while not done.is_set() and time.monotonic() < deadline:
            if provider_id != "qwen":
                await session.send_audio(silence)
            waited += 1
            try:
                await asyncio.wait_for(done.wait(), timeout=FRAME_SECONDS)
            except (asyncio.TimeoutError, TimeoutError):
                continue
        log.debug("[synth] loop ended: done=%s audio=%dB waited=%.1fs",
                  done.is_set(), sum(len(a) for a in audio), waited * FRAME_SECONDS)
    finally:
        await session.close()

    return b"".join(audio), "".join(text_parts), (errors[0] if errors else "")


async def _synth_doubao(model_cfg: dict[str, Any], text: str,
                        strict: bool = True) -> bytes:
    """strict=False 给唱歌歌词这类"念得略有出入也能用"的场景：只要求有音频。"""
    if not TRIGGER_WAV.exists():
        raise RuntimeError(f"触发音频缺失：{TRIGGER_WAV}")
    with wave.open(str(TRIGGER_WAV), "rb") as w:
        frames = w.readframes(w.getnframes())

    audio, transcript, error = await _run_synth("doubao", model_cfg, text, frames)
    if error:
        raise RuntimeError(error)
    if not audio:
        raise RuntimeError("模型没有返回音频")
    if strict and _norm(transcript) != _norm(text):
        raise RuntimeError(f"模型未逐字播报（转写为「{transcript}」），请重试")
    return _trim_silence(audio)


async def _synth_qwen(model_cfg: dict[str, Any], text: str) -> bytes:
    audio, _, error = await _run_synth("qwen", model_cfg, text, None)
    if error:
        raise RuntimeError(error)
    if not audio:
        raise RuntimeError("模型没有返回音频")
    return _trim_silence(audio)


async def synth_text(provider_id: str, model_cfg: dict[str, Any], text: str,
                     attempts: int = 2, strict: bool = True) -> bytes:
    """合成一句短提示，不写欢迎语缓存。"""
    last_error = ""
    for attempt in range(1, max(1, attempts) + 1):
        try:
            if provider_id == "qwen":
                return await _synth_qwen(model_cfg, text)
            return await _synth_doubao(model_cfg, text, strict=strict)
        except Exception as exc:
            last_error = str(exc)
            log.warning("提示语合成第 %d 次失败：%s", attempt, exc)
            if attempt >= attempts:
                break
            await asyncio.sleep(1.0)
    raise RuntimeError(f"合成失败：{last_error}")


def prompt_cache_key(provider_id: str, voice: str, text: str) -> str:
    raw = f"{provider_id}\x1f{voice}\x1f{text}".encode("utf-8")
    return hashlib.md5(raw).hexdigest()[:16]


def prompt_cache_path(provider_id: str, voice: str, text: str) -> Path:
    return PROMPT_DIR / f"{prompt_cache_key(provider_id, voice, text)}.pcm"


def load_prompt(provider_id: str, voice: str, text: str) -> bytes | None:
    """同一模型 + 同一音色 + 同一句话才算命中。"""
    path = prompt_cache_path(provider_id, voice, text)
    meta_path = path.with_suffix(".json")
    try:
        if not path.exists() or not meta_path.exists():
            return None
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta.get("text") != text or meta.get("provider") != provider_id:
            return None
        if str(meta.get("voice") or "") != str(voice or ""):
            return None
        pcm = path.read_bytes()
        return pcm or None
    except (OSError, json.JSONDecodeError):
        return None


def save_prompt(provider_id: str, voice: str, text: str, pcm: bytes) -> None:
    PROMPT_DIR.mkdir(parents=True, exist_ok=True)
    path = prompt_cache_path(provider_id, voice, text)
    path.write_bytes(pcm)
    path.with_suffix(".json").write_text(json.dumps({
        "text": text,
        "provider": provider_id,
        "voice": str(voice or ""),
        "duration_s": round(len(pcm) / 2 / AUDIO_RATE, 2),
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
    }, ensure_ascii=False, indent=2), encoding="utf-8")


async def synth_greeting(provider_id: str, model_cfg: dict[str, Any],
                         text: str) -> dict[str, Any]:
    """合成时可能切换音色，只有仍匹配当前配置的结果才能覆盖缓存。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    expected = (str(provider_id), str(model_cfg.get("voice") or ""), str(text))
    pcm = await synth_text(provider_id, model_cfg, text, attempts=2)

    meta = {
        "text": text,
        "provider": provider_id,
        "voice": str(model_cfg.get("voice") or ""),
        "duration_s": round(len(pcm) / 2 / AUDIO_RATE, 2),
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "rate": AUDIO_RATE,
        "discarded": False,
    }
    current = current_key()
    if current is not None and current != expected:
        meta["discarded"] = True
        log.warning(
            "欢迎语合成期间配置已切换（%s/%s → %s/%s），本次结果不落盘",
            expected[0], expected[1] or "默认", current[0], current[1] or "默认",
        )
        return meta

    GREETING_PCM.write_bytes(pcm)
    GREETING_META.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("欢迎语已生成并缓存（%.1fs）", meta["duration_s"])
    return meta


def load_greeting(provider_id: str, voice: str, text: str) -> tuple[bytes, dict[str, Any]] | None:
    """文本、音色、模型三者都一致才返回缓存。"""
    try:
        meta = json.loads(GREETING_META.read_text(encoding="utf-8"))
        if str(meta.get("text")) != str(text):
            return None
        if str(meta.get("provider")) != str(provider_id):
            return None
        if str(meta.get("voice")) != str(voice):
            return None
        pcm = GREETING_PCM.read_bytes()
        return (pcm, meta) if pcm else None
    except (OSError, json.JSONDecodeError):
        return None


def cache_info() -> dict[str, Any]:
    try:
        meta = json.loads(GREETING_META.read_text(encoding="utf-8"))
        exists = GREETING_PCM.exists() and GREETING_PCM.stat().st_size > 0
        return {
            "ready": exists,
            "duration_s": meta.get("duration_s", 0),
            "text": meta.get("text", ""),
            "voice": meta.get("voice", ""),
            "provider": meta.get("provider", ""),
            "created": meta.get("created", ""),
        }
    except (OSError, json.JSONDecodeError):
        return {"ready": False, "duration_s": 0, "text": "", "voice": "",
                "provider": "", "created": ""}
