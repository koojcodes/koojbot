"""Filter, rank by liquidity and velocity, then score the sweet spot.

Pipeline
--------
1. Drop unknown venues, election-style categories, long-dated markets,
   stale quotes, thin books, and markets that are not moving. A live game
   with an unknown resolution time stays eligible. A contract that does
   not resolve within the horizon is dropped even if it is marked live.
2. Rank what remains by book depth, volume, and intraday price velocity.
3. Keep the top ``max_candidates`` of that ranking.
4. Score each survivor on the sweet spot between hit probability and
   expected swing return, and sort by that score.

The final order is the sweet-spot order. Liquidity and velocity decide who
is allowed into that scoring round.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from velocity.config import ScannerConfig
from velocity.models import MarketCandidate
from velocity.scanner.score import sweet_spot_score

REASON_UNKNOWN_VENUE = "unknown_venue"
REASON_EXCLUDED_CATEGORY = "excluded_category"
REASON_LONG_DATED = "long_dated"
REASON_STALE = "stale"
REASON_ILLIQUID = "illiquid"
REASON_LOW_VELOCITY = "low_velocity"
REASON_BAD_PROBABILITY = "bad_probability"
REASON_NON_POSITIVE_RETURN = "non_positive_return"
REASON_OUTSIDE_SHORTLIST = "outside_liquidity_shortlist"

REJECTION_REASONS = (
    REASON_UNKNOWN_VENUE,
    REASON_EXCLUDED_CATEGORY,
    REASON_LONG_DATED,
    REASON_STALE,
    REASON_ILLIQUID,
    REASON_LOW_VELOCITY,
    REASON_BAD_PROBABILITY,
    REASON_NON_POSITIVE_RETURN,
    REASON_OUTSIDE_SHORTLIST,
)

_CATEGORY_SPLIT = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class Rejection:
    market_id: str
    reason: str


@dataclass(frozen=True)
class RankedMarket:
    candidate: MarketCandidate
    liquidity_velocity: float
    sweet_spot: float
    liquidity_rank: int


@dataclass(frozen=True)
class ScanResult:
    selected: Tuple[RankedMarket, ...]
    rejected: Tuple[Rejection, ...]


def rank_markets(
    candidates: Sequence[MarketCandidate],
    config: Optional[ScannerConfig] = None,
) -> ScanResult:
    """Return the shortlist sorted by sweet-spot score, best first."""
    settings = config if config is not None else ScannerConfig()
    rejected: List[Rejection] = []
    eligible: List[MarketCandidate] = []
    for candidate in candidates:
        reason = _reject_reason(candidate, settings)
        if reason is None:
            eligible.append(candidate)
        else:
            rejected.append(Rejection(candidate.market_id, reason))

    if not eligible:
        return ScanResult(selected=tuple(), rejected=tuple(rejected))

    combined = _liquidity_velocity(eligible, settings)
    order = sorted(
        range(len(eligible)),
        key=lambda index: (-combined[index], eligible[index].market_id),
    )
    ranks = [0] * len(eligible)
    for place, index in enumerate(order, start=1):
        ranks[index] = place

    shortlist_indexes = order[: settings.max_candidates]
    for index in order[settings.max_candidates :]:
        rejected.append(
            Rejection(eligible[index].market_id, REASON_OUTSIDE_SHORTLIST)
        )

    scored: List[RankedMarket] = []
    for index in shortlist_indexes:
        candidate = eligible[index]
        scored.append(
            RankedMarket(
                candidate=candidate,
                liquidity_velocity=combined[index],
                sweet_spot=sweet_spot_score(
                    candidate.hit_probability,
                    candidate.expected_return,
                    settings,
                ),
                liquidity_rank=ranks[index],
            )
        )

    scored.sort(
        key=lambda item: (
            -item.sweet_spot,
            -item.liquidity_velocity,
            item.candidate.market_id,
        )
    )
    return ScanResult(selected=tuple(scored), rejected=tuple(rejected))


def _liquidity_velocity(
    eligible: Sequence[MarketCandidate],
    config: ScannerConfig,
) -> List[float]:
    liquidity_raw = [
        item.bid_depth_dollars + item.ask_depth_dollars + item.volume_dollars
        for item in eligible
    ]
    velocity_raw = [abs(item.price_velocity) for item in eligible]
    liquidity_norm = _minmax(liquidity_raw)
    velocity_norm = _minmax(velocity_raw)
    weight = config.liquidity_weight + config.velocity_weight
    return [
        (
            config.liquidity_weight * liquidity_norm[index]
            + config.velocity_weight * velocity_norm[index]
        )
        / weight
        for index in range(len(eligible))
    ]


def _minmax(values: Sequence[float]) -> List[float]:
    low = min(values)
    high = max(values)
    if high == low:
        return [1.0 for _ in values]
    span = high - low
    return [(value - low) / span for value in values]


def _reject_reason(candidate: MarketCandidate, config: ScannerConfig) -> Optional[str]:
    venue = candidate.venue.strip().lower()
    allowed = tuple(item.strip().lower() for item in config.allowed_venues)
    if venue not in allowed:
        return REASON_UNKNOWN_VENUE
    if _category_excluded(candidate.category, config.excluded_categories):
        return REASON_EXCLUDED_CATEGORY

    horizon = candidate.seconds_to_resolution
    if horizon is not None and (
        not math.isfinite(horizon) or horizon > config.max_seconds_to_resolution
    ):
        return REASON_LONG_DATED
    if horizon is None and not candidate.is_live:
        return REASON_LONG_DATED

    if (
        not math.isfinite(candidate.last_update_age_seconds)
        or candidate.last_update_age_seconds > config.stale_after_seconds
    ):
        return REASON_STALE

    depths = (
        candidate.bid_depth_dollars,
        candidate.ask_depth_dollars,
        candidate.volume_dollars,
    )
    if any((not math.isfinite(value)) or value < 0.0 for value in depths):
        return REASON_ILLIQUID
    depth = candidate.bid_depth_dollars + candidate.ask_depth_dollars
    if (
        depth < config.min_book_depth_dollars
        or candidate.volume_dollars < config.min_volume_dollars
    ):
        return REASON_ILLIQUID

    if (
        not math.isfinite(candidate.price_velocity)
        or abs(candidate.price_velocity) < config.min_abs_velocity
    ):
        return REASON_LOW_VELOCITY

    probability = candidate.hit_probability
    if not math.isfinite(probability) or not 0.0 < probability <= 1.0:
        return REASON_BAD_PROBABILITY
    if (
        not math.isfinite(candidate.expected_return)
        or candidate.expected_return <= 0.0
    ):
        return REASON_NON_POSITIVE_RETURN
    return None


def _category_excluded(category: str, excluded: Sequence[str]) -> bool:
    blocked = set(item.strip().lower() for item in excluded if item.strip())
    text = category.strip().lower()
    if text in blocked:
        return True
    parts = set(part for part in _CATEGORY_SPLIT.split(text) if part)
    return bool(parts & blocked)
