"""When a paper position comes off.

Priority when several conditions are true: hard stop, then a fade retrace,
then a momentum reversal, then the end of the trade window. The position
is never held for resolution.
"""

from __future__ import annotations

from typing import Optional, Sequence

from velocity.models import PricePoint
from velocity.signals.momentum import retrace_triggered


def hard_stop_triggered(
    unrealized_pnl: float,
    cost: float,
    stop_fraction: float,
) -> bool:
    """True when the open loss is at least ``stop_fraction`` of cost."""
    if stop_fraction <= 0.0 or stop_fraction >= 1.0:
        raise ValueError("stop_fraction must be between 0 and 1")
    if cost <= 0.0:
        return False
    return (unrealized_pnl / cost) <= -stop_fraction


def fade_target_reached(
    last_price: float,
    side: str,
    anchor: float,
    extreme: float,
    fraction: float,
) -> bool:
    """True when price has given back ``fraction`` of the fade move.

    A short faded a spike up, so the target sits below the extreme.
    A long faded a dump, so the target sits above the extreme.
    """
    if fraction <= 0.0:
        raise ValueError("fraction must be positive")
    move = extreme - anchor
    if move == 0.0:
        return False
    if side == "short":
        if move <= 0.0:
            return False
        target = extreme - fraction * move
        return last_price <= target
    if side == "long":
        if move >= 0.0:
            return False
        target = extreme - fraction * move
        return last_price >= target
    raise ValueError("side must be 'long' or 'short'")


def choose_exit(
    now: float,
    entered_at: float,
    window_seconds: float,
    unrealized_pnl: float,
    cost: float,
    stop_fraction: float,
    prices: Sequence[PricePoint],
    side: str,
    retrace_threshold: float,
    use_reversal: bool = True,
    fade_anchor: Optional[float] = None,
    fade_extreme: Optional[float] = None,
    fade_fraction: Optional[float] = None,
) -> Optional[str]:
    """Return ``hard_stop``, ``fade_retrace``, ``reversal``, ``window_end``, or None.

    ``now`` and ``entered_at`` are unix seconds. ``unrealized_pnl`` should
    already be marked on the exit side of the book (the bid for a long,
    the ask for a short). Hard stop still outranks a profit take.
    """
    if window_seconds <= 0.0:
        raise ValueError("window_seconds must be positive")
    if hard_stop_triggered(unrealized_pnl, cost, stop_fraction):
        return "hard_stop"
    if (
        fade_anchor is not None
        and fade_extreme is not None
        and fade_fraction is not None
        and prices
    ):
        if fade_target_reached(
            prices[-1].price,
            side,
            fade_anchor,
            fade_extreme,
            fade_fraction,
        ):
            return "fade_retrace"
    if use_reversal and retrace_triggered(prices, side, retrace_threshold):
        return "reversal"
    if now >= entered_at + window_seconds:
        return "window_end"
    return None
