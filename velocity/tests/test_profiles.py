"""Profile budgets, fade, sniper, scoreboard, and legacy state migration.

Fixtures only. These tests do not open sockets.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from velocity.engine.loop import Observation, VelocityEngine
from velocity.models import BookLevel, LiveEvent, MarketCandidate, TopOfBook
from velocity.profiles import (
    EVERY15,
    FADE,
    FIVE30,
    HALFWALLET,
    PROFILE_NAMES,
    SPREAD_MM,
    SNIPER,
    VENUE_LAG,
    budget_window_start,
    get_profile,
    migrate_legacy_state,
    velocity_config_for,
)


def _when(budget: float, offset: float, origin: float = 1_700_000_000.0) -> datetime:
    start = budget_window_start(origin, budget)
    return datetime.fromtimestamp(start + offset, tz=timezone.utc)


def _candidate(
    market_id: str,
    velocity: float = 0.01,
    hit: float = 0.62,
    expected: float = 0.12,
    bid: float = 0.60,
    ask: float = 0.64,
    title: str = "",
    *,
    bid_depth: float = 2_000.0,
    ask_depth: float = 2_000.0,
    volume: float = 20_000.0,
    age: float = 5.0,
    move_at: float = None,
) -> MarketCandidate:
    return MarketCandidate(
        market_id=market_id,
        venue="polymarket",
        title=title or ("Game %s" % market_id),
        category="sports",
        bid_depth_dollars=bid_depth,
        ask_depth_dollars=ask_depth,
        volume_dollars=volume,
        price_velocity=velocity,
        last_update_age_seconds=age,
        seconds_to_resolution=3_600.0,
        is_live=True,
        hit_probability=hit,
        expected_return=expected,
        book=TopOfBook(best_bid=bid, best_ask=ask, bid_size=500.0, ask_size=500.0),
        move_at=move_at,
    )


def _liquid(
    market_id: str,
    bid: float,
    ask: float = None,
    velocity: float = 0.012,
    hit: float = 0.62,
    expected: float = 0.12,
    **extra,
) -> MarketCandidate:
    """A name that clears every15's book, price, and score gates."""
    if ask is None:
        ask = bid + 0.02
    return _candidate(
        market_id,
        velocity=velocity,
        hit=hit,
        expected=expected,
        bid=bid,
        ask=ask,
        bid_depth=extra.pop("bid_depth", 4_000.0),
        ask_depth=extra.pop("ask_depth", 4_000.0),
        volume=extra.pop("volume", 25_000.0),
        age=extra.pop("age", 5.0),
        move_at=extra.pop("move_at", None),
        title=extra.pop("title", ""),
    )


def _engine(root: Path, spec):
    return VelocityEngine(
        config=velocity_config_for(spec),
        state_dir=root / spec.name,
        profile=spec,
    )


def _step(engine, when, rows, events=None):
    observation = Observation(
        candidates=list(rows),
        events=list(events or []),
        errors=[],
    )
    return asyncio.run(engine.step(when, observation=observation))


class ProfilePresetTests(unittest.TestCase):
    def test_five_names_and_paper_lock(self) -> None:
        self.assertEqual(PROFILE_NAMES, ("every15", "fade", "spread_mm", "venue_lag"))
        self.assertEqual(get_profile("sniper").name, "sniper")
        self.assertEqual(get_profile("five30").name, "five30")
        self.assertEqual(get_profile("halfwallet").name, "halfwallet")
        for name in PROFILE_NAMES:
            spec = get_profile(name)
            self.assertTrue(spec.paper_only)
            config = velocity_config_for(spec)
            self.assertTrue(config.paper_only)
            self.assertLess(config.sizing.max_position_pct, 1.0)

    def test_profile_cannot_turn_live_trading_on(self) -> None:
        with self.assertRaises(ValueError):
            replace(EVERY15, paper_only=False)

    def test_other_profiles_keep_their_gates_and_every15_keeps_the_sizer(self) -> None:
        self.assertFalse(EVERY15.conviction)
        self.assertTrue(EVERY15.defer_for_best)
        self.assertEqual(EVERY15.immediate_score, 0.80)
        self.assertEqual(EVERY15.commit_tail_seconds, 120.0)
        self.assertTrue(EVERY15.passive_entry)
        self.assertFalse(EVERY15.use_reversal_exit)
        self.assertEqual(EVERY15.hard_stop_fraction, 0.25)
        self.assertEqual(EVERY15.hold_seconds, 15.0 * 60.0)
        self.assertEqual(EVERY15.max_entries, 1)
        self.assertEqual(EVERY15.allowed_venues, ("polymarket_us",))
        self.assertTrue(EVERY15.game_winner_only)
        self.assertTrue(EVERY15.require_ladder)
        self.assertEqual(EVERY15.max_position_pct, 0.25)
        self.assertEqual(EVERY15.sizing_mode, "adaptive")
        for spec in (FIVE30, HALFWALLET, SNIPER):
            self.assertFalse(spec.conviction)
            self.assertFalse(spec.passive_entry)
            self.assertFalse(spec.thesis_hold)
            self.assertEqual(spec.min_hold_seconds, 0.0)
        self.assertEqual(FIVE30.min_score, 0.0)
        self.assertEqual(FIVE30.max_entries, 5)
        self.assertTrue(HALFWALLET.defer_for_best)
        self.assertEqual(HALFWALLET.immediate_score, 0.80)
        self.assertEqual(HALFWALLET.wallet_fraction, 0.50)
        self.assertEqual(HALFWALLET.max_position_pct, 0.50)
        self.assertEqual(SNIPER.min_score, 0.80)
        self.assertEqual(SNIPER.sniper_score, 0.80)
        self.assertEqual(SNIPER.sharp_velocity, 0.03)
        self.assertEqual(SNIPER.size_up_factor, 2.0)
        self.assertTrue(FADE.fade)
        self.assertTrue(FADE.passive_entry)
        self.assertFalse(FADE.use_reversal_exit)
        self.assertEqual(FADE.fade_move, 0.06)
        self.assertEqual(FADE.hard_stop_fraction, 0.25)
        self.assertEqual(FADE.hold_seconds, 15.0 * 60.0)
        self.assertTrue(SPREAD_MM.quote_both)
        self.assertEqual(SPREAD_MM.min_spread_width, 0.02)
        self.assertEqual(SPREAD_MM.inventory_cap_pct, 0.10)
        self.assertTrue(VENUE_LAG.shadow)
        self.assertEqual(VENUE_LAG.lag_cents, 0.03)
        config = velocity_config_for(EVERY15)
        self.assertEqual(config.sizing.base_size, 5.0)
        self.assertEqual(config.sizing.max_position_pct, 0.25)
        self.assertEqual(config.sizing.size_floor, 2.0)
        self.assertEqual(config.sizing.cut_factor, 0.5)
        self.assertEqual(config.sizing.drawdown_reset_pct, 0.20)
        self.assertEqual(config.sizing.daily_halt_pct, 0.40)
        self.assertEqual(config.sizing.starting_bankroll, 50.0)
        self.assertEqual(config.window.hard_stop_fraction, 0.25)
        self.assertTrue(config.paper_only)
        scaled = velocity_config_for(EVERY15, 500.0)
        self.assertEqual(scaled.sizing.starting_bankroll, 500.0)
        self.assertEqual(scaled.sizing.base_size, 50.0)
        self.assertEqual(scaled.sizing.size_floor, 20.0)
        self.assertEqual(scaled.sizing.bankroll_halve_at, 2000.0)
        self.assertEqual(scaled.sizing.max_position_pct, 0.25)


def _walk(engine, market_id: str, start: float, bids, **extra):
    last = None
    for index, bid in enumerate(bids):
        last = _step(
            engine,
            _when(900, start + index * 30),
            [_liquid(market_id, bid, **extra)],
        )
    return last


def _ladder(bid: float, ask: float, size: float = 2_000.0) -> TopOfBook:
    return TopOfBook(
        best_bid=bid,
        best_ask=ask,
        bid_size=size,
        ask_size=size,
        bids=(BookLevel(bid, size), BookLevel(max(0.01, bid - 0.02), size)),
        asks=(BookLevel(ask, size), BookLevel(min(0.99, ask + 0.02), size)),
    )


def _us(
    market_id: str,
    bid: float,
    ask: float = None,
    velocity: float = 0.012,
    hit: float = 0.62,
    expected: float = 0.12,
    **extra,
) -> MarketCandidate:
    """A Polymarket US game winner with a real near-touch ladder."""
    if ask is None:
        ask = bid + 0.02
    size = extra.pop("size", 2_000.0)
    book = extra.pop("book", None)
    if book is None:
        book = _ladder(bid, ask, size)
    return MarketCandidate(
        market_id=market_id,
        venue=extra.pop("venue", "polymarket_us"),
        title=extra.pop("title", "Game %s" % market_id),
        category=extra.pop("category", "sports"),
        bid_depth_dollars=extra.pop("bid_depth", 4_000.0),
        ask_depth_dollars=extra.pop("ask_depth", 4_000.0),
        volume_dollars=extra.pop("volume", 0.0),
        price_velocity=velocity,
        last_update_age_seconds=extra.pop("age", 5.0),
        seconds_to_resolution=extra.pop("seconds_to_resolution", 3_600.0),
        is_live=extra.pop("is_live", False),
        hit_probability=hit,
        expected_return=expected,
        book=book,
        market_type=extra.pop("market_type", "basketball_team_full_game_winner"),
        seconds_to_start=extra.pop("seconds_to_start", 3_600.0),
    )


class Every15Tests(unittest.TestCase):
    def test_waits_for_the_best_name_then_rests_a_bid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), EVERY15)
            empty = _step(engine, _when(900, 15), [])
            self.assertIsNone(empty.trade_opened)
            self.assertEqual(empty.note, "nothing qualified")
            self.assertEqual(engine._state.entries_this_window, 0)

            weak = _us("weak", 0.50, hit=0.40, expected=0.04)
            watching = _step(engine, _when(900, 60), [weak])
            self.assertIsNone(watching.trade_opened)
            self.assertTrue(watching.note.startswith("watching"))
            self.assertEqual(engine._broker.resting, [])

            late = _step(engine, _when(900, 840), [weak])
            self.assertIsNone(late.trade_opened)
            self.assertEqual(late.note, "resting")
            self.assertEqual(len(engine._broker.resting), 1)
            self.assertEqual(engine._broker.resting[0].limit_price, 0.50)
            self.assertEqual(engine._state.entries_this_window, 0)

    def test_standout_rests_immediately_and_fills_only_when_the_ask_crosses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), EVERY15)
            rested = _step(engine, _when(900, 60), [_us("m1", 0.60, 0.62)])
            self.assertIsNone(rested.trade_opened)
            self.assertEqual(rested.note, "resting")
            self.assertEqual(engine._state.entries_this_window, 0)
            self.assertAlmostEqual(engine._broker.cash, 50.0)
            self.assertGreater(engine._broker._reserved, 0.0)

            still = _step(engine, _when(900, 80), [_us("m1", 0.60, 0.62)])
            self.assertIsNone(still.trade_opened)
            self.assertEqual(engine._open_trades, {})

            filled = _step(engine, _when(900, 90), [_us("m1", 0.58, 0.60)])
            self.assertEqual(filled.trade_opened, "m1")
            trade = engine._open_trades["m1"]
            self.assertEqual(trade.side, "long")
            self.assertEqual(trade.entry_fee, 0.0)
            self.assertEqual(trade.entry_depth_source, "maker")
            self.assertAlmostEqual(trade.entry_price, 0.60)
            self.assertEqual(engine._state.entries_this_window, 1)
            self.assertLess(engine._broker.cash, 50.0)

    def test_rejects_the_wrong_book(self) -> None:
        when = _when(900, 60)
        cases = (
            ("intl", dict(venue="polymarket"), "wrong venue"),
            ("prop", dict(market_type="player_prop"), "not a game winner"),
            ("bare", dict(book=TopOfBook(best_bid=0.60, best_ask=0.62, bid_size=500, ask_size=500)), "no ladder"),
            ("favorite", dict(bid=0.91, ask=0.93), "extreme price"),
            ("wide", dict(bid=0.60, ask=0.68), "wide spread"),
        )
        for market_id, extra, note in cases:
            with tempfile.TemporaryDirectory() as tmp:
                engine = _engine(Path(tmp), EVERY15)
                bid = extra.pop("bid", 0.60)
                ask = extra.pop("ask", bid + 0.02)
                result = _step(engine, when, [_us(market_id, bid, ask, **extra)])
                self.assertIsNone(result.trade_opened, market_id)
                self.assertEqual(result.note, note, market_id)
                self.assertEqual(engine._broker.resting, [], market_id)

        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), EVERY15)
            thin = _step(
                engine,
                when,
                [_us("thin", 0.60, bid_depth=200.0, ask_depth=200.0)],
            )
            self.assertIsNone(thin.trade_opened)
            self.assertEqual(thin.rejections.get("illiquid"), 1)

    def test_higher_ranked_other_book_does_not_steal_the_us_winner(self) -> None:
        when = _when(900, 60)
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), EVERY15)
            intl = _us(
                "intl-spread",
                0.60,
                0.62,
                venue="polymarket",
                market_type="basketball_point_spread",
                title="Lakers spread",
                bid_depth=8_000.0,
                ask_depth=8_000.0,
                volume=50_000.0,
            )
            us = _us(
                "us-winner",
                0.60,
                0.62,
                bid_depth=4_000.0,
                ask_depth=4_000.0,
                volume=10_000.0,
            )
            result = _step(engine, when, [intl, us])
            self.assertEqual(
                [item.candidate.market_id for item in result.ranked[:2]],
                ["intl-spread", "us-winner"],
            )
            self.assertIsNone(result.trade_opened)
            self.assertEqual(result.note, "resting")
            self.assertEqual(len(engine._broker.resting), 1)
            self.assertEqual(engine._broker.resting[0].market_id, "us-winner")
            self.assertEqual(engine._broker.resting[0].side, "buy")

    def test_one_fill_per_window_and_a_fresh_window_can_rest_again(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), EVERY15)
            _step(engine, _when(900, 60), [_us("m1", 0.60, 0.62)])
            opened = _step(engine, _when(900, 90), [_us("m1", 0.58, 0.60)])
            self.assertEqual(opened.trade_opened, "m1")

            blocked = _step(engine, _when(900, 150), [_us("m1", 0.40, 0.42), _us("m2", 0.55, 0.57)])
            self.assertIn("m1", blocked.trades_closed)
            self.assertIsNone(blocked.trade_opened)
            self.assertEqual(blocked.note, "window budget used")

            nxt = _step(engine, _when(900, 960), [_us("m2", 0.55, 0.57)])
            self.assertIsNone(nxt.trade_opened)
            self.assertEqual(nxt.note, "resting")
            self.assertEqual(engine._broker.resting[-1].market_id, "m2")

    def test_three_cent_dip_holds_and_a_disaster_or_the_timer_exits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), EVERY15)
            _step(engine, _when(900, 60), [_us("m1", 0.60, 0.62)])
            _step(engine, _when(900, 90), [_us("m1", 0.58, 0.60)])
            dipped = _step(engine, _when(900, 120), [_us("m1", 0.57, 0.59)])
            self.assertEqual(dipped.trades_closed, [])
            self.assertIn("m1", engine._open_trades)

            crashed = _step(engine, _when(900, 150), [_us("m1", 0.40, 0.42)])
            self.assertIn("m1", crashed.trades_closed)
            self.assertEqual(engine._state.trade_history[-1].exit_reason, "hard_stop")

        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), EVERY15)
            _step(engine, _when(900, 60), [_us("m1", 0.60, 0.62)])
            _step(engine, _when(900, 90), [_us("m1", 0.58, 0.60)])
            finished = _step(engine, _when(900, 90 + 900), [_us("m1", 0.58, 0.60)])
            self.assertIn("m1", finished.trades_closed)
            self.assertEqual(engine._state.trade_history[-1].exit_reason, "window_end")


class Five30Tests(unittest.TestCase):
    def test_up_to_five_names_and_not_five_in_one_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), FIVE30)
            names = ["m1", "m2", "m3", "m4", "m5", "m6"]
            rows = [_candidate(name) for name in names]
            first = _step(engine, _when(1800, 10), rows)
            self.assertEqual(first.trade_opened, "m1")
            self.assertEqual(len(engine._open_trades), 1)

            opened = ["m1"]
            for index in range(2, 6):
                result = _step(engine, _when(1800, 10 + index * 20), rows)
                self.assertEqual(result.trade_opened, "m%d" % index)
                opened.append(result.trade_opened)
            self.assertEqual(len(engine._open_trades), 5)

            sixth = _step(engine, _when(1800, 200), rows)
            self.assertIsNone(sixth.trade_opened)
            self.assertEqual(sixth.note, "window budget used")
            self.assertEqual(len(engine._open_trades), 5)


class HalfWalletTests(unittest.TestCase):
    def test_standout_bets_half_the_cash_and_a_weak_name_waits_for_the_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            standout = _engine(Path(tmp) / "hot", HALFWALLET)
            early = _step(standout, _when(3600, 60), [_candidate("hot")])
            self.assertEqual(early.trade_opened, "hot")
            cost = standout._open_trades["hot"].cost
            self.assertAlmostEqual(cost, 25.0, places=2)
            self.assertAlmostEqual(standout._broker.cash, 25.0, places=2)

            patient = _engine(Path(tmp) / "wait", HALFWALLET)
            weak = _candidate("weak", hit=0.95, expected=0.40, velocity=0.01)
            watching = _step(patient, _when(3600, 60), [weak])
            self.assertIsNone(watching.trade_opened)
            self.assertIn("watching", watching.note)

            committed = _step(patient, _when(3600, 3400), [weak])
            self.assertEqual(committed.trade_opened, "weak")
            self.assertAlmostEqual(patient._open_trades["weak"].cost, 25.0, places=2)

    def test_drawdown_brake_and_daily_halt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), HALFWALLET)
            engine._init_state()
            engine._sizer.bankroll = 40.0
            engine._sizer.peak = 50.0
            braked = _step(engine, _when(3600, 60), [_candidate("hot")])
            self.assertEqual(braked.trade_opened, "hot")
            self.assertLess(engine._open_trades["hot"].cost, 10.0)

            halted = _engine(Path(tmp) / "halt", HALFWALLET)
            when = _when(3600, 60)
            halted._init_state()
            halted._state.current_day = when.date().isoformat()
            halted._sizer.halted = True
            result = _step(halted, when, [_candidate("hot")])
            self.assertIsNone(result.trade_opened)
            self.assertEqual(result.note, "daily_halt")


class SniperTests(unittest.TestCase):
    def test_high_score_without_a_trigger_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), SNIPER)
            quiet = _candidate("quiet", velocity=0.01)
            result = _step(engine, _when(900, 30), [quiet])
            self.assertIsNone(result.trade_opened)
            self.assertEqual(result.note, "no fresh trigger")

    def test_sharp_velocity_sizes_up_inside_the_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), SNIPER)
            sharp = _candidate("sharp", velocity=0.04)
            result = _step(engine, _when(900, 30), [sharp])
            self.assertEqual(result.trade_opened, "sharp")
            cost = engine._open_trades["sharp"].cost
            self.assertGreater(cost, 9.0)
            self.assertLess(cost, 12.5)

    def test_fresh_score_change_is_a_trigger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), SNIPER)
            row = _candidate("celts", velocity=0.01, title="Celtics to win")

            def event(home: int) -> LiveEvent:
                return LiveEvent(
                    event_id="g1",
                    sport="nba",
                    label="NYK @ BOS",
                    is_live=True,
                    home="Celtics",
                    away="Knicks",
                    home_score=home,
                    away_score=8,
                )

            first = _step(engine, _when(900, 20), [row], [event(10)])
            self.assertIsNone(first.trade_opened)
            second = _step(engine, _when(900, 50), [row], [event(14)])
            self.assertEqual(second.trade_opened, "celts")


class FadeTests(unittest.TestCase):
    def test_fade_rests_a_spike_and_covers_on_a_partial_retrace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), FADE)
            spiked = _us("spike", 0.70, 0.72, velocity=0.04)
            rested = _step(engine, _when(900, 20), [spiked])
            self.assertIsNone(rested.trade_opened)
            self.assertEqual(rested.note, "resting")
            self.assertEqual(engine._broker.resting[0].side, "sell")
            self.assertAlmostEqual(engine._broker.resting[0].limit_price, 0.72)
            self.assertAlmostEqual(engine._broker.cash, 50.0)

            crossed = _step(engine, _when(900, 50), [_us("spike", 0.73, 0.75, velocity=0.04)])
            self.assertEqual(crossed.trade_opened, "spike")
            self.assertEqual(engine._open_trades["spike"].side, "short")
            self.assertEqual(engine._open_trades["spike"].entry_fee, 0.0)
            self.assertEqual(engine._open_trades["spike"].entry_depth_source, "maker")
            self.assertGreater(engine._broker.cash, 50.0)

            faded = _step(engine, _when(900, 80), [_us("spike", 0.63, 0.65, velocity=0.01)])
            self.assertIn("spike", faded.trades_closed)
            self.assertEqual(engine._state.trade_history[-1].exit_reason, "fade_retrace")
            self.assertGreater(engine._sizer.bankroll, 50.0)

    def test_fade_buys_a_dump_only_after_the_ask_crosses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), FADE)
            dumped = _us("dump", 0.40, 0.42, velocity=-0.04)
            rested = _step(engine, _when(900, 20), [dumped])
            self.assertIsNone(rested.trade_opened)
            self.assertEqual(engine._broker.resting[0].side, "buy")
            opened = _step(engine, _when(900, 50), [_us("dump", 0.38, 0.40, velocity=-0.04)])
            self.assertEqual(opened.trade_opened, "dump")
            self.assertEqual(engine._open_trades["dump"].side, "long")
            self.assertLess(engine._broker.cash, 50.0)

    def test_small_adverse_move_holds_and_a_blowout_or_timer_exits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stopped = _engine(Path(tmp) / "stop", FADE)
            _step(stopped, _when(900, 20), [_us("s", 0.70, 0.72, velocity=0.04)])
            _step(stopped, _when(900, 50), [_us("s", 0.73, 0.75, velocity=0.04)])
            nicked = _step(stopped, _when(900, 80), [_us("s", 0.74, 0.75, velocity=0.01)])
            self.assertEqual(nicked.trades_closed, [])
            self.assertIn("s", stopped._open_trades)
            blown = _step(stopped, _when(900, 110), [_us("s", 0.93, 0.95, velocity=0.04)])
            self.assertIn("s", blown.trades_closed)
            self.assertEqual(stopped._state.trade_history[-1].exit_reason, "hard_stop")

            timed = _engine(Path(tmp) / "time", FADE)
            _step(timed, _when(900, 20), [_us("t", 0.70, 0.72, velocity=0.04)])
            _step(timed, _when(900, 50), [_us("t", 0.73, 0.75, velocity=0.04)])
            later = _step(
                timed,
                _when(900, 50 + 900),
                [_us("t", 0.72, 0.74, velocity=0.006)],
            )
            self.assertIn("t", later.trades_closed)
            self.assertEqual(timed._state.trade_history[-1].exit_reason, "window_end")

    def test_fade_skips_a_book_with_no_ladder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), FADE)
            bare = _us(
                "bare",
                0.70,
                0.72,
                velocity=0.04,
                book=TopOfBook(best_bid=0.70, best_ask=0.72, bid_size=500, ask_size=500),
            )
            result = _step(engine, _when(900, 20), [bare])
            self.assertIsNone(result.trade_opened)
            self.assertEqual(result.note, "no ladder")
            self.assertEqual(engine._broker.resting, [])
            self.assertAlmostEqual(engine._broker.cash, 50.0)

    def test_fade_rests_the_us_winner_when_another_book_moves_more(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), FADE)
            intl = _us(
                "intl-total",
                0.70,
                0.72,
                velocity=0.05,
                venue="polymarket",
                market_type="total",
                title="Lakers total",
                bid_depth=8_000.0,
                ask_depth=8_000.0,
                volume=50_000.0,
            )
            us = _us("us-winner", 0.55, 0.57, velocity=0.025)
            result = _step(engine, _when(900, 20), [intl, us])
            self.assertEqual(result.ranked[0].candidate.market_id, "intl-total")
            self.assertEqual(result.note, "resting")
            self.assertEqual(engine._broker.resting[0].market_id, "us-winner")


class IsolationTests(unittest.TestCase):
    def test_profiles_do_not_share_wallets(self) -> None:
        from velocity.engine.runner import build_profile_engines, run_cycle

        class _Feed:
            def __init__(self, rows):
                self.rows = rows
                self.calls = 0

            async def snapshots(self, now=None, limit=40):
                self.calls += 1
                return list(self.rows)

            async def close(self):
                return None

        class _Sports:
            async def live_events(self, now=None):
                return []

            async def close(self):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engines = build_profile_engines(root, ["five30", "sniper"])
            feed = _Feed([_liquid("shared", 0.50)])
            engines[0]._polymarket_feed = feed
            engines[0]._kalshi_feed = _Feed([])
            engines[0]._sports_feed = _Sports()
            # Publishing is opt-in. Keep this fixture off the network even
            # when a developer has a blob token in the environment.
            opened = None
            with patch.dict("os.environ", {"BLOB_READ_WRITE_TOKEN": ""}):
                results = None
                for index, bid in enumerate((0.50, 0.53, 0.56)):
                    feed.rows = [_liquid("shared", bid)]
                    results = asyncio.run(run_cycle(engines, _when(900, 10 + index * 30)))
                    self.assertEqual(feed.calls, index + 1)
                    self.assertIsNone(results[1].trade_opened)
                    if results[0].trade_opened:
                        opened = results[0].trade_opened
            self.assertEqual(opened, "shared")
            self.assertIsNotNone(results)

            five = json.loads((root / "five30" / "paper_state.json").read_text(encoding="utf-8"))
            sniper = json.loads((root / "sniper" / "paper_state.json").read_text(encoding="utf-8"))
            self.assertIn("shared", five["positions"])
            self.assertEqual(sniper["positions"], {})
            self.assertEqual(sniper["bankroll"], 50.0)
            self.assertNotEqual(five["cash"], sniper["cash"])


class MigrationTests(unittest.TestCase):
    def test_legacy_state_is_copied_into_every15_and_left_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = {"bankroll": 77.0, "peak": 80.0, "cash": 77.0, "stake": 6.0}
            (root / "paper_state.json").write_text(json.dumps(payload), encoding="utf-8")
            (root / "trades.log").write_text("old line\n", encoding="utf-8")
            self.assertTrue(migrate_legacy_state(root))
            copied = json.loads((root / "every15" / "paper_state.json").read_text(encoding="utf-8"))
            self.assertEqual(copied["bankroll"], 77.0)
            self.assertEqual((root / "every15" / "trades.log").read_text(encoding="utf-8"), "old line\n")
            self.assertEqual(
                json.loads((root / "paper_state.json").read_text(encoding="utf-8"))["bankroll"],
                77.0,
            )
            copied_path = root / "every15" / "paper_state.json"
            copied_path.write_text(json.dumps({"bankroll": 10.0}), encoding="utf-8")
            self.assertFalse(migrate_legacy_state(root))
            again = json.loads(copied_path.read_text(encoding="utf-8"))
            self.assertEqual(again["bankroll"], 10.0)

    def test_missing_legacy_state_does_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(migrate_legacy_state(Path(tmp)))


class ScoreboardTests(unittest.TestCase):
    def test_scoreboard_sorts_and_writes_json(self) -> None:
        from velocity.scoreboard import format_scoreboard, load_scoreboard, write_scoreboard

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root / "fade", bankroll=42.0, nets=[-5.0, -3.0])
            self._write(root / "sniper", bankroll=61.0, nets=[8.0, 4.0, -1.0])
            rows = load_scoreboard(root, ["fade", "sniper", "every15"])
            self.assertEqual([row.profile for row in rows], ["sniper", "every15", "fade"])
            sniper = rows[0]
            self.assertAlmostEqual(sniper.pnl, 11.0)
            self.assertAlmostEqual(sniper.pnl_pct, 0.22)
            self.assertEqual(sniper.trades, 3)
            self.assertAlmostEqual(sniper.win_rate, 2.0 / 3.0)
            self.assertAlmostEqual(sniper.expectancy, 11.0 / 3.0)
            self.assertAlmostEqual(sniper.max_drawdown, 1.0)
            text = format_scoreboard(rows)
            self.assertIn("sniper", text.splitlines()[1])
            self.assertIn("n/a", text)
            dest = root / "scoreboard.json"
            write_scoreboard(rows, dest)
            payload = json.loads(dest.read_text(encoding="utf-8"))
            self.assertEqual(payload["profiles"][0]["profile"], "sniper")

    def _write(self, directory: Path, bankroll: float, nets) -> None:
        from velocity.persistence.store import PaperState, save_state

        state = PaperState(bankroll=bankroll, peak=max(50.0, bankroll), net_pnls=list(nets))
        state.closed_count = len(nets)
        save_state(state, directory)


class CommandTests(unittest.TestCase):
    def test_scoreboard_command_prints_without_a_network_call(self) -> None:
        from velocity.__main__ import main

        with tempfile.TemporaryDirectory() as tmp:
            code = main(["scoreboard", "--state-dir", tmp, "--json"])
            self.assertEqual(code, 0)
            self.assertTrue((Path(tmp) / "scoreboard.json").is_file())
            missing = main(["status", "--profile", "nope", "--state-dir", tmp])
            self.assertEqual(missing, 2)


if __name__ == "__main__":
    unittest.main()
