"""唤醒后欢迎语的合成与缓存。

思路：
  * 欢迎语要求"逐字固定"，靠模型自由发挥不可靠，所以一次性合成成 PCM 缓存，
    之后每次唤醒都直接回放缓存——零延迟、零变化、零 API 消耗。
  * 豆包 Seeduplex 不支持 response.create / 纯文本注入触发，但支持
    "instructions + 真实语音输入"路径：把"无论听到什么都只回这句话"写进
    instructions，再喂一段真实语音（用自带的 KWS 测试音频）触发回复。
  * 通义 Qwen 支持 conversation.item.create + response.create，直接文本触发。

缓存文件：
  data/greeting.pcm   24 kHz s16le 单声道
  data/greeting.json  {"text", "provider", "voice", "duration_s", "created"}
"""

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

from providers import build_session

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
GREETING_PCM = DATA_DIR / "greeting.pcm"
GREETING_META = DATA_DIR / "greeting.json"
# 短提示语缓存（动作二次确认等）：按 (provider, voice, text) 分开存，
# 与欢迎语缓存互不影响，避免确认提示把品牌欢迎语顶掉。
PROMPT_DIR = DATA_DIR / "prompts"
TRIGGER_WAV = (
    BASE_DIR / "models" / "sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01"
    / "test_wavs" / "0.wav"
)

AUDIO_RATE = 24000
FRAME_BYTES = 640          # 20 ms @ 16 kHz（喂给模型的上行帧）

log = logging.getLogger(__name__)

# 当前"应该生效"的 (provider, voice, text)，由 app 启动时注册。
# 合成一句欢迎语要十几秒，这期间用户可能切了模型/音色；落盘前复检一次，
# 不一致就丢弃这次结果 —— 否则会把 A 音色的音频配上 B 音色的 meta，
# 下次唤醒播出来是"切了千问还是豆包声音"的翻版。
_current_key: Callable[[], Any] | None = None


def set_key_hook(fn: Callable[[], Any]) -> None:
    """注册"当前生效的欢迎语 key"取值函数（app 启动时调用一次）。"""
    global _current_key
    _current_key = fn


def current_key() -> tuple[str, str, str] | None:
    """取当前 key；没注册或取值异常时返回 None（不做校验）。"""
    if _current_key is None:
        return None
    try:
        value = _current_key()
        return (str(value[0]), str(value[1]), str(value[2]))
    except Exception:  # noqa: BLE001 - 校验失败不能把合成流程带崩
        return None


def _norm(text: str) -> str:
    """逐字校验的归一化：忽略空白**与标点**，只比汉字/字母/数字。

    标点不能参与比对（2026-11-12）：服务端回读的标点由 ASR 自己补，
    不归我们控制。切到男声（云舟 zh_male_m191）后，同一句欢迎语稳定回读成
    「你好呀！欢迎来到纤意坊，我是小纤，随时为您效劳哦。」——比配置多一个
    句号，只做"去空白"的比对必挂，而重试两次结果一模一样，于是男声
    欢迎语永远合成不出来（日志里两次失败转写完全相同就是这个特征）。
    标点不属于"逐字"；多字/少字/改写仍然会被这里拦住。
    """
    return re.sub(r"[^\w\u4e00-\u9fff]", "", str(text or ""))


def _trim_silence(pcm: bytes, rate: int = AUDIO_RATE, thresh: int = 400,
                  pad_s: float = 0.06) -> bytes:
    """掐掉首尾静音，保留一点余量，播放时更干脆。"""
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
    head = b"\x00\x00" * int(rate * 0.10)     # 起播留一点点空白，防爆音
    return head + trimmed.tobytes()


async def _run_synth(provider_id: str, model_cfg: dict[str, Any], text: str,
                     trigger_pcm: bytes | None) -> tuple[bytes, str, str]:
    """通用合成：建连即挂收集器，喂触发音频/文本，持续静音保活直到回复结束。

    返回 (pcm24k, 转写文本, 错误信息)。注意 on_event 必须是 async——
    providers 的 emit 会 await 回调，传同步 lambda 会让接收循环当场崩掉。
    """
    cfg = dict(model_cfg)
    if provider_id == "qwen":
        pass    # 通义支持文本注入，instructions 保持原样
    else:
        # 这段提示必须压住配置里的人设：只说人物设定时，模型很容易把
        # "你是迎宾机器人"当成角色扮演，然后自由发挥（实测会回一句和
        # 研究方向有关的话），导致逐字校验失败、白等一轮。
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
            # 豆包：按 20ms 实时节奏喂真实语音触发（协议要求持续音频流）
            assert trigger_pcm is not None
            lead_in = b"\x00" * 3200          # 先喂 100ms 静音做引导，服务端 VAD 更稳
            raw = lead_in + trigger_pcm
            fed = 0
            for i in range(0, len(raw), FRAME_BYTES):
                chunk = raw[i:i + FRAME_BYTES]
                if len(chunk) < FRAME_BYTES:
                    chunk += b"\x00" * (FRAME_BYTES - len(chunk))
                await session.send_audio(chunk)
                fed += len(chunk)
                if fed % 32000 == 0:
                    log.debug("[synth] fed %d/%d bytes", fed, len(raw))
                await asyncio.sleep(0.02)
            # 显式提交输入：突发喂完必须 commit，否则服务端可能一直等"用户还在说"
            await session._send({"type": "input_audio_buffer.commit"})

        # 持续喂静音保活，直到一轮回复结束
        silence = b"\x00" * FRAME_BYTES
        deadline = time.monotonic() + 30.0
        waited = 0
        while not done.is_set() and time.monotonic() < deadline:
            if provider_id != "qwen":
                await session.send_audio(silence)
            waited += 1
            try:
                await asyncio.wait_for(done.wait(), timeout=0.02)
            except (asyncio.TimeoutError, TimeoutError):
                continue
        log.debug("[synth] loop ended: done=%s audio=%dB waited=%.1fs",
                  done.is_set(), sum(len(a) for a in audio), waited * 0.02)
    finally:
        await session.close()

    return b"".join(audio), "".join(text_parts), (errors[0] if errors else "")


def _norm_loose(text: str) -> str:
    """历史别名：与 _norm 等价（保留给旧调用点/探针，语义合并）。"""
    return _norm(text)


async def _synth_doubao(model_cfg: dict[str, Any], text: str,
                        loose: bool = False, strict: bool = True) -> bytes:
    """豆包：instructions 固定播报 + 喂真实语音触发。

    strict=False 用于唱歌歌词这类"念得略有出入也能用"的场景：只要求有音频，
    不做逐字比对——否则 ASR 把"一闪一闪"回读成"一闪一散"就整首合成失败。
    loose 自 已无实际作用（_norm 统一忽略标点），保留参数只为兼容调用点。
    """
    if not TRIGGER_WAV.exists():
        raise RuntimeError(f"触发音频缺失：{TRIGGER_WAV}")
    with wave.open(str(TRIGGER_WAV), "rb") as w:
        frames = w.readframes(w.getnframes())

    audio, transcript, error = await _run_synth("doubao", model_cfg, text, frames)
    if error:
        raise RuntimeError(error)
    if not audio:
        raise RuntimeError("模型没有返回音频")
    if not strict:
        return _trim_silence(audio)
    if _norm(transcript) != _norm(text):
        raise RuntimeError(f"模型未逐字播报（转写为「{transcript}」），请重试")
    return _trim_silence(audio)


async def _synth_qwen(model_cfg: dict[str, Any], text: str) -> bytes:
    """通义：支持文本注入，直接触发。"""
    audio, transcript, error = await _run_synth("qwen", model_cfg, text, None)
    if error:
        raise RuntimeError(error)
    if not audio:
        raise RuntimeError("模型没有返回音频")
    return _trim_silence(audio)


async def synth_text(provider_id: str, model_cfg: dict[str, Any], text: str,
                     loose: bool = True, attempts: int = 2,
                     strict: bool = True) -> bytes:
    """合成任意一句短提示（不写欢迎语缓存）。

    逐字校验一律忽略标点与空白（见 _norm）：ASR 吞标点、或自作主张补个句号，
    都不算"播报错"。strict=False 时完全不校验转写，给唱歌歌词用（见 _synth_doubao）。
    loose 保留参数只为兼容旧调用点，已无实际作用。
    """
    last_error = ""
    for attempt in range(1, max(1, attempts) + 1):
        try:
            if provider_id == "qwen":
                return await _synth_qwen(model_cfg, text)
            return await _synth_doubao(model_cfg, text, loose=loose, strict=strict)
        except Exception as exc:  # noqa: BLE001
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
    """命中缓存则返回 PCM（同一模型 + 同一音色 + 同一句话）。"""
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
    """合成欢迎语并写入缓存，返回缓存信息。

    落盘前比对"当前生效的 (provider, voice, text)"。合成要十几秒，
    api_models_apply 与 /api/greeting/synth 并发时，晚到的结果可能属于旧音色；
    不一致就**不落盘**，并在返回里带 discarded=True，由调用方决定怎么提示。
    """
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
    """缓存有效（文本/音色/模型一致）则返回 (pcm, meta)，否则 None。"""
    try:
        meta = json.loads(GREETING_META.read_text(encoding="utf-8"))
        if str(meta.get("text")) != str(text):
            return None
        if str(meta.get("provider")) != str(provider_id):
            return None
        if str(meta.get("voice")) != str(voice):
            return None
        pcm = GREETING_PCM.read_bytes()
        if not pcm:
            return None
        return pcm, meta
    except (OSError, json.JSONDecodeError):
        return None


def cache_info() -> dict[str, Any]:
    """给前端展示缓存状态。"""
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
