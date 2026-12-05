"""How long a paper swing is allowed to live.

The default is 15 minutes. A live, fast tape shortens that toward the
minimum. A quiet tape lengthens it toward the maximum.
"""

from __future__ import annotations

from typing import Optional

from velocity.config import WindowConfig


def adaptive_window_seconds(
    is_live: bool,
    price_velocity: float,
    config: Optional[WindowConfig] = None,
) -> float:
    """Return the trade window in seconds.

    ``price_velocity`` is absolute probability points per minute. At the
    config's reference speed a live window is the minimum. A quiet market
    that is not live uses the maximum.
    """
    settings = config if config is not None else WindowConfig()
    intensity = min(1.0, abs(price_velocity) / settings.live_velocity_reference)
    if is_live:
        span = settings.base_seconds - settings.min_seconds
        return settings.base_seconds - intensity * span
    calm = 1.0 - intensity
    widen = settings.max_seconds - settings.base_seconds
    return settings.base_seconds + calm * widen
