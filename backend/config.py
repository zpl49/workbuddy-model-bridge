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
GUI_BUILD = "20261221c"

REGISTRY_FILE = Path(os.environ.get("WORKBUDDY_BRIDGE_REGISTRY", str(STATE_DIR / "bridge.json")))
STATS_FILE = Path(os.environ.get("WORKBUDDY_BRIDGE_STATE", str(STATE_DIR / "stats.json")))
KEY_FILE = STATE_DIR / "api-key.txt"
MODELS_FILE = PROJECT_ROOT / "models.json"

# Reasoning effort levels exposed to clients and mapped for upstream.
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultracode")

# Direct WorkBuddy model API (OpenAI Chat Completions, streaming required).
UPSTREAM_URL = os.environ.get(
    "WORKBUDDY_UPSTREAM_URL", "https://www.workbuddy.cn/v2/chat/completions")

# Fallback used only when models.json is missing.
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
            versions = sorted(
                (d for d in versions_dir.iterdir() if d.is_dir()),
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
