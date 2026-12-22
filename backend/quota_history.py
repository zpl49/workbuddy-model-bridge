"""Full per-request usage history from the WorkBuddy account usage page.

The API-Key metering endpoint only returns current-cycle totals. The usage
page (https://www.workbuddy.cn/profile/usage) is backed by a different API,
POST /billing/meter/get-user-request-usage, which lists every request with
its credit cost and timestamp. It is authenticated by the web session
cookies ``session`` and ``session_2`` (both are required).

This module keeps those cookies locally (state/quota-auth.json, mode 0600),
pages through the usage API for every window from the earliest selectable
date to now, and stores a deduplicated per-request ledger in
state/quota-history.jsonl. On macOS a fresh cookie can be imported from the
local Chrome profile (Keychain "Chrome Safe Storage" + AES-128-CBC, the
scheme Chrome itself uses) so the history self-heals while the user stays
logged in to workbuddy.cn in Chrome; a Cookie header can also be pasted in
the GUI. Cookies are never logged and never sent anywhere except
www.workbuddy.cn.
"""
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

from .config import (QUOTA_AUTH_FILE, QUOTA_CHROME_IMPORT,
                     QUOTA_HISTORY_EARLIEST, QUOTA_HISTORY_FILE,
                     QUOTA_HISTORY_FULL_S, QUOTA_HISTORY_OVERLAP_S,
                     QUOTA_HISTORY_SYNC_S, QUOTA_HISTORY_URL)
from .util import log

# WorkBuddy billing timestamps are Beijing time (UTC+8, no DST); parse them
# explicitly so the bridge is correct on machines in other timezones.
CN_TZ = timezone(timedelta(hours=8))
CHROME_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
             "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36")
PAGE_SIZE = 1000
MAX_PAGES = 100
CHUNK_DAYS = 31
MAX_ROWS = 500000
COOKIE_NAMES = ("session", "session_2")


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
    """Normalize one usage-API row; returns None when the row is unusable."""
    if not isinstance(raw, dict):
        return None
    rid = str(raw.get("requestId") or "").strip()
    t = parse_cn_time(raw.get("requestTime"))
    credit = _num(raw.get("credit"))
    if not rid or t is None:
        return None
    if credit is None:
        credit = 0.0
    return {
        "id": rid[:96],
        "t": round(t, 3),
        "c": round(float(credit), 4),
        "m": str(raw.get("model") or "")[:64],
    }


def default_caller(cookie: str, body: dict, timeout: float = 30.0) -> tuple:
    """POST one JSON body to the usage API -> (http_status, text)."""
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
        "User-Agent": CHROME_UA,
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
                "workbuddy.cn 后台登录态无效或已过期，请重新登录后在卡片中更新 Cookie 或从 Chrome 读取")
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


# ---- optional Chrome cookie import (macOS) --------------------------------

_CHROME_KEY: dict = {}


def _chrome_safe_storage_key() -> str:
    if "key" in _CHROME_KEY:
        return _CHROME_KEY["key"]
    pw = subprocess.check_output(
        ["security", "find-generic-password", "-s", "Chrome Safe Storage", "-w"],
        timeout=8).strip()
    key = hashlib.pbkdf2_hmac("sha1", pw, b"saltysalt", 1003, 16).hex()
    _CHROME_KEY["key"] = key
    return key


def decrypt_chrome_cookie(host: str, encrypted: bytes, key_hex: Optional[str] = None) -> Optional[str]:
    """Decrypt a Chromium v10/v11 macOS cookie value (AES-128-CBC)."""
    if not encrypted or encrypted[:3] not in (b"v10", b"v11"):
        return None
    key_hex = key_hex or _chrome_safe_storage_key()
    proc = subprocess.run(
        ["openssl", "enc", "-d", "-aes-128-cbc", "-K", key_hex,
         "-iv", (b" " * 16).hex(), "-nopad"],
        input=bytes(encrypted[3:]), capture_output=True, timeout=10)
    if proc.returncode != 0 or not proc.stdout:
        return None
    out = proc.stdout
    pad = out[-1]
    if not 1 <= pad <= 16 or out[-pad:] != bytes([pad]) * pad:
        return None
    out = out[:-pad]
    # Chromium >= 130 binds cookies to their host with a SHA-256 prefix.
    prefix = hashlib.sha256(host.encode()).digest()
    if len(out) >= 32 and out[:32] == prefix:
        out = out[32:]
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return None


def import_chrome_cookie(host: str = "www.workbuddy.cn",
                         profile_dir: Optional[str] = None) -> Optional[str]:
    """Read workbuddy.cn session cookies from the local Chrome profile (macOS)."""
    if sys.platform != "darwin":
        raise RuntimeError("自动读取 Chrome 登录态仅支持 macOS，请手动粘贴 Cookie")
    base = Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
    if profile_dir:
        profiles = [Path(profile_dir)]
    else:
        profiles = []
        if (base / "Default").is_dir():
            profiles.append(base / "Default")
        profiles.extend(sorted(p for p in base.glob("Profile *") if p.is_dir()))
        profiles.extend(sorted(p for p in base.glob("Guest Profile") if p.is_dir()))
    for prof in profiles:
        db = prof / "Cookies"
        if not db.exists():
            continue
        tmpd = tempfile.mkdtemp(prefix="wb-quota-chrome-")
        rows = []
        try:
            shutil.copy2(db, os.path.join(tmpd, "Cookies"))
            for suffix in ("-journal", "-wal"):
                side = Path(str(db) + suffix)
                if side.exists():
                    shutil.copy2(side, os.path.join(tmpd, "Cookies" + suffix))
            con = sqlite3.connect(os.path.join(tmpd, "Cookies"))
            try:
                rows = con.execute(
                    "select host_key, name, encrypted_value, last_update_utc "
                    "from cookies where host_key = ? and name in ('session', 'session_2')",
                    (host,)).fetchall()
            finally:
                con.close()
        except Exception:
            continue
        finally:
            shutil.rmtree(tmpd, ignore_errors=True)
        if not rows:
            continue
        try:
            key = _chrome_safe_storage_key()
        except Exception as exc:
            raise RuntimeError(f"无法读取 Chrome Safe Storage 密钥: {exc}") from exc
        vals: dict[str, str] = {}
        stamp: dict[str, float] = {}
        for h, name, enc, upd in rows:
            v = decrypt_chrome_cookie(h, enc, key)
            if v:
                vals[name] = v
                stamp[name] = float(upd or 0)
        if all(k in vals for k in COOKIE_NAMES):
            return "; ".join(f"{k}={vals[k]}" for k in COOKIE_NAMES)
    return None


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
                 auto_import: bool = QUOTA_CHROME_IMPORT):
        self.path = Path(path)
        self.auth_path = Path(auth_path)
        self.meta_path = Path(meta_path) if meta_path else \
            self.path.with_name(self.path.stem + ".meta.json")
        self._caller = caller or default_caller
        self._chrome_importer = chrome_importer if chrome_importer is not None \
            else import_chrome_cookie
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
        self._auth_source: Optional[str] = None
        self.meta: dict = {
            "source": None, "synced_at": None, "cursor": None,
            "full_synced_at": None, "last_attempt_at": None,
            "error": None, "error_kind": None,
        }
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._force_full = False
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
                    rid = str(raw.get("id") or "")
                    t = _num(raw.get("t"))
                    c = _num(raw.get("c"))
                    if not rid or t is None or c is None:
                        continue
                    self.rows[rid] = {"id": rid[:96], "t": round(t, 3),
                                      "c": round(c, 4), "m": str(raw.get("m") or "")[:64]}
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

    def save_auth(self, cookie: str, source: str = "manual") -> None:
        norm = normalize_cookie(cookie)
        payload = {"cookie": norm, "source": source, "saved_at": self._now()}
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

    def clear_auth(self) -> None:
        with self._lock:
            self._cookie = None
            self._auth_source = None
        try:
            if self.auth_path.exists():
                self.auth_path.unlink()
        except OSError:
            pass

    def _merge(self, rows: list[dict]) -> int:
        added: list[dict] = []
        with self._lock:
            for row in rows:
                rid = row["id"]
                if rid not in self.rows:
                    self.rows[rid] = row
                    added.append(row)
        if not added:
            return 0
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                for row in added:
                    fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except Exception as exc:
            log(f"quota history write failed: {exc}", "WARN")
        return len(added)

    # ---- auth --------------------------------------------------------

    def _try_chrome(self) -> Optional[str]:
        if not self.auto_import or sys.platform != "darwin":
            return None
        try:
            cookie = self._chrome_importer()
        except Exception as exc:
            log(f"quota history chrome import failed: {exc}", "WARN")
            return None
        if not cookie:
            return None
        try:
            return normalize_cookie(cookie)
        except ValueError:
            return None

    def _resolve_cookie(self, fresh: Optional[str] = None) -> tuple[str, str]:
        if fresh:
            return fresh, self._auth_source or "manual"
        with self._lock:
            cookie, source = self._cookie, self._auth_source
        if cookie:
            return cookie, source or "file"
        imported = self._try_chrome()
        if imported:
            self.save_auth(imported, "chrome")
            return imported, "chrome"
        raise UsageAuthError(
            "未配置后台登录态：请先在 Chrome 登录 workbuddy.cn，或在卡片「后台登录态」粘贴 Cookie")

    def validate_cookie(self, raw_cookie: str) -> str:
        """Normalize + verify a Cookie header against the usage API."""
        cookie = normalize_cookie(raw_cookie)
        end = cn_datetime(self._now())
        start = end.replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            fetch_window(cookie, start, end, page_size=5, max_pages=1,
                         caller=self._caller)
        except UsageAuthError as exc:
            raise ValueError(str(exc)) from exc
        return cookie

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
        cookie, source = self._resolve_cookie(fresh_cookie)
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
        refreshed = False
        for ws, we in self._windows(start_dt, end_dt):
            try:
                fetched = fetch_window(cookie, ws, we, page_size=self.page_size,
                                       caller=self._caller)
            except UsageAuthError:
                if fresh_cookie or refreshed:
                    raise
                # Session may have been renewed in Chrome; import once and retry.
                imported = self._try_chrome()
                if not imported or imported == cookie:
                    raise
                self.save_auth(imported, "chrome")
                cookie, source = imported, "chrome"
                refreshed = True
                fetched = fetch_window(cookie, ws, we, page_size=self.page_size,
                                       caller=self._caller)
            got_rows += len(fetched)
            added += self._merge(fetched)
        with self._lock:
            self.meta.update(source=source, cursor=now, synced_at=now,
                             error=None, error_kind=None)
            if is_full:
                self.meta["full_synced_at"] = now
            self._write_meta()
            total = len(self.rows)
        log(f"quota history synced: {'full' if is_full else 'incremental'} "
            f"rows={got_rows} new={added} total={total} "
            f"window={_fmt_cn(start_dt)}..{_fmt_cn(end_dt)} source={source}")

    def kick(self, full: bool = False) -> None:
        if full:
            self._force_full = True
        self._wake.set()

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
                if due:
                    self._force_full = False
                    self.sync(full=need_full)
                    continue
                wait = interval - (now - float(last or now))
                self._wake.wait(max(1.0, min(wait, 15.0)))
                self._wake.clear()
            except Exception as exc:  # never let the worker die
                log(f"quota history worker error: {exc}", "WARN")
                self._wake.wait(15.0)
                self._wake.clear()

    # ---- read model --------------------------------------------------

    def all_rows(self) -> list[dict]:
        with self._lock:
            rows = list(self.rows.values())
        rows.sort(key=lambda r: (r["t"], r["id"]))
        return rows

    def status(self) -> dict:
        rows = self.all_rows()
        with self._lock:
            meta = dict(self.meta)
            has_auth = bool(self._cookie)
            source = self._auth_source or meta.get("source")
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
        cookie = self._try_chrome()
        if not cookie:
            raise ValueError(
                "未能从 Chrome 读取 workbuddy.cn 登录态；请确认已在 Chrome 登录该账号，或手动粘贴 Cookie")
        self.set_cookie_and_sync(cookie, "chrome")
