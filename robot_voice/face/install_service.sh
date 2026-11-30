#!/bin/bash
# 安装并启动表情桥接系统服务（开机自启 / 崩溃自动重启）
# 用法：sudo bash install_service.sh   （或先用 sudo -v 缓存凭证）
set -e
FACE_HOME="${FACE_HOME:-$HOME/elf3_face}"
sudo cp "$FACE_HOME/elf3-face.service" /etc/systemd/system/elf3-face.service
sudo systemctl daemon-reload
sudo systemctl enable elf3-face.service 2>&1 | tail -2
sudo systemctl restart elf3-face.service
sleep 8
echo "=== status ==="
systemctl is-active elf3-face.service
echo "=== enabled ==="
systemctl is-enabled elf3-face.service
echo "=== journal tail ==="
sudo journalctl -u elf3-face.service -n 20 --no-pager 2>/dev/null || journalctl -u elf3-face.service -n 20 --no-pager
