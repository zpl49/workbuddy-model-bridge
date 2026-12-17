# CodeBuddy Bridge Operations Guide

End-to-end walkthrough from getting the project to daily use. About 10 minutes in total (excluding CLI login).

---

## Connection overview

```
Codex
  └─ openai_base_url → http://127.0.0.1:15721/v1   (CC Switch, already configured)
       └─ routes to the codebuddy-bridge provider
            └─ http://127.0.0.1:15723/v1            (this bridge)
                 └─ codebuddy -p --output-format stream-json
                      └─ WorkBuddy account quota + models
```

**Key point**: Codex does not need a new `openai_base_url`; it already points to CC Switch. Add one provider in CC Switch, and keep choosing models in Codex.

---

## Phase 0 · Check the environment (1 minute)

```bash
# Project path
cd /Users/frank/Work/codebuddy-bridge

# Python discovery works without runtime/ and without Python on PATH
. ./bootstrap.sh && find_python "$PWD" && "$PY" -V
# Expected: a Python 3.10+ path (prefers runtime/, then WorkBuddy bundled Python)

# CLI binary exists
ls /Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy
```

Python resolution order: `CODEBUDDY_PYTHON` -> project `runtime/python/` -> WorkBuddy bundled Python (`~/.workbuddy/binaries/python/versions/*`) -> common absolute locations -> `PATH`. A fresh clone works on a machine where `python3` is not on `PATH`, as long as WorkBuddy has been launched once.

Proceed only when both checks pass.

---

## Phase 1 · API key credentials (one-time setup)

The bridge authenticates with a **CodeBuddy API Key**; no QR login is needed. On the first run of `launch.command`, the script prompts you to paste the key and saves it to `state/api-key.txt` (mode 600), then reads it automatically on every later launch.

**How to get an API key:**

1. Open https://copilot.tencent.com/profile/ in a browser and sign in with your WorkBuddy account.
2. Find the "API Key" / "Access Key" section and create or copy a key.
3. Paste it when the launcher prompts on first run.

If you already have a key, write it directly to skip the prompt:

```bash
printf 'your-api-key' > /path/to/codebuddy-bridge/state/api-key.txt
chmod 600 /path/to/codebuddy-bridge/state/api-key.txt
```

Or use an environment variable (it takes precedence over the file):

```bash
export CODEBUDDY_API_KEY="your-api-key"
```

For mainland China accounts the script sets `CODEBUDDY_INTERNET_ENVIRONMENT=internal` automatically.

**Verify:** send a request after startup; a normal reply means authentication works. A 502 containing `API Key invalid` means the key is wrong and must be reconfigured.

## Phase 2 · Start the bridge

**Recommended: double-click `launch.command`** (macOS). It performs the Phase 0 environment checks, handles Phase 1 authentication automatically, starts the service, mirrors logs to the terminal, and opens the admin GUI in the browser. Logs are also appended to `state/bridge.log`.

Authentication is automatic: when the script detects an unauthenticated CLI, it opens a Terminal window running `/login` for QR authorization and polls every 5 seconds, starting the service as soon as login succeeds (up to 300 seconds; adjust with `CODEBUDDY_LOGIN_WAIT`). If the OS blocks launching Terminal (permission restrictions), the script prints the login command for manual execution and keeps polling. Login is required only once; the CLI remembers it afterwards.

Manual start:

```bash
cd /Users/frank/Work/codebuddy-bridge
./start.sh
```

Expected output:

```
[INFO] bridge listening on 127.0.0.1:15723 (...)
[INFO] GUI: http://127.0.0.1:15723/
```

The admin GUI opens automatically after startup. If it does not, open the GUI URL printed in the log.

**Keep this terminal window open.** The service runs in the foreground; press Ctrl-C to stop it.

### What the admin GUI provides

The browser opens `http://127.0.0.1:<current-port>/` on launch:

- **API connection info**: Base URL, Chat/Responses endpoints, API Key, and protocol, each with one-click copy for CC Switch.
- **Credentials**: Paste and save the CodeBuddy API Key directly to `state/api-key.txt` (mode 600) without touching the terminal. "Delete/Unbind" clears the key and disconnects it; if the key comes from an environment variable, the GUI warns that it must be removed from the launch environment before re-entering a new key.
- **Privacy shield**: Enabled by default; blocks CLI conversation telemetry/trace uploads (standard reports, OTLP traces, Galileo) using native CLI switches while preserving usage/credit accounting. One click toggles it (persisted in `state/privacy.json`, effective on the next request). It covers requests routed through this bridge; the standalone WorkBuddy desktop client has its own upload path and is not covered.
- **End-to-end self-check**: Click "Test" to check CLI binary -> Node -> credentials -> model source -> exposed models -> **real model call**. All green means the setup is equivalent to a working API provider; failed checks include remediation hints.
- **Model configuration**: Only the `auto` model exists by default. Pick any model from the WorkBuddy `product.json` catalogue (~42 models) to add, edit the public ID / CLI model value / context window, and click "Save" to write `models.json` and refresh the registry.
- **Usage & Logs**: Summary cards for total requests, success rate, tokens, cache hit rate, credits, and average latency; a per-model usage table; and a request log with status filtering, search, and expandable full telemetry (usage breakdown, stages, modelUsage, CLI init, finish reason, context usage, credits). Refreshes every 5 seconds.

The Base URL shown in the GUI updates automatically when the port drifts. Saving an API key triggers a self-check automatically.

### Port drift

If 15723 is occupied, the service tries 15724, 15725, and so on (up to 20 ports). The current address is stored in:

```bash
cat state/bridge.json
```

```json
{
  "port": 15724,
  "base_url": "http://127.0.0.1:15724/v1",
  "models": [...],
  "updated_at": "..."
}
```

**Read this file when configuring the CC Switch base URL; do not hard-code the port.**

### Run in the background (optional)

To keep the service running after closing the terminal, use a LaunchAgent. This modifies system configuration and requires explicit confirmation before setup.

### Quick health check

Open another terminal:

```bash
curl --noproxy '*' -s http://127.0.0.1:15723/health | python3 -m json.tool
```

Check for `status: ok` and `cli_exists: true`.

---

## Phase 3 · Add the provider in CC Switch (GUI)

Open CC Switch and add a new Codex provider:

| Field | Value |
|---|---|
| Name | `codebuddy-bridge` (any name) |
| Base URL | `http://127.0.0.1:15723/v1` (use `state/bridge.json` if the port drifts) |
| API Key | Any non-empty string such as `local-bridge` (the bridge does not validate it; the CLI uses its own credentials) |
| Protocol | `responses` (for Codex) or `chat_completions` |
| Model list | `auto`, `deepseek-v3-2-volc`, `glm-5.1`, `kimi-k2.5`, `minimax-m2.7`, `glm-5v-turbo`, `glm-5.0`, `glm-4.7` |

CC Switch can also fetch the model list from `GET /v1/models`. To add models, edit `models.json`.

**Note**: add a new provider only; do not modify the existing aihubmix / codex-official providers.

---

## Phase 4 · Switch models in Codex

Codex does not need a base URL change. Pick a model from the newly added provider in the Codex model selector.

Alternatively edit the top-level values in `~/.codex/config.toml`:

```toml
model = "ccs-codebuddy-bridge/auto"   # use the prefix actually generated by CC Switch
model_reasoning_effort = "high"
```

Reasoning effort maps to the CLI `--effort` flag:

| Codex input | CLI level |
|---|---|
| minimal / none | minimal |
| low | low |
| medium / med | medium |
| high | high |
| xhigh / higher | xhigh |
| max | max |
| ultracode | ultracode |

---

## Phase 5 · End-to-end verification

### 5.1 Call the bridge directly

```bash
curl --noproxy '*' -sS http://127.0.0.1:15723/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"say one word"}],"reasoning_effort":"low"}'
```

A successful response should include:

- `choices[0].message.content` — model reply
- `usage.prompt_tokens_details.cached_tokens` — cached token count
- `codebuddy_bridge.cache_hit_rate_pct` — cache hit rate
- `codebuddy_bridge.total_cost_usd` — cost
- `codebuddy_bridge.credits` / `credit_status` — WorkBuddy credit consumption
- `codebuddy_bridge.context_used` / `finish_reason` / `usage_by_category` — context usage, finish reason, and context composition

### 5.2 Call through CC Switch

```bash
curl --noproxy '*' -sS http://127.0.0.1:15721/v1/responses \
  -H "Content-Type: application/json" \
  -d '{"model":"<full model name shown in CC Switch>","input":"say one word"}'
```

### 5.3 Inspect the statistics report

```bash
curl --noproxy '*' -s http://127.0.0.1:15723/stats | python3 -m json.tool
```

Useful fields: `success_rate_pct`, `cache_hit_rate_pct`, `total_cost_usd`, `total_credits`, `avg_latency_ms`, `avg_api_latency_ms`, `aggregate_usage`, `by_model` (per-model usage), and `recent` (latest 500 full telemetry logs). The GUI "Usage & Logs" page shows the same data.

### 5.4 Real-world verification

Send a message from Codex. The bridge terminal should log a line like:

```
[INFO] cb_xxxx model=auto effort=low in=123 cache=45 out=67 cost=$0.000xxx 3400ms
```

---

## Daily use

### Start / stop

```bash
./start.sh          # Start in foreground
Ctrl-C              # Stop
```

### Change the model list

Two options, neither requires code changes:

- **GUI (recommended)**: select an upstream model from the dropdown, add it, edit fields, and click "Save". Changes take effect immediately.
- **Edit the file manually**: edit `models.json`, then restart the service (it loads on startup).

After saving, refresh the model list in CC Switch to see the new models.

```json
{"id": "public-name", "real_model": "cli --model value", "context_window": 200000,
 "capabilities": ["chat","tools"], "name": "Display Name"}
```

`real_model: null` omits `--model` and uses the CLI default.

Restart the service after editing, then refresh the model list in CC Switch.

### Privacy shield

The shield is on by default. Each CLI call launched by the bridge is started with `DISABLE_TELEMETRY=1`, `DISABLE_GALILEO=1`, `CODEBUDDY_CODE_ENABLE_TELEMETRY=0`, `CLAUDE_CODE_ENABLE_TELEMETRY=0`, `CODEBUDDY_DISABLE_TRACE_COLLECTOR=1`, `OTEL_SDK_DISABLED=true`, and OTLP exporters set to `none`, so the CLI does not upload standard reports (`/v2/report`), OTLP traces (`/v1/traces`), or Galileo telemetry. Usage and credit accounting remain unchanged.

- Check status: `curl --noproxy '*' -s http://127.0.0.1:15723/api/privacy`
- Disable temporarily: `curl --noproxy '*' -s -X POST http://127.0.0.1:15723/api/privacy -H "Content-Type: application/json" -d '{"enabled":false}'`
- Re-enable: same with `{"enabled":true}`
- Scope: applies to CLI invocations spawned by this bridge. Model inference still reaches the upstream model service, and a standalone WorkBuddy desktop client manages its own telemetry independently.

### View usage

- Live: `curl --noproxy '*' -s http://127.0.0.1:15723/stats`
- Persisted: `state/stats.json` (includes credits, context composition, stages, init, and all other native CLI telemetry)
- WorkBuddy dashboard: account quota (the authoritative billing view)

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| 502 `Authentication required` | CLI is not logged in | Complete Phase 1 |
| 502 `CLI call failed after 3 attempts` | Wrong CLI path / crash | Check `cli_exists` in `/health`; set the path with `CODEBUDDY_CLI` |
| Port unreachable | The port drifted | Read `state/bridge.json` for the current port |
| Upstream 502 Bad Gateway | Local proxy hijacking | The bridge strips proxy variables; check whether Clash also proxies port 15723 |
| Cache hit rate 0 | Every prompt is different | Expected; check `NO_PROXY` to ensure traffic is not detoured |
| Slow responses | Each request starts a CLI process | Inherent limitation; streaming is not token-by-token |
| Cost shows 0 | CLI `result` event had no cost | Check `codebuddy_bridge.duration_ms`; use the WorkBuddy dashboard for billing |

### Inspect logs

Watch the bridge terminal directly. For more verbose diagnostics:

```bash
CODEBUDDY_BRIDGE_RETRIES=4 ./start.sh
```

---

## Migrating to a new machine

1. Copy the entire `codebuddy-bridge/` directory (~27 MB with the trimmed runtime).
2. Confirm the target is an Apple Silicon Mac.
3. Install WorkBuddy on the target and log in to the CLI (Phase 1).
4. Run `./start.sh`.
5. Reconfigure the provider address in CC Switch.

No global Python installation is needed; the launchers use `runtime/python/` or WorkBuddy's bundled Python automatically.

---

## Boundaries and limitations

- **The CLI binary is not portable**: it lives inside `/Applications/WorkBuddy.app` along with its login state. That is the only external dependency.
- **Protocol aligned with real providers**: a real aihubmix Responses stream was captured and compared field by field. The bridge implements the four-line SSE format (`id` / `event` / `:HTTP_STATUS/200` / `data`), complete response fields, Responses-style usage (`input_tokens/output_tokens/*_details/x_details`), standard error objects, and HTTP 429 for rate limits. Codex dispatches on the `event:` line, which was the root cause of earlier reconnect loops.
- **Streaming**: `/v1/responses` supports SSE with the same event names and structure as real providers and terminates with `response.completed`. Reasoning mode returns a reasoning item with a summary.
- **Cost accounting**: `total_cost_usd` is an estimate reported by the CLI; actual billing is shown in the WorkBuddy dashboard.
- **Rate limits are per model**: when one model returns 429, switching to another accessible model usually continues; the GUI self-check reports the limit and reset time explicitly.
- **Existing configurations are left untouched**: this project does not modify Codex `config.toml` or existing CC Switch providers. Integration changes are executed only after confirmation.

---

## Quick reference

```bash
DIR=/Users/frank/Work/codebuddy-bridge

# Start
cd $DIR && ./start.sh

# Health check
curl --noproxy '*' -s http://127.0.0.1:15723/health | python3 -m json.tool

# Current port
cat $DIR/state/bridge.json | grep -E '"port"|"base_url"'

# Usage report
curl --noproxy '*' -s http://127.0.0.1:15723/stats | python3 -m json.tool

# Test request
curl --noproxy '*' -sS http://127.0.0.1:15723/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"hi"}]}'

# CLI auth status
/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy auth status
```
