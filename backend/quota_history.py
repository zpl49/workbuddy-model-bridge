"""Full per-request usage history from the WorkBuddy account usage page.

The API-Key metering endpoint only returns current-cycle totals. The usage
page (https://www.workbuddy.cn/profile/usage) is backed by a different API,
POST /billing/meter/get-user-request-usage, which lists every request with
its credit cost and timestamp. It is authenticated by the web session
cookies ``session`` and ``session_2`` (both are required).

This module keeps those cookies locally (state/quota-auth.json, mode 0600),
pages through the usage API for every window from the earliest selectable
date to now, and stores a deduplicated per-request ledger in
state/quota-history.jsonl.

Authentication is automatic: when no saved session is present (or the saved
one is rejected), the bridge sniffs local login state through
browser_cookies (WorkBuddy desktop app, Chrome/Edge/Brave/Chromium, Firefox,
and its own one-time login window), validates each candidate against the
usage API and keeps the first working one. A Cookie header can still be
pasted in the GUI as a fallback. Cookies are never logged and never sent
anywhere except www.workbuddy.cn.
"""
import http.client
import json
import os
import re
import socket
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

from . import browser_cookies
from .config import (LOGIN_BROWSER_TIMEOUT_S, QUOTA_AUTH_FILE,
                     QUOTA_CHROME_IMPORT, QUOTA_HISTORY_EARLIEST,
                     QUOTA_HISTORY_FILE, QUOTA_HISTORY_FULL_S,
                     QUOTA_HISTORY_OVERLAP_S, QUOTA_HISTORY_SYNC_S,
                     QUOTA_HISTORY_URL)
from .util import log

# WorkBuddy billing timestamps are Beijing time (UTC+8, no DST); parse them
# explicitly so the bridge is correct on machines in other timezones.
CN_TZ = timezone(timedelta(hours=8))
PAGE_SIZE = 1000
MAX_PAGES = 100
CHUNK_DAYS = 31
MAX_ROWS = 500000
COOKIE_NAMES = ("session", "session_2")
PROBE_TIMEOUT_S = 8.0


class UsageAuthError(RuntimeError):
    """The web session cookie is missing, expired or rejected (HTTP 401)."""


def parse_cn_time(text) -> Optional[float]:
    """Parse 'YYYY-MM-DD HH:MM:SS' (or date only) as Beijing time -> epoch."""
    if not text:
        return None
    s = str(text).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s[:19], fmt).replace(tzinfo=CN_TZ)
            return dt.timestamp()
        except ValueError:
            continue
    return None


def cn_datetime(ts: float) -> datetime:
    return datetime.fromtimestamp(float(ts), CN_TZ)


def _fmt_cn(dt: datetime) -> str:
    return dt.astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _num(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def parse_request_row(raw) -> Optional[dict]:
    """Normalize one usage-API row; returns None when the row is unusable.

    Everything the account API exposes is kept: request id, Beijing time,
    credit, model, client, app type, agent purpose and the (truncated) input
    text. Rows are keyed by ``requestId:epochSecond`` because the backend
    reuses one requestId for several distinct sub-requests with different
    timestamps and credits.
    """
    if not isinstance(raw, dict):
        return None
    rid = str(raw.get("requestId") or "").strip()
    t = parse_cn_time(raw.get("requestTime"))
    credit = _num(raw.get("credit"))
    if not rid or t is None:
        return None
    if credit is None:
        credit = 0.0
    rid = rid[:96]
    text = raw.get("inputTrunc") or raw.get("input") or ""
    text = re.sub(r"\s+", " ", str(text)).strip()[:200]
    return {
        "id": f"{rid}:{int(t)}",
        "r": rid,
        "t": round(t, 3),
        "c": round(float(credit), 4),
        "m": str(raw.get("model") or "")[:64],
        "cl": str(raw.get("client") or "")[:32],
        "ap": str(raw.get("appType") or "")[:24],
        "pu": str(raw.get("agentPurpose") or "")[:48],
        "in": text,
    }


def _row_id(row: dict) -> str:
    """Stable ledger key; migrates legacy rows keyed by bare requestId."""
    rid = str(row.get("id") or "")
    if ":" in rid:
        return rid
    t = _num(row.get("t"))
    return f"{rid[:96]}:{int(round(t))}" if t is not None else rid[:96]


def _ledger_row(raw) -> Optional[dict]:
    """Normalize a stored/parsed ledger row (fills missing optional fields)."""
    if not isinstance(raw, dict):
        return None
    rid = _row_id(raw)
    t = _num(raw.get("t"))
    c = _num(raw.get("c"))
    if not rid or t is None or c is None:
        return None
    return {
        "id": rid,
        "r": str(raw.get("r") or rid.split(":", 1)[0])[:96],
        "t": round(t, 3),
        "c": round(c, 4),
        "m": str(raw.get("m") or "")[:64],
        "cl": str(raw.get("cl") or "")[:32],
        "ap": str(raw.get("ap") or "")[:24],
        "pu": str(raw.get("pu") or "")[:48],
        "in": str(raw.get("in") or "")[:200],
    }


def default_caller(cookie: str, body: dict, timeout: float = 30.0,
                   ua: Optional[str] = None) -> tuple:
    """POST one JSON body to the usage API -> (http_status, text).

    ``ua`` must be the exact User-Agent of the browser the cookie came from:
    the session is bound to it and any other UA gets HTTP 401 invalid_token.
    """
    parts = urlsplit(QUOTA_HISTORY_URL)
    host = parts.hostname or "www.workbuddy.cn"
    path = parts.path or "/billing/meter/get-user-request-usage"
    if parts.query:
        path += "?" + parts.query
    origin = f"https://{host}"
    payload = json.dumps(body).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Cookie": cookie,
        "User-Agent": ua or browser_cookies.default_user_agent(),
        "X-Client-Platform": "web",
        "Language": "zh-CN",
        "Origin": origin,
        "Referer": origin + "/profile/usage",
        "Connection": "close",
    }
    if parts.scheme == "http":
        conn = http.client.HTTPConnection(host, parts.port or 80, timeout=timeout)
    else:
        conn = http.client.HTTPSConnection(
            host, parts.port or 443, timeout=timeout,
            context=ssl.create_default_context())
    try:
        conn.request("POST", path, body=payload, headers=headers)
        resp = conn.getresponse()
        status = resp.status
        text = resp.read(8 * 1024 * 1024).decode("utf-8", "replace")
    except (OSError, socket.timeout, ssl.SSLError, http.client.HTTPException) as exc:
        raise RuntimeError(f"usage api request failed: {exc}") from exc
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return status, text


def fetch_window(cookie: str, start: datetime, end: datetime,
                 page_size: int = PAGE_SIZE, max_pages: int = MAX_PAGES,
                 caller: Optional[Callable[[str, dict], tuple]] = None) -> list[dict]:
    """Fetch every per-request row in [start, end] (Beijing time)."""
    call = caller or default_caller
    rows: dict[str, dict] = {}
    token: Optional[str] = None
    for _page in range(max_pages):
        body = {
            "startTime": _fmt_cn(start),
            "endTime": _fmt_cn(end),
            "timezone": "Asia/Shanghai",
            "pageSize": page_size,
            "version": 2,
        }
        if token:
            body["pageToken"] = token
        try:
            status, text = call(cookie, body)
        except UsageAuthError:
            raise
        except Exception as exc:
            raise RuntimeError(f"usage api request failed: {exc}") from exc
        if status in (401, 403):
            raise UsageAuthError(
                "workbuddy.cn 后台登录态无效或已过期，请重新登录 workbuddy.cn 或点击「打开浏览器登录」")
        if status != 200:
            snippet = re.sub(r"\s+", " ", str(text or ""))[:120]
            raise RuntimeError(f"usage api HTTP {status}: {snippet}")
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise RuntimeError("usage api returned non-JSON body") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("usage api returned unexpected payload")
        if payload.get("code") not in (0, None):
            raise RuntimeError(
                f"usage api error code={payload.get('code')} msg={payload.get('msg', '')}")
        data = payload.get("data")
        if not isinstance(data, dict):
            break
        page_rows = data.get("data") or []
        if not isinstance(page_rows, list):
            break
        for raw in page_rows:
            row = parse_request_row(raw)
            if row and row["id"] not in rows:
                rows[row["id"]] = row
        next_token = data.get("nextPageToken")
        if not page_rows or not next_token or next_token == token:
            break
        token = str(next_token)
    return list(rows.values())


def normalize_cookie(raw) -> str:
    """Accept a pasted Cookie header and return the canonical header."""
    if not isinstance(raw, str):
        raise ValueError("Cookie 不能为空")
    s = raw.strip().strip('"\'')
    s = re.sub(r"\s+", " ", s.replace("\r", " ").replace("\n", " "))
    if s.lower().startswith("cookie:"):
        s = s[7:].strip()
    pairs: dict[str, str] = {}
    for part in s.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k in COOKIE_NAMES and v:
            pairs[k] = v
    missing = [k for k in COOKIE_NAMES if k not in pairs]
    if missing:
        raise ValueError(
            "Cookie 需同时包含 session 与 session_2（打开 workbuddy.cn 用量页，"
            "从开发者工具任一 /billing/ 请求的请求头中复制完整 Cookie）")
    return "; ".join(f"{k}={pairs[k]}" for k in COOKIE_NAMES)


# ---- local login-state import (all platforms) -----------------------------

def decrypt_chrome_cookie(host: str, encrypted: bytes, key_hex: Optional[str] = None) -> Optional[str]:
    """Backward-compatible wrapper around browser_cookies decryption."""
    try:
        return browser_cookies.decrypt_cookie_value(host, encrypted)
    except Exception:
        return None


def import_chrome_cookie(host: str = browser_cookies.HOST,
                         profile_dir: Optional[str] = None) -> Optional[str]:
    """Legacy name: return the first locally sniffed Cookie header, or None."""
    if profile_dir:
        from pathlib import Path
        store = browser_cookies.Store("chrome", "Chrome", "chromium",
                                      Path(profile_dir) / "Cookies",
                                      Path(profile_dir).parent)
        try:
            vals = browser_cookies._read_cookies(store, host)
        except Exception:
            return None
        return browser_cookies._header(vals)
    return browser_cookies.import_local_cookie(host)


# ---- history store + sync --------------------------------------------------

class UsageHistory:
    """Deduplicated per-request ledger plus background sync worker."""

    def __init__(self, path: Path = QUOTA_HISTORY_FILE,
                 auth_path: Path = QUOTA_AUTH_FILE,
                 meta_path: Optional[Path] = None,
                 caller: Optional[Callable[[str, dict], tuple]] = None,
                 chrome_importer: Optional[Callable[[], Optional[str]]] = None,
                 now: Optional[Callable[[], float]] = None,
                 earliest: str = QUOTA_HISTORY_EARLIEST,
                 sync_interval: float = QUOTA_HISTORY_SYNC_S,
                 full_interval: float = QUOTA_HISTORY_FULL_S,
                 overlap_s: float = QUOTA_HISTORY_OVERLAP_S,
                 page_size: int = PAGE_SIZE,
                 auto_import: bool = QUOTA_CHROME_IMPORT,
                 sniffer: Optional[Callable[[], tuple[list[tuple[str, str, str]], list[dict]]]] = None,
                 browser_launcher: Optional[Callable[[str], dict]] = None,
                 login_timeout: float = LOGIN_BROWSER_TIMEOUT_S,
                 kick_gap_s: float = 4.0,
                 settle_interval_s: float = 8.0,
                 settle_window_s: float = 300.0):
        self.path = Path(path)
        self.auth_path = Path(auth_path)
        self.meta_path = Path(meta_path) if meta_path else \
            self.path.with_name(self.path.stem + ".meta.json")
        self._caller = caller or default_caller
        # Legacy single-importer injection (tests); otherwise multi-source sniffing.
        self._chrome_importer = chrome_importer
        self._sniffer = sniffer or browser_cookies.sniff
        self._browser_launcher = browser_launcher or browser_cookies.launch_login_browser
        self.login_timeout = float(login_timeout)
        self._now = now or time.time
        self.earliest = str(earliest)
        self.sync_interval = float(sync_interval)
        self.full_interval = float(full_interval)
        self.overlap_s = float(overlap_s)
        self.page_size = int(page_size)
        self.auto_import = bool(auto_import)
        self._lock = threading.RLock()
        self.rows: dict[str, dict] = {}
        self._cookie: Optional[str] = None
        self._ua: Optional[str] = None
        self._auth_source: Optional[str] = None
        self.meta: dict = {
            "source": None, "synced_at": None, "cursor": None,
            "full_synced_at": None, "last_attempt_at": None,
            "error": None, "error_kind": None,
        }
        self._local_diag: list[dict] = []
        self._auto: dict = {"attempted_at": None, "source": None, "error": None}
        self._login: dict = {"state": "idle", "started_at": None, "browser": None,
                             "error": None, "profile_dir": None, "url": None, "pid": None}
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._login_thread: Optional[threading.Thread] = None
        self._force_full = False
        self._dirty = False
        self._settle_until = 0.0
        self._tail_probe: Optional[Callable[[], float]] = None
        self.kick_gap_s = float(kick_gap_s)
        self.settle_interval_s = float(settle_interval_s)
        self.settle_window_s = float(settle_window_s)
        self._load()

    # ---- persistence -------------------------------------------------

    def _load(self) -> None:
        try:
            if self.meta_path.exists():
                raw = json.loads(self.meta_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k in self.meta:
                        if k in raw:
                            self.meta[k] = raw[k]
        except Exception as exc:
            log(f"quota history meta load failed: {exc}", "WARN")
        try:
            if self.auth_path.exists():
                raw = json.loads(self.auth_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("cookie"):
                    try:
                        self._cookie = normalize_cookie(raw["cookie"])
                        self._auth_source = raw.get("source") or "manual"
                        ua = raw.get("ua")
                        self._ua = ua if isinstance(ua, str) and ua else None
                    except ValueError:
                        self._cookie = None
        except Exception as exc:
            log(f"quota auth load failed: {exc}", "WARN")
        try:
            if not self.path.exists():
                return
            with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        raw = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(raw, dict):
                        continue
                    row = _ledger_row(raw)
                    if row is None:
                        continue
                    self.rows[row["id"]] = row
            if len(self.rows) > MAX_ROWS:
                keep = sorted(self.rows.values(), key=lambda r: r["t"])[-MAX_ROWS:]
                self.rows = {r["id"]: r for r in keep}
        except Exception as exc:
            log(f"quota history load failed: {exc}", "WARN")

    def _write_meta(self) -> None:
        try:
            self.meta_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.meta_path.with_suffix(self.meta_path.suffix + ".tmp")
            tmp.write_text(json.dumps(self.meta, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.meta_path)
        except Exception as exc:
            log(f"quota history meta write failed: {exc}", "WARN")

    def save_auth(self, cookie: str, source: str = "manual",
                  ua: Optional[str] = None) -> None:
        norm = normalize_cookie(cookie)
        with self._lock:
            use_ua = ua if ua else self._ua
        payload = {"cookie": norm, "source": source, "saved_at": self._now()}
        if use_ua:
            payload["ua"] = use_ua
        self.auth_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.auth_path.with_suffix(self.auth_path.suffix + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False))
        finally:
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, self.auth_path)
        with self._lock:
            self._cookie = norm
            self._auth_source = source
            self._ua = use_ua

    def clear_auth(self) -> None:
        with self._lock:
            self._cookie = None
            self._ua = None
            self._auth_source = None
        try:
            if self.auth_path.exists():
                self.auth_path.unlink()
        except OSError:
            pass

    def _merge(self, rows: list[dict]) -> int:
        changed: list[dict] = []
        added_n = 0
        with self._lock:
            for raw in rows:
                row = _ledger_row(raw)
                if row is None:
                    continue
                rid = row["id"]
                old = self.rows.get(rid)
                if old is None:
                    self.rows[rid] = row
                    changed.append(row)
                    added_n += 1
                elif (abs(old["c"] - row["c"]) > 1e-4 or old["m"] != row["m"]
                      or (row["in"] and old.get("in") != row["in"])
                      or (row["cl"] and old.get("cl") != row["cl"])):
                    # Row was revised by the backend (settled credit, richer
                    # fields); append the newer version, last line wins on load.
                    self.rows[rid] = row
                    changed.append(row)
        if not changed:
            return 0
        self._append_rows(changed)
        return added_n

    def _append_rows(self, rows: list[dict]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except Exception as exc:
            log(f"quota history write failed: {exc}", "WARN")

    def _rewrite_all(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            rows = sorted(self.rows.values(), key=lambda r: (r["t"], r["id"]))
            with open(tmp, "w", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        except Exception as exc:
            log(f"quota history rewrite failed: {exc}", "WARN")

    def _apply_window(self, ws_ts: float, we_ts: float,
                      fetched: list[dict]) -> tuple[int, int]:
        """Replace the local rows of one synced window with the API snapshot.

        The usage API mutates a row while a request is still settling: the
        credit grows and ``requestTime`` is rounded/moved, so each version
        gets a different ``requestId:epochSecond`` key and a plain append-only
        merge keeps every intermediate version, inflating the ledger far
        above the live cycle usage. A fetched window is the complete truth
        for that range, so local rows in the window that are no longer
        returned, and older versions of a fetched requestId, are dropped.
        """
        rows: list[dict] = []
        for raw in fetched:
            row = _ledger_row(raw)
            if row is not None:
                rows.append(row)
        changed: list[dict] = []
        added = 0
        removed = 0
        with self._lock:
            if rows:
                keep_ids = {r["id"] for r in rows}
                keep_rids = {r["r"] for r in rows}
                for rid, row in list(self.rows.items()):
                    if rid in keep_ids:
                        continue
                    if ws_ts <= row["t"] <= we_ts or row["r"] in keep_rids:
                        del self.rows[rid]
                        removed += 1
            for row in rows:
                rid = row["id"]
                old = self.rows.get(rid)
                if old is None:
                    self.rows[rid] = row
                    changed.append(row)
                    added += 1
                elif (abs(old["c"] - row["c"]) > 1e-4 or old["m"] != row["m"]
                      or (row["in"] and old.get("in") != row["in"])
                      or (row["cl"] and old.get("cl") != row["cl"])):
                    self.rows[rid] = row
                    changed.append(row)
        if removed:
            self._rewrite_all()
        elif changed:
            self._append_rows(changed)
        return added, removed

    # ---- auth --------------------------------------------------------

    # ---- local login-state discovery ----------------------------------

    def _local_candidates(self) -> list[tuple[str, str, str, Optional[str]]]:
        """Sniff local login state -> [(source, label, cookie header, ua)]."""
        if not self.auto_import:
            return []
        if self._chrome_importer is not None:
            # Legacy single-importer injection.
            try:
                cookie = self._chrome_importer()
            except Exception as exc:
                log(f"local login import failed: {exc}", "WARN")
                return []
            if not cookie:
                return []
            try:
                return [("chrome", "Chrome", normalize_cookie(cookie), None)]
            except ValueError:
                return []
        try:
            cands, diags = self._sniffer()
        except Exception as exc:
            log(f"local login sniff failed: {exc}", "WARN")
            return []
        with self._lock:
            self._local_diag = diags
        out: list[tuple[str, str, str, Optional[str]]] = []
        for cand in cands:
            source, label, cookie = cand[0], cand[1], cand[2]
            ua = cand[3] if len(cand) > 3 else None
            try:
                out.append((source, label, normalize_cookie(cookie), ua))
            except ValueError:
                continue
        return out

    def _caller_for(self, ua: Optional[str], timeout: Optional[float] = None):
        """Bind ``ua`` (and optional timeout) to the default HTTP caller.

        Injected test callers pass through unchanged.
        """
        if self._caller is default_caller:
            t = float(timeout) if timeout is not None else 20.0
            return lambda cookie, body: default_caller(cookie, body, timeout=t, ua=ua)
        return self._caller

    def _probe_cookie(self, cookie: str, ua: Optional[str] = None) -> None:
        """One cheap usage-API call; raises UsageAuthError when rejected."""
        end = cn_datetime(self._now())
        start = end.replace(hour=0, minute=0, second=0, microsecond=0)
        fetch_window(cookie, start, end, page_size=5, max_pages=1,
                     caller=self._caller_for(ua, timeout=PROBE_TIMEOUT_S))

    def _import_valid_local(self) -> Optional[tuple[str, str, Optional[str]]]:
        """Return (cookie, source, ua) for the first local session accepted by the API."""
        rejected: list[str] = []
        for source, label, cookie, ua in self._local_candidates():
            try:
                self._probe_cookie(cookie, ua)
            except UsageAuthError:
                rejected.append(f"{label}: 登录态已过期")
                continue
            except Exception as exc:
                rejected.append(f"{label}: {str(exc)[:80]}")
                continue
            self.save_auth(cookie, source, ua=ua)
            return cookie, source, ua
        if rejected:
            log("local login candidates rejected: " + "; ".join(rejected[:3]), "WARN")
        return None

    def _no_auth_message(self) -> str:
        with self._lock:
            diags = list(self._local_diag)
        if not diags:
            return ("未检测到可用的本地登录态：请先在浏览器登录 workbuddy.cn，"
                    "或点击「打开浏览器登录」完成一次登录")
        parts = []
        for d in diags[:4]:
            status = d.get("status")
            if status == browser_cookies.STATUS_OK:
                parts.append(f"{d['label']}：登录态已过期")
            elif status == browser_cookies.STATUS_APP_BOUND:
                parts.append(f"{d['label']}：已登录但受系统级加密保护，无法自动读取")
            elif status == browser_cookies.STATUS_NO_SESSION:
                parts.append(f"{d['label']}：未登录 workbuddy.cn")
            else:
                parts.append(f"{d['label']}：{d.get('detail') or status}")
        return ("未检测到可用的本地登录态（" + "；".join(parts)
                + "）。可点击「打开浏览器登录」完成一次登录，之后会自动同步")

    def _resolve_cookie(self, fresh: Optional[str] = None) -> tuple[str, str, Optional[str]]:
        if fresh:
            return fresh, self._auth_source or "manual", self._ua
        with self._lock:
            cookie, source, ua = self._cookie, self._auth_source, self._ua
        if cookie:
            return cookie, source or "file", ua
        imported = self._import_valid_local()
        if imported:
            return imported
        raise UsageAuthError(self._no_auth_message())

    def validate_cookie(self, raw_cookie: str) -> str:
        """Normalize + verify a Cookie header against the usage API.

        A pasted cookie comes from an unknown browser, and the API accepts only
        the exact User-Agent that created the session, so try each locally
        detectable UA and remember the one that works for save_auth().
        """
        cookie = normalize_cookie(raw_cookie)
        last_exc: Optional[Exception] = None
        for ua in browser_cookies.ua_candidates():
            try:
                self._probe_cookie(cookie, ua)
            except UsageAuthError as exc:
                last_exc = exc
                continue
            except Exception:
                raise
            with self._lock:
                self._ua = ua
            return cookie
        with self._lock:
            self._ua = None
        raise ValueError(str(last_exc or "workbuddy.cn 后台登录态无效或已过期"))

    def _set_error(self, message: str, kind: str) -> None:
        with self._lock:
            self.meta["error"] = str(message)[:300]
            self.meta["error_kind"] = kind
            self.meta["last_attempt_at"] = self._now()
        self._write_meta()
        log(f"quota history sync failed ({kind}): {str(message)[:200]}", "WARN")

    # ---- sync --------------------------------------------------------

    def _windows(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        out = []
        cur = start
        while cur <= end:
            nxt = min(end, cur + timedelta(days=CHUNK_DAYS) - timedelta(seconds=1))
            out.append((cur, nxt))
            cur = nxt + timedelta(seconds=1)
        return out

    def sync(self, full: bool = False, cookie: Optional[str] = None) -> bool:
        """Fetch new usage rows. Never raises; errors are stored in meta."""
        with self._lock:
            self.meta["last_attempt_at"] = self._now()
            self._dirty = False
        try:
            self._sync_inner(full, cookie)
            return True
        except UsageAuthError as exc:
            self._set_error(str(exc), "auth")
        except Exception as exc:
            self._set_error(str(exc) or exc.__class__.__name__, "api")
        return False

    def _sync_inner(self, full: bool, fresh_cookie: Optional[str]) -> None:
        now = self._now()
        cookie, source, ua = self._resolve_cookie(fresh_cookie)
        earliest_ts = parse_cn_time(self.earliest + " 00:00:00")
        if earliest_ts is None:
            earliest_ts = parse_cn_time("2025-12-01 00:00:00")
        with self._lock:
            cursor = self.meta.get("cursor")
        is_full = bool(full or cursor is None)
        if is_full or cursor is None:
            start_ts = earliest_ts
        else:
            start_ts = max(earliest_ts, min(float(cursor) - self.overlap_s,
                                            now - self.overlap_s))
        start_dt = cn_datetime(start_ts)
        end_dt = cn_datetime(now)
        got_rows = 0
        added = 0
        removed = 0
        refreshed = False
        for ws, we in self._windows(start_dt, end_dt):
            try:
                fetched = fetch_window(cookie, ws, we, page_size=self.page_size,
                                       caller=self._caller_for(ua))
            except UsageAuthError:
                if fresh_cookie or refreshed:
                    raise
                # Session may have been renewed in a local browser; sniff once and retry.
                imported = self._import_valid_local()
                if not imported or imported[0] == cookie:
                    raise
                cookie, source, ua = imported
                refreshed = True
                fetched = fetch_window(cookie, ws, we, page_size=self.page_size,
                                       caller=self._caller_for(ua))
            got_rows += len(fetched)
            win_added, win_removed = self._apply_window(
                ws.timestamp(), we.timestamp(), fetched)
            added += win_added
            removed += win_removed
        with self._lock:
            self.meta.update(source=source, cursor=now, synced_at=now,
                             error=None, error_kind=None)
            if is_full:
                self.meta["full_synced_at"] = now
            self._write_meta()
            total = len(self.rows)
        log(f"quota history synced: {'full' if is_full else 'incremental'} "
            f"rows={got_rows} new={added} removed={removed} total={total} "
            f"window={_fmt_cn(start_dt)}..{_fmt_cn(end_dt)} source={source}")

    def kick(self, full: bool = False) -> None:
        if full:
            self._force_full = True
        self._dirty = True
        self._settle_until = self._now() + self.settle_window_s
        self._wake.set()

    def set_tail_probe(self, fn: Optional[Callable[[], float]]) -> None:
        """``fn()`` returns credits the live balance shows but the ledger lacks."""
        self._tail_probe = fn

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="quota-history", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                now = self._now()
                last = self.meta.get("last_attempt_at")
                full_at = self.meta.get("full_synced_at")
                err_kind = self.meta.get("error_kind")
                interval = self.sync_interval
                if err_kind == "auth":
                    interval = max(120.0, self.sync_interval)
                elif self.meta.get("error"):
                    interval = max(30.0, self.sync_interval)
                need_full = (self._force_full or full_at is None
                             or (now - float(full_at)) >= self.full_interval)
                due = (last is None and not self.meta.get("error")) or \
                    (last is not None and (now - float(last)) >= interval) or \
                    bool(self._force_full)
                settling = last is not None and now < self._settle_until
                pending = self._pending_tail() if settling else 0.0
                if not due and settling:
                    # Live balance just moved: pull freshly listed rows quickly
                    # and keep re-checking until the ledger catches up with the
                    # balance (backend rows can settle a little after the drop).
                    gap = now - float(last)
                    if pending > 0.5:
                        due = gap >= self.settle_interval_s
                    else:
                        due = self._dirty and gap >= self.kick_gap_s
                if due:
                    self._dirty = False
                    self._force_full = False
                    self.sync(full=need_full)
                    continue
                wait = interval - (now - float(last or now))
                if settling:
                    wait = min(wait, self.settle_interval_s if pending > 0.5
                               else self.kick_gap_s)
                self._wake.wait(max(0.02, min(wait, 15.0)))
                self._wake.clear()
            except Exception as exc:  # never let the worker die
                log(f"quota history worker error: {exc}", "WARN")
                self._wake.wait(15.0)
                self._wake.clear()

    def _pending_tail(self) -> float:
        if self._tail_probe is None:
            return 0.0
        try:
            return float(self._tail_probe() or 0.0)
        except Exception:
            return 0.0

    # ---- read model --------------------------------------------------

    def all_rows(self) -> list[dict]:
        with self._lock:
            rows = list(self.rows.values())
        rows.sort(key=lambda r: (r["t"], r["id"]))
        return rows

    def account_stats(self, from_ts: Optional[float] = None,
                      to_ts: Optional[float] = None,
                      recent_limit: int = 300) -> dict:
        """Aggregate the synced account ledger over [from_ts, to_ts].

        Every figure comes from the account usage API (credits, models,
        clients, input snippets), never from the bridge's own request log.
        """
        rows = self.all_rows()
        in_win = [r for r in rows
                  if (from_ts is None or r["t"] >= from_ts)
                  and (to_ts is None or r["t"] <= to_ts)]
        total_c = round(sum(r["c"] for r in in_win), 4)
        pos = [r for r in in_win if r["c"] > 0]
        peak = max(pos, key=lambda r: r["c"]) if pos else None
        by_model: dict[str, dict] = {}
        by_client: dict[str, dict] = {}
        for r in in_win:
            name = r.get("m") or "unknown"
            m = by_model.setdefault(name, {"model": name, "requests": 0,
                                           "credits": 0.0, "last_t": r["t"]})
            m["requests"] += 1
            m["credits"] += r["c"]
            if r["t"] > m["last_t"]:
                m["last_t"] = r["t"]
            cl = r.get("cl") or r.get("ap") or "未知客户端"
            c = by_client.setdefault(cl, {"client": cl, "requests": 0, "credits": 0.0})
            c["requests"] += 1
            c["credits"] += r["c"]
        models = []
        for m in by_model.values():
            m["credits"] = round(m["credits"], 4)
            m["avg_credit"] = round(m["credits"] / m["requests"], 4) if m["requests"] else 0.0
            m["share_pct"] = round(m["credits"] / total_c * 100, 2) if total_c > 0 else 0.0
            m["last_ts"] = _iso(m.pop("last_t"))
            models.append(m)
        models.sort(key=lambda m: (-m["credits"], -m["requests"], m["model"]))
        clients = []
        for c in by_client.values():
            c["credits"] = round(c["credits"], 4)
            clients.append(c)
        clients.sort(key=lambda c: (-c["requests"], -c["credits"]))
        recent = in_win[-recent_limit:] if recent_limit and recent_limit > 0 else []
        st = self.status()
        return {
            "source": "account",
            "window_start": from_ts,
            "window_end": to_ts,
            "total_requests": len(in_win),
            "total_credits": total_c,
            "avg_credit": round(total_c / len(in_win), 4) if in_win else 0.0,
            "max_credit": round(peak["c"], 4) if peak else 0.0,
            "max_credit_model": peak.get("m") if peak else None,
            "max_credit_ts": _iso(peak["t"]) if peak else None,
            "model_count": len(models),
            "client_count": len(clients),
            "first_ts": _iso(in_win[0]["t"]) if in_win else None,
            "last_ts": _iso(in_win[-1]["t"]) if in_win else None,
            "synced_at": st.get("synced_at"),
            "full_synced_at": st.get("full_synced_at"),
            "sync_error": st.get("error"),
            "sync_error_kind": st.get("error_kind"),
            "by_model": models,
            "by_client": clients,
            "recent": [
                {"request_id": r.get("r") or r["id"], "ts": _iso(r["t"]),
                 "model": r.get("m") or "", "credit": r["c"],
                 "client": r.get("cl") or "", "app": r.get("ap") or "",
                 "purpose": r.get("pu") or "", "input": r.get("in") or ""}
                for r in recent
            ],
            "recent_total": len(in_win),
            "truncated": len(in_win) > len(recent),
        }

    def status(self) -> dict:
        rows = self.all_rows()
        with self._lock:
            meta = dict(self.meta)
            has_auth = bool(self._cookie)
            source = self._auth_source or meta.get("source")
        with self._lock:
            local_sources = list(self._local_diag)
            auto = dict(self._auto)
            login = dict(self._login)
        return {
            "available": bool(rows),
            "row_count": len(rows),
            "earliest": _iso(rows[0]["t"]) if rows else None,
            "latest": _iso(rows[-1]["t"]) if rows else None,
            "has_auth": has_auth,
            "source": source,
            "synced_at": _iso(meta.get("synced_at")),
            "full_synced_at": _iso(meta.get("full_synced_at")),
            "ok": bool(meta.get("synced_at")) and not meta.get("error"),
            "error": meta.get("error"),
            "error_kind": meta.get("error_kind"),
            "local_sources": local_sources,
            "auto": auto,
            "login": login,
        }

    def run_sync(self, full: bool = False) -> bool:
        """Public helper used by HTTP endpoints."""
        return self.sync(full=full)

    def set_cookie_and_sync(self, raw_cookie: str, source: str = "manual") -> None:
        """Validate, persist and run a full backfill with a new cookie."""
        cookie = self.validate_cookie(raw_cookie)
        self.save_auth(cookie, source)
        if not self.sync(full=True, cookie=cookie):
            raise RuntimeError(self.meta.get("error") or "history sync failed")

    def import_chrome_and_sync(self) -> None:
        """Legacy alias: auto-detect local login state and backfill history."""
        imported = self._import_valid_local()
        if not imported:
            raise ValueError(self._no_auth_message())
        cookie, _source, _ua = imported
        if not self.sync(full=True, cookie=cookie):
            raise RuntimeError(self.meta.get("error") or "history sync failed")

    # ---- zero-config connect + one-time browser login ------------------

    def auto_connect(self) -> dict:
        """Sniff local login state, validate, persist and backfill. Never raises."""
        attempted = self._now()
        with self._lock:
            self._auto["attempted_at"] = attempted
        if self.auto_import:
            imported = self._import_valid_local()
            if imported:
                cookie, source, _ua = imported
                with self._lock:
                    self._auto.update(source=source, error=None)
                if self.sync(full=True, cookie=cookie):
                    return {"ok": True, "source": source, "error": None,
                            "sources": list(self._local_diag)}
                err = self.meta.get("error") or "history sync failed"
                with self._lock:
                    self._auto["error"] = err
                return {"ok": False, "source": source, "error": err,
                        "sources": list(self._local_diag)}
        if self._cookie:
            if self.sync(full=True):
                with self._lock:
                    self._auto.update(source=self._auth_source, error=None)
                return {"ok": True, "source": self._auth_source, "error": None,
                        "sources": list(self._local_diag)}
            err = self.meta.get("error") or "history sync failed"
            with self._lock:
                self._auto["error"] = err
            return {"ok": False, "source": self._auth_source, "error": err,
                    "sources": list(self._local_diag)}
        err = self._no_auth_message()
        with self._lock:
            self._auto["error"] = err
        return {"ok": False, "source": None, "error": err,
                "sources": list(self._local_diag)}

    def refresh_sources(self) -> dict:
        """Re-scan local login state for the GUI (no API calls)."""
        diags = browser_cookies.diagnose_sources()
        with self._lock:
            self._local_diag = diags
            login = dict(self._login)
            auto = dict(self._auto)
        return {"sources": diags, "login": login, "auto": auto,
                "has_auth": bool(self._cookie), "source": self._auth_source}

    def login_state(self) -> dict:
        with self._lock:
            return dict(self._login)

    def start_browser_login(self) -> dict:
        """Open the dedicated login browser; watcher saves the session when detected.

        A ``waiting`` state whose browser process has already exited (user closed
        the window, or Chrome crashed) never blocks opening a fresh window.
        """
        stale_pid = None
        with self._lock:
            if self._login.get("state") == "waiting":
                old_pid = self._login.get("pid")
                started = float(self._login.get("started_at") or 0)
                if ((old_pid and browser_cookies.pid_alive(old_pid)) or
                        (not old_pid and self._now() - started < 20.0)):
                    return dict(self._login)
                stale_pid = old_pid
            self._login = {
                "state": "waiting", "started_at": self._now(), "browser": None,
                "error": None, "profile_dir": None, "pid": None,
                "url": browser_cookies.DEFAULT_LOGIN_URL,
            }
        if stale_pid:
            browser_cookies.close_browser(stale_pid)
        try:
            info = self._browser_launcher(browser_cookies.DEFAULT_LOGIN_URL)
        except Exception as exc:
            with self._lock:
                self._login.update(state="failed", error=str(exc)[:200])
            return dict(self._login)
        with self._lock:
            self._login.update(browser=info.get("browser"),
                               profile_dir=info.get("profile_dir"),
                               pid=info.get("pid"), ua=info.get("ua"))
        t = threading.Thread(target=self._login_watch, args=(info, self._login),
                             daemon=True, name="quota-login-watch")
        self._login_thread = t
        t.start()
        return self.login_state()

    def _login_watch(self, info: dict, login_ref: Optional[dict] = None) -> None:
        if login_ref is None:
            login_ref = self._login
        pid = info.get("pid")
        deadline = self._now() + self.login_timeout
        grace_until = time.monotonic() + 3.0
        profile = (Path(info["profile_dir"]) if info.get("profile_dir")
                   else browser_cookies.login_profile_dir())
        closed_checks = 0
        while self._now() < deadline and not self._stop.is_set():
            self._stop.wait(1.5)
            if self._login is not login_ref:
                # Superseded by a newer login attempt; do not touch its state.
                return
            # A Chrome launcher can exit right after handing the window to an
            # already-running browser process; DevTools reachability is the
            # authoritative signal that the login window is still alive.
            cdp_ok = browser_cookies._cdp_reachable(profile, timeout=0.8)
            alive = bool(browser_cookies.pid_alive(pid) or cdp_ok)
            if not alive and time.monotonic() < grace_until:
                continue
            # While the window is open, only use CDP: reading the cookie DB on
            # every poll triggers macOS Keychain prompts mid-login.
            header, entry = browser_cookies.sniff_login_profile(allow_db=not alive)
            if not header:
                if not alive:
                    closed_checks += 1
                    if closed_checks == 1:
                        # Give Chrome a moment to flush its cookie DB on close.
                        self._stop.wait(1.2)
                        continue
                    header, entry = browser_cookies.sniff_login_profile(allow_db=True)
                    if not header:
                        with self._lock:
                            self._login.update(state="failed", pid=pid,
                                               error="登录窗口已关闭，未检测到 workbuddy.cn 登录态")
                        return
                else:
                    closed_checks = 0
                    continue
            else:
                closed_checks = 0
            ua = (entry or {}).get("ua") or info.get("ua")
            try:
                cookie = normalize_cookie(header)
                self._probe_cookie(cookie, ua)
            except Exception as exc:
                msg = (f"已读取 Cookie，上游校验暂未通过：{str(exc)[:90]}"
                       if isinstance(exc, UsageAuthError) else str(exc)[:120])
                with self._lock:
                    self._login["detail"] = msg
                continue
            self.save_auth(cookie, "browser", ua=ua)
            browser_cookies.close_browser(pid)
            ok = self.sync(full=True, cookie=cookie)
            err = None if ok else (self.meta.get("error") or "history sync failed")
            with self._lock:
                self._login.update(state="done" if ok else "failed", error=err)
                self._auto.update(attempted_at=self._now(), source="browser", error=err)
            log(f"login window connected: ok={ok} source=browser")
            return
        browser_cookies.close_browser(pid)
        with self._lock:
            self._login.update(state="failed", error="等待登录超时，请重试")
