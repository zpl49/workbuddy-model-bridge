#!/bin/sh
# WorkBuddy Model Bridge launcher (POSIX: macOS / Linux).
# Resolves Python without relying on PATH: WORKBUDDY_PYTHON -> project runtime
# -> WorkBuddy bundled Python (~/.workbuddy/binaries/python) -> system paths -> PATH.
# Port drift: tries 15723, then 15724..; live port is recorded in state/bridge.json.
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
. "$DIR/bootstrap.sh"
if ! find_python "$DIR"; then
  echo "[FATAL] no Python 3.10+ found." >&2
  echo "  Set WORKBUDDY_PYTHON, launch WorkBuddy once so its bundled Python is available," >&2
  echo "  install python3, or place one in runtime/python/." >&2
  exit 1
fi

cd "$DIR" || exit 1
exec "$PY" bridge.py \
  --port "${WORKBUDDY_BRIDGE_PORT:-15723}" \
  --timeout "${WORKBUDDY_BRIDGE_TIMEOUT:-300}" \
  --retries "${WORKBUDDY_BRIDGE_RETRIES:-2}" \
  --models-file "$DIR/models.json" \
  "$@"
