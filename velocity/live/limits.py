"""Conservative caps for live orders.

An on-disk overlay can tighten any knob. It cannot loosen one past the
default. The live bankroll stays $50.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Optional

LIMITS_FILE = "live_limits.json"

_INT_FIELDS = {"min_closed_trades", "min_distinct_days", "cancel_retries"}


@dataclass(frozen=True)
class LiveLimits:
    """Defaults are the loosest values the loader will accept."""

    min_closed_trades: int = 30
    min_distinct_days: int = 3
    max_drawdown_pct: float = 0.20
    starting_bankroll: float = 50.0
    max_position_pct: float = 0.25
    max_per_bet: float = 12.50
    max_daily_loss_profile: float = 20.0
    max_daily_loss_total: float = 50.0
    max_open_exposure: float = 100.0
    cancel_retries: int = 3


def normalize(limits: LiveLimits) -> LiveLimits:
    """Pull every knob to the conservative side of the defaults."""
    defaults = LiveLimits()
    return LiveLimits(
        min_closed_trades=max(int(limits.min_closed_trades), defaults.min_closed_trades),
        min_distinct_days=max(int(limits.min_distinct_days), defaults.min_distinct_days),
        max_drawdown_pct=_tighter_fraction(
            limits.max_drawdown_pct, defaults.max_drawdown_pct
        ),
        starting_bankroll=defaults.starting_bankroll,
        max_position_pct=_tighter_fraction(
            limits.max_position_pct, defaults.max_position_pct
        ),
        max_per_bet=_tighter_money(limits.max_per_bet, defaults.max_per_bet),
        max_daily_loss_profile=_tighter_money(
            limits.max_daily_loss_profile, defaults.max_daily_loss_profile
        ),
        max_daily_loss_total=_tighter_money(
            limits.max_daily_loss_total, defaults.max_daily_loss_total
        ),
        max_open_exposure=_tighter_money(
            limits.max_open_exposure, defaults.max_open_exposure
        ),
        cancel_retries=max(int(limits.cancel_retries), defaults.cancel_retries),
    )


def load_limits(root: Path) -> LiveLimits:
    """Read ``<root>/live_limits.json`` and clamp it. A bad file keeps the defaults."""
    path = root / LIMITS_FILE
    if not path.is_file():
        return normalize(LiveLimits())
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError, ValueError):
        return normalize(LiveLimits())
    if not isinstance(data, dict):
        return normalize(LiveLimits())
    raw = LiveLimits()
    updates = {}
    for item in fields(LiveLimits):
        if item.name not in data:
            continue
        parsed = _parse_number(item.name, data[item.name])
        if parsed is None:
            continue
        updates[item.name] = parsed
    if not updates:
        return normalize(raw)
    try:
        return normalize(LiveLimits(**{**_as_kwargs(raw), **updates}))
    except (TypeError, ValueError):
        return normalize(LiveLimits())


def _as_kwargs(limits: LiveLimits) -> dict:
    return {item.name: getattr(limits, item.name) for item in fields(LiveLimits)}


def _parse_number(name: str, value: object) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if name in _INT_FIELDS:
        return int(number)
    return number


def _tighter_money(value: float, cap: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return cap
    if number <= 0.0:
        return cap
    return min(number, cap)


def _tighter_fraction(value: float, cap: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return cap
    if number <= 0.0:
        return cap
    return min(number, cap)
