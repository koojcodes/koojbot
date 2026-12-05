"""Read-only Polymarket US sports books.

Public market data lives on ``https://gateway.polymarket.us`` and does not
use an API key. Orders stay on ``api.polymarket.us`` and are not sent from
this module. Candidates use venue ``polymarket_us`` and the market slug as
``market_id``, which is the id the live broker sends as ``marketSlug``.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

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

GATEWAY_URL = "https://gateway.polymarket.us"
VENUE = "polymarket_us"
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")
_SPORT_TYPES = {
    "moneyline",
    "spread",
    "spreads",
    "total",
    "totals",
    "sports_market_type_moneyline",
    "sports_market_type_spread",
    "sports_market_type_total",
}
_OPEN = "MARKET_STATUS_OPEN"
MIN_PRICE = 0.05
MAX_PRICE = 0.95
ENRICH_LIMIT = 8
DEFAULT_TIMEOUT = 12.0


def _as_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, dict):
        return _as_float(value.get("value"))
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_time(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _quote(market: Dict[str, Any], *keys: str) -> Optional[float]:
    for key in keys:
        price = _as_float(market.get(key))
        if price is not None and price > 0.0:
            return price
    return None


@dataclass
class _Pending:
    market_id: str
    title: str
    category: str
    bid: float
    ask: float
    bid_size: float
    ask_size: float
    volume: float
    velocity: float
    is_live: bool
    seconds_to_resolution: Optional[float]
    move_at: Optional[float]


def _keep_market(market: Dict[str, Any]) -> bool:
    if market.get("active") is False or market.get("closed") is True:
        return False
    status = market.get("status")
    if isinstance(status, str) and status and status != _OPEN:
        return False
    kind = market.get("sportsMarketType")
    if isinstance(kind, str) and kind.strip():
        if kind.strip().lower() not in _SPORT_TYPES:
            return False
    slug = market.get("slug")
    return isinstance(slug, str) and bool(_SLUG.match(slug))


def _pending_from_market(
    market: Dict[str, Any],
    event: Dict[str, Any],
    now: datetime,
) -> Optional[_Pending]:
    if not _keep_market(market):
        return None
    slug = str(market.get("slug"))
    bid = _quote(market, "bestBidQuote", "bestBid") or 0.0
    ask = _quote(market, "bestAskQuote", "bestAsk") or 0.0
    if ask <= MIN_PRICE or ask >= MAX_PRICE:
        return None
    if bid <= 0.0 or bid >= ask:
        bid = max(0.01, ask - 0.01)
    end = _parse_time(market.get("endDate") or event.get("endDate"))
    seconds: Optional[float]
    if end is None:
        seconds = None
    else:
        seconds = (end - now).total_seconds()
    volume_shares = _as_float(market.get("volume24hr"))
    if volume_shares is None:
        volume_shares = _as_float(market.get("volume")) or 0.0
    price = (bid + ask) / 2.0
    title = str(market.get("question") or market.get("title") or event.get("title") or slug)
    category = str(market.get("category") or event.get("category") or "sports")
    return _Pending(
        market_id=slug,
        title=title,
        category=category,
        bid=bid,
        ask=ask,
        bid_size=_as_float(market.get("bidDepth")) or 0.0,
        ask_size=_as_float(market.get("askDepth")) or 0.0,
        volume=max(0.0, volume_shares) * price,
        velocity=0.0,
        is_live=bool(event.get("live") or market.get("live")),
        seconds_to_resolution=seconds,
        move_at=None,
    )


def parse_sports_payload(payload: Any, now: Optional[datetime] = None) -> List[_Pending]:
    """Pull sports markets out of an events or markets list. No network."""
    if now is None:
        now = datetime.now(timezone.utc)
    found: List[_Pending] = []
    seen = set()
    pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    if isinstance(payload, dict) and isinstance(payload.get("events"), list):
        for event in payload["events"]:
            if not isinstance(event, dict):
                continue
            if event.get("closed") is True or event.get("active") is False:
                continue
            for market in event.get("markets") or []:
                if isinstance(market, dict):
                    pairs.append((event, market))
    elif isinstance(payload, dict) and isinstance(payload.get("markets"), list):
        for market in payload["markets"]:
            if isinstance(market, dict):
                pairs.append(({}, market))
    for event, market in pairs:
        item = _pending_from_market(market, event, now)
        if item is None or item.market_id in seen:
            continue
        seen.add(item.market_id)
        found.append(item)
    return found


def book_from_bbo(payload: Any) -> Optional[TopOfBook]:
    """Best bid and ask from a public ``/bbo`` or ``/book`` body."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("marketData") if isinstance(payload.get("marketData"), dict) else payload
    if not isinstance(data, dict):
        return None
    bid = _quote(data, "bestBid", "bestBidQuote")
    ask = _quote(data, "bestAsk", "bestAskQuote")
    bid_size = _as_float(data.get("bidDepth")) or 0.0
    ask_size = _as_float(data.get("askDepth")) or 0.0
    if bid is None and ask is None:
        bids = data.get("bids") or []
        offers = data.get("offers") or data.get("asks") or []
        bid, bid_size = _best_level(bids, high=True)
        ask, ask_size = _best_level(offers, high=False)
    if (bid is None or bid <= 0.0) and (ask is None or ask <= 0.0):
        return None
    return TopOfBook(
        best_bid=bid if bid and bid > 0.0 else None,
        best_ask=ask if ask and ask > 0.0 else None,
        bid_size=max(0.0, bid_size),
        ask_size=max(0.0, ask_size),
    )


def _best_level(levels: Any, high: bool) -> Tuple[Optional[float], float]:
    best: Optional[float] = None
    size = 0.0
    if not isinstance(levels, list):
        return None, 0.0
    for level in levels:
        if not isinstance(level, dict):
            continue
        price = _as_float(level.get("px") if "px" in level else level.get("price"))
        qty = _as_float(level.get("qty") if "qty" in level else level.get("size")) or 0.0
        if price is None or price <= 0.0:
            continue
        if best is None or (price > best if high else price < best):
            best = price
            size = qty
    return best, size


def apply_bbo(pending: _Pending, payload: Any) -> None:
    book = book_from_bbo(payload)
    if book is None:
        return
    if book.best_bid is not None and book.best_bid > 0.0:
        pending.bid = book.best_bid
        pending.bid_size = book.bid_size
    if book.best_ask is not None and book.best_ask > 0.0:
        pending.ask = book.best_ask
        pending.ask_size = book.ask_size


def apply_history(pending: _Pending, payload: Any, now_ts: float) -> None:
    if not isinstance(payload, dict):
        return
    history = payload.get("history") or []
    points: List[Tuple[float, float]] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        ts = _as_float(item.get("timestamp") if "timestamp" in item else item.get("t"))
        price = _as_float(item.get("longPrice") if "longPrice" in item else item.get("p"))
        if ts is None or price is None:
            continue
        points.append((ts, price))
    velocity, last_ts = velocity_from_points(points, now_ts, lookback_seconds=3600.0)
    if velocity != 0.0:
        pending.velocity = velocity
    if last_ts is not None:
        pending.move_at = last_ts


def to_candidate(pending: _Pending) -> MarketCandidate:
    hit, expected = swing_estimates(pending.ask, pending.velocity, pending.is_live)
    bid_size = pending.bid_size
    ask_size = pending.ask_size
    bid_depth = pending.bid * bid_size if bid_size > 0.0 else 0.0
    ask_depth = pending.ask * ask_size if ask_size > 0.0 else 0.0
    return MarketCandidate(
        market_id=pending.market_id,
        venue=VENUE,
        title=pending.title,
        category=pending.category,
        bid_depth_dollars=bid_depth,
        ask_depth_dollars=ask_depth,
        volume_dollars=pending.volume,
        price_velocity=pending.velocity,
        last_update_age_seconds=1.0,
        seconds_to_resolution=pending.seconds_to_resolution,
        is_live=pending.is_live,
        hit_probability=hit,
        expected_return=expected,
        book=TopOfBook(
            best_bid=pending.bid if pending.bid > 0.0 else None,
            best_ask=pending.ask if pending.ask > 0.0 else None,
            bid_size=bid_size,
            ask_size=ask_size,
        ),
        move_at=pending.move_at,
    )


def fetch_bbo(slug: str) -> Optional[TopOfBook]:
    """One public BBO read. No credentials. Refuses to run under pytest."""
    import sys

    if "pytest" in sys.modules:
        return None
    if not isinstance(slug, str) or not _SLUG.match(slug):
        return None
    if not _HTTPX_AVAILABLE:
        return None
    url = "%s/v1/markets/%s/bbo" % (GATEWAY_URL, slug)
    try:
        response = httpx.get(url, timeout=DEFAULT_TIMEOUT)
    except Exception:
        return None
    if response.status_code != 200:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    return book_from_bbo(payload)


class PolymarketUSMarketFeed:
    """Read-only Polymarket US sports books. No order methods."""

    venue = VENUE

    def __init__(self, timeout: float = DEFAULT_TIMEOUT) -> None:
        if not _HTTPX_AVAILABLE:
            raise FeedNotWired(
                "httpx is required for the Polymarket US feed. Install it with: pip install httpx"
            )
        self._timeout = timeout
        self._client: Optional["httpx.AsyncClient"] = None
        self._sem = asyncio.Semaphore(4)

    async def _client_or_new(self) -> "httpx.AsyncClient":
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        client = await self._client_or_new()
        async with self._sem:
            return await get_json(client, "%s%s" % (GATEWAY_URL, path), params=params)

    async def snapshots(
        self,
        now: Optional[datetime] = None,
        limit: int = ENRICH_LIMIT,
    ) -> List[MarketCandidate]:
        """Sports candidates from the public gateway. Does not send orders."""
        if now is None:
            now = datetime.now(timezone.utc)
        payload = await self._get(
            "/v1/events",
            params={
                "active": "true",
                "closed": "false",
                "categories": "sports",
                "limit": 20,
            },
        )
        pending = parse_sports_payload(payload, now)
        pending.sort(key=lambda item: (not item.is_live, -item.volume, item.market_id))
        pending = pending[: max(0, limit)]
        now_ts = now.timestamp()
        await asyncio.gather(*[self._enrich(item, now_ts) for item in pending])
        return [to_candidate(item) for item in pending if item.ask > 0.0]

    async def _enrich(self, pending: _Pending, now_ts: float) -> None:
        bbo, history = await asyncio.gather(
            self._get("/v1/markets/%s/bbo" % pending.market_id),
            self._get(
                "/v1/price-history",
                params={
                    "symbol": pending.market_id,
                    "fixedInterval": "INTERVAL_1H",
                    "fidelity": 1,
                },
            ),
        )
        apply_bbo(pending, bbo)
        apply_history(pending, history, now_ts)

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None
