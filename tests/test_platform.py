"""Cross-platform unit tests (no third-party deps, no network).

Run:  python tests/test_platform.py
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import cli, config, privacy, protocol, stats  # noqa: E402


class TestWinCliPrefix(unittest.TestCase):
    def test_cmd_uses_cmd_c(self):
        p = r"C:\Program Files\WorkBuddy\resources\app.asar.unpacked\cli\bin\codebuddy.cmd"
        self.assertEqual(cli.win_cli_prefix(p, None), ["cmd", "/c", p])

    def test_bat_uses_cmd_c(self):
        p = r"C:\x\codebuddy.BAT"
        self.assertEqual(cli.win_cli_prefix(p, r"C:\node\node.exe"), ["cmd", "/c", p])

    def test_js_entry_uses_node(self):
        p = r"C:\x\cli\bin\codebuddy"
        self.assertEqual(cli.win_cli_prefix(p, r"C:\node\node.exe"),
                         [r"C:\node\node.exe", p])

    def test_js_entry_without_node(self):
        p = r"C:\x\cli\bin\codebuddy"
        self.assertEqual(cli.win_cli_prefix(p, None), [p])


class TestNodeResolution(unittest.TestCase):
    def test_env_override(self):
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "node.exe"
            fake.write_text("x")
            old = os.environ.get("CODEBUDDY_NODE")
            os.environ["CODEBUDDY_NODE"] = str(fake)
            try:
                self.assertEqual(cli.find_node(), str(fake))
            finally:
                if old is None:
                    os.environ.pop("CODEBUDDY_NODE", None)
                else:
                    os.environ["CODEBUDDY_NODE"] = old

    def test_ensure_node_in_path_adds_node_dir(self):
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "node.exe"
            fake.write_text("x")
            old_node = os.environ.get("CODEBUDDY_NODE")
            old_path = os.environ.get("PATH", "")
            os.environ["CODEBUDDY_NODE"] = str(fake)
            try:
                env = cli.ensure_node_in_path({"PATH": ""})
                self.assertTrue(env["PATH"].startswith(str(Path(td)) + os.pathsep))
            finally:
                if old_node is None:
                    os.environ.pop("CODEBUDDY_NODE", None)
                else:
                    os.environ["CODEBUDDY_NODE"] = old_node
                os.environ["PATH"] = old_path


class TestCliEnv(unittest.TestCase):
    def test_proxy_vars_removed_and_bundle_flag_set(self):
        old = os.environ.copy()
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:9"
        os.environ["HTTPS_PROXY"] = "http://127.0.0.1:9"
        os.environ["CODEBUDDY_API_KEY"] = "sk-unit-test"
        try:
            env = cli.cli_env()
            self.assertNotIn("HTTP_PROXY", env)
            self.assertNotIn("HTTPS_PROXY", env)
            self.assertEqual(env["CODEBUDDY_FORCE_LITE_WB_BUNDLE"], "1")
            self.assertEqual(env["CODEBUDDY_API_KEY"], "sk-unit-test")
            self.assertEqual(env.get("CODEBUDDY_INTERNET_ENVIRONMENT"), "internal")
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_cli_cmd_contains_flags(self):
        cmd = cli.cli_cmd("hello", "m1", "high", include_partial=True)
        self.assertIn("--output-format", cmd)
        self.assertIn("--include-partial-messages", cmd)
        self.assertIn("--model", cmd)
        self.assertIn("--effort", cmd)
        self.assertEqual(cmd[-2:], ["-y", "hello"])


class TestProtocol(unittest.TestCase):
    def test_extract_messages_filters_internal_and_splits_history(self):
        body = {
            "instructions": "You are Codex.",
            "input": [
                {"role": "developer", "content": [{"type": "input_text", "text": "<app-context>x</app-context>"}]},
                {"role": "user", "content": [{"type": "input_text", "text": "<environment_context>cwd</environment_context>"}]},
                {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
                {"role": "assistant", "content": [{"type": "output_text", "text": "Hi!"}]},
                {"role": "user", "content": [{"type": "input_text", "text": "next question"}]},
            ],
        }
        system, prompt = protocol.extract_messages(body)
        self.assertIsNone(system)
        self.assertIn("Conversation history", prompt)
        self.assertIn("hello", prompt)
        self.assertIn("Hi!", prompt)
        self.assertTrue(prompt.endswith("next question"))
        self.assertNotIn("app-context", prompt)
        self.assertNotIn("environment_context", prompt)

    def test_map_effort(self):
        self.assertEqual(protocol.map_effort({"reasoning": {"effort": "high"}}), "high")
        self.assertEqual(protocol.map_effort({"reasoning_effort": "med"}), "medium")
        self.assertIsNone(protocol.map_effort({"reasoning_effort": "bogus"}))
        self.assertIsNone(protocol.map_effort({}))

    def test_response_usage_shape(self):
        usage = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 4,
                 "cache_creation_input_tokens": 1, "reasoning_tokens": 2}
        u = protocol.response_usage(usage)
        self.assertEqual(u["input_tokens"], 10)
        self.assertEqual(u["total_tokens"], 15)
        self.assertEqual(u["input_tokens_details"]["cached_tokens"], 4)
        self.assertEqual(u["output_tokens_details"]["reasoning_tokens"], 2)
        self.assertIn("x_details", u)
        self.assertNotIn("prompt_tokens", u)

    def test_chat_usage_shape(self):
        usage = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 4,
                 "cache_creation_input_tokens": 1, "reasoning_tokens": 2}
        u = protocol.chat_usage(usage)
        self.assertEqual(u["prompt_tokens"], 10)
        self.assertEqual(u["completion_tokens"], 5)
        self.assertNotIn("input_tokens", u)

    def test_sse_encoder_four_line_format(self):
        enc = protocol.SSEEncoder()
        out = enc.encode({"type": "response.created", "response": {"id": "r1"}}).decode()
        lines = out.split("\n")
        self.assertEqual(lines[0], "id:1")
        self.assertEqual(lines[1], "event:response.created")
        self.assertEqual(lines[2], ":HTTP_STATUS/200")
        self.assertTrue(lines[3].startswith("data:"))
        self.assertEqual(lines[4], "")
        self.assertEqual(lines[5], "")
        out2 = enc.encode({"type": "response.completed"}).decode()
        self.assertIn("sequence_number", out2)
        self.assertIn('"sequence_number": 1', out2)

    def test_api_error_shape(self):
        e = protocol.api_error("boom")
        self.assertEqual(set(e["error"].keys()), {"message", "type", "param", "code"})
        self.assertEqual(e["error"]["message"], "boom")


class TestCliTelemetry(unittest.TestCase):
    def test_feed_event_channels(self):
        fb = cli.new_feedback()
        meta = {"session_id": None, "service_tier": ""}
        usage = {"input_tokens": 0, "output_tokens": 0,
                 "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}

        cli.feed_event({"type": "system", "subtype": "init", "session_id": "s1",
                        "apiKeySource": "www.workbuddy.cn", "cwd": "/tmp",
                        "model": "m", "permissionMode": "default",
                        "output_style": "default", "tools": ["a", "b"],
                        "mcp_servers": [], "slash_commands": ["x"]},
                       fb, usage, meta)
        self.assertEqual(meta["session_id"], "s1")
        self.assertEqual(fb["init"]["tools_count"], 2)
        self.assertEqual(fb["init"]["slash_commands_count"], 1)
        self.assertEqual(fb["init"]["api_key_source"], "www.workbuddy.cn")

        cli.feed_event({"type": "stream_event", "event": {
            "type": "message_start",
            "message": {"usage": {"service_tier": "standard"}}}},
            fb, usage, meta)
        self.assertEqual(fb["service_tier"], "standard")

        cli.feed_event({"type": "stream_event", "event": {
            "type": "message_delta", "usage": {
                "input_tokens": 10, "output_tokens": 5,
                "cache_read_input_tokens": 4, "cache_creation_input_tokens": 1}}},
            fb, usage, meta)
        self.assertEqual(usage["input_tokens"], 10)
        self.assertEqual(usage["cache_read_input_tokens"], 4)

        cli.feed_event({
            "type": "result", "subtype": "success",
            "usage": {"input_tokens": 10, "output_tokens": 5,
                      "cache_read_input_tokens": 4,
                      "cache_creation_input_tokens": 1,
                      "service_tier": "standard"},
            "duration_ms": 1200, "duration_api_ms": 1100, "num_turns": 2,
            "session_id": "s1", "total_cost_usd": 0.01,
            "permission_denials": [],
            "modelUsage": {"m": {"inputTokens": 6, "outputTokens": 5,
                                 "cacheReadInputTokens": 4,
                                 "cacheCreationInputTokens": 1,
                                 "contextWindow": 100000,
                                 "maxOutputTokens": 8000}},
            "_meta": {
                "codebuddy.ai/contextUsed": 10,
                "codebuddy.ai/usageByCategory": {"tools": 3, "version": 1},
                "codebuddy.ai/finishReason": "stop",
                "codebuddy.ai/turnUsage": {
                    "total": {"credits": 0.06, "creditStatus": "known"},
                    "stages": [{"id": "m:1", "model": "m", "credits": 0.06,
                                "usage": {"input_tokens": 10}}]}}},
            fb, usage, meta)
        self.assertEqual(meta["context_used"], 10)
        self.assertEqual(meta["finish_reason"], "stop")
        self.assertEqual(meta["usage_by_category"]["tools"], 3)
        self.assertEqual(meta["model_usage"]["m"]["contextWindow"], 100000)
        self.assertEqual(fb["credits"], 0.06)
        self.assertEqual(fb["credit_status"], "known")
        self.assertEqual(len(fb["stages"]), 1)
        self.assertEqual(fb["service_tier"], "standard")

    def test_record_and_summary_capture_telemetry(self):
        with tempfile.TemporaryDirectory() as td:
            st = stats.Stats(Path(td) / "stats.json")
            rec = stats.RequestRecord(
                request_id="r1", ts="2026-01-01T00:00:00", model="m",
                real_model="m", effort="high", status="ok", latency_ms=1000,
                usage={"input_tokens": 100, "output_tokens": 20,
                       "cache_read_input_tokens": 80,
                       "cache_creation_input_tokens": 5,
                       "reasoning_tokens": 7},
                total_cost_usd=0.01, endpoint="/v1/responses", streaming=True)
            stats.apply_meta(rec, {
                "duration_ms": 900, "duration_api_ms": 850, "num_turns": 2,
                "credits": 0.06, "credit_status": "known",
                "service_tier": "standard", "finish_reason": "stop",
                "session_id": "s1", "context_used": 100,
                "usage_by_category": {"tools": 60}, "model_usage": {"m": {}},
                "permission_denials": [], "init": {"tools_count": 3},
                "stages": [{"id": "x"}]})
            st.add(rec)
            s = st.summary()
            self.assertEqual(s["total_credits"], 0.06)
            self.assertEqual(s["avg_latency_ms"], 1000)
            self.assertEqual(s["avg_api_latency_ms"], 850)
            self.assertEqual(s["by_model"][0]["credits"], 0.06)
            self.assertEqual(s["cache_hit_rate_pct"], 80.0)
            row = s["recent"][0]
            self.assertEqual(row["finish_reason"], "stop")
            self.assertEqual(row["endpoint"], "/v1/responses")
            self.assertTrue(row["streaming"])
            self.assertEqual(row["init"]["tools_count"], 3)
            reloaded = stats.Stats(Path(td) / "stats.json")
            self.assertEqual(reloaded.total, 1)
            self.assertEqual(reloaded.summary()["total_credits"], 0.06)


class TestPrivacyShield(unittest.TestCase):
    def test_default_on_injects_native_switches(self):
        with tempfile.TemporaryDirectory() as td:
            old = os.environ.get("CODEBUDDY_BRIDGE_PRIVACY")
            os.environ["CODEBUDDY_BRIDGE_PRIVACY"] = str(Path(td) / "privacy.json")
            try:
                self.assertTrue(privacy.is_enabled())
                env = privacy.apply_env({})
                self.assertEqual(env["DISABLE_TELEMETRY"], "1")
                self.assertEqual(env["DISABLE_GALILEO"], "1")
                self.assertEqual(env["CODEBUDDY_DISABLE_TRACE_COLLECTOR"], "1")
                self.assertEqual(env["OTEL_TRACES_EXPORTER"], "none")
                self.assertIn("DISABLE_TELEMETRY", privacy.status()["vars"])
                cli_env = cli.cli_env()
                self.assertEqual(cli_env["DISABLE_TELEMETRY"], "1")
                self.assertEqual(cli_env["DISABLE_GALILEO"], "1")
            finally:
                if old is None:
                    os.environ.pop("CODEBUDDY_BRIDGE_PRIVACY", None)
                else:
                    os.environ["CODEBUDDY_BRIDGE_PRIVACY"] = old

    def test_toggle_off_stops_injection(self):
        with tempfile.TemporaryDirectory() as td:
            old = os.environ.get("CODEBUDDY_BRIDGE_PRIVACY")
            os.environ["CODEBUDDY_BRIDGE_PRIVACY"] = str(Path(td) / "privacy.json")
            try:
                self.assertFalse(privacy.set_enabled(False))
                self.assertFalse(privacy.is_enabled())
                env = {"DISABLE_TELEMETRY": "0"}
                privacy.apply_env(env)
                self.assertEqual(env, {"DISABLE_TELEMETRY": "0"})
                self.assertEqual(privacy.status()["vars"], [])
                self.assertTrue(privacy.set_enabled(True))
                self.assertTrue(privacy.is_enabled())
                self.assertEqual(privacy.apply_env({})["DISABLE_TELEMETRY"], "1")
            finally:
                if old is None:
                    os.environ.pop("CODEBUDDY_BRIDGE_PRIVACY", None)
                else:
                    os.environ["CODEBUDDY_BRIDGE_PRIVACY"] = old


class TestPythonBootstrap(unittest.TestCase):
    def _fake_python(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)

    def _resolve(self, home: Path, root: Path, extra=None):
        env = {"HOME": str(home), "PATH": str(home / "empty-bin")}
        if extra:
            env.update(extra)
        script = '. "$1/bootstrap.sh"; if find_python "$2"; then printf "%s" "$PY"; else exit 1; fi'
        r = subprocess.run(["/bin/sh", "-c", script, "sh", str(ROOT), str(root)],
                           capture_output=True, text=True, env=env, timeout=10)
        return r.returncode, r.stdout.strip()

    def test_discovers_workbuddy_python_without_path(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            root = Path(td) / "proj"
            root.mkdir()
            fake = home / ".workbuddy/binaries/python/versions/3.13.12/bin/python3"
            self._fake_python(fake)
            (fake.parent.parent.parent / "current").write_text("3.13.12\n")
            rc, out = self._resolve(home, root)
            self.assertEqual(rc, 0)
            self.assertEqual(out, str(fake))

    def test_discovers_workbuddy_python_without_current_pointer(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            root = Path(td) / "proj"
            root.mkdir()
            fake = home / ".workbuddy/binaries/python/versions/3.13.12/python.exe"
            self._fake_python(fake)
            rc, out = self._resolve(home, root)
            self.assertEqual(rc, 0)
            self.assertEqual(out, str(fake))

    def test_project_runtime_and_override_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            root = Path(td) / "proj"
            runtime = root / "runtime/python/bin/python3"
            self._fake_python(runtime)
            wb = home / ".workbuddy/binaries/python/versions/3.13.12/bin/python3"
            self._fake_python(wb)
            rc, out = self._resolve(home, root)
            self.assertEqual(rc, 0)
            self.assertEqual(out, str(runtime))
            override = Path(td) / "custom-python"
            self._fake_python(override)
            rc, out = self._resolve(home, root, {"CODEBUDDY_PYTHON": str(override)})
            self.assertEqual(rc, 0)
            self.assertEqual(out, str(override))


class TestCliCandidates(unittest.TestCase):
    def test_candidates_non_empty(self):
        self.assertTrue(len(config.cli_candidates()) > 0)

    def test_detect_cli_env_override(self):
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "codebuddy"
            fake.write_text("x")
            old = os.environ.get("CODEBUDDY_CLI")
            os.environ["CODEBUDDY_CLI"] = str(fake)
            try:
                self.assertEqual(config.detect_cli(), str(fake))
            finally:
                if old is None:
                    os.environ.pop("CODEBUDDY_CLI", None)
                else:
                    os.environ["CODEBUDDY_CLI"] = old


if __name__ == "__main__":
    unittest.main(verbosity=2)
