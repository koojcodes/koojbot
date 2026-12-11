"""Paper resting limit orders. No sockets and no venue clients.

A buy rests at or below the ask and fills only when the ask prints at or
through the limit. A sell rests at or above the bid and fills only when
the bid prints at or through the limit. The fill price is the limit, the
fee is the maker schedule (zero on Polymarket US), and nothing walks the
book or adds a taker penalty.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from velocity.models import TopOfBook


@dataclass
class RestingOrder:
    """One paper limit that has not traded yet."""

    order_id: str
    market_id: str
    venue: str
    side: str
    limit_price: float
    shares: float
    placed_ts: float
    ttl_seconds: float
    reserved_cash: float = 0.0

    def to_dict(self) -> dict:
        return {
            "order_id": self.order_id,
            "market_id": self.market_id,
            "venue": self.venue,
            "side": self.side,
            "limit_price": self.limit_price,
            "shares": self.shares,
            "placed_ts": self.placed_ts,
            "ttl_seconds": self.ttl_seconds,
            "reserved_cash": self.reserved_cash,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "RestingOrder":
        return cls(
            order_id=str(data.get("order_id") or ""),
            market_id=str(data.get("market_id") or ""),
            venue=str(data.get("venue") or ""),
            side=str(data.get("side") or ""),
            limit_price=float(data.get("limit_price") or 0.0),
            shares=float(data.get("shares") or 0.0),
            placed_ts=float(data.get("placed_ts") or 0.0),
            ttl_seconds=float(data.get("ttl_seconds") or 0.0),
            reserved_cash=float(data.get("reserved_cash") or 0.0),
        )


def quote_crosses(order: RestingOrder, book: TopOfBook) -> bool:
    """True when the opposite touch has traded through the resting limit."""
    if order.side == "buy":
        ask = book.best_ask
        return ask is not None and ask > 0.0 and ask <= order.limit_price + 1e-12
    if order.side == "sell":
        bid = book.best_bid
        return bid is not None and bid > 0.0 and bid + 1e-12 >= order.limit_price
    return False


def opposite_size(order: RestingOrder, book: TopOfBook) -> float:
    """Size shown on the side that would hit this resting order."""
    if order.side == "buy":
        if book.asks:
            return max(0.0, book.asks[0].size)
        return max(0.0, book.ask_size)
    if book.bids:
        return max(0.0, book.bids[0].size)
    return max(0.0, book.bid_size)


def limit_is_passive(side: str, limit_price: float, book: TopOfBook) -> bool:
    """A buy must sit strictly below the ask. A sell must sit strictly above the bid."""
    if side == "buy":
        ask = book.best_ask
        if ask is None or ask <= 0.0:
            return False
        return limit_price < ask - 1e-12
    if side == "sell":
        bid = book.best_bid
        if bid is None or bid <= 0.0:
            return False
        return limit_price > bid + 1e-12
    return False


def passive_limit_price(side: str, book: TopOfBook, mode: str) -> Optional[float]:
    """``bid`` joins the touch. ``mid`` rests at the midpoint. Never crosses."""
    bid = book.best_bid or 0.0
    ask = book.best_ask or 0.0
    if bid <= 0.0 or ask <= 0.0 or ask <= bid:
        return None
    if mode == "mid":
        price = (bid + ask) / 2.0
    elif side == "buy":
        price = bid
    else:
        price = ask
    if not limit_is_passive(side, price, book):
        return None
    return price
