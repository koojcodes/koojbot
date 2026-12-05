"""Scanner filter, liquidity rank, and sweet-spot score."""

from __future__ import annotations

import math
import unittest

from velocity.config import ScannerConfig
from velocity.models import MarketCandidate, TopOfBook
from velocity.scanner.rank import (
    REASON_BAD_PROBABILITY,
    REASON_EXCLUDED_CATEGORY,
    REASON_ILLIQUID,
    REASON_LONG_DATED,
    REASON_LOW_VELOCITY,
    REASON_NON_POSITIVE_RETURN,
    REASON_OUTSIDE_SHORTLIST,
    REASON_STALE,
    REASON_UNKNOWN_VENUE,
    rank_markets,
)
from velocity.scanner.score import sweet_spot_score


def _book() -> TopOfBook:
    return TopOfBook(best_bid=0.55, best_ask=0.58, bid_size=100.0, ask_size=100.0)


def candidate(**overrides: object) -> MarketCandidate:
    fields = dict(
        market_id="m1",
        venue="kalshi",
        title="Live game",
        category="sports",
        bid_depth_dollars=5000.0,
        ask_depth_dollars=5000.0,
        volume_dollars=20000.0,
        price_velocity=0.04,
        last_update_age_seconds=5.0,
        seconds_to_resolution=3 * 3600.0,
        is_live=True,
        hit_probability=0.62,
        expected_return=0.12,
        book=_book(),
    )
    fields.update(overrides)
    return MarketCandidate(**fields)  # type: ignore[arg-type]


class SweetSpotTests(unittest.TestCase):
    def test_peak_score_is_one(self) -> None:
        self.assertEqual(sweet_spot_score(0.62, 0.12), 1.0)

    def test_balanced_trade_beats_favorite_and_longshot(self) -> None:
        balanced = sweet_spot_score(0.62, 0.12)
        favorite = sweet_spot_score(0.95, 0.01)
        longshot = sweet_spot_score(0.10, 0.80)
        self.assertGreater(balanced, favorite)
        self.assertGreater(balanced, longshot)

    def test_negative_return_scores_zero(self) -> None:
        self.assertEqual(sweet_spot_score(0.62, -0.05), 0.0)

    def test_probability_outside_unit_interval_raises(self) -> None:
        with self.assertRaises(ValueError):
            sweet_spot_score(1.2, 0.12)
        with self.assertRaises(ValueError):
            sweet_spot_score(float("nan"), 0.12)


class RankTests(unittest.TestCase):
    def test_empty_scan(self) -> None:
        result = rank_markets([])
        self.assertEqual(result.selected, tuple())
        self.assertEqual(result.rejected, tuple())

    def test_election_is_excluded_before_other_faults(self) -> None:
        market = candidate(
            market_id="elec",
            category="US Elections 2028",
            last_update_age_seconds=10_000.0,
            seconds_to_resolution=200 * 24 * 3600.0,
        )
        result = rank_markets([market])
        self.assertEqual(result.selected, tuple())
        self.assertEqual(result.rejected[0].reason, REASON_EXCLUDED_CATEGORY)

    def test_long_dated_stale_and_thin_markets_drop(self) -> None:
        markets = [
            candidate(market_id="late", seconds_to_resolution=10 * 24 * 3600.0),
            candidate(market_id="quiet", is_live=False, seconds_to_resolution=None),
            candidate(market_id="stale", last_update_age_seconds=120.0),
            candidate(market_id="thin", bid_depth_dollars=10.0, ask_depth_dollars=10.0),
            candidate(market_id="dead", price_velocity=0.0),
            candidate(market_id="other", venue="forecast-exchange"),
            candidate(market_id="bad-p", hit_probability=0.0),
            candidate(market_id="flat", expected_return=0.0),
        ]
        result = rank_markets(markets)
        reasons = {item.market_id: item.reason for item in result.rejected}
        self.assertEqual(reasons["late"], REASON_LONG_DATED)
        self.assertEqual(reasons["quiet"], REASON_LONG_DATED)
        self.assertEqual(reasons["stale"], REASON_STALE)
        self.assertEqual(reasons["thin"], REASON_ILLIQUID)
        self.assertEqual(reasons["dead"], REASON_LOW_VELOCITY)
        self.assertEqual(reasons["other"], REASON_UNKNOWN_VENUE)
        self.assertEqual(reasons["bad-p"], REASON_BAD_PROBABILITY)
        self.assertEqual(reasons["flat"], REASON_NON_POSITIVE_RETURN)
        self.assertEqual(result.selected, tuple())

    def test_live_game_without_a_resolution_clock_stays(self) -> None:
        result = rank_markets(
            [candidate(market_id="live", seconds_to_resolution=None, is_live=True)]
        )
        self.assertEqual(len(result.selected), 1)
        self.assertEqual(result.selected[0].candidate.market_id, "live")
        self.assertEqual(result.selected[0].sweet_spot, 1.0)

    def test_polymarket_venue_is_allowed(self) -> None:
        result = rank_markets([candidate(venue="Polymarket")])
        self.assertEqual(len(result.selected), 1)

    def test_polymarket_us_venue_is_allowed(self) -> None:
        result = rank_markets([candidate(venue="polymarket_us")])
        self.assertEqual(len(result.selected), 1)

    def test_sweet_spot_sorts_the_shortlist(self) -> None:
        balanced = candidate(market_id="balanced", volume_dollars=5_000.0)
        heavy = candidate(
            market_id="heavy",
            volume_dollars=50_000.0,
            hit_probability=0.95,
            expected_return=0.01,
        )
        result = rank_markets([heavy, balanced])
        self.assertEqual(result.selected[0].candidate.market_id, "balanced")
        self.assertGreater(result.selected[0].sweet_spot, result.selected[1].sweet_spot)
        self.assertEqual(result.selected[1].liquidity_rank, 1)
        self.assertEqual(result.selected[0].liquidity_rank, 2)

    def test_equal_sweet_spot_breaks_ties_toward_liquidity(self) -> None:
        thin = candidate(market_id="b-thin", volume_dollars=2_000.0)
        thick = candidate(market_id="a-thick", volume_dollars=40_000.0)
        result = rank_markets([thin, thick])
        self.assertEqual(result.selected[0].candidate.market_id, "a-thick")
        self.assertGreater(
            result.selected[0].liquidity_velocity,
            result.selected[1].liquidity_velocity,
        )

    def test_liquidity_rank_cuts_the_shortlist_before_scoring(self) -> None:
        markets = []
        for index in range(11):
            markets.append(
                candidate(
                    market_id="m%02d" % index,
                    volume_dollars=20_000.0 - index * 100.0,
                    hit_probability=0.90,
                    expected_return=0.12,
                )
            )
        markets[-1] = candidate(
            market_id="m10",
            volume_dollars=1_000.0,
            hit_probability=0.62,
            expected_return=0.12,
        )
        result = rank_markets(markets, ScannerConfig(max_candidates=10))
        selected_ids = [item.candidate.market_id for item in result.selected]
        self.assertNotIn("m10", selected_ids)
        self.assertEqual(len(result.selected), 10)
        outside = [
            item for item in result.rejected if item.reason == REASON_OUTSIDE_SHORTLIST
        ]
        self.assertEqual([item.market_id for item in outside], ["m10"])
        self.assertTrue(all(item.sweet_spot < 1.0 for item in result.selected))

    def test_score_is_finite(self) -> None:
        score = sweet_spot_score(0.5, 0.2)
        self.assertTrue(math.isfinite(score))
        self.assertGreater(score, 0.0)


if __name__ == "__main__":
    unittest.main()
