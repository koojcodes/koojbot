"""Live switch, mocked Polymarket US, and the paper-history gate.

No test opens a socket and none uses a real credential.
"""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import List, Optional
from unittest.mock import patch
from io import StringIO
from contextlib import redirect_stdout

from velocity.live.broker import LiveBroker
from velocity.live.client import (
    HttpxTransport,
    LiveNetworkDisabled,
    PolymarketUSClient,
    RefuseNetwork,
    build_client,
)
from velocity.live.control import enable_live, expected_phrase, kill_live
from velocity.live.gate import evaluate
from velocity.live.keys import (
    ENV_KEY_ID,
    ENV_SECRET,
    KEYCHAIN_SERVICE,
    Credentials,
    load_keys,
)
from velocity.live.limits import LiveLimits, load_limits
from velocity.live.mode import halt_present, is_live, write_halt, write_mode
from velocity.models import TopOfBook

WHEN = datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc)
SECRET = "sk-test-SUPERSECRET-do-not-leak"
KEY_ID = "key-public-id"


class FakeExchange:
    """In-memory stand-in for the venue. Records bodies and never dials out."""

    def __init__(self) -> None:
        self.orders: List[dict] = []
        self.cancels: List[tuple] = []
        self.fail_cancels = 0
        self.listed: List[dict] = []

    def place_order(self, body: dict) -> dict:
        self.orders.append(body)
        return {
            "id": "ord-%d" % len(self.orders),
            "executions": [
                {
                    "type": "EXECUTION_TYPE_FILL",
                    "lastShares": str(body["quantity"]),
                    "lastPx": {"value": str(body["price"]["value"]), "currency": "USD"},
                }
            ],
        }

    def list_open_orders(self) -> list:
        return list(self.listed)

    def cancel_order(self, order_id: str, market_slug: str) -> None:
        self.cancels.append((order_id, market_slug))
        if self.fail_cancels > 0:
            self.fail_cancels -= 1
            raise RuntimeError("cancel failed")


class RecordingTransport:
    def __init__(self) -> None:
        self.requests: List[dict] = []

    def send(self, method: str, url: str, headers: dict, body: Optional[dict]) -> dict:
        self.requests.append(
            {"method": method, "url": url, "headers": dict(headers), "body": body}
        )
        return {
            "id": "ord-1",
            "executions": [
                {
                    "type": "EXECUTION_TYPE_FILL",
                    "lastShares": "1",
                    "lastPx": {"value": "0.45", "currency": "USD"},
                }
            ],
        }


def _trade(pnl: float, day: str, depth: Optional[str] = "book", **extra: object) -> dict:
    row = {
        "net_pnl": pnl,
        "gross_pnl": extra.pop("gross_pnl", pnl),
        "exit_ts": "%sT15:00:00Z" % day,
    }
    if depth is not None:
        row["depth_source"] = depth
    row.update(extra)
    return row


def _write_history(root: Path, profile: str, rows: List[dict]) -> None:
    folder = root / profile
    folder.mkdir(parents=True, exist_ok=True)
    payload = {"trade_history": rows, "bankroll": 50.0}
    (folder / "paper_state.json").write_text(json.dumps(payload), encoding="utf-8")


def _passing_rows() -> List[dict]:
    rows = []
    days = ("2026-12-01", "2026-12-02", "2026-12-03")
    for index in range(30):
        rows.append(_trade(0.5, days[index % 3]))
    return rows


def _book(bid: float = 0.40, ask: float = 0.45) -> TopOfBook:
    return TopOfBook(best_bid=bid, best_ask=ask, bid_size=100.0, ask_size=100.0)


class GateTests(unittest.TestCase):
    def test_pre_fee_history_cannot_qualify(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = [_trade(50.0, "2026-11-01", depth=None) for _ in range(40)]
            rows.append(_trade(1.0, "2026-12-01"))
            rows.append(_trade(1.0, "2026-12-01"))
            _write_history(root, "halfwallet", rows)
            result = evaluate(root, "halfwallet")
            self.assertFalse(result.allowed)
            self.assertEqual(result.message, "halfwallet: 2/30 trades, 1/3 days")
            self.assertEqual(result.counted, 2)

    def test_missing_depth_values_do_not_count(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = [
                _trade(1.0, "2026-12-01", depth=None),
                _trade(1.0, "2026-12-01", depth=""),
                _trade(1.0, "2026-12-02", depth="book"),
            ]
            rows.append({"net_pnl": 5.0, "exit_ts": "2026-12-02T15:00:00Z", "depth_source": None})
            _write_history(root, "fade", rows)
            result = evaluate(root, "fade")
            self.assertEqual(result.counted, 1)

    def test_net_pnl_is_not_charged_fees_twice(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = []
            days = ("2026-12-01", "2026-12-02", "2026-12-03")
            for index in range(30):
                rows.append(
                    _trade(
                        4.0,
                        days[index % 3],
                        gross_pnl=10.0,
                        fees=4.0,
                        entry_slippage_cost=1.0,
                        exit_slippage_cost=1.0,
                    )
                )
            _write_history(root, "every15", rows)
            result = evaluate(root, "every15")
            self.assertTrue(result.allowed)
            self.assertAlmostEqual(result.net_pnl, 120.0)
            self.assertAlmostEqual(result.expectancy or 0.0, 4.0)

    def test_missing_slippage_fields_count_as_zero(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_history(root, "every15", _passing_rows())
            result = evaluate(root, "every15")
            self.assertTrue(result.allowed)
            self.assertEqual(result.message, "every15: eligible")
            self.assertEqual(result.days, 3)

    def test_negative_net_and_expectancy(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = []
            days = ("2026-12-01", "2026-12-02", "2026-12-03")
            for index in range(30):
                rows.append(_trade(-0.125, days[index % 3]))
            _write_history(root, "fade", rows)
            result = evaluate(root, "fade")
            self.assertFalse(result.allowed)
            self.assertNotIn("trades", result.message)
            self.assertNotIn("days", result.message)
            self.assertIn("net pnl $", result.message)
            self.assertIn("expectancy $", result.message)
            self.assertLess(result.net_pnl, 0.0)
            self.assertLess(result.expectancy or 0.0, 0.0)
            self.assertLess(result.drawdown_pct, 0.20)

    def test_drawdown_blocks_a_profitable_curve(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = [_trade(1.0, "2026-12-01") for _ in range(10)]
            rows.extend(_trade(1.0, "2026-12-02") for _ in range(10))
            rows.extend(_trade(1.0, "2026-12-03") for _ in range(9))
            rows.append(_trade(-20.0, "2026-12-03"))
            _write_history(root, "sniper", rows)
            result = evaluate(root, "sniper")
            self.assertFalse(result.allowed)
            self.assertGreater(result.net_pnl, 0.0)
            self.assertGreater(result.drawdown_pct, 0.20)
            self.assertTrue(result.message.startswith("sniper: drawdown "))
            self.assertNotIn("trades", result.message)

    def test_overlay_can_only_tighten(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "live_limits.json").write_text(
                json.dumps(
                    {
                        "min_closed_trades": 1,
                        "min_distinct_days": 1,
                        "max_per_bet": 100,
                        "max_daily_loss_profile": 100,
                        "max_daily_loss_total": 500,
                        "max_open_exposure": 1000,
                        "max_drawdown_pct": 0.9,
                        "max_position_pct": 0.9,
                        "starting_bankroll": 500,
                    }
                ),
                encoding="utf-8",
            )
            loose = load_limits(root)
            self.assertEqual(loose, LiveLimits())
            (root / "live_limits.json").write_text(
                json.dumps(
                    {
                        "min_closed_trades": 40,
                        "max_per_bet": 5,
                        "max_drawdown_pct": 0.05,
                    }
                ),
                encoding="utf-8",
            )
            tight = load_limits(root)
            self.assertEqual(tight.min_closed_trades, 40)
            self.assertEqual(tight.max_per_bet, 5.0)
            self.assertAlmostEqual(tight.max_drawdown_pct, 0.05)
            _write_history(root, "five30", _passing_rows())
            refused = evaluate(root, "five30", tight)
            self.assertEqual(refused.message, "five30: 30/40 trades")


class EnableTests(unittest.TestCase):
    def test_wrong_phrase_stays_paper(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_history(root, "halfwallet", _passing_rows())
            result = enable_live(root, "halfwallet", "yes", key_loader=self._keys)
            self.assertFalse(result.ok)
            self.assertEqual(result.message, "confirmation refused")
            self.assertFalse(is_live(root, "halfwallet"))

    def test_gate_refusal_is_exact_and_does_not_load_keys(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_history(
                root,
                "halfwallet",
                [_trade(1.0, "2026-12-01"), _trade(1.0, "2026-12-01")],
            )
            loaded = {"called": 0}

            def loader() -> Credentials:
                loaded["called"] += 1
                return self._keys()

            result = enable_live(
                root,
                "halfwallet",
                expected_phrase("halfwallet"),
                key_loader=loader,
            )
            self.assertEqual(result.message, "halfwallet: 2/30 trades, 1/3 days")
            self.assertEqual(result.exit_code, 2)
            self.assertEqual(loaded["called"], 0)
            self.assertFalse(is_live(root, "halfwallet"))

    def test_pass_arms_profile_without_an_order(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_history(root, "every15", _passing_rows())
            with self.assertLogs("velocity.live", level="INFO") as captured:
                result = enable_live(
                    root,
                    "every15",
                    "ENABLE LIVE every15",
                    key_loader=self._keys,
                )
            self.assertTrue(result.ok)
            self.assertIn("No order was sent", result.message)
            self.assertNotIn(SECRET, result.message)
            self.assertNotIn(SECRET, "\n".join(captured.output))
            self.assertTrue(is_live(root, "every15"))
            mode_text = (root / "every15" / "live_mode.json").read_text(encoding="utf-8")
            state_text = (root / "every15" / "live_state.json").read_text(encoding="utf-8")
            self.assertNotIn(SECRET, mode_text)
            self.assertNotIn(SECRET, state_text)
            self.assertIn("50.0", state_text)

    def _keys(self) -> Credentials:
        return Credentials(KEY_ID, SECRET)


class BrokerTests(unittest.TestCase):
    def _broker(self, root: Path, profile: str, client: FakeExchange) -> LiveBroker:
        write_mode(root, profile, "live", "test")
        return LiveBroker(profile=profile, root=root, client=client)

    def test_default_mode_does_not_call_the_exchange(self) -> None:
        with TemporaryDirectory() as tmp:
            client = FakeExchange()
            broker = LiveBroker(profile="sniper", root=Path(tmp), client=client)
            result = broker.buy("game", 5.0, _book(), WHEN)
            self.assertFalse(result.accepted)
            self.assertEqual(result.reason, "paper_mode")
            self.assertEqual(client.orders, [])

    def test_fill_and_per_bet_cap(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = FakeExchange()
            broker = self._broker(root, "every15", client)
            filled = broker.buy("nfl-game", 5.0, _book(0.40, 0.50), WHEN)
            self.assertTrue(filled.accepted)
            self.assertEqual(client.orders[0]["intent"], "ORDER_INTENT_BUY_LONG")
            self.assertEqual(client.orders[0]["marketSlug"], "nfl-game")
            self.assertEqual(
                client.orders[0]["manualOrderIndicator"],
                "MANUAL_ORDER_INDICATOR_AUTOMATIC",
            )
            self.assertNotIn(SECRET, json.dumps(client.orders))
            self.assertAlmostEqual(broker.cash, 45.0)
            refused = broker.buy("nfl-game", 12.51, _book(), WHEN)
            self.assertFalse(refused.accepted)
            self.assertEqual(refused.reason, "max_per_bet")
            self.assertEqual(len(client.orders), 1)
            self.assertFalse(is_live(root, "every15"))

    def test_position_cap_does_not_revert(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = FakeExchange()
            broker = self._broker(root, "five30", client)
            broker._cash = 40.0
            broker._save()
            refused = broker.buy("game", 11.0, _book(), WHEN)
            self.assertEqual(refused.reason, "exceeds_position_cap")
            self.assertEqual(client.orders, [])
            self.assertTrue(is_live(root, "five30"))

    def test_daily_loss_reverts_without_sending(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "sniper"
            folder.mkdir(parents=True)
            (folder / "live_state.json").write_text(
                json.dumps(
                    {
                        "cash": 50.0,
                        "bankroll": 50.0,
                        "day": "2026-12-05",
                        "day_realized": -20.0,
                        "positions": {},
                        "open_orders": [],
                    }
                ),
                encoding="utf-8",
            )
            client = FakeExchange()
            broker = self._broker(root, "sniper", client)
            refused = broker.buy("game", 5.0, _book(), WHEN)
            self.assertEqual(refused.reason, "max_daily_loss")
            self.assertEqual(client.orders, [])
            self.assertFalse(is_live(root, "sniper"))

    def test_total_loss_and_exposure_use_every_profile(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            other = root / "every15"
            other.mkdir(parents=True)
            (other / "live_state.json").write_text(
                json.dumps(
                    {
                        "cash": 5.0,
                        "day": "2026-12-05",
                        "day_realized": -50.0,
                        "positions": {
                            "held": {
                                "shares": 100,
                                "cost": 95.0,
                                "avg_price": 0.95,
                                "opened_at": "2026-12-05T00:00:00Z",
                                "side": "long",
                            }
                        },
                        "open_orders": [],
                    }
                ),
                encoding="utf-8",
            )
            client = FakeExchange()
            broker = self._broker(root, "fade", client)
            refused = broker.buy("game", 5.0, _book(), WHEN)
            self.assertEqual(refused.reason, "max_daily_loss_total")
            self.assertEqual(client.orders, [])
            self.assertFalse(is_live(root, "fade"))
            self.assertFalse(is_live(root, "every15"))

            write_mode(root, "fade", "live", "test")
            (other / "live_state.json").write_text(
                json.dumps(
                    {
                        "cash": 5.0,
                        "day": "2026-12-05",
                        "day_realized": 0.0,
                        "positions": {
                            "held": {
                                "shares": 100,
                                "cost": 95.0,
                                "avg_price": 0.95,
                                "opened_at": "2026-12-05T00:00:00Z",
                                "side": "long",
                            }
                        },
                        "open_orders": [],
                    }
                ),
                encoding="utf-8",
            )
            broker = LiveBroker(profile="fade", root=root, client=client)
            blocked = broker.buy("game", 6.0, _book(0.40, 0.50), WHEN)
            self.assertEqual(blocked.reason, "max_open_exposure")
            self.assertEqual(client.orders, [])
            self.assertFalse(is_live(root, "fade"))

    def test_tighter_bet_cap_from_disk(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "live_limits.json").write_text(
                json.dumps({"max_per_bet": 5}),
                encoding="utf-8",
            )
            client = FakeExchange()
            broker = self._broker(root, "halfwallet", client)
            refused = broker.buy("game", 6.0, _book(), WHEN)
            self.assertEqual(refused.reason, "max_per_bet")
            self.assertEqual(client.orders, [])

    def test_short_uses_the_no_side(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = FakeExchange()
            broker = self._broker(root, "fade", client)
            opened = broker.open_short("game", 4.0, _book(0.40, 0.46), WHEN)
            self.assertTrue(opened.accepted)
            body = client.orders[0]
            self.assertEqual(body["intent"], "ORDER_INTENT_BUY_SHORT")
            self.assertAlmostEqual(float(body["price"]["value"]), 0.6)
            self.assertNotIn(SECRET, json.dumps(body))


class KillTests(unittest.TestCase):
    def test_kill_reverts_and_retries_cancels(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_mode(root, "sniper", "live", "enable")
            folder = root / "sniper"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "live_state.json").write_text(
                json.dumps(
                    {
                        "cash": 50.0,
                        "day": "2026-12-05",
                        "day_realized": 0.0,
                        "positions": {},
                        "open_orders": [{"id": "ord-9", "market_slug": "game"}],
                    }
                ),
                encoding="utf-8",
            )
            client = FakeExchange()
            client.fail_cancels = 2
            client.listed = [
                {"id": "ord-9", "marketSlug": "game"},
                {"id": "ord-other", "marketSlug": "other"},
            ]
            pauses: List[float] = []
            result = kill_live(
                root,
                profile="sniper",
                client=client,
                pause=lambda seconds: pauses.append(seconds),
            )
            self.assertTrue(result.ok)
            self.assertFalse(is_live(root, "sniper"))
            self.assertEqual(client.cancels, [("ord-9", "game"), ("ord-9", "game"), ("ord-9", "game")])
            self.assertEqual(len(pauses), 2)
            self.assertNotIn("ord-other", [item[0] for item in client.cancels])
            self.assertEqual(client.orders, [])

    def test_kill_reports_orders_it_could_not_cancel(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_mode(root, "fade", "live", "enable")
            folder = root / "fade"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "live_state.json").write_text(
                json.dumps(
                    {
                        "open_orders": [{"id": "ord-stuck", "market_slug": "game"}],
                        "cash": 50.0,
                        "positions": {},
                    }
                ),
                encoding="utf-8",
            )
            client = FakeExchange()
            client.fail_cancels = 10
            result = kill_live(
                root,
                profile="fade",
                client=client,
                pause=lambda _seconds: None,
            )
            self.assertEqual(result.exit_code, 1)
            self.assertIn("ord-stuck", result.message)
            self.assertIn("could not cancel", result.message)
            self.assertEqual(len(client.cancels), 3)
            self.assertFalse(is_live(root, "fade"))
            self.assertEqual(client.orders, [])

    def test_kill_all_writes_halt_and_cancels_listed_orders(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_mode(root, "every15", "live", "enable")
            client = FakeExchange()
            client.listed = [{"id": "ord-listed", "marketSlug": "slug"}]
            result = kill_live(
                root,
                all_profiles=True,
                client=client,
                pause=lambda _seconds: None,
            )
            self.assertTrue(result.ok)
            self.assertTrue(halt_present(root))
            self.assertFalse(is_live(root, "every15"))
            self.assertEqual(client.cancels, [("ord-listed", "slug")])
            self.assertIn("cancelled: ord-listed", result.message)


class SecretTests(unittest.TestCase):
    def test_secret_never_enters_the_payload_or_the_log(self) -> None:
        transport = RecordingTransport()
        seen: List[str] = []

        def signer(secret: str, message: str) -> str:
            seen.append(secret)
            seen.append(message)
            return "sig-not-the-secret"

        client = PolymarketUSClient(
            transport=transport,
            signer=signer,
            key_loader=lambda: Credentials(KEY_ID, SECRET),
            clock_ms=lambda: 1700000000000,
        )
        with self.assertLogs("velocity.live", level="INFO") as captured:
            client.place_order(
                {
                    "marketSlug": "nfl-game",
                    "intent": "ORDER_INTENT_BUY_LONG",
                    "quantity": 1,
                }
            )
        blob = json.dumps(transport.requests)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn(SECRET, "\n".join(captured.output))
        self.assertEqual(seen[0], SECRET)
        self.assertIn("POST/v1/orders", seen[1])
        headers = transport.requests[0]["headers"]
        self.assertEqual(headers["X-PM-Access-Key"], KEY_ID)
        self.assertEqual(headers["X-PM-Signature"], "sig-not-the-secret")
        self.assertEqual(transport.requests[0]["url"], "https://api.polymarket.us/v1/orders")

    def test_log_filter_scrubs_a_loaded_secret(self) -> None:
        import logging

        with patch.dict(os.environ, {ENV_KEY_ID: KEY_ID, ENV_SECRET: SECRET}):
            creds = load_keys()
            self.assertEqual(creds.secret, SECRET)
            self.assertNotIn(SECRET, repr(creds))
            with self.assertLogs("velocity.live", level="INFO") as captured:
                logging.getLogger("velocity.live").info("leaked %s", SECRET)
        self.assertNotIn(SECRET, "\n".join(captured.output))
        self.assertIn("[redacted]", "\n".join(captured.output))

    def test_keychain_values_are_not_in_the_error(self) -> None:
        from subprocess import CompletedProcess

        secret_out = SECRET + "\n"

        def fake_run(command, capture_output, text, check):
            self.assertEqual(command[0], "security")
            self.assertIn(KEYCHAIN_SERVICE, command)
            self.assertNotIn(SECRET, command)
            if command[-2] == "key-id" or "key-id" in command:
                if "key-id" == command[command.index("-a") + 1]:
                    return CompletedProcess(command, 0, stdout=KEY_ID + "\n", stderr="")
            return CompletedProcess(command, 0, stdout=secret_out, stderr=secret_out)

        cleaned = os.environ.copy()
        cleaned.pop(ENV_KEY_ID, None)
        cleaned.pop(ENV_SECRET, None)
        with patch.dict(os.environ, cleaned, clear=True):
            with patch("velocity.live.keys.subprocess.run", side_effect=fake_run):
                creds = load_keys()
        self.assertEqual(creds.secret, SECRET)
        self.assertNotIn(SECRET, repr(creds))

    def test_default_client_refuses_the_network(self) -> None:
        client = build_client(
            allow_network=True,
            key_loader=lambda: Credentials(KEY_ID, SECRET),
            signer=lambda _secret, _message: "sig",
        )
        self.assertIsInstance(client.transport, RefuseNetwork)
        with self.assertRaises(LiveNetworkDisabled):
            client.place_order({"marketSlug": "game"})
        with self.assertRaises(LiveNetworkDisabled):
            HttpxTransport().send("POST", "https://api.polymarket.us/v1/orders", {}, {})

    def test_international_host_is_refused(self) -> None:
        transport = RecordingTransport()
        client = PolymarketUSClient(
            transport=transport,
            signer=lambda _secret, _message: "sig",
            key_loader=lambda: Credentials(KEY_ID, SECRET),
            base_url="https://clob.polymarket.com",
        )
        with self.assertRaises(LiveNetworkDisabled):
            client.place_order({"marketSlug": "game"})
        self.assertEqual(transport.requests, [])


class EngineTests(unittest.TestCase):
    def test_halt_file_reverts_before_any_order(self) -> None:
        from velocity.engine.loop import Observation, VelocityEngine
        from velocity.profiles import EVERY15, velocity_config_for

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_mode(root, "every15", "live", "enable")
            write_halt(root, "stop")
            engine = VelocityEngine(
                config=velocity_config_for(EVERY15),
                state_dir=root / "every15",
                profile=EVERY15,
            )
            client = FakeExchange()
            engine._live_client = client
            result = asyncio.run(engine.step(WHEN, observation=Observation()))
            self.assertIn("HALT", result.note)
            self.assertFalse(is_live(root, "every15"))
            self.assertEqual(client.orders, [])
            self.assertFalse(engine._routing_live())

    def test_live_route_uses_the_injected_client_and_skips_paper_history(self) -> None:
        from velocity.engine.loop import Observation, VelocityEngine
        from velocity.profiles import EVERY15, velocity_config_for

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_mode(root, "every15", "live", "enable")
            engine = VelocityEngine(
                config=velocity_config_for(EVERY15),
                state_dir=root / "every15",
                profile=EVERY15,
            )
            client = FakeExchange()
            engine._live_client = client
            asyncio.run(engine.step(WHEN, observation=Observation()))
            broker = engine._active_open_broker()
            self.assertIsInstance(broker, LiveBroker)
            result = broker.buy("nfl-game", 5.0, _book(0.40, 0.50), WHEN)
            self.assertTrue(result.accepted)
            self.assertEqual(len(client.orders), 1)
            self.assertEqual(engine._state.trade_history, [])

    def test_paper_cycle_does_not_load_keys(self) -> None:
        from velocity.engine.loop import Observation, VelocityEngine

        with TemporaryDirectory() as tmp:
            engine = VelocityEngine(state_dir=Path(tmp))

            def boom() -> Credentials:
                raise AssertionError("keys loaded during a paper cycle")

            with patch("velocity.live.keys.load_keys", side_effect=boom):
                asyncio.run(engine.step(WHEN, observation=Observation()))
            self.assertTrue(engine.config.paper_only)


class CommandTests(unittest.TestCase):
    def test_cli_enable_requires_the_phrase_and_prints_no_order(self) -> None:
        from velocity.__main__ import main

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_history(root, "every15", _passing_rows())
            with patch("builtins.input", return_value="nope"):
                code = main(["live", "enable", "every15", "--state-dir", tmp])
            self.assertEqual(code, 2)
            buf = StringIO()
            with patch.dict(os.environ, {ENV_KEY_ID: KEY_ID, ENV_SECRET: SECRET}):
                with patch("builtins.input", return_value="ENABLE LIVE every15"):
                    with redirect_stdout(buf):
                        code = main(["live", "enable", "every15", "--state-dir", tmp])
            self.assertEqual(code, 0)
            self.assertIn("No order was sent", buf.getvalue())
            self.assertNotIn(SECRET, buf.getvalue())
            self.assertTrue(is_live(root, "every15"))

    def test_gitignore_blocks_key_material(self) -> None:
        root = Path(__file__).resolve().parents[2]
        text = (root / ".gitignore").read_text(encoding="utf-8")
        for line in ("*.pem", "*.key", "id_ed25519", "velocity/secrets/", "**/*private_key*"):
            self.assertIn(line, text)


if __name__ == "__main__":
    unittest.main()
