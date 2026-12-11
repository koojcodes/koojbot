"""Polymarket US cross-outcome arb math. Fixtures only, no sockets."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from velocity.arb import (
    append_opportunities,
    evaluate_set,
    exclusive_sets,
    opportunity_path,
    positive_quotes,
)
from velocity.fees import polymarket_us_taker_fee
from velocity.models import BookLevel, TopOfBook
from velocity.paper_broker.impact import NEAR_TOUCH, near_touch_shares

WHEN = datetime(2026, 12, 11, 18, 0, tzinfo=timezone.utc)
LATER = datetime(2027, 1, 2, 18, 0, tzinfo=timezone.utc)


def _touch(bid, ask, bid_size, ask_size, far_bid=None, far_ask=None):
    bids = [BookLevel(bid, bid_size)]
    asks = [BookLevel(ask, ask_size)]
    if far_bid is not None:
        bids.append(BookLevel(far_bid[0], far_bid[1]))
    if far_ask is not None:
        asks.append(BookLevel(far_ask[0], far_ask[1]))
    return {
        "bids": [{"px": {"value": str(level.price)}, "qty": str(level.size)} for level in bids],
        "offers": [{"px": {"value": str(level.price)}, "qty": str(level.size)} for level in asks],
    }


def _leg(slug, bid, ask, bid_size=100.0, ask_size=100.0, **extra):
    row = {
        "slug": slug,
        "question": slug,
        "active": True,
        "status": "MARKET_STATUS_OPEN",
    }
    row.update(_touch(bid, ask, bid_size, ask_size))
    row.update(extra)
    return row


class ExclusiveParseTests(unittest.TestCase):
    def test_game_winners_are_exclusive_and_spreads_are_not_mixed_in(self) -> None:
        payload = {
            "events": [
                {
                    "slug": "lal-bos",
                    "title": "Lakers at Celtics",
                    "category": "sports",
                    "active": True,
                    "markets": [
                        _leg(
                            "lal",
                            0.40,
                            0.42,
                            sportsMarketType="basketball_team_full_game_winner",
                        ),
                        _leg(
                            "bos",
                            0.52,
                            0.55,
                            sportsMarketType="moneyline",
                        ),
                        _leg(
                            "spread",
                            0.48,
                            0.52,
                            sportsMarketType="basketball_point_spread",
                        ),
                    ],
                }
            ]
        }
        found = exclusive_sets(payload)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].reason, "game_winner")
        self.assertEqual({leg.market_id for leg in found[0].legs}, {"lal", "bos"})

    def test_range_buckets_are_exclusive_and_strikes_are_not(self) -> None:
        payload = {
            "events": [
                {
                    "slug": "btc-range",
                    "title": "BTC range",
                    "category": "crypto",
                    "markets": [
                        _leg(
                            "low",
                            0.20,
                            0.22,
                            assetPriceTerms={"marketType": "ASSET_PRICE_MARKET_TYPE_RANGE"},
                        ),
                        _leg(
                            "mid",
                            0.30,
                            0.33,
                            assetPriceTerms={"marketType": "ASSET_PRICE_MARKET_TYPE_RANGE"},
                        ),
                        _leg(
                            "high",
                            0.40,
                            0.44,
                            assetPriceTerms={"marketType": "ASSET_PRICE_MARKET_TYPE_RANGE"},
                        ),
                    ],
                },
                {
                    "slug": "btc-strikes",
                    "title": "BTC above",
                    "category": "crypto",
                    "markets": [
                        _leg(
                            "above-70",
                            0.40,
                            0.42,
                            assetPriceTerms={"marketType": "ASSET_PRICE_MARKET_TYPE_ABOVE_BELOW"},
                        ),
                        _leg(
                            "above-80",
                            0.20,
                            0.22,
                            assetPriceTerms={"marketType": "ASSET_PRICE_MARKET_TYPE_ABOVE_BELOW"},
                        ),
                    ],
                },
            ]
        }
        found = exclusive_sets(payload)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].reason, "price_range")
        self.assertEqual(len(found[0].legs), 3)

    def test_weather_flag_groups_every_outcome(self) -> None:
        payload = {
            "events": [
                {
                    "slug": "nyc-high",
                    "title": "NYC high",
                    "category": "weather",
                    "mutuallyExclusive": True,
                    "tags": ["weather", "neg-risk"],
                    "markets": [
                        _leg("under-40", 0.10, 0.12),
                        _leg("40s", 0.20, 0.25),
                        _leg("50s", 0.40, 0.45),
                    ],
                }
            ]
        }
        found = exclusive_sets(payload)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].reason, "mutually_exclusive")
        self.assertEqual(found[0].category, "weather")
        self.assertEqual(len(found[0].legs), 3)

    def test_explicit_flag_does_not_swallow_a_mixed_sports_book(self) -> None:
        payload = {
            "events": [
                {
                    "slug": "mixed",
                    "title": "Mixed card",
                    "category": "sports",
                    "mutuallyExclusive": True,
                    "markets": [
                        _leg("home", 0.40, 0.42, sportsMarketType="moneyline"),
                        _leg("away", 0.50, 0.55, sportsMarketType="moneyline"),
                        _leg("total", 0.48, 0.52, sportsMarketType="total"),
                    ],
                }
            ]
        }
        found = exclusive_sets(payload)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].reason, "game_winner")
        self.assertEqual({leg.market_id for leg in found[0].legs}, {"home", "away"})


class ArbMathTests(unittest.TestCase):
    def test_buy_all_is_capped_by_the_thin_ask_and_nets_fees(self) -> None:
        payload = {
            "events": [
                {
                    "slug": "game",
                    "title": "Game",
                    "category": "sports",
                    "markets": [
                        _leg("a", 0.20, 0.40, bid_size=500, ask_size=80, sportsMarketType="moneyline"),
                        _leg(
                            "b",
                            0.20,
                            0.40,
                            bid_size=500,
                            ask_size=30,
                            sportsMarketType="moneyline",
                            far_ask=None,
                        ),
                    ],
                }
            ]
        }
        # Rebuild b with a far ask that must not add depth.
        payload["events"][0]["markets"][1] = {
            "slug": "b",
            "question": "b",
            "active": True,
            "sportsMarketType": "moneyline",
            "bids": [{"px": {"value": "0.20"}, "qty": "500"}],
            "offers": [
                {"px": {"value": "0.40"}, "qty": "30"},
                {"px": {"value": "0.45"}, "qty": "5000"},
            ],
        }
        item = exclusive_sets(payload)[0]
        thin = near_touch_shares(item.legs[1].book, "ask", NEAR_TOUCH)
        self.assertAlmostEqual(thin, 30.0)
        quotes = evaluate_set(item, WHEN)
        buy = next(quote for quote in quotes if quote.kind == "buy_all")
        self.assertAlmostEqual(buy.shares, 30.0)
        self.assertAlmostEqual(buy.sum_prices, 0.80)
        self.assertAlmostEqual(buy.gross, 30.0 * 0.20)
        fee = polymarket_us_taker_fee(30.0, 0.40, when=WHEN) * 2
        self.assertAlmostEqual(buy.fees, fee)
        self.assertAlmostEqual(buy.net, buy.gross - buy.fees)
        self.assertGreater(buy.net, 0.0)
        self.assertTrue(buy.positive)

    def test_fees_can_erase_a_one_cent_gross_edge(self) -> None:
        payload = {
            "events": [
                {
                    "slug": "tight",
                    "title": "Tight",
                    "category": "sports",
                    "markets": [
                        _leg("a", 0.48, 0.50, ask_size=100, sportsMarketType="moneyline"),
                        _leg("b", 0.48, 0.495, ask_size=100, sportsMarketType="moneyline"),
                    ],
                }
            ]
        }
        item = exclusive_sets(payload)[0]
        buy = next(quote for quote in evaluate_set(item, WHEN) if quote.kind == "buy_all")
        self.assertGreater(buy.gross, 0.0)
        self.assertLess(buy.net, 0.0)
        self.assertFalse(buy.positive)
        later = next(quote for quote in evaluate_set(item, LATER) if quote.kind == "buy_all")
        self.assertLess(later.net, buy.net)

    def test_sell_all_uses_the_thin_bid_and_stays_positive_after_fees(self) -> None:
        payload = {
            "events": [
                {
                    "slug": "rich",
                    "title": "Rich",
                    "category": "crypto",
                    "markets": [
                        _leg(
                            "a",
                            0.60,
                            0.70,
                            bid_size=20,
                            ask_size=100,
                            assetPriceTerms={"marketType": "ASSET_PRICE_MARKET_TYPE_RANGE"},
                        ),
                        _leg(
                            "b",
                            0.55,
                            0.70,
                            bid_size=400,
                            ask_size=100,
                            assetPriceTerms={"marketType": "ASSET_PRICE_MARKET_TYPE_RANGE"},
                        ),
                    ],
                }
            ]
        }
        item = exclusive_sets(payload)[0]
        sell = next(quote for quote in evaluate_set(item, WHEN) if quote.kind == "sell_all")
        self.assertAlmostEqual(sell.shares, 20.0)
        self.assertAlmostEqual(sell.sum_prices, 1.15)
        self.assertGreater(sell.gross, sell.fees)
        self.assertGreater(sell.net, 0.0)
        self.assertEqual(sell.legs[0]["depth_3c"], 20.0)

    def test_a_missing_side_or_empty_ladder_is_not_an_arb(self) -> None:
        payload = {
            "events": [
                {
                    "slug": "gap",
                    "title": "Gap",
                    "category": "weather",
                    "mutuallyExclusive": True,
                    "markets": [
                        {
                            "slug": "a",
                            "active": True,
                            "bids": [{"px": {"value": "0.40"}, "qty": "10"}],
                        },
                        _leg("b", 0.40, 0.42),
                    ],
                }
            ]
        }
        item = exclusive_sets(payload)[0]
        kinds = {quote.kind for quote in evaluate_set(item, WHEN)}
        self.assertNotIn("buy_all", kinds)
        self.assertIn("sell_all", kinds)

        empty = {
            "events": [
                {
                    "slug": "empty",
                    "title": "Empty",
                    "category": "weather",
                    "mutuallyExclusive": True,
                    "markets": [
                        {
                            "slug": "a",
                            "active": True,
                            "bestBid": {"value": "0.40"},
                            "bestAsk": {"value": "0.42"},
                        },
                        {
                            "slug": "b",
                            "active": True,
                            "bestBid": {"value": "0.40"},
                            "bestAsk": {"value": "0.42"},
                        },
                    ],
                }
            ]
        }
        bare = exclusive_sets(empty)[0]
        self.assertEqual(evaluate_set(bare, WHEN), [])

    def test_only_positive_nets_are_logged(self) -> None:
        good = {
            "events": [
                {
                    "slug": "good",
                    "title": "Good",
                    "category": "sports",
                    "markets": [
                        _leg("a", 0.20, 0.30, ask_size=40, sportsMarketType="moneyline"),
                        _leg("b", 0.20, 0.30, ask_size=40, sportsMarketType="moneyline"),
                    ],
                }
            ]
        }
        bad = {
            "events": [
                {
                    "slug": "bad",
                    "title": "Bad",
                    "category": "sports",
                    "markets": [
                        _leg("a", 0.48, 0.50, ask_size=100, sportsMarketType="moneyline"),
                        _leg("b", 0.48, 0.495, ask_size=100, sportsMarketType="moneyline"),
                    ],
                }
            ]
        }
        quotes = []
        quotes.extend(evaluate_set(exclusive_sets(good)[0], WHEN))
        quotes.extend(evaluate_set(exclusive_sets(bad)[0], WHEN))
        self.assertTrue(any(quote.positive for quote in quotes))
        self.assertTrue(any(not quote.positive for quote in quotes))
        with TemporaryDirectory() as tmp:
            path = opportunity_path(Path(tmp))
            written = append_opportunities(path, quotes, WHEN)
            self.assertEqual(written, len(positive_quotes(quotes)))
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), written)
            for line in lines:
                row = json.loads(line)
                self.assertGreater(row["net"], 0.0)
                self.assertGreater(row["fees"], 0.0)
                self.assertIn(row["kind"], ("buy_all", "sell_all"))
            self.assertTrue(any(json.loads(line)["kind"] == "buy_all" for line in lines))
            again = append_opportunities(path, [quote for quote in quotes if not quote.positive], WHEN)
            self.assertEqual(again, 0)
            self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), written)


class BookHelperTests(unittest.TestCase):
    def test_three_cent_band_ignores_the_far_level(self) -> None:
        book = TopOfBook(
            best_bid=0.40,
            best_ask=0.44,
            bids=(BookLevel(0.40, 10.0), BookLevel(0.36, 1_000.0)),
            asks=(BookLevel(0.44, 12.0), BookLevel(0.48, 1_000.0)),
        )
        self.assertAlmostEqual(near_touch_shares(book, "bid", NEAR_TOUCH), 10.0)
        self.assertAlmostEqual(near_touch_shares(book, "ask", NEAR_TOUCH), 12.0)


if __name__ == "__main__":
    unittest.main()
