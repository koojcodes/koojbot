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
from velocity.models import BookLevel, MarketCandidate, TopOfBook
from velocity.paper_broker.impact import NEAR_TOUCH, near_touch_dollars, near_touch_shares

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
# Game-winner types the US gateway sends. Props and futures stay out.
_WINNER_SUFFIXES = (
    "_team_full_game_winner",
    "_team_full_time_winner",
    "_fight_winner",
    "_match_winner",
)
GAME_WINNER_QUERY_TYPES = (
    "moneyline",
    "basketball_team_full_game_winner",
    "football_team_full_game_winner",
    "baseball_team_full_game_winner",
    "hockey_team_full_game_winner",
    "soccer_team_full_time_winner",
    "ufc_fight_winner",
    "boxing_match_winner",
    "lacrosse_team_full_game_winner",
)
_OPEN = "MARKET_STATUS_OPEN"
MIN_PRICE = 0.05
MAX_PRICE = 0.95
ENRICH_LIMIT = 8
DEFAULT_TIMEOUT = 12.0
EVENT_LIMIT = 50
# Keep games that are live, dated today, or starting/ending inside this window.
_LOOKBACK_SECONDS = 6.0 * 60.0 * 60.0
_AHEAD_SECONDS = 36.0 * 60.0 * 60.0


def accepts_market_type(kind: Optional[str]) -> bool:
    """True for game winners and the older moneyline/spread/total labels.

    An empty type is kept so a payload that never labeled the market still
    parses. Props and futures are rejected. ``*_team_full_game_winner`` and
    ``moneyline`` are accepted.
    """
    if not isinstance(kind, str) or not kind.strip():
        return True
    text = kind.strip().lower()
    if text in _SPORT_TYPES or "moneyline" in text:
        return True
    if "prop" in text or "future" in text:
        return False
    if text.endswith(_WINNER_SUFFIXES) or text in ("winner", "game_winner", "full_game_winner"):
        return True
    return False


def is_game_winner_type(kind: Optional[str]) -> bool:
    """True only for winner markets, not spreads, totals, props, or futures."""
    if not isinstance(kind, str) or not kind.strip():
        return False
    text = kind.strip().lower()
    if "prop" in text or "future" in text or "spread" in text or "total" in text:
        return False
    if "moneyline" in text or text.endswith(_WINNER_SUFFIXES):
        return True
    return text in ("winner", "game_winner", "full_game_winner")


def event_query_params(now: datetime) -> Dict[str, Any]:
    """Query today's sports games, not the first page of long-dated futures.

    The bare ``/v1/events?limit=20`` list leads with season futures. This
    asks for the UTC calendar date, soonest start first, and the game-winner
    market types.
    """
    day = now.astimezone(timezone.utc).date().isoformat()
    return {
        "active": "true",
        "closed": "false",
        "ended": "false",
        "categories": "sports",
        "eventDate": day,
        "orderBy": "startTime",
        "orderDirection": "asc",
        "limit": EVENT_LIMIT,
        "sportsMarketTypes": list(GAME_WINNER_QUERY_TYPES),
    }


def live_event_query_params(now: datetime) -> Dict[str, Any]:
    """In-progress games, including ones whose event date is already yesterday."""
    params = event_query_params(now)
    params.pop("eventDate", None)
    params["live"] = "true"
    return params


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
    market_type: str = ""
    seconds_to_start: Optional[float] = None
    bids: Tuple[Tuple[float, float], ...] = ()
    asks: Tuple[Tuple[float, float], ...] = ()


def _market_type(market: Dict[str, Any]) -> str:
    for key in (
        "sportsMarketType",
        "marketSportType",
        "market_sport_type",
        "sportsMarketTypeV2",
    ):
        value = market.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _keep_market(market: Dict[str, Any]) -> bool:
    if market.get("active") is False or market.get("closed") is True:
        return False
    status = market.get("status")
    if isinstance(status, str) and status and status != _OPEN:
        return False
    if not accepts_market_type(_market_type(market)):
        return False
    slug = market.get("slug")
    return isinstance(slug, str) and bool(_SLUG.match(slug))


def _near_term(event: Dict[str, Any], market: Dict[str, Any], now: datetime) -> bool:
    """Live, today's card, or a start/end inside the near window.

    A payload with no dates at all is kept so recorded fixtures still parse.
    A contract that ends months out, and is not live and not dated today,
    is a long-dated future and is dropped.
    """
    if event.get("live") or market.get("live"):
        return True
    event_date = event.get("eventDate") or market.get("eventDate") or ""
    if isinstance(event_date, str) and event_date[:10] == now.astimezone(timezone.utc).date().isoformat():
        return True
    start = _parse_time(
        event.get("startTime")
        or event.get("startDate")
        or market.get("startTime")
        or market.get("startDate")
        or market.get("gameStartTime")
    )
    end = _parse_time(market.get("endDate") or event.get("endDate"))
    if start is None and end is None and not event_date:
        return True
    for stamp in (start, end):
        if stamp is None:
            continue
        delta = (stamp - now).total_seconds()
        if -_LOOKBACK_SECONDS <= delta <= _AHEAD_SECONDS:
            return True
    return False


def _pending_from_market(
    market: Dict[str, Any],
    event: Dict[str, Any],
    now: datetime,
) -> Optional[_Pending]:
    if not _keep_market(market):
        return None
    if not _near_term(event, market, now):
        return None
    slug = str(market.get("slug"))
    bid = _quote(market, "bestBidQuote", "bestBid") or 0.0
    ask = _quote(market, "bestAskQuote", "bestAsk") or 0.0
    if ask <= MIN_PRICE or ask >= MAX_PRICE:
        return None
    if bid <= 0.0 or bid >= ask:
        bid = max(0.01, ask - 0.01)
    end = _parse_time(market.get("endDate") or event.get("endDate"))
    start = _parse_time(
        event.get("startTime")
        or event.get("startDate")
        or market.get("startTime")
        or market.get("startDate")
        or market.get("gameStartTime")
    )
    seconds: Optional[float]
    if end is None:
        seconds = None
    else:
        seconds = (end - now).total_seconds()
    to_start: Optional[float]
    if start is None:
        to_start = None
    else:
        to_start = (start - now).total_seconds()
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
        market_type=_market_type(market),
        seconds_to_start=to_start,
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


def _ladder(levels: Any) -> List[Tuple[float, float]]:
    found: List[Tuple[float, float]] = []
    if not isinstance(levels, list):
        return found
    for level in levels:
        if not isinstance(level, dict):
            continue
        price = _as_float(level.get("px") if "px" in level else level.get("price"))
        qty = _as_float(level.get("qty") if "qty" in level else level.get("size")) or 0.0
        if price is None or price <= 0.0 or qty <= 0.0:
            continue
        found.append((price, qty))
    return found


def book_from_bbo(payload: Any) -> Optional[TopOfBook]:
    """Best bid and ask, plus the visible ladder, from a public book body.

    Size on each side is the shares within 3 cents of the touch when a
    ladder is present. A zero ``bidDepth`` does not hide that ladder.
    """
    if not isinstance(payload, dict):
        return None
    data = payload.get("marketData") if isinstance(payload.get("marketData"), dict) else payload
    if not isinstance(data, dict):
        return None
    bid_levels = _ladder(data.get("bids"))
    ask_levels = _ladder(data.get("offers") or data.get("asks"))
    bid = _quote(data, "bestBid", "bestBidQuote")
    ask = _quote(data, "bestAsk", "bestAskQuote")
    if bid_levels:
        bid = max(price for price, _size in bid_levels)
    if ask_levels:
        ask = min(price for price, _size in ask_levels)
    quoted_bid = _as_float(data.get("bidDepth")) or 0.0
    quoted_ask = _as_float(data.get("askDepth")) or 0.0
    if not bid_levels and bid and bid > 0.0 and quoted_bid > 0.0:
        bid_levels = [(bid, quoted_bid)]
    if not ask_levels and ask and ask > 0.0 and quoted_ask > 0.0:
        ask_levels = [(ask, quoted_ask)]
    if (bid is None or bid <= 0.0) and (ask is None or ask <= 0.0):
        return None
    book = TopOfBook(
        best_bid=bid if bid and bid > 0.0 else None,
        best_ask=ask if ask and ask > 0.0 else None,
        bid_size=0.0,
        ask_size=0.0,
        bids=tuple(BookLevel(price, size) for price, size in sorted(bid_levels, key=lambda item: -item[0])),
        asks=tuple(BookLevel(price, size) for price, size in sorted(ask_levels, key=lambda item: item[0])),
    )
    return TopOfBook(
        best_bid=book.best_bid,
        best_ask=book.best_ask,
        bid_size=near_touch_shares_of(book, "bid"),
        ask_size=near_touch_shares_of(book, "ask"),
        bids=book.bids,
        asks=book.asks,
    )


def near_touch_shares_of(book: TopOfBook, side: str) -> float:
    """Shares within 3 cents of the touch."""
    return near_touch_shares(book, side, NEAR_TOUCH)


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
        pending.bids = tuple((level.price, level.size) for level in book.bids)
    if book.best_ask is not None and book.best_ask > 0.0:
        pending.ask = book.best_ask
        pending.ask_size = book.ask_size
        pending.asks = tuple((level.price, level.size) for level in book.asks)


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


def _as_book(pending: _Pending) -> TopOfBook:
    return TopOfBook(
        best_bid=pending.bid if pending.bid > 0.0 else None,
        best_ask=pending.ask if pending.ask > 0.0 else None,
        bid_size=pending.bid_size,
        ask_size=pending.ask_size,
        bids=tuple(BookLevel(price, size) for price, size in pending.bids),
        asks=tuple(BookLevel(price, size) for price, size in pending.asks),
    )


def to_candidate(pending: _Pending) -> MarketCandidate:
    hit, expected = swing_estimates(pending.ask, pending.velocity, pending.is_live)
    book = _as_book(pending)
    bid_depth = near_touch_dollars(book, "bid", NEAR_TOUCH)
    ask_depth = near_touch_dollars(book, "ask", NEAR_TOUCH)
    if bid_depth <= 0.0 and pending.bid_size > 0.0 and pending.bid > 0.0:
        bid_depth = pending.bid * pending.bid_size
    if ask_depth <= 0.0 and pending.ask_size > 0.0 and pending.ask > 0.0:
        ask_depth = pending.ask * pending.ask_size
    volume = pending.volume
    visible = bid_depth + ask_depth
    # A zeroed volume field must not hide a book that actually shows size.
    if volume <= 0.0 and visible > 0.0:
        volume = visible
    return MarketCandidate(
        market_id=pending.market_id,
        venue=VENUE,
        title=pending.title,
        category=pending.category,
        bid_depth_dollars=bid_depth,
        ask_depth_dollars=ask_depth,
        volume_dollars=volume,
        price_velocity=pending.velocity,
        last_update_age_seconds=1.0,
        seconds_to_resolution=pending.seconds_to_resolution,
        is_live=pending.is_live,
        hit_probability=hit,
        expected_return=expected,
        book=book,
        move_at=pending.move_at,
        market_type=pending.market_type,
        seconds_to_start=pending.seconds_to_start,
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
        today, live = await asyncio.gather(
            self._get("/v1/events", params=event_query_params(now)),
            self._get("/v1/events", params=live_event_query_params(now)),
        )
        pending = parse_sports_payload(today, now)
        seen = {item.market_id for item in pending}
        for item in parse_sports_payload(live, now):
            if item.market_id in seen:
                continue
            seen.add(item.market_id)
            pending.append(item)
        pending.sort(
            key=lambda item: (
                not item.is_live,
                item.seconds_to_start if item.seconds_to_start is not None else 1e12,
                -item.volume,
                item.market_id,
            )
        )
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
