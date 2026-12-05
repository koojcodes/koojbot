"""Sweet spot between hit probability and expected swing return.

The score is the product of two Gaussians. One is centered on hit
probability, the other on the fractional return of the swing. A favorite
with almost no payoff and a longshot with a huge payoff both score poorly.
The peak of the default config is a 62% hit and a 12% return, where the
score is 1.
"""

from __future__ import annotations

import math
from typing import Optional

from velocity.config import ScannerConfig


def sweet_spot_score(
    hit_probability: float,
    expected_return: float,
    config: Optional[ScannerConfig] = None,
) -> float:
    """Return a score in ``(0, 1]``. Negative returns score 0.

    Raises ``ValueError`` when the hit probability is outside ``[0, 1]``
    or either input is not finite. The ranker treats those markets as
    rejected before it calls this, so one bad quote does not abort a scan.
    """
    settings = config if config is not None else ScannerConfig()
    if not math.isfinite(hit_probability) or not math.isfinite(expected_return):
        raise ValueError("hit probability and expected return must be finite")
    if hit_probability < 0.0 or hit_probability > 1.0:
        raise ValueError("hit probability must be between 0 and 1")
    if expected_return < 0.0:
        return 0.0

    hit_distance = (hit_probability - settings.sweet_hit_center) / settings.sweet_hit_width
    return_distance = (
        expected_return - settings.sweet_return_center
    ) / settings.sweet_return_width
    hit_fit = math.exp(-0.5 * hit_distance * hit_distance)
    return_fit = math.exp(-0.5 * return_distance * return_distance)
    return hit_fit * return_fit
