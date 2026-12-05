"""Adaptive trade window."""

from __future__ import annotations

import unittest

from velocity.engine.window import adaptive_window_seconds


class WindowTests(unittest.TestCase):
    def test_default_live_window_is_fifteen_minutes(self) -> None:
        self.assertEqual(adaptive_window_seconds(True, 0.0), 15 * 60)

    def test_fast_live_tape_tightens_to_five_minutes(self) -> None:
        self.assertEqual(adaptive_window_seconds(True, 0.02), 5 * 60)
        self.assertEqual(adaptive_window_seconds(True, 0.05), 5 * 60)

    def test_half_speed_live_tape_is_ten_minutes(self) -> None:
        self.assertEqual(adaptive_window_seconds(True, 0.01), 10 * 60)

    def test_quiet_market_widens_to_thirty_minutes(self) -> None:
        self.assertEqual(adaptive_window_seconds(False, 0.0), 30 * 60)

    def test_a_fast_market_that_is_not_live_stays_at_the_base(self) -> None:
        self.assertEqual(adaptive_window_seconds(False, 0.02), 15 * 60)

    def test_faster_live_tapes_are_shorter(self) -> None:
        slow = adaptive_window_seconds(True, 0.004)
        fast = adaptive_window_seconds(True, 0.016)
        self.assertGreater(slow, fast)


if __name__ == "__main__":
    unittest.main()
