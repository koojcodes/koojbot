"""Extra entry gates for a high-conviction profile.

The shared scanner still drops the obvious rejects. A conviction profile
adds its own bar and will not take a name that misses it. These functions
do not fetch prices and do not place orders.
"""

from __future__ import annotations

import math
from typing import Optional, Sequence

from velocity.models import MarketCandidate, PricePoint
from velocity.profiles import ProfileSpec


def momentum_confirmed(
    points: Sequence[PricePoint],
    now: float,
    lookback_seconds: float,
    min_move: float,
    min_points: int,
    min_span_seconds: float,
) -> bool:
    """True when a long's tape shows a sustained rise, not one tick.

    The lookback needs several prints, spread across ``min_span_seconds``,
    whose net rise clears ``min_move``. At least two of those steps have to
    be up, the rise has to be underway before the final print, and the
    latest print has to still be the high. A single jump, a flat tape, or
    a tape that has already ticked off its high does not qualify.
    """
    if lookback_seconds <= 0.0:
        raise ValueError("lookback_seconds must be positive")
    if min_move < 0.0:
        raise ValueError("min_move cannot be negative")
    if min_points < 2:
        raise ValueError("min_points must be at least 2")
    if min_span_seconds < 0.0:
        raise ValueError("min_span_seconds cannot be negative")

    window = [point for point in points if now - lookback_seconds <= point.ts <= now]
    if len(window) < min_points:
        return False
    ordered = sorted(window, key=lambda point: (point.ts, point.price))
    span = ordered[-1].ts - ordered[0].ts
    if span < min_span_seconds:
        return False
    net = ordered[-1].price - ordered[0].price
    if net < min_move:
        return False

    up_steps = 0
    for earlier, later in zip(ordered, ordered[1:]):
        if later.price > earlier.price:
            up_steps += 1
    if up_steps < 2:
        return False

    # The move has to show up before the last print. One tick at the end
    # of a flat tape is not confirmation.
    already = ordered[-2].price - ordered[0].price
    if already < min_move * 0.40:
        return False

    peak = max(point.price for point in ordered)
    if ordered[-1].price < peak:
        return False
    return True


def entry_block_reason(
    candidate: MarketCandidate,
    sweet_spot: float,
    tape: Sequence[PricePoint],
    now: float,
    spec: ProfileSpec,
) -> Optional[str]:
    """Why ``candidate`` is not a conviction entry, or None when it is.

    Checks run from the score down to the tape. The first failure is the
    one the caller reports. A profile that is not in conviction mode never
    reaches this.
    """
    if not math.isfinite(sweet_spot) or sweet_spot + 1e-12 < spec.min_score:
        return "below min score"

    bid = candidate.book.best_bid
    ask = candidate.book.best_ask
    if (
        bid is None
        or ask is None
        or not math.isfinite(bid)
        or not math.isfinite(ask)
        or bid <= 0.0
        or ask <= 0.0
        or ask <= bid
    ):
        return "wide spread"
    if bid <= spec.min_entry_price or bid >= spec.max_entry_price:
        return "extreme price"
    if ask <= spec.min_entry_price or ask >= spec.max_entry_price:
        return "extreme price"
    if spec.max_spread is not None and (ask - bid) > spec.max_spread + 1e-12:
        return "wide spread"

    depth = candidate.bid_depth_dollars + candidate.ask_depth_dollars
    if (
        not math.isfinite(depth)
        or not math.isfinite(candidate.volume_dollars)
        or depth < spec.min_book_depth_dollars
        or candidate.volume_dollars < spec.min_volume_dollars
    ):
        return "illiquid"
    if (
        not math.isfinite(candidate.price_velocity)
        or candidate.price_velocity < spec.min_abs_velocity
    ):
        return "low velocity"
    if (
        spec.max_quote_age_seconds is not None
        and (
            not math.isfinite(candidate.last_update_age_seconds)
            or candidate.last_update_age_seconds > spec.max_quote_age_seconds
        )
    ):
        return "stale"
    if (
        spec.max_move_age_seconds is not None
        and candidate.move_at is not None
        and (not math.isfinite(candidate.move_at) or now - candidate.move_at > spec.max_move_age_seconds)
    ):
        return "stale"
    if not momentum_confirmed(
        tape,
        now,
        spec.momentum_lookback_seconds,
        spec.momentum_min_move,
        spec.momentum_min_points,
        spec.momentum_min_span_seconds,
    ):
        return "no momentum"
    return None
