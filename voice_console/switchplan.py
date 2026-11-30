"""切换模型 / 语音的耗时预估。

为什么要单独一层：界面上"正在用新音色重新生成欢迎语（约 10~20 秒）"是写死的
经验值，现场网络好时 6 秒就完了，网络差时能到 30 秒，用户只能干等。
这里做两件事：

  1. estimate()  在弹窗弹出**之前**就把这次切换拆成几步、各估多少秒，
                 用历史实测中位数校准（样本存在 data/switch_stats.json）；
  2. record()    每次真正切换完把总耗时、欢迎语耗时、握手耗时记下来，
                 下一次估得更准。

估算只依赖配置差异与运行时状态，不产生任何副作用，可以直接在离线探针里跑。
"""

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
SAVE_S = 0.4              # 写配置 + 前端刷新
END_SESSION_S = 0.6       # 结束当前会话
GREETING_S = 11.0         # 云端合成一句欢迎语（实测 6~20 秒）
CONNECT_S = 2.4           # 重新建立实时语音会话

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
    """记一条实测样本（只在 /api/models/apply 成功后调用）。"""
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
    """把一次切换拆成若干步，给出总耗时与区间。

    live          = 当前真的在对话（state == "live"），否则切换只影响下次唤醒
    greet_enabled = 欢迎语开关；关掉就不用重新合成
    has_key       = 新模型有没有 API Key；没有的话合成必然失败、不会真跑
    """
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

    need_greeting = (provider_changed or voice_changed) and greet_enabled and has_key
    if need_greeting:
        parts.append({
            "label": "重新生成欢迎语",
            "seconds": greet_s,
            "hint": "云端合成，本次最慢的一步",
        })

    if live:
        # 重建会话是后台发起的（apply 立刻返回），用户不用盯着弹窗等它，
        # 所以单独标成 background：进度条按 blocking 走，总时长仍算进去
        parts.append({
            "label": "用新配置重建会话",
            "seconds": connect_s,
            "hint": "后台重新握手，不挡着弹窗",
            "background": True,
        })

    total = round(sum(float(p["seconds"]) for p in parts), 1)
    blocking = round(sum(float(p["seconds"]) for p in parts
                         if not p.get("background")), 1)
    basis = "history" if (greet_n or connect_n) else "default"
    return {
        "ok": True,
        "seconds": total,
        "blocking": blocking,
        "low": round(max(0.5, total * 0.75), 1),
        "high": round(total * 1.35 + 1.0, 1),
        "parts": parts,
        "basis": basis,
        "samples": len(rows),
        "greeting_samples": greet_n,
        "connect_samples": connect_n,
    }
