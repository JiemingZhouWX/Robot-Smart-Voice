#!/usr/bin/env python3
"""安装控制台随机器人配对上传的离线依赖。"""
from __future__ import annotations

import argparse
import json
import os
import platform
import site
import subprocess
import sys
import zipfile
from pathlib import Path

VERIFY_TIMEOUT_SEC = 180
PIP_TIMEOUT_SEC = 300

# 用户 site-packages 可能在补装时才创建，必须用新解释器验证。
VERIFY_CODE = (
    "import importlib, json\n"
    "import importlib.metadata as md\n"
    "out = {}\n"
    "for name in %r:\n"
    "    try:\n"
    "        version = md.version(name)\n"
    "        importlib.import_module(name.replace('-', '_'))\n"
    "        out[name] = version\n"
    "    except Exception as exc:\n"
    "        out[name] = 'ERR:' + type(exc).__name__\n"
    "print(json.dumps(out))\n"
)


def verify(pins: list[tuple[str, str]]) -> list[str]:
    names = [n for n, _ in pins]
    try:
        proc = subprocess.run([sys.executable, "-c", VERIFY_CODE % (names,)],
                              capture_output=True, text=True, timeout=VERIFY_TIMEOUT_SEC)
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"验证进程起不来：{exc}"]
    lines = [line for line in (proc.stdout or "").strip().splitlines() if line.strip()]
    try:
        got = json.loads(lines[-1])
    except (IndexError, ValueError):
        return ["验证脚本没有输出"]
    bad: list[str] = []
    for name, want in pins:
        seen = str(got.get(name, ""))
        if seen.startswith("ERR:") or seen != want:
            bad.append(f"{name}={seen or '缺失'}")
    return bad


def normalized_package_name(name: str) -> str:
    return name.strip().lower().replace("_", "-")


def parse_pins(path: Path) -> list[tuple[str, str]]:
    pins: list[tuple[str, str]] = []
    if not path.is_file():
        return pins
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or "==" not in line:
            continue
        name, version = line.split("==", 1)
        pins.append((name.strip(), version.strip()))
    return pins


def compatible(wheel: Path) -> bool:
    name = wheel.name
    if "py3-none-any" in name or "py2.py3-none-any" in name:
        return True

    tag = f"cp{sys.version_info[0]}{sys.version_info[1]}"
    machine = platform.machine().lower()
    arch = {"x86_64": ("x86_64", "amd64"), "amd64": ("x86_64", "amd64"),
            "aarch64": ("aarch64", "arm64"), "arm64": ("aarch64", "arm64"),
            }.get(machine, (machine,))
    if tag not in name and "abi3" not in name:
        return False
    if not any(a in name for a in arch):
        return False
    return "linux" in name or "any" in name


def pick_wheels(vendor: Path, pins: list[tuple[str, str]]) -> tuple[list[Path], list[str]]:
    chosen: list[Path] = []
    missing: list[str] = []
    for name, version in pins:
        package = normalized_package_name(name)
        usable = [
            wheel for wheel in sorted(vendor.glob("*.whl"))
            if normalized_package_name(wheel.name.split("-", 1)[0]) == package
            and version in wheel.name and compatible(wheel)
        ]
        if usable:
            # py3-none-any 更稳（不受 glibc 版本影响），优先用它
            usable.sort(key=lambda p: "py3-none-any" not in p.name)
            chosen.append(usable[0])
        else:
            missing.append(f"{name}=={version}")
    return chosen, missing


def user_site() -> Path:
    try:
        target = site.getusersitepackages()
        if isinstance(target, str) and target:
            return Path(target)
    except (OSError, ValueError, AttributeError):
        pass
    return Path.home() / ".local" / "lib" / f"python{sys.version_info[0]}.{sys.version_info[1]}" / "site-packages"


def try_pip(wheels: list[Path], pins: list[tuple[str, str]]) -> tuple[bool, str]:
    cmd = [sys.executable, "-m", "pip", "install", "--no-index",
           "--find-links", str(wheels[0].parent), "--user",
           "--disable-pip-version-check", "--no-input"]
    cmd += [f"{n}=={v}" for n, v in pins]
    for extra in ([], ["--break-system-packages"]):
        try:
            proc = subprocess.run(cmd + extra, capture_output=True, text=True,
                                  timeout=PIP_TIMEOUT_SEC)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"pip 跑不起来：{exc}"
        if proc.returncode == 0:
            return True, "pip 离线安装完成"
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        text = tail[-1] if tail else ""
        if extra:
            return False, f"pip 安装失败：{text}"
        if "externally-managed-environment" not in (proc.stderr or "") and "--break-system-packages" not in text:
            # 不是 PEP 668，再换 --break-system-packages 也没意义，直接走解压
            return False, f"pip 安装失败：{text}"
    return False, "pip 安装失败"


def try_unzip(wheels: list[Path]) -> tuple[bool, str]:
    target = user_site()
    try:
        target.mkdir(parents=True, exist_ok=True)
        for wheel in wheels:
            with zipfile.ZipFile(wheel) as zf:
                zf.extractall(target)
    except (OSError, zipfile.BadZipFile) as exc:
        return False, f"解压 wheel 失败：{exc}"
    return True, f"已解压到 {target}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--vendor", required=True, help="离线 wheel 目录")
    parser.add_argument("--requirements", required=True, help="requirements.txt")
    parser.add_argument("--force", action="store_true", help="已装也重装一遍")
    args = parser.parse_args()

    vendor = Path(os.path.expanduser(args.vendor))
    pins = parse_pins(Path(os.path.expanduser(args.requirements)))
    if not pins:
        print("RESULT=fail 依赖清单为空")
        return 1

    print(f"解释器 {sys.version.split()[0]} · Python {sys.executable}")
    print("依赖：" + "、".join(f"{n}=={v}" for n, v in pins))

    if not args.force:
        bad = verify(pins)
        if not bad:
            print("RESULT=ok 已装好，不需要改动")
            return 0

    wheels, missing = pick_wheels(vendor, pins)
    if missing:
        print(f"RESULT=fail 离线包里缺少可用 wheel：{'、'.join(missing)}（目录 {vendor}）")
        return 1

    ok, why = try_pip(wheels, pins)
    print(f"pip：{why}")
    if not ok:
        ok, why = try_unzip(wheels)
        print(f"解压：{why}")

    bad = verify(pins)
    if bad:
        print(f"RESULT=fail 装完仍不可用：{'、'.join(bad)}")
        return 1
    print("RESULT=ok " + "、".join(f"{n} {v}" for n, v in pins))
    return 0


if __name__ == "__main__":
    sys.exit(main())
