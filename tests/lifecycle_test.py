"""Fresh-device lifecycle test: copy -> start -> configure -> use -> stop.

Covers the whole lifecycle on the current OS:
  phase 0  fresh copy (no state) and interpreter selection
  phase A  start without credentials: GUI/config/models/upstream/diagnose/404
  phase B  key paste via API (simulates GUI) -> diagnose -> real model calls
           (stream / non-stream / chat) -> stats
  phase C  port drift: preferred port occupied -> auto increment + registry

Usage:
  python tests/lifecycle_test.py
  CODEBUDDY_API_KEY=... python tests/lifecycle_test.py   # enables phase B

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
IGNORE = shutil.ignore_patterns("state", "__pycache__", "*.pyc", ".DS_Store", ".git")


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
           if k not in ("CODEBUDDY_API_KEY", "CODEBUDDY_BRIDGE_PORT",
                        "CODEBUDDY_BRIDGE_REGISTRY", "CODEBUDDY_BRIDGE_STATE",
                        "CODEBUDDY_BRIDGE_TIMEOUT", "CODEBUDDY_BRIDGE_RETRIES")}
    if with_key_override is not None:
        env["CODEBUDDY_API_KEY"] = with_key_override
    return env


class ServerProc:
    def __init__(self, fresh: Path, py: str, port: int, env: dict):
        self.log_path = fresh / "state" / "server-test.log"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log = open(self.log_path, "a")
        self.proc = subprocess.Popen(
            [py, "-u", "bridge.py", "--port", str(port),
             "--models-file", "models.json", "--no-browser"],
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
    blocks = [b for b in text.split("\n\n") if b.strip()]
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


def main() -> int:
    report = Report()
    real_key = os.environ.get("CODEBUDDY_API_KEY", "").strip()
    tmp_root = Path(tempfile.mkdtemp(prefix="cb-bridge-lifecycle-"))
    fresh = tmp_root / "codebuddy-bridge"
    port = free_port()
    server = None

    print("== phase 0: fresh copy ==")
    try:
        shutil.copytree(ROOT, fresh, ignore=IGNORE, symlinks=True)
        report.check("fresh copy created", True, str(fresh))
        report.check("no pre-existing state/api-key.txt", not (fresh / "state" / "api-key.txt").exists())
        report.check("no pre-existing state/bridge.json", not (fresh / "state" / "bridge.json").exists())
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
        report.check("health models non-empty", bool(health.get("models")), str(health.get("models")))
        report.check("health cli_exists", bool(health.get("cli_exists")))

        status, raw, _ = http(opener, "GET", base + "/")
        html = raw.decode(errors="replace")
        report.check("GET / 200", status == 200)
        report.check("html has no unreplaced build token", "__GUI_BUILD__" not in html)
        report.check("html references app.js", "app.js" in html)

        for asset, ctype_part in (("style.css", "text/css"), ("app.js", "javascript")):
            st, _, ct = http(opener, "GET", f"{base}/{asset}")
            report.check(f"GET /{asset}", st == 200 and ctype_part in ct, f"status={st} ct={ct}")

        st, raw, _ = http(opener, "GET", base + "/api/config")
        cfg = parse_json(raw) or {}
        report.check("GET /api/config", st == 200 and cfg.get("base_url") == f"{base}/v1",
                     cfg.get("base_url", ""))

        st, raw, _ = http(opener, "GET", base + "/api/upstream-models")
        up = parse_json(raw) or {}
        report.check("GET /api/upstream-models", st == 200 and len(up.get("data", [])) > 0,
                     f"{len(up.get('data', []))} models")

        st, raw, _ = http(opener, "GET", base + "/v1/models")
        vl = parse_json(raw) or {}
        ids = [m["id"] for m in vl.get("data", [])]
        report.check("GET /v1/models matches config",
                     st == 200 and ids == [m["id"] for m in cfg.get("models", [])], str(ids))

        st, raw, _ = http(opener, "GET", base + "/api/key-status")
        ks = parse_json(raw) or {}
        report.check("fresh key-status not configured", st == 200 and ks.get("configured") is False)

        st, raw, _ = http(opener, "POST", base + "/api/diagnose")
        diag = parse_json(raw) or {}
        report.check("diagnose reports error without key", st == 200 and diag.get("overall") == "error",
                     str(diag.get("overall")))

        st, raw, _ = http(opener, "POST", base + "/api/key", {"key": "sk-dummy-lifecycle"})
        report.check("POST /api/key dummy", st == 200 and parse_json(raw).get("ok") is True)
        st, raw, _ = http(opener, "GET", base + "/api/key-status")
        ks = parse_json(raw) or {}
        report.check("key-status after save", ks.get("configured") is True
                     and ks.get("source") == "state/api-key.txt", str(ks.get("masked")))
        report.check("state/api-key.txt created", (fresh / "state" / "api-key.txt").exists())

        st, raw, _ = http(opener, "DELETE", base + "/api/key")
        report.check("DELETE /api/key", st == 200 and parse_json(raw).get("deleted") is True)
        st, raw, _ = http(opener, "GET", base + "/api/key-status")
        report.check("key-status after delete", parse_json(raw).get("configured") is False)

        st, raw, _ = http(opener, "GET", base + "/api/privacy")
        pv = parse_json(raw) or {}
        report.check("GET /api/privacy default enabled",
                     st == 200 and pv.get("enabled") is True
                     and "DISABLE_TELEMETRY" in (pv.get("vars") or []),
                     str(pv.get("enabled")))
        st, raw, _ = http(opener, "POST", base + "/api/privacy", {"enabled": False})
        report.check("POST /api/privacy toggle off",
                     st == 200 and (parse_json(raw) or {}).get("enabled") is False)
        st, raw, _ = http(opener, "POST", base + "/api/privacy", {"enabled": True})
        report.check("POST /api/privacy toggle on",
                     st == 200 and (parse_json(raw) or {}).get("enabled") is True)
        st, raw, _ = http(opener, "GET", base + "/v1/nope")
        nf = parse_json(raw) or {}
        report.check("404 error shape", st == 404 and nf.get("error", {}).get("code") == "unknown_endpoint")
        server.stop()
        server = None
        print()

        print("== phase B: GUI key paste -> diagnose -> real calls ==")
        if not real_key:
            report.skip("phase B", "CODEBUDDY_API_KEY not provided in env")
        else:
            server = ServerProc(fresh, py, port, server_env(None))
            health = wait_health(opener, port)
            if not report.check("restart healthy", health is not None):
                raise SystemExit(1)

            # Simulate the user pasting the key in the GUI.
            st, raw, _ = http(opener, "POST", base + "/api/key", {"key": real_key})
            report.check("paste key via API", st == 200 and parse_json(raw).get("ok") is True)
            st, raw, _ = http(opener, "GET", base + "/api/key-status")
            report.check("key-status shows file source", parse_json(raw).get("source") == "state/api-key.txt")

            st, raw, _ = http(opener, "POST", base + "/api/diagnose", timeout=120)
            diag = parse_json(raw) or {}
            report.check("diagnose overall ok", st == 200 and diag.get("overall") == "ok",
                         str(diag.get("summary")) + " " + "; ".join(
                             f"{c['name']}={c['status']}" for c in diag.get("checks", [])))

            # Streaming Responses
            body = {"model": (cfg.get("models") or [{"id": "auto"}])[0]["id"],
                    "stream": True, "store": False,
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
            text = "".join(e.get("delta", "") for e in events if e.get("type") == "response.output_text.delta")
            report.check("stream produced reply text", bool(text.strip()), text.strip()[:60])

            # Non-streaming Responses
            st, raw, ct = http(opener, "POST", base + "/v1/responses",
                               {"model": body["model"], "input": "say hi"}, timeout=120)
            ns = parse_json(raw) or {}
            report.check("POST /v1/responses non-stream",
                         st == 200 and ns.get("status") == "completed"
                         and ns.get("output", [{}])[0].get("type") == "message",
                         str(ns.get("status")))

            # Chat completions
            st, raw, ct = http(opener, "POST", base + "/v1/chat/completions",
                               {"model": body["model"],
                                "messages": [{"role": "user", "content": "hi"}]}, timeout=120)
            cc = parse_json(raw) or {}
            report.check("POST /v1/chat/completions",
                         st == 200 and "prompt_tokens" in cc.get("usage", {}),
                         str(list(cc.get("usage", {}).keys())))

            # models round-trip
            st, raw, _ = http(opener, "POST", base + "/api/models", {"models": cfg.get("models", [])})
            report.check("POST /api/models round-trip", st == 200 and parse_json(raw).get("ok") is True)

            st, raw, _ = http(opener, "GET", base + "/stats")
            stats = parse_json(raw) or {}
            report.check("GET /stats totals", st == 200 and stats.get("total_requests", 0) > 0,
                         f"total={stats.get('total_requests')} hit={stats.get('cache_hit_rate_pct')}%")
            recent = stats.get("recent") or []
            last = recent[-1] if recent else {}
            report.check("stats telemetry channels captured",
                         last.get("endpoint") in ("/v1/responses", "/v1/chat/completions")
                         and last.get("credits", 0) > 0
                         and last.get("finish_reason") == "stop"
                         and bool(last.get("usage_by_category"))
                         and bool(last.get("model_usage"))
                         and bool(last.get("init", {}).get("tools_count"))
                         and len(last.get("stages") or []) >= 1
                         and last.get("context_used", 0) > 0,
                         f"endpoint={last.get('endpoint')} credits={last.get('credits')} "
                         f"finish={last.get('finish_reason')} context={last.get('context_used')}")
            report.check("stats by_model breakdown",
                         bool(stats.get("by_model"))
                         and "credits" in stats["by_model"][0])
            stream_rows = [r for r in recent if r.get("streaming")]
            report.check("stats records streaming flag", bool(stream_rows)
                         and any(r.get("service_tier") for r in stream_rows),
                         f"stream rows={len(stream_rows)}")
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
