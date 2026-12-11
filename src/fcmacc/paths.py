"""Filesystem locations. Everything is overridable by environment variables
so tests and other machines can relocate the runtime state."""

import os
from pathlib import Path

ROOT = Path(os.environ.get("FCMACC_ROOT", Path(__file__).resolve().parents[2]))
DATA_DIR = Path(os.environ.get("FCMACC_DATA", ROOT / "data"))
DB_PATH = Path(os.environ.get("FCMACC_DB", DATA_DIR / "fcmacc.db"))
BACKUP_DIR = Path(os.environ.get("FCMACC_BACKUPS", DATA_DIR / "backups"))
CONFIG_DIR = ROOT / "config"
RECORDS_DIR = ROOT / "records"

HOME = Path.home()
CODEX_HOME = Path(os.environ.get("CODEX_HOME", HOME / ".codex"))
CLAUDE_HOME = Path(os.environ.get("CLAUDE_HOME", HOME / ".claude"))

# CLI binaries are bundled inside the desktop apps and are not on PATH.
CODEX_CLI = os.environ.get(
    "FCMACC_CODEX_CLI",
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
)
CLAUDE_CLI = os.environ.get("FCMACC_CLAUDE_CLI", "")  # resolved lazily, see adapters.py
GEMINI_CLI = os.environ.get("FCMACC_GEMINI_CLI", "")  # not installed as of 2026-12-11


def ensure_dirs():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
