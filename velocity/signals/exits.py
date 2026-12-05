"""When a paper position comes off.

Priority when several conditions are true: hard stop, then reversal, then
the end of the trade window. The position is never held for resolution.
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
) -> Optional[str]:
    """Return ``hard_stop``, ``reversal``, ``window_end``, or None.

    ``now`` and ``entered_at`` are unix seconds. ``unrealized_pnl`` should
    already be marked on the exit side of the book (the bid for a long).
    """
    if window_seconds <= 0.0:
        raise ValueError("window_seconds must be positive")
    if hard_stop_triggered(unrealized_pnl, cost, stop_fraction):
        return "hard_stop"
    if retrace_triggered(prices, side, retrace_threshold):
        return "reversal"
    if now >= entered_at + window_seconds:
        return "window_end"
    return None
