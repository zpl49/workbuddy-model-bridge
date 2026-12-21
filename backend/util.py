"""Shared helpers: timestamps, logging, usage accumulator."""
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

_LOG_FILE: Optional[Path] = None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def set_log_file(path: Optional[str]) -> None:
    """Mirror log lines to a UTF-8 file (used by launchers instead of shell pipes)."""
    global _LOG_FILE
    _LOG_FILE = Path(path) if path else None
    if _LOG_FILE:
        _LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        _upgrade_utf16_log(_LOG_FILE)


def _upgrade_utf16_log(path: Path) -> None:
    """Older Windows launchers wrote UTF-16LE logs; convert once so appends stay valid UTF-8."""
    try:
        raw = path.read_bytes()[:2]
        if raw not in (b"\xff\xfe", b"\xfe\xff"):
            return
        text = path.read_bytes().decode("utf-16", errors="replace")
        path.write_text(text, encoding="utf-8")
    except OSError:
        pass


def log(msg: str, level: str = "INFO") -> None:
    line = f"[{now_iso()}] [{level}] {msg}"
    try:
        print(line, file=sys.stderr, flush=True)
    except UnicodeEncodeError:
        # Non-UTF-8 console (e.g. cp936 cmd.exe): never let logging crash the server.
        enc = getattr(sys.stderr, "encoding", None) or "utf-8"
        print(line.encode(enc, "replace").decode(enc, "replace"), file=sys.stderr, flush=True)
    if _LOG_FILE:
        try:
            with open(_LOG_FILE, "a", encoding="utf-8", errors="replace") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


def empty_usage() -> dict:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "reasoning_tokens": 0,
    }
