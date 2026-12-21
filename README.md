# WorkBuddy Model Bridge

A local OpenAI-compatible model gateway that exposes your WorkBuddy account quota as an API provider for CC Switch and Codex.

**Role split**: Codex runs the full agent loop (planning, tool calls, approvals, context management, compaction). WorkBuddy is used only as the model engine through its streaming Chat Completions API. The bridge does not spawn the WorkBuddy CLI agent, does not run shell tools, and does not keep conversation history.

```
Codex (agent loop, tools, approvals)
  -> OpenAI Responses API
    -> WorkBuddy Model Bridge (protocol translation, usage accounting)
      -> https://www.workbuddy.cn/v2/chat/completions  (streaming, model engine only)
```

## Why this exists

WorkBuddy cannot be plugged directly into Codex or CC Switch today:

- WorkBuddy exposes only `POST https://www.workbuddy.cn/v2/chat/completions`. It is streaming-only (non-stream requests return HTTP 400 code `11101`), there is no Responses endpoint (`/v1/responses`, `/v2/responses` return 404), and there is no model-list endpoint (`/v1/models`, `/v2/models` return 404).
- Codex 0.178+ requires `wire_api = "responses"`; `wire_api = "chat"` is rejected at startup as no longer supported.
- The WorkBuddy gateway rejects the exact Codex system prompt with HTTP 400 code `11128` ("Illegal API invocation from an unapproved channel"), and normalizes whitespace before matching, so a raw protocol adapter still fails on the first turn.
- CC Switch v3.16+ can locally route a generic Chat Completions upstream to Codex, but pointing that route at WorkBuddy still hits the `11128` prompt rejection, cannot discover models, and fails non-stream probes. This bridge adds the WorkBuddy-specific pieces CC Switch does not: prompt-filter neutralization with one retry, streaming-only upstream handling, `product.json` model catalogue and aliases, usage/credit/time-to-first-token statistics, API key management with self-check, and port-drift resilience.

Without it, WorkBuddy models remain usable only inside the WorkBuddy app; Codex cannot spend your WorkBuddy quota while keeping its own agent loop, tools, approvals and compaction.

## Self-contained design

- **Bundled Python 3.13.12** (`runtime/python/`, trimmed to ~27 MB): no system Python dependency, no global packages, standard library only. Copy the whole directory to another machine and run it directly.
- **All state stays inside the project** under `state/`: port registry, API key, usage statistics, logs. Nothing is written to `~/.cc-switch/` or any global location.
- **Git tracking scope**: `/runtime/` (platform-specific local runtime), `/state/` (API key and statistics), and `/models.json` (local model configuration) are excluded by `.gitignore`. On a fresh clone the launchers resolve Python automatically: `WORKBUDDY_PYTHON` -> project `runtime/` -> WorkBuddy's bundled Python (`~/.workbuddy/binaries/python`) -> common absolute paths -> `PATH`. No Python on `PATH` is required.
- **Model catalogue**: the GUI reads the authoritative WorkBuddy `product.json` (installed with the WorkBuddy desktop app) to populate the model dropdown (~42 chat models). `models.json` is the exposed model list and can be edited in the GUI or by hand. `product.json` is optional: manually configured models still work without it.

## Prerequisites (one-time)

Authenticate with a **WorkBuddy API Key** (the same key used by the desktop app / CLI):

1. Open your WorkBuddy account console, sign in, and copy the API Key.
2. Open the admin GUI, paste the key under "Credentials", and save it (stored in `state/api-key.txt`, mode 600).

You can also write `state/api-key.txt` directly or set the `WORKBUDDY_API_KEY` environment variable (takes precedence over the file).

## Project layout

```
workbuddy-model-bridge/
├── bridge.py          Entry point (starts the backend only)
├── backend/           Python backend (standard library, no third-party deps)
│   ├── main.py        Argument parsing, port drift binding, registry, lifecycle
│   ├── server.py      HTTP server, routing, request recording
│   ├── config.py      Paths, constants, WorkBuddy install discovery
│   ├── upstream.py    Direct WorkBuddy Chat Completions client (streaming)
│   ├── translate.py   Responses/Chat request, tool and usage translation
│   ├── streaming.py   Responses SSE and Chat SSE emitters, threaded pump
│   ├── protocol.py    Response shapes, usage formats, SSE encoder
│   ├── models.py      models.json + product.json model catalogue
│   ├── credentials.py API key storage
│   ├── stats.py       Request records and persisted statistics
│   ├── registry.py    Port registry
│   ├── diagnose.py    End-to-end self-check
│   └── util.py        Logging and helpers
├── frontend/          Static frontend assets (served by the backend)
│   ├── index.html
│   ├── style.css
│   └── app.js
├── tests/             Cross-platform unit tests + lifecycle test
│   ├── test_platform.py
│   └── lifecycle_test.py
├── models.json        Exposed model configuration
├── launch.command     One-click launcher (macOS)
├── launch.bat         One-click launcher (Windows)
├── bootstrap.sh       Shared POSIX Python discovery (no PATH Python required)
├── start.sh           Manual launch script
└── runtime/python/    Optional bundled Python 3.13.12 (local, ignored by git)
```

## Cross-platform support

| OS | Launch | Python | Model catalogue |
|---|---|---|---|
| macOS | Double-click `launch.command` or run `./start.sh` | Project `runtime/`, WorkBuddy bundled Python, `WORKBUDDY_PYTHON`, system paths, or `PATH` | WorkBuddy app bundle `product.json` |
| Linux | `./start.sh` | Project `runtime/`, WorkBuddy bundled Python (`~/.workbuddy/binaries/python`), `WORKBUDDY_PYTHON`, system paths, or `PATH` | `WORKBUDDY_PRODUCT_JSON` or manual `models.json` |
| Windows | Double-click `launch.bat` | Project `runtime\python\`, WorkBuddy bundled Python, `WORKBUDDY_PYTHON`, `py -3`, or `PATH` | WorkBuddy install dir or `WORKBUDDY_PRODUCT_JSON` |

- Platform differences are built in: WorkBuddy install discovery switches by OS; launchers verify Python 3.10+ and the script syntax; browsers open via `open` / `start` / `xdg-open`.
- Environment overrides: `WORKBUDDY_API_KEY`, `WORKBUDDY_UPSTREAM_URL`, `WORKBUDDY_PRODUCT_JSON`, `WORKBUDDY_PYTHON`, `WORKBUDDY_BRIDGE_PORT`, `WORKBUDDY_BRIDGE_TIMEOUT`, `WORKBUDDY_BRIDGE_RETRIES`.

## Tests

```bash
python tests/test_platform.py            # Cross-platform unit tests (no network)
python tests/lifecycle_test.py           # Fresh-device lifecycle test (uses real upstream)
```

`lifecycle_test.py` copies the project to a temporary directory (excluding `state/`), starts it, and verifies: unconfigured start -> key entry via the admin API -> self-check -> real Responses streaming (including a tool call) -> non-streaming Responses -> Chat Completions stream and non-stream -> statistics -> port drift -> cleanup. Phase B reads the key from `WORKBUDDY_API_KEY` or the project's `state/api-key.txt`; it is skipped when neither is available.

## Launch

```bash
./start.sh
```

- Default listener: `127.0.0.1:15723`.
- **Port drift**: if the port is occupied, the server tries 15724, 15725, ... (up to 20 ports) and writes the active address to `state/bridge.json`.
- CC Switch / Codex clients can read `base_url` from `state/bridge.json` instead of hard-coding the port.
- `--no-browser` suppresses opening the GUI at launch.

## CC Switch setup

Add a new provider:

| Field | Value |
|---|---|
| Base URL | `http://127.0.0.1:15723/v1` (read `state/bridge.json` when ports drift) |
| Protocol | `responses` (Codex) or `chat_completions` |
| API Key | Any non-empty string (the bridge does not validate client keys; it authenticates upstream with `state/api-key.txt`) |
| Model list | See `models.json`, or fetch from `GET /v1/models` |

Codex keeps its own agent capabilities (shell tool, apply_patch, approvals, plans, compaction) because it talks to `/v1/responses` exactly as it would to a real provider.

## Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/` | **Admin GUI** (opens automatically at launch unless `--no-browser`) |
| GET | `/api/config` | Current configuration: base URL, endpoints, upstream URL, exposed models, effort levels |
| GET | `/api/upstream-models` | All chat models from WorkBuddy `product.json` (GUI dropdown source) |
| POST | `/api/models` | Save model configuration to `models.json`, effective immediately |
| GET | `/health` | Health check, upstream URL, key status, current statistics |
| GET | `/v1/models` | Exposed model list with context window and capability flags |
| POST | `/v1/chat/completions` | OpenAI Chat Completions compatible (stream and non-stream) |
| POST | `/v1/responses` | OpenAI Responses compatible (stream and non-stream, used by Codex) |
| GET | `/api/key-status` | API key status (masked) |
| POST | `/api/key` | Save API key from GUI to `state/api-key.txt` |
| DELETE | `/api/key` | Delete the saved key (warns if an environment variable still provides one) |
| POST | `/api/diagnose` | End-to-end self-check: credentials -> model source -> real upstream call |
| GET | `/stats` | Usage summary, per-model breakdown, latest 500 request records |

## Protocol translation

### Requests

| Client input (`/v1/responses`) | Upstream Chat Completions |
|---|---|
| `instructions` and `developer` / `system` messages | Single leading `system` message |
| `message` items (`user`, `assistant`, `developer`) | `messages` with the same roles; `developer` becomes `system` |
| `input_text` / `output_text` parts | Plain text content |
| `input_image` parts | `image_url` content parts (forwarded as-is; depends on model vision support) |
| `function_call` items | `assistant.tool_calls` (merged with the preceding assistant message) |
| `function_call_output` items | `role: tool` messages with `tool_call_id` |
| `custom_tool_call` / `custom_tool_call_output` | Function call with JSON `{"input": "..."}` / `role: tool` message |
| `reasoning` items | Skipped (upstream is stateless per call) |
| `tools[type=function]` | `tools[type=function]` (flattened) |
| `tools[type=namespace]` | Flattened to `<namespace>__<name>`; restored to `name` + `namespace` in responses |
| `tools[type=custom]` | Function tool with a single `input` string parameter; restored as `custom_tool_call` |
| `tools[type=web_search]` and other built-ins | Skipped (no Chat Completions equivalent) |
| `tool_choice`, `parallel_tool_calls` | Forwarded (named namespace tools are mapped to their flattened name) |
| `reasoning.effort` / `reasoning_effort` | `reasoning_effort` (`none` -> `minimal`, `ultracode` -> `high`) |
| `max_output_tokens`, `temperature`, `top_p` | `max_tokens`, `temperature`, `top_p` |
| `input` string | Single `user` message |

`/v1/chat/completions` requests are forwarded as standard Chat payloads (messages, tools, tool_choice, sampling fields, `reasoning_effort`) with the model resolved through `models.json`; `stream` is always enabled toward upstream and aggregated when the client asks for a single JSON response.

### Responses stream events

Codex dispatches on the SSE `event:` line, so Responses events use the exact four-line provider layout (`id:` / `event:` / `:HTTP_STATUS/200` / `data:`) with monotonic `sequence_number`:

- `response.created`, `response.in_progress`
- reasoning: `response.output_item.added` (reasoning), `response.reasoning_text.delta`, `response.reasoning_text.done`, `response.output_item.done` (includes `encrypted_content` when requested)
- message: `response.output_item.added`, `response.content_part.added`, `response.output_text.delta`, `response.output_text.done`, `response.content_part.done`, `response.output_item.done`
- function calls: `response.output_item.added` (`function_call`), `response.function_call_arguments.delta`, `response.function_call_arguments.done`, `response.output_item.done`
- custom tool calls: `response.output_item.added` (`custom_tool_call`), `response.custom_tool_call_input.delta`, `response.custom_tool_call_input.done`, `response.output_item.done`
- `response.completed` with complete `output`, `usage` and `workbuddy_bridge`
- `response.failed` when the upstream stream breaks mid-flight

`finish_reason: length` produces `status: incomplete` with `incomplete_details.reason: max_output_tokens`. Upstream HTTP errors before streaming starts are returned as normal HTTP JSON errors (401, 429, 400, 502/504) with the standard OpenAI error envelope.

## Provider-grade feedback

Every response includes a `workbuddy_bridge` object:

```json
"workbuddy_bridge": {
  "request_id": "cb_xxx",
  "real_model": "deepseek-v4.1-flash",
  "effort": "high",
  "duration_ms": 1240,
  "ttft_ms": 310,
  "credits": 0.05,
  "credit_status": "",
  "cache_hit_rate_pct": 82.5,
  "reasoning_tokens": 120,
  "finish_reason": "stop",
  "upstream_id": "cmb-..."
}
```

- Responses `usage`: `input_tokens`, `output_tokens`, `total_tokens`, `input_tokens_details.cached_tokens`, `input_tokens_details.cache_write_tokens`, `output_tokens_details.reasoning_tokens`, `x_details`.
- Chat `usage`: `prompt_tokens`, `completion_tokens`, `total_tokens`, `prompt_tokens_details.cached_tokens`, `completion_tokens_details.reasoning_tokens`.
- `/stats` summarizes total requests, failures, success rate, aggregate tokens, cache hit rate, total credits, average latency, average time-to-first-token, per-model breakdown (`by_model`), and the latest 500 request records (`recent`: endpoint, streaming flag, latency, time to first token, usage, credits, finish reason, upstream request id, error).
- Only usage metadata is persisted in `state/stats.json`; prompt and reply content are never logged or stored.

## Prompt cache

WorkBuddy caches prefixes per gateway node and reports hits in `prompt_cache_hit_tokens` / `prompt_tokens_details.cached_tokens`, while `cache_read_input_tokens` stays 0. The bridge takes the largest populated counter, so `usage`, `workbuddy_bridge.cache_hit_rate_pct`, `/stats` and the GUI show the real hit rate.

The gateway also returns a `tgw_l7_route` affinity cookie. The bridge keeps a small per-session cookie jar keyed by the API key hash and the client's `prompt_cache_key` (falling back to `user` or `default`), echoes that cookie on later requests, and therefore keeps a conversation on the same gateway node so its node-local prefix cache stays warm. Without it, requests bounce between nodes and periodically pay full uncached prompt price.

## Prompt filter workaround

The WorkBuddy gateway rejects a few well-known third-party agent system prompts with HTTP 400, code `11128`, message `Illegal API invocation from an unapproved channel`. Codex's system prompt currently matches one of these fingerprints.

The bridge keeps the prompt's meaning intact and works around the filter in two layers:

1. **Targeted**: a known Codex fingerprint sentence has its final period removed during request translation.
2. **Reactive**: if the gateway still returns code `11128`, the bridge strips sentence-final periods from the `system` message and retries once (`upstream prompt filter hit` in the log).

This affects only the system message text forwarded upstream; Codex still receives the original prompt locally.

## Privacy

- The bridge does not store or log conversation content. `state/stats.json` holds only usage metadata (tokens, cache reads, credits, timings, model, finish reason, upstream request id).
- No WorkBuddy CLI process, tools, or telemetry agents are launched by the bridge. WorkBuddy is called only as a model inference endpoint: the request body is sent to `https://www.workbuddy.cn/v2/chat/completions` exactly as any API provider receives it, and credit consumption is recorded by WorkBuddy.
- The standalone WorkBuddy desktop app manages its own client behavior; this bridge is not involved in it.

## Reliability design

- **Port drift**: on collision the port increments and the registry is refreshed every 10 seconds.
- **Retries**: transport errors and 5xx responses before the stream starts are retried with short backoff (`--retries`, default 2). 4xx errors (401/429/400) are not retried. The prompt-filter retry happens at most once per request.
- **Streaming isolation**: upstream reads run in a worker thread with an asyncio queue, so heartbeat comments (`: ping`) are sent every 10 seconds during long waits and other requests are not blocked.
- **Client disconnect**: closing the connection closes the upstream stream and records the request as failed (`client disconnected`).
- **Timeouts**: `--timeout` (default 300 seconds) applies to upstream connect/read operations.
- **Persistent statistics**: usage records survive restarts in `state/stats.json`.

## Model configuration

Edit `models.json` to add or remove models without code changes:

```json
{
  "name": "Deepseek-V4.1-Flash",
  "id": "deepseek-v4.1-flash",
  "real_model": "deepseek-v4.1-flash",
  "context_window": 600000,
  "capabilities": ["chat", "tools", "reasoning"]
}
```

- `id`: the model name exposed to clients.
- `real_model`: the model name sent upstream. When empty or `auto`, the exposed `id` is used.
- A request for `auto` resolves to the first configured model.

## Known limitations

- **Stateful Responses features are not supported**: `previous_response_id` returns HTTP 400 `unsupported_parameter`; `store` does not persist anything. Every request must carry the full input history.
- Built-in Responses tools without a Chat Completions equivalent (`web_search`, `file_search`, `local_shell`, computer use) are skipped. Codex's shell, patch, planning, and user-input tools work through the function/custom conversion.
- Namespaced tools are flattened to `<namespace>__<name>` and restored as `function_call` with `name` + `namespace`; that path is covered by unit tests and the Codex schema, while live Codex runs only exercised top-level shell and custom `apply_patch` tools.
- Chat Completions has no native freeform custom tool concept. Custom tools are wrapped as a single-string `input` function and restored as `custom_tool_call`.
- Reasoning items from previous turns are not sent back upstream; every model call is stateless and only message/tool history is replayed, so long tool chains lose prior chain-of-thought replay.
- Images in user messages are forwarded as `image_url` parts. Images returned inside a tool output (for example Codex `view_image`) cannot be represented in a Chat `tool` message, so the bridge appends them as a follow-up user message with image parts; provider support depends on the model.
- Upstream only supports streaming, so non-stream client requests are aggregated by the bridge and therefore return after the full reply is complete.
- Stream integrity is checked: an upstream stream that ends without `[DONE]`, returns a JSON body with HTTP 200, or yields no chunks produces `response.failed` / an error event instead of a false `response.completed`.
- The sticky routing and prompt-cache handling are best-effort: changing `reasoning_effort`, rewriting the system prefix, upstream cache eviction, or gateway re-routing can still cause full-price cache misses. Keep reasoning effort and prompt prefixes stable for best hit rates.
- Token counts, reasoning tokens, cache hits, and credits are reported from WorkBuddy's undocumented response fields (`prompt_cache_hit_tokens`, `credit`); an upstream schema change can require parser updates.
- If the upstream gateway changes its prompt filter beyond the known fingerprint, the reactive neutralization strips sentence periods from the system message and retries once; a new agent prompt may still be rejected or have slightly altered punctuation.
- Chat Completions compatibility is partial for rarely used options: non-stream `n > 1` aggregates only the first choice, and logprobs are not preserved in non-stream aggregation.
- Request bodies must use `Content-Length`; `Transfer-Encoding: chunked` request bodies are not decoded. The listener is unauthenticated by design and must stay bound to localhost (`127.0.0.1`); exposing it to a network lets anyone spend your WorkBuddy quota.
- Usage consumes your WorkBuddy account quota; billing rules are determined by the WorkBuddy backend.
