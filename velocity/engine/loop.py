"""Paper trading engine loop.

Runs scanner -> signals -> sizing -> paper_broker continuously or once.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from velocity.config import VelocityConfig
from velocity.engine.window import adaptive_window_seconds
from velocity.feeds.base import FeedNotWired
from velocity.models import LiveEvent, MarketCandidate, PricePoint, TopOfBook
from velocity.paper_broker.broker import Fill, PaperBroker
from velocity.paper_broker.broker import Position as BrokerPosition
from velocity.paper_broker.impact import (
    depth_capped_shares,
    has_real_ladder,
    quote_mid,
    slippage_cost,
)
from velocity.paper_broker.limits import RestingOrder, passive_limit_price
from velocity.persistence.store import (
    OpenPosition,
    PaperState,
    TradeRecord,
    append_trade_log,
    compute_daily_summary,
    load_state,
    save_daily_summary,
    save_state,
)
from velocity.profiles import ProfileSpec, budget_window_start, velocity_config_for
from velocity.scanner.rank import RankedMarket, rank_markets
from velocity.feeds.polymarket_us import is_game_winner_type
from velocity.signals.conviction import entry_block_reason
from velocity.signals.exits import choose_exit
from velocity.signals.fade import detect_overreaction
from velocity.signals.venue_lag import best_reference, lag_side, markout
from velocity.sizing.adaptive import AdaptiveSizer, ClosedTradeRecord

_NAME_STOP = {
    "will",
    "wins",
    "game",
    "over",
    "under",
    "more",
    "with",
    "from",
    "that",
    "this",
    "home",
    "away",
    "team",
    "score",
    "live",
}


def _quote_for_missing_market(trade: "OpenTrade", price: float) -> MarketCandidate:
    """A one-sided paper quote so a vanished market can still be closed."""
    return MarketCandidate(
        market_id=trade.market_id,
        venue=trade.venue,
        title=trade.title,
        category="sports",
        bid_depth_dollars=price * trade.shares,
        ask_depth_dollars=price * trade.shares,
        volume_dollars=0.0,
        price_velocity=0.0,
        last_update_age_seconds=0.0,
        seconds_to_resolution=None,
        is_live=False,
        hit_probability=0.5,
        expected_return=0.01,
        book=TopOfBook(
            best_bid=price,
            best_ask=price,
            bid_size=trade.shares,
            ask_size=trade.shares,
        ),
    )


def _live_names(events: Sequence[LiveEvent]) -> List[str]:
    """Distinct team-name tokens from games currently in progress."""
    names: List[str] = []
    seen = set()
    for event in events:
        for part in (event.home, event.away):
            for token in part.replace("-", " ").split():
                word = token.strip(".,").lower()
                if len(word) < 4 or word in _NAME_STOP or word in seen:
                    continue
                seen.add(word)
                names.append(word)
    return names


@dataclass
class CycleResult:
    """Result of a single engine cycle."""

    timestamp: datetime
    candidates_found: int
    candidates_qualified: int
    trade_opened: Optional[str]
    trades_closed: List[str]
    errors: List[str]
    ranked: Tuple[RankedMarket, ...] = ()
    rejections: Dict[str, int] = field(default_factory=dict)
    note: str = ""


@dataclass
class Observation:
    """One shared read of the books and the sports tape.

    Profiles decide from this. They do not fetch it again.
    """

    candidates: List[MarketCandidate] = field(default_factory=list)
    events: List[LiveEvent] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


@dataclass
class OpenTrade:
    """Tracking info for an open paper trade."""

    market_id: str
    venue: str
    title: str
    side: str
    shares: float
    cost: float
    entry_price: float
    opened_at: datetime
    window_seconds: float
    signal_ts: float
    price_history: List[PricePoint]
    decision_latency_ms: Optional[float] = None
    fade_anchor: Optional[float] = None
    fade_extreme: Optional[float] = None
    mid_at_entry: float = 0.0
    fill_entry_price: float = 0.0
    entry_slippage_cost: float = 0.0
    entry_fee: float = 0.0
    entry_depth_source: str = ""


class VelocityEngine:
    """Paper trading engine that runs the full loop."""

    def __init__(
        self,
        config: Optional[VelocityConfig] = None,
        state_dir: Optional[Path] = None,
        profile: Optional[ProfileSpec] = None,
        allow_live: bool = False,
    ) -> None:
        if profile is not None and config is None:
            config = velocity_config_for(profile)
        self.config = config if config is not None else VelocityConfig()
        if self.config.paper_only is not True:
            raise ValueError("velocity engine is paper-only")
        if profile is not None and profile.paper_only is not True:
            raise ValueError("velocity engine is paper-only")

        self.profile = profile
        self._allow_live = bool(allow_live)
        self._state_dir = state_dir
        self._state: Optional[PaperState] = None
        self._sizer: Optional[AdaptiveSizer] = None
        self._broker: Optional[PaperBroker] = None
        self._open_trades: Dict[str, OpenTrade] = {}
        self._tapes: Dict[str, List[PricePoint]] = {}
        self._event_state: Dict[str, Dict[str, object]] = {}
        self._fresh_names: List[str] = []
        self._cycle_note = ""
        self._live = None
        self._live_client = None
        self._live_ids = set()

        self._polymarket_feed = None
        self._polymarket_us_feed = None
        self._kalshi_feed = None
        self._sports_feed = None

        self._running = False
        self._cycle_count = 0
        self._last_candidates: List[MarketCandidate] = []
        self._shadows: Dict[str, dict] = {}
        self._rest_meta: Dict[str, Tuple[Optional[float], Optional[float]]] = {}
        self._cycle_closes: List[str] = []

    def _init_state(self) -> None:
        """Initialize or restore state from disk."""
        if self._state is not None:
            return

        from velocity.persistence.store import state_file_exists

        existed = state_file_exists(self._state_dir)
        self._state = load_state(self._state_dir)
        if not existed:
            start = self.config.sizing.starting_bankroll
            self._state.bankroll = start
            self._state.peak = start
            self._state.cash = start
            self._state.day_start_bankroll = start
            self._state.stake = self.config.sizing.base_size
            self._state.starting_bankroll = start

        self._sizer = AdaptiveSizer(self.config.sizing)
        self._sizer.bankroll = self._state.bankroll
        self._sizer.peak = self._state.peak
        self._sizer.size = self._state.stake
        self._sizer.day_start = self._state.day_start_bankroll
        self._sizer.halted = self._state.halted
        self._sizer._halved_at_200 = self._state.halved_at_200
        self._sizer._trades = [
            ClosedTradeRecord(gross_pnl=net, fees=0.0, net_pnl=net)
            for net in self._state.net_pnls
        ]

        open_cost = sum(pos.cost for pos in self._state.positions.values())
        cash = self._state.cash
        if cash <= 0.0:
            cash = max(0.01, self._state.bankroll - open_cost)
        self._broker = PaperBroker(
            cash=max(cash, 0.01),
            fee_rate=self.config.fee_rate,
            max_position_pct=self.config.sizing.max_position_pct,
            paper_only=True,
        )

        for market_id, pos in self._state.positions.items():
            opened = datetime.fromisoformat(pos.opened_at)
            self._broker.positions[market_id] = BrokerPosition(
                market_id=market_id,
                shares=pos.shares,
                cost=pos.cost,
                avg_price=pos.avg_price,
                opened_at=opened,
                side=pos.side or "long",
            )
            self._open_trades[market_id] = OpenTrade(
                market_id=market_id,
                venue=pos.venue,
                title=pos.title,
                shares=pos.shares,
                cost=pos.cost,
                entry_price=pos.avg_price,
                opened_at=opened,
                window_seconds=self._restored_hold(),
                signal_ts=opened.timestamp(),
                price_history=[],
                side=pos.side or "long",
                fade_anchor=pos.fade_anchor,
                fade_extreme=pos.fade_extreme,
                mid_at_entry=pos.mid_at_entry,
                fill_entry_price=pos.fill_entry_price or pos.avg_price,
                entry_slippage_cost=pos.entry_slippage_cost,
                entry_fee=pos.entry_fee,
                entry_depth_source=pos.entry_depth_source,
            )
        if self._broker is not None:
            for raw in self._state.resting_orders:
                order = RestingOrder.from_dict(raw)
                if not order.order_id or not order.market_id:
                    continue
                self._broker.resting.append(order)
                self._broker._reserved += max(0.0, order.reserved_cash)

    def _save_state(self) -> None:
        """Persist current state to disk."""
        if self._state is None or self._sizer is None:
            return

        self._state.bankroll = self._sizer.bankroll
        self._state.peak = self._sizer.peak
        self._state.stake = self._sizer.size
        self._state.day_start_bankroll = self._sizer.day_start
        self._state.halted = self._sizer.halted
        self._state.halved_at_200 = self._sizer._halved_at_200
        self._state.closed_count = len(self._sizer._trades)
        self._state.net_pnls = self._sizer.nets()
        if self.profile is not None:
            self._state.profile = self.profile.name
        if self._broker is not None:
            self._state.cash = self._broker.cash
            self._state.resting_orders = [order.to_dict() for order in self._broker.resting]

            self._state.positions = {
            mid: OpenPosition(
                market_id=mid,
                venue=t.venue,
                title=t.title,
                shares=t.shares,
                cost=t.cost,
                avg_price=t.entry_price,
                opened_at=t.opened_at.isoformat(),
                side=t.side,
                fade_anchor=t.fade_anchor,
                fade_extreme=t.fade_extreme,
                mid_at_entry=t.mid_at_entry,
                fill_entry_price=t.fill_entry_price,
                entry_slippage_cost=t.entry_slippage_cost,
                entry_fee=t.entry_fee,
                entry_depth_source=t.entry_depth_source,
            )
            for mid, t in self._open_trades.items()
            if mid not in self._live_ids
        }

        save_state(self._state, self._state_dir)

    async def _init_feeds(self) -> List[str]:
        """Initialize feed clients. Returns list of errors."""
        errors: List[str] = []

        try:
            from velocity.feeds.polymarket import PolymarketMarketFeed
            self._polymarket_feed = PolymarketMarketFeed()
        except (ImportError, FeedNotWired) as e:
            errors.append(f"Polymarket feed unavailable: {e}")

        try:
            from velocity.feeds.polymarket_us import PolymarketUSMarketFeed
            self._polymarket_us_feed = PolymarketUSMarketFeed()
        except (ImportError, FeedNotWired) as e:
            errors.append("Polymarket US feed unavailable: %s" % e)

        try:
            from velocity.feeds.kalshi import KalshiMarketFeed
            self._kalshi_feed = KalshiMarketFeed()
        except (ImportError, FeedNotWired) as e:
            errors.append(f"Kalshi feed unavailable: {e}")

        try:
            from velocity.feeds.sports import SportsFeed
            self._sports_feed = SportsFeed()
        except (ImportError, FeedNotWired) as e:
            errors.append(f"Sports feed unavailable: {e}")

        return errors

    async def _close_feeds(self) -> None:
        """Close all feed clients."""
        if self._polymarket_feed:
            await self._polymarket_feed.close()
        if self._polymarket_us_feed:
            await self._polymarket_us_feed.close()
        if self._kalshi_feed:
            await self._kalshi_feed.close()
        if self._sports_feed:
            await self._sports_feed.close()

    async def _fetch_candidates(self, now: datetime) -> Tuple[List[MarketCandidate], List[str]]:
        """Fetch candidates from all available feeds."""
        candidates: List[MarketCandidate] = []
        errors: List[str] = []

        if self._polymarket_feed:
            try:
                poly_candidates = await self._polymarket_feed.snapshots(now)
                candidates.extend(poly_candidates)
            except Exception as e:
                errors.append(f"Polymarket fetch error: {e}")

        if self._polymarket_us_feed:
            try:
                us_candidates = await self._polymarket_us_feed.snapshots(now)
                candidates.extend(us_candidates)
            except Exception as e:
                errors.append("Polymarket US fetch error: %s" % e)

        if self._kalshi_feed:
            try:
                kalshi_candidates = await self._kalshi_feed.snapshots(now)
                candidates.extend(kalshi_candidates)
            except Exception as e:
                errors.append(f"Kalshi fetch error: {e}")

        return candidates, errors

    async def _fetch_events(self, now: datetime, errors: List[str]) -> List[LiveEvent]:
        """Read live games once. An empty feed is not an error."""
        if self._sports_feed is None:
            return []
        try:
            return list(await self._sports_feed.live_events(now))
        except Exception as exc:
            errors.append("Sports fetch error: %s" % exc)
            return []

    def _apply_live_marks(
        self,
        candidates: Sequence[MarketCandidate],
        events: Sequence[LiveEvent],
    ) -> List[MarketCandidate]:
        """Flag candidates whose title matches a game currently listed as live."""
        names = _live_names(events)
        if not names:
            return list(candidates)
        marked: List[MarketCandidate] = []
        for candidate in candidates:
            text = candidate.title.lower()
            if any(name in text for name in names):
                marked.append(replace(candidate, is_live=True))
            else:
                marked.append(candidate)
        return marked

    async def gather(self, now: datetime, errors: Optional[List[str]] = None) -> Observation:
        """Fetch books and games once so several profiles can share them."""
        found: List[str] = list(errors or [])
        candidates, fetch_errors = await self._fetch_candidates(now)
        found.extend(fetch_errors)
        events = await self._fetch_events(now, found)
        return Observation(candidates=candidates, events=events, errors=found)

    def _check_day_rollover(self, now: datetime) -> None:
        """Handle day rollover for daily halt and summary."""
        if self._state is None or self._sizer is None:
            return

        today = now.date().isoformat()
        if self._state.current_day and self._state.current_day != today:
            summary = compute_daily_summary(
                self._state,
                self._state.current_day,
                self._state.day_start_bankroll,
            )
            self._state.daily_summaries.append(summary)
            save_daily_summary(summary, self._state_dir)

            self._sizer.roll_day()
            self._state.day_start_bankroll = self._sizer.bankroll
            self._state.halted = False

        self._state.current_day = today

    async def _check_exits(
        self,
        now: datetime,
        candidates: Sequence[MarketCandidate],
    ) -> List[str]:
        """Check for exit conditions on open trades and close them."""
        if self.profile is not None and self.profile.settle_at_expiry:
            return []
        if self._broker is None or self._sizer is None or self._state is None:
            return []

        now_ts = now.timestamp()
        closed_ids: List[str] = []
        candidate_map = {c.market_id: c for c in candidates}

        for market_id, trade in list(self._open_trades.items()):
            broker = self._broker_for(market_id)
            if broker is None:
                continue
            candidate = candidate_map.get(market_id)
            if candidate is None:
                hold_for = trade.window_seconds
                if self.profile is not None and self.profile.min_hold_seconds > 0.0:
                    hold_for = max(hold_for, self.profile.min_hold_seconds)
                if now_ts < trade.opened_at.timestamp() + hold_for:
                    continue
                last_price = trade.price_history[-1].price if trade.price_history else trade.entry_price
                if last_price <= 0.0:
                    continue
                quote = _quote_for_missing_market(trade, last_price)
                if trade.side == "short":
                    result = broker.cover(
                        market_id,
                        quote.book,
                        ts=now,
                        venue=trade.venue,
                        allow_penalty=not self._skip_penalty(),
                    )
                else:
                    result = broker.sell(
                        market_id,
                        quote.book,
                        ts=now,
                        venue=trade.venue,
                        allow_penalty=not self._skip_penalty(),
                    )
                if result.accepted and result.fill is not None:
                    self._book_close(trade, result.fill, "window_end", now, quote.book)
                    closed_ids.append(market_id)
                continue

            mark = _exit_price(trade, candidate)
            trade.price_history.append(PricePoint(ts=now_ts, price=mark))

            try:
                unrealized = broker.unrealized(market_id, candidate.book)
            except (KeyError, ValueError):
                continue

            use_reversal = True if self.profile is None else self.profile.use_reversal_exit
            fade_fraction = None
            if self.profile is not None and trade.fade_anchor is not None:
                fade_fraction = self.profile.fade_retrace_fraction
            exit_reason = choose_exit(
                now=now_ts,
                entered_at=trade.opened_at.timestamp(),
                window_seconds=trade.window_seconds,
                unrealized_pnl=unrealized,
                cost=trade.cost,
                stop_fraction=self.config.window.hard_stop_fraction,
                prices=trade.price_history,
                side=trade.side,
                retrace_threshold=self.config.window.retrace_threshold,
                use_reversal=use_reversal,
                fade_anchor=trade.fade_anchor,
                fade_extreme=trade.fade_extreme,
                fade_fraction=fade_fraction,
            )

            if exit_reason is None:
                continue
            # A hard stop still fires immediately. Reversal and the time
            # stop wait out the minimum hold so one noisy print cannot
            # round-trip the position.
            if exit_reason != "hard_stop" and self._inside_min_hold(trade, now_ts):
                continue

            if trade.side == "short":
                result = broker.cover(
                    market_id,
                    candidate.book,
                    ts=now,
                    venue=trade.venue,
                    allow_penalty=not self._skip_penalty(),
                )
            else:
                result = broker.sell(
                    market_id,
                    candidate.book,
                    ts=now,
                    venue=trade.venue,
                    allow_penalty=not self._skip_penalty(),
                )
            if not result.accepted or result.fill is None:
                continue

            self._book_close(trade, result.fill, exit_reason, now, candidate.book)
            closed_ids.append(market_id)

        return closed_ids

    def _book_close(
        self,
        trade: OpenTrade,
        fill: Fill,
        exit_reason: str,
        now: datetime,
        book: TopOfBook,
    ) -> None:
        """Record a paper close, update the sizer, and drop the open trade.

        ``net_pnl`` is the cash result. The fill prices already include the
        book walk or the liquidity penalty, and both fees are in that cash.
        """
        if self._state is None or self._sizer is None:
            return
        if trade.market_id in self._live_ids:
            broker = self._live
            still_open = broker is not None and trade.market_id in broker.positions
            if not still_open:
                self._live_ids.discard(trade.market_id)
                self._open_trades.pop(trade.market_id, None)
            return
        net_pnl = fill.realized_pnl or 0.0
        fraction = (fill.shares / trade.shares) if trade.shares else 1.0
        entry_fee = trade.entry_fee * fraction
        exit_fee = fill.fees
        fees = entry_fee + exit_fee
        gross_pnl = net_pnl + fees
        aggressor = "buy" if trade.side == "short" else "sell"
        exit_reference = quote_mid(book)
        exit_slip = slippage_cost(aggressor, fill.price, exit_reference, fill.shares)
        if trade.entry_depth_source == "penalty" or fill.depth_source == "penalty":
            depth_source = "penalty"
        elif trade.entry_depth_source == "book" or fill.depth_source == "book":
            depth_source = "book"
        else:
            depth_source = fill.depth_source or trade.entry_depth_source
        record = TradeRecord(
            trade_id=uuid.uuid4().hex[:12],
            market_id=trade.market_id,
            venue=trade.venue,
            title=trade.title,
            side=trade.side,
            entry_price=trade.entry_price,
            exit_price=fill.price,
            shares=fill.shares,
            cost=trade.cost * fraction,
            proceeds=fill.notional,
            gross_pnl=gross_pnl,
            fees=fees,
            net_pnl=net_pnl,
            entry_ts=trade.opened_at.isoformat(),
            exit_ts=now.isoformat(),
            exit_reason=exit_reason,
            decision_latency_ms=trade.decision_latency_ms,
            mid_at_entry=trade.mid_at_entry,
            fill_entry_price=trade.fill_entry_price or trade.entry_price,
            entry_slippage_cost=trade.entry_slippage_cost * fraction,
            mid_at_exit=exit_reference,
            fill_exit_price=fill.price,
            exit_slippage_cost=exit_slip,
            entry_fee=entry_fee,
            exit_fee=exit_fee,
            depth_source=depth_source,
        )
        self._state.trade_history.append(record)
        append_trade_log(record, self._state_dir)
        self._sizer.record_close(gross_pnl, fees)
        self._open_trades.pop(trade.market_id, None)
        self._cycle_closes.append(trade.market_id)

    async def _try_open_trade(
        self,
        now: datetime,
        ranked: Sequence[RankedMarket],
    ) -> Optional[str]:
        """Try to open a new trade from ranked candidates."""
        if self._broker is None or self._sizer is None:
            return None
        if self.profile is not None:
            return await self._open_for_profile(now, ranked)

        if self._open_trades:
            return None

        decision = self._sizer.decide()
        if not decision.allowed or decision.size <= 0:
            return None

        for rm in ranked:
            candidate = rm.candidate
            if candidate.market_id in self._open_trades:
                continue

            if candidate.book.best_ask is None or candidate.book.best_ask <= 0:
                continue

            cap = self._broker.cash * self.config.sizing.max_position_pct
            budget = min(decision.size, cap * 0.999)
            if budget <= 0.0 or budget >= self._broker.cash:
                continue
            result = self._broker.buy(
                candidate.market_id,
                budget,
                candidate.book,
                ts=now,
                venue=candidate.venue,
            )

            if not result.accepted or result.fill is None:
                continue

            fill = result.fill
            window_secs = adaptive_window_seconds(
                candidate.is_live,
                candidate.price_velocity,
                self.config.window,
            )
            latency_ms = None
            if candidate.move_at is not None:
                latency_ms = max(0.0, (now.timestamp() - candidate.move_at) * 1000.0)
            reference, slip = _entry_slip(candidate.book, fill, "buy")

            self._open_trades[candidate.market_id] = OpenTrade(
                market_id=candidate.market_id,
                venue=candidate.venue,
                title=candidate.title,
                side="long",
                shares=fill.shares,
                cost=fill.notional + fill.fees,
                entry_price=fill.price,
                opened_at=now,
                window_seconds=window_secs,
                signal_ts=now.timestamp(),
                price_history=[PricePoint(ts=now.timestamp(), price=fill.price)],
                decision_latency_ms=latency_ms,
                mid_at_entry=reference,
                fill_entry_price=fill.price,
                entry_slippage_cost=slip,
                entry_fee=fill.fees,
                entry_depth_source=fill.depth_source,
            )

            return candidate.market_id

        return None

    def _velocity_root(self) -> Path:
        from velocity.persistence.store import DEFAULT_STATE_DIR
        from velocity.profiles import KNOWN_PROFILE_NAMES

        if self._state_dir is None:
            return DEFAULT_STATE_DIR
        if self._state_dir.name in KNOWN_PROFILE_NAMES:
            return self._state_dir.parent
        return self._state_dir

    def _routing_live(self) -> bool:
        """True only when this process was started with ``run --live`` and the mode file says live.

        ``run --paper`` leaves ``allow_live`` false and does not read the mode file.
        """
        if not self._allow_live or self.profile is None:
            return False
        from velocity.live.mode import is_live

        return is_live(self._velocity_root(), self.profile.name)

    def _enforce_halt(self) -> str:
        from velocity.live.mode import enforce_halt

        name = self.profile.name if self.profile is not None else ""
        return enforce_halt(self._velocity_root(), name)

    def _ensure_live_broker(self):
        if self._live is not None:
            return self._live
        from velocity.live.broker import LiveBroker
        from velocity.live.client import build_client

        client = self._live_client
        if client is None:
            client = build_client(allow_network=True)
        name = self.profile.name if self.profile is not None else ""
        self._live = LiveBroker(profile=name, root=self._velocity_root(), client=client)
        return self._live

    def _active_open_broker(self):
        if self._routing_live():
            return self._ensure_live_broker()
        return self._broker

    def _broker_for(self, market_id: str):
        if market_id in self._live_ids:
            if not self._routing_live():
                return None
            return self._ensure_live_broker()
        return self._broker

    def _hydrate_live_positions(self) -> None:
        if not self._routing_live():
            return
        broker = self._ensure_live_broker()
        for market_id, pos in broker.positions.items():
            self._live_ids.add(market_id)
            if market_id in self._open_trades:
                continue
            self._open_trades[market_id] = OpenTrade(
                market_id=market_id,
                venue="polymarket_us",
                title=broker.titles.get(market_id, market_id),
                side=pos.side,
                shares=pos.shares,
                cost=pos.cost,
                entry_price=pos.avg_price,
                opened_at=pos.opened_at,
                window_seconds=self._restored_hold(),
                signal_ts=pos.opened_at.timestamp(),
                price_history=[],
            )

    async def step(
        self,
        now: Optional[datetime] = None,
        observation: Optional[Observation] = None,
    ) -> CycleResult:
        """Run one cycle of the trading loop.

        Pass ``observation`` to reuse a scan another profile already fetched.
        """
        if now is None:
            now = datetime.now(timezone.utc)

        self._init_state()
        self._cycle_note = ""
        halt_note = ""
        if self._allow_live:
            halt_note = self._enforce_halt()
            self._hydrate_live_positions()
        errors: List[str] = []

        if observation is None:
            if self._polymarket_feed is None and self._kalshi_feed is None:
                feed_errors = await self._init_feeds()
                errors.extend(feed_errors)
            self._check_day_rollover(now)
            gathered = await self.gather(now, errors)
            candidates = gathered.candidates
            events = gathered.events
            errors = gathered.errors
        else:
            self._check_day_rollover(now)
            candidates = list(observation.candidates)
            events = list(observation.events)
            errors.extend(observation.errors)

        self._remember_events(events, now)
        candidates = self._apply_live_marks(candidates, events)
        self._last_candidates = list(candidates)
        self._record_tape(candidates, now)
        self._cycle_closes = []

        closed_ids = await self._check_exits(now, candidates)
        filled_now = self._poll_resting(now, candidates)

        scan_result = rank_markets(candidates, self.config.scanner)
        rejections = dict(Counter(item.reason for item in scan_result.rejected))

        trade_opened = filled_now or await self._try_open_trade(now, scan_result.selected)
        for market_id in self._cycle_closes:
            if market_id not in closed_ids:
                closed_ids.append(market_id)

        self._save_state()
        self._cycle_count += 1
        if halt_note:
            if self._cycle_note:
                self._cycle_note = "%s; %s" % (halt_note, self._cycle_note)
            else:
                self._cycle_note = halt_note

        return CycleResult(
            timestamp=now,
            candidates_found=len(candidates),
            candidates_qualified=len(scan_result.selected),
            trade_opened=trade_opened,
            trades_closed=closed_ids,
            errors=errors,
            ranked=scan_result.selected,
            rejections=rejections,
            note=self._cycle_note,
        )

    async def run(
        self,
        poll_interval: float = 30.0,
        max_cycles: Optional[int] = None,
    ) -> None:
        """Run the paper trading loop continuously."""
        self._running = True
        self._init_state()

        feed_errors = await self._init_feeds()
        for err in feed_errors:
            print(f"[WARN] {err}")

        try:
            cycle = 0
            while self._running:
                if max_cycles is not None and cycle >= max_cycles:
                    break

                result = await self.step()
                cycle += 1

                label = self.profile.name if self.profile is not None else "velocity"
                status = (
                    f"[{result.timestamp.strftime('%H:%M:%S')}] {label} "
                    f"Candidates: {result.candidates_found} -> {result.candidates_qualified} qualified"
                )
                if result.ranked:
                    top = result.ranked[0]
                    status += " | Top: %s (%.2f)" % (
                        top.candidate.title[:48],
                        top.sweet_spot,
                    )
                if result.trade_opened:
                    status += " | Opened: %s" % result.trade_opened
                if result.trades_closed:
                    status += f" | Closed: {', '.join(result.trades_closed)}"
                if result.note and not result.trade_opened:
                    status += " | %s" % result.note
                if self._sizer:
                    status += f" | Bankroll: ${self._sizer.bankroll:.2f}"
                if self._routing_live():
                    status += " | LIVE"

                print(status)

                for err in result.errors:
                    print(f"  [ERROR] {err}")

                if self._running and (max_cycles is None or cycle < max_cycles):
                    await asyncio.sleep(poll_interval)

        finally:
            self._running = False
            await self._close_feeds()
            self._save_state()

    def stop(self) -> None:
        """Signal the loop to stop."""
        self._running = False

    def get_state_summary(self) -> Dict:
        """Return current state for display."""
        self._init_state()
        if self._sizer is None or self._state is None:
            return {}

        return {
            "profile": self.profile.name if self.profile is not None else "",
            "bankroll": self._sizer.bankroll,
            "cash": self._broker.cash if self._broker is not None else self._state.cash,
            "peak": self._sizer.peak,
            "stake": self._sizer.size,
            "closed_trades": len(self._sizer._trades),
            "open_positions": len(self._open_trades),
            "halted": self._sizer.halted,
            "current_day": self._state.current_day,
            "expectancy": self._sizer.expectancy(),
        }

    def _restored_hold(self) -> float:
        if (
            self.profile is not None
            and self.profile.thesis_hold
            and self.profile.max_hold_seconds is not None
        ):
            return self.profile.max_hold_seconds
        if self.profile is not None and self.profile.hold_seconds is not None:
            return self.profile.hold_seconds
        return self.config.window.base_seconds

    def _inside_min_hold(self, trade: OpenTrade, now_ts: float) -> bool:
        if self.profile is None or self.profile.min_hold_seconds <= 0.0:
            return False
        return now_ts < trade.opened_at.timestamp() + self.profile.min_hold_seconds

    def _record_tape(self, candidates: Sequence[MarketCandidate], now: datetime) -> None:
        """Keep a short price tape so fade can see a move across cycles."""
        now_ts = now.timestamp()
        horizon = 30.0 * 60.0
        if self.profile is not None:
            horizon = max(horizon, self.profile.fade_lookback_seconds, self.profile.budget_seconds)
        for candidate in candidates:
            price = _tape_price(candidate)
            if price is None or price <= 0.0:
                continue
            tape = self._tapes.setdefault(candidate.market_id, [])
            tape.append(PricePoint(ts=now_ts, price=price))
            cutoff = now_ts - horizon
            if len(tape) > 200:
                self._tapes[candidate.market_id] = [
                    point for point in tape if point.ts >= cutoff
                ]

    def _remember_events(self, events: Sequence[LiveEvent], now: datetime) -> None:
        """Remember score changes so sniper can require a fresh live event."""
        if self.profile is None or not self.profile.sniper:
            self._fresh_names = []
            return
        now_ts = now.timestamp()
        horizon = self.profile.fresh_event_seconds
        fresh: List[str] = []
        for event in events:
            if not event.is_live:
                continue
            score = (event.home_score, event.away_score)
            previous = self._event_state.get(event.event_id)
            changed_at = None
            if previous is not None:
                changed_at = previous.get("changed_at")
                prior_score = previous.get("score")
                if (
                    score != prior_score
                    and score != (None, None)
                    and prior_score != (None, None)
                ):
                    changed_at = now_ts
            self._event_state[event.event_id] = {"score": score, "changed_at": changed_at}
            names = _event_names(event)
            if changed_at is not None and 0.0 <= now_ts - float(changed_at) <= horizon:
                fresh.extend(names)
            if (
                event.start_time is not None
                and 0.0 <= now_ts - event.start_time <= horizon
            ):
                fresh.extend(names)
        self._fresh_names = fresh

    def _roll_budget(self, now: datetime) -> None:
        spec = self.profile
        state = self._state
        if spec is None or state is None:
            return
        start = budget_window_start(now.timestamp(), spec.budget_seconds)
        if state.budget_window_start != start:
            state.budget_window_start = start
            state.entries_this_window = 0
            state.watched_market_id = ""
            state.watched_score = 0.0

    async def _open_for_profile(
        self,
        now: datetime,
        ranked: Sequence[RankedMarket],
    ) -> Optional[str]:
        spec = self.profile
        state = self._state
        sizer = self._sizer
        if spec is None or state is None or sizer is None:
            return None
        if spec.settle_at_expiry:
            self._cycle_note = "paper runner"
            return None
        self._roll_budget(now)
        decision = sizer.decide()
        if not decision.allowed:
            self._cycle_note = decision.reason
            return None
        if self._paper_strategy_blocked():
            return None
        # Quoting and shadowing are not new taker entries. A full inventory
        # still has to be reduced or flattened.
        if spec.shadow:
            return self._shadow_lag(now)
        if spec.quote_both:
            return await self._quote_spread(now)
        if state.entries_this_window >= spec.max_entries:
            self._cycle_note = "window budget used"
            return None
        if len(self._open_trades) >= spec.max_open:
            self._cycle_note = "max open"
            return None
        if spec.fade:
            opened = await self._open_fade(now, ranked)
            return opened

        chosen = self._select_momentum(now, ranked)
        if chosen is None:
            return None
        return await self._open_long(now, chosen)

    def _select_momentum(
        self,
        now: datetime,
        ranked: Sequence[RankedMarket],
    ) -> Optional[RankedMarket]:
        spec = self.profile
        state = self._state
        if spec is None or state is None:
            return None
        if spec.conviction:
            return self._select_conviction(now, ranked)
        qualified = [
            item
            for item in ranked
            if item.sweet_spot + 1e-12 >= spec.min_score
            and item.candidate.market_id not in self._open_trades
        ]
        if spec.sniper:
            return self._select_sniper(ranked)
        if spec.defer_for_best:
            return self._select_deferred(now, qualified)
        if not qualified:
            self._cycle_note = "nothing qualified"
            return None
        if spec.top_only:
            top = ranked[0] if ranked else None
            if top is None or top.candidate.market_id in self._open_trades:
                self._cycle_note = "top name unavailable"
                return None
            if top.sweet_spot + 1e-12 < spec.min_score:
                self._cycle_note = "below min score"
                return None
            return top
        return qualified[0]

    def _select_conviction(
        self,
        now: datetime,
        ranked: Sequence[RankedMarket],
    ) -> Optional[RankedMarket]:
        """Best name that clears every conviction gate, or nothing.

        Rank order is the sweet-spot order. A leader that misses the bar
        is skipped. The window is not filled with that leader, or with
        anyone else who missed it, just because the clock is running out.
        """
        spec = self.profile
        if spec is None:
            return None
        if not ranked:
            self._cycle_note = "nothing qualified"
            return None
        now_ts = now.timestamp()
        for item in ranked:
            candidate = item.candidate
            if candidate.market_id in self._open_trades:
                continue
            reason = entry_block_reason(
                candidate,
                item.sweet_spot,
                self._tapes.get(candidate.market_id, []),
                now_ts,
                spec,
            )
            if reason is None:
                return item
            if not self._cycle_note:
                self._cycle_note = reason
        if not self._cycle_note:
            self._cycle_note = "nothing qualified"
        return None

    def _select_sniper(self, ranked: Sequence[RankedMarket]) -> Optional[RankedMarket]:
        spec = self.profile
        if spec is None:
            return None
        if not ranked:
            self._cycle_note = "nothing qualified"
            return None
        top = ranked[0]
        if top.candidate.market_id in self._open_trades:
            self._cycle_note = "top name unavailable"
            return None
        if top.sweet_spot + 1e-12 < spec.sniper_score:
            self._cycle_note = "below sniper score"
            return None
        if not self._sniper_trigger(top.candidate):
            self._cycle_note = "no fresh trigger"
            return None
        return top

    def _sniper_trigger(self, candidate: MarketCandidate) -> bool:
        spec = self.profile
        if spec is None:
            return False
        if abs(candidate.price_velocity) >= spec.sharp_velocity:
            return True
        if not self._fresh_names:
            return False
        text = candidate.title.lower()
        return any(name in text for name in self._fresh_names)

    def _select_deferred(
        self,
        now: datetime,
        qualified: Sequence[RankedMarket],
    ) -> Optional[RankedMarket]:
        spec = self.profile
        state = self._state
        if spec is None or state is None:
            return None
        # A higher-ranked other book must not take the slot. Venue and
        # game-winner filters run before the watch and the commit. When
        # nothing on the card is tradable, the original list stays so the
        # entry check can still say why.
        pool = self._selection_pool(qualified)
        if not pool and not state.watched_market_id:
            self._cycle_note = "nothing qualified"
            return None
        if pool:
            top = pool[0]
            if top.sweet_spot >= state.watched_score:
                state.watched_market_id = top.candidate.market_id
                state.watched_score = top.sweet_spot
        window_end = state.budget_window_start + spec.budget_seconds
        in_tail = now.timestamp() >= window_end - spec.commit_tail_seconds
        standout = bool(pool) and pool[0].sweet_spot + 1e-12 >= spec.immediate_score
        if not in_tail and not standout:
            if state.watched_market_id:
                self._cycle_note = "watching %.3f" % state.watched_score
            else:
                self._cycle_note = "watching"
            return None
        if state.watched_market_id:
            for item in pool:
                if item.candidate.market_id == state.watched_market_id:
                    return item
        if pool:
            return pool[0]
        self._cycle_note = "nothing qualified"
        return None

    def _order_budget(self, size_up: float) -> Optional[float]:
        spec = self.profile
        broker = self._active_open_broker()
        sizer = self._sizer
        if spec is None or broker is None or sizer is None:
            return None
        decision = sizer.decide()
        if not decision.allowed or broker.cash <= 0.0:
            self._cycle_note = decision.reason
            return None
        if spec.sizing_mode == "wallet_fraction":
            if sizer._in_drawdown():
                raw = float(self.config.sizing.base_size)
                self._cycle_note = "drawdown brake"
            else:
                raw = broker.cash * spec.wallet_fraction
        else:
            factor = size_up if size_up > 0.0 and not sizer._in_drawdown() else 1.0
            raw = decision.size * factor
        cap = broker.cash * broker.max_position_pct
        budget = min(raw, cap)
        if budget <= 0.0 or budget >= broker.cash:
            self._cycle_note = "no budget"
            return None
        return budget

    async def _open_long(self, now: datetime, ranked: RankedMarket) -> Optional[str]:
        spec = self.profile
        if spec is None or self._broker is None:
            return None
        candidate = ranked.candidate
        if self._routing_live() and candidate.venue != "polymarket_us":
            self._cycle_note = "live orders are polymarket us only"
            return None
        if spec.passive_entry:
            return self._rest_maker(now, candidate, "buy", None, None)
        if candidate.book.best_ask is None or candidate.book.best_ask <= 0.0:
            self._cycle_note = "no ask"
            return None
        budget = self._order_budget(spec.size_up_factor if spec.sniper else 1.0)
        if budget is None:
            return None
        result = self._active_open_broker().buy(
            candidate.market_id,
            budget,
            candidate.book,
            ts=now,
            venue=candidate.venue,
        )
        if not result.accepted or result.fill is None:
            self._cycle_note = result.reason
            return None
        self._remember_open(now, candidate, result.fill, "long", None, None)
        return candidate.market_id

    async def _open_fade(
        self,
        now: datetime,
        ranked: Sequence[RankedMarket],
    ) -> Optional[str]:
        spec = self.profile
        if spec is None:
            return None
        best_move = 0.0
        best: Optional[Tuple[object, RankedMarket]] = None
        # Same pre-filter as the deferred picker: the biggest move on a
        # book this profile will not trade must not steal the fade.
        for item in self._selection_pool(ranked):
            candidate = item.candidate
            if candidate.market_id in self._open_trades:
                continue
            price = _tape_price(candidate)
            setup = detect_overreaction(
                self._tapes.get(candidate.market_id, []),
                now.timestamp(),
                spec.fade_lookback_seconds,
                spec.fade_move,
                candidate.price_velocity,
                price,
            )
            if setup is None:
                continue
            if best is None or abs(setup.move) > best_move:
                best = (setup, item)
                best_move = abs(setup.move)
        if best is None:
            self._cycle_note = "no overreaction"
            return None
        setup, item = best
        candidate = item.candidate
        if self._routing_live() and candidate.venue != "polymarket_us":
            self._cycle_note = "live orders are polymarket us only"
            return None
        if spec.passive_entry:
            side = "sell" if setup.side == "short" else "buy"
            return self._rest_maker(now, candidate, side, setup.anchor, setup.extreme)
        budget = self._order_budget(1.0)
        if budget is None:
            return None
        broker = self._active_open_broker()
        if setup.side == "short":
            if candidate.book.best_bid is None or candidate.book.best_bid <= 0.0:
                self._cycle_note = "no bid"
                return None
            result = broker.open_short(
                candidate.market_id,
                budget,
                candidate.book,
                ts=now,
                venue=candidate.venue,
            )
        else:
            if candidate.book.best_ask is None or candidate.book.best_ask <= 0.0:
                self._cycle_note = "no ask"
                return None
            result = broker.buy(
                candidate.market_id,
                budget,
                candidate.book,
                ts=now,
                venue=candidate.venue,
            )
        if not result.accepted or result.fill is None:
            self._cycle_note = result.reason
            return None
        self._remember_open(
            now,
            candidate,
            result.fill,
            setup.side,
            setup.anchor,
            setup.extreme,
        )
        return candidate.market_id

    def _skip_penalty(self) -> bool:
        spec = self.profile
        if spec is None:
            return False
        return bool(spec.require_ladder or spec.passive_entry or spec.quote_both)

    def _paper_strategy_blocked(self) -> bool:
        """Passive, quoting, and shadow strategies never send a live order."""
        spec = self.profile
        if spec is None:
            return False
        if not (spec.passive_entry or spec.shadow or spec.quote_both):
            return False
        if self._routing_live():
            self._cycle_note = "paper-only strategy"
            return True
        return False

    def _venue_block(self, candidate: MarketCandidate) -> Optional[str]:
        """``wrong venue`` or ``not a game winner``, before the book checks."""
        spec = self.profile
        if spec is None:
            return None
        venue = candidate.venue.strip().lower()
        if spec.allowed_venues and venue not in tuple(
            item.strip().lower() for item in spec.allowed_venues
        ):
            return "wrong venue"
        if spec.game_winner_only and not is_game_winner_type(candidate.market_type):
            return "not a game winner"
        return None

    def _selection_pool(self, ranked: Sequence[RankedMarket]) -> List[RankedMarket]:
        """Names this profile can trade, in the incoming rank order.

        When every name fails the venue or game-winner gate, the original
        list is returned so a lone reject still reports that reason.
        """
        spec = self.profile
        rows = list(ranked)
        if spec is None or (not spec.allowed_venues and not spec.game_winner_only):
            return rows
        eligible = [item for item in rows if self._venue_block(item.candidate) is None]
        return eligible if eligible else rows

    def _quote_candidates(self, candidates: Sequence[MarketCandidate]) -> List[MarketCandidate]:
        """US books when any are on the card, otherwise the full list.

        An earlier other-venue ``wrong venue`` must not stick as the
        profile status once a US book has been evaluated.
        """
        spec = self.profile
        rows = list(candidates)
        if spec is None or not spec.allowed_venues:
            return rows
        allowed = tuple(item.strip().lower() for item in spec.allowed_venues)
        on_venue = [item for item in rows if item.venue.strip().lower() in allowed]
        return on_venue if on_venue else rows

    def _entry_block(self, candidate: MarketCandidate) -> Optional[str]:
        spec = self.profile
        if spec is None:
            return None
        blocked = self._venue_block(candidate)
        if blocked is not None:
            return blocked
        if spec.category_allow and not _category_allowed(candidate, spec.category_allow):
            return "wrong sport"
        book = candidate.book
        bid = book.best_bid or 0.0
        ask = book.best_ask or 0.0
        if bid <= 0.0 or ask <= 0.0 or ask <= bid:
            return "no quote"
        if bid < spec.min_entry_price or ask > spec.max_entry_price:
            return "extreme price"
        spread = ask - bid
        if spec.max_spread is not None and spread > spec.max_spread + 1e-12:
            return "wide spread"
        if spec.min_spread_width is not None and spread + 1e-12 < spec.min_spread_width:
            return "spread too tight"
        depth = candidate.bid_depth_dollars + candidate.ask_depth_dollars
        if spec.min_book_depth_dollars > 0.0 and depth + 1e-9 < spec.min_book_depth_dollars:
            return "illiquid"
        if (
            spec.max_book_depth_dollars is not None
            and depth > spec.max_book_depth_dollars + 1e-9
        ):
            return "too deep"
        if spec.require_ladder and not has_real_ladder(book):
            return "no ladder"
        return None

    def _poll_resting(self, now: datetime, candidates: Sequence[MarketCandidate]) -> Optional[str]:
        if self.profile is not None and self.profile.settle_at_expiry:
            return None
        broker = self._broker
        if broker is None or not broker.resting:
            return None
        quotes = {item.market_id: item.book for item in candidates}
        by_id = {item.market_id: item for item in candidates}
        opened: Optional[str] = None
        for status, order, fill in broker.poll_limits(quotes, now.timestamp(), now):
            anchor, extreme = self._rest_meta.pop(order.order_id, (None, None))
            if status != "filled" or fill is None:
                if not self._cycle_note:
                    self._cycle_note = "limit expired"
                continue
            candidate = by_id.get(order.market_id)
            book = quotes.get(order.market_id)
            if candidate is None or book is None:
                continue
            if order.market_id in self._open_trades:
                trade = self._open_trades.get(order.market_id)
                if trade is not None:
                    self._book_close(trade, fill, "maker_exit", now, book)
                continue
            side = "short" if fill.side == "short" else "long"
            self._remember_open(now, candidate, fill, side, anchor, extreme)
            opened = order.market_id
        return opened

    def _rest_maker(
        self,
        now: datetime,
        candidate: MarketCandidate,
        side: str,
        fade_anchor: Optional[float],
        fade_extreme: Optional[float],
    ) -> Optional[str]:
        """Park a passive limit. The fill, if any, happens on a later poll."""
        spec = self.profile
        broker = self._broker
        state = self._state
        if spec is None or broker is None or state is None:
            return None
        reason = self._entry_block(candidate)
        if reason is not None:
            self._cycle_note = reason
            return None
        if state.entries_this_window >= spec.max_entries:
            self._cycle_note = "window budget used"
            return None
        if len(self._open_trades) >= spec.max_open:
            self._cycle_note = "max open"
            return None
        mode = "mid" if spec.limit_price == "mid" else "touch"
        limit = passive_limit_price(side, candidate.book, mode)
        if limit is None:
            self._cycle_note = "no quote"
            return None
        if limit < spec.min_entry_price or limit > spec.max_entry_price:
            self._cycle_note = "extreme price"
            return None
        budget = self._order_budget(1.0)
        if budget is None:
            return None
        if spec.inventory_cap_pct > 0.0 and self._sizer is not None:
            room = self._sizer.bankroll * spec.inventory_cap_pct
            if budget > room:
                budget = room
        if budget <= 0.0:
            self._cycle_note = "inventory cap"
            return None
        depth_side = "bid" if side == "buy" else "ask"
        shares = depth_capped_shares(
            candidate.book,
            depth_side,
            budget / limit,
            spec.depth_cap_fraction,
            spec.near_touch,
        )
        if shares <= 1e-8:
            self._cycle_note = "no ladder"
            return None
        result = broker.place_limit(
            candidate.market_id,
            side,
            limit,
            shares,
            spec.limit_ttl_seconds,
            now.timestamp(),
            candidate.book,
            venue=candidate.venue,
        )
        if not result.accepted:
            self._cycle_note = result.reason
            return None
        order = broker.resting[-1]
        self._rest_meta[order.order_id] = (fade_anchor, fade_extreme)
        self._cycle_note = "resting"
        return None

    async def _quote_spread(self, now: datetime) -> Optional[str]:
        spec = self.profile
        if spec is None:
            return None
        for candidate in self._last_candidates:
            if candidate.market_id in self._open_trades and self._must_flatten(candidate):
                self._flatten_inventory(now, candidate)
        for candidate in self._last_candidates:
            held = self._open_trades.get(candidate.market_id)
            if held is None or self._must_flatten(candidate):
                continue
            if held.side == "long":
                self._rest_close(now, candidate, "sell")
            else:
                self._rest_close(now, candidate, "buy")
            return None
        if self._state is not None and self._state.entries_this_window >= spec.max_entries:
            self._cycle_note = "window budget used"
            return None
        if len(self._open_trades) >= spec.max_open:
            self._cycle_note = "max open"
            return None
        chosen = None
        for candidate in self._quote_candidates(self._last_candidates):
            if self._must_flatten(candidate):
                continue
            reason = self._entry_block(candidate)
            if reason is not None:
                if not self._cycle_note:
                    self._cycle_note = reason
                continue
            chosen = candidate
            break
        if chosen is None:
            if not self._cycle_note:
                self._cycle_note = "no quote"
            return None
        self._rest_maker(now, chosen, "buy", None, None)
        self._rest_maker(now, chosen, "sell", None, None)
        return None

    def _rest_close(self, now: datetime, candidate: MarketCandidate, side: str) -> None:
        """Rest the reducing side. Size is the open shares, still depth-capped."""
        spec = self.profile
        broker = self._broker
        trade = self._open_trades.get(candidate.market_id)
        if spec is None or broker is None or trade is None:
            return None
        mode = "mid" if spec.limit_price == "mid" else "touch"
        limit = passive_limit_price(side, candidate.book, mode)
        if limit is None:
            self._cycle_note = "no quote"
            return None
        depth_side = "bid" if side == "buy" else "ask"
        shares = depth_capped_shares(
            candidate.book,
            depth_side,
            trade.shares,
            spec.depth_cap_fraction,
            spec.near_touch,
        )
        if shares <= 1e-8:
            self._cycle_note = "no ladder"
            return None
        result = broker.place_limit(
            candidate.market_id,
            side,
            limit,
            shares,
            spec.limit_ttl_seconds,
            now.timestamp(),
            candidate.book,
            venue=candidate.venue,
        )
        if result.accepted:
            self._cycle_note = "resting"
        else:
            self._cycle_note = result.reason
        return None

    def _must_flatten(self, candidate: MarketCandidate) -> bool:
        spec = self.profile
        if spec is None or spec.flatten_before_start_seconds <= 0.0:
            return False
        if candidate.is_live:
            return True
        if candidate.seconds_to_start is None:
            return False
        return 0.0 <= candidate.seconds_to_start <= spec.flatten_before_start_seconds

    def _flatten_inventory(self, now: datetime, candidate: MarketCandidate) -> None:
        broker = self._broker
        trade = self._open_trades.get(candidate.market_id)
        if broker is None or trade is None:
            return
        broker.cancel_resting(candidate.market_id)
        if trade.side == "short":
            result = broker.cover(
                candidate.market_id,
                candidate.book,
                ts=now,
                venue=candidate.venue,
                allow_penalty=False,
            )
        else:
            result = broker.sell(
                candidate.market_id,
                candidate.book,
                ts=now,
                venue=candidate.venue,
                allow_penalty=False,
            )
        if result.accepted and result.fill is not None:
            self._book_close(trade, result.fill, "flatten", now, candidate.book)
        else:
            self._cycle_note = result.reason or "no ladder"

    def _shadow_lag(self, now: datetime) -> Optional[str]:
        """Log a hypothetical maker entry. Does not touch the broker."""
        spec = self.profile
        if spec is None:
            return None
        books = list(self._last_candidates)
        us_books = [item for item in books if item.venue == "polymarket_us"]
        others = [item for item in books if item.venue != "polymarket_us"]
        for us in us_books:
            sample = self._shadows.get(us.market_id)
            if sample is not None:
                later = quote_mid(us.book)
                sample["markout"] = markout(sample["side"], sample["us_mid"], later)
                sample["later_mid"] = later
                self._write_shadow(sample, "markout")
                if now.timestamp() >= float(sample["ts"]) + spec.limit_ttl_seconds:
                    self._shadows.pop(us.market_id, None)
                continue
            if self._entry_block(us) is not None:
                continue
            reference = best_reference(us, others)
            if reference is None:
                continue
            us_mid = quote_mid(us.book)
            ref_mid = quote_mid(reference.book)
            side = lag_side(us_mid, ref_mid, spec.lag_cents)
            if side is None:
                continue
            order_side = "buy" if side == "buy" else "sell"
            limit = passive_limit_price(order_side, us.book, "touch")
            if limit is None:
                continue
            row = {
                "market_id": us.market_id,
                "title": us.title,
                "side": side,
                "limit": limit,
                "us_mid": us_mid,
                "reference_venue": reference.venue,
                "reference_market_id": reference.market_id,
                "reference_mid": ref_mid,
                "lag": ref_mid - us_mid,
                "ts": now.timestamp(),
                "markout": None,
            }
            self._shadows[us.market_id] = row
            self._write_shadow(row, "shadow")
            self._cycle_note = "shadow"
        return None

    def _write_shadow(self, sample: dict, status: str) -> None:
        if self._state_dir is None:
            return
        row = dict(sample)
        row["status"] = status
        path = self._state_dir / "shadow_log.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")

    def _remember_open(
        self,
        now: datetime,
        candidate: MarketCandidate,
        fill: Fill,
        side: str,
        fade_anchor: Optional[float],
        fade_extreme: Optional[float],
    ) -> None:
        if self._state is None:
            return
        if str(fill.fill_id).startswith("live_"):
            self._live_ids.add(candidate.market_id)
        if side == "short":
            cost = fill.notional - fill.fees
            first_price = candidate.book.best_ask or fill.price
            aggressor = "sell"
        else:
            cost = fill.notional + fill.fees
            # Mark the tape on the bid. Seeding it with the ask we paid makes
            # the spread look like a reversal on the next cycle.
            first_price = candidate.book.best_bid or fill.price
            aggressor = "buy"
        reference, slip = _entry_slip(candidate.book, fill, aggressor)
        self._open_trades[candidate.market_id] = OpenTrade(
            market_id=candidate.market_id,
            venue=candidate.venue,
            title=candidate.title,
            side=side,
            shares=fill.shares,
            cost=cost,
            entry_price=fill.price,
            opened_at=now,
            window_seconds=self._hold_for(candidate),
            signal_ts=now.timestamp(),
            price_history=[PricePoint(ts=now.timestamp(), price=first_price)],
            decision_latency_ms=_latency_ms(candidate, now),
            fade_anchor=fade_anchor,
            fade_extreme=fade_extreme,
            mid_at_entry=reference,
            fill_entry_price=fill.price,
            entry_slippage_cost=slip,
            entry_fee=fill.fees,
            entry_depth_source=fill.depth_source,
        )
        self._state.entries_this_window += 1
        self._cycle_note = "opened"

    def _hold_for(self, candidate: MarketCandidate) -> float:
        # Thesis hold keeps the position until it reverses, the hard stop
        # hits, or the hard max elapses. The adaptive window is not a
        # force-flatten while the trade is still intact.
        if (
            self.profile is not None
            and self.profile.thesis_hold
            and self.profile.max_hold_seconds is not None
        ):
            return self.profile.max_hold_seconds
        if self.profile is not None and self.profile.hold_seconds is not None:
            return self.profile.hold_seconds
        return adaptive_window_seconds(
            candidate.is_live,
            candidate.price_velocity,
            self.config.window,
        )


def _entry_slip(book: TopOfBook, fill: Fill, aggressor: str) -> Tuple[float, float]:
    """Reference price and the dollars given up versus that reference."""
    reference = quote_mid(book)
    return reference, slippage_cost(aggressor, fill.price, reference, fill.shares)


def _exit_price(trade: OpenTrade, candidate: MarketCandidate) -> float:
    """Price a close would pay: the bid for a long, the ask for a short."""
    if trade.side == "short":
        return candidate.book.best_ask or 0.0
    return candidate.book.best_bid or 0.0


def _tape_price(candidate: MarketCandidate) -> Optional[float]:
    book = candidate.book
    if book.best_bid is not None and book.best_bid > 0.0:
        return book.best_bid
    if book.best_ask is not None and book.best_ask > 0.0:
        return book.best_ask
    return None


def _event_names(event: LiveEvent) -> List[str]:
    return _live_names((event,))


def _category_allowed(candidate: MarketCandidate, allowed: Sequence[str]) -> bool:
    blob = " ".join(
        (
            candidate.category or "",
            candidate.title or "",
            candidate.market_type or "",
        )
    ).lower()
    return any(token.strip().lower() in blob for token in allowed if token.strip())


def _latency_ms(candidate: MarketCandidate, now: datetime) -> Optional[float]:
    if candidate.move_at is None:
        return None
    return max(0.0, (now.timestamp() - candidate.move_at) * 1000.0)
