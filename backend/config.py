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


def product_json_candidates() -> list[Path]:
    """Known WorkBuddy product.json locations for the current OS."""
    home = Path.home()
    candidates: list[Path] = []
    if IS_WIN:
        local = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData/Local")))
        program_files = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        for root in (local / "Programs", local, program_files):
            candidates.append(
                root / "WorkBuddy" / "resources/app.asar.unpacked/cli/product.json")
    else:
        if IS_MAC:
            candidates.append(Path(
                "/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/product.json"))
        candidates += [
            home / ".local/share/WorkBuddy/resources/app.asar.unpacked/cli/product.json",
            Path("/usr/local/share/WorkBuddy/resources/app.asar.unpacked/cli/product.json"),
        ]
    return candidates
