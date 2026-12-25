"""Fresh-device lifecycle test: copy -> start -> configure -> use -> stop.

Covers the whole lifecycle on the current OS against the real upstream model
API (WorkBuddy as compute source only):
  phase 0  fresh copy (no state) and interpreter selection
  phase A  start without credentials: GUI/config/models/upstream/diagnose/404
  phase B  key paste via API (simulates GUI) -> diagnose -> real model calls
           (Responses stream incl. tool call / non-stream / Chat stream+non-stream)
           -> stats
  phase C  port drift: preferred port occupied -> auto increment + registry

Usage:
  python tests/lifecycle_test.py
  WORKBUDDY_API_KEY=... python tests/lifecycle_test.py   # or state/api-key.txt

Exit code 0 if all executed checks pass, 1 otherwise.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IGNORE = shutil.ignore_patterns("state", "__pycache__", "*.pyc", ".DS_Store", ".git",
                                "generated-images", "models.json", "runtime")


class Report:
    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.skipped = 0

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        if cond:
            self.passed += 1
            print(f"  [PASS] {name}" + (f" — {detail}" if detail else ""))
        else:
            self.failed += 1
            print(f"  [FAIL] {name}" + (f" — {detail}" if detail else ""))
        return cond

    def skip(self, name: str, why: str) -> None:
        self.skipped += 1
        print(f"  [SKIP] {name} — {why}")


def http(opener, method, url, body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(request, timeout=timeout) as resp:
            return resp.status, resp.read(), resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers.get("Content-Type", "")


def parse_json(raw: bytes):
    try:
        return json.loads(raw)
    except Exception:
        return None


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def pick_python(fresh: Path) -> str:
    for cand in (fresh / "runtime/python/bin/python3", fresh / "runtime/python/python.exe"):
        if cand.exists():
            try:
                r = subprocess.run([str(cand), "-c", "import sys; print(sys.version_info[0])"],
                                   capture_output=True, text=True, timeout=15)
                if r.returncode == 0 and r.stdout.strip() == "3":
                    return str(cand)
            except OSError:
                pass
    return sys.executable


def server_env(with_key_override):
    env = {k: v for k, v in os.environ.items()
           if k not in ("WORKBUDDY_API_KEY", "WORKBUDDY_BRIDGE_PORT",
                        "WORKBUDDY_BRIDGE_REGISTRY", "WORKBUDDY_BRIDGE_STATE",
                        "WORKBUDDY_BRIDGE_TIMEOUT", "WORKBUDDY_BRIDGE_RETRIES")}
    if with_key_override is not None:
        env["WORKBUDDY_API_KEY"] = with_key_override
    return env


class ServerProc:
    def __init__(self, fresh: Path, py: str, port: int, env: dict):
        self.log_path = fresh / "state" / "server-test.log"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        # Isolate home so the "new device" server never reads the developer's
        # real browser profiles or triggers real Keychain prompts.
        fake_home = fresh / "test-home"
        fake_home.mkdir(parents=True, exist_ok=True)
        env = dict(env)
        if sys.platform == "win32":
            env["USERPROFILE"] = str(fake_home)
        else:
            env["HOME"] = str(fake_home)
        self._log = open(self.log_path, "a")
        self.proc = subprocess.Popen(
            [py, "-u", "bridge.py", "--port", str(port), "--no-browser"],
            cwd=str(fresh), env=env, stdout=self._log, stderr=subprocess.STDOUT)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self._log.close()

    def tail_log(self, n: int = 20) -> str:
        try:
            lines = self.log_path.read_text(errors="replace").splitlines()
            return "\n".join(lines[-n:])
        except OSError:
            return ""


def wait_health(opener, port: int, timeout: float = 25.0):
    deadline = time.time() + timeout
    url = f"http://127.0.0.1:{port}/health"
    while time.time() < deadline:
        try:
            status, raw, _ = http(opener, "GET", url, timeout=3)
            if status == 200:
                data = parse_json(raw)
                if data and data.get("status") == "ok":
                    return data
        except Exception:
            pass
        time.sleep(0.3)
    return None


def read_registry(fresh: Path):
    path = fresh / "state" / "bridge.json"
    for _ in range(30):
        if path.exists():
            try:
                data = parse_json(path.read_bytes())
                if data:
                    return data
            except OSError:
                pass
        time.sleep(0.2)
    return None


def check_sse(raw: bytes):
    """Validate four-line SSE blocks; return (events, ok_layout, ok_seq)."""
    text = raw.decode(errors="replace")
    blocks = [b for b in text.split("\n\n") if b.strip() and not b.startswith(":")]
    events, ok_layout, seqs = [], True, []
    for block in blocks:
        lines = block.split("\n")
        if len(lines) < 4 or not lines[0].startswith("id:") \
                or not lines[1].startswith("event:") \
                or lines[2] != ":HTTP_STATUS/200" or not lines[3].startswith("data:"):
            ok_layout = False
            continue
        try:
            ev = json.loads(lines[3][5:])
        except Exception:
            ok_layout = False
            continue
        expected_type = lines[1][len("event:"):]
        if ev.get("type") != expected_type:
            ok_layout = False
        events.append(ev)
        seqs.append(ev.get("sequence_number"))
    ok_seq = seqs == list(range(len(seqs))) and len(seqs) > 0
    return events, ok_layout, ok_seq


def load_real_key() -> str:
    env_key = os.environ.get("WORKBUDDY_API_KEY", "").strip()
    if env_key:
        return env_key
    try:
        return (ROOT / "state" / "api-key.txt").read_text().strip()
    except OSError:
        return ""


def main() -> int:
    report = Report()
    real_key = load_real_key()
    tmp_root = Path(tempfile.mkdtemp(prefix="wb-bridge-lifecycle-"))
    fresh = tmp_root / "workbuddy-model-bridge"
    port = free_port()
    server = None

    print("== phase 0: fresh copy ==")
    try:
        shutil.copytree(ROOT, fresh, ignore=IGNORE, symlinks=True)
        report.check("fresh copy created", True, str(fresh))
        report.check("no pre-existing state/api-key.txt", not (fresh / "state" / "api-key.txt").exists())
        report.check("no pre-existing state/bridge.json", not (fresh / "state" / "bridge.json").exists())
        report.check("no pre-existing models.json", not (fresh / "models.json").exists())
        py = pick_python(fresh)
        report.check("python runtime available", Path(py).exists(), py)
        print()

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{port}"

        print("== phase A: unconfigured start (no API key) ==")
        server = ServerProc(fresh, py, port, server_env(None))
        health = wait_health(opener, port)
        if not report.check("server healthy", health is not None,
                            "" if health else server.tail_log()[-400:]):
            raise SystemExit(1)
        report.check("health mode upstream", health.get("mode") == "upstream",
                     str(health.get("mode")))
        report.check("health models non-empty", bool(health.get("models")), str(health.get("models")))
        report.check("health key not configured", health.get("key_configured") is False)

        status, raw, _ = http(opener, "GET", base + "/")
        html = raw.decode(errors="replace")
        report.check("GET / 200", status == 200)
        report.check("html has no unreplaced build token", "__GUI_BUILD__" not in html)
        report.check("html references app.js", "app.js" in html)
        report.check("html exposes live model refresh control", "loadUpstream(true)" in html)
        st, raw, _ = http(opener, "GET", f"{base}/app.js")
        js = raw.decode(errors="replace")
        report.check("frontend assets expose usage tabs and ttft",
                     st == 200 and "首字" in js and "setUsageTab" in js
                     and "renderAccountStats" in js and "Hy4 免费额度" in js)

        for asset, ctype_part in (("style.css", "text/css"), ("app.js", "javascript")):
            st, _, ct = http(opener, "GET", f"{base}/{asset}")
            report.check(f"GET /{asset}", st == 200 and ctype_part in ct, f"status={st} ct={ct}")

        st, raw, _ = http(opener, "GET", base + "/api/config")
        cfg = parse_json(raw) or {}
        report.check("GET /api/config", st == 200 and cfg.get("base_url") == f"{base}/v1",
                     cfg.get("base_url", ""))
        report.check("config exposes upstream url", bool(cfg.get("upstream")),
                     str(cfg.get("upstream")))

        st, raw, _ = http(opener, "GET", base + "/api/upstream-models")
        up = parse_json(raw) or {}
        report.check("GET /api/upstream-models", st == 200 and len(up.get("data", [])) > 0,
                     f"{len(up.get('data', []))} models")
        report.check("no-key first run uses provisional list, never seeds models.json",
                     cfg.get("models_provisional") is True
                     and len(cfg.get("models", [])) >= 1
                     and not (fresh / "models.json").exists(),
                     f"{len(cfg.get('models', []))} provisional models, upstream source={up.get('source')}")

        st, raw, _ = http(opener, "GET", base + "/v1/models")
        vl = parse_json(raw) or {}
        ids = [m["id"] for m in vl.get("data", [])]
        report.check("GET /v1/models matches config",
                     st == 200 and ids == [m["id"] for m in cfg.get("models", [])], str(ids))

        st, raw, _ = http(opener, "GET", base + "/api/key-status")
        ks = parse_json(raw) or {}
        report.check("fresh key-status not configured", st == 200 and ks.get("configured") is False)

        st, raw, _ = http(opener, "GET", base + "/api/quota?range=1h")
        qs = parse_json(raw) or {}
        report.check("quota snapshot without key is degraded, not broken",
                     st == 200 and qs.get("error_kind") == "no_key"
                     and isinstance(qs.get("history"), dict)
                     and qs.get("window_end", 0) > qs.get("window_start", 0),
                     f"status={st} kind={qs.get('error_kind')} err={str(qs.get('error'))[:80]}")
        qh0 = qs.get("history") or {}
        report.check("quota x axis spans the whole selected range",
                     st == 200 and abs((qs.get("window_end", 0) - qs.get("window_start", 0)) - 3600) < 1,
                     f"span={qs.get('window_end', 0) - qs.get('window_start', 0)}")
        st, raw, _ = http(opener, "GET", base + "/api/quota?range=bogus")
        report.check("quota snapshot rejects unknown range", st == 400)

        # A streaming request without a key fails as a proper 401 JSON error.
        st, raw, ct = http(opener, "POST", base + "/v1/responses", {
            "model": (cfg.get("models") or [{"id": "auto"}])[0]["id"],
            "stream": True, "input": "hi"}, timeout=60)
        err = parse_json(raw) or {}
        report.check("stream request without key -> 401 JSON",
                     st == 401 and "json" in ct
                     and err.get("error", {}).get("type") == "authentication_error",
                     f"status={st} err={str(err)[:120]}")

        st, raw, _ = http(opener, "POST", base + "/api/diagnose")
        diag = parse_json(raw) or {}
        report.check("diagnose reports error without key", st == 200 and diag.get("overall") == "error",
                     str(diag.get("overall")))

        st, raw, _ = http(opener, "POST", base + "/api/key", {"key": "sk-dummy-lifecycle"})
        bad_body = parse_json(raw) or {}
        report.check("POST /api/key rejects unverified key",
                     st == 401 and bad_body.get("error", {}).get("code") == "invalid_api_key",
                     f"status={st} err={str(bad_body)[:140]}")
        st, raw, _ = http(opener, "GET", base + "/api/key-status")
        ks = parse_json(raw) or {}
        report.check("rejected key never touches disk or status",
                     ks.get("configured") is False
                     and not (fresh / "state" / "api-key.txt").exists())

        st, raw, _ = http(opener, "DELETE", base + "/api/key")
        report.check("DELETE /api/key when nothing saved", st == 200
                     and parse_json(raw).get("deleted") is False)
        st, raw, _ = http(opener, "GET", base + "/api/key-status")
        report.check("key-status after delete", parse_json(raw).get("configured") is False)

        st, raw, _ = http(opener, "GET", base + "/api/privacy")
        report.check("privacy endpoint removed", st == 404)
        st, raw, _ = http(opener, "GET", base + "/v1/nope")
        nf = parse_json(raw) or {}
        report.check("404 error shape", st == 404 and nf.get("error", {}).get("code") == "unknown_endpoint")
        server.stop()
        server = None
        print()

        print("== phase B: GUI key paste -> diagnose -> real calls ==")
        if not real_key:
            report.skip("phase B", "no API key in env or state/api-key.txt")
        else:
            server = ServerProc(fresh, py, port, server_env(None))
            health = wait_health(opener, port)
            if not report.check("restart healthy", health is not None):
                raise SystemExit(1)

            # Simulate the user pasting the key in the GUI.
            st, raw, _ = http(opener, "POST", base + "/api/key", {"key": real_key})
            key_res = parse_json(raw) or {}
            report.check("paste verified key via API",
                         st == 200 and key_res.get("ok") is True
                         and key_res.get("verified") is True,
                         f"status={st} body={str(key_res)[:120]}")
            st, raw, _ = http(opener, "GET", base + "/api/key-status")
            report.check("key-status shows file source", parse_json(raw).get("source") == "state/api-key.txt")

            # Saving a verified key upgrades the provisional list to the real
            # account catalogue (and never leaves product.json junk behind).
            st, raw, _ = http(opener, "GET", base + "/api/config")
            cfg = parse_json(raw) or {}
            report.check("verified key upgrades provisional models list",
                         cfg.get("models_provisional") is False
                         and (fresh / "models.json").exists()
                         and len(cfg.get("models", [])) > 1,
                         f"{len(cfg.get('models', []))} exposed models, provisional={cfg.get('models_provisional')}")

            # A subsequent bad key must not overwrite the working key on disk.
            st, raw, _ = http(opener, "POST", base + "/api/key", {"key": "sk-bad-replacement-key"})
            still_good = (fresh / "state" / "api-key.txt").read_text(encoding="utf-8").strip() == real_key
            report.check("invalid replacement key rejected without overwriting",
                         st == 401 and still_good, f"status={st} key_preserved={still_good}")
            st, raw, _ = http(opener, "GET", base + "/api/upstream-models?refresh=1")
            up2 = parse_json(raw) or {}
            if up2.get("source") == "account":
                report.check("key save refreshes live upstream catalogue",
                             len(up2.get("data", [])) > 1,
                             f"{len(up2.get('data', []))} upstream models, first={[m['id'] for m in up2.get('data', [])][:3]}")
                report.check("no on-disk upstream cache file after key save",
                             not (fresh / "state" / "account-models.json").exists())
            else:
                report.skip("key save refreshes live upstream catalogue",
                            f"catalogue source={up2.get('source')}")

            st, raw, _ = http(opener, "POST", base + "/api/diagnose", timeout=120)
            diag = parse_json(raw) or {}
            report.check("diagnose overall ok", st == 200 and diag.get("overall") == "ok",
                         str(diag.get("summary")) + " " + "; ".join(
                             f"{c['name']}={c['status']}" for c in diag.get("checks", [])))
            report.check("diagnose has no CLI checks",
                         not any("CLI" in c.get("name", "") or "Node" in c.get("name", "")
                                 for c in diag.get("checks", [])),
                         str([c.get("name") for c in diag.get("checks", [])]))

            st, raw, _ = http(opener, "POST", base + "/api/quota/refresh", timeout=60)
            qs = parse_json(raw) or {}
            used, limit, remaining = qs.get("used"), qs.get("limit"), qs.get("remaining")
            qh = qs.get("history") or {}
            report.check("quota refresh reads live account balance",
                         st == 200 and qs.get("ok") is True and isinstance(limit, (int, float))
                         and limit > 0 and isinstance(used, (int, float))
                         and abs((limit - used) - (remaining or 0)) < 0.01
                         and len(qh.get("points") or []) >= 1,
                         f"used={used} limit={limit} remaining={remaining} mode={qh.get('mode')}")
            report.check("quota balance y axis starts at 0 up to historical max",
                         (qh.get("base") or {}).get("b") is not None
                         and qh.get("y_max") is not None and qh.get("y_max") >= 0)
            report.check("quota refresh persists ledger sample",
                         (fresh / "state" / "quota-samples.jsonl").exists())
            st, raw, _ = http(opener, "GET", base + "/api/quota?range=cycle")
            qc = parse_json(raw) or {}
            qch = qc.get("history") or {}
            report.check("quota cycle snapshot spans cycle start to now",
                         st == 200 and qc.get("range") == "cycle"
                         and len(qch.get("points") or []) >= 1
                         and qch.get("x1") == qc.get("window_end")
                         and (qc.get("cycle") or {}).get("start_ts") is not None
                         and abs(qch.get("x0", 0) - (qc.get("cycle") or {}).get("start_ts", -1)) < 1)

            # Pick a deterministic paid model (auto routes to the free Hy4
            # model, which legitimately reports 0 credits and may answer with
            # reasoning only for non-stream "say hi").
            model_ids = [m["id"] for m in cfg.get("models", [])]
            model_id = next((i for i in model_ids if i == "deepseek-v4.1-flash"), None) \
                or next((i for i in model_ids if i not in ("auto", "hy4flash-free")), None) \
                or (model_ids[0] if model_ids else "auto")
            # Streaming Responses (plain text)
            body = {"model": model_id, "stream": True, "store": False,
                    "include": ["reasoning.encrypted_content"],
                    "reasoning": {"effort": "low"},
                    "input": [{"role": "developer", "content": [{"type": "input_text", "text": "You are Codex."}]},
                              {"role": "user", "content": [{"type": "input_text", "text": "hello"}]}]}
            st, raw, ct = http(opener, "POST", base + "/v1/responses", body, timeout=120)
            report.check("POST /v1/responses stream 200", st == 200 and "text/event-stream" in ct,
                         f"status={st} ct={ct}")
            events, ok_layout, ok_seq = check_sse(raw)
            types = [e.get("type") for e in events]
            report.check("sse four-line layout", ok_layout)
            report.check("sse sequence monotonic", ok_seq)
            report.check("sse starts created / ends completed",
                         bool(types) and types[0] == "response.created" and types[-1] == "response.completed",
                         f"{types[:1]}..{types[-1:]}")
            completed = events[-1].get("response", {}) if events else {}
            outs = [o.get("type") for o in completed.get("output", [])]
            report.check("completed has message output", "message" in outs, str(outs))
            report.check("completed has usage fields",
                         "input_tokens" in completed.get("usage", {})
                         and "x_details" in completed.get("usage", {}))
            meta = completed.get("workbuddy_bridge", {})
            report.check("completed bridge meta",
                         bool(meta.get("upstream_id")) and float(meta.get("credits") or 0) > 0,
                         f"credits={meta.get('credits')} upstream={meta.get('upstream_id')}")
            text = "".join(e.get("delta", "") for e in events if e.get("type") == "response.output_text.delta")
            report.check("stream produced reply text", bool(text.strip()), text.strip()[:60])

            # Streaming Responses with a tool call (Codex agent capability)
            tool_body = {
                "model": model_id, "stream": True, "store": False,
                "reasoning": {"effort": "low"},
                "input": [{"role": "user", "content": [{
                    "type": "input_text",
                    "text": "What time is it in Shanghai? You must call the get_time tool."}]}],
                "tools": [{"type": "function", "name": "get_time",
                           "description": "Get current time for a city",
                           "parameters": {"type": "object",
                                          "properties": {"city": {"type": "string"}},
                                          "required": ["city"]}}],
                "tool_choice": "auto", "parallel_tool_calls": True,
            }
            st, raw, ct = http(opener, "POST", base + "/v1/responses", tool_body, timeout=120)
            events, ok_layout, _ = check_sse(raw)
            types = [e.get("type") for e in events]
            completed = events[-1].get("response", {}) if events else {}
            fc_items = [o for o in completed.get("output", []) if o.get("type") == "function_call"]
            report.check("stream tool call returns function_call",
                         st == 200 and ok_layout and len(fc_items) == 1
                         and fc_items[0].get("name") == "get_time"
                         and "Shanghai" in fc_items[0].get("arguments", ""),
                         str([(o.get("type"), o.get("name")) for o in completed.get("output", [])]))
            report.check("function_call events present",
                         "response.function_call_arguments.delta" in types
                         and "response.function_call_arguments.done" in types,
                         str([t for t in types if "function_call" in t]))

            # Non-streaming Responses
            st, raw, ct = http(opener, "POST", base + "/v1/responses",
                               {"model": model_id, "input": "say hi"}, timeout=120)
            ns = parse_json(raw) or {}
            report.check("POST /v1/responses non-stream",
                         st == 200 and ns.get("status") == "completed"
                         and ns.get("output", [{}])[0].get("type") == "message"
                         and bool(ns.get("usage", {}).get("input_tokens")),
                         str(ns.get("status")))

            # Chat completions non-stream
            st, raw, ct = http(opener, "POST", base + "/v1/chat/completions",
                               {"model": model_id,
                                "messages": [{"role": "user", "content": "hi"}]}, timeout=120)
            cc = parse_json(raw) or {}
            report.check("POST /v1/chat/completions",
                         st == 200 and "prompt_tokens" in cc.get("usage", {})
                         and bool(cc.get("choices", [{}])[0].get("message", {}).get("content")),
                         str(list(cc.get("usage", {}).keys())))

            # Chat completions stream
            st, raw, ct = http(opener, "POST", base + "/v1/chat/completions",
                               {"model": model_id, "stream": True,
                                "messages": [{"role": "user", "content": "hi"}]}, timeout=120)
            chat_raw = raw.decode(errors="replace")
            data_lines = [l[6:] for l in chat_raw.splitlines()
                          if l.startswith("data: ") and l[6:] != "[DONE]"]
            last_chunk = json.loads(data_lines[-1]) if data_lines else {}
            report.check("POST /v1/chat/completions stream",
                         st == 200 and "text/event-stream" in ct
                         and chat_raw.rstrip().endswith("data: [DONE]")
                         and bool(data_lines) and bool(last_chunk.get("usage")),
                         f"chunks={len(data_lines)}")

            # User model config round-trip, surviving an upstream refresh.
            custom_models = [{"name": "DS", "id": "ds-custom",
                              "real_model": "deepseek-v4.1-flash",
                              "context_window": 512000,
                              "capabilities": ["chat", "tools", "reasoning"]}]
            st, raw, _ = http(opener, "POST", base + "/api/models", {"models": custom_models})
            report.check("POST /api/models round-trip", st == 200 and parse_json(raw).get("ok") is True)
            st, raw, _ = http(opener, "GET", base + "/api/upstream-models?refresh=1")
            st, raw, _ = http(opener, "GET", base + "/v1/models")
            vl3 = parse_json(raw) or {}
            report.check("saved /v1/models unaffected by upstream refresh",
                         st == 200 and [m["id"] for m in vl3.get("data", [])] == ["ds-custom"],
                         f"{len(vl3.get('data', []))} models")
            # Re-saving a key after manual curation must not clobber the user's list.
            st, raw, _ = http(opener, "POST", base + "/api/key", {"key": real_key})
            st2, raw2, _ = http(opener, "GET", base + "/v1/models")
            vl4 = parse_json(raw2) or {}
            report.check("re-saving key preserves user-curated exposed list",
                         st == 200 and (parse_json(raw) or {}).get("models_synced") is False
                         and [m["id"] for m in vl4.get("data", [])] == ["ds-custom"])
            st, raw, _ = http(opener, "POST", base + "/api/models", {"models": cfg.get("models", [])})

            st, raw, _ = http(opener, "GET", base + "/stats")
            stats = parse_json(raw) or {}
            report.check("GET /stats totals", st == 200 and stats.get("total_requests", 0) > 0,
                         f"total={stats.get('total_requests')} hit={stats.get('cache_hit_rate_pct')}%")
            recent = stats.get("recent") or []
            last = recent[-1] if recent else {}
            report.check("stats upstream fields captured",
                         last.get("endpoint") in ("/v1/responses", "/v1/chat/completions")
                         and last.get("usage", {}).get("input_tokens", 0) > 0
                         and last.get("finish_reason") in ("stop", "tool_calls")
                         and bool(last.get("upstream_id"))
                         and last.get("ttft_ms", 0) > 0,
                         f"endpoint={last.get('endpoint')} finish={last.get('finish_reason')} "
                         f"upstream={last.get('upstream_id')} ttft={last.get('ttft_ms')}")
            report.check("stats by_model breakdown",
                         bool(stats.get("by_model")) and stats["by_model"][0]["requests"] > 0
                         and "credits" in stats["by_model"][0]
                         and "avg_ttft_ms" in stats["by_model"][0])
            report.check("stats exposes avg_ttft_ms", stats.get("avg_ttft_ms", 0) > 0,
                         f"avg_ttft={stats.get('avg_ttft_ms')}")
            stream_rows = [r for r in recent if r.get("streaming")]
            report.check("stats records streaming flag", bool(stream_rows),
                         f"stream rows={len(stream_rows)}")
            report.check("stats credits accumulated", stats.get("total_credits", 0) > 0,
                         f"credits={stats.get('total_credits')}")
            server.stop()
            server = None
        print()

        print("== phase C: port drift ==")
        blocker = socket.socket()
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", port))
        blocker.listen(1)
        try:
            server = ServerProc(fresh, py, port, server_env(None))
            reg = reading = None
            deadline = time.time() + 15
            while time.time() < deadline:
                reading = read_registry(fresh)
                if reading and reading.get("port") and reading["port"] != port:
                    reg = reading
                    break
                time.sleep(0.3)
            if report.check("registry shows drifted port", reg is not None,
                            str(reg and reg.get("port"))):
                drifted = reg["port"]
                health = wait_health(opener, drifted, timeout=10)
                report.check("drifted port healthy", health is not None, f"port={drifted}")
        finally:
            blocker.close()
            if server:
                server.stop()
                server = None
        print()

        print(f"== result: {report.passed} passed, {report.failed} failed, {report.skipped} skipped ==")
        return 0 if report.failed == 0 else 1
    finally:
        if server:
            server.stop()
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
