from pathlib import Path

MODEL_DIR = Path(__file__).resolve().parent / "models" / "sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01"
ENCODER = "encoder-epoch-12-avg-2-chunk-16-left-64.onnx"
DECODER = "decoder-epoch-12-avg-2-chunk-16-left-64.onnx"
JOINER = "joiner-epoch-12-avg-2-chunk-16-left-64.onnx"

# 豆包要求真实语音开流，使用随模型提供的 16 kHz 样本。
TRIGGER_WAV = MODEL_DIR / "test_wavs" / "0.wav"
