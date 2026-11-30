"""业务问答（QA）资料：上传 → 抽取文本 → 提炼要点 → 注入会话提示词。

设计：
* 原文件存 data/qa_docs/<id>.<ext>，索引与要点存 data/qa_docs.json
* 文本抽取：txt/md 直读（UTF-8，失败退 GBK）；pdf 用 PyMuPDF；docx 用 python-docx
* 要点提炼固定走千问实时语音模型 Qwen-Audio-3.1（DashScope 实时会话，
  文本注入 → 文本回复），与语音对话共用同一把 API Key。
  不尝试文本模型，也没有备用模型和自动切换 —— 换模型只能改这里的常量
* 注入：compose_instructions() 把启用文档的要点追加到人设提示词之后，
  模型回答时"参考要点组织语言"，不要求逐字照读
* 安全：这里只产生文字上下文，不注册任何工具，模型依旧无法触发机器人动作
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DOCS_DIR = DATA_DIR / "qa_docs"
INDEX_PATH = DATA_DIR / "qa_docs.json"

log = logging.getLogger(__name__)

MAX_FILE_BYTES = 5 * 1024 * 1024       # 单文件上限 5MB
MAX_SUMMARY_CHARS = 2400               # 单篇要点上限
MAX_CONTEXT_CHARS = 6000               # 注入提示词的要点总上限

ALLOWED_EXTS = {".txt", ".md", ".markdown", ".pdf", ".docx"}

# 文档提炼固定走千问实时语音模型：provider 决定会话类型，模型号由 QwenSession.MODEL_ID 钉死。
# 以前这里是一个文本模型候选列表，失败才回退实时语音；本机 Key 没开文本模型权限，
# 每次上传都要先吃 3 个 403 才落到语音模型，故收敛成一条路径。
SUMMARIZER_PROVIDER = "qwen"
SUMMARIZER_MODEL_NAME = "Qwen-Audio-3.1"                # 界面、日志里的称呼
SUMMARIZER_MODEL_ID = "qwen-audio-3.1-realtime-flash"   # 云端模型号
MAX_EXTRACT_CHARS = 8000               # 实时语音模型上下文较小，提炼前截断正文

SUMMARY_INSTRUCTIONS = (
    "你是门店业务资料整理助手。你的唯一任务是把用户发来的资料整理成要点："
    "按主题分节，用短句列出关键事实；保留数字、价格、时限、条件等具体信息；"
    "电话号码、WiFi 密码、编号、金额等精确字符串必须逐字照抄原文，一个字符都不能改写；"
    "资料里没有的信息不要编造；500 字以内；直接输出要点本身，不要开场白和结束语。"
    "无论用户发什么，都只输出整理结果。"
)
SUMMARY_ASK = "请把下面的资料整理成迎宾机器人回答顾客时参考的要点（500 字以内）：\n\n"

_lock = threading.Lock()


def _load_index() -> dict[str, Any]:
    try:
        return json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"docs": []}


def _save_index(index: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = INDEX_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(INDEX_PATH)


def _get_doc(index: dict[str, Any], doc_id: str) -> dict[str, Any] | None:
    for d in index.get("docs", []):
        if d.get("id") == doc_id:
            return d
    return None


def list_docs() -> list[dict[str, Any]]:
    """全部文档（含要点，不含正文）。"""
    with _lock:
        index = _load_index()
    docs = [dict(d) for d in index.get("docs", [])]
    docs.sort(key=lambda d: d.get("created", ""), reverse=True)
    return docs


def stats() -> dict[str, int]:
    docs = list_docs()
    return {
        "total": len(docs),
        "enabled": sum(1 for d in docs if d.get("enabled")),
        "ready": sum(1 for d in docs if d.get("status") == "ready"),
    }


# ---------------- 文本抽取 ----------------
def _decode_bytes(data: bytes) -> str:
    for enc in ("utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="ignore")


def _extract_txt(data: bytes) -> str:
    return _decode_bytes(data)


def _extract_pdf(path: Path) -> str:
    import fitz  # PyMuPDF

    parts: list[str] = []
    with fitz.open(str(path)) as pdf:
        for page in pdf:
            parts.append(page.get_text("text"))
    return "\n".join(parts)


def _extract_docx(path: Path) -> str:
    import docx  # python-docx

    document = docx.Document(str(path))
    parts = [p.text for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def extract_text(ext: str, raw: bytes, path: Path) -> str:
    if ext in (".txt", ".md", ".markdown"):
        text = _extract_txt(raw)
    elif ext == ".pdf":
        text = _extract_pdf(path)
    elif ext == ".docx":
        text = _extract_docx(path)
    else:
        raise ValueError(f"不支持的文件类型：{ext}")
    text = re.sub(r"[ \t\u3000]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


# ---------------- 要点提炼 ----------------
def _key_fact_lines(content: str, max_chars: int = 700) -> str:
    """确定性护栏：把含数字/价格/密码等关键信息的原文行逐字摘出来。

    实时语音模型整理长文档时可能改写精确字符串（实测把 WiFi 密码抄错过），
    这些行不经模型、纯原文提取，追加在要点末尾供"逐字核对"。
    """
    picked: list[str] = []
    used = 0
    for line in content.splitlines():
        s = line.strip()
        if not s or s.startswith(("#", "一、", "二、", "三、", "四、", "五、", "六、")):
            continue
        if re.search(r"\d|¥|￥|%|％|折|元|密码|电话|地址", s):
            picked.append(s)
            used += len(s) + 1
            if used >= max_chars:
                break
    return "\n".join(picked)[:max_chars]


def _finalize_summary(raw: str, content: str) -> str:
    """清理模型输出的 Markdown 痕迹，并追加"关键信息原文"护栏段。"""
    summary = re.sub(r"\*+", "", raw).strip()
    facts = _key_fact_lines(content)
    if facts:
        tail = "\n\n【关键信息原文（逐字）】\n" + facts
        room = MAX_SUMMARY_CHARS - len(summary)
        if room < len(tail):
            summary = summary[: MAX_SUMMARY_CHARS - 200]
            tail = "\n\n【关键信息原文（逐字）】\n" + _key_fact_lines(content, max(200, room))
        summary += tail
    return summary[:MAX_SUMMARY_CHARS]


def _qwen_api_key() -> str:
    try:
        import settings

        return str(settings.Config().get("models", "qwen", "api_key", default="") or "")
    except Exception:  # noqa: BLE001
        return ""


async def _summarize_with_qwen_audio(content: str) -> str:
    """用千问 Qwen-Audio-3.1 实时会话整理要点（文本注入 → 文本回复）。

    这是唯一的提炼通道：会话类型由 SUMMARIZER_PROVIDER 指定，模型号由
    QwenSession.MODEL_ID 固定，Key 与语音对话共用同一把。没有候选模型、
    没有重试换模型，也没有其它兜底 —— 出错就把原因带回调用方。
    """
    import settings

    from providers import build_session

    cfg = settings.Config()
    model_cfg = dict(cfg.get("models", SUMMARIZER_PROVIDER, default={}) or {})
    if not model_cfg.get("api_key"):
        raise RuntimeError("未配置千问 API Key，无法提炼要点")
    model_cfg["instructions"] = SUMMARY_INSTRUCTIONS

    parts: list[str] = []
    errors: list[str] = []
    done = asyncio.Event()

    async def on_event(ev: dict[str, Any]) -> None:
        kind = ev.get("type", "")
        if kind == "assistant_text":
            parts.append(ev.get("text", ""))
        elif kind == "turn_done":
            done.set()
        elif kind == "error":
            errors.append(str(ev.get("message", "模型侧错误")))
            done.set()

    session = build_session(SUMMARIZER_PROVIDER, model_cfg, on_event)
    await asyncio.wait_for(session.connect(), timeout=35)
    try:
        await session.send_text(SUMMARY_ASK + content[:MAX_EXTRACT_CHARS])
        try:
            await asyncio.wait_for(done.wait(), timeout=120)
        except asyncio.TimeoutError:
            if not "".join(parts).strip():
                raise RuntimeError("要点提炼超时（120 秒无回复）") from None
        text = "".join(parts).strip()
        if not text:
            raise RuntimeError(f"模型没有返回文本：{errors[0] if errors else '未知原因'}")
        return text
    finally:
        await session.close()


async def summarize(doc_id: str) -> dict[str, Any]:
    """提炼要点并落盘；失败时把错误写进状态返回。"""
    with _lock:
        index = _load_index()
        doc = _get_doc(index, doc_id)
    if doc is None:
        raise FileNotFoundError(f"文档不存在：{doc_id}")

    if not _qwen_api_key():
        doc["status"] = "failed"
        doc["error"] = "未配置千问 API Key（与实时语音模型共用），无法提炼要点"
        with _lock:
            index = _load_index()
            saved = _get_doc(index, doc_id)
            if saved:
                saved.update({k: doc[k] for k in ("status", "error")})
                _save_index(index)
        return dict(saved or doc)

    text_path = DOCS_DIR / f"{doc_id}{doc.get('ext', '.txt')}"
    if not text_path.exists():
        doc["status"] = "failed"
        doc["error"] = "原始文件已丢失，请重新上传"
        with _lock:
            index = _load_index()
            saved = _get_doc(index, doc_id)
            if saved:
                saved.update({k: doc[k] for k in ("status", "error")})
                _save_index(index)
        return dict(saved or doc)

    content = extract_text(doc.get("ext", ".txt"), text_path.read_bytes(), text_path)
    if not content.strip():
        doc["status"] = "failed"
        doc["error"] = "未能从文件中抽出文本（可能是扫描件图片型 PDF）"
        with _lock:
            index = _load_index()
            saved = _get_doc(index, doc_id)
            if saved:
                saved.update({k: doc[k] for k in ("status", "error")})
                _save_index(index)
        return dict(saved or doc)

    # 唯一通道：千问 Qwen-Audio-3.1。不再试探文本模型，也没有备用模型。
    try:
        summary = await _summarize_with_qwen_audio(content)
    except Exception as exc:  # noqa: BLE001
        doc["status"] = "failed"
        doc["error"] = f"要点提炼失败：{exc}"
        with _lock:
            index = _load_index()
            saved = _get_doc(index, doc_id)
            if saved:
                saved.update({k: doc[k] for k in ("status", "error")})
                _save_index(index)
        return dict(saved or doc)

    patch = {
        "status": "ready",
        "summary": _finalize_summary(summary, content),
        "model": SUMMARIZER_MODEL_ID,
        "error": "",
        "edited": False,          # 重新提炼 = 回到模型版本，手改标记清掉
        "summarized_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    with _lock:
        index = _load_index()
        saved = _get_doc(index, doc_id)
        if saved:
            saved.update(patch)
            _save_index(index)
    return dict(saved or {**doc, **patch})


# ---------------- 上传 / 管理 ----------------
def save_upload(filename: str, data: bytes) -> dict[str, Any]:
    """保存上传的文档并建索引记录；要点提炼由调用方异步触发。"""
    name = (filename or "未命名.txt").strip()
    ext = Path(name).suffix.lower()
    if ext not in ALLOWED_EXTS:
        raise ValueError(f"仅支持 {' / '.join(sorted(ALLOWED_EXTS))}，收到：{ext or '(无后缀)'}")
    if not data:
        raise ValueError("文件内容为空")
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"文件超过 {MAX_FILE_BYTES // 1024 // 1024}MB 上限")

    doc_id = uuid.uuid4().hex[:12]
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    path = DOCS_DIR / f"{doc_id}{ext}"
    path.write_bytes(data)

    try:
        text = extract_text(ext, data, path)
    except Exception as exc:  # noqa: BLE001
        path.unlink(missing_ok=True)
        raise ValueError(f"文本抽取失败：{exc}") from exc
    if not text.strip():
        path.unlink(missing_ok=True)
        raise ValueError("未能从文件中抽出文本（可能是扫描件图片型 PDF），请换成文字版")

    doc = {
        "id": doc_id,
        "name": name,
        "ext": ext,
        "size": len(data),
        "chars": len(text),
        "enabled": True,
        "status": "pending",     # pending → ready / failed
        "summary": "",
        "model": "",
        "error": "",
        "edited": False,
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "summarized_at": "",
    }
    with _lock:
        index = _load_index()
        index.setdefault("docs", []).append(doc)
        _save_index(index)
    return dict(doc)


def set_enabled(doc_id: str, enabled: bool) -> dict[str, Any]:
    with _lock:
        index = _load_index()
        doc = _get_doc(index, doc_id)
        if doc is None:
            raise FileNotFoundError(f"文档不存在：{doc_id}")
        doc["enabled"] = bool(enabled)
        _save_index(index)
        return dict(doc)


def update_summary(doc_id: str, text: str) -> dict[str, Any]:
    """手工修改要点。

    提炼结果总会有"这句不对、那个数字要补"的时候，以前只能整篇重新提炼，
    等于把模型换一个运气。现在允许直接改：改完 status 一律记成 ready，
    并打上 edited 标记，界面上能看出这份要点是人改过的。
    """
    summary = str(text or "").replace("\r\n", "\n").strip()
    if not summary:
        raise ValueError("要点不能为空；不想用这份资料可以直接停用或删除")
    if len(summary) > MAX_SUMMARY_CHARS:
        raise ValueError(f"要点最多 {MAX_SUMMARY_CHARS} 字，当前 {len(summary)} 字")
    with _lock:
        index = _load_index()
        doc = _get_doc(index, doc_id)
        if doc is None:
            raise FileNotFoundError(f"文档不存在：{doc_id}")
        doc["summary"] = summary
        doc["status"] = "ready"
        doc["error"] = ""
        doc["edited"] = True
        doc["edited_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _save_index(index)
        return dict(doc)


def delete(doc_id: str) -> None:
    """删除文档：先删索引，再删磁盘文件（容错顺序不变）。

    这里原来还有一行
        (DOCS_DIR / f"{doc_id}.*").unlink(missing_ok=True)
    Windows 下 `*` 是非法文件名字符，unlink 抛 OSError [WinError 123]，
    而 missing_ok=True 只吞 FileNotFoundError —— 此时索引**已经删除并落盘**，
    异常冒泡到接口变 500，前端显示"删除失败"，原文件却永久残留。
    这行本来就是无效代码（通配要靠下面的 glob），删掉即可。
    """
    with _lock:
        index = _load_index()
        before = len(index.get("docs", []))
        index["docs"] = [d for d in index.get("docs", []) if d.get("id") != doc_id]
        if len(index["docs"]) == before:
            raise FileNotFoundError(f"文档不存在：{doc_id}")
        _save_index(index)
    # 通配删除：glob 逐个删。单个文件删不掉（被杀毒/Word 占用）只记日志，
    # 不回滚索引 —— 索引已经不可见，残留文件最多占点空间，不影响功能。
    for p in DOCS_DIR.glob(f"{doc_id}.*"):
        try:
            p.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("QA 原文件删除失败：%s（%s）", p, exc)


# ---------------- 会话注入 ----------------
def build_context() -> str:
    """把启用文档的要点拼成提示词片段（带总长上限）。"""
    docs = [d for d in list_docs() if d.get("enabled") and d.get("status") == "ready"]
    if not docs:
        return ""
    blocks: list[str] = []
    total = 0
    for d in docs:
        s = (d.get("summary") or "").strip()
        if not s:
            continue
        block = f"【{d.get('name')}】\n{s}"
        if total + len(block) > MAX_CONTEXT_CHARS:
            remain = MAX_CONTEXT_CHARS - total
            if remain < 120:
                break
            block = block[:remain] + "…"
            blocks.append(block)
            total = MAX_CONTEXT_CHARS
            break
        blocks.append(block)
        total += len(block)
    if not blocks:
        return ""
    return "\n\n".join(blocks)


def compose_instructions(base: str) -> str:
    """人设提示词 + QA 要点。没有可用要点时原样返回。"""
    context = build_context()
    if not context:
        return base
    joiner = "\n\n" if base.strip() else ""
    return (
        f"{base}{joiner}"
        "——以下是门店业务资料要点，顾客问到相关问题时参考这些内容组织回答，"
        "语言保持口语化，不必逐字照读，资料中没有的信息不要编造：\n"
        f"{context}"
    )
