"""Paper bracket: US fees, bankroll scaling, resting limits, and the new lineup.

Fixtures only. These tests do not open sockets.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

from velocity.config import sizing_for_bankroll
from velocity.engine.loop import Observation, VelocityEngine
from velocity.fees import (
    maker_fee,
    polymarket_us_maker_fee,
    polymarket_us_taker_fee,
    taker_fee,
)
from velocity.models import BookLevel, MarketCandidate, TopOfBook
from velocity.paper_broker.broker import PaperBroker
from velocity.paper_broker.impact import depth_capped_shares, plan_fill
from velocity.persistence.store import PaperState, archive_profile_state, save_state
from velocity.profiles import (
    EVERY15,
    SPREAD_MM,
    VENUE_LAG,
    budget_window_start,
    velocity_config_for,
)


def _when(budget: float, offset: float, origin: float = 1_700_000_000.0) -> datetime:
    start = budget_window_start(origin, budget)
    return datetime.fromtimestamp(start + offset, tz=timezone.utc)


def _ladder(bid: float, ask: float, size: float = 2_000.0) -> TopOfBook:
    return TopOfBook(
        best_bid=bid,
        best_ask=ask,
        bid_size=size,
        ask_size=size,
        bids=(BookLevel(bid, size), BookLevel(max(0.01, bid - 0.02), size)),
        asks=(BookLevel(ask, size), BookLevel(min(0.99, ask + 0.02), size)),
    )


def _us(
    market_id: str,
    bid: float,
    ask: float,
    **extra,
) -> MarketCandidate:
    size = extra.pop("size", 2_000.0)
    return MarketCandidate(
        market_id=market_id,
        venue=extra.pop("venue", "polymarket_us"),
        title=extra.pop("title", "Game %s" % market_id),
        category=extra.pop("category", "ncaab"),
        bid_depth_dollars=extra.pop("bid_depth", 1_000.0),
        ask_depth_dollars=extra.pop("ask_depth", 1_000.0),
        volume_dollars=extra.pop("volume", 0.0),
        price_velocity=extra.pop("velocity", 0.0),
        last_update_age_seconds=5.0,
        seconds_to_resolution=3_600.0,
        is_live=extra.pop("is_live", False),
        hit_probability=extra.pop("hit", 0.62),
        expected_return=extra.pop("expected", 0.12),
        book=extra.pop("book", _ladder(bid, ask, size)),
        market_type=extra.pop("market_type", "basketball_team_full_game_winner"),
        seconds_to_start=extra.pop("seconds_to_start", 3_600.0),
    )


def _engine(root: Path, spec, bankroll=None):
    return VelocityEngine(
        config=velocity_config_for(spec, bankroll),
        state_dir=root / spec.name,
        profile=spec,
    )


def _step(engine, when, rows):
    observation = Observation(candidates=list(rows), events=[], errors=[])
    return asyncio.run(engine.step(when, observation=observation))


class UsFeeTests(unittest.TestCase):
    def test_rebate_through_2026_and_full_rate_after(self) -> None:
        self.assertAlmostEqual(
            polymarket_us_taker_fee(100, 0.50, when=date(2026, 12, 11)),
            0.52125,
        )
        self.assertAlmostEqual(
            polymarket_us_taker_fee(100, 0.50, when=date(2026, 12, 31)),
            0.52125,
        )
        self.assertAlmostEqual(
            polymarket_us_taker_fee(100, 0.50, when=date(2027, 1, 1)),
            1.7375,
        )
        self.assertEqual(polymarket_us_maker_fee(100, 0.50), 0.0)
        self.assertEqual(maker_fee("polymarket_us", 100, 0.50), 0.0)
        self.assertAlmostEqual(taker_fee("polymarket_us", 100, 0.50), 0.52125)


class BankrollTests(unittest.TestCase):
    def test_scaling_and_a_fresh_wallet(self) -> None:
        at_50 = sizing_for_bankroll(50.0)
        self.assertEqual(at_50.base_size, 5.0)
        self.assertEqual(at_50.size_floor, 2.0)
        self.assertEqual(at_50.bankroll_halve_at, 200.0)
        at_500 = sizing_for_bankroll(500.0)
        self.assertEqual(at_500.starting_bankroll, 500.0)
        self.assertEqual(at_500.base_size, 50.0)
        self.assertEqual(at_500.size_floor, 20.0)
        self.assertEqual(at_500.bankroll_halve_at, 2000.0)
        self.assertEqual(at_500.daily_halt_pct, 0.40)
        self.assertEqual(at_500.drawdown_reset_pct, 0.20)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = _engine(root, EVERY15, 500.0)
            engine._init_state()
            self.assertEqual(engine._state.starting_bankroll, 500.0)
            self.assertEqual(engine._state.bankroll, 500.0)
            self.assertEqual(engine._state.cash, 500.0)
            self.assertEqual(engine._sizer.size, 50.0)

            kept = root / "kept"
            save_state(PaperState(bankroll=75.0, cash=75.0, peak=75.0), kept)
            existing = VelocityEngine(
                config=velocity_config_for(EVERY15, 500.0),
                state_dir=kept,
                profile=EVERY15,
            )
            existing._init_state()
            self.assertEqual(existing._state.bankroll, 75.0)

    def test_cli_bankroll_and_reset_archive(self) -> None:
        from velocity.__main__ import main

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "fade"
            folder.mkdir()
            (folder / "paper_state.json").write_text('{"bankroll": 12}', encoding="utf-8")
            (folder / "trades.log").write_text("old\n", encoding="utf-8")
            (folder / "shadow_log.jsonl").write_text("{}\n", encoding="utf-8")
            (folder / "live_mode.json").write_text('{"mode": "paper"}', encoding="utf-8")
            (folder / "HALT").write_text("halt\n", encoding="utf-8")
            seen = {}

            def fake_build(state_root, names, allow_live=False, bankroll=None):
                seen["bankroll"] = bankroll
                seen["names"] = tuple(names)
                seen["allow_live"] = allow_live
                return []

            with patch("velocity.engine.runner.build_profile_engines", fake_build):
                with patch("velocity.engine.runner.run_cycle", return_value=[]):
                    code = main(
                        [
                            "run",
                            "--once",
                            "--reset",
                            "--profile",
                            "fade",
                            "--state-dir",
                            tmp,
                        ]
                    )
            self.assertEqual(code, 0)
            self.assertEqual(seen["bankroll"], 500.0)
            self.assertEqual(seen["names"], ("fade",))
            self.assertFalse(seen["allow_live"])
            self.assertFalse((folder / "paper_state.json").exists())
            self.assertFalse((folder / "trades.log").exists())
            self.assertTrue((folder / "live_mode.json").is_file())
            self.assertTrue((folder / "HALT").is_file())
            archived = list((folder / "archive").glob("*/paper_state.json"))
            self.assertEqual(len(archived), 1)
            self.assertTrue(archived[0].with_name("trades.log").is_file())
            self.assertTrue(archived[0].with_name("shadow_log.jsonl").is_file())

            with patch("velocity.engine.runner.build_profile_engines", fake_build):
                with patch("velocity.engine.runner.run_cycle", return_value=[]):
                    code = main(
                        [
                            "run",
                            "--once",
                            "--profile",
                            "all",
                            "--bankroll",
                            "50",
                            "--state-dir",
                            tmp,
                        ]
                    )
            self.assertEqual(code, 0)
            self.assertEqual(seen["bankroll"], 50.0)
            self.assertEqual(seen["names"], ("every15", "fade", "spread_mm", "venue_lag"))

    def test_archive_helper_returns_none_when_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(archive_profile_state(Path(tmp) / "missing"))


class LimitTests(unittest.TestCase):
    def test_resting_buy_fills_at_the_limit_and_expires(self) -> None:
        broker = PaperBroker(cash=50.0, max_position_pct=0.25, paper_only=True)
        start = datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc)
        book = _ladder(0.50, 0.54, 100.0)
        parked = broker.place_limit(
            "m", "buy", 0.50, 10.0, 90.0, start.timestamp(), book, venue="polymarket_us"
        )
        self.assertTrue(parked.accepted)
        self.assertIsNone(parked.fill)
        self.assertAlmostEqual(broker.cash, 50.0)
        self.assertAlmostEqual(broker._reserved, 5.0)
        self.assertEqual(broker.poll_limits({"m": book}, start.timestamp() + 10, start), [])

        crossed = _ladder(0.49, 0.50, 20.0)
        events = broker.poll_limits({"m": crossed}, start.timestamp() + 20, start)
        self.assertEqual(events[0][0], "filled")
        fill = events[0][2]
        self.assertAlmostEqual(fill.price, 0.50)
        self.assertEqual(fill.fees, 0.0)
        self.assertEqual(fill.depth_source, "maker")
        self.assertAlmostEqual(broker.cash, 45.0)
        self.assertEqual(broker._reserved, 0.0)

        other = PaperBroker(cash=50.0, max_position_pct=0.25, paper_only=True)
        other.place_limit(
            "m", "buy", 0.50, 10.0, 60.0, start.timestamp(), book, venue="polymarket_us"
        )
        expired = other.poll_limits({"m": book}, start.timestamp() + 60, start)
        self.assertEqual(expired[0][0], "expired")
        self.assertIsNone(expired[0][2])
        self.assertEqual(other.positions, {})
        self.assertAlmostEqual(other.cash, 50.0)
        self.assertEqual(other._reserved, 0.0)

    def test_resting_sell_fills_when_the_bid_crosses(self) -> None:
        broker = PaperBroker(cash=50.0, max_position_pct=0.25, paper_only=True)
        start = datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc)
        book = _ladder(0.70, 0.74, 100.0)
        parked = broker.place_limit(
            "m", "sell", 0.74, 8.0, 90.0, start.timestamp(), book, venue="polymarket_us"
        )
        self.assertTrue(parked.accepted)
        quiet = broker.poll_limits({"m": book}, start.timestamp() + 5, start)
        self.assertEqual(quiet, [])
        crossed = _ladder(0.74, 0.76, 20.0)
        events = broker.poll_limits({"m": crossed}, start.timestamp() + 10, start)
        self.assertEqual(events[0][0], "filled")
        self.assertEqual(events[0][2].side, "short")
        self.assertEqual(events[0][2].fees, 0.0)
        self.assertGreater(broker.cash, 50.0)

    def test_depth_cap_and_no_penalty_without_a_ladder(self) -> None:
        book = TopOfBook(
            best_bid=0.50,
            best_ask=0.54,
            bids=(BookLevel(0.50, 1_000.0), BookLevel(0.46, 5_000.0)),
            asks=(BookLevel(0.54, 1_000.0), BookLevel(0.58, 5_000.0)),
        )
        self.assertAlmostEqual(depth_capped_shares(book, "bid", 10_000.0), 100.0)
        self.assertAlmostEqual(depth_capped_shares(book, "ask", 10_000.0), 100.0)
        sized = TopOfBook(best_bid=0.50, best_ask=0.54, bid_size=1_000.0, ask_size=1_000.0)
        self.assertEqual(depth_capped_shares(sized, "bid", 100.0), 0.0)
        bare = TopOfBook(best_bid=0.50, best_ask=0.54)
        refused = plan_fill(bare, "buy", shares=10.0, allow_penalty=False)
        self.assertFalse(refused.accepted)
        self.assertEqual(refused.reason, "no_ladder")
        penalized = plan_fill(bare, "buy", shares=10.0, allow_penalty=True)
        self.assertTrue(penalized.accepted)
        self.assertEqual(penalized.depth_source, "penalty")


class SpreadTests(unittest.TestCase):
    def test_quotes_both_sides_and_flattens_before_the_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), SPREAD_MM)
            college = _us("duke", 0.48, 0.51, title="Duke vs UNC", category="ncaab")
            quoted = _step(engine, _when(900, 30), [college])
            self.assertIsNone(quoted.trade_opened)
            sides = sorted(order.side for order in engine._broker.resting)
            self.assertEqual(sides, ["buy", "sell"])
            self.assertAlmostEqual(engine._broker.cash, 50.0)

            filled = _step(engine, _when(900, 60), [_us("duke", 0.46, 0.48, title="Duke vs UNC")])
            self.assertEqual(filled.trade_opened, "duke")
            trade = engine._open_trades["duke"]
            self.assertEqual(trade.entry_fee, 0.0)
            self.assertEqual(trade.entry_depth_source, "maker")
            self.assertLessEqual(trade.cost, 50.0 * 0.10 + 0.05)

            flat = _step(
                engine,
                _when(900, 90),
                [_us("duke", 0.46, 0.49, title="Duke vs UNC", seconds_to_start=60.0)],
            )
            self.assertIn("duke", flat.trades_closed)
            self.assertEqual(engine._state.trade_history[-1].exit_reason, "flatten")
            self.assertEqual(engine._state.trade_history[-1].depth_source, "book")
            self.assertNotIn("duke", engine._open_trades)

    def test_skips_nba_tight_spreads_and_books_without_a_ladder(self) -> None:
        when = _when(900, 30)
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), SPREAD_MM)
            nba = _step(
                engine,
                when,
                [_us("nba", 0.48, 0.52, title="Lakers vs Celtics", category="nba")],
            )
            self.assertEqual(nba.note, "wrong sport")
            self.assertEqual(engine._broker.resting, [])
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), SPREAD_MM)
            tight = _step(engine, when, [_us("tight", 0.50, 0.51, title="Duke vs UNC")])
            self.assertEqual(tight.note, "spread too tight")
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), SPREAD_MM)
            bare = _us(
                "bare",
                0.48,
                0.52,
                title="UFC main event",
                category="ufc",
                market_type="ufc_fight_winner",
                book=TopOfBook(best_bid=0.48, best_ask=0.52, bid_size=400, ask_size=400),
            )
            result = _step(engine, when, [bare])
            self.assertEqual(result.note, "no ladder")
            self.assertEqual(engine._broker.resting, [])

    def test_us_rejection_wins_over_an_earlier_wrong_venue(self) -> None:
        when = _when(900, 30)
        intl = _us(
            "intl",
            0.48,
            0.52,
            venue="polymarket",
            market_type="total",
            title="Duke total",
            category="ncaab",
        )
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), SPREAD_MM)
            only = _step(engine, when, [intl])
            self.assertEqual(only.note, "wrong venue")
            self.assertEqual(engine._broker.resting, [])
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), SPREAD_MM)
            nba = _step(
                engine,
                when,
                [
                    intl,
                    _us("nba", 0.48, 0.52, title="Lakers vs Celtics", category="nba"),
                ],
            )
            self.assertEqual(nba.note, "wrong sport")
            self.assertEqual(engine._broker.resting, [])
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), SPREAD_MM)
            quoted = _step(
                engine,
                when,
                [
                    intl,
                    _us("duke", 0.48, 0.51, title="Duke vs UNC", category="ncaab"),
                ],
            )
            self.assertEqual(quoted.note, "resting")
            self.assertEqual(
                [order.market_id for order in engine._broker.resting],
                ["duke", "duke"],
            )


class VenueLagTests(unittest.TestCase):
    def test_shadows_a_three_cent_lag_and_tracks_markout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), VENUE_LAG)
            us = _us("us", 0.40, 0.42, title="Lakers vs Celtics", category="nba")
            kalshi = _us(
                "kx",
                0.45,
                0.47,
                venue="kalshi",
                title="Lakers at Celtics",
                category="nba",
            )
            first = _step(engine, _when(900, 20), [us, kalshi])
            self.assertIsNone(first.trade_opened)
            self.assertEqual(first.note, "shadow")
            self.assertEqual(engine._open_trades, {})
            self.assertEqual(engine._broker.resting, [])
            self.assertAlmostEqual(engine._broker.cash, 50.0)
            path = Path(tmp) / "venue_lag" / "shadow_log.jsonl"
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(rows[0]["status"], "shadow")
            self.assertEqual(rows[0]["side"], "buy")
            self.assertEqual(rows[0]["reference_venue"], "kalshi")
            self.assertGreaterEqual(rows[0]["lag"], 0.03)

            later_us = _us("us", 0.44, 0.46, title="Lakers vs Celtics", category="nba")
            _step(engine, _when(900, 50), [later_us, kalshi])
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            markouts = [row for row in rows if row["status"] == "markout"]
            self.assertEqual(len(markouts), 1)
            self.assertAlmostEqual(markouts[0]["markout"], 0.04)
            self.assertAlmostEqual(engine._broker.cash, 50.0)
            self.assertEqual(engine._broker.positions, {})

    def test_two_cent_lag_is_not_a_shadow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), VENUE_LAG)
            us = _us("us", 0.40, 0.42, title="Lakers vs Celtics")
            kalshi = _us("kx", 0.42, 0.44, venue="kalshi", title="Lakers at Celtics")
            result = _step(engine, _when(900, 20), [us, kalshi])
            self.assertIsNone(result.trade_opened)
            self.assertEqual(engine._shadows, {})
            self.assertFalse((Path(tmp) / "venue_lag" / "shadow_log.jsonl").exists())
            self.assertAlmostEqual(engine._broker.cash, 50.0)


class LivePaperOnlyTests(unittest.TestCase):
    def test_passive_and_shadow_do_not_route_live(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for spec in (EVERY15, VENUE_LAG):
                engine = _engine(root, spec)
                engine._allow_live = True
                us = _us("us", 0.40, 0.42, title="Lakers vs Celtics", category="nba")
                kalshi = _us("kx", 0.46, 0.48, venue="kalshi", title="Lakers at Celtics")
                with patch.object(engine, "_enforce_halt", return_value=""):
                    with patch.object(engine, "_hydrate_live_positions"):
                        with patch.object(engine, "_routing_live", return_value=True):
                            result = _step(engine, _when(900, 60), [us, kalshi])
                self.assertIsNone(result.trade_opened)
                self.assertIn("paper-only", result.note)
                self.assertEqual(engine._broker.resting, [])
                self.assertEqual(engine._open_trades, {})
                self.assertAlmostEqual(engine._broker.cash, 50.0)


if __name__ == "__main__":
    unittest.main()
