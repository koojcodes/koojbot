"""Book walks, venue fees, and net P&L. No network."""

from __future__ import annotations

import json
import logging
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from velocity.fees import (
    kalshi_maker_fee,
    kalshi_multipliers,
    kalshi_taker_fee,
    maker_fee,
    polymarket_maker_fee,
    polymarket_taker_fee,
    taker_fee,
)
from velocity.models import BookLevel, TopOfBook
from velocity.paper_broker.broker import PaperBroker
from velocity.paper_broker.impact import plan_fill
from velocity.persistence.store import PaperState, TradeRecord, save_state

WHEN = datetime(2026, 12, 5, 18, 0, tzinfo=timezone.utc)


def _asks() -> TopOfBook:
    return TopOfBook(
        best_bid=0.48,
        best_ask=0.50,
        bid_size=3.0,
        ask_size=4.0,
        bids=(BookLevel(0.48, 3.0), BookLevel(0.46, 10.0)),
        asks=(BookLevel(0.50, 4.0), BookLevel(0.52, 4.0), BookLevel(0.54, 10.0)),
    )


class BookWalkTests(unittest.TestCase):
    def test_thin_book_walks_to_a_volume_weighted_price(self) -> None:
        plan = plan_fill(_asks(), "buy", shares=10.0)
        self.assertTrue(plan.accepted)
        self.assertEqual(plan.depth_source, "book")
        # 4 @ 0.50 + 4 @ 0.52 + 2 @ 0.54 = 5.16
        self.assertAlmostEqual(plan.notional, 5.16)
        self.assertAlmostEqual(plan.price, 0.516)
        self.assertAlmostEqual(plan.shares, 10.0)
        self.assertGreater(plan.price, plan.touch)

    def test_insufficient_depth_uses_the_liquidity_penalty(self) -> None:
        book = TopOfBook(best_bid=0.40, best_ask=0.50, bid_size=4.0, ask_size=4.0)
        plan = plan_fill(book, "buy", budget=5.0)
        self.assertTrue(plan.accepted)
        self.assertEqual(plan.depth_source, "penalty")
        # Touch size is 10 shares against 4 visible. Penalty is 0.10 * 10/4.
        self.assertAlmostEqual(plan.penalty_per_share, 0.25)
        self.assertAlmostEqual(plan.price, 0.75)
        self.assertAlmostEqual(plan.shares, 5.0 / 0.75)
        self.assertGreater(plan.shares, book.ask_size)

    def test_missing_size_still_penalizes_instead_of_refusing(self) -> None:
        book = TopOfBook(best_bid=0.40, best_ask=0.50, bid_size=0.0, ask_size=0.0)
        plan = plan_fill(book, "buy", budget=5.0)
        self.assertTrue(plan.accepted)
        self.assertEqual(plan.depth_source, "penalty")
        # No visible size. Spread 0.10 times 10 shares / 25 assumed shares.
        self.assertAlmostEqual(plan.penalty_per_share, 0.04)
        self.assertAlmostEqual(plan.price, 0.54)

    def test_no_book_refuses_and_logs_the_reason(self) -> None:
        broker = PaperBroker(cash=50.0)
        empty = TopOfBook(best_bid=None, best_ask=None)
        with self.assertLogs("velocity.paper", level=logging.WARNING) as caught:
            refused = broker.buy("game", 5.0, empty, WHEN)
        self.assertFalse(refused.accepted)
        self.assertEqual(refused.reason, "no_ask")
        self.assertEqual(broker.cash, 50.0)
        self.assertEqual(broker.fills, [])
        self.assertTrue(any("no_ask" in line for line in caught.output))

        book = TopOfBook(best_bid=0.40, best_ask=0.50, bid_size=10.0, ask_size=10.0)
        broker.buy("game", 5.0, book, WHEN)
        no_bid = TopOfBook(best_bid=None, best_ask=0.55, bid_size=0.0, ask_size=10.0)
        with self.assertLogs("velocity.paper", level=logging.WARNING) as caught:
            refused_sell = broker.sell("game", no_bid, ts=WHEN)
        self.assertEqual(refused_sell.reason, "no_bid")
        self.assertIn("game", broker.positions)
        self.assertTrue(any("no_bid" in line for line in caught.output))

    def test_short_walks_bids_and_cover_walks_asks(self) -> None:
        """A fade short hits bids. The cover hits asks. Neither uses the mid."""
        broker = PaperBroker(cash=50.0)
        entry = TopOfBook(
            best_bid=0.60,
            best_ask=0.62,
            bid_size=3.0,
            ask_size=20.0,
            bids=(BookLevel(0.60, 3.0), BookLevel(0.58, 10.0)),
            asks=(BookLevel(0.62, 20.0),),
        )
        opened = broker.open_short("game", 4.8, entry, WHEN)
        self.assertTrue(opened.accepted)
        self.assertEqual(opened.fill.depth_source, "book")
        # 3 @ 0.60 + 5 @ 0.58 = 4.70, on 8 shares.
        self.assertAlmostEqual(opened.fill.shares, 8.0)
        self.assertAlmostEqual(opened.fill.price, 4.70 / 8.0)
        self.assertLess(opened.fill.price, 0.60)

        cover_book = TopOfBook(
            best_bid=0.50,
            best_ask=0.52,
            bid_size=20.0,
            ask_size=2.0,
            asks=(BookLevel(0.52, 2.0), BookLevel(0.55, 10.0)),
        )
        closed = broker.cover("game", cover_book, ts=WHEN)
        self.assertTrue(closed.accepted)
        self.assertEqual(closed.fill.depth_source, "book")
        # 2 @ 0.52 + 6 @ 0.55 = 4.34
        self.assertAlmostEqual(closed.fill.notional, 4.34)
        self.assertAlmostEqual(closed.fill.price, 4.34 / 8.0)
        self.assertGreater(closed.fill.price, 0.52)
        self.assertNotIn("game", broker.positions)


class FeeScheduleTests(unittest.TestCase):
    def test_kalshi_taker_table(self) -> None:
        self.assertAlmostEqual(kalshi_taker_fee(1, 0.50), 0.02)
        self.assertAlmostEqual(kalshi_taker_fee(100, 0.50), 1.75)
        self.assertAlmostEqual(kalshi_taker_fee(100, 0.05), 0.34)
        self.assertAlmostEqual(kalshi_taker_fee(100, 0.10), 0.63)
        self.assertAlmostEqual(kalshi_taker_fee(100, 0.30), 1.47)
        self.assertAlmostEqual(kalshi_taker_fee(100, 0.99), 0.07)

    def test_kalshi_maker_and_series_multiplier(self) -> None:
        self.assertAlmostEqual(kalshi_maker_fee(100, 0.50, multiplier=0.0), 0.0)
        self.assertAlmostEqual(kalshi_maker_fee(100, 0.50, multiplier=1.0), 0.44)
        taker_m, maker_m = kalshi_multipliers("KXNFLGAME-26DEC05DALVAN-DAL")
        self.assertEqual(taker_m, 1.0)
        self.assertEqual(maker_m, 1.0)
        self.assertEqual(kalshi_multipliers("KXMLBGAME-26DEC05X")[0], 0.5)
        self.assertAlmostEqual(
            taker_fee("kalshi", 100, 0.50, ticker="KXMLBGAME-26DEC05X"),
            0.88,
        )
        self.assertAlmostEqual(maker_fee("kalshi", 100, 0.50, ticker="KXOTHER-1"), 0.0)
        self.assertAlmostEqual(taker_fee("kalshi", 100, 0.50, ticker="KXOTHER-1"), 1.75)

    def test_polymarket_sports_table(self) -> None:
        self.assertAlmostEqual(polymarket_taker_fee(100, 0.50), 1.25)
        self.assertAlmostEqual(polymarket_taker_fee(100, 0.30), 1.05)
        self.assertAlmostEqual(polymarket_taker_fee(100, 0.70), 1.05)
        self.assertAlmostEqual(polymarket_taker_fee(100, 0.01), 0.0495)
        self.assertEqual(polymarket_maker_fee(100, 0.50), 0.0)
        self.assertEqual(polymarket_taker_fee(0.001, 0.01), 0.0)
        self.assertAlmostEqual(taker_fee("polymarket", 100, 0.50), 1.25)
        self.assertEqual(maker_fee("polymarket", 100, 0.50), 0.0)


class NetPnlTests(unittest.TestCase):
    def test_round_trip_net_is_after_fees_and_the_walk(self) -> None:
        broker = PaperBroker(cash=50.0)
        bought = broker.buy("game", 5.0, _asks(), WHEN, venue="polymarket")
        self.assertTrue(bought.accepted)
        self.assertEqual(bought.fill.depth_source, "book")
        self.assertGreater(bought.fill.price, 0.50)
        entry_fee = bought.fill.fees
        self.assertAlmostEqual(
            entry_fee,
            polymarket_taker_fee(bought.fill.shares, bought.fill.price),
        )
        self.assertGreater(entry_fee, 0.0)

        exit_book = TopOfBook(
            best_bid=0.60,
            best_ask=0.63,
            bid_size=2.0,
            ask_size=20.0,
            bids=(BookLevel(0.60, 2.0), BookLevel(0.58, 20.0)),
        )
        sold = broker.sell("game", exit_book, ts=WHEN, venue="polymarket")
        self.assertTrue(sold.accepted)
        self.assertEqual(sold.fill.depth_source, "book")
        self.assertLess(sold.fill.price, 0.60)
        gross = sold.fill.notional - bought.fill.notional
        self.assertAlmostEqual(
            sold.fill.realized_pnl,
            gross - entry_fee - sold.fill.fees,
        )
        touch_gross = (0.60 - 0.50) * bought.fill.shares
        self.assertLess(sold.fill.realized_pnl, touch_gross)
        self.assertAlmostEqual(broker.cash, 50.0 + sold.fill.realized_pnl)

    def test_legacy_trade_record_fills_missing_fields_with_zero(self) -> None:
        restored = TradeRecord.from_dict(
            {
                "trade_id": "old",
                "market_id": "m",
                "venue": "kalshi",
                "title": "Old",
                "side": "long",
                "entry_price": 0.40,
                "exit_price": 0.50,
                "shares": 10.0,
                "cost": 4.0,
                "proceeds": 5.0,
                "gross_pnl": 1.0,
                "fees": 0.0,
                "net_pnl": 1.0,
                "entry_ts": "2026-12-01T00:00:00+00:00",
                "exit_ts": "2026-12-01T00:15:00+00:00",
                "exit_reason": "window_end",
            }
        )
        self.assertEqual(restored.entry_fee, 0.0)
        self.assertEqual(restored.exit_fee, 0.0)
        self.assertEqual(restored.entry_slippage_cost, 0.0)
        self.assertEqual(restored.exit_slippage_cost, 0.0)
        self.assertEqual(restored.mid_at_entry, 0.0)
        self.assertEqual(restored.fill_entry_price, 0.0)
        self.assertEqual(restored.depth_source, "")


class EngineRecordTests(unittest.TestCase):
    def test_a_closed_trade_stores_the_fill_fields(self) -> None:
        import asyncio

        from velocity.engine.loop import VelocityEngine
        from velocity.models import MarketCandidate
        from velocity.tests.test_loop import _FakeMarketFeed, _FakeSports, make_candidate

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = VelocityEngine(state_dir=root)
            engine._polymarket_feed = _FakeMarketFeed(
                [make_candidate("mkt", price=0.62, velocity=0.008)]
            )
            engine._kalshi_feed = _FakeMarketFeed([])
            engine._sports_feed = _FakeSports()
            opened = datetime(2026, 12, 5, 3, 0, tzinfo=timezone.utc)
            first = asyncio.run(engine.step(opened))
            self.assertEqual(first.trade_opened, "mkt")

            later_book = TopOfBook(best_bid=0.72, best_ask=0.74, bid_size=500.0, ask_size=500.0)
            flat = MarketCandidate(
                market_id="mkt",
                venue="polymarket",
                title="Test Market mkt",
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
                book=later_book,
            )
            engine._polymarket_feed = _FakeMarketFeed([flat])
            closed = asyncio.run(
                engine.step(datetime(2026, 12, 5, 3, 30, tzinfo=timezone.utc))
            )
            self.assertIn("mkt", closed.trades_closed)
            trade = engine._state.trade_history[-1]
            self.assertEqual(trade.depth_source, "book")
            self.assertGreater(trade.entry_fee, 0.0)
            self.assertGreater(trade.exit_fee, 0.0)
            self.assertAlmostEqual(trade.fees, trade.entry_fee + trade.exit_fee)
            self.assertAlmostEqual(trade.net_pnl, trade.gross_pnl - trade.fees)
            self.assertAlmostEqual(trade.fill_entry_price, trade.entry_price)
            self.assertAlmostEqual(trade.fill_exit_price, trade.exit_price)
            self.assertGreater(trade.entry_slippage_cost, 0.0)
            self.assertGreater(trade.mid_at_entry, 0.0)
            self.assertLess(trade.net_pnl, trade.gross_pnl)
            payload = json.loads((root / "paper_state.json").read_text(encoding="utf-8"))
            stored = payload["trade_history"][-1]
            for key in (
                "mid_at_entry",
                "fill_entry_price",
                "entry_slippage_cost",
                "mid_at_exit",
                "fill_exit_price",
                "exit_slippage_cost",
                "entry_fee",
                "exit_fee",
                "fees",
                "gross_pnl",
                "net_pnl",
                "depth_source",
            ):
                self.assertIn(key, stored)


class ScoreAndRepriceTests(unittest.TestCase):
    def test_scoreboard_uses_net_and_sums_fees_and_slippage(self) -> None:
        from velocity.scoreboard import load_scoreboard, write_scoreboard

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = PaperState(
                bankroll=80.0,
                peak=80.0,
                net_pnls=[1.0],
                trade_history=[
                    TradeRecord(
                        trade_id="t",
                        market_id="m",
                        venue="polymarket",
                        title="Game",
                        side="long",
                        entry_price=0.50,
                        exit_price=0.60,
                        shares=10.0,
                        cost=5.0,
                        proceeds=6.0,
                        gross_pnl=1.25,
                        fees=0.25,
                        net_pnl=1.0,
                        entry_ts="2026-12-05T00:00:00+00:00",
                        exit_ts="2026-12-05T00:15:00+00:00",
                        exit_reason="window_end",
                        entry_fee=0.10,
                        exit_fee=0.15,
                        entry_slippage_cost=0.20,
                        exit_slippage_cost=0.05,
                        depth_source="book",
                    )
                ],
            )
            save_state(state, root / "sniper")
            rows = load_scoreboard(root, ["sniper"])
            self.assertAlmostEqual(rows[0].pnl, 1.0)
            self.assertAlmostEqual(rows[0].bankroll, 51.0)
            self.assertAlmostEqual(rows[0].expectancy, 1.0)
            self.assertAlmostEqual(rows[0].total_fees, 0.25)
            self.assertAlmostEqual(rows[0].total_slippage, 0.25)
            dest = root / "scoreboard.json"
            write_scoreboard(rows, dest)
            payload = json.loads(dest.read_text(encoding="utf-8"))
            self.assertEqual(payload["profiles"][0]["total_fees"], 0.25)
            self.assertEqual(payload["profiles"][0]["total_slippage"], 0.25)

    def test_reprice_previews_without_writing_and_apply_rewrites(self) -> None:
        from velocity.scripts.reprice_history import main, reprice_trade

        legacy = TradeRecord(
            trade_id="old",
            market_id="KXNFLGAME-26DEC05DALVAN-DAL",
            venue="kalshi",
            title="Dallas",
            side="long",
            entry_price=0.40,
            exit_price=0.55,
            shares=10.0,
            cost=4.0,
            proceeds=5.5,
            gross_pnl=1.5,
            fees=0.0,
            net_pnl=1.5,
            entry_ts="2026-12-05T00:00:00+00:00",
            exit_ts="2026-12-05T00:15:00+00:00",
            exit_reason="window_end",
        )
        estimated, changed = reprice_trade(legacy)
        self.assertTrue(changed)
        self.assertEqual(estimated.depth_source, "penalty")
        self.assertGreater(estimated.fees, 0.0)
        self.assertGreater(estimated.entry_slippage_cost, 0.0)
        self.assertLess(estimated.net_pnl, legacy.net_pnl)
        self.assertAlmostEqual(estimated.net_pnl, estimated.gross_pnl - estimated.fees)
        again, changed_again = reprice_trade(estimated)
        self.assertFalse(changed_again)
        self.assertEqual(again.net_pnl, estimated.net_pnl)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = PaperState(trade_history=[legacy], net_pnls=[1.5], bankroll=51.5, profile="fade")
            save_state(state, root / "fade")
            before = (root / "fade" / "paper_state.json").read_text(encoding="utf-8")
            code = main(["--state-dir", str(root), "--profile", "fade"])
            self.assertEqual(code, 0)
            self.assertEqual((root / "fade" / "paper_state.json").read_text(encoding="utf-8"), before)

            code = main(["--state-dir", str(root), "--profile", "fade", "--apply"])
            self.assertEqual(code, 0)
            saved = json.loads((root / "fade" / "paper_state.json").read_text(encoding="utf-8"))
            self.assertLess(saved["trade_history"][0]["net_pnl"], 1.5)
            self.assertEqual(saved["trade_history"][0]["depth_source"], "penalty")
            self.assertAlmostEqual(saved["net_pnls"][0], saved["trade_history"][0]["net_pnl"])
            self.assertAlmostEqual(saved["bankroll"], 50.0 + saved["net_pnls"][0])


if __name__ == "__main__":
    unittest.main()
