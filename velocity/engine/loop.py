"""Stub for the paper trading loop.

The intended cycle, once feeds exist:

1. Read live games and Kalshi / Polymarket books from injected feeds.
2. Rank and score with ``velocity.scanner``.
3. If flat, and the sizer allows a trade, buy the ask on the paper broker.
4. While open, exit on a hard stop, a momentum reversal, or the adaptive
   window — whichever comes first. Sell the bid. Do not wait for resolution.
5. Hand the realized net to the sizer and record reaction latency.

``step`` and ``run`` are not that cycle yet. They raise so nothing here can
poll a venue or send an order by accident.
"""

from __future__ import annotations

from typing import Optional

from velocity.config import VelocityConfig


class VelocityEngine:
    """Holds paper config and refuses to run until the loop is wired."""

    def __init__(self, config: Optional[VelocityConfig] = None) -> None:
        self.config = config if config is not None else VelocityConfig()
        if self.config.paper_only is not True:
            raise ValueError("velocity engine is paper-only")

    def step(self, observation: object) -> None:
        """One decision from an already-fetched observation. Not wired."""
        raise NotImplementedError(
            "The adaptive-window loop is not wired. Call the scanner, sizer, "
            "signal rules, and paper broker directly. This method will not "
            "place live orders."
        )

    def run(self) -> None:
        """Blocking paper loop. Not wired, and not a live trader."""
        raise NotImplementedError(
            "VelocityEngine.run is a stub. There is no feed poll and no "
            "order path. Window length is adaptive_window_seconds."
        )
