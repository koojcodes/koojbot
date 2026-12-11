"""Defaults for the paper velocity approach.

Numbers that Logan named (bankroll, stake, window, halt, Kelly cap) are the
defaults. A few knobs the spec requires without a figure — hard stop,
retrace, sweet-spot centers, liquidity floors — are scaffold defaults and
are marked that way on the fields.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Tuple


def reject_live(paper_only: bool) -> None:
    """Refuse any attempt to turn this package into a live trader."""
    if paper_only is not True:
        raise ValueError(
            "velocity config stays paper-only. Per-profile live mode is a "
            "separate switch and defaults off."
        )


@dataclass(frozen=True)
class SizingConfig:
    """Adaptive stake on a paper bankroll."""

    starting_bankroll: float = 50.0
    base_size: float = 5.0
    window: int = 20
    raise_factor: float = 1.25
    cut_factor: float = 0.5
    size_floor: float = 2.0
    drawdown_reset_pct: float = 0.20
    max_position_pct: float = 0.25
    daily_halt_pct: float = 0.40
    bankroll_halve_at: float = 200.0
    paper_only: bool = True

    def __post_init__(self) -> None:
        reject_live(self.paper_only)
        if self.window < 3:
            raise ValueError("sizing window must cover the last-three rule")
        if self.raise_factor <= 1.0:
            raise ValueError("raise_factor must be greater than 1")
        if not 0.0 < self.cut_factor < 1.0:
            raise ValueError("cut_factor must be between 0 and 1")
        if self.size_floor <= 0.0:
            raise ValueError("size_floor must be positive")
        if self.base_size < self.size_floor:
            raise ValueError("base_size cannot sit below the floor")
        if self.starting_bankroll <= 0.0:
            raise ValueError("starting_bankroll must be positive")
        if not 0.0 < self.max_position_pct < 1.0:
            raise ValueError("max_position_pct must stay strictly under 100%")
        if self.base_size > self.starting_bankroll * self.max_position_pct:
            raise ValueError("base_size exceeds the per-trade bankroll cap")
        if not 0.0 < self.drawdown_reset_pct < 1.0:
            raise ValueError("drawdown_reset_pct must be between 0 and 1")
        if not 0.0 < self.daily_halt_pct < 1.0:
            raise ValueError("daily_halt_pct must be between 0 and 1")
        if self.bankroll_halve_at <= 0.0:
            raise ValueError("bankroll_halve_at must be positive")


# The named $50 book. ``sizing_for_bankroll`` scales the dollar knobs
# from these figures. Ratios (halt, drawdown reset, position percent) stay.
BASELINE_BANKROLL = 50.0
BASELINE_BASE_SIZE = 5.0
BASELINE_SIZE_FLOOR = 2.0
BASELINE_HALVE_AT = 200.0


def sizing_for_bankroll(
    bankroll: float,
    max_position_pct: float = 0.25,
) -> SizingConfig:
    """Scale the $50 stake, floor, and halve point with ``bankroll``.

    At $500 the stake is $50, the floor is $20, and the halve threshold
    is $2,000. At $50 the result matches ``SizingConfig`` defaults.
    """
    if bankroll <= 0.0:
        raise ValueError("bankroll must be positive")
    scale = float(bankroll) / BASELINE_BANKROLL
    return SizingConfig(
        starting_bankroll=float(bankroll),
        base_size=BASELINE_BASE_SIZE * scale,
        size_floor=BASELINE_SIZE_FLOOR * scale,
        bankroll_halve_at=BASELINE_HALVE_AT * scale,
        max_position_pct=max_position_pct,
    )


@dataclass(frozen=True)
class ScannerConfig:
    """Liquidity and velocity screen, then the probability-versus-return score."""

    min_book_depth_dollars: float = 250.0
    min_volume_dollars: float = 1000.0
    min_abs_velocity: float = 0.005
    stale_after_seconds: float = 90.0
    max_seconds_to_resolution: float = 24.0 * 60.0 * 60.0
    excluded_categories: Tuple[str, ...] = (
        "election",
        "elections",
        "politics",
        "political",
    )
    allowed_venues: Tuple[str, ...] = ("kalshi", "polymarket", "polymarket_us")
    liquidity_weight: float = 0.5
    velocity_weight: float = 0.5
    max_candidates: int = 10
    # Scaffold definition of the sweet spot: a Gaussian peak at a 62% hit
    # and a 12% expected swing. Both axes have to be near the peak to score.
    sweet_hit_center: float = 0.62
    sweet_hit_width: float = 0.15
    sweet_return_center: float = 0.12
    sweet_return_width: float = 0.08

    def __post_init__(self) -> None:
        if self.min_book_depth_dollars < 0.0 or self.min_volume_dollars < 0.0:
            raise ValueError("liquidity minimums cannot be negative")
        if self.min_abs_velocity < 0.0:
            raise ValueError("min_abs_velocity cannot be negative")
        if self.stale_after_seconds < 0.0:
            raise ValueError("stale_after_seconds cannot be negative")
        if self.max_seconds_to_resolution <= 0.0:
            raise ValueError("max_seconds_to_resolution must be positive")
        if self.max_candidates < 1:
            raise ValueError("max_candidates must be at least 1")
        if self.liquidity_weight < 0.0 or self.velocity_weight < 0.0:
            raise ValueError("rank weights cannot be negative")
        if self.liquidity_weight + self.velocity_weight <= 0.0:
            raise ValueError("rank weights must sum to a positive number")
        if self.sweet_hit_width <= 0.0 or self.sweet_return_width <= 0.0:
            raise ValueError("sweet-spot widths must be positive")
        if not 0.0 < self.sweet_hit_center < 1.0:
            raise ValueError("sweet_hit_center must be between 0 and 1")
        if self.sweet_return_center <= 0.0:
            raise ValueError("sweet_return_center must be positive")


@dataclass(frozen=True)
class WindowConfig:
    """Trade lifetime. 15 minutes unless the live tape says otherwise.

    ``hard_stop_fraction`` and ``retrace_threshold`` are scaffold defaults.
    The spec requires both exits and does not name the percents.
    """

    base_seconds: float = 15.0 * 60.0
    min_seconds: float = 5.0 * 60.0
    max_seconds: float = 30.0 * 60.0
    live_velocity_reference: float = 0.02
    hard_stop_fraction: float = 0.15
    retrace_threshold: float = 0.03

    def __post_init__(self) -> None:
        if self.min_seconds <= 0.0:
            raise ValueError("min_seconds must be positive")
        if not self.min_seconds <= self.base_seconds <= self.max_seconds:
            raise ValueError("windows must satisfy min <= base <= max")
        if self.live_velocity_reference <= 0.0:
            raise ValueError("live_velocity_reference must be positive")
        if not 0.0 < self.hard_stop_fraction < 1.0:
            raise ValueError("hard_stop_fraction must be between 0 and 1")
        if self.retrace_threshold <= 0.0:
            raise ValueError("retrace_threshold must be positive")


@dataclass(frozen=True)
class VelocityConfig:
    """Top-level paper configuration. ``paper_only`` cannot be turned off."""

    paper_only: bool = True
    fee_rate: float = 0.0
    sizing: SizingConfig = field(default_factory=SizingConfig)
    scanner: ScannerConfig = field(default_factory=ScannerConfig)
    window: WindowConfig = field(default_factory=WindowConfig)

    def __post_init__(self) -> None:
        reject_live(self.paper_only)
        if self.fee_rate < 0.0:
            raise ValueError("fee_rate cannot be negative")
        if self.sizing.paper_only is not True:
            raise ValueError("sizing config must stay paper-only")
