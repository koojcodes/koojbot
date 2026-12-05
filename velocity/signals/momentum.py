"""Momentum direction and reversal from a local extreme.

These functions read a caller-supplied tape. They do not fetch prices.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

from velocity.models import PricePoint


@dataclass(frozen=True)
class MomentumRead:
    """``direction`` is -1, 0, or +1. ``ready`` means the move cleared ``min_move``."""

    direction: int
    velocity_per_minute: float
    net_change: float
    ready: bool


def price_velocity_per_minute(
    points: Sequence[PricePoint],
    now: float,
    lookback_seconds: float,
) -> Optional[float]:
    """Price change per minute across prints inside the lookback.

    Returns None when the window holds fewer than two prints or the prints
    share a timestamp.
    """
    if lookback_seconds <= 0.0:
        raise ValueError("lookback_seconds must be positive")
    window = [point for point in points if now - lookback_seconds <= point.ts <= now]
    if len(window) < 2:
        return None
    ordered = sorted(window, key=lambda point: point.ts)
    elapsed_minutes = (ordered[-1].ts - ordered[0].ts) / 60.0
    if elapsed_minutes <= 0.0:
        return None
    return (ordered[-1].price - ordered[0].price) / elapsed_minutes


def read_momentum(
    points: Sequence[PricePoint],
    now: float,
    lookback_seconds: float,
    min_move: float,
) -> MomentumRead:
    """Direction of the recent tape, and whether the move is large enough."""
    if min_move < 0.0:
        raise ValueError("min_move cannot be negative")
    velocity = price_velocity_per_minute(points, now, lookback_seconds)
    if velocity is None:
        return MomentumRead(
            direction=0,
            velocity_per_minute=0.0,
            net_change=0.0,
            ready=False,
        )
    window = [point for point in points if now - lookback_seconds <= point.ts <= now]
    ordered = sorted(window, key=lambda point: point.ts)
    net_change = ordered[-1].price - ordered[0].price
    if net_change > 0.0:
        direction = 1
    elif net_change < 0.0:
        direction = -1
    else:
        direction = 0
    return MomentumRead(
        direction=direction,
        velocity_per_minute=velocity,
        net_change=net_change,
        ready=abs(net_change) >= min_move and direction != 0,
    )


def retrace_triggered(
    points: Sequence[PricePoint],
    side: str,
    retrace_threshold: float,
) -> bool:
    """True when price has turned back through the threshold from the extreme.

    For a long, the extreme is the high since the first print. For a short,
    it is the low. The extreme has to be behind the latest print: a market
    still printing its best price has not turned.
    """
    if side not in ("long", "short"):
        raise ValueError("side must be 'long' or 'short'")
    if retrace_threshold <= 0.0:
        raise ValueError("retrace_threshold must be positive")
    if len(points) < 2:
        return False
    ordered = sorted(points, key=lambda point: point.ts)
    prices = [point.price for point in ordered]
    last = prices[-1]
    if side == "long":
        peak = max(prices)
        if last >= peak:
            return False
        return (peak - last) >= retrace_threshold
    trough = min(prices)
    if last <= trough:
        return False
    return (last - trough) >= retrace_threshold
