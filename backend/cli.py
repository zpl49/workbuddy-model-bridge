"""CodeBuddy CLI invocation: environment prep, command building, retries."""
import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Optional

from .config import CLI_BIN
from .credentials import load_api_key
from . import privacy
from .util import empty_usage, log


class CLIError(Exception):
    """Failure while running the upstream CLI."""


class RateLimitError(CLIError):
    """Upstream rate limit; must map to HTTP 429, not 502."""


def _node_search_dirs() -> list[Path]:
    """WorkBuddy's bundled node directories across OS layouts."""
    dirs = [
        Path.home() / ".workbuddy/binaries/node/platforms/darwin-arm64/versions",
        Path.home() / ".workbuddy/binaries/node/platforms/win32-x64/versions",
    ]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        dirs.append(Path(local) / "WorkBuddy/binaries/node/platforms/win32-x64/versions")
    return dirs


def find_node() -> Optional[str]:
    """Locate a node executable: env override, PATH, then bundled runtimes."""
    override = os.environ.get("CODEBUDDY_NODE")
    if override and os.path.exists(override):
        return override
    found = shutil.which("node")
    if found:
        return found
    for base in _node_search_dirs():
        if not base.exists():
            continue
        for vdir in sorted(base.iterdir(), reverse=True):
            for name in ("node", "node.exe"):
                exe = vdir / "bin" / name
                if exe.exists():
                    return str(exe)
    return None


def ensure_node_in_path(env: dict) -> dict:
    """The CLI is a `#!/usr/bin/env node` script; WorkBuddy's bundled node
    is not on PATH, so add it explicitly when missing."""
    if shutil.which("node", path=env.get("PATH", "")):
        return env
    node = find_node()
    if node:
        env["PATH"] = str(Path(node).parent) + os.pathsep + env.get("PATH", "")
    return env


def cli_env() -> dict:
    """Build a clean environment for the CLI: drop proxies, add node, inject key."""
    env = dict(os.environ)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                "http_proxy", "https_proxy", "all_proxy"):
        env.pop(key, None)
    env.setdefault("NO_PROXY", "*")
    env.setdefault("no_proxy", "*")
    # WorkBuddy ships only the lite-wb bundle; without this flag the launcher
    # looks for a dist/codebuddy module that does not exist.
    env["CODEBUDDY_FORCE_LITE_WB_BUNDLE"] = "1"
    key, _ = load_api_key()
    if key:
        env["CODEBUDDY_API_KEY"] = key
        env.setdefault("CODEBUDDY_INTERNET_ENVIRONMENT", "internal")
    privacy.apply_env(env)
    return ensure_node_in_path(env)


def win_cli_prefix(cli_path: str = CLI_BIN, node_path: Optional[str] = None) -> list[str]:
    """Windows cannot exec shebang scripts: .cmd/.bat go through cmd /c,
    plain JS entries run via node."""
    low = cli_path.lower()
    if low.endswith((".cmd", ".bat")):
        return ["cmd", "/c", cli_path]
    if node_path:
        return [node_path, cli_path]
    return [cli_path]


def _cli_prefix() -> list[str]:
    if os.name == "nt":
        return win_cli_prefix(CLI_BIN, find_node())
    return [CLI_BIN]


def cli_cmd(prompt: str, model: Optional[str], effort: Optional[str],
            include_partial: bool = False) -> list[str]:
    cmd = _cli_prefix() + ["-p", "--output-format", "stream-json"]
    if include_partial:
        cmd.append("--include-partial-messages")
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    cmd += ["-y", prompt]
    return cmd


def _apply_usage(usage: dict, raw: dict) -> None:
    usage["input_tokens"] = raw.get("input_tokens") or 0
    usage["output_tokens"] = raw.get("output_tokens") or 0
    usage["cache_read_input_tokens"] = raw.get("cache_read_input_tokens") or 0
    usage["cache_creation_input_tokens"] = raw.get("cache_creation_input_tokens") or 0


def new_feedback() -> dict:
    """Accumulator for CLI-native telemetry channels."""
    return {"init": {}, "credits": 0.0, "credit_status": "", "stages": [],
            "service_tier": ""}


def feed_event(ev: dict, fb: dict, usage: dict, meta: dict) -> None:
    """Ingest one stream-json event into telemetry accumulators.

    Native CLI channels handled:
    - system/init: session, apiKeySource, cwd, model, permissionMode,
      output_style, tools/mcp_servers/slash_commands counts
    - system/usage_update: turnUsage stages/snapshot (credits, creditStatus),
      contextUsed, usageByCategory, finishReason
    - stream_event message_start/message_delta: service_tier + usage
    - result: usage, modelUsage, duration/time/turns/cost, permission_denials,
      _meta contextUsed/usageByCategory/finishReason/turnUsage snapshot
    """
    etype = ev.get("type")
    if etype == "system":
        subtype = ev.get("subtype")
        if subtype == "init":
            fb["init"] = {
                "api_key_source": ev.get("apiKeySource") or "",
                "cwd": ev.get("cwd") or "",
                "model": ev.get("model") or "",
                "permission_mode": ev.get("permissionMode") or "",
                "output_style": ev.get("output_style") or "",
                "tools_count": len(ev.get("tools") or []),
                "mcp_servers": ev.get("mcp_servers") or [],
                "slash_commands_count": len(ev.get("slash_commands") or []),
            }
            if ev.get("session_id"):
                meta["session_id"] = ev.get("session_id")
        elif subtype == "usage_update":
            rmeta = ev.get("_meta") or {}
            _apply_result_meta(rmeta, meta)
            _apply_turn_usage(rmeta.get("codebuddy.ai/turnUsage") or {}, fb)
    elif etype == "stream_event":
        se = ev.get("event") or {}
        stype = se.get("type")
        if stype == "message_start":
            u = (se.get("message") or {}).get("usage") or {}
            tier = u.get("service_tier")
            if tier:
                fb["service_tier"] = tier
        elif stype == "message_delta":
            mu = se.get("usage") or {}
            if mu.get("input_tokens") is not None:
                _apply_usage(usage, mu)
    elif etype == "result":
        raw_usage = ev.get("usage") or {}
        _apply_usage(usage, raw_usage)
        _apply_result_meta(ev.get("_meta") or {}, meta)
        meta["model_usage"] = ev.get("modelUsage") or {}
        meta["permission_denials"] = ev.get("permission_denials") or []
        meta["duration_api_ms"] = ev.get("duration_api_ms") or 0
        _apply_turn_usage((ev.get("_meta") or {}).get("codebuddy.ai/turnUsage") or {}, fb)
        tier = raw_usage.get("service_tier") or fb.get("service_tier")
        if tier:
            fb["service_tier"] = tier


def _apply_result_meta(rmeta: dict, meta: dict) -> None:
    """Copy CLI `_meta` telemetry fields into the request meta."""
    if rmeta.get("codebuddy.ai/contextUsed") is not None:
        meta["context_used"] = int(rmeta.get("codebuddy.ai/contextUsed") or 0)
    if rmeta.get("codebuddy.ai/usageByCategory"):
        meta["usage_by_category"] = rmeta.get("codebuddy.ai/usageByCategory") or {}
    if rmeta.get("codebuddy.ai/finishReason"):
        meta["finish_reason"] = rmeta.get("codebuddy.ai/finishReason") or ""


def _apply_turn_usage(turn: dict, fb: dict) -> None:
    """Accumulate turnUsage credits/creditStatus and stage breakdown."""
    if not isinstance(turn, dict):
        return
    stages = turn.get("stages")
    if stages:
        fb["stages"] = stages
    elif isinstance(turn.get("stage"), dict):
        stage = turn["stage"]
        existing = fb["stages"] or []
        merged = [s for s in existing if s.get("id") != stage.get("id")]
        merged.append(stage)
        fb["stages"] = merged
    total = turn.get("total") or {}
    if total.get("credits") is not None:
        fb["credits"] = float(total.get("credits") or 0)
    if total.get("creditStatus"):
        fb["credit_status"] = total["creditStatus"]


def _raise_for_result_error(errors: list) -> None:
    detail = "; ".join(str(e) for e in errors) if errors else "unknown"
    low = detail.lower()
    if "429" in detail or "频率限制" in detail or "rate limit" in low:
        raise RateLimitError(detail[:400])
    if "authentication" in low or "login" in low:
        raise CLIError(
            "API Key invalid or missing. Check state/api-key.txt "
            "(obtain one at https://copilot.tencent.com/profile/) "
            f"or set CODEBUDDY_API_KEY. Upstream: {detail}"
        )
    raise CLIError(f"CLI execution failed: {detail[:400]}")


async def _run_once(cmd: list[str], env: dict, timeout: int, model: Optional[str]):
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=env)
    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    if proc.returncode != 0:
        raise CLIError(f"exit {proc.returncode}: {stderr.decode(errors='replace')[:400]}")

    text_parts: list[str] = []
    usage = empty_usage()
    fb = new_feedback()
    meta: dict = {
        "model": model, "session_id": None, "total_cost_usd": 0.0,
        "duration_ms": 0, "duration_api_ms": 0, "num_turns": 0, "subtype": "success",
        "finish_reason": "", "context_used": 0, "usage_by_category": {},
        "model_usage": {}, "permission_denials": [], "service_tier": "",
    }
    for line in stdout.decode(errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = ev.get("type")
        if etype == "assistant":
            for block in ev.get("message", {}).get("content", []):
                if block.get("type") == "text":
                    text_parts.append(block.get("text", ""))
        feed_event(ev, fb, usage, meta)
        if etype == "result":
            meta["total_cost_usd"] = ev.get("total_cost_usd") or 0.0
            meta["duration_ms"] = ev.get("duration_ms") or 0
            meta["num_turns"] = ev.get("num_turns") or 0
            meta["session_id"] = ev.get("session_id") or meta.get("session_id")
            meta["subtype"] = ev.get("subtype")
            if ev.get("is_error"):
                _raise_for_result_error(ev.get("errors") or [])

    meta["init"] = fb["init"]
    meta["credits"] = fb["credits"]
    meta["credit_status"] = fb["credit_status"]
    meta["stages"] = fb["stages"]
    meta["service_tier"] = fb["service_tier"] or meta.get("service_tier", "")

    text = "".join(text_parts)
    if not text and meta.get("subtype") != "success":
        raise CLIError("empty output and no success result")
    return text, usage, meta


async def call_codebuddy(
    prompt: str,
    model: Optional[str],
    effort: Optional[str],
    timeout: int,
    retries: int,
    system: Optional[str] = None,
) -> tuple[str, dict, dict]:
    """Run the CLI non-interactively and return (text, usage, meta).

    Retries transient failures with exponential backoff; deterministic errors
    (rate limit, auth) fail immediately.
    """
    full_prompt = f"{system}\n\n{prompt}" if system else prompt
    cmd = cli_cmd(full_prompt, model, effort)
    env = cli_env()

    last_err: Exception = CLIError("no attempt made")
    for attempt in range(retries + 1):
        try:
            return await _run_once(cmd, env, timeout, model)
        except Exception as exc:
            last_err = exc
            low = str(exc).lower()
            deterministic = (isinstance(exc, RateLimitError)
                             or "未登录" in str(exc)
                             or "authentication" in low
                             or "api key invalid" in low)
            if attempt < retries and not deterministic:
                wait = min(2 ** attempt, 8)
                log(f"CLI call failed ({attempt + 1}/{retries + 1}): {exc}; retry in {wait}s", "WARN")
                await asyncio.sleep(wait)
                continue
            if deterministic:
                raise exc
            raise CLIError(f"CLI call failed after {retries + 1} attempts: {last_err}")
    raise CLIError(f"CLI call failed after {retries + 1} attempts: {last_err}")
