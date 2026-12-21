"""Request records and persisted aggregate statistics.

Tracks usage, credits, latency/time-to-first-token, finish reason and the
upstream request id for every model call. Legacy CLI telemetry fields are
kept on the record for backward compatibility with existing stats files.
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
    endpoint: str = ""
    streaming: bool = False
    duration_ms: int = 0
    ttft_ms: int = 0
    upstream_id: str = ""
    # --- legacy CLI telemetry fields (optional, kept for old stats files) ---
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


def apply_upstream(rec: RequestRecord, info: dict) -> None:
    """Populate a RequestRecord from an upstream call result/info dict."""
    rec.usage = info.get("usage") or empty_usage()
    rec.credits = float(info.get("credits") or 0)
    rec.credit_status = info.get("credit_status") or ""
    rec.finish_reason = info.get("finish_reason") or ""
    rec.upstream_id = info.get("upstream_id") or ""
    rec.ttft_ms = int(info.get("ttft_ms") or 0)
    rec.duration_ms = rec.latency_ms
    if info.get("upstream_model"):
        rec.real_model = info["upstream_model"]
    error = info.get("error")
    if error:
        rec.status = "error"
        rec.error = str(error)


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
                data = json.loads(self.path.read_text(encoding="utf-8"))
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
            }, ensure_ascii=False, indent=2), encoding="utf-8")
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
        ttft_sum = 0
        ttft_count = 0
        by_model: dict[str, dict] = {}

        for rec in self.recent:
            for key in agg:
                agg[key] += rec.usage.get(key, 0) or 0
            cost += rec.total_cost_usd or 0
            credits += rec.credits or 0
            latency_sum += rec.latency_ms or 0
            api_latency_sum += rec.duration_api_ms or 0
            if rec.ttft_ms and rec.ttft_ms > 0:
                ttft_sum += rec.ttft_ms
                ttft_count += 1

            name = rec.real_model or rec.model or "unknown"
            entry = by_model.setdefault(name, {
                "model": name, "requests": 0, "failed": 0,
                "input_tokens": 0, "output_tokens": 0, "cache_read": 0,
                "cost_usd": 0.0, "credits": 0.0, "latency_ms": 0,
                "ttft_ms": 0, "ttft_count": 0,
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
            if rec.ttft_ms and rec.ttft_ms > 0:
                entry["ttft_ms"] += rec.ttft_ms
                entry["ttft_count"] += 1

        count = len(self.recent)
        for entry in by_model.values():
            entry["cost_usd"] = round(entry["cost_usd"], 6)
            entry["credits"] = round(entry["credits"], 4)
            entry["avg_latency_ms"] = round(entry["latency_ms"] / entry["requests"]) if entry["requests"] else 0
            entry["avg_ttft_ms"] = round(entry["ttft_ms"] / entry["ttft_count"]) if entry["ttft_count"] else 0
            entry["cache_hit_rate_pct"] = round(
                entry["cache_read"] / entry["input_tokens"] * 100, 2
            ) if entry["input_tokens"] else 0
            entry.pop("latency_ms", None)
            entry.pop("ttft_ms", None)
            entry.pop("ttft_count", None)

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
            "avg_ttft_ms": round(ttft_sum / ttft_count) if ttft_count else 0,
            "avg_api_latency_ms": round(api_latency_sum / count) if count else 0,
            "by_model": sorted(by_model.values(), key=lambda m: -m["requests"]),
            "recent": [asdict(r) for r in self.recent],
        }
