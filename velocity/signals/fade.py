"""Contrarian overreaction detector. Reads a caller-supplied tape.

A sharp move past ``move_threshold`` inside the lookback is an
overreaction. The trade is the other side: a jump is faded short, a dump
is faded long. When the local tape is too short, the published per-minute
velocity is converted into a move over the same lookback.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

from velocity.models import PricePoint


@dataclass(frozen=True)
class FadeSetup:
    """``side`` is the side to take. ``move`` is last price minus anchor."""

    side: str
    move: float
    anchor: float
    extreme: float


def detect_overreaction(
    points: Sequence[PricePoint],
    now: float,
    lookback_seconds: float,
    move_threshold: float,
    velocity_per_minute: float = 0.0,
    price: Optional[float] = None,
) -> Optional[FadeSetup]:
    """Return a fade setup, or None when the move is inside the band."""
    if lookback_seconds <= 0.0:
        raise ValueError("lookback_seconds must be positive")
    if move_threshold <= 0.0:
        raise ValueError("move_threshold must be positive")

    window = [point for point in points if now - lookback_seconds <= point.ts <= now]
    if len(window) >= 2:
        ordered = sorted(window, key=lambda point: point.ts)
        elapsed = ordered[-1].ts - ordered[0].ts
        move = ordered[-1].price - ordered[0].price
        if elapsed > 0.0 and abs(move) >= move_threshold:
            side = "short" if move > 0.0 else "long"
            return FadeSetup(
                side=side,
                move=move,
                anchor=ordered[0].price,
                extreme=ordered[-1].price,
            )

    minutes = lookback_seconds / 60.0
    estimated = velocity_per_minute * minutes
    if abs(estimated) < move_threshold or price is None:
        return None
    side = "short" if estimated > 0.0 else "long"
    return FadeSetup(
        side=side,
        move=estimated,
        anchor=price - estimated,
        extreme=price,
    )
