#!/bin/sh
# CodeBuddy Bridge launcher (POSIX: macOS / Linux).
# Uses the bundled Python when present, otherwise falls back to python3.
# Port drift: tries 15723, then 15724..; live port is recorded in state/bridge.json.
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PY="$DIR/runtime/python/bin/python3"
if [ ! -x "$PY" ]; then
  if command -v python3 >/dev/null 2>&1; then PY=$(command -v python3)
  elif command -v python >/dev/null 2>&1; then PY=$(command -v python)
  else
    echo "[FATAL] no Python 3 found; install python3 or populate runtime/python/" >&2
    exit 1
  fi
fi

cd "$DIR" || exit 1
exec "$PY" bridge.py \
  --port "${CODEBUDDY_BRIDGE_PORT:-15723}" \
  --timeout "${CODEBUDDY_BRIDGE_TIMEOUT:-300}" \
  --retries "${CODEBUDDY_BRIDGE_RETRIES:-2}" \
  --models-file "$DIR/models.json" \
  "$@"
