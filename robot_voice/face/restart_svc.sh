#!/bin/bash
# 重启常驻服务并检查健康
sudo systemctl restart elf3-face.service
sleep 8
echo "=== active? ==="
systemctl is-active elf3-face.service
echo "=== enabled? ==="
systemctl is-enabled elf3-face.service
echo "=== journal ==="
sudo journalctl -u elf3-face.service -n 15 --no-pager 2>/dev/null | tail -15 || journalctl -u elf3-face.service -n 15 --no-pager | tail -15
