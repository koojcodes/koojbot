"""Feed interfaces. The concrete feeds are stubs and do not touch the network."""

from velocity.feeds.base import FeedNotWired, GameFeed, MarketFeed
from velocity.feeds.kalshi import KalshiMarketFeed
from velocity.feeds.polymarket import PolymarketMarketFeed
from velocity.feeds.sports import SportsFeed

__all__ = [
    "FeedNotWired",
    "GameFeed",
    "KalshiMarketFeed",
    "MarketFeed",
    "PolymarketMarketFeed",
    "SportsFeed",
]
