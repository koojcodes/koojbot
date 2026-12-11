"""Per-profile paper/live flag and the HALT file.

The mode file lives beside the paper wallet. It stores the switch, never
a credential.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from velocity.live import LIVE_VENUE
from velocity.profiles import KNOWN_PROFILE_NAMES

MODE_FILE = "live_mode.json"
HALT_FILE = "HALT"


def mode_path(root: Path, profile: str) -> Path:
    return root / profile / MODE_FILE


def halt_path(root: Path) -> Path:
    return root / HALT_FILE


def halt_present(root: Path) -> bool:
    return halt_path(root).is_file()


def write_halt(root: Path, reason: str) -> None:
    path = halt_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, reason.strip() + "\n")


def read_mode(root: Path, profile: str) -> str:
    """``paper`` unless the file says exactly ``live``."""
    path = mode_path(root, profile)
    if not path.is_file():
        return "paper"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError, ValueError):
        return "paper"
    if not isinstance(data, dict):
        return "paper"
    if data.get("mode") == "live":
        return "live"
    return "paper"


def is_live(root: Path, profile: str) -> bool:
    return read_mode(root, profile) == "live"


def write_mode(root: Path, profile: str, mode: str, reason: str) -> None:
    if mode not in ("paper", "live"):
        raise ValueError("mode must be paper or live")
    payload = {
        "mode": mode,
        "venue": LIVE_VENUE,
        "reason": reason,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    path = mode_path(root, profile)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, json.dumps(payload, indent=2) + "\n")


def enforce_halt(root: Path, profile: str = "") -> str:
    """If HALT exists, revert the profile (or every profile) to paper.

    Returns a note for the engine cycle, or an empty string when there is
    nothing to do. Safe to call on every cycle.
    """
    if not halt_present(root):
        return ""
    names = (profile,) if profile else KNOWN_PROFILE_NAMES
    reverted = []
    for name in names:
        if not name:
            continue
        if is_live(root, name):
            write_mode(root, name, "paper", "halt_file")
            reverted.append(name)
    if reverted:
        return "HALT file present; reverted %s to paper" % ", ".join(reverted)
    return "HALT file present; live trading off"


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(str(tmp), str(path))
