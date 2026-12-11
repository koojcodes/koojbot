"""Paper shadow logger and passive limits for Polymarket US BTC 15-minute markets.

Each scan records the window open, the public spot, the lead in basis
points, and the live Yes book (best bid, best ask, and the 3-cent ladder).
When the lead is large enough and at least five minutes remain, a buy
rests 1 cent inside a fair estimate, at most 10 percent of the visible
3-cent ask depth, for 20 to 30 seconds. The order is maker-only. It is
not crossed, it is not stopped out, and it is not sold into the book near
expiry. At the window close the paper position settles at $1 or $0 from
the spot versus the open. A flat print pays Up.

This module does not import a live broker, does not read ``live_mode.json``,
and does not send an order. Paper settlement uses the latest public spot
against ``priceToBeat`` when the gateway has stamped it, otherwise against
the first spot observed in the opening seconds of the window. It is not
the official 60-second BRTI average.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from velocity.feeds.btc_spot import SpotQuote
from velocity.feeds.polymarket_us import (
    Btc15mMarket,
    active_btc15m,
)
from velocity.models import BookLevel, TopOfBook
from velocity.paper_broker.broker import PaperBroker, Position
from velocity.paper_broker.impact import near_touch_dollars, near_touch_shares
from velocity.paper_broker.limits import RestingOrder, limit_is_passive
from velocity.profiles import ProfileSpec

VENUE = "polymarket_us"
SESSION_FILE = "session.json"
SHADOW_FILE = "shadow.jsonl"
OPEN_GRACE_SECONDS = 20.0
WINDOW_SECONDS = 15.0 * 60.0
WINDOW_SIGMA_BPS = 25.0
DOWN_SUFFIX = "#down"


def lead_bps(spot: float, open_px: float) -> Optional[float]:
    """Spot lead versus the window open, in basis points."""
    if spot <= 0.0 or open_px <= 0.0:
        return None
    return (spot - open_px) / open_px * 10000.0


def fair_up_probability(
    lead: float,
    seconds_remaining: float,
    window_seconds: float = WINDOW_SECONDS,
    sigma_bps: float = WINDOW_SIGMA_BPS,
) -> float:
    """Chance the close finishes at or above the open.

    The remaining move is modeled as a normal with volatility
    ``sigma_bps`` over a full window, scaled by the square root of the
    time left. Zero lead is 0.5. A non-positive remainder settles on the
    sign of the lead, and a flat print is Up.
    """
    if window_seconds <= 0.0 or sigma_bps <= 0.0:
        raise ValueError("window and sigma must be positive")
    if seconds_remaining <= 0.0:
        if lead >= 0.0:
            return 1.0
        return 0.0
    sigma = sigma_bps * math.sqrt(seconds_remaining / window_seconds)
    if sigma <= 1e-12:
        return 1.0 if lead >= 0.0 else 0.0
    z = lead / sigma
    if z >= 8.0:
        return 1.0
    if z <= -8.0:
        return 0.0
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def passive_inside_fair(fair: float, book: TopOfBook, inside: float) -> Optional[float]:
    """A buy limit ``inside`` dollars under fair, floored to the cent.

    The price is returned only when it rests strictly below the ask.
    A book that is already offered through that price is not crossed.
    """
    if inside <= 0.0 or fair <= 0.0 or fair >= 1.0:
        return None
    ticks = math.floor((fair - inside) * 100.0 + 1e-9)
    price = ticks / 100.0
    if price <= 0.0 or price >= 1.0:
        return None
    if not limit_is_passive("buy", price, book):
        return None
    return price


def complement_book(book: TopOfBook) -> TopOfBook:
    """The Down book implied by the Up book. A Yes bid is a No ask."""
    bids: List[BookLevel] = []
    asks: List[BookLevel] = []
    for level in book.asks:
        price = 1.0 - level.price
        if level.size > 0.0 and 0.0 < price < 1.0:
            bids.append(BookLevel(price, level.size))
    for level in book.bids:
        price = 1.0 - level.price
        if level.size > 0.0 and 0.0 < price < 1.0:
            asks.append(BookLevel(price, level.size))
    bids.sort(key=lambda level: -level.price)
    asks.sort(key=lambda level: level.price)
    best_bid = bids[0].price if bids else None
    best_ask = asks[0].price if asks else None
    draft = TopOfBook(
        best_bid=best_bid,
        best_ask=best_ask,
        bids=tuple(bids),
        asks=tuple(asks),
    )
    return TopOfBook(
        best_bid=best_bid,
        best_ask=best_ask,
        bid_size=near_touch_shares(draft, "bid"),
        ask_size=near_touch_shares(draft, "ask"),
        bids=draft.bids,
        asks=draft.asks,
    )


def down_market_id(slug: str) -> str:
    return "%s%s" % (slug, DOWN_SUFFIX)


def slug_of(market_id: str) -> str:
    if market_id.endswith(DOWN_SUFFIX):
        return market_id[: -len(DOWN_SUFFIX)]
    return market_id


def is_down_id(market_id: str) -> bool:
    return market_id.endswith(DOWN_SUFFIX)


def _window_key(start: float) -> str:
    return str(int(round(start)))


def _iso(when: datetime) -> str:
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).isoformat()


def _book_fields(book: TopOfBook) -> Dict[str, Optional[float]]:
    return {
        "best_bid": book.best_bid,
        "best_ask": book.best_ask,
        "bid_depth_3c": near_touch_shares(book, "bid"),
        "ask_depth_3c": near_touch_shares(book, "ask"),
        "bid_depth_3c_dollars": near_touch_dollars(book, "bid"),
        "ask_depth_3c_dollars": near_touch_dollars(book, "ask"),
    }


def _capped_shares(
    broker: PaperBroker,
    book: TopOfBook,
    limit: float,
    fraction: float,
    band: float,
) -> float:
    """10 percent of the 3-cent ask ladder, and inside the paper position cap."""
    visible = near_touch_shares(book, "ask", band)
    if visible <= 0.0 or limit <= 0.0 or fraction <= 0.0:
        return 0.0
    depth_shares = visible * fraction
    cap_cash = broker.cash * broker.max_position_pct
    spendable = broker.spendable()
    room = min(cap_cash, spendable - 1e-4)
    if room <= 0.0:
        return 0.0
    shares = min(depth_shares, room / limit)
    shares = math.floor(shares * 100.0 + 1e-9) / 100.0
    reserved = shares * limit
    if shares <= 0.0 or reserved >= spendable or reserved > cap_cash + 1e-9:
        return 0.0
    return shares


class Btc15mLeadSession:
    """One paper wallet and the window-open memory for ``btc15m_lead``."""

    def __init__(
        self,
        state_dir: Path,
        spec: ProfileSpec,
        bankroll: float = 500.0,
    ) -> None:
        if spec.name != "btc15m_lead" or not spec.settle_at_expiry:
            raise ValueError("btc15m_lead is the only session this runner serves")
        if not spec.paper_only:
            raise ValueError("btc15m_lead stays paper-only")
        self.state_dir = state_dir
        self.spec = spec
        self.bankroll = float(bankroll)
        self.broker = PaperBroker(
            cash=self.bankroll,
            max_position_pct=spec.max_position_pct,
            paper_only=True,
        )
        self.opens: Dict[str, Dict[str, Any]] = {}
        self.meta: Dict[str, Dict[str, Any]] = {}
        self._load()

    def scan(
        self,
        now: datetime,
        markets: Sequence[Btc15mMarket],
        spot: Optional[SpotQuote],
    ) -> List[Dict[str, Any]]:
        """One paper scan. Writes a JSONL line per record and saves the wallet."""
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        records: List[Dict[str, Any]] = []
        now_ts = now.timestamp()
        by_slug = {market.market_id: market for market in markets}
        records.extend(self._drop_expired_rests(now, spot, by_slug))
        records.extend(self._settle_due(now, spot, by_slug))
        records.extend(self._poll(now, spot, by_slug))
        records.append(self._consider(now, markets, spot))
        self._append(records)
        self._save()
        return records

    def _drop_expired_rests(
        self,
        now: datetime,
        spot: Optional[SpotQuote],
        by_slug: Dict[str, Btc15mMarket],
    ) -> List[Dict[str, Any]]:
        """Cancel unfilled limits at the window close. Do not hit the book."""
        records: List[Dict[str, Any]] = []
        now_ts = now.timestamp()
        for order in list(self.broker.resting):
            meta = self.meta.get(order.market_id) or {}
            end = meta.get("window_end")
            if end is None or now_ts + 1e-9 < float(end):
                continue
            self.broker.cancel_resting(order.market_id)
            if meta.get("status") != "open":
                self.meta.pop(order.market_id, None)
            market = by_slug.get(slug_of(order.market_id))
            records.append(
                self._event_record(
                    "expire",
                    "window_close",
                    now,
                    spot,
                    market,
                    meta,
                    order=order,
                )
            )
        return records

    def _settle_due(
        self,
        now: datetime,
        spot: Optional[SpotQuote],
        by_slug: Dict[str, Btc15mMarket],
    ) -> List[Dict[str, Any]]:
        records: List[Dict[str, Any]] = []
        now_ts = now.timestamp()
        for market_id, meta in list(self.meta.items()):
            if meta.get("status") != "open":
                continue
            if now_ts + 1e-9 < float(meta.get("window_end") or 0.0):
                continue
            market = by_slug.get(str(meta.get("slug") or slug_of(market_id)))
            records.append(self._settle_one(market_id, meta, market, spot, now))
        return records

    def _settle_one(
        self,
        market_id: str,
        meta: Dict[str, Any],
        market: Optional[Btc15mMarket],
        spot: Optional[SpotQuote],
        now: datetime,
    ) -> Dict[str, Any]:
        open_px = float(meta.get("open_px") or 0.0)
        if market is not None and market.price_to_beat:
            open_px = float(market.price_to_beat)
        if spot is None or open_px <= 0.0:
            return self._event_record(
                "skip",
                "no_spot",
                now,
                spot,
                market,
                meta,
                extra={"open_px": open_px or None},
            )
        side = str(meta.get("side") or "up")
        won = spot.price < open_px if side == "down" else spot.price >= open_px
        payout = 1.0 if won else 0.0
        result = self.broker.settle(market_id, payout, ts=now)
        if result.accepted:
            self.meta.pop(market_id, None)
        return self._event_record(
            "settle" if result.accepted else "skip",
            "settled" if result.accepted else result.reason,
            now,
            spot,
            market,
            meta,
            extra={
                "open_px": open_px,
                "payout": payout,
                "won": won,
                "realized_pnl": result.fill.realized_pnl if result.fill else None,
                "fees": 0.0,
            },
        )

    def _poll(
        self,
        now: datetime,
        spot: Optional[SpotQuote],
        by_slug: Dict[str, Btc15mMarket],
    ) -> List[Dict[str, Any]]:
        records: List[Dict[str, Any]] = []
        quotes: Dict[str, TopOfBook] = {}
        for order in self.broker.resting:
            market = by_slug.get(slug_of(order.market_id))
            if market is None:
                continue
            if is_down_id(order.market_id):
                quotes[order.market_id] = complement_book(market.book)
            else:
                quotes[order.market_id] = market.book
        for status, order, fill in self.broker.poll_limits(quotes, now.timestamp(), now):
            meta = self.meta.get(order.market_id)
            market = by_slug.get(slug_of(order.market_id))
            if status == "filled" and fill is not None and meta is not None:
                meta["status"] = "open"
                meta["shares"] = fill.shares
                records.append(
                    self._event_record(
                        "fill",
                        "maker",
                        now,
                        spot,
                        market,
                        meta,
                        order=order,
                        extra={"fill_price": fill.price, "shares": fill.shares, "fees": fill.fees},
                    )
                )
                continue
            if meta is not None and meta.get("status") != "open":
                self.meta.pop(order.market_id, None)
            records.append(
                self._event_record(
                    "expire",
                    "ttl",
                    now,
                    spot,
                    market,
                    meta,
                    order=order,
                )
            )
        return records

    def _consider(
        self,
        now: datetime,
        markets: Sequence[Btc15mMarket],
        spot: Optional[SpotQuote],
    ) -> Dict[str, Any]:
        active = active_btc15m(markets, now)
        if active is None:
            upcoming = [market for market in markets if market.window_start > now.timestamp()]
            if upcoming:
                upcoming.sort(key=lambda market: (market.window_start, market.market_id))
                return self._decide(upcoming[0], now, spot, forced="outside_window")
            return self._bare(now, spot, "no_market")
        return self._decide(active, now, spot, forced=None)

    def _decide(
        self,
        market: Btc15mMarket,
        now: datetime,
        spot: Optional[SpotQuote],
        forced: Optional[str],
    ) -> Dict[str, Any]:
        now_ts = now.timestamp()
        self._note_open(market, now_ts, spot)
        open_px, open_source, tracked = self._reference_open(market)
        remaining = market.window_end - now_ts
        lead = None
        if spot is not None and open_px is not None:
            lead = lead_bps(spot.price, open_px)
        fair = None
        if lead is not None:
            fair = fair_up_probability(lead, max(0.0, remaining))
        record = self._observation(
            now,
            spot,
            market,
            open_px,
            open_source,
            tracked,
            lead,
            fair,
            remaining,
        )
        if forced is not None:
            record["action"] = "skip"
            record["reason"] = forced
            return record
        reason = self._entry_reason(market, now_ts, spot, open_px, lead, remaining)
        if reason is not None or lead is None or fair is None or spot is None or open_px is None:
            record["action"] = "skip"
            record["reason"] = reason or "no_spot"
            return record
        side = "up" if lead > 0.0 else "down"
        trade_fair = fair if side == "up" else 1.0 - fair
        trade_book = market.book if side == "up" else complement_book(market.book)
        limit = passive_inside_fair(trade_fair, trade_book, self.spec.inside_fair)
        if limit is None:
            record["action"] = "skip"
            record["reason"] = "not_passive"
            record["side"] = side
            record["fair_side"] = trade_fair
            return record
        shares = _capped_shares(
            self.broker,
            trade_book,
            limit,
            self.spec.depth_cap_fraction,
            self.spec.near_touch,
        )
        record["side"] = side
        record["fair_side"] = trade_fair
        record["limit_price"] = limit
        if shares <= 0.0:
            visible = near_touch_shares(trade_book, "ask", self.spec.near_touch)
            record["action"] = "skip"
            record["reason"] = "no_depth" if visible <= 0.0 else "position_cap"
            return record
        market_id = market.market_id if side == "up" else down_market_id(market.market_id)
        result = self.broker.place_limit(
            market_id,
            "buy",
            limit,
            shares,
            self.spec.limit_ttl_seconds,
            now_ts,
            trade_book,
            venue=VENUE,
        )
        if not result.accepted:
            record["action"] = "skip"
            record["reason"] = result.reason
            return record
        self.meta[market_id] = {
            "status": "resting",
            "side": side,
            "slug": market.market_id,
            "window_start": market.window_start,
            "window_end": market.window_end,
            "open_px": open_px,
            "limit_price": limit,
            "shares": shares,
        }
        record["action"] = "rest"
        record["reason"] = "passive_bid"
        record["shares"] = shares
        record["fees"] = 0.0
        return record

    def _entry_reason(
        self,
        market: Btc15mMarket,
        now_ts: float,
        spot: Optional[SpotQuote],
        open_px: Optional[float],
        lead: Optional[float],
        remaining: float,
    ) -> Optional[str]:
        if now_ts < market.window_start or now_ts >= market.window_end:
            return "outside_window"
        if self.broker.positions:
            return "position_open"
        if self.broker.resting:
            return "already_working"
        if spot is None:
            return "no_spot"
        if open_px is None:
            return "open_unobserved"
        if lead is None or abs(lead) + 1e-12 < self.spec.min_lead_bps:
            return "lead_small"
        if remaining + 1e-12 < self.spec.min_seconds_remaining:
            return "too_late"
        return None

    def _note_open(
        self,
        market: Btc15mMarket,
        now_ts: float,
        spot: Optional[SpotQuote],
    ) -> None:
        if spot is None:
            return
        if now_ts + 1e-9 < market.window_start:
            return
        if now_ts > market.window_start + OPEN_GRACE_SECONDS:
            return
        key = _window_key(market.window_start)
        if key in self.opens:
            return
        self.opens[key] = {
            "spot": spot.price,
            "observed_ts": now_ts,
            "source": spot.source,
        }

    def _reference_open(
        self, market: Btc15mMarket
    ) -> tuple:
        tracked = self.opens.get(_window_key(market.window_start))
        tracked_px = float(tracked["spot"]) if tracked else None
        if market.price_to_beat and market.price_to_beat > 0.0:
            return market.price_to_beat, "price_to_beat", tracked_px
        if tracked_px is not None and tracked_px > 0.0:
            return tracked_px, "window_spot", tracked_px
        return None, None, tracked_px

    def _observation(
        self,
        now: datetime,
        spot: Optional[SpotQuote],
        market: Btc15mMarket,
        open_px: Optional[float],
        open_source: Optional[str],
        tracked: Optional[float],
        lead: Optional[float],
        fair: Optional[float],
        remaining: float,
    ) -> Dict[str, Any]:
        record: Dict[str, Any] = {
            "ts": _iso(now),
            "action": "log",
            "reason": "scan",
            "market_id": market.market_id,
            "title": market.title,
            "window_start": market.window_start,
            "window_end": market.window_end,
            "seconds_remaining": remaining,
            "open_px": open_px,
            "open_source": open_source,
            "open_spot": tracked,
            "price_to_beat": market.price_to_beat,
            "spot": spot.price if spot is not None else None,
            "spot_source": spot.source if spot is not None else None,
            "lead_bps": lead,
            "fair_up": fair,
            "side": None,
            "fair_side": None,
            "limit_price": None,
            "shares": None,
            "fees": None,
        }
        record.update(_book_fields(market.book))
        return record

    def _bare(self, now: datetime, spot: Optional[SpotQuote], reason: str) -> Dict[str, Any]:
        return {
            "ts": _iso(now),
            "action": "skip",
            "reason": reason,
            "market_id": None,
            "spot": spot.price if spot is not None else None,
            "spot_source": spot.source if spot is not None else None,
            "lead_bps": None,
            "best_bid": None,
            "best_ask": None,
            "bid_depth_3c": None,
            "ask_depth_3c": None,
        }

    def _event_record(
        self,
        action: str,
        reason: str,
        now: datetime,
        spot: Optional[SpotQuote],
        market: Optional[Btc15mMarket],
        meta: Optional[Dict[str, Any]],
        order: Optional[RestingOrder] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        meta = meta or {}
        record: Dict[str, Any] = {
            "ts": _iso(now),
            "action": action,
            "reason": reason,
            "market_id": (order.market_id if order is not None else meta.get("slug")),
            "side": meta.get("side"),
            "window_start": meta.get("window_start"),
            "window_end": meta.get("window_end"),
            "open_px": meta.get("open_px"),
            "spot": spot.price if spot is not None else None,
            "spot_source": spot.source if spot is not None else None,
            "limit_price": order.limit_price if order is not None else meta.get("limit_price"),
            "shares": order.shares if order is not None else meta.get("shares"),
        }
        if market is not None:
            record.update(_book_fields(market.book))
            record["price_to_beat"] = market.price_to_beat
            record["seconds_remaining"] = market.window_end - now.timestamp()
        if extra:
            record.update(extra)
        return record

    def _append(self, records: Sequence[Dict[str, Any]]) -> None:
        if not records:
            return
        path = self.state_dir / SHADOW_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record, sort_keys=True))
                handle.write("\n")

    def _save(self) -> None:
        payload = {
            "version": 1,
            "cash": self.broker.cash,
            "bankroll": self.bankroll,
            "max_position_pct": self.broker.max_position_pct,
            "positions": [
                {
                    "market_id": position.market_id,
                    "shares": position.shares,
                    "cost": position.cost,
                    "avg_price": position.avg_price,
                    "opened_at": _iso(position.opened_at),
                    "side": position.side,
                }
                for position in self.broker.positions.values()
            ],
            "resting": [order.to_dict() for order in self.broker.resting],
            "opens": self.opens,
            "meta": self.meta,
        }
        self.state_dir.mkdir(parents=True, exist_ok=True)
        path = self.state_dir / SESSION_FILE
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(path)

    def _load(self) -> None:
        path = self.state_dir / SESSION_FILE
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError):
            return
        if not isinstance(data, dict):
            return
        positions: Dict[str, Position] = {}
        for row in data.get("positions") or []:
            if not isinstance(row, dict) or not row.get("market_id"):
                continue
            opened = row.get("opened_at")
            try:
                opened_at = datetime.fromisoformat(str(opened).replace("Z", "+00:00"))
            except ValueError:
                opened_at = datetime.now(timezone.utc)
            if opened_at.tzinfo is None:
                opened_at = opened_at.replace(tzinfo=timezone.utc)
            positions[str(row["market_id"])] = Position(
                market_id=str(row["market_id"]),
                shares=float(row.get("shares") or 0.0),
                cost=float(row.get("cost") or 0.0),
                avg_price=float(row.get("avg_price") or 0.0),
                opened_at=opened_at,
                side=str(row.get("side") or "long"),
            )
        resting = []
        for row in data.get("resting") or []:
            if isinstance(row, dict):
                resting.append(RestingOrder.from_dict(row))
        cash = data.get("cash")
        if cash is None:
            return
        self.broker.restore(float(cash), positions, resting)
        opens = data.get("opens")
        if isinstance(opens, dict):
            self.opens = opens
        meta = data.get("meta")
        if isinstance(meta, dict):
            self.meta = meta
        saved_bankroll = data.get("bankroll")
        if isinstance(saved_bankroll, (int, float)) and saved_bankroll > 0.0:
            self.bankroll = float(saved_bankroll)


def format_status(state_dir: Path) -> str:
    """Text status from ``session.json``. Does not touch a live mode file."""
    path = state_dir / SESSION_FILE
    if not path.is_file():
        return "No btc15m_lead session."
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return "btc15m_lead session could not be read."
    if not isinstance(data, dict):
        return "btc15m_lead session could not be read."
    lines = [
        "=== btc15m_lead (paper) ===",
        "Cash:     $%.2f" % float(data.get("cash") or 0.0),
        "Bankroll: $%.2f" % float(data.get("bankroll") or 0.0),
        "Open:     %d" % len(data.get("positions") or []),
        "Resting:  %d" % len(data.get("resting") or []),
    ]
    for row in data.get("positions") or []:
        if isinstance(row, dict):
            lines.append(
                "  position %s %.2f @ %.4f"
                % (row.get("market_id"), float(row.get("shares") or 0.0), float(row.get("avg_price") or 0.0))
            )
    for row in data.get("resting") or []:
        if isinstance(row, dict):
            lines.append(
                "  resting %s %s %.2f @ %.4f"
                % (
                    row.get("side"),
                    row.get("market_id"),
                    float(row.get("shares") or 0.0),
                    float(row.get("limit_price") or 0.0),
                )
            )
    return "\n".join(lines)


def format_cycle(records: Sequence[Dict[str, Any]]) -> str:
    """One line per record for the CLI."""
    if not records:
        return "btc15m_lead: no record"
    lines = []
    for record in records:
        lead = record.get("lead_bps")
        lead_text = "n/a" if lead is None else "%+.2f bps" % float(lead)
        lines.append(
            "%s %s lead=%s bid=%s ask=%s"
            % (
                record.get("action"),
                record.get("reason"),
                lead_text,
                record.get("best_bid"),
                record.get("best_ask"),
            )
        )
    return "\n".join(lines)


async def run_network_once(session: Btc15mLeadSession) -> List[Dict[str, Any]]:
    """One live read of the gateway and a public spot, then a paper scan.

    Refuses the spot socket under pytest. The gateway read is the caller's
    choice; unit tests call ``scan`` with fixtures instead of this helper.
    """
    from velocity.feeds.btc_spot import fetch_btc_spot
    from velocity.feeds.polymarket_us import PolymarketUSMarketFeed

    now = datetime.now(timezone.utc)
    feed = PolymarketUSMarketFeed()
    try:
        markets = await feed.btc15m_markets(now)
    finally:
        await feed.close()
    return session.scan(now, markets, fetch_btc_spot())
