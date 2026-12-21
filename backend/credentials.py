"""API key storage and masking.

Priority: environment variable WORKBUDDY_API_KEY, then state/api-key.txt.
"""
import os
from typing import Optional

from .config import KEY_FILE


def load_api_key() -> tuple[Optional[str], str]:
    """Return (key, source)."""
    env_key = os.environ.get("WORKBUDDY_API_KEY", "").strip()
    if env_key:
        return env_key, "env"
    if KEY_FILE.exists():
        try:
            key = KEY_FILE.read_text(encoding="utf-8").strip()
            if key:
                return key, "state/api-key.txt"
        except OSError:
            pass
    return None, ""


def mask_key(key: str) -> str:
    k = key.strip()
    if len(k) <= 8:
        return k[:2] + "***"
    return k[:6] + "..." + k[-4:]


def save_api_key(key: str) -> str:
    KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    KEY_FILE.write_text(key.strip(), encoding="utf-8")
    try:
        os.chmod(KEY_FILE, 0o600)
    except OSError:
        pass  # Windows ignores POSIX modes
    return mask_key(key)


def delete_api_key() -> bool:
    if KEY_FILE.exists():
        KEY_FILE.unlink()
        return True
    return False
