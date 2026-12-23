"""SSE emitters that translate upstream Chat stream chunks to client events.

`responses_sse` produces OpenAI Responses API events (four-line SSE via
SSEEncoder) from upstream Chat chunks. `chat_sse` forwards standard OpenAI
Chat SSE chunks. Both are synchronous generators consumed by `pump_stream`
in a worker thread so the asyncio event loop stays responsive.
"""
import asyncio
import json
import threading
import time
import uuid
from typing import Iterable, Iterator, Optional

from .protocol import SSEEncoder, api_error, response_base, response_usage
from .translate import (
    _delta_of, billing_from_upstream, custom_tool_input, quota_from_upstream, usage_from_upstream,
)
from .util import empty_usage


def _init_info(info: dict, request_id: str, effort: Optional[str]) -> None:
    info.update({
        "usage": empty_usage(),
        "credits": 0.0,
        "credit_status": "",
        "finish_reason": "",
        "upstream_id": "",
        "upstream_model": "",
        "error": None,
        "ttft_ms": 0,
        "request_id": request_id,
        "effort": effort,
    })


def _bridge_meta(info: dict, model_out: str, elapsed_ms: int) -> dict:
    usage = info["usage"]
    inp = int(usage.get("input_tokens") or 0)
    cached = int(usage.get("cache_read_input_tokens") or 0)
    return {
        "request_id": info.get("request_id"),
        "real_model": info.get("upstream_model") or model_out,
        "effort": info.get("effort"),
        "duration_ms": elapsed_ms,
        "ttft_ms": info.get("ttft_ms") or 0,
        "credits": info.get("credits") or 0.0,
        "credit_status": info.get("credit_status") or "",
        "cache_hit_rate_pct": round(cached / inp * 100, 2) if inp else 0,
        "reasoning_tokens": int(usage.get("reasoning_tokens") or 0),
        "finish_reason": info.get("finish_reason") or "",
        "upstream_id": info.get("upstream_id") or "",
    }


def responses_sse(body: dict, model_out: str, registry: dict,
                  chunks: Iterable[dict], info: dict,
                  sse: Optional[SSEEncoder] = None,
                  request_id: Optional[str] = None,
                  effort: Optional[str] = None) -> Iterator[bytes]:
    """Yield Responses SSE events for an upstream Chat stream."""
    sse = sse or SSEEncoder()
    _init_info(info, request_id or f"cb_{uuid.uuid4().hex[:12]}", effort)
    resp_id = f"resp_{uuid.uuid4().hex[:16]}"
    started = time.time()
    include_encrypted = "reasoning.encrypted_content" in (body.get("include") or [])
    base = response_base(body, resp_id, model_out)
    base["status"] = "in_progress"
    yield sse.encode({"type": "response.created", "response": base})
    yield sse.encode({"type": "response.in_progress", "response": base})

    items: list[dict] = []
    next_index = 0
    reasoning: Optional[dict] = None
    message: Optional[dict] = None
    tools: dict[int, dict] = {}

    def mark_ttft() -> None:
        if not info.get("ttft_ms"):
            info["ttft_ms"] = max(1, int((time.time() - started) * 1000))

    stream_error: Optional[BaseException] = None
    chunk_count = 0
    try:
        for chunk in chunks:
            if not isinstance(chunk, dict):
                continue
            chunk_count += 1
            if chunk.get("id"):
                info["upstream_id"] = str(chunk["id"])
            if chunk.get("model"):
                info["upstream_model"] = str(chunk["model"])
            if chunk.get("usage"):
                usage, credit, status = usage_from_upstream(chunk["usage"])
                info["usage"] = usage
                info["credits"] = credit
                info["credit_status"] = status
                q = quota_from_upstream(chunk["usage"])
                if q:
                    info["free_quota"] = q
                bill = billing_from_upstream(chunk["usage"])
                if bill:
                    info["billing"] = bill
            delta, finish = _delta_of(chunk)
            if finish:
                info["finish_reason"] = str(finish)

            rtext = delta.get("reasoning_content")
            if isinstance(rtext, str) and rtext:
                mark_ttft()
                if reasoning is None:
                    reasoning = {"kind": "reasoning", "index": next_index,
                                 "id": f"rs_{uuid.uuid4().hex[:16]}", "parts": []}
                    next_index += 1
                    items.append(reasoning)
                    yield sse.encode({
                        "type": "response.output_item.added",
                        "output_index": reasoning["index"],
                        "item": {"type": "reasoning", "id": reasoning["id"],
                                 "status": "in_progress", "summary": []},
                    })
                reasoning["parts"].append(rtext)
                yield sse.encode({
                    "type": "response.reasoning_text.delta",
                    "item_id": reasoning["id"],
                    "output_index": reasoning["index"],
                    "content_index": 0, "delta": rtext,
                })

            ctext = delta.get("content")
            if isinstance(ctext, str) and ctext:
                mark_ttft()
                if message is None:
                    message = {"kind": "message", "index": next_index,
                               "id": f"msg_{uuid.uuid4().hex[:16]}", "parts": []}
                    next_index += 1
                    items.append(message)
                    yield sse.encode({
                        "type": "response.output_item.added",
                        "output_index": message["index"],
                        "item": {"type": "message", "id": message["id"],
                                 "role": "assistant", "status": "in_progress",
                                 "content": []},
                    })
                    yield sse.encode({
                        "type": "response.content_part.added",
                        "item_id": message["id"],
                        "output_index": message["index"],
                        "content_index": 0,
                        "part": {"type": "output_text", "text": "",
                                 "annotations": [], "logprobs": []},
                    })
                message["parts"].append(ctext)
                yield sse.encode({
                    "type": "response.output_text.delta",
                    "item_id": message["id"],
                    "output_index": message["index"],
                    "content_index": 0, "delta": ctext, "logprobs": [],
                })

            for tc in delta.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                idx = int(tc.get("index") or 0)
                fn = tc.get("function") or {}
                state = tools.get(idx)
                if state is None:
                    state = {
                        "kind": "tool", "index": None, "item_id": None,
                        "call_id": str(tc.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
                        "upstream_name": "", "args": [], "started": False,
                        "resolved": None, "final": None,
                    }
                    tools[idx] = state
                if tc.get("id"):
                    state["call_id"] = str(tc["id"])
                if fn.get("name"):
                    state["upstream_name"] = str(fn["name"])
                frag = fn.get("arguments")
                if isinstance(frag, str) and frag:
                    state["args"].append(frag)

                if not state["started"] and state["upstream_name"]:
                    meta = registry.get(state["upstream_name"], {
                        "kind": "function", "name": state["upstream_name"],
                        "namespace": None,
                    })
                    state["resolved"] = meta
                    state["index"] = next_index
                    next_index += 1
                    prefix = "ctc" if meta["kind"] == "custom" else "fc"
                    state["item_id"] = f"{prefix}_{uuid.uuid4().hex[:16]}"
                    state["started"] = True
                    items.append(state)
                    if meta["kind"] == "custom":
                        added = {"type": "custom_tool_call",
                                 "id": state["item_id"],
                                 "call_id": state["call_id"],
                                 "name": meta["name"], "input": "",
                                 "status": "in_progress"}
                    else:
                        added = {"type": "function_call",
                                 "id": state["item_id"],
                                 "call_id": state["call_id"],
                                 "name": meta["name"], "arguments": "",
                                 "status": "in_progress"}
                        if meta.get("namespace"):
                            added["namespace"] = meta["namespace"]
                    yield sse.encode({
                        "type": "response.output_item.added",
                        "output_index": state["index"], "item": added,
                    })
                    pending = "".join(state["args"])
                    if pending and meta["kind"] == "function":
                        mark_ttft()
                        yield sse.encode({
                            "type": "response.function_call_arguments.delta",
                            "item_id": state["item_id"],
                            "output_index": state["index"],
                            "delta": pending,
                        })
                elif state["started"] and state["resolved"] and \
                        state["resolved"]["kind"] == "function" and frag:
                    mark_ttft()
                    yield sse.encode({
                        "type": "response.function_call_arguments.delta",
                        "item_id": state["item_id"],
                        "output_index": state["index"],
                        "delta": frag,
                    })
    except BaseException as exc:  # includes GeneratorExit? no: yields fail; keep Exception
        stream_error = exc
    if isinstance(stream_error, GeneratorExit):
        raise stream_error
    if stream_error is None and chunk_count == 0:
        stream_error = RuntimeError("upstream returned an empty stream")
    if stream_error is not None:
        message_text = str(stream_error)
        info["error"] = message_text
        failed = {
            **base,
            "status": "failed",
            "output": [],
            "error": {"code": getattr(stream_error, "code", "upstream_error"),
                      "message": message_text},
        }
        yield sse.encode({"type": "response.failed", "response": failed})
        return

    # Close open output items and collect final item objects in order.
    output: list[dict] = []
    for state in items:
        kind = state["kind"]
        if kind == "reasoning":
            text = "".join(state["parts"])
            yield sse.encode({
                "type": "response.reasoning_text.done",
                "item_id": state["id"], "output_index": state["index"],
                "content_index": 0, "text": text,
            })
            final = {"type": "reasoning", "id": state["id"],
                     "status": "completed",
                     "summary": [{"type": "summary_text", "text": text}]}
            if include_encrypted:
                final["encrypted_content"] = ""
            yield sse.encode({
                "type": "response.output_item.done",
                "output_index": state["index"], "item": final,
            })
            output.append(final)
        elif kind == "message":
            text = "".join(state["parts"])
            part = {"type": "output_text", "text": text,
                    "annotations": [], "logprobs": []}
            yield sse.encode({
                "type": "response.output_text.done",
                "item_id": state["id"], "output_index": state["index"],
                "content_index": 0, "text": text, "logprobs": [],
            })
            yield sse.encode({
                "type": "response.content_part.done",
                "item_id": state["id"], "output_index": state["index"],
                "content_index": 0, "part": part,
            })
            final = {"type": "message", "id": state["id"], "role": "assistant",
                     "status": "completed", "content": [part]}
            yield sse.encode({
                "type": "response.output_item.done",
                "output_index": state["index"], "item": final,
            })
            output.append(final)
        else:
            if not state["started"]:
                continue
            meta = state["resolved"]
            full_args = "".join(state["args"])
            if meta["kind"] == "custom":
                text = custom_tool_input(full_args)
                yield sse.encode({
                    "type": "response.custom_tool_call_input.delta",
                    "item_id": state["item_id"], "output_index": state["index"],
                    "delta": text,
                })
                yield sse.encode({
                    "type": "response.custom_tool_call_input.done",
                    "item_id": state["item_id"], "output_index": state["index"],
                    "input": text,
                })
                final = {"type": "custom_tool_call", "id": state["item_id"],
                         "call_id": state["call_id"], "name": meta["name"],
                         "input": text, "status": "completed"}
            else:
                yield sse.encode({
                    "type": "response.function_call_arguments.done",
                    "item_id": state["item_id"], "output_index": state["index"],
                    "arguments": full_args,
                })
                final = {"type": "function_call", "id": state["item_id"],
                         "call_id": state["call_id"], "name": meta["name"],
                         "arguments": full_args, "status": "completed"}
                if meta.get("namespace"):
                    final["namespace"] = meta["namespace"]
            state["final"] = final
            yield sse.encode({
                "type": "response.output_item.done",
                "output_index": state["index"], "item": final,
            })
            output.append(final)

    elapsed_ms = max(1, int((time.time() - started) * 1000))
    meta = _bridge_meta(info, model_out, elapsed_ms)
    info["bridge_meta"] = meta
    finish_reason = info.get("finish_reason") or ""
    incomplete = finish_reason == "length"
    completed = {
        **base,
        "status": "incomplete" if incomplete else "completed",
        "completed_at": int(time.time()),
        "output": output,
        "incomplete_details": {"reason": "max_output_tokens"} if incomplete else None,
        "usage": response_usage(info["usage"]),
        "workbuddy_bridge": meta,
    }
    info["completed"] = True
    yield sse.encode({"type": "response.completed", "response": completed})


def chat_sse(body: dict, model_out: str, chunks: Iterable[dict], info: dict,
             request_id: Optional[str] = None,
             effort: Optional[str] = None) -> Iterator[bytes]:
    """Forward an upstream Chat stream as standard OpenAI Chat SSE."""
    _init_info(info, request_id or f"cb_{uuid.uuid4().hex[:12]}", effort)
    started = time.time()
    chunk_count = 0
    try:
        for chunk in chunks:
            if not isinstance(chunk, dict):
                continue
            chunk_count += 1
            if chunk.get("id"):
                info["upstream_id"] = str(chunk["id"])
            if chunk.get("model"):
                info["upstream_model"] = str(chunk["model"])
            if chunk.get("usage"):
                usage, credit, status = usage_from_upstream(chunk["usage"])
                info["usage"] = usage
                info["credits"] = credit
                info["credit_status"] = status
                q = quota_from_upstream(chunk["usage"])
                if q:
                    info["free_quota"] = q
                bill = billing_from_upstream(chunk["usage"])
                if bill:
                    info["billing"] = bill
            delta, finish = _delta_of(chunk)
            if finish:
                info["finish_reason"] = str(finish)
            if not info.get("ttft_ms") and (
                    delta.get("content") or delta.get("reasoning_content")
                    or delta.get("tool_calls")):
                info["ttft_ms"] = max(1, int((time.time() - started) * 1000))
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
        if chunk_count == 0:
            raise RuntimeError("upstream returned an empty stream")
        info["completed"] = True
        yield b"data: [DONE]\n\n"
    except Exception as exc:
        info["error"] = str(exc)
        err = api_error(str(exc), getattr(exc, "etype", "server_error"),
                        getattr(exc, "code", "upstream_error"))
        yield f"data: {json.dumps(err, ensure_ascii=False)}\n\n".encode()
        yield b"data: [DONE]\n\n"


async def pump_stream(sync_gen: Iterator[bytes], stream, ping_interval: float = 10.0):
    """Run a blocking SSE generator in a thread and yield chunks asynchronously.

    Sends SSE comment heartbeats while waiting so intermediaries keep the
    connection open. Closing the async generator closes the upstream stream.
    """
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def worker() -> None:
        try:
            for chunk in sync_gen:
                loop.call_soon_threadsafe(queue.put_nowait, (0, chunk))
        except BaseException as exc:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, (1, exc))
            except RuntimeError:
                pass
        finally:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, (2, None))
            except RuntimeError:
                pass

    threading.Thread(target=worker, daemon=True, name="bridge-stream").start()
    try:
        while True:
            try:
                kind, value = await asyncio.wait_for(queue.get(), timeout=ping_interval)
            except asyncio.TimeoutError:
                yield b": ping\n\n"
                continue
            if kind == 0:
                yield value
            elif kind == 1:
                raise value
            else:
                break
    finally:
        for closer in (getattr(sync_gen, "close", None), getattr(stream, "close", None)):
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass
