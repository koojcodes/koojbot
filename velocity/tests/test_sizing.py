"""Adaptive sizing rules. Pure, no I/O."""

from __future__ import annotations

import unittest

from velocity.config import SizingConfig
from velocity.sizing.adaptive import (
    REASON_CUT,
    REASON_DAILY_HALT,
    REASON_DRAWDOWN,
    REASON_HALVED,
    REASON_HOLD,
    REASON_KELLY_CAP,
    REASON_NO_BANKROLL,
    REASON_POSITION_CAP,
    REASON_RAISED,
    REASON_WARMUP,
    AdaptiveSizer,
    half_kelly_fraction,
)


class AdaptiveSizerTests(unittest.TestCase):
    def test_starts_at_five_on_fifty(self) -> None:
        sizer = AdaptiveSizer()
        decision = sizer.decide()
        self.assertEqual(sizer.bankroll, 50.0)
        self.assertEqual(sizer.size, 5.0)
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.size, 5.0)
        self.assertLess(decision.size, sizer.bankroll)

    def test_decide_does_not_compound(self) -> None:
        sizer = AdaptiveSizer()
        sizer.decide()
        sizer.decide()
        self.assertEqual(sizer.size, 5.0)

    def test_warmup_holds_base_size_until_twenty_closes(self) -> None:
        sizer = AdaptiveSizer()
        for _ in range(19):
            decision = sizer.record_close(1.0)
        self.assertEqual(sizer.closed_count, 19)
        self.assertEqual(sizer.size, 5.0)
        self.assertEqual(decision.reason, REASON_WARMUP)
        self.assertIsNone(decision.expectancy)
        self.assertEqual(sizer.bankroll, 69.0)

    def test_twentieth_winning_window_raises_twenty_five_percent(self) -> None:
        sizer = AdaptiveSizer()
        for _ in range(20):
            decision = sizer.record_close(0.25)
        self.assertEqual(decision.reason, REASON_RAISED)
        self.assertAlmostEqual(decision.size, 6.25)
        self.assertAlmostEqual(decision.expectancy, 0.25)
        self.assertEqual(sizer.bankroll, 55.0)

    def test_expectancy_uses_only_the_last_twenty(self) -> None:
        sizer = AdaptiveSizer()
        for _ in range(5):
            sizer.record_close(-1.0)
        for _ in range(20):
            decision = sizer.record_close(0.25)
        self.assertEqual(decision.closed_trades, 25)
        self.assertAlmostEqual(decision.expectancy, 0.25)

    def test_fees_reduce_net_and_bankroll(self) -> None:
        sizer = AdaptiveSizer()
        for _ in range(20):
            decision = sizer.record_close(gross_pnl=1.0, fees=1.5)
        self.assertAlmostEqual(sizer.bankroll, 40.0)
        self.assertAlmostEqual(decision.expectancy, -0.5)
        self.assertEqual(sizer.nets()[-1], -0.5)

    def test_two_straight_losses_cut_even_when_last_three_are_net_positive(self) -> None:
        sizer = AdaptiveSizer()
        for _ in range(18):
            sizer.record_close(0.5)
        decision = sizer.record_close(-0.1)
        decision = sizer.record_close(-0.1)
        self.assertGreater(decision.expectancy, 0.0)
        self.assertEqual(decision.reason, REASON_CUT)
        self.assertAlmostEqual(decision.size, 2.5)

    def test_non_positive_expectancy_cuts(self) -> None:
        sizer = AdaptiveSizer()
        for _ in range(20):
            decision = sizer.record_close(-0.05)
        self.assertLessEqual(decision.expectancy, 0.0)
        self.assertEqual(decision.reason, REASON_CUT)
        self.assertAlmostEqual(decision.size, 2.5)

    def test_cut_floor_is_two_dollars(self) -> None:
        sizer = AdaptiveSizer()
        for _ in range(20):
            sizer.record_close(-0.01)
        self.assertAlmostEqual(sizer.size, 2.5)
        sizer.record_close(-0.01)
        self.assertAlmostEqual(sizer.size, 2.0)
        decision = sizer.record_close(-0.01)
        self.assertAlmostEqual(decision.stored_size, 2.0)
        self.assertEqual(decision.reason, REASON_CUT)

    def test_neither_rule_holds_size(self) -> None:
        sizer = AdaptiveSizer()
        for _ in range(20):
            sizer.record_close(1.0)
        self.assertAlmostEqual(sizer.size, 6.25)
        decision = sizer.record_close(-13.0)
        self.assertEqual(decision.reason, REASON_HOLD)
        self.assertAlmostEqual(decision.stored_size, 6.25)

    def test_drawdown_resets_to_base(self) -> None:
        sizer = AdaptiveSizer()
        for _ in range(20):
            sizer.record_close(1.0)
        self.assertAlmostEqual(sizer.size, 6.25)
        self.assertEqual(sizer.peak, 70.0)
        decision = sizer.record_close(-14.0)
        self.assertEqual(decision.reason, REASON_DRAWDOWN)
        self.assertEqual(decision.stored_size, 5.0)
        self.assertAlmostEqual(sizer.bankroll, 56.0)

    def test_daily_halt_at_forty_percent_and_latch(self) -> None:
        sizer = AdaptiveSizer()
        still_open = sizer.record_close(-19.0)
        self.assertFalse(still_open.halted)
        self.assertTrue(still_open.allowed)

        halted = sizer.record_close(-1.0)
        self.assertTrue(halted.halted)
        self.assertFalse(halted.allowed)
        self.assertEqual(halted.size, 0.0)
        self.assertEqual(halted.reason, REASON_DAILY_HALT)
        self.assertAlmostEqual(sizer.bankroll, 30.0)

        later = sizer.record_close(5.0)
        self.assertTrue(later.halted)
        self.assertEqual(later.size, 0.0)
        self.assertAlmostEqual(sizer.bankroll, 35.0)

        rolled = sizer.roll_day()
        self.assertFalse(rolled.halted)
        self.assertTrue(rolled.allowed)
        self.assertEqual(rolled.size, 5.0)

    def test_position_cap_is_quarter_of_bankroll(self) -> None:
        config = SizingConfig(
            starting_bankroll=100.0,
            base_size=10.0,
            daily_halt_pct=0.95,
            drawdown_reset_pct=0.90,
        )
        sizer = AdaptiveSizer(config)
        decision = sizer.record_close(-80.0)
        self.assertAlmostEqual(sizer.bankroll, 20.0)
        self.assertAlmostEqual(decision.size, 5.0)
        self.assertIn(REASON_POSITION_CAP, decision.reason)
        self.assertLess(decision.size, sizer.bankroll)
        self.assertTrue(decision.allowed)

    def test_quarter_cap_can_sit_under_the_two_dollar_floor(self) -> None:
        config = SizingConfig(
            starting_bankroll=100.0,
            base_size=10.0,
            daily_halt_pct=0.99,
            drawdown_reset_pct=0.99,
        )
        sizer = AdaptiveSizer(config)
        decision = sizer.record_close(-94.0)
        self.assertAlmostEqual(decision.size, 1.5)
        self.assertLess(decision.size, sizer.config.size_floor)
        self.assertLess(decision.size, sizer.bankroll)

    def test_half_kelly_caps_the_raise(self) -> None:
        config = SizingConfig(starting_bankroll=100.0, base_size=20.0)
        sizer = AdaptiveSizer(config)
        for _ in range(8):
            sizer.record_close(-1.0)
        for _ in range(12):
            decision = sizer.record_close(1.0)
        self.assertEqual(decision.reason, REASON_KELLY_CAP)
        self.assertAlmostEqual(decision.size, 10.4)
        self.assertAlmostEqual(sizer.bankroll, 104.0)
        window = sizer.nets()[-20:]
        self.assertAlmostEqual(half_kelly_fraction(window), 0.1)

    def test_half_kelly_is_undefined_without_both_outcomes(self) -> None:
        self.assertIsNone(half_kelly_fraction([1.0, 2.0, 3.0]))
        self.assertIsNone(half_kelly_fraction([]))
        self.assertEqual(half_kelly_fraction([1.0, -2.0]), 0.0)

    def test_bankroll_cross_of_two_hundred_halves_once(self) -> None:
        sizer = AdaptiveSizer()
        first = sizer.record_close(150.0)
        self.assertEqual(first.reason, REASON_HALVED)
        self.assertAlmostEqual(first.stored_size, 2.5)
        self.assertTrue(sizer.halved_for_bankroll)
        second = sizer.record_close(10.0)
        self.assertAlmostEqual(second.stored_size, 2.5)
        self.assertEqual(sizer.bankroll, 210.0)

    def test_raise_and_two_hundred_cross_on_the_same_close(self) -> None:
        sizer = AdaptiveSizer(SizingConfig(starting_bankroll=190.0, base_size=5.0))
        for _ in range(19):
            sizer.record_close(0.0)
        decision = sizer.record_close(10.0)
        self.assertEqual(decision.reason, REASON_HALVED)
        self.assertAlmostEqual(decision.stored_size, 3.125)
        self.assertAlmostEqual(sizer.bankroll, 200.0)

    def test_starting_at_two_hundred_does_not_halve_retroactively(self) -> None:
        sizer = AdaptiveSizer(SizingConfig(starting_bankroll=200.0, base_size=20.0))
        self.assertTrue(sizer.halved_for_bankroll)
        self.assertEqual(sizer.size, 20.0)
        decision = sizer.record_close(1.0)
        self.assertEqual(decision.stored_size, 20.0)

    def test_ruined_bankroll_is_not_tradable(self) -> None:
        config = SizingConfig(
            starting_bankroll=50.0,
            base_size=5.0,
            daily_halt_pct=0.99,
            drawdown_reset_pct=0.99,
        )
        sizer = AdaptiveSizer(config)
        decision = sizer.record_close(-50.0)
        self.assertEqual(decision.reason, REASON_NO_BANKROLL)
        self.assertEqual(decision.size, 0.0)
        self.assertFalse(decision.allowed)

    def test_paper_only_cannot_be_disabled(self) -> None:
        with self.assertRaises(ValueError):
            SizingConfig(paper_only=False)

    def test_all_in_config_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            SizingConfig(max_position_pct=1.0)

    def test_negative_fees_are_rejected(self) -> None:
        sizer = AdaptiveSizer()
        with self.assertRaises(ValueError):
            sizer.record_close(1.0, fees=-0.1)


if __name__ == "__main__":
    unittest.main()
