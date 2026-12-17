"""OpenAI / Responses protocol mapping: request parsing, response shapes, usage."""
import json
import time
from typing import Any, Optional

from .config import EFFORTS

# Internal tags Codex injects into input; not part of the real user request.
_INTERNAL_TAGS = (
    "<turn_aborted>",
    "<environment_context>",
    "<skills_instructions>",
    "<app-context>",
    "<permissions_instructions>",
    "<collaboration_instructions>",
)

_EFFORT_ALIASES = {
    "minimal": "minimal", "none": "minimal",
    "low": "low",
    "medium": "medium", "med": "medium",
    "high": "high",
    "xhigh": "xhigh", "higher": "xhigh",
    "max": "max",
    "ultracode": "ultracode",
}


def content_text(content: Any) -> str:
    """Extract plain text from a message content field (str or part list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                text = block.get("text") or block.get("input_text") or ""
                if text:
                    parts.append(str(text))
        return "\n".join(parts)
    return "" if content is None else str(content)


def is_internal_noise(text: str) -> bool:
    stripped = text.strip()
    return any(stripped.startswith(tag) for tag in _INTERNAL_TAGS)


def extract_messages(body: dict) -> tuple[Optional[str], str]:
    """Split a Responses/Chat request into (system, prompt).

    Codex places its own system prompt in developer/instructions fields and
    mixes history with internal tags. Those client-side prompts must not be
    forwarded to the CLI, otherwise the model echoes them and Codex aborts
    the turn.
    """
    turns: list[tuple[str, str]] = []

    def collect(messages: list) -> None:
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role", "user")
            text = content_text(msg.get("content", ""))
            if not text or is_internal_noise(text):
                continue
            if role in ("user", "assistant"):
                turns.append((role, text))

    messages = body.get("messages")
    if isinstance(messages, list):
        collect(messages)

    payload = body.get("input")
    if isinstance(payload, str):
        if not is_internal_noise(payload):
            turns.append(("user", payload))
    elif isinstance(payload, list):
        collect(payload)

    # Client-side instructions (Codex system prompt) are deliberately dropped.
    system = None

    last_user = -1
    for idx in range(len(turns) - 1, -1, -1):
        if turns[idx][0] == "user":
            last_user = idx
            break

    if last_user < 0:
        return system, "\n".join(f"{role}: {text}" for role, text in turns)

    current = turns[last_user][1]
    history = turns[:last_user]
    if not history:
        return system, current

    lines = ["[Conversation history]"]
    for role, text in history:
        lines.append(f"{'User' if role == 'user' else 'Assistant'}: {text}")
    lines.append("")
    lines.append(current)
    return system, "\n".join(lines)


def map_effort(body: dict) -> Optional[str]:
    """Map OpenAI reasoning effort fields to a CLI --effort level."""
    reasoning = body.get("reasoning")
    raw = reasoning.get("effort") if isinstance(reasoning, dict) else None
    raw = raw or body.get("reasoning_effort") or body.get("model_reasoning_effort")
    if not raw:
        return None
    level = str(raw).lower()
    mapped = _EFFORT_ALIASES.get(level, level if level in EFFORTS else None)
    return mapped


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
    return {
        "prompt_tokens": usage["input_tokens"],
        "completion_tokens": usage["output_tokens"],
        "total_tokens": usage["input_tokens"] + usage["output_tokens"],
        "prompt_tokens_details": {"cached_tokens": usage["cache_read_input_tokens"]},
        "completion_tokens_details": {"reasoning_tokens": usage.get("reasoning_tokens", 0)},
    }


def response_usage(usage: dict) -> dict:
    """Responses API usage format (input_tokens / output_tokens / *_details)."""
    inp = usage["input_tokens"]
    out = usage["output_tokens"]
    cached = usage["cache_read_input_tokens"]
    reasoning = usage.get("reasoning_tokens", 0)
    total = inp + out
    return {
        "input_tokens": inp,
        "output_tokens": out,
        "total_tokens": total,
        "input_tokens_details": {
            "cached_tokens": cached,
            "cache_write_tokens": usage["cache_creation_input_tokens"],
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
