"""Shared helpers: timestamps, logging, usage accumulator."""
import sys
from datetime import datetime, timezone


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def log(msg: str, level: str = "INFO") -> None:
    print(f"[{now_iso()}] [{level}] {msg}", file=sys.stderr, flush=True)


def empty_usage() -> dict:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "reasoning_tokens": 0,
    }
