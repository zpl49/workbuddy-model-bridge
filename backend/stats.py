"""Request records and persisted aggregate statistics.

Tracks usage, credits, latency/time-to-first-token, finish reason and the
upstream request id for every model call. Legacy CLI telemetry fields are
kept on the record for backward compatibility with existing stats files.
"""
import json
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .config import STATS_FILE
from .util import empty_usage, log

# Append-only request archive used for range-filtered /stats queries. The
# in-memory deque stays bounded at 500 for the default summary; the archive
# covers the full quota time ranges (up to 30 days).
MAX_ARCHIVE_RECORDS = 50000
MAX_WINDOW_RECORDS = 20000
MAX_ARCHIVE_AGE_S = 32 * 86400


def _ts_epoch(ts: str) -> float:
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return 0.0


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
    free_quota: dict = field(default_factory=dict)
    original_credit: float = 0.0
    cache_miss_tokens: int = 0
    cache_write_tokens: int = 0


def apply_upstream(rec: RequestRecord, info: dict) -> None:
    """Populate a RequestRecord from an upstream call result/info dict."""
    rec.usage = info.get("usage") or empty_usage()
    rec.credits = float(info.get("credits") or 0)
    rec.credit_status = info.get("credit_status") or ""
    rec.finish_reason = info.get("finish_reason") or ""
    rec.upstream_id = info.get("upstream_id") or ""
    rec.ttft_ms = int(info.get("ttft_ms") or 0)
    if info.get("free_quota"):
        rec.free_quota = info["free_quota"]
    billing = info.get("billing") or {}
    if billing:
        rec.original_credit = float(billing.get("original_credit") or 0)
        rec.cache_miss_tokens = int(billing.get("cache_miss_tokens") or 0)
        rec.cache_write_tokens = int(billing.get("cache_write_tokens") or 0)
    rec.duration_ms = rec.latency_ms
    if info.get("upstream_model"):
        rec.real_model = info["upstream_model"]
    error = info.get("error")
    if error:
        rec.status = "error"
        rec.error = str(error)


class Stats:
    def __init__(self, path: Path = STATS_FILE, maxlen: int = 500,
                 records_path: Optional[Path] = None):
        self.path = path
        self.recent: deque[RequestRecord] = deque(maxlen=maxlen)
        self.total = 0
        self.failed = 0
        self.records_path = Path(records_path) if records_path else path.with_name("requests.jsonl")
        self._append_count = 0
        self._load()
        self._seed_archive()

    def _seed_archive(self) -> None:
        """Backfill the archive with records from stats.json not yet archived."""
        if not self.recent:
            return
        try:
            existing = set()
            if self.records_path.exists():
                for line in self.records_path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        rid = json.loads(line).get("request_id")
                    except ValueError:
                        continue
                    if rid:
                        existing.add(rid)
            missing = [asdict(r) for r in self.recent if r.request_id not in existing]
            if not missing:
                return
            self.records_path.parent.mkdir(parents=True, exist_ok=True)
            with self.records_path.open("a", encoding="utf-8") as fh:
                for row in missing:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception as exc:
            log(f"request archive seed failed: {exc}", "WARN")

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
        self._append_archive(asdict(rec))

    def _append_archive(self, row: dict) -> None:
        try:
            self.records_path.parent.mkdir(parents=True, exist_ok=True)
            with self.records_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            self._append_count += 1
            if self._append_count % 200 == 0:
                self._prune_archive()
        except Exception as exc:
            log(f"request archive append failed: {exc}", "WARN")

    def _prune_archive(self) -> None:
        try:
            if not self.records_path.exists():
                return
            cutoff = time.time() - MAX_ARCHIVE_AGE_S
            rows = []
            for line in self.records_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if _ts_epoch(row.get("ts", "")) >= cutoff:
                    rows.append(line)
            rows = rows[-MAX_ARCHIVE_RECORDS:]
            tmp = self.records_path.with_suffix(".tmp")
            tmp.write_text("\n".join(rows) + ("\n" if rows else ""), encoding="utf-8")
            tmp.replace(self.records_path)
        except Exception as exc:
            log(f"request archive prune failed: {exc}", "WARN")

    def _archive_rows(self) -> list[dict]:
        if not self.records_path.exists():
            return [asdict(r) for r in self.recent]
        rows = []
        try:
            for line in self.records_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("ts"):
                    rows.append(row)
        except Exception as exc:
            log(f"request archive read failed: {exc}", "WARN")
            return [asdict(r) for r in self.recent]
        return rows

    def summary_range(self, from_ts: Optional[float] = None,
                      to_ts: Optional[float] = None) -> dict:
        """Summarize archived request records inside an epoch-second window."""
        rows = []
        for row in self._archive_rows():
            t = _ts_epoch(row.get("ts", ""))
            if from_ts is not None and t < from_ts:
                continue
            if to_ts is not None and t > to_ts:
                continue
            rows.append((t, row))
        rows.sort(key=lambda x: x[0])
        truncated = len(rows) > MAX_WINDOW_RECORDS
        if truncated:
            rows = rows[-MAX_WINDOW_RECORDS:]
        out = self._summarize([r for _, r in rows])
        out["window_start"] = from_ts
        out["window_end"] = to_ts
        out["truncated"] = truncated
        return out

    def summary(self) -> dict:
        return self._summarize([asdict(r) for r in self.recent])

    def _summarize(self, records: list[dict]) -> dict:
        agg = empty_usage()
        cost = 0.0
        credits = 0.0
        original_credit = 0.0
        latency_sum = 0
        api_latency_sum = 0
        ttft_sum = 0
        ttft_count = 0
        by_model: dict[str, dict] = {}
        free_quota = None

        for rec in records:
            if rec.get("free_quota"):
                free_quota = rec["free_quota"]
            usage = rec.get("usage") or {}
            for key in agg:
                agg[key] += usage.get(key, 0) or 0
            cost += rec.get("total_cost_usd") or 0
            credits += rec.get("credits") or 0
            original_credit += rec.get("original_credit") or 0
            latency_sum += rec.get("latency_ms") or 0
            api_latency_sum += rec.get("duration_api_ms") or 0
            ttft = rec.get("ttft_ms") or 0
            if ttft > 0:
                ttft_sum += ttft
                ttft_count += 1

            name = rec.get("real_model") or rec.get("model") or "unknown"
            entry = by_model.setdefault(name, {
                "model": name, "requests": 0, "failed": 0,
                "input_tokens": 0, "output_tokens": 0, "cache_read": 0,
                "cost_usd": 0.0, "credits": 0.0, "original_credit": 0.0,
                "cache_miss": 0, "latency_ms": 0,
                "ttft_ms": 0, "ttft_count": 0,
            })
            entry["requests"] += 1
            if rec.get("status") != "ok":
                entry["failed"] += 1
            entry["input_tokens"] += usage.get("input_tokens", 0) or 0
            entry["output_tokens"] += usage.get("output_tokens", 0) or 0
            entry["cache_read"] += usage.get("cache_read_input_tokens", 0) or 0
            entry["cost_usd"] += rec.get("total_cost_usd") or 0
            entry["credits"] += rec.get("credits") or 0
            entry["original_credit"] += rec.get("original_credit") or 0
            entry["cache_miss"] += rec.get("cache_miss_tokens") or 0
            entry["latency_ms"] += rec.get("latency_ms") or 0
            if ttft > 0:
                entry["ttft_ms"] += ttft
                entry["ttft_count"] += 1

        count = len(self.recent)
        for entry in by_model.values():
            entry["cost_usd"] = round(entry["cost_usd"], 6)
            entry["credits"] = round(entry["credits"], 4)
            entry["original_credit"] = round(entry["original_credit"], 4)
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
            "total_requests": len(records),
            "failed_requests": sum(1 for r in records if r.get("status") != "ok"),
            "success_rate_pct": round((1 - self.failed / self.total) * 100, 2) if self.total else 0,
            "aggregate_usage": agg,
            "cache_hit_rate_pct": round(hit_rate, 2),
            "total_cost_usd": round(cost, 6),
            "total_credits": round(credits, 4),
            "total_original_credit": round(original_credit, 4),
            "avg_latency_ms": round(latency_sum / count) if count else 0,
            "avg_ttft_ms": round(ttft_sum / ttft_count) if ttft_count else 0,
            "avg_api_latency_ms": round(api_latency_sum / count) if count else 0,
            "by_model": sorted(by_model.values(), key=lambda m: -m["requests"]),
            "free_quota": free_quota,
            "recent": [
                {**r, "cache_hit_rate_pct": round(
                    (r.get("usage") or {}).get("cache_read_input_tokens", 0)
                    / (r.get("usage") or {}).get("input_tokens", 0) * 100, 2)
                 if (r.get("usage") or {}).get("input_tokens") else 0}
                for r in records
            ],
        }
