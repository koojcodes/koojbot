"""Named paper-strategy profiles.

Each profile is a budget of trades inside a clock window, plus the gates
that decide whether a scanned market is worth one of those trades. Wallets
stay isolated. Nothing here places a live order.

Thresholds live on the profile. A ``thresholds.json`` file in that
profile's state directory can replace any field except the name and the
paper-only lock.
"""

from __future__ import annotations

import json
import math
import shutil
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple

from velocity.config import SizingConfig, VelocityConfig, WindowConfig, reject_live
from velocity.persistence.store import (
    DAILY_SUMMARY_FILE,
    STATE_FILE,
    TRADE_LOG_FILE,
)

PROFILE_NAMES: Tuple[str, ...] = (
    "every15",
    "five30",
    "halfwallet",
    "sniper",
    "fade",
)

_LEGACY_FILES = (STATE_FILE, TRADE_LOG_FILE, DAILY_SUMMARY_FILE)
_LOCKED_FIELDS = {"name", "paper_only", "description"}


@dataclass(frozen=True)
class ProfileSpec:
    """One paper experiment. Thresholds are per profile and overridable."""

    name: str
    description: str
    budget_seconds: float
    max_entries: int
    max_open: int
    sizing_mode: str = "adaptive"
    wallet_fraction: float = 0.50
    size_up_factor: float = 1.0
    max_position_pct: float = 0.25
    min_score: float = 0.0
    top_only: bool = False
    sniper: bool = False
    sniper_score: float = 0.80
    sharp_velocity: float = 0.03
    fresh_event_seconds: float = 180.0
    fade: bool = False
    fade_move: float = 0.06
    fade_lookback_seconds: float = 180.0
    fade_retrace_fraction: float = 0.40
    hard_stop_fraction: float = 0.15
    retrace_threshold: float = 0.03
    use_reversal_exit: bool = True
    hold_seconds: Optional[float] = None
    defer_for_best: bool = False
    immediate_score: float = 0.80
    commit_tail_seconds: float = 300.0
    max_new_per_cycle: int = 1
    # High-conviction gate. Off for every profile except every15, so the
    # other four keep the scanner's bar and their own entry rules.
    conviction: bool = False
    min_book_depth_dollars: float = 0.0
    min_volume_dollars: float = 0.0
    max_spread: Optional[float] = None
    min_abs_velocity: float = 0.0
    max_quote_age_seconds: Optional[float] = None
    max_move_age_seconds: Optional[float] = None
    min_entry_price: float = 0.0
    max_entry_price: float = 1.0
    momentum_lookback_seconds: float = 180.0
    momentum_min_move: float = 0.03
    momentum_min_points: int = 3
    momentum_min_span_seconds: float = 60.0
    min_hold_seconds: float = 0.0
    max_hold_seconds: Optional[float] = None
    thesis_hold: bool = False
    paper_only: bool = True

    def __post_init__(self) -> None:
        reject_live(self.paper_only)
        if not self.name:
            raise ValueError("profile name is required")
        if self.budget_seconds <= 0.0:
            raise ValueError("budget_seconds must be positive")
        if self.max_entries < 1 or self.max_open < 1:
            raise ValueError("entry and open caps must be at least 1")
        if self.max_new_per_cycle < 1:
            raise ValueError("max_new_per_cycle must be at least 1")
        if self.sizing_mode not in ("adaptive", "wallet_fraction"):
            raise ValueError("sizing_mode must be adaptive or wallet_fraction")
        if not 0.0 < self.wallet_fraction < 1.0:
            raise ValueError("wallet_fraction must stay strictly under 100%")
        if self.size_up_factor <= 0.0:
            raise ValueError("size_up_factor must be positive")
        if not 0.0 < self.max_position_pct < 1.0:
            raise ValueError("max_position_pct must stay strictly under 100%")
        if self.sizing_mode == "wallet_fraction" and self.wallet_fraction > self.max_position_pct + 1e-9:
            raise ValueError("wallet_fraction cannot exceed max_position_pct")
        if self.min_score < 0.0 or self.sniper_score < 0.0 or self.immediate_score < 0.0:
            raise ValueError("scores cannot be negative")
        if self.sharp_velocity < 0.0:
            raise ValueError("sharp_velocity cannot be negative")
        if self.fresh_event_seconds <= 0.0 or self.fade_lookback_seconds <= 0.0:
            raise ValueError("lookbacks must be positive")
        if self.fade_move <= 0.0:
            raise ValueError("fade_move must be positive")
        if not 0.0 < self.fade_retrace_fraction <= 1.0:
            raise ValueError("fade_retrace_fraction must be in (0, 1]")
        if not 0.0 < self.hard_stop_fraction < 1.0:
            raise ValueError("hard_stop_fraction must be between 0 and 1")
        if self.retrace_threshold <= 0.0:
            raise ValueError("retrace_threshold must be positive")
        if self.commit_tail_seconds < 0.0:
            raise ValueError("commit_tail_seconds cannot be negative")
        if self.hold_seconds is not None and self.hold_seconds <= 0.0:
            raise ValueError("hold_seconds must be positive")
        if self.min_book_depth_dollars < 0.0 or self.min_volume_dollars < 0.0:
            raise ValueError("liquidity minimums cannot be negative")
        if self.max_spread is not None and self.max_spread <= 0.0:
            raise ValueError("max_spread must be positive")
        if self.min_abs_velocity < 0.0:
            raise ValueError("min_abs_velocity cannot be negative")
        if self.max_quote_age_seconds is not None and self.max_quote_age_seconds < 0.0:
            raise ValueError("max_quote_age_seconds cannot be negative")
        if self.max_move_age_seconds is not None and self.max_move_age_seconds < 0.0:
            raise ValueError("max_move_age_seconds cannot be negative")
        if not 0.0 <= self.min_entry_price < self.max_entry_price <= 1.0:
            raise ValueError("entry prices must sit inside [0, 1]")
        if self.momentum_lookback_seconds <= 0.0:
            raise ValueError("momentum_lookback_seconds must be positive")
        if self.momentum_min_move < 0.0:
            raise ValueError("momentum_min_move cannot be negative")
        if self.momentum_min_points < 2:
            raise ValueError("momentum_min_points must be at least 2")
        if self.momentum_min_span_seconds < 0.0:
            raise ValueError("momentum_min_span_seconds cannot be negative")
        if self.min_hold_seconds < 0.0:
            raise ValueError("min_hold_seconds cannot be negative")
        if self.max_hold_seconds is not None and self.max_hold_seconds <= 0.0:
            raise ValueError("max_hold_seconds must be positive")
        if (
            self.thesis_hold
            and (
                self.max_hold_seconds is None
                or self.max_hold_seconds <= self.min_hold_seconds
            )
        ):
            raise ValueError("thesis hold needs a hard max longer than the minimum hold")


def budget_window_start(now_ts: float, budget_seconds: float) -> float:
    """Clock-aligned start of the budget window that contains ``now_ts``."""
    if budget_seconds <= 0.0:
        raise ValueError("budget_seconds must be positive")
    return math.floor(now_ts / budget_seconds) * budget_seconds


EVERY15 = ProfileSpec(
    name="every15",
    description=(
        "At most one trade per 15-minute window, and only on a high-conviction "
        "setup. The window is a cap, not a quota: sit out when nothing clears "
        "the bar. A position is not sold on the soft timer while it is still "
        "on thesis. The hard stop and a 30-minute max hold still apply."
    ),
    budget_seconds=15.0 * 60.0,
    max_entries=1,
    max_open=1,
    top_only=True,
    sizing_mode="adaptive",
    min_score=0.85,
    conviction=True,
    min_book_depth_dollars=5_000.0,
    min_volume_dollars=10_000.0,
    max_spread=0.025,
    min_abs_velocity=0.01,
    max_quote_age_seconds=45.0,
    max_move_age_seconds=180.0,
    min_entry_price=0.10,
    max_entry_price=0.90,
    momentum_lookback_seconds=180.0,
    momentum_min_move=0.03,
    momentum_min_points=3,
    momentum_min_span_seconds=60.0,
    min_hold_seconds=90.0,
    max_hold_seconds=30.0 * 60.0,
    thesis_hold=True,
)

FIVE30 = ProfileSpec(
    name="five30",
    description=(
        "Up to five trades per 30-minute window, one new name per cycle, "
        "only while a qualified setup is on the book."
    ),
    budget_seconds=30.0 * 60.0,
    max_entries=5,
    max_open=5,
    top_only=False,
    sizing_mode="adaptive",
)

HALFWALLET = ProfileSpec(
    name="halfwallet",
    description=(
        "Once per 60-minute window, bet half of current cash on the single "
        "best candidate. A standout score can be taken early; otherwise the "
        "best name seen in the window is taken in the last five minutes."
    ),
    budget_seconds=60.0 * 60.0,
    max_entries=1,
    max_open=1,
    sizing_mode="wallet_fraction",
    wallet_fraction=0.50,
    max_position_pct=0.50,
    top_only=True,
    defer_for_best=True,
    immediate_score=0.80,
    commit_tail_seconds=300.0,
)

SNIPER = ProfileSpec(
    name="sniper",
    description=(
        "Trade only a rare setup: the top sweet-spot score is above a high "
        "bar and a live game just changed or price velocity is sharp. "
        "Adaptive size, with a multiplier on these shots."
    ),
    budget_seconds=15.0 * 60.0,
    max_entries=1,
    max_open=1,
    sizing_mode="adaptive",
    size_up_factor=2.0,
    top_only=True,
    sniper=True,
    sniper_score=0.80,
    sharp_velocity=0.03,
    fresh_event_seconds=180.0,
    min_score=0.80,
)

FADE = ProfileSpec(
    name="fade",
    description=(
        "When a market jumps past the move threshold, take the other side. "
        "Exit on a partial retrace, a hard stop, a momentum turn, or the hold."
    ),
    budget_seconds=15.0 * 60.0,
    max_entries=1,
    max_open=1,
    sizing_mode="adaptive",
    fade=True,
    fade_move=0.06,
    fade_lookback_seconds=180.0,
    fade_retrace_fraction=0.40,
    hold_seconds=15.0 * 60.0,
    use_reversal_exit=True,
)

PROFILES: Dict[str, ProfileSpec] = {
    spec.name: spec for spec in (EVERY15, FIVE30, HALFWALLET, SNIPER, FADE)
}


def get_profile(name: str) -> ProfileSpec:
    """Return the built-in spec. Raises ``KeyError`` for an unknown name."""
    key = name.strip().lower()
    if key == "all":
        raise KeyError("all")
    try:
        return PROFILES[key]
    except KeyError:
        known = ", ".join(PROFILE_NAMES)
        raise KeyError("unknown profile %r (expected %s)" % (name, known))


def all_profiles() -> Tuple[ProfileSpec, ...]:
    return tuple(PROFILES[name] for name in PROFILE_NAMES)


def velocity_config_for(spec: ProfileSpec) -> VelocityConfig:
    """Paper config whose caps and exits match the profile."""
    sizing = SizingConfig(max_position_pct=spec.max_position_pct)
    window = WindowConfig(
        hard_stop_fraction=spec.hard_stop_fraction,
        retrace_threshold=spec.retrace_threshold,
    )
    return VelocityConfig(sizing=sizing, window=window, paper_only=True)


def _overlay(spec: ProfileSpec, data: dict) -> ProfileSpec:
    allowed = {item.name for item in fields(spec)} - _LOCKED_FIELDS
    updates = {}
    for key, value in data.items():
        if key in allowed:
            updates[key] = value
    if not updates:
        return spec
    return replace(spec, **updates)


def load_profile(root: Path, name: str) -> ProfileSpec:
    """Built-in spec, with ``<root>/<name>/thresholds.json`` applied when present.

    A missing or unreadable file keeps the built-in thresholds. A file that
    fails validation also keeps the built-in thresholds so one bad overlay
    cannot stop the other profiles.
    """
    spec = get_profile(name)
    path = root / spec.name / "thresholds.json"
    if not path.is_file():
        return spec
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return spec
    if not isinstance(data, dict):
        return spec
    try:
        return _overlay(spec, data)
    except (TypeError, ValueError):
        return spec


def migrate_legacy_state(root: Path, profile: str = "every15") -> bool:
    """Copy a pre-profile state directory into ``<profile>/`` once.

    The original files stay where they are. If the profile already has a
    state file, nothing is copied. Missing files and copy errors are ignored
    so a startup never dies on an old layout.
    """
    try:
        get_profile(profile)
    except KeyError:
        return False
    legacy = root / STATE_FILE
    if not legacy.is_file():
        return False
    dest_dir = root / profile
    dest_state = dest_dir / STATE_FILE
    if dest_state.exists():
        return False
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    copied = False
    for name in _LEGACY_FILES:
        src = root / name
        if not src.is_file():
            continue
        try:
            shutil.copy2(str(src), str(dest_dir / name))
            copied = True
        except OSError:
            continue
    return copied


def profile_names(selected: Optional[Sequence[str]] = None) -> Tuple[str, ...]:
    """Resolve ``None`` or ``all`` to the five names, or one explicit name."""
    if selected is None:
        return PROFILE_NAMES
    names = []
    for item in selected:
        key = item.strip().lower()
        if key == "all":
            return PROFILE_NAMES
        if key not in PROFILES:
            raise KeyError(key)
        if key not in names:
            names.append(key)
    return tuple(names)
