#!/bin/bash
# CodeBuddy Bridge one-click launcher (macOS; also works in Linux terminals).
# Flow: environment check -> API key status -> start server with live log.
# Double-click in Finder or run ./launch.command. Log is mirrored to state/bridge.log.

set -o pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR" || exit 1

PY="$DIR/runtime/python/bin/python3"
if [ ! -x "$PY" ]; then
  if command -v python3 >/dev/null 2>&1; then PY="$(command -v python3)"
  elif command -v python >/dev/null 2>&1; then PY="$(command -v python)"
  else
    echo "[FATAL] no Python 3 found; install python3 or populate runtime/python/" >&2
    read -r -p "Press Enter to close..." ; exit 1
  fi
fi

LOG="$DIR/state/bridge.log"
mkdir -p "$DIR/state"

echo "============================================================"
echo " CodeBuddy Bridge"
echo " dir: $DIR"
echo "============================================================"
echo

# ---- stage 0: environment check ----
echo "[0] environment"
PYVER="$("$PY" -V 2>&1)" || { echo "  [FATAL] Python failed: $PY" >&2; read -r -p "Press Enter..." ; exit 1; }
echo "  [OK] Python: $PYVER"

CLI_OUT="$("$PY" -c "import sys; sys.path.insert(0, '.'); from backend.config import CLI_BIN; print(CLI_BIN)" 2>/dev/null)"
if [ -z "$CLI_OUT" ] || [ ! -e "$CLI_OUT" ]; then
  echo "  [FATAL] CodeBuddy CLI not found." >&2
  echo "  Install WorkBuddy or set CODEBUDDY_CLI to the CLI path." >&2
  read -r -p "Press Enter to close..." ; exit 1
fi
echo "  [OK] CLI: $CLI_OUT"

if ! "$PY" -c "import ast; ast.parse(open('bridge.py', encoding='utf-8').read())" 2>/dev/null; then
  echo "  [FATAL] bridge.py syntax error" >&2
  read -r -p "Press Enter to close..." ; exit 1
fi
echo "  [OK] bridge.py syntax"
echo

# ---- stage 1: API key status ----
echo "[1] API key"
KEYFILE="$DIR/state/api-key.txt"
APIKEY="${CODEBUDDY_API_KEY:-}"
if [ -z "$APIKEY" ] && [ -f "$KEYFILE" ]; then
  APIKEY="$(cat "$KEYFILE" | tr -d '[:space:]')"
fi
if [ -z "$APIKEY" ]; then
  echo "  [WARN] 未配置 — 启动后在 GUI 里粘贴 Key"
  echo "  获取: https://copilot.tencent.com/profile/"
else
  echo "  [OK] 已配置"
fi
export CODEBUDDY_INTERNET_ENVIRONMENT="${CODEBUDDY_INTERNET_ENVIRONMENT:-internal}"
echo

# ---- stage 2: start server ----
PORT="${CODEBUDDY_BRIDGE_PORT:-15723}"
echo "[2] 启动 - 端口 $PORT (占用自动顺延)"
echo "  日志: $LOG"
echo "  停止: Ctrl-C"
echo "------------------------------------------------------------"
echo

cleanup() {
  echo
  echo "------------------------------------------------------------"
  echo " 已停止。日志: $LOG"
  echo " 当前端口: $DIR/state/bridge.json"
  echo "------------------------------------------------------------"
}
trap cleanup EXIT

# -u: unbuffered; tee mirrors to console and log
"$PY" -u bridge.py \
  --port "$PORT" \
  --timeout "${CODEBUDDY_BRIDGE_TIMEOUT:-300}" \
  --retries "${CODEBUDDY_BRIDGE_RETRIES:-2}" \
  --models-file "$DIR/models.json" 2>&1 | tee -a "$LOG"
