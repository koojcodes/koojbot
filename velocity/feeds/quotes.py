"""Pure quote math shared by the read-only feeds. No network."""

from __future__ import annotations

from typing import Optional, Sequence, Tuple

from velocity.engine.window import adaptive_window_seconds

# A live tape at this speed pins the trade window at its minimum.
_VELOCITY_REFERENCE = 0.02
_LOOKBACK_SECONDS = 300.0


def velocity_from_points(
    points: Sequence[Tuple[float, float]],
    now: float,
    lookback_seconds: float = _LOOKBACK_SECONDS,
) -> Tuple[float, Optional[float]]:
    """Return (price change per minute, unix time of the latest print).

    ``points`` are ``(unix_seconds, price)``. The change is measured on
    prints inside the lookback. Fewer than two prints yields ``(0.0, None)``
    or ``(0.0, last_ts)`` when a single print is present.
    """
    if lookback_seconds <= 0.0:
        raise ValueError("lookback_seconds must be positive")
    window = [item for item in points if now - lookback_seconds <= item[0] <= now + 1.0]
    if not window:
        return 0.0, None
    ordered = sorted(window, key=lambda item: item[0])
    last_ts = ordered[-1][0]
    if len(ordered) < 2:
        return 0.0, last_ts
    elapsed_minutes = (ordered[-1][0] - ordered[0][0]) / 60.0
    if elapsed_minutes <= 0.0:
        return 0.0, last_ts
    change = (ordered[-1][1] - ordered[0][1]) / elapsed_minutes
    return change, last_ts


def swing_estimates(entry_price: float, velocity_per_minute: float, is_live: bool) -> Tuple[float, float]:
    """Estimate hit probability and fractional swing return for a long.

    The hit rate rises with how fast the tape is moving, from 0.50 toward
    0.75. The return is the expected price change over the adaptive window
    divided by the entry price, and it cannot run past the price rails.
    These are paper heuristics for the sweet-spot score, not a model of
    holding the contract to resolution.
    """
    price = float(entry_price)
    velocity = abs(float(velocity_per_minute))
    if price <= 0.0 or price >= 1.0 or velocity <= 0.0:
        return 0.0, 0.0
    window_seconds = adaptive_window_seconds(is_live, velocity)
    move = velocity * (window_seconds / 60.0)
    room = min(price - 0.01, (1.0 - price) - 0.01)
    if room <= 0.0:
        return 0.0, 0.0
    move = min(move, room)
    expected_return = move / price
    strength = min(1.0, velocity / _VELOCITY_REFERENCE)
    hit_probability = 0.50 + 0.25 * strength
    return hit_probability, expected_return
