#!/usr/bin/env bash
set -euo pipefail
SERVER="${1:-${VOICE_SERVER:-}}"
TOKEN="${2:-${VOICE_TOKEN:-}}"
DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
exec python3 "$DIR/agent.py" --server "$SERVER" --token "$TOKEN" --mic "${VOICE_MIC:-default}" --speaker "${VOICE_SPEAKER:-default}"
