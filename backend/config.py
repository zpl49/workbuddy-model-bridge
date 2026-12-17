"""Static configuration: paths, constants, CLI discovery.

Everything is resolved relative to the project root so the folder can be
moved as a unit without editing code. Discovery covers macOS, Windows and
Linux layouts.
"""
import os
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = PROJECT_ROOT / "state"
FRONTEND_DIR = PROJECT_ROOT / "frontend"
STATE_DIR.mkdir(parents=True, exist_ok=True)

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

# Bump when frontend assets change; used as a cache-busting key.
GUI_BUILD = "20261218c"

REGISTRY_FILE = Path(os.environ.get("CODEBUDDY_BRIDGE_REGISTRY", str(STATE_DIR / "bridge.json")))
STATS_FILE = Path(os.environ.get("CODEBUDDY_BRIDGE_STATE", str(STATE_DIR / "stats.json")))
KEY_FILE = STATE_DIR / "api-key.txt"
MODELS_FILE = PROJECT_ROOT / "models.json"

# Effort levels accepted by the CLI's --effort flag.
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultracode")

# Fallback used only when models.json is missing.
DEFAULT_MODELS = [
    {"id": "auto", "real_model": None, "context_window": 200000,
     "name": "CodeBuddy Auto", "capabilities": ["chat", "tools", "reasoning"]},
]


def cli_candidates() -> list[str]:
    """Known CLI locations for the current OS (searched after the env override)."""
    home = Path.home()
    candidates: list[str] = []
    if IS_WIN:
        local = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData/Local")))
        program_files = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        for root in (local / "Programs", local, program_files):
            for vendor in ("WorkBuddy", "CodeBuddy"):
                candidates.append(str(root / vendor / "resources/app.asar.unpacked/cli/bin/codebuddy.cmd"))
                candidates.append(str(root / vendor / "resources/app.asar.unpacked/cli/bin/codebuddy"))
        which = shutil.which("codebuddy") or shutil.which("codebuddy.cmd")
        if which:
            candidates.append(which)
    else:
        if IS_MAC:
            candidates += [
                "/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy",
                "/Applications/CodeBuddy.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy",
            ]
        candidates += [
            str(home / ".local/bin/codebuddy"),
            "/usr/local/bin/codebuddy",
            "/opt/homebrew/bin/codebuddy",
        ]
        which = shutil.which("codebuddy")
        if which:
            candidates.append(which)
    return candidates


def detect_cli() -> str:
    """Locate the CodeBuddy CLI: env override, then known install paths."""
    env = os.environ.get("CODEBUDDY_CLI")
    if env and os.path.exists(env):
        return env
    candidates = cli_candidates()
    for path in candidates:
        if os.path.exists(path):
            return path
    return candidates[0] if candidates else "codebuddy"


CLI_BIN = detect_cli()
