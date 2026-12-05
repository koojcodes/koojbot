"""Protocols for read-only market and sports data.

A later phase can implement these with public market data. Implementations
must not grow an order method. Order entry is out of scope for velocity.
"""

from __future__ import annotations

from datetime import datetime
from typing import List, Protocol

from velocity.models import LiveEvent, MarketCandidate


class FeedNotWired(NotImplementedError):
    """The scaffold feed has no client. No request was sent."""


class MarketFeed(Protocol):
    """Read-only top-of-book snapshots for one venue."""

    venue: str

    def snapshots(self, now: datetime) -> List[MarketCandidate]:
        """Return the current candidate set. Must not place orders."""


class GameFeed(Protocol):
    """Read-only live sports events."""

    def live_events(self, now: datetime) -> List[LiveEvent]:
        """Return games in progress. Must not place orders."""
