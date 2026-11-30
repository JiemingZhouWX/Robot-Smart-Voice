#!/usr/bin/env bash
# 前台运行，便于看日志排查
# 用法: ./run.sh ws://10.168.11.232:8770/robot elf3-voice
set -euo pipefail
SERVER="${1:-${VOICE_SERVER:-}}"
TOKEN="${2:-${VOICE_TOKEN:-}}"
DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
exec python3 "$DIR/agent.py" --server "$SERVER" --token "$TOKEN" --mic "${VOICE_MIC:-default}" --speaker "${VOICE_SPEAKER:-default}"
