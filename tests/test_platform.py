"""Cross-platform unit tests (no third-party deps, no network).

Run:  python tests/test_platform.py
"""
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import config, free_quota, models, protocol, quota, quota_history, server, stats, streaming, translate, upstream  # noqa: E402


def parse_sse(gen):
    """Consume an SSE byte generator and return (events, ok_layout, ok_seq)."""
    raw = b"".join(gen).decode()
    blocks = [b for b in raw.split("\n\n") if b.strip() and not b.startswith(":")]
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
        if ev.get("type") != lines[1][len("event:"):]:
            ok_layout = False
        events.append(ev)
        seqs.append(ev.get("sequence_number"))
    return events, ok_layout, seqs == list(range(len(seqs)))


def chat_chunk(delta=None, finish=None, usage=None, cid="cmb-1", model="m-up"):
    return {
        "id": cid, "model": model, "object": "chat.completion.chunk",
        "created": 1700000000,
        "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish or ""}],
        "usage": usage,
    }


def usage_raw():
    return {
        "prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
        "prompt_tokens_details": {"cached_tokens": 80},
        "completion_tokens_details": {"reasoning_tokens": 7},
        "prompt_cache_hit_tokens": 80, "prompt_cache_miss_tokens": 20,
        "cache_read_input_tokens": 80, "cache_creation_input_tokens": 0,
        "credit": 0.02,
    }


class TestTranslate(unittest.TestCase):
    def test_message_history_and_developer_hoisting(self):
        body = {
            "instructions": "Top instructions.",
            "input": [
                {"type": "message", "role": "developer", "content": [
                    {"type": "input_text", "text": "Dev A"},
                    {"type": "input_text", "text": "Dev B"}]},
                {"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "hello"}]},
                {"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "hi"}]},
                {"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "next"}]},
            ],
        }
        payload, registry = translate.responses_to_chat(body, "up-model")
        self.assertTrue(payload["stream"])
        self.assertEqual(payload["model"], "up-model")
        self.assertEqual(registry, {})
        msgs = payload["messages"]
        self.assertEqual(msgs[0]["role"], "system")
        self.assertIn("Top instructions.", msgs[0]["content"])
        self.assertIn("Dev A", msgs[0]["content"])
        self.assertIn("Dev B", msgs[0]["content"])
        self.assertEqual([m["role"] for m in msgs[1:]],
                         ["user", "assistant", "user"])
        self.assertEqual(msgs[3]["content"], "next")

    def test_mid_conversation_developer_stays_in_place(self):
        body = {
            "instructions": "Top instructions.",
            "input": [
                {"type": "message", "role": "developer", "content": [
                    {"type": "input_text", "text": "Stable dev prefix"}]},
                {"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "run a command"}]},
                {"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "done"}]},
                {"type": "message", "role": "developer", "content": [
                    {"type": "input_text",
                     "text": "<command_sessions>running 1</command_sessions>"}]},
                {"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "next"}]},
            ],
        }
        payload, _ = translate.responses_to_chat(body, "up-model")
        msgs = payload["messages"]
        self.assertEqual(msgs[0]["role"], "system")
        self.assertIn("Top instructions.", msgs[0]["content"])
        self.assertIn("Stable dev prefix", msgs[0]["content"])
        self.assertNotIn("command_sessions", msgs[0]["content"])
        self.assertEqual([m["role"] for m in msgs[1:]],
                         ["user", "assistant", "system", "user"])
        self.assertEqual(msgs[3]["content"],
                         "<command_sessions>running 1</command_sessions>")
        # Same leading prefix as a request without the dynamic note, so the
        # cached prefix stays valid across turns.
        body2 = dict(body, input=[i for i in body["input"] if "command_sessions"
                                  not in str(i.get("content"))])
        msgs2 = translate.responses_to_chat(body2, "up-model")[0]["messages"]
        self.assertEqual(msgs2[0]["content"], msgs[0]["content"])

    def test_input_string_and_image_parts(self):
        payload, _ = translate.responses_to_chat({"input": "plain"}, "m")
        self.assertEqual(payload["messages"],
                         [{"role": "user", "content": "plain"}])
        payload, _ = translate.responses_to_chat({"input": [{
            "role": "user", "content": [
                {"type": "input_text", "text": "what is this"},
                {"type": "input_image", "image_url": "data:image/png;base64,AAA",
                 "detail": "low"},
            ]}]}, "m")
        content = payload["messages"][0]["content"]
        self.assertIsInstance(content, list)
        self.assertEqual(content[0], {"type": "text", "text": "what is this"})
        self.assertEqual(content[1]["type"], "image_url")
        self.assertEqual(content[1]["image_url"]["url"], "data:image/png;base64,AAA")
        self.assertEqual(content[1]["image_url"]["detail"], "low")

    def test_tool_calls_and_outputs_history(self):
        body = {"input": [
            {"role": "user", "content": [{"type": "input_text", "text": "time?"}]},
            {"type": "function_call", "call_id": "call_1", "name": "get_time",
             "arguments": "{\"city\":\"Shanghai\"}"},
            {"type": "function_call_output", "call_id": "call_1",
             "output": "12:00"},
            {"type": "custom_tool_call", "call_id": "call_2", "name": "apply_patch",
             "input": "*** Begin Patch"},
            {"type": "custom_tool_call_output", "call_id": "call_2",
             "output": [{"type": "input_text", "text": "ok"}]},
            {"role": "user", "content": [{"type": "input_text", "text": "thanks"}]},
        ]}
        payload, _ = translate.responses_to_chat(body, "m")
        msgs = payload["messages"]
        self.assertEqual([m["role"] for m in msgs],
                         ["user", "assistant", "tool", "assistant", "tool", "user"])
        call = msgs[1]["tool_calls"][0]
        self.assertEqual(call["id"], "call_1")
        self.assertEqual(call["function"]["name"], "get_time")
        self.assertEqual(json.loads(call["function"]["arguments"]),
                         {"city": "Shanghai"})
        self.assertEqual(msgs[2]["tool_call_id"], "call_1")
        self.assertEqual(msgs[2]["content"], "12:00")
        custom_call = msgs[3]["tool_calls"][0]
        self.assertEqual(json.loads(custom_call["function"]["arguments"]),
                         {"input": "*** Begin Patch"})
        self.assertEqual(msgs[4]["content"], "ok")
        self.assertNotIn("_sealed", msgs[1])

    def test_tools_namespace_custom_and_builtin(self):
        body = {"input": "hi", "tools": [
            {"type": "function", "name": "exec_command",
             "description": "run", "strict": False,
             "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}}},
            {"type": "namespace", "name": "multi_agent_v1",
             "description": "agents", "tools": [
                 {"type": "function", "name": "spawn_agent",
                  "description": "spawn", "parameters": {"type": "object", "properties": {}}},
                 {"type": "function", "name": "wait_agent",
                  "description": "wait", "parameters": {"type": "object", "properties": {}}}]},
            {"type": "custom", "name": "apply_patch", "description": "patch"},
            {"type": "web_search", "external_web_access": False},
        ], "tool_choice": "auto", "parallel_tool_calls": True,
            "reasoning": {"effort": "xhigh"}, "max_output_tokens": 512}
        payload, registry = translate.responses_to_chat(body, "m")
        names = [t["function"]["name"] for t in payload["tools"]]
        self.assertEqual(names, ["exec_command", "multi_agent_v1__spawn_agent",
                                 "multi_agent_v1__wait_agent", "apply_patch"])
        self.assertEqual(registry["multi_agent_v1__spawn_agent"],
                         {"kind": "function", "name": "spawn_agent",
                          "namespace": "multi_agent_v1"})
        self.assertEqual(registry["apply_patch"]["kind"], "custom")
        custom_params = payload["tools"][3]["function"]["parameters"]
        self.assertEqual(custom_params["required"], ["input"])
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertTrue(payload["parallel_tool_calls"])
        self.assertEqual(payload["reasoning_effort"], "xhigh")
        self.assertEqual(payload["max_tokens"], 512)
        self.assertNotIn("strict", payload["tools"][0]["function"])

    def test_tool_choice_named(self):
        body = {"input": "x", "tools": [
            {"type": "function", "name": "a", "parameters": {}},
            {"type": "namespace", "name": "ns", "tools": [
                {"type": "function", "name": "b", "parameters": {}}]},
        ]}
        payload, _ = translate.responses_to_chat(
            {**body, "tool_choice": {"type": "function", "name": "a"}}, "m")
        self.assertEqual(payload["tool_choice"],
                         {"type": "function", "function": {"name": "a"}})
        payload, _ = translate.responses_to_chat(
            {**body, "tool_choice": {"type": "function", "name": "b"}}, "m")
        self.assertEqual(payload["tool_choice"],
                         {"type": "function", "function": {"name": "ns__b"}})

    def test_system_prompt_filter_neutralization(self):
        fingerprint = (
            "You are a coding agent running in the Codex CLI, a terminal-based "
            "coding assistant. Codex CLI is an open source project led by "
            "OpenAI. You are expected to be precise, safe, and helpful.")
        self.assertEqual(translate.sanitize_system(fingerprint), fingerprint[:-1])
        body = {"input": [
            {"role": "developer", "content": [{"type": "input_text", "text": fingerprint}]},
            {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}]}
        payload, _ = translate.responses_to_chat(body, "m")
        self.assertEqual(payload["messages"][0]["content"], fingerprint[:-1])
        alt0 = translate.neutralize_payload(payload)
        self.assertIsNotNone(alt0)
        self.assertNotEqual(alt0["messages"][0]["content"],
                            payload["messages"][0]["content"])
        self.assertNotIn(".", alt0["messages"][0]["content"])
        other = {"messages": [{"role": "system", "content": "One. Two. Three."},
                              {"role": "user", "content": "keep. me."}]}
        alt = translate.neutralize_payload(other)
        self.assertEqual(alt["messages"][0]["content"], "One Two Three")
        self.assertEqual(alt["messages"][1]["content"], "keep. me.")

    def test_map_effort(self):
        self.assertEqual(translate.map_effort({"reasoning": {"effort": "high"}}), "high")
        self.assertEqual(translate.map_effort({"reasoning_effort": "med"}), "medium")
        self.assertEqual(translate.map_effort({"reasoning_effort": "ultracode"}), "high")
        self.assertEqual(translate.map_effort({"reasoning_effort": "none"}), "minimal")
        self.assertIsNone(translate.map_effort({"reasoning_effort": "bogus"}))
        self.assertIsNone(translate.map_effort({}))

    def test_chat_payload_passthrough(self):
        body = {"model": "x", "stream": True, "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "function", "function": {
                    "name": "f", "parameters": {}}}],
                "tool_choice": "auto", "temperature": 0.2, "max_tokens": 64,
                "reasoning_effort": "low", "unknown_field": 1}
        payload = translate.chat_to_upstream(body, "up-model")
        self.assertEqual(payload["model"], "up-model")
        self.assertTrue(payload["stream"])
        self.assertEqual(payload["temperature"], 0.2)
        self.assertEqual(payload["reasoning_effort"], "low")
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertNotIn("unknown_field", payload)

    def test_usage_from_upstream(self):
        usage, credit, _ = translate.usage_from_upstream(usage_raw())
        self.assertEqual(usage["input_tokens"], 100)
        self.assertEqual(usage["output_tokens"], 20)
        self.assertEqual(usage["cache_read_input_tokens"], 80)
        self.assertEqual(usage["reasoning_tokens"], 7)
        self.assertEqual(credit, 0.02)
        empty, credit, _ = translate.usage_from_upstream(None)
        self.assertEqual(empty["input_tokens"], 0)
        self.assertEqual(credit, 0.0)
        clamped, _, _ = translate.usage_from_upstream(
            {"prompt_tokens": 10, "completion_tokens": 1,
             "prompt_tokens_details": {"cached_tokens": 50}})
        self.assertEqual(clamped["cache_read_input_tokens"], 10)

    def test_aggregate_chat(self):
        chunks = [
            chat_chunk({"role": "assistant"}),
            chat_chunk({"reasoning_content": "think"}),
            chat_chunk({"content": "Hel"}),
            chat_chunk({"content": "lo"}),
            chat_chunk({"tool_calls": [{"index": 0, "id": "call_a",
                                        "type": "function",
                                        "function": {"name": "get_time",
                                                     "arguments": "{\"city\":"}}]}),
            chat_chunk({"tool_calls": [{"index": 0, "function": {
                "arguments": "\"Paris\"}"}}]}),
            chat_chunk({}, finish="tool_calls", usage=usage_raw()),
        ]
        agg = translate.aggregate_chat(chunks)
        self.assertEqual(agg["text"], "Hello")
        self.assertEqual(agg["reasoning"], "think")
        self.assertEqual(agg["finish_reason"], "tool_calls")
        self.assertEqual(len(agg["tool_calls"]), 1)
        self.assertEqual(agg["tool_calls"][0]["id"], "call_a")
        self.assertEqual(agg["tool_calls"][0]["function"]["name"], "get_time")
        self.assertEqual(agg["tool_calls"][0]["function"]["arguments"],
                         "{\"city\":\"Paris\"}")
        self.assertEqual(agg["upstream_id"], "cmb-1")
        self.assertEqual(agg["upstream_model"], "m-up")
        self.assertEqual(agg["usage_raw"]["credit"], 0.02)

    def test_usage_prefers_prompt_cache_hit_tokens(self):
        # WorkBuddy keeps cache_read_input_tokens at 0 and reports real hits
        # only in prompt_cache_hit_tokens.
        raw = {
            "prompt_tokens": 5536, "completion_tokens": 16, "total_tokens": 5552,
            "prompt_tokens_details": {"cached_tokens": 0},
            "completion_tokens_details": {"reasoning_tokens": 0},
            "prompt_cache_hit_tokens": 5376, "prompt_cache_miss_tokens": 160,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
            "prompt_cache_write_tokens": 0, "credit": 0.01, "cached_tokens": 0,
        }
        usage, credit, _ = translate.usage_from_upstream(raw)
        self.assertEqual(usage["input_tokens"], 5536)
        self.assertEqual(usage["cache_read_input_tokens"], 5376)
        self.assertEqual(usage["cache_creation_input_tokens"], 0)
        self.assertEqual(credit, 0.01)
        shaped = protocol.response_usage(usage)
        self.assertEqual(shaped["input_tokens_details"]["cached_tokens"], 5376)
        shape = protocol.chat_usage(usage)
        self.assertEqual(shape["prompt_tokens_details"]["cached_tokens"], 5376)

    def test_usage_cache_hit_clamped_to_prompt(self):
        usage, _, _ = translate.usage_from_upstream(
            {"prompt_tokens": 100, "completion_tokens": 1,
             "prompt_cache_hit_tokens": 200})
        self.assertEqual(usage["cache_read_input_tokens"], 100)

    def test_tool_output_images_are_preserved(self):
        body = {"input": [
            {"role": "user", "content": [{"type": "input_text", "text": "see image"}]},
            {"type": "function_call", "call_id": "call_img", "name": "view_image",
             "arguments": "{\"path\":\"/tmp/a.png\"}"},
            {"type": "function_call_output", "call_id": "call_img", "output": [
                {"type": "input_text", "text": "image loaded"},
                {"type": "input_image", "image_url": "data:image/png;base64,AAAA",
                 "detail": "low"}]},
            {"role": "user", "content": [{"type": "input_text", "text": "describe it"}]},
        ]}
        payload, _ = translate.responses_to_chat(body, "m")
        msgs = payload["messages"]
        self.assertEqual([m["role"] for m in msgs],
                         ["user", "assistant", "tool", "user", "user"])
        self.assertEqual(msgs[2]["content"], "image loaded")
        self.assertEqual(msgs[3]["content"][0]["type"], "text")
        self.assertEqual(msgs[3]["content"][1]["type"], "image_url")
        self.assertEqual(msgs[3]["content"][1]["image_url"]["url"],
                         "data:image/png;base64,AAAA")
        self.assertEqual(msgs[4]["content"], "describe it")

    def test_custom_tool_input(self):
        self.assertEqual(translate.custom_tool_input('{"input":"abc"}'), "abc")
        self.assertEqual(translate.custom_tool_input('not-json'), "not-json")
        self.assertEqual(translate.custom_tool_input('"plain"'), "plain")


class TestStreaming(unittest.TestCase):
    def _body(self, **extra):
        return {"model": "demo", "stream": True, "store": False,
                "include": ["reasoning.encrypted_content"],
                "input": "hi", **extra}

    def test_responses_sse_text_reasoning_and_usage(self):
        chunks = [
            chat_chunk({"reasoning_content": "plan"}),
            chat_chunk({"content": "Hi "}),
            chat_chunk({"content": "there"}),
            chat_chunk({}, finish="stop", usage=usage_raw()),
        ]
        info = {}
        events, ok_layout, ok_seq = parse_sse(
            streaming.responses_sse(self._body(), "m-up", {}, iter(chunks), info))
        self.assertTrue(ok_layout)
        self.assertTrue(ok_seq)
        types = [e["type"] for e in events]
        self.assertEqual(types[0], "response.created")
        self.assertEqual(types[1], "response.in_progress")
        self.assertEqual(types[-1], "response.completed")
        self.assertIn("response.reasoning_text.delta", types)
        self.assertIn("response.output_text.delta", types)
        text = "".join(e["delta"] for e in events
                       if e["type"] == "response.output_text.delta")
        self.assertEqual(text, "Hi there")
        completed = events[-1]["response"]
        self.assertEqual(completed["status"], "completed")
        outs = completed["output"]
        self.assertEqual([o["type"] for o in outs], ["reasoning", "message"])
        self.assertEqual(outs[0]["summary"][0]["text"], "plan")
        self.assertEqual(outs[0]["encrypted_content"], "")
        self.assertEqual(outs[1]["content"][0]["text"], "Hi there")
        u = completed["usage"]
        self.assertEqual(u["input_tokens"], 100)
        self.assertEqual(u["output_tokens"], 20)
        self.assertEqual(u["input_tokens_details"]["cached_tokens"], 80)
        self.assertEqual(u["output_tokens_details"]["reasoning_tokens"], 7)
        meta = completed["workbuddy_bridge"]
        self.assertEqual(meta["real_model"], "m-up")
        self.assertEqual(meta["credits"], 0.02)
        self.assertEqual(meta["upstream_id"], "cmb-1")
        self.assertEqual(meta["finish_reason"], "stop")
        self.assertEqual(info["usage"]["input_tokens"], 100)
        self.assertTrue(info["completed"])
        self.assertIsNone(info["error"])

    def test_responses_sse_tool_call_and_namespace(self):
        chunks = [
            chat_chunk({"tool_calls": [{"index": 0, "id": "call_9", "type": "function",
                                        "function": {"name": "ns__spawn",
                                                     "arguments": ""}}]}),
            chat_chunk({"tool_calls": [{"index": 0, "function": {
                "arguments": "{\"x\":1}"}}]}),
            chat_chunk({}, finish="tool_calls", usage=usage_raw()),
        ]
        registry = {"ns__spawn": {"kind": "function", "name": "spawn",
                                  "namespace": "ns"}}
        info = {}
        events, ok_layout, _ = parse_sse(streaming.responses_sse(
            self._body(tools=[{"type": "namespace", "name": "ns", "tools": [
                {"type": "function", "name": "spawn", "parameters": {}}]}]),
            "m-up", registry, iter(chunks), info))
        self.assertTrue(ok_layout)
        types = [e["type"] for e in events]
        self.assertIn("response.function_call_arguments.delta", types)
        self.assertIn("response.function_call_arguments.done", types)
        added = [e for e in events if e["type"] == "response.output_item.added"][0]
        self.assertEqual(added["item"]["type"], "function_call")
        self.assertEqual(added["item"]["name"], "spawn")
        self.assertEqual(added["item"]["namespace"], "ns")
        self.assertEqual(added["item"]["call_id"], "call_9")
        deltas = "".join(e["delta"] for e in events
                         if e["type"] == "response.function_call_arguments.delta")
        self.assertEqual(deltas, "{\"x\":1}")
        completed = events[-1]["response"]
        item = completed["output"][0]
        self.assertEqual(item["type"], "function_call")
        self.assertEqual(item["name"], "spawn")
        self.assertEqual(item["namespace"], "ns")
        self.assertEqual(item["arguments"], "{\"x\":1}")
        self.assertEqual(item["call_id"], "call_9")
        self.assertTrue(item["id"].startswith("fc_"))

    def test_responses_sse_custom_tool(self):
        chunks = [
            chat_chunk({"tool_calls": [{"index": 0, "id": "call_c",
                                        "function": {"name": "apply_patch",
                                                     "arguments": ""}}]}),
            chat_chunk({"tool_calls": [{"index": 0, "function": {
                "arguments": "{\"input\":\"*** Begin Patch\"}"}}]}),
            chat_chunk({}, finish="tool_calls", usage=usage_raw()),
        ]
        registry = {"apply_patch": {"kind": "custom", "name": "apply_patch",
                                    "namespace": None}}
        info = {}
        events, ok_layout, _ = parse_sse(streaming.responses_sse(
            self._body(), "m-up", registry, iter(chunks), info))
        self.assertTrue(ok_layout)
        types = [e["type"] for e in events]
        self.assertIn("response.custom_tool_call_input.done", types)
        completed = events[-1]["response"]
        item = completed["output"][0]
        self.assertEqual(item["type"], "custom_tool_call")
        self.assertEqual(item["name"], "apply_patch")
        self.assertEqual(item["input"], "*** Begin Patch")
        self.assertTrue(item["id"].startswith("ctc_"))

    def test_responses_sse_length_marks_incomplete(self):
        chunks = [chat_chunk({"content": "cut"}, finish="length",
                             usage=usage_raw())]
        info = {}
        events, _, _ = parse_sse(streaming.responses_sse(
            self._body(), "m-up", {}, iter(chunks), info))
        completed = events[-1]["response"]
        self.assertEqual(completed["status"], "incomplete")
        self.assertEqual(completed["incomplete_details"]["reason"],
                         "max_output_tokens")

    def test_responses_sse_upstream_error_emits_failed(self):
        from backend.upstream import UpstreamError

        def broken():
            yield chat_chunk({"content": "partial"})
            raise UpstreamError("connection lost", 502, "server_error",
                                "upstream_unreachable")

        info = {}
        events, ok_layout, _ = parse_sse(streaming.responses_sse(
            self._body(), "m-up", {}, broken(), info))
        self.assertTrue(ok_layout)
        self.assertEqual(events[-1]["type"], "response.failed")
        self.assertEqual(events[-1]["response"]["status"], "failed")
        self.assertIn("connection lost", events[-1]["response"]["error"]["message"])
        self.assertIn("connection lost", info["error"])
        self.assertFalse(info.get("completed"))

    def test_responses_sse_empty_stream_fails(self):
        info = {}
        events, ok_layout, _ = parse_sse(streaming.responses_sse(
            self._body(), "m-up", {}, iter([]), info))
        self.assertTrue(ok_layout)
        self.assertEqual(events[-1]["type"], "response.failed")
        self.assertIn("empty stream", info["error"])
        self.assertFalse(info.get("completed"))

    def test_chat_sse_passthrough(self):
        chunks = [chat_chunk({"content": "ok"}),
                  chat_chunk({}, finish="stop", usage=usage_raw())]
        info = {}
        raw = b"".join(streaming.chat_sse({}, "m-up", iter(chunks), info)).decode()
        self.assertTrue(raw.endswith("data: [DONE]\n\n"))
        data_lines = [l[6:] for l in raw.splitlines()
                      if l.startswith("data: ") and l[6:] != "[DONE]"]
        self.assertEqual(len(data_lines), 2)
        self.assertEqual(json.loads(data_lines[0])["choices"][0]["delta"]["content"], "ok")
        self.assertEqual(info["credits"], 0.02)
        self.assertEqual(info["usage"]["cache_read_input_tokens"], 80)
        self.assertTrue(info["completed"])

    def test_chat_sse_error_midstream(self):
        def broken():
            yield chat_chunk({"content": "x"})
            raise RuntimeError("boom")

        info = {}
        raw = b"".join(streaming.chat_sse({}, "m-up", broken(), info)).decode()
        self.assertIn('"error"', raw)
        self.assertTrue(raw.endswith("data: [DONE]\n\n"))
        self.assertEqual(info["error"], "boom")
        self.assertFalse(info.get("completed"))


class TestProtocol(unittest.TestCase):
    def test_response_usage_shape(self):
        usage = {"input_tokens": 10, "output_tokens": 5,
                 "cache_read_input_tokens": 4,
                 "cache_creation_input_tokens": 1, "reasoning_tokens": 2}
        u = protocol.response_usage(usage)
        self.assertEqual(u["input_tokens"], 10)
        self.assertEqual(u["total_tokens"], 15)
        self.assertEqual(u["input_tokens_details"]["cached_tokens"], 4)
        self.assertEqual(u["output_tokens_details"]["reasoning_tokens"], 2)
        self.assertIn("x_details", u)
        self.assertNotIn("prompt_tokens", u)

    def test_chat_usage_shape(self):
        usage = {"input_tokens": 10, "output_tokens": 5,
                 "cache_read_input_tokens": 4, "reasoning_tokens": 2}
        u = protocol.chat_usage(usage)
        self.assertEqual(u["prompt_tokens"], 10)
        self.assertEqual(u["completion_tokens"], 5)
        self.assertEqual(u["prompt_tokens_details"]["cached_tokens"], 4)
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


class TestStats(unittest.TestCase):
    def test_record_summary_and_persistence(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "stats.json"
            st = stats.Stats(path)
            rec = stats.RequestRecord(
                request_id="r1", ts="2026-01-01T00:00:00", model="demo",
                real_model="up-model", effort="high", status="ok",
                latency_ms=1000, endpoint="/v1/responses", streaming=True)
            stats.apply_upstream(rec, {
                "usage": {"input_tokens": 100, "output_tokens": 20,
                          "cache_read_input_tokens": 80,
                          "cache_creation_input_tokens": 0,
                          "reasoning_tokens": 7},
                "credits": 0.06, "credit_status": "known",
                "finish_reason": "stop", "upstream_id": "cmb-9",
                "upstream_model": "up-model", "ttft_ms": 320, "error": None,
            })
            st.add(rec)
            s = st.summary()
            self.assertEqual(s["total_requests"], 1)
            self.assertEqual(s["total_credits"], 0.06)
            self.assertEqual(s["avg_latency_ms"], 1000)
            self.assertEqual(s["avg_ttft_ms"], 320)
            self.assertEqual(s["cache_hit_rate_pct"], 80.0)
            self.assertEqual(s["by_model"][0]["model"], "up-model")
            self.assertEqual(s["by_model"][0]["credits"], 0.06)
            self.assertEqual(s["by_model"][0]["avg_ttft_ms"], 320)
            row = s["recent"][0]
            self.assertEqual(row["upstream_id"], "cmb-9")
            self.assertEqual(row["ttft_ms"], 320)
            self.assertEqual(row["finish_reason"], "stop")
            reloaded = stats.Stats(path)
            self.assertEqual(reloaded.total, 1)
            self.assertEqual(reloaded.summary()["total_credits"], 0.06)

    def test_summary_range_filters_archived_records(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "stats.json"
            st = stats.Stats(path)
            for ts, cred in (("2026-01-01T00:00:00+00:00", 1.0),
                             ("2026-01-02T00:00:00+00:00", 2.0),
                             ("2026-01-10T00:00:00+00:00", 3.0)):
                rec = stats.RequestRecord("r" + ts, ts, "demo", "demo", "high", "ok", 100)
                stats.apply_upstream(rec, {
                    "usage": {"input_tokens": 100, "output_tokens": 10,
                              "cache_read_input_tokens": 50,
                              "cache_creation_input_tokens": 0, "reasoning_tokens": 0},
                    "credits": cred,
                })
                st.add(rec)
            a = stats._ts_epoch("2026-01-01T12:00:00+00:00")
            b = stats._ts_epoch("2026-01-03T00:00:00+00:00")
            s = st.summary_range(a, b)
            self.assertEqual(s["total_requests"], 1)
            self.assertEqual(s["total_credits"], 2.0)
            self.assertEqual(s["window_start"], a)
            self.assertEqual(s["window_end"], b)
            self.assertEqual(len(s["recent"]), 1)

    def test_legacy_stats_file_still_loads(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "stats.json"
            payload = {
                "total": 1, "failed": 0,
                "recent": [{
                    "request_id": "old", "ts": "2026-01-01T00:00:00",
                    "model": "auto", "real_model": "m", "effort": "high",
                    "status": "ok", "latency_ms": 100,
                    "usage": {"input_tokens": 1, "output_tokens": 1,
                              "cache_read_input_tokens": 0,
                              "cache_creation_input_tokens": 0,
                              "reasoning_tokens": 0},
                    "total_cost_usd": 0.0, "error": None, "endpoint": "/v1/responses",
                    "streaming": True, "duration_ms": 90, "duration_api_ms": 80,
                    "num_turns": 1, "credits": 0.01, "credit_status": "known",
                    "service_tier": "standard", "finish_reason": "stop",
                    "session_id": "s", "context_used": 10,
                    "usage_by_category": {}, "model_usage": {},
                    "permission_denials": [], "init": {}, "stages": [],
                }],
            }
            path.write_text(json.dumps(payload))
            st = stats.Stats(path)
            self.assertEqual(st.total, 1)
            self.assertEqual(st.summary()["recent"][0]["upstream_id"], "")


class TestQuota(unittest.TestCase):
    @staticmethod
    def _payload(credit, limit=4000, cycle="2026-12-18 00:00:00",
                 cycle_end="2027-01-15 23:59:59",
                 reset="2027-01-16 00:00:00", code=0):
        return {"code": code, "msg": "OK", "data": {
            "credit": credit, "limitNum": limit,
            "cycleStartTime": cycle, "cycleEndTime": cycle_end,
            "cycleResetTime": reset}}

    @staticmethod
    def _row(rid, when, credit, model="m1"):
        return {"id": rid, "t": quota_history.parse_cn_time(when), "c": float(credit), "m": model}

    class _StubHistory:
        def __init__(self, rows, status=None):
            self.rows = rows
            self._status = status or {
                "available": True, "row_count": len(rows), "has_auth": True,
                "source": "chrome", "synced_at": "2026-12-16T04:00:00+00:00",
                "ok": True, "error": None, "error_kind": None, "latest": None,
                "earliest": None, "full_synced_at": "2026-12-16T04:00:00+00:00"}

        def all_rows(self):
            return sorted([dict(r) for r in self.rows], key=lambda r: (r["t"], r["id"]))

        def status(self):
            return dict(self._status)

        def run_sync(self, full=False):
            return True

    def test_parse_usage_and_errors(self):
        u = quota.parse_usage(self._payload(2882.3))
        self.assertAlmostEqual(u["credit"], 2882.3)
        self.assertAlmostEqual(u["limit"], 4000.0)
        self.assertAlmostEqual(u["remaining"], 1117.7)
        self.assertFalse(u["unlimited"])
        self.assertEqual(u["cycle_start"], "2026-12-18 00:00:00")
        self.assertEqual(u["cycle_end"], "2027-01-15 23:59:59")
        self.assertEqual(u["reset_at"], "2027-01-16 00:00:00")
        # data object directly with the snake_case variant
        u2 = quota.parse_usage({"credit": 1.5, "limit_num": 100, "cycleStartTime": ""})
        self.assertEqual(u2["remaining"], 98.5)
        # negative limit means unlimited
        u3 = quota.parse_usage({"credit": 5, "limitNum": -1})
        self.assertTrue(u3["unlimited"])
        self.assertIsNone(u3["remaining"])
        with self.assertRaises(ValueError):
            quota.parse_usage({"code": 1001, "msg": "denied"})
        with self.assertRaises(ValueError):
            quota.parse_usage({"code": 0, "data": {"credit": 1}})
        with self.assertRaises(ValueError):
            quota.parse_usage("nope")

    def test_timezone_is_beijing(self):
        # 2026-12-16 00:00:00 in Beijing == 2026-12-15 16:00:00 UTC
        self.assertEqual(quota_history.parse_cn_time("2026-12-16 00:00:00"),
                         quota_history.parse_cn_time("2026-12-15 16:00:00") + 8 * 3600)
        self.assertEqual(quota_history.parse_cn_time("2026-12-16 00:00:00"),
                         1797350400.0)
        self.assertIsNone(quota_history.parse_cn_time("garbage"))

    def test_tracker_records_changes_and_persists(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "quota-samples.jsonl"
            clock = {"t": 1000.0}
            state = {"resp": self._payload(100.0), "fail": False}

            def fetcher(_key):
                if state["fail"]:
                    raise RuntimeError("boom")
                return state["resp"]

            q = quota.QuotaTracker(path, poll_interval=5, fast_interval=1,
                                   fetcher=fetcher, now=lambda: clock["t"])
            self.assertTrue(q.poll_once())
            self.assertEqual(len(q.samples), 1)
            self.assertEqual(q.state["used"], 100.0)
            self.assertEqual(q.state["remaining"], 3900.0)
            self.assertTrue(q.state["ok"])
            self.assertIsNone(q.samples[0]["delta"])
            clock["t"] = 1005.0
            self.assertTrue(q.poll_once())
            self.assertEqual(len(q.samples), 1)
            self.assertEqual(q._observed["t"], 1005.0)
            clock["t"] = 1010.0
            state["resp"] = self._payload(100.5)
            self.assertTrue(q.poll_once())
            self.assertEqual(len(q.samples), 2)
            s2 = q.samples[1]
            self.assertEqual((s2["t"], s2["since"]), (1010.0, 1005.0))
            self.assertAlmostEqual(s2["delta"], 0.5)
            self.assertEqual(q.state["remaining"], 3899.5)
            clock["t"] = 1015.0
            state["fail"] = True
            self.assertFalse(q.poll_once())
            self.assertFalse(q.state["ok"])
            self.assertEqual(q.state["error_kind"], "api")
            self.assertIn("boom", q.state["error"])
            self.assertEqual(q.state["used"], 100.5)
            self.assertEqual(len(q.samples), 2)
            state["fail"] = False
            clock["t"] = 1020.0
            q2 = quota.QuotaTracker(path, fetcher=fetcher, now=lambda: clock["t"])
            self.assertEqual(len(q2.samples), 2)
            self.assertEqual(q2.state["used"], 100.5)
            self.assertTrue(q2.poll_once())
            self.assertEqual(len(q2.samples), 2)
            clock["t"] = 2000.0
            state["resp"] = self._payload(102.0)
            self.assertTrue(q2.poll_once())
            self.assertEqual(len(q2.samples), 3)
            self.assertEqual(q2.samples[-1]["since"], 1020.0)
            self.assertAlmostEqual(q2.samples[-1]["delta"], 1.5)
            lines = [l for l in path.read_text().splitlines() if l.strip()]
            self.assertEqual(len(lines), 3)
            with open(path, "a") as fh:
                fh.write("not json\n{\"t\": 1}\n")
            q3 = quota.QuotaTracker(path, fetcher=fetcher, now=lambda: clock["t"])
            self.assertEqual(len(q3.samples), 3)

    def test_cycle_change_and_unlimited(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "q.jsonl"
            clock = {"t": 0.0}
            resp = {"p": self._payload(3950.0, cycle="2026-11-16 00:00:00")}
            q = quota.QuotaTracker(path, fetcher=lambda _k: resp["p"],
                                   now=lambda: clock["t"])
            self.assertTrue(q.poll_once())
            clock["t"] = 10.0
            resp["p"] = self._payload(2.0, cycle="2026-12-16 00:00:00")
            self.assertTrue(q.poll_once())
            self.assertIsNone(q.samples[-1]["delta"])
            self.assertEqual(q.samples[-1]["cycle"], "2026-12-16 00:00:00")
            clock["t"] = 20.0
            resp["p"] = self._payload(3.25, cycle="2026-12-16 00:00:00")
            self.assertTrue(q.poll_once())
            self.assertAlmostEqual(q.samples[-1]["delta"], 1.25)
            clock["t"] = 30.0
            resp["p"] = self._payload(3.25, limit=-1, cycle="2026-12-16 00:00:00")
            self.assertTrue(q.poll_once())
            self.assertTrue(q.state["unlimited"])
            self.assertIsNone(q.state["remaining"])
            self.assertIsNone(q.samples[-1]["delta"])

    def test_balance_series_starts_at_first_sample(self):
        """The balance line must not be extended flat before sampling began."""
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "q.jsonl"
            t0 = quota_history.parse_cn_time("2026-12-18 00:00:00")
            clock = {"t": 0.0}
            resp = {"p": self._payload(10.0)}
            q = quota.QuotaTracker(path, fetcher=lambda _k: resp["p"],
                                   now=lambda: t0 + clock["t"])
            self.assertTrue(q.poll_once())
            clock["t"] = 600.0
            resp["p"] = self._payload(12.0)
            self.assertTrue(q.poll_once())

            h = q.snapshot("24h")["history"]
            self.assertEqual(h["x0"], t0 + 600 - 86400)
            self.assertEqual(h["base"]["t"], t0)
            self.assertEqual(h["base"]["b"], 3990.0)
            self.assertEqual([p["k"] for p in h["points"]], ["use", "use", "live"])
            self.assertEqual([p["b"] for p in h["points"]], [3990.0, 3988.0, 3988.0])

            # a shorter range whose start is still after sampling began keeps
            # the same real base point
            h1 = q.snapshot("1h")["history"]
            self.assertEqual(h1["base"]["t"], t0)

    def test_backfill_only_covers_unsampled_part_of_current_cycle(self):
        with tempfile.TemporaryDirectory() as td:
            t0 = quota_history.parse_cn_time("2026-12-16 00:00:00")
            rows = [
                {"id": "a", "t": t0 + 600, "c": 40.0, "m": "x"},
                {"id": "b", "t": t0 + 1200, "c": 60.0, "m": "x"},
                {"id": "prev", "t": t0 - 3600, "c": 500.0, "m": "y"},
            ]
            clock = {"t": t0 + 1800}
            resp = {"p": self._payload(100.0, cycle="2026-12-16 00:00:00")}
            q = quota.QuotaTracker(Path(td) / "q.jsonl", fetcher=lambda _k: resp["p"],
                                   now=lambda: clock["t"], history=self._StubHistory(rows))
            self.assertTrue(q.poll_once())
            clock["t"] = t0 + 7200
            resp["p"] = self._payload(120.0, cycle="2026-12-16 00:00:00")
            self.assertTrue(q.poll_once())

            cyc = q.snapshot("cycle")["history"]
            self.assertEqual(cyc["backfill"]["credits"], 100.0)
            self.assertEqual(cyc["base"]["b"], 4000.0)
            self.assertEqual([p["k"] for p in cyc["points"]], ["hist", "hist", "use", "use", "live"])
            # rows from an earlier cycle are never used for the backfill
            self.assertTrue(all(p["t"] > t0 for p in cyc["points"]))
            # when the range starts after sampling began there is no backfill
            h1 = q.snapshot("1h")["history"]
            self.assertIsNone(h1["backfill"])
            self.assertTrue(all(p["k"] != "hist" for p in h1["points"]))

    def test_snapshot_ledger_fallback_and_ranges(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "q.jsonl"
            t0 = quota_history.parse_cn_time("2026-12-18 00:00:00")
            clock = {"t": 0.0}
            resp = {"p": self._payload(0.0)}
            q = quota.QuotaTracker(path, fetcher=lambda _k: resp["p"],
                                   now=lambda: t0 + clock["t"])
            self.assertTrue(q.poll_once())
            for i in range(1, 121):  # 2 hours, +6 credits per minute = 360/h
                clock["t"] = float(i * 60)
                resp["p"] = self._payload(i * 6.0)
                self.assertTrue(q.poll_once())
            self.assertEqual(len(q.samples), 121)

            snap = q.snapshot("1h")
            self.assertTrue(snap["ok"])
            self.assertEqual(snap["used"], 720.0)
            self.assertEqual(snap["remaining"], 3280.0)
            self.assertEqual(snap["used_pct"], 18.0)
            # x axis always spans the whole selected range
            self.assertEqual(snap["window_start"], t0 + 7200 - 3600)
            self.assertEqual(snap["window_end"], t0 + 7200)
            h = snap["history"]
            self.assertEqual(h["mode"], "ledger")
            self.assertFalse(h["available"])
            self.assertEqual((h["x0"], h["x1"]), (t0 + 3600, t0 + 7200))
            self.assertEqual(h["y_max"], 4000.0)          # historical max balance
            self.assertEqual(h["base"]["b"], 3640.0)      # balance at x0
            self.assertEqual(h["base"]["t"], t0 + 3600)
            self.assertTrue(all(p["t"] > t0 + 3600 for p in h["points"]))
            self.assertEqual(h["points"][-1]["k"], "live")
            self.assertEqual(h["points"][-1]["b"], 3280.0)
            self.assertAlmostEqual(snap["burn"]["15m"]["per_hour"], 360.0)
            self.assertAlmostEqual(snap["burn"]["15m"]["consumed"], 90.0)
            self.assertAlmostEqual(snap["burn"]["1h"]["per_hour"], 360.0)
            self.assertAlmostEqual(snap["burn"]["6h"]["per_hour"], 360.0)
            self.assertEqual(snap["burn"]["6h"]["span_s"], 7200.0)
            self.assertEqual(snap["eta_basis"], "1h")
            self.assertEqual(snap["eta_span_s"], 3600.0)
            self.assertAlmostEqual(snap["eta_s"], 32800.0, places=0)
            self.assertFalse(snap["eta_crosses_cycle"])
            self.assertAlmostEqual(snap["cycle_pace_per_hour"], 360.0)
            self.assertEqual(snap["cycle"]["current"], "2026-12-18 00:00:00")
            self.assertEqual(snap["poll_interval_s"], quota.QUOTA_POLL_S)
            self.assertEqual(snap["fast_interval_s"], quota.QUOTA_FAST_POLL_S)

            cyc = q.snapshot("cycle")
            self.assertEqual((cyc["history"]["x0"], cyc["history"]["x1"]), (t0, t0 + 7200))
            self.assertEqual(cyc["history"]["y_max"], 4000.0)
            al = q.snapshot("all")
            self.assertEqual((al["history"]["x0"], al["history"]["x1"]), (t0, t0 + 7200))
            d7 = q.snapshot("7d")
            self.assertEqual(d7["history"]["x0"], t0 + 7200 - 7 * 86400)
            self.assertEqual(d7["history"]["y_max"], 4000.0)
            with self.assertRaises(ValueError):
                q.snapshot("bogus")

    def test_snapshot_admin_history_series(self):
        with tempfile.TemporaryDirectory() as td:
            t_now = quota_history.parse_cn_time("2026-12-16 12:00:00")
            rows = [
                {"id": "r1", "t": quota_history.parse_cn_time("2026-11-20 10:00:00"), "c": 10.0, "m": "a"},
                {"id": "r2", "t": quota_history.parse_cn_time("2026-11-20 10:00:05"), "c": 0.0, "m": "a"},
                {"id": "r3", "t": quota_history.parse_cn_time("2026-12-01 09:00:00"), "c": 30.0, "m": "b"},
                {"id": "r4", "t": quota_history.parse_cn_time("2026-12-16 10:00:00"), "c": 20.0, "m": "c"},
                {"id": "r5", "t": quota_history.parse_cn_time("2026-12-16 11:30:00"), "c": 15.0, "m": "c"},
            ]
            stub = self._StubHistory(rows)
            path = Path(td) / "ledger.jsonl"
            q = quota.QuotaTracker(
                path, fetcher=lambda _k: self._payload(60.0, cycle="2026-12-16 00:00:00"),
                now=lambda: t_now, history=stub)
            self.assertTrue(q.poll_once())
            snap = q.snapshot("24h")
            h = snap["history"]
            self.assertEqual(h["mode"], "admin")
            self.assertTrue(h["available"])
            self.assertEqual(h["row_count"], 5)
            self.assertEqual(h["x0"], t_now - 86400)
            self.assertEqual(h["x1"], t_now)
            self.assertEqual(h["y_max"], 4000.0)
            # balance is real samples from the first poll; before it, the curve
            # is extended backwards from the per-request rows, pinned to the
            # first sample (35 credits -> 3975 at cycle start, 3940 at 12:00)
            self.assertEqual(h["base"]["b"], 3975.0)
            self.assertEqual(h["base"]["t"], quota_history.parse_cn_time("2026-12-16 00:00:00"))
            self.assertEqual([p["k"] for p in h["points"]], ["hist", "hist", "hist", "use", "live"])
            self.assertEqual([p["b"] for p in h["points"]], [3975.0, 3955.0, 3940.0, 3940.0, 3940.0])
            bf = h["backfill"]
            self.assertEqual((bf["rows"], bf["credits"], bf["start_balance"], bf["anchor"]),
                             (2, 35.0, 3975.0, 3940.0))
            self.assertEqual(h["tail_extra"], 0.0)
            self.assertEqual(h["range_requests"], 2)
            self.assertEqual(h["range_credits"], 35.0)
            # burn includes the unsettled live delta in every window
            self.assertAlmostEqual(snap["burn"]["1h"]["consumed"], 40.0)
            self.assertAlmostEqual(snap["burn"]["1h"]["per_hour"], 40.0)
            self.assertAlmostEqual(snap["burn"]["15m"]["consumed"], 25.0)
            self.assertAlmostEqual(snap["burn"]["15m"]["per_hour"], 100.0)
            self.assertEqual(snap["burn"]["1h"]["span_s"], 3600.0)
            self.assertEqual(snap["eta_basis"], "1h")
            self.assertAlmostEqual(snap["eta_s"], 3940.0 / 40.0 * 3600.0, places=0)
            self.assertFalse(snap["eta_crosses_cycle"])
            self.assertAlmostEqual(snap["cycle_pace_per_hour"], 5.0)

            cyc = q.snapshot("cycle")["history"]
            self.assertEqual(cyc["x0"], quota_history.parse_cn_time("2026-12-16 00:00:00"))
            self.assertEqual(cyc["base"]["b"], 3975.0)
            self.assertEqual([p["k"] for p in cyc["points"]], ["hist", "hist", "use", "live"])
            self.assertEqual([p["b"] for p in cyc["points"]], [3955.0, 3940.0, 3940.0, 3940.0])
            self.assertEqual(cyc["y_max"], 4000.0)

            al = q.snapshot("all")["history"]
            self.assertEqual(al["x0"], quota_history.parse_cn_time("2026-11-20 10:00:00"))
            self.assertEqual(al["base"]["b"], 3975.0)  # backfill stops at the cycle start
            self.assertEqual([p["k"] for p in al["points"]], ["hist", "hist", "hist", "use", "live"])
            self.assertEqual(al["y_max"], 4000.0)
            self.assertEqual(al["points"][-1]["b"], 3940.0)

            hr = q.snapshot("1h")["history"]
            self.assertEqual(hr["x0"], t_now - 3600)
            self.assertEqual(hr["base"]["b"], 3955.0)  # 15 credits spent since 11:00
            self.assertEqual([p["k"] for p in hr["points"]], ["hist", "use", "live"])
            self.assertEqual([p["b"] for p in hr["points"]], [3940.0, 3940.0, 3940.0])
            self.assertEqual(hr["backfill"]["credits"], 15.0)
            self.assertEqual(hr["range_credits"], 15.0)

    def test_topup_does_not_rewrite_history(self):
        with tempfile.TemporaryDirectory() as td:
            cycle = "2026-12-16 00:00:00"
            t0 = quota_history.parse_cn_time("2026-12-16 12:00:00")
            t1 = t0 + 3600
            t2 = t0 + 3 * 3600
            rows = [
                {"id": "r0", "t": quota_history.parse_cn_time("2026-11-20 10:00:00"), "c": 30.0, "m": "a"},
                {"id": "r1", "t": quota_history.parse_cn_time("2026-12-16 10:00:00"), "c": 100.0, "m": "a"},
                {"id": "r2", "t": quota_history.parse_cn_time("2026-12-16 11:00:00"), "c": 50.0, "m": "b"},
                {"id": "r3", "t": quota_history.parse_cn_time("2026-12-16 14:00:00"), "c": 20.0, "m": "c"},
            ]
            clock = {"t": t0}
            resp = {"p": self._payload(150.0, limit=4000, cycle=cycle)}
            q = quota.QuotaTracker(
                Path(td) / "q.jsonl", fetcher=lambda _k: resp["p"],
                now=lambda: clock["t"], history=self._StubHistory(rows))
            self.assertTrue(q.poll_once())
            clock["t"] = t1
            resp["p"] = self._payload(150.0, limit=6000, cycle=cycle)  # top-up +2000
            self.assertTrue(q.poll_once())
            self.assertIsNone(q.samples[-1]["delta"])
            clock["t"] = t2
            resp["p"] = self._payload(170.0, limit=6000, cycle=cycle)
            self.assertTrue(q.poll_once())

            h = q.snapshot("all")["history"]
            self.assertEqual(h["limit"], 6000.0)
            self.assertEqual(h["allowance"], 6000.0)
            self.assertEqual(h["y_max"], 6000.0)
            self.assertEqual(h["topups"], [{"t": round(t1, 3), "d": 2000.0, "limit": 6000.0}])
            kinds = [p["k"] for p in h["points"]]
            # pre-sampling balance is backfilled from the rows, real samples untouched
            self.assertEqual(kinds, ["hist", "hist", "hist", "use", "topup", "use", "live"])
            bs = [p["b"] for p in h["points"]]
            # 3850 at 12:00 + 150 spent since cycle start = 4000; the top-up
            # still jumps +2000 at its real sample time
            self.assertEqual(bs, [4000.0, 3900.0, 3850.0, 3850.0, 5850.0, 5830.0, 5830.0])
            self.assertEqual(h["base"]["b"], 4000.0)
            top = next(p for p in h["points"] if p["k"] == "topup")
            self.assertEqual(top["d"], 2000.0)
            self.assertEqual(top["lim"], 6000.0)
            h24 = q.snapshot("24h")["history"]
            self.assertEqual(h24["base"]["b"], 4000.0)
            self.assertTrue(all(p["b"] <= 4000.0 for p in h24["points"] if p["t"] < t1))
            self.assertEqual(h24["points"][-1]["b"], 5830.0)
            self.assertEqual(h24["tail_extra"], 0.0)

    def test_anomalous_empty_sample_is_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "q.jsonl"
            clock = {"t": 1000.0}
            resp = {"p": self._payload(100.0)}
            q = quota.QuotaTracker(path, fetcher=lambda _k: resp["p"], now=lambda: clock["t"])
            self.assertTrue(q.poll_once())
            self.assertEqual(len(q.samples), 1)
            clock["t"] = 1010.0
            resp["p"] = self._payload(0.0, limit=0, cycle="", cycle_end="", reset="")
            q.poll_once()
            self.assertEqual(len(q.samples), 1)
            self.assertEqual(q.state["used"], 100.0)
            self.assertEqual(q.state["remaining"], 3900.0)
            # a persisted glitch line is dropped on load as well
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"t": 1010.0, "since": 1000.0, "credit": 0.0,
                                     "limit": 0.0, "cycle": "", "delta": None}) + "\n")
            q2 = quota.QuotaTracker(path, fetcher=lambda _k: resp["p"], now=lambda: clock["t"])
            self.assertEqual(len(q2.samples), 1)
            self.assertEqual(q2.samples[0]["credit"], 100.0)

    def test_snapshot_ledger_marks_topup(self):
        with tempfile.TemporaryDirectory() as td:
            t0 = quota_history.parse_cn_time("2026-12-18 00:00:00")
            clock = {"t": 0.0}
            resp = {"p": self._payload(100.0, cycle="2026-12-18 00:00:00")}
            q = quota.QuotaTracker(Path(td) / "q.jsonl", fetcher=lambda _k: resp["p"],
                                   now=lambda: t0 + clock["t"])
            self.assertTrue(q.poll_once())
            clock["t"] = 60.0
            resp["p"] = self._payload(120.0, cycle="2026-12-18 00:00:00")
            self.assertTrue(q.poll_once())
            clock["t"] = 120.0
            resp["p"] = self._payload(120.0, limit=6000, cycle="2026-12-18 00:00:00")
            self.assertTrue(q.poll_once())
            clock["t"] = 180.0
            resp["p"] = self._payload(130.0, limit=6000, cycle="2026-12-18 00:00:00")
            self.assertTrue(q.poll_once())
            h = q.snapshot("all")["history"]
            self.assertEqual(h["mode"], "ledger")
            self.assertEqual(h["y_max"], 6000.0)
            self.assertEqual(h["allowance"], 6000.0)
            self.assertEqual(h["topups"], [{"t": t0 + 120.0, "d": 2000.0, "limit": 6000.0}])
            self.assertEqual([p["k"] for p in h["points"]],
                             ["use", "topup", "use", "live"])
            self.assertEqual([p["b"] for p in h["points"]],
                             [3880.0, 5880.0, 5870.0, 5870.0])
            self.assertEqual(h["base"]["b"], 3900.0)
            self.assertEqual(h["points"][1]["d"], 2000.0)
            self.assertEqual(h["points"][0]["b"], 3880.0)  # pre-top-up balance untouched

    def test_history_auth_errors_and_unlimited_series(self):
        with tempfile.TemporaryDirectory() as td:
            t_now = quota_history.parse_cn_time("2026-12-16 12:00:00")
            rows = [{"id": "a", "t": t_now - 7200, "c": 12.0, "m": "x"}]
            q = quota.QuotaTracker(
                Path(td) / "l.jsonl",
                fetcher=lambda _k: self._payload(12.0, limit=-1, cycle="2026-12-16 00:00:00"),
                now=lambda: t_now, history=self._StubHistory(rows))
            self.assertTrue(q.poll_once())
            snap = q.snapshot("24h")
            h = snap["history"]
            self.assertTrue(h["unlimited"])
            self.assertFalse(h["balance_available"])
            self.assertEqual(h["base"]["b"], 0.0)
            self.assertEqual(h["points"][-1]["b"], 12.0)  # cumulative used
            self.assertIsNone(snap["remaining"])
            self.assertIsNone(snap["eta_s"])

    def test_snapshot_without_samples(self):
        with tempfile.TemporaryDirectory() as td:
            q = quota.QuotaTracker(Path(td) / "q.jsonl",
                                   fetcher=lambda _k: self._payload(1.0),
                                   now=lambda: 5000.0)
            snap = q.snapshot("24h")
            self.assertFalse(snap["ok"])
            h = snap["history"]
            self.assertEqual(h["mode"], "ledger")
            self.assertEqual(h["points"], [])
            self.assertFalse(h["available"])
            self.assertIsNone(snap["limit"])
            self.assertIsNone(snap["remaining"])
            self.assertIsNone(snap["y_max"] if "y_max" in snap else h["y_max"])
            self.assertIsNone(snap["eta_s"])
            self.assertIsNone(snap["series_start"])
            self.assertEqual(snap["window_start"], 5000.0 - 86400)
            for value in snap["burn"].values():
                self.assertIsNone(value)
            q2 = quota.QuotaTracker(Path(td) / "q2.jsonl", fetcher=lambda _k: self._payload(1.0),
                                    now=lambda: 5000.0)
            with mock.patch.object(quota, "load_api_key", return_value=(None, "none")):
                self.assertFalse(q2.poll_once())
            self.assertEqual(q2.state["error_kind"], "no_key")

    def test_stale_ledger_not_shown_as_live_and_prefix_dashed(self):
        """A new device must anchor to the live meter, not a copied ledger."""
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "q.jsonl"
            cycle = "2026-12-16 00:00:00"
            t_now = quota_history.parse_cn_time("2026-12-25 13:09:00")
            stale = [
                {"t": t_now - 2 * 86400, "since": None, "credit": 3427.7,
                 "limit": 4000.0, "cycle": cycle, "delta": None},
                {"t": t_now - 2 * 86400 + 3600, "since": t_now - 2 * 86400,
                 "credit": 3427.7, "limit": 6000.0, "cycle": cycle, "delta": None},
                {"t": t_now - 3600, "since": t_now - 2 * 86400 + 3600,
                 "credit": 3655.0, "limit": 6000.0, "cycle": cycle, "delta": 227.3},
            ]
            path.write_text("".join(json.dumps(s) + "\n" for s in stale), encoding="utf-8")
            rows = [{"id": "r1", "t": t_now - 1800, "c": 10.0, "m": "m1"}]
            q = quota.QuotaTracker(
                path, fetcher=lambda _k: self._payload(4353.68, limit=6000, cycle=cycle),
                now=lambda: t_now, history=self._StubHistory(rows))
            self.assertTrue(q.poll_once())
            snap = q.snapshot("1h")
            h = snap["history"]
            self.assertEqual(snap["remaining"], 1646.32)
            self.assertTrue(h["stale_ledger_ignored"])
            self.assertEqual(h["backfill"]["credits"], 10.0)
            self.assertEqual(h["backfill"]["anchor"], 1646.32)
            self.assertTrue(h["base"]["derived"])
            # The stale 2345.0 balance is gone; only the live anchor and the
            # derived prefix (± its 10-credit history backfill) remain.
            self.assertLessEqual(max(p["b"] for p in h["points"]), 1646.32 + 10.0 + 1e-6)
            self.assertEqual([p["k"] for p in h["points"]], ["hist", "use", "live"])
            self.assertTrue(all(p["derived"] for p in h["points"] if p["k"] == "hist"))
            self.assertFalse(any(p["derived"] for p in h["points"] if p["k"] != "hist"))
            # Allowance-change note is still preserved from the ledger.
            self.assertEqual(h["topups"], [{"t": round(t_now - 2 * 86400 + 3600, 3),
                                            "d": 2000.0, "limit": 6000.0}])

    def test_unchanged_live_balance_anchors_persisted_ledger(self):
        """A startup poll confirming the same balance still anchors the curve."""
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "q.jsonl"
            cycle = "2026-12-16 00:00:00"
            t_now = quota_history.parse_cn_time("2026-12-25 13:09:00")
            path.write_text(json.dumps({"t": t_now - 3600, "since": None,
                                        "credit": 4353.68, "limit": 6000.0,
                                        "cycle": cycle, "delta": None}) + "\n",
                            encoding="utf-8")
            rows = [{"id": "r1", "t": t_now - 1800, "c": 10.0, "m": "m1"}]
            q = quota.QuotaTracker(
                path, fetcher=lambda _k: self._payload(4353.68, limit=6000, cycle=cycle),
                now=lambda: t_now, history=self._StubHistory(rows))
            self.assertTrue(q.poll_once())
            self.assertEqual(len(q.samples), 1)  # no redundant sample written
            h = q.snapshot("1h")["history"]
            self.assertTrue(h["balance_available"])
            self.assertTrue(h["stale_ledger_ignored"])
            self.assertEqual(h["backfill"]["anchor"], 1646.32)
            self.assertTrue(h["base"]["derived"])
            self.assertEqual([p["k"] for p in h["points"]], ["hist", "use", "live"])
            self.assertTrue(h["points"][0]["derived"])
            self.assertFalse(h["points"][-1]["derived"])

    def test_start_polls_live_before_serving(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "q.jsonl"
            cycle = "2026-12-16 00:00:00"
            t_now = quota_history.parse_cn_time("2026-12-25 13:09:00")
            path.write_text(json.dumps({"t": t_now - 3600, "since": None,
                                        "credit": 3655.0, "limit": 6000.0,
                                        "cycle": cycle, "delta": None}) + "\n",
                            encoding="utf-8")
            q = quota.QuotaTracker(
                path, fetcher=lambda _k: self._payload(4353.68, limit=6000, cycle=cycle),
                now=lambda: t_now + 0.0004)
            q.start()
            try:
                snap = q.snapshot("1h")
                self.assertTrue(snap["ok"])
                self.assertEqual(snap["remaining"], 1646.32)
                self.assertTrue(snap["history"]["stale_ledger_ignored"])
                self.assertTrue(q.ensure_live())
            finally:
                q.stop()

    def test_derived_fallback_points_marked(self):
        with tempfile.TemporaryDirectory() as td:
            t_now = quota_history.parse_cn_time("2026-12-16 12:00:00")
            rows = [{"id": "r1", "t": t_now - 600, "c": 12.0, "m": "m1"}]
            q = quota.QuotaTracker(
                Path(td) / "q.jsonl",
                fetcher=lambda _k: self._payload(12.0, limit=-1, cycle="2026-12-16 00:00:00"),
                now=lambda: t_now, history=self._StubHistory(rows))
            h = q.snapshot("1h")["history"]
            self.assertFalse(h["balance_available"])
            self.assertTrue(h["base"]["derived"])
            self.assertTrue(all(p["derived"] for p in h["points"]))


class TestQuotaHistory(unittest.TestCase):
    def test_normalize_cookie(self):
        c = quota_history.normalize_cookie(
            "Cookie: foo=1; session=abc==; session_2=def; tgw_l7_route=x\n")
        self.assertEqual(c, "session=abc==; session_2=def")
        with self.assertRaises(ValueError):
            quota_history.normalize_cookie("session=abc")
        with self.assertRaises(ValueError):
            quota_history.normalize_cookie("")
        with self.assertRaises(ValueError):
            quota_history.normalize_cookie(None)

    def test_parse_request_row(self):
        row = quota_history.parse_request_row({
            "requestId": "r-1", "credit": 2.5, "model": "m",
            "requestTime": "2026-12-16 10:00:00"})
        t0 = quota_history.parse_cn_time("2026-12-16 10:00:00")
        self.assertEqual(row["id"], f"r-1:{int(t0)}")
        self.assertEqual(row["r"], "r-1")
        self.assertEqual(row["t"], t0)
        self.assertEqual(row["c"], 2.5)
        self.assertEqual(row["m"], "m")
        self.assertEqual(row["cl"], "")
        self.assertEqual(row["in"], "")
        self.assertIsNone(quota_history.parse_request_row({"requestId": "", "credit": 1}))
        self.assertIsNone(quota_history.parse_request_row({"requestId": "x"}))
        zero = quota_history.parse_request_row({
            "requestId": "r-0", "credit": 0, "requestTime": "2026-12-16 10:00:01"})
        self.assertEqual(zero["c"], 0.0)

    @staticmethod
    def _raw(rid, when, credit, model="m"):
        return {"requestId": rid, "credit": credit, "model": model,
                "requestTime": when, "client": "WorkBuddy"}

    def test_sync_backfill_pagination_and_incremental(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            calls = []
            now = {"t": quota_history.parse_cn_time("2026-02-15 12:00:00")}

            def caller(cookie, body):
                calls.append(dict(body, _cookie=cookie))
                ymd = body["startTime"][:10]
                if body.get("pageToken") == "tok-2":
                    return 200, json.dumps({"code": 0, "data": {
                        "total": 1, "data": [self._raw("rC", "2026-01-10 10:00:00", 3.0)],
                        "nextPageToken": None}})
                if ymd == "2026-01-01":
                    return 200, json.dumps({"code": 0, "data": {
                        "total": 2,
                        "data": [self._raw("rA", "2026-01-05 10:00:00", 1.5),
                                 self._raw("rB", "2026-01-06 10:00:00", 0)],
                        "nextPageToken": "tok-2"}})
                return 200, json.dumps({"code": 0, "data": {
                    "total": 1, "data": [self._raw("rD", "2026-02-15 09:00:00", 2.25)],
                    "nextPageToken": None}})

            h = quota_history.UsageHistory(
                td / "hist.jsonl", td / "auth.json", caller=caller,
                chrome_importer=lambda: None, now=lambda: now["t"],
                earliest="2026-01-01", auto_import=False, overlap_s=3600)
            self.assertFalse(h.sync(full=True))
            self.assertEqual(h.meta["error_kind"], "auth")
            self.assertIn("登录态", h.meta["error"])
            h.save_auth("session=S1; session_2=S2", "manual")
            if os.name != "nt":
                self.assertEqual(oct((td / "auth.json").stat().st_mode & 0o777), "0o600")
            self.assertTrue(h.sync(full=True))
            # 2 chunks (Jan, Feb) + 1 extra page in Jan = 3 calls
            self.assertEqual(len(calls), 3)
            first = calls[0]
            self.assertEqual(first["version"], 2)
            self.assertEqual(first["timezone"], "Asia/Shanghai")
            self.assertEqual(first["pageSize"], 1000)
            self.assertEqual(first["startTime"], "2026-01-01 00:00:00")
            self.assertEqual(first["endTime"], "2026-01-31 23:59:59")
            self.assertEqual(first["_cookie"], "session=S1; session_2=S2")
            self.assertNotIn("pageToken", first)
            self.assertEqual(calls[1].get("pageToken"), "tok-2")
            self.assertEqual(calls[2]["startTime"], "2026-02-01 00:00:00")
            self.assertEqual(calls[2]["endTime"], "2026-02-15 12:00:00")
            self.assertEqual(len(h.rows), 4)
            by_req = {r["r"]: r for r in h.rows.values()}
            self.assertEqual(by_req["rC"]["c"], 3.0)
            self.assertEqual(by_req["rB"]["c"], 0.0)
            self.assertEqual(by_req["rA"]["cl"], "WorkBuddy")
            self.assertEqual(len((td / "hist.jsonl").read_text().splitlines()), 4)
            st = h.status()
            self.assertTrue(st["available"])
            self.assertTrue(st["ok"])
            self.assertEqual(st["row_count"], 4)
            self.assertIsNotNone(st["full_synced_at"])

            # reload from disk
            h2 = quota_history.UsageHistory(
                td / "hist.jsonl", td / "auth.json", caller=caller,
                chrome_importer=lambda: None, now=lambda: now["t"],
                earliest="2026-01-01", auto_import=False)
            self.assertEqual(len(h2.rows), 4)
            self.assertEqual(h2.status()["source"], "manual")

            # incremental: overlap window starts at now - overlap, dedupes, adds late row
            calls.clear()
            now["t"] += 120.0

            def caller2(cookie, body):
                calls.append(dict(body, _cookie=cookie))
                return 200, json.dumps({"code": 0, "data": {
                    "total": 2,
                    "data": [self._raw("rD", "2026-02-15 09:00:00", 2.25),
                             self._raw("rE", "2026-02-15 10:00:00", 0.5)],
                    "nextPageToken": None}})

            h2._caller = caller2
            self.assertTrue(h2.sync(full=False))
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["startTime"], "2026-02-14 12:00:00")
            self.assertEqual(len(h2.rows), 5)
            self.assertEqual(len((td / "hist.jsonl").read_text().splitlines()), 5)

    def test_sync_drops_settling_row_versions(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            now = {"t": quota_history.parse_cn_time("2026-02-15 12:00:00")}
            state = {"rows": [self._raw("rA", "2026-02-15 09:00:00", 10.0)]}

            def caller(cookie, body):
                return 200, json.dumps({"code": 0, "data": {
                    "total": len(state["rows"]), "data": state["rows"],
                    "nextPageToken": None}})

            h = quota_history.UsageHistory(
                td / "hist.jsonl", td / "auth.json", caller=caller,
                chrome_importer=lambda: None, now=lambda: now["t"],
                earliest="2026-02-01", auto_import=False, overlap_s=3600)
            h.save_auth("session=S1; session_2=S2", "manual")
            self.assertTrue(h.sync(full=True))
            self.assertEqual(len(h.rows), 1)
            old_id = "rA:" + str(int(quota_history.parse_cn_time("2026-02-15 09:00:00")))
            self.assertIn(old_id, h.rows)

            # backend settles the request: same requestId, credit grows, time moves
            now["t"] += 120.0
            state["rows"] = [
                self._raw("rA", "2026-02-15 09:01:00", 12.5),
                self._raw("rA", "2026-02-15 09:02:00", 1.0),  # distinct sub-request, same id
                self._raw("rB", "2026-02-15 09:30:00", 0.5),
            ]
            self.assertTrue(h.sync(full=False))
            self.assertEqual(len(h.rows), 3)
            self.assertNotIn(old_id, h.rows)
            self.assertAlmostEqual(sum(r["c"] for r in h.rows.values()), 14.0)
            lines = [l for l in (td / "hist.jsonl").read_text().splitlines() if l.strip()]
            self.assertEqual(len(lines), 3)
            h2 = quota_history.UsageHistory(
                td / "hist.jsonl", td / "auth.json", caller=caller,
                chrome_importer=lambda: None, now=lambda: now["t"],
                earliest="2026-02-01", auto_import=False)
            self.assertEqual(len(h2.rows), 3)

    def test_auth_refresh_from_chrome_and_persistent_failure(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            now = quota_history.parse_cn_time("2026-02-15 12:00:00")
            seen = []

            def caller(cookie, body):
                seen.append(cookie)
                if "OLD" in cookie:
                    return 401, '{"error":"invalid_token"}'
                return 200, json.dumps({"code": 0, "data": {
                    "total": 1, "data": [self._raw("r1", "2026-02-15 09:00:00", 1.0)],
                    "nextPageToken": None}})

            h = quota_history.UsageHistory(
                td / "hist.jsonl", td / "auth.json", caller=caller,
                chrome_importer=lambda: "session=NEW; session_2=NEW2",
                now=lambda: now, earliest="2026-02-01", auto_import=True)
            h.save_auth("session=OLD; session_2=OLD2", "manual")
            self.assertTrue(h.sync(full=True))
            self.assertEqual(seen[0], "session=OLD; session_2=OLD2")
            self.assertEqual(seen[1], "session=NEW; session_2=NEW2")
            self.assertEqual(h.status()["source"], "chrome")
            saved = json.loads((td / "auth.json").read_text())
            self.assertIn("session=NEW", saved["cookie"])

            # no chrome fallback: sync reports auth error and keeps rows
            def bad_caller(cookie, body):
                return 403, "forbidden"
            h2 = quota_history.UsageHistory(
                td / "hist.jsonl", td / "auth2.json", caller=bad_caller,
                chrome_importer=lambda: None, now=lambda: now,
                earliest="2026-02-01", auto_import=True)
            self.assertFalse(h2.sync(full=False))
            self.assertEqual(h2.meta["error_kind"], "auth")
            self.assertFalse(h2.status()["ok"])
            self.assertEqual(len(h2.rows), 1)

    def test_set_cookie_and_sync_validation(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            now = quota_history.parse_cn_time("2026-02-15 12:00:00")

            def caller(cookie, body):
                if "BAD" in cookie:
                    return 401, "{}"
                return 200, json.dumps({"code": 0, "data": {
                    "total": 0, "data": [], "nextPageToken": None}})

            h = quota_history.UsageHistory(
                td / "h.jsonl", td / "a.json", caller=caller,
                chrome_importer=lambda: None, now=lambda: now,
                earliest="2026-02-01", auto_import=False)
            with self.assertRaises(ValueError):
                h.set_cookie_and_sync("session=BAD; session_2=BAD2")
            self.assertFalse((td / "a.json").exists())
            with self.assertRaises(ValueError):
                h.validate_cookie("session-only")
            h.set_cookie_and_sync("session=OK; session_2=OK2")
            self.assertTrue((td / "a.json").exists())
            self.assertTrue(h.status()["ok"])
            with self.assertRaises(ValueError):
                h.import_chrome_and_sync()


class TestFrontendAssets(unittest.TestCase):
    def test_html_ids_unique_and_js_references_exist(self):
        html = (ROOT / "frontend/index.html").read_text()
        ids = re.findall(r'id="([^"]+)"', html)
        self.assertEqual(len(ids), len(set(ids)),
                         f"duplicate ids: {[i for i in set(ids) if ids.count(i) > 1]}")
        js = (ROOT / "frontend/app.js").read_text()
        refs = set(re.findall(r"\$\('([^']+)'\)", js))
        self.assertEqual(refs - set(ids), set(), "app.js references missing element ids")
        self.assertIn("__GUI_BUILD__", html)
        self.assertIn("loadUpstream(true)", html)
        self.assertIn("addRow()", html)
        self.assertIn("saveModels()", html)
        self.assertIn("addAllUpstream()", html)
        self.assertIn("首字", html)
        self.assertIn("setUsageTab", js)
        self.assertIn("renderAccountStats", js)
        self.assertIn("余额 (credits)", js)
        self.assertNotIn("本周期额度", js)
        self.assertNotIn("当前额度", js)
        self.assertIn("额度调整", js)
        self.assertIn("topup", js)
        self.assertIn('id="usagetabs"', html)
        self.assertIn('id="usagepanel-account"', html)
        self.assertIn('id="usagepanel-local"', html)
        self.assertIn("账户数据", html)
        self.assertIn("本地记录", html)

    def test_quota_card_is_first_and_wired(self):
        html = (ROOT / "frontend/index.html").read_text()
        js = (ROOT / "frontend/app.js").read_text()
        self.assertIn('id="quota"', html)
        self.assertLess(html.find('id="quota"'), html.find("接入信息"),
                        "quota card must be the first card on the page")
        for needle in ("/api/quota", "/api/quota/refresh", "/api/quota/history/sync",
                       "/api/quota/auth", "/api/quota/auth/import-chrome",
                       "setQuotaView", "drawQuotaChart", "loadQuota", "refreshQuota",
                       "syncQuotaHistory", "saveQuotaAuth", "importQuotaAuthChrome",
                       "setInterval(() => refreshMerged(false), 5000)",
                       "refreshMerged(true)", "pts[i].derived", "stroke-dasharray"):
            self.assertIn(needle, js)
        for word in ("账户额度", "余额", "单次扣减", "消耗速率", "本计费周期",
                     'value="30d"', "同步历史", "后台登录态", "qauthdlg"):
            self.assertIn(word, html)

    def test_model_table_poll_never_overwrites_unsaved_edits(self):
        html = (ROOT / "frontend/index.html").read_text()
        js = (ROOT / "frontend/app.js").read_text()
        self.assertNotIn("MODELS_DIRTY", js)
        self.assertNotIn("markModelsDirty", js)
        for needle in ("SAVED_MODELS", "isModelsDirty()", "models_rev", "instance_id",
                       "acceptBackendModels", "saveModels()",
                       "setInterval(() => loadConfig(false), 30000)",
                       "setInterval(() => loadUpstream(false), 20000)",
                       "if (forceModels || !isModelsDirty())",
                       "addEventListener('input', renderModelState)",
                       "QUOTA_SEQ", "STATS_SEQ", "MERGED_RUNNING"):
            self.assertIn(needle, js)
        for id_ in ("modelsyncbar", "modelsynctext", "modelstate"):
            self.assertIn('id="' + id_ + '"', html)

    def test_eta_tile_removed(self):
        js = (ROOT / "frontend/app.js").read_text()
        self.assertNotIn("预计耗尽", js)

    def test_free_quota_tile_shows_remaining_balance(self):
        js = (ROOT / "frontend/app.js").read_text()
        self.assertIn("Hy4 免费额度", js)
        self.assertIn("const left = 100 - used;", js)
        self.assertIn("'已用 ' + used.toFixed(0)", js)

    def test_merged_card_range_sync_and_log_controls(self):
        html = (ROOT / "frontend/index.html").read_text()
        js = (ROOT / "frontend/app.js").read_text()
        css = (ROOT / "frontend/style.css").read_text()
        self.assertIn("<h2>账户额度与用量日志</h2>", html)
        self.assertNotIn('id="usage"', html)
        for needle in ('id="qrange" onchange="onRangeChange()"', 'id="logcolfilter"',
                       'id="logcolmenu"', 'id="logscroll"', 'id="logprev"', 'id="lognext"'):
            self.assertIn(needle, html)
        for needle in ("function onRangeChange()", "function refreshMerged(force)",
                       "window_start", "LOG_PAGE_SIZE = 20", "toggleLogColMenu",
                       "onLogColsChange", "realHitRate",
                       "setInterval(() => refreshMerged(false), 5000)"):
            self.assertIn(needle, js)
        self.assertIn(".log-scroll { max-height: 360px", css)

    def test_balance_combo_tile_in_quota_card(self):
        html = (ROOT / "frontend/index.html").read_text()
        js = (ROOT / "frontend/app.js").read_text()
        css = (ROOT / "frontend/style.css").read_text()
        self.assertNotIn('id="balance"', html)
        self.assertIn("function comboBalanceTile(d)", js)
        self.assertIn("const tiles = [comboBalanceTile(d)];", js)
        self.assertIn("'当前余额'", js)
        self.assertIn("Hy4 免费额度", js)
        self.assertNotIn("function renderBalance()", js)
        self.assertIn(".combo-tile { grid-column: span 2; display: flex;", css)
        self.assertIn(".combo-half + .combo-half { border-left:", css)
        self.assertNotIn(".combo-row", css)

    def test_assets_do_not_reference_removed_cli_or_privacy(self):
        for name in ("index.html", "app.js"):
            text = (ROOT / "frontend" / name).read_text().lower()
            for stale in ("privacy", "cli --model", "cli_bin", "toggleprivacy"):
                self.assertNotIn(stale, text, f"{name} still references {stale}")


class TestRouteCookie(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_file = upstream._routes_file
        upstream._routes_file = Path(self._tmp.name) / "routes.json"
        upstream._routes_loaded = False
        upstream._route_jar.clear()

    def tearDown(self):
        upstream._route_jar.clear()
        upstream._routes_file = self._old_file
        upstream._routes_loaded = False
        self._tmp.cleanup()

    def test_parse_cookie_attributes(self):
        value, expires = upstream._parse_route_cookie(
            "tgw_l7_route=abc123; Max-Age=60; Path=/; Secure")
        self.assertEqual(value, "abc123")
        self.assertGreater(expires, __import__("time").time())
        value, _ = upstream._parse_route_cookie("other=1; Path=/")
        self.assertIsNone(value)

    def test_jar_is_scoped_by_account_and_session(self):
        header = "tgw_l7_route=routeA; Max-Age=120; Path=/; Secure"
        upstream.store_route_cookie("key-1", "sess-1", [header])
        self.assertEqual(upstream.resolve_route_cookie("key-1", "sess-1"),
                         ("routeA", "session"))
        # A new thread for the same account reuses the last known route.
        self.assertEqual(upstream.resolve_route_cookie("key-1", "sess-2"),
                         ("routeA", "account"))
        self.assertEqual(upstream.resolve_route_cookie("key-2", "sess-1"),
                         (None, "none"))
        upstream.store_route_cookie("key-1", "sess-1",
                                    ["tgw_l7_route=routeB; Max-Age=120; Path=/"])
        self.assertEqual(upstream.resolve_route_cookie("key-1", "sess-1"),
                         ("routeB", "session"))

    def test_expired_cookie_is_dropped(self):
        upstream.store_route_cookie("key-1", "sess-1",
                                    ["tgw_l7_route=old; Max-Age=0; Path=/"])
        self.assertIsNone(upstream.get_route_cookie("key-1", "sess-1"))

    def test_routes_persist_across_restart(self):
        upstream.store_route_cookie("key-1", "sess-1",
                                    ["tgw_l7_route=routeA; Max-Age=120; Path=/"])
        upstream._route_jar.clear()
        upstream._routes_loaded = False
        self.assertEqual(upstream.resolve_route_cookie("key-1", "sess-1"),
                         ("routeA", "session"))
        self.assertTrue(upstream._routes_path().exists())

    def test_persisted_expired_routes_are_ignored(self):
        upstream._routes_path().write_text(
            json.dumps({"deadbeef:sess": ["old", 1.0]}), encoding="utf-8")
        upstream._routes_loaded = False
        self.assertEqual(upstream.resolve_route_cookie("key-1", "sess"),
                         (None, "none"))


class TestPrefixAnnotation(unittest.TestCase):
    def setUp(self):
        upstream._last_sig.clear()

    def tearDown(self):
        upstream._last_sig.clear()

    def _payload(self, msgs, tools=None, system="sys"):
        return {"model": "m", "messages": [{"role": "system", "content": system}] + msgs,
                "tools": tools or [{"type": "function", "function": {"name": "t"}}]}

    def test_growth_is_reported_as_same(self):
        a = self._payload([{"role": "user", "content": "hi"}])
        self.assertEqual(upstream._prefix_annotation(a, "s1"), "new")
        b = self._payload([{"role": "user", "content": "hi"},
                           {"role": "assistant", "content": "yo"},
                           {"role": "user", "content": "next"}])
        self.assertEqual(upstream._prefix_annotation(b, "s1"), "same+2")

    def test_divergent_history_reports_index(self):
        a = self._payload([{"role": "user", "content": "hi"},
                           {"role": "assistant", "content": "yo"}])
        upstream._prefix_annotation(a, "s2")
        b = self._payload([{"role": "user", "content": "hi"},
                           {"role": "assistant", "content": "CHANGED"}])
        self.assertEqual(upstream._prefix_annotation(b, "s2"), "diff@2")

    def test_system_and_tools_changes_are_distinguished(self):
        a = self._payload([{"role": "user", "content": "hi"}])
        upstream._prefix_annotation(a, "s3")
        self.assertEqual(upstream._prefix_annotation(
            self._payload([{"role": "user", "content": "hi"}], system="other"), "s3"),
            "sys_changed")
        upstream._prefix_annotation(a, "s3")
        self.assertEqual(upstream._prefix_annotation(
            self._payload([{"role": "user", "content": "hi"}],
                          tools=[{"type": "function", "function": {"name": "t2"}}]), "s3"),
            "tools_changed tools_count=1->1 tools_added=t2 tools_removed=t msg_prefix=2")

    def test_tools_change_reports_names_only_diff(self):
        def tools(*names, secret="SECRET-SCHEMA-TEXT"):
            return [{"type": "function",
                     "function": {"name": n, "description": secret + " " + n}} for n in names]
        base = self._payload([{"role": "user", "content": "hi"}], tools=tools("a", "b"))
        upstream._prefix_annotation(base, "s6")
        # same names, one schema changed: only the name is reported, never the text
        changed = self._payload([{"role": "user", "content": "hi"}],
                                tools=tools("a", "b", secret="NEW-SECRET-TEXT")[:1]
                                + tools("b"))
        res = upstream._prefix_annotation(changed, "s6")
        self.assertEqual(res, "tools_changed tools_count=2->2 tools_modified=a msg_prefix=2")
        self.assertNotIn("SECRET", res)
        # reordered only
        upstream._prefix_annotation(base, "s7")
        self.assertEqual(
            upstream._prefix_annotation(
                self._payload([{"role": "user", "content": "hi"}], tools=tools("b", "a")), "s7"),
            "tools_changed tools_count=2->2 tools_reordered=2 msg_prefix=2")
        # tools changed AND history diverged: msg_prefix exposes the divergence
        upstream._prefix_annotation(base, "s8")
        res = upstream._prefix_annotation(
            self._payload([{"role": "user", "content": "different"}], tools=tools("a")), "s8")
        self.assertEqual(res, "tools_changed tools_count=2->1 tools_removed=b msg_prefix=1")

    def test_tools_change_caps_long_name_lists(self):
        def tools(k):
            return [{"type": "function", "function": {"name": f"tool_{i}_" + "x" * 60}}
                    for i in range(k)]
        upstream._prefix_annotation(self._payload([], tools=tools(1)), "s9")
        res = upstream._prefix_annotation(self._payload([], tools=tools(12)), "s9")
        self.assertIn("tools_added=", res)
        self.assertIn(",+3", res)
        self.assertLess(len(res), 400)

    def test_sessions_are_independent(self):
        a = self._payload([{"role": "user", "content": "hi"}])
        upstream._prefix_annotation(a, "s4")
        self.assertEqual(upstream._prefix_annotation(a, "s5"), "new")


class _FakeResp:
    def __init__(self, lines):
        self.lines = list(lines)

    def readline(self):
        return self.lines.pop(0) if self.lines else b""

    def close(self):
        pass


class _FakeConn:
    def close(self):
        pass


class TestStreamIntegrity(unittest.TestCase):
    def _stream(self, lines):
        obj = object.__new__(upstream.UpstreamStream)
        obj.resp = _FakeResp([line.encode() for line in lines])
        obj.conn = _FakeConn()
        return obj

    def test_truncated_stream_raises(self):
        chunk = json.dumps(chat_chunk({"content": "partial"}))
        stream = self._stream([f"data: {chunk}\n"])
        with self.assertRaises(upstream.UpstreamError) as ctx:
            list(stream)
        self.assertEqual(ctx.exception.code, "upstream_truncated")

    def test_done_terminated_stream_ok(self):
        chunk = json.dumps(chat_chunk({"content": "ok"}))
        stream = self._stream([f"data: {chunk}\n", "data: [DONE]\n"])
        items = list(stream)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["choices"][0]["delta"]["content"], "ok")

    def test_close_during_active_read_only_shuts_socket(self):
        """Client disconnect mid-read must not close resp under the reader thread."""
        class BlockingResp:
            def __init__(self):
                self.entered = threading.Event()
                self.release = threading.Event()
                self.closed = threading.Event()

            def readline(self):
                self.entered.set()
                self.release.wait(5)
                return b""

            def close(self):
                self.closed.set()

        class ShutdownSock:
            def __init__(self):
                self.shutdowns = []

            def shutdown(self, how):
                self.shutdowns.append(how)

        class RecConn:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        resp, sock, conn = BlockingResp(), ShutdownSock(), RecConn()
        stream = object.__new__(upstream.UpstreamStream)
        stream.resp = resp
        stream.conn = conn
        stream._sock = sock
        stream._state_lock = threading.Lock()
        stream._reading = False
        stream._closed = False
        result = {}

        def worker():
            try:
                list(stream)
            except BaseException as exc:  # upstream_truncated after shutdown
                result["error"] = exc

        t = threading.Thread(target=worker)
        t.start()
        self.assertTrue(resp.entered.wait(3))
        stream.close()
        self.assertEqual(sock.shutdowns, [socket.SHUT_RDWR])
        self.assertFalse(resp.closed.is_set())  # reader still owns resp
        resp.release.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertTrue(resp.closed.wait(2))
        self.assertTrue(conn.closed)
        self.assertIsNotNone(result.get("error"))
        self.assertNotIn("NoneType", str(result.get("error")))

    def test_close_before_read_closes_response_and_conn(self):
        resp, conn = _FakeResp([]), _FakeConn()
        closed = []
        resp.close = lambda: closed.append("resp")
        stream = self._stream([])
        stream.resp = resp
        stream.close()
        self.assertEqual(closed, ["resp"])
        self.assertIsNone(stream.resp)
        with self.assertRaises(upstream.UpstreamError):
            list(stream)

    def test_session_key_prefers_prompt_cache_key(self):
        key = server.Bridge._session_key({"prompt_cache_key": "pc-1",
                                          "user": "u"})
        self.assertEqual(key, "pc-1")

    def test_session_key_falls_back_to_codex_metadata(self):
        meta = {"x-codex-turn-metadata": json.dumps({"session_id": "sess-42"})}
        self.assertEqual(server.Bridge._session_key({"client_metadata": meta}),
                         "sess-42")
        self.assertEqual(server.Bridge._session_key({"user": "alice"}), "alice")
        self.assertEqual(server.Bridge._session_key({}), "default")

    def test_previous_response_id_is_rejected(self):
        status, body, _ = asyncio.run(server.Bridge.handle_responses(
            None, {"previous_response_id": "resp_1", "input": "hi"}))
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "unsupported_parameter")


@unittest.skipIf(os.name == "nt", "bootstrap.sh is POSIX-only; needs /bin/sh")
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
            rc, out = self._resolve(home, root, {"WORKBUDDY_PYTHON": str(override)})
            self.assertEqual(rc, 0)
            self.assertEqual(out, str(override))


class TestWorkBuddyDiscovery(unittest.TestCase):
    def test_product_json_candidates_non_empty(self):
        self.assertTrue(len(config.product_json_candidates()) > 0)

    def test_versioned_install_dir_prefers_newest_version(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "WorkBuddy"
            for ver in ("5.9.0", "5.13.2", "5.12.3"):
                p = root / "versions" / ver / "resources/app.asar.unpacked/cli/product.json"
                p.parent.mkdir(parents=True)
                p.write_text('{"models": []}')
            # Leftovers from an in-progress WorkBuddy update must be ignored.
            stale = root / "versions" / ".5.14.0.gc-deleting" / "resources/app.asar.unpacked/cli/product.json"
            stale.parent.mkdir(parents=True)
            stale.write_text('{"models": []}')
            flat = root / "resources/app.asar.unpacked/cli/product.json"
            flat.parent.mkdir(parents=True)
            flat.write_text('{"models": []}')
            found = [p for p in config.product_json_from_install_dir(root) if p.exists()]
            self.assertEqual(found[0], root / "versions/5.13.2/resources/app.asar.unpacked/cli/product.json")
            self.assertEqual(found[-1], flat)
            self.assertNotIn(stale, found)

    def test_no_on_disk_upstream_model_cache(self):
        for rel in ("backend/models.py", "backend/server.py", "backend/config.py"):
            src = (ROOT / rel).read_text()
            self.assertNotIn("account-models.json", src)

    def test_product_json_env_override(self):
        from backend import models
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "product.json"
            fake.write_text('{"models": []}')
            old = os.environ.get("WORKBUDDY_PRODUCT_JSON")
            os.environ["WORKBUDDY_PRODUCT_JSON"] = str(fake)
            try:
                self.assertEqual(models.product_config_path(), fake)
            finally:
                if old is None:
                    os.environ.pop("WORKBUDDY_PRODUCT_JSON", None)
                else:
                    os.environ["WORKBUDDY_PRODUCT_JSON"] = old


class TestAccountCatalogue(unittest.TestCase):
    PAYLOAD = {
        "code": 0,
        "data": {
            "models": [
                {"id": "auto", "name": "Auto", "supportsToolCall": True,
                 "supportsImages": True, "supportsReasoning": True,
                 "maxInputTokens": 256000, "maxOutputTokens": 32000},
                {"id": "hy4flash", "name": "Hy4 flash", "supportsToolCall": True,
                 "supportsImages": True, "supportsReasoning": True, "credits": "x0.03",
                 "maxInputTokens": 960000, "maxOutputTokens": 64000},
                {"id": "hy4flash-free", "name": "Hy4 flash", "supportsToolCall": True,
                 "supportsImages": True, "supportsReasoning": True, "credits": "x0.00",
                 "maxInputTokens": 960000, "maxOutputTokens": 64000},
                {"id": "legacy-model", "name": "Legacy", "supportsToolCall": True},
                {"id": "default-1.2", "name": "Claude-4.0-Sonnet", "supportsToolCall": True},
                {"id": "default", "name": "Default", "supportsToolCall": True},
                {"id": "deepseek-v3-2-volc", "name": "DeepSeek-V3.2", "supportsToolCall": True},
                {"id": "hunyuan-image-alpha", "name": "Hunyuan Image Alpha", "tags": ["text-to-image"]},
                {"id": "kling-video-v3", "name": "Kling-Video-V3", "tags": ["text-to-video"]},
                {"id": "no-tools", "name": "No Tools", "supportsToolCall": False},
            ],
            "agents": [
                {"name": "Explore", "models": ["lite"]},
                {"name": "cli", "models": ["auto", "hy4flash-free", "hy4flash", "legacy-model",
                                           "hunyuan-image-alpha", "ghost"]},
            ],
        },
    }

    def test_normalize_prefers_cli_agent_list(self):
        out = models._normalize_account_catalogue(self.PAYLOAD)
        self.assertEqual([m["id"] for m in out], ["auto", "hy4flash-free", "hy4flash", "legacy-model"])
        hy = [m for m in out if m["id"] == "hy4flash"][0]
        self.assertEqual(hy["real_model"], "hy4flash")
        self.assertEqual(hy["name"], "Hy4 flash")
        self.assertEqual(hy["context_window"], 960000)
        self.assertEqual(hy["max_output"], 64000)
        self.assertEqual(hy["capabilities"], ["tools", "chat", "vision", "reasoning"])

    def test_normalize_without_cli_agent_lists_chat_models_only(self):
        payload = {"data": {"models": self.PAYLOAD["data"]["models"], "agents": []}}
        ids = [m["id"] for m in models._normalize_account_catalogue(payload)]
        self.assertEqual(ids, ["auto", "hy4flash", "hy4flash-free", "legacy-model"])
        for bad in ("default", "default-1.2", "deepseek-v3-2-volc",
                    "hunyuan-image-alpha", "kling-video-v3", "no-tools"):
            self.assertNotIn(bad, ids)

    def test_normalize_bad_payload(self):
        self.assertEqual(models._normalize_account_catalogue({}), [])
        self.assertEqual(models._normalize_account_catalogue({"data": {"models": "x"}}), [])

    def test_catalogue_in_memory_ttl_and_fallback(self):
        models.reset_cache()
        calls = []

        def fetcher(key):
            calls.append(key)
            return models._normalize_account_catalogue(self.PAYLOAD)

        with mock.patch.object(models, "MODELS_SYNC_INTERVAL_S", 100.0), \
             mock.patch.object(models, "_product_json_models", lambda: []):
            cat = models.upstream_catalogue(api_key="k1", fetcher=fetcher, now=1000.0)
            self.assertEqual(cat["source"], "account")
            self.assertEqual(len(cat["models"]), 4)
            self.assertEqual(calls, ["k1"])
            # Fresh in-memory snapshot answers without calling upstream.
            cat2 = models.upstream_catalogue(api_key="k1", fetcher=lambda k: 1 / 0, now=1050.0)
            self.assertEqual(cat2["source"], "account")
            self.assertEqual(len(cat2["models"]), 4)
            self.assertEqual(calls, ["k1"])
            # refresh=1 bypasses the short in-memory TTL.
            cat3 = models.upstream_catalogue(api_key="k1", refresh=True, fetcher=fetcher, now=1060.0)
            self.assertEqual(cat3["source"], "account")
            self.assertEqual(len(calls), 2)
            # Stale snapshot + failed live call keeps the snapshot and reports error.
            cat4 = models.upstream_catalogue(api_key="k1", fetcher=lambda k: 1 / 0, now=2000.0)
            self.assertEqual(cat4["source"], "account-cache")
            self.assertEqual(len(cat4["models"]), 4)
            self.assertTrue(cat4["error"])
            # A different key never reuses another account's snapshot.
            cat5 = models.upstream_catalogue(api_key="k2", fetcher=lambda k: 1 / 0, now=2000.0)
            self.assertEqual(cat5["source"], "none")
            self.assertEqual(cat5["models"], [])
        models.reset_cache()

    def test_product_json_fallback_drops_legacy_and_claude_aliases(self):
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "product.json"
            fake.write_text(json.dumps({"models": [
                {"id": "default", "name": "Default", "supportsToolCall": True, "maxInputTokens": 200000},
                {"id": "default-1.1", "name": "Claude-3.7-Sonnet", "supportsToolCall": True},
                {"id": "default-1.2", "name": "Claude-4.0-Sonnet", "supportsToolCall": True},
                {"id": "deepseek-v3-1-lkeap", "name": "DeepSeek-V3-1", "supportsToolCall": True},
                {"id": "deepseek-v3-2-volc", "name": "DeepSeek-V3.2", "supportsToolCall": True},
                {"id": "kimi-k2-instruct-taiji", "name": "Kimi-K2", "supportsToolCall": True},
                {"id": "completion-gf", "name": "completion-gf", "supportsToolCall": True},
                {"id": "glm-5.3", "name": "GLM-5.3", "supportsToolCall": True,
                 "supportsImages": True, "maxInputTokens": 1000000},
                {"id": "hy4-preview", "name": "Hy4 preview", "supportsToolCall": True,
                 "supportsImages": True, "maxInputTokens": 1000000},
                {"id": "kling-v3-t2v", "name": "Kling-V3-T2V"},
            ]}), encoding="utf-8")
            old = os.environ.get("WORKBUDDY_PRODUCT_JSON")
            os.environ["WORKBUDDY_PRODUCT_JSON"] = str(fake)
            try:
                models.reset_cache()
                cat = models.upstream_catalogue(api_key="", fetcher=lambda k: [], now=1.0)
                self.assertEqual(cat["source"], "product.json")
                self.assertEqual([m["id"] for m in cat["models"]], ["glm-5.3", "hy4-preview"])
            finally:
                if old is None:
                    os.environ.pop("WORKBUDDY_PRODUCT_JSON", None)
                else:
                    os.environ["WORKBUDDY_PRODUCT_JSON"] = old


class TestConversationAffinity(unittest.TestCase):
    def test_conversation_id_stable_and_safe(self):
        a = upstream.conversation_id("sess-A")
        self.assertEqual(a, upstream.conversation_id("sess-A"))
        self.assertNotEqual(a, upstream.conversation_id("sess-B"))
        self.assertRegex(a, r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

    def test_open_stream_sends_conversation_headers(self):
        from backend import stats, translate
        captured = {}

        class FakeHeaders:
            def get_all(self, name, default=None):
                return []

        class FakeResp:
            status = 200
            headers = FakeHeaders()

            def getheader(self, name, default=""):
                return "text/event-stream"

            def readline(self):
                if not getattr(self, "_done", False):
                    self._done = True
                    return b"data: [DONE]\n"
                return b""

            def close(self):
                pass

        class FakeConn:
            def __init__(self, *a, **kw):
                pass

            def request(self, method, path, body=None, headers=None):
                captured.update(headers or {})

            def getresponse(self):
                return FakeResp()

            def close(self):
                pass

        with mock.patch.object(upstream.http.client, "HTTPSConnection", FakeConn), \
             mock.patch.object(upstream, "load_api_key", lambda: ("test-key", "test")):
            stream = upstream.open_stream(
                {"model": "hy4flash-free", "stream": True}, timeout=5,
                session_key="sess-A")
            self.assertEqual(list(stream), [])
        cid = upstream.conversation_id("sess-A")
        self.assertEqual(captured.get("X-Conversation-ID"), cid)
        self.assertEqual(captured.get("X-Session-ID"), cid)
        self.assertEqual(captured.get("Authorization"), "Bearer test-key")

    def test_billing_and_real_hit_rate_extracted(self):
        from backend import stats, translate
        raw = {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 990,
               "prompt_cache_miss_tokens": 10, "prompt_cache_write_tokens": 0,
               "original_credit": 0.02, "credit": 0}
        bill = translate.billing_from_upstream(raw)
        self.assertEqual(bill["original_credit"], 0.02)
        self.assertEqual(bill["cache_miss_tokens"], 10)
        rec = stats.RequestRecord("r2", "2026-12-23T00:00:00", "hy4flash-free",
                                  "hy4-flash-free", "high", "ok", 100)
        usage, _, _ = translate.usage_from_upstream(raw)
        stats.apply_upstream(rec, {"usage": usage, "billing": bill})
        with tempfile.TemporaryDirectory() as td:
            st = stats.Stats(Path(td) / "stats.json")
            st.add(rec)
            s = st.summary()
            self.assertEqual(s["total_original_credit"], 0.02)
            self.assertEqual(s["by_model"][0]["original_credit"], 0.02)
            self.assertEqual(s["by_model"][0]["cache_miss"], 10)
            self.assertEqual(s["recent"][0]["cache_hit_rate_pct"], 99.0)

    def test_free_quota_state_extracted_and_applied(self):
        from backend import stats, translate
        raw = {"prompt_tokens": 100, "prompt_cache_hit_tokens": 90,
               "quota": {"model": "hy4flash-free", "percent": 17,
                         "reset_at": "1798079084", "shared_models": ["hy4flashctrl"]}}
        q = translate.quota_from_upstream(raw)
        self.assertEqual(q["percent"], 17)
        self.assertEqual(translate.quota_from_upstream({}), None)
        rec = stats.RequestRecord("r", "2026-12-23T00:00:00", "hy4flash-free",
                                  "hy4-flash-free", "high", "ok", 100)
        usage, _, _ = translate.usage_from_upstream(raw)
        stats.apply_upstream(rec, {"free_quota": q, "usage": usage})
        self.assertEqual(rec.free_quota["percent"], 17)
        self.assertEqual(rec.usage["cache_read_input_tokens"], 90)


class TestLocalLoginState(unittest.TestCase):
    def test_aes_gcm_nist_vector(self):
        from backend import aesgcm
        key = bytes.fromhex("feffe9928665731c6d6a8f9467308308")
        iv = bytes.fromhex("cafebabefacedbaddecaf888")
        pt = bytes.fromhex(
            "d9313225f88406e5a55909c5aff5269a86a7a9531534f7da2e4c303d8a318a72"
            "1c3c0c95956809532fcf0e2449a6b525b16aedf5aa0de657ba637b39")
        aad = bytes.fromhex("feedfacedeadbeeffeedfacedeadbeefabaddad2")
        ct = bytes.fromhex(
            "42831ec2217774244b7221b784d0d49ce3aa212f2c02a4e035c17e2329aca12e"
            "21d514b25466931c7d8f6a5aac84aa051ba30b396a0aac973d58e091")
        tag = bytes.fromhex("5bc94fbc3221a5db94fae95ae7121a47")
        self.assertEqual(aesgcm.aes_gcm_decrypt(key, iv, ct, tag, aad), pt)
        c2, t2 = aesgcm.aes_gcm_encrypt(key, iv, pt, aad)
        self.assertEqual((c2, t2), (ct, tag))
        with self.assertRaises(ValueError):
            aesgcm.aes_gcm_decrypt(key, iv, ct, tag[:-1] + bytes([tag[-1] ^ 1]), aad)

    def test_v20_is_reported_as_app_bound(self):
        from backend import browser_cookies as bc
        with self.assertRaises(bc.AppBoundEncrypted):
            bc.decrypt_cookie_value("www.workbuddy.cn", b"v20" + b"\0" * 40)

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI os_crypt scheme")
    def test_windows_v10_gcm_cookie_decrypt(self):
        import hashlib
        from backend import aesgcm, browser_cookies as bc
        key = bytes(range(32))
        host = "www.workbuddy.cn"
        nonce = bytes(range(12))
        plain = hashlib.sha256(host.encode()).digest() + b"session-value-123"
        ct, tag = aesgcm.aes_gcm_encrypt(key, nonce, plain)
        self.assertEqual(bc.decrypt_cookie_value(host, b"v10" + nonce + ct + tag, key=key),
                         "session-value-123")
        with self.assertRaises(ValueError):
            bc.decrypt_cookie_value(host, b"v10" + nonce + ct + tag, key=bytes(32))

    def test_sniff_plain_value_store(self):
        import sqlite3
        from backend import browser_cookies as bc
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "Chrome" / "User Data"
            prof = base / "Default" / "Network"
            prof.mkdir(parents=True)
            db = prof / "Cookies"
            con = sqlite3.connect(db)
            con.execute("create table cookies (host_key text, name text, encrypted_value blob, value text)")
            con.execute("insert into cookies values ('www.workbuddy.cn','session','', 'S1')")
            con.execute("insert into cookies values ('www.workbuddy.cn','session_2','', 'S2')")
            con.execute("insert into cookies values ('.workbuddy.cn','other','', 'X')")
            con.commit()
            con.close()
            store = bc.Store("chrome", "Chrome", "chromium", db, base)
            with mock.patch.object(bc, "list_cookie_stores", return_value=[store]):
                cands, diags = bc.sniff()
            self.assertEqual(cands, [("chrome", "Chrome", "session=S1; session_2=S2",
                                      bc.chromium_ua("chrome"))])
            self.assertEqual(diags[0]["status"], "ok")

    def test_sniff_marks_store_without_session(self):
        import sqlite3
        from backend import browser_cookies as bc
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "Chrome" / "User Data"
            prof = base / "Default" / "Network"
            prof.mkdir(parents=True)
            db = prof / "Cookies"
            con = sqlite3.connect(db)
            con.execute("create table cookies (host_key text, name text, encrypted_value blob, value text)")
            con.execute("insert into cookies values ('.workbuddy.cn','session','', '')")
            con.commit()
            con.close()
            store = bc.Store("chrome", "Chrome", "chromium", db, base)
            with mock.patch.object(bc, "list_cookie_stores", return_value=[store]):
                cands, diags = bc.sniff()
            self.assertEqual(cands, [])
            self.assertEqual(diags[0]["status"], "no_session")

    def test_cdp_cookie_header_prefers_specific_domain_and_validity(self):
        from backend import browser_cookies as bc
        now = time.time()
        cookies = [
            {"domain": ".workbuddy.cn", "name": "session", "value": "GENERIC",
             "expires": now + 3600},
            {"domain": "www.workbuddy.cn", "name": "session", "value": "HOST",
             "expires": now + 3600},
            {"domain": "www.workbuddy.cn", "name": "session_2", "value": "TWO",
             "expires": now + 3600},
            {"domain": ".workbuddy.cn", "name": "session_2", "value": "OLD",
             "expires": 1},
            {"domain": "evil.com", "name": "session", "value": "X"},
        ]
        self.assertEqual(bc.header_from_cdp(cookies), "session=HOST; session_2=TWO")
        self.assertIsNone(bc.header_from_cdp([cookies[0]]))

    def test_devtools_endpoint_file_is_parsed(self):
        from backend import browser_cookies as bc
        with tempfile.TemporaryDirectory() as td:
            prof = Path(td)
            self.assertIsNone(bc._devtools_endpoint(prof))
            (prof / "DevToolsActivePort").write_text("51234\n/devtools/browser/abc\n",
                                                     encoding="utf-8")
            self.assertEqual(bc._devtools_endpoint(prof),
                             (51234, "/devtools/browser/abc"))

    def test_sniff_login_profile_prefers_devtools_session(self):
        from backend import browser_cookies as bc
        with mock.patch.object(bc, "login_profile_dir", return_value=Path("/tmp/lp")), \
                mock.patch.object(bc, "load_profile_ua", return_value="UA-SAVED"), \
                mock.patch.object(bc, "cdp_user_agent", return_value="UA-LIVE"), \
                mock.patch.object(bc, "save_profile_ua"), \
                mock.patch.object(bc, "cdp_profile_cookie",
                                  return_value="session=A; session_2=B"), \
                mock.patch.object(bc, "login_profile_store") as store:
            header, entry = bc.sniff_login_profile()
        self.assertEqual(header, "session=A; session_2=B")
        self.assertEqual(entry["status"], "ok")
        self.assertEqual(entry["ua"], "UA-LIVE")
        store.assert_not_called()

    def test_sniff_login_profile_falls_back_to_cookie_db(self):
        from backend import browser_cookies as bc
        fake = bc.Store("browser-login", "登录窗口", "chromium",
                        Path("/tmp/lp/Cookies"), Path("/tmp/lp"))
        with mock.patch.object(bc, "login_profile_dir", return_value=Path("/tmp/lp")), \
                mock.patch.object(bc, "cdp_profile_cookie", return_value=None), \
                mock.patch.object(bc, "login_profile_store", return_value=fake), \
                mock.patch.object(bc, "_probe_store",
                                  return_value=({"status": "ok", "ua": "U"},
                                                "session=A; session_2=B")):
            header, entry = bc.sniff_login_profile()
        self.assertEqual(header, "session=A; session_2=B")
        self.assertEqual(entry["status"], "ok")

    def test_sniff_login_profile_allow_db_false_never_touches_db(self):
        from backend import browser_cookies as bc
        with mock.patch.object(bc, "login_profile_dir", return_value=Path("/tmp/lp")), \
                mock.patch.object(bc, "cdp_profile_cookie", return_value=None), \
                mock.patch.object(bc, "load_profile_ua", return_value="UA-1"), \
                mock.patch.object(bc, "login_profile_store") as store, \
                mock.patch.object(bc, "_probe_store") as probe:
            header, entry = bc.sniff_login_profile(allow_db=False)
        self.assertIsNone(header)
        self.assertEqual(entry["status"], "no_session")
        self.assertEqual(entry["ua"], "UA-1")
        store.assert_not_called()
        probe.assert_not_called()

    def _usage_caller(self, ok_token="GOOD"):
        def caller(cookie, body):
            if ok_token not in cookie:
                return 401, "{}"
            return 200, json.dumps({"code": 0, "data": {
                "total": 0, "data": [], "nextPageToken": None}})
        return caller

    def test_auto_connect_picks_first_valid_candidate(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            now = quota_history.parse_cn_time("2026-12-23 12:00:00")
            cands = [("chrome", "Chrome", "session=STALE; session_2=STALE2", "UA-1"),
                     ("edge", "Edge", "session=GOOD; session_2=GOOD2", "UA-2")]
            diags = [{"source": "chrome", "label": "Chrome", "status": "ok", "detail": ""},
                     {"source": "edge", "label": "Edge", "status": "ok", "detail": ""}]
            h = quota_history.UsageHistory(
                td / "h.jsonl", td / "a.json", caller=self._usage_caller(),
                sniffer=lambda: (cands, diags), now=lambda: now,
                earliest="2026-12-01")
            res = h.auto_connect()
            self.assertTrue(res["ok"])
            self.assertEqual(res["source"], "edge")
            self.assertTrue(h.status()["has_auth"])
            self.assertEqual(h.status()["source"], "edge")
            self.assertTrue((td / "a.json").exists())

    def test_auto_connect_failure_reports_sources(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            now = quota_history.parse_cn_time("2026-12-23 12:00:00")
            diags = [{"source": "chrome", "label": "Chrome", "status": "app_bound",
                      "detail": "v20"}]
            h = quota_history.UsageHistory(
                td / "h.jsonl", td / "a.json", caller=self._usage_caller(),
                sniffer=lambda: ([], diags), now=lambda: now, earliest="2026-12-01")
            res = h.auto_connect()
            self.assertFalse(res["ok"])
            self.assertIn("Chrome", res["error"])
            self.assertEqual(res["sources"], diags)

    def test_browser_login_watcher_saves_session(self):
        from backend import browser_cookies as bc
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            now = quota_history.parse_cn_time("2026-12-23 12:00:00")
            polls = {"n": 0}

            allow_db_seen = []

            def fake_sniff(host=bc.HOST, allow_db=True):
                allow_db_seen.append(allow_db)
                polls["n"] += 1
                if polls["n"] < 2:
                    return None, {"status": "no_session"}
                return ("session=GOOD3; session_2=GOOD4",
                        {"status": "ok", "ua": "UA-LOGIN"})

            closed = {}
            h = quota_history.UsageHistory(
                td / "h.jsonl", td / "a.json", caller=self._usage_caller(),
                now=lambda: now, earliest="2026-12-01", login_timeout=15,
                browser_launcher=lambda url: {"pid": 4242, "browser": "Chrome",
                                              "profile_dir": str(td)})
            with mock.patch.object(bc, "sniff_login_profile", side_effect=fake_sniff), \
                    mock.patch.object(bc, "pid_alive", return_value=True), \
                    mock.patch.object(bc, "_cdp_reachable", return_value=True), \
                    mock.patch.object(bc, "close_browser", side_effect=lambda pid: closed.update(pid=pid)):
                st = h.start_browser_login()
                self.assertEqual(st["state"], "waiting")
                for _ in range(50):
                    time.sleep(0.2)
                    if h.login_state()["state"] != "waiting":
                        break
            self.assertTrue(allow_db_seen)
            self.assertTrue(all(v is False for v in allow_db_seen))
            self.assertEqual(h.login_state()["state"], "done")
            self.assertEqual(closed.get("pid"), 4242)
            self.assertTrue(h.status()["has_auth"])
            self.assertEqual(h.status()["source"], "browser")
            saved = json.loads((td / "a.json").read_text(encoding="utf-8"))
            self.assertEqual(saved.get("ua"), "UA-LOGIN")

    def test_browser_login_window_closed_without_session(self):
        from backend import browser_cookies as bc
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            now = quota_history.parse_cn_time("2026-12-23 12:00:00")
            h = quota_history.UsageHistory(
                td / "h.jsonl", td / "a.json", caller=self._usage_caller(),
                now=lambda: now, login_timeout=15,
                browser_launcher=lambda url: {"pid": 4243, "browser": "Chrome",
                                              "profile_dir": str(td)})
            with mock.patch.object(bc, "sniff_login_profile",
                                   return_value=(None, {"status": "no_session"})), \
                    mock.patch.object(bc, "pid_alive", return_value=False), \
                    mock.patch.object(bc, "_cdp_reachable", return_value=False), \
                    mock.patch.object(bc, "close_browser"):
                h.start_browser_login()
                for _ in range(50):
                    time.sleep(0.2)
                    if h.login_state()["state"] != "waiting":
                        break
            self.assertEqual(h.login_state()["state"], "failed")
            self.assertIn("登录窗口", h.login_state()["error"])

    def test_chromium_ua_matches_platform_and_browser(self):
        from backend import browser_cookies as bc
        with mock.patch.object(bc, "platform_token", return_value="Windows NT 10.0; Win64; x64"):
            self.assertEqual(
                bc.chromium_ua("chrome", "159.0.8154.108"),
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36")
            self.assertEqual(
                bc.chromium_ua("edge", "159.0.4402.72"),
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36 Edg/159.0.0.0")
        with mock.patch.object(bc, "platform_token", return_value="Macintosh; Intel Mac OS X 10_15_7"):
            self.assertEqual(
                bc.chromium_ua("chrome", "131"),
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

    def test_store_user_agent_from_local_state_and_saved_file(self):
        from backend import browser_cookies as bc
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "User Data"
            base.mkdir(parents=True)
            (base / "Local State").write_text(json.dumps(
                {"browser": {"shortcut_migration_version": "159.0.8154.108"}}),
                encoding="utf-8")
            db = base / "Default" / "Network" / "Cookies"
            store = bc.Store("edge", "Edge", "chromium", db, base)
            self.assertEqual(bc.store_user_agent(store), bc.chromium_ua("edge", "159"))
            login = bc.Store("browser-login", "登录窗口", "chromium", db, base)
            self.assertEqual(bc.store_user_agent(login), bc.chromium_ua("chrome", "159"))
            bc.save_profile_ua(base, "UA-PINNED")
            self.assertEqual(bc.store_user_agent(login), "UA-PINNED")

    def test_login_browser_pins_explicit_user_agent(self):
        from backend import browser_cookies as bc
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            seen = {}

            class FakeProc:
                pid = 777

            def fake_popen(args, **kwargs):
                seen["args"] = args
                return FakeProc()

            with mock.patch.object(bc, "find_browser",
                                   return_value=("Chrome", td / "chrome.exe")), \
                    mock.patch.object(bc, "login_profile_dir", return_value=td), \
                    mock.patch.object(bc, "_version_from_exe", return_value="159.0.8154.113"), \
                    mock.patch.object(bc, "subprocess") as sp:
                sp.DEVNULL = -3
                sp.Popen.side_effect = fake_popen
                info = bc.launch_login_browser("https://www.workbuddy.cn/profile/usage")
                ua = info["ua"]
                self.assertIn("Chrome/159.0.0.0", ua)
                self.assertTrue(ua.startswith("Mozilla/5.0 ("))
                self.assertIn(f"--user-agent={ua}", seen["args"])
                self.assertIn("--remote-debugging-port=0", seen["args"])
                self.assertEqual(bc.load_profile_ua(td), ua)
                self.assertIn(777, bc._PROCS)
                bc._PROCS.pop(777, None)

    def test_probe_and_save_use_candidate_user_agent(self):
        from backend import browser_cookies as bc
        calls = []

        def fake_caller(cookie, body, ua=None, timeout=30.0):
            calls.append((cookie, ua))
            if ua != "UA-GOOD":
                return 401, '{"error":"invalid_token"}'
            return 200, json.dumps({"code": 0, "data": {
                "total": 0, "data": [], "nextPageToken": None}})

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            now = quota_history.parse_cn_time("2026-12-23 12:00:00")
            cands = [("chrome", "Chrome", "session=BAD; session_2=BAD2", "UA-BAD"),
                     ("edge", "Edge", "session=GOOD; session_2=GOOD2", "UA-GOOD")]
            with mock.patch.object(quota_history, "default_caller", fake_caller):
                h = quota_history.UsageHistory(
                    td / "h.jsonl", td / "a.json", sniffer=lambda: (cands, []),
                    now=lambda: now, earliest="2026-12-01")
                res = h.auto_connect()
            self.assertTrue(res["ok"])
            self.assertEqual(res["source"], "edge")
            self.assertIn(("session=BAD; session_2=BAD2", "UA-BAD"), calls)
            self.assertTrue(all(ua == "UA-GOOD" for _, ua in calls[1:]))
            saved = json.loads((td / "a.json").read_text(encoding="utf-8"))
            self.assertEqual(saved.get("ua"), "UA-GOOD")

    def test_parse_request_row_keeps_all_account_fields(self):
        row = quota_history.parse_request_row({
            "requestId": "abc", "credit": 1.5, "model": "deepseek-v4.1-flash",
            "requestTime": "2026-12-23 15:03:59", "client": "WorkBuddy",
            "appType": "codebuddy", "agentPurpose": "chat",
            "input": "line1\n  line2  ", "inputTrunc": "line1 line2"})
        self.assertEqual(row["r"], "abc")
        self.assertEqual(row["id"], f"abc:{int(quota_history.parse_cn_time('2026-12-23 15:03:59'))}")
        self.assertEqual(row["cl"], "WorkBuddy")
        self.assertEqual(row["ap"], "codebuddy")
        self.assertEqual(row["pu"], "chat")
        self.assertEqual(row["in"], "line1 line2")

    def test_fetch_window_keeps_distinct_rows_sharing_request_id(self):
        # The backend reuses one requestId for separate sub-requests; only the
        # exact same requestId + timestamp (page-boundary repeat) is a duplicate.
        payload = [
            {"requestId": "same", "credit": 10.3, "model": "m", "requestTime": "2026-12-22 16:02:59"},
            {"requestId": "same", "credit": 81.58, "model": "m", "requestTime": "2026-12-22 15:59:59"},
            {"requestId": "same", "credit": 10.3, "model": "m", "requestTime": "2026-12-22 16:02:59"},
        ]

        def caller(cookie, body):
            return 200, json.dumps({"code": 0, "data": {
                "total": len(payload), "data": payload, "nextPageToken": None}})

        rows = quota_history.fetch_window(
            "session=S; session_2=S2",
            quota_history.cn_datetime(quota_history.parse_cn_time("2026-12-22 00:00:00")),
            quota_history.cn_datetime(quota_history.parse_cn_time("2026-12-22 23:59:59")),
            caller=caller)
        self.assertEqual(len(rows), 2)
        self.assertAlmostEqual(sum(r["c"] for r in rows), 91.88, places=2)

    def test_merge_updates_revised_rows_without_duplicating(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            h = quota_history.UsageHistory(td / "h.jsonl", td / "a.json",
                                           auto_import=False, now=lambda: 100.0)
            raw = {"requestId": "r1", "credit": 1.0, "model": "m",
                   "requestTime": "2026-12-23 10:00:00", "client": "WorkBuddy"}
            self.assertEqual(h._merge([quota_history.parse_request_row(raw)]), 1)
            raw2 = dict(raw, credit=2.5, input="hello")
            self.assertEqual(h._merge([quota_history.parse_request_row(raw2)]), 0)
            self.assertEqual(len(h.rows), 1)
            row = next(iter(h.rows.values()))
            self.assertEqual(row["c"], 2.5)
            self.assertEqual(row["in"], "hello")
            h2 = quota_history.UsageHistory(td / "h.jsonl", td / "a.json", auto_import=False)
            self.assertEqual(len(h2.rows), 1)
            self.assertEqual(next(iter(h2.rows.values()))["c"], 2.5)

    def test_legacy_rows_migrate_to_composite_key(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            t0 = quota_history.parse_cn_time("2026-12-23 10:00:00")
            (td / "h.jsonl").write_text(json.dumps(
                {"id": "r1", "t": t0, "c": 1.0, "m": "m"}) + "\n", encoding="utf-8")
            h = quota_history.UsageHistory(td / "h.jsonl", td / "a.json", auto_import=False)
            self.assertIn(f"r1:{int(t0)}", h.rows)
            row = h.rows[f"r1:{int(t0)}"]
            self.assertEqual(row["r"], "r1")
            self.assertEqual(row["cl"], "")

    def test_account_stats_aggregates_window(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            h = quota_history.UsageHistory(td / "h.jsonl", td / "a.json", auto_import=False)
            rows = [
                {"requestId": "a1", "credit": 10.0, "model": "deepseek-v4.1-flash",
                 "requestTime": "2026-12-23 09:00:00", "client": "WorkBuddy", "input": "hi"},
                {"requestId": "a2", "credit": 0.0, "model": "hy4-flash-free",
                 "requestTime": "2026-12-23 10:00:00", "client": "WorkBuddy"},
                {"requestId": "a3", "credit": 30.0, "model": "deepseek-v4.1-flash",
                 "requestTime": "2026-12-23 11:00:00", "client": "CodeBuddy"},
                {"requestId": "a4", "credit": 5.0, "model": "deepseek-v4.1-flash",
                 "requestTime": "2026-12-22 11:00:00", "client": "WorkBuddy"},
            ]
            h._merge([quota_history.parse_request_row(r) for r in rows])
            from_ts = quota_history.parse_cn_time("2026-12-23 00:00:00")
            to_ts = quota_history.parse_cn_time("2026-12-23 23:59:59")
            st = h.account_stats(from_ts, to_ts)
            self.assertEqual(st["source"], "account")
            self.assertEqual(st["total_requests"], 3)
            self.assertAlmostEqual(st["total_credits"], 40.0)
            self.assertAlmostEqual(st["avg_credit"], 13.3333, places=3)
            self.assertAlmostEqual(st["max_credit"], 30.0)
            self.assertEqual(st["max_credit_model"], "deepseek-v4.1-flash")
            self.assertEqual(st["model_count"], 2)
            self.assertEqual(st["by_model"][0]["model"], "deepseek-v4.1-flash")
            self.assertEqual(st["by_model"][0]["requests"], 2)
            self.assertAlmostEqual(st["by_model"][0]["credits"], 40.0)
            self.assertAlmostEqual(st["by_model"][0]["share_pct"], 100.0)
            self.assertEqual({c["client"] for c in st["by_client"]}, {"WorkBuddy", "CodeBuddy"})
            self.assertEqual(len(st["recent"]), 3)
            self.assertEqual(st["recent"][0]["input"], "hi")
            self.assertEqual(st["recent"][0]["request_id"], "a1")

    def test_kick_and_settle_pull_rows_immediately(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            calls = {"n": 0}
            t0 = quota_history.parse_cn_time("2026-12-23 12:00:00")

            def caller(cookie, body):
                calls["n"] += 1
                return 200, json.dumps({"code": 0, "data": {
                    "total": 0, "data": [], "nextPageToken": None}})

            h = quota_history.UsageHistory(
                td / "h.jsonl", td / "a.json", caller=caller,
                auto_import=False, earliest="2026-12-01",
                sync_interval=60.0, kick_gap_s=0.05, settle_interval_s=0.05,
                settle_window_s=0.6)
            h.save_auth("session=S; session_2=S2", "manual")
            h.set_tail_probe(lambda: 5.0)  # live balance ahead of ledger
            h.start()
            try:
                for _ in range(40):
                    if calls["n"] >= 1:
                        break
                    time.sleep(0.05)
                self.assertGreaterEqual(calls["n"], 1)
                before = calls["n"]
                h.kick()
                for _ in range(40):
                    if calls["n"] > before:
                        break
                    time.sleep(0.05)
                self.assertGreater(calls["n"], before)
                # while unsettled, keep re-checking without new kicks
                mid = calls["n"]
                for _ in range(40):
                    if calls["n"] > mid:
                        break
                    time.sleep(0.05)
                self.assertGreater(calls["n"], mid)
            finally:
                h.stop()
                h._thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestFreeQuotaTracker(unittest.TestCase):
    def test_record_persists_and_reloads(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "free-quota.json"
            now = [1000.0]
            t = free_quota.FreeQuotaTracker(path=path, prober=lambda: None,
                                            now=lambda: now[0])
            self.assertIsNone(t.current())
            q = {"model": "hy4flash-free", "percent": 68, "reset_at": "1798079084",
                 "shared_models": ["a", "b"]}
            self.assertTrue(t.record(q, "request"))
            self.assertEqual(t.current(), q)
            self.assertEqual(t.meta()["source"], "request")
            self.assertEqual(t.meta()["age_s"], 0.0)
            now[0] += 5
            t2 = free_quota.FreeQuotaTracker(path=path, prober=lambda: None,
                                             now=lambda: now[0])
            self.assertEqual(t2.current(), q)
            self.assertEqual(t2.meta()["source"], "request")
            self.assertEqual(t2.meta()["age_s"], 5.0)
            self.assertFalse(t2.record(q, "request"), "unchanged sample is not logged")

    def test_probe_refreshes_and_waits_for_reset(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "free-quota.json"
            now = [1000.0]
            calls = []

            def prober():
                calls.append(now[0])
                return {"model": "hy4flash-free", "percent": 12, "reset_at": "2000"}

            t = free_quota.FreeQuotaTracker(path=path, probe_interval=600, ttl=120,
                                            min_gap=30, prober=prober, now=lambda: now[0])
            self.assertTrue(t.refresh_now())
            self.assertEqual(calls, [1000.0])
            self.assertEqual(t.current()["percent"], 12)
            self.assertEqual(t.meta()["source"], "probe")
            # Inside the same quota window: never queue another probe (probes
            # would pollute the account request history).
            t.maybe_refresh()
            self.assertFalse(t._force_due)
            now[0] = 1999.0
            t.maybe_refresh()
            self.assertFalse(t._force_due)
            # Background thread sleeps until just after reset_at.
            self.assertAlmostEqual(t._next_delay(), 6.0, delta=0.01)
            # Window rolled over: queue one probe.
            now[0] = 2006.0
            t.maybe_refresh()
            self.assertTrue(t._force_due)
            self.assertEqual(t._next_delay(), 0.0)

    def test_probe_falls_back_to_ttl_without_reset_at(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "free-quota.json"
            now = [1000.0]

            def prober():
                return {"model": "hy4flash-free", "percent": 40}

            t = free_quota.FreeQuotaTracker(path=path, probe_interval=600, ttl=120,
                                            min_gap=30, prober=prober, now=lambda: now[0])
            self.assertTrue(t.refresh_now())
            t.maybe_refresh()
            self.assertFalse(t._force_due)
            now[0] += 121
            t.maybe_refresh()
            self.assertTrue(t._force_due)

    def test_probe_failure_keeps_last_sample_and_backs_off(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "free-quota.json"
            now = [1000.0]

            def bad():
                raise RuntimeError("boom")

            t = free_quota.FreeQuotaTracker(path=path, probe_interval=600, ttl=120,
                                            min_gap=30, prober=bad, now=lambda: now[0])
            t.record({"model": "hy4flash-free", "percent": 50}, "request")
            self.assertFalse(t.refresh_now())
            self.assertEqual(t.current()["percent"], 50)
            self.assertIn("boom", t.meta()["error"])
            self.assertGreater(t._next_delay(), 0.0)

    def test_disabled_tracker_never_probes(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "free-quota.json"
            calls = []
            t = free_quota.FreeQuotaTracker(path=path, enabled=False,
                                            prober=lambda: calls.append(1) or {})
            self.assertFalse(t.refresh_now())
            t.kick()
            t.maybe_refresh()
            self.assertFalse(t._force_due)
            self.assertEqual(calls, [])


class TestLiveModelSync(unittest.TestCase):
    def tearDown(self):
        models.reset_cache()

    def test_refresh_picks_up_newly_enabled_upstream_model(self):
        models.reset_cache()
        first = [{"id": "deepseek-v4.1-flash", "name": "DS"}]
        second = first + [{"id": "kimi-k3.2-flash", "name": "Kimi-K3.2-Flash"}]
        state = {"cur": first}

        def fetcher(key):
            return state["cur"]

        with mock.patch.object(models, "MODELS_SYNC_INTERVAL_S", 0.0):
            cat1 = models.upstream_catalogue(api_key="k", fetcher=fetcher)
            self.assertEqual([m["id"] for m in cat1["models"]], ["deepseek-v4.1-flash"])
            state["cur"] = second
            cat2 = models.upstream_catalogue(api_key="k", refresh=True, fetcher=fetcher)
            self.assertEqual([m["id"] for m in cat2["models"]],
                             ["deepseek-v4.1-flash", "kimi-k3.2-flash"])

    def test_no_local_model_cache_file_written(self):
        with tempfile.TemporaryDirectory() as td:
            models.reset_cache()
            with mock.patch.object(models, "_product_json_models", lambda: []):
                cat = models.upstream_catalogue(api_key="k", fetcher=lambda k: [{"id": "glm-5.3"}])
            self.assertEqual(cat["models"][0]["id"], "glm-5.3")
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_user_exposed_models_persist_and_survive_catalogue_refresh(self):
        import asyncio
        import types
        from backend import server

        cat = {"models": [{"id": "auto", "real_model": "auto"},
                          {"id": "kimi-k3.2-flash", "real_model": "kimi-k3.2-flash"}],
               "source": "account", "fetched_at": 1.0, "error": None}
        with tempfile.TemporaryDirectory() as td:
            mf = Path(td) / "models.json"
            with mock.patch.object(server, "upstream_catalogue", return_value=cat), \
                 mock.patch.object(server, "write_registry"), \
                 mock.patch.object(server, "Stats"), \
                 mock.patch.object(server.quota_history, "UsageHistory"), \
                 mock.patch.object(server.quota, "QuotaTracker"), \
                 mock.patch.object(server.free_quota, "FreeQuotaTracker"):
                b = server.Bridge(types.SimpleNamespace(port=15723, models_file=str(mf)))
                try:
                    # First run seeds models.json from the live catalogue.
                    self.assertTrue(mf.exists())
                    # User curates a smaller exposed list and saves it.
                    custom = [{"name": "Kimi", "id": "kimi-alias",
                               "real_model": "kimi-k3.2-flash",
                               "context_window": 1000000}]
                    st, body, _ = asyncio.run(b.route("POST", "/api/models", {"models": custom}, {}))
                    self.assertEqual(st, 200)
                    self.assertTrue(body["ok"])
                    self.assertEqual(b.resolve_model("kimi-alias"), "kimi-k3.2-flash")
                    # Upstream refresh adds a new model: dropdown sees it, exposed list does not change.
                    cat2 = {"models": cat["models"] + [{"id": "glm-new"}], "source": "account",
                            "fetched_at": 2.0, "error": None}
                    with mock.patch.object(server, "upstream_catalogue", return_value=cat2):
                        b.refresh_upstream(force=True)
                    self.assertEqual([m["id"] for m in b.upstream_models],
                                     ["auto", "kimi-k3.2-flash", "glm-new"])
                    self.assertEqual([m["id"] for m in b.models], ["kimi-alias"])
                    # /v1/models reflects the saved user list.
                    st, body, _ = asyncio.run(b.route("GET", "/v1/models", {}, {}))
                    self.assertEqual([m["id"] for m in body["data"]], ["kimi-alias"])
                    # Reload from disk keeps the user's list.
                    self.assertEqual([m["id"] for m in models.load_models(mf)], ["kimi-alias"])
                finally:
                    b.stop_catalogue_loop()

    def test_model_conflict_and_external_disk_reload(self):
        import asyncio
        import types
        from backend import server

        cat = {"models": [{"id": "auto"}, {"id": "m2"}], "source": "account",
               "fetched_at": 1.0, "error": None}
        with tempfile.TemporaryDirectory() as td:
            mf = Path(td) / "models.json"
            with mock.patch.object(server, "upstream_catalogue", return_value=cat), \
                 mock.patch.object(server, "write_registry"), \
                 mock.patch.object(server, "Stats"), \
                 mock.patch.object(server.quota_history, "UsageHistory"), \
                 mock.patch.object(server.quota, "QuotaTracker"), \
                 mock.patch.object(server.free_quota, "FreeQuotaTracker"):
                b = server.Bridge(types.SimpleNamespace(port=15723, models_file=str(mf)))
                try:
                    st, cfg, _ = asyncio.run(b.route("GET", "/api/config", {}, {}))
                    self.assertEqual(st, 200)
                    inst, rev = cfg["instance_id"], cfg["models_rev"]
                    # Matching rev saves fine and bumps rev.
                    st, body, _ = asyncio.run(b.route("POST", "/api/models", {
                        "models": [{"id": "a", "name": "A"}],
                        "base_rev": rev, "instance_id": inst}, {}))
                    self.assertEqual(st, 200)
                    self.assertGreater(body["models_rev"], rev)
                    new_rev = body["models_rev"]
                    # Stale rev is rejected with 409 and current state.
                    st, body, _ = asyncio.run(b.route("POST", "/api/models", {
                        "models": [{"id": "stale"}], "base_rev": rev, "instance_id": inst}, {}))
                    self.assertEqual(st, 409)
                    self.assertTrue(body["conflict"])
                    self.assertEqual([m["id"] for m in b.models], ["a"])
                    # Different instance_id (restart) is rejected.
                    st, _, _ = asyncio.run(b.route("POST", "/api/models", {
                        "models": [{"id": "dead"}], "base_rev": new_rev,
                        "instance_id": "other-instance"}, {}))
                    self.assertEqual(st, 409)
                    # External edit to models.json on disk is picked up via sync.
                    models.save_models([{"id": "external"}, {"id": "m2"}], mf)
                    stt = mf.stat()
                    os.utime(mf, ns=(stt.st_atime_ns, stt.st_mtime_ns + 5_000_000_000))
                    st, cfg2, _ = asyncio.run(b.route("GET", "/api/config", {}, {}))
                    self.assertEqual([m["id"] for m in cfg2["models"]], ["external", "m2"])
                    st, v1, _ = asyncio.run(b.route("GET", "/v1/models", {}, {}))
                    self.assertEqual([m["id"] for m in v1["data"]], ["external", "m2"])
                finally:
                    b.stop_catalogue_loop()


class TestApiKeyPreAuth(unittest.TestCase):
    def _bridge(self, td, cat, mf=None):
        import types
        from backend import server
        mf = Path(mf or (Path(td) / "models.json"))
        patchers = [
            mock.patch.object(server, "upstream_catalogue", return_value=cat),
            mock.patch.object(server, "write_registry"),
            mock.patch.object(server, "Stats"),
            mock.patch.object(server.quota_history, "UsageHistory"),
            mock.patch.object(server.quota, "QuotaTracker"),
            mock.patch.object(server.free_quota, "FreeQuotaTracker"),
        ]
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(patchers)])
        b = server.Bridge(types.SimpleNamespace(port=15799, models_file=str(mf)))
        self.addCleanup(b.stop_catalogue_loop)
        return b

    def test_product_json_fallback_is_not_persisted_as_exposed_models(self):
        from backend.config import DEFAULT_MODELS
        cat = {"models": [{"id": "glm-5.0"}, {"id": "deepseek-v4-pro"}],
               "source": "product.json", "fetched_at": 1.0, "error": "no API key"}
        with tempfile.TemporaryDirectory() as td:
            mf = Path(td) / "models.json"
            b = self._bridge(td, cat, mf)
            self.assertFalse(mf.exists())
            self.assertTrue(b._models_provisional)
            self.assertEqual(b.models, DEFAULT_MODELS)

    def test_bad_key_401_and_network_error_never_overwrite_saved_key(self):
        import asyncio
        import urllib.error
        from backend import server
        from backend import credentials
        cat = {"models": [], "source": "product.json", "fetched_at": 1.0, "error": "no API key"}
        with tempfile.TemporaryDirectory() as td:
            key_file = Path(td) / "api-key.txt"
            b = self._bridge(td, cat, Path(td) / "models.json")
            with mock.patch.object(credentials, "KEY_FILE", key_file), \
                    mock.patch.object(server.models_mod, "verify_api_key",
                                      return_value=[{"id": "m1", "name": "m1"}]), \
                    mock.patch.object(server.models_mod, "cache_account_models"):
                st, body, _ = asyncio.run(b.route("POST", "/api/key", {"key": "good-key-1"}, {}))
                self.assertEqual(st, 200)
                self.assertTrue(body.get("verified"))

                with mock.patch.object(server.models_mod, "verify_api_key",
                                       side_effect=urllib.error.HTTPError("u", 401, "no", {}, None)):
                    st, body, _ = asyncio.run(b.route("POST", "/api/key", {"key": "bad-key"}, {}))
                self.assertEqual(st, 401)
                self.assertEqual(body["error"]["code"], "invalid_api_key")
                self.assertEqual(key_file.read_text(encoding="utf-8").strip(), "good-key-1")

                with mock.patch.object(server.models_mod, "verify_api_key",
                                       side_effect=TimeoutError("timed out")):
                    st, body, _ = asyncio.run(b.route("POST", "/api/key", {"key": "slow-key"}, {}))
                self.assertEqual(st, 502)
                self.assertEqual(body["error"]["code"], "key_verify_failed")
                self.assertEqual(key_file.read_text(encoding="utf-8").strip(), "good-key-1")

    def test_verified_key_upgrades_only_provisional_models(self):
        import asyncio
        from backend import server, credentials
        fallback = {"models": [{"id": "glm-5.0"}], "source": "product.json",
                    "fetched_at": 1.0, "error": "no API key"}
        acct = [{"id": f"m{i}", "name": f"M{i}"} for i in range(5)]
        with tempfile.TemporaryDirectory() as td:
            key_file = Path(td) / "api-key.txt"
            mf = Path(td) / "models.json"
            b = self._bridge(td, fallback, mf)
            with mock.patch.object(credentials, "KEY_FILE", key_file), \
                    mock.patch.object(server.models_mod, "verify_api_key", return_value=acct), \
                    mock.patch.object(server.models_mod, "cache_account_models"):
                st, body, _ = asyncio.run(b.route("POST", "/api/key", {"key": "good-key"}, {}))
                self.assertEqual(st, 200)
                self.assertTrue(body["models_synced"])
                self.assertEqual([m["id"] for m in b.models], [f"m{i}" for i in range(5)])
                self.assertFalse(b._models_provisional)

                # User curates their own list: a later key rotation must not clobber it.
                custom = [{"id": "mine", "name": "Mine", "real_model": "m1"}]
                st, _, _ = asyncio.run(b.route("POST", "/api/models", {"models": custom}, {}))
                self.assertEqual(st, 200)
                st, body, _ = asyncio.run(b.route("POST", "/api/key", {"key": "good-key-2"}, {}))
                self.assertEqual(st, 200)
                self.assertFalse(body["models_synced"])
                self.assertEqual([m["id"] for m in b.models], ["mine"])


class TestLoginProcessAndSniffFixes(unittest.TestCase):
    def test_safe_storage_service_per_browser(self):
        from backend import browser_cookies as bc
        db = Path("/tmp/Cookies")
        cases = [("chrome", "Chrome Safe Storage"), ("edge", "Microsoft Edge Safe Storage"),
                 ("brave", "Brave Safe Storage"), ("workbuddy-app", "WorkBuddy Safe Storage")]
        for src, expected in cases:
            s = bc.Store(src, src, "chromium", db, Path("/tmp"))
            self.assertEqual(bc._safe_storage_service(s), expected)

    def test_mac_keychain_key_cached_per_service_and_errors_throttled(self):
        import types
        from backend import browser_cookies as bc
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            svc = args[args.index("-s") + 1]
            if svc == "Missing Safe Storage":
                return types.SimpleNamespace(returncode=44, stdout=b"", stderr=b"not found")
            return types.SimpleNamespace(returncode=0, stdout=(svc + "-pw\n").encode(), stderr=b"")

        with mock.patch.object(bc, "_MAC_KEY", {}), \
                mock.patch.object(bc.subprocess, "run", side_effect=fake_run):
            k1 = bc._mac_safe_storage_key("Chrome Safe Storage")
            k2 = bc._mac_safe_storage_key("Microsoft Edge Safe Storage")
            self.assertNotEqual(k1, k2)
            self.assertEqual(len(calls), 2)
            bc._mac_safe_storage_key("Chrome Safe Storage")
            self.assertEqual(len(calls), 2)  # cached success

            with self.assertRaises(ValueError):
                bc._mac_safe_storage_key("Missing Safe Storage")
            with self.assertRaises(ValueError):
                bc._mac_safe_storage_key("Missing Safe Storage")
            self.assertEqual(len(calls), 3)  # error cached, no repeated prompt/hang

    @unittest.skipIf(sys.platform == "win32", "POSIX zombie semantics")
    def test_pid_alive_reaps_zombie_child(self):
        from backend import browser_cookies as bc
        zombie = subprocess.Popen([sys.executable, "-c", "pass"])
        time.sleep(0.4)
        # Never call poll()/wait() first: on POSIX the child is an unreaped
        # zombie where os.kill(pid, 0) still succeeds.
        self.assertFalse(bc.pid_alive(zombie.pid))
        self.assertFalse(bc.pid_alive(zombie.pid))

    def test_close_browser_terminates_and_reaps_tracked_proc(self):
        from backend import browser_cookies as bc
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            with bc._PROCS_LOCK:
                bc._PROCS[proc.pid] = proc
            self.assertTrue(bc.pid_alive(proc.pid))
            with mock.patch.object(bc, "_devtools_endpoint", return_value=None):
                bc.close_browser(proc.pid)
            self.assertFalse(bc.pid_alive(proc.pid))
            self.assertNotIn(proc.pid, bc._PROCS)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_start_browser_login_reopens_after_dead_waiting_window(self):
        from backend import browser_cookies as bc
        with tempfile.TemporaryDirectory() as td:
            now = quota_history.parse_cn_time("2026-12-23 12:00:00")
            launches = []

            def launcher(url):
                launches.append(url)
                return {"pid": 8800 + len(launches), "browser": "Chrome",
                        "profile_dir": td, "ua": "UA-X"}

            h = quota_history.UsageHistory(
                Path(td) / "h.jsonl", Path(td) / "a.json",
                caller=lambda c, b: (200, '{"code":0,"data":{"data":[]}}'),
                now=lambda: now, login_timeout=5, browser_launcher=launcher)
            with mock.patch.object(bc, "pid_alive", return_value=False), \
                    mock.patch.object(bc, "_cdp_reachable", return_value=False), \
                    mock.patch.object(bc, "close_browser"), \
                    mock.patch.object(bc, "sniff_login_profile",
                                      return_value=(None, {"status": "no_session"})):
                h._login.update(state="waiting", pid=4242, started_at=now)
                st = h.start_browser_login()
                self.assertEqual(st["state"], "waiting")
                self.assertEqual(st["pid"], 8801)
                self.assertEqual(len(launches), 1)
                for _ in range(120):
                    if h.login_state()["state"] != "waiting":
                        break
                    time.sleep(0.1)
                self.assertEqual(h.login_state()["state"], "failed")
                # Once failed, another click opens a brand-new window immediately.
                st2 = h.start_browser_login()
                self.assertEqual(st2["state"], "waiting")
                self.assertEqual(len(launches), 2)
                h.stop()

    def test_version_from_exe_detects_macos_framework_layout(self):
        from backend import browser_cookies as bc
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "Google Chrome.app" / "Contents"
            exe = base / "MacOS" / "Google Chrome"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"")
            ver = base / "Frameworks" / "Google Chrome Framework.framework" / "Versions" / "159.0.8154.113"
            ver.mkdir(parents=True)
            with mock.patch.object(bc, "IS_MAC", True):
                self.assertEqual(bc._version_from_exe(exe), "159.0.8154.113")

    def test_firefox_ua_uses_firefox_platform_token_on_mac(self):
        from backend import browser_cookies as bc
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "compatibility.ini").write_text("LastVersion=145.0_20261201000000\n", encoding="utf-8")
            with mock.patch.object(bc, "IS_WIN", False), mock.patch.object(bc, "IS_MAC", True):
                ua = bc._firefox_ua(p)
            self.assertEqual(
                ua, "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:145.0) "
                    "Gecko/20100101 Firefox/145.0")

