"""Model catalogue: live upstream dropdown + user-curated exposed list.

Two separate concerns:

* Upstream catalogue (GUI dropdown / ``/api/upstream-models``): always comes
  from ``GET /v2/enterprises/personal/models`` with the API key as chat, held
  only in a short-lived in-memory snapshot (default 20s). No on-disk account
  cache file ever delays newly enabled models.
* Exposed model list (``/v1/models`` and chat resolution): the models the user
  has added and saved in the GUI, persisted in ``models.json``. A background
  upstream refresh never overwrites this list.

The static ``product.json`` shipped with the desktop app is only a last-resort
fallback when the live catalogue API is unreachable and no snapshot exists.
"""
import hashlib
import json
import os
import re
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from .config import (ACCOUNT_MODELS_URL, DEFAULT_MODELS, MODELS_FETCH_TIMEOUT_S,
                     MODELS_FILE, MODELS_SYNC_INTERVAL_S, product_json_candidates)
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

# In-memory snapshot only (never written to disk).
_CACHE: dict = {"models": None, "fetched_at": None, "key": None, "source": None, "error": None}
_LOCK = threading.RLock()
_FETCH_LOCK = threading.Lock()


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


def _key_fingerprint(api_key: str) -> str:
    return hashlib.sha256((api_key or "").encode()).hexdigest()[:12]


def reset_cache() -> None:
    """Drop the in-memory snapshot (tests / key rotation)."""
    with _LOCK:
        _CACHE.update(models=None, fetched_at=None, key=None, source=None, error=None)


def _is_chat_model(model_id: str) -> bool:
    """Filter out image/video/completion-only entries."""
    return not any(tag in model_id for tag in _NOISE)


def _is_legacy_id(model_id: str) -> bool:
    return bool(_LEGACY_RE.search(model_id or ""))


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


def _fetch_account_models(api_key: str, timeout: float = MODELS_FETCH_TIMEOUT_S) -> list[dict]:
    req = urllib.request.Request(ACCOUNT_MODELS_URL, headers={
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": "workbuddy-model-bridge",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return _normalize_account_catalogue(payload)


def verify_api_key(api_key: str, timeout: float = MODELS_FETCH_TIMEOUT_S) -> list[dict]:
    """Validate an API Key against the account model endpoint.

    Raises urllib.error.HTTPError on HTTP errors (401/403 = bad key) and other
    exceptions on network/parse failure. Does not touch disk or cache.
    """
    key = (api_key or "").strip()
    if not key:
        raise ValueError("API Key is empty")
    models = _fetch_account_models(key, timeout=timeout)
    if not models:
        raise ValueError("上游未返回可用聊天模型，无法确认 Key 可用")
    return models


def cache_account_models(models: list[dict], api_key: str) -> None:
    """Store a verified account catalogue snapshot for ``api_key``."""
    _store(list(models), _key_fingerprint(api_key), time.time(), "account", None)


def product_config_path() -> Optional[Path]:
    env = os.environ.get("WORKBUDDY_PRODUCT_JSON")
    if env and Path(env).exists():
        return Path(env)
    for candidate in product_json_candidates():
        if candidate.exists():
            return candidate
    return None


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


def _snapshot() -> dict:
    with _LOCK:
        return dict(_CACHE)


def _store(models: list[dict], fp: str, now: float, source: str, error: Optional[str]) -> None:
    with _LOCK:
        _CACHE.update(models=models, fetched_at=now, key=fp, source=source, error=error)


def upstream_catalogue(api_key: Optional[str] = None, refresh: bool = False,
                       fetcher: Optional[Callable[[str], list[dict]]] = None,
                       now: Optional[float] = None) -> dict:
    """Resolve the live upstream catalogue from an in-memory snapshot only.

    A snapshot older than ``MODELS_SYNC_INTERVAL_S`` (default 20s) is refreshed
    on the next call; ``refresh=True`` forces a live call immediately. While a
    refresh is in flight, callers get the existing snapshot with zero blocking.
    """
    now = time.time() if now is None else now
    if api_key is None:
        api_key, _ = load_api_key()
    fp = _key_fingerprint(api_key) if api_key else ""
    snap = _snapshot()
    same_key = bool(snap.get("models") and fp and snap.get("key") == fp)
    age = (now - float(snap.get("fetched_at") or 0)) if snap.get("fetched_at") is not None else None
    fresh = same_key and age is not None and 0 <= age < MODELS_SYNC_INTERVAL_S
    if fresh and not refresh:
        return {"models": snap["models"], "source": snap["source"],
                "fetched_at": snap["fetched_at"], "error": None}

    fetch = fetcher or _fetch_account_models
    if not _FETCH_LOCK.acquire(blocking=False):
        # Another thread is refreshing; never block /v1/models or /api/config.
        if same_key:
            return {"models": snap["models"], "source": snap["source"],
                    "fetched_at": snap["fetched_at"], "error": None}
        _FETCH_LOCK.acquire()
    try:
        if api_key:
            try:
                got = fetch(api_key)
                if got:
                    _store(got, fp, now, "account", None)
                    log(f"upstream models from account: {len(got)}")
                    return {"models": got, "source": "account",
                            "fetched_at": now, "error": None}
                error = "account model list is empty"
            except Exception as exc:
                error = str(exc)
            log(f"account model list failed: {error}", "WARN")
        else:
            error = "no API key"
    finally:
        _FETCH_LOCK.release()

    snap = _snapshot()
    if snap.get("models") and fp and snap.get("key") == fp:
        return {"models": snap["models"], "source": "account-cache",
                "fetched_at": snap.get("fetched_at"), "error": error}
    fallback = _product_json_models()
    if fallback:
        _store(fallback, fp, now, "product.json", error)
        log(f"upstream models from product.json fallback: {len(fallback)}", "WARN")
        return {"models": fallback, "source": "product.json",
                "fetched_at": now, "error": error}
    log(f"no upstream model source available: {error}", "ERROR")
    return {"models": [], "source": "none", "fetched_at": None, "error": error}


def upstream_models(api_key: Optional[str] = None, refresh: bool = False) -> list[dict]:
    return upstream_catalogue(api_key=api_key, refresh=refresh)["models"]
