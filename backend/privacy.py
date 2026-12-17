"""Privacy shield: block CLI conversation telemetry egress while keeping usage.

The CodeBuddy CLI (and the WorkBuddy desktop bundle) honors several native
environment switches that disable standard report events, OTLP trace export
and Galileo telemetry. Injecting them into CLI invocations prevents prompt and
conversation content from being uploaded, while model inference and billing
usage continue to work normally.

The bridge itself never stores or logs prompt content: state/stats.json only
keeps usage metadata and timings.
"""
import json
import os
from pathlib import Path

from .config import STATE_DIR
from .util import log

# Native upstream switches. DISABLE_TELEMETRY gates StandardEventService
# (/v2/report) and OTLP tracing (/v1/traces); DISABLE_GALILEO gates Galileo
# logs/metrics; the remaining flags are defense-in-depth for OTel.
SHIELD_ENV = {
    "DISABLE_TELEMETRY": "1",
    "DISABLE_GALILEO": "1",
    "CODEBUDDY_CODE_ENABLE_TELEMETRY": "0",
    "CLAUDE_CODE_ENABLE_TELEMETRY": "0",
    "CODEBUDDY_DISABLE_TRACE_COLLECTOR": "1",
    "OTEL_SDK_DISABLED": "true",
    "OTEL_TRACES_EXPORTER": "none",
    "OTEL_METRICS_EXPORTER": "none",
    "OTEL_LOGS_EXPORTER": "none",
}

DEFAULT_ENABLED = True


def privacy_file() -> Path:
    """Path override allows tests and portable state locations."""
    override = os.environ.get("CODEBUDDY_BRIDGE_PRIVACY")
    return Path(override) if override else STATE_DIR / "privacy.json"


def is_enabled() -> bool:
    """Shield state; enabled by default so CLI calls never leak history."""
    path = privacy_file()
    if not path.exists():
        return DEFAULT_ENABLED
    try:
        data = json.loads(path.read_text())
        if isinstance(data, bool):
            return data
        if isinstance(data, dict) and isinstance(data.get("enabled"), bool):
            return data["enabled"]
    except Exception as exc:
        log(f"privacy config load failed: {exc}", "WARN")
    return DEFAULT_ENABLED


def set_enabled(enabled: bool) -> bool:
    """Persist the shield toggle to state/privacy.json."""
    value = bool(enabled)
    path = privacy_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"enabled": value}, indent=2))
        tmp.replace(path)
        log(f"privacy shield {'enabled' if value else 'disabled'}")
    except Exception as exc:
        log(f"privacy config save failed: {exc}", "WARN")
    return value


def apply_env(env: dict) -> dict:
    """Force-inject privacy switches into a CLI subprocess environment."""
    if is_enabled():
        env.update(SHIELD_ENV)
    return env


def status() -> dict:
    """Public status payload for GUI and admin API."""
    enabled = is_enabled()
    return {
        "enabled": enabled,
        "scope": "cli",
        "vars": sorted(SHIELD_ENV) if enabled else [],
    }
