#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat >&2 <<'TXT'
ELF3 机器人端语音代理 1.0
用法: ./install.sh <ws地址> [token] [--ip <电脑局域网地址>] [--gateway <动作话题>] [--sudo-stdin]
示例: ./install.sh "ws://<电脑IPv4>:8770/robot"
      ./install.sh wss://elf3-console.local:8443/robot --ip "<电脑IPv4>" --sudo-stdin
TXT
}

die() { echo "错误：$*" >&2; exit 2; }

SERVER=""
TOKEN=""
LAN_IP=""
GATEWAY=""
SUDO_STDIN=0
SUDO_PW=""

while [ $# -gt 0 ]; do
  case "$1" in
    --ip)
      [ $# -ge 2 ] || die "--ip 后面要跟电脑的局域网 IPv4 地址"
      LAN_IP="$2"
      shift 2
      ;;
    --token)
      [ $# -ge 2 ] || die "--token 后面要跟令牌"
      TOKEN="$2"
      shift 2
      ;;
    --gateway)
      [ $# -ge 2 ] || die "--gateway 后面要跟动作话题（/robot_elf3_<编号>_gateway/control/intent）"
      GATEWAY="$2"
      shift 2
      ;;
    --sudo-stdin)
      SUDO_STDIN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --*)
      die "不认识的参数 $1（只支持 --ip / --token / --gateway / --sudo-stdin）"
      ;;
    *)
      if [ -z "$SERVER" ]; then
        SERVER="$1"
      elif [ -z "$TOKEN" ]; then
        TOKEN="$1"
      else
        die "多余的参数 $1"
      fi
      shift
      ;;
  esac
done

if [ -z "$SERVER" ]; then
  usage
  exit 2
fi

if [ -n "$LAN_IP" ] && ! printf '%s' "$LAN_IP" | grep -Eq '^[0-9]{1,3}(\.[0-9]{1,3}){3}$'; then
  die "--ip 不是合法的 IPv4 地址：$LAN_IP"
fi

if [ -n "$GATEWAY" ] && ! printf '%s' "$GATEWAY" | grep -Eq '^/robot_[A-Za-z0-9_]+_gateway/control/intent$'; then
  die "--gateway 不是合法的动作话题：$GATEWAY"
fi

DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
UNIT_DIR="$HOME/.config/systemd/user"
HOSTS="${ELF3_HOSTS_FILE:-/etc/hosts}"

# systemd 必须使用已安装 websockets 的同一解释器。
PYTHON_BIN="${ELF3_PYTHON:-$(command -v python3 || true)}"
[ -n "$PYTHON_BIN" ] || PYTHON_BIN="/usr/bin/python3"
if ! "$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info[:2] >= (3, 10) else 1)' 2>/dev/null; then
  echo "错误：$PYTHON_BIN 不可用或版本太旧（需要 Python 3.10 以上：websockets 16.1.1 要求 >=3.10）。" >&2
  exit 4
fi
if ! "$PYTHON_BIN" -c 'import websockets' 2>/dev/null; then
  echo "错误：$PYTHON_BIN 里没有 websockets，语音代理起不来。" >&2
  echo "      控制台「一键配置机器人」会带离线 wheel 自动补装；手动装：" >&2
  echo "      $PYTHON_BIN -m pip install --user --no-index -f \"$DIR/vendor\" websockets" >&2
  exit 5
fi
echo "解释器：$PYTHON_BIN（$("$PYTHON_BIN" -c 'import sys;print(sys.version.split()[0])')）"

# --ip 只由局域网模式传入。公网隧道使用机器人系统信任库。
CONSOLE_HOST="elf3-console.local"
CA_LINE=""
LAN_CA="${ELF3_LAN_CA:-$DIR/root.crt}"
if [[ "$SERVER" == wss://* ]]; then
  authority="${SERVER#wss://}"
  authority="${authority%%/*}"
  CONSOLE_HOST="${authority%%:*}"
  if [ -n "$LAN_IP" ]; then
    [[ "$CONSOLE_HOST" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]] || die "加密地址缺少有效的证书主机名"
    [ -s "$LAN_CA" ] || die "机器人缺少控制台根证书，请重新执行一键接入或一键配置"
    CA_LINE="Environment=SSL_CERT_FILE=$DIR/root.crt
Environment=no_proxy=$CONSOLE_HOST"
  elif [ "${ELF3_PUBLIC_WSS:-0}" != "1" ] && [ -s "$DIR/root.crt" ]; then
    # 现场用 DNS 和已有私有根证书的手动安装，不要求传 --ip。
    CA_LINE="Environment=SSL_CERT_FILE=$DIR/root.crt"
  fi
fi

# 在改 hosts 和覆盖旧 CA 前验证新电脑；握手用新 IP，主机名校验仍对应证书 SAN。
if [ -n "$LAN_IP" ] && [[ "$SERVER" == wss://* ]]; then
  "$PYTHON_BIN" - "$SERVER" "$LAN_CA" "$LAN_IP" <<'PY'
import ipaddress
import socket
import ssl
import sys
from urllib.parse import urlsplit

try:
    url = urlsplit(sys.argv[1])
    host = url.hostname
    port = url.port or 443
    pc_ip = str(ipaddress.IPv4Address(sys.argv[3]))
    trust = ssl.create_default_context(cafile=sys.argv[2])
    with socket.create_connection((pc_ip, port), timeout=5) as sock:
        with trust.wrap_socket(sock, server_hostname=host):
            pass
except (ValueError, OSError) as exc:
    sys.exit(f"局域网 TLS 验证失败：{exc}。请检查电脑端加密服务、监听端口和防火墙。")
PY
fi

# 配对器通过 SSH 通道传入 sudo 密码。
if [ "$SUDO_STDIN" = "1" ]; then
  IFS= read -r SUDO_PW || true
fi

SUDO_MODE="none"
if sudo -n true 2>/dev/null; then
  SUDO_MODE="ok"
elif [ -n "$SUDO_PW" ]; then
  if printf '%s\n' "$SUDO_PW" | sudo -S -p '' true 2>/dev/null; then
    SUDO_MODE="pw"
  else
    SUDO_MODE="bad"
  fi
fi

as_root() {
  if [ "$SUDO_MODE" = "ok" ]; then
    sudo "$@"
  else
    printf '%s\n' "$SUDO_PW" | sudo -S -p '' "$@"
  fi
}

# 多台控制台可能同时通过 SSH 配置同一台机器人；持锁直到这次服务重启结束。
exec 9<"$DIR"
flock -w 15 9 || die "机器人正由另一台电脑配置，未能取得语音服务安装锁"

resolve_console_ipv4() {
  getent ahostsv4 "$CONSOLE_HOST" 2>/dev/null | awk 'NR == 1 { ip = $1 } END { print ip }'
}

# 已经解析正确的机器可以在无 sudo 权限时完成配对。
NEED_HOSTS=1
if [ -n "$LAN_IP" ]; then
  NOW_IP="$(resolve_console_ipv4 || true)"
  if [ "$NOW_IP" = "$LAN_IP" ]; then
    NEED_HOSTS=0
    echo "主机名已正确解析：$CONSOLE_HOST → $LAN_IP（不改 /etc/hosts）"
  fi
fi

if [ -n "$LAN_IP" ] && [ "$NEED_HOSTS" = "1" ]; then
  if [ "$SUDO_MODE" = "none" ] || [ "$SUDO_MODE" = "bad" ]; then
    if [ "$SUDO_MODE" = "bad" ]; then
      echo "错误：更新 /etc/hosts 需要 root，拿到的 sudo 密码不对。" >&2
    else
      echo "错误：更新 /etc/hosts 需要 root，当前用户没有免密 sudo。" >&2
    fi
    echo "      不改这一行的话，机器人连不上 wss://$CONSOLE_HOST（主机名解析不到）。" >&2
    cat >&2 <<HINT
      请手动执行下面两条，然后重跑：
        sudo sed -i '/^# elf3-voice BEGIN\$/,/^# elf3-voice END\$/d' /etc/hosts
        printf '%s\n' '# elf3-voice BEGIN' '$LAN_IP $CONSOLE_HOST' '# elf3-voice END' | sudo tee -a /etc/hosts >/dev/null
HINT
    exit 3
  fi

  TMP="$(mktemp)"
  ORIGINAL_HOSTS="$(mktemp)"
  trap 'rm -f "$TMP" "$ORIGINAL_HOSTS"' EXIT
  cp "$HOSTS" "$ORIGINAL_HOSTS"
  awk '
    /^# elf3-voice BEGIN$/ { skip = 1; next }
    /^# elf3-voice END$/   { skip = 0; next }
    !skip                  { print }
  ' "$ORIGINAL_HOSTS" > "$TMP"
  {
    echo "# elf3-voice BEGIN"
    echo "$LAN_IP $CONSOLE_HOST"
    echo "# elf3-voice END"
  } >> "$TMP"
  # 容器的 /etc/hosts 可能是绑定挂载，复制时保留原 inode。
  as_root cp "$TMP" "$HOSTS"
  as_root chmod 0644 "$HOSTS"
  if [[ "$SERVER" == wss://* ]] && [ "$(resolve_console_ipv4 || true)" != "$LAN_IP" ]; then
    as_root cp "$ORIGINAL_HOSTS" "$HOSTS"
    die "$CONSOLE_HOST 未解析到电脑地址 $LAN_IP，已恢复原 hosts；请检查同名记录"
  fi
  rm -f "$TMP" "$ORIGINAL_HOSTS"
  trap - EXIT
fi

if [ -n "$LAN_IP" ] && [[ "$SERVER" == wss://* ]]; then
  if [ "$LAN_CA" != "$DIR/root.crt" ]; then
    mv -f -- "$LAN_CA" "$DIR/root.crt"
  fi
  if [ -n "${ELF3_LAN_TOKEN:-}" ]; then
    mv -f -- "$ELF3_LAN_TOKEN" "$DIR/token"
  fi
fi

mkdir -p "$UNIT_DIR"

# 未指定话题时由代理在运行时探测网关。
GW_LINE=""
if [ -n "$GATEWAY" ]; then
  GW_LINE="Environment=VOICE_ROS_GATEWAY=$GATEWAY"
fi

cat > "$UNIT_DIR/voice-agent.service" <<UNIT
[Unit]
Description=ELF3 Voice Link Agent (audio only)
After=network-online.target sound.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$DIR
Environment=PYTHONUNBUFFERED=1
Environment=VOICE_SERVER=$SERVER
Environment=VOICE_TOKEN=$TOKEN
$GW_LINE
$CA_LINE
ExecStart=$PYTHON_BIN $DIR/agent.py --server $SERVER
Restart=always
RestartSec=3
KillSignal=SIGTERM

[Install]
WantedBy=default.target
UNIT

# unit 可能含访问令牌。
chmod 600 "$UNIT_DIR/voice-agent.service"

systemctl --user daemon-reload
systemctl --user enable voice-agent.service
systemctl --user restart voice-agent.service
sleep 2
systemctl --user status voice-agent.service --no-pager -l | head -20 || true

echo
echo "已安装。常用命令："
echo "  systemctl --user status voice-agent"
echo "  systemctl --user restart voice-agent"
echo "  journalctl --user -u voice-agent -f"
