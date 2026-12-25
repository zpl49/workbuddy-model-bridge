"""Static configuration: paths, constants, WorkBuddy catalogue discovery.

Everything is resolved relative to the project root so the folder can be
moved as a unit without editing code. Discovery covers macOS, Windows and
Linux layouts; it only locates the authoritative product.json model catalogue
shipped with WorkBuddy and never launches its bundled runtime.
"""
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = PROJECT_ROOT / "state"
FRONTEND_DIR = PROJECT_ROOT / "frontend"
STATE_DIR.mkdir(parents=True, exist_ok=True)

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

# Bump when frontend assets change; used as a cache-busting key.
GUI_BUILD = "20261225a"

REGISTRY_FILE = Path(os.environ.get("WORKBUDDY_BRIDGE_REGISTRY", str(STATE_DIR / "bridge.json")))
STATS_FILE = Path(os.environ.get("WORKBUDDY_BRIDGE_STATE", str(STATE_DIR / "stats.json")))
QUOTA_FILE = Path(os.environ.get("WORKBUDDY_BRIDGE_QUOTA_STATE", str(STATE_DIR / "quota-samples.jsonl")))
KEY_FILE = STATE_DIR / "api-key.txt"
# User-curated exposed model list (edited via GUI). Never used as the source
# for the upstream dropdown — that comes live from the account API.
MODELS_FILE = PROJECT_ROOT / "models.json"
# Authoritative upstream model catalogue for the dropdown: fetched live into
# a short-lived in-memory snapshot (no local cache file).
ACCOUNT_MODELS_URL = os.environ.get(
    "WORKBUDDY_ACCOUNT_MODELS_URL",
    "https://www.workbuddy.cn/v2/enterprises/personal/models")
MODELS_SYNC_INTERVAL_S = float(os.environ.get("WORKBUDDY_MODELS_SYNC_INTERVAL", "20"))
MODELS_FETCH_TIMEOUT_S = float(os.environ.get("WORKBUDDY_MODELS_TIMEOUT", "10"))

# Reasoning effort levels exposed to clients and mapped for upstream.
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultracode")

# Direct WorkBuddy model API (OpenAI Chat Completions, streaming required).
UPSTREAM_URL = os.environ.get(
    "WORKBUDDY_UPSTREAM_URL", "https://www.workbuddy.cn/v2/chat/completions")

# Account credit balance endpoint (same API Key as the model endpoint). Returns
# the credits consumed in the current billing cycle plus the cycle limit.
QUOTA_URL = os.environ.get(
    "WORKBUDDY_QUOTA_URL",
    "https://www.workbuddy.cn/v2/billing/meter/get-enterprise-user-usage")

# Quota polling cadence: idle follows the GUI refresh (5s); while a bridge
# request is in flight or just finished the poller speeds up to 1s so the
# recorded deduction timestamp is accurate to about a second.
QUOTA_POLL_S = 5.0
QUOTA_FAST_POLL_S = 1.0
QUOTA_FAST_WINDOW_S = 20.0

# Hy4 Flash free quota. Only reported inside the `usage.quota` object of a
# `hy4flash-free` chat response, so the bridge caches the last sample and
# refreshes it with a minimal 1-token probe request.
FREE_QUOTA_FILE = Path(os.environ.get(
    "WORKBUDDY_BRIDGE_FREE_QUOTA", str(STATE_DIR / "free-quota.json")))
FREE_QUOTA_MODEL = os.environ.get("WORKBUDDY_FREE_QUOTA_MODEL", "hy4flash-free")
FREE_QUOTA_ENABLED = os.environ.get("WORKBUDDY_FREE_QUOTA_PROBE", "1") != "0"
# Retry cadence when no sample is cached yet (and fallback TTL when the
# upstream omits reset_at). Probes are event-driven otherwise: only when there
# is no sample or right after reset_at, so they do not add noise to the
# account request history.
FREE_QUOTA_PROBE_INTERVAL_S = float(os.environ.get("WORKBUDDY_FREE_QUOTA_INTERVAL", "900"))
FREE_QUOTA_TTL_S = float(os.environ.get("WORKBUDDY_FREE_QUOTA_TTL", "600"))
# Never probe more often than this, whatever triggered it.
FREE_QUOTA_MIN_GAP_S = float(os.environ.get("WORKBUDDY_FREE_QUOTA_MIN_GAP", "60"))

# Per-request usage history from the workbuddy.cn account usage page API.
# The live endpoint above only returns current-cycle totals; the usage page
# exposes every request with its credit cost and timestamp, authenticated by
# the web session cookies (session + session_2).
QUOTA_HISTORY_FILE = Path(os.environ.get(
    "WORKBUDDY_BRIDGE_QUOTA_HISTORY", str(STATE_DIR / "quota-history.jsonl")))
QUOTA_AUTH_FILE = Path(os.environ.get(
    "WORKBUDDY_BRIDGE_QUOTA_AUTH", str(STATE_DIR / "quota-auth.json")))
QUOTA_HISTORY_URL = os.environ.get(
    "WORKBUDDY_QUOTA_HISTORY_URL",
    "https://www.workbuddy.cn/billing/meter/get-user-request-usage")
# Earliest date the usage page allows selecting; backfill starts here.
QUOTA_HISTORY_EARLIEST = os.environ.get("WORKBUDDY_QUOTA_EARLIEST", "2025-12-01")
# Incremental sync picks up late-listed rows with this much overlap.
QUOTA_HISTORY_SYNC_S = 60.0
QUOTA_HISTORY_FULL_S = 6 * 3600.0
QUOTA_HISTORY_OVERLAP_S = 24 * 3600.0
# Auto-detect the web session cookie from local login state (WorkBuddy desktop
# app, Chrome/Edge/Brave/Chromium, Firefox) so history sync needs no manual
# copy/paste. Set to 0 to disable local sniffing.
QUOTA_CHROME_IMPORT = os.environ.get("WORKBUDDY_QUOTA_CHROME_IMPORT", "1") != "0"
# Dedicated browser profile used for the one-time login window.
LOGIN_BROWSER_DIR = Path(os.environ.get(
    "WORKBUDDY_BRIDGE_LOGIN_BROWSER", str(STATE_DIR / "login-browser")))
# How long the login window waits for the user to finish logging in.
LOGIN_BROWSER_TIMEOUT_S = float(os.environ.get("WORKBUDDY_BRIDGE_LOGIN_TIMEOUT", "300"))

# Fallback used only when models.json does not exist and no catalogue is reachable.
DEFAULT_MODELS = [
    {"id": "auto", "real_model": None, "context_window": 200000,
     "name": "WorkBuddy Auto", "capabilities": ["chat", "tools", "reasoning"]},
]

_PRODUCT_JSON_REL = Path("resources/app.asar.unpacked/cli/product.json")


def _version_key(name: str) -> tuple:
    parts = []
    for chunk in name.replace("-", ".").split("."):
        parts.append(int(chunk) if chunk.isdigit() else -1)
    return tuple(parts)


def product_json_from_install_dir(install_dir: Path) -> list[Path]:
    """product.json paths for one WorkBuddy install root.

    Covers both the flat layout (<dir>/resources/...) and the versioned
    Windows layout (<dir>/versions/<ver>/resources/...), newest version first.
    """
    out: list[Path] = []
    versions_dir = install_dir / "versions"
    if versions_dir.is_dir():
        try:
            # Skip hidden staging/cleanup dirs such as `.5.13.1.gc-deleting`.
            versions = sorted(
                (d for d in versions_dir.iterdir()
                 if d.is_dir() and not d.name.startswith(".")),
                key=lambda d: _version_key(d.name), reverse=True)
        except OSError:
            versions = []
        out += [v / _PRODUCT_JSON_REL for v in versions]
    out.append(install_dir / _PRODUCT_JSON_REL)
    return out


def _win_fixed_drives() -> list[str]:
    """Drive letters of fixed local disks (avoids probing empty/optical drives)."""
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        mask = kernel32.GetLogicalDrives()
        return [chr(ord("A") + i) for i in range(26)
                if mask & (1 << i) and kernel32.GetDriveTypeW(f"{chr(ord('A') + i)}:\\") == 3]
    except Exception:
        return ["C"]


def _win_registry_install_dirs() -> list[Path]:
    """Install dirs advertised by WorkBuddy's uninstall registry entries."""
    out: list[Path] = []
    try:
        import winreg
    except ImportError:
        return out
    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, sub in roots:
        try:
            with winreg.OpenKey(hive, sub) as key:
                count = winreg.QueryInfoKey(key)[0]
                for i in range(count):
                    try:
                        name = winreg.EnumKey(key, i)
                        with winreg.OpenKey(key, name) as item:
                            def val(field):
                                try:
                                    return winreg.QueryValueEx(item, field)[0]
                                except OSError:
                                    return None
                            display = val("DisplayName") or ""
                            if not display.lower().startswith("workbuddy"):
                                continue
                            icon = val("DisplayIcon") or ""
                            if icon:
                                exe = Path(icon.split(",", 1)[0].strip().strip('"'))
                                out.append(exe.parent)
                            loc = val("InstallLocation") or ""
                            if loc:
                                out.append(Path(loc))
                    except OSError:
                        continue
        except OSError:
            continue
    return out


def _win_install_dirs() -> list[Path]:
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData/Local")))
    dirs: list[Path] = [
        local / "Programs" / "WorkBuddy",
        local / "WorkBuddy",
    ]
    for env in ("PROGRAMFILES", "PROGRAMW6432", "PROGRAMFILES(X86)"):
        v = os.environ.get(env)
        if v:
            dirs.append(Path(v) / "WorkBuddy")
    dirs += _win_registry_install_dirs()
    for letter in _win_fixed_drives():
        drive = Path(f"{letter}:/")
        for sub in ("Program Files", "Program Files (x86)", "Programs"):
            dirs.append(drive / sub / "WorkBuddy")
    seen: set[str] = set()
    unique: list[Path] = []
    for d in dirs:
        k = str(d).lower()
        if k not in seen:
            seen.add(k)
            unique.append(d)
    return unique


def product_json_candidates() -> list[Path]:
    """Known WorkBuddy product.json locations for the current OS."""
    home = Path.home()
    candidates: list[Path] = []
    if IS_WIN:
        for install_dir in _win_install_dirs():
            candidates += product_json_from_install_dir(install_dir)
    else:
        if IS_MAC:
            candidates.append(Path(
                "/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/product.json"))
            candidates.append(
                home / "Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/product.json")
        candidates += [
            home / ".local/share/WorkBuddy/resources/app.asar.unpacked/cli/product.json",
            Path("/usr/local/share/WorkBuddy/resources/app.asar.unpacked/cli/product.json"),
        ]
    return candidates
