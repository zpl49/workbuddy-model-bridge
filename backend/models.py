"""Model catalogue: exposed models (models.json) and upstream discovery.

The authoritative upstream list comes from WorkBuddy's product.json. The CLI
--help output is only a lite subset and is deliberately not used.
"""
import json
import os
from pathlib import Path
from typing import Optional

from .config import CLI_BIN, DEFAULT_MODELS, MODELS_FILE, cli_candidates
from .util import log


def load_models(path: Optional[Path] = None) -> list[dict]:
    p = Path(path) if path else MODELS_FILE
    if p.exists():
        try:
            data = json.loads(p.read_text())
            return data.get("models", data) if isinstance(data, dict) else data
        except Exception as exc:
            log(f"models file load failed: {exc}", "WARN")
    return DEFAULT_MODELS


def save_models(models: list[dict], path: Optional[Path] = None) -> None:
    p = Path(path) if path else MODELS_FILE
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"models": models}, ensure_ascii=False, indent=2))
    tmp.replace(p)


def product_config_path() -> Optional[Path]:
    env = os.environ.get("CODEBUDDY_PRODUCT_JSON")
    if env and Path(env).exists():
        return Path(env)
    cli = Path(CLI_BIN)
    candidates: list[Path] = []
    if cli.exists():
        candidates.append(cli.parent.parent / "product.json")
    # Derive product.json from every known CLI location (covers all OS layouts).
    for candidate in cli_candidates():
        p = Path(candidate)
        candidates.append(p.parent.parent / "product.json")
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _is_chat_model(model_id: str) -> bool:
    """Filter out image/video/completion-only entries."""
    noise = ("image", "video", "kling", "completion", "codewise")
    return not any(tag in model_id for tag in noise)


def upstream_models() -> list[dict]:
    """Read the authoritative model catalogue from product.json."""
    path = product_config_path()
    if path:
        try:
            data = json.loads(path.read_text())
            out = []
            for m in data.get("models", []):
                mid = m.get("id")
                if not mid or m.get("supportsToolCall") is None:
                    continue
                if not _is_chat_model(mid):
                    continue
                caps = []
                if m.get("supportsToolCall"):
                    caps += ["tools", "chat"]
                if m.get("supportsImages"):
                    caps.append("vision")
                caps.append("reasoning")
                out.append({
                    "id": mid,
                    "real_model": mid,
                    "name": m.get("name") or mid,
                    "vendor": m.get("vendor"),
                    "context_window": m.get("maxInputTokens") or 200000,
                    "max_output": m.get("maxOutputTokens"),
                    "capabilities": caps,
                    "credits": m.get("credits"),
                })
            if out:
                log(f"upstream models from product.json: {len(out)}")
                return out
        except Exception as exc:
            log(f"product.json parse failed: {exc}", "WARN")
    log("product.json unavailable - no trusted model source", "ERROR")
    return []
