"""Polymarket read-only feed: Gamma events plus the public CLOB book.

Gamma returns ``outcomes``, ``outcomePrices``, and ``clobTokenIds`` as JSON
strings. This module only reads public market data. It does not sign or
place orders.
"""

from __future__ import annotations

import asyncio
import json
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
from velocity.models import BookLevel, MarketCandidate, TopOfBook

GAMMA_API_URL = "https://gamma-api.polymarket.com"
CLOB_API_URL = "https://clob.polymarket.com"

SPORT_TAGS = ("nhl", "nba", "nfl", "ncaaf", "ncaab", "mlb")
MARKET_TYPES = ("moneyline", "spreads", "totals")
HORIZON_SECONDS = 30.0 * 60.0 * 60.0
PAST_GRACE_SECONDS = 6.0 * 60.0 * 60.0
MIN_PRICE = 0.05
MAX_PRICE = 0.95
HISTORY_LIMIT = 12
BOOK_LIMIT = 8
DEFAULT_TIMEOUT = 12.0


def _loads_list(value: Any) -> List[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _parse_time(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    if " " in text and "T" not in text:
        text = text.replace(" ", "T")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _as_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def select_long_outcome(
    prices: Sequence[float],
    hour_change: Optional[float],
) -> Optional[int]:
    """Index of the outcome a long-only book can buy.

    ``hour_change`` is the one-hour change of outcome 0. A negative change
    means the other outcome is the one being bid up. Returns None when that
    side has no price inside the open interval ``(0.05, 0.95)``.
    """
    if not prices:
        return None
    if hour_change is not None and hour_change < 0.0 and len(prices) > 1:
        index = 1
    else:
        index = 0
    price = prices[index]
    if price <= MIN_PRICE or price >= MAX_PRICE:
        return None
    return index


def parse_orderbook(data: Dict[str, Any]) -> Tuple[float, float, float, float]:
    """Best bid, best ask, and the size resting at each.

    CLOB levels are not sorted. The best bid is the highest bid and the
    best ask is the lowest ask.
    """
    bids = data.get("bids") or []
    asks = data.get("asks") or []
    best_bid = 0.0
    bid_size = 0.0
    for level in bids:
        price = _as_float(level.get("price") if isinstance(level, dict) else None)
        size = _as_float(level.get("size") if isinstance(level, dict) else None)
        if price is None or size is None:
            continue
        if price > best_bid:
            best_bid = price
            bid_size = size
    best_ask = 0.0
    ask_size = 0.0
    for level in asks:
        price = _as_float(level.get("price") if isinstance(level, dict) else None)
        size = _as_float(level.get("size") if isinstance(level, dict) else None)
        if price is None or size is None or price <= 0.0:
            continue
        if best_ask == 0.0 or price < best_ask:
            best_ask = price
            ask_size = size
    return best_bid, best_ask, bid_size, ask_size


# Name used by the earlier tests.
_parse_orderbook = parse_orderbook


def orderbook_levels(
    data: Dict[str, Any],
) -> Tuple[Tuple[Tuple[float, float], ...], Tuple[Tuple[float, float], ...]]:
    """Bids highest-first and asks lowest-first, as ``(price, size)`` pairs.

    The return is a 2-tuple ``(bids, asks)``. Empty input yields two empty
    tuples. Levels with a non-positive size or a price outside ``(0, 1)``
    are dropped.
    """
    return _levels(data.get("bids"), highest_first=True), _levels(
        data.get("asks"), highest_first=False
    )


def _levels(raw: Any, highest_first: bool) -> Tuple[Tuple[float, float], ...]:
    found: List[Tuple[float, float]] = []
    for level in raw or []:
        if not isinstance(level, dict):
            continue
        price = _as_float(level.get("price"))
        size = _as_float(level.get("size"))
        if price is None or size is None or size <= 0.0 or price <= 0.0 or price >= 1.0:
            continue
        found.append((price, size))
    found.sort(key=lambda item: item[0], reverse=highest_first)
    return tuple(found)


def _parse_gamma_market(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Parse one Gamma market dict, including JSON-string fields.

    Returned for tests and for callers that want the decoded lists. The
    live snapshot path uses :func:`_pending_from_market` instead.
    """
    condition_id = raw.get("conditionId") or raw.get("condition_id") or ""
    if not condition_id:
        return None
    outcomes = [str(item) for item in _loads_list(raw.get("outcomes"))]
    if not outcomes:
        return None
    prices: List[float] = []
    for item in _loads_list(raw.get("outcomePrices")):
        price = _as_float(item)
        prices.append(price if price is not None else 0.0)
    token_ids = [str(item) for item in _loads_list(raw.get("clobTokenIds"))]
    volume = _as_float(raw.get("volumeNum"))
    if volume is None:
        volume = _as_float(raw.get("volume")) or 0.0
    return {
        "condition_id": condition_id,
        "question": raw.get("question") or raw.get("title") or "",
        "category": raw.get("groupItemTitle") or raw.get("category") or "",
        "end_date": _parse_time(raw.get("endDate") or raw.get("end_date_iso")),
        "volume": volume,
        "outcomes": outcomes,
        "prices": prices,
        "token_ids": token_ids,
        "is_active": bool(raw.get("active", True)) and not bool(raw.get("closed", False)),
    }


@dataclass
class _Pending:
    market_id: str
    token_id: str
    title: str
    category: str
    price: float
    bid: float
    ask: float
    bid_size: float
    ask_size: float
    volume: float
    liquidity: float
    velocity: float
    is_live: bool
    seconds_to_resolution: Optional[float]
    move_at: Optional[float]
    fetch_book: bool = True
    bids: Tuple[Tuple[float, float], ...] = ()
    asks: Tuple[Tuple[float, float], ...] = ()


def _complement(bid: float, ask: float) -> Tuple[float, float]:
    other_bid = 1.0 - ask if ask > 0.0 else 0.0
    other_ask = 1.0 - bid if bid > 0.0 else 0.0
    return max(0.0, other_bid), max(0.0, other_ask)


def _pending_from_market(
    raw: Dict[str, Any],
    event: Dict[str, Any],
    sport: str,
    now: datetime,
) -> Optional[_Pending]:
    market_type = raw.get("sportsMarketType")
    if market_type not in MARKET_TYPES and market_type is not None:
        return None
    parsed = _parse_gamma_market(raw)
    if not parsed or not parsed["is_active"]:
        return None
    if market_type is None and " vs" not in parsed["question"].lower() and " vs." not in parsed["question"].lower():
        return None

    end = parsed["end_date"] or _parse_time(event.get("endDate"))
    is_live = bool(event.get("live"))
    seconds: Optional[float]
    if end is None:
        if not is_live:
            return None
        seconds = None
    else:
        seconds = (end - now).total_seconds()
        if seconds > HORIZON_SECONDS and not is_live:
            return None
        if seconds < -PAST_GRACE_SECONDS and not is_live:
            return None
        if seconds < 0.0 and is_live:
            seconds = None

    prices = parsed["prices"]
    hour = _as_float(raw.get("oneHourPriceChange"))
    index = select_long_outcome(prices, hour)
    if index is None:
        return None
    token_ids = parsed["token_ids"]
    if index >= len(token_ids) or not token_ids[index]:
        return None

    gamma_bid = _as_float(raw.get("bestBid")) or 0.0
    gamma_ask = _as_float(raw.get("bestAsk")) or 0.0
    if index == 1:
        gamma_bid, gamma_ask = _complement(gamma_bid, gamma_ask)
    price = prices[index]
    if gamma_ask <= 0.0:
        gamma_ask = min(0.99, price + 0.01)
    if gamma_bid <= 0.0 or gamma_bid >= gamma_ask:
        gamma_bid = max(0.01, min(price - 0.01, gamma_ask - 0.01))

    if hour is None:
        velocity = 0.0
    elif index == 1:
        velocity = -hour / 60.0
    else:
        velocity = hour / 60.0

    volume = _as_float(raw.get("volume24hr"))
    if volume is None:
        volume = parsed["volume"]
    liquidity = _as_float(raw.get("liquidityNum"))
    if liquidity is None:
        liquidity = _as_float(raw.get("liquidity")) or 0.0

    outcome = parsed["outcomes"][index]
    title = "%s — %s" % (parsed["question"] or event.get("title") or outcome, outcome)
    return _Pending(
        market_id=token_ids[index],
        token_id=token_ids[index],
        title=title,
        category=sport,
        price=price,
        bid=gamma_bid,
        ask=gamma_ask,
        bid_size=0.0,
        ask_size=0.0,
        volume=volume or 0.0,
        liquidity=liquidity or 0.0,
        velocity=velocity,
        is_live=is_live,
        seconds_to_resolution=seconds,
        move_at=None,
    )


def _to_candidate(pending: _Pending) -> MarketCandidate:
    hit, expected = swing_estimates(pending.ask, pending.velocity, pending.is_live)
    depth = max(pending.liquidity, 0.0) / 2.0
    bid_size = pending.bid_size
    ask_size = pending.ask_size
    return MarketCandidate(
        market_id=pending.market_id,
        venue="polymarket",
        title=pending.title,
        category=pending.category,
        bid_depth_dollars=depth if depth > 0.0 else pending.bid * bid_size,
        ask_depth_dollars=depth if depth > 0.0 else pending.ask * ask_size,
        volume_dollars=pending.volume,
        price_velocity=pending.velocity,
        last_update_age_seconds=1.0,
        seconds_to_resolution=pending.seconds_to_resolution,
        is_live=pending.is_live,
        hit_probability=hit,
        expected_return=expected,
        book=TopOfBook(
            best_bid=pending.bid,
            best_ask=pending.ask,
            bid_size=bid_size,
            ask_size=ask_size,
            bids=tuple(BookLevel(price, size) for price, size in pending.bids),
            asks=tuple(BookLevel(price, size) for price, size in pending.asks),
        ),
        move_at=pending.move_at,
    )


class PolymarketMarketFeed:
    """Read-only Polymarket sports books."""

    venue = "polymarket"

    def __init__(self, timeout: float = DEFAULT_TIMEOUT) -> None:
        if not _HTTPX_AVAILABLE:
            raise FeedNotWired(
                "httpx is required for the Polymarket feed. Install it with: pip install httpx"
            )
        self._timeout = timeout
        self._client: Optional["httpx.AsyncClient"] = None
        self._sem = asyncio.Semaphore(6)

    async def _client_or_new(self) -> "httpx.AsyncClient":
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def _fetch_events(self, now: datetime) -> List[Tuple[str, Dict[str, Any]]]:
        client = await self._client_or_new()
        start = (now - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")

        async def one(tag: str) -> List[Tuple[str, Dict[str, Any]]]:
            data = await get_json(
                client,
                "%s/events" % GAMMA_API_URL,
                params={
                    "closed": "false",
                    "active": "true",
                    "tag_slug": tag,
                    "limit": 20,
                    "order": "endDate",
                    "ascending": "true",
                    "end_date_min": start,
                },
            )
            if not isinstance(data, list):
                return []
            return [(tag, item) for item in data if isinstance(item, dict)]

        groups = await asyncio.gather(*[one(tag) for tag in SPORT_TAGS])
        found: List[Tuple[str, Dict[str, Any]]] = []
        seen = set()
        for group in groups:
            for tag, event in group:
                event_id = str(event.get("id") or event.get("slug") or "")
                if event_id and event_id in seen:
                    continue
                if event_id:
                    seen.add(event_id)
                found.append((tag, event))
        return found

    async def _apply_history(self, pending: _Pending, now_ts: float) -> None:
        client = await self._client_or_new()
        async with self._sem:
            data = await get_json(
                client,
                "%s/prices-history" % CLOB_API_URL,
                params={"market": pending.token_id, "interval": "1h", "fidelity": 1},
            )
        history = []
        if isinstance(data, dict):
            history = data.get("history") or []
        points: List[Tuple[float, float]] = []
        for item in history:
            if not isinstance(item, dict):
                continue
            ts = _as_float(item.get("t"))
            price = _as_float(item.get("p"))
            if ts is None or price is None:
                continue
            points.append((ts, price))
        velocity, last_ts = velocity_from_points(points, now_ts, lookback_seconds=300.0)
        if velocity == 0.0:
            wider, wider_ts = velocity_from_points(points, now_ts, lookback_seconds=900.0)
            if wider != 0.0:
                velocity, last_ts = wider, wider_ts
            elif last_ts is None:
                last_ts = wider_ts
        if velocity != 0.0:
            pending.velocity = velocity
        if last_ts is not None:
            pending.move_at = last_ts

    async def _apply_book(self, pending: _Pending) -> None:
        client = await self._client_or_new()
        async with self._sem:
            data = await get_json(
                client,
                "%s/book" % CLOB_API_URL,
                params={"token_id": pending.token_id},
            )
        if not isinstance(data, dict):
            return
        bid, ask, bid_size, ask_size = parse_orderbook(data)
        bids, asks = orderbook_levels(data)
        pending.bids = bids
        pending.asks = asks
        if bid > 0.0:
            pending.bid = bid
            pending.bid_size = bid_size
        if ask > 0.0:
            pending.ask = ask
            pending.ask_size = ask_size
        if pending.bid > 0.0 and pending.ask > 0.0:
            pending.price = (pending.bid + pending.ask) / 2.0

    async def snapshots(
        self,
        now: Optional[datetime] = None,
        limit: int = 40,
    ) -> List[MarketCandidate]:
        """Return sports candidates from the public Gamma and CLOB APIs."""
        if now is None:
            now = datetime.now(timezone.utc)
        now_ts = now.timestamp()
        events = await self._fetch_events(now)
        pending: List[_Pending] = []
        for sport, event in events:
            for raw in event.get("markets") or []:
                if not isinstance(raw, dict):
                    continue
                item = _pending_from_market(raw, event, sport, now)
                if item is not None:
                    pending.append(item)

        pending.sort(
            key=lambda item: (
                not item.is_live,
                -abs(item.velocity),
                -item.volume,
                item.market_id,
            )
        )
        pending = pending[:limit]
        history_targets = pending[:HISTORY_LIMIT]
        await asyncio.gather(*[self._apply_history(item, now_ts) for item in history_targets])
        # A negative short-window print means the side we picked has turned.
        rising = [item for item in pending if item.velocity > 0.0]
        book_targets = sorted(rising, key=lambda item: -item.velocity)[:BOOK_LIMIT]
        await asyncio.gather(*[self._apply_book(item) for item in book_targets])
        return [_to_candidate(item) for item in rising]

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None
