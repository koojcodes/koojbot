"""Shared paper-trading records. No I/O."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple


@dataclass(frozen=True)
class BookLevel:
    """One resting price level. ``size`` is in shares (contracts)."""

    price: float
    size: float


@dataclass(frozen=True)
class TopOfBook:
    """Best bid and ask, plus the depth behind them when the feed has it.

    Sizes are in shares. A missing price means that side is not quotable.
    ``bids`` are highest price first. ``asks`` are lowest price first.
    An empty ladder with a positive top size is one level at that top.
    Fills walk the ladder. They do not invent a price when the side is missing.
    """

    best_bid: Optional[float]
    best_ask: Optional[float]
    bid_size: float = 0.0
    ask_size: float = 0.0
    bids: Tuple[BookLevel, ...] = ()
    asks: Tuple[BookLevel, ...] = ()


@dataclass(frozen=True)
class MarketCandidate:
    """One contract the scanner can accept or reject.

    ``hit_probability`` is the estimated chance the swing works.
    ``expected_return`` is the fractional gain if it does (0.12 means 12%),
    measured on the swing, not on holding to resolution.
    ``price_velocity`` is absolute probability points per minute.
    Depth and volume are in dollars.
    """

    market_id: str
    venue: str
    title: str
    category: str
    bid_depth_dollars: float
    ask_depth_dollars: float
    volume_dollars: float
    price_velocity: float
    last_update_age_seconds: float
    seconds_to_resolution: Optional[float]
    is_live: bool
    hit_probability: float
    expected_return: float
    book: TopOfBook
    # Unix seconds of the print that completed the move. None when unknown.
    move_at: Optional[float] = None
    # Polymarket US sportsMarketType, when the feed has one.
    market_type: str = ""
    # Seconds until the game starts. None when the feed did not say.
    seconds_to_start: Optional[float] = None


@dataclass(frozen=True)
class PricePoint:
    """A single trade or quote print. ``ts`` is unix seconds."""

    ts: float
    price: float


@dataclass(frozen=True)
class LiveEvent:
    """A sports event the sports feed hands the scanner.

    Score and start time are optional. They let a profile tell a fresh
    live-game event from a game that has been underway for a while.
    ``start_time`` is unix seconds.
    """

    event_id: str
    sport: str
    label: str
    is_live: bool
    home: str
    away: str
    home_score: Optional[int] = None
    away_score: Optional[int] = None
    start_time: Optional[float] = None
