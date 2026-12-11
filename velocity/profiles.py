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

from velocity.config import (
    ScannerConfig,
    SizingConfig,
    VelocityConfig,
    WindowConfig,
    reject_live,
    sizing_for_bankroll,
)
from velocity.persistence.store import (
    DAILY_SUMMARY_FILE,
    STATE_FILE,
    TRADE_LOG_FILE,
)

# What ``--profile all`` runs. five30, halfwallet, and sniper stay loadable
# so an old wallet can still be inspected, but they are not in the bracket.
ACTIVE_PROFILE_NAMES: Tuple[str, ...] = (
    "every15",
    "fade",
    "spread_mm",
    "venue_lag",
)
LEGACY_PROFILE_NAMES: Tuple[str, ...] = (
    "five30",
    "halfwallet",
    "sniper",
)
PROFILE_NAMES: Tuple[str, ...] = ACTIVE_PROFILE_NAMES
KNOWN_PROFILE_NAMES: Tuple[str, ...] = ACTIVE_PROFILE_NAMES + LEGACY_PROFILE_NAMES
# Paper runners that are not in ``--profile all`` and cannot be armed live.
PAPER_RUNNER_NAMES: Tuple[str, ...] = ("btc15m_lead",)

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
    # Passive maker entries. Off on the legacy taker profiles.
    passive_entry: bool = False
    limit_ttl_seconds: float = 90.0
    limit_price: str = "bid"
    depth_cap_fraction: float = 0.10
    near_touch: float = 0.03
    require_ladder: bool = False
    game_winner_only: bool = False
    allowed_venues: Tuple[str, ...] = ()
    category_allow: Tuple[str, ...] = ()
    quote_both: bool = False
    min_spread_width: Optional[float] = None
    max_book_depth_dollars: Optional[float] = None
    inventory_cap_pct: float = 0.0
    flatten_before_start_seconds: float = 0.0
    shadow: bool = False
    lag_cents: float = 0.03
    # BTC 15-minute lead profile. The sports loop does not trade these.
    settle_at_expiry: bool = False
    min_lead_bps: float = 5.0
    min_seconds_remaining: float = 300.0
    inside_fair: float = 0.01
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
        if self.limit_ttl_seconds <= 0.0:
            raise ValueError("limit_ttl_seconds must be positive")
        if self.limit_price not in ("bid", "mid", "ask", "touch"):
            raise ValueError("limit_price must be bid, mid, ask, or touch")
        if not 0.0 < self.depth_cap_fraction <= 1.0:
            raise ValueError("depth_cap_fraction must be in (0, 1]")
        if self.near_touch <= 0.0:
            raise ValueError("near_touch must be positive")
        if self.min_spread_width is not None and self.min_spread_width <= 0.0:
            raise ValueError("min_spread_width must be positive")
        if self.max_book_depth_dollars is not None and self.max_book_depth_dollars <= 0.0:
            raise ValueError("max_book_depth_dollars must be positive")
        if not 0.0 <= self.inventory_cap_pct < 1.0:
            raise ValueError("inventory_cap_pct must be in [0, 1)")
        if self.flatten_before_start_seconds < 0.0:
            raise ValueError("flatten_before_start_seconds cannot be negative")
        if self.lag_cents <= 0.0:
            raise ValueError("lag_cents must be positive")
        if self.shadow and self.quote_both:
            raise ValueError("shadow mode does not quote")
        if self.min_lead_bps <= 0.0:
            raise ValueError("min_lead_bps must be positive")
        if self.min_seconds_remaining < 0.0:
            raise ValueError("min_seconds_remaining cannot be negative")
        if not 0.0 < self.inside_fair < 1.0:
            raise ValueError("inside_fair must sit inside (0, 1)")
        if self.settle_at_expiry and self.use_reversal_exit:
            raise ValueError("expiry settlement does not use a reversal exit")
        if self.settle_at_expiry and not 20.0 <= self.limit_ttl_seconds <= 30.0:
            raise ValueError("expiry settlement rests a limit for 20 to 30 seconds")


def budget_window_start(now_ts: float, budget_seconds: float) -> float:
    """Clock-aligned start of the budget window that contains ``now_ts``."""
    if budget_seconds <= 0.0:
        raise ValueError("budget_seconds must be positive")
    return math.floor(now_ts / budget_seconds) * budget_seconds


EVERY15 = ProfileSpec(
    name="every15",
    description=(
        "At most one trade per 15-minute window, and only the best deep "
        "Polymarket US game winner in the 0.20-0.80 band. A standout score "
        "is taken early; otherwise the best name of the window is taken in "
        "the last two minutes. The entry is a passive limit at the bid that "
        "rests up to 90 seconds and fills only when the ask crosses it. "
        "Exit on the 15-minute timer or a 25% disaster stop."
    ),
    budget_seconds=15.0 * 60.0,
    max_entries=1,
    max_open=1,
    top_only=True,
    sizing_mode="adaptive",
    defer_for_best=True,
    immediate_score=0.80,
    commit_tail_seconds=120.0,
    hard_stop_fraction=0.25,
    use_reversal_exit=False,
    hold_seconds=15.0 * 60.0,
    min_book_depth_dollars=1_000.0,
    min_volume_dollars=0.0,
    max_spread=0.06,
    min_entry_price=0.20,
    max_entry_price=0.80,
    passive_entry=True,
    limit_ttl_seconds=90.0,
    limit_price="bid",
    depth_cap_fraction=0.10,
    require_ladder=True,
    game_winner_only=True,
    allowed_venues=("polymarket_us",),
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
        "When a Polymarket US game winner jumps, rest a limit on the other "
        "side and fill only if the opposite quote crosses it. Real book "
        "depth only. Exit on a partial retrace, the 15-minute timer, or a "
        "25% disaster stop."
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
    hard_stop_fraction=0.25,
    use_reversal_exit=False,
    passive_entry=True,
    limit_ttl_seconds=90.0,
    limit_price="bid",
    depth_cap_fraction=0.10,
    require_ladder=True,
    game_winner_only=True,
    allowed_venues=("polymarket_us",),
    min_book_depth_dollars=250.0,
    min_entry_price=0.10,
    max_entry_price=0.90,
)

SPREAD_MM = ProfileSpec(
    name="spread_mm",
    description=(
        "Quote both sides with paper limits on mid-liquidity Polymarket US "
        "books that are at least 2 cents wide, college basketball and UFC "
        "game winners. Inventory is capped. Flatten before tip-off."
    ),
    budget_seconds=15.0 * 60.0,
    max_entries=20,
    max_open=1,
    hard_stop_fraction=0.25,
    use_reversal_exit=False,
    passive_entry=True,
    limit_ttl_seconds=90.0,
    limit_price="bid",
    depth_cap_fraction=0.10,
    require_ladder=True,
    game_winner_only=True,
    allowed_venues=("polymarket_us",),
    category_allow=("ncaab", "ncaamb", "cbb", "college", "ufc", "mma"),
    quote_both=True,
    min_spread_width=0.02,
    min_book_depth_dollars=200.0,
    max_book_depth_dollars=8_000.0,
    inventory_cap_pct=0.10,
    flatten_before_start_seconds=180.0,
    min_entry_price=0.15,
    max_entry_price=0.85,
)

BTC15M_LEAD = ProfileSpec(
    name="btc15m_lead",
    description=(
        "Paper only. Shadow-log each Polymarket US BTC 15-minute window "
        "against a public spot print. When the spot is at least 5 bps off "
        "the open and 5 minutes remain, rest a passive buy 1 cent inside "
        "fair, capped at 10 percent of the 3-cent ladder, for 25 seconds. "
        "No hard stop and no late exit. Settle at the window close."
    ),
    budget_seconds=15.0 * 60.0,
    max_entries=4,
    max_open=1,
    hard_stop_fraction=0.99,
    use_reversal_exit=False,
    passive_entry=True,
    limit_ttl_seconds=25.0,
    limit_price="bid",
    depth_cap_fraction=0.10,
    near_touch=0.03,
    require_ladder=True,
    allowed_venues=("polymarket_us",),
    settle_at_expiry=True,
    min_lead_bps=5.0,
    min_seconds_remaining=300.0,
    inside_fair=0.01,
    paper_only=True,
)

VENUE_LAG = ProfileSpec(
    name="venue_lag",
    description=(
        "Shadow mode. Read Kalshi, and any other reference book, without "
        "placing an order. When Polymarket US lags a 3 cent move, log a "
        "hypothetical resting maker entry and its later markout."
    ),
    budget_seconds=15.0 * 60.0,
    max_entries=20,
    max_open=20,
    hard_stop_fraction=0.25,
    use_reversal_exit=False,
    passive_entry=True,
    limit_ttl_seconds=120.0,
    limit_price="bid",
    require_ladder=True,
    allowed_venues=("polymarket_us",),
    shadow=True,
    lag_cents=0.03,
)

PROFILES: Dict[str, ProfileSpec] = {
    spec.name: spec
    for spec in (
        EVERY15,
        FADE,
        SPREAD_MM,
        VENUE_LAG,
        FIVE30,
        HALFWALLET,
        SNIPER,
        BTC15M_LEAD,
    )
}


def get_profile(name: str) -> ProfileSpec:
    """Return the built-in spec. Raises ``KeyError`` for an unknown name."""
    key = name.strip().lower()
    if key == "all":
        raise KeyError("all")
    try:
        return PROFILES[key]
    except KeyError:
        known = ", ".join(PROFILE_NAMES + PAPER_RUNNER_NAMES)
        raise KeyError("unknown profile %r (expected %s)" % (name, known))


def all_profiles() -> Tuple[ProfileSpec, ...]:
    return tuple(PROFILES[name] for name in PROFILE_NAMES)


def velocity_config_for(
    spec: ProfileSpec,
    bankroll: Optional[float] = None,
) -> VelocityConfig:
    """Paper config whose caps and exits match the profile.

    ``bankroll`` scales the stake, floor, and halve point from the $50
    baseline. Omit it to keep the $50 sizing defaults.
    """
    if bankroll is None:
        sizing = SizingConfig(max_position_pct=spec.max_position_pct)
    else:
        sizing = sizing_for_bankroll(bankroll, max_position_pct=spec.max_position_pct)
    window = WindowConfig(
        hard_stop_fraction=spec.hard_stop_fraction,
        retrace_threshold=spec.retrace_threshold,
    )
    scanner_overrides = {}
    if spec.passive_entry or spec.quote_both or spec.shadow or spec.require_ladder:
        # US books often report volume as 0. Depth, not that field, is the gate.
        scanner_overrides["min_volume_dollars"] = 0.0
        if spec.min_book_depth_dollars > 0.0:
            scanner_overrides["min_book_depth_dollars"] = spec.min_book_depth_dollars
        if spec.quote_both or spec.shadow:
            scanner_overrides["min_abs_velocity"] = 0.0
    scanner = ScannerConfig(**scanner_overrides) if scanner_overrides else ScannerConfig()
    return VelocityConfig(
        sizing=sizing,
        window=window,
        scanner=scanner,
        paper_only=True,
    )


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
    """Resolve ``None`` or ``all`` to the active lineup, or one explicit name."""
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
