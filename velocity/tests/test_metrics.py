"""P&L, expectancy, daily target, and reaction latency."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from velocity.metrics.performance import PerformanceBook, daily_target_band, mean_pnl

START = datetime(2026, 12, 5, 18, 0, tzinfo=timezone.utc)


class MetricsTests(unittest.TestCase):
    def test_expectancy_and_empty_sample(self) -> None:
        self.assertIsNone(mean_pnl([]))
        book = PerformanceBook()
        self.assertIsNone(book.expectancy())
        book.record_trade(1.0)
        book.record_trade(-1.0)
        book.record_trade(1.0)
        self.assertAlmostEqual(book.expectancy(), 1.0 / 3.0)
        self.assertAlmostEqual(book.total_pnl(), 1.0)

    def test_expectancy_window_is_the_tail(self) -> None:
        book = PerformanceBook()
        book.record_trade(-10.0, fees=0.5)
        book.record_trade(1.0)
        book.record_trade(1.0)
        self.assertAlmostEqual(book.expectancy(window=2), 1.0)
        self.assertAlmostEqual(book.total_fees(), 0.5)

    def test_daily_target_band(self) -> None:
        self.assertEqual(daily_target_band(49.99), "below")
        self.assertEqual(daily_target_band(50.0), "inside")
        self.assertEqual(daily_target_band(200.0), "inside")
        self.assertEqual(daily_target_band(200.01), "above")

    def test_reaction_latency(self) -> None:
        book = PerformanceBook()
        sample = book.record_reaction("game", START, START + timedelta(milliseconds=1500))
        self.assertAlmostEqual(sample.latency_seconds, 1.5)
        book.record_reaction("game", START, START + timedelta(seconds=0.5))
        self.assertAlmostEqual(book.mean_latency_seconds(), 1.0)

    def test_decision_before_the_move_is_rejected(self) -> None:
        book = PerformanceBook()
        with self.assertRaises(ValueError):
            book.record_reaction("game", START, START - timedelta(seconds=1))

    def test_max_drawdown_of_cumulative_pnl(self) -> None:
        book = PerformanceBook()
        for net in (5.0, -2.0, -4.0, 3.0):
            book.record_trade(net)
        self.assertAlmostEqual(book.max_drawdown(), 6.0)


if __name__ == "__main__":
    unittest.main()
