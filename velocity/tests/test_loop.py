"""Tests for the engine loop logic using mocked feeds."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

from velocity.config import VelocityConfig
from velocity.models import MarketCandidate, TopOfBook


def make_candidate(
    market_id: str = "test-market",
    venue: str = "polymarket",
    price: float = 0.65,
    volume: float = 10000.0,
    velocity: float = 0.01,
    is_live: bool = True,
    category: str = "sports",
) -> MarketCandidate:
    """Create a test market candidate."""
    return MarketCandidate(
        market_id=market_id,
        venue=venue,
        title="Test Market %s" % market_id,
        category=category,
        bid_depth_dollars=volume * 0.1,
        ask_depth_dollars=volume * 0.1,
        volume_dollars=volume,
        price_velocity=velocity,
        last_update_age_seconds=5.0,
        seconds_to_resolution=3600.0,
        is_live=is_live,
        hit_probability=price,
        expected_return=(1.0 / price) - 1.0 if price > 0 else 0,
        book=TopOfBook(
            best_bid=price - 0.02,
            best_ask=price + 0.02,
            bid_size=100.0,
            ask_size=100.0,
        ),
    )


class EngineLoopTests(unittest.TestCase):
    """Test engine loop logic without network calls."""

    def test_engine_creation_requires_paper_mode(self) -> None:
        """Engine must be created in paper-only mode."""
        from velocity.engine.loop import VelocityEngine

        engine = VelocityEngine()
        self.assertTrue(engine.config.paper_only)

    def test_engine_state_initialization(self) -> None:
        """Engine initializes state correctly."""
        from velocity.engine.loop import VelocityEngine

        with tempfile.TemporaryDirectory() as tmpdir:
            engine = VelocityEngine(state_dir=Path(tmpdir))
            engine._init_state()

            self.assertIsNotNone(engine._state)
            self.assertIsNotNone(engine._sizer)
            self.assertIsNotNone(engine._broker)
            self.assertEqual(engine._sizer.bankroll, 50.0)

    def test_state_persistence_round_trip(self) -> None:
        """State saves and loads correctly."""
        from velocity.engine.loop import VelocityEngine
        from velocity.persistence.store import load_state

        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir)

            engine = VelocityEngine(state_dir=state_dir)
            engine._init_state()
            engine._sizer.bankroll = 75.0
            engine._sizer.peak = 80.0
            engine._save_state()

            loaded = load_state(state_dir)
            self.assertEqual(loaded.bankroll, 75.0)
            self.assertEqual(loaded.peak, 80.0)

    def test_day_rollover_saves_summary(self) -> None:
        """Day rollover creates a daily summary."""
        from velocity.engine.loop import VelocityEngine

        with tempfile.TemporaryDirectory() as tmpdir:
            engine = VelocityEngine(state_dir=Path(tmpdir))
            engine._init_state()

            engine._state.current_day = "2026-12-04"
            engine._check_day_rollover(datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc))

            self.assertEqual(engine._state.current_day, "2026-12-05")
            self.assertFalse(engine._state.halted)


class ScannerIntegrationTests(unittest.TestCase):
    """Test scanner integration with the engine."""

    def test_scanner_filters_politics(self) -> None:
        """Scanner rejects political markets."""
        from velocity.scanner.rank import rank_markets

        candidates = [
            make_candidate("sports-1", category="sports"),
            make_candidate("politics-1", category="politics"),
            make_candidate("election-1", category="election"),
        ]
        candidates[1] = MarketCandidate(
            market_id="politics-1",
            venue="polymarket",
            title="Political Market",
            category="politics",
            bid_depth_dollars=1000.0,
            ask_depth_dollars=1000.0,
            volume_dollars=10000.0,
            price_velocity=0.01,
            last_update_age_seconds=5.0,
            seconds_to_resolution=3600.0,
            is_live=True,
            hit_probability=0.65,
            expected_return=0.54,
            book=TopOfBook(best_bid=0.63, best_ask=0.67, bid_size=100, ask_size=100),
        )
        candidates[2] = MarketCandidate(
            market_id="election-1",
            venue="polymarket",
            title="Election Market",
            category="election",
            bid_depth_dollars=1000.0,
            ask_depth_dollars=1000.0,
            volume_dollars=10000.0,
            price_velocity=0.01,
            last_update_age_seconds=5.0,
            seconds_to_resolution=3600.0,
            is_live=True,
            hit_probability=0.65,
            expected_return=0.54,
            book=TopOfBook(best_bid=0.63, best_ask=0.67, bid_size=100, ask_size=100),
        )

        result = rank_markets(candidates)

        selected_ids = {r.candidate.market_id for r in result.selected}
        self.assertIn("sports-1", selected_ids)
        self.assertNotIn("politics-1", selected_ids)
        self.assertNotIn("election-1", selected_ids)

    def test_scanner_filters_illiquid(self) -> None:
        """Scanner rejects low-liquidity markets."""
        from velocity.scanner.rank import rank_markets

        candidates = [
            make_candidate("liquid-1", volume=50000.0),
            make_candidate("illiquid-1", volume=100.0),
        ]
        candidates[1] = MarketCandidate(
            market_id="illiquid-1",
            venue="polymarket",
            title="Illiquid Market",
            category="sports",
            bid_depth_dollars=50.0,
            ask_depth_dollars=50.0,
            volume_dollars=100.0,
            price_velocity=0.01,
            last_update_age_seconds=5.0,
            seconds_to_resolution=3600.0,
            is_live=True,
            hit_probability=0.65,
            expected_return=0.54,
            book=TopOfBook(best_bid=0.63, best_ask=0.67, bid_size=10, ask_size=10),
        )

        result = rank_markets(candidates)

        selected_ids = {r.candidate.market_id for r in result.selected}
        self.assertIn("liquid-1", selected_ids)
        self.assertNotIn("illiquid-1", selected_ids)


class BrokerIntegrationTests(unittest.TestCase):
    """Test broker integration."""

    def test_buy_respects_position_cap(self) -> None:
        """Broker rejects buys exceeding position cap."""
        from velocity.paper_broker.broker import PaperBroker
        from velocity.models import TopOfBook

        broker = PaperBroker(cash=100.0, max_position_pct=0.25)

        book = TopOfBook(best_bid=0.50, best_ask=0.52, bid_size=1000, ask_size=1000)
        result = broker.buy("test", budget=30.0, book=book)

        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "exceeds_position_cap")

    def test_buy_executes_within_cap(self) -> None:
        """Broker accepts buys within position cap."""
        from velocity.paper_broker.broker import PaperBroker
        from velocity.models import TopOfBook

        broker = PaperBroker(cash=100.0, max_position_pct=0.25)

        book = TopOfBook(best_bid=0.50, best_ask=0.52, bid_size=1000, ask_size=1000)
        result = broker.buy("test", budget=20.0, book=book)

        self.assertTrue(result.accepted)
        self.assertIsNotNone(result.fill)
        self.assertLess(broker.cash, 100.0)


class _FakeMarketFeed:
    def __init__(self, rows: List[MarketCandidate]) -> None:
        self.rows = rows

    async def snapshots(self, now: Optional[datetime] = None, limit: int = 40) -> List[MarketCandidate]:
        return list(self.rows)

    async def close(self) -> None:
        return None


class _FakeSports:
    async def live_events(self, now: Optional[datetime] = None) -> list:
        return []

    async def close(self) -> None:
        return None


def test_step_opens_a_paper_trade_and_keeps_it_across_restart(tmp_path: Path) -> None:
    """One offline cycle buys the ask and the next process still sees it."""
    import asyncio

    from velocity.engine.loop import VelocityEngine

    candidate = make_candidate("mkt-1", price=0.62, velocity=0.012)
    engine = VelocityEngine(state_dir=tmp_path)
    engine._polymarket_feed = _FakeMarketFeed([candidate])
    engine._kalshi_feed = _FakeMarketFeed([])
    engine._sports_feed = _FakeSports()

    now = datetime(2026, 12, 5, 3, 0, tzinfo=timezone.utc)
    result = asyncio.run(engine.step(now))

    assert result.trade_opened == "mkt-1"
    assert result.candidates_qualified == 1
    assert result.ranked[0].candidate.market_id == "mkt-1"

    restarted = VelocityEngine(state_dir=tmp_path)
    restarted._init_state()
    assert "mkt-1" in restarted._open_trades
    assert "mkt-1" in restarted._broker.positions
    assert restarted._broker.cash < 50.0
    assert restarted._sizer.bankroll == 50.0


def test_step_closes_on_the_window_and_books_pnl(tmp_path: Path) -> None:
    import asyncio

    from velocity.engine.loop import VelocityEngine
    from velocity.models import TopOfBook

    candidate = make_candidate("mkt-2", price=0.62, velocity=0.008)
    flat = MarketCandidate(
        market_id="mkt-2",
        venue="polymarket",
        title="Test Market mkt-2",
        category="sports",
        bid_depth_dollars=2000.0,
        ask_depth_dollars=2000.0,
        volume_dollars=20000.0,
        price_velocity=0.008,
        last_update_age_seconds=5.0,
        seconds_to_resolution=3600.0,
        is_live=True,
        hit_probability=0.62,
        expected_return=0.12,
        book=TopOfBook(best_bid=0.66, best_ask=0.68, bid_size=500.0, ask_size=500.0),
    )
    engine = VelocityEngine(state_dir=tmp_path)
    engine._polymarket_feed = _FakeMarketFeed([candidate])
    engine._kalshi_feed = _FakeMarketFeed([])
    engine._sports_feed = _FakeSports()

    opened_at = datetime(2026, 12, 5, 3, 0, tzinfo=timezone.utc)
    first = asyncio.run(engine.step(opened_at))
    assert first.trade_opened == "mkt-2"

    engine._polymarket_feed = _FakeMarketFeed([flat])
    later = datetime(2026, 12, 5, 3, 30, tzinfo=timezone.utc)
    second = asyncio.run(engine.step(later))
    assert "mkt-2" in second.trades_closed
    assert engine._state is not None
    assert engine._state.trade_history
    assert engine._state.trade_history[-1].exit_reason == "window_end"
    assert engine._sizer is not None
    assert engine._sizer.bankroll > 50.0


def test_missing_market_closes_when_the_window_ends(tmp_path: Path) -> None:
    """A quote that disappears is sold at the last print once the window ends."""
    import asyncio

    from velocity.engine.loop import VelocityEngine

    candidate = make_candidate("mkt-3", price=0.55, velocity=0.01)
    engine = VelocityEngine(state_dir=tmp_path)
    engine._polymarket_feed = _FakeMarketFeed([candidate])
    engine._kalshi_feed = _FakeMarketFeed([])
    engine._sports_feed = _FakeSports()

    opened_at = datetime(2026, 12, 5, 4, 0, tzinfo=timezone.utc)
    first = asyncio.run(engine.step(opened_at))
    assert first.trade_opened == "mkt-3"

    engine._polymarket_feed = _FakeMarketFeed([])
    later = datetime(2026, 12, 5, 4, 30, tzinfo=timezone.utc)
    second = asyncio.run(engine.step(later))
    assert "mkt-3" in second.trades_closed
    assert engine._state is not None
    assert engine._state.trade_history[-1].exit_reason == "window_end"
    assert "mkt-3" not in engine._open_trades


if __name__ == "__main__":
    unittest.main()
