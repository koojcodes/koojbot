"""Polymarket market-data stub. Public quotes only, and not yet. No orders."""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from velocity.feeds.base import FeedNotWired
from velocity.models import MarketCandidate


class PolymarketMarketFeed:
    """Placeholder for read-only Polymarket books."""

    venue = "polymarket"

    def snapshots(self, now: Optional[datetime] = None) -> List[MarketCandidate]:
        raise FeedNotWired(
            "Polymarket feed is not wired. This stub does not place orders."
        )
