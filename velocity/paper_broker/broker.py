"""Paper fills against a caller-supplied book.

Buys pay the best ask. Sells hit the best bid. The fill price is that
quote. This module does not open sockets, does not import an exchange
client, and has no live-order method.

``budget`` is the most cash a buy may spend, fees included. The broker
also refuses a budget that would spend the whole cash balance or more
than ``max_position_pct`` of cash. Displayed size caps the fill.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, Optional

from velocity.config import reject_live
from velocity.models import TopOfBook


@dataclass(frozen=True)
class Position:
    market_id: str
    shares: float
    cost: float
    avg_price: float
    opened_at: datetime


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

    def buy(
        self,
        market_id: str,
        budget: float,
        book: TopOfBook,
        ts: Optional[datetime] = None,
    ) -> FillResult:
        """Buy shares at the best ask, spending at most ``budget`` cash."""
        refusal = self._budget_refusal(budget)
        if refusal is not None:
            return refusal
        price = book.best_ask
        if price is None or price <= 0.0:
            return self._reject("no_ask")
        if book.ask_size <= 0.0:
            return self._reject("empty_ask")

        unit = 1.0 + self.fee_rate
        notional_room = budget / unit
        share_room = notional_room / price
        shares = min(share_room, book.ask_size)
        if shares <= 0.0:
            return self._reject("empty_ask")
        return self._apply_buy(market_id, price, shares, ts)

    def sell(
        self,
        market_id: str,
        book: TopOfBook,
        shares: Optional[float] = None,
        ts: Optional[datetime] = None,
    ) -> FillResult:
        """Sell at the best bid. Omit ``shares`` to close the position."""
        position = self.positions.get(market_id)
        if position is None or position.shares <= 0.0:
            return self._reject("no_position")
        price = book.best_bid
        if price is None or price <= 0.0:
            return self._reject("no_bid")
        if book.bid_size <= 0.0:
            return self._reject("empty_bid")

        requested = position.shares if shares is None else shares
        if requested <= 0.0:
            return self._reject("empty_sell")
        filled = min(requested, position.shares, book.bid_size)
        if filled <= 0.0:
            return self._reject("empty_bid")
        return self._apply_sell(position, price, filled, ts)

    def unrealized(self, market_id: str, book: TopOfBook) -> float:
        """Mark a long on the bid. There is no mark when the bid is missing."""
        position = self.positions.get(market_id)
        if position is None:
            raise KeyError(market_id)
        if book.best_bid is None or book.best_bid <= 0.0:
            raise ValueError("a long is marked on the best bid")
        proceeds = position.shares * book.best_bid
        fee = proceeds * self.fee_rate
        return (proceeds - fee) - position.cost

    def _budget_refusal(self, budget: float) -> Optional[FillResult]:
        if budget <= 0.0:
            return self._reject("empty_budget")
        if budget >= self.cash:
            return self._reject("all_in")
        cap = self.cash * self.max_position_pct
        if budget > cap + 1e-9:
            return self._reject("exceeds_position_cap")
        return None

    def _apply_buy(
        self,
        market_id: str,
        price: float,
        shares: float,
        ts: Optional[datetime],
    ) -> FillResult:
        notional = shares * price
        fees = notional * self.fee_rate
        debit = notional + fees
        if debit > self.cash + 1e-9:
            return self._reject("insufficient_cash")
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
        )
        return FillResult(accepted=True, reason="filled", fill=fill)

    def _apply_sell(
        self,
        position: Position,
        price: float,
        shares: float,
        ts: Optional[datetime],
    ) -> FillResult:
        notional = shares * price
        fees = notional * self.fee_rate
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
        )
        self.fills.append(fill)
        return fill

    def _reject(self, reason: str) -> FillResult:
        return FillResult(accepted=False, reason=reason, fill=None)


def _stamp(ts: Optional[datetime]) -> datetime:
    if ts is None:
        return datetime.now(timezone.utc)
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts
