"""Kalshi read-only sports feed.

Public market data needs no API key. Prices on the current API are dollar
strings (``yes_bid_dollars``). Older payloads used integer cents. Both are
accepted. This module does not sign or place orders.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import httpx

    _HTTPX_AVAILABLE = True
except ImportError:
    httpx = None  # type: ignore
    _HTTPX_AVAILABLE = False

from velocity.feeds.base import FeedNotWired
from velocity.feeds.http import get_json
from velocity.feeds.quotes import swing_estimates, velocity_from_points
from velocity.models import MarketCandidate, TopOfBook

KALSHI_API_URL = "https://api.elections.kalshi.com/trade-api/v2"
SPORT_SERIES = ("KXNHLGAME", "KXNFLGAME", "KXNBAGAME", "KXMLBGAME", "KXNCAAFGAME")
MONTHS = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}
_TICKER_DATE = re.compile(r"(\d{2})([A-Z]{3})(\d{2})")
MIN_PRICE = 0.05
MAX_PRICE = 0.95
DEFAULT_TIMEOUT = 12.0
TRADE_LIMIT = 8


def _as_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _price(raw: Dict[str, Any], dollar_key: str, cent_key: str) -> float:
    """Dollar string wins. A cent integer above 1 is scaled by 100."""
    dollars = _as_float(raw.get(dollar_key))
    if dollars is not None and dollars > 0.0:
        return dollars
    cents = _as_float(raw.get(cent_key))
    if cents is None or cents <= 0.0:
        return 0.0
    if cents > 1.0:
        return cents / 100.0
    return cents


def _parse_time(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def game_date_from_ticker(ticker: str) -> Optional[datetime]:
    """Calendar date embedded in a game ticker such as ``26DEC05``."""
    match = _TICKER_DATE.search(ticker or "")
    if match is None:
        return None
    year = 2000 + int(match.group(1))
    month = MONTHS.get(match.group(2))
    if month is None:
        return None
    day = int(match.group(3))
    try:
        return datetime(year, month, day, tzinfo=timezone.utc)
    except ValueError:
        return None


@dataclass
class _RawKalshiMarket:
    ticker: str
    title: str
    subtitle: str
    series_ticker: str
    category: str
    close_time: Optional[datetime]
    game_day: Optional[datetime]
    volume: float
    yes_bid: float
    yes_ask: float
    yes_bid_size: float
    yes_ask_size: float
    is_active: bool


def _parse_kalshi_market(raw: Dict[str, Any]) -> Optional[_RawKalshiMarket]:
    ticker = raw.get("ticker") or ""
    if not ticker:
        return None
    status = str(raw.get("status") or "active").lower()
    volume = _as_float(raw.get("volume_24h_fp"))
    if volume is None:
        volume = _as_float(raw.get("volume_fp"))
    if volume is None:
        volume = _as_float(raw.get("volume")) or 0.0
    yes_bid = _price(raw, "yes_bid_dollars", "yes_bid")
    yes_ask = _price(raw, "yes_ask_dollars", "yes_ask")
    return _RawKalshiMarket(
        ticker=ticker,
        title=raw.get("title") or "",
        subtitle=raw.get("subtitle") or raw.get("yes_sub_title") or "",
        series_ticker=str(raw.get("series_ticker") or "").lower(),
        category=raw.get("category") or "sports",
        close_time=_parse_time(raw.get("close_time")),
        game_day=game_date_from_ticker(ticker),
        volume=volume or 0.0,
        yes_bid=yes_bid,
        yes_ask=yes_ask,
        yes_bid_size=_as_float(raw.get("yes_bid_size_fp")) or 0.0,
        yes_ask_size=_as_float(raw.get("yes_ask_size_fp")) or 0.0,
        is_active=status in ("active", "open", ""),
    )


def _level_price_size(level: Any) -> Tuple[float, float]:
    if isinstance(level, (list, tuple)) and len(level) >= 2:
        price = _as_float(level[0]) or 0.0
        size = _as_float(level[1]) or 0.0
        if price > 1.0:
            price = price / 100.0
        return price, size
    if isinstance(level, dict):
        price = _as_float(level.get("price")) or 0.0
        size = _as_float(level.get("quantity") if "quantity" in level else level.get("size")) or 0.0
        if price > 1.0:
            price = price / 100.0
        return price, size
    return 0.0, 0.0


def _parse_kalshi_orderbook(
    data: Dict[str, Any],
) -> Tuple[float, float, float, float, float, float]:
    """Best yes bid/ask, dollar depth on each side, and size at the best.

    ``yes`` levels are yes bids. ``no`` levels are no bids, so the best yes
    ask is one minus the highest no bid. Dollar books live under
    ``orderbook_fp``; older books use cent prices under ``orderbook``.
    """
    book = data.get("orderbook_fp") or data.get("orderbook") or data
    yes_key = "yes_dollars" if "yes_dollars" in book else "yes"
    no_key = "no_dollars" if "no_dollars" in book else "no"
    yes_levels = book.get(yes_key) or []
    no_levels = book.get(no_key) or []

    yes_bid = 0.0
    bid_size = 0.0
    bid_depth = 0.0
    for level in yes_levels:
        price, size = _level_price_size(level)
        bid_depth += price * size
        if price > yes_bid:
            yes_bid = price
            bid_size = size

    best_no = 0.0
    ask_size = 0.0
    ask_depth = 0.0
    for level in no_levels:
        price, size = _level_price_size(level)
        implied = 1.0 - price if 0.0 < price < 1.0 else 0.0
        ask_depth += implied * size
        if price > best_no:
            best_no = price
            ask_size = size
    yes_ask = (1.0 - best_no) if best_no > 0.0 else 0.0
    return yes_bid, yes_ask, bid_depth, ask_depth, bid_size, ask_size


def _resolution_seconds(market: _RawKalshiMarket, now: datetime) -> Optional[float]:
    """Seconds until the game should be decided.

    Exchange ``close_time`` is a settlement buffer and can sit days after
    the game. The ticker date is the game day, so resolution is estimated
    at the end of that UTC day. A game day already over returns None.
    """
    if market.game_day is not None:
        end = market.game_day + timedelta(days=1)
        return (end - now).total_seconds()
    if market.close_time is None:
        return None
    return (market.close_time - now).total_seconds()


def _keep_market(market: _RawKalshiMarket, now: datetime) -> bool:
    if not market.is_active:
        return False
    if market.game_day is None:
        return False
    start = market.game_day - timedelta(hours=6)
    end = market.game_day + timedelta(days=1, hours=6)
    if not start <= now <= end:
        return False
    if not (MIN_PRICE < market.yes_bid < MAX_PRICE or MIN_PRICE < market.yes_ask < MAX_PRICE):
        return False
    return True


class KalshiMarketFeed:
    """Read-only Kalshi sports books."""

    venue = "kalshi"

    def __init__(self, timeout: float = DEFAULT_TIMEOUT) -> None:
        if not _HTTPX_AVAILABLE:
            raise FeedNotWired(
                "httpx is required for the Kalshi feed. Install it with: pip install httpx"
            )
        self._timeout = timeout
        self._client: Optional["httpx.AsyncClient"] = None
        self._sem = asyncio.Semaphore(6)

    async def _client_or_new(self) -> "httpx.AsyncClient":
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def _fetch_series(self, series: str) -> List[_RawKalshiMarket]:
        client = await self._client_or_new()
        found: List[_RawKalshiMarket] = []
        cursor = None
        for _page in range(4):
            params: Dict[str, Any] = {"limit": 200, "status": "open", "series_ticker": series}
            if cursor:
                params["cursor"] = cursor
            data = await get_json(client, "%s/markets" % KALSHI_API_URL, params=params)
            if not isinstance(data, dict):
                break
            for raw in data.get("markets") or []:
                if isinstance(raw, dict):
                    parsed = _parse_kalshi_market(raw)
                    if parsed is not None:
                        found.append(parsed)
            cursor = data.get("cursor")
            if not cursor:
                break
        return found

    async def _velocity(
        self,
        ticker: str,
        now_ts: float,
    ) -> Tuple[float, Optional[float]]:
        client = await self._client_or_new()
        async with self._sem:
            data = await get_json(
                client,
                "%s/markets/trades" % KALSHI_API_URL,
                params={"ticker": ticker, "limit": 100},
            )
        trades: Sequence[Any] = []
        if isinstance(data, dict):
            trades = data.get("trades") or []
        points: List[Tuple[float, float]] = []
        for trade in trades:
            if not isinstance(trade, dict):
                continue
            when = _parse_time(trade.get("created_time"))
            price = _as_float(trade.get("yes_price_dollars"))
            if price is None:
                cents = _as_float(trade.get("yes_price"))
                if cents is not None and cents > 1.0:
                    price = cents / 100.0
                else:
                    price = cents
            if when is None or price is None:
                continue
            points.append((when.timestamp(), price))
        velocity, last_ts = velocity_from_points(points, now_ts, lookback_seconds=300.0)
        if velocity == 0.0:
            wider, wider_ts = velocity_from_points(points, now_ts, lookback_seconds=900.0)
            if wider != 0.0:
                velocity, last_ts = wider, wider_ts
            elif last_ts is None:
                last_ts = wider_ts
        return velocity, last_ts

    async def snapshots(
        self,
        now: Optional[datetime] = None,
        limit: int = 40,
    ) -> List[MarketCandidate]:
        """Return sports candidates from Kalshi's public market data."""
        if now is None:
            now = datetime.now(timezone.utc)
        now_ts = now.timestamp()
        groups = await asyncio.gather(*[self._fetch_series(series) for series in SPORT_SERIES])
        markets: List[_RawKalshiMarket] = []
        seen = set()
        for group in groups:
            for market in group:
                if market.ticker in seen or not _keep_market(market, now):
                    continue
                seen.add(market.ticker)
                markets.append(market)
        markets.sort(key=lambda item: (-item.volume, item.ticker))
        markets = markets[:limit]

        async def velocity_for(market: _RawKalshiMarket) -> Tuple[float, Optional[float]]:
            try:
                return await self._velocity(market.ticker, now_ts)
            except Exception:
                return 0.0, None

        tapes = await asyncio.gather(*[velocity_for(market) for market in markets[:TRADE_LIMIT]])
        velocity_by_id = {
            market.ticker: tapes[index] for index, market in enumerate(markets[:TRADE_LIMIT])
        }

        candidates: List[MarketCandidate] = []
        for market in markets:
            velocity, move_at = velocity_by_id.get(market.ticker, (0.0, None))
            if velocity <= 0.0:
                continue
            bid = market.yes_bid
            ask = market.yes_ask if market.yes_ask > 0.0 else min(0.99, bid + 0.02)
            if ask <= 0.0:
                continue
            if bid <= 0.0 or bid >= ask:
                bid = max(0.01, ask - 0.02)
            hit, expected = swing_estimates(ask, velocity, False)
            seconds = _resolution_seconds(market, now)
            if seconds is not None and seconds < 0.0:
                continue
            depth_bid = bid * market.yes_bid_size
            depth_ask = ask * market.yes_ask_size
            title = market.title
            if market.subtitle and market.subtitle not in title:
                title = "%s (%s)" % (title, market.subtitle)
            candidates.append(
                MarketCandidate(
                    market_id=market.ticker,
                    venue="kalshi",
                    title=title,
                    category="sports",
                    bid_depth_dollars=depth_bid,
                    ask_depth_dollars=depth_ask,
                    volume_dollars=market.volume,
                    price_velocity=velocity,
                    last_update_age_seconds=1.0,
                    seconds_to_resolution=seconds,
                    is_live=False,
                    hit_probability=hit,
                    expected_return=expected,
                    book=TopOfBook(
                        best_bid=bid,
                        best_ask=ask,
                        bid_size=market.yes_bid_size,
                        ask_size=market.yes_ask_size if market.yes_ask_size > 0.0 else 1.0,
                    ),
                    move_at=move_at,
                )
            )
        return candidates

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None
