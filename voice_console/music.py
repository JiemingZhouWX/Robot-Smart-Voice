"""音乐库：曲目存储、点歌意图、曲目匹配、解码成机器人能播的 PCM。

这一层只做"文件与文本"，不碰网络、不碰 WebSocket，方便直接跑离线自检。

────────────────────────────────────────────────────────────────────────
一、目录与索引
    data/music/            默认存放原文件（可在界面上改到任意磁盘目录）
    data/music.json        曲目索引（歌名 / 歌手 / 时长 / 大小 / 播放次数）
    data/music_cache/      解码后的 24 kHz 单声道 PCM，首播之后秒开

    改存储目录时会把已有文件一起搬过去（move），索引里只存相对文件名，
    所以换目录不需要重建索引。
    配置里项目内目录存相对路径（data/music），界面显示与解析一律用绝对路径
    ——打包后固定落在 <包根>/voice_console/data/music。

二、文件格式支持范围
    可上传：.wav .mp3 .flac .ogg .m4a .aac .opus（单个 ≤ 40 MB）
    上传时就解码一次做校验：**解不开的文件直接拒收**，不会出现"列表里有、
    点了放不出来"。解码优先用 ffmpeg（若装了），否则用 miniaudio 内置解码器，
    最后对 .wav 还有标准库兜底。统一转成 24 kHz / 单声道 / 16 bit
    —— 和机器人扬声器通路（aplay S16_LE 24k）完全一致，机器人端不需要改。

三、曲目匹配规则（按顺序打分，取最高分）
    1. 归一化：去空白标点、全角转半角、大小写、常见繁体转简体；
    2. 命中字段：歌名 > 歌手 > 文件名（不再有"别名"，
       文件名里"歌名 - 歌手"拆开的那两段仍然照旧参与匹配）；
    3. 完全相同 → 1.0；包含关系 → 0.78 + 0.20×长度比；否则 → 0.86×相似度，
       并取"字符二元组重合度"的较大值；
    4. 单字查询只认完全相同（避免"星"匹配到《小星星》《星空》一大片）；
    5. 阈值 0.62：达到即命中；0.45~0.62 记为"接近但不确定"，仍按未命中处理，
       走机器人自有音色演唱，并在日志里写清最接近的是哪首；
    6. 前两名分差 < 0.04 时记一条"候选相近"日志，取分高的那首。

四、点歌意图
    "唱首歌 / 来一首小星星 / 点歌 / 给我唱个稻香 / 想听起风了 / 清唱一段"
    都会被识别；"你会唱歌吗"这类疑问句走另一种处理（先答会，再问想听哪首）。
    说"停 / 别唱了 / 关掉音乐"立即停止，不受二次确认约束。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
import uuid
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
INDEX_PATH = DATA_DIR / "music.json"
CACHE_DIR = DATA_DIR / "music_cache"
DEFAULT_DIR = "data/music"

AUDIO_RATE = 24000                     # 机器人扬声器通路固定 24 kHz
MAX_FILE_BYTES = 40 * 1024 * 1024      # 单文件上限 40 MB

ALLOWED_EXTS = (".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".opus")
FORMAT_LABEL = "WAV / MP3 / FLAC / OGG / M4A / AAC / OPUS"

MATCH_THRESHOLD = 0.62
MATCH_NEAR = 0.45

log = logging.getLogger(__name__)

_cfg: Any = None
_lock = threading.RLock()
_cache_lock = threading.Lock()


class MusicError(ValueError):
    """可直接展示给用户的错误（上传失败、目录不可写、解码失败……）。"""


def init(config: Any) -> None:
    """绑定配置容器（app.py 启动时调用一次）。"""
    global _cfg
    _cfg = config
    ensure_root()
    _drop_legacy_aliases()


def _drop_legacy_aliases() -> None:
    """曲目不再有"别名"字段，老索引里的 aliases 一并清掉。

    只做一次（有变化才落盘），之后列表、匹配、搜索都不再读它。
    """
    try:
        with _lock:
            index = _load_index()
            changed = False
            for track in index.get("tracks", []):
                if "aliases" in track:
                    track.pop("aliases", None)
                    changed = True
            if changed:
                _save_index(index)
    except Exception as exc:  # noqa: BLE001
        log.warning("清理旧别名失败（不影响使用）：%s", exc)


def _conf(key: str, default: Any = None) -> Any:
    if _cfg is None:
        return default
    try:
        value = _cfg.get("music", key, default=default)
    except Exception:  # noqa: BLE001
        return default
    return default if value is None else value


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------
def _resolve(raw: str) -> Path:
    text = (raw or DEFAULT_DIR).strip().strip('"').strip("'")
    path = Path(os.path.expandvars(os.path.expanduser(text)))
    if not path.is_absolute():
        # 相对路径一律相对"程序所在目录"（打包后就是 <包根>/voice_console），
        # 不跟启动时的工作目录走 —— 从桌面快捷方式、计划任务启动都能解析对。
        path = BASE_DIR / path
    return Path(os.path.normpath(str(path))).resolve()


def root_dir() -> Path:
    return _resolve(str(_conf("dir", DEFAULT_DIR) or DEFAULT_DIR))


def ensure_root() -> Path:
    path = root_dir()
    path.mkdir(parents=True, exist_ok=True)
    return path


def dir_config() -> str:
    """配置里保存的形式：项目内部用相对路径，外部目录用绝对路径。

    相对路径是为了整包拷贝：换电脑 / 换盘符后 data/music 仍然指到包内目录。
    """
    path = root_dir()
    try:
        return path.relative_to(BASE_DIR.resolve()).as_posix()
    except ValueError:
        return str(path)


def dir_display() -> str:
    """界面展示用：始终返回绝对路径。

    以前项目内目录返回的是 "data/music"，现场既看不出文件真正落在哪，
    也没法直接粘到资源管理器地址栏。展示与解析统一用绝对路径，
    配置里存什么不受影响（见 dir_config）。
    """
    return str(root_dir())


def set_dir(raw: str, move: bool = True) -> dict[str, Any]:
    """切换存储目录；已有曲目一并搬过去。失败时保持原目录不变。

    搬移是"逐个 shutil.move + 改内存索引"，中途失败以前直接
    raise，已经搬走的文件留在新目录、索引却没落盘（还指向旧文件名），
    这些曲目就变成"文件缺失"，用户看不见也删不掉。
    现在记录已搬列表，异常时**反向搬回**，索引不落盘 —— 目录与索引继续一致。
    """
    text = (raw or "").strip()
    target = _resolve(text) if text else _resolve(DEFAULT_DIR)

    current = root_dir()
    if target == current:
        return {"dir": dir_config(), "dir_abs": dir_display(),
                "moved": 0, "tracks": len(list_tracks())}

    try:
        target.mkdir(parents=True, exist_ok=True)
        probe = target / f".wtest-{uuid.uuid4().hex[:6]}"
        probe.write_bytes(b"ok")
        probe.unlink(missing_ok=True)
    except OSError as exc:
        raise MusicError(f"目录不可写：{target}（{exc}）") from exc

    moved = 0
    with _lock:
        index = _load_index()
        undone: list[tuple[Path, Path]] = []      # (新位置, 原位置)，用于回滚
        if move:
            for track in index.get("tracks", []):
                src = current / track.get("file", "")
                if not track.get("file") or not src.exists():
                    continue
                name = _unique_name(target, track["file"])
                dst = target / name
                try:
                    shutil.move(str(src), str(dst))
                except OSError as exc:
                    for back_dst, back_src in reversed(undone):
                        try:
                            shutil.move(str(back_dst), str(back_src))
                        except OSError as back_exc:
                            log.error("音乐目录回滚失败：%s → %s（%s）",
                                      back_dst, back_src, back_exc)
                    raise MusicError(
                        f"搬移《{track.get('title') or track.get('file')}》失败：{exc}"
                        f"（已搬的 {len(undone)} 首已退回原目录）"
                    ) from exc
                undone.append((dst, src))
                track["file"] = name
                moved += 1
        _save_index(index)

    if _cfg is not None:
        # 展示是绝对路径，落盘仍是"项目内相对、项目外绝对"
        try:
            shown = str(target.relative_to(BASE_DIR.resolve())).replace("\\", "/")
        except ValueError:
            shown = str(target)
        _cfg.update({"music": {"dir": shown}})
    log.info("音乐目录已切换到 %s（搬移 %d 首）", target, moved)
    return {"dir": dir_config(), "dir_abs": dir_display(),
            "moved": moved, "tracks": len(list_tracks())}


# ---------------------------------------------------------------------------
# 索引
# ---------------------------------------------------------------------------
def _load_index() -> dict[str, Any]:
    try:
        data = json.loads(index_path().read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("tracks"), list):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"tracks": []}


def _save_index(index: dict[str, Any]) -> None:
    path = index_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def index_path() -> Path:
    """索引文件位置；默认 data/music.json，可用 music.index 覆盖（离线测试用）。"""
    raw = str(_conf("index", "") or "").strip()
    return _resolve(raw) if raw else INDEX_PATH


def _track_out(track: dict[str, Any]) -> dict[str, Any]:
    """补上派生字段给前端（文件是否还在、封面色调、时长文本）。"""
    item = dict(track)
    item.pop("aliases", None)     # 别名已下线，老索引也不再往前端带
    path = root_dir() / str(track.get("file") or "")
    item["exists"] = path.exists()
    if item["exists"]:
        item["bytes"] = path.stat().st_size
    item["size_mb"] = round(float(item.get("bytes") or 0) / 1024 / 1024, 2)
    item["tone"] = _tone_index(str(track.get("id") or track.get("title") or ""))
    item["duration_text"] = fmt_time(float(item.get("duration_s") or 0))
    return item


def _tone_index(seed: str) -> int:
    """封面配色下标 0~4，只从设计系统里的五个色调里选，避免花。"""
    total = sum(ord(ch) for ch in seed)
    return total % 5


def list_tracks() -> list[dict[str, Any]]:
    with _lock:
        index = _load_index()
    tracks = [_track_out(t) for t in index.get("tracks", [])]
    tracks.sort(key=lambda t: (t.get("added") or ""), reverse=True)
    return tracks


def get_track(track_id: str) -> dict[str, Any] | None:
    with _lock:
        index = _load_index()
    for track in index.get("tracks", []):
        if track.get("id") == track_id:
            return _track_out(track)
    return None


def stats() -> dict[str, Any]:
    tracks = list_tracks()
    total_bytes = sum(int(t.get("bytes") or 0) for t in tracks)
    return {
        "count": len(tracks),
        "missing": sum(1 for t in tracks if not t.get("exists")),
        "total_mb": round(total_bytes / 1024 / 1024, 1),
        "dir": dir_config(),          # 配置里的形式（相对路径为主）
        "dir_abs": dir_display(),     # 界面上显示的绝对路径
        "cache_mb": round(_cache_bytes() / 1024 / 1024, 1),
        "formats": FORMAT_LABEL,
        "threshold": _threshold(),
    }


def _cache_bytes() -> int:
    try:
        return sum(p.stat().st_size for p in CACHE_DIR.glob("*.pcm") if p.is_file())
    except OSError:
        return 0


def fmt_time(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    return f"{total // 60}:{total % 60:02d}"


# ---------------------------------------------------------------------------
# 文件名 / 元信息
# ---------------------------------------------------------------------------
_BRACKET = re.compile(r"[\[【（(][^\]】）)]{0,24}[\]】）)]")
_LEADING_NO = re.compile(r"^\s*\d{1,3}\s*[.\-_、 ]\s*")


def clean_stem(stem: str) -> str:
    """去掉开头的音轨号和 [320K] [无损] 之类的标签，得到好听的歌名。"""
    text = _BRACKET.sub(" ", stem or "")
    text = _LEADING_NO.sub("", text)
    text = re.sub(r"\s+", " ", text).strip(" -_·")
    return text or (stem or "").strip()


def _split_stem(stem: str) -> tuple[str, str]:
    """按常见命名习惯拆「歌名 - 歌手」；拆不准就把整串当歌名。"""
    parts = re.split(r"\s+[-–—]\s+|\s*[-–—]\s*", clean_stem(stem))
    parts = [p.strip() for p in parts if p and p.strip()]
    if len(parts) == 2:
        return parts[0], parts[1]
    return clean_stem(stem), ""


def _safe_name(raw: str) -> str:
    name = Path(str(raw or "")).name
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name or f"track-{uuid.uuid4().hex[:6]}.wav"


def _unique_name(folder: Path, name: str) -> str:
    stem, ext = os.path.splitext(name)
    candidate = name
    i = 2
    while (folder / candidate).exists():
        candidate = f"{stem} ({i}){ext}"
        i += 1
    return candidate


def _guess_meta(filename: str) -> dict[str, Any]:
    """从文件名猜歌名与歌手；没有"别名"这一层。"""
    stem = os.path.splitext(filename)[0]
    title, artist = _split_stem(stem)
    return {"title": title, "artist": artist}


# ---------------------------------------------------------------------------
# 上传 / 删除 / 编辑 / 扫描
# ---------------------------------------------------------------------------
def save_upload(raw_name: str, data: bytes) -> dict[str, Any]:
    """保存一个上传文件：校验格式 → 解码校验 → 落盘并进索引。"""
    if not data:
        raise MusicError("文件是空的")
    name = _safe_name(raw_name)
    ext = os.path.splitext(name)[1].lower()
    if ext not in ALLOWED_EXTS:
        raise MusicError(f"不支持的格式 {ext or '（无扩展名）'}，只收 {FORMAT_LABEL}")
    limit = int(float(_conf("max_upload_mb", 40) or 40) * 1024 * 1024)
    if len(data) > limit:
        raise MusicError(f"文件 {len(data) / 1024 / 1024:.1f} MB，超过 {limit // 1024 // 1024} MB 上限")

    folder = ensure_root()
    final_name = _unique_name(folder, name)
    tmp_path = folder / f".upload-{uuid.uuid4().hex[:8]}{ext}"
    tmp_path.write_bytes(data)

    try:
        pcm = _decode_file(tmp_path)
        if not pcm:
            raise MusicError("解码后没有声音，可能是空文件或编码不受支持")
    except MusicError:
        tmp_path.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001
        tmp_path.unlink(missing_ok=True)
        raise MusicError(f"解码失败（{exc}），可能是编码不受支持") from exc

    track_id = "m" + uuid.uuid4().hex[:8]
    target = folder / final_name
    try:
        tmp_path.replace(target)
    except OSError as exc:
        tmp_path.unlink(missing_ok=True)
        raise MusicError(f"保存文件失败：{exc}") from exc

    duration = len(pcm) / 2 / AUDIO_RATE
    _write_cache(track_id, target.stat().st_mtime, pcm, duration)

    meta = _guess_meta(final_name)
    track = {
        "id": track_id,
        "file": final_name,
        "title": meta["title"],
        "artist": meta["artist"],
        "fmt": ext.lstrip("."),
        "bytes": target.stat().st_size,
        "duration_s": round(duration, 2),
        "added": time.strftime("%Y-%m-%d %H:%M:%S"),
        "plays": 0,
        "last_played": "",
    }
    with _lock:
        index = _load_index()
        index.setdefault("tracks", []).append(track)
        _save_index(index)
    log.info("音乐已入库：%s（%.1fs）", final_name, duration)
    return _track_out(track)


def delete(track_id: str) -> dict[str, Any]:
    """删除曲目：**先删文件、成功后再删索引**。

    原顺序是先落盘索引、再 unlink，unlink 失败只 warn —— 文件成了孤儿：
    索引里已经没有它，下次 scan 会把它当"新文件"重新导入，用户看到的是
    "删了又回来"。现在文件删不掉就保留索引并报错，让用户知道是谁占着文件。
    """
    with _lock:
        index = _load_index()
        track = next((t for t in index.get("tracks", []) if t.get("id") == track_id), None)
        if track is None:
            raise FileNotFoundError("曲目不存在")

    path = root_dir() / str(track.get("file") or "")
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("删除原文件失败：%s（%s）", path, exc)
        raise MusicError(
            f"原文件删不掉（{exc}），曲目仍保留在列表里；"
            "先关掉正在占用它的播放器再试"
        ) from exc

    with _lock:
        index = _load_index()
        index["tracks"] = [t for t in index.get("tracks", []) if t.get("id") != track_id]
        _save_index(index)
    _drop_cache(track_id)
    log.info("音乐已删除：%s", track.get("title") or track.get("file"))
    return dict(track)


def update_track(track_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    with _lock:
        index = _load_index()
        track = next((t for t in index.get("tracks", []) if t.get("id") == track_id), None)
        if track is None:
            raise FileNotFoundError("曲目不存在")
        if "title" in patch:
            title = str(patch.get("title") or "").strip()
            if title:
                track["title"] = title[:80]
        if "artist" in patch:
            track["artist"] = str(patch.get("artist") or "").strip()[:60]
        # 别名已下线。老前端 / 旧脚本仍可能带 aliases 上来，
        # 这里静默丢弃并顺手把索引里的旧字段清掉，不报错。
        track.pop("aliases", None)
        _save_index(index)
        out = _track_out(track)
    log.info("曲目信息已更新：%s", out.get("title"))
    return out


def scan() -> dict[str, Any]:
    """把目录里已存在、但索引里没有的音频导入进来（换目录 / 手工拷歌之后用）。"""
    folder = ensure_root()
    with _lock:
        index = _load_index()
        known = {str(t.get("file")) for t in index.get("tracks", [])}

    added: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for path in sorted(folder.iterdir()):
        # 连 is_file() 也要兜住 —— 它内部同样是 stat()，
        # 扫描过程中文件被删/被占用会在这里抛 OSError，整次扫描就断了。
        try:
            is_file = path.is_file()
        except OSError as exc:
            skipped.append({"file": path.name, "reason": str(exc)[:120]})
            continue
        if not is_file or path.name.startswith("."):
            continue
        if path.suffix.lower() not in ALLOWED_EXTS or path.name in known:
            continue
        try:
            pcm = _decode_file(path)
            duration = len(pcm) / 2 / AUDIO_RATE
            # stat 也放进 try。扫描过程中文件被删/被占用会抛 OSError，
            # 以前在 try 外，整次扫描中断且已导入的部分不落盘。
            stat = path.stat()
        except Exception as exc:  # noqa: BLE001
            skipped.append({"file": path.name, "reason": str(exc)[:120]})
            continue
        track_id = "m" + uuid.uuid4().hex[:8]
        _write_cache(track_id, stat.st_mtime, pcm, duration)
        meta = _guess_meta(path.name)
        track = {
            "id": track_id,
            "file": path.name,
            "title": meta["title"],
            "artist": meta["artist"],
            "fmt": path.suffix.lstrip(".").lower(),
            "bytes": stat.st_size,
            "duration_s": round(duration, 2),
            "added": time.strftime("%Y-%m-%d %H:%M:%S"),
            "plays": 0,
            "last_played": "",
        }
        added.append(track)

    if added:
        with _lock:
            index = _load_index()
            index.setdefault("tracks", []).extend(added)
            _save_index(index)
    log.info("扫描导入完成：新增 %d 首，跳过 %d 个", len(added), len(skipped))
    return {"added": [_track_out(t) for t in added], "skipped": skipped}


def note_played(track_id: str) -> None:
    with _lock:
        index = _load_index()
        for track in index.get("tracks", []):
            if track.get("id") == track_id:
                track["plays"] = int(track.get("plays") or 0) + 1
                track["last_played"] = time.strftime("%Y-%m-%d %H:%M:%S")
                break
        _save_index(index)


# ---------------------------------------------------------------------------
# 解码
# ---------------------------------------------------------------------------
def _ffmpeg() -> str | None:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    local = BASE_DIR / "tools" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    return str(local) if local.exists() else None


def _decode_ffmpeg(path: Path) -> bytes:
    exe = _ffmpeg()
    if not exe:
        raise MusicError("没有 ffmpeg")
    proc = subprocess.run(
        [exe, "-v", "error", "-i", str(path), "-f", "s16le",
         "-acodec", "pcm_s16le", "-ac", "1", "-ar", str(AUDIO_RATE), "-"],
        capture_output=True, timeout=180, check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise MusicError((proc.stderr or b"").decode("utf-8", "replace")[:160] or "ffmpeg 解码失败")
    return proc.stdout


def _decode_miniaudio(path: Path) -> bytes:
    try:
        import miniaudio
    except ImportError as exc:
        raise MusicError("缺少解码器：请安装 ffmpeg，或 pip install miniaudio") from exc
    decoded = miniaudio.decode_file(
        str(path),
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=1,
        sample_rate=AUDIO_RATE,
    )
    return bytes(memoryview(decoded.samples).cast("B"))


def _decode_wave(path: Path) -> bytes:
    """标准库兜底：只处理 PCM wav，必要时用线性插值重采样。"""
    import wave

    import numpy as np

    with wave.open(str(path), "rb") as wf:
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        rate = wf.getframerate()
        frames = wf.readframes(wf.getnframes())
    if width != 2:
        raise MusicError(f"WAV 位宽 {width * 8} bit，需要 16 bit")
    data = np.frombuffer(frames[: len(frames) // 2 * 2], dtype="<i2")
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    samples = data.astype(np.float32) / 32768.0
    if rate != AUDIO_RATE and samples.size:
        target = max(1, int(samples.size * AUDIO_RATE / rate))
        xs = np.linspace(0, samples.size - 1, target, dtype=np.float32)
        base = np.arange(samples.size, dtype=np.float32)
        samples = np.interp(xs, base, samples).astype(np.float32)
    return np.clip(samples * 32767, -32768, 32767).astype("<i2").tobytes()


def _decode_file(path: Path) -> bytes:
    """任意支持的音频文件 → 24 kHz 单声道 s16le PCM。"""
    errors: list[str] = []
    for decoder in (_decode_ffmpeg, _decode_miniaudio, _decode_wave):
        try:
            pcm = decoder(path)
            if pcm:
                return pcm
            errors.append(f"{decoder.__name__}: 空音频")
        except MusicError as exc:
            errors.append(str(exc))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{decoder.__name__}: {exc}")
    raise MusicError("；".join(errors)[:220] or "解码失败")


def _cache_paths(track_id: str) -> tuple[Path, Path]:
    return CACHE_DIR / f"{track_id}.pcm", CACHE_DIR / f"{track_id}.json"


def _write_cache(track_id: str, mtime: float, pcm: bytes, duration: float) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path, meta_path = _cache_paths(track_id)
        path.write_bytes(pcm)
        meta_path.write_text(json.dumps({
            "mtime": round(float(mtime), 3),
            "bytes": len(pcm),
            "duration_s": round(duration, 2),
            "rate": AUDIO_RATE,
        }, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        log.warning("写解码缓存失败：%s", exc)


def _drop_cache(track_id: str) -> None:
    for path in _cache_paths(track_id):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _read_cache(track: dict[str, Any]) -> bytes | None:
    track_id = str(track.get("id") or "")
    path, meta_path = _cache_paths(track_id)
    try:
        if not path.exists() or not meta_path.exists():
            return None
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        src = root_dir() / str(track.get("file") or "")
        if not src.exists():
            return None
        if abs(float(meta.get("mtime") or 0) - src.stat().st_mtime) > 0.5:
            return None          # 原文件被替换过，缓存作废
        data = path.read_bytes()
        return data or None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def load_pcm(track: dict[str, Any]) -> bytes:
    """取曲目 PCM：命中缓存直接返回，否则解码并写缓存。"""
    hit = _read_cache(track)
    if hit:
        return hit
    src = root_dir() / str(track.get("file") or "")
    if not src.exists():
        raise MusicError(f"文件不在了：{track.get('file')}")
    with _cache_lock:
        hit = _read_cache(track)          # 等锁期间可能已经解好了
        if hit:
            return hit
        pcm = _decode_file(src)
        if not pcm:
            raise MusicError("解码后没有声音")
        _write_cache(str(track.get("id") or ""), src.stat().st_mtime, pcm,
                     len(pcm) / 2 / AUDIO_RATE)
        return pcm


def clear_cache() -> dict[str, Any]:
    freed = 0
    removed = 0
    try:
        for path in CACHE_DIR.glob("*"):
            if path.is_file():
                freed += path.stat().st_size
                path.unlink(missing_ok=True)
                removed += 1
    except OSError as exc:
        raise MusicError(f"清理缓存失败：{exc}") from exc
    log.info("解码缓存已清理：%d 个文件 / %.1f MB", removed, freed / 1024 / 1024)
    return {"removed": removed, "freed_mb": round(freed / 1024 / 1024, 1)}


# ---------------------------------------------------------------------------
# 匹配
# ---------------------------------------------------------------------------
_TRAD = str.maketrans({
    "愛": "爱", "夢": "梦", "時": "时", "們": "们", "這": "这", "個": "个",
    "說": "说", "聽": "听", "歲": "岁", "願": "愿", "記": "记", "憶": "忆",
    "妳": "你", "後": "后", "來": "来", "會": "会", "開": "开", "關": "关",
    "讓": "让", "誰": "谁", "麼": "么", "樣": "样", "過": "过", "還": "还",
    "遠": "远", "裡": "里", "邊": "边", "間": "间", "無": "无", "為": "为",
    "與": "与", "從": "从", "對": "对", "師": "师", "見": "见", "覺": "觉",
    "語": "语", "話": "话", "請": "请", "謝": "谢", "親": "亲", "戀": "恋",
    "傷": "伤", "淚": "泪", "風": "风", "雲": "云", "陽": "阳", "車": "车",
    "飛": "飞", "鳥": "鸟", "魚": "鱼", "貓": "猫", "國": "国", "燈": "灯",
    "書": "书", "筆": "笔", "長": "长", "點": "点", "電": "电",
    "問": "问", "歡": "欢", "樂": "乐", "聲": "声", "東": "东",
})

_PUNCT = re.compile(r"[\s\u3000，。！？、,.!?;；:：~～…\-—_\"'“”‘’（）()\[\]【】<>《》|]+")


def normalize(text: str) -> str:
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", str(text)).translate(_TRAD).lower()
    return _PUNCT.sub("", text)


def _bigrams(text: str) -> set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[i:i + 2] for i in range(len(text) - 1)}


def _score_one(query: str, value: str) -> float:
    if not query or not value:
        return 0.0
    if query == value:
        return 1.0
    if len(query) == 1:
        return 0.0                      # 单字只认完全相同
    if query in value or value in query:
        short, long_ = sorted((len(query), len(value)))
        return 0.78 + 0.20 * (short / long_)
    if abs(len(query) - len(value)) > 0.6 * max(len(query), len(value)):
        return 0.0
    ratio = SequenceMatcher(None, query, value).ratio()
    a, b = _bigrams(query), _bigrams(value)
    jac = len(a & b) / len(a | b) if (a | b) else 0.0
    return max(0.86 * ratio, 0.78 * jac)


def _track_fields(track: dict[str, Any]) -> Iterable[tuple[str, str]]:
    yield str(track.get("title") or ""), "歌名"
    yield str(track.get("artist") or ""), "歌手"
    stem = os.path.splitext(str(track.get("file") or ""))[0]
    if stem:
        yield stem, "文件名"


def score_track(query: str, track: dict[str, Any]) -> tuple[float, str]:
    best, how = 0.0, ""
    for value, kind in _track_fields(track):
        score = _score_one(query, normalize(value))
        if score > best:
            best, how = score, kind
    return best, how


def _threshold() -> float:
    try:
        return float(_conf("match_threshold", MATCH_THRESHOLD) or MATCH_THRESHOLD)
    except (TypeError, ValueError):
        return MATCH_THRESHOLD


def find(query: str) -> dict[str, Any]:
    """在曲库里找最匹配的一首。

    返回 {"track", "score", "how", "near", "candidates"}；
    没到阈值时 track 为 None，near 里保留最接近的一首供日志说明。
    """
    raw = str(query or "").strip()
    norm = normalize(raw)
    tracks = list_tracks()
    if not norm or not tracks:
        return {"track": None, "score": 0.0, "how": "", "near": None, "candidates": []}

    key = norm
    if "的" in norm:
        # "周杰伦的稻香" → 优先按"的"后面的歌名找，再退整串
        after = norm.rsplit("的", 1)[-1].strip()
        if after:
            key = after

    scored: list[tuple[float, str, dict[str, Any]]] = []
    for track in tracks:
        score, how = score_track(key, track)
        if score < 1.0 and key != norm:
            score2, how2 = score_track(norm, track)
            if score2 > score:
                score, how = score2, how2
        scored.append((score, how, track))
    scored.sort(key=lambda item: item[0], reverse=True)

    threshold = _threshold()
    best_score, best_how, best_track = scored[0]
    candidates = [
        {"title": t.get("title"), "score": round(s, 3)}
        for s, _h, t in scored[:3] if s >= MATCH_NEAR
    ]
    if best_score >= threshold:
        return {
            "track": best_track,
            "score": round(best_score, 3),
            "how": best_how,
            "near": None,
            "candidates": candidates,
        }
    near = best_track if best_score >= MATCH_NEAR else None
    return {
        "track": None,
        "score": round(best_score, 3),
        "how": best_how,
        "near": near,
        "candidates": candidates,
    }


def pick_default() -> dict[str, Any] | None:
    """没指定歌名时挑一首：先挑播放次数最多的，再挑最新的。"""
    tracks = [t for t in list_tracks() if t.get("exists")]
    if not tracks:
        return None
    tracks.sort(key=lambda t: (int(t.get("plays") or 0), t.get("added") or ""), reverse=True)
    return tracks[0]


# ---------------------------------------------------------------------------
# 点歌意图
# ---------------------------------------------------------------------------
_CUE_WORDS = (
    "点歌", "来首歌", "来一首", "来一曲", "来一段", "来点", "放首歌", "放一首",
    "放一下", "放一遍", "放个", "放歌", "放点", "播放", "放段", "播一段", "播一首",
    "想听", "清唱", "唱歌", "唱一首", "唱一曲", "唱一个", "唱一段",
)
_CUE_BLOCK = ("合唱", "歌唱", "伴唱", "对唱", "跟唱", "唱片", "演唱会", "演唱者",
              "播放器", "播放列表")

# ── 陈述句闸门─────────────────────────────────────────────
# 以前 `_has_cue` 的兜底是"只要出现 '唱' 且不含 _CUE_BLOCK 就算点歌"，于是
#   '你唱得真好'  -> {'kind': 'sing', 'query': '你得真好'}
#   '他唱歌很好听' -> {'kind': 'sing', ...} 且 preempt=True
# 后果链：半句预判掐断模型 → 兜底用半句点歌 → 曲库必然不命中 → 注册虚拟曲目 →
# 上行静音 → 下一句用户说话被当成歌词忽略。一句夸赞就能让机器人安静一轮。
# 和 weather.detect 同一个思路：**强意图短语** 或 **弱词 + 疑问/请求语气** 才算点歌，
# 纯描述/评价一律不算。
_DESC_WORDS = (
    "唱得", "唱的", "唱功", "歌声", "嗓子", "好听", "真棒", "厉害",
    "专业", "水平", "不错", "真像", "像原唱", "有天赋",
)
_STRONG_CUE = tuple(w for w in _CUE_WORDS if w != "唱歌") + (
    "唱首", "唱个", "唱支", "唱一下", "唱一遍", "点首", "点个",
    "放首", "放一遍", "哼一段", "给我唱", "帮我唱", "唱吧",
)
_WEAK_CUE = ("唱歌", "歌", "音乐", "唱")
_ASK_WORDS = ("吗", "嘛", "么", "呢", "会不会", "能不能", "可以不", "唱不唱",
              "好不好", "行不行", "要不要", "可以吗")
# 整句就是这些短请求（没有量词也算明确点歌）
_BARE_CUE = {"唱歌", "唱首歌", "唱个歌", "来一首", "来首歌", "点歌", "唱一个"}


def _intent_gate(compact: str, raw: str) -> bool:
    """这句话是"要听歌"还是"在说唱歌这件事"。

    返回 True 才允许当成点歌意图。强意图短语自带祈使结构（唱一首/来一首/想听…），
    出现即成立；只有"唱歌 / 歌 / 唱"这类泛词时，必须带疑问或明确请求语气。
    带评价词（唱得真好、很好听）且没有强意图短语的，一律不算。
    """
    strong = any(word in compact for word in _STRONG_CUE)
    asked = (
        compact.endswith(("吗", "嘛", "么", "呢"))
        or "?" in raw or "？" in raw
        or any(word in compact for word in _ASK_WORDS)
    )
    if any(word in compact for word in _DESC_WORDS) and not strong:
        return False
    if strong or compact in _BARE_CUE:
        return True
    if not any(word in compact for word in _WEAK_CUE):
        return False
    # "咱们唱歌吧 / 唱一个呗"：句尾的祈使语气本身就够明确了
    if compact.endswith(("吧", "呗")):
        return True
    return asked or any(word in compact for word in ("给我", "帮我", "来", "请", "想听"))

# 预判专用：半句就能看出"在点歌"的短量词组合。
# 整句判定用不到它们（detect_sing 里"唱"字兜底已经覆盖），但 preempt_hint
# 刻意不认"唱"单字，所以这里补上——否则"给我唱个稻香"半句时预判不到。
_PREEMPT_WORDS = (
    "唱个", "唱首", "唱支", "唱一下", "唱一遍", "点首", "点个",
    "放首", "放一遍", "哼一段",
)
# 预判用的触发词 = 整句触发词（去掉泛词"唱歌"）+ 短量词组合。
# "他唱歌很好听"里的"唱歌"必须排除，否则半句就先掐断模型。
_PREEMPT_CUE = tuple(w for w in _CUE_WORDS if w != "唱歌") + _PREEMPT_WORDS
_GENERIC = {
    "", "歌", "歌曲", "曲子", "音乐", "什么", "什么都行", "随便", "哪首",
    "好听", "好听的", "你会唱的", "你最拿手的", "拿手的", "个", "首", "一段",
}

# 从点歌句里剥掉的口头语。**按长度从长到短排序**再用，否则"清唱"会先被
# 单字"唱"吃掉、只剩一个"清"，歌名就脏了。
_STRIP_WORDS = tuple(sorted({
    "唱一首", "唱一曲", "唱一个", "唱一段", "唱一下", "唱一遍", "唱首", "唱个",
    "唱支", "唱", "来一首", "来一曲", "来一个", "来一段", "来首", "来个", "来段",
    "来点", "来一遍", "点一首", "点一曲", "点首", "点个", "点歌", "放一首", "放一曲",
    "放首", "放个", "放一下", "放一遍", "放段", "放歌", "放点", "播放", "播一段",
    "播一首", "播",
    "给我", "帮我", "为我", "麻烦", "请", "小纤纤", "小纤", "你好",
    "一首", "一曲", "一个", "一段", "歌曲", "歌", "曲", "音乐", "听听", "听一下",
    "演唱", "清唱", "哼一段", "哼", "唱吧", "好吗", "好不好", "可以吗", "行吗",
    "我想听", "我要听", "想听", "我想", "来听听",
}, key=len, reverse=True))
_TAIL_PARTICLES = ("吧", "呗", "呀", "啊", "哦", "嘛", "呢", "了", "的")


def _has_cue(text: str) -> bool:
    if any(word in text for word in _CUE_WORDS):
        return True
    if "唱" in text and not any(word in text for word in _CUE_BLOCK):
        return True
    return False


def _strip_query(text: str) -> str:
    out = text
    # 复合词先剥：否则"唱一段"会先吃掉"清唱一段"里的"唱一段"，剩一个孤零零的"清"
    for word in ("清唱", "哼唱", "演唱"):
        out = out.replace(word, " ")
    for word in _STRIP_WORDS:
        out = out.replace(word, " ")
    out = re.sub(r"\s+", "", out)
    changed = True
    while changed and out:
        changed = False
        for tail in _TAIL_PARTICLES:
            if out.endswith(tail) and len(out) > len(tail):
                out = out[: -len(tail)]
                changed = True
    return out.strip()


def detect_sing(text: str) -> dict[str, Any] | None:
    """"唱首歌 / 来一首小星星 / 点歌 / 你会唱歌吗" → 意图字典或 None。

    kind = "sing"（要听歌）/ "question"（在问会不会唱）
    query = 歌名（可能为空，为空表示"随便来一首"）
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    compact = normalize(raw)
    if not compact or not _has_cue(compact):
        return None
    if any(word in compact for word in _CUE_BLOCK):
        return None
    if not _intent_gate(compact, raw):
        return None

    question = (
        compact.endswith(("吗", "么", "嘛", "呢"))
        or "会不会" in compact or "能不能" in compact
        or "可以不" in compact or "唱不唱" in compact
        or "会不会唱" in compact
    )
    query = _strip_query(compact)
    if question:
        # "你会唱歌吗"这类问句不涉及具体曲目，别把"你会"当成歌名去匹配
        query = ""
    if query in _GENERIC:
        query = ""
    if len(query) > 24:
        query = query[:24]
    return {"kind": "question" if question else "sing", "query": query, "raw": raw}


def preempt_hint(text: str) -> bool:
    """流式转写的**早期预判**：这句话已经能看出是在点歌了吗？

    和 detect_sing 的区别：detect_sing 要等整句说完（final）才能定案，
    那时候模型自己也听见了"唱一首恭喜发财"，带着 enable_music 会抢先唱两句，
    我们再去打断——用户听到的就是"先回答、再突然打断成点歌播报"。
    这里只做一件事：**半句就能确定是点歌**，好让上层提前压住模型的下行音频。

    刻意比 detect_sing 严一点：
      * 只认触发词，**不认"唱"单字**——半句里的"唱"可能是"他唱得真好"；
      * **不认泛词"唱歌"**——"他唱歌很好听"半句就能被夸出来，
        原来它在 _CUE_WORDS 里，会先掐断模型再假点歌；
      * 命中 _CUE_BLOCK（合唱 / 演唱会 / 播放器 …）或评价词一律不算。
    宁可漏判（最后还是会有一次打断），也不要因为半句话把正常回答掐掉。
    """
    compact = normalize(text)
    if not compact:
        return False
    if any(word in compact for word in _CUE_BLOCK):
        return False
    if any(word in compact for word in _DESC_WORDS):
        return False
    # "你会唱歌吗 / 能不能唱歌"：这是问"会不会唱"，模型自己答容易答成"不会"，
    # 上层会统一接管回答（kind=question），所以半句就该压住它的抢答。
    # 只认疑问标记，避免"他唱歌很好听"这种陈述（上面已被 _DESC_WORDS 挡住）。
    if "唱歌" in compact and (
        compact.endswith(("吗", "么", "嘛", "呢"))
        or "会不会" in compact or "能不能" in compact or "唱不唱" in compact
    ):
        return True
    if any(word in compact for word in _PREEMPT_CUE):
        return True
    # "唱个 / 唱首 / 点个"这类短量词组合不在 _CUE_WORDS 里（那是给整句用的），
    # 但"给我唱个稻香"半句就能听出来，预判要认得
    return any(word in compact for word in _PREEMPT_WORDS)


def describe_rules() -> list[dict[str, str]]:
    """给前端折叠面板用的规则说明（文案与实现同源，改一处即可）。"""
    threshold = _threshold()
    return [
        {
            "k": "匹配顺序",
            "v": "歌名 → 歌手 → 文件名；文件名里「歌名 - 歌手」拆开的两段都会参与匹配，"
                 "所以不填歌手也能按文件名点歌。",
        },
        {
            "k": "归一化",
            "v": "忽略空格、中英文标点、大小写，全角转半角，常见繁体字转简体。",
        },
        {
            "k": "打分",
            "v": f"完全相同 1.00；包含关系 0.78 + 0.20×长度比；其余取字符串相似度与二字符重合度的较大值。"
                 f"达到 {threshold:.2f} 视为命中。",
        },
        {
            "k": "保守规则",
            "v": "单字查询只认完全相同的歌名；0.45~"
                 f"{threshold:.2f} 记为「接近但不确定」，仍按未命中处理，改用实时模型直接演唱。",
        },
        {
            "k": "多首相近",
            "v": "分差小于 0.04 时取分高的那首，并在运行日志里列出候选，方便对照歌名。",
        },
        {
            "k": "未命中",
            "v": "让实时语音模型（豆包）直接开口唱点的歌；"
                 "唱多久、唱几段由模型自己把握，说「停止」可随时打断。",
        },
        {
            "k": "格式",
            "v": f"可上传 {FORMAT_LABEL}，单个 ≤ 40 MB；上传时就解码校验，"
                 "解不开的文件会被拒收，不会出现在列表里。",
        },
        {
            "k": "播放",
            "v": "本机解码成 24 kHz 单声道 PCM 按实时节奏推给机器人扬声器，"
                 "和模型语音走同一条通路，机器人端不需要装播放器。",
        },
    ]
