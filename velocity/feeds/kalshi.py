"""Kalshi market-data stub. Public quotes only, and not yet. No orders."""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from velocity.feeds.base import FeedNotWired
from velocity.models import MarketCandidate


class KalshiMarketFeed:
    """Placeholder for read-only Kalshi books."""

    venue = "kalshi"

    def snapshots(self, now: Optional[datetime] = None) -> List[MarketCandidate]:
        raise FeedNotWired(
            "Kalshi feed is not wired. This stub does not place orders."
        )
