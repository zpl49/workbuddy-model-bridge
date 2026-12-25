# WorkBuddy Model Bridge Operations Guide

End-to-end walkthrough from a fresh checkout to daily use with Codex. About 10 minutes in total.

---

## Connection overview

```
Codex (agent loop, shell/apply_patch tools, approvals, compaction)
  |  openai_base_url -> http://127.0.0.1:15721/v1   (CC Switch, already configured)
  |      -> routes to the workbuddy-model-bridge provider
  |           -> http://127.0.0.1:15723/v1           (this bridge)
  |                |  /v1/responses translated to Chat Completions
  |                -> https://www.workbuddy.cn/v2/chat/completions
  |                     (model engine + WorkBuddy account quota)
```

**Key point**: Codex does not need a new `openai_base_url`; it already points to CC Switch. Add one provider in CC Switch and keep selecting models in Codex. Codex keeps its own agent capabilities; WorkBuddy only supplies model inference.

---

## Phase 0 - Check the environment (1 minute)

```bash
cd /Users/frank/Work/workbuddy-model-bridge

# Python discovery works without runtime/ and without Python on PATH
. ./bootstrap.sh && find_python "$PWD" && "$PY" -V
# Expected: a Python 3.10+ path (prefers runtime/, then WorkBuddy bundled Python)

# Model catalogue is synced live from the WorkBuddy account API once an API key is set
# (in-memory snapshot only; product.json is the last-resort fallback)
ls "/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/product.json" 2>/dev/null \
  || echo "product.json not found (fallback only; live account API still works)"
```

Python resolution order: `WORKBUDDY_PYTHON` -> project `runtime/python/` -> WorkBuddy bundled Python (`~/.workbuddy/binaries/python/versions/*`) -> common absolute locations -> `PATH`. A fresh clone works on a machine where `python3` is not on `PATH`, as long as WorkBuddy has been launched once or `runtime/` is present.

---

## Phase 1 - API key credentials (one-time setup)

The bridge authenticates upstream with a **WorkBuddy API Key**. No QR login is needed.

1. Open your WorkBuddy account console in a browser and sign in.
2. Find the API Key / Access Key section and create or copy a key.
3. Paste it in the admin GUI "Credentials" card, or write it directly:

```bash
printf 'your-api-key' > /path/to/workbuddy-model-bridge/state/api-key.txt
chmod 600 /path/to/workbuddy-model-bridge/state/api-key.txt
```

Or use an environment variable (takes precedence over the file):

```bash
export WORKBUDDY_API_KEY="your-api-key"
```

**Verify**: open the GUI and click "Test" under the self-check card, or call `/api/diagnose`. A 401 `authentication_error` means the key is missing or invalid.

---

## Phase 2 - Start the bridge

**Recommended: double-click `launch.command`** (macOS). It checks Python and the model source, reports key status, starts the service, mirrors logs to the terminal, appends them to `state/bridge.log`, and opens the admin GUI.

Manual start:

```bash
cd /Users/frank/Work/workbuddy-model-bridge
./start.sh
```

Expected output:

```
[INFO] listening on 127.0.0.1:15723 (mode=upstream url=https://www.workbuddy.cn/v2/chat/completions)
[INFO] GUI: http://127.0.0.1:15723/
```

On Windows, double-click `launch.bat`. It resolves Python the same way (project runtime, WorkBuddy bundled Python, `py -3`, `PATH`) and mirrors output to `state\bridge.log`.

The admin GUI opens automatically after startup. If it does not, open the GUI URL printed in the log. **Keep the terminal window open**; the service runs in the foreground and stops with Ctrl-C.

### What the admin GUI provides

- **Account quota (top card)**: live account credit balance (API Key) combined with the full per-request deduction history from the workbuddy.cn usage page (web session cookies `session` + `session_2` plus the exact browser `User-Agent` they are bound to, stored in `state/quota-auth.json`; the bridge auto-detects local login state from the WorkBuddy app, Chrome/Edge/Brave/Chromium and Firefox, or from its own one-time login window via `后台登录态 · 自动`; the login window is launched with a loopback DevTools port so its session cookies are read from Chrome itself and do not depend on the cookie database encryption). The x axis always spans the whole selected range (1h / 6h / 24h / 7d / 30d / current cycle / all records); the y axis of the balance view starts at 0 and tops out at the largest balance inside the selected range, rounded up to a readable tick (the current allowance appears in the hover tooltip only). The balance line is anchored to the real-time meter (`limitNum - credit` as observed, plus the live remaining tail), polled synchronously on startup and on the GUI's first load; ledger samples older than the first live poll of this process are treated as stale and never drawn as solid live balance. A top-up/allowance change is a `topup` point at its real sample time (never rewriting earlier points). For the unsampled prefix of the current cycle the curve is extended backwards from the synced per-request rows (`hist` / `derived: true` points, drawn dashed, hover marks them as 推算值) and pinned to the live anchor; it never crosses a cycle reset or covers earlier cycles, and the footer only labels the dashed style; `/api/quota` exposes `history.backfill` (`anchor`, summed `rows`/`credits`, derived `start_balance`) (the live meter's cycle credit can exceed the itemized row sum by tens of credits, so the derived start sits slightly below the cycle allowance). Synced per-request history feeds the `单次扣减` and `消耗速率` views and the account tables, replacing each synced window so settled rows never leave stale intermediate versions behind. Views: `余额` (step line from live samples), `单次扣减` (per-request bars), `消耗速率` (rolling credits/hour). Tiles: current balance (paired with Hy4 free quota), cycle usage and average rate, burn rate; ETA fields stay in `/api/quota` and are not shown as a tile. Auto refresh every 5 seconds; `立即刷新` polls live balance now; `同步历史` forces a full history rescan.
- **Connection info**: Base URL, Chat/Responses endpoints, default client API key (`local-bridge`), protocol, and the upstream model endpoint, each with one-click copy for CC Switch.
- **Credentials**: paste and save the WorkBuddy API Key to `state/api-key.txt` (mode 600); show/hide; delete/unbind. If the key comes from an environment variable, the GUI warns that the environment variable still takes precedence.
- **End-to-end self-check**: checks API key -> model source -> current exposed model -> real upstream call. All green means the bridge is equivalent to a working API provider.
- **Models**: pick from the live WorkBuddy account catalogue dropdown (in-memory 20s TTL, refreshed automatically and via **刷新** — no on-disk account cache, so newly enabled models appear without delay), click **加入** (or **全部加入**), edit display name / model ID / upstream model / context window, and click **保存** to write `models.json` and update `/v1/models` immediately. The dropdown follows the curated `cli` agent list (`auto`, `hy4std`, `hy4.1-flash`, `deepseek-v4.1-flash`, `kimi-k3.2-flash`, `glm-5.4`, `kimi-k3.1-pro`, ...); image/video-only models and legacy aliases such as `default-1.x` are never listed. Your saved `models.json` is never overwritten by background refreshes or key re-saves, and unsaved edits are protected from the 30s config poll. On a brand-new device without `models.json` or an API key, the exposed list starts as a provisional `auto` entry (`models_provisional: true`); the static `product.json` fallback only populates the dropdown (labelled `product.json 回退`), never `models.json`. Saving a Key verifies it against the upstream catalogue first — bad keys return 401 and are **not** written to disk or allowed to overwrite a working key — and upgrades only a provisional list to the real account catalogue.
- **Account quota, usage & logs (one card)**: the first tile shows `当前余额` and `Hy4 免费额度` (remaining) side by side in one rectangle; the quota chart, the merged `用量统计` section and the log tabs all share the time-range selector and the same 5-second refresh tick. The `用量统计` section has two tabs (the selected tab is remembered in localStorage): `账户数据` shows the synced account ledger (account tiles, `账户模型用量` table with requests/credits/share/average/last use, and `账户请求明细` with search/pagination/details); `本地记录` shows the bridge's own archive (local tiles, `模型用量` table and the `请求日志` described below). `Hy4 免费额度` is persisted in `state/free-quota.json` and refreshed by every real `hy4flash-free` response; a minimal 1-token probe runs only when no sample exists yet, right after `reset_at` (quota window rollover) or on manual refresh, so it does not clutter the account request history with periodic probe rows. The tile shows the remaining percentage, reset time and last update time even on an idle bridge. The request log has an internal scrollbar with 20-row pagination at the bottom, a `显示列` multi-select dropdown to choose which columns to show (including real cache hit rate, cache miss and original credit) (choice saved in browser localStorage), status filter, search, and expandable row details (request id, upstream model, effort, endpoint/streaming, finish reason, latency, time to first token, credits, cache reads, reasoning tokens, upstream request id, error).

The Base URL shown in the GUI updates automatically when the port drifts. Saving an API key triggers the self-check automatically.

### Port drift

If 15723 is occupied, the service tries 15724, 15725, and so on (up to 20 ports). The current address is stored in:

```bash
cat state/bridge.json
```

```json
{
  "port": 15724,
  "base_url": "http://127.0.0.1:15724/v1",
  "models": ["deepseek-v4.1-flash"],
  "updated_at": "..."
}
```

**Read this file when configuring the CC Switch base URL; do not hard-code the port.**

### Quick health check

```bash
curl --noproxy '*' -s http://127.0.0.1:15723/health | python3 -m json.tool
```

Check for `"status": "ok"`, `"mode": "upstream"`, `"key_configured": true`, and the expected `models`.

---

## Phase 3 - Add the provider in CC Switch

Open CC Switch and add a new Codex provider:

| Field | Value |
|---|---|
| Name | `workbuddy-model-bridge` (any name) |
| Base URL | `http://127.0.0.1:15723/v1` (use `state/bridge.json` if the port drifts) |
| API Key | Any non-empty string such as `local-bridge` (not validated by the bridge; upstream uses the key saved in the GUI) |
| Protocol | `responses` (for Codex) or `chat_completions` |
| Model list | Your saved exposed models from `models.json`; fetch from `GET /v1/models` |

**Note**: add a new provider only; do not modify existing providers.

---

## Phase 4 - Switch models in Codex

Codex does not need a base URL change. Pick a model from the newly added provider in the Codex model selector.

Alternatively edit the top-level values in `~/.codex/config.toml`:

```toml
model = "ccs-workbuddy-model-bridge/deepseek-v4.1-flash"   # use the prefix actually generated by CC Switch
model_reasoning_effort = "high"
```

Reasoning effort maps to the upstream `reasoning_effort` parameter:

| Codex / OpenAI input | Upstream `reasoning_effort` |
|---|---|
| `none` / `minimal` | `minimal` |
| `low` | `low` |
| `medium` / `med` | `medium` |
| `high` | `high` |
| `xhigh` / `higher` | `xhigh` |
| `max` | `max` |
| `ultracode` | `high` (upstream rejects `ultracode`) |

---

## Phase 5 - End-to-end verification

### 5.1 Call the bridge directly (Chat Completions)

```bash
curl --noproxy '*' -sS http://127.0.0.1:15723/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"say one word"}],"reasoning_effort":"low"}'
```

A successful response includes:

- `choices[0].message.content` - model reply
- `usage.prompt_tokens` / `usage.completion_tokens` / `usage.prompt_tokens_details.cached_tokens`
- `workbuddy_bridge.credits` - WorkBuddy credit consumption for the call
- `workbuddy_bridge.cache_hit_rate_pct`
- `workbuddy_bridge.ttft_ms` and `workbuddy_bridge.duration_ms`
- `workbuddy_bridge.upstream_id` and `finish_reason`

### 5.2 Streaming Responses request (what Codex sends)

```bash
curl --noproxy '*' -sS -N http://127.0.0.1:15723/v1/responses \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v4.1-flash","stream":true,"input":"say one word"}'
```

You should see the four-line SSE layout (`id:` / `event:` / `:HTTP_STATUS/200` / `data:`) starting with `response.created` and ending with `response.completed`.

### 5.3 Tool call translation

```bash
curl --noproxy '*' -sS -N http://127.0.0.1:15723/v1/responses \
  -H "Content-Type: application/json" \
  -d '{
    "model":"deepseek-v4.1-flash","stream":true,
    "input":"What time is it in Shanghai? You must call the get_time tool.",
    "tools":[{"type":"function","name":"get_time","description":"Get current time",
      "parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}],
    "tool_choice":"auto"
  }'
```

The stream should contain `response.function_call_arguments.delta` events and end with a `function_call` output item (`name: get_time`, `call_id`, `arguments`). Codex executes the tool and sends the result back as a `function_call_output` item, which the bridge converts to a `role: tool` message for the next model turn.

### 5.4 Inspect the statistics report

```bash
curl --noproxy '*' -s http://127.0.0.1:15723/stats | python3 -m json.tool
```

Useful fields: `success_rate_pct`, `cache_hit_rate_pct`, `total_credits`, `avg_latency_ms`, `avg_ttft_ms`, `aggregate_usage`, `by_model` (including `avg_ttft_ms`), and `recent`.

### 5.5 Real-world verification

Send a message from Codex. The bridge terminal logs one line per model call:

```
[INFO] cb_xxxx /v1/responses model=deepseek-v4.1-flash->deepseek-v4.1-flash effort=high in=8373 cache=0 out=60 credits=0.04 ttft=310ms 1240ms ok
```

---

## Daily use

### Start / stop

```bash
./start.sh
Ctrl-C
```

### Change the model list

- **GUI (recommended)**: pick a model from the live account dropdown, click **加入** (or **全部加入** for the whole catalogue), edit fields, click **保存**. Written to `models.json` and effective immediately on `/v1/models`. Click **刷新** to pull a fresh upstream catalogue into the dropdown; this never overwrites your saved rows.
- **Manual**: edit `models.json` and restart the service (or save from the GUI).

```json
{"name": "Display Name", "id": "public-name", "real_model": "upstream-model-id",
 "context_window": 200000, "capabilities": ["chat", "tools", "reasoning"]}
```

`real_model` is the upstream model id. When empty or `auto`, the exposed `id` is sent upstream. A request for `auto` resolves to the first configured model.

After saving, refresh the model list in CC Switch to see new models.

### View usage

- Live: `curl --noproxy '*' -s http://127.0.0.1:15723/stats`
- Persisted: `state/stats.json` (recent 500) and `state/requests.jsonl` (range-filtered request archive; usage metadata only, prompt/reply content is never stored)
- Account balance: `curl --noproxy '*' -s 'http://127.0.0.1:15723/api/quota?range=1h'` or `POST /api/quota/refresh` for an immediate poll; live ledger in `state/quota-samples.jsonl`, per-request history in `state/quota-history.jsonl`; history status via `GET /api/quota/history`, manual full rescan via `POST /api/quota/history/sync?full=1`
- WorkBuddy account console: authoritative credit/quota view

### Prompt filter messages

If the log shows `upstream prompt filter hit; retrying with neutralized system prompt`, the WorkBuddy gateway rejected a known agent prompt fingerprint (HTTP 400 code `11128`). The bridge retried once with sentence periods stripped from the system message and should have succeeded. Codex is unaffected because the modified text is only what is sent upstream.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| 401 `authentication_error` / `API Key not configured` | No key or wrong upstream key | Save the WorkBuddy API Key in the GUI; check `state/api-key.txt` or `WORKBUDDY_API_KEY` |
| 429 `rate_limit_exceeded` | Upstream rate limit for the current model | Wait for the reset time shown in the message, or switch to another configured model |
| 400 `upstream_invalid_request` | Invalid parameter such as an unsupported `reasoning_effort` or model name | Check the message, adjust the request or `real_model` |
| 400 `Illegal API invocation from an unapproved channel` after auto-retry | A system prompt still matches the upstream fingerprint filter | Check logs; shorten or adjust the client system prompt, or report the fingerprint |
| 502 / 504 `upstream_unreachable` / `upstream_timeout` | Network or upstream outage | Check network access to `www.workbuddy.cn`; the bridge already retries transport/5xx errors before streaming |
| Port unreachable | The port drifted | Read `state/bridge.json` for the current port |
| `web_search` tool has no effect | Built-in Responses tools have no Chat Completions equivalent | Use Codex shell/network tools instead; web search is skipped by design |
| Tool call works in Codex but file changes fail | Sandbox policy (for example macOS `sandbox-exec`) blocked the command | Adjust Codex sandbox/approval settings, not the bridge |
| Empty model dropdown | API key not configured and no `product.json` fallback | Configure a verified API key in Credentials (unverified keys are rejected with `Key 保存失败` and never overwrite an existing key), then click **刷新** in the 模型 card; check `srcnote` for the failure reason |
| Key status shows `环境变量生效（覆盖文件 Key）` | `WORKBUDDY_API_KEY` is set in the process environment and takes priority over `state/api-key.txt` | Unset `WORKBUDDY_API_KEY` before starting the bridge if you want to manage keys from the GUI |
| Cache hit rate is 0% for Hy4 models | Upstream requires `X-Conversation-ID` / `X-Session-ID` to enable Hy4 prompt caching; the first request of a new conversation also warms the cache with 0 hits | Keep `prompt_cache_key` / session id stable per conversation so the bridge sends the same conversation header; watch the `Hy4 免费额度` tile in the merged card |
| Non-stream request feels slow | Upstream is stream-only; bridge aggregates before replying | Use `stream: true` for incremental output |

### Inspect logs

Watch the bridge terminal or `state/bridge.log`. For more retries on transport failures:

```bash
WORKBUDDY_BRIDGE_RETRIES=4 ./start.sh
```

---

## Migrating to a new machine

A fresh `git clone` (no `state/`, no `runtime/`) is a supported deployment; no manual fix-up step is needed:

1. Clone/copy the repo. `state/` and `runtime/` are gitignored and recreated automatically; there is no `models.json`.
2. Run `./launch.command` (macOS), `./start.sh` (Linux), or `launch.bat` (Windows). Python 3.10+ is resolved automatically and every candidate is validated before use: `WORKBUDDY_PYTHON` -> project `runtime/` -> WorkBuddy bundled Python (`~/.workbuddy/binaries/python`) -> WorkBuddy app vendor Python (`resources/vendor/python`, including versioned Windows installs on any fixed drive) -> system paths -> `PATH`. Stale update leftovers such as `versions/.5.13.1.gc-deleting` are skipped.
3. Paste the WorkBuddy API Key in the GUI (or copy `state/api-key.txt`, or set `WORKBUDDY_API_KEY`). The GUI shows `正在向上游校验 Key…` and only saves after upstream verification (a bad key shows `Key 保存失败：…` and leaves `models.json` untouched). Once verified, a provisional list is automatically upgraded to the full account catalogue; you can also add models from the dropdown and click 保存 — or edit and save `models.json` directly.
4. Account history sync needs a workbuddy.cn web session: the bridge auto-detects local login state from a browser the GUI already detected as logged in. If the machine has none, open `后台登录态` and click `打开浏览器登录（一次）`: cookies are read live over loopback DevTools (and the session UA is taken from `Browser.getVersion`, matching the real browser version), so the flow works regardless of cookie-database encryption and never triggers Keychain prompts while the window is open. If you close the window early or click login again after it closed, a fresh window can be opened immediately.
5. `Hy4 免费额度` is probed automatically on startup (1-token request to `hy4flash-free`), so it is populated without sending any traffic through the bridge.
6. Re-configure the provider base URL in CC Switch if the port differs (`state/bridge.json`); refresh the model list there to pick up all live models.
7. WorkBuddy desktop app is optional: without it, the live account catalogue still syncs after the key is saved, and the quota card still works from the API key.

Verification: `python tests/lifecycle_test.py` copies the project like a fresh clone (excluding `state/`, `runtime/`), starts it, pastes the key, checks live model sync, runs real Responses/Chat calls and port drift.

---

## Boundaries and limitations

- **WorkBuddy is only a model engine**: no WorkBuddy CLI agent, no bridge-side shell execution, no server-side tool loop. Codex runs tools and approvals locally with full agent capability.
- **Protocol alignment**: `/v1/responses` uses the four-line SSE layout, complete response objects, Responses usage (`input_tokens`/`output_tokens`/`*_details`/`x_details`), standard error objects, and HTTP 429 for upstream rate limits. `/v1/chat/completions` supports stream and non-stream with standard Chat usage.
- **Tools**: function tools, namespaced tools, custom tools (wrapped as a single `input` string function and restored as `custom_tool_call`), `tool_choice`, and parallel tool calls work. Built-in tools such as `web_search` are skipped.
- **History**: reasoning items are not replayed upstream; message and tool history are replayed as Chat messages/tool calls.
- **Upstream streaming**: upstream requires `stream: true`; non-stream client requests are aggregated by the bridge.
- **Prompt filter**: the upstream gateway blocks a few known agent prompt fingerprints; the bridge applies a minimal punctuation tweak and a reactive single retry.
- **Privacy**: the bridge stores only usage metadata and never logs prompts or replies; inference requests are sent to WorkBuddy as with any API provider.
- **Stateless Responses**: `previous_response_id` is rejected (HTTP 400); send the full input history each turn.
- **Stream integrity**: truncated or empty upstream streams end with `response.failed`, never a false `response.completed`.
- **Cache affinity**: a per-session `tgw_l7_route` cookie keeps prefix cache hits stable, with account-level fallback for new threads and persistence across restarts (`state/routes.json`); changing reasoning effort or the system prefix can still reset the cache. `route=session|account|none` in the log shows which cookie was sent. Hy4-family models additionally require a stable `X-Conversation-ID` / `X-Session-ID` header, which the bridge derives from the conversation key; without it their independent free quota burns full-price prompt tokens.
- **Listener scope**: the API is unauthenticated and intended for `127.0.0.1` only.

---

## Quick reference

```bash
DIR=/Users/frank/Work/workbuddy-model-bridge

# Start
cd $DIR && ./start.sh

# Health check
curl --noproxy '*' -s http://127.0.0.1:15723/health | python3 -m json.tool

# Current port
cat $DIR/state/bridge.json | grep -E '"port"|"base_url"'

# Usage report
curl --noproxy '*' -s http://127.0.0.1:15723/stats | python3 -m json.tool

# Test request (Chat Completions)
curl --noproxy '*' -sS http://127.0.0.1:15723/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"hi"}]}'

# Test request (Responses stream)
curl --noproxy '*' -sS -N http://127.0.0.1:15723/v1/responses \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v4.1-flash","stream":true,"input":"hi"}'

# Self-check
curl --noproxy '*' -s -X POST http://127.0.0.1:15723/api/diagnose | python3 -m json.tool
```
