# CodeBuddy Bridge

Wraps the WorkBuddy / CodeBuddy CLI as an OpenAI-compatible local API provider for CC Switch / Codex. It uses your own WorkBuddy account quota without requesting extra company resources.

## Self-contained design

- **Bundled Python 3.13.12** (`runtime/python/`, trimmed to ~27 MB): no dependency on system Python and no global packages; standard library only, with pip/Tk/headers/tests/caches removed. Copy the whole directory to any Apple Silicon Mac and run it directly.
- **All state stays inside the project** under `state/`: port registry and usage statistics. Nothing is written to `~/.cc-switch/` or any external directory.
- **Relative path resolution**: `start.sh` locates the project root from any working directory.
- **Git tracking scope**: `/runtime/` (platform-specific local runtime), `/state/` (API key and statistics), and `/models.json` (local model configuration) are excluded by `.gitignore`. On a fresh clone the launchers resolve Python automatically: `CODEBUDDY_PYTHON` -> project `runtime/` -> WorkBuddy's bundled Python (`~/.workbuddy/binaries/python`, present alongside the CLI) -> common absolute paths -> `PATH`. No Python on `PATH` is required. The GUI creates `models.json` on the first model save (falls back to `auto` when missing).

> The only external dependency is the **CodeBuddy CLI itself** (inside `/Applications/WorkBuddy.app`, along with its login state), which cannot be bundled. It is auto-detected at startup; override the path with `CODEBUDDY_CLI`.

## Prerequisites (one-time)

Authenticate with a **CodeBuddy API Key**; QR login is not required:

1. Open https://copilot.tencent.com/profile/, sign in, and copy your API Key.
2. Open the admin GUI, paste the key under "Credentials", and save it (stored in `state/api-key.txt`, mode 600).

You can also write `state/api-key.txt` directly or set the `CODEBUDDY_API_KEY` environment variable. The mainland China edition automatically sets `CODEBUDDY_INTERNET_ENVIRONMENT=internal`.

## Project layout

```
codebuddy-bridge/
├── bridge.py          Entry point (starts the backend only)
├── backend/           Python backend (standard library, no third-party deps)
│   ├── main.py        Argument parsing, port drift binding, registry, lifecycle
│   ├── server.py      HTTP server, routing, SSE streaming
│   ├── config.py      Paths and constants
│   ├── cli.py         CLI invocation (environment, command, retries)
│   ├── models.py      models.json + product.json model catalogue
│   ├── protocol.py    Responses/Chat protocol mapping
│   ├── credentials.py API key storage
│   ├── privacy.py     CLI telemetry egress shield
│   ├── stats.py       Request records and CLI telemetry statistics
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
├── launch.bat         One-click launcher (Windows fallback)
├── bootstrap.sh       Shared POSIX Python discovery (no PATH Python required)
├── start.sh           Manual launch script
└── runtime/python/    Optional bundled Python 3.13.12 (local, ignored by git)
```

## Cross-platform support

| OS | Launch | Python | CLI |
|---|---|---|---|
| macOS | Double-click `launch.command` or run `./start.sh` | Project `runtime/`, WorkBuddy bundled Python, `CODEBUDDY_PYTHON`, system paths, or `PATH` | Bundled in WorkBuddy.app |
| Linux | `./start.sh` | Project `runtime/`, WorkBuddy bundled Python (`~/.workbuddy/binaries/python`), `CODEBUDDY_PYTHON`, system paths, or `PATH` | Specify with `CODEBUDDY_CLI` |
| Windows | Double-click `launch.bat` | Project `runtime\python\`, WorkBuddy bundled Python, `CODEBUDDY_PYTHON`, `py -3`, or `PATH` | WorkBuddy install dir or `CODEBUDDY_CLI` |

- Platform differences are built in: CLI candidate paths switch by OS; Node is discovered from PATH or WorkBuddy's bundled runtime (`darwin-arm64` / `win32-x64`); on Windows, `.cmd` targets run via `cmd /c` and JS entry points run via `node <script>`; browsers open via `open` / `start` / `xdg-open`.
- Override with environment variables: `CODEBUDDY_CLI`, `CODEBUDDY_NODE`, `CODEBUDDY_PYTHON`, `CODEBUDDY_PRODUCT_JSON`, `CODEBUDDY_API_KEY`.

## Tests

```bash
python tests/test_platform.py          # Cross-platform unit tests (no network)
CODEBUDDY_API_KEY=... python tests/lifecycle_test.py   # Fresh-device full lifecycle test
```

`lifecycle_test.py` copies the project to a temporary directory (excluding `state/`) and verifies: unconfigured start -> key entry via GUI API -> self-check -> streaming and non-streaming calls -> statistics -> port drift -> cleanup. The real-call phase is skipped when no key is provided.

## Launch

```bash
./start.sh
```

- Default listener: `127.0.0.1:15723`.
- **Port drift**: if the port is occupied, the server tries 15724, 15725, ... (up to 20 ports) and writes the active address to `state/bridge.json`.
- Upstream clients (CC Switch) can read `base_url` from `state/bridge.json` instead of hard-coding the port.
- Environment variables: `CODEBUDDY_BRIDGE_PORT` / `CODEBUDDY_BRIDGE_TIMEOUT` / `CODEBUDDY_BRIDGE_RETRIES`.

## CC Switch setup

Add a new provider:

| Field | Value |
|---|---|
| Base URL | `http://127.0.0.1:15723/v1` (read `state/bridge.json` when ports drift) |
| Protocol | `responses` or `chat_completions` |
| API Key | Any non-empty string (the bridge does not validate it; the CLI uses its own login/key) |
| Model list | See `models.json`, or fetch dynamically from `GET /v1/models` |

## Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/` | **Admin GUI** (opens automatically at launch) |
| GET | `/api/config` | Current configuration: base URL, endpoints, CLI, effort levels, exposed models |
| GET | `/api/upstream-models` | All chat models from WorkBuddy `product.json` (~42, used by the GUI dropdown). `--help` is deliberately ignored because it only exposes a lite subset. |
| POST | `/api/models` | Save model configuration to `models.json`, effective immediately |
| GET | `/health` | Health check, CLI status, current statistics |
| GET | `/v1/models` | Model list with context window and capability flags |
| POST | `/v1/chat/completions` | OpenAI Chat Completions compatible |
| POST | `/v1/responses` | OpenAI Responses compatible (used by Codex) |
| GET | `/api/key-status` | API key status (masked) |
| POST | `/api/key` | Save API key from GUI to `state/api-key.txt` |
| DELETE | `/api/key` | Delete/unbind the saved key (warns if an environment variable still provides one) |
| POST | `/api/diagnose` | End-to-end self-check (CLI / credentials / model source / real call) |
| GET | `/stats` | Usage summary, per-model breakdown, and the latest 500 request logs with full CLI telemetry |
| GET | `/api/privacy` | Privacy shield status and active native environment switches |
| POST | `/api/privacy` | Enable or disable the CLI telemetry shield (`{"enabled": true\|false}`) |

Use `--no-browser` to suppress opening the GUI at launch (for scripted scenarios).

## Provider-grade feedback

Every response includes a `codebuddy_bridge` object that CC Switch can read:

```json
"codebuddy_bridge": {
  "request_id": "cb_xxx",
  "real_model": "deepseek-v3-2-volc",
  "effort": "high",
  "total_cost_usd": 0.0012,
  "duration_ms": 3400,
  "duration_api_ms": 1200,
  "cache_hit_rate_pct": 94.6,
  "credits": 0.06,
  "credit_status": "known",
  "finish_reason": "stop",
  "context_used": 24216,
  "service_tier": "standard",
  "usage_by_category": {"systemPrompt": 2402, "conversation": 1616, "tools": 20171, "mcp": 0, "skills": 27},
  "session_id": "...",
  "num_turns": 3,
  "stages": [{"model": "deepseek-v4.1-flash", "usage": {}, "credits": 0.06}]
}
```

Standard `usage` is passed through completely: Responses uses `input_tokens/output_tokens/input_tokens_details/output_tokens_details/x_details`; Chat uses `prompt_tokens/completion_tokens`.

`/stats` summarizes total requests, success rate, aggregate tokens (including cache reads/writes and reasoning tokens), cache hit rate, total credits and cost, average latency and upstream API latency, per-model usage (`by_model`), and the latest 500 request logs (`recent`: endpoint, streaming flag, durations, turns, finish reason, context usage, usage categories, credits, modelUsage, CLI session init, stages, permission denials). The GUI "Usage & Logs" page presents summary cards, a per-model usage table, and expandable request logs in the style of mainstream provider consoles.

## Privacy shield

The bridge blocks CLI conversation telemetry egress by default while keeping usage accounting intact:

- Every CLI invocation receives native upstream switches (`DISABLE_TELEMETRY=1`, `DISABLE_GALILEO=1`, `CODEBUDDY_CODE_ENABLE_TELEMETRY=0`, `CLAUDE_CODE_ENABLE_TELEMETRY=0`, `CODEBUDDY_DISABLE_TRACE_COLLECTOR=1`, `OTEL_SDK_DISABLED=true`, and OTLP exporters set to `none`). These disable standard report events (`/v2/report`), OTLP trace export (`/v1/traces`), and Galileo telemetry uploads from the CLI.
- The bridge itself never logs or persists prompt or reply content. `state/stats.json` stores only usage metadata (tokens, cache reads, credits, timings, model, stages).
- Toggle via the GUI "Privacy shield" card or `GET/POST /api/privacy`. State is persisted in `state/privacy.json` (enabled by default) and applies to the next request without restarting the service.
- Scope: this covers requests routed through this bridge (Codex / CLI invocations spawned by it). Model inference still sends prompts to the upstream model service, and the standalone WorkBuddy desktop client has its own upload path that this bridge cannot intercept. Per-request telemetry and trace logs are suppressed, while server-side billing and credit consumption remain the authoritative usage record.

## Parameter mapping

| OpenAI input | CLI flag |
|---|---|
| `model` | `--model` (resolved through `real_model` in `models.json`) |
| `reasoning.effort` / `reasoning_effort` | `--effort` (minimal/low/medium/high/xhigh/max/ultracode) |
| `messages[].content` | Joined into the prompt; system content is extracted separately |
| `max_tokens` | Ignored (enforced by the CLI side) |

## Reliability design

- **Port drift**: on collision the port increments and the registry is refreshed every 10 seconds.
- **Retries**: failed CLI calls are retried twice with exponential backoff (1s / 2s / 4s).
- **Proxy isolation**: HTTP_PROXY and related variables are stripped when invoking the CLI so local proxies cannot hijack upstream connections.
- **Persistent statistics**: request records and full CLI telemetry (usage/credits/durations/context/stages/init) are stored in `state/stats.json` and survive restarts.

## Model configuration

Edit `models.json` to add or remove models without code changes:

```json
{"id": "public-model-id", "real_model": "cli --model value", "context_window": 200000, "capabilities": ["chat","tools"], "name": "Display Name"}
```

`real_model: null` omits `--model` and uses the CLI default model.

## Limitations

- The external protocol is strictly aligned with real Responses API providers (captured from aihubmix and compared field by field): four-line SSE format (`id` / `event` / `:HTTP_STATUS/200` / `data`), complete response objects, Responses-style usage (`input_tokens/output_tokens/*_details/x_details`, not Chat's `prompt_tokens`), standard error objects (`message/type/param/code`), and HTTP 429 for rate limits.
- `/v1/responses` supports SSE streaming with the same event names and fields as real providers (`response.created`, `response.in_progress`, `response.output_item.added`, `response.reasoning_text.delta`, `response.output_text.delta`, ..., `response.completed`).
- Incremental text is produced by the CLI in chunks rather than token-by-token, but the event sequence is complete, so Codex no longer reports `stream disconnected`.
- Each request starts one CLI process, so time-to-first-token is higher than a native API.
- Usage consumes your WorkBuddy account quota; actual billing rules are determined by the WorkBuddy backend.
