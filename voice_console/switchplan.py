"""根据本机实测记录估计模型与音色的切换耗时。"""

from __future__ import annotations

import json
import os
import statistics
import threading
import time
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
STATS_PATH = DATA_DIR / "switch_stats.json"

MAX_SAMPLES = 40

# 没有历史样本时的经验值（秒）
SAVE_S = 0.4
END_SESSION_S = 0.6
GREETING_S = 11.0         # 云端合成一句欢迎语，实测 6~20 秒
CONNECT_S = 2.4

_lock = threading.Lock()


def _load() -> list[dict[str, Any]]:
    try:
        if STATS_PATH.exists():
            data = json.loads(STATS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
    except (OSError, json.JSONDecodeError):
        pass
    return []


def samples() -> list[dict[str, Any]]:
    with _lock:
        return _load()


def record(sample: dict[str, Any]) -> None:
    """记一条实测样本，只在 /api/models/apply 成功后调用。"""
    item = {"ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    for key in ("total_ms", "greeting_ms", "connect_ms"):
        try:
            item[key] = int(sample.get(key) or 0)
        except (TypeError, ValueError):
            item[key] = 0
    for key in ("provider_changed", "voice_changed", "persona_changed",
                "live", "greeting"):
        item[key] = bool(sample.get(key))
    with _lock:
        rows = _load()
        rows.append(item)
        rows = rows[-MAX_SAMPLES:]
        try:
            STATS_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATS_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, STATS_PATH)
        except OSError:
            pass


def _median(values: list[float], default: float) -> tuple[float, int]:
    rows = [v for v in values if v > 0]
    if not rows:
        return default, 0
    return round(statistics.median(rows), 1), len(rows)


def estimate(*, provider_changed: bool, voice_changed: bool,
             persona_changed: bool, live: bool, greet_enabled: bool,
             has_key: bool) -> dict[str, Any]:
    """只计入本次切换实际需要的步骤。"""
    rows = samples()
    greet_values = [float(r.get("greeting_ms") or 0) / 1000.0
                    for r in rows if r.get("greeting")]
    connect_values = [float(r.get("connect_ms") or 0) / 1000.0
                      for r in rows if r.get("connect_ms")]
    greet_s, greet_n = _median(greet_values, GREETING_S)
    connect_s, connect_n = _median(connect_values, CONNECT_S)

    parts: list[dict[str, Any]] = [
        {"label": "保存设置", "seconds": SAVE_S, "hint": "写入 data/config.json"}
    ]

    changed = provider_changed or voice_changed or persona_changed
    if live and changed:
        parts.append({
            "label": "结束当前会话",
            "seconds": END_SESSION_S,
            "hint": "正在对话，先把旧会话收掉",
        })

    if (provider_changed or voice_changed) and greet_enabled and has_key:
        parts.append({
            "label": "重新生成欢迎语",
            "seconds": greet_s,
            "hint": "云端合成，本次最慢的一步",
        })

    if live:
        # 重建会话是后台发起的，不挡弹窗，所以单独标 background：
        # 进度条按 blocking 走，总时长仍然算进去
        parts.append({
            "label": "用新配置重建会话",
            "seconds": connect_s,
            "hint": "后台重新握手，不挡着弹窗",
            "background": True,
        })

    total = round(sum(float(p["seconds"]) for p in parts), 1)
    blocking = round(sum(float(p["seconds"]) for p in parts
                         if not p.get("background")), 1)
    return {
        "ok": True,
        "seconds": total,
        "blocking": blocking,
        "low": round(max(0.5, total * 0.75), 1),
        "high": round(total * 1.35 + 1.0, 1),
        "parts": parts,
        "basis": "history" if (greet_n or connect_n) else "default",
        "samples": len(rows),
        "greeting_samples": greet_n,
        "connect_samples": connect_n,
    }
