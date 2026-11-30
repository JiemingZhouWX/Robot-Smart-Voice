#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ELF3 语音控制台 —— 一键安装器。

用包内 Miniconda 的 Python 3.11 → 建独立 venv（runtime\\pyenv）→ 用包内 wheel
离线装依赖 → 按锁文件核对实际版本 → 写 runtime\\python.txt → 同步本机地址给机器人。

基座默认**只用包内 Miniconda**（runtime\\miniconda3，不写注册表、不改 PATH），
电脑自带的 Python / Anaconda 一律不碰；只有 Miniconda 用不了（缺安装包、路径
带空格中文）才退回借用本机已有的 3.11 当基座 —— 也只是读一下它，依赖仍装进
独立 venv。

版本号以 voice_console/app.py 的 CONSOLE_VERSION 为准，配置里的值只作交叉校验。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "installer"
CONFIG_PATH = ROOT / "install_config.json"
RUNTIME = ROOT / "runtime"
APP_PY = ROOT / "voice_console" / "app.py"
MODEL_DIR = ROOT / "voice_console" / "models" / "sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01"

DEFAULTS: dict[str, Any] = {
    "package": "elf3-voice-console-v8.3",
    "console_version": "8.3",
    "python": {"version": "3.11", "expect": "3.11.18", "venv": "runtime/pyenv",
               "prefer_bundled": True},
    "conda": {
        "env": "robot_dev",
        "roots": [
            "D:/anaconda3",
            "%USERPROFILE%/anaconda3",
            "%LOCALAPPDATA%/anaconda3",
            "C:/ProgramData/anaconda3",
            "%USERPROFILE%/miniconda3",
            "%LOCALAPPDATA%/miniconda3",
            "D:/miniconda3",
        ],
        "auto_create_env": True,
        "prefix": "runtime/conda311",
        "version": "25.11.1",
    },
    "miniconda": {
        "installer": "installer/miniconda/Miniconda3-py311_26.9.4-1-Windows-x86_64.exe",
        "target": "runtime/miniconda3",
    },
    "packages": "installer/packages",
    "requirements": "installer/requirements.lock.txt",
    "allow_online_fallback": True,
    "pip_index": "https://pypi.tuna.tsinghua.edu.cn/simple",
    "entry": {
        "console_bat": "voice_console/打开控制台.bat",
        "launcher_url": "http://127.0.0.1:8771/",
        "console_url": "http://127.0.0.1:8770/",
    },
    "network_sync": {"enabled": True, "script": "installer/sync_net.py"},
    "verify_modules": [
        "fastapi", "uvicorn", "websockets", "numpy",
        "sherpa_onnx", "sentencepiece", "pypinyin", "paramiko", "httpx",
    ],
}


def log(text: str = "") -> None:
    print(text, flush=True)


def section(index: int, total: int, title: str) -> None:
    log("")
    log(f"[{index}/{total}] {title}")


def ok(text: str) -> None:
    log(f"  [OK] {text}")


def warn(text: str) -> None:
    log(f"  [!!] {text}")


def fail(text: str) -> None:
    log(f"  [XX] {text}")


def app_version() -> str:
    """从 voice_console/app.py 读 CONSOLE_VERSION（打包版就是唯一事实来源）。"""
    try:
        head = APP_PY.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    match = re.search(r'^CONSOLE_VERSION\s*=\s*"([0-9][^"]*)"', head, re.MULTILINE)
    return match.group(1) if match else ""


def _merge(base: dict, patch: dict) -> dict:
    out = dict(base)
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.is_file():
        return dict(DEFAULTS)
    try:
        stored = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        warn(f"install_config.json 读不出来（{exc}），改用内置默认值")
        return dict(DEFAULTS)
    return _merge(DEFAULTS, stored if isinstance(stored, dict) else {})


def run(cmd: list[str], timeout: float = 900.0) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    # pip / conda 的进度条会把输出缓冲成一大坨，出错时看不到最后几行
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return subprocess.run(
        cmd, cwd=str(ROOT), timeout=timeout, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )


def py_version(python: Path) -> str:
    """返回 '3.11.18' 这种版本串；解释器不能跑就返回空串。"""
    try:
        proc = run([str(python), "-c",
                    "import sys;print('%d.%d.%d' % sys.version_info[:3])"], 30)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (proc.stdout or "").strip().splitlines()[-1].strip() if proc.returncode == 0 else ""


def expand(path: str) -> Path:
    """把配置里的相对路径按打包根目录展开成绝对路径。

    必须绝对：一键安装.bat 会把 cwd 设在包根，但 voice_console\\*.bat 运行时的
    cwd 是 voice_console —— 写相对路径到 runtime\\python.txt，启动脚本在另一个
    目录里就找不到解释器了。
    """
    p = Path(os.path.expandvars(os.path.expanduser(str(path))))
    return p if p.is_absolute() else (ROOT / p).resolve()


def miniconda_target_ok(path: Path) -> bool:
    """Miniconda 的 /D= 只认纯 ASCII、不含空格的绝对路径。

    试过 8.3 短路径（E:\\WORKBU~1\\...），安装器直接报
    "Destination Folder contains the following invalid character: '~'"，
    所以带空格/中文的目录只能让用户挪位置，没有别的绕法。
    """
    text = str(path)
    return " " not in text and text.isascii()


# ---------------------------------------------------------------------------
# 安装包自检
# ---------------------------------------------------------------------------
WHEEL_RE = re.compile(r"^(?P<name>[^-]+)-(?P<version>[^-]+)-")


def wheel_name(filename: str) -> tuple[str, str]:
    """wheel 文件名 → (规范化包名, 版本)。wheel 里包名用下划线、不含连字符。"""
    matched = WHEEL_RE.match(filename)
    if not matched:
        return "", ""
    return matched.group("name").lower().replace("-", "_"), matched.group("version")


def read_lock(path: Path) -> list[tuple[str, str]]:
    """读锁文件的 name==version 行，忽略注释与空行。"""
    if not path.is_file():
        return []
    pins: list[tuple[str, str]] = []
    for raw in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line and "==" in line:
            name, version = line.split("==", 1)
            pins.append((name.strip(), version.strip()))
    return pins


def _norm(name: str) -> str:
    return name.lower().replace("-", "_")


def ascii_requirements(req: Path) -> Path:
    """把锁文件重写成纯 ASCII 清单，给 pip -r 用。

    pip 读 -r 文件时按系统本地编码解码（中文 Windows 是 cp936），锁文件是
    UTF-8，中文注释一碰就 UnicodeDecodeError: 'gbk' codec can't decode ...
    这里按 read_lock 的结果逐条重排，只留 name==version，注释一个不带。
    """
    pins = read_lock(req)
    if not pins:
        raise ValueError(f"锁文件里没有可用的依赖行：{req}")
    out = RUNTIME / "requirements.ascii.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(f"{name}=={version}" for name, version in pins)
    out.write_text("# generated by installer/install.py, do not edit\n" + body + "\n",
                   encoding="ascii", newline="\n")
    return out


def _check_assets() -> bool:
    """控制台跑起来才用得上的文件：缺了不是"少个功能"，是直接报错给人看。"""
    good = True
    exe = ROOT / "voice_console" / "tools"
    for name, why in (("caddy.exe", "局域网加密连接"), ("cloudflared.exe", "公网模式")):
        path = exe / name
        if not path.is_file():
            if name == "caddy.exe":
                fail(f"缺 voice_console/tools/{name}（{why}要用）")
                good = False
            else:
                warn(f"缺 voice_console/tools/{name}（{why}会不可用，其他功能不受影响）")
        else:
            ok(f"{name} 在位（{path.stat().st_size // 1024 // 1024} MB）")

    static = ROOT / "voice_console" / "static"
    for name in ("index.html", "app.js", "style.css"):
        if not (static / name).is_file():
            fail(f"缺 voice_console/static/{name}（控制台界面）")
            good = False
    launcher = ROOT / "voice_console" / "launcher"
    for name in ("index.html", "launcher.js", "launcher.css"):
        if not (launcher / name).is_file():
            fail(f"缺 voice_console/launcher/{name}（启动台界面）")
            good = False
    if good:
        ok("前端资源齐全（控制台 3 个文件、启动台 3 个文件）")
    return good


def _check_models() -> bool:
    models = sorted(MODEL_DIR.glob("*.onnx")) if MODEL_DIR.is_dir() else []
    tokens = MODEL_DIR / "tokens.txt"
    trigger = MODEL_DIR / "test_wavs" / "0.wav"
    if not models or not tokens.is_file():
        fail(f"唤醒词模型不全：{MODEL_DIR}（唤醒词功能不可用）")
        return False
    if not trigger.is_file():
        # greeting.TRIGGER_WAV：没有这段音频，豆包合成开不了流，表现为"没声音"
        fail(f"缺 {trigger.relative_to(ROOT).as_posix()}（豆包合成开流要用，不是测试文件）")
        return False
    ok(f"唤醒词模型 {len(models)} 个 onnx，开流音频在位")
    return True


def _check_robot_payload(cfg: dict[str, Any]) -> bool:
    sh_files = sorted((ROOT / "robot_voice").glob("*.sh")) + \
        sorted((ROOT / "robot_voice" / "face").glob("*.sh"))
    crlf = [p.relative_to(ROOT).as_posix() for p in sh_files if b"\r\n" in p.read_bytes()]
    if crlf:
        # CRLF 的 install.sh 传到机器人上只会报 `$'{\r' 附近有语法错误`，现场看不出是换行符问题
        fail("这些脚本是 CRLF 换行，机器人上会直接语法错误：" + "、".join(crlf))
        warn("转成 LF（Git Bash：sed -i 's/\\r$//' 文件名），再重新打包。")
        return False
    ok(f"机器人端脚本 {len(sh_files)} 个，换行符均为 LF")

    robot_cfg = cfg.get("robot") or {}
    vendor = expand(str(robot_cfg.get("vendor_packages") or "robot_voice/vendor"))
    robot_req = expand(str(robot_cfg.get("requirements") or "robot_voice/requirements.txt"))
    wheels = sorted(vendor.glob("*.whl")) if vendor.is_dir() else []
    pins = [_norm(n) for n, _ in read_lock(robot_req)]
    have = {wheel_name(p.name)[0] for p in wheels}
    missing = [n for n in pins if n not in have]
    if missing:
        fail("机器人端离线包缺 wheel：" + "、".join(missing))
        warn("机器人没外网，缺了只能手工装；放回 robot_voice/vendor 再打包。")
        return False
    if not pins:
        return True
    ok(f"机器人端离线 wheel {len(wheels)} 个，覆盖 {len(pins)} 个依赖"
       f"（Python ≥{robot_cfg.get('python_min') or '3.10'}）")

    face = ROOT / "robot_voice" / "face"
    if not (face / "expression_map.json").is_file() or not (face / "face_bridge.py").is_file():
        warn("表情资源不全（robot_voice/face），一键配置机器人时表情桥会跳过")
    return True


def _miniconda_installer(cfg: dict[str, Any]) -> Path | None:
    """配置里写的是具体版本号，换安装包就找不到；按文件名前缀兜一层。"""
    declared = expand(str((cfg.get("miniconda") or {}).get("installer") or ""))
    if declared.is_file():
        return declared
    folder = INSTALLER / "miniconda"
    for candidate in sorted(folder.glob("Miniconda3-*.exe")):
        return candidate
    return None


def check_pack(cfg: dict[str, Any]) -> bool:
    """安装前先确认这个包是**完整**的。

    缺 caddy.exe、缺 wheel 时，等控制台跑起来才炸，报错还看不懂。这里一次把
    「版本一致、关键资源在位、锁文件每个包都有同版本 wheel」全查完。
    """
    good = True

    if not APP_PY.is_file():
        fail("找不到 voice_console/app.py，这个文件夹不是完整的安装包")
        return False
    ver = app_version()
    declared = str(cfg.get("console_version") or "")
    if ver and declared and ver != declared:
        warn(f"版本不一致：app.py={ver}，install_config.json={declared}（以 app.py 为准）")
    ok(f"控制台版本：{ver or declared or '未知'}")

    good = _check_assets() and good
    good = _check_models() and good
    good = _check_robot_payload(cfg) and good

    pkgs = expand(cfg.get("packages") or "installer/packages")
    req = expand(cfg.get("requirements") or "installer/requirements.lock.txt")
    wheels = {p.name for p in pkgs.glob("*.whl")} if pkgs.is_dir() else set()
    ok(f"离线 wheel：{len(wheels)} 个")

    pins = read_lock(req)
    have: dict[str, str] = {}
    for wheel in wheels:
        name, version = wheel_name(wheel)
        if name:
            have[name] = version
    missing = [f"{n}=={v}" for n, v in pins if _norm(n) not in have]
    wrong = [f"{n}（要 {v}，包内是 {have[_norm(n)]}）"
             for n, v in pins if _norm(n) in have and have[_norm(n)] != v]
    if missing:
        good = False
        fail("离线包里缺这些依赖的 wheel：" + "、".join(sorted(missing)))
        warn("从 requirements.lock.txt 重新下载即可（见文件头的命令），别手改锁文件。")
    elif wrong:
        good = False
        fail("离线包里的版本和锁文件对不上：" + "、".join(wrong))
        warn("按锁文件重新下载，别让 pip 自己解传递依赖。")
    elif pins:
        ok(f"锁文件 {len(pins)} 个依赖全部有对应 wheel，版本逐条一致")

    mc = _miniconda_installer(cfg)
    if mc is not None:
        ok(f"Miniconda 安装包在位（{mc.stat().st_size // 1024 // 1024} MB，{mc.name}）")
    elif detect_conda_roots(cfg):
        warn("没有包内 Miniconda：本机已有 conda 时不影响（会用现有 conda 建 3.11）")
    else:
        fail("既没有 conda 也没有包内 Miniconda，这台电脑装不起来")
        good = False

    expect = str((cfg.get("python") or {}).get("expect") or "")
    if expect:
        log(f"  参考环境：CPython {expect} · conda {(cfg.get('conda') or {}).get('version') or '未知'}")
    return good


# ---------------------------------------------------------------------------
# 解释器
# ---------------------------------------------------------------------------
def detect_conda_roots(cfg: dict[str, Any]) -> list[Path]:
    """本机已经装了哪些 conda（Anaconda / Miniconda / 包内那份也算）。

    只认根目录里真的有 python.exe / conda.exe 的路径，避免把残留的空目录当成已安装。
    """
    found: list[Path] = []
    for root in cfg["conda"].get("roots") or []:
        path = expand(root)
        if not path.is_dir():
            continue
        if ((path / "python.exe").is_file()
                or (path / "Scripts" / "conda.exe").is_file()
                or (path / "condabin" / "conda.bat").is_file()):
            if path not in found:
                found.append(path)
    for extra in (cfg["miniconda"].get("target") or "runtime/miniconda3",
                  cfg["conda"].get("prefix") or "runtime/conda311"):
        path = expand(extra)
        if (path / "python.exe").is_file() and path not in found:
            found.append(path)
    return found


def _conda_cmd(root: Path) -> list[str] | None:
    exe = root / "Scripts" / "conda.exe"
    if exe.is_file():
        return [str(exe)]
    bat = root / "condabin" / "conda.bat"
    if bat.is_file():
        return ["cmd", "/c", str(bat)]
    return None


def conda_create_env(cfg: dict[str, Any], root: Path, version: str) -> Path | None:
    """用现有 conda 在 runtime\\conda311 建一个 3.11，返回里面的 python.exe。

    用 -p 前缀而不是 -n 命名环境：命名环境会写进人家的 envs 目录，
    用完还得记着删；前缀环境就在包内，删文件夹即清理。
    """
    if not cfg["conda"].get("auto_create_env", True):
        return None
    cmd = _conda_cmd(root)
    if cmd is None:
        return None
    prefix = expand(cfg["conda"].get("prefix") or "runtime/conda311")
    python = prefix / "python.exe"
    if python.is_file():
        return python if py_version(python).startswith(version + ".") else None

    log(f"  用现有 conda（{root}）在 {prefix} 建 Python {version}，需要联网…")
    try:
        proc = run(cmd + ["create", "-p", str(prefix), f"python={version}", "-y"], timeout=1800)
    except (OSError, subprocess.SubprocessError) as exc:
        warn(f"conda create 失败：{exc}")
        return None
    if proc.returncode != 0 or not python.is_file():
        warn("conda create 没有成功（多半是没网或通道不可用）")
        for line in (proc.stdout or "").strip().splitlines()[-6:]:
            log("        " + line)
        shutil.rmtree(prefix, ignore_errors=True)
        return None
    ok(f"已在 {prefix} 建好 Python {version}")
    return python


def find_base_python(cfg: dict[str, Any]) -> tuple[Path | None, str]:
    """在**本机已有**的解释器里找一个能用的 CPython 3.11，返回 (路径, 来源说明)。

    prefer_bundled=True（默认）时这只是包内 Miniconda 用不了之后的兜底；
    3.12/3.13 不算 —— 包里的 wheel 是 cp311 的。宁可多花两分钟装 Miniconda，
    也不要装到一半报"找不到满足要求的版本"。
    """
    want = str(cfg["python"].get("version") or "3.11")

    venv_py = expand(cfg["python"].get("venv") or "runtime/pyenv") / "Scripts" / "python.exe"
    if venv_py.is_file():
        ver = py_version(venv_py)
        if ver.startswith(want + "."):
            return venv_py, f"已有独立环境（{ver}）"

    env_py = os.environ.get("ELF3_PYTHON", "").strip()
    if env_py and Path(env_py).is_file():
        ver = py_version(Path(env_py))
        if ver.startswith(want + "."):
            return Path(env_py), f"环境变量 ELF3_PYTHON（{ver}）"

    roots = detect_conda_roots(cfg)
    env_name = str(cfg["conda"].get("env") or "robot_dev")
    for root in roots:
        candidate = root / "envs" / env_name / "python.exe"
        if candidate.is_file():
            ver = py_version(candidate)
            if ver.startswith(want + "."):
                return candidate, f"本机 conda 环境 {env_name}（{ver}）"

    for root in roots:
        candidate = root / "python.exe"      # conda base / 包内 Miniconda
        if candidate.is_file():
            ver = py_version(candidate)
            if ver.startswith(want + "."):
                return candidate, f"conda base（{ver}）"

    for root in roots:
        # 已有 conda 但没有 3.11：用它下一个解释器放进 runtime，不碰它的 envs
        created = conda_create_env(cfg, root, want)
        if created is not None:
            return created, f"现有 conda 新建的前缀环境（{py_version(created)}）"

    which = shutil.which("python")
    if which:
        ver = py_version(Path(which))
        if ver.startswith(want + "."):
            return Path(which), f"PATH 上的 python（{ver}）"
    return None, ""


def _clean_startmenu() -> None:
    """删掉安装包带出来的「Anaconda (miniconda3)」开始菜单组。

    包内 Miniconda 是隐藏运行时：快捷方式指向 runtime\\miniconda3，
    整个文件夹一搬走就是死链。删不到不影响安装。
    """
    appdata = os.environ.get("APPDATA", "")
    if not appdata:
        return
    programs = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    if not programs.is_dir():
        return
    for item in programs.glob("*miniconda*"):
        try:
            shutil.rmtree(item, ignore_errors=True) if item.is_dir() else item.unlink()
        except OSError:
            continue


def ensure_miniconda(cfg: dict[str, Any]) -> Path | None:
    """用包内安装包装一个 Miniconda 到 runtime\\miniconda3。

    不写注册表、不改 PATH、不注册 Python，装完是个纯文件夹运行时。
    """
    target = expand(cfg["miniconda"].get("target") or "runtime/miniconda3")
    python = target / "python.exe"
    if python.is_file():
        return python

    installer = _miniconda_installer(cfg)
    if installer is None:
        fail("包内没有 Miniconda 安装包（installer/miniconda/）")
        return None

    log(f"  Miniconda 安装包：{installer.name}")
    if not miniconda_target_ok(target):
        fail(f"这个目录装不了 Miniconda：{target}")
        warn("它的路径里有空格或中文，而 Miniconda 的 /D= 只接受纯英文、无空格的路径。")
        warn("把整个文件夹挪到 D:\\elf3-voice 这类路径，再双击 一键安装.bat。")
        return None
    log("  静默安装到 runtime\\miniconda3（首次约 1~3 分钟，不写注册表、不改 PATH）…")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir(parents=True, exist_ok=True)
    proc = None
    try:
        proc = run([str(installer), "/InstallationType=JustMe", "/RegisterPython=0",
                    "/AddToPath=0", "/NoRegistry=1", "/S", f"/D={target}"], timeout=1800)
    except (OSError, subprocess.SubprocessError) as exc:
        fail(f"Miniconda 安装失败：{exc}")
        return None
    if not python.is_file():
        fail(f"Miniconda 装完了但找不到 {python}（返回码 {getattr(proc, 'returncode', '?')}）")
        for line in (getattr(proc, "stdout", "") or "").strip().splitlines()[-5:]:
            log("        " + line)
        return None
    _clean_startmenu()
    ok(f"Miniconda 已安装：{target}")
    return python


def ensure_venv(base: Path, cfg: dict[str, Any]) -> Path | None:
    """用 base 解释器建独立 venv，返回 venv 里的 python.exe。"""
    venv_dir = expand(cfg["python"].get("venv") or "runtime/pyenv")
    want = str(cfg["python"].get("version") or "3.11")
    python = venv_dir / "Scripts" / "python.exe"

    if python.is_file():
        ver = py_version(python)
        if ver.startswith(want + "."):
            return python
        # 整包拷来拷去、或上一次用 3.12 建过：直接复用会装不上 cp311 wheel。
        # 先改名再删：venv 里的 python.exe 有时还被别的进程占着，直接删会半途失败。
        warn(f"已有运行环境是 Python {ver or '未知'}，与 {want} 不符，重建")
        backup = venv_dir.with_name("pyenv.old")
        shutil.rmtree(backup, ignore_errors=True)
        try:
            venv_dir.rename(backup)
        except OSError as exc:
            warn(f"旧环境挪不动（{exc}），就地覆盖")
        else:
            if not shutil.rmtree(backup, ignore_errors=True) and backup.exists():
                warn("旧的运行环境没删干净，可以手动删掉 runtime\\pyenv.old")

    venv_dir.parent.mkdir(parents=True, exist_ok=True)
    log(f"  创建独立环境：{venv_dir}")
    try:
        proc = run([str(base), "-m", "venv", "--copies", str(venv_dir)], timeout=900)
    except (OSError, subprocess.SubprocessError) as exc:
        fail(f"创建 venv 失败：{exc}")
        return None
    if not python.is_file():
        fail("venv 建好了但找不到 Scripts\\python.exe")
        log("\n".join((proc.stdout or "").strip().splitlines()[-5:]))
        return None
    ok("独立环境已创建（不会污染本机 Anaconda）")
    return python


# ---------------------------------------------------------------------------
# 依赖
# ---------------------------------------------------------------------------
def install_deps(python: Path, cfg: dict[str, Any]) -> bool:
    packages = expand(cfg.get("packages") or "installer/packages")
    req = expand(cfg.get("requirements") or "installer/requirements.lock.txt")
    if not req.is_file():
        fail(f"缺依赖清单：{req}")
        return False
    # pip 按系统本地编码读 -r 文件，中文 Windows 上会解不开 UTF-8 注释
    try:
        pip_req = ascii_requirements(req)
    except (OSError, ValueError) as exc:
        warn(f"依赖清单转纯 ASCII 失败（{exc}），直接用原文件")
        pip_req = req
    wheels = sorted(packages.glob("*.whl")) if packages.is_dir() else []
    if wheels:
        log(f"  从包内离线安装 {len(wheels)} 个 wheel：{packages}")
        proc = run([str(python), "-m", "pip", "install", "--no-index",
                    "--find-links", str(packages), "-r", str(pip_req),
                    "--disable-pip-version-check", "--no-input"], timeout=1800)
        if proc.returncode == 0:
            ok("依赖已就绪（离线）")
            return True
        warn("离线安装失败，输出末尾：")
        log("\n".join((proc.stdout or "").strip().splitlines()[-12:]))
        if not cfg.get("allow_online_fallback"):
            return False

    if not cfg.get("allow_online_fallback"):
        fail("包内没有 wheel，且配置禁止联网兜底")
        return False

    index = str(cfg.get("pip_index") or "https://pypi.tuna.tsinghua.edu.cn/simple")
    warn(f"改用在线源兜底：{index}")
    proc = run([str(python), "-m", "pip", "install", "-r", str(pip_req), "-i", index,
                "--disable-pip-version-check", "--no-input"], timeout=1800)
    if proc.returncode != 0:
        fail("在线安装也失败，输出末尾：")
        log("\n".join((proc.stdout or "").strip().splitlines()[-12:]))
        return False
    ok("依赖已就绪（在线）")
    return True


def installed_versions(python: Path, names: list[str]) -> dict[str, str]:
    """在目标环境里问一遍每个包的实际版本（只信环境自己报的）。"""
    code = (
        "import json, importlib.metadata as md\n"
        "out = {}\n"
        "for name in %r:\n"
        "    try:\n"
        "        out[name] = md.version(name)\n"
        "    except Exception:\n"
        "        out[name] = ''\n"
        "print(json.dumps(out))\n" % (names,)
    )
    proc = run([str(python), "-c", code], timeout=180)
    line = (proc.stdout or "").strip().splitlines()[-1:] or [""]
    try:
        data = json.loads(line[0])
    except json.JSONDecodeError:
        return {}
    return {k: str(v) for k, v in data.items()}


def verify(python: Path, cfg: dict[str, Any]) -> bool:
    """逐个 import，再按锁文件核对版本 —— 只 import 成功不代表装的是同一个环境。"""
    modules = cfg.get("verify_modules") or DEFAULTS["verify_modules"]
    code = (
        "import importlib,sys\n"
        "mods=%r\n"
        "bad=[]\n"
        "for m in mods:\n"
        "    try:\n"
        "        mod=importlib.import_module(m)\n"
        "        print('  %%s %%s' %% (m, getattr(mod,'__version__','?')))\n"
        "    except Exception as exc:\n"
        "        bad.append('%%s: %%s' %% (m, exc))\n"
        "sys.exit(1 if bad else 0)\n" % (list(modules),)
    )
    proc = run([str(python), "-c", code], timeout=180)
    for line in (proc.stdout or "").strip().splitlines():
        log(line)
    if proc.returncode != 0:
        return False

    pins = read_lock(expand(cfg.get("requirements") or "installer/requirements.lock.txt"))
    if not pins:
        return True
    actual = installed_versions(python, [name for name, _ in pins])
    drift = [(name, want, actual.get(name, "")) for name, want in pins
             if actual.get(name, "") != want]
    if not drift:
        ok(f"版本与锁文件逐条一致（{len(pins)} 个）")
        return True
    for name, want, got in drift:
        fail(f"{name}：要 {want}，实际 {got or '未安装'}")
    warn("删掉 runtime\\pyenv 再双击 一键安装.bat，会按锁文件重装一遍")
    return False


def _lock_digest(cfg: dict[str, Any]) -> str:
    req = expand(cfg.get("requirements") or "installer/requirements.lock.txt")
    try:
        return hashlib.md5(req.read_bytes()).hexdigest()
    except OSError:
        return ""


def write_runtime(python: Path, cfg: dict[str, Any], elapsed: float) -> None:
    pythonw = python.with_name("pythonw.exe")
    RUNTIME.mkdir(parents=True, exist_ok=True)
    (RUNTIME / "python.txt").write_text(str(python), encoding="utf-8")
    (RUNTIME / "pythonw.txt").write_text(
        str(pythonw if pythonw.is_file() else python), encoding="utf-8")

    pins = read_lock(expand(cfg.get("requirements") or "installer/requirements.lock.txt"))
    packages = expand(cfg.get("packages") or "installer/packages")
    version = py_version(python)
    expect = str((cfg.get("python") or {}).get("expect") or "")
    state = {
        "installed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "python": str(python),
        "version": version,
        "expect_version": expect,
        "matches_expect": (version == expect) if expect else None,
        "conda_version": (cfg.get("conda") or {}).get("version"),
        "package": cfg.get("package"),
        "console_version": cfg.get("console_version"),
        "lock_md5": _lock_digest(cfg),
        "lock_entries": len(pins),
        "wheels": len(list(packages.glob("*.whl"))) if packages.is_dir() else 0,
        "versions": installed_versions(python, [name for name, _ in pins]) if pins else {},
        "elapsed_sec": round(elapsed, 1),
    }
    (RUNTIME / "install_state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def print_entry(cfg: dict[str, Any]) -> None:
    entry = cfg.get("entry") or {}
    bat = ROOT / str(entry.get("console_bat") or "voice_console/打开控制台.bat")
    log("")
    log("=" * 62)
    log(" 安装完成。以后这样打开控制台：")
    log("")
    log(f"   1) 双击这个文件：{bat}")
    log(f"   2) 浏览器会弹出启动台：{entry.get('launcher_url', 'http://127.0.0.1:8771/')}")
    log("      点「启动服务」，再点「打开控制台」")
    log(f"   3) 登录页地址：{entry.get('console_url', 'http://127.0.0.1:8770/')}")
    log("      令牌在启动台页面点「令牌」查看，粘贴进去即可")
    log("=" * 62)


def auto_sync(python: Path, cfg: dict[str, Any]) -> None:
    conf = cfg.get("network_sync") or {}
    if not conf.get("enabled", True):
        return
    script = ROOT / str(conf.get("script") or "installer/sync_net.py")
    if not script.is_file():
        warn(f"跳过地址同步：找不到 {script}")
        return
    log("")
    log(f"  → 执行一次网络地址同步：{script.name}")
    try:
        proc = run([str(python), str(script)], timeout=180)
    except (OSError, subprocess.SubprocessError) as exc:
        warn(f"地址同步没跑起来：{exc}")
        return
    for line in (proc.stdout or "").strip().splitlines():
        log("    " + line)
    if proc.returncode != 0:
        warn("地址同步未成功（不影响安装）。机器人配好之后在控制台点一次「保存并同步」即可。")


def _resolve_base(cfg: dict[str, Any]) -> tuple[Path | None, str]:
    """默认用包内 Miniconda 当基座，电脑自带的 Python 只作兜底。

    prefer_bundled=True（默认）：runtime\\miniconda3 已装好就直接用，没装就
    静默装一个 —— 全程只写包内目录。Miniconda 用不了（缺安装包、路径带空格
    中文）才退回 find_base_python 借用本机已有的 3.11，也只是读它。
    """
    want = str(cfg["python"].get("version") or "3.11")
    if cfg["python"].get("prefer_bundled", True):
        base = ensure_miniconda(cfg)
        if base is not None:
            version = py_version(base)
            if version.startswith(want + "."):
                return base, f"包内 Miniconda（{version}）"
            fail(f"包内 Miniconda 的 Python 是 {version or '未知'}，不是 {want}")
            return None, ""
        warn("包内 Miniconda 用不了，退回本机已有的解释器（只读借用，依赖仍装进独立 venv）")

    base, source = find_base_python(cfg)
    if base is None:
        return None, ""
    return base, source


def main() -> int:
    if os.name == "nt":
        os.system("chcp 65001 >nul")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass

    started = time.time()
    cfg = load_config()
    if "--check" in sys.argv:
        # 维护用：只体检安装包完整性，不建环境、不装依赖、不碰机器人
        log("=" * 62)
        log(f" ELF3 语音控制台 安装包自检（v{cfg.get('console_version')}）")
        log(f" 目录：{ROOT}")
        log("=" * 62)
        section(1, 1, "检查安装包完整性")
        return 0 if check_pack(cfg) else 1

    total = 7
    log("=" * 62)
    log(f" ELF3 语音控制台 一键安装（v{cfg.get('console_version')}）")
    log(f" 安装目录：{ROOT}")
    log("=" * 62)
    if " " in str(ROOT) or not str(ROOT).isascii():
        warn("安装目录含空格或中文：已启用短路径兜底，但建议放到 D:\\elf3-voice 这类路径")

    section(1, total, "检查安装包完整性")
    if not check_pack(cfg):
        fail("安装包不完整，换一个完整解压出来的文件夹再试（别在压缩包里直接双击）")
        return 1

    section(2, total, "检查 Python 运行环境")
    base, source = _resolve_base(cfg)
    if base is None:
        fail("没有可用的 CPython 3.11，安装中止")
        log("       三条路任选一条：")
        log("         1) 把整个文件夹挪到 D:\\elf3-voice 这类路径再跑（Miniconda 需要）")
        log("         2) 把 Miniconda3-py311_*.exe 放进 installer\\miniconda\\ 再跑一次")
        log("         3) 装 Anaconda 并建一个名为 robot_dev 的 3.11 环境（兜底借用）")
        return 1
    ok(f"使用 {base}")
    log(f"       来源：{source}")
    if "Miniconda" not in source:
        ok("本机 Python 只是只读借用，依赖装进独立 venv，Anaconda 本身没有任何改动")
    expect = str((cfg.get("python") or {}).get("expect") or "")
    actual = py_version(base)
    if expect and actual != expect:
        warn(f"解释器是 {actual}，开发机是 {expect}（同为 3.11，wheel 通用，可以继续）")

    section(3, total, "准备独立运行环境")
    python = ensure_venv(base, cfg)
    if python is None:
        return 1

    section(4, total, "安装依赖（包内离线优先）")
    if not install_deps(python, cfg):
        fail("依赖没装完。删掉 runtime\\pyenv 后重跑一次，或检查 installer\\packages 是否完整")
        return 1

    section(5, total, "校验依赖能否导入")
    if not verify(python, cfg):
        fail("依赖校验没过，安装中止")
        return 1
    ok("全部依赖可导入，版本与锁文件一致")

    section(6, total, "写入运行环境信息")
    write_runtime(python, cfg, time.time() - started)
    ok(f"runtime\\python.txt → {python}")
    if expect and py_version(python) != expect:
        warn(f"venv 版本 {py_version(python)} 与开发机 {expect} 不同（功能不受影响）")
    ok("启动脚本会自动读它，不用改 run.bat 里的路径")

    section(7, total, "同步电脑网络地址到机器人")
    auto_sync(python, cfg)

    print_entry(cfg)
    log("")
    log("提示：第一次使用请在控制台「机器人链路」里点一次「一键配置机器人」，")
    log("      它会按登录名里的编号写动作话题，并补齐机器人端程序与表情资源。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
