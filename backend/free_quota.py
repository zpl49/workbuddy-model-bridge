"""Hy4 Flash free-quota tracker.

WorkBuddy only reports the free quota of ``hy4flash-free`` inside the
``usage.quota`` object of a chat completion response (``percent``,
``reset_at``, ``shared_models``). There is no account-level API for it: the
usage / resource / check-in endpoints return nothing about model free quota.

So the bridge keeps the latest sample locally and refreshes it two ways:

* every real request that returns ``usage.quota`` updates it immediately;
* a tiny 1-token probe request refreshes it only when needed: no sample yet,
  right after ``reset_at`` (the quota window rolled over) or on manual refresh.

Probes show up in the account request history, so they are deliberately NOT
periodic: while the quota window is unchanged the cached sample is reused
(any real ``hy4flash-free`` call refreshes it anyway). Probes are also rate
limited by a minimum gap.
"""
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .config import (FREE_QUOTA_ENABLED, FREE_QUOTA_FILE, FREE_QUOTA_MIN_GAP_S,
                     FREE_QUOTA_MODEL, FREE_QUOTA_PROBE_INTERVAL_S,
                     FREE_QUOTA_TTL_S)
from .credentials import load_api_key
from .util import log

_PROBE_PAYLOAD = {
    "model": FREE_QUOTA_MODEL,
    "messages": [{"role": "user", "content": "hi"}],
    "max_tokens": 1,
    "stream": True,
    "stream_options": {"include_usage": True},
}


def reset_ts_of(quota: Optional[dict]) -> Optional[float]:
    """Epoch seconds when the free-quota window resets, or None."""
    if not isinstance(quota, dict):
        return None
    raw = quota.get("reset_at")
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def default_probe() -> Optional[dict]:
    """Send a minimal request to the free model and return its quota object."""
    from . import translate, upstream

    key, _ = load_api_key()
    if not key:
        return None
    stream = upstream.open_stream(dict(_PROBE_PAYLOAD), timeout=30,
                                  session_key="free-quota-probe")
    try:
        for chunk in stream:
            if not isinstance(chunk, dict):
                continue
            quota = translate.quota_from_upstream(chunk.get("usage"))
            if quota:
                return quota
        return None
    finally:
        try:
            stream.close()
        except Exception:
            pass


class FreeQuotaTracker:
    """Persist the latest Hy4 free-quota sample and keep it fresh."""

    def __init__(self, path: Path = FREE_QUOTA_FILE,
                 probe_interval: float = FREE_QUOTA_PROBE_INTERVAL_S,
                 ttl: float = FREE_QUOTA_TTL_S,
                 min_gap: float = FREE_QUOTA_MIN_GAP_S,
                 enabled: bool = FREE_QUOTA_ENABLED,
                 prober: Optional[Callable[[], Optional[dict]]] = None,
                 now: Optional[Callable[[], float]] = None):
        self.path = Path(path)
        self.probe_interval = float(probe_interval)
        self.ttl = float(ttl)
        self.min_gap = float(min_gap)
        self.enabled = bool(enabled)
        self._probe = prober or default_probe
        self._now = now or time.time
        self._lock = threading.RLock()
        self._probe_lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._force_due = False
        self._quota: Optional[dict] = None
        self._sampled_at: Optional[float] = None
        self._source: Optional[str] = None
        self._last_attempt: float = 0.0
        self._fail_count = 0
        self._error: Optional[str] = None
        self._load()

    # ---- persistence -----------------------------------------------------

    def _load(self) -> None:
        try:
            if not self.path.exists():
                return
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            quota = data.get("quota")
            if isinstance(quota, dict) and quota:
                self._quota = quota
                sampled = data.get("sampled_at")
                self._sampled_at = float(sampled) if isinstance(sampled, (int, float)) else None
                self._source = data.get("source") if isinstance(data.get("source"), str) else None
        except Exception as exc:
            log(f"free quota cache load failed: {exc}", "WARN")

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "quota": self._quota,
                "sampled_at": self._sampled_at,
                "source": self._source,
            }
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception as exc:
            log(f"free quota cache write failed: {exc}", "WARN")

    # ---- read model ------------------------------------------------------

    def current(self) -> Optional[dict]:
        with self._lock:
            return dict(self._quota) if self._quota else None

    def meta(self) -> dict:
        with self._lock:
            sampled = self._sampled_at
            now = self._now()
            return {
                "sampled_at": sampled,
                "age_s": round(max(0.0, now - sampled), 1) if sampled is not None else None,
                "source": self._source,
                "error": self._error,
                "model": FREE_QUOTA_MODEL,
                "probe_interval_s": self.probe_interval,
                "enabled": self.enabled,
            }

    # ---- updates ---------------------------------------------------------

    def record(self, quota: Any, source: str = "request") -> bool:
        """Store a quota object observed from a response or a probe."""
        if not isinstance(quota, dict) or not quota:
            return False
        clean = {k: quota.get(k) for k in ("model", "percent", "reset_at", "shared_models")
                 if quota.get(k) is not None}
        if not clean:
            return False
        with self._lock:
            changed = clean != self._quota
            self._quota = clean
            self._sampled_at = self._now()
            self._source = source
            self._error = None
            self._fail_count = 0
            self._save()
        if changed:
            log(f"free quota updated source={source} model={clean.get('model')} "
                f"used={clean.get('percent')}% reset_at={clean.get('reset_at')}")
        return changed

    def _probe_once(self) -> bool:
        if not self._probe_lock.acquire(blocking=False):
            return False
        try:
            with self._lock:
                self._last_attempt = self._now()
                self._force_due = False
            try:
                quota = self._probe()
            except Exception as exc:
                with self._lock:
                    self._fail_count += 1
                    self._error = str(exc)[:200]
                    fails = self._fail_count
                if fails <= 1 or fails % 5 == 0:
                    log(f"free quota probe failed ({fails}x): {str(exc)[:160]}", "WARN")
                return False
            if not quota:
                with self._lock:
                    self._fail_count += 1
                    self._error = "upstream returned no quota object"
                return False
            return self.record(quota, "probe")
        finally:
            self._probe_lock.release()

    def refresh_now(self) -> bool:
        """Synchronously probe the upstream (used by manual refresh/tests)."""
        if not self.enabled:
            return False
        return self._probe_once()

    def kick(self) -> None:
        """Request a probe as soon as the minimum gap allows."""
        if not self.enabled:
            return
        self._force_due = True
        self._wake.set()

    def needs_probe(self, now: Optional[float] = None) -> bool:
        """Probe only when there is no sample, the window reset, or (when the
        upstream gives no reset_at) the fallback TTL elapsed."""
        now = self._now() if now is None else now
        with self._lock:
            if not self._quota:
                return True
            reset_ts = reset_ts_of(self._quota)
            if reset_ts is not None:
                return now >= reset_ts + 5.0
            sampled = self._sampled_at or 0.0
            return (now - sampled) >= self.ttl

    def maybe_refresh(self, max_age: Optional[float] = None) -> None:
        """Non-blocking: probe when the cached sample is missing, the quota
        window rolled over, or an explicit max_age elapsed."""
        if not self.enabled:
            return
        now = self._now()
        with self._lock:
            if max_age is not None:
                sampled = self._sampled_at
                stale = sampled is None or (now - sampled) >= float(max_age)
            else:
                stale = self.needs_probe(now)
            gap_ok = (now - self._last_attempt) >= self.min_gap
        if stale and gap_ok:
            self._force_due = True
            self._wake.set()

    # ---- background thread -----------------------------------------------

    def start(self) -> None:
        if not self.enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="free-quota-probe",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _next_delay(self) -> float:
        if not self.enabled:
            return 3600.0
        now = self._now()
        with self._lock:
            last = self._last_attempt
            force = self._force_due
            fails = self._fail_count
            quota = self._quota
            sampled = self._sampled_at or 0.0
        if force and (now - last) >= self.min_gap:
            return 0.0
        base = self.probe_interval * (2 ** min(fails, 4))
        if not quota:
            # Nothing cached yet: retry with backoff (cheap when no API key).
            due = last + base
        else:
            reset_ts = reset_ts_of(quota)
            if reset_ts is not None:
                # Next probe is right after the quota window rolls over.
                due = max(reset_ts + 5.0, last + self.min_gap)
                if fails:
                    due = max(due, last + base)
            else:
                due = last + max(self.probe_interval, self.ttl)
        if force:
            due = min(due, last + self.min_gap)
        return max(0.0, due - now)

    def _run(self) -> None:
        while not self._stop.is_set():
            delay = self._next_delay()
            if delay > 0:
                self._wake.wait(delay)
                self._wake.clear()
                continue
            try:
                self._probe_once()
            except Exception as exc:  # never let the thread die
                log(f"free quota probe thread error: {exc}", "WARN")
