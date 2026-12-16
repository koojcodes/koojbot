"""Shadow liquidity logger. Fixtures only, no sockets, no orders."""

from __future__ import annotations

import ast
import asyncio
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from velocity.feeds.polymarket_us import assert_public_read_path
from velocity.liquidity import (
    ENTRY_MAX,
    LiquidityLogger,
    ShadowTracker,
    build_snapshot,
    check_interval,
    in_play_markets,
    liquidity_event_params,
    list_live_events,
    load_prior,
    load_tracker,
    refuse_live,
    run_shadow_once,
    _read_markets,
)

WHEN = datetime(2026, 12, 16, 6, 0, tzinfo=timezone.utc)
CFB = "aec-cfb-kenest-tulsa-2026-12-15"
NBA = "aec-nba-den-por-2026-12-15"


def _cfb_event() -> dict:
    return {
        "id": "cfb-1",
        "title": "Kennesaw St at Tulsa",
        "live": True,
        "active": True,
        "seriesSlug": "cfb-2026",
        "score": "14-21",
        "period": "Q3",
        "displayClock": "5:12",
        "markets": [
            {
                "slug": CFB,
                "question": "Kennesaw St vs Tulsa",
                "active": True,
                "status": "MARKET_STATUS_OPEN",
                "sportsMarketType": "football_team_full_game_winner",
                "outcomes": '["Kennesaw St","Tulsa"]',
                "marketSides": [
                    {
                        "description": "Kennesaw St",
                        "long": True,
                        "team": {"league": "cfb", "name": "Kennesaw St"},
                    },
                    {
                        "description": "Tulsa",
                        "long": False,
                        "team": {"league": "cfb", "name": "Tulsa"},
                    },
                ],
            },
            {
                "slug": "aec-cfb-kenest-tulsa-spread",
                "sportsMarketType": "football_point_spread",
                "active": True,
                "status": "MARKET_STATUS_OPEN",
            },
        ],
    }


def _nba_event() -> dict:
    return {
        "id": "nba-1",
        "title": "DEN Nuggets vs. POR Trail Blazers",
        "live": True,
        "active": True,
        "seriesSlug": "nba-2025",
        "score": "82-62",
        "period": "Q3",
        "markets": [
            {
                "slug": NBA,
                "active": True,
                "status": "MARKET_STATUS_OPEN",
                "sportsMarketType": "basketball_team_full_game_winner",
                "sportsMarketTypeV2": "SPORTS_MARKET_TYPE_MONEYLINE",
                "outcomes": '["Nuggets","Trail Blazers"]',
            }
        ],
    }


def _bbo(long_px: str, short_px: str, shares: str = "999") -> dict:
    return {
        "marketData": {
            "currentPx": {"value": long_px, "currency": "USD"},
            "lastTradePx": {"value": long_px, "currency": "USD"},
            "sharesTraded": shares,
            "openInterest": "500",
            "bestBid": {"value": "0.4000", "currency": "USD"},
            "bestAsk": {"value": "0.4300", "currency": "USD"},
            "bidDepth": 81,
            "askDepth": 4,
            "bidShares": "700000",
            "askShares": "450000",
            "lastPriceSample": {
                "longPx": {"value": long_px, "currency": "USD"},
                "shortPx": {"value": short_px, "currency": "USD"},
            },
            "state": "MARKET_STATE_OPEN",
        }
    }


def _book(shares: str = "1000.5", notional: str = "400.25") -> dict:
    return {
        "marketData": {
            "state": "MARKET_STATE_OPEN",
            "bids": [
                {"px": {"value": "0.4100", "currency": "USD"}, "qty": "120.5"},
                {"px": {"value": "0.3900", "currency": "USD"}, "qty": "80"},
                {"px": {"value": "0.3000", "currency": "USD"}, "qty": "10"},
            ],
            "offers": [
                {"px": {"value": "0.4200", "currency": "USD"}, "qty": "50"},
                {"px": {"value": "0.4600", "currency": "USD"}, "qty": "25"},
            ],
            "stats": {
                "sharesTraded": shares,
                "notionalTraded": {"value": notional, "currency": "USD"},
                "openInterest": "480.5",
                "lastTradeQty": "12.5",
                "lastTradePx": {"value": "0.4100", "currency": "USD"},
            },
        }
    }


def _markets() -> list:
    return in_play_markets({"events": [_nba_event(), _cfb_event()]})


class ParseTests(unittest.TestCase):
    def test_in_play_winners_keep_college_football_first_and_drop_the_rest(self) -> None:
        payload = {
            "events": [
                _nba_event(),
                _cfb_event(),
                {
                    "id": "pre",
                    "title": "Tomorrow",
                    "live": False,
                    "period": "NS",
                    "active": True,
                    "markets": [
                        {
                            "slug": "aec-nfl-car-gb-2026-12-20",
                            "active": True,
                            "sportsMarketType": "football_team_full_game_winner",
                        }
                    ],
                },
                {
                    "id": "final",
                    "title": "Final",
                    "live": True,
                    "period": "FINAL",
                    "active": True,
                    "markets": [
                        {
                            "slug": "aec-nfl-done",
                            "active": True,
                            "sportsMarketType": "moneyline",
                        }
                    ],
                },
                {
                    "id": "prop",
                    "title": "Prop",
                    "live": True,
                    "active": True,
                    "markets": [
                        {
                            "slug": "aec-cfb-player-prop",
                            "active": True,
                            "sportsMarketType": "SPORTS_MARKET_TYPE_PROP",
                        }
                    ],
                },
                {
                    "id": "esport",
                    "title": "E-football",
                    "live": True,
                    "seriesSlug": "ebfwca",
                    "active": True,
                    "markets": [
                        {
                            "slug": "aec-efoot-1",
                            "active": True,
                            "status": "MARKET_STATUS_OPEN",
                            "sportsMarketType": "efootball_team_full_time_winner",
                        }
                    ],
                },
            ]
        }
        found = in_play_markets(payload)
        symbols = [item.symbol for item in found]
        self.assertEqual(symbols[0], CFB)
        self.assertEqual(symbols, [CFB, NBA, "aec-efoot-1"])
        cfb = found[0]
        self.assertTrue(cfb.college_football)
        self.assertEqual(cfb.sport, "football")
        self.assertEqual(cfb.league, "cfb")
        self.assertEqual(cfb.team_league, "cfb")
        self.assertEqual(cfb.long_outcome, "Kennesaw St")
        self.assertEqual(cfb.short_outcome, "Tulsa")
        self.assertEqual(cfb.game_state["score"], "14-21")
        self.assertEqual(cfb.game_state["period"], "Q3")
        self.assertEqual(cfb.game_state["clock"], "5:12")
        self.assertEqual(found[1].sport, "basketball")
        self.assertEqual(found[1].league, "nba")
        self.assertFalse(found[1].college_football)
        self.assertEqual(found[1].game_state["clock"], None)
        self.assertEqual(found[2].sport, "esports")
        self.assertFalse(found[2].college_football)

    def test_slug_marks_college_football_without_a_team_record(self) -> None:
        found = in_play_markets(
            {
                "events": [
                    {
                        "title": "Bowl",
                        "live": True,
                        "active": True,
                        "markets": [
                            {
                                "slug": "aec-cfb-kenest-tulsa-2026-12-15",
                                "active": True,
                                "sportsMarketType": "football_team_full_game_winner",
                                "outcomes": '["Kennesaw St","Tulsa"]',
                            }
                        ],
                    }
                ]
            }
        )
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0].college_football)
        self.assertEqual(found[0].league, "cfb")
        self.assertEqual(found[0].long_outcome, "Kennesaw St")

    def test_series_slug_is_the_league_and_the_team_code_is_kept(self) -> None:
        found = in_play_markets(
            {
                "events": [
                    {
                        "title": "ITF",
                        "live": True,
                        "active": True,
                        "seriesSlug": "itf-womens-2026",
                        "markets": [
                            {
                                "slug": "aec-itfwo-asheas-yayan-2026-12-16",
                                "active": True,
                                "sportsMarketType": "tennis_match_winner",
                                "marketSides": [
                                    {
                                        "description": "Player",
                                        "long": True,
                                        "team": {"league": "itfwo", "name": "Player"},
                                    }
                                ],
                            }
                        ],
                    }
                ]
            }
        )
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].league, "itf-womens")
        self.assertEqual(found[0].team_league, "itfwo")
        self.assertEqual(found[0].sport, "tennis")
        self.assertFalse(found[0].college_football)

    def test_query_is_live_sports_without_a_type_or_date_filter(self) -> None:
        params = liquidity_event_params()
        self.assertEqual(params["live"], "true")
        self.assertEqual(params["categories"], "sports")
        self.assertNotIn("sportsMarketTypes", params)
        self.assertNotIn("eventDate", params)
        self.assertEqual(liquidity_event_params(50)["offset"], 50)


class SnapshotTests(unittest.TestCase):
    def test_book_ladder_is_the_size_and_depth_and_shares_difference(self) -> None:
        market = _markets()[0]
        self.assertEqual(market.symbol, CFB)
        prior = {"shares": 988.5, "source": "book", "ts": "2026-12-16T05:59:40+00:00"}
        row = build_snapshot(market, _bbo("0.5500", "0.4600"), _book(), None, WHEN, prior, False)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertFalse(row["orders"])
        self.assertEqual(row["mode"], "shadow")
        self.assertEqual(row["venue"], "polymarket_us")
        self.assertAlmostEqual(row["best_bid"], 0.41)
        self.assertAlmostEqual(row["best_ask"], 0.42)
        self.assertAlmostEqual(row["bid_size"], 120.5)
        self.assertAlmostEqual(row["ask_size"], 50.0)
        self.assertAlmostEqual(row["bbo_best_bid"], 0.40)
        depth = row["book_depth"]
        self.assertAlmostEqual(depth["bbo_bid_depth"], 81.0)
        self.assertAlmostEqual(depth["bbo_ask_depth"], 4.0)
        self.assertAlmostEqual(depth["bbo_bid_shares"], 700000.0)
        self.assertEqual(depth["bids"]["level_count"], 3)
        self.assertAlmostEqual(depth["bids"]["shares"], 210.5)
        self.assertAlmostEqual(depth["bid_shares_3c"], 200.5)
        self.assertAlmostEqual(depth["ask_shares_3c"], 50.0)
        self.assertNotAlmostEqual(row["bid_size"], depth["bbo_bid_depth"])
        self.assertAlmostEqual(row["shares_traded"], 1000.5)
        self.assertEqual(row["shares_traded_source"], "book")
        self.assertAlmostEqual(row["shares_traded_bbo"], 999.0)
        self.assertAlmostEqual(row["shares_traded_delta"], 12.0)
        self.assertAlmostEqual(row["prior_shares_traded"], 988.5)
        self.assertAlmostEqual(row["dollars_traded"], 400.25)
        self.assertAlmostEqual(row["open_interest"], 480.5)
        self.assertAlmostEqual(row["long_price"], 0.55)
        self.assertAlmostEqual(row["short_price"], 0.46)
        self.assertEqual(row["long_price_source"], "bbo_last_sample")
        self.assertEqual(row["reads"]["trades"], "not_available")
        self.assertEqual(row["reads"]["price_history"], "skipped")
        self.assertEqual(row["game_state"]["clock"], "5:12")
        self.assertNotIn("dollars_traded", row["missing"])

    def test_bbo_without_a_book_has_no_touch_size_or_dollars(self) -> None:
        market = _markets()[0]
        row = build_snapshot(market, _bbo("0.5500", "0.4600"), None, None, WHEN, None, False)
        assert row is not None
        self.assertIsNone(row["bid_size"])
        self.assertIsNone(row["ask_size"])
        self.assertIsNone(row["dollars_traded"])
        self.assertIsNone(row["shares_traded_delta"])
        self.assertEqual(row["shares_traded_source"], "bbo")
        self.assertAlmostEqual(row["shares_traded"], 999.0)
        self.assertAlmostEqual(row["open_interest"], 500.0)
        self.assertIn("dollars_traded", row["missing"])
        self.assertIn("book_depth", row["missing"])
        self.assertIn("bid_size", row["missing"])
        self.assertEqual(row["reads"]["book"], "missing")

    def test_a_source_change_does_not_difference_shares(self) -> None:
        market = _markets()[0]
        prior = {"shares": 100.0, "source": "bbo", "ts": "earlier"}
        row = build_snapshot(market, _bbo("0.50", "0.50", shares="110"), _book(shares="130"), None, WHEN, prior, False)
        assert row is not None
        self.assertEqual(row["shares_traded_source"], "book")
        self.assertIsNone(row["shares_traded_delta"])

    def test_price_history_fills_a_missing_side_and_a_failed_read_is_skipped(self) -> None:
        market = _markets()[0]
        bbo = {"marketData": {"bestBid": {"value": "0.40"}, "bestAsk": {"value": "0.42"}}}
        history = {"history": [{"timestamp": 1, "longPrice": 0.41, "shortPrice": 0.6}]}
        row = build_snapshot(market, bbo, {"marketData": {"stats": {}}}, history, WHEN, None, True)
        assert row is not None
        self.assertAlmostEqual(row["long_price"], 0.41)
        self.assertAlmostEqual(row["short_price"], 0.6)
        self.assertEqual(row["long_price_source"], "price_history")
        self.assertEqual(row["reads"]["price_history"], "ok")
        self.assertIsNone(build_snapshot(market, None, None, None, WHEN, None, False))

    def test_ladder_cap_keeps_the_full_share_total(self) -> None:
        market = _markets()[0]
        bids = [
            {"px": {"value": "%.4f" % (0.50 - i * 0.01), "currency": "USD"}, "qty": "2"}
            for i in range(45)
        ]
        book = {
            "marketData": {
                "bids": bids,
                "offers": [{"px": {"value": "0.5100"}, "qty": "3"}],
                "stats": {"sharesTraded": "1", "notionalTraded": {"value": "1"}},
            }
        }
        row = build_snapshot(market, None, book, None, WHEN, None, False)
        assert row is not None
        view = row["book_depth"]["bids"]
        self.assertTrue(view["truncated"])
        self.assertEqual(view["level_count"], 45)
        self.assertEqual(len(view["levels"]), 40)
        self.assertAlmostEqual(view["shares"], 90.0)


class ShadowRuleTests(unittest.TestCase):
    def _row(self, ts: float, long_px: float, short_px: float) -> dict:
        return {
            "symbol": CFB,
            "slug": CFB,
            "ts": datetime.fromtimestamp(ts, timezone.utc).isoformat(),
            "ts_unix": ts,
            "long_price": long_px,
            "short_price": short_px,
            "long_outcome": "Kennesaw St",
            "short_outcome": "Tulsa",
            "sport": "football",
            "league": "cfb",
            "college_football": True,
            "game_state": {"clock": "5:12", "period": "Q3", "score": "14-21"},
            "shares_traded": 1000.5,
            "dollars_traded": 400.25,
            "best_bid": 0.41,
            "best_ask": 0.42,
            "orders": False,
        }

    def test_cross_buy_and_bounce_sell_embed_the_liquidity(self) -> None:
        tracker = ShadowTracker()
        start = WHEN.timestamp()
        self.assertEqual(tracker.observe(self._row(start, 0.55, 0.48)), [])
        bought = tracker.observe(self._row(start + 20, 0.62, 0.39))
        self.assertEqual(len(bought), 1)
        buy = bought[0]
        self.assertEqual(buy["kind"], "shadow_buy")
        self.assertEqual(buy["action"], "would_buy")
        self.assertEqual(buy["rule"], "any/0.40/0.05/5m")
        self.assertEqual(buy["side"], "short")
        self.assertEqual(buy["outcome"], "Tulsa")
        self.assertFalse(buy["filled"])
        self.assertFalse(buy["orders"])
        self.assertAlmostEqual(buy["entry_price"], 0.39)
        self.assertAlmostEqual(buy["prior_price"], 0.48)
        self.assertLessEqual(buy["entry_price"], ENTRY_MAX)
        self.assertAlmostEqual(buy["hypothetical_shares"], round(10.0 / 0.39, 4))
        self.assertAlmostEqual(buy["liquidity"]["shares_traded"], 1000.5)
        self.assertAlmostEqual(buy["liquidity"]["best_bid"], 0.41)
        self.assertEqual(buy["game_state"]["clock"], "5:12")
        self.assertEqual(tracker.observe(self._row(start + 40, 0.60, 0.41)), [])
        sold = tracker.observe(self._row(start + 80, 0.56, 0.44))
        self.assertEqual(len(sold), 1)
        self.assertEqual(sold[0]["kind"], "shadow_sell")
        self.assertEqual(sold[0]["action"], "would_sell")
        self.assertFalse(sold[0]["filled"])
        self.assertAlmostEqual(sold[0]["trigger_price"], 0.44)
        self.assertAlmostEqual(sold[0]["entry_price"], 0.39)
        later = tracker.observe(self._row(start + 100, 0.70, 0.55))
        self.assertEqual(later, [])
        again = tracker.observe(self._row(start + 120, 0.70, 0.30))
        self.assertEqual(again, [])

    def test_a_late_rise_expires_and_a_first_print_under_40_does_not_enter(self) -> None:
        start = WHEN.timestamp()
        self.assertEqual(ShadowTracker().observe(self._row(start, 0.70, 0.30)), [])
        below_floor = ShadowTracker()
        self.assertEqual(below_floor.observe(self._row(start, 0.55, 0.50)), [])
        self.assertEqual(below_floor.observe(self._row(start + 20, 0.99, 0.01)), [])
        at_floor = ShadowTracker()
        self.assertEqual(at_floor.observe(self._row(start, 0.55, 0.50)), [])
        self.assertEqual(at_floor.observe(self._row(start + 20, 0.60, 0.02)), [])
        fresh = ShadowTracker()
        self.assertEqual(fresh.observe(self._row(start, 0.55, 0.50)), [])
        bought = fresh.observe(self._row(start + 20, 0.61, 0.39))
        self.assertEqual(bought[0]["kind"], "shadow_buy")
        expired = fresh.observe(self._row(start + 20 + 301, 0.55, 0.44))
        self.assertEqual(expired[0]["kind"], "shadow_expire")
        self.assertEqual(expired[0]["action"], "would_hold")
        self.assertFalse(expired[0]["filled"])

    def test_replay_sells_once_and_does_not_buy_again(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            start = WHEN.timestamp()
            tracker = ShadowTracker()
            tracker.observe(self._row(start, 0.55, 0.50))
            bought = tracker.observe(self._row(start + 20, 0.62, 0.39))
            from velocity.liquidity import append_jsonl, shadow_signal_path, snapshot_path

            append_jsonl(snapshot_path(root), [self._row(start + 20, 0.62, 0.39)])
            append_jsonl(shadow_signal_path(root), bought)
            restored = load_tracker(snapshot_path(root), shadow_signal_path(root))
            sold = restored.observe(self._row(start + 80, 0.56, 0.44))
            self.assertEqual([row["kind"] for row in sold], ["shadow_sell"])
            self.assertEqual(restored.observe(self._row(start + 100, 0.70, 0.30)), [])


class PollTests(unittest.TestCase):
    def test_an_empty_read_is_retried(self) -> None:
        market = _markets()[0]

        class Feed:
            def __init__(self) -> None:
                self.calls = []

            async def read_public(self, path: str, params=None):
                self.calls.append(path)
                seen = self.calls.count(path)
                if path.endswith("/bbo") and seen == 1:
                    return None
                if path.endswith("/book") and seen < 3:
                    return None
                if path.endswith("/bbo"):
                    return _bbo("0.5500", "0.4600")
                if path.endswith("/book"):
                    return _book()
                raise AssertionError(path)

        feed = Feed()
        with patch("velocity.liquidity.READ_RETRY_DELAYS", (0, 0)):
            rows = asyncio.run(_read_markets(feed, [market]))
        self.assertEqual(len(rows), 1)
        self.assertIsInstance(rows[0][1], dict)
        self.assertIsInstance(rows[0][2], dict)
        book_path = "/v1/markets/%s/book" % CFB
        self.assertGreaterEqual(feed.calls.count(book_path), 3)
    def test_pages_stop_when_the_next_page_repeats(self) -> None:
        page = [{"id": "e%d" % index, "live": False} for index in range(50)]

        class Feed:
            def __init__(self) -> None:
                self.calls = 0

            async def fetch_events(self, params: dict) -> dict:
                self.calls += 1
                self.last = params
                return {"events": page}

        feed = Feed()
        events = asyncio.run(list_live_events(feed))
        self.assertEqual(feed.calls, 2)
        self.assertEqual(len(events), 50)
        self.assertNotIn("sportsMarketTypes", feed.last)

    def test_cycle_appends_snapshots_and_a_shadow_buy_without_touching_wallets(self) -> None:
        class Feed:
            def __init__(self) -> None:
                self.calls = []
                self.books = {}
                self.bbos = {}

            async def fetch_events(self, params: dict) -> dict:
                self.calls.append(("events", params.get("offset", 0)))
                if params.get("offset"):
                    return {"events": []}
                return {"events": [_cfb_event(), _nba_event()]}

            async def read_public(self, path: str, params=None) -> dict:
                self.calls.append((path, params))
                symbol = path.split("/")[3] if path.startswith("/v1/markets/") else ""
                if path.endswith("/bbo"):
                    self.bbos[symbol] = self.bbos.get(symbol, 0) + 1
                    if symbol == CFB and self.bbos[symbol] == 1:
                        return _bbo("0.5500", "0.4800", shares="1100")
                    if symbol == CFB:
                        return _bbo("0.6200", "0.3900", shares="1100")
                    return _bbo("0.7000", "0.3100", shares="1100")
                if path.endswith("/book"):
                    self.books[symbol] = self.books.get(symbol, 0) + 1
                    shares = "1000" if self.books[symbol] == 1 else "1012"
                    return _book(shares=shares)
                raise AssertionError(path)

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "paper_state.json").write_text('{"cash": 50}', encoding="utf-8")
            (root / "live_limits.json").write_text('{"max": 1}', encoding="utf-8")
            (root / "live_mode.json").write_text('{"mode": "live"}', encoding="utf-8")
            (root / "HALT").write_text("halt\n", encoding="utf-8")
            feed = Feed()
            first = asyncio.run(run_shadow_once(root, now=WHEN, feed=feed))
            second = asyncio.run(
                run_shadow_once(
                    root,
                    now=datetime.fromtimestamp(WHEN.timestamp() + 20, timezone.utc),
                    feed=feed,
                )
            )
            self.assertIn("2 snapshots (1 college football)", first)
            self.assertIn("0 signals", first)
            self.assertIn("1 signals", second)
            paths = [call[0] for call in feed.calls]
            self.assertFalse(any("trade" in path for path in paths))
            self.assertFalse(any(path == "/v1/price-history" for path in paths))
            snap_path = root / "liquidity" / "snapshots.jsonl"
            signal_path = root / "liquidity" / "shadow.jsonl"
            snaps = [json.loads(line) for line in snap_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(snaps), 4)
            cfb_rows = [row for row in snaps if row["symbol"] == CFB]
            self.assertIsNone(cfb_rows[0]["shares_traded_delta"])
            self.assertAlmostEqual(cfb_rows[1]["shares_traded_delta"], 12.0)
            signals = [json.loads(line) for line in signal_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(signals), 1)
            self.assertEqual(signals[0]["kind"], "shadow_buy")
            self.assertFalse(signals[0]["filled"])
            self.assertAlmostEqual(signals[0]["liquidity"]["dollars_traded"], 400.25)
            self.assertEqual((root / "paper_state.json").read_text(encoding="utf-8"), '{"cash": 50}')
            self.assertEqual((root / "live_limits.json").read_text(encoding="utf-8"), '{"max": 1}')
            self.assertEqual((root / "live_mode.json").read_text(encoding="utf-8"), '{"mode": "live"}')
            self.assertEqual((root / "HALT").read_text(encoding="utf-8"), "halt\n")
            names = sorted(path.name for path in (root / "liquidity").iterdir())
            self.assertEqual(names, ["shadow.jsonl", "snapshots.jsonl"])
            prior = load_prior(snap_path)
            self.assertEqual(prior[CFB]["source"], "book")
            self.assertAlmostEqual(prior[CFB]["shares"], 1012.0)

    def test_a_corrupt_line_is_skipped(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "snapshots.jsonl"
            path.write_text('{"symbol": "a", "shares_traded": 5, "shares_traded_source": "book"}\nnot-json\n', encoding="utf-8")
            prior = load_prior(path)
            self.assertAlmostEqual(prior["a"]["shares"], 5.0)


class SafetyTests(unittest.TestCase):
    def test_live_mode_interval_and_paths_are_refused(self) -> None:
        with self.assertRaises(ValueError):
            refuse_live("live")
        with self.assertRaises(ValueError):
            LiquidityLogger(Path("/tmp"), paper_only=False)
        with self.assertRaises(ValueError):
            check_interval(9)
        with self.assertRaises(ValueError):
            check_interval(31)
        self.assertEqual(check_interval(10), 10.0)
        self.assertEqual(check_interval(30), 30.0)
        for path in (
            "/v1/markets/%s/bbo" % CFB,
            "/v1/markets/%s/book" % CFB,
            "/v1/price-history",
            "/v1/events",
        ):
            assert_public_read_path(path)
        for path in (
            "/v1/markets/%s/trades" % CFB,
            "/v1/trades",
            "/v1/orders",
            "/v1/wallet",
            "/v2/markets/%s/bbo" % CFB,
        ):
            with self.assertRaises(ValueError):
                assert_public_read_path(path)

    def test_module_does_not_import_an_order_client(self) -> None:
        path = Path(__file__).resolve().parents[1] / "liquidity.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                modules.add(node.module or "")
        self.assertFalse(any(name.startswith("velocity.live") for name in modules))
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("py_clob_client", text)
        self.assertNotIn("place_order", text)
        self.assertNotIn("api.polymarket.us", text)
        order_methods = {"place_order", "submit_order", "create_order", "send_order"}
        self.assertEqual(set(dir(LiquidityLogger)) & order_methods, set())

    def test_cli_refuses_live_and_a_bad_interval_without_writing(self) -> None:
        from io import StringIO
        from contextlib import redirect_stdout

        from velocity.__main__ import main

        with TemporaryDirectory() as tmp:
            buf = StringIO()
            with redirect_stdout(buf):
                code = main(["liquidity-log", "--live", "--state-dir", tmp])
            self.assertEqual(code, 2)
            self.assertIn("shadow-only", buf.getvalue())
            self.assertFalse((Path(tmp) / "liquidity").exists())

            buf = StringIO()
            with redirect_stdout(buf):
                code = main(
                    ["liquidity-log", "--shadow", "--once", "--interval", "5", "--state-dir", tmp]
                )
            self.assertEqual(code, 2)
            self.assertIn("10 and 30", buf.getvalue())
            self.assertFalse((Path(tmp) / "liquidity").exists())

            async def _fake(*_args, **_kwargs) -> str:
                return "shadow liquidity: 0 snapshots"

            buf = StringIO()
            with patch("velocity.liquidity.run_shadow_once", _fake):
                with redirect_stdout(buf):
                    code = main(
                        ["liquidity-log", "--shadow", "--once", "--interval", "20", "--state-dir", tmp]
                    )
            self.assertEqual(code, 0, buf.getvalue())
            self.assertIn("No orders will be placed", buf.getvalue())
            self.assertFalse((Path(tmp) / "liquidity").exists())


if __name__ == "__main__":
    unittest.main()
