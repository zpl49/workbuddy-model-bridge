"""Sniff local login state for www.workbuddy.cn from desktop apps and browsers.

The usage-history API is authenticated by the web session cookies ``session``
and ``session_2``. Instead of asking the user to paste a Cookie header, this
module looks for that session in the login state already present on the
machine and returns usable Cookie headers:

1. WorkBuddy desktop app (Electron session store).
2. The bridge's own one-time login browser profile (state/login-browser).
3. Chrome, Edge, Brave, Chromium profiles.
4. Firefox profiles (plaintext cookie store).

Platform notes:
- Windows: Chromium opens its cookie SQLite DB exclusively while running, so
  the DB bytes are copied through duplicated file handles when a normal copy
  fails. Cookie values are ``v10`` (AES-256-GCM with a DPAPI-protected key
  from ``Local State``) or ``v20`` (Chrome 127+ app-bound encryption, which
  cannot be unwrapped outside the browser and is reported as ``app_bound``).
- macOS: ``v10`` AES-128-CBC with the Keychain "Chrome Safe Storage" key.
- Linux: ``v10`` AES-128-CBC with the well-known "peanuts" key.

Cookies are only ever returned to the caller in memory; nothing here logs or
transmits cookie values.
"""
import base64
import ctypes
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

from .aesgcm import aes_gcm_decrypt
from .config import LOGIN_BROWSER_DIR, STATE_DIR
from .util import log

COOKIE_NAMES = ("session", "session_2")
HOST = "www.workbuddy.cn"
HOST_SUFFIX = "workbuddy.cn"
DEFAULT_LOGIN_URL = "https://www.workbuddy.cn/profile/usage"
# User-Agent the usage API accepts is bound to the exact UA that logged in
# (a different OS/version string yields HTTP 401 invalid_token). The login
# window is launched with an explicit --user-agent; this is only the fallback
# when the real browser version cannot be detected.
DEFAULT_CHROME_MAJOR = "159"
UA_FILE = ".bridge-ua"

# Popen handles for login browser processes launched by this bridge, used to
# reap exited children instead of mistaking POSIX zombies for live windows.
_PROCS: dict[int, subprocess.Popen] = {}
_PROCS_LOCK = threading.Lock()

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

# Status codes returned by diagnose_sources().
STATUS_OK = "ok"
STATUS_NO_SESSION = "no_session"
STATUS_APP_BOUND = "app_bound"
STATUS_LOCKED = "locked"
STATUS_ERROR = "error"
STATUS_MISSING = "missing"


class CookieSourceError(RuntimeError):
    """Base error for local cookie extraction."""


class AppBoundEncrypted(CookieSourceError):
    """Cookie value uses Chrome app-bound (v20) encryption we cannot unwrap."""


@dataclass
class Store:
    source: str          # stable id: workbuddy-app, browser-login, chrome, edge, ...
    label: str           # human readable: WorkBuddy 桌面端, Chrome, ...
    kind: str            # "chromium" | "firefox"
    db: Path             # cookie SQLite path
    user_data_dir: Path  # dir holding "Local State" (chromium only)


# ---- Windows: read files locked by running processes -----------------------

_WIN_PROCESS_NAMES = ("chrome.exe", "msedge.exe", "brave.exe", "chromium.exe",
                      "workbuddy-app.exe")


def _win_target_pids() -> set[int]:
    """PIDs of browser / WorkBuddy processes that may hold cookie DB handles."""
    pids: set[int] = set()
    try:
        import ctypes.wintypes as wt
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD),
                        ("th32ProcessID", wt.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                        ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                        ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260)]

        k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        k32.Process32FirstW.restype = wt.BOOL
        k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32NextW.restype = wt.BOOL
        k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.CloseHandle.argtypes = [wt.HANDLE]
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if not snap or snap == wt.HANDLE(-1).value:
            return pids
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                if entry.szExeFile.lower() in _WIN_PROCESS_NAMES:
                    pids.add(int(entry.th32ProcessID))
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)
    except Exception:
        pass
    return pids


_LOCKED_CACHE: dict[str, tuple[float, bytes]] = {}
_LOCKED_TTL_S = 1.5


def _time_now() -> float:
    import time
    return time.time()


def _locked_cached(path: Path) -> Optional[bytes]:
    hit = _LOCKED_CACHE.get(os.path.normcase(os.path.abspath(str(path))))
    if hit and _time_now() - hit[0] < _LOCKED_TTL_S:
        return hit[1]
    return None


def _win_read_locked_many(targets: list[Path], force: bool = True) -> dict[str, bytes]:
    """Copy files held open exclusively by browser processes via handle duplication."""
    wanted = {os.path.normcase(os.path.abspath(str(t))) for t in targets}
    found: dict[str, bytes] = {}
    if not wanted or not IS_WIN:
        return found
    if not force:
        for t in targets:
            k = os.path.normcase(os.path.abspath(str(t)))
            hit = _LOCKED_CACHE.get(k)
            if hit and _time_now() - hit[0] < _LOCKED_TTL_S:
                found[k] = hit[1]
        wanted -= set(found)
        if not wanted:
            return found
    try:
        import ctypes.wintypes as wt
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll")
        HANDLE, DWORD = wt.HANDLE, wt.DWORD

        k32.OpenProcess.restype = HANDLE
        k32.OpenProcess.argtypes = [DWORD, wt.BOOL, DWORD]
        k32.DuplicateHandle.restype = wt.BOOL
        k32.DuplicateHandle.argtypes = [HANDLE, HANDLE, HANDLE, ctypes.POINTER(HANDLE),
                                        DWORD, wt.BOOL, DWORD]
        k32.GetFinalPathNameByHandleW.restype = DWORD
        k32.GetFinalPathNameByHandleW.argtypes = [HANDLE, wt.LPWSTR, DWORD, DWORD]
        k32.CloseHandle.restype = wt.BOOL
        k32.CloseHandle.argtypes = [HANDLE]
        k32.ReadFile.restype = wt.BOOL
        k32.ReadFile.argtypes = [HANDLE, ctypes.c_void_p, DWORD,
                                 ctypes.POINTER(DWORD), ctypes.c_void_p]
        k32.SetFilePointerEx.restype = wt.BOOL
        k32.SetFilePointerEx.argtypes = [HANDLE, ctypes.c_longlong, ctypes.c_void_p, DWORD]
        k32.GetCurrentProcess.restype = HANDLE
        k32.GetCurrentProcess.argtypes = []
        k32.GetFileType.restype = DWORD
        k32.GetFileType.argtypes = [HANDLE]
        ntdll.NtQuerySystemInformation.restype = ctypes.c_ulong
        ntdll.NtQuerySystemInformation.argtypes = [ctypes.c_ulong, ctypes.c_void_p,
                                                   ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]

        class ENTRY(ctypes.Structure):
            _fields_ = [("Object", ctypes.c_void_p), ("UniqueProcessId", ctypes.c_void_p),
                        ("HandleValue", ctypes.c_void_p), ("GrantedAccess", ctypes.c_ulong),
                        ("CreatorBackTraceIndex", ctypes.c_ushort),
                        ("ObjectTypeIndex", ctypes.c_ushort),
                        ("HandleAttributes", ctypes.c_ulong), ("Reserved", ctypes.c_ulong)]

        size = 1 << 23
        buf = None
        for _ in range(5):
            buf = ctypes.create_string_buffer(size)
            ret = ctypes.c_ulong(0)
            st = ntdll.NtQuerySystemInformation(64, buf, size, ctypes.byref(ret))
            if st == 0:
                break
            size *= 2
        else:
            return found
        count = ctypes.c_size_t.from_buffer(buf).value
        entries = (ENTRY * count).from_buffer(buf, 16)
        wanted_pids = _win_target_pids()
        if not wanted_pids:
            return found
        by_pid: dict[int, list] = {}
        for h in entries:
            pid = (h.UniqueProcessId or 0) & 0xFFFFFFFF
            if pid in wanted_pids:
                by_pid.setdefault(pid, []).append(h)
        me = k32.GetCurrentProcess()
        for pid, hs in by_pid.items():
            hp = k32.OpenProcess(0x40, False, pid)  # PROCESS_DUP_HANDLE
            if not hp:
                continue
            try:
                for h in hs:
                    dup = HANDLE()
                    if not k32.DuplicateHandle(hp, HANDLE(h.HandleValue), me,
                                               ctypes.byref(dup), 0, False, 2):
                        continue
                    try:
                        if k32.GetFileType(dup) != 1:  # FILE_TYPE_DISK
                            continue
                        pb = ctypes.create_unicode_buffer(1024)
                        n = k32.GetFinalPathNameByHandleW(dup, pb, 1024, 0)
                        if not n:
                            continue
                        p = pb.value
                        if p.startswith("\\\\?\\"):
                            p = p[4:]
                        key = os.path.normcase(p)
                        if key not in wanted or key in found:
                            continue
                        data = _win_read_handle(k32, dup, HANDLE, DWORD)
                        if data:
                            found[key] = data
                    finally:
                        k32.CloseHandle(dup)
            finally:
                k32.CloseHandle(hp)
    except Exception as exc:
        log(f"locked file read failed: {exc}", "WARN")
    now = _time_now()
    for k, data in found.items():
        _LOCKED_CACHE[k] = (now, data)
    return found


def _win_read_handle(k32, handle, HANDLE, DWORD) -> bytes:
    if not k32.SetFilePointerEx(handle, 0, None, 0):
        return b""
    out = bytearray()
    buf = ctypes.create_string_buffer(1 << 20)
    n = DWORD(0)
    for _ in range(128):
        if not k32.ReadFile(handle, buf, len(buf), ctypes.byref(n), None) or n.value == 0:
            break
        out += buf.raw[:n.value]
    return bytes(out)


def read_file_bytes(path: Path) -> bytes:
    """Read a file that may be exclusively locked by a running browser."""
    try:
        return path.read_bytes()
    except OSError:
        if IS_WIN:
            cached = _locked_cached(path)
            if cached:
                return cached
            data = _win_read_locked_many([path]).get(
                os.path.normcase(os.path.abspath(str(path))))
            if data:
                return data
        raise


def copy_cookie_db(db: Path) -> str:
    """Copy a cookie SQLite DB (plus journal/WAL sidecars) to a temp dir."""
    tmpd = tempfile.mkdtemp(prefix="wb-cookie-")
    dst = os.path.join(tmpd, "Cookies")
    try:
        if IS_WIN:
            sidecars = [Path(str(db) + s) for s in ("-journal", "-wal")]
            targets = [db] + [s for s in sidecars if s.exists()]
            try:
                raw = db.read_bytes()
                open(dst, "wb").write(raw)
                for s in sidecars:
                    if s.exists():
                        open(dst + str(s)[len(str(db)):], "wb").write(s.read_bytes())
            except OSError:
                key = os.path.normcase(os.path.abspath(str(db)))
                data = _locked_cached(db) or _win_read_locked_many(targets).get(key)
                if not data:
                    raise
                open(dst, "wb").write(data)
        else:
            shutil.copy2(db, dst)
            for suffix in ("-journal", "-wal"):
                side = Path(str(db) + suffix)
                if side.exists():
                    shutil.copy2(side, dst + suffix)
    except Exception:
        shutil.rmtree(tmpd, ignore_errors=True)
        raise
    return tmpd


# ---- platform decryption ---------------------------------------------------

_WIN_KEY_CACHE: dict[str, Optional[bytes]] = {}
# Per-keychain-service cache: {"key": hex} on success, {"err": msg, "err_at": ts} on failure.
_MAC_KEY: dict[str, dict] = {}
_MAC_KEY_ERR_TTL_S = 60.0


def _win_dpapi_unprotect(blob: bytes) -> bytes:
    import ctypes.wintypes as wt
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32.CryptUnprotectData.restype = wt.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(DATA_BLOB)]
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(blob, len(blob))
    din = DATA_BLOB(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    dout = DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(din), None, None, None, None, 0,
                                      ctypes.byref(dout)):
        raise OSError(ctypes.get_last_error(), "CryptUnprotectData failed")
    try:
        return ctypes.string_at(dout.pbData, dout.cbData)
    finally:
        k32.LocalFree(dout.pbData)


def _win_os_crypt_key(user_data_dir: Path) -> Optional[bytes]:
    """AES-256 key protecting v10 cookies, unwrapped from Local State via DPAPI."""
    key = str(user_data_dir)
    if key in _WIN_KEY_CACHE:
        return _WIN_KEY_CACHE[key]
    out: Optional[bytes] = None
    try:
        state = json.loads((user_data_dir / "Local State").read_text(encoding="utf-8"))
        enc = base64.b64decode(state["os_crypt"]["encrypted_key"])
        if enc[:5] == b"DPAPI":
            enc = enc[5:]
        out = _win_dpapi_unprotect(enc)
    except Exception:
        out = None
    _WIN_KEY_CACHE[key] = out
    return out


def _safe_storage_service(store: "Store") -> str:
    """macOS Keychain item name for a Chromium store's own app."""
    src = (store.source or "").lower()
    if src == "edge":
        return "Microsoft Edge Safe Storage"
    if src == "brave":
        return "Brave Safe Storage"
    if src == "workbuddy-app":
        return "WorkBuddy Safe Storage"
    return "Chrome Safe Storage"


def _mac_safe_storage_key(service: str = "Chrome Safe Storage") -> str:
    now = _time_now()
    ent = _MAC_KEY.get(service)
    if ent:
        if "key" in ent:
            return ent["key"]
        if now - float(ent.get("err_at") or 0) < _MAC_KEY_ERR_TTL_S:
            raise ValueError(ent.get("err") or "keychain read failed")
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True, timeout=6, check=False)
        if proc.returncode != 0 or not proc.stdout.strip():
            raise ValueError(f"Keychain 中未找到 {service} 密钥（或拒绝访问）")
        pw = proc.stdout.strip()
        key = hashlib.pbkdf2_hmac("sha1", pw, b"saltysalt", 1003, 16).hex()
    except Exception as exc:
        msg = str(exc)[:120] or "keychain read failed"
        _MAC_KEY[service] = {"err": msg, "err_at": now}
        raise ValueError(msg) from exc
    _MAC_KEY[service] = {"key": key}
    return key


def _openssl_cbc_decrypt(key_hex: str, data: bytes) -> Optional[bytes]:
    proc = subprocess.run(
        ["openssl", "enc", "-d", "-aes-128-cbc", "-K", key_hex,
         "-iv", (b" " * 16).hex(), "-nopad"],
        input=data, capture_output=True, timeout=10)
    if proc.returncode != 0 or not proc.stdout:
        return None
    out = proc.stdout
    pad = out[-1]
    if not 1 <= pad <= 16 or out[-pad:] != bytes([pad]) * pad:
        return None
    return out[:-pad]


def _strip_host_prefix(out: bytes, host: str) -> bytes:
    # Chromium >= 130 (cookie DB version >= 24) prefixes SHA-256(host_key).
    prefix = hashlib.sha256(host.encode()).digest()
    if len(out) >= 32 and out[:32] == prefix:
        return out[32:]
    return out


def decrypt_cookie_value(host: str, encrypted: bytes,
                         key: Optional[bytes] = None,
                         user_data_dir: Optional[Path] = None,
                         service: Optional[str] = None) -> str:
    """Decrypt one Chromium cookie value for the current OS.

    Raises AppBoundEncrypted for v20 values, ValueError when undecryptable.
    """
    if not encrypted:
        raise ValueError("empty cookie value")
    prefix = encrypted[:3]
    if prefix == b"v20":
        raise AppBoundEncrypted(
            "Chrome/Edge 127+ 使用系统级 app-bound 加密（v20），无法从外部解密")
    if prefix not in (b"v10", b"v11"):
        # Very old plaintext rows.
        return encrypted.decode("utf-8", "replace")

    if IS_WIN:
        aes_key = key
        if aes_key is None and user_data_dir is not None:
            aes_key = _win_os_crypt_key(user_data_dir)
        payload = encrypted[3:]
        if aes_key and len(payload) > 28:
            nonce, ct, tag = payload[:12], payload[12:-16], payload[-16:]
            try:
                pt = aes_gcm_decrypt(aes_key, nonce, ct, tag)
                return _strip_host_prefix(pt, host).decode("utf-8")
            except ValueError:
                pass
        # Legacy Chrome (< 80): the value is a raw DPAPI blob.
        try:
            return _strip_host_prefix(_win_dpapi_unprotect(payload), host).decode("utf-8")
        except Exception as exc:
            raise ValueError(f"cookie decrypt failed: {exc}") from exc

    if IS_MAC:
        key_hex = _mac_safe_storage_key(service or "Chrome Safe Storage")
        out = _openssl_cbc_decrypt(key_hex, encrypted[3:])
        if out is None:
            raise ValueError("cookie decrypt failed")
        return _strip_host_prefix(out, host).decode("utf-8")

    # Linux: Chromium uses the well-known "peanuts" key unless a keyring is set.
    key_hex = hashlib.pbkdf2_hmac("sha1", b"peanuts", b"saltysalt", 1, 16).hex()
    out = _openssl_cbc_decrypt(key_hex, encrypted[3:])
    if out is None:
        raise ValueError("cookie decrypt failed")
    return _strip_host_prefix(out, host).decode("utf-8")


# ---- cookie store discovery ------------------------------------------------

def login_profile_dir() -> Path:
    return LOGIN_BROWSER_DIR


# ---- User-Agent matching ---------------------------------------------------
# www.workbuddy.cn binds a web session to the exact User-Agent that created it:
# the same cookies return 200 with that UA and 401 invalid_token with any other
# (different OS token or browser major version). Requests must therefore reuse
# the UA of the browser/profile the cookies came from.

def _version_key(name: str) -> tuple:
    return tuple(int(p) for p in re.findall(r"\d+", name)) or (0,)


def platform_token() -> str:
    """The UA platform token for the running OS."""
    if IS_WIN:
        arch = (os.environ.get("PROCESSOR_ARCHITECTURE") or "").upper()
        if arch in ("ARM64", "AARCH64"):
            return "Windows NT 10.0; ARM64"
        return "Windows NT 10.0; Win64; x64"
    if IS_MAC:
        return "Macintosh; Intel Mac OS X 10_15_7"
    return "X11; Linux x86_64"


def chromium_ua(browser: str = "chrome", version: Optional[str] = None) -> str:
    """Reduced Chromium User-Agent for ``browser`` (chrome/edge/brave/...)."""
    major = str(version or DEFAULT_CHROME_MAJOR).split(".")[0] or DEFAULT_CHROME_MAJOR
    ua = (f"Mozilla/5.0 ({platform_token()}) AppleWebKit/537.36 "
          f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36")
    if browser.lower() in ("edge", "msedge"):
        ua += f" Edg/{major}.0.0.0"
    return ua


def _version_from_local_state(user_data_dir: Path) -> Optional[str]:
    try:
        raw = json.loads((Path(user_data_dir) / "Local State").read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    br = raw.get("browser")
    if isinstance(br, dict):
        for key in ("shortcut_migration_version", "browser_build_version",
                    "browser_version_of_last_seen_whats_new"):
            v = br.get(key)
            if isinstance(v, str) and v[:1].isdigit():
                return v
    stab = ((raw.get("user_experience_metrics") or {}).get("stability") or {})
    v = stab.get("stats_version")
    if isinstance(v, str) and v[:1].isdigit():
        return v.split("-")[0]
    return None


def _version_from_exe(exe: Path) -> Optional[str]:
    """Chromium version from the versioned install dir next to the exe."""
    exe = Path(exe)
    dirs: list[Path] = [exe.parent]
    try:
        dirs.append(exe.parents[1] / "Frameworks")
    except IndexError:
        pass
    best: Optional[str] = None
    if IS_MAC:
        # macOS .app bundle: .../Contents/Frameworks/<App> Framework.framework/Versions/<ver>
        dirs = []
        try:
            fw = exe.parents[1] / "Frameworks"
            dirs = sorted(fw.glob("*.framework/Versions/*"))
        except (IndexError, OSError):
            dirs = []
        for child in dirs:
            name = child.name
            if re.match(r"^\d+\.\d+\.\d+\.\d+$", name) and (
                    best is None or _version_key(name) > _version_key(best)):
                best = name
        if best:
            return best
    for d in dirs:
        try:
            children = list(d.iterdir())
        except OSError:
            continue
        for child in children:
            name = child.name
            if re.match(r"^\d+\.\d+\.\d+\.\d+$", name) and (
                    best is None or _version_key(name) > _version_key(best)):
                best = name
        if best:
            break
    return best


def _version_from_cli(exe: Path) -> Optional[str]:
    """`chrome --version` fallback (macOS/Linux; Windows GUI binary stays silent)."""
    if IS_WIN:
        return None
    try:
        out = subprocess.run([str(exe), "--version"], capture_output=True,
                             text=True, timeout=4, check=False).stdout
        m = re.search(r"(\d+\.\d+\.\d+\.\d+)", out or "")
        return m.group(1) if m else None
    except Exception:
        return None


def _ua_file(profile: Path) -> Path:
    return Path(profile) / UA_FILE


def save_profile_ua(profile: Path, ua: str) -> None:
    try:
        Path(profile).mkdir(parents=True, exist_ok=True)
        _ua_file(profile).write_text(ua, encoding="utf-8")
    except OSError:
        pass


def load_profile_ua(profile: Path) -> Optional[str]:
    try:
        ua = _ua_file(profile).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return ua or None


def _firefox_ua(profile: Path) -> Optional[str]:
    ver = None
    try:
        text = (Path(profile) / "compatibility.ini").read_text(
            encoding="utf-8", errors="replace")
        m = re.search(r"^LastVersion=(\d+)", text, re.M)
        if m:
            ver = m.group(1)
    except OSError:
        pass
    if not ver:
        return None
    if IS_WIN:
        plat = "Windows NT 10.0; Win64; x64"
    elif IS_MAC:
        plat = "Macintosh; Intel Mac OS X 10.15"
    else:
        plat = "X11; Linux x86_64"
    return (f"Mozilla/5.0 ({plat}; rv:{ver}.0) "
            f"Gecko/20100101 Firefox/{ver}.0")


def store_user_agent(store: "Store") -> Optional[str]:
    """The User-Agent the browser behind ``store`` actually sends, if known."""
    if store.kind == "firefox":
        return _firefox_ua(store.user_data_dir)
    if store.source == "browser-login":
        saved = load_profile_ua(store.user_data_dir)
        if saved:
            return saved
    if store.source == "workbuddy-app":
        return None  # Electron app UA cannot be reconstructed reliably
    return chromium_ua(store.source, _version_from_local_state(store.user_data_dir))


def default_user_agent() -> str:
    """Best-guess UA for the platform (manual cookie paste / fallback)."""
    for base in [login_profile_dir()] + [b for _, _, b in _chromium_bases()]:
        v = _version_from_local_state(base)
        if v:
            return chromium_ua("chrome", v)
    return chromium_ua("chrome")


def ua_candidates() -> list[str]:
    """UA strings worth trying for a pasted cookie of unknown origin."""
    out: list[str] = []

    def add(ua: Optional[str]) -> None:
        if ua and ua not in out:
            out.append(ua)

    for _, label, base in _chromium_bases():
        v = _version_from_local_state(base)
        if v:
            add(chromium_ua("chrome", v))
            if label == "Edge":
                add(chromium_ua("edge", v))
    add(store_user_agent(login_profile_store()) if login_profile_store() else None)
    add(default_user_agent())
    return out


def _chromium_bases() -> list[tuple[str, str, Path]]:
    """(source, label, user_data_dir) for installed Chromium browsers."""
    home = Path.home()
    out: list[tuple[str, str, Path]] = []
    if IS_WIN:
        local = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData/Local")))
        out += [
            ("chrome", "Chrome", local / "Google/Chrome/User Data"),
            ("edge", "Edge", local / "Microsoft/Edge/User Data"),
            ("brave", "Brave", local / "BraveSoftware/Brave-Browser/User Data"),
            ("chromium", "Chromium", local / "Chromium/User Data"),
        ]
    elif IS_MAC:
        support = home / "Library/Application Support"
        out += [
            ("chrome", "Chrome", support / "Google/Chrome"),
            ("edge", "Edge", support / "Microsoft Edge"),
            ("brave", "Brave", support / "BraveSoftware/Brave-Browser"),
            ("chromium", "Chromium", support / "Chromium"),
        ]
    else:
        cfg = home / ".config"
        out += [
            ("chrome", "Chrome", cfg / "google-chrome"),
            ("edge", "Edge", cfg / "microsoft-edge"),
            ("brave", "Brave", cfg / "BraveSoftware/Brave-Browser"),
            ("chromium", "Chromium", cfg / "chromium"),
        ]
    return out


def _profiles(base: Path) -> list[Path]:
    out: list[Path] = []
    if not base.is_dir():
        return out
    for name in ("Default",):
        p = base / name
        if p.is_dir():
            out.append(p)
    try:
        out += sorted(p for p in base.glob("Profile *") if p.is_dir())
    except OSError:
        pass
    return out


def _cookie_db(profile: Path) -> Optional[Path]:
    for rel in ("Network/Cookies", "Cookies"):
        p = profile / rel
        if p.exists():
            return p
    return None


def list_cookie_stores() -> list[Store]:
    """All local cookie stores worth sniffing, in priority order."""
    stores: list[Store] = []
    home = Path.home()

    # 1. WorkBuddy desktop app (Electron session).
    wb_session = home / ".workbuddy/app/session"
    for rel in ("Network/Cookies", "Cookies"):
        db = wb_session / rel
        if db.exists():
            stores.append(Store("workbuddy-app", "WorkBuddy 桌面端", "chromium", db, wb_session))
            break

    # 2. Bridge-owned one-time login browser profile.
    lp = login_profile_dir()
    prof = lp / "Default"
    db = _cookie_db(prof)
    if db:
        stores.append(Store("browser-login", "登录窗口", "chromium", db, lp))

    # 3. Installed Chromium browsers.
    for source, label, base in _chromium_bases():
        for profile in _profiles(base):
            db = _cookie_db(profile)
            if db:
                name = label if profile.name == "Default" else f"{label} {profile.name}"
                stores.append(Store(source, name, "chromium", db, base))

    # 4. Firefox.
    if IS_WIN:
        ff = Path(os.environ.get("APPDATA", str(home / "AppData/Roaming"))) / "Mozilla/Firefox/Profiles"
    elif IS_MAC:
        ff = home / "Library/Application Support/Firefox/Profiles"
    else:
        ff = home / ".mozilla/firefox"
    if ff.is_dir():
        for profile in sorted(ff.iterdir()):
            db = profile / "cookies.sqlite"
            if profile.is_dir() and db.exists():
                stores.append(Store("firefox", "Firefox", "firefox", db, profile))
    return stores


def _read_cookies(store: Store, host: str) -> dict[str, str]:
    """Return {cookie_name: value} for session cookies of workbuddy.cn."""
    tmpd = None
    try:
        if store.kind == "firefox":
            tmpd = tempfile.mkdtemp(prefix="wb-cookie-ff-")
            dst = os.path.join(tmpd, "cookies.sqlite")
            try:
                shutil.copy2(store.db, dst)
            except OSError:
                dst = str(store.db)
            con = sqlite3.connect(dst)
            try:
                rows = con.execute(
                    "select host, name, value from moz_cookies "
                    "where host like ? and name in ('session', 'session_2') "
                    "and length(value) > 0", ("%" + HOST_SUFFIX,)).fetchall()
            finally:
                con.close()
            vals: dict[str, str] = {}
            for h, name, value in rows:
                vals[name] = value
            return vals

        tmpd = copy_cookie_db(store.db)
        con = sqlite3.connect(os.path.join(tmpd, "Cookies"))
        try:
            rows = con.execute(
                "select host_key, name, encrypted_value, value from cookies "
                "where host_key like ? and name in ('session', 'session_2') "
                "order by length(host_key) desc",
                ("%" + HOST_SUFFIX,)).fetchall()
        finally:
            con.close()
        vals = {}
        app_bound = False
        errors: list[str] = []
        for h, name, enc, plain in rows:
            if plain:
                vals.setdefault(name, plain)
                continue
            if not enc:
                continue
            try:
                vals.setdefault(name, decrypt_cookie_value(
                    h, enc, user_data_dir=store.user_data_dir,
                    service=_safe_storage_service(store)))
            except AppBoundEncrypted:
                app_bound = True
            except Exception as exc:
                errors.append(str(exc))
        if app_bound and not all(k in vals for k in COOKIE_NAMES):
            raise AppBoundEncrypted(
                "Chrome/Edge 127+ 使用系统级 app-bound 加密（v20），无法从外部解密")
        if not vals and errors:
            raise ValueError(errors[0])
        return vals
    finally:
        if tmpd:
            shutil.rmtree(tmpd, ignore_errors=True)


def _header(vals: dict[str, str]) -> Optional[str]:
    if not all(k in vals and vals[k] for k in COOKIE_NAMES):
        return None
    return "; ".join(f"{k}={vals[k]}" for k in COOKIE_NAMES)


def sniff(host: str = HOST) -> tuple[list[tuple[str, str, str, Optional[str]]], list[dict]]:
    """Scan every store once.

    Returns (candidates, diagnostics): candidates are (source, label, cookie
    header, user_agent) tuples ready for validation; diagnostics describe each
    store.
    """
    candidates: list[tuple[str, str, str, Optional[str]]] = []
    diagnostics: list[dict] = []
    stores = list_cookie_stores()
    # On Windows, pre-copy all locked cookie DBs in a single handle scan.
    if IS_WIN and len(stores) > 1:
        missing = [s.db for s in stores if s.kind == "chromium"]
        try:
            _win_read_locked_many(missing)
        except Exception:
            pass
    for store in stores:
        if store.source == "browser-login":
            header = cdp_profile_cookie(login_profile_dir(), host)
            if header:
                ua = (cdp_user_agent(login_profile_dir()) or
                      load_profile_ua(login_profile_dir()) or default_user_agent())
                save_profile_ua(login_profile_dir(), ua)
                entry = {"source": store.source, "label": store.label,
                         "status": STATUS_OK,
                         "detail": "已登录 workbuddy.cn（浏览器调试会话）",
                         "ua": ua}
                candidates.append((store.source, store.label, header, entry["ua"]))
                diagnostics.append(entry)
                continue
        entry, header = _probe_store(store, host)
        if header:
            candidates.append((store.source, store.label, header,
                               entry.get("ua")))
        diagnostics.append(entry)
    return candidates, diagnostics



# ---- DevTools protocol (bridge-owned login window) --------------------------
# Newer Chromium versions encrypt cookies written by a fresh profile with an
# at-rest scheme (v11) that cannot be unwrapped from the Cookies database. For
# the dedicated login window the bridge owns the browser process, so the session
# cookies are read straight from Chrome over the DevTools protocol instead of
# decrypting its database. This works regardless of the local encryption scheme.

def _devtools_endpoint(profile: Path) -> Optional[tuple[int, str]]:
    try:
        lines = (profile / "DevToolsActivePort").read_text(
            encoding="utf-8", errors="replace").splitlines()
        if not lines or not lines[0].strip().isdigit():
            return None
        path = lines[1].strip() if len(lines) > 1 else ""
        return int(lines[0].strip()), path
    except OSError:
        return None


class _WS:
    """Minimal RFC 6455 text client (stdlib only)."""

    def __init__(self, port: int, timeout: float = 4.0):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.buf = b""

    def handshake(self, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = ("GET %s HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n") % (path, key)
        self.sock.sendall(req.encode("ascii"))
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise OSError("devtools handshake closed")
            head += chunk
            if len(head) > 65536:
                raise OSError("devtools handshake too large")
        head, self.buf = head.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            raise OSError("devtools handshake rejected: %r" % status[:80])

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self.buf)))
            if not chunk:
                raise OSError("devtools socket closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        n = len(payload)
        hdr = bytearray([0x80 | opcode])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        hdr += mask
        self.sock.sendall(bytes(hdr) + bytes(b ^ mask[i & 3] for i, b in enumerate(payload)))

    def send_text(self, text: str) -> None:
        self.send(0x1, text.encode("utf-8"))

    def recv_message(self) -> str:
        frags = bytearray()
        while True:
            b1, b2 = self._read(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if (b2 & 0x80) else None
            payload = self._read(n) if n else b""
            if mask:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if opcode == 0x9:  # ping
                self.send(0xA, payload)
                continue
            if opcode == 0x8:
                raise OSError("devtools socket closed by peer")
            if opcode in (0x0, 0x1, 0x2):
                frags += payload
                if fin:
                    return frags.decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _cdp_call(port: int, path: str, method: str, params: dict,
              timeout: float = 4.0) -> dict:
    ws = _WS(port, timeout=timeout)
    try:
        ws.handshake(path or "/devtools/browser")
        ws.send_text(json.dumps({"id": 1, "method": method, "params": params}))
        deadline = _time_now() + timeout
        while _time_now() < deadline:
            msg = json.loads(ws.recv_message())
            if isinstance(msg, dict) and msg.get("id") == 1:
                if "error" in msg:
                    raise OSError("devtools error: %s" % msg["error"])
                return msg.get("result") or {}
        raise OSError("devtools timeout")
    finally:
        ws.close()


def cdp_user_agent(profile: Optional[Path] = None, timeout: float = 2.0) -> Optional[str]:
    """The exact User-Agent reported by the running browser over DevTools."""
    prof = Path(profile) if profile is not None else login_profile_dir()
    ep = _devtools_endpoint(prof)
    if ep is None:
        return None
    try:
        res = _cdp_call(ep[0], ep[1], "Browser.getVersion", {}, timeout=timeout)
        ua = res.get("userAgent") if isinstance(res, dict) else None
        return ua if isinstance(ua, str) and ua else None
    except Exception:
        return None


def _cdp_reachable(profile: Path, timeout: float = 0.6) -> bool:
    ep = _devtools_endpoint(profile)
    if ep is None:
        return False
    try:
        _cdp_call(ep[0], ep[1], "Browser.getVersion", {}, timeout=timeout)
        return True
    except Exception:
        return False


def header_from_cdp(cookies: list[dict], host: str = HOST) -> Optional[str]:
    """Build a workbuddy.cn Cookie header from CDP ``Cookie`` objects.

    Prefers the most specific domain (``www.workbuddy.cn`` over
    ``.workbuddy.cn``), ignores expired entries and requires both
    ``session`` and ``session_2``.
    """
    vals: dict[str, str] = {}
    now = _time_now()
    for c in sorted(cookies, key=lambda c: -len(str(c.get("domain") or ""))):
        if not isinstance(c, dict):
            continue
        name = c.get("name")
        dom = str(c.get("domain") or "").lstrip(".").lower()
        val = c.get("value")
        if name not in COOKIE_NAMES or not isinstance(val, str) or not val:
            continue
        if dom != "workbuddy.cn" and not dom.endswith(".workbuddy.cn"):
            continue
        exp = c.get("expires")
        if isinstance(exp, (int, float)) and exp > 0 and exp < now:
            continue
        vals.setdefault(name, val)
    return _header(vals)


def cdp_profile_cookie(profile: Optional[Path] = None,
                       host: str = HOST, timeout: float = 4.0) -> Optional[str]:
    """Read workbuddy.cn session cookies from a Chromium profile via DevTools."""
    prof = Path(profile) if profile is not None else login_profile_dir()
    ep = _devtools_endpoint(prof)
    if ep is None:
        return None
    try:
        result = _cdp_call(ep[0], ep[1], "Storage.getCookies", {}, timeout=timeout)
    except Exception:
        return None
    cookies = result.get("cookies") if isinstance(result, dict) else None
    if not isinstance(cookies, list):
        return None
    return header_from_cdp(cookies, host)


def _probe_store(store: Store, host: str) -> tuple[dict, Optional[str]]:
    entry = {"source": store.source, "label": store.label,
             "status": STATUS_ERROR, "detail": "", "ua": None}
    try:
        header = _header(_read_cookies(store, host))
        if header:
            entry["status"] = STATUS_OK
            entry["detail"] = "已登录 workbuddy.cn"
            try:
                entry["ua"] = store_user_agent(store)
            except Exception:
                entry["ua"] = None
            return entry, header
        entry["status"] = STATUS_NO_SESSION
        entry["detail"] = "未发现 workbuddy.cn 登录态"
    except AppBoundEncrypted as exc:
        entry["status"] = STATUS_APP_BOUND
        entry["detail"] = str(exc)
    except Exception as exc:
        entry["status"] = STATUS_ERROR
        raw = str(exc)[:120]
        if "cookie decrypt failed" in raw and store.source == "browser-login":
            entry["detail"] = "登录窗口 Cookie 暂未落盘（窗口打开期间请保持窗口开启以自动识别）"
        elif "cookie decrypt failed" in raw:
            entry["detail"] = "Cookie 解密失败（新版浏览器加密格式）；可在登录窗口完成一次登录"
        else:
            entry["detail"] = raw
    return entry, None


def login_profile_store() -> Optional[Store]:
    lp = login_profile_dir()
    db = _cookie_db(lp / "Default")
    if not db:
        return None
    return Store("browser-login", "登录窗口", "chromium", db, lp)


def sniff_login_profile(host: str = HOST, allow_db: bool = True) -> tuple[Optional[str], dict]:
    """Read the dedicated login-window profile only.

    While the login window is open the cookies come from Chrome itself over the
    DevTools protocol (independent of the at-rest cookie encryption and without
    Keychain prompts). ``allow_db=False`` skips the cookie-DB fallback entirely;
    once the window is closed ``allow_db=True`` reads the flushed cookie DB.
    """
    lp = login_profile_dir()
    header = cdp_profile_cookie(lp, host)
    if header:
        ua = (cdp_user_agent(lp) or load_profile_ua(lp) or default_user_agent())
        save_profile_ua(lp, ua)
        return header, {"source": "browser-login", "label": "登录窗口",
                        "status": STATUS_OK,
                        "detail": "已登录 workbuddy.cn（浏览器调试会话）",
                        "ua": ua}
    if not allow_db:
        return None, {"source": "browser-login", "label": "登录窗口",
                      "status": STATUS_NO_SESSION,
                      "detail": "登录窗口已打开，等待登录完成",
                      "ua": load_profile_ua(lp)}
    store = login_profile_store()
    if store is None:
        return None, {"source": "browser-login", "label": "登录窗口",
                      "status": STATUS_MISSING, "detail": "登录窗口尚未创建",
                      "ua": None}
    entry, header = _probe_store(store, host)
    return header, entry


def iter_local_cookies(host: str = HOST) -> Iterator[tuple[str, str, str, Optional[str]]]:
    candidates, _ = sniff(host)
    yield from candidates


def import_local_cookie(host: str = HOST) -> Optional[str]:
    """First locally detected Cookie header (unvalidated), or None."""
    candidates, _ = sniff(host)
    return candidates[0][2] if candidates else None


def diagnose_sources(host: str = HOST) -> list[dict]:
    return sniff(host)[1]


# ---- one-time login browser -------------------------------------------------

def find_browser() -> Optional[tuple[str, Path]]:
    """Locate an installed Chromium browser executable."""
    home = Path.home()
    cands: list[tuple[str, Path]] = []
    if IS_WIN:
        local = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData/Local")))
        for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432"):
            v = os.environ.get(env)
            if not v:
                continue
            root = Path(v)
            cands += [
                ("Chrome", root / "Google/Chrome/Application/chrome.exe"),
                ("Edge", root / "Microsoft/Edge/Application/msedge.exe"),
                ("Brave", root / "BraveSoftware/Brave-Browser/Application/brave.exe"),
            ]
        cands += [
            ("Chrome", local / "Google/Chrome/Application/chrome.exe"),
            ("Edge", local / "Microsoft/Edge/Application/msedge.exe"),
        ]
    elif IS_MAC:
        apps = [Path("/Applications"), home / "Applications"]
        rels = [
            ("Chrome", "Google Chrome.app/Contents/MacOS/Google Chrome"),
            ("Edge", "Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            ("Brave", "Brave Browser.app/Contents/MacOS/Brave Browser"),
            ("Chromium", "Chromium.app/Contents/MacOS/Chromium"),
        ]
        for appdir in apps:
            for name, rel in rels:
                cands.append((name, appdir / rel))
    else:
        for name, exe in (("Chrome", "google-chrome"), ("Chromium", "chromium"),
                          ("Chromium", "chromium-browser"), ("Edge", "microsoft-edge"),
                          ("Brave", "brave-browser")):
            found = shutil.which(exe)
            if found:
                cands.append((name, Path(found)))
    for name, exe in cands:
        if exe.exists():
            return name, exe
    return None


def launch_login_browser(url: str = DEFAULT_LOGIN_URL,
                         extra_args: Optional[list[str]] = None) -> dict:
    """Open a dedicated browser window for a one-time workbuddy.cn login.

    The window uses a bridge-owned profile (state/login-browser) so its
    cookies are encrypted with the per-user key (v10) and can be read back
    automatically once the user finishes logging in.
    """
    found = find_browser()
    if not found:
        raise RuntimeError("未找到 Chrome / Edge 浏览器，无法打开登录窗口")
    name, exe = found
    profile = login_profile_dir()
    profile.mkdir(parents=True, exist_ok=True)
    # Pin the User-Agent we will send later, so the session is bound to a UA
    # this bridge knows exactly (independent of version detection).
    major = None
    version = (_version_from_exe(exe) or _version_from_cli(exe)
               or _version_from_local_state(profile))
    if version:
        major = version.split(".")[0]
    ua = chromium_ua(name, major)
    save_profile_ua(profile, ua)
    # The login window exposes a loopback DevTools port (written to
    # DevToolsActivePort in the profile) so the bridge can read the session
    # cookies from Chrome itself without decrypting the cookie database.
    if not _cdp_reachable(profile):
        try:
            (profile / "DevToolsActivePort").unlink()
        except OSError:
            pass
    args = [str(exe), f"--user-data-dir={profile}", f"--user-agent={ua}",
            "--remote-debugging-port=0",
            "--no-first-run", "--no-default-browser-check",
            "--disable-session-crashed-bubble", "--hide-crash-restore-bubble",
            "--new-window", url]
    if extra_args:
        args += list(extra_args)
    kwargs: dict = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if IS_WIN:
        kwargs["creationflags"] = 0x00000008  # DETACHED_PROCESS
    proc = subprocess.Popen(args, **kwargs)
    with _PROCS_LOCK:
        _PROCS[int(proc.pid)] = proc
    return {"pid": proc.pid, "browser": name, "profile_dir": str(profile),
            "url": url, "ua": ua}


def _managed_alive(pid: int) -> Optional[bool]:
    """poll() a tracked Popen (reaping zombies); None if not tracked here."""
    with _PROCS_LOCK:
        proc = _PROCS.get(pid)
    if proc is None:
        return None
    try:
        poll = getattr(proc, "poll", None)
        if callable(poll) and poll() is None:
            return True
    except Exception:
        pass
    with _PROCS_LOCK:
        _PROCS.pop(pid, None)
    return False


def pid_alive(pid: Optional[int]) -> bool:
    if not pid:
        return False
    pid = int(pid)
    managed = _managed_alive(pid)
    if managed is not None:
        return managed
    try:
        if IS_WIN:
            import ctypes.wintypes as wt
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.restype = wt.HANDLE
            k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
            k32.WaitForSingleObject.restype = wt.DWORD
            k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
            k32.CloseHandle.argtypes = [wt.HANDLE]
            h = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if not h:
                return False
            try:
                return k32.WaitForSingleObject(h, 0) == 0x102  # WAIT_TIMEOUT
            finally:
                k32.CloseHandle(h)
        os.kill(pid, 0)
        # Reap an untracked child that exited without being waited on: zombies
        # still answer os.kill(pid, 0) on POSIX.
        if hasattr(os, "waitpid"):
            try:
                wpid, _ = os.waitpid(pid, os.WNOHANG)
                if wpid == pid:
                    return False
            except ChildProcessError:
                pass
            except OSError:
                pass
        return True
    except Exception:
        return False


def close_browser(pid: Optional[int]) -> None:
    """Close the dedicated login browser cleanly (flush cookies, reap child)."""
    if not pid:
        return
    proc = None
    with _PROCS_LOCK:
        proc = _PROCS.get(int(pid))
    # CDP Browser.close asks Chrome to shut down gracefully so the cookie DB
    # is flushed and unlocked; failures are expected as the socket goes away.
    try:
        ep = _devtools_endpoint(login_profile_dir())
        if ep is not None:
            try:
                _cdp_call(ep[0], ep[1], "Browser.close", {}, timeout=2.0)
            except Exception:
                pass
    except Exception:
        pass
    if pid_alive(pid):
        try:
            if IS_WIN:
                import ctypes.wintypes as wt
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.OpenProcess.restype = wt.HANDLE
                k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
                k32.TerminateProcess.restype = wt.BOOL
                k32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
                k32.CloseHandle.argtypes = [wt.HANDLE]
                h = k32.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
                if h:
                    try:
                        k32.TerminateProcess(h, 0)
                    finally:
                        k32.CloseHandle(h)
            else:
                import signal
                os.kill(int(pid), signal.SIGTERM)
        except Exception:
            pass
    if proc is not None and callable(getattr(proc, "wait", None)):
        try:
            proc.wait(timeout=4.0)
        except Exception:
            pass
    with _PROCS_LOCK:
        _PROCS.pop(int(pid), None)
