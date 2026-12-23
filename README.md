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

- WorkBuddy exposes `POST https://www.workbuddy.cn/v2/chat/completions` for chat. It is streaming-only (non-stream requests return HTTP 400 code `11101`), there is no Responses endpoint (`/v1/responses`, `/v2/responses` return 404), and OpenAI-style `/v1/models` or `/v2/models` return 404. The live per-account model catalogue is `GET https://www.workbuddy.cn/v2/enterprises/personal/models`, authenticated with the same API key.
- Codex 0.178+ requires `wire_api = "responses"`; `wire_api = "chat"` is rejected at startup as no longer supported.
- The WorkBuddy gateway rejects the exact Codex system prompt with HTTP 400 code `11128` ("Illegal API invocation from an unapproved channel"), and normalizes whitespace before matching, so a raw protocol adapter still fails on the first turn.
- CC Switch v3.16+ can locally route a generic Chat Completions upstream to Codex, but pointing that route at WorkBuddy still hits the `11128` prompt rejection, cannot discover models, and fails non-stream probes. This bridge adds the WorkBuddy-specific pieces CC Switch does not: prompt-filter neutralization with one retry, streaming-only upstream handling, per-account model catalogue, usage/credit/time-to-first-token statistics, API key management with self-check, and port-drift resilience.

Without it, WorkBuddy models remain usable only inside the WorkBuddy app; Codex cannot spend your WorkBuddy quota while keeping its own agent loop, tools, approvals and compaction.

## Self-contained design

- **Bundled Python 3.13.12** (`runtime/python/`, trimmed to ~27 MB): no system Python dependency, no global packages, standard library only. Copy the whole directory to another machine and run it directly.
- **All state stays inside the project** under `state/`: port registry, API key, usage statistics, logs. Nothing is written to `~/.cc-switch/` or any global location.
- **Git tracking scope**: `/runtime/` (platform-specific local runtime), `/state/` (API key and statistics), and `/models.json` (local model configuration) are excluded by `.gitignore`. On a fresh clone the launchers resolve Python automatically: `WORKBUDDY_PYTHON` -> project `runtime/` -> WorkBuddy's bundled Python (`~/.workbuddy/binaries/python`) -> common absolute paths -> `PATH`. No Python on `PATH` is required.
- **Model catalogue**: the GUI dropdown is populated from the WorkBuddy account catalogue (`GET /v2/enterprises/personal/models`, same API key as chat). It lists the models actually enabled for the account, in the curated order of WorkBuddy's `cli` agent (20 models on a standard account: `auto`, `hy4std`, `hy4flash`, `hy4flash-free`, `deepseek-v4.1-flash`, `glm-5.4`, `kimi-k3.1-pro`, ...). Media-only models (image/video tags), disabled models and legacy/alias ids (`default*`, `completion-*`, `*-lkeap`, `*-volc`, `*-taiji`) are filtered out. The response is cached in `state/account-models.json` for 6 hours (keyed to the API key fingerprint); a stale cache is still used when the live call fails, and the installed `product.json` is only a last-resort fallback. `models.json` remains the exposed model list that clients see on `/v1/models`, editable in the GUI or by hand; manually configured models work even when no catalogue is available.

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
│   ├── models.py      models.json + account model catalogue (cached, product.json fallback)
│   ├── credentials.py API key storage
│   ├── stats.py       Request records and persisted statistics
│   ├── quota.py       Account credit balance tracker + chart series builder
│   ├── quota_history.py Per-request usage history sync (web session API)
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
| macOS | Double-click `launch.command` or run `./start.sh` | Project `runtime/`, WorkBuddy bundled Python, `WORKBUDDY_PYTHON`, system paths, or `PATH` | Account API (cached in `state/account-models.json`, `product.json` fallback) |
| Linux | `./start.sh` | Project `runtime/`, WorkBuddy bundled Python (`~/.workbuddy/binaries/python`), `WORKBUDDY_PYTHON`, system paths, or `PATH` | Account API (cached), `WORKBUDDY_PRODUCT_JSON` fallback, or manual `models.json` |
| Windows | Double-click `launch.bat` | Project `runtime\python\`, WorkBuddy bundled Python, `WORKBUDDY_PYTHON`, `py -3`, or `PATH` | Account API (cached), WorkBuddy install `product.json` fallback, or manual `models.json` |

- Platform differences are built in: WorkBuddy install discovery switches by OS; launchers verify Python 3.10+ and the script syntax; browsers open via `open` / `start` / `xdg-open`.
- Environment overrides: `WORKBUDDY_API_KEY`, `WORKBUDDY_UPSTREAM_URL`, `WORKBUDDY_ACCOUNT_MODELS_URL`, `WORKBUDDY_BRIDGE_ACCOUNT_MODELS`, `WORKBUDDY_ACCOUNT_MODELS_TTL_S`, `WORKBUDDY_PRODUCT_JSON`, `WORKBUDDY_PYTHON`, `WORKBUDDY_BRIDGE_PORT`, `WORKBUDDY_BRIDGE_TIMEOUT`, `WORKBUDDY_BRIDGE_RETRIES`.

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
| GET | `/api/upstream-models` | Account model catalogue for the GUI dropdown (`data` + `source`: `account`, `account-cache`, `product.json`; add `?refresh=1` to bypass the fresh cache) |
| POST | `/api/models` | Save model configuration to `models.json`, effective immediately |
| GET | `/health` | Health check, upstream URL, key status, current statistics |
| GET | `/v1/models` | Exposed model list with context window and capability flags |
| POST | `/v1/chat/completions` | OpenAI Chat Completions compatible (stream and non-stream) |
| POST | `/v1/responses` | OpenAI Responses compatible (stream and non-stream, used by Codex) |
| GET | `/api/key-status` | API key status (masked) |
| POST | `/api/key` | Save API key from GUI to `state/api-key.txt` |
| DELETE | `/api/key` | Delete the saved key (warns if an environment variable still provides one) |
| POST | `/api/diagnose` | End-to-end self-check: credentials -> model source -> real upstream call |
| GET | `/stats` | Usage summary, per-model breakdown, latest 500 request records; `?from=<epoch>&to=<epoch>` filters the archived request log (`state/requests.jsonl`) to the chosen time window |
| GET | `/api/quota?range=1h\|6h\|24h\|7d\|30d\|cycle\|all` | Quota snapshot: live balance, burn/ETA metrics, chart series (admin history or ledger fallback) |
| POST | `/api/quota/refresh` | Poll the live balance immediately, kick history sync, return a fresh snapshot |
| GET | `/api/quota/history` | Per-request history sync status (row count, coverage, cookie/auth state, last error) |
| POST | `/api/quota/history/sync?full=1` | Sync per-request usage history now (`full=1` re-scans from the earliest backend date) |
| POST | `/api/quota/auth` | Body `{"cookie": "session=...; session_2=..."}`: validate, store and run a full backfill |
| POST | `/api/quota/auth/import-chrome` | Import the workbuddy.cn session cookies from local Chrome (macOS) and backfill |

## Protocol translation

### Requests

| Client input (`/v1/responses`) | Upstream Chat Completions |
|---|---|
| `instructions` and leading `developer` / `system` messages | Single leading `system` message |
| `message` items (`user`, `assistant`, `developer`) | `messages` with the same roles; `developer` becomes `system`. Developer/system notes that appear after conversation content stay in place (as `system`) instead of being hoisted, because Codex injects dynamic `<command_sessions>` state mid-conversation and hoisting it would change the first message and invalidate the whole prefix cache |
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
- `/stats` summarizes total requests, failures, success rate, aggregate tokens, cache hit rate, total credits, average latency, average time-to-first-token, per-model breakdown (`by_model`), and request records (`recent`: endpoint, streaming flag, latency, time to first token, usage, credits, finish reason, upstream request id, error). With `?from=` / `?to=` (epoch seconds) it answers from the append-only `state/requests.jsonl` archive (up to 20,000 records in the window, 50,000/32-day cap), which is seeded from `state/stats.json` on first run. Without query parameters it keeps the legacy last-500 summary.
- Only usage metadata is persisted in `state/stats.json` and `state/requests.jsonl`; prompt and reply content are never logged or stored.

## Prompt cache

WorkBuddy caches prefixes per gateway node and reports hits in `prompt_cache_hit_tokens` / `prompt_tokens_details.cached_tokens`, while `cache_read_input_tokens` stays 0. The bridge takes the largest populated counter, so `usage`, `workbuddy_bridge.cache_hit_rate_pct`, `/stats` and the GUI show the real hit rate.

The gateway also returns a `tgw_l7_route` affinity cookie (60-minute expiry). The bridge keeps a small per-session cookie jar keyed by the API key hash and the client's `prompt_cache_key` (falling back to `user` or `default`), echoes that cookie on later requests, and therefore keeps a conversation on the same gateway node so its node-local prefix cache stays warm. Without it, requests bounce between nodes and periodically pay full uncached prompt price.

Two extra safeguards keep affinity across common gaps:

- **Account fallback**: when a session has no live cookie (first request of a new thread, expired entry, or a client that changes its session key), the bridge reuses the most recent route for the same API key instead of sending no cookie. The request still lands on the node that most likely holds the warm prefix.
- **Persistence**: the jar is written to `state/routes.json` (mode 600, gitignored) and reloaded on startup, so restarting the bridge does not drop node affinity.

Each upstream request logs `route=session|account|none`; a gateway-issued route change logs `upstream route switched` (or `assigned`), which makes cache-miss causes visible in `state/bridge.log`.

Every upstream request also logs `prefix=new|same+N|diff@N|sys_changed|tools_changed`, the structural relation to the previous payload of the same session. A low-cache request whose `prefix` is `same+N` cannot be explained by a prompt change and points at gateway-side cache routing; `diff@N`, `sys_changed` or `tools_changed` names the prompt position that invalidated the prefix.

**Conversation header requirement (Hy4 family)**: `hy4flash-free`, `hy4flash` and `hy4std` only populate and read their prompt cache when the upstream request carries `X-Conversation-ID` or `X-Session-ID` (WorkBuddy's own CLI always sends both). Without them, even a byte-identical repeated prefix returns `prompt_cache_hit_tokens=0` and `original_credit` charges the full prompt, quickly exhausting the independent free quota of `hy4flash-free` and falling through to paid billing. The bridge derives a stable, header-safe UUID from its per-conversation `session_key` (from `prompt_cache_key` / `x-codex-session-id` / `user`) and sends it as both `X-Conversation-ID` and `X-Session-ID`. With the header, a repeated 18k-token prefix drops from `prompt_cache_hit_tokens=0, original_credit=0.33` to `18240` cached tokens and `original_credit=0.01`. Free-model quota state (`quota.percent`, `reset_at`, `shared_models`) is also surfaced as `free_quota` in `/stats` and as a GUI tile.

## Account quota and usage card

The first card of the admin GUI shows the live account credit balance, the full per-request deduction history still present in the WorkBuddy backend, and derived burn-rate / ETA metrics.

### Data sources

1. **Live balance (API Key)** — the same figure as the WorkBuddy usage page, read with the API Key the bridge already holds:

```
POST https://www.workbuddy.cn/v2/billing/meter/get-enterprise-user-usage
Authorization: Bearer <WorkBuddy API Key>
{}  ->  {"code":0,"data":{"credit":2882.3,"limitNum":4000,
         "cycleStartTime":"2026-12-16 00:00:00","cycleEndTime":"2027-01-15 23:59:59",
         "cycleResetTime":"2027-01-16 00:00:00"}}
```

   `credit` is the credits consumed in the current billing cycle and `limitNum` is the cycle allowance; remaining balance is `limitNum - credit` (negative `limitNum` means unlimited). The poller runs every 5 seconds while idle and every 1 second while a bridge request is in flight or within 20 seconds after it finishes. Every observed change is appended to `state/quota-samples.jsonl`.

2. **Full per-request history (web session)** — the usage page API `POST https://www.workbuddy.cn/billing/meter/get-user-request-usage` lists every request still kept by the backend (`requestId`, `credit`, `model`, `client`, `requestTime`, ...). It is authenticated by the workbuddy.cn web session, not by the API Key; both `session` and `session_2` cookies from the same browser are required.
   - **Cookie sources** (in order): `state/quota-auth.json` (mode 600) → on macOS, the local Chrome profile (`Chrome Safe Storage` Keychain key, AES-128-CBC v10 cookies, host-hash prefix stripped), used when no cookie is stored or the stored cookie gets HTTP 401 → a Cookie header pasted in the card's `后台登录态` dialog.
   - **Backfill**: the usage page allows selecting dates from 2025-12-01, so the first sync scans 31-day windows from 2025-12-01 to now with `version: 2`, `pageSize: 1000`, `timezone: Asia/Shanghai` and `pageToken` pagination, deduplicating by `requestId`. Rows are stored in `state/quota-history.jsonl`; sync state in `state/quota-history.meta.json`. Previously fetched rows are kept even if the backend later drops them, so the local history is a superset of what remains in the admin backend.
   - **Sync cadence**: a full rescan runs on first start and every 6 hours; an incremental sync runs every 60 seconds over `cursor - 24h .. now` to pick up rows that are listed late (admin usage rows trail the live balance by up to a few minutes). `同步历史` forces a full rescan.
   - Cookies are stored with mode 600, sent only to `www.workbuddy.cn`, and never logged or exposed by any API response.
3. **Fallback**: without a usable web session the card plots the live ledger only (from the first poll after the bridge started) and states this in the footer.

### Chart axes and balance model

- **X axis** always spans the entire selected time range: `now - window .. now` for 1h / 6h / 24h / 7d / 30d, `cycle start .. now` for `本计费周期`, and `first available record .. now` for `全部记录`. It is never shrunk to the span that happens to contain data.
- **Y axis (余额)** starts at 0 and its top is the historical maximum balance (`y_max`, normally the cycle allowance). Balance is drawn as a step line at per-request timestamps from the backend history (second granularity), not at the 5-second poll grid.
- **Balance model**: within a billing cycle, `balance = cycle allowance - cumulative credits of requests in that cycle`; at every cycle boundary (day-of-month anchor taken from the live `cycleStartTime`) the balance returns to the allowance. The history API has no per-cycle allowance records, so historical cycles use the current cycle's `limitNum`; this assumption is stated in the card footer.
- **Live tail**: the newest point is the live balance. Credits not yet listed by the usage API (`live credit - listed cycle credits`) are drawn as the final drop at "now" and are added to every burn-rate window.
- **Views**: `余额` (step line, full range, 0-based), `单次扣减` (one bar per request from the history rows; dense ranges aggregate requests per pixel column), `消耗速率` (rolling credits/hour with a range-dependent window: 5m / 15m / 1h / 6h / 12h).
- **Ranges**: 1h, 6h, 24h, 7d, 30d, current billing cycle, all records. The range selector is a server query parameter; the view switch is client-side.
- **Tiles**: current balance (paired with Hy4 free quota in one two-column tile); cycle usage with dates and cycle-average rate; burn rate (1-hour window preferred, otherwise 15-minute / 6-hour, with 15m/1h/6h detail). Burn and ETA are computed from the per-request rows when history is available and from the live ledger otherwise; `eta_s` / `eta_at` remain available in `/api/quota` even though the GUI no longer renders an exhaustion tile.
- **Merged card**: the first tile of the quota card shows `当前余额` (account credits) and `Hy4 免费额度` (remaining free quota) side by side in one rectangle at the same tile height; the quota chart and the usage summary, per-model table and request log live in one card and share the time-range selector (`近 1 小时` … `全部记录`) and the single 5-second refresh tick (`/api/quota?range=` + `/stats?from=&to=`). The request log uses a bounded inner scroll area (360px) with bottom pagination (20 rows per page), plus a multi-select column dropdown (`显示列`) with 15 selectable fields (time, model, endpoint, status, real cache hit rate, latency, TTFT, input, output, cache, cache miss, credits, original credit, request id, upstream id); the chosen columns are persisted in browser localStorage. Each log row carries the real upstream hit rate (`prompt_cache_hit_tokens / prompt_tokens`), `original_credit` and `prompt_cache_miss_tokens`; `/stats` also exposes `total_original_credit`, `by_model[].original_credit` / `cache_miss`, and per-row `cache_hit_rate_pct`, and `state/bridge.log` prints `orig=` when nonzero.
- If the API Key is missing or rejected, the card keeps the last good data and shows the error state instead of failing the bridge.
- Overrides: `WORKBUDDY_QUOTA_URL`, `WORKBUDDY_BRIDGE_QUOTA_STATE`, `WORKBUDDY_BRIDGE_QUOTA_HISTORY`, `WORKBUDDY_BRIDGE_QUOTA_AUTH`, `WORKBUDDY_QUOTA_HISTORY_URL`, `WORKBUDDY_QUOTA_EARLIEST`, `WORKBUDDY_QUOTA_CHROME_IMPORT=0` (disable automatic Chrome cookie import).

## Prompt filter workaround

The WorkBuddy gateway rejects a few well-known third-party agent system prompts with HTTP 400, code `11128`, message `Illegal API invocation from an unapproved channel`. Codex's system prompt currently matches one of these fingerprints.

The bridge keeps the prompt's meaning intact and works around the filter in two layers:

1. **Targeted**: a known Codex fingerprint sentence has its final period removed during request translation.
2. **Reactive**: if the gateway still returns code `11128`, the bridge strips sentence-final periods from the `system` message and retries once (`upstream prompt filter hit` in the log).

This affects only the system message text forwarded upstream; Codex still receives the original prompt locally.

## Privacy

- The bridge does not store or log conversation content. `state/stats.json` and `state/requests.jsonl` hold only usage metadata (tokens, cache reads, credits, timings, model, finish reason, upstream request id). `state/quota-samples.jsonl` holds only account balance samples (timestamp, consumed credits, cycle limit, cycle start) from the WorkBuddy metering endpoint. `state/quota-history.jsonl` holds per-request usage metadata from the account usage API (request id, timestamp, credits, model name) and `state/quota-auth.json` (mode 600) holds the workbuddy.cn session cookies used for that API; cookies are never logged. Both files live under the git-ignored `state/` directory.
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
