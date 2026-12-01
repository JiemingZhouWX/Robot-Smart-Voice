#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安装 ELF3 的本地 Python 环境、校验离线依赖并同步机器人地址。"""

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
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "installer"
CONFIG_PATH = ROOT / "install_config.json"
RUNTIME = ROOT / "runtime"
APP_PY = ROOT / "voice_console" / "app.py"
sys.path.insert(0, str(APP_PY.parent))

INSTALL_TIMEOUT_SECONDS = 1800
VENV_TIMEOUT_SECONDS = 900
VERIFY_TIMEOUT_SECONDS = 180

DEFAULTS: dict[str, Any] = {
    "package": "elf3-voice-console-v1.0",
    "console_version": "1.0",
    "python": {"version": "3.11", "expect": "3.11.18", "venv": "runtime/pyenv",
               "prefer_bundled": True},
    "conda": {
        "roots": [
            "%USERPROFILE%/anaconda3",
            "%LOCALAPPDATA%/anaconda3",
            "%ProgramData%/anaconda3",
            "%USERPROFILE%/miniconda3",
            "%LOCALAPPDATA%/miniconda3",
        ],
        "auto_create_env": True,
        "prefix": "runtime/conda-base",
        "version": "26.9.4",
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
        "sherpa_onnx", "sentencepiece", "pypinyin", "paramiko", "httpx", "pymupdf", "docx",
    ],
}


def log(text: str = "") -> None:
    print(text, flush=True)


def section(index: int, total: int, title: str) -> None:
    log(f"[{index}/{total}] {title}")


def warn(text: str) -> None:
    log(f"[提示] {text}")


def fail(text: str) -> None:
    log(f"[错误] {text}")


def app_version() -> str:
    try:
        head = APP_PY.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    match = re.search(r'^CONSOLE_VERSION\s*=\s*"([0-9][^"]*)"', head, re.MULTILINE)
    return match.group(1) if match else ""


def _merge_install_config(base: dict, patch: dict) -> dict:
    out = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge_install_config(out[key], value)
        else:
            out[key] = value
    return out


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.is_file():
        return dict(DEFAULTS)
    try:
        stored = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        warn(f"无法读取 install_config.json，使用默认配置。原因：{exc}")
        return dict(DEFAULTS)
    return _merge_install_config(DEFAULTS, stored if isinstance(stored, dict) else {})


def run(cmd: list[str], timeout: float = VENV_TIMEOUT_SECONDS) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return subprocess.run(
        cmd, cwd=str(ROOT), timeout=timeout, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )


def _show_process_error(proc: subprocess.CompletedProcess) -> None:
    lines = [line.strip() for line in (proc.stdout or "").splitlines()
             if line.strip() and not line.lstrip().startswith("[notice]")]
    errors = [line for line in lines
              if re.search(r"error\b|failed|exception|fatal|denied|not found|错误|失败|拒绝", line, re.I)]
    for detail in list(dict.fromkeys(errors))[-2:] or lines[-1:]:
        log(f"  {detail}")


def py_version(python: Path) -> str:
    try:
        proc = run([str(python), "-c",
                    "import sys;print('%d.%d.%d' % sys.version_info[:3])"], 30)
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip().rpartition("\n")[2].strip()


def expand(path: str) -> Path:
    """启动台与安装器的工作目录不同，写入解释器指针时必须使用绝对路径。"""
    p = Path(os.path.expandvars(os.path.expanduser(str(path))))
    return p if p.is_absolute() else (ROOT / p).resolve()


def miniconda_target_ok(path: Path) -> bool:
    """Miniconda 的 /D= 不支持空格和非 ASCII 字符，8.3 短路径同样不可用。"""
    text = str(path)
    return " " not in text and text.isascii()


WHEEL_RE = re.compile(r"^(?P<name>[^-]+)-(?P<version>[^-]+)-")


def wheel_name(filename: str) -> tuple[str, str]:
    matched = WHEEL_RE.match(filename)
    if not matched:
        return "", ""
    return _wheel_project_name(matched.group("name")), matched.group("version")


def read_lock(path: Path) -> list[tuple[str, str]]:
    if not path.is_file():
        return []
    pins: list[tuple[str, str]] = []
    for raw in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line and "==" in line:
            name, version = line.split("==", 1)
            pins.append((name.strip(), version.strip()))
    return pins


def _wheel_project_name(name: str) -> str:
    return name.lower().replace("-", "_")


def ascii_requirements(req: Path) -> Path:
    """去除 UTF-8 注释，兼容按系统代码页读取锁文件的 Windows pip。"""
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
    good = True
    exe = ROOT / "voice_console" / "tools"
    for name, why in (("caddy.exe", "局域网加密连接"), ("cloudflared.exe", "公网模式")):
        path = exe / name
        if not path.is_file():
            if name == "caddy.exe":
                fail(f"缺少{why}组件 voice_console/tools/{name}。")
                good = False
            else:
                warn(f"缺少可选组件 voice_console/tools/{name}，{why}不可用。")

    if not (ROOT / "voice_console" / "data" / "caddy" / "Caddyfile").is_file():
        fail("缺少局域网 TLS 配置 voice_console/data/caddy/Caddyfile。")
        good = False

    for folder, page, files in (
        ("static", "控制台", ("index.html", "app.js", "style.css")),
        ("launcher", "启动台", ("index.html", "launcher.js", "launcher.css")),
    ):
        for name in files:
            if not (APP_PY.parent / folder / name).is_file():
                fail(f"缺少{page}页面文件 voice_console/{folder}/{name}。")
                good = False
    return good


def _check_models() -> bool:
    try:
        from kws_assets import DECODER, ENCODER, JOINER, MODEL_DIR, TRIGGER_WAV
    except (ImportError, SyntaxError, OSError) as exc:
        fail(f"无法加载 voice_console/kws_assets.py（唤醒词资源清单）：{exc}")
        return False
    models = [MODEL_DIR / name for name in (ENCODER, DECODER, JOINER)]
    tokens = MODEL_DIR / "tokens.txt"
    trigger = TRIGGER_WAV
    missing = [path.name for path in (*models, tokens) if not path.is_file()]
    if missing:
        fail(f"唤醒词模型目录 {MODEL_DIR} 缺少文件：{'、'.join(missing)}")
        return False
    if not trigger.is_file():
        fail(f"缺少豆包语音合成的启动音频 {trigger.relative_to(ROOT).as_posix()}。")
        return False
    return True


def _check_robot_payload(cfg: dict[str, Any]) -> bool:
    sh_files = sorted((ROOT / "robot_voice").glob("*.sh")) + \
        sorted((ROOT / "robot_voice" / "face").glob("*.sh"))
    crlf = [p.relative_to(ROOT).as_posix() for p in sh_files if b"\r\n" in p.read_bytes()]
    if crlf:
        fail("以下机器人脚本使用 CRLF 换行，请转换为 LF：" + "、".join(crlf))
        return False

    robot_cfg = cfg.get("robot") or {}
    vendor = expand(str(robot_cfg.get("vendor_packages") or "robot_voice/vendor"))
    robot_req = expand(str(robot_cfg.get("requirements") or "robot_voice/requirements.txt"))
    wheels = sorted(vendor.glob("*.whl")) if vendor.is_dir() else []
    pins = read_lock(robot_req)
    have = {wheel_name(p.name) for p in wheels}
    missing = [f"{name}=={version}" for name, version in pins
               if (_wheel_project_name(name), version) not in have]
    if missing:
        fail(f"机器人离线依赖目录 {vendor} 缺少安装包：" + "、".join(missing))
        return False
    if not pins:
        fail(f"机器人端依赖清单缺失或为空：{robot_req}")
        return False

    face = ROOT / "robot_voice" / "face"
    if not (face / "expression_map.json").is_file() or not (face / "face_bridge.py").is_file():
        warn("robot_voice/face 缺少表情配置或程序，机器人将跳过表情服务安装。")
    return True


def _miniconda_installer(cfg: dict[str, Any]) -> Path | None:
    declared = expand(str((cfg.get("miniconda") or {}).get("installer") or ""))
    if declared.is_file():
        return declared
    folder = INSTALLER / "miniconda"
    return next(iter(sorted(folder.glob("Miniconda3-*.exe"))), None)


def check_pack(cfg: dict[str, Any], *, report: bool = False) -> bool:
    good = True

    if not APP_PY.is_file():
        fail("缺少控制台入口 voice_console/app.py，请重新解压完整安装包。")
        return False
    ver = app_version()
    declared = str(cfg.get("console_version") or "")
    if not ver or ver != declared:
        fail(f"控制台版本与安装包不符：app.py={ver or '未标明'}，install_config.json={declared or '未标明'}")
        good = False

    good = _check_assets() and good
    good = _check_models() and good
    good = _check_robot_payload(cfg) and good

    pkgs = expand(cfg.get("packages") or "installer/packages")
    req = expand(cfg.get("requirements") or "installer/requirements.lock.txt")
    wheels = {p.name for p in pkgs.glob("*.whl")} if pkgs.is_dir() else set()

    pins = read_lock(req)
    if not pins:
        fail(f"电脑端依赖锁文件缺失或为空：{req}")
        good = False
    have: dict[str, set[str]] = {}
    for wheel in wheels:
        name, version = wheel_name(wheel)
        if name:
            have.setdefault(name, set()).add(version)
    missing = [f"{n}=={v}" for n, v in pins if _wheel_project_name(n) not in have]
    wrong = [f"{n}（要求 {v}，实际 {'、'.join(sorted(versions))}）"
             for n, v in pins if (versions := have.get(_wheel_project_name(n))) and v not in versions]
    if missing:
        good = False
        fail(f"电脑端离线依赖缺失，请在 {pkgs} 补齐：" + "、".join(sorted(missing)))
    if wrong:
        good = False
        fail(f"请按 {req.name} 更换版本不符的离线包：" + "、".join(wrong))

    mc = _miniconda_installer(cfg)
    if mc is None:
        if detect_conda_roots(cfg):
            warn("未找到随包 Miniconda，安装时将查找本机 Python 3.11。")
        else:
            warn("未找到随包 Miniconda，也没发现本机 Python 3.11；继续安装会在准备解释器时"
                 "失败，可把官方安装包放进 installer/miniconda 目录。")
    if report and good:
        log(f"已核对控制台版本 {ver}、页面文件及唤醒词资源。")
        log(f"已核对 {len(pins)} 项电脑端依赖的离线包及版本、机器人端离线依赖和脚本换行。")
        if mc is not None:
            log(f"内置解释器安装包：{mc.name}")
    return good


def _conda_root_from(candidate: Path) -> Path | None:
    """从 conda.exe / conda.bat 的位置向上回溯出 conda 根目录。"""
    try:
        current = candidate.parent if candidate.is_file() else candidate
    except OSError:
        return None
    for _ in range(4):
        if _conda_cmd(current) is not None:
            return current
        if current.parent == current:
            break
        current = current.parent
    return None


def _registry_conda_roots() -> list[Path]:
    """Anaconda/Miniconda 安装时默认不写 PATH，但会在注册表登记 InstallPath。"""
    if os.name != "nt":
        return []
    try:
        import winreg
    except ImportError:
        return []
    found: list[Path] = []
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            base = winreg.OpenKey(hive, r"Software\Python\ContinuumAnalytics")
        except OSError:
            continue
        for index in range(32):
            try:
                name = winreg.EnumKey(base, index)
            except OSError:
                break
            try:
                with winreg.OpenKey(base, name) as key:
                    value, _ = winreg.QueryValueEx(key, "InstallPath")
            except OSError:
                continue
            path = Path(str(value).strip().strip('"'))
            if path.is_dir() and path not in found and _conda_cmd(path) is not None:
                found.append(path)
    return found


def _path_conda_roots() -> list[Path]:
    """conda 常被装在非默认盘（如 D:\\anaconda3），固定几个目录不可能覆盖，按 PATH、环境变量、注册表反查。"""
    found: list[Path] = []
    hints = [os.environ.get("CONDA_EXE", "").strip(),
             os.environ.get("CONDA_PREFIX", "").strip()]
    hints += [shutil.which(name) or "" for name in ("conda", "conda.exe", "conda.bat")]
    for hint in hints:
        if not hint:
            continue
        root = _conda_root_from(Path(hint))
        if root is not None and root not in found:
            found.append(root)
    for root in _registry_conda_roots():
        if root not in found:
            found.append(root)
    return found


def detect_conda_roots(cfg: dict[str, Any]) -> list[Path]:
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
    for path in _path_conda_roots():
        if path not in found:
            found.append(path)
    for extra in (cfg["miniconda"].get("target") or "runtime/miniconda3",
                  cfg["conda"].get("prefix") or "runtime/conda-base"):
        path = expand(extra)
        if (path / "python.exe").is_file() and path not in found:
            found.append(path)

    want = str(cfg["python"].get("version") or "3.11")
    for candidate in (sys.executable, shutil.which("python")):
        if not candidate:
            continue
        python = Path(candidate)
        if python.is_file() and py_version(python).startswith(want + "."):
            parent = python.parent
            if parent not in found:
                found.append(parent)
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
    """前缀环境建在项目内，避免在用户的 conda 环境列表中创建命名环境。"""
    if not cfg["conda"].get("auto_create_env", True):
        return None
    cmd = _conda_cmd(root)
    if cmd is None:
        return None
    prefix = expand(cfg["conda"].get("prefix") or "runtime/conda-base")
    python = prefix / "python.exe"
    if python.is_file():
        return python if py_version(python).startswith(version + ".") else None

    log(f"  通过本机 conda 联网创建 Python {version} 环境：{prefix}")
    try:
        proc = run(cmd + ["create", "-p", str(prefix), f"python={version}", "-y"], timeout=INSTALL_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        warn(f"conda create 失败：{exc}")
        return None
    if proc.returncode != 0 or not python.is_file():
        warn(f"conda 未能创建 {prefix}（退出码 {proc.returncode}）。")
        _show_process_error(proc)
        shutil.rmtree(prefix, ignore_errors=True)
        return None
    return python


def find_base_python(cfg: dict[str, Any]) -> tuple[Path | None, str]:
    """包内解释器不可用时，查找与离线 wheel 同一 Python 主次版本的环境。"""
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
    for root in roots:
        candidate = root / "python.exe"      # conda base、包内 Miniconda 或本机 Python
        if candidate.is_file():
            ver = py_version(candidate)
            if ver.startswith(want + "."):
                return candidate, f"已有 Python 环境（{ver}）"

    for candidate in (Path(sys.executable), shutil.which("python")):
        if candidate:
            python = Path(candidate)
            ver = py_version(python)
            if ver.startswith(want + "."):
                return python, f"本机 Python（{ver}）"

    for root in roots:
        created = conda_create_env(cfg, root, want)
        if created is not None:
            return created, f"现有 conda 新建的前缀环境（{py_version(created)}）"
    return None, ""


def ensure_miniconda(cfg: dict[str, Any]) -> Path | None:
    target = expand(cfg["miniconda"].get("target") or "runtime/miniconda3")
    python = target / "python.exe"
    if python.is_file():
        return python

    installer = _miniconda_installer(cfg)
    if installer is None:
        warn("installer/miniconda 缺少安装程序，将查找本机 Python。")
        return None

    if not miniconda_target_ok(target):
        warn(f"Miniconda 安装路径含空格或非 ASCII 字符，转用本机 Python：{target}")
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir(parents=True, exist_ok=True)
    try:
        proc = run([str(installer), "/InstallationType=JustMe", "/RegisterPython=0",
                    "/AddToPath=0", "/NoRegistry=1", "/NoShortcuts=1", "/S", f"/D={target}"], timeout=INSTALL_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        warn(f"Miniconda 安装失败，将查找本机 Python。原因：{exc}")
        return None
    if not python.is_file():
        warn(f"Miniconda 未生成 {python}（退出码 {proc.returncode}），将查找本机 Python。")
        _show_process_error(proc)
        return None
    return python


def ensure_venv(base: Path, cfg: dict[str, Any]) -> Path | None:
    venv_dir = expand(cfg["python"].get("venv") or "runtime/pyenv")
    want = str(cfg["python"].get("version") or "3.11")
    python = venv_dir / "Scripts" / "python.exe"

    backup: Path | None = None
    if python.is_file():
        ver = py_version(python)
        if ver.startswith(want + "."):
            return python
        warn(f"现有环境的 Python 版本为 {ver or '未知'}，将按 {want} 重建。")
        # venv 的启动脚本保存绝对路径。新环境要建在原位，旧环境暂存到本次专用目录。
        backup = venv_dir.with_name(f"{venv_dir.name}.old-{uuid4().hex}")
        try:
            venv_dir.rename(backup)
        except OSError as exc:
            fail(f"无法暂存旧环境（{exc}），请关闭占用该环境的进程后重试")
            return None

    created_dir = False
    try:
        if backup is not None or not venv_dir.exists():
            venv_dir.mkdir(parents=True)
            created_dir = True
        proc = run([str(base), "-m", "venv", "--copies", str(venv_dir)], timeout=VENV_TIMEOUT_SECONDS)
        if proc.returncode == 0 and python.is_file():
            if backup is not None:
                shutil.rmtree(backup, ignore_errors=True)
                if backup.exists():
                    warn(f"旧环境仍被占用：{backup}")
            return python
        fail(f"venv 未完整创建（返回码 {proc.returncode}，解释器 {python}）")
        _show_process_error(proc)
    except (OSError, subprocess.SubprocessError) as exc:
        fail(f"创建 venv 失败：{exc}")

    if created_dir and venv_dir.exists():
        try:
            shutil.rmtree(venv_dir)
        except OSError as exc:
            warn(f"未能清理本次创建的不完整环境 {venv_dir}：{exc}")
    if backup is not None:
        try:
            backup.rename(venv_dir)
        except OSError as exc:
            warn(f"旧环境已保留在 {backup}，无法还原到 {venv_dir}：{exc}")
    return None



def install_deps(python: Path, cfg: dict[str, Any]) -> bool:
    packages = expand(cfg.get("packages") or "installer/packages")
    req = expand(cfg.get("requirements") or "installer/requirements.lock.txt")
    if not req.is_file():
        fail(f"缺少依赖清单 {req}。")
        return False
    # pip 按系统本地编码读 -r 文件，中文 Windows 上会解不开 UTF-8 注释
    try:
        pip_req = ascii_requirements(req)
    except (OSError, ValueError) as exc:
        warn(f"无法生成 ASCII 依赖清单，将使用原文件。原因：{exc}")
        pip_req = req
    wheels = sorted(packages.glob("*.whl")) if packages.is_dir() else []
    if wheels:
        proc = run([str(python), "-m", "pip", "install", "--no-index",
                    "--find-links", str(packages), "-r", str(pip_req),
                    "--disable-pip-version-check", "--no-input"], timeout=INSTALL_TIMEOUT_SECONDS)
        if proc.returncode == 0:
            return True
        if cfg.get("allow_online_fallback"):
            warn(f"pip 离线安装失败（退出码 {proc.returncode}）。")
        else:
            fail(f"pip 离线安装失败（退出码 {proc.returncode}）。请检查离线依赖目录 {packages}。")
        _show_process_error(proc)
        if not cfg.get("allow_online_fallback"):
            return False

    if not cfg.get("allow_online_fallback"):
        fail("离线依赖目录中没有安装包，且已禁用在线安装。请补齐离线包。")
        return False

    index = str(cfg.get("pip_index") or "https://pypi.tuna.tsinghua.edu.cn/simple")
    warn(f"改用在线依赖源 {index}")
    proc = run([str(python), "-m", "pip", "install", "-r", str(pip_req), "-i", index,
                "--disable-pip-version-check", "--no-input"], timeout=INSTALL_TIMEOUT_SECONDS)
    if proc.returncode != 0:
        fail(f"pip 在线安装失败（退出码 {proc.returncode}）。")
        _show_process_error(proc)
        return False
    return True


def installed_versions(python: Path, names: list[str]) -> dict[str, str]:
    code = (
        "import json, importlib.metadata as md\n"
        "out = {}\n"
        "for name in %r:\n"
        "    try:\n"
        "        out[name] = md.version(name)\n"
        "    except md.PackageNotFoundError:\n"
        "        out[name] = ''\n"
        "print(json.dumps(out))\n" % (names,)
    )
    proc = run([str(python), "-c", code], timeout=VERIFY_TIMEOUT_SECONDS)
    line = (proc.stdout or "").strip().splitlines()[-1:] or [""]
    try:
        data = json.loads(line[0])
    except json.JSONDecodeError:
        return {}
    return {k: str(v) for k, v in data.items()}


def verify(python: Path, cfg: dict[str, Any]) -> bool:
    """从目标解释器检查动态库能否载入，再与锁文件逐条核对。"""
    modules = cfg.get("verify_modules") or DEFAULTS["verify_modules"]
    code = (
        "import importlib, sys\n"
        "failed = False\n"
        f"for module in {list(modules)!r}:\n"
        "    try:\n"
        "        importlib.import_module(module)\n"
        "    except Exception as exc:\n"
        "        details = str(exc).strip().splitlines()\n"
        "        reason = details[-1] if details else type(exc).__name__\n"
        "        print(f'{module}: {reason}')\n"
        "        failed = True\n"
        "sys.exit(int(failed))\n"
    )
    proc = run([str(python), "-c", code], timeout=VERIFY_TIMEOUT_SECONDS)
    if proc.returncode != 0:
        failures = [line for line in (proc.stdout or "").splitlines() if line.partition(":")[0] in modules]
        if failures:
            names = "、".join(line.partition(":")[0] for line in failures)
            fail(f"Python 模块导入失败（退出码 {proc.returncode}）：{names}")
            for line in failures[:2]:
                log(f"  {line}")
        else:
            fail(f"Python 模块检查进程异常退出（退出码 {proc.returncode}）。")
            _show_process_error(proc)
        return False

    pins = read_lock(expand(cfg.get("requirements") or "installer/requirements.lock.txt"))
    if not pins:
        return True
    actual = installed_versions(python, [name for name, _ in pins])
    drift = [(name, want, actual.get(name, "")) for name, want in pins
             if actual.get(name, "") != want]
    if not drift:
        return True
    for name, want, got in drift:
        fail(f"{name} 要求 {want}，实际为 {got or '未安装'}。")
    return False


def _lock_digest(cfg: dict[str, Any]) -> str:
    req = expand(cfg.get("requirements") or "installer/requirements.lock.txt")
    try:
        return hashlib.md5(req.read_bytes()).hexdigest()
    except OSError:
        return ""


def write_runtime(python: Path, cfg: dict[str, Any], elapsed: float) -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    venv = python.parent.parent
    if venv.is_relative_to(ROOT):
        venv = venv.relative_to(ROOT)
    (RUNTIME / "venv-path.txt").write_text(str(venv), encoding="utf-8")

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
    log(f"安装完成。双击「{bat}」打开启动台。")


def auto_sync(python: Path, cfg: dict[str, Any]) -> None:
    conf = cfg.get("network_sync") or {}
    if not conf.get("enabled", True):
        return
    script = ROOT / str(conf.get("script") or "installer/sync_net.py")
    if not script.is_file():
        warn(f"跳过机器人地址同步，缺少脚本 {script}。")
        return
    try:
        proc = run([str(python), str(script)], timeout=VERIFY_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        warn(f"无法执行机器人地址同步：{exc}")
        return
    message = (proc.stdout or "").strip()
    if message:
        log(message)
    if proc.returncode != 0:
        warn(f"机器人地址同步脚本退出（退出码 {proc.returncode}）。请在控制台选择「保存并同步」重试。")


def _resolve_base(cfg: dict[str, Any]) -> tuple[Path | None, str]:
    want = str(cfg["python"].get("version") or "3.11")
    if cfg["python"].get("prefer_bundled", True):
        base = ensure_miniconda(cfg)
        if base is not None:
            version = py_version(base)
            if version.startswith(want + "."):
                return base, f"包内 Miniconda（{version}）"
            fail(f"内置 Miniconda 的 Python 版本为 {version or '未知'}，要求 {want}。")
            return None, ""

    return find_base_python(cfg)


def main() -> int:
    if os.name == "nt":
        os.system("chcp 65001 >nul")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, OSError, ValueError):
        pass

    started = time.time()
    cfg = load_config()
    version = cfg.get("console_version")
    if "--check" in sys.argv:
        log(f"ELF3 语音控制台 {version} 安装包自检")
        return 0 if check_pack(cfg, report=True) else 1

    total = 7
    section(1, total, f"检查 ELF3 语音控制台 {version} 安装包")
    if not check_pack(cfg):
        return 1

    want = str(cfg["python"].get("version") or "3.11")
    section(2, total, f"准备 Python {want} 解释器")
    base, _ = _resolve_base(cfg)
    if base is None:
        fail(f"没有可用的 Python {want}。三条任选一条：装入 Python {want}（或把官方 Miniconda "
             f"放进 installer/miniconda）、将 ELF3_PYTHON 设置为本机 Python {want} 的完整路径，"
             f"或把安装包解压到纯英文无空格路径后重试。")
        return 1
    expect = str((cfg.get("python") or {}).get("expect") or "")
    actual = py_version(base)
    if expect and actual != expect:
        warn(f"使用 Python {actual or '未知'}，参考版本为 {expect}。")

    section(3, total, "准备独立运行环境")
    python = ensure_venv(base, cfg)
    if python is None:
        return 1

    section(4, total, "安装运行依赖（优先使用离线包）")
    try:
        installed = install_deps(python, cfg)
    except (OSError, subprocess.SubprocessError) as exc:
        fail(f"依赖安装进程未完成：{exc}")
        return 1
    if not installed:
        return 1

    section(5, total, "校验模块导入和依赖版本")
    try:
        verified = verify(python, cfg)
    except (OSError, subprocess.SubprocessError) as exc:
        fail(f"无法校验运行环境：{exc}")
        return 1
    if not verified:
        return 1

    section(6, total, "写入运行环境信息")
    try:
        write_runtime(python, cfg, time.time() - started)
    except (OSError, subprocess.SubprocessError) as exc:
        fail(f"无法写入运行环境信息：{exc}")
        return 1
    if expect:
        venv_version = py_version(python)
        if venv_version != expect and venv_version != actual:
            warn(f"独立环境使用 Python {venv_version or '未知'}，参考版本为 {expect}。")

    section(7, total, "同步机器人连接地址" if (cfg.get("network_sync") or {}).get("enabled", True)
            else "已按配置跳过机器人地址同步")
    auto_sync(python, cfg)
    print_entry(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
