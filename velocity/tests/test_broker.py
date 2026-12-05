"""Paper fills use the bid or the ask, and the ledger stays local."""

from __future__ import annotations

import pathlib
import unittest
from datetime import datetime, timezone

from velocity.models import TopOfBook
from velocity.paper_broker.broker import PaperBroker

WHEN = datetime(2026, 12, 5, 18, 0, tzinfo=timezone.utc)


class PaperBrokerTests(unittest.TestCase):
    def test_buy_pays_the_ask_and_sell_hits_the_bid(self) -> None:
        broker = PaperBroker(cash=50.0)
        book = TopOfBook(best_bid=0.40, best_ask=0.50, bid_size=100.0, ask_size=100.0)
        bought = broker.buy("game", 5.0, book, WHEN)
        self.assertTrue(bought.accepted)
        self.assertEqual(bought.fill.price, 0.50)
        self.assertNotEqual(bought.fill.price, 0.45)
        self.assertAlmostEqual(bought.fill.shares, 10.0)
        self.assertAlmostEqual(broker.cash, 45.0)

        sold = broker.sell("game", book, ts=WHEN)
        self.assertTrue(sold.accepted)
        self.assertEqual(sold.fill.price, 0.40)
        self.assertNotEqual(sold.fill.price, 0.45)
        self.assertAlmostEqual(sold.fill.realized_pnl, -1.0)
        self.assertAlmostEqual(broker.cash, 49.0)
        self.assertNotIn("game", broker.positions)

    def test_round_trip_profit_uses_bid_and_ask(self) -> None:
        broker = PaperBroker(cash=50.0)
        entry = TopOfBook(best_bid=0.48, best_ask=0.50, bid_size=100.0, ask_size=100.0)
        exit_book = TopOfBook(best_bid=0.60, best_ask=0.63, bid_size=100.0, ask_size=100.0)
        broker.buy("game", 5.0, entry, WHEN)
        sold = broker.sell("game", exit_book, ts=WHEN)
        self.assertAlmostEqual(sold.fill.realized_pnl, 1.0)
        self.assertAlmostEqual(broker.cash, 51.0)

    def test_missing_ask_or_bid_refuses_the_fill(self) -> None:
        broker = PaperBroker(cash=50.0)
        no_ask = TopOfBook(best_bid=0.40, best_ask=None, bid_size=10.0, ask_size=0.0)
        refused = broker.buy("game", 5.0, no_ask, WHEN)
        self.assertFalse(refused.accepted)
        self.assertEqual(refused.reason, "no_ask")
        self.assertEqual(broker.cash, 50.0)

        book = TopOfBook(best_bid=0.40, best_ask=0.50, bid_size=10.0, ask_size=10.0)
        broker.buy("game", 5.0, book, WHEN)
        no_bid = TopOfBook(best_bid=None, best_ask=0.55, bid_size=0.0, ask_size=10.0)
        refused_sell = broker.sell("game", no_bid, ts=WHEN)
        self.assertEqual(refused_sell.reason, "no_bid")
        self.assertIn("game", broker.positions)

    def test_thin_displayed_size_pays_a_penalty_instead_of_a_partial(self) -> None:
        """A $5 buy is not cut down to the 4 shares on the ask.

        Spread is 0.10 and the touch-sized order is 10 shares, so the
        penalty is 0.10 * (10 / 4) = 0.25 and the fill is 0.75.
        """
        broker = PaperBroker(cash=50.0)
        book = TopOfBook(best_bid=0.40, best_ask=0.50, bid_size=100.0, ask_size=4.0)
        bought = broker.buy("game", 5.0, book, WHEN)
        self.assertTrue(bought.accepted)
        self.assertEqual(bought.fill.depth_source, "penalty")
        self.assertAlmostEqual(bought.fill.price, 0.75)
        self.assertAlmostEqual(bought.fill.shares, 5.0 / 0.75)
        self.assertAlmostEqual(bought.fill.notional + bought.fill.fees, 5.0)
        self.assertAlmostEqual(broker.cash, 45.0)

    def test_fees_come_out_of_the_budget(self) -> None:
        broker = PaperBroker(cash=50.0, fee_rate=0.10)
        book = TopOfBook(best_bid=0.40, best_ask=0.50, bid_size=100.0, ask_size=100.0)
        bought = broker.buy("game", 5.5, book, WHEN)
        self.assertAlmostEqual(bought.fill.notional, 5.0)
        self.assertAlmostEqual(bought.fill.fees, 0.5)
        self.assertAlmostEqual(broker.cash, 44.5)

    def test_all_in_and_oversized_budgets_are_refused(self) -> None:
        broker = PaperBroker(cash=50.0)
        book = TopOfBook(best_bid=0.40, best_ask=0.50, bid_size=1_000.0, ask_size=1_000.0)
        all_in = broker.buy("game", 50.0, book, WHEN)
        self.assertEqual(all_in.reason, "all_in")
        oversized = broker.buy("game", 20.0, book, WHEN)
        self.assertEqual(oversized.reason, "exceeds_position_cap")
        self.assertEqual(broker.cash, 50.0)
        self.assertEqual(broker.fills, [])

    def test_mark_uses_the_bid(self) -> None:
        broker = PaperBroker(cash=50.0)
        book = TopOfBook(best_bid=0.40, best_ask=0.50, bid_size=100.0, ask_size=100.0)
        broker.buy("game", 5.0, book, WHEN)
        marked = broker.unrealized("game", book)
        self.assertAlmostEqual(marked, -1.0)

    def test_short_sells_the_bid_and_covers_on_the_ask(self) -> None:
        broker = PaperBroker(cash=50.0)
        entry = TopOfBook(best_bid=0.60, best_ask=0.62, bid_size=100.0, ask_size=100.0)
        opened = broker.open_short("game", 6.0, entry, WHEN)
        self.assertTrue(opened.accepted)
        self.assertEqual(opened.fill.price, 0.60)
        self.assertEqual(broker.positions["game"].side, "short")
        self.assertGreater(broker.cash, 50.0)

        cover_book = TopOfBook(best_bid=0.48, best_ask=0.50, bid_size=100.0, ask_size=100.0)
        closed = broker.cover("game", cover_book, ts=WHEN)
        self.assertTrue(closed.accepted)
        self.assertEqual(closed.fill.price, 0.50)
        self.assertGreater(closed.fill.realized_pnl, 0.0)
        self.assertNotIn("game", broker.positions)
        self.assertGreater(broker.cash, 50.0)

    def test_short_refuses_an_all_in_budget(self) -> None:
        broker = PaperBroker(cash=50.0)
        book = TopOfBook(best_bid=0.60, best_ask=0.62, bid_size=1_000.0, ask_size=1_000.0)
        refused = broker.open_short("game", 50.0, book, WHEN)
        self.assertEqual(refused.reason, "all_in")
        self.assertEqual(broker.cash, 50.0)

    def test_live_mode_cannot_be_constructed(self) -> None:
        with self.assertRaises(ValueError):
            PaperBroker(cash=50.0, paper_only=False)

    def test_source_does_not_name_a_mid_price(self) -> None:
        source = pathlib.Path(__file__).resolve().parents[1] / "paper_broker" / "broker.py"
        self.assertNotIn("mid", source.read_text(encoding="utf-8").lower())


if __name__ == "__main__":
    unittest.main()
