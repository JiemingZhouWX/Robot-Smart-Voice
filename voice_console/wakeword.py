"""唤醒词引擎（本机离线，不上传音频）。

用 sherpa-onnx 的 KWS 模型做中文关键词检测：
  * 关键词在前端随意填写，运行时用 ppinyin 转成模型 token
  * 只在本机 CPU 上跑，音频不出电脑

模型目录：voice_console/models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import numpy as np

log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
MODEL_DIR = BASE_DIR / "models" / "sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01"
KEYWORDS_PATH = BASE_DIR / "data" / "keywords.txt"

ENCODER = "encoder-epoch-12-avg-2-chunk-16-left-64.onnx"
DECODER = "decoder-epoch-12-avg-2-chunk-16-left-64.onnx"
JOINER = "joiner-epoch-12-avg-2-chunk-16-left-64.onnx"


def model_ready() -> bool:
    return all((MODEL_DIR / name).exists() for name in ("tokens.txt", ENCODER, DECODER, JOINER))


DEFAULT_BOOST = 2.0


def build_keywords_file(
    words: list[str], path: Path = KEYWORDS_PATH,
    scores: dict[str, float] | None = None,
) -> int:
    """把中文唤醒词写成 KWS 需要的 token 行，返回有效词数。

    `scores` 是**逐词 boosting 分数**（行尾那个 `:2.0`）：分数越高越容易命中。
    用途是"同一个引擎里放两种置信度要求不同的词"——比如二次确认的本地词表，
    「确认」几乎不会被人闲聊说到，可以给 2.0；「可以 / 好的」日常出现频率高，
    给 1.0，得多一点证据才响。不传就一律 2.0。
    """
    from sherpa_onnx import text2token

    cleaned = []
    for word in words or []:
        word = (word or "").strip().replace(" ", "_")
        if word:
            cleaned.append(word)
    if not cleaned:
        return 0

    tokens_path = str(MODEL_DIR / "tokens.txt")
    encoded = text2token(cleaned, tokens=tokens_path, tokens_type="ppinyin")

    lines: list[str] = []
    for word, toks in zip(cleaned, encoded):
        if not toks:
            log.warning("唤醒词无法转拼音，已跳过：%s", word)
            continue
        boost = float((scores or {}).get(word, DEFAULT_BOOST))
        lines.append(" ".join(toks) + f" :{boost:g} @{word}")
    if not lines:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(lines)


class WakeWordEngine:
    """流式关键词检测。喂 16 kHz PCM，命中返回唤醒词。

    keywords_path 允许一个引擎实例用自己的词表文件（如音乐停止词
    keywords_stop.txt），不与全局唤醒词 keywords.txt 互相覆盖。
    """

    def __init__(self, words: list[str], threshold: float = 0.25, score: float = 1.5,
                 keywords_path: Path | None = None,
                 scores: dict[str, float] | None = None) -> None:
        self.words = list(words or [])
        self.threshold = float(threshold)
        self.score = float(score)
        self.scores = dict(scores or {})
        self.keywords_path = Path(keywords_path) if keywords_path else KEYWORDS_PATH
        self._spotter: Any = None
        self._stream: Any = None
        self.error = ""
        self.loaded_words: list[str] = []

    @property
    def ready(self) -> bool:
        return self._spotter is not None

    def reload(self, words: list[str], threshold: float, score: float,
               scores: dict[str, float] | None = None) -> None:
        self.words = list(words or [])
        self.threshold = float(threshold)
        self.score = float(score)
        if scores is not None:
            self.scores = dict(scores)
        self._spotter = None
        self._stream = None
        self.error = ""
        self.loaded_words = []

    def ensure_loaded(self) -> bool:
        if self._spotter is not None:
            return True
        if not model_ready():
            self.error = f"唤醒词模型缺失：{MODEL_DIR}"
            return False
        try:
            count = build_keywords_file(
                self.words, path=self.keywords_path, scores=self.scores,
            )
            if count == 0:
                self.error = "没有可用的唤醒词"
                return False
            import sherpa_onnx

            self._spotter = sherpa_onnx.KeywordSpotter(
                tokens=str(MODEL_DIR / "tokens.txt"),
                encoder=str(MODEL_DIR / ENCODER),
                decoder=str(MODEL_DIR / DECODER),
                joiner=str(MODEL_DIR / JOINER),
                keywords_file=str(self.keywords_path),
                num_threads=2,
                keywords_score=self.score,
                keywords_threshold=self.threshold,
                provider="cpu",
            )
            self._stream = self._spotter.create_stream()
            self.loaded_words = list(self.words)
            self.error = ""
            log.info("唤醒词引擎就绪：%s", self.words)
            return True
        except Exception as exc:  # noqa: BLE001
            self.error = f"唤醒词引擎加载失败：{exc}"
            log.exception("唤醒词引擎加载失败")
            self._spotter = None
            self._stream = None
            return False

    def feed(self, pcm: bytes) -> str | None:
        """喂一帧 16 kHz PCM，命中返回唤醒词。"""
        if not self.ensure_loaded():
            return None
        if not pcm:
            return None
        samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
        try:
            self._stream.accept_waveform(16000, samples)
            while self._spotter.is_ready(self._stream):
                self._spotter.decode_stream(self._stream)
                result = self._spotter.get_result(self._stream)
                if result:
                    self._spotter.reset_stream(self._stream)
                    return str(result)
        except Exception as exc:  # noqa: BLE001
            self.error = f"唤醒词推理异常：{exc}"
            log.exception("唤醒词推理异常")
            self._spotter = None
            self._stream = None
        return None

    def reset(self) -> None:
        if self._spotter is not None and self._stream is not None:
            try:
                self._spotter.reset_stream(self._stream)
            except Exception:  # noqa: BLE001
                self._stream = self._spotter.create_stream()

    def status(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "model_ready": model_ready(),
            "words": self.loaded_words or self.words,
            "error": self.error,
        }
