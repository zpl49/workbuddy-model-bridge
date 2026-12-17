"""Request records and persisted aggregate statistics.

Captures every telemetry channel the CodeBuddy CLI emits on stream-json:
usage, durations, turns, cost, credits, per-model breakdown, context usage,
usage-by-category, finish reason, permission denials, service tier, session
and init metadata.
"""
import json
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from .config import STATS_FILE
from .util import empty_usage, log


@dataclass
class RequestRecord:
    request_id: str
    ts: str
    model: str
    real_model: Optional[str]
    effort: Optional[str]
    status: str
    latency_ms: int
    usage: dict = field(default_factory=empty_usage)
    total_cost_usd: float = 0.0
    error: Optional[str] = None
    # --- CLI native feedback (all optional for backward compatibility) ---
    endpoint: str = ""
    streaming: bool = False
    duration_ms: int = 0
    duration_api_ms: int = 0
    num_turns: int = 0
    credits: float = 0.0
    credit_status: str = ""
    service_tier: str = ""
    finish_reason: str = ""
    session_id: Optional[str] = None
    context_used: int = 0
    usage_by_category: dict = field(default_factory=dict)
    model_usage: dict = field(default_factory=dict)
    permission_denials: list = field(default_factory=list)
    init: dict = field(default_factory=dict)
    stages: list = field(default_factory=list)


def apply_meta(rec: RequestRecord, meta: dict) -> None:
    """Populate a RequestRecord with every CLI-native telemetry channel."""
    rec.duration_ms = int(meta.get("duration_ms") or 0)
    rec.duration_api_ms = int(meta.get("duration_api_ms") or 0)
    rec.num_turns = int(meta.get("num_turns") or 0)
    rec.credits = float(meta.get("credits") or 0)
    rec.credit_status = meta.get("credit_status") or ""
    rec.service_tier = meta.get("service_tier") or ""
    rec.finish_reason = meta.get("finish_reason") or ""
    rec.session_id = meta.get("session_id")
    rec.context_used = int(meta.get("context_used") or 0)
    rec.usage_by_category = meta.get("usage_by_category") or {}
    rec.model_usage = meta.get("model_usage") or {}
    rec.permission_denials = meta.get("permission_denials") or []
    rec.init = meta.get("init") or {}
    rec.stages = meta.get("stages") or []


class Stats:
    def __init__(self, path: Path = STATS_FILE, maxlen: int = 500):
        self.path = path
        self.recent: deque[RequestRecord] = deque(maxlen=maxlen)
        self.total = 0
        self.failed = 0
        self._load()

    def _load(self) -> None:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text())
                self.total = data.get("total", 0)
                self.failed = data.get("failed", 0)
                for row in data.get("recent", [])[-self.recent.maxlen:]:
                    self.recent.append(RequestRecord(**row))
        except Exception as exc:
            log(f"stats load failed: {exc}", "WARN")

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "total": self.total,
                "failed": self.failed,
                "recent": [asdict(r) for r in self.recent],
            }, ensure_ascii=False, indent=2))
            tmp.replace(self.path)
        except Exception as exc:
            log(f"stats save failed: {exc}", "WARN")

    def add(self, rec: RequestRecord) -> None:
        self.recent.append(rec)
        self.total += 1
        if rec.status != "ok":
            self.failed += 1
        self.save()

    def summary(self) -> dict:
        agg = empty_usage()
        cost = 0.0
        credits = 0.0
        latency_sum = 0
        api_latency_sum = 0
        by_model: dict[str, dict] = {}

        for rec in self.recent:
            for key in agg:
                agg[key] += rec.usage.get(key, 0) or 0
            cost += rec.total_cost_usd or 0
            credits += rec.credits or 0
            latency_sum += rec.latency_ms or 0
            api_latency_sum += rec.duration_api_ms or 0

            name = rec.real_model or rec.model or "unknown"
            entry = by_model.setdefault(name, {
                "model": name, "requests": 0, "failed": 0,
                "input_tokens": 0, "output_tokens": 0, "cache_read": 0,
                "cost_usd": 0.0, "credits": 0.0, "latency_ms": 0,
            })
            entry["requests"] += 1
            if rec.status != "ok":
                entry["failed"] += 1
            entry["input_tokens"] += rec.usage.get("input_tokens", 0) or 0
            entry["output_tokens"] += rec.usage.get("output_tokens", 0) or 0
            entry["cache_read"] += rec.usage.get("cache_read_input_tokens", 0) or 0
            entry["cost_usd"] += rec.total_cost_usd or 0
            entry["credits"] += rec.credits or 0
            entry["latency_ms"] += rec.latency_ms or 0

        count = len(self.recent)
        for entry in by_model.values():
            entry["cost_usd"] = round(entry["cost_usd"], 6)
            entry["credits"] = round(entry["credits"], 4)
            entry["avg_latency_ms"] = round(entry["latency_ms"] / entry["requests"]) if entry["requests"] else 0
            entry["cache_hit_rate_pct"] = round(
                entry["cache_read"] / entry["input_tokens"] * 100, 2
            ) if entry["input_tokens"] else 0
            entry.pop("latency_ms", None)

        input_tokens = agg["input_tokens"]
        hit_rate = (agg["cache_read_input_tokens"] / input_tokens * 100) if input_tokens else 0.0
        return {
            "total_requests": self.total,
            "failed_requests": self.failed,
            "success_rate_pct": round((1 - self.failed / self.total) * 100, 2) if self.total else 0,
            "aggregate_usage": agg,
            "cache_hit_rate_pct": round(hit_rate, 2),
            "total_cost_usd": round(cost, 6),
            "total_credits": round(credits, 4),
            "avg_latency_ms": round(latency_sum / count) if count else 0,
            "avg_api_latency_ms": round(api_latency_sum / count) if count else 0,
            "by_model": sorted(by_model.values(), key=lambda m: -m["requests"]),
            "recent": [asdict(r) for r in self.recent],
        }
