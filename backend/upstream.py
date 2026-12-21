"""Direct WorkBuddy model API client (OpenAI Chat Completions, streaming).

The bridge treats WorkBuddy purely as a model/compute source: it calls the
upstream Chat Completions endpoint with the user's API Key and forwards
streaming chunks. No WorkBuddy CLI agent, tools, or local filesystem state are
involved.
"""
import hashlib
import http.client
import json
import re
import socket
import ssl
import threading
import time
from email.utils import parsedate_to_datetime
from typing import Iterator, Optional
from urllib.parse import urlsplit

from .config import UPSTREAM_URL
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


def _session_bucket(api_key: str, session_key: str) -> str:
    account = hashlib.sha256((api_key or "").encode()).hexdigest()[:10]
    return f"{account}:{session_key or 'default'}"


def get_route_cookie(api_key: str, session_key: str) -> Optional[str]:
    bucket = _session_bucket(api_key, session_key)
    now = time.time()
    with _route_lock:
        entry = _route_jar.get(bucket)
        if not entry:
            return None
        value, expires = entry
        if expires <= now:
            _route_jar.pop(bucket, None)
            return None
        return value


def store_route_cookie(api_key: str, session_key: str,
                       set_cookie_headers: list[str]) -> None:
    for header in set_cookie_headers or []:
        value, expires = _parse_route_cookie(header)
        if not value:
            continue
        bucket = _session_bucket(api_key, session_key)
        with _route_lock:
            if len(_route_jar) >= _MAX_ROUTE_SESSIONS and bucket not in _route_jar:
                # Drop the expiry-nearest entries to keep the jar bounded.
                for stale in sorted(_route_jar, key=lambda k: _route_jar[k][1])[:16]:
                    _route_jar.pop(stale, None)
            _route_jar[bucket] = (value, expires)
        return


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
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "Accept": "text/event-stream",
            "Connection": "close",
        }
        route_cookie = get_route_cookie(key, session_key)
        if route_cookie:
            headers["Cookie"] = f"{ROUTE_COOKIE}={route_cookie}"
        self.conn = conn
        self.resp = None
        try:
            conn.request("POST", path, body=body, headers=headers)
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
        store_route_cookie(key, session_key, list(set_cookies))

    def __iter__(self) -> Iterator[dict]:
        saw_done = False
        try:
            assert self.resp is not None
            while True:
                try:
                    line = self.resp.readline()
                except socket.timeout as exc:
                    raise UpstreamError(f"upstream stream timed out: {exc}", 504,
                                        "server_error", "upstream_timeout") from exc
                except (OSError, ValueError, http.client.HTTPException) as exc:
                    raise UpstreamError(f"upstream stream interrupted: {exc}", 502,
                                        "server_error", "upstream_unreachable") from exc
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

    def close(self) -> None:
        resp, self.resp = self.resp, None
        try:
            if resp is not None:
                resp.close()
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass


def open_stream(payload: dict, timeout: int = 300,
                session_key: str = "default") -> UpstreamStream:
    log(f"upstream request model={payload.get('model')} "
        f"messages={len(payload.get('messages') or [])} "
        f"tools={len(payload.get('tools') or [])}")
    return UpstreamStream(payload, timeout=timeout, session_key=session_key)
