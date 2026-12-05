"""Momentum, reversal, and exit priority."""

from __future__ import annotations

import unittest

from velocity.models import PricePoint
from velocity.profiles import EVERY15
from velocity.signals.conviction import entry_block_reason, momentum_confirmed
from velocity.signals.exits import choose_exit, hard_stop_triggered
from velocity.signals.momentum import read_momentum, retrace_triggered


def _points(*pairs: tuple) -> list:
    return [PricePoint(ts=ts, price=price) for ts, price in pairs]


class MomentumTests(unittest.TestCase):
    def test_up_move_is_ready_when_it_clears_the_minimum(self) -> None:
        read = read_momentum(_points((0.0, 0.40), (60.0, 0.46)), 60.0, 120.0, 0.05)
        self.assertEqual(read.direction, 1)
        self.assertAlmostEqual(read.velocity_per_minute, 0.06)
        self.assertAlmostEqual(read.net_change, 0.06)
        self.assertTrue(read.ready)

    def test_small_move_keeps_direction_but_is_not_ready(self) -> None:
        read = read_momentum(_points((0.0, 0.40), (60.0, 0.46)), 60.0, 120.0, 0.10)
        self.assertEqual(read.direction, 1)
        self.assertFalse(read.ready)

    def test_one_print_is_not_momentum(self) -> None:
        read = read_momentum(_points((0.0, 0.40)), 0.0, 60.0, 0.01)
        self.assertFalse(read.ready)
        self.assertEqual(read.direction, 0)


class ConvictionMomentumTests(unittest.TestCase):
    def test_one_tick_and_a_flat_tape_are_not_confirmed(self) -> None:
        one = _points((0.0, 0.50), (60.0, 0.56))
        self.assertFalse(
            momentum_confirmed(one, 60.0, 180.0, 0.03, 3, 60.0)
        )
        jumped = _points((0.0, 0.50), (30.0, 0.501), (60.0, 0.56))
        self.assertFalse(
            momentum_confirmed(jumped, 60.0, 180.0, 0.03, 3, 60.0)
        )
        flat = _points((0.0, 0.50), (30.0, 0.50), (60.0, 0.50))
        self.assertFalse(
            momentum_confirmed(flat, 60.0, 180.0, 0.03, 3, 60.0)
        )

    def test_a_rise_that_holds_the_high_is_confirmed(self) -> None:
        rise = _points((0.0, 0.50), (30.0, 0.53), (60.0, 0.56))
        self.assertTrue(
            momentum_confirmed(rise, 60.0, 180.0, 0.03, 3, 60.0)
        )
        faded = _points((0.0, 0.50), (30.0, 0.56), (60.0, 0.53))
        self.assertFalse(
            momentum_confirmed(faded, 60.0, 180.0, 0.03, 3, 60.0)
        )

    def test_extreme_price_is_blocked_before_the_tape_matters(self) -> None:
        from velocity.models import MarketCandidate, TopOfBook

        favorite = MarketCandidate(
            market_id="fav",
            venue="polymarket",
            title="Under",
            category="sports",
            bid_depth_dollars=5_000.0,
            ask_depth_dollars=5_000.0,
            volume_dollars=20_000.0,
            price_velocity=0.02,
            last_update_age_seconds=1.0,
            seconds_to_resolution=3_600.0,
            is_live=True,
            hit_probability=0.62,
            expected_return=0.12,
            book=TopOfBook(best_bid=0.91, best_ask=0.93, bid_size=100.0, ask_size=100.0),
        )
        reason = entry_block_reason(favorite, 1.0, _points((0.0, 0.91)), 0.0, EVERY15)
        self.assertEqual(reason, "extreme price")


class ReversalTests(unittest.TestCase):
    def test_long_retrace_from_the_peak(self) -> None:
        prices = _points((0.0, 0.50), (1.0, 0.58), (2.0, 0.54))
        self.assertTrue(retrace_triggered(prices, "long", 0.03))

    def test_long_still_at_the_high_has_not_turned(self) -> None:
        prices = _points((0.0, 0.50), (1.0, 0.55), (2.0, 0.58))
        self.assertFalse(retrace_triggered(prices, "long", 0.03))

    def test_short_retrace_from_the_trough(self) -> None:
        prices = _points((0.0, 0.50), (1.0, 0.42), (2.0, 0.46))
        self.assertTrue(retrace_triggered(prices, "short", 0.03))

    def test_retrace_inside_the_threshold_holds(self) -> None:
        prices = _points((0.0, 0.50), (1.0, 0.58), (2.0, 0.56))
        self.assertFalse(retrace_triggered(prices, "long", 0.03))


class ExitTests(unittest.TestCase):
    def test_hard_stop_boundary(self) -> None:
        self.assertTrue(hard_stop_triggered(-1.5, 10.0, 0.15))
        self.assertFalse(hard_stop_triggered(-1.4, 10.0, 0.15))

    def test_hard_stop_outranks_reversal_and_the_window(self) -> None:
        prices = _points((0.0, 0.50), (1.0, 0.58), (2.0, 0.50))
        reason = choose_exit(
            now=1_000.0,
            entered_at=0.0,
            window_seconds=15.0,
            unrealized_pnl=-2.0,
            cost=10.0,
            stop_fraction=0.15,
            prices=prices,
            side="long",
            retrace_threshold=0.03,
        )
        self.assertEqual(reason, "hard_stop")

    def test_reversal_outranks_the_window(self) -> None:
        prices = _points((0.0, 0.50), (1.0, 0.58), (2.0, 0.54))
        reason = choose_exit(
            now=1_000.0,
            entered_at=0.0,
            window_seconds=15.0,
            unrealized_pnl=-0.1,
            cost=10.0,
            stop_fraction=0.15,
            prices=prices,
            side="long",
            retrace_threshold=0.03,
        )
        self.assertEqual(reason, "reversal")

    def test_window_end_when_the_tape_has_not_turned(self) -> None:
        prices = _points((0.0, 0.50), (1.0, 0.52), (2.0, 0.53))
        reason = choose_exit(
            now=900.0,
            entered_at=0.0,
            window_seconds=900.0,
            unrealized_pnl=0.2,
            cost=5.0,
            stop_fraction=0.15,
            prices=prices,
            side="long",
            retrace_threshold=0.03,
        )
        self.assertEqual(reason, "window_end")

    def test_open_position_stays_when_nothing_has_fired(self) -> None:
        prices = _points((0.0, 0.50), (1.0, 0.52), (2.0, 0.53))
        reason = choose_exit(
            now=100.0,
            entered_at=0.0,
            window_seconds=900.0,
            unrealized_pnl=0.2,
            cost=5.0,
            stop_fraction=0.15,
            prices=prices,
            side="long",
            retrace_threshold=0.03,
        )
        self.assertIsNone(reason)


if __name__ == "__main__":
    unittest.main()
