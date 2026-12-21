"""OpenAI response shapes, usage formats and SSE encoding."""
import json
import time


def api_error(message: str, etype: str = "server_error", code: str = "internal_error") -> dict:
    """Standard OpenAI error envelope."""
    return {"error": {"message": message, "type": etype, "param": None, "code": code}}


def response_base(body: dict, resp_id: str, model: str) -> dict:
    """Response skeleton matching a real Responses API provider field-for-field."""
    created = int(time.time())
    reasoning = body.get("reasoning")
    effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
    return {
        "id": resp_id, "object": "response",
        "created_at": created, "completed_at": created,
        "model": model, "status": "completed",
        "store": bool(body.get("store", False)),
        "background": bool(body.get("background", False)),
        "parallel_tool_calls": body.get("parallel_tool_calls", True),
        "tool_choice": body.get("tool_choice", "auto"),
        "tools": body.get("tools", []),
        "top_logprobs": body.get("top_logprobs", 0),
        "tool_usage": {},
        "presence_penalty": body.get("presence_penalty", 0.0),
        "frequency_penalty": body.get("frequency_penalty", 0.0),
        "temperature": body.get("temperature", 1.0),
        "top_p": body.get("top_p", 1.0),
        "service_tier": "default",
        "text": {"format": {"type": "text"}},
        "reasoning": {"effort": effort} if effort else (reasoning if isinstance(reasoning, dict) else {}),
        "incomplete_details": None, "error": None, "instructions": None,
        "max_output_tokens": body.get("max_output_tokens"),
        "previous_response_id": body.get("previous_response_id"),
        "metadata": body.get("metadata") or {},
        "output": [],
    }


def chat_usage(usage: dict) -> dict:
    """Chat Completions usage format (prompt_tokens / completion_tokens)."""
    inp = int(usage.get("input_tokens") or 0)
    out = int(usage.get("output_tokens") or 0)
    cached = int(usage.get("cache_read_input_tokens") or 0)
    reasoning = int(usage.get("reasoning_tokens") or 0)
    return {
        "prompt_tokens": inp,
        "completion_tokens": out,
        "total_tokens": inp + out,
        "prompt_tokens_details": {"cached_tokens": cached},
        "completion_tokens_details": {"reasoning_tokens": reasoning},
    }


def response_usage(usage: dict) -> dict:
    """Responses API usage format (input_tokens / output_tokens / *_details)."""
    inp = int(usage.get("input_tokens") or 0)
    out = int(usage.get("output_tokens") or 0)
    cached = int(usage.get("cache_read_input_tokens") or 0)
    cache_write = int(usage.get("cache_creation_input_tokens") or 0)
    reasoning = int(usage.get("reasoning_tokens") or 0)
    total = inp + out
    return {
        "input_tokens": inp,
        "output_tokens": out,
        "total_tokens": total,
        "input_tokens_details": {
            "cached_tokens": cached,
            "cache_write_tokens": cache_write,
        },
        "output_tokens_details": {"reasoning_tokens": reasoning},
        "x_details": [{
            "total_tokens": total,
            "x_billing_type": "response_api",
            "output_tokens": out,
            "input_tokens": inp,
            "output_tokens_details": {"reasoning_tokens": reasoning},
            "prompt_tokens_details": {"cached_tokens": cached},
        }],
    }


class SSEEncoder:
    """Encode Responses API events as SSE with the exact four-line layout
    used by real providers: id / event / :HTTP_STATUS/200 / data.

    Codex dispatches events on the `event:` line; omitting it breaks the stream.
    """

    def __init__(self) -> None:
        self._seq = 0

    def encode(self, event: dict) -> bytes:
        event["sequence_number"] = self._seq
        self._seq += 1
        etype = event.get("type", "")
        payload = json.dumps(event, ensure_ascii=False)
        return (f"id:{self._seq}\n"
                f"event:{etype}\n"
                ":HTTP_STATUS/200\n"
                f"data:{payload}\n\n").encode()
