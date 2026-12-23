"""Model catalogue: exposed models (models.json) and upstream discovery.

The authoritative upstream list is the WorkBuddy account catalogue returned by
``GET /v2/enterprises/personal/models`` (same API key as chat). Only models
enabled for the account show up, including the curated list of the ``cli``
agent that WorkBuddy itself uses for coding tools. The response is cached in
``state/account-models.json``. The static ``product.json`` shipped with the
desktop app is only a last-resort fallback; legacy/alias ids are dropped.
"""
import hashlib
import json
import os
import re
import time
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from .config import (ACCOUNT_MODELS_FILE, ACCOUNT_MODELS_TTL_S,
                     ACCOUNT_MODELS_URL, DEFAULT_MODELS, MODELS_FILE,
                     product_json_candidates)
from .credentials import load_api_key
from .util import log

# Account media models are tagged in the catalogue; they are not chat models.
_MEDIA_TAGS = ("text-to-image", "image-to-image", "text-to-video",
               "image-to-video", "text-to-audio", "text-to-speech", "image-to-3d")
# Legacy/internal ids that must never reach the GUI or a client tool:
# `default` (old generic route), `default-1.x` (Claude-labelled aliases),
# `completion-*`, and provider-specific backend variants.
_LEGACY_RE = re.compile(r"^default($|-)|^completion-|-(lkeap|volc|taiji)$")
_NOISE = ("image", "video", "kling", "completion", "codewise")


def load_models(path: Optional[Path] = None) -> list[dict]:
    p = Path(path) if path else MODELS_FILE
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data.get("models", data) if isinstance(data, dict) else data
        except Exception as exc:
            log(f"models file load failed: {exc}", "WARN")
    return DEFAULT_MODELS


def save_models(models: list[dict], path: Optional[Path] = None) -> None:
    p = Path(path) if path else MODELS_FILE
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"models": models}, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def product_config_path() -> Optional[Path]:
    env = os.environ.get("WORKBUDDY_PRODUCT_JSON")
    if env and Path(env).exists():
        return Path(env)
    for candidate in product_json_candidates():
        if candidate.exists():
            return candidate
    return None


def _is_chat_model(model_id: str) -> bool:
    """Filter out image/video/completion-only entries."""
    return not any(tag in model_id for tag in _NOISE)


def _is_legacy_id(model_id: str) -> bool:
    return bool(_LEGACY_RE.search(model_id or ""))


def _key_fingerprint(api_key: str) -> str:
    return hashlib.sha256((api_key or "").encode()).hexdigest()[:12]


def _entry_from_account(m: dict) -> Optional[dict]:
    mid = m.get("id")
    if not isinstance(mid, str) or not mid:
        return None
    if _is_legacy_id(mid) or not _is_chat_model(mid):
        return None
    tags = [str(t) for t in (m.get("tags") or [])]
    if any(t in _MEDIA_TAGS for t in tags):
        return None
    if m.get("supportsToolCall") is False:
        return None
    caps = ["tools", "chat"]
    if m.get("supportsImages"):
        caps.append("vision")
    if m.get("supportsReasoning") or m.get("onlyReasoning") or m.get("reasoning"):
        caps.append("reasoning")
    ctx = m.get("maxInputTokens")
    if not ctx:
        cw = m.get("contextWindow")
        if isinstance(cw, dict):
            ctx = cw.get("defaultLength")
    return {
        "id": mid,
        "real_model": mid,
        "name": m.get("name") or mid,
        "vendor": m.get("vendor"),
        "context_window": ctx or 200000,
        "max_output": m.get("maxOutputTokens"),
        "capabilities": caps,
        "credits": m.get("credits"),
    }


def _normalize_account_catalogue(payload) -> list[dict]:
    """Turn the personal/models response into bridge catalogue entries.

    When the account exposes the ``cli`` agent model list, that curated list is
    the answer (it is what WorkBuddy's own coding surface offers). Otherwise
    every chat model in the catalogue is returned in server order.
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return []
    raw = data.get("models")
    if not isinstance(raw, list):
        return []
    by_id: dict[str, dict] = {}
    ordered: list[dict] = []
    for m in raw:
        if not isinstance(m, dict):
            continue
        entry = _entry_from_account(m)
        if entry and entry["id"] not in by_id:
            by_id[entry["id"]] = entry
            ordered.append(entry)
    agent_ids = None
    for agent in data.get("agents") or []:
        if (isinstance(agent, dict) and agent.get("name") == "cli"
                and isinstance(agent.get("models"), list) and agent.get("models")):
            agent_ids = [x for x in agent["models"] if isinstance(x, str)]
            break
    if agent_ids:
        picked = [by_id[i] for i in agent_ids if i in by_id]
        if picked:
            return picked
    return ordered


def _fetch_account_models(api_key: str, timeout: float = 10.0) -> list[dict]:
    req = urllib.request.Request(ACCOUNT_MODELS_URL, headers={
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": "workbuddy-model-bridge",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return _normalize_account_catalogue(payload)


def _read_cache() -> Optional[dict]:
    try:
        if not ACCOUNT_MODELS_FILE.exists():
            return None
        data = json.loads(ACCOUNT_MODELS_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("models"), list) or not data["models"]:
            return None
        return data
    except Exception as exc:
        log(f"account models cache unreadable: {exc}", "WARN")
        return None


def _write_cache(models: list[dict], key_fp: str, now: float) -> None:
    try:
        ACCOUNT_MODELS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = ACCOUNT_MODELS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "fetched_at": now, "key": key_fp, "models": models,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(ACCOUNT_MODELS_FILE)
    except Exception as exc:
        log(f"account models cache write failed: {exc}", "WARN")


def _product_json_models() -> list[dict]:
    """Last-resort catalogue from the installed desktop app's product.json."""
    path = product_config_path()
    if not path:
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        log(f"product.json parse failed: {exc}", "WARN")
        return []
    out = []
    for m in data.get("models", []):
        mid = m.get("id")
        if not mid or m.get("supportsToolCall") is None:
            continue
        if not _is_chat_model(mid) or _is_legacy_id(mid):
            continue
        caps = ["tools", "chat"]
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
    return out


def upstream_catalogue(api_key: Optional[str] = None, refresh: bool = False,
                       fetcher: Optional[Callable[[str], list[dict]]] = None,
                       now: Optional[float] = None) -> dict:
    """Resolve the upstream model catalogue and report where it came from.

    Order: fresh account cache -> live account endpoint -> stale account cache
    (same key only, when the live call failed) -> filtered product.json.
    """
    now = time.time() if now is None else now
    if api_key is None:
        api_key, _ = load_api_key()
    fp = _key_fingerprint(api_key) if api_key else ""
    cache = _read_cache()
    same_key = bool(cache and api_key and cache.get("key") == fp)
    if cache and same_key and not refresh:
        age = now - float(cache.get("fetched_at") or 0)
        if 0 <= age < ACCOUNT_MODELS_TTL_S:
            return {"models": cache["models"], "source": "account-cache",
                    "fetched_at": cache.get("fetched_at"), "error": None}
    error = None
    if api_key:
        try:
            got = (fetcher or _fetch_account_models)(api_key)
            if got:
                _write_cache(got, fp, now)
                log(f"upstream models from account: {len(got)}")
                return {"models": got, "source": "account",
                        "fetched_at": now, "error": None}
            error = "account model list is empty"
        except Exception as exc:
            error = str(exc)
        log(f"account model list failed: {error}", "WARN")
    if cache and same_key:
        return {"models": cache["models"], "source": "account-cache",
                "fetched_at": cache.get("fetched_at"), "error": error}
    fallback = _product_json_models()
    if fallback:
        log(f"upstream models from product.json fallback: {len(fallback)}", "WARN")
        return {"models": fallback, "source": "product.json",
                "fetched_at": None, "error": error}
    if not error:
        error = "no API key and no product.json" if not api_key else "no model source"
    log(f"no upstream model source available: {error}", "ERROR")
    return {"models": [], "source": "none", "fetched_at": None, "error": error}


def product_json_model_ids() -> list[str]:
    """Ids of the static product.json fallback catalogue (empty when absent)."""
    return [m["id"] for m in _product_json_models()]


def needs_seed(models: list[dict], path: Path) -> bool:
    """True when models.json has never been written or only holds the fallback."""
    if not Path(path).exists() or not models:
        return True
    # The built-in DEFAULT_MODELS fallback is a single `auto` entry without a
    # concrete upstream model.
    return (len(models) == 1 and models[0].get("id") == "auto"
            and not models[0].get("real_model"))


def models_are_unconfigured(models: list[dict], path: Path) -> bool:
    """True when the exposed list was never curated (missing, fallback, or
    still exactly the product.json fallback seeded on first launch)."""
    if needs_seed(models, path):
        return True
    try:
        prod = product_json_model_ids()
    except Exception:
        prod = []
    return bool(prod) and [m.get("id") for m in models] == prod


def seed_models_file(path: Path, force: bool = False,
                     catalogue: Optional[dict] = None) -> Optional[list[dict]]:
    """First-run convenience: create models.json from the best catalogue.

    Order comes from ``upstream_catalogue``: account API (when an API key is
    configured), cached account list, then the installed product.json. Returns
    the written entries, or None when nothing was seeded.
    """
    path = Path(path)
    current = load_models(path)
    if not force and not needs_seed(current, path):
        return None
    cat = catalogue if catalogue is not None else upstream_catalogue()
    entries = [m for m in (cat.get("models") or [])
               if isinstance(m, dict) and m.get("id")]
    if not entries:
        return None
    save_models(entries, path)
    log(f"models.json seeded from {cat.get('source')}: {len(entries)} models")
    return entries


def upstream_models(api_key: Optional[str] = None, refresh: bool = False) -> list[dict]:
    return upstream_catalogue(api_key=api_key, refresh=refresh)["models"]
