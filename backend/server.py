"""HTTP server: static GUI assets, admin API, and OpenAI-compatible endpoints."""
import asyncio
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from . import privacy
from .cli import (
    RateLimitError, call_codebuddy, cli_cmd, cli_env, feed_event, new_feedback,
)
from .config import CLI_BIN, EFFORTS, FRONTEND_DIR, GUI_BUILD, MODELS_FILE
from .credentials import delete_api_key, load_api_key, mask_key, save_api_key
from .diagnose import run_diagnose
from .models import load_models, save_models, upstream_models
from .protocol import (
    SSEEncoder, api_error, chat_usage, extract_messages, map_effort,
    response_base, response_usage,
)
from .registry import write_registry
from .stats import RequestRecord, Stats, apply_meta
from .util import empty_usage, log, now_iso

NO_CACHE = "no-store, no-cache, must-revalidate, max-age=0"


class Bridge:
    def __init__(self, args):
        self.args = args
        self.started_at = int(time.time())
        self.stats = Stats()
        self.models_file = Path(args.models_file) if args.models_file else MODELS_FILE
        self.models = load_models(self.models_file)
        self.port = args.port
        self.base_url = f"http://127.0.0.1:{args.port}/v1"

    # ---- helpers -------------------------------------------------------

    def resolve_model(self, requested: Optional[str]) -> Optional[str]:
        """Map an exposed model id to the CLI --model value."""
        requested = requested or "auto"
        for model in self.models:
            if model["id"] == requested:
                real = model.get("real_model")
                return None if real in (None, "auto", "") else real
        return None if requested in (None, "auto", "") else requested

    def save_models(self, models: list[dict]) -> None:
        self.models = models
        save_models(models, self.models_file)
        write_registry(self.port, os.getpid(), [m["id"] for m in models])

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
                    b"Connection: close\r\n"
                    b"Access-Control-Allow-Origin: *\r\n"
                    b"X-Accel-Buffering: no\r\n\r\n")
                await writer.drain()
                async for chunk in payload():
                    writer.write(chunk)
                    await writer.drain()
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

        if method == "GET" and p == "/health":
            return 200, {
                "status": "ok",
                "service": "codebuddy-bridge",
                "pid": os.getpid(),
                "cli": CLI_BIN,
                "cli_exists": os.path.exists(CLI_BIN),
                "uptime_s": int(time.time() - self.started_at),
                "models": [m["id"] for m in self.models],
                "privacy": privacy.is_enabled(),
                "stats": self.stats.summary(),
            }, "application/json"

        if method == "GET" and p == "/stats":
            return 200, self.stats.summary(), "application/json"

        if method == "GET" and p == "/api/privacy":
            return 200, privacy.status(), "application/json"

        if method == "POST" and p == "/api/privacy":
            enabled = body.get("enabled")
            if not isinstance(enabled, bool):
                return 400, api_error("enabled must be a boolean", "invalid_request_error", "invalid_type"), "application/json"
            value = privacy.set_enabled(enabled)
            return 200, {"ok": True, "enabled": value}, "application/json"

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
            return 200, {
                "base_url": self.base_url,
                "endpoints": {
                    "chat": f"{self.base_url}/chat/completions",
                    "responses": f"{self.base_url}/responses",
                    "models": f"{self.base_url}/models",
                },
                "port": self.port,
                "cli": CLI_BIN,
                "efforts": list(EFFORTS),
                "privacy": privacy.is_enabled(),
                "models": self.models,
            }, "application/json"

        if method == "GET" and p == "/api/upstream-models":
            return 200, {"object": "list", "data": upstream_models()}, "application/json"

        if method == "POST" and p == "/api/models":
            models = body.get("models")
            if not isinstance(models, list):
                return 400, api_error("models must be an array", "invalid_request_error", "invalid_type"), "application/json"
            self.save_models(models)
            log(f"models updated: {[m.get('id') for m in models]}")
            return 200, {"ok": True, "models": self.models}, "application/json"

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
            masked = save_api_key(key)
            log(f"API key saved: {masked}")
            return 200, {"ok": True, "masked": masked}, "application/json"

        if method == "DELETE" and p == "/api/key":
            deleted = delete_api_key()
            env_key = os.environ.get("CODEBUDDY_API_KEY", "").strip()
            log("API key deleted")
            return 200, {
                "ok": True,
                "deleted": deleted,
                "env_source_remains": bool(env_key),
            }, "application/json"

        if method == "POST" and p == "/api/diagnose":
            return 200, await run_diagnose(self.models), "application/json"

        if method == "GET" and p in ("/v1/models", "/models"):
            return 200, {
                "object": "list",
                "data": [{
                    "id": m["id"], "object": "model", "created": self.started_at,
                    "owned_by": "codebuddy",
                    "context_window": m.get("context_window", 200000),
                    "capabilities": m.get("capabilities", []),
                } for m in self.models],
            }, "application/json"

        if method == "POST" and p in ("/v1/chat/completions", "/chat/completions"):
            endpoint = "/v1/chat/completions"
            return await self.handle_chat(body, endpoint)

        if method == "POST" and p in ("/v1/responses", "/responses"):
            endpoint = "/v1/responses"
            if body.get("stream"):
                log(f"stream request model={body.get('model')} include={body.get('include')}")
                return 200, lambda: self.stream_responses(body, endpoint), "text/event-stream"
            return await self.handle_responses(body, endpoint)

        return 404, api_error(f"unknown endpoint {p}", "invalid_request_error", "unknown_endpoint"), "application/json"

    # ---- model invocation ------------------------------------------------

    def _record(self, req_id: str, model_req: str, real: Optional[str],
                effort: Optional[str], endpoint: str = "",
                streaming: bool = False) -> RequestRecord:
        return RequestRecord(
            request_id=req_id, ts=now_iso(), model=model_req,
            real_model=real, effort=effort, status="ok", latency_ms=0,
            endpoint=endpoint, streaming=streaming,
        )

    async def _invoke(self, body: dict, endpoint: str) -> tuple[int, Any, str, RequestRecord]:
        system, prompt = extract_messages(body)
        model_req = body.get("model") or "auto"
        real = self.resolve_model(model_req)
        effort = map_effort(body)
        req_id = f"cb_{uuid.uuid4().hex[:12]}"
        t0 = time.time()
        rec = self._record(req_id, model_req, real, effort, endpoint=endpoint)

        try:
            text, usage, meta = await call_codebuddy(
                prompt=prompt, model=real, effort=effort,
                timeout=self.args.timeout, retries=self.args.retries, system=system)
            rec.latency_ms = int((time.time() - t0) * 1000)
            rec.usage = usage
            rec.total_cost_usd = float(meta.get("total_cost_usd") or 0)
            apply_meta(rec, meta)
            rec.status = "ok" if meta.get("subtype", "success") == "success" else "error"
            self.stats.add(rec)
            log(f"{req_id} {endpoint} model={model_req} effort={effort} "
                f"in={usage['input_tokens']} cache={usage['cache_read_input_tokens']} "
                f"out={usage['output_tokens']} credits={rec.credits} {rec.latency_ms}ms")
            return 200, {"text": text, "usage": usage, "meta": meta}, "application/json", rec
        except Exception as exc:
            rec.status = "error"
            rec.error = str(exc)
            rec.latency_ms = int((time.time() - t0) * 1000)
            self.stats.add(rec)
            log(f"{req_id} FAILED: {exc}", "ERROR")
            if isinstance(exc, RateLimitError):
                return 429, api_error(str(exc), "rate_limit_error", "rate_limit_exceeded"), "application/json", rec
            low = str(exc).lower()
            etype = "authentication_error" if ("api key" in low or "authentication" in low) else "server_error"
            return 502, api_error(str(exc), etype, "upstream_error"), "application/json", rec

    @staticmethod
    def _bridge_meta(rec: RequestRecord, usage: dict, meta: Optional[dict] = None) -> dict:
        info = {
            "request_id": rec.request_id,
            "real_model": rec.real_model,
            "effort": rec.effort,
            "total_cost_usd": rec.total_cost_usd,
            "duration_ms": rec.latency_ms,
            "credits": rec.credits,
            "credit_status": rec.credit_status,
            "cache_hit_rate_pct": round(
                usage["cache_read_input_tokens"] / usage["input_tokens"] * 100, 2
            ) if usage["input_tokens"] else 0,
            "finish_reason": rec.finish_reason,
            "context_used": rec.context_used,
            "service_tier": rec.service_tier,
            "usage_by_category": rec.usage_by_category,
        }
        if meta:
            info["session_id"] = meta.get("session_id")
            info["num_turns"] = meta.get("num_turns")
            info["duration_api_ms"] = meta.get("duration_api_ms")
        if rec.stages:
            info["stages"] = rec.stages
        if rec.permission_denials:
            info["permission_denials"] = rec.permission_denials
        return info

    async def handle_chat(self, body: dict, endpoint: str = "/v1/chat/completions") -> tuple[int, Any, str]:
        status, result, ctype, rec = await self._invoke(body, endpoint)
        if status != 200:
            return status, result, ctype
        resp = {
            "id": f"chatcmpl-{rec.request_id}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": body.get("model") or "auto",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": result["text"]},
                "finish_reason": "stop",
            }],
            "usage": chat_usage(result["usage"]),
            "codebuddy_bridge": self._bridge_meta(rec, result["usage"], result["meta"]),
        }
        return 200, resp, "application/json"

    async def handle_responses(self, body: dict, endpoint: str = "/v1/responses") -> tuple[int, Any, str]:
        status, result, ctype, rec = await self._invoke(body, endpoint)
        if status != 200:
            return status, result, ctype
        resp = response_base(body, f"resp_{rec.request_id}", rec.real_model or (body.get("model") or "auto"))
        resp["status"] = "completed"
        resp["output"] = [{
            "type": "message", "id": f"msg_{rec.request_id}",
            "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": result["text"],
                         "annotations": [], "logprobs": []}],
        }]
        resp["usage"] = response_usage(result["usage"])
        resp["codebuddy_bridge"] = self._bridge_meta(rec, result["usage"], result["meta"])
        return 200, resp, "application/json"

    async def stream_responses(self, body: dict, endpoint: str = "/v1/responses"):
        """SSE Responses stream aligned with real provider event layout."""
        system, prompt = extract_messages(body)
        full_prompt = f"{system}\n\n{prompt}" if system else prompt
        model_req = body.get("model") or "auto"
        real = self.resolve_model(model_req)
        effort = map_effort(body)
        cmd = cli_cmd(full_prompt, real, effort, include_partial=True)
        env = cli_env()

        resp_id = f"resp_{uuid.uuid4().hex[:16]}"
        item_id = f"msg_{uuid.uuid4().hex[:16]}"
        model_out = real or model_req
        base = response_base(body, resp_id, model_out)
        base["status"] = "in_progress"
        include_reasoning = "reasoning.encrypted_content" in (body.get("include") or [])
        reason_id = f"rs_{uuid.uuid4().hex[:16]}"
        msg_idx = 1 if include_reasoning else 0

        sse = SSEEncoder()
        yield sse.encode({"type": "response.created", "response": base})
        yield sse.encode({"type": "response.in_progress", "response": base})
        if include_reasoning:
            yield sse.encode({
                "type": "response.output_item.added", "output_index": 0,
                "item": {"type": "reasoning", "id": reason_id,
                         "status": "in_progress", "summary": []},
            })
        yield sse.encode({
            "type": "response.output_item.added", "output_index": msg_idx,
            "item": {"type": "message", "id": item_id, "role": "assistant",
                     "status": "in_progress", "content": []},
        })
        yield sse.encode({
            "type": "response.content_part.added", "output_index": msg_idx, "content_index": 0,
            "part": {"type": "output_text", "text": "", "annotations": [], "logprobs": []},
        })

        full_text: list[str] = []
        thinking: list[str] = []
        usage = empty_usage()
        fb = new_feedback()
        meta: dict = {
            "subtype": "success", "total_cost_usd": 0.0,
            "duration_ms": 0, "duration_api_ms": 0, "num_turns": 0,
            "session_id": None, "finish_reason": "", "context_used": 0,
            "usage_by_category": {}, "model_usage": {}, "permission_denials": [],
            "service_tier": "",
        }
        t0 = time.time()
        rec = self._record(resp_id, model_req, real, effort,
                           endpoint=endpoint, streaming=True)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, env=env)
            assert proc.stdout is not None
            while True:
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=10)
                except asyncio.TimeoutError:
                    yield b": ping\n\n"
                    continue
                if not line:
                    break
                try:
                    ev = json.loads(line.decode(errors="replace"))
                except json.JSONDecodeError:
                    continue
                etype = ev.get("type")
                if etype in ("system", "stream_event", "result"):
                    feed_event(ev, fb, usage, meta)
                if etype == "stream_event":
                    se = ev.get("event", {})
                    if se.get("type") == "content_block_delta":
                        delta = se.get("delta", {})
                        dtext = delta.get("text") or ""
                        dthink = delta.get("thinking") or ""
                        if include_reasoning and dthink:
                            thinking.append(dthink)
                            yield sse.encode({
                                "type": "response.reasoning_text.delta",
                                "output_index": 0, "content_index": 0,
                                "item_id": reason_id, "delta": dthink,
                            })
                        if dtext:
                            full_text.append(dtext)
                            yield sse.encode({
                                "type": "response.output_text.delta",
                                "output_index": msg_idx, "content_index": 0,
                                "item_id": item_id, "delta": dtext, "logprobs": [],
                            })
                elif etype == "result":
                    meta["total_cost_usd"] = ev.get("total_cost_usd") or 0.0
                    meta["duration_ms"] = ev.get("duration_ms") or 0
                    meta["num_turns"] = ev.get("num_turns") or 0
                    meta["session_id"] = ev.get("session_id") or meta.get("session_id")
                    meta["subtype"] = ev.get("subtype")
            await proc.wait()
        except Exception as exc:
            log(f"stream_responses error: {exc}", "ERROR")
            rec.status = "error"
            rec.error = str(exc)

        meta["init"] = fb["init"]
        meta["credits"] = fb["credits"]
        meta["credit_status"] = fb["credit_status"]
        meta["stages"] = fb["stages"]
        meta["service_tier"] = fb["service_tier"] or meta.get("service_tier", "")

        text = "".join(full_text)
        reason_text = "".join(thinking)
        reason_item = None
        if include_reasoning:
            yield sse.encode({
                "type": "response.reasoning_text.done",
                "output_index": 0, "content_index": 0,
                "item_id": reason_id, "text": reason_text,
            })
            reason_item = {
                "type": "reasoning", "id": reason_id, "status": "completed",
                "summary": [{"type": "summary_text", "text": reason_text}],
            }
            yield sse.encode({
                "type": "response.output_item.done", "output_index": 0,
                "item": reason_item,
            })

        yield sse.encode({
            "type": "response.output_text.done", "output_index": msg_idx,
            "content_index": 0, "item_id": item_id, "text": text, "logprobs": [],
        })
        yield sse.encode({
            "type": "response.content_part.done", "output_index": msg_idx,
            "content_index": 0,
            "part": {"type": "output_text", "text": text, "annotations": [], "logprobs": []},
        })
        msg_item = {
            "type": "message", "id": item_id, "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text,
                         "annotations": [], "logprobs": []}],
        }
        yield sse.encode({
            "type": "response.output_item.done", "output_index": msg_idx,
            "item": msg_item,
        })

        rec.latency_ms = int((time.time() - t0) * 1000)
        rec.usage = usage
        rec.total_cost_usd = float(meta.get("total_cost_usd") or 0)
        apply_meta(rec, meta)
        if meta.get("subtype") != "success":
            rec.status = "error"
        self.stats.add(rec)
        log(f"{resp_id} STREAM model={model_req} effort={effort} "
            f"in={usage['input_tokens']} cache={usage['cache_read_input_tokens']} "
            f"out={usage['output_tokens']} credits={rec.credits} {rec.latency_ms}ms")

        final_resp = {
            **base,
            "status": "completed" if rec.status == "ok" else "incomplete",
            "output": ([reason_item] if reason_item else []) + [msg_item],
            "usage": response_usage(usage),
            "codebuddy_bridge": self._bridge_meta(rec, usage, meta),
        }
        yield sse.encode({"type": "response.completed", "response": final_resp})
