"""Paper fills against a caller-supplied book.

A buy walks the asks. A sell or a short walks the bids. A cover walks the
asks. The fill price is the volume-weighted price when the visible size
covers the order, and the top of that side plus a liquidity penalty when
it does not. A side with no price is refused. This module does not open
sockets, does not import an exchange client, and has no live-order method.

``budget`` is the most cash a buy may spend, fees included. The broker
also refuses a budget that would spend the whole cash balance or more
than ``max_position_pct`` of cash.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Dict, Optional

from velocity.config import reject_live
from velocity.fees import maker_fee, taker_fee
from velocity.models import TopOfBook
from velocity.paper_broker.impact import plan_fill
from velocity.paper_broker.limits import (
    RestingOrder,
    limit_is_passive,
    opposite_size,
    quote_crosses,
)

logger = logging.getLogger("velocity.paper")

_NO_BOOK = ("no_ask", "no_bid", "no_book", "no_ladder")
FeeFn = Callable[[float, float], float]


@dataclass(frozen=True)
class Position:
    market_id: str
    shares: float
    cost: float
    avg_price: float
    opened_at: datetime
    side: str = "long"


@dataclass(frozen=True)
class Fill:
    fill_id: str
    market_id: str
    side: str
    price: float
    shares: float
    notional: float
    fees: float
    cash_after: float
    realized_pnl: Optional[float]
    ts: datetime
    depth_source: str = ""
    touch_price: float = 0.0


@dataclass(frozen=True)
class FillResult:
    accepted: bool
    reason: str
    fill: Optional[Fill]


class PaperBroker:
    """Simulated cash, positions, and fills. Paper only."""

    def __init__(
        self,
        cash: float,
        fee_rate: float = 0.0,
        max_position_pct: float = 0.25,
        paper_only: bool = True,
    ) -> None:
        reject_live(paper_only)
        if cash <= 0.0:
            raise ValueError("cash must be positive")
        if fee_rate < 0.0:
            raise ValueError("fee_rate cannot be negative")
        if not 0.0 < max_position_pct < 1.0:
            raise ValueError("max_position_pct must stay strictly under 100%")
        self.cash = float(cash)
        self.fee_rate = float(fee_rate)
        self.max_position_pct = float(max_position_pct)
        self.paper_only = True
        self.positions: Dict[str, Position] = {}
        self.fills: list = []
        self.resting: list = []
        self._reserved = 0.0

    def buy(
        self,
        market_id: str,
        budget: float,
        book: TopOfBook,
        ts: Optional[datetime] = None,
        venue: Optional[str] = None,
        allow_penalty: bool = True,
    ) -> FillResult:
        """Buy shares by walking the asks, spending at most ``budget`` cash."""
        refusal = self._budget_refusal(budget)
        if refusal is not None:
            return refusal
        existing = self.positions.get(market_id)
        if existing is not None and existing.side == "short":
            return self._reject("short_position", market_id)
        plan = plan_fill(
            book,
            "buy",
            budget=budget,
            fee_for=self._fee_fn(venue, market_id),
            allow_penalty=allow_penalty,
        )
        if not plan.accepted:
            return self._reject(plan.reason, market_id)
        return self._apply_buy(
            market_id,
            plan.price,
            plan.shares,
            plan.notional,
            plan.fee,
            plan.depth_source,
            plan.touch,
            ts,
        )

    def open_short(
        self,
        market_id: str,
        budget: float,
        book: TopOfBook,
        ts: Optional[datetime] = None,
        venue: Optional[str] = None,
        allow_penalty: bool = True,
    ) -> FillResult:
        """Sell the bids to open a paper short. Still not a venue order.

        ``budget`` is the notional cap, checked the same way as a buy so a
        short cannot spend the whole wallet. Shares are also capped so a
        move to a price of 1 stays inside the cash already on hand.
        """
        if market_id in self.positions:
            return self._reject("already_open", market_id)
        refusal = self._budget_refusal(budget)
        if refusal is not None:
            return refusal
        touch = book.best_bid
        if touch is None or touch <= 0.0 or touch >= 1.0:
            if not book.bids:
                return self._reject("no_bid", market_id)
        room = self._short_room(book, venue)
        plan = plan_fill(
            book,
            "sell",
            budget=budget,
            fee_for=self._fee_fn(venue, market_id),
            share_cap=room,
            allow_penalty=allow_penalty,
        )
        if not plan.accepted:
            return self._reject(plan.reason, market_id)
        if plan.price <= 0.0 or plan.price >= 1.0:
            return self._reject("no_bid", market_id)
        return self._apply_short(
            market_id,
            plan.price,
            plan.shares,
            plan.notional,
            plan.fee,
            plan.depth_source,
            plan.touch,
            ts,
        )

    def cover(
        self,
        market_id: str,
        book: TopOfBook,
        shares: Optional[float] = None,
        ts: Optional[datetime] = None,
        venue: Optional[str] = None,
        allow_penalty: bool = True,
    ) -> FillResult:
        """Buy the asks to close a paper short."""
        position = self.positions.get(market_id)
        if position is None or position.shares <= 0.0 or position.side != "short":
            return self._reject("not_short", market_id)
        requested = position.shares if shares is None else shares
        if requested <= 0.0:
            return self._reject("empty_cover", market_id)
        plan = plan_fill(
            book,
            "buy",
            shares=min(requested, position.shares),
            fee_for=self._fee_fn(venue, market_id),
            allow_penalty=allow_penalty,
        )
        if not plan.accepted:
            return self._reject(plan.reason, market_id)
        return self._apply_cover(
            position,
            plan.price,
            plan.shares,
            plan.notional,
            plan.fee,
            plan.depth_source,
            plan.touch,
            ts,
        )

    def sell(
        self,
        market_id: str,
        book: TopOfBook,
        shares: Optional[float] = None,
        ts: Optional[datetime] = None,
        venue: Optional[str] = None,
        allow_penalty: bool = True,
    ) -> FillResult:
        """Sell by walking the bids. Omit ``shares`` to close the position."""
        position = self.positions.get(market_id)
        if position is None or position.shares <= 0.0:
            return self._reject("no_position", market_id)
        if position.side == "short":
            return self._reject("short_position", market_id)
        requested = position.shares if shares is None else shares
        if requested <= 0.0:
            return self._reject("empty_sell", market_id)
        plan = plan_fill(
            book,
            "sell",
            shares=min(requested, position.shares),
            fee_for=self._fee_fn(venue, market_id),
            allow_penalty=allow_penalty,
        )
        if not plan.accepted:
            return self._reject(plan.reason, market_id)
        return self._apply_sell(
            position,
            plan.price,
            plan.shares,
            plan.notional,
            plan.fee,
            plan.depth_source,
            plan.touch,
            ts,
        )

    def unrealized(self, market_id: str, book: TopOfBook) -> float:
        """Mark a long on the bid and a short on the ask.

        The mark stays on the top of book. The exit decision uses that mark.
        The fill itself, when the position comes off, walks the book.
        """
        position = self.positions.get(market_id)
        if position is None:
            raise KeyError(market_id)
        if position.side == "short":
            if book.best_ask is None or book.best_ask <= 0.0:
                raise ValueError("a short is marked on the best ask")
            cover_notional = position.shares * book.best_ask
            fee = self._mark_fee(cover_notional)
            return position.cost - (cover_notional + fee)
        if book.best_bid is None or book.best_bid <= 0.0:
            raise ValueError("a long is marked on the best bid")
        proceeds = position.shares * book.best_bid
        fee = self._mark_fee(proceeds)
        return (proceeds - fee) - position.cost

    def spendable(self) -> float:
        """Cash that is not already reserved for a resting buy."""
        return self.cash - self._reserved

    def place_limit(
        self,
        market_id: str,
        side: str,
        limit_price: float,
        shares: float,
        ttl_seconds: float,
        placed_ts: float,
        book: TopOfBook,
        venue: Optional[str] = None,
    ) -> FillResult:
        """Rest a maker order. It does not fill on this call.

        Buys reserve cash at the limit so a later taker cannot spend it.
        The order is refused when it would cross, when the size is empty,
        or when the reserve would spend the whole wallet.
        """
        if side not in ("buy", "sell"):
            raise ValueError("side must be buy or sell")
        if shares <= 1e-12 or limit_price <= 0.0 or limit_price >= 1.0:
            return self._reject("empty_budget", market_id)
        if ttl_seconds <= 0.0:
            return self._reject("expired", market_id)
        if not limit_is_passive(side, limit_price, book):
            return self._reject("would_cross", market_id)
        if any(item.market_id == market_id and item.side == side for item in self.resting):
            return self._reject("already_resting", market_id)
        reserved = 0.0
        if side == "buy":
            reserved = shares * limit_price
            refusal = self._budget_refusal(reserved)
            if refusal is not None:
                return refusal
            self._reserved += reserved
        order = RestingOrder(
            order_id=uuid.uuid4().hex[:12],
            market_id=market_id,
            venue=venue or "",
            side=side,
            limit_price=limit_price,
            shares=shares,
            placed_ts=float(placed_ts),
            ttl_seconds=float(ttl_seconds),
            reserved_cash=reserved,
        )
        self.resting.append(order)
        return FillResult(accepted=True, reason="resting", fill=None)

    def restore(
        self,
        cash: float,
        positions: Dict[str, Position],
        resting: Optional[list] = None,
    ) -> None:
        """Reload a paper wallet. Does not open a socket."""
        if cash < 0.0:
            raise ValueError("cash cannot be negative")
        self.cash = float(cash)
        self.positions = dict(positions)
        self.resting = list(resting or [])
        self._reserved = sum(max(0.0, order.reserved_cash) for order in self.resting)

    def settle(
        self,
        market_id: str,
        payout: float,
        ts: Optional[datetime] = None,
    ) -> FillResult:
        """Close a long at expiry for ``payout`` dollars per share.

        ``payout`` is 0 or 1. Cash is credited and the position is removed.
        No book is read, no maker or taker fee is charged, and nothing is
        sent to a venue. Unfilled rests on this market are released first.
        """
        if payout < 0.0 or payout > 1.0:
            return self._reject("bad_payout", market_id)
        position = self.positions.get(market_id)
        if position is None:
            return self._reject("no_position", market_id)
        if position.side == "short":
            return self._reject("short_position", market_id)
        self.cancel_resting(market_id)
        notional = position.shares * payout
        cost = position.cost
        realized = notional - cost
        when = _stamp(ts)
        self.cash += notional
        del self.positions[market_id]
        fill = self._record(
            market_id=market_id,
            side="settle",
            price=payout,
            shares=position.shares,
            notional=notional,
            fees=0.0,
            realized_pnl=realized,
            ts=when,
            depth_source="settlement",
            touch_price=payout,
        )
        return FillResult(accepted=True, reason="settled", fill=fill)

    def cancel_resting(self, market_id: Optional[str] = None) -> int:
        """Drop resting orders and release their cash. Returns how many dropped."""
        kept = []
        dropped = 0
        for order in self.resting:
            if market_id is not None and order.market_id != market_id:
                kept.append(order)
                continue
            self._release(order)
            dropped += 1
        self.resting = kept
        return dropped

    def poll_limits(
        self,
        quotes: Dict[str, TopOfBook],
        now_ts: float,
        ts: Optional[datetime] = None,
    ) -> list:
        """Fill orders the opposite quote has crossed, and expire the rest.

        Each item is ``(status, order, fill)`` where status is ``filled``
        or ``expired``. A fill pays the maker fee and does not walk the book.
        """
        events = []
        still = []
        for order in list(self.resting):
            if now_ts + 1e-9 >= order.placed_ts + order.ttl_seconds:
                self._release(order)
                events.append(("expired", order, None))
                continue
            book = quotes.get(order.market_id)
            if book is None or not quote_crosses(order, book):
                still.append(order)
                continue
            shown = opposite_size(order, book)
            if shown <= 1e-12:
                still.append(order)
                continue
            filled_shares = order.shares if order.shares < shown else shown
            fill = self._fill_resting(order, filled_shares, ts)
            if fill is None:
                self._release(order)
                events.append(("expired", order, None))
                continue
            events.append(("filled", order, fill))
        self.resting = still
        return events

    def _fill_resting(
        self,
        order: RestingOrder,
        shares: float,
        ts: Optional[datetime],
    ) -> Optional[Fill]:
        self._release(order)
        price = order.limit_price
        position = self.positions.get(order.market_id)
        if position is not None and (
            (order.side == "buy" and position.side == "short")
            or (order.side == "sell" and position.side != "short")
        ):
            shares = min(shares, position.shares)
        notional = shares * price
        fee = 0.0
        if order.venue:
            fee = maker_fee(order.venue, shares, price)
        if fee < 0.0:
            fee = 0.0
        if order.side == "buy" and position is not None and position.side == "short":
            result = self._apply_cover(
                position, price, shares, notional, fee, "maker", price, ts
            )
        elif order.side == "sell" and position is not None and position.side != "short":
            result = self._apply_sell(
                position, price, shares, notional, fee, "maker", price, ts
            )
        elif order.side == "sell":
            result = self._apply_short(
                order.market_id, price, shares, notional, fee, "maker", price, ts
            )
        else:
            result = self._apply_buy(
                order.market_id, price, shares, notional, fee, "maker", price, ts
            )
        if not result.accepted or result.fill is None:
            return None
        return result.fill

    def _release(self, order: RestingOrder) -> None:
        if order.reserved_cash > 0.0:
            self._reserved = max(0.0, self._reserved - order.reserved_cash)
            order.reserved_cash = 0.0

    def _budget_refusal(self, budget: float) -> Optional[FillResult]:
        if budget <= 0.0:
            return self._reject("empty_budget")
        spendable = self.spendable()
        if budget >= spendable:
            return self._reject("all_in")
        cap = self.cash * self.max_position_pct
        if budget > cap + 1e-9:
            return self._reject("exceeds_position_cap")
        return None

    def _fee_fn(self, venue: Optional[str], market_id: str) -> FeeFn:
        """Flat ``fee_rate`` wins when it is set. Otherwise the venue schedule."""
        rate = self.fee_rate
        name = venue or ""
        ticker = market_id if name.lower() == "kalshi" else ""

        def fee_for(shares: float, price: float) -> float:
            if shares <= 0.0 or price <= 0.0:
                return 0.0
            if rate > 0.0:
                return shares * price * rate
            if name:
                return taker_fee(name, shares, price, ticker=ticker)
            return 0.0

        return fee_for

    def _mark_fee(self, notional: float) -> float:
        """Touch mark uses the flat rate only. Venue fees are charged on the fill."""
        if self.fee_rate <= 0.0 or notional <= 0.0:
            return 0.0
        return notional * self.fee_rate

    def _short_room(self, book: TopOfBook, venue: Optional[str]) -> float:
        """Shares that can still be bought back if the price goes to 1."""
        price = book.best_bid or 0.0
        if price <= 0.0 or price >= 1.0:
            if book.bids:
                price = book.bids[0].price
        if price <= 0.0 or price >= 1.0:
            return 0.0
        upper = self.fee_rate
        if upper <= 0.0 and venue:
            upper = 0.07 if venue.lower() == "kalshi" else 0.05
        denominator = (1.0 + upper) - price
        if denominator <= 0.0:
            return 0.0
        return self.cash / denominator

    def _apply_buy(
        self,
        market_id: str,
        price: float,
        shares: float,
        notional: float,
        fees: float,
        depth_source: str,
        touch: float,
        ts: Optional[datetime],
    ) -> FillResult:
        debit = notional + fees
        if debit > self.spendable() + 1e-9:
            return self._reject("insufficient_cash", market_id)
        when = _stamp(ts)
        self.cash -= debit
        existing = self.positions.get(market_id)
        if existing is None:
            self.positions[market_id] = Position(
                market_id=market_id,
                shares=shares,
                cost=debit,
                avg_price=price,
                opened_at=when,
            )
        else:
            total_shares = existing.shares + shares
            self.positions[market_id] = Position(
                market_id=market_id,
                shares=total_shares,
                cost=existing.cost + debit,
                avg_price=(existing.avg_price * existing.shares + price * shares)
                / total_shares,
                opened_at=existing.opened_at,
            )
        fill = self._record(
            market_id=market_id,
            side="buy",
            price=price,
            shares=shares,
            notional=notional,
            fees=fees,
            realized_pnl=None,
            ts=when,
            depth_source=depth_source,
            touch_price=touch,
        )
        return FillResult(accepted=True, reason="filled", fill=fill)

    def _apply_sell(
        self,
        position: Position,
        price: float,
        shares: float,
        notional: float,
        fees: float,
        depth_source: str,
        touch: float,
        ts: Optional[datetime],
    ) -> FillResult:
        credit = notional - fees
        cost_released = position.cost * (shares / position.shares)
        realized = credit - cost_released
        when = _stamp(ts)
        self.cash += credit
        remaining = position.shares - shares
        if remaining <= 1e-9:
            del self.positions[position.market_id]
        else:
            self.positions[position.market_id] = Position(
                market_id=position.market_id,
                shares=remaining,
                cost=position.cost - cost_released,
                avg_price=position.avg_price,
                opened_at=position.opened_at,
            )
        fill = self._record(
            market_id=position.market_id,
            side="sell",
            price=price,
            shares=shares,
            notional=notional,
            fees=fees,
            realized_pnl=realized,
            ts=when,
            depth_source=depth_source,
            touch_price=touch,
        )
        return FillResult(accepted=True, reason="filled", fill=fill)

    def _apply_short(
        self,
        market_id: str,
        price: float,
        shares: float,
        notional: float,
        fees: float,
        depth_source: str,
        touch: float,
        ts: Optional[datetime],
    ) -> FillResult:
        credit = notional - fees
        if credit <= 0.0:
            return self._reject("empty_bid", market_id)
        when = _stamp(ts)
        self.cash += credit
        self.positions[market_id] = Position(
            market_id=market_id,
            shares=shares,
            cost=credit,
            avg_price=price,
            opened_at=when,
            side="short",
        )
        fill = self._record(
            market_id=market_id,
            side="short",
            price=price,
            shares=shares,
            notional=notional,
            fees=fees,
            realized_pnl=None,
            ts=when,
            depth_source=depth_source,
            touch_price=touch,
        )
        return FillResult(accepted=True, reason="filled", fill=fill)

    def _apply_cover(
        self,
        position: Position,
        price: float,
        shares: float,
        notional: float,
        fees: float,
        depth_source: str,
        touch: float,
        ts: Optional[datetime],
    ) -> FillResult:
        debit = notional + fees
        credit_released = position.cost * (shares / position.shares)
        realized = credit_released - debit
        when = _stamp(ts)
        # A paper short has to be able to come off even when the cover costs
        # more than the cash the short originally brought in.
        self.cash -= debit
        remaining = position.shares - shares
        if remaining <= 1e-9:
            del self.positions[position.market_id]
        else:
            self.positions[position.market_id] = Position(
                market_id=position.market_id,
                shares=remaining,
                cost=position.cost - credit_released,
                avg_price=position.avg_price,
                opened_at=position.opened_at,
                side="short",
            )
        fill = self._record(
            market_id=position.market_id,
            side="cover",
            price=price,
            shares=shares,
            notional=notional,
            fees=fees,
            realized_pnl=realized,
            ts=when,
            depth_source=depth_source,
            touch_price=touch,
        )
        return FillResult(accepted=True, reason="filled", fill=fill)

    def _record(
        self,
        market_id: str,
        side: str,
        price: float,
        shares: float,
        notional: float,
        fees: float,
        realized_pnl: Optional[float],
        ts: datetime,
        depth_source: str,
        touch_price: float,
    ) -> Fill:
        fill = Fill(
            fill_id=uuid.uuid4().hex[:12],
            market_id=market_id,
            side=side,
            price=price,
            shares=shares,
            notional=notional,
            fees=fees,
            cash_after=self.cash,
            realized_pnl=realized_pnl,
            ts=ts,
            depth_source=depth_source,
            touch_price=touch_price,
        )
        self.fills.append(fill)
        return fill

    def _reject(self, reason: str, market_id: str = "") -> FillResult:
        if reason in _NO_BOOK:
            logger.warning(
                "refusing paper fill for %s: %s",
                market_id or "?",
                reason,
            )
        return FillResult(accepted=False, reason=reason, fill=None)


def _stamp(ts: Optional[datetime]) -> datetime:
    if ts is None:
        return datetime.now(timezone.utc)
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts
