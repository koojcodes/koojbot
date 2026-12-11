"""BTC 15-minute lead math, parsing, shadow logs, and paper limits.

Fixtures only. These tests do not open sockets.
"""

from __future__ import annotations

import asyncio
import json
import math
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from velocity.engine.loop import Observation, VelocityEngine
from velocity.feeds.btc_spot import (
    SpotQuote,
    fetch_btc_spot,
    parse_binance,
    parse_cfbenchmarks,
    parse_coinbase,
    parse_kraken,
    spot_from_payloads,
)
from velocity.feeds.polymarket_us import (
    Btc15mMarket,
    active_btc15m,
    btc15m_query_params,
    event_query_params,
    is_btc_15m_updown,
    parse_btc15m_payload,
    parse_sports_payload,
)
from velocity.models import BookLevel, MarketCandidate, TopOfBook
from velocity.paper_broker.broker import PaperBroker
from velocity.paper_broker.limits import limit_is_passive
from velocity.profiles import (
    BTC15M_LEAD,
    PROFILE_NAMES,
    get_profile,
    velocity_config_for,
)
from velocity.signals.btc15m_lead import (
    Btc15mLeadSession,
    complement_book,
    fair_up_probability,
    format_status,
    lead_bps,
    passive_inside_fair,
)

WHEN = datetime(2026, 12, 5, 18, 0, tzinfo=timezone.utc)
START = 1_700_000_000.0


def _book(bid, ask, bid_size, ask_size, extra_ask=None):
    asks = [BookLevel(ask, ask_size)]
    if extra_ask is not None:
        asks.append(BookLevel(extra_ask[0], extra_ask[1]))
    return TopOfBook(
        best_bid=bid,
        best_ask=ask,
        bid_size=bid_size,
        ask_size=ask_size,
        bids=(BookLevel(bid, bid_size),) if bid else (),
        asks=tuple(asks),
    )


def _market(start, bid, ask, size=400.0, price_to_beat=100_000.0, slug="btc-15m"):
    return Btc15mMarket(
        market_id=slug,
        title="BTC up or down",
        window_start=start,
        window_end=start + 900.0,
        price_to_beat=price_to_beat,
        book=_book(bid, ask, size, size),
    )


def _up_market(
    start,
    lead_seconds_left=600.0,
    lead=5.0,
    open_px=100_000.0,
    size=100.0,
    price_to_beat=None,
):
    """A Yes book whose ask sits above a 1-cent-inside-fair buy."""
    fair = fair_up_probability(lead, lead_seconds_left)
    wide = TopOfBook(
        best_bid=0.05,
        best_ask=0.95,
        bids=(BookLevel(0.05, 1.0),),
        asks=(BookLevel(0.95, 1.0),),
    )
    limit = passive_inside_fair(fair, wide, BTC15M_LEAD.inside_fair)
    ask = limit + 0.06
    bid = limit + 0.02
    stamp = open_px if price_to_beat is None else price_to_beat
    return _market(start, bid, ask, size=size, price_to_beat=stamp), limit


class LeadMathTests(unittest.TestCase):
    def test_lead_bps_and_flat_fair(self) -> None:
        self.assertAlmostEqual(lead_bps(100_050.0, 100_000.0), 5.0)
        self.assertAlmostEqual(lead_bps(99_900.0, 100_000.0), -10.0)
        self.assertIsNone(lead_bps(0.0, 100_000.0))
        self.assertAlmostEqual(fair_up_probability(0.0, 600.0), 0.5)
        self.assertAlmostEqual(fair_up_probability(5.0, 0.0), 1.0)
        self.assertAlmostEqual(fair_up_probability(-5.0, 0.0), 0.0)
        self.assertGreater(fair_up_probability(5.0, 600.0), 0.5)
        self.assertLess(fair_up_probability(-5.0, 600.0), 0.5)

    def test_passive_limit_is_one_cent_inside_and_does_not_cross(self) -> None:
        fair = 0.64
        book = _book(0.55, 0.70, 100, 100)
        limit = passive_inside_fair(fair, book, 0.01)
        self.assertAlmostEqual(limit, 0.63)
        self.assertTrue(limit_is_passive("buy", limit, book))
        cheap = _book(0.40, 0.50, 100, 100)
        self.assertIsNone(passive_inside_fair(fair, cheap, 0.01))

    def test_complement_turns_a_yes_bid_into_a_no_ask(self) -> None:
        book = _book(0.30, 0.34, 200, 80)
        flipped = complement_book(book)
        self.assertAlmostEqual(flipped.best_ask, 0.70)
        self.assertAlmostEqual(flipped.best_bid, 0.66)
        self.assertAlmostEqual(flipped.ask_size, 200.0)
        self.assertAlmostEqual(flipped.bid_size, 80.0)


class SpotParseTests(unittest.TestCase):
    def test_parsers_and_fallback_order(self) -> None:
        self.assertAlmostEqual(parse_coinbase({"price": "97000.5"}), 97000.5)
        self.assertAlmostEqual(parse_coinbase({"data": {"amount": "97001"}}), 97001.0)
        self.assertAlmostEqual(
            parse_kraken({"error": [], "result": {"XXBTZUSD": {"c": ["96999.1", "1"]}}}),
            96999.1,
        )
        self.assertAlmostEqual(parse_binance({"symbol": "BTCUSDT", "price": "96950"}), 96950.0)
        self.assertAlmostEqual(
            parse_cfbenchmarks({"payload": [{"id": "BRTI", "value": "96800.25"}]}),
            96800.25,
        )
        quote = spot_from_payloads(
            [
                ("coinbase", {"price": "nope"}),
                ("kraken", {"result": {}}),
                ("binance", {"price": "101234.5"}),
                ("cfbenchmarks", {"value": "1"}),
            ]
        )
        self.assertIsNotNone(quote)
        self.assertEqual(quote.source, "binance")
        self.assertAlmostEqual(quote.price, 101234.5)

    def test_fetch_does_not_open_a_socket_under_pytest(self) -> None:
        self.assertIsNone(fetch_btc_spot())


class Btc15mParseTests(unittest.TestCase):
    def test_typed_terms_parse_and_sports_discovery_ignores_them(self) -> None:
        payload = {
            "events": [
                {
                    "title": "Lakers at Celtics",
                    "category": "sports",
                    "live": True,
                    "active": True,
                    "markets": [
                        {
                            "slug": "aec-nba-lal-bos",
                            "question": "Lakers vs Celtics",
                            "active": True,
                            "sportsMarketType": "moneyline",
                            "bestBidQuote": {"value": "0.40", "currency": "USD"},
                            "bestAskQuote": {"value": "0.44", "currency": "USD"},
                        },
                        {
                            "slug": "btc-updown-15m-window",
                            "question": "BTC up or down",
                            "active": True,
                            "seriesSlug": "btc-updown-15m",
                            "assetPriceTerms": {
                                "marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN",
                                "horizon": "15m",
                                "asset": {"symbol": "btc", "assetClass": "ASSET_CLASS_CRYPTO"},
                                "windowStart": "2026-12-11T15:00:00Z",
                                "windowEnd": "2026-12-11T15:15:00Z",
                                "priceToBeat": {"value": "100000.00", "currency": "USD"},
                            },
                            "bestBid": {"value": "0.55", "currency": "USD"},
                            "bestAsk": {"value": "0.60", "currency": "USD"},
                            "bidDepth": "100",
                            "askDepth": "80",
                        },
                    ],
                }
            ]
        }
        sports = parse_sports_payload(payload, WHEN)
        self.assertEqual([item.market_id for item in sports], ["aec-nba-lal-bos"])
        btc = parse_btc15m_payload(payload)
        self.assertEqual([item.market_id for item in btc], ["btc-updown-15m-window"])
        self.assertAlmostEqual(btc[0].price_to_beat, 100000.0)
        self.assertAlmostEqual(btc[0].book.best_bid, 0.55)
        self.assertAlmostEqual(btc[0].book.best_ask, 0.60)
        self.assertAlmostEqual(btc[0].book.ask_size, 80.0)
        start = datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc).timestamp()
        self.assertAlmostEqual(btc[0].window_start, start)
        self.assertAlmostEqual(btc[0].window_end - btc[0].window_start, 900.0)
        params = btc15m_query_params()
        self.assertEqual(params["categories"], "crypto")
        self.assertNotIn("sportsMarketTypes", params)
        sports_params = event_query_params(WHEN)
        self.assertEqual(sports_params["categories"], "sports")
        self.assertIn("basketball_team_full_game_winner", sports_params["sportsMarketTypes"])

    def test_metadata_window_parses_and_a_slug_alone_does_not(self) -> None:
        payload = {
            "markets": [
                {
                    "slug": "cpc-btc-updown-15m-2026-09-21-0015z",
                    "active": True,
                    "metadata": {
                        "crypto_market_type": "updown",
                        "crypto_horizon": "15m",
                        "crypto_asset_slug": "btc",
                        "event_series": "btc-updown-15m",
                        "interval_start": "1789949700",
                        "interval_end": "1789950600",
                        "price_to_beat": "81650.14",
                    },
                },
                {
                    "slug": "btc-updown-15m-looks-like-one",
                    "active": True,
                    "bestAsk": {"value": "0.50", "currency": "USD"},
                },
                {
                    "slug": "btc-updown-1h",
                    "active": True,
                    "assetPriceTerms": {
                        "marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN",
                        "horizon": "1h",
                        "asset": {"symbol": "btc"},
                        "windowStart": "2026-12-11T15:00:00Z",
                        "windowEnd": "2026-12-11T16:00:00Z",
                    },
                },
            ]
        }
        found = parse_btc15m_payload(payload)
        self.assertEqual(len(found), 1)
        self.assertAlmostEqual(found[0].price_to_beat, 81650.14)
        self.assertAlmostEqual(found[0].window_end - found[0].window_start, 900.0)
        self.assertFalse(is_btc_15m_updown(payload["markets"][1]))
        self.assertFalse(is_btc_15m_updown(payload["markets"][2]))

    def test_active_window_is_the_one_that_contains_now(self) -> None:
        now = datetime.fromtimestamp(START + 100, tz=timezone.utc)
        current = _market(START, 0.40, 0.46)
        nxt = _market(START + 900, 0.40, 0.46, slug="next")
        self.assertEqual(active_btc15m([nxt, current], now).market_id, current.market_id)
        self.assertIsNone(active_btc15m([nxt], now))


class LeadSessionTests(unittest.TestCase):
    def _session(self, root: Path, bankroll: float = 500.0) -> Btc15mLeadSession:
        return Btc15mLeadSession(root / "btc15m_lead", BTC15M_LEAD, bankroll=bankroll)

    def _spot(self, price: float) -> SpotQuote:
        return SpotQuote(price=price, source="coinbase")

    def test_shadow_log_and_passive_buy_then_maker_fill(self) -> None:
        start = START
        now = datetime.fromtimestamp(start + 300, tz=timezone.utc)
        market, limit = _up_market(start, lead_seconds_left=600.0, size=100.0)
        # Touch size 100, plus a level 4 cents behind that must not count.
        market = Btc15mMarket(
            market_id=market.market_id,
            title=market.title,
            window_start=market.window_start,
            window_end=market.window_end,
            price_to_beat=100_000.0,
            book=_book(
                limit + 0.02,
                limit + 0.06,
                100.0,
                100.0,
                extra_ask=(limit + 0.10, 10_000.0),
            ),
        )
        with TemporaryDirectory() as tmp:
            session = self._session(Path(tmp))
            records = session.scan(now, [market], self._spot(100_050.0))
            decision = records[-1]
            self.assertEqual(decision["action"], "rest")
            self.assertEqual(decision["reason"], "passive_bid")
            self.assertEqual(decision["side"], "up")
            self.assertAlmostEqual(decision["lead_bps"], 5.0)
            self.assertAlmostEqual(decision["limit_price"], limit)
            self.assertAlmostEqual(decision["shares"], 10.0)
            self.assertEqual(decision["fees"], 0.0)
            self.assertAlmostEqual(decision["ask_depth_3c"], 100.0)
            self.assertEqual(len(session.broker.positions), 0)
            path = Path(tmp) / "btc15m_lead" / "shadow.jsonl"
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            logged = json.loads(lines[0])
            for key in ("lead_bps", "best_bid", "best_ask", "bid_depth_3c", "ask_depth_3c", "open_source"):
                self.assertIn(key, logged)
            self.assertEqual(logged["open_source"], "price_to_beat")

            crossed = Btc15mMarket(
                market_id=market.market_id,
                title=market.title,
                window_start=market.window_start,
                window_end=market.window_end,
                price_to_beat=100_000.0,
                book=_book(limit - 0.02, limit, 100.0, 100.0),
            )
            filled = session.scan(
                datetime.fromtimestamp(start + 310, tz=timezone.utc),
                [crossed],
                self._spot(100_050.0),
            )
            self.assertTrue(any(row["action"] == "fill" for row in filled))
            self.assertEqual(session.broker.fills[-1].fees, 0.0)
            self.assertEqual(session.broker.fills[-1].depth_source, "maker")
            self.assertEqual(session.broker.fills[-1].side, "buy")
            self.assertIn(market.market_id, session.broker.positions)

            crashed = Btc15mMarket(
                market_id=market.market_id,
                title=market.title,
                window_start=market.window_start,
                window_end=market.window_end,
                price_to_beat=100_000.0,
                book=TopOfBook(
                    best_bid=None,
                    best_ask=0.99,
                    asks=(BookLevel(0.99, 20.0),),
                ),
            )
            held = session.scan(
                datetime.fromtimestamp(start + 700, tz=timezone.utc),
                [crashed],
                self._spot(100_200.0),
            )
            self.assertEqual(held[-1]["reason"], "position_open")
            self.assertEqual([fill.side for fill in session.broker.fills], ["buy"])
            self.assertIn(market.market_id, session.broker.positions)

            settled = session.scan(
                datetime.fromtimestamp(start + 900, tz=timezone.utc),
                [],
                self._spot(100_200.0),
            )
            self.assertTrue(any(row["action"] == "settle" and row["payout"] == 1.0 for row in settled))
            self.assertEqual(session.broker.positions, {})
            settle_fill = session.broker.fills[-1]
            self.assertEqual(settle_fill.side, "settle")
            self.assertEqual(settle_fill.fees, 0.0)
            self.assertEqual(settle_fill.depth_source, "settlement")
            shares = 10.0
            self.assertAlmostEqual(session.broker.cash, 500.0 - shares * limit + shares * 1.0)

    def test_small_lead_late_window_and_ttl_do_not_trade(self) -> None:
        start = START
        market, limit = _up_market(start)
        with TemporaryDirectory() as tmp:
            session = self._session(Path(tmp))
            small = session.scan(
                datetime.fromtimestamp(start + 300, tz=timezone.utc),
                [market],
                self._spot(100_040.0),
            )
            self.assertEqual(small[-1]["reason"], "lead_small")
            self.assertEqual(session.broker.resting, [])

            late_market, _late_limit = _up_market(start, lead_seconds_left=200.0)
            late = session.scan(
                datetime.fromtimestamp(start + 700, tz=timezone.utc),
                [late_market],
                self._spot(100_200.0),
            )
            self.assertEqual(late[-1]["reason"], "too_late")
            self.assertEqual(session.broker.resting, [])

            placed = session.scan(
                datetime.fromtimestamp(start + 300, tz=timezone.utc),
                [market],
                self._spot(100_050.0),
            )
            self.assertEqual(placed[-1]["action"], "rest")
            expired = session.scan(
                datetime.fromtimestamp(start + 330, tz=timezone.utc),
                [market],
                self._spot(100_000.0),
            )
            self.assertTrue(any(row["action"] == "expire" and row["reason"] == "ttl" for row in expired))
            self.assertEqual(expired[-1]["reason"], "lead_small")
            self.assertEqual(session.broker.resting, [])
            self.assertEqual(session.broker.positions, {})
            self.assertAlmostEqual(session.broker.cash, 500.0)
            self.assertNotAlmostEqual(limit, 0.0)

    def test_down_buy_settles_on_the_complement_and_loses_when_spot_is_up(self) -> None:
        start = START
        fair = fair_up_probability(-8.0, 600.0)
        wide = TopOfBook(
            best_bid=0.05,
            best_ask=0.95,
            bids=(BookLevel(0.05, 1.0),),
            asks=(BookLevel(0.95, 1.0),),
        )
        down_fair = 1.0 - fair
        limit = passive_inside_fair(down_fair, wide, 0.01)
        self.assertIsNotNone(limit)
        yes_bid = 1.0 - (limit + 0.05)
        market = _market(start, yes_bid, yes_bid + 0.03, size=200.0, price_to_beat=100_000.0)
        spot = 100_000.0 * (1.0 - 8.0 / 10_000.0)
        with TemporaryDirectory() as tmp:
            session = self._session(Path(tmp))
            now = datetime.fromtimestamp(start + 300, tz=timezone.utc)
            records = session.scan(now, [market], self._spot(spot))
            self.assertEqual(records[-1]["action"], "rest", records[-1])
            self.assertEqual(records[-1]["side"], "down")
            order_id = session.broker.resting[0].market_id
            self.assertTrue(order_id.endswith("#down"))
            self.assertLess(records[-1]["limit_price"], 1.0 - yes_bid)

            filled_bid = 1.0 - limit
            crossed = _market(start, filled_bid, filled_bid + 0.02, size=200.0)
            session.scan(
                datetime.fromtimestamp(start + 310, tz=timezone.utc),
                [crossed],
                self._spot(spot),
            )
            self.assertIn(order_id, session.broker.positions)
            self.assertEqual(session.broker.fills[-1].fees, 0.0)

            lost = session.scan(
                datetime.fromtimestamp(start + 900, tz=timezone.utc),
                [crossed],
                self._spot(100_200.0),
            )
            self.assertTrue(any(row.get("payout") == 0.0 for row in lost))
            shares = session.broker.fills[0].shares
            entry = session.broker.fills[0].price
            self.assertAlmostEqual(session.broker.cash, 500.0 - shares * entry)

    def test_open_is_remembered_and_a_late_join_does_not_invent_one(self) -> None:
        start = START
        market = _market(start, 0.40, 0.46, price_to_beat=None)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = self._session(root)
            first = session.scan(
                datetime.fromtimestamp(start + 5, tz=timezone.utc),
                [market],
                self._spot(100_000.0),
            )
            self.assertEqual(first[-1]["reason"], "lead_small")
            self.assertEqual(first[-1]["open_source"], "window_spot")
            reloaded = self._session(root, bankroll=1.0)
            self.assertAlmostEqual(reloaded.broker.cash, 500.0)
            market2, _limit = _up_market(start, price_to_beat=None)
            market2 = Btc15mMarket(
                market_id=market.market_id,
                title=market.title,
                window_start=start,
                window_end=start + 900.0,
                price_to_beat=None,
                book=market2.book,
            )
            second = reloaded.scan(
                datetime.fromtimestamp(start + 300, tz=timezone.utc),
                [market2],
                self._spot(100_050.0),
            )
            self.assertEqual(second[-1]["action"], "rest")
            self.assertAlmostEqual(second[-1]["lead_bps"], 5.0)
            self.assertEqual(second[-1]["open_source"], "window_spot")

            late = Btc15mLeadSession(root / "late", BTC15M_LEAD, bankroll=500.0)
            missed = late.scan(
                datetime.fromtimestamp(start + 60, tz=timezone.utc),
                [Btc15mMarket(
                    market_id="other",
                    title="BTC",
                    window_start=start,
                    window_end=start + 900.0,
                    price_to_beat=None,
                    book=market.book,
                )],
                self._spot(100_050.0),
            )
            self.assertEqual(missed[-1]["reason"], "open_unobserved")
            self.assertEqual(late.broker.resting, [])

    def test_price_to_beat_beats_the_tracked_spot(self) -> None:
        start = START
        with TemporaryDirectory() as tmp:
            session = self._session(Path(tmp))
            bare = _market(start, 0.40, 0.46, price_to_beat=None)
            session.scan(
                datetime.fromtimestamp(start + 5, tz=timezone.utc),
                [bare],
                self._spot(99_000.0),
            )
            stamped, _limit = _up_market(start, price_to_beat=100_000.0)
            stamped = Btc15mMarket(
                market_id=bare.market_id,
                title=bare.title,
                window_start=start,
                window_end=start + 900.0,
                price_to_beat=100_000.0,
                book=stamped.book,
            )
            records = session.scan(
                datetime.fromtimestamp(start + 300, tz=timezone.utc),
                [stamped],
                self._spot(100_050.0),
            )
            self.assertEqual(records[-1]["open_source"], "price_to_beat")
            self.assertAlmostEqual(records[-1]["lead_bps"], 5.0)
            self.assertAlmostEqual(records[-1]["open_spot"], 99_000.0)

    def test_window_close_cancels_a_rest_instead_of_hitting_the_book(self) -> None:
        start = START
        market, _limit = _up_market(start)
        with TemporaryDirectory() as tmp:
            session = self._session(Path(tmp))
            session.scan(
                datetime.fromtimestamp(start + 300, tz=timezone.utc),
                [market],
                self._spot(100_050.0),
            )
            self.assertEqual(len(session.broker.resting), 1)
            closed = Btc15mMarket(
                market_id=market.market_id,
                title=market.title,
                window_start=start,
                window_end=start + 900.0,
                price_to_beat=100_000.0,
                book=_book(0.01, 0.02, 500.0, 500.0),
            )
            records = session.scan(
                datetime.fromtimestamp(start + 900, tz=timezone.utc),
                [closed],
                self._spot(100_050.0),
            )
            self.assertTrue(any(row["reason"] == "window_close" for row in records))
            self.assertEqual(session.broker.positions, {})
            self.assertEqual(session.broker.fills, [])
            self.assertAlmostEqual(session.broker.cash, 500.0)

    def test_settle_credits_cash_without_a_book(self) -> None:
        broker = PaperBroker(cash=500.0, paper_only=True)
        book = _book(0.40, 0.46, 100.0, 100.0)
        from velocity.paper_broker.limits import quote_crosses

        placed = broker.place_limit(
            "m",
            "buy",
            0.42,
            10.0,
            30.0,
            0.0,
            book,
            venue="polymarket_us",
        )
        self.assertTrue(placed.accepted)
        crossed = _book(0.40, 0.42, 100.0, 100.0)
        self.assertTrue(quote_crosses(broker.resting[0], crossed))
        events = broker.poll_limits({"m": crossed}, 1.0)
        self.assertEqual(events[0][0], "filled")
        self.assertEqual(events[0][2].fees, 0.0)
        result = broker.settle("m", 0.0)
        self.assertTrue(result.accepted)
        self.assertEqual(result.fill.depth_source, "settlement")
        self.assertEqual(broker.positions, {})
        self.assertAlmostEqual(broker.cash, 500.0 - 10.0 * 0.42)

    def test_sports_engine_does_not_trade_this_profile(self) -> None:
        with TemporaryDirectory() as tmp:
            engine = VelocityEngine(
                config=velocity_config_for(BTC15M_LEAD, bankroll=500.0),
                state_dir=Path(tmp) / "btc15m_lead",
                profile=BTC15M_LEAD,
            )
            candidate = MarketCandidate(
                market_id="aec-nba",
                venue="polymarket_us",
                title="Lakers",
                category="sports",
                bid_depth_dollars=5_000.0,
                ask_depth_dollars=5_000.0,
                volume_dollars=20_000.0,
                price_velocity=0.05,
                last_update_age_seconds=1.0,
                seconds_to_resolution=3_600.0,
                is_live=True,
                hit_probability=0.62,
                expected_return=0.20,
                book=_book(0.40, 0.44, 1_000.0, 1_000.0),
                market_type="moneyline",
            )
            result = asyncio.run(
                engine.step(
                    WHEN,
                    observation=Observation(candidates=[candidate], events=[], errors=[]),
                )
            )
            self.assertFalse(result.trade_opened)
            self.assertEqual(result.note, "paper runner")
            self.assertEqual(engine._broker.positions, {})

    def test_profile_stays_out_of_the_live_lineup(self) -> None:
        self.assertNotIn("btc15m_lead", PROFILE_NAMES)
        spec = get_profile("btc15m_lead")
        self.assertTrue(spec.paper_only)
        self.assertTrue(spec.settle_at_expiry)
        self.assertFalse(spec.use_reversal_exit)
        self.assertEqual(spec.min_lead_bps, 5.0)
        self.assertEqual(spec.min_seconds_remaining, 300.0)
        self.assertEqual(spec.limit_ttl_seconds, 25.0)
        self.assertEqual(spec.depth_cap_fraction, 0.10)
        self.assertTrue(velocity_config_for(spec).paper_only)
        with TemporaryDirectory() as tmp:
            text = format_status(Path(tmp))
            self.assertIn("No btc15m_lead session", text)

    def test_live_commands_refuse_the_profile(self) -> None:
        from velocity.__main__ import main

        self.assertEqual(main(["live", "enable", "btc15m_lead"]), 2)
        self.assertEqual(main(["run", "--live", "--profile", "btc15m_lead"]), 2)


class ExactLeadTests(unittest.TestCase):
    def test_five_bps_and_five_minutes_are_enough(self) -> None:
        self.assertFalse(abs(5.0) + 1e-12 < BTC15M_LEAD.min_lead_bps)
        self.assertFalse(300.0 + 1e-12 < BTC15M_LEAD.min_seconds_remaining)
        self.assertTrue(abs(4.9) + 1e-12 < BTC15M_LEAD.min_lead_bps)
        # The fair value moves with the square root of time left.
        sooner = fair_up_probability(5.0, 600.0)
        later = fair_up_probability(5.0, 300.0)
        self.assertGreater(later, sooner)
        self.assertLess(later, 1.0)
        self.assertTrue(math.isfinite(sooner))


if __name__ == "__main__":
    unittest.main()
