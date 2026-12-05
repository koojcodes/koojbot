"""Paper trading engine loop.

Runs scanner -> signals -> sizing -> paper_broker continuously or once.
"""

from __future__ import annotations

import asyncio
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
from velocity.scanner.rank import RankedMarket, rank_markets
from velocity.signals.exits import choose_exit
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


class VelocityEngine:
    """Paper trading engine that runs the full loop."""

    def __init__(
        self,
        config: Optional[VelocityConfig] = None,
        state_dir: Optional[Path] = None,
    ) -> None:
        self.config = config if config is not None else VelocityConfig()
        if self.config.paper_only is not True:
            raise ValueError("velocity engine is paper-only")

        self._state_dir = state_dir
        self._state: Optional[PaperState] = None
        self._sizer: Optional[AdaptiveSizer] = None
        self._broker: Optional[PaperBroker] = None
        self._open_trades: Dict[str, OpenTrade] = {}

        self._polymarket_feed = None
        self._kalshi_feed = None
        self._sports_feed = None

        self._running = False
        self._cycle_count = 0

    def _init_state(self) -> None:
        """Initialize or restore state from disk."""
        if self._state is not None:
            return

        self._state = load_state(self._state_dir)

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
            )
            self._open_trades[market_id] = OpenTrade(
                market_id=market_id,
                venue=pos.venue,
                title=pos.title,
                shares=pos.shares,
                cost=pos.cost,
                entry_price=pos.avg_price,
                opened_at=opened,
                window_seconds=self.config.window.base_seconds,
                signal_ts=opened.timestamp(),
                price_history=[],
                side="long",
            )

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
        if self._broker is not None:
            self._state.cash = self._broker.cash

        self._state.positions = {
            mid: OpenPosition(
                market_id=mid,
                venue=t.venue,
                title=t.title,
                shares=t.shares,
                cost=t.cost,
                avg_price=t.entry_price,
                opened_at=t.opened_at.isoformat(),
            )
            for mid, t in self._open_trades.items()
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

        if self._kalshi_feed:
            try:
                kalshi_candidates = await self._kalshi_feed.snapshots(now)
                candidates.extend(kalshi_candidates)
            except Exception as e:
                errors.append(f"Kalshi fetch error: {e}")

        return candidates, errors

    async def _mark_live(
        self,
        candidates: Sequence[MarketCandidate],
        now: datetime,
        errors: List[str],
    ) -> List[MarketCandidate]:
        """Flag candidates whose title matches a game ESPN currently lists as live."""
        if self._sports_feed is None or not candidates:
            return list(candidates)
        try:
            events = await self._sports_feed.live_events(now)
        except Exception as exc:
            errors.append("Sports fetch error: %s" % exc)
            return list(candidates)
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
        if self._broker is None or self._sizer is None or self._state is None:
            return []

        now_ts = now.timestamp()
        closed_ids: List[str] = []
        candidate_map = {c.market_id: c for c in candidates}

        for market_id, trade in list(self._open_trades.items()):
            candidate = candidate_map.get(market_id)
            if candidate is None:
                if now_ts < trade.opened_at.timestamp() + trade.window_seconds:
                    continue
                last_price = trade.price_history[-1].price if trade.price_history else trade.entry_price
                if last_price <= 0.0:
                    continue
                quote = _quote_for_missing_market(trade, last_price)
                result = self._broker.sell(market_id, quote.book, ts=now)
                if result.accepted and result.fill is not None:
                    self._book_close(trade, result.fill, "window_end", now)
                    closed_ids.append(market_id)
                continue

            trade.price_history.append(
                PricePoint(ts=now_ts, price=candidate.book.best_bid or 0)
            )

            try:
                unrealized = self._broker.unrealized(market_id, candidate.book)
            except (KeyError, ValueError):
                continue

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
            )

            if exit_reason is None:
                continue

            result = self._broker.sell(market_id, candidate.book, ts=now)
            if not result.accepted or result.fill is None:
                continue

            self._book_close(trade, result.fill, exit_reason, now)
            closed_ids.append(market_id)

        return closed_ids

    def _book_close(self, trade: OpenTrade, fill: Fill, exit_reason: str, now: datetime) -> None:
        """Record a paper sell, update the sizer, and drop the open trade."""
        if self._state is None or self._sizer is None:
            return
        net_pnl = fill.realized_pnl or 0.0
        gross_pnl = net_pnl + fill.fees
        record = TradeRecord(
            trade_id=uuid.uuid4().hex[:12],
            market_id=trade.market_id,
            venue=trade.venue,
            title=trade.title,
            side=trade.side,
            entry_price=trade.entry_price,
            exit_price=fill.price,
            shares=fill.shares,
            cost=trade.cost,
            proceeds=fill.notional,
            gross_pnl=gross_pnl,
            fees=fill.fees,
            net_pnl=net_pnl,
            entry_ts=trade.opened_at.isoformat(),
            exit_ts=now.isoformat(),
            exit_reason=exit_reason,
            decision_latency_ms=trade.decision_latency_ms,
        )
        self._state.trade_history.append(record)
        append_trade_log(record, self._state_dir)
        self._sizer.record_close(gross_pnl, fill.fees)
        self._open_trades.pop(trade.market_id, None)

    async def _try_open_trade(
        self,
        now: datetime,
        ranked: Sequence[RankedMarket],
    ) -> Optional[str]:
        """Try to open a new trade from ranked candidates."""
        if self._broker is None or self._sizer is None:
            return None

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
            result = self._broker.buy(candidate.market_id, budget, candidate.book, ts=now)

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
            )

            return candidate.market_id

        return None

    async def step(self, now: Optional[datetime] = None) -> CycleResult:
        """Run one cycle of the trading loop."""
        if now is None:
            now = datetime.now(timezone.utc)

        self._init_state()
        errors: List[str] = []

        if self._polymarket_feed is None and self._kalshi_feed is None:
            feed_errors = await self._init_feeds()
            errors.extend(feed_errors)

        self._check_day_rollover(now)

        candidates, fetch_errors = await self._fetch_candidates(now)
        errors.extend(fetch_errors)
        candidates = await self._mark_live(candidates, now, errors)

        closed_ids = await self._check_exits(now, candidates)

        scan_result = rank_markets(candidates, self.config.scanner)
        rejections = dict(Counter(item.reason for item in scan_result.rejected))

        trade_opened = await self._try_open_trade(now, scan_result.selected)

        self._save_state()
        self._cycle_count += 1

        return CycleResult(
            timestamp=now,
            candidates_found=len(candidates),
            candidates_qualified=len(scan_result.selected),
            trade_opened=trade_opened,
            trades_closed=closed_ids,
            errors=errors,
            ranked=scan_result.selected,
            rejections=rejections,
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

                status = (
                    f"[{result.timestamp.strftime('%H:%M:%S')}] "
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
                if self._sizer:
                    status += f" | Bankroll: ${self._sizer.bankroll:.2f}"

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
