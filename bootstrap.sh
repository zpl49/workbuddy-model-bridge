#!/bin/sh
# Python discovery for POSIX launchers. Works even when PATH has no Python.
# Order: WORKBUDDY_PYTHON -> project runtime -> WorkBuddy bundled Python ->
# absolute system locations -> PATH. Sets $PY on success.

py_ok() {
  [ -n "$1" ] && [ -x "$1" ] || return 1
  "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1
}

find_python() {
  _root="$1"
  if [ -n "${WORKBUDDY_PYTHON:-}" ] && py_ok "$WORKBUDDY_PYTHON"; then
    PY="$WORKBUDDY_PYTHON"
    return 0
  fi

  # 1. Project-local runtime (portable bundle or copied runtime)
  for _cand in "$_root/runtime/python/bin/python3" "$_root/runtime/python/python.exe" "$_root/runtime/python/bin/python.exe"; do
    if py_ok "$_cand"; then PY="$_cand"; return 0; fi
  done

  # 2. WorkBuddy's own managed Python (installed alongside WorkBuddy/CLI)
  _wb="${WORKBUDDY_HOME:-$HOME/.workbuddy}/binaries/python/versions"
  if [ -f "$_wb/current" ]; then
    _cur=""
    IFS= read -r _cur < "$_wb/current" || true
    for _cand in "$_wb/$_cur/bin/python3" "$_wb/$_cur/bin/python.exe" "$_wb/$_cur/python.exe"; do
      if py_ok "$_cand"; then PY="$_cand"; return 0; fi
    done
  fi
  for _cand in "$_wb/current/bin/python3" "$_wb/current/bin/python.exe" "$_wb/current/python.exe"; do
    if py_ok "$_cand"; then PY="$_cand"; return 0; fi
  done
  for _dir in "$_wb"/*; do
    [ -d "$_dir" ] || continue
    for _cand in "$_dir/bin/python3" "$_dir/bin/python.exe" "$_dir/python.exe"; do
      if py_ok "$_cand"; then PY="$_cand"; return 0; fi
    done
  done

  # 3. Common absolute locations (no PATH needed)
  for _cand in \
    /Applications/WorkBuddy.app/Contents/Resources/vendor/python/bin/python3 \
    "$HOME/Applications/WorkBuddy.app/Contents/Resources/vendor/python/bin/python3" \
    "$HOME/.local/share/WorkBuddy/resources/vendor/python/bin/python3" \
    /usr/local/share/WorkBuddy/resources/vendor/python/bin/python3 \
    /opt/homebrew/bin/python3 \
    /usr/local/bin/python3 \
    /usr/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
    /Library/Developer/CommandLineTools/usr/bin/python3; do
    if py_ok "$_cand"; then PY="$_cand"; return 0; fi
  done

  # 4. PATH fallback
  for _name in python3 python; do
    _p=$(command -v "$_name" 2>/dev/null) || continue
    if py_ok "$_p"; then PY="$_p"; return 0; fi
  done
  return 1
}
