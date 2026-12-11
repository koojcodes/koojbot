"""Scoreboard upload and the read-only considering payload.

HTTP is mocked. These tests do not open sockets.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from velocity.considering import CONSIDERING_LIMIT, derive_sport
from velocity.engine.loop import Observation, VelocityEngine
from velocity.models import LiveEvent, MarketCandidate, TopOfBook
from velocity.persistence.store import TradeRecord
from velocity.profiles import EVERY15 as _REAL_EVERY15, FADE, FIVE30, SNIPER, load_profile, velocity_config_for
from velocity.publish import build_scoreboard, publish_cycle, upload_scoreboard


def _when(budget: float, offset: float, origin: float = 1_700_000_000.0) -> datetime:
    from velocity.profiles import budget_window_start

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
    category: str = "sports",
) -> MarketCandidate:
    return MarketCandidate(
        market_id=market_id,
        venue="polymarket",
        title=title or ("Game %s" % market_id),
        category=category,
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


# These fixtures exercise the scoreboard, not the conviction gate, so they use
# every15's windows and caps with the conviction filters switched off.
EVERY15 = dataclasses.replace(
    _REAL_EVERY15,
    conviction=False,
    min_score=0.0,
    min_hold_seconds=0.0,
    max_hold_seconds=None,
    thesis_hold=False,
    passive_entry=False,
    defer_for_best=False,
    game_winner_only=False,
    require_ladder=False,
    allowed_venues=(),
    min_book_depth_dollars=0.0,
)


def _engine(root: Path, spec) -> VelocityEngine:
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
    result = asyncio.run(engine.step(when, observation=observation))
    return observation, result


def _checks(profile: dict, market_id: str) -> dict:
    for row in profile["considering"]:
        if row["market_id"] == market_id:
            return {item["id"]: item for item in row["checks"]}
    raise AssertionError("missing considering row %s" % market_id)


def _join_publishers() -> None:
    for thread in threading.enumerate():
        if thread.name == "velocity-scoreboard":
            thread.join(timeout=3)


class _Response:
    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code


class SportTests(unittest.TestCase):
    def test_category_ticker_title_and_live_event(self) -> None:
        self.assertEqual(derive_sport("Celtics", "nba", "token"), "NBA")
        self.assertEqual(
            derive_sport("Rangers", "sports", "KXNHLGAME-26DEC05-NYR"),
            "NHL",
        )
        self.assertEqual(derive_sport("Will it rain tonight", "sports", "abc"), "other")
        event = LiveEvent(
            event_id="g1",
            sport="nfl",
            label="KC @ BUF",
            is_live=True,
            home="Chiefs",
            away="Bills",
        )
        self.assertEqual(
            derive_sport("Chiefs to win", "sports", "m", [event]),
            "NFL",
        )


class ConsideringTests(unittest.TestCase):
    def test_open_bet_carries_sport_side_stake_and_mark(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), EVERY15)
            primary = _candidate("lakers", category="nba", title="Lakers to win")
            other = _candidate(
                "rangers",
                hit=0.40,
                expected=0.40,
                category="nhl",
                title="Rangers to win",
            )
            when = _when(900, 30)
            observation, result = _step(engine, when, [primary, other])
            self.assertEqual(result.trade_opened, "lakers")
            before = (engine._sizer.bankroll, set(engine._open_trades))
            payload = build_scoreboard([engine], observation, [result])
            self.assertEqual(before, (engine._sizer.bankroll, set(engine._open_trades)))

            profile = payload["profiles"][0]
            self.assertEqual(profile["profile"], "every15")
            self.assertEqual(len(profile["open_positions"]), 1)
            bet = profile["open_positions"][0]
            self.assertEqual(bet["sport"], "NBA")
            self.assertEqual(bet["title"], "Lakers to win")
            self.assertEqual(bet["side"], "long")
            self.assertGreater(bet["cost"], 0.0)
            self.assertAlmostEqual(bet["entry_price"], 0.64)
            self.assertAlmostEqual(bet["mark"], 0.60)
            self.assertGreater(bet["entry_fee"], 0.0)
            self.assertIn("entry_slippage_cost", bet)
            self.assertIn("fill_entry_price", bet)
            self.assertIn("depth_source", bet)
            considered = [row["market_id"] for row in profile["considering"]]
            self.assertNotIn("lakers", considered)
            self.assertIn("rangers", considered)
            self.assertEqual(profile["considering"][0]["sport"], "NHL")
            self.assertEqual(profile["considering"][0]["blocked_reason"], "not the top name")

    def test_sniper_reports_the_trigger_bar_from_the_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), SNIPER)
            quiet = _candidate("quiet", velocity=0.01, title="Quiet game")
            observation, result = _step(engine, _when(900, 30), [quiet])
            self.assertIsNone(result.trade_opened)
            self.assertEqual(result.note, "no fresh trigger")
            payload = build_scoreboard([engine], observation, [result])
            row = payload["profiles"][0]["considering"][0]
            self.assertEqual(row["blocked_reason"], "no fresh trigger")
            checks = {item["id"]: item for item in row["checks"]}
            self.assertAlmostEqual(checks["min_score"]["threshold"], SNIPER.sniper_score)
            self.assertTrue(checks["min_score"]["passed"])
            self.assertAlmostEqual(checks["sharp_velocity"]["threshold"], SNIPER.sharp_velocity)
            self.assertFalse(checks["sharp_velocity"]["passed"])
            self.assertAlmostEqual(checks["fresh_event"]["threshold"], SNIPER.fresh_event_seconds)
            self.assertFalse(checks["fresh_event"]["passed"])
            self.assertAlmostEqual(checks["min_depth"]["threshold"], 250.0)
            self.assertTrue(checks["min_depth"]["passed"])

    def test_thresholds_file_is_the_bar_the_bot_uses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            overlay = root / "sniper"
            overlay.mkdir()
            (overlay / "thresholds.json").write_text(
                json.dumps({"sharp_velocity": 0.2}),
                encoding="utf-8",
            )
            spec = load_profile(root, "sniper")
            engine = _engine(root, spec)
            sharp = _candidate("sharp", velocity=0.04, title="Sharp game")
            observation, result = _step(engine, _when(900, 30), [sharp])
            self.assertIsNone(result.trade_opened)
            payload = build_scoreboard([engine], observation, [result])
            checks = _checks(payload["profiles"][0], "sharp")
            self.assertAlmostEqual(checks["sharp_velocity"]["threshold"], 0.2)
            self.assertFalse(checks["sharp_velocity"]["passed"])
            self.assertEqual(
                payload["profiles"][0]["considering"][0]["blocked_reason"],
                "no fresh trigger",
            )

    def test_fade_move_bar_shows_the_shortfall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), FADE)
            quiet = _candidate("quiet", velocity=0.01, title="Quiet tape")
            observation, result = _step(engine, _when(900, 20), [quiet])
            self.assertIsNone(result.trade_opened)
            payload = build_scoreboard([engine], observation, [result])
            row = payload["profiles"][0]["considering"][0]
            checks = {item["id"]: item for item in row["checks"]}
            self.assertAlmostEqual(checks["fade_move"]["threshold"], FADE.fade_move)
            self.assertAlmostEqual(checks["fade_move"]["value"], 0.03)
            self.assertFalse(checks["fade_move"]["passed"])
            self.assertEqual(row["blocked_reason"], "move inside the fade band")
            self.assertNotIn("top_name", checks)

    def test_window_budget_is_a_failed_bar_after_the_entry_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), EVERY15)
            _step(engine, _when(900, 20), [_candidate("first", category="nba", title="Lakers")])
            observation, result = _step(
                engine,
                _when(900, 40),
                [_candidate("second", category="nhl", title="Rangers")],
            )
            self.assertIsNone(result.trade_opened)
            payload = build_scoreboard([engine], observation, [result])
            checks = _checks(payload["profiles"][0], "second")
            self.assertFalse(checks["window_budget"]["passed"])
            self.assertEqual(checks["window_budget"]["value"], 1)
            self.assertEqual(checks["window_budget"]["threshold"], 1)
            self.assertFalse(checks["max_open"]["passed"])
            self.assertEqual(
                payload["profiles"][0]["considering"][0]["blocked_reason"],
                "window budget used",
            )

    def test_runner_up_that_passes_every_bar_is_not_selected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), FIVE30)
            first = _candidate("first", title="First")
            second = _candidate("second", hit=0.55, expected=0.12, title="Second")
            observation, result = _step(engine, _when(1800, 30), [first, second])
            self.assertEqual(result.trade_opened, "first")
            payload = build_scoreboard([engine], observation, [result])
            row = payload["profiles"][0]["considering"][0]
            self.assertEqual(row["market_id"], "second")
            self.assertTrue(all(item["passed"] for item in row["checks"]))
            self.assertEqual(row["blocked_reason"], "not selected this cycle")

    def test_considering_list_caps_at_five(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), SNIPER)
            rows = [
                _candidate("m%d" % index, hit=0.62 - (index * 0.01), title="Game %d" % index)
                for index in range(7)
            ]
            observation, result = _step(engine, _when(900, 30), rows)
            self.assertIsNone(result.trade_opened)
            payload = build_scoreboard([engine], observation, [result])
            considered = payload["profiles"][0]["considering"]
            self.assertEqual(len(considered), CONSIDERING_LIMIT)
            self.assertEqual(
                [item["market_id"] for item in considered],
                ["m0", "m1", "m2", "m3", "m4"],
            )

    def test_recent_trades_are_the_latest_ten_newest_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _engine(Path(tmp), EVERY15)
            engine._init_state()
            for index in range(12):
                engine._state.trade_history.append(
                    TradeRecord(
                        trade_id="t%d" % index,
                        market_id="KXNBAGAME-%d" % index,
                        venue="kalshi",
                        title="Lakers %d" % index,
                        side="long",
                        entry_price=0.50,
                        exit_price=0.55,
                        shares=10.0,
                        cost=5.0,
                        proceeds=5.5,
                        gross_pnl=0.6 if index == 11 else 0.5,
                        fees=0.11 if index == 11 else 0.0,
                        net_pnl=0.5,
                        entry_fee=0.05 if index == 11 else 0.0,
                        exit_fee=0.06 if index == 11 else 0.0,
                        entry_slippage_cost=0.02 if index == 11 else 0.0,
                        exit_slippage_cost=0.03 if index == 11 else 0.0,
                        fill_entry_price=0.51 if index == 11 else 0.0,
                        fill_exit_price=0.54 if index == 11 else 0.0,
                        depth_source="book" if index == 11 else "",
                        entry_ts="2026-12-05T00:00:00+00:00",
                        exit_ts="2026-12-05T00:%02d:00+00:00" % index,
                        exit_reason="window_end",
                    )
                )
            engine._state.net_pnls = [0.5] * 12
            engine._state.bankroll = 56.0
            payload = build_scoreboard([engine], Observation(), None)
            profile = payload["profiles"][0]
            self.assertEqual(len(profile["recent_trades"]), 10)
            self.assertEqual(profile["recent_trades"][0]["exit_ts"], "2026-12-05T00:11:00+00:00")
            self.assertEqual(profile["recent_trades"][0]["sport"], "NBA")
            latest = profile["recent_trades"][0]
            self.assertAlmostEqual(latest["fees"], 0.11)
            self.assertAlmostEqual(latest["entry_fee"], 0.05)
            self.assertAlmostEqual(latest["exit_fee"], 0.06)
            self.assertAlmostEqual(latest["entry_slippage_cost"], 0.02)
            self.assertAlmostEqual(latest["exit_slippage_cost"], 0.03)
            self.assertAlmostEqual(latest["gross_pnl"], 0.6)
            self.assertEqual(latest["depth_source"], "book")
            self.assertAlmostEqual(profile["total_fees"], 0.11)
            self.assertAlmostEqual(profile["total_slippage"], 0.05)
            self.assertEqual(profile["wins"], 12)
            self.assertAlmostEqual(profile["pnl"], 6.0)
            self.assertIsNotNone(profile["updated_at"])
            self.assertEqual(payload["updated_at"], profile["updated_at"])


class PublishTests(unittest.TestCase):
    def _engine(self) -> VelocityEngine:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        return _engine(Path(self._dir.name), EVERY15)

    def test_missing_token_does_not_call_http(self) -> None:
        engine = self._engine()
        with patch.dict(os.environ, {"BLOB_READ_WRITE_TOKEN": ""}):
            with patch("velocity.publish.httpx.Client") as client:
                publish_cycle([engine], Observation(), None)
                client.assert_not_called()

    def test_upload_puts_the_fixed_path_and_allows_overwrite(self) -> None:
        token = "vercel_blob_rw_store123_secretvalue"
        captured = {}

        class Client:
            def __init__(self, timeout=None) -> None:
                captured["timeout"] = timeout

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def put(self, url, content=None, headers=None):
                captured["url"] = url
                captured["content"] = content
                captured["headers"] = headers
                return _Response()

        body = b'{"updated_at":"2026-12-05T00:00:00+00:00","profiles":[]}'
        with patch("velocity.publish.httpx.Client", Client):
            with patch.dict(os.environ, {"BLOB_ACCESS": "public"}):
                upload_scoreboard(body, token)
        self.assertIn("pathname=bracket%2Fscoreboard.json", captured["url"])
        self.assertNotIn(token, captured["url"])
        self.assertEqual(captured["timeout"], 4.0)
        self.assertEqual(captured["content"], body)
        headers = captured["headers"]
        self.assertEqual(headers["authorization"], "Bearer %s" % token)
        self.assertEqual(headers["x-allow-overwrite"], "1")
        self.assertEqual(headers["x-add-random-suffix"], "0")
        self.assertEqual(headers["x-vercel-blob-access"], "public")
        self.assertEqual(headers["x-vercel-blob-store-id"], "store123")
        self.assertEqual(headers["x-api-version"], "13")
        self.assertNotIn(token, body.decode("utf-8"))

    def test_publish_cycle_uploads_in_the_background_and_swallows_errors(self) -> None:
        engine = self._engine()
        token = "vercel_blob_rw_store123_secretvalue"
        started = threading.Event()
        release = threading.Event()

        class Client:
            def __init__(self, timeout=None) -> None:
                self.timeout = timeout

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def put(self, url, content=None, headers=None):
                started.set()
                release.wait(3)
                raise RuntimeError("network down %s" % token)

        with patch.dict(os.environ, {"BLOB_READ_WRITE_TOKEN": token, "BLOB_ACCESS": ""}):
            with patch("velocity.publish.httpx.Client", Client):
                with self.assertLogs("velocity.publish", level="WARNING") as logs:
                    started_at = time.monotonic()
                    publish_cycle([engine], Observation(), None)
                    elapsed = time.monotonic() - started_at
                    self.assertLess(elapsed, 1.0)
                    self.assertTrue(started.wait(2))
                    release.set()
                    _join_publishers()
        self.assertFalse(any(token in line for line in logs.output))
        self.assertTrue(any("scoreboard publish failed" in line for line in logs.output))

    def test_http_status_is_logged_and_does_not_escape(self) -> None:
        engine = self._engine()
        token = "vercel_blob_rw_store999_secretvalue"

        class Client:
            def __init__(self, timeout=None) -> None:
                return None

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def put(self, url, content=None, headers=None):
                return _Response(503)

        with patch.dict(os.environ, {"BLOB_READ_WRITE_TOKEN": token}):
            with patch("velocity.publish.httpx.Client", Client):
                with self.assertLogs("velocity.publish", level="WARNING") as logs:
                    publish_cycle([engine], Observation(), None)
                    _join_publishers()
        blob = "\n".join(logs.output)
        self.assertIn("status 503", blob)
        self.assertNotIn(token, blob)
        payload = build_scoreboard([engine], Observation(), None)
        text = json.dumps(payload)
        self.assertNotIn(token, text)
        self.assertNotIn("BLOB_", text)
        self.assertNotIn("secret", text)

    def test_run_cycle_publishes_once_after_the_wallets_decide(self) -> None:
        from velocity.engine.runner import build_profile_engines, run_cycle

        class _Feed:
            def __init__(self, rows):
                self.rows = rows

            async def snapshots(self, now=None, limit=40):
                return list(self.rows)

            async def close(self):
                return None

        class _Sports:
            async def live_events(self, now=None):
                return []

            async def close(self):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            engines = build_profile_engines(Path(tmp), ["every15", "sniper"])
            engines[0]._polymarket_feed = _Feed([_candidate("shared", velocity=0.01)])
            engines[0]._kalshi_feed = _Feed([])
            engines[0]._sports_feed = _Sports()
            with patch("velocity.publish.publish_cycle") as mocked:
                results = asyncio.run(run_cycle(engines, _when(900, 40)))
            # every15 now sits out a thin, unproven tape; the point here is
            # that one publish follows the decisions of every wallet.
            self.assertIsNone(results[0].trade_opened)
            self.assertIsNone(results[1].trade_opened)
            self.assertEqual(mocked.call_count, 1)
            args = mocked.call_args[0]
            self.assertIs(args[0], engines)
            self.assertEqual(list(args[2]), list(results))


if __name__ == "__main__":
    unittest.main()
