#!/usr/bin/env bash
# 在机器人上安装语音代理为常驻服务（用户级 systemd，装服务本身不需要 root）
#
# 用法：
#   ./install.sh ws://10.168.11.232:8770/robot
#   ./install.sh ws://10.168.11.232:8770/robot elf3-voice
#   ./install.sh wss://elf3-console.local:8443/robot --ip 192.168.1.20 [--sudo-stdin]
#   ./install.sh wss://elf3-console.local:8443/robot --ip 192.168.1.20 \
#                --gateway /robot_elf3_82_gateway/control/intent
#
# 不传 token 时使用 agent.py 默认的 --token-file（~/voice_link/token）。
# --ip 只在局域网 TLS（wss + 主机名）时需要：把 elf3-console.local 指到电脑的
# 局域网地址写进 /etc/hosts；不传就完全不动 /etc/hosts，行为与旧版一致。
# --gateway（v7.0）把动作话题写进服务环境，话题里带机器人编号，换机器必须跟着换；
# 不传则由 agent.py 用 ros2 topic list 自动探测。
# --sudo-stdin 表示"sudo 密码从标准输入读一行"（控制台走 SSH 通道喂进来），
# 机器人没配免密 sudo 时靠它写 hosts。
set -euo pipefail

# 证书 SAN 里的主机名（voice_console/data/caddy/Caddyfile 的站点地址也是它，
# settings 里 link.lan.name 的默认值同样是它）。三处必须一致，所以写死在这里，
# 不从参数传 —— 传错了只会在机器人上留下一个解析不到的假名字。
CONSOLE_HOST="elf3-console.local"

usage() {
  cat >&2 <<'TXT'
用法: ./install.sh <ws地址> [token] [--ip <电脑局域网地址>] [--gateway <动作话题>] [--sudo-stdin]
示例: ./install.sh ws://10.168.11.232:8770/robot elf3-voice
      ./install.sh wss://elf3-console.local:8443/robot --ip 192.168.1.20 --sudo-stdin
      ./install.sh wss://elf3-console.local:8443/robot --ip 192.168.1.20 \
                   --gateway /robot_elf3_82_gateway/control/intent
TXT
}

die() { echo "错误：$*" >&2; exit 2; }

SERVER=""
TOKEN=""
LAN_IP=""
GATEWAY=""
SUDO_STDIN=0
SUDO_PW=""

# v6.5：改成循环解析。以前是 SERVER="$1" / TOKEN="${2:-}"，加了 --ip 之后
# `install.sh <url> --ip 1.2.3.4` 会把 "--ip" 当成 token 写进服务文件。
# 位置参数的语义保持不变：第一个是地址，第二个（如果有）是 token。
while [ $# -gt 0 ]; do
  case "$1" in
    --ip)
      [ $# -ge 2 ] || die "--ip 后面要跟电脑的局域网地址（例如 --ip 192.168.1.20）"
      LAN_IP="$2"
      shift 2
      ;;
    --token)
      [ $# -ge 2 ] || die "--token 后面要跟令牌"
      TOKEN="$2"
      shift 2
      ;;
    --gateway)
      [ $# -ge 2 ] || die "--gateway 后面要跟动作话题（/robot_elf3_119_gateway/control/intent）"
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

# v7.0：动作话题带机器人编号，换机器必须跟着变。只收这一种形状，
# 免得把任意字符串写进 systemd 的 Environment=。
if [ -n "$GATEWAY" ] && ! printf '%s' "$GATEWAY" | grep -Eq '^/robot_[A-Za-z0-9_]+_gateway/control/intent$'; then
  die "--gateway 不是合法的动作话题：$GATEWAY"
fi

DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
UNIT_DIR="$HOME/.config/systemd/user"
# 只在探针里覆盖成临时文件：跑一遍真实的 hosts 维护逻辑，又不碰系统文件。
HOSTS="${ELF3_HOSTS_FILE:-/etc/hosts}"

# ---- 解释器（v8.0）--------------------------------------------------------
# 以前写死 /usr/bin/python3：机器人上要是换过解释器、或者系统的 python3 被
# update-alternatives 指到别处，服务能起来但 import 失败，日志只有一行
# ModuleNotFoundError，现场看不出是缺依赖。这里取 PATH 上的 python3，
# 允许 ELF3_PYTHON 覆盖，并当场确认 websockets 可用 —— 缺了就直接失败，
# 不留下一个"装好了但连不上"的服务。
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

# ---- sudo 能力 -----------------------------------------------------------
# 两种来源：本来就免密（首选），或者控制台把密码从 stdin 喂过来。
# 密码只读一行、只存在这个变量里：不进命令行（ps 看不到）、不落文件。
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

# ---- /etc/hosts：只有传了 --ip 才动 --------------------------------------
# 幂等：先把整块 BEGIN..END 删掉（有几个删几个），再在末尾追加一块。
# 块固定三行，方便人工 sed / 肉眼核对；重复执行不会产生重复行。
# v8.0：先看现在解析到哪 —— 已经指对了就一个字都不改，也不再要 sudo。
# 以前每次接入都重写一遍，机器人没配免密 sudo、密码又和 SSH 不同时会整条失败，
# 但那个场景下 hosts 本来是对的，失败得毫无必要。
NEED_HOSTS=1
if [ -n "$LAN_IP" ]; then
  NOW_IP="$(getent hosts "$CONSOLE_HOST" 2>/dev/null | awk '{print $1}' | head -n 1 || true)"
  if [ "$NOW_IP" = "$LAN_IP" ]; then
    NEED_HOSTS=0
    echo "主机名已正确解析：$CONSOLE_HOST → $LAN_IP（不改 /etc/hosts）"
  fi
fi

if [ -n "$LAN_IP" ] && [ "$NEED_HOSTS" = "1" ]; then
  if [ "$SUDO_MODE" = "none" ] || [ "$SUDO_MODE" = "bad" ]; then
    # **当场退出**，绝不静默跳过 —— 跳过的话服务会装好、重启成功，但机器人
    # 解析不到 elf3-console.local，表现是"同步成功却一直离线"。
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
  trap 'rm -f "$TMP"' EXIT
  awk '
    /^# elf3-voice BEGIN$/ { skip = 1; next }
    /^# elf3-voice END$/   { skip = 0; next }
    !skip                  { print }
  ' "$HOSTS" > "$TMP"
  {
    echo "# elf3-voice BEGIN"
    echo "$LAN_IP $CONSOLE_HOST"
    echo "# elf3-voice END"
  } >> "$TMP"
  # 用 cp 原地覆盖而不是 mv/install：保留 inode（容器里的 /etc/hosts 是 bind
  # mount，换 inode 会报 "Device or resource busy"）；也不用 tee，stdin 得留给
  # sudo 读密码 —— tee 和 sudo 抢同一个 stdin 会两败俱伤。
  as_root cp "$TMP" "$HOSTS"
  as_root chmod 0644 "$HOSTS"
  rm -f "$TMP"
  trap - EXIT

  RESOLVED="$(getent hosts "$CONSOLE_HOST" 2>/dev/null | awk '{print $1}' | head -n 1 || true)"
  if [ "$RESOLVED" = "$LAN_IP" ]; then
    echo "已更新 /etc/hosts：$LAN_IP $CONSOLE_HOST"
  else
    echo "警告：$CONSOLE_HOST 现在解析到 ${RESOLVED:-（空）}，不是 $LAN_IP" >&2
    echo "      检查 /etc/hosts 里有没有别的同名条目，或 nsswitch 把 dns 排在了 files 前面。" >&2
  fi
fi

mkdir -p "$UNIT_DIR"

# v8.0：令牌只走环境变量，不再拼进 ExecStart。
# 命令行参数会被 `ps aux` 看到（同机任何用户都能看到令牌），环境变量不会。
# agent.py 的取值顺序本来就是「令牌文件 → VOICE_TOKEN → --token」，所以去掉
# 参数不影响任何一台已配好的机器人（令牌文件由控制台写成 600）。
# 走 wss 且目录里有根证书时，只给这个服务加一条 CA 包指向。
# 不往系统信任库装 —— 那要 root，而机器人常常没有免密 sudo。agent.py 一个字
# 不用改：websockets 走 ssl.create_default_context()，它认 SSL_CERT_FILE。
CA_LINE=""
case "$SERVER" in
  wss://*)
    if [ -s "$DIR/root.crt" ]; then
      CA_LINE="Environment=SSL_CERT_FILE=$DIR/root.crt"
    fi
    ;;
esac

# v7.0：把「这台机器人该发哪个动作话题」钉在服务里。
# 空串表示不写 —— agent.py 会退到 ros2 topic list 自动探测，行为与 v6.x 一致。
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

# unit 里有 VOICE_TOKEN，文件权限收到 600（以前是默认 644，同机其他用户可读）。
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
