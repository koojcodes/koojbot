"""Live broker with the paper broker's order methods.

Caps are enforced here even if the sizer asked for more. A dollar-cap
breach reverts that profile to paper and cancels resting orders best
effort. The default client cannot open a socket.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from velocity.live.client import ExchangeError, LiveNetworkDisabled, SigningError
from velocity.live.keys import KeyLoadError
from velocity.live.limits import LiveLimits, load_limits
from velocity.live.mode import halt_present, is_live, write_mode
from velocity.models import TopOfBook
from velocity.paper_broker.broker import Fill, FillResult, Position
from velocity.profiles import KNOWN_PROFILE_NAMES

log = logging.getLogger("velocity.live")

LIVE_STATE_FILE = "live_state.json"
CancelJob = Tuple[str, str]


class CancelReport:
    """What a best-effort cancel managed to do."""

    def __init__(self) -> None:
        self.cancelled: List[str] = []
        self.failed: List[Tuple[str, str]] = []

    @property
    def ok(self) -> bool:
        return not self.failed


def cancel_orders(
    client: object,
    orders: Sequence[CancelJob],
    retries: int = 3,
    pause: Optional[object] = None,
) -> CancelReport:
    """Cancel each order, retrying failures. Never raises, never places."""
    report = CancelReport()
    waiter = pause if pause is not None else _pause
    attempts = max(1, int(retries))
    seen = set()
    for order_id, market_slug in orders:
        if not order_id or order_id in seen:
            continue
        seen.add(order_id)
        done = False
        for attempt in range(attempts):
            try:
                cancel = getattr(client, "cancel_order")
                cancel(order_id, market_slug)
                done = True
                break
            except Exception:
                if attempt + 1 < attempts:
                    waiter(0.05 * (2 ** attempt))
        if done:
            report.cancelled.append(order_id)
        else:
            report.failed.append((order_id, "exchange_error"))
    return report


def read_state_file(path: Path) -> Tuple[str, Optional[dict]]:
    """``missing``, ``ok``, or ``bad`` plus the dict when it parsed."""
    if not path.is_file():
        return "missing", None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError, ValueError):
        return "bad", None
    if not isinstance(data, dict):
        return "bad", None
    return "ok", data


def fresh_state(bankroll: float) -> dict:
    return {
        "cash": float(bankroll),
        "bankroll": float(bankroll),
        "day": "",
        "day_realized": 0.0,
        "positions": {},
        "open_orders": [],
    }


def portfolio_exposure(
    root: Path,
    overlay_profile: str = "",
    overlay_cost: Optional[float] = None,
) -> float:
    """Cost basis of live positions. An unreadable file counts as a full book."""
    total = 0.0
    for name in KNOWN_PROFILE_NAMES:
        if name == overlay_profile and overlay_cost is not None:
            total += max(0.0, overlay_cost)
            continue
        status, data = read_state_file(root / name / LIVE_STATE_FILE)
        if status == "bad":
            total += load_limits(root).max_open_exposure
            continue
        if status != "ok" or data is None:
            continue
        total += _state_cost(data)
    return total


def portfolio_day_loss(
    root: Path,
    day: str,
    overlay_profile: str = "",
    overlay_state: Optional[dict] = None,
) -> float:
    """Sum of per-profile net losses for ``day``. Winners do not offset losers."""
    total = 0.0
    limit = load_limits(root).max_daily_loss_total
    for name in KNOWN_PROFILE_NAMES:
        if name == overlay_profile and overlay_state is not None:
            total += _loss_on(overlay_state, day)
            continue
        status, data = read_state_file(root / name / LIVE_STATE_FILE)
        if status == "bad":
            total += limit
            continue
        if status != "ok" or data is None:
            continue
        total += _loss_on(data, day)
    return total


def tracked_orders(root: Path, profiles: Sequence[str]) -> Tuple[CancelJob, ...]:
    jobs: List[CancelJob] = []
    for name in profiles:
        status, data = read_state_file(root / name / LIVE_STATE_FILE)
        if status != "ok" or data is None:
            continue
        for row in data.get("open_orders") or []:
            if not isinstance(row, dict):
                continue
            order_id = str(row.get("id") or "")
            slug = str(row.get("market_slug") or "")
            if order_id:
                jobs.append((order_id, slug))
    return tuple(jobs)


class LiveBroker:
    """Same buy/sell/short/cover surface as the paper broker, aimed at Polymarket US.

    ``venue`` is accepted so the engine can pass the book it priced. The
    commission on a live fill comes from the exchange, not the paper fee table.
    """

    def __init__(
        self,
        profile: str,
        root: Path,
        client: object,
        limits: Optional[LiveLimits] = None,
    ) -> None:
        self.profile = profile
        self.root = root
        self.client = client
        self.limits = limits if limits is not None else load_limits(root)
        self.max_position_pct = self.limits.max_position_pct
        self.fee_rate = 0.0
        self.fills: List[Fill] = []
        self.titles: Dict[str, str] = {}
        self._positions: Dict[str, Position] = {}
        self._open_orders: List[dict] = []
        self._cash = float(self.limits.starting_bankroll)
        self._day = ""
        self._day_realized = 0.0
        self._broken = False
        self._last_reason = "exchange_error"
        self._flattening = False
        self._load()

    @property
    def cash(self) -> float:
        return self._cash

    @property
    def positions(self) -> Dict[str, Position]:
        return self._positions

    @property
    def open_orders(self) -> Tuple[CancelJob, ...]:
        jobs = []
        for row in self._open_orders:
            order_id = str(row.get("id") or "")
            slug = str(row.get("market_slug") or "")
            if order_id:
                jobs.append((order_id, slug))
        return tuple(jobs)

    def buy(
        self,
        market_id: str,
        budget: float,
        book: TopOfBook,
        ts: Optional[datetime] = None,
        venue: Optional[str] = None,
    ) -> FillResult:
        when = _stamp(ts)
        blocked = self._guard(when)
        if blocked is not None:
            return blocked
        if book.best_ask is None or book.best_ask <= 0.0:
            return self._reject("no_ask")
        if book.ask_size <= 0.0:
            return self._reject("empty_ask")
        sized = self._size_open(budget)
        if isinstance(sized, FillResult):
            return sized
        price = float(book.best_ask)
        shares = min(sized / price, book.ask_size)
        if shares <= 0.0:
            return self._reject("empty_ask")
        notional = shares * price
        blocked = self._risk_open(when, notional)
        if blocked is not None:
            return blocked
        body = _order_body(market_id, "ORDER_INTENT_BUY_LONG", price, shares)
        fill = self._submit(body, yes_price=None)
        if fill is None:
            return self._reject(self._last_reason)
        return self._apply_long_open(market_id, fill[0], fill[1], fill[2], when, market_id)

    def open_short(
        self,
        market_id: str,
        budget: float,
        book: TopOfBook,
        ts: Optional[datetime] = None,
        venue: Optional[str] = None,
    ) -> FillResult:
        when = _stamp(ts)
        blocked = self._guard(when)
        if blocked is not None:
            return blocked
        if market_id in self._positions:
            return self._reject("already_open")
        price = book.best_bid
        if price is None or price <= 0.0 or price >= 1.0:
            return self._reject("no_bid")
        if book.bid_size <= 0.0:
            return self._reject("empty_bid")
        sized = self._size_open(budget)
        if isinstance(sized, FillResult):
            return sized
        room = self._cash / (1.0 - price)
        shares = min(sized / price, book.bid_size, room)
        if shares <= 0.0:
            return self._reject("empty_bid")
        notional = shares * price
        blocked = self._risk_open(when, notional)
        if blocked is not None:
            return blocked
        venue_price = 1.0 - price
        body = _order_body(market_id, "ORDER_INTENT_BUY_SHORT", venue_price, shares)
        fill = self._submit(body, yes_price=price)
        if fill is None:
            return self._reject(self._last_reason)
        return self._apply_short_open(market_id, fill[0], fill[1], fill[2], when)

    def sell(
        self,
        market_id: str,
        book: TopOfBook,
        shares: Optional[float] = None,
        ts: Optional[datetime] = None,
        venue: Optional[str] = None,
    ) -> FillResult:
        when = _stamp(ts)
        blocked = self._guard(when)
        if blocked is not None:
            return blocked
        position = self._positions.get(market_id)
        if position is None or position.shares <= 0.0:
            return self._reject("no_position")
        if position.side == "short":
            return self._reject("short_position")
        price = book.best_bid
        if price is None or price <= 0.0:
            return self._reject("no_bid")
        if book.bid_size <= 0.0:
            return self._reject("empty_bid")
        requested = position.shares if shares is None else shares
        if requested <= 0.0:
            return self._reject("empty_sell")
        qty = min(requested, position.shares, book.bid_size)
        if qty <= 0.0:
            return self._reject("empty_bid")
        body = _order_body(market_id, "ORDER_INTENT_SELL_LONG", price, qty)
        fill = self._submit(body, yes_price=None)
        if fill is None:
            return self._reject(self._last_reason)
        result = self._apply_long_close(position, fill[0], fill[1], fill[2], when)
        self._check_loss_after_close(when)
        return result

    def close_capped(
        self,
        market_id: str,
        book: TopOfBook,
        ts: Optional[datetime] = None,
    ) -> FillResult:
        """Close one position up to the live dollar caps.

        Used by ``live kill --flatten``. It does not require the profile to
        still be marked live, and it does not open the other side. A long
        sell is clipped to ``max_per_bet``. A short cover is also clipped to
        25% of live cash. The unfilled remainder stays on the book.
        """
        when = _stamp(ts)
        if self._broken:
            return self._reject("live_state_unreadable")
        self._roll_day(when)
        if self._profile_loss() >= self.limits.max_daily_loss_profile - 1e-9:
            return self._reject("max_daily_loss")
        total = portfolio_day_loss(
            self.root,
            self._day,
            overlay_profile=self.profile,
            overlay_state=self._snapshot(),
        )
        if total >= self.limits.max_daily_loss_total - 1e-9:
            return self._reject("max_daily_loss_total")
        position = self._positions.get(market_id)
        if position is None or position.shares <= 0.0:
            return self._reject("no_position")
        qty, reason = self._flatten_qty(position, book)
        if qty <= 0.0:
            return self._reject(reason or "max_per_bet")
        self._flattening = True
        try:
            if position.side == "short":
                return self.cover(market_id, book, shares=qty, ts=when)
            return self.sell(market_id, book, shares=qty, ts=when)
        finally:
            self._flattening = False

    def cover(
        self,
        market_id: str,
        book: TopOfBook,
        shares: Optional[float] = None,
        ts: Optional[datetime] = None,
        venue: Optional[str] = None,
    ) -> FillResult:
        when = _stamp(ts)
        blocked = self._guard(when)
        if blocked is not None:
            return blocked
        position = self._positions.get(market_id)
        if position is None or position.shares <= 0.0 or position.side != "short":
            return self._reject("not_short")
        price = book.best_ask
        if price is None or price <= 0.0:
            return self._reject("no_ask")
        if book.ask_size <= 0.0:
            return self._reject("empty_ask")
        requested = position.shares if shares is None else shares
        if requested <= 0.0:
            return self._reject("empty_cover")
        qty = min(requested, position.shares, book.ask_size)
        if qty <= 0.0:
            return self._reject("empty_ask")
        venue_price = 1.0 - price
        body = _order_body(market_id, "ORDER_INTENT_SELL_SHORT", venue_price, qty)
        fill = self._submit(body, yes_price=price)
        if fill is None:
            return self._reject(self._last_reason)
        result = self._apply_cover(position, fill[0], fill[1], fill[2], when)
        self._check_loss_after_close(when)
        return result

    def unrealized(self, market_id: str, book: TopOfBook) -> float:
        position = self._positions.get(market_id)
        if position is None:
            raise KeyError(market_id)
        if position.side == "short":
            if book.best_ask is None or book.best_ask <= 0.0:
                raise ValueError("a short is marked on the best ask")
            cover_notional = position.shares * book.best_ask
            return position.cost - cover_notional
        if book.best_bid is None or book.best_bid <= 0.0:
            raise ValueError("a long is marked on the best bid")
        proceeds = position.shares * book.best_bid
        return proceeds - position.cost

    def _flatten_qty(self, position: Position, book: TopOfBook) -> Tuple[float, str]:
        if position.side == "short":
            price = book.best_ask
            size = book.ask_size
            empty = "no_ask"
        else:
            price = book.best_bid
            size = book.bid_size
            empty = "no_bid"
        if price is None or price <= 0.0 or size <= 0.0:
            return 0.0, empty
        room = self.limits.max_per_bet / price
        reason = "max_per_bet"
        if position.side == "short":
            pct_room = (self._cash * self.limits.max_position_pct) / price
            if pct_room < room:
                room = pct_room
                reason = "exceeds_position_cap"
        qty = min(position.shares, size, room)
        if qty * price > self.limits.max_per_bet + 1e-9:
            qty = self.limits.max_per_bet / price
        if qty <= 1e-9:
            return 0.0, reason
        if qty + 1e-9 >= position.shares:
            return position.shares, ""
        return qty, reason

    def _guard(self, when: datetime) -> Optional[FillResult]:
        if self._broken:
            return self._reject("live_state_unreadable")
        self._roll_day(when)
        if self._flattening:
            return None
        if halt_present(self.root):
            if is_live(self.root, self.profile):
                self._revert("halt_file")
            return self._reject("halt")
        if not is_live(self.root, self.profile):
            return self._reject("paper_mode")
        return None

    def _size_open(self, budget: float) -> object:
        if budget <= 0.0:
            return self._reject("empty_budget")
        if budget > self.limits.max_per_bet + 1e-9:
            self._revert("max_per_bet")
            return self._reject("max_per_bet")
        cap = self._cash * self.limits.max_position_pct
        if budget > cap + 1e-9:
            return self._reject("exceeds_position_cap")
        if budget >= self._cash:
            return self._reject("all_in")
        return budget

    def _risk_open(self, when: datetime, notional: float) -> Optional[FillResult]:
        if notional > self.limits.max_per_bet + 1e-9:
            self._revert("max_per_bet")
            return self._reject("max_per_bet")
        if self._profile_loss() >= self.limits.max_daily_loss_profile - 1e-9:
            self._revert("max_daily_loss")
            return self._reject("max_daily_loss")
        others = portfolio_day_loss(
            self.root,
            self._day,
            overlay_profile=self.profile,
            overlay_state=self._snapshot(),
        )
        if others >= self.limits.max_daily_loss_total - 1e-9:
            self._revert("max_daily_loss_total")
            return self._reject("max_daily_loss_total")
        exposure = portfolio_exposure(
            self.root,
            overlay_profile=self.profile,
            overlay_cost=self._open_cost(),
        )
        if exposure + notional > self.limits.max_open_exposure + 1e-9:
            self._revert("max_open_exposure")
            return self._reject("max_open_exposure")
        return None

    def _check_loss_after_close(self, when: datetime) -> None:
        self._roll_day(when)
        if self._profile_loss() >= self.limits.max_daily_loss_profile - 1e-9:
            self._revert("max_daily_loss")
            return
        total = portfolio_day_loss(
            self.root,
            self._day,
            overlay_profile=self.profile,
            overlay_state=self._snapshot(),
        )
        if total >= self.limits.max_daily_loss_total - 1e-9:
            self._revert("max_daily_loss_total")

    def _submit(
        self,
        body: dict,
        yes_price: Optional[float],
    ) -> Optional[Tuple[float, float, float]]:
        try:
            payload = self.client.place_order(body)  # type: ignore[attr-defined]
        except LiveNetworkDisabled:
            self._last_reason = "live_network_off"
            return None
        except KeyLoadError:
            self._last_reason = "keys_not_available"
            return None
        except (ExchangeError, SigningError):
            self._last_reason = "exchange_error"
            return None
        except Exception:
            log.info("polymarket us order failed")
            self._last_reason = "exchange_error"
            return None
        if not isinstance(payload, dict):
            self._last_reason = "exchange_error"
            return None
        parsed = _parse_fill(payload)
        if parsed is None:
            self._cancel_leftover(str(payload.get("id") or ""), str(body.get("marketSlug") or ""))
            self._last_reason = "no_fill"
            return None
        shares, venue_price, fees, order_id, leftover = parsed
        price = yes_price if yes_price is not None else venue_price
        if leftover and order_id:
            self._cancel_leftover(order_id, str(body.get("marketSlug") or ""))
        return shares, price, fees

    def _cancel_leftover(self, order_id: str, market_slug: str) -> None:
        if not order_id:
            return
        report = cancel_orders(
            self.client,
            ((order_id, market_slug),),
            retries=self.limits.cancel_retries,
        )
        failed = {item[0] for item in report.failed}
        if order_id in failed:
            self._open_orders.append({"id": order_id, "market_slug": market_slug})
            self._save()

    def _revert(self, reason: str) -> CancelReport:
        write_mode(self.root, self.profile, "paper", reason)
        self._save()
        report = cancel_orders(
            self.client,
            self.open_orders,
            retries=self.limits.cancel_retries,
        )
        failed = {order_id for order_id, _reason in report.failed}
        self._open_orders = [
            row for row in self._open_orders if str(row.get("id") or "") in failed
        ]
        self._save()
        if report.failed:
            log.info(
                "could not cancel %s",
                ",".join(order_id for order_id, _reason in report.failed),
            )
        return report

    def _apply_long_open(
        self,
        market_id: str,
        shares: float,
        price: float,
        fees: float,
        when: datetime,
        title: str,
    ) -> FillResult:
        notional = shares * price
        debit = notional + fees
        self._cash -= debit
        existing = self._positions.get(market_id)
        if existing is None or existing.side != "long":
            self._positions[market_id] = Position(
                market_id=market_id,
                shares=shares,
                cost=debit,
                avg_price=price,
                opened_at=when,
                side="long",
            )
        else:
            total_shares = existing.shares + shares
            self._positions[market_id] = Position(
                market_id=market_id,
                shares=total_shares,
                cost=existing.cost + debit,
                avg_price=(existing.avg_price * existing.shares + price * shares) / total_shares,
                opened_at=existing.opened_at,
                side="long",
            )
        self.titles[market_id] = title
        self._save()
        return self._record(market_id, "buy", price, shares, notional, fees, None, when)

    def _apply_short_open(
        self,
        market_id: str,
        shares: float,
        price: float,
        fees: float,
        when: datetime,
    ) -> FillResult:
        notional = shares * price
        fees_used = fees
        credit = notional - fees_used
        self._cash += credit
        self._positions[market_id] = Position(
            market_id=market_id,
            shares=shares,
            cost=credit,
            avg_price=price,
            opened_at=when,
            side="short",
        )
        self.titles[market_id] = market_id
        self._save()
        return self._record(market_id, "short", price, shares, notional, fees_used, None, when)

    def _apply_long_close(
        self,
        position: Position,
        shares: float,
        price: float,
        fees: float,
        when: datetime,
    ) -> FillResult:
        shares = min(shares, position.shares)
        notional = shares * price
        credit = notional - fees
        cost_released = position.cost * (shares / position.shares)
        realized = credit - cost_released
        self._cash += credit
        self._day_realized += realized
        self._reduce(position, shares, cost_released, "long")
        self._save()
        return self._record(
            position.market_id, "sell", price, shares, notional, fees, realized, when
        )

    def _apply_cover(
        self,
        position: Position,
        shares: float,
        price: float,
        fees: float,
        when: datetime,
    ) -> FillResult:
        shares = min(shares, position.shares)
        notional = shares * price
        debit = notional + fees
        credit_released = position.cost * (shares / position.shares)
        realized = credit_released - debit
        self._cash -= debit
        self._day_realized += realized
        self._reduce(position, shares, credit_released, "short")
        self._save()
        return self._record(
            position.market_id, "cover", price, shares, notional, fees, realized, when
        )

    def _reduce(self, position: Position, shares: float, cost_released: float, side: str) -> None:
        remaining = position.shares - shares
        if remaining <= 1e-9:
            self._positions.pop(position.market_id, None)
            self.titles.pop(position.market_id, None)
            return
        self._positions[position.market_id] = Position(
            market_id=position.market_id,
            shares=remaining,
            cost=position.cost - cost_released,
            avg_price=position.avg_price,
            opened_at=position.opened_at,
            side=side,
        )

    def _record(
        self,
        market_id: str,
        side: str,
        price: float,
        shares: float,
        notional: float,
        fees: float,
        realized: Optional[float],
        when: datetime,
    ) -> FillResult:
        fill = Fill(
            fill_id="live_" + uuid.uuid4().hex[:12],
            market_id=market_id,
            side=side,
            price=price,
            shares=shares,
            notional=notional,
            fees=fees,
            cash_after=self._cash,
            realized_pnl=realized,
            ts=when,
        )
        self.fills.append(fill)
        return FillResult(accepted=True, reason="filled", fill=fill)

    def _profile_loss(self) -> float:
        return max(0.0, -self._day_realized)

    def _open_cost(self) -> float:
        return sum(max(0.0, position.cost) for position in self._positions.values())

    def _roll_day(self, when: datetime) -> None:
        day = when.astimezone(timezone.utc).date().isoformat()
        if self._day == day:
            return
        self._day = day
        self._day_realized = 0.0
        self._save()

    def _snapshot(self) -> dict:
        return {"day": self._day, "day_realized": self._day_realized}

    def _reject(self, reason: str) -> FillResult:
        return FillResult(accepted=False, reason=reason, fill=None)

    def _state_path(self) -> Path:
        return self.root / self.profile / LIVE_STATE_FILE

    def _load(self) -> None:
        status, data = read_state_file(self._state_path())
        if status == "bad":
            self._broken = True
            self._cash = 0.0
            return
        if status == "missing" or data is None:
            data = fresh_state(self.limits.starting_bankroll)
        self._cash = float(data.get("cash", self.limits.starting_bankroll))
        self._day = str(data.get("day") or "")
        self._day_realized = float(data.get("day_realized") or 0.0)
        self._open_orders = [
            row for row in (data.get("open_orders") or []) if isinstance(row, dict)
        ]
        positions = data.get("positions") or {}
        if isinstance(positions, dict):
            for market_id, row in positions.items():
                if not isinstance(row, dict):
                    continue
                opened = _parse_time(row.get("opened_at"))
                self._positions[market_id] = Position(
                    market_id=market_id,
                    shares=float(row.get("shares") or 0.0),
                    cost=float(row.get("cost") or 0.0),
                    avg_price=float(row.get("avg_price") or 0.0),
                    opened_at=opened,
                    side=str(row.get("side") or "long"),
                )
                self.titles[market_id] = str(row.get("title") or market_id)
        self._save()

    def _save(self) -> None:
        if self._broken:
            return
        payload = {
            "cash": self._cash,
            "bankroll": self.limits.starting_bankroll,
            "day": self._day,
            "day_realized": self._day_realized,
            "positions": {
                market_id: {
                    "shares": position.shares,
                    "cost": position.cost,
                    "avg_price": position.avg_price,
                    "opened_at": position.opened_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "side": position.side,
                    "title": self.titles.get(market_id, market_id),
                }
                for market_id, position in self._positions.items()
            },
            "open_orders": list(self._open_orders),
        }
        path = self._state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(str(tmp), str(path))


def _order_body(market_id: str, intent: str, price: float, shares: float) -> dict:
    return {
        "marketSlug": market_id,
        "intent": intent,
        "type": "ORDER_TYPE_LIMIT",
        "price": {"value": _money(price), "currency": "USD"},
        "quantity": round(float(shares), 4),
        "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
        "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        "synchronousExecution": True,
        "maxBlockTime": "5",
    }


def _parse_fill(
    payload: dict,
) -> Optional[Tuple[float, float, float, str, bool]]:
    shares = 0.0
    notion = 0.0
    fees = 0.0
    for item in payload.get("executions") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "")
        if kind not in ("EXECUTION_TYPE_FILL", "EXECUTION_TYPE_PARTIAL_FILL"):
            continue
        qty = _float(item.get("lastShares"))
        px = _money_value(item.get("lastPx"))
        if qty > 0.0 and px > 0.0:
            shares += qty
            notion += qty * px
        fees += _money_value(item.get("commissionNotionalCollected"))
    order_id = str(payload.get("id") or "")
    if shares <= 0.0:
        return None
    leaves = _float(payload.get("leavesQuantity"))
    leftover = leaves > 1e-9
    return shares, notion / shares, fees, order_id, leftover


def _state_cost(data: dict) -> float:
    positions = data.get("positions") or {}
    if not isinstance(positions, dict):
        return 0.0
    total = 0.0
    for row in positions.values():
        if isinstance(row, dict):
            total += max(0.0, float(row.get("cost") or 0.0))
    return total


def _loss_on(data: dict, day: str) -> float:
    if str(data.get("day") or "") != day:
        return 0.0
    try:
        realized = float(data.get("day_realized") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, -realized)


def _money(price: float) -> str:
    text = "%.4f" % price
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if "." not in text:
        text = text + ".0"
    return text


def _money_value(amount: object) -> float:
    if isinstance(amount, dict):
        return _float(amount.get("value"))
    return _float(amount)


def _float(value: object) -> float:
    if value is None or value == "":
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _stamp(ts: Optional[datetime]) -> datetime:
    if ts is None:
        return datetime.now(timezone.utc)
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts


def _parse_time(value: object) -> datetime:
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            parsed = datetime.now(timezone.utc)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed
    return datetime.now(timezone.utc)


def _pause(seconds: float) -> None:
    if seconds > 0.0:
        import time

        time.sleep(seconds)
