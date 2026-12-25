"""Direct WorkBuddy model API client (OpenAI Chat Completions, streaming).

The bridge treats WorkBuddy purely as a model/compute source: it calls the
upstream Chat Completions endpoint with the user's API Key and forwards
streaming chunks. No WorkBuddy CLI agent, tools, or local filesystem state are
involved.
"""
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import threading
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import urlsplit

from .config import STATE_DIR, UPSTREAM_URL
from .credentials import load_api_key
from .util import log


class UpstreamError(Exception):
    """Upstream model API failure mapped to an HTTP/OpenAI error."""

    def __init__(self, message: str, status: int = 502,
                 etype: str = "server_error", code: str = "upstream_error",
                 upstream_status: Optional[int] = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.etype = etype
        self.code = code
        self.upstream_status = upstream_status

    @property
    def retryable(self) -> bool:
        """Only transport/5xx failures before the stream starts are retried."""
        return self.status >= 500 and self.code in (
            "upstream_error", "upstream_unreachable", "upstream_timeout")


CHANNEL_BLOCK_MARKERS = ("Illegal API invocation", "unapproved channel")

# WorkBuddy's gateway returns a `tgw_l7_route` affinity cookie. Echoing it
# keeps a conversation on the same backend node so its prefix cache (which is
# node-local) stays warm; without it requests bounce between nodes and every
# few turns pay full uncached prompt price.
ROUTE_COOKIE = "tgw_l7_route"
_ROUTE_TTL_DEFAULT = 3600.0
_MAX_ROUTE_SESSIONS = 512
_route_lock = threading.Lock()
_route_jar: dict[str, tuple[str, float]] = {}
_routes_file: Optional[Path] = None
_routes_loaded = False


def _parse_route_cookie(header: str) -> tuple[Optional[str], float]:
    """Parse one Set-Cookie header for tgw_l7_route and its expiry."""
    match = re.search(r"(?:^|[;,]\s*)" + ROUTE_COOKIE + r"=([^;,\s]+)", header)
    if not match:
        return None, 0.0
    expires = time.time() + _ROUTE_TTL_DEFAULT
    max_age = re.search(r"[Mm]ax-[Aa]ge=(-?\d+)", header)
    if max_age:
        expires = time.time() + max(0, int(max_age.group(1)))
    else:
        exp = re.search(r"[Ee]xpires=([^;]+)", header)
        if exp:
            try:
                expires = parsedate_to_datetime(exp.group(1).strip()).timestamp()
            except Exception:
                pass
    return match.group(1), expires


def _account_bucket(api_key: str) -> str:
    account = hashlib.sha256((api_key or "").encode()).hexdigest()[:10]
    return f"{account}:*"


def _session_bucket(api_key: str, session_key: str) -> str:
    account = hashlib.sha256((api_key or "").encode()).hexdigest()[:10]
    return f"{account}:{session_key or 'default'}"


def _routes_path() -> Path:
    global _routes_file
    if _routes_file is None:
        _routes_file = STATE_DIR / "routes.json"
    return _routes_file


def _ensure_routes_loaded() -> None:
    """Restore persisted route cookies once so restarts keep node affinity."""
    global _routes_loaded
    if _routes_loaded:
        return
    _routes_loaded = True
    try:
        data = json.loads(_routes_path().read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(data, dict):
        return
    now = time.time()
    with _route_lock:
        for bucket, entry in data.items():
            if not (isinstance(entry, list) and len(entry) == 2):
                continue
            value, expires = entry
            if (isinstance(value, str) and value
                    and isinstance(expires, (int, float)) and expires > now):
                _route_jar.setdefault(bucket, (value, float(expires)))


def _save_routes() -> None:
    try:
        with _route_lock:
            data = {k: [v, e] for k, (v, e) in _route_jar.items()}
        path = _routes_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except Exception:
        pass


def resolve_route_cookie(api_key: str, session_key: str) -> tuple[Optional[str], str]:
    """Return (cookie, source) where source is session, account or none.

    The account-level entry is the most recent route for this API key. It is
    used when a session has no live cookie (first request of a new thread,
    expired entry, or a client that changes its session key), so the request
    still lands on the node that most likely holds the warm prefix cache.
    """
    _ensure_routes_loaded()
    now = time.time()
    with _route_lock:
        bucket = _session_bucket(api_key, session_key)
        entry = _route_jar.get(bucket)
        if entry:
            if entry[1] > now:
                return entry[0], "session"
            _route_jar.pop(bucket, None)
        entry = _route_jar.get(_account_bucket(api_key))
        if entry:
            if entry[1] > now:
                return entry[0], "account"
            _route_jar.pop(_account_bucket(api_key), None)
    return None, "none"


def get_route_cookie(api_key: str, session_key: str) -> Optional[str]:
    return resolve_route_cookie(api_key, session_key)[0]


def store_route_cookie(api_key: str, session_key: str,
                       set_cookie_headers: list[str]) -> Optional[str]:
    """Store a gateway-issued route cookie for the session and the account."""
    for header in set_cookie_headers or []:
        value, expires = _parse_route_cookie(header)
        if not value:
            continue
        bucket = _session_bucket(api_key, session_key)
        account = _account_bucket(api_key)
        with _route_lock:
            if len(_route_jar) >= _MAX_ROUTE_SESSIONS and bucket not in _route_jar:
                # Drop the expiry-nearest entries to keep the jar bounded.
                for stale in sorted(_route_jar, key=lambda k: _route_jar[k][1])[:16]:
                    _route_jar.pop(stale, None)
            _route_jar[bucket] = (value, expires)
            _route_jar[account] = (value, expires)
        _save_routes()
        return value
    return None


_sig_lock = threading.Lock()
_last_sig: dict[str, tuple[str, str, list[str], list[tuple[str, str]]]] = {}
_MAX_SIG_SESSIONS = 64


def _tool_fingerprints(payload: dict) -> list[tuple[str, str]]:
    """(name, short-schema-hash) per tool, in payload order.

    Only names and short hashes are retained for cache-miss diagnostics; tool
    schema/description text is hashed and never logged.
    """
    out: list[tuple[str, str]] = []
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return out
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        if not isinstance(fn, dict):
            continue
        name = str(fn.get("name") or "?")
        digest = hashlib.sha256(
            json.dumps(t, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:8]
        out.append((name, digest))
    return out


def _payload_sig(payload: dict) -> tuple[str, str, list[str], list[tuple[str, str]]]:
    """Cheap structural fingerprint of an upstream Chat payload (for cache-miss triage)."""
    msgs = payload.get("messages") or []
    # Only the leading hoisted system prompt counts as the fixed prefix; any
    # in-place system notes later in the history are tracked as messages.
    sys_msgs = [msgs[0]] if msgs and isinstance(msgs[0], dict) \
        and msgs[0].get("role") == "system" else []
    sys_h = hashlib.sha256(json.dumps(sys_msgs, sort_keys=True, ensure_ascii=False)
                           .encode("utf-8")).hexdigest()[:8]
    tools_h = hashlib.sha256(json.dumps(payload.get("tools") or [], sort_keys=True,
                                        ensure_ascii=False).encode("utf-8")).hexdigest()[:8]
    msg_h = [hashlib.sha256(json.dumps(m, sort_keys=True, ensure_ascii=False)
                            .encode("utf-8")).hexdigest()[:12] for m in msgs]
    return sys_h, tools_h, msg_h, _tool_fingerprints(payload)


def _safe_tool_names(names: list[str], limit: int = 8) -> str:
    """Sanitized, length-capped tool-name list for log fields."""
    clean = [re.sub(r"[^A-Za-z0-9_.:@+/=-]", "?", str(n))[:32] for n in names]
    text = ",".join(clean[:limit])
    if len(clean) > limit:
        text += ",+%d" % (len(clean) - limit)
    return text


def _tools_change_detail(prev: list[tuple[str, str]],
                         cur: list[tuple[str, str]]) -> str:
    """Names-only summary of how the tools list changed (no schema text)."""
    p_map: dict[str, str] = {}
    for n, h in prev:
        p_map.setdefault(n, h)
    c_map: dict[str, str] = {}
    for n, h in cur:
        c_map.setdefault(n, h)
    fields = [f"tools_count={len(prev)}->{len(cur)}"]
    added = [n for n in c_map if n not in p_map]
    removed = [n for n in p_map if n not in c_map]
    modified = [n for n in c_map if n in p_map and c_map[n] != p_map[n]]
    if added:
        fields.append("tools_added=" + _safe_tool_names(added))
    if removed:
        fields.append("tools_removed=" + _safe_tool_names(removed))
    if modified:
        fields.append("tools_modified=" + _safe_tool_names(modified))
    prev_order = [n for n, _ in prev]
    cur_order = [n for n, _ in cur]
    if not added and not removed and sorted(prev_order) == sorted(cur_order) \
            and prev_order != cur_order:
        moved = sum(1 for a, b in zip(prev_order, cur_order) if a != b)
        fields.append(f"tools_reordered={moved}")
    return " ".join(fields)


def conversation_id(session_key: str) -> str:
    """Stable UUID-like conversation id for WorkBuddy's per-session cache.

    Hy4 Flash only populates/reads its prompt cache when the request carries
    X-Conversation-ID (or X-Session-ID), as WorkBuddy's own CLI does. Derive a
    stable, header-safe id from the bridge's per-conversation session key.
    """
    digest = hashlib.sha256((session_key or "default").encode("utf-8")).hexdigest()[:32]
    return f"{digest[:8]}-{digest[8:12]}-{digest[12:16]}-{digest[16:20]}-{digest[20:32]}"


def _prefix_annotation(payload: dict, session_key: str) -> str:
    """Describe how this payload's prefix relates to the previous one for the same session.

    same+N   previous messages are an intact prefix (N new messages appended)
    diff@N   system and tools match, message history diverges at index N
    sys_changed / tools_changed  the fixed prefix itself changed
    new      first request seen for this session

    ``tools_changed`` appends names-only diff fields (``tools_count=A->B``,
    ``tools_added=...``, ``tools_removed=...``, ``tools_modified=...``,
    ``tools_reordered=N``) and ``msg_prefix=N`` (leading identical messages,
    including the system slot) so a cache collapse can be traced to the exact
    tool names without logging any schema text.
    """
    sig = _payload_sig(payload)
    key = session_key or "default"
    with _sig_lock:
        prev = _last_sig.get(key)
        _last_sig[key] = sig
        if len(_last_sig) > _MAX_SIG_SESSIONS:
            for stale in list(_last_sig)[:16]:
                if stale != key:
                    _last_sig.pop(stale, None)
    if prev is None:
        return "new"
    p_sys, p_tools, p_msgs, p_tool_fp = prev
    if sig[0] != p_sys:
        return "sys_changed"
    shared = 0
    for a, b in zip(p_msgs, sig[2]):
        if a != b:
            break
        shared += 1
    if sig[1] != p_tools:
        return "tools_changed " + _tools_change_detail(p_tool_fp, sig[3]) \
            + f" msg_prefix={shared}"
    if shared == len(p_msgs):
        return f"same+{len(sig[2]) - len(p_msgs)}"
    return f"diff@{shared}"


def is_channel_block(exc: "UpstreamError") -> bool:
    """True when the gateway's prompt fingerprint filter rejected the body."""
    return exc.upstream_status == 400 and any(
        marker in exc.message for marker in CHANNEL_BLOCK_MARKERS)


def _map_error(status: int, raw: bytes) -> UpstreamError:
    message = ""
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                message = str(err.get("message") or "")
            message = message or str(data.get("msg") or data.get("message") or "")
    except Exception:
        pass
    if not message:
        message = raw.decode("utf-8", "replace").strip()[:300] or f"HTTP {status}"
    if status == 429:
        return UpstreamError(message[:500], 429, "rate_limit_error",
                             "rate_limit_exceeded", status)
    if status in (401, 403):
        return UpstreamError(message[:500], 401, "authentication_error",
                             "invalid_api_key", status)
    if status in (400, 404, 405, 409, 413, 422):
        return UpstreamError(message[:500], 400, "invalid_request_error",
                             "upstream_invalid_request", status)
    if status in (408, 504):
        return UpstreamError(message[:500], 504, "server_error",
                             "upstream_timeout", status)
    return UpstreamError(message[:500], 502, "server_error",
                         "upstream_error", status)


class UpstreamStream:
    """Synchronous streaming HTTP response from the upstream chat API."""

    def __init__(self, payload: dict, timeout: int = 300,
                 session_key: str = "default"):
        key, _ = load_api_key()
        if not key:
            raise UpstreamError(
                "API Key not configured. Open the GUI Credentials section or "
                "set WORKBUDDY_API_KEY.", 401, "authentication_error",
                "invalid_api_key")
        parts = urlsplit(UPSTREAM_URL)
        host = parts.hostname or "www.workbuddy.cn"
        path = parts.path or "/v2/chat/completions"
        if parts.query:
            path += "?" + parts.query
        if parts.scheme == "http":
            conn = http.client.HTTPConnection(host, parts.port or 80, timeout=timeout)
        else:
            conn = http.client.HTTPSConnection(
                host, parts.port or 443, timeout=timeout,
                context=ssl.create_default_context())
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        cid = conversation_id(session_key)
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "Accept": "text/event-stream",
            "Connection": "close",
            "X-Conversation-ID": cid,
            "X-Session-ID": cid,
        }
        route_cookie, route_source = resolve_route_cookie(key, session_key)
        if route_cookie:
            headers["Cookie"] = f"{ROUTE_COOKIE}={route_cookie}"
        prefix = _prefix_annotation(payload, session_key)
        log(f"upstream request model={payload.get('model')} "
            f"messages={len(payload.get('messages') or [])} "
            f"tools={len(payload.get('tools') or [])} route={route_source} "
            f"prefix={prefix}")
        self.conn = conn
        self.resp = None
        self._state_lock = threading.Lock()
        self._reading = False
        self._closed = False
        self._sock = None
        try:
            conn.request("POST", path, body=body, headers=headers)
            self._sock = getattr(conn, "sock", None)
            resp = conn.getresponse()
        except socket.timeout as exc:
            self.close()
            raise UpstreamError(f"upstream connection timed out: {exc}", 504,
                                "server_error", "upstream_timeout") from exc
        except Exception as exc:
            self.close()
            raise UpstreamError(f"upstream connection failed: {exc}", 502,
                                "server_error", "upstream_unreachable") from exc
        if resp.status != 200:
            try:
                raw = resp.read(4096)
            except Exception:
                raw = b""
            try:
                resp.close()
            except Exception:
                pass
            self.close()
            raise _map_error(resp.status, raw)
        ctype = (resp.getheader("Content-Type") or "").lower()
        if "application/json" in ctype:
            try:
                raw = resp.read(4096)
            except Exception:
                raw = b""
            self.close()
            raise UpstreamError(
                raw.decode("utf-8", "replace").strip()[:500] or
                "upstream returned JSON instead of an event stream",
                502, "server_error", "upstream_bad_response")
        self.resp = resp
        try:
            set_cookies = resp.headers.get_all("Set-Cookie") or []
        except Exception:
            set_cookies = []
        stored = store_route_cookie(key, session_key, list(set_cookies))
        if stored and stored != route_cookie:
            if route_cookie:
                log(f"upstream route switched route={stored[:8]} "
                    f"previous={route_source}", "WARN")
            else:
                log(f"upstream route assigned route={stored[:8]}")

    def _get_lock(self) -> threading.Lock:
        lock = getattr(self, "_state_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._state_lock = lock
        return lock

    def __iter__(self) -> Iterator[dict]:
        saw_done = False
        lock = self._get_lock()
        resp = getattr(self, "resp", None)
        try:
            if resp is None:
                raise UpstreamError("upstream stream is not open", 502,
                                    "server_error", "upstream_unreachable")
            while True:
                with lock:
                    if getattr(self, "_closed", False):
                        break
                    self._reading = True
                try:
                    line = resp.readline()
                except socket.timeout as exc:
                    raise UpstreamError(f"upstream stream timed out: {exc}", 504,
                                        "server_error", "upstream_timeout") from exc
                except (OSError, ValueError, http.client.HTTPException) as exc:
                    raise UpstreamError(f"upstream stream interrupted: {exc}", 502,
                                        "server_error", "upstream_unreachable") from exc
                finally:
                    with lock:
                        self._reading = False
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text or text.startswith(":"):
                    continue
                if not text.startswith("data:"):
                    continue
                data = text[5:].strip()
                if data == "[DONE]":
                    saw_done = True
                    break
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("error"):
                    err = obj.get("error")
                    msg = err.get("message") if isinstance(err, dict) else str(err)
                    raise UpstreamError(str(msg)[:500], 502, "server_error",
                                        "upstream_stream_error")
                if isinstance(obj, dict):
                    yield obj
            if not saw_done:
                raise UpstreamError(
                    "upstream stream ended before completion ([DONE] missing)",
                    502, "server_error", "upstream_truncated")
        finally:
            self.close()
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass

    def close(self) -> None:
        """Close the stream safely from any thread.

        ``pump_stream`` closes the stream from the event-loop thread to abort a
        client-disconnected request while the worker thread may be blocked in
        ``resp.readline()``. Closing a chunked ``HTTPResponse`` from another
        thread sets ``resp.fp`` to None underneath ``io.BufferedReader.peek``
        (``NoneType.peek`` / ``NoneType.readline``). When a read is in flight
        only the socket is shut down to wake it; the reader thread finishes and
        closes the response itself.
        """
        lock = getattr(self, "_state_lock", None)
        if lock is None:
            resp, self.resp = getattr(self, "resp", None), None
            try:
                if resp is not None:
                    resp.close()
            except Exception:
                pass
            try:
                self.conn.close()
            except Exception:
                pass
            return
        with lock:
            self._closed = True
            resp, self.resp = getattr(self, "resp", None), None
            reading = bool(getattr(self, "_reading", False))
            sock = getattr(self, "_sock", None)
        if resp is not None:
            if reading:
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except (OSError, ValueError):
                        pass
                # The reader thread closes resp and conn once its read returns.
                return
            try:
                resp.close()
            except Exception:
                pass
        try:
            self.conn.close()
        except Exception:
            pass


def open_stream(payload: dict, timeout: int = 300,
                session_key: str = "default") -> UpstreamStream:
    return UpstreamStream(payload, timeout=timeout, session_key=session_key)
