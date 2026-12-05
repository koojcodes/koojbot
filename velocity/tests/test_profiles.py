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
from velocity.models import LiveEvent, MarketCandidate, TopOfBook
from velocity.profiles import (
    EVERY15,
    FADE,
    FIVE30,
    HALFWALLET,
    PROFILE_NAMES,
    SNIPER,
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
) -> MarketCandidate:
    return MarketCandidate(
        market_id=market_id,
        venue="polymarket",
        title=title or ("Game %s" % market_id),
        category="sports",
        bid_depth_dollars=2_000.0,
        ask_depth_dollars=2_000.0,
        volume_dollars=20_000.0,
        price_velocity=velocity,
        last_update_age_seconds=5.0,
        seconds_to_resolution=3_600.0,
        is_live=True,
        hit_probability=hit,
        expected_return=expected,
        book=TopOfBook(best_bid=bid, best_ask=ask, bid_size=500.0, ask_size=500.0),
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
        self.assertEqual(PROFILE_NAMES, ("every15", "five30", "halfwallet", "sniper", "fade"))
        for name in PROFILE_NAMES:
            spec = get_profile(name)
            self.assertTrue(spec.paper_only)
            config = velocity_config_for(spec)
            self.assertTrue(config.paper_only)
            self.assertLess(config.sizing.max_position_pct, 1.0)

    def test_profile_cannot_turn_live_trading_on(self) -> None:
        with self.assertRaises(ValueError):
            replace(EVERY15, paper_only=False)


class Every15Tests(unittest.TestCase):
    def test_one_entry_per_window_and_a_fresh_window_can_trade_again(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), EVERY15)
            first = _step(engine, _when(900, 30), [_candidate("m1")])
            self.assertEqual(first.trade_opened, "m1")

            crashed = _candidate("m1", bid=0.20, ask=0.24)
            stopped = _step(engine, _when(900, 90), [crashed])
            self.assertIn("m1", stopped.trades_closed)
            self.assertIsNone(stopped.trade_opened)
            self.assertEqual(engine._state.trade_history[-1].exit_reason, "hard_stop")

            blocked = _step(engine, _when(900, 120), [_candidate("m2")])
            self.assertIsNone(blocked.trade_opened)
            self.assertEqual(blocked.note, "window budget used")

            nxt = _step(engine, _when(900, 930), [_candidate("m2")])
            self.assertEqual(nxt.trade_opened, "m2")

    def test_reversal_still_closes_a_long_before_the_hold_ends(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), EVERY15)
            opened = _step(engine, _when(900, 20), [_candidate("m1", bid=0.60, ask=0.64)])
            self.assertEqual(opened.trade_opened, "m1")
            _step(engine, _when(900, 50), [_candidate("m1", bid=0.70, ask=0.72)])
            turned = _step(engine, _when(900, 80), [_candidate("m1", bid=0.66, ask=0.68)])
            self.assertIn("m1", turned.trades_closed)
            self.assertEqual(engine._state.trade_history[-1].exit_reason, "reversal")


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
    def test_fade_shorts_a_spike_and_covers_on_a_partial_retrace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), FADE)
            spiked = _candidate("spike", velocity=0.04, bid=0.70, ask=0.72)
            opened = _step(engine, _when(900, 20), [spiked])
            self.assertEqual(opened.trade_opened, "spike")
            self.assertEqual(engine._open_trades["spike"].side, "short")
            self.assertGreater(engine._broker.cash, 50.0)

            faded = _candidate("spike", velocity=0.01, bid=0.62, ask=0.64)
            closed = _step(engine, _when(900, 80), [faded])
            self.assertIn("spike", closed.trades_closed)
            self.assertEqual(engine._state.trade_history[-1].exit_reason, "fade_retrace")
            self.assertGreater(engine._sizer.bankroll, 50.0)

    def test_fade_buys_a_dump(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), FADE)
            dumped = _candidate("dump", velocity=-0.04, bid=0.40, ask=0.42)
            opened = _step(engine, _when(900, 20), [dumped])
            self.assertEqual(opened.trade_opened, "dump")
            self.assertEqual(engine._open_trades["dump"].side, "long")
            self.assertLess(engine._broker.cash, 50.0)

    def test_fade_stop_and_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stopped = _engine(Path(tmp) / "stop", FADE)
            _step(stopped, _when(900, 20), [_candidate("s", velocity=0.04, bid=0.70, ask=0.72)])
            blown = _step(
                stopped,
                _when(900, 80),
                [_candidate("s", velocity=0.04, bid=0.93, ask=0.95)],
            )
            self.assertIn("s", blown.trades_closed)
            self.assertEqual(stopped._state.trade_history[-1].exit_reason, "hard_stop")

            timed = _engine(Path(tmp) / "time", FADE)
            _step(timed, _when(900, 20), [_candidate("t", velocity=0.04, bid=0.70, ask=0.72)])
            later = _step(
                timed,
                _when(900, 20 + 900 + 30),
                [_candidate("t", velocity=0.006, bid=0.70, ask=0.71)],
            )
            self.assertIn("t", later.trades_closed)
            self.assertEqual(timed._state.trade_history[-1].exit_reason, "window_end")
            self.assertNotIn("t", timed._open_trades)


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
            engines = build_profile_engines(root, ["every15", "sniper"])
            feed = _Feed([_candidate("shared", velocity=0.01)])
            engines[0]._polymarket_feed = feed
            engines[0]._kalshi_feed = _Feed([])
            engines[0]._sports_feed = _Sports()
            # Publishing is opt-in. Keep this fixture off the network even
            # when a developer has a blob token in the environment.
            with patch.dict("os.environ", {"BLOB_READ_WRITE_TOKEN": ""}):
                results = asyncio.run(run_cycle(engines, _when(900, 40)))
            self.assertEqual(feed.calls, 1)
            self.assertEqual(results[0].trade_opened, "shared")
            self.assertIsNone(results[1].trade_opened)

            every = json.loads((root / "every15" / "paper_state.json").read_text(encoding="utf-8"))
            sniper = json.loads((root / "sniper" / "paper_state.json").read_text(encoding="utf-8"))
            self.assertIn("shared", every["positions"])
            self.assertEqual(sniper["positions"], {})
            self.assertEqual(sniper["bankroll"], 50.0)
            self.assertNotEqual(every["cash"], sniper["cash"])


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
