#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""机器人端离线依赖补装。

为什么单独一个脚本：一键配置机器人时，控制台已经用 SFTP 把 `vendor/*.whl`
传到机器人上了，剩下"怎么装"这一步必须**在机器人上、不联网**完成。
放在 agent 旁边而不是拼成一行 shell，一是好读，二是出问题能在机器人上直接跑：

    python3 ~/voice_link/offline_install.py \
        --vendor ~/voice_link/vendor \
        --requirements ~/voice_link/requirements.txt

三条路径，逐级降级：
  1. 已经装好且版本对得上 → 什么都不做；
  2. `python3 -m pip install --no-index --find-links vendor --user`（首选，
     装进 ~/.local，不动系统目录、不需要 root）；
  3. pip 不可用 / 被 PEP 668 拦 / 没有网络源 → 直接把 wheel 当 zip 解到用户
     site-packages（websockets 的 cp310 与 py3-none-any 两种 wheel 都是纯文件，
     解压即可用）。

退出码 0 表示最终 import 成功；1 表示失败（原因打在最后一行 RESULT= 后面）。
"""
from __future__ import annotations

import argparse
import importlib.metadata as metadata
import json
import os
import platform
import site
import subprocess
import sys
import zipfile
from pathlib import Path

# 在**新进程**里验证：刚装好的用户 site-packages 目录如果是启动后才创建的，
# 当前进程的 sys.path 里根本没有它，in-process import 一定失败（实测踩过：
# pip 明明装成功了，脚本却报"装完仍不可用"）。
VERIFY_CODE = (
    "import importlib, json\n"
    "import importlib.metadata as md\n"
    "out = {}\n"
    "for name in %r:\n"
    "    try:\n"
    "        md.version(name)\n"
    "        importlib.import_module(name.replace('-', '_'))\n"
    "        out[name] = md.version(name)\n"
    "    except Exception as exc:\n"
    "        out[name] = 'ERR:' + type(exc).__name__\n"
    "print(json.dumps(out))\n"
)


def verify(pins: list[tuple[str, str]]) -> list[str]:
    """在新进程里逐个 import，返回不合格的条目（空列表=全好）。"""
    names = [n for n, _ in pins]
    try:
        proc = subprocess.run([sys.executable, "-c", VERIFY_CODE % (names,)],
                              capture_output=True, text=True, timeout=180)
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


def norm(name: str) -> str:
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


def installed_version(name: str) -> str:
    try:
        return metadata.version(name)
    except Exception:  # noqa: BLE001
        return ""


def compatible(wheel: Path) -> bool:
    """这个 wheel 能不能装到当前解释器上（只判断最常见的几种命名）。"""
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
    if "manylinux" in name or "linux" in name or "any" in name:
        return True
    return False


def pick_wheels(vendor: Path, pins: list[tuple[str, str]]) -> tuple[list[Path], list[str]]:
    chosen: list[Path] = []
    missing: list[str] = []
    for name, version in pins:
        candidates = [p for p in sorted(vendor.glob("*.whl"))
                      if norm(p.name.split("-")[0]) == norm(name) and version in p.name]
        usable = [p for p in candidates if compatible(p)]
        if usable:
            # py3-none-any 更稳（不受 glibc 版本影响），优先用它
            usable.sort(key=lambda p: 0 if "py3-none-any" in p.name else 1)
            chosen.append(usable[0])
        else:
            missing.append(f"{name}=={version}")
    return chosen, missing


def user_site() -> Path:
    try:
        target = site.getusersitepackages()
        if isinstance(target, str) and target:
            return Path(target)
    except Exception:  # noqa: BLE001
        pass
    return Path.home() / ".local" / "lib" / f"python{sys.version_info[0]}.{sys.version_info[1]}" / "site-packages"


def try_pip(wheels: list[Path], pins: list[tuple[str, str]]) -> tuple[bool, str]:
    cmd = [sys.executable, "-m", "pip", "install", "--no-index",
           "--find-links", str(wheels[0].parent), "--user",
           "--disable-pip-version-check", "--no-input"]
    cmd += [f"{n}=={v}" for n, v in pins]
    for extra in ([], ["--break-system-packages"]):
        try:
            proc = subprocess.run(cmd + extra, capture_output=True, text=True, timeout=300)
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

    # 最终以"新进程能不能 import、版本对不对"为准
    bad = verify(pins)
    if bad:
        print(f"RESULT=fail 装完仍不可用：{'、'.join(bad)}")
        return 1
    print("RESULT=ok " + "、".join(f"{n} {v}" for n, v in pins))
    return 0


if __name__ == "__main__":
    sys.exit(main())
