"""Shadow-only Polymarket US liquidity logger.

Polls the public gateway for in-play sports game-winners and appends a
JSONL snapshot of the book, cumulative volume, and observed prices. The
change in ``shares_traded`` between two snapshots is the traded size for
that gap. A second file records what the college-football underdog rule
would have done. Nothing here places an order, funds a wallet, or changes
a position or loss limit.

Verified on the public gateway (no credentials):

* ``/v1/markets/{slug}/book`` has the price ladder and ``stats.sharesTraded``,
  ``stats.notionalTraded``, and ``stats.openInterest``.
* ``/v1/markets/{slug}/bbo`` has the touch, ``sharesTraded``, ``openInterest``,
  ``bidShares``, ``askShares``, ``bidDepth``, and ``askDepth``. On the books
  checked, ``bidDepth`` / ``askDepth`` matched the ladder's level counts, and
  ``bidShares`` / ``askShares`` were rounded totals that did not match the
  ladder sum. The bbo payload has no dollar volume and no ladder.
* ``/v1/price-history`` returns ``timestamp``, ``longPrice``, and ``shortPrice``
  only. No size and no depth.
* ``/v1/markets/{slug}/trades`` and ``/v1/trades`` returned 404. This logger
  does not call them. Interval volume is the difference in cumulative shares.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from velocity.feeds.polymarket_us import (
    asset_price_type,
    is_game_winner_type,
    market_sports_type,
)

LIQUIDITY_DIR = "liquidity"
SNAPSHOT_FILE = "snapshots.jsonl"
SHADOW_FILE = "shadow.jsonl"
VENUE = "polymarket_us"
MODE = "shadow"

DEFAULT_INTERVAL = 20.0
MIN_INTERVAL = 10.0
MAX_INTERVAL = 30.0
PAGE_LIMIT = 50
MAX_PAGES = 8
MAX_MARKETS = 80
LADDER_CAP = 40
NEAR_TOUCH = 0.03
READ_CHUNK = 4
# Extra attempts after a public read comes back empty. The gateway rate-limits
# a burst of book requests; the pause is between attempts, not between markets.
READ_RETRY_DELAYS = (0.4, 0.8)

# Candidate from the college-football paper sweep: any time left, buy at or
# below 40%, sell after a 5 cent rise within 5 minutes. Stake is a label so
# a later study can scale shares. It is not a wallet and it is not sent.
RULE_ID = "any/0.40/0.05/5m"
ENTRY_MAX = 0.40
ENTRY_MIN = 0.02
BOUNCE = 0.05
HOLD_SECONDS = 300.0
SHADOW_STAKE_DOLLARS = 10.0

_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")
_YEAR = re.compile(r"-(19|20)\d{2}(-\d{2})?$")
_OPEN = {"MARKET_STATUS_OPEN", "MARKET_STATE_OPEN", "OPEN"}
_PREGAME = {"", "NS", "PRE", "SCHEDULED", "POSTPONED", "DELAYED"}
_FINAL = {"POST", "FINAL", "FT", "FINAL/OT", "ENDED"}
_CFB = {"cfb", "ncaaf", "ncaafb", "college-football", "fbs", "fcs"}
_CLOCK_KEYS = ("clock", "displayClock", "gameClock", "timeRemaining", "timeLeft")


def refuse_live(mode: str) -> None:
    """Refuse anything except shadow. No orders, no funding, no limit changes."""
    if str(mode).strip().lower() != MODE:
        raise ValueError(
            "liquidity logger is shadow-only. It cannot place orders, "
            "fund a wallet, or change position or loss limits."
        )


def check_interval(seconds: float) -> float:
    """Accept a poll gap of 10 to 30 seconds."""
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        raise ValueError("poll interval must be between 10 and 30 seconds")
    if value < MIN_INTERVAL or value > MAX_INTERVAL:
        raise ValueError("poll interval must be between 10 and 30 seconds")
    return value


def snapshot_path(root: Path) -> Path:
    """``<root>/liquidity/snapshots.jsonl``. Not a wallet."""
    return Path(root) / LIQUIDITY_DIR / SNAPSHOT_FILE


def shadow_signal_path(root: Path) -> Path:
    """``<root>/liquidity/shadow.jsonl``. Signals only. Not a wallet."""
    return Path(root) / LIQUIDITY_DIR / SHADOW_FILE


def liquidity_event_params(offset: int = 0) -> Dict[str, Any]:
    """In-play sports events. The game-winner filter is applied locally.

    The gateway's ``sportsMarketTypes`` list drops leagues whose winner
    label is not in that list (tennis, cricket, esports). College football
    and those other sports are kept or dropped after the page comes back.
    ``eventDate`` is not sent: that filter has returned settled games.
    """
    params: Dict[str, Any] = {
        "active": "true",
        "closed": "false",
        "ended": "false",
        "categories": "sports",
        "live": "true",
        "orderBy": "startTime",
        "orderDirection": "asc",
        "limit": PAGE_LIMIT,
    }
    if offset:
        params["offset"] = offset
    return params


def _money(value: Any) -> Optional[float]:
    if isinstance(value, dict):
        value = value.get("value")
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, 4)


def _token(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip().lower().replace("_", "-")
    text = re.sub(r"\s+", "-", text)
    return text


def _series_league(series: str) -> str:
    return _YEAR.sub("", _token(series))


def _slug_league(slug: str) -> str:
    parts = _token(slug).split("-")
    if parts and parts[0] == "aec":
        parts = parts[1:]
    return parts[0] if parts else ""


def _outcomes(market: Dict[str, Any]) -> List[str]:
    raw = market.get("outcomes")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if item is not None and str(item).strip()]


def _side_names(market: Dict[str, Any]) -> Tuple[str, str, str]:
    """Long name, short name, and the team league when the payload has one."""
    long_name = ""
    short_name = ""
    league = ""
    sides = market.get("marketSides")
    if isinstance(sides, list):
        for side in sides:
            if not isinstance(side, dict):
                continue
            team = side.get("team") if isinstance(side.get("team"), dict) else {}
            name = side.get("description") or team.get("name") or team.get("safeName") or ""
            team_league = _token(team.get("league"))
            if side.get("long") is True or side.get("long") == "true":
                long_name = str(name)
                if team_league:
                    league = team_league
            elif side.get("long") is False or side.get("long") == "false":
                short_name = str(name)
                if team_league and not league:
                    league = team_league
    names = _outcomes(market)
    if not long_name and names:
        long_name = names[0]
    if not short_name and len(names) > 1:
        short_name = names[1]
    return long_name, short_name, league


def _clock(event: Dict[str, Any]) -> Optional[str]:
    for key in _CLOCK_KEYS:
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    return None


def _event_in_play(event: Dict[str, Any]) -> bool:
    if event.get("closed") is True or event.get("active") is False:
        return False
    if event.get("ended") is True:
        return False
    period = str(event.get("period") or "").strip().upper()
    if event.get("live") is True:
        if period in _FINAL:
            return False
        return True
    if not period or period in _PREGAME or period in _FINAL:
        return False
    return True


def _winner_market(market: Dict[str, Any]) -> bool:
    if asset_price_type(market):
        return False
    if market.get("active") is False or market.get("closed") is True:
        return False
    if market.get("hidden") is True or market.get("archived") is True:
        return False
    status = market.get("status")
    if isinstance(status, str) and status and status not in _OPEN:
        return False
    primary = market_sports_type(market)
    if primary:
        return is_game_winner_type(primary)
    for key in ("sportsMarketTypeV2", "marketType"):
        value = market.get(key)
        if isinstance(value, str) and is_game_winner_type(value):
            return True
    return False


def _college_football(league: str, slug: str, series: str) -> bool:
    if league in _CFB or league.startswith("cfb") or league.startswith("ncaaf"):
        return True
    text = slug.lower()
    if text.startswith("aec-cfb-") or text.startswith("cfb-"):
        return True
    series_text = series.lower()
    return series_text.startswith("cfb") or series_text.startswith("ncaaf")


def _sport(league: str, market_type: str) -> str:
    kind = market_type.lower()
    if kind.startswith(("ebasketball", "efootball", "esoccer", "ehockey", "ebaseball")):
        return "esports"
    if league.startswith(("ebb", "ebf", "efoot", "esoccer")):
        return "esports"
    if "table_tennis" in kind or "table-tennis" in kind or league.startswith("setka"):
        return "table-tennis"
    if league in _CFB or league in {"nfl", "cfl", "xfl", "ufl"} or (
        "football" in kind and not kind.startswith("e")
    ):
        return "football"
    if (
        league in {"nba", "wnba", "cbb", "ncaab", "wcbb", "ncaaw"}
        or league.startswith(("nba", "cbb", "wcbb", "ncaab"))
        or "basketball" in kind
    ):
        return "basketball"
    if "tennis" in kind or league.startswith(("atp", "wta", "itf", "utr")):
        return "tennis"
    if "cricket" in kind or league.startswith(("t20", "odi", "cricket", "plunket")):
        return "cricket"
    if "hockey" in kind or league in {"nhl", "ahl"}:
        return "hockey"
    if "baseball" in kind or league in {"mlb"}:
        return "baseball"
    if "soccer" in kind or league in {
        "epl",
        "mls",
        "ucl",
        "laliga",
        "seriea",
        "bundesliga",
        "ligamx",
    }:
        return "soccer"
    if league.startswith("ufc") or "ufc" in kind or kind.endswith("_fight_winner") or "mma" in kind:
        return "mma"
    return "other"


def _game_state(event: Dict[str, Any]) -> Dict[str, Any]:
    score = event.get("score")
    period = event.get("period")
    return {
        "live": bool(event.get("live")),
        "score": str(score) if score not in (None, "") else None,
        "period": str(period) if period not in (None, "") else None,
        "clock": _clock(event),
        "live_start": event.get("liveStartTime") or event.get("startTime"),
        "live_end": event.get("liveEndTime"),
        "source": "polymarket_us_event",
    }


@dataclass(frozen=True)
class LiveMarket:
    """One in-play game-winner the logger will read. No book yet."""

    symbol: str
    title: str
    league: str
    sport: str
    college_football: bool
    market_type: str
    long_outcome: str
    short_outcome: str
    series: str
    team_league: str
    game_state: Dict[str, Any]


def _live_market(event: Dict[str, Any], market: Dict[str, Any]) -> Optional[LiveMarket]:
    if not _winner_market(market):
        return None
    slug = market.get("slug")
    if not isinstance(slug, str) or not _SLUG.match(slug) or "/" in slug or ".." in slug:
        return None
    long_name, short_name, team_league = _side_names(market)
    series = ""
    raw_series = event.get("seriesSlug") or market.get("seriesSlug") or ""
    if isinstance(raw_series, str):
        series = raw_series.strip()
    # Series slugs (``cfb-2026``, ``itf-womens-2026``, ``ebb``) are the
    # readable league. Team records use a shorter code (``itfwo``).
    league = _series_league(series) or _slug_league(slug) or team_league or "unknown"
    market_type = market_sports_type(market) or str(market.get("marketType") or "")
    title = str(event.get("title") or market.get("question") or market.get("title") or slug)
    return LiveMarket(
        symbol=slug,
        title=title,
        league=league,
        sport=_sport(league, market_type),
        college_football=_college_football(league, slug, series),
        market_type=market_type,
        long_outcome=long_name,
        short_outcome=short_name,
        series=series,
        team_league=team_league,
        game_state=_game_state(event),
    )


def in_play_markets(payload: Any) -> List[LiveMarket]:
    """Game-winners that are in play. Props, spreads, and pregame events drop."""
    if isinstance(payload, dict) and isinstance(payload.get("events"), list):
        events = payload["events"]
    elif isinstance(payload, list):
        events = payload
    else:
        return []
    found: List[LiveMarket] = []
    seen = set()
    for event in events:
        if not isinstance(event, dict) or not _event_in_play(event):
            continue
        for market in event.get("markets") or []:
            if not isinstance(market, dict):
                continue
            item = _live_market(event, market)
            if item is None or item.symbol in seen:
                continue
            seen.add(item.symbol)
            found.append(item)
    found.sort(key=lambda item: (not item.college_football, item.sport, item.league, item.symbol))
    return found


def _market_data(payload: Any) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    nested = payload.get("marketData")
    if isinstance(nested, dict):
        return nested
    return payload


def _levels(raw: Any) -> List[Tuple[float, float]]:
    found: List[Tuple[float, float]] = []
    if not isinstance(raw, list):
        return found
    for level in raw:
        if not isinstance(level, dict):
            continue
        price = _money(level.get("px") if "px" in level else level.get("price"))
        qty = _money(level.get("qty") if "qty" in level else level.get("size"))
        if price is None or price <= 0.0 or qty is None or qty <= 0.0:
            continue
        found.append((price, qty))
    return found


def _ladder(levels: Sequence[Tuple[float, float]], high_first: bool) -> Tuple[List[Tuple[float, float]], Dict[str, Any]]:
    ordered = sorted(levels, key=lambda item: item[0], reverse=high_first)
    shares = sum(qty for _price, qty in ordered)
    dollars = sum(price * qty for price, qty in ordered)
    view = {
        "levels": [[price, qty] for price, qty in ordered[:LADDER_CAP]],
        "level_count": len(ordered),
        "shares": round(shares, 4),
        "dollars": round(dollars, 4),
        "truncated": len(ordered) > LADDER_CAP,
    }
    return ordered, view


def _near_touch(ordered: Sequence[Tuple[float, float]], best: Optional[float], side: str) -> Tuple[Optional[float], Optional[float]]:
    if best is None or not ordered:
        return None, None
    if side == "bid":
        chosen = [(price, qty) for price, qty in ordered if price >= best - NEAR_TOUCH]
    else:
        chosen = [(price, qty) for price, qty in ordered if price <= best + NEAR_TOUCH]
    shares = sum(qty for _price, qty in chosen)
    dollars = sum(price * qty for price, qty in chosen)
    return round(shares, 4), round(dollars, 4)


def _book_side(data: Dict[str, Any], key: str, alt: str, high_first: bool) -> Tuple[Optional[List[Tuple[float, float]]], Optional[Dict[str, Any]]]:
    if key not in data and alt not in data:
        return None, None
    raw = data.get(key) if key in data else data.get(alt)
    ordered, view = _ladder(_levels(raw), high_first)
    return ordered, view


def _sample_prices(node: Any) -> Tuple[Optional[float], Optional[float]]:
    if not isinstance(node, dict):
        return None, None
    sample = node.get("lastPriceSample")
    if not isinstance(sample, dict):
        return None, None
    long_px = _money(sample.get("longPx") if "longPx" in sample else sample.get("longPrice"))
    short_px = _money(sample.get("shortPx") if "shortPx" in sample else sample.get("shortPrice"))
    return long_px, short_px


def _history_prices(payload: Any) -> Tuple[Optional[float], Optional[float]]:
    if not isinstance(payload, dict):
        return None, None
    history = payload.get("history")
    if not isinstance(history, list):
        return None, None
    long_px = None
    short_px = None
    for item in history:
        if not isinstance(item, dict):
            continue
        if "longPrice" in item or "longPx" in item:
            price = _money(item.get("longPrice") if "longPrice" in item else item.get("longPx"))
            if price is not None:
                long_px = price
        if "shortPrice" in item or "shortPx" in item:
            price = _money(item.get("shortPrice") if "shortPrice" in item else item.get("shortPx"))
            if price is not None:
                short_px = price
    return long_px, short_px


def _pick_price(options: Sequence[Tuple[str, Optional[float]]]) -> Tuple[Optional[float], str]:
    for source, price in options:
        if price is not None and price > 0.0:
            return price, source
    return None, ""


def _read_label(payload: Any, requested: bool) -> str:
    if not requested:
        return "skipped"
    return "ok" if isinstance(payload, dict) else "missing"


def build_snapshot(
    market: LiveMarket,
    bbo: Any,
    book: Any,
    history: Any,
    now: datetime,
    prior: Optional[Dict[str, Any]],
    history_requested: bool,
) -> Optional[Dict[str, Any]]:
    """One timestamped liquidity row. ``None`` when both reads failed."""
    if not isinstance(bbo, dict) and not isinstance(book, dict):
        return None
    bbo_data = _market_data(bbo)
    book_data = _market_data(book)
    stats = book_data.get("stats") if isinstance(book_data.get("stats"), dict) else {}

    bids, bid_view = _book_side(book_data, "bids", "bid", True)
    asks, ask_view = _book_side(book_data, "offers", "asks", False)
    best_bid = bids[0][0] if bids else _money(bbo_data.get("bestBid") or bbo_data.get("bestBidQuote"))
    best_ask = asks[0][0] if asks else _money(bbo_data.get("bestAsk") or bbo_data.get("bestAskQuote"))
    bid_size = bids[0][1] if bids else None
    ask_size = asks[0][1] if asks else None
    bid_3c, bid_3c_dollars = _near_touch(bids or [], best_bid, "bid")
    ask_3c, ask_3c_dollars = _near_touch(asks or [], best_ask, "ask")

    book_shares = _money(stats.get("sharesTraded"))
    bbo_shares = _money(bbo_data.get("sharesTraded"))
    if book_shares is not None:
        shares: Optional[float] = book_shares
        source = "book"
    elif bbo_shares is not None:
        shares = bbo_shares
        source = "bbo"
    else:
        shares = None
        source = ""
    dollars = _money(stats.get("notionalTraded"))
    oi_book = _money(stats.get("openInterest"))
    oi_bbo = _money(bbo_data.get("openInterest"))
    open_interest = oi_book if oi_book is not None else oi_bbo

    bbo_long, bbo_short = _sample_prices(bbo_data)
    book_long, book_short = _sample_prices(stats if stats else book_data)
    hist_long, hist_short = _history_prices(history)
    long_price, long_source = _pick_price(
        (
            ("bbo_last_sample", bbo_long),
            ("book_last_sample", book_long),
            ("bbo_quote", _money(bbo_data.get("longQuote"))),
            ("price_history", hist_long),
        )
    )
    short_price, short_source = _pick_price(
        (
            ("bbo_last_sample", bbo_short),
            ("book_last_sample", book_short),
            ("bbo_quote", _money(bbo_data.get("shortQuote"))),
            ("price_history", hist_short),
        )
    )

    previous = prior or {}
    same_source = bool(source) and previous.get("source") == source and shares is not None
    prior_shares = previous.get("shares") if same_source else None
    delta = None
    if same_source and prior_shares is not None:
        delta = round(float(shares) - float(prior_shares), 4)

    missing = [
        name
        for name, value in (
            ("best_bid", best_bid),
            ("best_ask", best_ask),
            ("bid_size", bid_size),
            ("ask_size", ask_size),
            ("shares_traded", shares),
            ("dollars_traded", dollars),
            ("open_interest", open_interest),
            ("long_price", long_price),
            ("short_price", short_price),
        )
        if value is None
    ]
    if bid_view is None and ask_view is None:
        missing.append("book_depth")

    stamp = now.astimezone(timezone.utc)
    return {
        "ts": stamp.isoformat(),
        "ts_unix": stamp.timestamp(),
        "mode": MODE,
        "orders": False,
        "venue": VENUE,
        "symbol": market.symbol,
        "slug": market.symbol,
        "title": market.title,
        "sport": market.sport,
        "league": market.league,
        "team_league": market.team_league,
        "series": market.series,
        "college_football": market.college_football,
        "market_type": market.market_type,
        "long_outcome": market.long_outcome,
        "short_outcome": market.short_outcome,
        "game_state": market.game_state,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "bid_size": bid_size,
        "ask_size": ask_size,
        "bbo_best_bid": _money(bbo_data.get("bestBid") or bbo_data.get("bestBidQuote")),
        "bbo_best_ask": _money(bbo_data.get("bestAsk") or bbo_data.get("bestAskQuote")),
        "book_depth": {
            "bids": bid_view,
            "asks": ask_view,
            "bid_shares_3c": bid_3c,
            "ask_shares_3c": ask_3c,
            "bid_dollars_3c": bid_3c_dollars,
            "ask_dollars_3c": ask_3c_dollars,
            "bbo_bid_depth": _money(bbo_data.get("bidDepth")),
            "bbo_ask_depth": _money(bbo_data.get("askDepth")),
            "bbo_bid_shares": _money(bbo_data.get("bidShares")),
            "bbo_ask_shares": _money(bbo_data.get("askShares")),
        },
        "shares_traded": shares,
        "shares_traded_source": source,
        "shares_traded_book": book_shares,
        "shares_traded_bbo": bbo_shares,
        "prior_shares_traded": prior_shares,
        "prior_ts": previous.get("ts") if same_source else None,
        "shares_traded_delta": delta,
        "dollars_traded": dollars,
        "open_interest": open_interest,
        "open_interest_book": oi_book,
        "open_interest_bbo": oi_bbo,
        "last_trade_px": _money(bbo_data.get("lastTradePx") or stats.get("lastTradePx")),
        "last_trade_qty": _money(stats.get("lastTradeQty")),
        "current_px": _money(bbo_data.get("currentPx") or stats.get("currentPx")),
        "long_price": long_price,
        "short_price": short_price,
        "long_price_source": long_source,
        "short_price_source": short_source,
        "reads": {
            "bbo": _read_label(bbo, True),
            "book": _read_label(book, True),
            "price_history": _read_label(history, history_requested),
            "trades": "not_available",
        },
        "missing": missing,
    }


def remember_shares(prior: Dict[str, Dict[str, Any]], row: Dict[str, Any]) -> None:
    """Keep the last cumulative shares so the next poll can difference them."""
    shares = row.get("shares_traded")
    source = row.get("shares_traded_source")
    symbol = row.get("symbol")
    if not symbol or shares is None or not source:
        return
    prior[str(symbol)] = {"shares": shares, "source": source, "ts": row.get("ts")}


class ShadowTracker:
    """In-memory underdog rule. One shadow trade per market. No orders."""

    def __init__(self) -> None:
        self.last: Dict[Tuple[str, str], float] = {}
        self.open: Dict[str, Dict[str, Any]] = {}
        self.done: set = set()

    def seed_price(self, symbol: str, side: str, price: Optional[float]) -> None:
        if price is not None and price > 0.0:
            self.last[(symbol, side)] = price

    def seed_snapshot(self, row: Dict[str, Any]) -> None:
        symbol = str(row.get("symbol") or "")
        if not symbol:
            return
        self.seed_price(symbol, "long", _money(row.get("long_price")))
        self.seed_price(symbol, "short", _money(row.get("short_price")))

    def replay(self, row: Dict[str, Any]) -> None:
        symbol = str(row.get("symbol") or "")
        kind = row.get("kind")
        if not symbol:
            return
        if kind == "shadow_buy":
            self.done.discard(symbol)
            self.open[symbol] = {
                "side": row.get("side"),
                "price": row.get("entry_price"),
                "ts": row.get("entry_ts_unix"),
                "ts_iso": row.get("entry_ts"),
            }
        elif kind in ("shadow_sell", "shadow_expire"):
            self.open.pop(symbol, None)
            self.done.add(symbol)

    def observe(self, row: Dict[str, Any]) -> List[Dict[str, Any]]:
        symbol = str(row.get("symbol") or "")
        if not symbol:
            return []
        now_ts = row.get("ts_unix")
        signals: List[Dict[str, Any]] = []
        if (
            symbol in self.open
            and isinstance(now_ts, (int, float))
            and isinstance(self.open[symbol].get("ts"), (int, float))
        ):
            entry = self.open[symbol]
            side = str(entry.get("side") or "")
            price = _money(row.get("%s_price" % side))
            elapsed = float(now_ts) - float(entry.get("ts") or now_ts)
            risen = price is not None and price >= float(entry.get("price") or 0.0) + BOUNCE
            if elapsed <= HOLD_SECONDS and risen:
                signals.append(_signal("shadow_sell", "would_sell", row, side, price, entry, elapsed))
                self.open.pop(symbol, None)
                self.done.add(symbol)
            elif elapsed > HOLD_SECONDS:
                signals.append(_signal("shadow_expire", "would_hold", row, side, price, entry, elapsed))
                self.open.pop(symbol, None)
                self.done.add(symbol)
        if symbol not in self.done and symbol not in self.open:
            crossed: List[Tuple[float, str, float]] = []
            for side in ("long", "short"):
                price = _money(row.get("%s_price" % side))
                previous = self.last.get((symbol, side))
                if (
                    price is not None
                    and previous is not None
                    and previous > ENTRY_MAX
                    and ENTRY_MIN < price <= ENTRY_MAX
                ):
                    crossed.append((price, side, previous))
            if crossed:
                crossed.sort()
                price, side, previous = crossed[0]
                entry = {
                    "side": side,
                    "price": price,
                    "ts": now_ts,
                    "ts_iso": row.get("ts"),
                    "prior_price": previous,
                }
                self.open[symbol] = entry
                signals.append(
                    _signal("shadow_buy", "would_buy", row, side, price, entry, 0.0, previous)
                )
        for side in ("long", "short"):
            price = _money(row.get("%s_price" % side))
            if price is not None:
                self.last[(symbol, side)] = price
        return signals


def _outcome_name(row: Dict[str, Any], side: str) -> str:
    if side == "long":
        return str(row.get("long_outcome") or "")
    return str(row.get("short_outcome") or "")


def _signal(
    kind: str,
    action: str,
    row: Dict[str, Any],
    side: str,
    price: Optional[float],
    entry: Dict[str, Any],
    elapsed: float,
    prior_price: Optional[float] = None,
) -> Dict[str, Any]:
    entry_price = _money(entry.get("price"))
    shares = None
    if entry_price is not None and entry_price > 0.0:
        shares = round(SHADOW_STAKE_DOLLARS / entry_price, 4)
    return {
        "ts": row.get("ts"),
        "ts_unix": row.get("ts_unix"),
        "mode": MODE,
        "orders": False,
        "filled": False,
        "venue": VENUE,
        "kind": kind,
        "action": action,
        "rule": RULE_ID,
        "symbol": row.get("symbol"),
        "slug": row.get("slug"),
        "sport": row.get("sport"),
        "league": row.get("league"),
        "college_football": row.get("college_football"),
        "side": side,
        "outcome": _outcome_name(row, side),
        "trigger_price": price,
        "prior_price": prior_price,
        "entry_price": entry_price,
        "entry_ts": entry.get("ts_iso") or row.get("ts"),
        "entry_ts_unix": entry.get("ts"),
        "seconds_since_entry": round(elapsed, 3),
        "stake_dollars": SHADOW_STAKE_DOLLARS,
        "hypothetical_shares": shares,
        "price_basis": "observed_side_price",
        "game_state": row.get("game_state"),
        "liquidity": row,
    }


def _iter_jsonl(path: Path) -> Iterable[Dict[str, Any]]:
    if not path.is_file():
        return
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            try:
                row = json.loads(text)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def load_prior(path: Path) -> Dict[str, Dict[str, Any]]:
    """Last cumulative shares per symbol. The first poll after a restart can difference."""
    prior: Dict[str, Dict[str, Any]] = {}
    for row in _iter_jsonl(path):
        remember_shares(prior, row)
    return prior


def load_tracker(snapshot_file: Path, signal_file: Path) -> ShadowTracker:
    """Rebuild the shadow book from the logs so a restart does not double-enter."""
    tracker = ShadowTracker()
    for row in _iter_jsonl(signal_file):
        tracker.replay(row)
    last: Dict[str, Dict[str, Any]] = {}
    for row in _iter_jsonl(snapshot_file):
        symbol = row.get("symbol")
        if symbol:
            last[str(symbol)] = row
    for row in last.values():
        tracker.seed_snapshot(row)
    return tracker


def append_jsonl(path: Path, rows: Sequence[Dict[str, Any]]) -> int:
    """Append JSON lines. Creates the directory. Does not touch wallets or limits."""
    if not rows:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
            handle.write("\n")
        handle.flush()
    return len(rows)


def format_cycle(
    snapshots: Sequence[Dict[str, Any]],
    signals: Sequence[Dict[str, Any]],
    unread: int,
    root: Path,
) -> str:
    college = sum(1 for row in snapshots if row.get("college_football"))
    return "\n".join(
        (
            "shadow liquidity: %d snapshots (%d college football), %d signals, %d unread"
            % (len(snapshots), college, len(signals), unread),
            "snapshots: %s" % snapshot_path(root),
            "signals: %s" % shadow_signal_path(root),
        )
    )


def _needs_history(bbo: Any, book: Any) -> bool:
    bbo_data = _market_data(bbo)
    book_data = _market_data(book)
    stats = book_data.get("stats") if isinstance(book_data.get("stats"), dict) else {}
    long_px, short_px = _sample_prices(bbo_data)
    if long_px is None or short_px is None:
        other_long, other_short = _sample_prices(stats if stats else book_data)
        long_px = long_px if long_px is not None else other_long
        short_px = short_px if short_px is not None else other_short
    if long_px is None:
        long_px = _money(bbo_data.get("longQuote"))
    if short_px is None:
        short_px = _money(bbo_data.get("shortQuote"))
    return long_px is None or short_px is None


class LiquidityLogger:
    """Read-only runner. Construction refuses any mode other than shadow."""

    def __init__(self, root: Path, interval: float = DEFAULT_INTERVAL, paper_only: bool = True) -> None:
        if paper_only is not True:
            refuse_live("live")
        refuse_live(MODE)
        self.interval = check_interval(interval)
        self.root = Path(root)
        self.snapshots = snapshot_path(self.root)
        self.signals = shadow_signal_path(self.root)


async def _read_path(feed: Any, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
    """One public GET, retried when the gateway returns nothing."""
    payload = await feed.read_public(path, params=params)
    if isinstance(payload, dict):
        return payload
    for delay in READ_RETRY_DELAYS:
        await asyncio.sleep(delay)
        payload = await feed.read_public(path, params=params)
        if isinstance(payload, dict):
            return payload
    return payload


async def _read_markets(feed: Any, markets: Sequence[LiveMarket]) -> List[Tuple[LiveMarket, Any, Any, Any, bool]]:
    async def _one(market: LiveMarket) -> Tuple[LiveMarket, Any, Any, Any, bool]:
        bbo_path = "/v1/markets/%s/bbo" % market.symbol
        book_path = "/v1/markets/%s/book" % market.symbol
        bbo, book = await asyncio.gather(
            _read_path(feed, bbo_path),
            _read_path(feed, book_path),
        )
        history = None
        requested = _needs_history(bbo, book)
        if requested:
            history = await _read_path(
                feed,
                "/v1/price-history",
                params={
                    "symbol": market.symbol,
                    "fixedInterval": "INTERVAL_1H",
                    "fidelity": 1,
                },
            )
        return market, bbo, book, history, requested

    if not markets:
        return []
    found: List[Tuple[LiveMarket, Any, Any, Any, bool]] = []
    for index in range(0, len(markets), READ_CHUNK):
        chunk = markets[index : index + READ_CHUNK]
        found.extend(await asyncio.gather(*[_one(market) for market in chunk]))
    return found


async def list_live_events(feed: Any) -> List[Dict[str, Any]]:
    """Pages of in-play sports events. Stops on a short page or a repeated page."""
    events: List[Dict[str, Any]] = []
    seen = set()
    for page in range(MAX_PAGES):
        payload = await feed.fetch_events(liquidity_event_params(page * PAGE_LIMIT))
        batch = payload.get("events") if isinstance(payload, dict) else None
        if not isinstance(batch, list) or not batch:
            break
        fresh = 0
        for event in batch:
            if not isinstance(event, dict):
                continue
            identity = event.get("id") or event.get("slug") or event.get("title")
            key = str(identity) if identity else ""
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            events.append(event)
            fresh += 1
        if len(batch) < PAGE_LIMIT or fresh == 0:
            break
    return events


async def run_shadow_once(
    root: Path,
    now: Optional[datetime] = None,
    feed: Any = None,
    prior: Optional[Dict[str, Dict[str, Any]]] = None,
    tracker: Optional[ShadowTracker] = None,
) -> str:
    """One shadow poll. Writes JSONL only. Places no orders."""
    refuse_live(MODE)
    if now is None:
        now = datetime.now(timezone.utc)
    root = Path(root)
    created = feed is None
    if created:
        from velocity.feeds.polymarket_us import PolymarketUSMarketFeed

        feed = PolymarketUSMarketFeed()
    if prior is None:
        prior = load_prior(snapshot_path(root))
    if tracker is None:
        tracker = load_tracker(snapshot_path(root), shadow_signal_path(root))
    try:
        events = await list_live_events(feed)
        markets = in_play_markets(events)[:MAX_MARKETS]
        reads = await _read_markets(feed, markets)
        snapshots: List[Dict[str, Any]] = []
        unread = 0
        for market, bbo, book, history, requested in reads:
            row = build_snapshot(market, bbo, book, history, now, prior.get(market.symbol), requested)
            if row is None:
                unread += 1
                continue
            snapshots.append(row)
            remember_shares(prior, row)
        signals: List[Dict[str, Any]] = []
        for row in snapshots:
            signals.extend(tracker.observe(row))
        append_jsonl(snapshot_path(root), snapshots)
        append_jsonl(shadow_signal_path(root), signals)
        return format_cycle(snapshots, signals, unread, root)
    finally:
        if created:
            await feed.close()


async def run_shadow_loop(root: Path, interval: float = DEFAULT_INTERVAL, feed: Any = None) -> None:
    """Poll until cancelled. Shadow only."""
    refuse_live(MODE)
    gap = check_interval(interval)
    root = Path(root)
    prior = load_prior(snapshot_path(root))
    tracker = load_tracker(snapshot_path(root), shadow_signal_path(root))
    created = feed is None
    if created:
        from velocity.feeds.polymarket_us import PolymarketUSMarketFeed

        feed = PolymarketUSMarketFeed()
    try:
        while True:
            started = time.monotonic()
            print(await run_shadow_once(root, feed=feed, prior=prior, tracker=tracker))
            print()
            remaining = gap - (time.monotonic() - started)
            if remaining > 0.0:
                await asyncio.sleep(remaining)
    finally:
        if created:
            await feed.close()
