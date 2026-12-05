"""Tests for feed parsing using recorded fixtures. No network calls."""

from __future__ import annotations

import json
import pathlib
import unittest
from datetime import datetime, timezone
from typing import Any, Dict, List

FIXTURES_DIR = pathlib.Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> Any:
    """Load a JSON fixture file."""
    path = FIXTURES_DIR / name
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


class PolymarketParsingTests(unittest.TestCase):
    """Test Polymarket feed parsing without network calls."""

    def test_parse_gamma_market_basic(self) -> None:
        """Parse a basic Gamma market response."""
        from velocity.feeds.polymarket import _parse_gamma_market

        raw = {
            "conditionId": "0x123abc",
            "question": "Will Team A win?",
            "groupItemTitle": "Sports",
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["0.65", "0.35"]',
            "clobTokenIds": '["token_yes", "token_no"]',
            "endDate": "2026-12-06T00:00:00Z",
            "volume": 50000,
            "active": True,
            "closed": False,
        }

        result = _parse_gamma_market(raw)

        self.assertIsNotNone(result)
        self.assertEqual(result["condition_id"], "0x123abc")
        self.assertEqual(result["question"], "Will Team A win?")
        self.assertEqual(result["category"], "Sports")
        self.assertEqual(result["outcomes"], ["Yes", "No"])
        self.assertEqual(result["prices"], [0.65, 0.35])
        self.assertEqual(result["token_ids"], ["token_yes", "token_no"])
        self.assertEqual(result["volume"], 50000)
        self.assertTrue(result["is_active"])

    def test_parse_gamma_market_json_strings(self) -> None:
        """Gamma returns outcomes/prices/tokens as JSON strings."""
        from velocity.feeds.polymarket import _parse_gamma_market

        data = load_fixture("polymarket_gamma.json")
        sports_market = data[0]

        result = _parse_gamma_market(sports_market)

        self.assertIsNotNone(result)
        self.assertEqual(result["outcomes"], ["Yes", "No"])
        self.assertEqual(result["prices"], [0.65, 0.35])
        self.assertEqual(result["token_ids"], ["token_yes_123", "token_no_123"])

    def test_parse_gamma_market_missing_fields(self) -> None:
        """Handle missing or malformed fields."""
        from velocity.feeds.polymarket import _parse_gamma_market

        self.assertIsNone(_parse_gamma_market({}))
        self.assertIsNone(_parse_gamma_market({"conditionId": ""}))

    def test_parse_orderbook(self) -> None:
        """Parse CLOB orderbook response."""
        from velocity.feeds.polymarket import _parse_orderbook

        data = load_fixture("polymarket_orderbook.json")
        best_bid, best_ask, bid_size, ask_size = _parse_orderbook(data)

        self.assertEqual(best_bid, 0.63)
        self.assertEqual(best_ask, 0.67)
        self.assertEqual(bid_size, 1500.0)
        self.assertEqual(ask_size, 1200.0)

    def test_orderbook_levels_are_sorted_best_first(self) -> None:
        from velocity.feeds.polymarket import orderbook_levels

        bids, asks = orderbook_levels(load_fixture("polymarket_orderbook.json"))
        self.assertEqual([price for price, _size in bids], [0.63, 0.62, 0.61])
        self.assertEqual([price for price, _size in asks], [0.67, 0.68, 0.69])
        self.assertEqual(bids[0][1], 1500.0)

    def test_parse_orderbook_empty(self) -> None:
        """Handle empty orderbook."""
        from velocity.feeds.polymarket import _parse_orderbook

        best_bid, best_ask, bid_depth, ask_depth = _parse_orderbook({})

        self.assertEqual(best_bid, 0.0)
        self.assertEqual(best_ask, 0.0)
        self.assertEqual(bid_depth, 0.0)
        self.assertEqual(ask_depth, 0.0)


class KalshiParsingTests(unittest.TestCase):
    """Test Kalshi feed parsing without network calls."""

    def test_parse_kalshi_market(self) -> None:
        """Parse a Kalshi market response."""
        from velocity.feeds.kalshi import _parse_kalshi_market

        raw = {
            "ticker": "SPORTS-NFL-KC-WIN",
            "title": "Kansas City Chiefs to Win",
            "subtitle": "Sunday Night Football",
            "series_ticker": "SPORTS-NFL",
            "category": "sports",
            "close_time": "2026-12-06T04:00:00Z",
            "volume": 85000,
            "yes_bid": 58,
            "yes_ask": 62,
            "no_bid": 38,
            "no_ask": 42,
            "status": "active",
        }

        result = _parse_kalshi_market(raw)

        self.assertIsNotNone(result)
        self.assertEqual(result.ticker, "SPORTS-NFL-KC-WIN")
        self.assertEqual(result.title, "Kansas City Chiefs to Win")
        self.assertEqual(result.series_ticker, "sports-nfl")
        self.assertAlmostEqual(result.yes_bid, 0.58)
        self.assertAlmostEqual(result.yes_ask, 0.62)
        self.assertEqual(result.volume, 85000)
        self.assertTrue(result.is_active)

    def test_parse_kalshi_market_fixture(self) -> None:
        """Parse markets from fixture."""
        from velocity.feeds.kalshi import _parse_kalshi_market

        data = load_fixture("kalshi_markets.json")
        markets = data.get("markets", [])

        self.assertEqual(len(markets), 3)

        sports = _parse_kalshi_market(markets[0])
        self.assertIsNotNone(sports)
        self.assertEqual(sports.ticker, "SPORTS-NFL-KC-WIN")

        politics = _parse_kalshi_market(markets[2])
        self.assertIsNotNone(politics)
        self.assertIn("pres", politics.series_ticker.lower())

    def test_parse_kalshi_orderbook(self) -> None:
        """Parse Kalshi orderbook response."""
        from velocity.feeds.kalshi import _parse_kalshi_orderbook

        data = load_fixture("kalshi_orderbook.json")
        yes_bid, yes_ask, bid_depth, ask_depth, bid_size, ask_size = _parse_kalshi_orderbook(data)

        self.assertAlmostEqual(yes_bid, 0.58)
        # Best yes ask is one minus the highest no bid (44 cents).
        self.assertAlmostEqual(yes_ask, 0.56)
        self.assertGreater(bid_depth, 0)
        self.assertGreater(ask_depth, 0)
        self.assertGreater(bid_size, 0)
        self.assertGreater(ask_size, 0)


class ESPNParsingTests(unittest.TestCase):
    """Test ESPN sports feed parsing without network calls."""

    def test_parse_espn_event_live(self) -> None:
        """Parse a live ESPN event."""
        from velocity.feeds.sports import _parse_espn_event

        data = load_fixture("espn_scoreboard.json")
        events = data.get("events", [])

        live_event = events[0]
        result = _parse_espn_event(live_event, "nfl")

        self.assertIsNotNone(result)
        self.assertEqual(result.event_id, "401547892")
        self.assertEqual(result.sport, "NFL")
        self.assertTrue(result.is_live)
        self.assertEqual(result.home, "Kansas City Chiefs")
        self.assertEqual(result.away, "Buffalo Bills")
        self.assertEqual(result.home_score, 24)
        self.assertEqual(result.away_score, 21)
        self.assertEqual(result.quarter, 3)
        self.assertEqual(result.time_remaining, "7:42")
        self.assertAlmostEqual(result.home_win_probability, 0.68)

    def test_parse_espn_event_completed(self) -> None:
        """Parse a completed ESPN event."""
        from velocity.feeds.sports import _parse_espn_event

        data = load_fixture("espn_scoreboard.json")
        events = data.get("events", [])

        completed_event = events[1]
        result = _parse_espn_event(completed_event, "nfl")

        self.assertIsNotNone(result)
        self.assertEqual(result.event_id, "401547893")
        self.assertFalse(result.is_live)
        self.assertEqual(result.home_score, 31)
        self.assertEqual(result.away_score, 28)

    def test_parse_espn_event_pregame(self) -> None:
        """Parse a pregame ESPN event."""
        from velocity.feeds.sports import _parse_espn_event

        data = load_fixture("espn_scoreboard.json")
        events = data.get("events", [])

        pregame_event = events[2]
        result = _parse_espn_event(pregame_event, "nfl")

        self.assertIsNotNone(result)
        self.assertFalse(result.is_live)
        self.assertEqual(result.home_score, 0)
        self.assertEqual(result.away_score, 0)

    def test_to_live_event(self) -> None:
        """Convert ExtendedLiveEvent to LiveEvent."""
        from velocity.feeds.sports import _parse_espn_event

        data = load_fixture("espn_scoreboard.json")
        events = data.get("events", [])

        extended = _parse_espn_event(events[0], "nfl")
        base = extended.to_live_event()

        self.assertEqual(base.event_id, extended.event_id)
        self.assertEqual(base.sport, extended.sport)
        self.assertEqual(base.is_live, extended.is_live)
        self.assertEqual(base.home, extended.home)
        self.assertEqual(base.away, extended.away)


class PersistenceTests(unittest.TestCase):
    """Test persistence layer without touching disk."""

    def test_trade_record_serialization(self) -> None:
        """TradeRecord round-trips through dict."""
        from velocity.persistence.store import TradeRecord

        record = TradeRecord(
            trade_id="abc123",
            market_id="test-market",
            venue="polymarket",
            title="Test Market",
            side="long",
            entry_price=0.65,
            exit_price=0.72,
            shares=100.0,
            cost=65.0,
            proceeds=72.0,
            gross_pnl=7.0,
            fees=0.14,
            net_pnl=6.86,
            entry_ts="2026-12-05T10:00:00Z",
            exit_ts="2026-12-05T10:15:00Z",
            exit_reason="window_end",
            decision_latency_ms=150.0,
        )

        d = record.to_dict()
        restored = TradeRecord.from_dict(d)

        self.assertEqual(restored.trade_id, record.trade_id)
        self.assertEqual(restored.net_pnl, record.net_pnl)
        self.assertEqual(restored.decision_latency_ms, record.decision_latency_ms)

    def test_paper_state_serialization(self) -> None:
        """PaperState round-trips through dict."""
        from velocity.persistence.store import OpenPosition, PaperState, TradeRecord

        state = PaperState(
            bankroll=75.50,
            peak=80.0,
            stake=6.25,
            day_start_bankroll=50.0,
            current_day="2026-12-05",
            halted=False,
            halved_at_200=False,
            closed_count=5,
            positions={
                "test-market": OpenPosition(
                    market_id="test-market",
                    venue="kalshi",
                    title="Test",
                    shares=50.0,
                    cost=25.0,
                    avg_price=0.50,
                    opened_at="2026-12-05T12:00:00Z",
                )
            },
            trade_history=[],
            daily_summaries=[],
            net_pnls=[1.5, -0.5, 2.0, 1.0, -0.25],
        )

        d = state.to_dict()
        restored = PaperState.from_dict(d)

        self.assertEqual(restored.bankroll, 75.50)
        self.assertEqual(restored.peak, 80.0)
        self.assertEqual(restored.stake, 6.25)
        self.assertEqual(len(restored.positions), 1)
        self.assertEqual(len(restored.net_pnls), 5)

    def test_daily_summary_serialization(self) -> None:
        """DailySummary round-trips through dict."""
        from velocity.persistence.store import DailySummary

        summary = DailySummary(
            date="2026-12-05",
            starting_bankroll=50.0,
            ending_bankroll=65.75,
            pnl=15.75,
            trades=8,
            wins=5,
            losses=2,
            scratches=1,
            win_rate=0.714,
            expectancy=1.97,
            avg_latency_ms=125.5,
        )

        d = summary.to_dict()
        restored = DailySummary.from_dict(d)

        self.assertEqual(restored.date, "2026-12-05")
        self.assertAlmostEqual(restored.pnl, 15.75)
        self.assertEqual(restored.trades, 8)
        self.assertAlmostEqual(restored.win_rate, 0.714)


class QuoteMathTests(unittest.TestCase):
    def test_velocity_over_a_five_minute_window(self) -> None:
        from velocity.feeds.quotes import velocity_from_points

        now = 1_000_000.0
        points = [
            (now - 300.0, 0.40),
            (now - 60.0, 0.46),
            (now - 10.0, 0.50),
        ]
        velocity, last_ts = velocity_from_points(points, now, lookback_seconds=300.0)
        self.assertAlmostEqual(velocity, (0.50 - 0.40) / (290.0 / 60.0))
        self.assertEqual(last_ts, now - 10.0)

    def test_short_tape_has_no_velocity(self) -> None:
        from velocity.feeds.quotes import velocity_from_points

        velocity, last_ts = velocity_from_points([(100.0, 0.5)], 120.0)
        self.assertEqual(velocity, 0.0)
        self.assertEqual(last_ts, 100.0)

    def test_swing_estimates_are_positive_for_a_moving_price(self) -> None:
        from velocity.feeds.quotes import swing_estimates

        hit, expected = swing_estimates(0.62, 0.01, True)
        self.assertGreater(hit, 0.5)
        self.assertLessEqual(hit, 0.75)
        self.assertGreater(expected, 0.0)

    def test_select_long_outcome_buys_the_side_being_bid_up(self) -> None:
        from velocity.feeds.polymarket import select_long_outcome

        self.assertEqual(select_long_outcome([0.40, 0.60], -0.08), 1)
        self.assertEqual(select_long_outcome([0.55, 0.45], 0.04), 0)
        self.assertIsNone(select_long_outcome([0.01, 0.99], 0.2))

    def test_kalshi_dollar_prices_and_ticker_date(self) -> None:
        from velocity.feeds.kalshi import _parse_kalshi_market

        parsed = _parse_kalshi_market(
            {
                "ticker": "KXNHLGAME-26DEC05DALVAN-VAN",
                "title": "Vancouver wins",
                "yes_bid_dollars": "0.2400",
                "yes_ask_dollars": "0.2500",
                "volume_24h_fp": "164.20",
                "status": "active",
            }
        )
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed.yes_bid, 0.24)
        self.assertAlmostEqual(parsed.yes_ask, 0.25)
        self.assertEqual(parsed.game_day.month, 12)
        self.assertEqual(parsed.game_day.day, 5)

    def test_kalshi_dollar_orderbook(self) -> None:
        from velocity.feeds.kalshi import _parse_kalshi_orderbook

        yes_bid, yes_ask, bid_depth, ask_depth, bid_size, ask_size = _parse_kalshi_orderbook(
            {
                "orderbook_fp": {
                    "yes_dollars": [["0.2400", "10"], ["0.2000", "5"]],
                    "no_dollars": [["0.7400", "8"], ["0.7000", "4"]],
                }
            }
        )
        self.assertAlmostEqual(yes_bid, 0.24)
        self.assertAlmostEqual(yes_ask, 0.26)
        self.assertAlmostEqual(bid_size, 10.0)
        self.assertAlmostEqual(ask_size, 8.0)
        self.assertGreater(bid_depth, 0.0)
        self.assertGreater(ask_depth, 0.0)

    def test_kalshi_book_levels_imply_yes_asks_from_no_bids(self) -> None:
        from velocity.feeds.kalshi import kalshi_book_levels

        bids, asks = kalshi_book_levels(
            {
                "orderbook_fp": {
                    "yes_dollars": [["0.2400", "10"], ["0.2000", "5"]],
                    "no_dollars": [["0.7400", "8"], ["0.7000", "4"]],
                }
            }
        )
        self.assertEqual(bids[0], (0.24, 10.0))
        self.assertEqual(bids[1][0], 0.20)
        self.assertAlmostEqual(asks[0][0], 0.26)
        self.assertEqual(asks[0][1], 8.0)
        self.assertAlmostEqual(asks[1][0], 0.30)


if __name__ == "__main__":
    unittest.main()
