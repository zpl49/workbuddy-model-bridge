"""HTTP server: static GUI assets, admin API, and OpenAI-compatible endpoints.

WorkBuddy is used strictly as the upstream model engine (streaming Chat
Completions). Codex keeps its own agent loop, tools and approvals while talking
to this bridge through the OpenAI Responses API.
"""
import asyncio
import json
import os
import threading
import time
import urllib.error
import uuid
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs

from . import free_quota, models as models_mod, quota, quota_history, streaming, translate, upstream
from .config import (DEFAULT_MODELS, EFFORTS, FRONTEND_DIR, GUI_BUILD,
                     MODELS_FILE, MODELS_SYNC_INTERVAL_S, UPSTREAM_URL)
from .credentials import delete_api_key, load_api_key, mask_key, save_api_key
from .diagnose import run_diagnose
from .models import (load_models, reset_cache, save_models as persist_models,
                     upstream_catalogue)
from .protocol import SSEEncoder, api_error, chat_usage, response_base, response_usage
from .registry import write_registry
from .stats import RequestRecord, Stats, apply_upstream
from .util import log, now_iso

NO_CACHE = "no-store, no-cache, must-revalidate, max-age=0"


class Bridge:
    def __init__(self, args):
        self.args = args
        self.started_at = int(time.time())
        self.instance_id = uuid.uuid4().hex[:12]
        self.stats = Stats()
        self.quota_history = quota_history.UsageHistory()
        self.quota = quota.QuotaTracker(history=self.quota_history)
        self.free_quota = free_quota.FreeQuotaTracker()
        self.port = args.port
        self.base_url = f"http://127.0.0.1:{args.port}/v1"
        self._models_lock = threading.RLock()
        # Exposed list: user-configured (models.json), never overwritten by
        # background upstream refreshes.
        self.models_file = Path(getattr(args, "models_file", None) or MODELS_FILE)
        had_file = self.models_file.exists()
        self.models: list[dict] = load_models(self.models_file)
        self.models_rev = 1
        self._models_disk_sig = self._stat_models_file()
        self.upstream_models: list[dict] = []
        self.models_meta: dict = {"source": "none", "fetched_at": None, "error": None}
        self._catalogue_stop = threading.Event()
        self._catalogue_thread: Optional[threading.Thread] = None
        self._models_provisional = not had_file
        self.refresh_upstream(force=True)
        if not had_file and self.upstream_models and self.models_meta.get("source") == "account":
            # Seed from the real account catalogue only; a product.json fallback
            # must never become the persisted exposed list.
            self.save_models(list(self.upstream_models), provisional=True)
        self._start_catalogue_loop()

    # ---- live upstream catalogue (dropdown source only) ------------------

    def refresh_upstream(self, force: bool = False) -> dict:
        """Sync the live upstream catalogue into memory for the GUI dropdown."""
        cat = upstream_catalogue(refresh=force)
        with self._models_lock:
            self.upstream_models = cat.get("models") or []
            self.models_meta = {
                "source": cat.get("source"),
                "fetched_at": cat.get("fetched_at"),
                "error": cat.get("error"),
            }
        return cat

    def _stat_models_file(self):
        try:
            st = self.models_file.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def sync_models_from_disk(self) -> None:
        """Pick up external edits to models.json made outside the HTTP API."""
        with self._models_lock:
            sig = self._stat_models_file()
            if sig == self._models_disk_sig:
                return
            self._models_disk_sig = sig
            if sig is None:
                self._models_provisional = True
                return
            loaded = load_models(self.models_file)
            if isinstance(loaded, list) and loaded:
                self.models = loaded
                self._models_provisional = False
                self.models_rev += 1
                write_registry(self.port, os.getpid(), [m["id"] for m in self.models])
                log(f"models.json changed on disk: reloaded {len(loaded)} models")

    def save_models(self, models: list[dict], provisional: bool = False) -> None:
        with self._models_lock:
            self.models = models
            persist_models(models, self.models_file)
            self._models_disk_sig = self._stat_models_file()
            self._models_provisional = provisional
            self.models_rev += 1
            write_registry(self.port, os.getpid(), [m["id"] for m in models])

    def models_state(self) -> dict:
        return {"models": self.models, "models_rev": self.models_rev,
                "instance_id": self.instance_id}

    def _start_catalogue_loop(self) -> None:
        if self._catalogue_thread and self._catalogue_thread.is_alive():
            return
        self._catalogue_stop.clear()
        self._catalogue_thread = threading.Thread(
            target=self._catalogue_loop, name="model-catalogue-sync", daemon=True)
        self._catalogue_thread.start()

    def _catalogue_loop(self) -> None:
        while not self._catalogue_stop.wait(max(1.0, MODELS_SYNC_INTERVAL_S)):
            try:
                self.refresh_upstream()
            except Exception as exc:
                log(f"model catalogue sync failed: {exc}", "WARN")

    def stop_catalogue_loop(self) -> None:
        self._catalogue_stop.set()

    # ---- helpers -------------------------------------------------------

    def resolve_model(self, requested: Optional[str]) -> str:
        """Map an exposed model id to the upstream model id."""
        requested = (requested or "").strip() or "auto"
        for model in self.models:
            if model.get("id") == requested:
                real = model.get("real_model")
                return real if real not in (None, "", "auto") else model.get("id")
        if requested == "auto":
            if self.models:
                first = self.models[0]
                real = first.get("real_model")
                return real if real not in (None, "", "auto") else first.get("id")
            return "default"
        return requested

    def _quota_snapshot(self, range_key: str) -> dict:
        snap = self.quota.snapshot(range_key)
        snap["free_quota"] = self.free_quota.current()
        snap["free_quota_meta"] = self.free_quota.meta()
        return snap

    def _asset(self, name: str) -> Optional[bytes]:
        path = FRONTEND_DIR / name
        if not path.exists():
            return None
        data = path.read_bytes()
        if name.endswith(".html"):
            data = data.replace(b"__GUI_BUILD__", GUI_BUILD.encode())
        return data

    # ---- HTTP transport -------------------------------------------------

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readline(), timeout=10)
            if not raw_head:
                return
            parts = raw_head.decode(errors="replace").strip().split(" ")
            if len(parts) < 2:
                return
            method, path = parts[0], parts[1]

            headers: dict[str, str] = {}
            while True:
                raw_line = await reader.readline()
                if raw_line in (b"\r\n", b"\n", b""):
                    break
                if b":" in raw_line:
                    k, v = raw_line.decode(errors="replace").split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            length = int(headers.get("content-length", "0") or 0)
            raw_body = await reader.readexactly(length) if length else b""
            try:
                body = json.loads(raw_body) if raw_body else {}
            except json.JSONDecodeError:
                body = {}

            status, payload, ctype = await self.route(method, path, body, headers)

            if ctype == "text/event-stream" and callable(payload):
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Cache-Control: no-cache\r\n"
                    b"X-Accel-Buffering: no\r\n"
                    b"Access-Control-Allow-Origin: *\r\n"
                    b"Connection: close\r\n\r\n")
                await writer.drain()
                gen = payload()
                try:
                    async for chunk in gen:
                        writer.write(chunk)
                        await writer.drain()
                except (ConnectionResetError, BrokenPipeError):
                    pass
                except Exception as exc:
                    log(f"stream failed: {exc}", "ERROR")
                finally:
                    try:
                        await gen.aclose()
                    except Exception:
                        pass
            else:
                data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
                writer.write((
                    f"HTTP/1.1 {status} {'OK' if status < 400 else 'ERROR'}\r\n"
                    f"Content-Type: {ctype}\r\n"
                    f"Content-Length: {len(data)}\r\n"
                    f"Cache-Control: {NO_CACHE}\r\n"
                    "Pragma: no-cache\r\n"
                    "Expires: 0\r\n"
                    "Access-Control-Allow-Origin: *\r\n"
                    "Connection: close\r\n\r\n").encode())
                writer.write(data)
                await writer.drain()
        except asyncio.CancelledError:
            raise
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception as exc:
            log(f"request handler error: {exc}", "ERROR")
            try:
                data = json.dumps(api_error(str(exc))).encode()
                writer.write((
                    "HTTP/1.1 500 ERROR\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n").encode())
                writer.write(data)
                await writer.drain()
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    # ---- routing --------------------------------------------------------

    async def route(self, method: str, path: str, body: dict, headers: dict) -> tuple[int, Any, str]:
        p = path.split("?", 1)[0]
        query = parse_qs(path.split("?", 1)[1]) if "?" in path else {}

        if method == "GET" and p == "/health":
            key, _ = load_api_key()
            return 200, {
                "status": "ok",
                "instance_id": self.instance_id,
                "service": "workbuddy-model-bridge",
                "mode": "upstream",
                "pid": os.getpid(),
                "uptime_s": int(time.time() - self.started_at),
                "upstream": UPSTREAM_URL,
                "key_configured": bool(key),
                "models": [m["id"] for m in self.models],
                "stats": self.stats.summary(),
            }, "application/json"

        if method == "GET" and p == "/stats":
            from_ts = to_ts = None
            if "from" in query or "to" in query:
                try:
                    from_ts = float(query["from"][0]) if "from" in query else None
                    to_ts = float(query["to"][0]) if "to" in query else None
                except ValueError:
                    return 400, api_error("invalid from/to timestamp"), "application/json"
            local = self.stats.summary_range(from_ts, to_ts)
            # Account-synced usage (everything workbuddy.cn lists for this
            # account) is attached alongside the local bridge summary so the
            # GUI can show both without dropping either source.
            try:
                if self.quota_history.status().get("available"):
                    local["account"] = self.quota_history.account_stats(from_ts, to_ts)
                else:
                    local["account"] = None
            except Exception as exc:
                log(f"account stats failed: {exc}", "WARN")
                local["account"] = None
            # Hy4 Flash free quota: persisted latest sample, refreshed by a
            # non-blocking minimal probe whenever the cached value is stale.
            try:
                fq = self.free_quota.current()
                if fq:
                    local["free_quota"] = fq
                local["free_quota_meta"] = self.free_quota.meta()
                self.free_quota.maybe_refresh()
            except Exception as exc:
                log(f"free quota attach failed: {exc}", "WARN")
            return 200, local, "application/json"

        if method == "GET" and p == "/api/quota":
            range_key = (query.get("range") or [quota.DEFAULT_RANGE])[0]
            refresh = (query.get("refresh") or ["0"])[0] in ("1", "true", "yes")
            try:
                if refresh:
                    await asyncio.to_thread(self.quota.poll_once)
                else:
                    await asyncio.to_thread(self.quota.ensure_live)
                return 200, self._quota_snapshot(range_key), "application/json"
            except ValueError as exc:
                return 400, api_error(str(exc), "invalid_request_error", "invalid_range"), "application/json"

        if method == "POST" and p == "/api/quota/refresh":
            range_key = (query.get("range") or [quota.DEFAULT_RANGE])[0]
            await asyncio.to_thread(self.quota.poll_once)
            self.quota_history.kick()
            try:
                await asyncio.to_thread(self.free_quota.refresh_now)
            except Exception as exc:
                log(f"free quota refresh failed: {exc}", "WARN")
            try:
                return 200, self._quota_snapshot(range_key), "application/json"
            except ValueError as exc:
                return 400, api_error(str(exc), "invalid_request_error", "invalid_range"), "application/json"

        if method == "GET" and p == "/api/quota/history":
            return 200, self.quota_history.status(), "application/json"

        if method == "POST" and p == "/api/quota/history/sync":
            range_key = (query.get("range") or [quota.DEFAULT_RANGE])[0]
            full = (query.get("full") or ["0"])[0] in ("1", "true", "yes")
            try:
                await asyncio.to_thread(self.quota.sync_history, full)
            except ValueError as exc:
                return 400, api_error(str(exc), "invalid_request_error", "invalid_range"), "application/json"
            try:
                return 200, self._quota_snapshot(range_key), "application/json"
            except ValueError as exc:
                return 400, api_error(str(exc), "invalid_request_error", "invalid_range"), "application/json"

        if method == "POST" and p == "/api/quota/auth":
            range_key = (query.get("range") or [quota.DEFAULT_RANGE])[0]
            cookie = body.get("cookie") if isinstance(body, dict) else None
            if not isinstance(cookie, str) or not cookie.strip():
                return 400, api_error("cookie is required", "invalid_request_error", "quota_auth"), "application/json"
            try:
                await asyncio.to_thread(self.quota_history.set_cookie_and_sync, cookie, "manual")
            except ValueError as exc:
                return 400, api_error(str(exc), "invalid_request_error", "quota_auth"), "application/json"
            except Exception as exc:
                return 502, api_error(str(exc)[:300], "api_error", "quota_history_sync"), "application/json"
            try:
                return 200, self._quota_snapshot(range_key), "application/json"
            except ValueError as exc:
                return 400, api_error(str(exc), "invalid_request_error", "invalid_range"), "application/json"

        if method == "POST" and p == "/api/quota/auth/auto":
            range_key = (query.get("range") or [quota.DEFAULT_RANGE])[0]
            res = await asyncio.to_thread(self.quota_history.auto_connect)
            if not res.get("ok"):
                return 400, api_error(str(res.get("error") or "自动连接失败"),
                                      "invalid_request_error", "quota_auth"), "application/json"
            log(f"quota history auto-connected source={res.get('source')}")
            try:
                return 200, self._quota_snapshot(range_key), "application/json"
            except ValueError as exc:
                return 400, api_error(str(exc), "invalid_request_error", "invalid_range"), "application/json"

        if method == "POST" and p == "/api/quota/auth/import-chrome":
            # Legacy alias for the automatic local login-state import.
            range_key = (query.get("range") or [quota.DEFAULT_RANGE])[0]
            res = await asyncio.to_thread(self.quota_history.auto_connect)
            if not res.get("ok"):
                return 400, api_error(str(res.get("error") or "自动连接失败"),
                                      "invalid_request_error", "quota_auth"), "application/json"
            try:
                return 200, self._quota_snapshot(range_key), "application/json"
            except ValueError as exc:
                return 400, api_error(str(exc), "invalid_request_error", "invalid_range"), "application/json"

        if method == "POST" and p == "/api/quota/auth/browser-login":
            state = await asyncio.to_thread(self.quota_history.start_browser_login)
            if state.get("state") == "failed" and not state.get("browser"):
                return 400, api_error(str(state.get("error") or "无法打开登录窗口"),
                                      "invalid_request_error", "quota_login"), "application/json"
            return 200, {"ok": True, "login": state}, "application/json"

        if method == "GET" and p == "/api/quota/auth/sources":
            info = await asyncio.to_thread(self.quota_history.refresh_sources)
            return 200, info, "application/json"

        if method in ("GET", "HEAD") and p in ("/", "/gui", "/index.html"):
            html = self._asset("index.html")
            if html is None:
                return 500, api_error("frontend/index.html missing"), "application/json"
            return 200, html, "text/html; charset=utf-8"

        if method == "GET" and p == "/style.css":
            css = self._asset("style.css")
            if css is None:
                return 404, api_error("style.css missing"), "application/json"
            return 200, css, "text/css; charset=utf-8"

        if method == "GET" and p == "/app.js":
            js = self._asset("app.js")
            if js is None:
                return 404, api_error("app.js missing"), "application/json"
            return 200, js, "application/javascript; charset=utf-8"

        if method == "GET" and p == "/api/config":
            self.sync_models_from_disk()
            return 200, {
                "base_url": self.base_url,
                "endpoints": {
                    "chat": f"{self.base_url}/chat/completions",
                    "responses": f"{self.base_url}/responses",
                    "models": f"{self.base_url}/models",
                },
                "port": self.port,
                "upstream": UPSTREAM_URL,
                "efforts": list(EFFORTS),
                "models": self.models,
                "models_rev": self.models_rev,
                "instance_id": self.instance_id,
                "models_meta": self.models_meta,
                "models_provisional": self._models_provisional,
            }, "application/json"

        if method == "GET" and p == "/api/upstream-models":
            refresh = (query.get("refresh") or ["0"])[0] in ("1", "true", "yes")
            cat = self.refresh_upstream(force=refresh)
            return 200, {
                "object": "list", "data": cat["models"], "source": cat["source"],
                "fetched_at": cat["fetched_at"], "error": cat["error"],
            }, "application/json"

        if method == "POST" and p == "/api/models":
            models = body.get("models")
            if not isinstance(models, list) or not models:
                return 400, api_error("models must be a non-empty array", "invalid_request_error", "invalid_type"), "application/json"
            for m in models:
                if not isinstance(m, dict) or not str(m.get("id") or "").strip():
                    return 400, api_error("every model needs an id", "invalid_request_error", "invalid_type"), "application/json"
            self.sync_models_from_disk()
            with self._models_lock:
                inst = body.get("instance_id")
                base_rev = body.get("base_rev")
                conflict = None
                if inst and inst != self.instance_id:
                    conflict = "service restarted; models were changed elsewhere"
                elif base_rev is not None and base_rev != self.models_rev:
                    conflict = "models changed since this page loaded"
                if conflict:
                    payload = api_error(conflict, "invalid_request_error", "model_conflict")
                    payload.update(self.models_state())
                    payload["conflict"] = True
                    return 409, payload, "application/json"
                self.save_models(models)
            log(f"models updated: {[m.get('id') for m in models]}")
            return 200, {"ok": True, **self.models_state()}, "application/json"

        if method == "GET" and p == "/api/key-status":
            key, source = load_api_key()
            return 200, {
                "configured": bool(key),
                "masked": mask_key(key) if key else "",
                "source": source,
            }, "application/json"

        if method == "POST" and p == "/api/key":
            key = body.get("key", "")
            if not isinstance(key, str) or not key.strip():
                return 400, api_error("key is required", "invalid_request_error", "missing_key"), "application/json"
            key = key.strip()
            # Pre-validate against upstream BEFORE touching the saved key, so a
            # typo or expired key never overwrites a working configuration.
            try:
                verified_models = await asyncio.to_thread(
                    models_mod.verify_api_key, key, 10.0)
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    return 401, api_error(
                        "API Key 无效或已过期（上游鉴权拒绝 401/403），未保存",
                        "authentication_error", "invalid_api_key"), "application/json"
                return 502, api_error(
                    f"Key 校验失败：上游返回 HTTP {exc.code}，未保存",
                    "api_error", "key_verify_failed"), "application/json"
            except Exception as exc:
                return 502, api_error(
                    f"Key 校验网络请求失败：{str(exc)[:160]}，未保存",
                    "api_error", "key_verify_failed"), "application/json"
            masked = save_api_key(key)
            models_mod.cache_account_models(verified_models or [], key)
            log(f"API key verified and saved: {masked}")
            cat = {"models": verified_models or [], "source": "account"}
            with self._models_lock:
                self.upstream_models = list(verified_models or [])
                self.models_meta = {"source": "account", "fetched_at": time.time(), "error": None}
                # Upgrade a provisional list (placeholder / auto-seed, never edited
                # by the user) to the real account catalogue. Never overwrite a
                # user-curated models.json.
                provisional = self._models_provisional
            if provisional and cat["models"]:
                self.save_models(list(cat["models"]), provisional=False)
            return 200, {"ok": True, "masked": masked, "verified": True,
                         "models_synced": provisional and bool(cat["models"])}, "application/json"

        if method == "DELETE" and p == "/api/key":
            deleted = delete_api_key()
            try:
                await asyncio.to_thread(self.refresh_upstream, True)
            except Exception as exc:
                log(f"upstream refresh after key delete failed: {exc}", "WARN")
            env_key = os.environ.get("WORKBUDDY_API_KEY", "").strip()
            if not env_key:
                reset_cache()
                self.refresh_upstream(force=True)
            log("API key deleted")
            return 200, {
                "ok": True,
                "deleted": deleted,
                "env_source_remains": bool(env_key),
            }, "application/json"

        if method == "POST" and p == "/api/diagnose":
            return 200, await run_diagnose(self.models), "application/json"

        if method == "GET" and p in ("/v1/models", "/models"):
            self.sync_models_from_disk()
            return 200, {
                "object": "list",
                "data": [{
                    "id": m["id"], "object": "model", "created": self.started_at,
                    "owned_by": "workbuddy",
                    "context_window": m.get("context_window", 200000),
                    "capabilities": m.get("capabilities", []),
                } for m in self.models],
            }, "application/json"

        if method == "POST" and p in ("/v1/chat/completions", "/chat/completions"):
            return await self.handle_chat(body, "/v1/chat/completions")

        if method == "POST" and p in ("/v1/responses", "/responses"):
            return await self.handle_responses(body)

        return 404, api_error(f"unknown endpoint {p}", "invalid_request_error", "unknown_endpoint"), "application/json"

    # ---- model invocation ------------------------------------------------

    def _record(self, req_id: str, model_req: str, real: Optional[str],
                effort: Optional[str], endpoint: str,
                streaming: bool = False) -> RequestRecord:
        return RequestRecord(
            request_id=req_id, ts=now_iso(), model=model_req,
            real_model=real, effort=effort, status="ok", latency_ms=0,
            endpoint=endpoint, streaming=streaming,
        )

    async def _open_upstream(self, payload: dict,
                             session_key: str = "default") -> upstream.UpstreamStream:
        attempts = max(1, int(self.args.retries) + 1)
        last: Optional[upstream.UpstreamError] = None
        neutralized = False
        attempt = 0
        while attempt < attempts:
            try:
                return await asyncio.to_thread(
                    upstream.open_stream, payload, self.args.timeout, session_key)
            except upstream.UpstreamError as exc:
                last = exc
                if upstream.is_channel_block(exc) and not neutralized:
                    neutralized = True
                    alt = translate.neutralize_payload(payload)
                    if alt is not None:
                        payload = alt
                        log("upstream prompt filter hit; retrying with neutralized system prompt", "WARN")
                        continue
                if attempt + 1 >= attempts or not exc.retryable:
                    raise
                attempt += 1
                log(f"upstream retry {attempt}/{attempts - 1}: {exc.message[:160]}", "WARN")
                await asyncio.sleep(0.5 * attempt)
        raise last  # type: ignore[misc]

    @staticmethod
    def _session_key(body: dict) -> str:
        """Stable per-conversation key for upstream cache affinity."""
        key = body.get("prompt_cache_key")
        if isinstance(key, str) and key.strip():
            return key.strip()
        meta = body.get("client_metadata")
        if isinstance(meta, dict):
            for name in ("x-codex-turn-metadata", "x-codex-session-id"):
                raw = meta.get(name)
                if not isinstance(raw, str):
                    continue
                try:
                    decoded = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if isinstance(decoded, dict):
                    sid = decoded.get("session_id") or decoded.get("sessionId")
                    if sid:
                        return str(sid)
        user = body.get("user")
        if isinstance(user, str) and user.strip():
            return user.strip()
        return "default"

    @staticmethod
    def _info_from_agg(agg: dict, request_id: str, effort: Optional[str]) -> dict:
        usage, credit, credit_status = translate.usage_from_upstream(agg.get("usage_raw"))
        return {
            "usage": usage, "credits": credit, "credit_status": credit_status,
            "finish_reason": agg.get("finish_reason") or "",
            "upstream_id": agg.get("upstream_id") or "",
            "upstream_model": agg.get("upstream_model") or "",
            "free_quota": translate.quota_from_upstream(agg.get("usage_raw")),
            "billing": translate.billing_from_upstream(agg.get("usage_raw")),
            "error": None, "ttft_ms": 0, "completed": True,
            "request_id": request_id, "effort": effort,
        }

    def _finalize(self, rec: RequestRecord, info: dict, t0: float,
                  closed_early: bool = False) -> None:
        rec.latency_ms = max(1, int((time.time() - t0) * 1000))
        apply_upstream(rec, info)
        if closed_early and not rec.error:
            rec.status = "error"
            rec.error = "client disconnected"
        self.stats.add(rec)
        if rec.free_quota:
            try:
                self.free_quota.record(rec.free_quota, "request")
            except Exception as exc:
                log(f"free quota record failed: {exc}", "WARN")
        if rec.credits or rec.status != "ok":
            self.quota.kick()
        usage = rec.usage
        log(f"{rec.request_id} {rec.endpoint} model={rec.model}→{rec.real_model} "
            f"effort={rec.effort} in={usage['input_tokens']} "
            f"cache={usage['cache_read_input_tokens']} out={usage['output_tokens']} "
            f"credits={rec.credits:g}"
            + (f" orig={rec.original_credit:g}" if rec.original_credit else "")
            + f" ttft={rec.ttft_ms}ms {rec.latency_ms}ms "
            f"{rec.status}" + (f" ({rec.error[:120]})" if rec.error else ""))

    def _fail_open(self, rec: RequestRecord, t0: float, exc: BaseException) -> tuple[int, Any, str]:
        if isinstance(exc, upstream.UpstreamError):
            status, payload, ctype = exc.status, api_error(exc.message, exc.etype, exc.code), "application/json"
        else:
            status, payload, ctype = 502, api_error(str(exc)), "application/json"
        rec.status = "error"
        rec.error = str(exc)
        self._finalize(rec, {"error": str(exc)}, t0)
        return status, payload, ctype

    def _bridge_meta(self, rec: RequestRecord, usage: dict) -> dict:
        inp = int(usage.get("input_tokens") or 0)
        cached = int(usage.get("cache_read_input_tokens") or 0)
        return {
            "request_id": rec.request_id,
            "real_model": rec.real_model,
            "effort": rec.effort,
            "duration_ms": rec.latency_ms,
            "ttft_ms": rec.ttft_ms,
            "credits": rec.credits,
            "credit_status": rec.credit_status,
            "cache_hit_rate_pct": round(cached / inp * 100, 2) if inp else 0,
            "reasoning_tokens": int(usage.get("reasoning_tokens") or 0),
            "finish_reason": rec.finish_reason,
            "upstream_id": rec.upstream_id,
        }

    # ---- /v1/chat/completions -------------------------------------------

    async def handle_chat(self, body: dict, endpoint: str = "/v1/chat/completions") -> tuple[int, Any, str]:
        requested = body.get("model") or "auto"
        real = self.resolve_model(requested)
        effort = translate.map_effort(body)
        stream_flag = bool(body.get("stream"))
        req_id = f"cb_{uuid.uuid4().hex[:12]}"
        t0 = time.time()
        rec = self._record(req_id, requested, real, effort, endpoint, streaming=stream_flag)
        payload = translate.chat_to_upstream(body, real)
        session_key = self._session_key(body)
        try:
            stream = await self._open_upstream(payload, session_key)
        except Exception as exc:
            return self._fail_open(rec, t0, exc)

        if stream_flag:
            info: dict = {}
            self.quota.kick()
            return 200, lambda: self._chat_stream(rec, stream, body, real, info, t0), "text/event-stream"

        try:
            agg = await asyncio.to_thread(translate.aggregate_chat, stream)
        except Exception as exc:
            return self._fail_open(rec, t0, exc)
        info = self._info_from_agg(agg, req_id, effort)
        self._finalize(rec, info, t0)
        message: dict = {"role": "assistant", "content": agg["text"]}
        if agg["reasoning"]:
            message["reasoning_content"] = agg["reasoning"]
        if agg["tool_calls"]:
            message["tool_calls"] = agg["tool_calls"]
            if not agg["text"]:
                message["content"] = None
        resp = {
            "id": f"chatcmpl-{req_id}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": rec.real_model or real,
            "choices": [{
                "index": 0, "message": message,
                "finish_reason": info["finish_reason"] or "stop",
            }],
            "usage": chat_usage(info["usage"]),
            "workbuddy_bridge": self._bridge_meta(rec, info["usage"]),
        }
        return 200, resp, "application/json"

    async def _chat_stream(self, rec: RequestRecord, stream: upstream.UpstreamStream,
                           body: dict, model_out: str, info: dict, t0: float):
        sync_gen = streaming.chat_sse(body, model_out, iter(stream), info,
                                      request_id=rec.request_id, effort=rec.effort)
        pump = streaming.pump_stream(sync_gen, stream)
        try:
            async for chunk in pump:
                yield chunk
        finally:
            try:
                await pump.aclose()
            except Exception:
                pass
            self._finalize(rec, info, t0, closed_early=not info.get("completed"))

    # ---- /v1/responses --------------------------------------------------

    async def handle_responses(self, body: dict, endpoint: str = "/v1/responses") -> tuple[int, Any, str]:
        if body.get("previous_response_id"):
            return 400, api_error(
                "previous_response_id is not supported; send the full input history in each request",
                "invalid_request_error", "unsupported_parameter"), "application/json"
        requested = body.get("model") or "auto"
        real = self.resolve_model(requested)
        effort = translate.map_effort(body)
        stream_flag = bool(body.get("stream"))
        req_id = f"cb_{uuid.uuid4().hex[:12]}"
        t0 = time.time()
        rec = self._record(req_id, requested, real, effort, endpoint, streaming=stream_flag)
        payload, registry = translate.responses_to_chat(body, real)
        session_key = self._session_key(body)
        try:
            stream = await self._open_upstream(payload, session_key)
        except Exception as exc:
            return self._fail_open(rec, t0, exc)

        if stream_flag:
            info: dict = {}
            self.quota.kick()
            log(f"stream request id={req_id} model={requested}→{real} include={body.get('include')}")
            return 200, lambda: self._responses_stream(
                rec, stream, body, real, registry, info, t0), "text/event-stream"

        try:
            agg = await asyncio.to_thread(translate.aggregate_chat, stream)
        except Exception as exc:
            return self._fail_open(rec, t0, exc)
        info = self._info_from_agg(agg, req_id, effort)
        self._finalize(rec, info, t0)
        resp = response_base(body, f"resp_{uuid.uuid4().hex[:16]}", rec.real_model or real)
        resp["output"] = self._responses_output(agg, registry)
        resp["usage"] = response_usage(info["usage"])
        if info["finish_reason"] == "length":
            resp["status"] = "incomplete"
            resp["incomplete_details"] = {"reason": "max_output_tokens"}
        resp["workbuddy_bridge"] = self._bridge_meta(rec, info["usage"])
        return 200, resp, "application/json"

    @staticmethod
    def _responses_output(agg: dict, registry: dict) -> list[dict]:
        output: list[dict] = []
        if agg.get("reasoning"):
            output.append({
                "type": "reasoning", "id": f"rs_{uuid.uuid4().hex[:16]}",
                "status": "completed",
                "summary": [{"type": "summary_text", "text": agg["reasoning"]}],
            })
        if agg.get("text"):
            output.append({
                "type": "message", "id": f"msg_{uuid.uuid4().hex[:16]}",
                "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": agg["text"],
                             "annotations": [], "logprobs": []}],
            })
        for tc in agg.get("tool_calls") or []:
            name = tc["function"]["name"]
            arguments = tc["function"]["arguments"]
            meta = registry.get(name, {"kind": "function", "name": name, "namespace": None})
            if meta["kind"] == "custom":
                output.append({
                    "type": "custom_tool_call", "id": f"ctc_{uuid.uuid4().hex[:16]}",
                    "call_id": tc["id"], "name": meta["name"],
                    "input": translate.custom_tool_input(arguments),
                    "status": "completed",
                })
            else:
                item = {
                    "type": "function_call", "id": f"fc_{uuid.uuid4().hex[:16]}",
                    "call_id": tc["id"], "name": meta["name"],
                    "arguments": arguments, "status": "completed",
                }
                if meta.get("namespace"):
                    item["namespace"] = meta["namespace"]
                output.append(item)
        return output

    async def _responses_stream(self, rec: RequestRecord, stream: upstream.UpstreamStream,
                                body: dict, model_out: str, registry: dict,
                                info: dict, t0: float):
        sse = SSEEncoder()
        sync_gen = streaming.responses_sse(
            body, model_out, registry, iter(stream), info, sse,
            request_id=rec.request_id, effort=rec.effort)
        pump = streaming.pump_stream(sync_gen, stream)
        try:
            async for chunk in pump:
                yield chunk
        finally:
            try:
                await pump.aclose()
            except Exception:
                pass
            self._finalize(rec, info, t0, closed_early=not info.get("completed"))
