"""Read-only Polymarket US books.

Public market data lives on ``https://gateway.polymarket.us`` and does not
use an API key. Orders stay on ``api.polymarket.us`` and are not sent from
this module. Sports candidates use venue ``polymarket_us`` and the market
slug as ``market_id``, which is the id the live broker sends as
``marketSlug``. BTC 15-minute up/down markets are parsed separately and
are not returned by the sports snapshot.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, replace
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
# Four pages is 200 events. Enough for an open card across leagues, and
# the walk stops as soon as a page comes back short.
EVENT_MAX_PAGES = 4
# Keep games that are live, dated today, or starting/ending inside this window.
_LOOKBACK_SECONDS = 6.0 * 60.0 * 60.0
_AHEAD_SECONDS = 36.0 * 60.0 * 60.0
# Regulation plus overtime. Used when the event end is missing or is a
# futures-style date more than a day after tip-off. The market endDate on
# US sports books is the settlement window, about two weeks after the game.
_GAME_LENGTH_SECONDS = 4.0 * 60.0 * 60.0
_EVENT_END_MAX_AFTER_START = 24.0 * 60.0 * 60.0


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


def market_sports_type(market: Dict[str, Any]) -> str:
    """Sports type label, or ``\"\"`` when the payload has none."""
    return _market_type(market)


def asset_price_type(market: Dict[str, Any]) -> str:
    """Retail ``assetPriceTerms.marketType`` or the institutional enum."""
    terms = market.get("assetPriceTerms") or market.get("asset_price_terms") or {}
    if isinstance(terms, dict):
        value = terms.get("marketType") or terms.get("market_type")
        if isinstance(value, str) and value.strip():
            return value.strip()
    meta = market.get("metadata")
    if isinstance(meta, dict):
        value = meta.get("crypto_market_type")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def event_query_params(now: datetime, offset: int = 0) -> Dict[str, Any]:
    """Open sports games, soonest start first.

    ``now`` stays in the signature so a caller can pin a clock. The calendar
    date is not sent. ``eventDate=<today>`` makes the US gateway return
    resolved events from late 2025 instead of the current open card. Pages
    are ``EVENT_LIMIT`` events at ``offset``; the snapshot walk stops at
    ``EVENT_MAX_PAGES``.
    """
    # The clock is not a query field. eventDate returns resolved history.
    del now
    page = offset if isinstance(offset, int) and offset > 0 else 0
    return {
        "active": "true",
        "closed": "false",
        "ended": "false",
        "categories": "sports",
        "orderBy": "startTime",
        "orderDirection": "asc",
        "limit": EVENT_LIMIT,
        "offset": page,
        "sportsMarketTypes": list(GAME_WINNER_QUERY_TYPES),
    }


def live_event_query_params(now: datetime, offset: int = 0) -> Dict[str, Any]:
    """In-progress games, including ones whose event date is already yesterday.

    ``eventDate`` is not sent. A date filter returns resolved history
    instead of games that are already underway.
    """
    params = event_query_params(now, offset)
    params.pop("eventDate", None)
    params["live"] = "true"
    return params


def _event_page_count(payload: Any) -> int:
    """How many events this gateway page returned. A bad body counts as empty."""
    if isinstance(payload, dict) and isinstance(payload.get("events"), list):
        return len(payload["events"])
    return 0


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


def _is_asset_price_market(market: Dict[str, Any]) -> bool:
    """True for crypto, metal, and index contracts. Those are not sports."""
    terms = market.get("assetPriceTerms") or market.get("asset_price_terms")
    if isinstance(terms, dict) and (
        terms.get("marketType") or terms.get("horizon") or terms.get("asset")
    ):
        return True
    meta = market.get("metadata")
    if isinstance(meta, dict) and (
        meta.get("crypto_market_type") or meta.get("event_category") == "CRY"
    ):
        return True
    return False


def _keep_market(market: Dict[str, Any]) -> bool:
    if _is_asset_price_market(market):
        return False
    series = market.get("seriesSlug") or market.get("series_slug") or ""
    meta = market.get("metadata") if isinstance(market.get("metadata"), dict) else {}
    if not series:
        series = meta.get("event_series") or ""
    if isinstance(series, str) and series.strip().lower() == "btc-updown-15m":
        return False
    if market.get("active") is False or market.get("closed") is True:
        return False
    status = market.get("status")
    if isinstance(status, str) and status and status != _OPEN:
        return False
    if not accepts_market_type(_market_type(market)):
        return False
    slug = market.get("slug")
    return isinstance(slug, str) and bool(_SLUG.match(slug))


def _game_start(event: Dict[str, Any], market: Dict[str, Any]) -> Optional[datetime]:
    """Tip-off. ``gameStartTime`` is the US field when the event has no start."""
    return _parse_time(
        event.get("startTime")
        or event.get("startDate")
        or market.get("startTime")
        or market.get("startDate")
        or market.get("gameStartTime")
    )


def _resolution_time(event: Dict[str, Any], market: Dict[str, Any]) -> Optional[datetime]:
    """When the game is over, not when the contract settles.

    US markets set ``endDate`` about two weeks after the game. The parent
    event's ``endDate`` is game day. Use the earlier of those two when the
    event end is a real game length. If the event end is missing, or it is
    still more than a day after tip-off, use ``gameStartTime`` plus a
    game-length buffer instead of the settlement date.
    """
    market_end = _parse_time(market.get("endDate"))
    event_end = _parse_time(event.get("endDate"))
    start = _game_start(event, market)
    event_usable = event_end is not None
    if event_end is not None and start is not None:
        if (event_end - start).total_seconds() > _EVENT_END_MAX_AFTER_START:
            event_usable = False
    if not event_usable and start is not None:
        return start + timedelta(seconds=_GAME_LENGTH_SECONDS)
    ends = []
    if event_usable and event_end is not None:
        ends.append(event_end)
    if market_end is not None:
        ends.append(market_end)
    if not ends:
        return None
    return min(ends)


def _near_term(event: Dict[str, Any], market: Dict[str, Any], now: datetime) -> bool:
    """Live, today's card, or a start/end inside the near window.

    A payload with no dates at all is kept so recorded fixtures still parse.
    A contract that ends months out, and is not live and not dated today,
    is a long-dated future and is dropped. The market settlement date is
    not the only end that counts: a game-day event end keeps the market
    even when ``market.endDate`` is two weeks later.
    """
    if event.get("live") or market.get("live"):
        return True
    event_date = event.get("eventDate") or market.get("eventDate") or ""
    if isinstance(event_date, str) and event_date[:10] == now.astimezone(timezone.utc).date().isoformat():
        return True
    start = _game_start(event, market)
    event_end = _parse_time(event.get("endDate"))
    market_end = _parse_time(market.get("endDate"))
    if start is None and event_end is None and market_end is None and not event_date:
        return True
    for stamp in (start, event_end, market_end):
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
    end = _resolution_time(event, market)
    start = _game_start(event, market)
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


# BTC 15-minute up/down. Identified from typed terms, not from the slug.
BTC15M_SERIES = "btc-updown-15m"
_UPDOWN_TYPES = {
    "asset_price_market_type_up_down",
    "updown",
    "up_down",
    "up-or-down",
}
_BTC_ASSETS = {"btc", "bitcoin", "xbt", "crypto:btc"}
_HORIZON_15M = {"15m", "15min"}


@dataclass(frozen=True)
class Btc15mMarket:
    """One Polymarket US BTC 15-minute up/down window.

    The book is the long side (Yes / Up). Down is the complement. The slug
    is the gateway id used to read the book. It is not parsed for the type.
    """

    market_id: str
    title: str
    window_start: float
    window_end: float
    price_to_beat: Optional[float] = None
    book: TopOfBook = TopOfBook(best_bid=None, best_ask=None)
    category: str = "crypto"


def btc15m_query_params() -> Dict[str, Any]:
    """Active crypto events. The 15-minute BTC filter is applied client-side.

    Typed ``assetPriceTerms`` decide what is a 15-minute BTC up/down market.
    This query does not set sports filters, so it cannot change game-winner
    discovery.
    """
    return {
        "active": "true",
        "closed": "false",
        "ended": "false",
        "categories": "crypto",
        "limit": 100,
    }


def _epoch(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if number > 1_000_000_000:
            return number
    parsed = _parse_time(value)
    if parsed is not None:
        return parsed.timestamp()
    number = _as_float(value)
    if number is not None and number > 1_000_000_000:
        return number
    return None


def _amount(value: Any) -> Optional[float]:
    price = _as_float(value)
    if price is None or price <= 0.0:
        return None
    return price


def _series_name(market: Dict[str, Any], event: Dict[str, Any]) -> str:
    meta = market.get("metadata") if isinstance(market.get("metadata"), dict) else {}
    for source in (market, event, meta):
        if not isinstance(source, dict):
            continue
        for key in ("seriesSlug", "series_slug", "event_series"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
    return ""


def _asset_name(market: Dict[str, Any], event: Dict[str, Any]) -> str:
    terms = market.get("assetPriceTerms") or market.get("asset_price_terms") or {}
    if not isinstance(terms, dict):
        terms = {}
    asset = terms.get("asset")
    if isinstance(asset, dict):
        symbol = asset.get("symbol") or ""
    elif isinstance(asset, str):
        symbol = asset
    else:
        symbol = ""
    if not symbol:
        meta = market.get("metadata") if isinstance(market.get("metadata"), dict) else {}
        symbol = meta.get("crypto_asset_slug") or meta.get("event_subcategory") or ""
    if not symbol:
        symbol = event.get("subcategory") or ""
    return str(symbol).strip().lower()


def _horizon_name(market: Dict[str, Any]) -> str:
    terms = market.get("assetPriceTerms") or market.get("asset_price_terms") or {}
    if isinstance(terms, dict):
        value = terms.get("horizon")
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    meta = market.get("metadata")
    if isinstance(meta, dict):
        value = meta.get("crypto_horizon")
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def is_btc_15m_updown(market: Dict[str, Any], event: Optional[Dict[str, Any]] = None) -> bool:
    """True for a BTC 15-minute up/down contract.

    Mapping uses ``assetPriceTerms`` / instrument metadata / ``seriesSlug``.
    The market slug is not inspected. A slug that merely looks like
    ``btc-updown-15m`` is not enough.
    """
    if not isinstance(market, dict):
        return False
    event = event or {}
    market_type = asset_price_type(market).strip().lower()
    horizon = _horizon_name(market)
    asset = _asset_name(market, event)
    series = _series_name(market, event)
    type_ok = market_type in _UPDOWN_TYPES
    horizon_ok = horizon in _HORIZON_15M
    asset_ok = asset in _BTC_ASSETS
    series_ok = series == BTC15M_SERIES
    if market_type and not type_ok:
        return False
    if horizon and not horizon_ok:
        return False
    if series_ok and (not market_type or type_ok) and (not horizon or horizon_ok):
        return True
    return type_ok and horizon_ok and asset_ok


def _window_bounds(
    market: Dict[str, Any], event: Dict[str, Any]
) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    terms = market.get("assetPriceTerms") or market.get("asset_price_terms") or {}
    if not isinstance(terms, dict):
        terms = {}
    meta = market.get("metadata") if isinstance(market.get("metadata"), dict) else {}
    start = _epoch(terms.get("windowStart") or terms.get("window_start"))
    end = _epoch(terms.get("windowEnd") or terms.get("window_end"))
    if start is None:
        start = _epoch(meta.get("interval_start") or meta.get("event_start_time"))
    if end is None:
        end = _epoch(meta.get("interval_end"))
    if start is None:
        start = _epoch(event.get("startTime") or event.get("startDate") or market.get("startDate"))
    if end is None:
        end = _epoch(market.get("endDate") or event.get("endDate"))
    price = _amount(terms.get("priceToBeat") or terms.get("price_to_beat"))
    if price is None:
        price = _amount(meta.get("price_to_beat"))
    return start, end, price


def _btc_book(market: Dict[str, Any]) -> TopOfBook:
    book = book_from_bbo(market)
    if book is not None:
        return book
    bid = _quote(market, "bestBidQuote", "bestBid")
    ask = _quote(market, "bestAskQuote", "bestAsk")
    if (bid is None or bid <= 0.0) and (ask is None or ask <= 0.0):
        return TopOfBook(best_bid=None, best_ask=None)
    synthetic = book_from_bbo(
        {
            "bestBid": bid,
            "bestAsk": ask,
            "bidDepth": market.get("bidDepth"),
            "askDepth": market.get("askDepth"),
        }
    )
    if synthetic is not None:
        return synthetic
    return TopOfBook(
        best_bid=bid if bid and bid > 0.0 else None,
        best_ask=ask if ask and ask > 0.0 else None,
    )


def _btc_from_market(market: Dict[str, Any], event: Dict[str, Any]) -> Optional[Btc15mMarket]:
    if market.get("active") is False or market.get("closed") is True:
        return None
    status = market.get("status")
    if isinstance(status, str) and status and status not in (_OPEN, "MARKET_STATE_OPEN"):
        return None
    if not is_btc_15m_updown(market, event):
        return None
    slug = market.get("slug") or market.get("symbol")
    if not isinstance(slug, str) or not _SLUG.match(slug):
        return None
    start, end, price = _window_bounds(market, event)
    if start is None or end is None or end <= start:
        return None
    title = str(
        market.get("question")
        or market.get("title")
        or event.get("title")
        or "BTC up or down 15m"
    )
    category = str(market.get("category") or event.get("category") or "crypto")
    return Btc15mMarket(
        market_id=slug,
        title=title,
        window_start=start,
        window_end=end,
        price_to_beat=price,
        book=_btc_book(market),
        category=category,
    )


def parse_btc15m_payload(payload: Any) -> List[Btc15mMarket]:
    """Pull BTC 15-minute up/down markets out of an events or markets list.

    No network. Sports markets in the same payload are ignored. The slug is
    kept as the book id and is not used to decide the contract type.
    """
    pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    if isinstance(payload, dict) and isinstance(payload.get("events"), list):
        for event in payload["events"]:
            if not isinstance(event, dict):
                continue
            if event.get("closed") is True or event.get("active") is False:
                continue
            nested = event.get("markets") or []
            if nested:
                for market in nested:
                    if isinstance(market, dict):
                        pairs.append((event, market))
            elif is_btc_15m_updown(event, event):
                pairs.append((event, event))
    elif isinstance(payload, dict) and isinstance(payload.get("markets"), list):
        for market in payload["markets"]:
            if not isinstance(market, dict):
                continue
            event = market.get("event") if isinstance(market.get("event"), dict) else {}
            pairs.append((event, market))
    found: List[Btc15mMarket] = []
    seen = set()
    for event, market in pairs:
        item = _btc_from_market(market, event)
        if item is None or item.market_id in seen:
            continue
        seen.add(item.market_id)
        found.append(item)
    return found


def windows_to_read(markets: Sequence[Btc15mMarket], now: datetime) -> List[Btc15mMarket]:
    """The window in progress, plus a neighbor that just ended or is about to open."""
    now_ts = now.timestamp()
    chosen = [
        market
        for market in markets
        if market.window_start - 30.0 <= now_ts <= market.window_end + 90.0
    ]
    chosen.sort(key=lambda market: (abs(market.window_start - now_ts), market.market_id))
    return chosen[:4]


def active_btc15m(markets: Sequence[Btc15mMarket], now: datetime) -> Optional[Btc15mMarket]:
    """The window that contains ``now``, if one was parsed."""
    now_ts = now.timestamp()
    current = [
        market
        for market in markets
        if market.window_start <= now_ts < market.window_end
    ]
    if not current:
        return None
    current.sort(key=lambda market: (market.window_end, market.market_id))
    return current[0]


def with_btc_book(market: Btc15mMarket, payload: Any) -> Btc15mMarket:
    """Replace the book when a ``/book`` or ``/bbo`` body parsed."""
    book = book_from_bbo(payload)
    if book is None:
        return market
    return replace(market, book=book)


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
        today_pages, live_pages = await asyncio.gather(
            self._event_pages(now, live=False),
            self._event_pages(now, live=True),
        )
        pending: List[_Pending] = []
        seen = set()
        for payload in list(today_pages) + list(live_pages):
            for item in parse_sports_payload(payload, now):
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

    async def _event_pages(self, now: datetime, live: bool) -> List[Any]:
        """Open-card pages. A short page ends the walk, and four is the cap."""
        pages: List[Any] = []
        for index in range(EVENT_MAX_PAGES):
            if live:
                params = live_event_query_params(now, index * EVENT_LIMIT)
            else:
                params = event_query_params(now, index * EVENT_LIMIT)
            payload = await self._get("/v1/events", params=params)
            pages.append(payload)
            if _event_page_count(payload) < EVENT_LIMIT:
                break
        return pages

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

    async def fetch_events(self, params: Optional[Dict[str, Any]] = None) -> Any:
        """One public events page. Does not send orders."""
        return await self._get("/v1/events", params=params)

    async def read_books(self, slugs: Sequence[str]) -> Dict[str, TopOfBook]:
        """Public books for the given slugs. Missing books are omitted."""
        wanted = []
        for slug in slugs:
            if isinstance(slug, str) and _SLUG.match(slug) and slug not in wanted:
                wanted.append(slug)
        if not wanted:
            return {}

        async def _one(slug: str) -> Tuple[str, Optional[TopOfBook]]:
            payload = await self._get("/v1/markets/%s/book" % slug)
            return slug, book_from_bbo(payload)

        rows = await asyncio.gather(*[_one(slug) for slug in wanted])
        found: Dict[str, TopOfBook] = {}
        for slug, book in rows:
            if book is not None:
                found[slug] = book
        return found

    async def btc15m_markets(self, now: Optional[datetime] = None) -> List[Btc15mMarket]:
        """Active BTC 15-minute up/down windows, with the public book attached.

        Sports discovery is a different query and is not called here.
        """
        if now is None:
            now = datetime.now(timezone.utc)
        params = btc15m_query_params()
        first, second, markets_page = await asyncio.gather(
            self.fetch_events(params),
            self.fetch_events(dict(params, offset=100)),
            self._get("/v1/markets", params=params),
        )
        found: List[Btc15mMarket] = []
        seen = set()
        for payload in (first, second, markets_page):
            for item in parse_btc15m_payload(payload):
                if item.market_id in seen:
                    continue
                seen.add(item.market_id)
                found.append(item)
        chosen = windows_to_read(found, now)
        books = await self.read_books([item.market_id for item in chosen])
        attached: List[Btc15mMarket] = []
        for item in chosen:
            book = books.get(item.market_id)
            if book is None:
                attached.append(item)
            else:
                attached.append(replace(item, book=book))
        return attached

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None
