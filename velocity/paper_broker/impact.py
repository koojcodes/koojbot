"""Walk a book for a paper fill, or price a liquidity penalty.

Buys take asks, lowest price first. Sells and shorts take bids, highest
price first. A cover is a buy. The volume-weighted price is the fill when
the visible size covers the order. When it does not, or when the side has
a price and no size, the fill is the top of book plus a penalty scaled by
how large the order is versus the visible size and the spread. A side with
no price is not a fill.

Nothing here opens a socket or names a live order.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence, Tuple

from velocity.models import BookLevel, TopOfBook

# Penalty inputs. The same constants price a historical trade whose book
# was never stored. See docs/FILLS_AND_FEES.md.
ASSUMED_SPREAD = 0.02
UNKNOWN_VISIBLE_SHARES = 25.0
MIN_TICK = 0.01
MAX_PENALTY_PER_SHARE = 0.25
MIN_SPREAD = 0.01
NEAR_TOUCH = 0.03
DEPTH_CAP_FRACTION = 0.10
_PRICE_FLOOR = 0.01
_PRICE_CAP = 0.99

FeeFn = Callable[[float, float], float]


@dataclass(frozen=True)
class FillPlan:
    """A paper fill, or a refusal. ``price`` is the volume-weighted fill."""

    accepted: bool
    reason: str
    price: float = 0.0
    shares: float = 0.0
    notional: float = 0.0
    fee: float = 0.0
    touch: float = 0.0
    depth_source: str = ""
    visible_shares: float = 0.0
    spread: float = 0.0
    penalty_per_share: float = 0.0


def _no_fee(_shares: float, _price: float) -> float:
    return 0.0


def quote_mid(book: TopOfBook) -> float:
    """Average of the two tops. One missing side leaves the side that is there."""
    bid = book.best_bid or 0.0
    ask = book.best_ask or 0.0
    if bid > 0.0 and ask > 0.0:
        return (bid + ask) / 2.0
    if bid > 0.0:
        return bid
    if ask > 0.0:
        return ask
    return 0.0


def slippage_cost(
    aggressor: str,
    fill_price: float,
    reference: float,
    shares: float,
) -> float:
    """Dollars the fill gives up versus ``reference``.

    A buy is worse when it pays more than the reference. A sell is worse
    when it receives less. A fill on the favorable side costs nothing.
    """
    if shares <= 0.0 or reference <= 0.0 or fill_price <= 0.0:
        return 0.0
    if aggressor == "buy":
        return max(0.0, (fill_price - reference) * shares)
    return max(0.0, (reference - fill_price) * shares)


def historical_impact_per_share(shares: float) -> float:
    """Extra price, beyond the recorded touch, for a trade with no stored book.

    Assumes a 2-cent spread and 25 shares of visible size. The impact is
    at least one tick and at most 25 cents.
    """
    if shares <= 0.0:
        return 0.0
    raw = ASSUMED_SPREAD * (shares / UNKNOWN_VISIBLE_SHARES)
    if raw < MIN_TICK:
        raw = MIN_TICK
    if raw > MAX_PENALTY_PER_SHARE:
        raw = MAX_PENALTY_PER_SHARE
    return raw


def shares_for_spend(budget: float, price: float, fee_for: FeeFn) -> float:
    """Largest share count whose notional plus fee stays inside ``budget``."""
    if budget <= 0.0 or price <= 0.0:
        return 0.0
    unit = price + fee_for(1.0, price)
    if unit <= 0.0:
        return 0.0
    shares = budget / unit
    for _ in range(8):
        fee = fee_for(shares, price)
        debit = shares * price + fee
        if debit <= budget + 1e-9:
            room = budget - debit
            if room <= 1e-8:
                return shares
            trial = shares + (room / price)
            trial_fee = fee_for(trial, price)
            if trial * price + trial_fee <= budget + 1e-9:
                shares = trial
                continue
            return shares
        if debit <= 0.0:
            return 0.0
        shares *= budget / debit
        if shares <= 0.0:
            return 0.0
    return shares


def _level_pairs(levels: Sequence[BookLevel]) -> List[Tuple[float, float]]:
    return [
        (float(level.price), float(level.size))
        for level in levels
        if level.size > 0.0 and 0.0 < level.price < 1.0
    ]


def has_real_ladder(book: TopOfBook) -> bool:
    """True when either side has a displayed price level, not a bare touch."""
    return bool(_level_pairs(book.bids) or _level_pairs(book.asks))


def near_touch_shares(book: TopOfBook, side: str, band: float = NEAR_TOUCH) -> float:
    """Shares sitting within ``band`` of the top of ``side`` (``bid`` or ``ask``)."""
    if side not in ("bid", "ask"):
        raise ValueError("side must be bid or ask")
    if side == "bid":
        touch = book.best_bid
        levels = _level_pairs(book.bids)
    else:
        touch = book.best_ask
        levels = _level_pairs(book.asks)
    if touch is None or touch <= 0.0:
        return 0.0
    total = 0.0
    for price, size in levels:
        if abs(price - float(touch)) <= band + 1e-9:
            total += size
    return total


def near_touch_dollars(book: TopOfBook, side: str, band: float = NEAR_TOUCH) -> float:
    """Dollar value of the near-touch ladder on ``side``."""
    if side not in ("bid", "ask"):
        raise ValueError("side must be bid or ask")
    if side == "bid":
        touch = book.best_bid
        levels = _level_pairs(book.bids)
    else:
        touch = book.best_ask
        levels = _level_pairs(book.asks)
    if touch is None or touch <= 0.0:
        return 0.0
    total = 0.0
    for price, size in levels:
        if abs(price - float(touch)) <= band + 1e-9:
            total += price * size
    return total


def depth_capped_shares(
    book: TopOfBook,
    side: str,
    requested: float,
    fraction: float = DEPTH_CAP_FRACTION,
    band: float = NEAR_TOUCH,
) -> float:
    """Cap ``requested`` at ``fraction`` of the near-touch ladder.

    ``side`` is ``bid`` for a buy and ``ask`` for a sell. No ladder means
    the cap is zero so the caller skips the market instead of inventing size.
    """
    if requested <= 0.0 or fraction <= 0.0:
        return 0.0
    visible = near_touch_shares(book, side, band)
    if visible <= 0.0:
        return 0.0
    capped = visible * fraction
    if requested < capped:
        return requested
    return capped


def plan_fill(
    book: TopOfBook,
    side: str,
    shares: Optional[float] = None,
    budget: Optional[float] = None,
    fee_for: Optional[FeeFn] = None,
    share_cap: Optional[float] = None,
    allow_penalty: bool = True,
) -> FillPlan:
    """Plan one aggressive paper fill.

    ``side`` is ``buy`` (asks) or ``sell`` (bids). Pass ``shares`` to close
    a known size. Pass ``budget`` to open a dollar-capped order. ``share_cap``
    is an extra ceiling, used so a short can still be bought back.
    """
    if side not in ("buy", "sell"):
        raise ValueError("side must be buy or sell")
    charge = fee_for if fee_for is not None else _no_fee
    levels = _levels(book, side)
    touch = levels[0][0] if levels else _touch(book, side)
    if touch is None or touch <= 0.0:
        return FillPlan(accepted=False, reason="no_ask" if side == "buy" else "no_bid")

    visible = sum(size for _price, size in levels)
    spread = _spread(book)
    if shares is not None:
        target = shares
    elif budget is not None:
        target = shares_for_spend(budget, touch, charge)
    else:
        raise ValueError("plan_fill needs shares or budget")
    if share_cap is not None:
        target = min(target, share_cap)
    if target <= 1e-12:
        reason = "empty_ask" if side == "buy" else "empty_bid"
        return FillPlan(accepted=False, reason=reason, touch=touch, visible_shares=visible)

    if levels and visible + 1e-9 >= target:
        return _from_walk(side, levels, target, budget, charge, touch, visible, spread)
    if not allow_penalty:
        return FillPlan(
            accepted=False,
            reason="no_ladder",
            touch=touch,
            visible_shares=visible,
            spread=spread,
        )
    return _from_penalty(side, target, budget, charge, touch, visible, spread, share_cap)


def _from_walk(
    side: str,
    levels: Sequence[Tuple[float, float]],
    target: float,
    budget: Optional[float],
    charge: FeeFn,
    touch: float,
    visible: float,
    spread: float,
) -> FillPlan:
    shares = target
    if budget is not None:
        for _ in range(4):
            filled, notional = _walk(levels, shares)
            if filled + 1e-9 < shares or filled <= 0.0:
                break
            price = notional / filled
            fee = charge(filled, price)
            if notional + fee <= budget + 1e-8:
                shares = filled
                break
            shrunk = shares_for_spend(budget, price, charge)
            if shrunk <= 1e-12:
                return FillPlan(
                    accepted=False,
                    reason="empty_ask" if side == "buy" else "empty_bid",
                    touch=touch,
                    visible_shares=visible,
                    spread=spread,
                )
            shares = shrunk
    filled, notional = _walk(levels, shares)
    if filled <= 1e-12:
        return FillPlan(
            accepted=False,
            reason="empty_ask" if side == "buy" else "empty_bid",
            touch=touch,
            visible_shares=visible,
            spread=spread,
        )
    price = notional / filled
    fee = charge(filled, price)
    if budget is not None and notional + fee > budget + 1e-6:
        filled = shares_for_spend(budget, price, charge)
        filled, notional = _walk(levels, filled)
        if filled <= 1e-12:
            return FillPlan(
                accepted=False,
                reason="empty_ask" if side == "buy" else "empty_bid",
                touch=touch,
                visible_shares=visible,
                spread=spread,
            )
        price = notional / filled
        fee = charge(filled, price)
    return FillPlan(
        accepted=True,
        reason="filled",
        price=price,
        shares=filled,
        notional=notional,
        fee=fee,
        touch=touch,
        depth_source="book",
        visible_shares=visible,
        spread=spread,
        penalty_per_share=0.0,
    )


def _from_penalty(
    side: str,
    target: float,
    budget: Optional[float],
    charge: FeeFn,
    touch: float,
    visible: float,
    spread: float,
    share_cap: Optional[float],
) -> FillPlan:
    """Top of book plus a penalty. The whole order uses that one price."""
    if visible > 0.0:
        scale = target / visible
        penalty = spread * scale
        if penalty > MAX_PENALTY_PER_SHARE:
            penalty = MAX_PENALTY_PER_SHARE
    else:
        penalty = historical_impact_per_share(target)
        # An observed spread still scales the unknown-depth case. The
        # historical helper assumes two cents; a wider live spread costs more.
        scaled = spread * (target / UNKNOWN_VISIBLE_SHARES)
        if scaled > penalty:
            penalty = scaled
        if penalty > MAX_PENALTY_PER_SHARE:
            penalty = MAX_PENALTY_PER_SHARE
    if side == "buy":
        price = min(_PRICE_CAP, touch + penalty)
    else:
        price = max(_PRICE_FLOOR, touch - penalty)
    if budget is not None:
        shares = shares_for_spend(budget, price, charge)
        if share_cap is not None:
            shares = min(shares, share_cap)
    else:
        shares = target
    if shares <= 1e-12:
        return FillPlan(
            accepted=False,
            reason="empty_ask" if side == "buy" else "empty_bid",
            touch=touch,
            visible_shares=visible,
            spread=spread,
            penalty_per_share=penalty,
        )
    notional = shares * price
    fee = charge(shares, price)
    return FillPlan(
        accepted=True,
        reason="filled",
        price=price,
        shares=shares,
        notional=notional,
        fee=fee,
        touch=touch,
        depth_source="penalty",
        visible_shares=visible,
        spread=spread,
        penalty_per_share=penalty,
    )


def _levels(book: TopOfBook, side: str) -> List[Tuple[float, float]]:
    raw: Sequence[BookLevel] = book.asks if side == "buy" else book.bids
    levels = [
        (float(level.price), float(level.size))
        for level in raw
        if level.size > 0.0 and 0.0 < level.price < 1.0
    ]
    if not levels:
        price = _touch(book, side)
        size = book.ask_size if side == "buy" else book.bid_size
        if price is not None and price > 0.0 and size > 0.0:
            levels = [(float(price), float(size))]
    if side == "buy":
        levels.sort(key=lambda item: item[0])
    else:
        levels.sort(key=lambda item: -item[0])
    return levels


def _touch(book: TopOfBook, side: str) -> Optional[float]:
    price = book.best_ask if side == "buy" else book.best_bid
    if price is None or price <= 0.0:
        return None
    return float(price)


def _spread(book: TopOfBook) -> float:
    bid = book.best_bid or 0.0
    ask = book.best_ask or 0.0
    if bid > 0.0 and ask > bid:
        return ask - bid
    return MIN_SPREAD


def _walk(levels: Sequence[Tuple[float, float]], shares: float) -> Tuple[float, float]:
    remaining = shares
    notional = 0.0
    for price, size in levels:
        if remaining <= 1e-12:
            break
        take = size if size < remaining else remaining
        notional += take * price
        remaining -= take
    filled = shares - remaining
    if filled < 0.0:
        filled = 0.0
    return filled, notional
