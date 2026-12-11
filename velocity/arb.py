"""Read-only Polymarket US cross-outcome arb scan.

A mutually exclusive event pays $1 in total. Buying every outcome costs the
sum of the asks plus the US taker fee on each leg. Selling every outcome
receives the sum of the bids minus those fees, against a $1 liability.
Size is the thinnest leg's visible shares within 3 cents of the touch.
Nothing here places an order or imports an order client.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from velocity.feeds.polymarket_us import (
    asset_price_type,
    book_from_bbo,
    is_game_winner_type,
    market_sports_type,
)
from velocity.fees import polymarket_us_taker_fee
from velocity.models import TopOfBook
from velocity.paper_broker.impact import NEAR_TOUCH, near_touch_shares

OPPORTUNITY_DIR = "us_arb_scan"
OPPORTUNITY_FILE = "opportunities.jsonl"
_RANGE_TYPES = {"asset_price_market_type_range", "range"}
_OPEN_STATUS = {"MARKET_STATUS_OPEN", "MARKET_STATE_OPEN"}


@dataclass(frozen=True)
class OutcomeLeg:
    """One outcome inside a mutually exclusive event."""

    market_id: str
    title: str
    book: TopOfBook


@dataclass(frozen=True)
class ExclusiveSet:
    """Outcomes that pay exactly one winner."""

    event_id: str
    title: str
    category: str
    reason: str
    legs: Tuple[OutcomeLeg, ...]


@dataclass(frozen=True)
class ArbQuote:
    """One buy-all or sell-all measurement. ``net`` is after US taker fees."""

    event_id: str
    title: str
    category: str
    reason: str
    kind: str
    shares: float
    gross: float
    fees: float
    net: float
    sum_prices: float
    legs: Tuple[Dict[str, Any], ...]

    @property
    def positive(self) -> bool:
        return self.net > 1e-9

    def to_dict(self, ts: str) -> Dict[str, Any]:
        return {
            "ts": ts,
            "event_id": self.event_id,
            "title": self.title,
            "category": self.category,
            "reason": self.reason,
            "kind": self.kind,
            "shares": self.shares,
            "gross": self.gross,
            "fees": self.fees,
            "net": self.net,
            "sum_prices": self.sum_prices,
            "legs": list(self.legs),
        }


def _tag_texts(event: Dict[str, Any]) -> List[str]:
    tags = event.get("tags") or []
    found: List[str] = []
    if isinstance(tags, str):
        return [tags.lower()]
    if not isinstance(tags, list):
        return found
    for tag in tags:
        if isinstance(tag, str):
            found.append(tag.lower())
        elif isinstance(tag, dict):
            for key in ("slug", "name", "label"):
                value = tag.get(key)
                if isinstance(value, str):
                    found.append(value.lower())
    return found


def event_is_exclusive(event: Dict[str, Any]) -> bool:
    """True when the payload says exactly one outcome pays."""
    for key in ("mutuallyExclusive", "mutually_exclusive", "negRisk", "neg_risk"):
        if event.get(key) is True:
            return True
    for key in ("eventOutcomeType", "outcomeType", "event_outcome_type"):
        value = event.get(key)
        if isinstance(value, str) and "mutually_exclusive" in value.lower():
            return True
    for text in _tag_texts(event):
        if "neg-risk" in text or "mutually" in text or "mutually-exclusive" in text:
            return True
    return False


def _open_market(market: Dict[str, Any]) -> bool:
    if market.get("active") is False or market.get("closed") is True:
        return False
    status = market.get("status")
    if isinstance(status, str) and status and status not in _OPEN_STATUS:
        return False
    slug = market.get("slug")
    return isinstance(slug, str) and bool(slug.strip())


def _is_range(market: Dict[str, Any]) -> bool:
    return asset_price_type(market).strip().lower() in _RANGE_TYPES


def _nonsports_or_winners_only(markets: Sequence[Dict[str, Any]]) -> bool:
    labeled = [market_sports_type(market) for market in markets]
    labeled = [kind for kind in labeled if kind]
    if not labeled:
        return True
    return all(is_game_winner_type(kind) for kind in labeled)


def _leg_book(market: Dict[str, Any]) -> TopOfBook:
    book = book_from_bbo(market)
    if book is not None:
        return book
    return TopOfBook(best_bid=None, best_ask=None)


def _legs(markets: Sequence[Dict[str, Any]]) -> Tuple[OutcomeLeg, ...]:
    found: List[OutcomeLeg] = []
    seen = set()
    for market in markets:
        slug = str(market.get("slug") or "")
        if not slug or slug in seen:
            continue
        seen.add(slug)
        title = str(market.get("question") or market.get("title") or slug)
        found.append(OutcomeLeg(market_id=slug, title=title, book=_leg_book(market)))
    return tuple(found)


def _event_identity(event: Dict[str, Any]) -> str:
    for key in ("slug", "id", "title"):
        value = event.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return "event"


def _make(event: Dict[str, Any], legs: Tuple[OutcomeLeg, ...], reason: str) -> ExclusiveSet:
    identity = _event_identity(event)
    return ExclusiveSet(
        event_id="%s:%s" % (identity, reason),
        title=str(event.get("title") or identity),
        category=str(event.get("category") or "unknown"),
        reason=reason,
        legs=legs,
    )


def sets_for_event(event: Dict[str, Any]) -> List[ExclusiveSet]:
    """Exclusive groups inside one event. Independent ladders are left out.

    Game-winner markets in one event are one group. Price-range buckets are
    another. An explicit mutually-exclusive flag covers every open market
    when the event is not a mix of winners and other sports contracts.
    Above/below strikes and one-touch legs are independent and are skipped
    unless that flag says the whole event pays once.
    """
    if not isinstance(event, dict):
        return []
    if event.get("closed") is True or event.get("active") is False:
        return []
    markets = [
        market
        for market in (event.get("markets") or [])
        if isinstance(market, dict) and _open_market(market)
    ]
    if event_is_exclusive(event) and _nonsports_or_winners_only(markets):
        legs = _legs(markets)
        if len(legs) >= 2:
            return [_make(event, legs, "mutually_exclusive")]
        return []
    found: List[ExclusiveSet] = []
    winners = [market for market in markets if is_game_winner_type(market_sports_type(market))]
    ranges = [market for market in markets if _is_range(market)]
    if len(winners) >= 2:
        found.append(_make(event, _legs(winners), "game_winner"))
    if len(ranges) >= 2:
        found.append(_make(event, _legs(ranges), "price_range"))
    return found


def exclusive_sets(payload: Any) -> List[ExclusiveSet]:
    """Parse exclusive groups from an events list or a markets list. No network."""
    if not isinstance(payload, dict):
        return []
    found: List[ExclusiveSet] = []
    seen = set()
    events: List[Dict[str, Any]] = []
    if isinstance(payload.get("events"), list):
        for event in payload["events"]:
            if isinstance(event, dict):
                events.append(event)
    elif isinstance(payload.get("markets"), list):
        groups: Dict[str, Dict[str, Any]] = {}
        for market in payload["markets"]:
            if not isinstance(market, dict):
                continue
            parent = market.get("event") if isinstance(market.get("event"), dict) else {}
            key = str(
                parent.get("slug")
                or parent.get("id")
                or market.get("eventSlug")
                or market.get("eventId")
                or ""
            )
            if not key:
                continue
            bucket = groups.setdefault(key, {"event": dict(parent), "markets": []})
            bucket["markets"].append(market)
        for key, bucket in groups.items():
            event = bucket["event"]
            event.setdefault("slug", key)
            event["markets"] = bucket["markets"]
            events.append(event)
    for event in events:
        for item in sets_for_event(event):
            if item.event_id in seen:
                continue
            seen.add(item.event_id)
            found.append(item)
    return found


def with_books(item: ExclusiveSet, books: Dict[str, TopOfBook]) -> ExclusiveSet:
    """Overlay freshly read books. A slug with no book keeps the payload quote."""
    legs: List[OutcomeLeg] = []
    for leg in item.legs:
        book = books.get(leg.market_id)
        if book is None:
            legs.append(leg)
        else:
            legs.append(replace(leg, book=book))
    return replace(item, legs=tuple(legs))


def _quote_side(item: ExclusiveSet, kind: str, when: Optional[datetime]) -> Optional[ArbQuote]:
    if kind not in ("buy_all", "sell_all") or len(item.legs) < 2:
        return None
    touch = "ask" if kind == "buy_all" else "bid"
    prices: List[float] = []
    depths: List[float] = []
    for leg in item.legs:
        price = leg.book.best_ask if touch == "ask" else leg.book.best_bid
        if price is None or price <= 0.0 or price >= 1.0:
            return None
        depth = near_touch_shares(leg.book, touch, NEAR_TOUCH)
        if depth <= 0.0:
            return None
        prices.append(float(price))
        depths.append(depth)
    shares = min(depths)
    if shares <= 0.0:
        return None
    fees = 0.0
    rows: List[Dict[str, Any]] = []
    for leg, price, depth in zip(item.legs, prices, depths):
        fee = polymarket_us_taker_fee(shares, price, when=when)
        fees += fee
        rows.append(
            {
                "market_id": leg.market_id,
                "title": leg.title,
                "price": price,
                "depth_3c": depth,
                "fee": fee,
            }
        )
    price_sum = sum(prices)
    if kind == "buy_all":
        gross = shares * (1.0 - price_sum)
    else:
        gross = shares * (price_sum - 1.0)
    return ArbQuote(
        event_id=item.event_id,
        title=item.title,
        category=item.category,
        reason=item.reason,
        kind=kind,
        shares=shares,
        gross=gross,
        fees=fees,
        net=gross - fees,
        sum_prices=price_sum,
        legs=tuple(rows),
    )


def evaluate_set(
    item: ExclusiveSet,
    when: Optional[datetime] = None,
) -> List[ArbQuote]:
    """Buy-all and sell-all quotes, including ones that lose money after fees."""
    found: List[ArbQuote] = []
    for kind in ("buy_all", "sell_all"):
        quote = _quote_side(item, kind, when)
        if quote is not None:
            found.append(quote)
    return found


def positive_quotes(quotes: Sequence[ArbQuote]) -> List[ArbQuote]:
    """Quotes whose net is positive after fees."""
    return [quote for quote in quotes if quote.positive]


def opportunity_path(root: Path) -> Path:
    """``<root>/us_arb_scan/opportunities.jsonl``."""
    return root / OPPORTUNITY_DIR / OPPORTUNITY_FILE


def append_opportunities(path: Path, quotes: Sequence[ArbQuote], now: datetime) -> int:
    """Append positive quotes only. Returns how many lines were written."""
    chosen = positive_quotes(quotes)
    if not chosen:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = now.astimezone(timezone.utc).isoformat()
    with path.open("a", encoding="utf-8") as handle:
        for quote in chosen:
            handle.write(json.dumps(quote.to_dict(stamp), sort_keys=True))
            handle.write("\n")
    return len(chosen)


def format_quote(quote: ArbQuote) -> str:
    """One human line for the CLI."""
    return (
        "%s %s net=$%.4f gross=$%.4f fees=$%.4f shares=%.2f sum=%.4f (%s)"
        % (
            quote.kind,
            quote.title,
            quote.net,
            quote.gross,
            quote.fees,
            quote.shares,
            quote.sum_prices,
            quote.event_id,
        )
    )


def event_queries(now: datetime) -> List[Dict[str, Any]]:
    """Sports game winners, crypto, and weather. Read-only filters."""
    from velocity.feeds.polymarket_us import event_query_params, live_event_query_params

    return [
        event_query_params(now),
        live_event_query_params(now),
        {
            "active": "true",
            "closed": "false",
            "categories": "crypto",
            "limit": 40,
        },
        {
            "active": "true",
            "closed": "false",
            "categories": "weather",
            "limit": 20,
        },
    ]


async def scan_gateway(now: Optional[datetime] = None) -> List[ArbQuote]:
    """Read public books and return positive after-fee quotes. No orders."""
    from velocity.feeds.polymarket_us import PolymarketUSMarketFeed

    if now is None:
        now = datetime.now(timezone.utc)
    feed = PolymarketUSMarketFeed()
    try:
        pages = []
        for params in event_queries(now):
            pages.append(await feed.fetch_events(params))
        found: List[ExclusiveSet] = []
        seen = set()
        for page in pages:
            for item in exclusive_sets(page or {}):
                if item.event_id in seen:
                    continue
                seen.add(item.event_id)
                found.append(item)
        slugs: List[str] = []
        for item in found:
            for leg in item.legs:
                if leg.market_id not in slugs:
                    slugs.append(leg.market_id)
        books = await feed.read_books(slugs[:40])
        quotes: List[ArbQuote] = []
        for item in found:
            quotes.extend(evaluate_set(with_books(item, books), now))
        return positive_quotes(quotes)
    finally:
        await feed.close()


def format_scan(quotes: Sequence[ArbQuote], logged: int) -> str:
    """CLI summary. Zero lines still say that nothing cleared fees."""
    if not quotes:
        return "No positive after-fee arb. Logged 0."
    lines = [format_quote(quote) for quote in quotes]
    lines.append("Positive after fees: %d. Logged %d." % (len(quotes), logged))
    return "\n".join(lines)
