"""Account credit balance tracker backing the GUI quota card.

Two data sources are combined:

1. Live balance: POST /v2/billing/meter/get-enterprise-user-usage with the
   API Key (same key as model calls). It returns the credits consumed in the
   current billing cycle (`credit`) and the cycle allowance (`limitNum`);
   remaining = limitNum - credit. Polled every 5s while idle and every 1s
   while a bridge request is running / just finished, and appended to
   state/quota-samples.jsonl whenever a value changes.
2. Full per-request history: WorkBuddy's account usage page API lists every
   request with its credit cost and timestamp (see quota_history.py). That
   gives the real historical balance curve at request granularity, from the
   earliest record still present in the backend, independent of how long
   the bridge has been running. When no web session is configured the chart
   falls back to the live ledger only.

Balance model: the balance curve is drawn directly from the real-time
synced ledger samples (`limit - credit` at each observed change, plus the
live `remaining` tail). Nothing is inferred or recomputed retroactively: a
top-up or allowance change is a `topup` point at the moment it was sampled
and earlier points keep the values that were actually observed. For the
part of the current cycle before sampling began, the curve is extended
backwards from the synced per-request rows (`hist` points) and pinned to
the first observed sample, so the derived prefix meets the real samples
exactly; earlier cycles are never reconstructed (allowances unknown).
Per-request history rows otherwise feed the deduction events / rate views
and range totals.
"""
import http.client
import json
import os
import ssl
import threading
import time
from bisect import bisect_right
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

from . import upstream
from .config import (QUOTA_FAST_POLL_S, QUOTA_FAST_WINDOW_S, QUOTA_FILE,
                     QUOTA_POLL_S, QUOTA_URL)
from .credentials import load_api_key
from .quota_history import UsageHistory, parse_cn_time
from .util import log

MAX_SAMPLES = 20000
MAX_SNAPSHOT_POINTS = 8000
MAX_SNAPSHOT_EVENTS = 8000
MIN_BURN_SPAN_S = 60.0
ERROR_LOG_INTERVAL_S = 300.0

# Range key -> trailing window in seconds. "cycle" and "all" are handled apart.
RANGES = {
    "1h": 3600,
    "6h": 6 * 3600,
    "24h": 24 * 3600,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
}
DEFAULT_RANGE = "24h"
BURN_WINDOWS = (("15m", 900), ("1h", 3600), ("6h", 21600), ("24h", 86400))
ETA_ORDER = ("1h", "15m", "6h", "24h")


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _num(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def parse_usage(payload) -> dict:
    """Extract credit counters from the API-Key metering response.

    Accepts the full envelope ({code, msg, data}) or the data object itself.
    Returns credit (consumed in cycle), limit (cycle allowance; negative means
    unlimited), remaining and the cycle timestamps.
    """
    if not isinstance(payload, dict):
        raise ValueError("quota payload is not an object")
    if "code" in payload and payload.get("code") not in (0, None):
        raise ValueError(
            f"quota api error code={payload.get('code')} msg={payload.get('msg', '')}")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    limit = _num(data.get("limitNum"))
    if limit is None:
        limit = _num(data.get("limit_num"))
    credit = _num(data.get("credit"))
    if credit is None:
        credit = _num(data.get("usedNum"))
    if credit is None:
        credit = _num(data.get("used_num"))
    if limit is None or credit is None:
        raise ValueError("quota payload missing limitNum/credit")
    unlimited = limit < 0
    return {
        "credit": credit,
        "limit": limit,
        "unlimited": unlimited,
        "remaining": None if unlimited else round(limit - credit, 4),
        "cycle_start": str(data.get("cycleStartTime") or ""),
        "cycle_end": str(data.get("cycleEndTime") or ""),
        "reset_at": str(data.get("cycleResetTime") or ""),
    }


def fetch_usage(api_key: str, url: str = QUOTA_URL,
                route_cookie: Optional[str] = None,
                timeout: float = 15.0) -> dict:
    """POST {} to the metering endpoint and return the decoded JSON payload."""
    parts = urlsplit(url)
    host = parts.hostname or "www.workbuddy.cn"
    path = parts.path or "/v2/billing/meter/get-enterprise-user-usage"
    if parts.query:
        path += "?" + parts.query
    if parts.scheme == "http":
        conn = http.client.HTTPConnection(host, parts.port or 80, timeout=timeout)
    else:
        conn = http.client.HTTPSConnection(
            host, parts.port or 443, timeout=timeout,
            context=ssl.create_default_context())
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "Connection": "close",
    }
    if route_cookie:
        headers["Cookie"] = f"{upstream.ROUTE_COOKIE}={route_cookie}"
    try:
        conn.request("POST", path, body=b"{}", headers=headers)
        resp = conn.getresponse()
        status = resp.status
        raw = resp.read(65536)
    except Exception as exc:
        raise RuntimeError(f"quota request failed: {exc}") from exc
    finally:
        try:
            conn.close()
        except Exception:
            pass
    if status in (401, 403):
        raise RuntimeError(f"quota endpoint rejected the API Key (HTTP {status})")
    if status != 200:
        snippet = raw.decode("utf-8", "replace").strip()[:120]
        raise RuntimeError(f"quota endpoint HTTP {status}: {snippet}")
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise RuntimeError("quota endpoint returned non-JSON body") from exc


# ---- series math ------------------------------------------------------------

def _window_burn(samples: list[dict], now: float, window_s: int) -> Optional[dict]:
    """Ledger fallback: credits consumed during the last window_s seconds."""
    if not samples:
        return None
    cycle = samples[-1].get("cycle") or ""
    cur = [s for s in samples if (s.get("cycle") or "") == cycle]
    if not cur:
        return None
    cutoff = now - window_s
    has_base = any(s["t"] <= cutoff for s in cur)
    consumed = 0.0
    for s in cur:
        if s["t"] > cutoff:
            delta = s.get("delta")
            if isinstance(delta, (int, float)) and delta > 0:
                consumed += float(delta)
    span = float(window_s) if has_base else (now - cur[0]["t"])
    if span < min(MIN_BURN_SPAN_S, window_s * 0.25):
        return None
    return {
        "per_hour": round(consumed / span * 3600.0, 2),
        "consumed": round(consumed, 4),
        "span_s": round(span, 1),
    }


def _normalize_range(range_key: Optional[str]) -> str:
    rng = (range_key or DEFAULT_RANGE).strip().lower()
    if rng not in RANGES and rng not in ("cycle", "all"):
        raise ValueError(f"unknown range: {range_key}")
    return rng


def _rate_window(span_s: float) -> int:
    """Rolling window used by the rate view for a given x-axis span."""
    if span_s <= 2 * 3600:
        return 300
    if span_s <= 8 * 3600:
        return 900
    if span_s <= 36 * 3600:
        return 3600
    if span_s <= 10 * 86400:
        return 21600
    return 43200


def _thin(seq: list, cap: int, keep_tail: bool = True) -> tuple[list, bool]:
    if len(seq) <= cap:
        return seq, False
    step = (len(seq) + cap - 1) // cap
    out = seq[::step]
    if keep_tail and out[-1] is not seq[-1]:
        out.append(seq[-1])
    return out, True


def _valid_sample(sample: dict) -> bool:
    """Drop transient API glitches (limit/credit zeroed with an empty cycle)."""
    lim = sample.get("limit")
    if lim is None:
        return False
    return not (float(lim) <= 0 and not (sample.get("cycle") or ""))


def _domain(rng: str, now: float, cs_ts: Optional[float], first_t: Optional[float]) -> tuple[float, float]:
    x1 = now
    if rng in RANGES:
        x0 = now - RANGES[rng]
    elif rng == "cycle":
        x0 = cs_ts if cs_ts is not None else (first_t if first_t is not None else now - 3600)
    else:  # all
        x0 = first_t if first_t is not None else (cs_ts if cs_ts is not None else now - 3600)
    if x0 > x1 - 1:
        x0 = x1 - 60
    return x0, x1


def _history_burn(rows: list[dict], now: float, window_s: int,
                  tail_extra: float, first_t: Optional[float]) -> Optional[dict]:
    """Credits consumed in the last window_s seconds from per-request rows."""
    if first_t is None:
        return None
    cutoff = now - window_s
    consumed = 0.0
    for r in rows:
        if r["t"] > cutoff and r["t"] <= now + 1:
            consumed += r["c"]
    # Unsettled credits (live balance minus listed rows) were spent after the
    # last listed request, so they belong to every window that ends at "now".
    consumed += max(0.0, tail_extra)
    has_base = first_t <= cutoff
    span = float(window_s) if has_base else max(0.0, now - first_t)
    if span < min(MIN_BURN_SPAN_S, window_s * 0.25):
        return None
    return {
        "per_hour": round(consumed / span * 3600.0, 2),
        "consumed": round(consumed, 4),
        "span_s": round(span, 1),
    }


def _eta(remaining: Optional[float], burn: dict, now: float,
         reset_ts: Optional[float]) -> dict:
    out = {"eta_s": None, "eta_at": None, "eta_basis": None,
           "eta_span_s": None, "eta_crosses_cycle": False}
    if remaining is None:
        return out
    if remaining <= 0:
        out.update(eta_s=0.0, eta_at=_iso(now), eta_basis="empty")
        return out
    for name in ETA_ORDER:
        info = burn.get(name)
        if info and info.get("per_hour", 0) > 0:
            eta_s = remaining / info["per_hour"] * 3600.0
            crosses = bool(reset_ts is not None and now + eta_s > reset_ts)
            out.update(eta_s=round(eta_s, 1), eta_at=_iso(now + eta_s),
                       eta_basis=name, eta_span_s=info.get("span_s"),
                       eta_crosses_cycle=crosses)
            return out
    return out


def _cycle_info(state: dict, tail: Optional[dict]) -> dict:
    cur = (state.get("cycle_start") or (tail or {}).get("cycle") or "") or None
    start_ts = parse_cn_time(cur)
    end_ts = parse_cn_time(state.get("cycle_end"))
    reset_ts = parse_cn_time(state.get("reset_at"))
    return {
        "current": cur or "",
        "start": cur,
        "end": state.get("cycle_end"),
        "reset_at": state.get("reset_at"),
        "start_ts": start_ts,
        "end_ts": end_ts,
        "reset_ts": reset_ts,
    }


def _topup_events(samples: list[dict]) -> list[dict]:
    """Allowance changes observed in the ledger (informational note only)."""
    out: list[dict] = []
    prev_cycle: Optional[str] = None
    prev_lim: Optional[float] = None
    for s in samples:
        lim = float(s["limit"])
        cyc_s = s.get("cycle") or ""
        if prev_cycle is not None and cyc_s == prev_cycle and prev_lim is not None:
            if prev_lim > 0 and abs(lim - prev_lim) > 1e-9:
                out.append({"t": round(s["t"], 3), "d": round(lim - prev_lim, 4),
                            "limit": round(lim, 4)})
        prev_cycle, prev_lim = cyc_s, lim
    return out


def _series_live(rng: str, now: float, samples: list[dict], rows: list[dict],
                 st: dict, cyc: dict, status: dict,
                 live_anchor: Optional[float] = None,
                 live_ok: bool = False) -> dict:
    """Chart series built directly from the real-time synced ledger.

    Balance points are the observed samples as-is (``limit - credit`` at the
    moment they were sampled); no allowance inference or retroactive rewrite.
    A top-up/allowance change observed mid-cycle is a ``topup`` point at the
    sample time. Per-request rows (when available) only feed the deduction
    events / rate views and range totals.

    Persisted samples older than ``live_anchor`` belong to a previous process
    (or another device) and are NOT treated as live observations: the curve is
    anchored to the first real-time poll of this run, and any prefix before it
    is reconstructed from per-request rows as ``hist`` (derived, dashed). No
    stale balance is ever carried forward as a solid line.
    """
    samples = [s for s in samples if _valid_sample(s)]
    all_samples = samples
    if live_anchor is not None:
        live_samples = [s for s in samples if s["t"] >= live_anchor - 0.001]
        # Real samples observed in this process only. Persisted tail entries
        # may be days old or from another machine with different usage.
        samples = live_samples
        stale_dropped = len(all_samples) > len(live_samples)
        if (not samples and live_ok and st.get("remaining") is not None
                and st.get("limit") is not None and st.get("used") is not None):
            # Live meter confirmed an unchanged balance so no sample was
            # appended; anchor the curve directly to the real-time reading.
            samples = [{"t": round(now, 3), "limit": float(st["limit"]),
                        "credit": float(st["used"]),
                        "cycle": cyc.get("current") or "", "delta": None}]
    else:
        stale_dropped = False
    first_t = samples[0]["t"] if samples else None
    domain_first = first_t
    if rows:
        row_first = rows[0]["t"]
        domain_first = row_first if domain_first is None else min(domain_first, row_first)
    cs_ts = cyc.get("start_ts")
    x0, x1 = _domain(rng, now, cs_ts, domain_first)
    rate_w = _rate_window(x1 - x0)
    limit = st.get("limit")
    unlimited = bool(st.get("unlimited")) or (limit is not None and limit < 0)

    points: list[dict] = []
    topups = _topup_events(all_samples)
    prev_cycle: Optional[str] = None
    prev_lim: Optional[float] = None
    for s in samples:
        lim = float(s["limit"])
        cyc_s = s.get("cycle") or ""
        b = None if lim < 0 else round(lim - s["credit"], 4)
        if b is None:
            prev_cycle, prev_lim = cyc_s, lim
            continue
        if prev_cycle is not None and cyc_s != prev_cycle:
            points.append({"t": s["t"], "b": b, "k": "reset", "derived": False})
        elif prev_lim is not None and prev_lim <= 0:
            points.append({"t": s["t"], "b": b, "k": "reset", "derived": False})
        elif prev_lim is not None and abs(lim - prev_lim) > 1e-9:
            d = round(lim - prev_lim, 4)
            points.append({"t": s["t"], "b": b, "k": "topup", "d": d,
                           "lim": round(lim, 4), "derived": False})
        else:
            points.append({"t": s["t"], "b": b, "k": "use",
                           "c": s.get("delta"), "m": "", "derived": False})
        prev_cycle, prev_lim = cyc_s, lim

    # events: per-request rows when synced, otherwise live sample deltas
    if rows:
        ev_src = [{"t": r["t"], "c": r["c"], "m": r["m"]} for r in rows
                  if r["c"] > 0 and r["t"] > (x0 - rate_w) and r["t"] <= x1]
        range_requests = sum(1 for r in rows if x0 < r["t"] <= x1)
        mode, available, row_count = "admin", True, len(rows)
        earliest = _iso(rows[0]["t"])
        latest = _iso(rows[-1]["t"])
    else:
        ev_src = [{"t": s["t"], "c": round(float(s["delta"]), 4), "m": ""}
                  for s in samples
                  if isinstance(s.get("delta"), (int, float)) and s["delta"] > 0
                  and s["t"] > (x0 - rate_w) and s["t"] <= x1]
        range_requests = sum(1 for e in ev_src if e["t"] > x0)
        mode, available, row_count = "ledger", False, len(samples)
        earliest = _iso(first_t)
        latest = _iso(samples[-1]["t"]) if samples else None
    in_domain = [e for e in ev_src if e["t"] > x0]
    range_credits = round(sum(e["c"] for e in in_domain), 4)
    events, ev_trunc = _thin(ev_src, MAX_SNAPSHOT_EVENTS)
    if ev_src and events and events[-1] is not ev_src[-1]:
        events = events + [ev_src[-1]]

    balance_available = bool(points)
    backfill = None
    if balance_available:
        y_max = max(p["b"] for p in points)
        if limit is not None and limit > 0:
            y_max = max(y_max, float(limit))
        # Real-time sampling starts at the bridge's first poll. For the part of
        # the current cycle before that, extend the curve backwards from the
        # synced per-request ledger, pinned to the first observed sample so
        # the derived prefix meets the real samples without a step. Marked
        # "hist" / "derived" (the GUI draws it dashed). Nothing is extended
        # across a cycle reset and earlier cycles are not reconstructed.
        t_first, b_first = points[0]["t"], points[0]["b"]
        cyc_start = cyc.get("start_ts")
        if rows and cyc_start is not None and x0 < t_first and cyc_start < t_first:
            bf_from = max(float(x0), float(cyc_start))
            before = sorted(
                (r for r in rows
                 if bf_from < r["t"] < t_first and float(r.get("c") or 0) > 0),
                key=lambda r: r["t"])
            total = sum(float(r["c"]) for r in before)
            by_t: dict[float, float] = {}
            for r in before:
                key = round(float(r["t"]), 3)
                by_t[key] = by_t.get(key, 0.0) + float(r["c"])
            bal = b_first + total
            hist = [{"t": round(bf_from, 3), "b": round(bal, 4), "k": "hist",
                     "derived": True}]
            for tt in sorted(by_t):
                bal -= by_t[tt]
                hist.append({"t": tt, "b": round(max(bal, 0.0), 4), "k": "hist",
                             "derived": True})
            points = hist + points
            backfill = {
                "from": _iso(bf_from),
                "to": _iso(t_first),
                "rows": len(before),
                "credits": round(total, 4),
                "start_balance": round(b_first + total, 4),
                "anchor": round(b_first, 4),
            }
        base_b = points[0]["b"]
        # When sampling started inside the selected range, the line starts at
        # the first real sample (or the derived prefix) instead of inventing
        # a flat balance before it.
        base_t = min(points[0]["t"], x1)
        for p in points:
            if p["t"] <= x0:
                base_b = p["b"]
                base_t = x0
        if st.get("remaining") is not None:
            points = points + [{"t": round(now, 3), "b": st["remaining"],
                                "k": "live", "derived": not live_ok}]
        base = {"t": round(base_t, 3), "b": round(base_b, 4), "k": "base",
                "derived": bool(backfill)}
        sliced = [p for p in points if p["t"] > x0 and p["t"] <= x1 + 1e-3]
        out_points, truncated = _thin(sliced, MAX_SNAPSHOT_POINTS)
        if sliced and out_points and out_points[-1] is not sliced[-1]:
            out_points.append(sliced[-1])
    else:
        base = {"t": round(x0, 3), "b": 0.0, "k": "base", "derived": True}
        cum = 0.0
        out_points = []
        for e in ev_src:
            if e["t"] <= x0:
                continue
            cum += e["c"]
            out_points.append({"t": e["t"], "b": round(cum, 4), "k": "use",
                               "c": e["c"], "m": e["m"], "derived": True})
        out_points, truncated = _thin(out_points, MAX_SNAPSHOT_POINTS)
        y_max = out_points[-1]["b"] if out_points else 0.0
    return {
        "mode": mode,
        "available": available,
        "row_count": row_count,
        "earliest": earliest,
        "latest": latest,
        "sync": status,
        "range": rng,
        "x0": round(x0, 3),
        "x1": round(x1, 3),
        "balance_available": balance_available,
        "unlimited": unlimited,
        "limit": limit,
        "allowance": float(limit) if (limit is not None and limit > 0) else None,
        "y_max": round(y_max, 4) if y_max else None,
        "base": base,
        "points": out_points,
        "backfill": backfill,
        "events": events,
        "rate_window_s": rate_w,
        "range_credits": range_credits,
        "range_requests": range_requests,
        "truncated": bool(truncated or ev_trunc),
        "tail_extra": 0.0,
        "topups": topups,
        "balance_start": _iso(first_t),
        "stale_ledger_ignored": stale_dropped,
    }


class QuotaTracker:
    """Polls the live balance, keeps a ledger and serves chart snapshots."""

    def __init__(self, path: Path = QUOTA_FILE, poll_interval: float = QUOTA_POLL_S,
                 fast_interval: float = QUOTA_FAST_POLL_S,
                 fetcher: Optional[Callable[[str], dict]] = None,
                 now: Optional[Callable[[], float]] = None,
                 history: Optional[UsageHistory] = None):
        self.path = Path(path)
        self.poll_interval = float(poll_interval)
        self.fast_interval = float(fast_interval)
        self._fetch = fetcher or self._default_fetch
        self._now = now or time.time
        self.history = history
        if history is not None and hasattr(history, "set_tail_probe"):
            history.set_tail_probe(self._tail_extra)
        self._lock = threading.RLock()
        self._poll_lock = threading.Lock()
        self.samples: list[dict] = []
        self._observed: Optional[dict] = None
        self._live_anchor: Optional[float] = None
        self._last_poll_attempt = 0.0
        self._last_kick = 0.0
        self._err_key: Optional[str] = None
        self._err_log_at = 0.0
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.state: dict = {
            "ok": False, "error": None, "error_kind": None, "latency_ms": None,
            "limit": None, "used": None, "remaining": None, "unlimited": False,
            "cycle_start": None, "cycle_end": None, "reset_at": None,
            "updated_at": None, "last_change_at": None,
        }
        self._load()

    # ---- persistence -----------------------------------------------------

    def _load(self) -> None:
        try:
            if not self.path.exists():
                return
            rows: list[dict] = []
            for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(raw, dict):
                    continue
                t = _num(raw.get("t"))
                credit = _num(raw.get("credit"))
                limit = _num(raw.get("limit"))
                if t is None or credit is None or limit is None:
                    continue
                since = _num(raw.get("since"))
                delta = _num(raw.get("delta"))
                row = {
                    "t": t, "since": since, "credit": credit, "limit": limit,
                    "cycle": str(raw.get("cycle") or ""), "delta": delta,
                }
                if _valid_sample(row):
                    rows.append(row)
            rows.sort(key=lambda r: r["t"])
            self.samples = rows[-MAX_SAMPLES:]
            if self.samples:
                tail = self.samples[-1]
                # Treat the persisted tail as the last observation so a change
                # that happened while the bridge was down is still recorded.
                self._observed = {
                    "t": tail["t"], "credit": tail["credit"],
                    "limit": tail["limit"], "cycle": tail["cycle"],
                }
                self.state.update(
                    limit=tail["limit"], used=tail["credit"],
                    unlimited=tail["limit"] < 0,
                    remaining=None if tail["limit"] < 0
                    else round(tail["limit"] - tail["credit"], 4),
                    cycle_start=tail["cycle"] or None,
                    last_change_at=tail["t"],
                )
        except Exception as exc:
            log(f"quota ledger load failed: {exc}", "WARN")

    def _write_sample(self, sample: dict, rewrite: bool = False) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if rewrite:
                tmp = self.path.with_suffix(self.path.suffix + ".tmp")
                tmp.write_text("".join(
                    json.dumps(s, ensure_ascii=False) + "\n" for s in self.samples),
                    encoding="utf-8")
                os.replace(tmp, self.path)
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
                return
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(sample, ensure_ascii=False) + "\n")
        except Exception as exc:
            log(f"quota ledger write failed: {exc}", "WARN")

    # ---- polling ---------------------------------------------------------

    def _default_fetch(self, api_key: str) -> dict:
        cookie = None
        try:
            cookie, _source = upstream.resolve_route_cookie(api_key, "*")
        except Exception:
            cookie = None
        return fetch_usage(api_key, route_cookie=cookie)

    def poll_once(self) -> bool:
        """Poll once. Returns True when the snapshot was refreshed."""
        with self._poll_lock:
            self._last_poll_attempt = self._now()
            key, _source = load_api_key()
            if not key:
                self._record_error("API Key not configured", "no_key")
                return False
            t0 = time.time()
            try:
                payload = self._fetch(key)
                usage = parse_usage(payload)
            except Exception as exc:
                self._record_error(str(exc) or exc.__class__.__name__, "api")
                return False
            latency_ms = int((time.time() - t0) * 1000)
            self._apply(usage, latency_ms)
            return True

    def _record_error(self, message: str, kind: str) -> None:
        with self._lock:
            self.state.update(ok=False, error=message[:300], error_kind=kind)
        if kind == "no_key":
            return
        now = self._now()
        key = f"{kind}:{message[:80]}"
        if key != self._err_key or now - self._err_log_at >= ERROR_LOG_INTERVAL_S:
            self._err_key = key
            self._err_log_at = now
            log(f"quota poll failed: {message[:200]}", "WARN")

    def _apply(self, usage: dict, latency_ms: int) -> None:
        now = self._now()
        credit = round(usage["credit"], 4)
        limit = round(usage["limit"], 4)
        cycle = usage.get("cycle_start") or ""
        if limit <= 0 and not cycle:
            # Transient upstream glitch (limit and credit both zeroed, empty
            # cycle): never let it overwrite the live state or the ledger.
            log(f"quota poll returned empty cycle/limit={limit:g}; ignored", "WARN")
            return
        sample: Optional[dict] = None
        with self._lock:
            if self._live_anchor is None:
                self._live_anchor = round(now, 3)
            prev = self._observed
            if prev is None:
                sample = {"t": round(now, 3), "since": None, "credit": credit,
                          "limit": limit, "cycle": cycle, "delta": None}
            elif (cycle != prev["cycle"] or abs(limit - prev["limit"]) > 1e-9
                  or abs(credit - prev["credit"]) > 1e-9):
                same_cycle = (cycle == prev["cycle"]
                              and abs(limit - prev["limit"]) <= 1e-9)
                delta = round(credit - prev["credit"], 4) if same_cycle else None
                sample = {"t": round(now, 3), "since": round(prev["t"], 3),
                          "credit": credit, "limit": limit, "cycle": cycle,
                          "delta": delta}
            self._observed = {"t": now, "credit": credit, "limit": limit, "cycle": cycle}
            if sample is not None:
                self.samples.append(sample)
                if len(self.samples) > MAX_SAMPLES:
                    self.samples = self.samples[-MAX_SAMPLES // 2:]
                    self._write_sample(sample, rewrite=True)
                else:
                    self._write_sample(sample)
            unlimited = limit < 0
            self.state.update(
                ok=True, error=None, error_kind=None, latency_ms=latency_ms,
                limit=limit, used=credit, unlimited=unlimited,
                remaining=None if unlimited else round(limit - credit, 4),
                cycle_start=_text(usage, "cycle_start"),
                cycle_end=_text(usage, "cycle_end"),
                reset_at=_text(usage, "reset_at"),
                updated_at=now,
            )
            if sample is not None:
                self.state["last_change_at"] = sample["t"]
            self._err_key = None
        if sample is not None:
            remaining = "unlimited" if unlimited else f"{limit - credit:.2f}"
            if sample["delta"] is None:
                log(f"quota series start credit={credit:g} limit={limit:g} "
                    f"remaining={remaining} cycle={cycle or '-'}")
            else:
                since = (now - sample["since"]) if sample["since"] is not None else 0.0
                log(f"quota change credit={credit:g} delta={sample['delta']:+g} "
                    f"remaining={remaining} observed_after={since:.1f}s")
            if self.history is not None and hasattr(self.history, "kick"):
                self.history.kick()

    def _tail_extra(self) -> float:
        """Credits the live balance shows beyond the synced ledger this cycle."""
        if self.history is None:
            return 0.0
        with self._lock:
            used = self.state.get("used")
            cycle_start = self.state.get("cycle_start")
        if used is None or not cycle_start:
            return 0.0
        cs_ts = parse_cn_time(cycle_start)
        if cs_ts is None:
            return 0.0
        total = sum(r["c"] for r in self.history.all_rows() if r["t"] >= cs_ts)
        return max(0.0, float(used) - total)

    # ---- background thread -----------------------------------------------

    def ensure_live(self, min_interval: float = 3.0) -> bool:
        """Poll the live meter if this process has no confirmed reading yet.

        Used by the GUI snapshot endpoint so a newly started / newly synced
        device never renders a stale persisted ledger tail as live balance.
        Failed attempts are throttled to avoid stacking blocking requests.
        """
        with self._lock:
            need = self._live_anchor is None or not self.state.get("ok")
            last_attempt = self._last_poll_attempt
        if not need:
            return True
        if (self._now() - last_attempt) < min_interval:
            return bool(self.state.get("ok"))
        return self.poll_once()

    def start(self) -> None:
        if self.history is not None:
            self.history.start()
        # Read the real-time meter before serving any GUI snapshot.
        try:
            self.poll_once()
        except Exception as exc:
            log(f"quota startup poll failed: {exc}", "WARN")
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="quota-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self.history is not None:
            self.history.stop()

    def kick(self) -> None:
        """Mark bridge activity: poll fast for a short while."""
        self._last_kick = self._now()
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:  # never let the poller die
                log(f"quota poller error: {exc}", "WARN")
            now = self._now()
            fast = (now - self._last_kick) <= QUOTA_FAST_WINDOW_S
            delay = self.fast_interval if fast else self.poll_interval
            self._wake.wait(delay)
            self._wake.clear()

    # ---- history helpers -------------------------------------------------

    def sync_history(self, full: bool = False) -> bool:
        if self.history is None:
            return False
        return self.history.run_sync(full=full)

    def history_status(self) -> dict:
        if self.history is None:
            return {
                "available": False, "row_count": 0, "earliest": None,
                "latest": None, "has_auth": False, "source": None,
                "synced_at": None, "full_synced_at": None, "ok": False,
                "error": None, "error_kind": None,
            }
        return self.history.status()

    # ---- read model ------------------------------------------------------

    def snapshot(self, range_key: str = DEFAULT_RANGE, now: Optional[float] = None) -> dict:
        """Return live state, burn/ETA metrics and the chart series."""
        rng = _normalize_range(range_key)
        now = float(now if now is not None else self._now())
        with self._lock:
            st = dict(self.state)
            all_samples = [dict(s) for s in self.samples if _valid_sample(s)]

        tail = all_samples[-1] if all_samples else None
        hist_rows = self.history.all_rows() if self.history is not None else []
        status = self.history_status()

        limit = st.get("limit") if st.get("limit") is not None else (tail["limit"] if tail else None)
        used = st.get("used") if st.get("used") is not None else (tail["credit"] if tail else None)
        unlimited = bool(st.get("unlimited")) or (limit is not None and limit < 0)
        remaining = None
        if limit is not None and used is not None and not unlimited:
            remaining = round(limit - used, 4)
        used_pct = round(used / limit * 100.0, 2) if (limit and used is not None and limit > 0) else None
        cyc = _cycle_info(st, tail)
        cs_ts = cyc.get("start_ts")
        if cs_ts is None:
            cs_ts = parse_cn_time(cyc.get("current"))

        with self._lock:
            live_anchor = self._live_anchor
        series = _series_live(rng, now, all_samples, hist_rows, st, cyc, status,
                              live_anchor=live_anchor, live_ok=bool(st.get("ok")))
        if hist_rows:
            extra = self._tail_extra()
            first_t = hist_rows[0]["t"]
            burn: dict[str, Optional[dict]] = {}
            for name, seconds in BURN_WINDOWS:
                burn[name] = _history_burn(hist_rows, now, seconds, extra, first_t)
        else:
            burn = {name: _window_burn(all_samples, now, seconds)
                    for name, seconds in BURN_WINDOWS}
        if all_samples:
            series_start = _iso(all_samples[0]["t"])
        elif hist_rows:
            series_start = _iso(hist_rows[0]["t"])
        else:
            series_start = None

        eta = _eta(remaining, burn, now, cyc.get("reset_ts"))
        cycle_pace: Optional[float] = None
        if cs_ts is not None and used is not None and limit and limit > 0:
            elapsed_h = (now - cs_ts) / 3600.0
            if elapsed_h * 3600.0 >= 60.0 and elapsed_h <= 24 * 92:
                cycle_pace = round(used / elapsed_h, 2)

        updated = st.get("updated_at")
        return {
            "ok": bool(st.get("ok")),
            "error": st.get("error"),
            "error_kind": st.get("error_kind"),
            "updated_at": _iso(updated),
            "updated_ts": updated,
            "age_s": round(max(0.0, now - updated), 1) if updated is not None else None,
            "latency_ms": st.get("latency_ms"),
            "range": rng,
            "window_start": series["x0"],
            "window_end": series["x1"],
            "cycle": {
                "current": cyc["current"],
                "start": cyc["start"],
                "end": cyc["end"],
                "reset_at": cyc["reset_at"],
                "start_ts": cyc["start_ts"],
                "reset_ts": cyc["reset_ts"],
            },
            "limit": limit,
            "used": used,
            "remaining": remaining,
            "unlimited": unlimited,
            "used_pct": used_pct,
            "last_change_at": _iso(st.get("last_change_at")),
            "burn": burn,
            "cycle_pace_per_hour": cycle_pace,
            "eta_s": eta["eta_s"],
            "eta_at": eta["eta_at"],
            "eta_basis": eta["eta_basis"],
            "eta_span_s": eta["eta_span_s"],
            "eta_crosses_cycle": bool(eta["eta_crosses_cycle"]),
            "poll_interval_s": self.poll_interval,
            "fast_interval_s": self.fast_interval,
            "fast_window_s": QUOTA_FAST_WINDOW_S,
            "ledger_count": len(all_samples),
            "series_start": series_start,
            "truncated": bool(series.get("truncated")),
            "history": series,
        }


def _text(usage: dict, key: str) -> Optional[str]:
    value = usage.get(key)
    return str(value) if value not in (None, "") else None
