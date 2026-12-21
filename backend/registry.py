"""Port registry file: lets clients find the live port after drift."""
import json
from typing import Optional

from .config import REGISTRY_FILE
from .util import now_iso


def write_registry(port: int, pid: int, models: list[str]) -> None:
    REGISTRY_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = REGISTRY_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({
        "port": port,
        "pid": pid,
        "base_url": f"http://127.0.0.1:{port}/v1",
        "models": models,
        "updated_at": now_iso(),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(REGISTRY_FILE)


def read_registry() -> Optional[dict]:
    try:
        return json.loads(REGISTRY_FILE.read_text(encoding="utf-8")) if REGISTRY_FILE.exists() else None
    except (OSError, json.JSONDecodeError):
        return None
