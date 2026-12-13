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
    if "venue" not in extra:
        row["venue"] = "polymarket_us"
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

    def test_international_and_kalshi_books_do_not_count(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            days = ("2026-12-01", "2026-12-02", "2026-12-03")
            rows = []
            for index in range(30):
                venue = "polymarket" if index % 2 == 0 else "kalshi"
                rows.append(_trade(2.0, days[index % 3], venue=venue))
            rows.append(_trade(1.0, "2026-12-04"))
            rows.append(_trade(1.0, "2026-12-04"))
            _write_history(root, "halfwallet", rows)
            result = evaluate(root, "halfwallet")
            self.assertFalse(result.allowed)
            self.assertEqual(result.counted, 2)
            self.assertEqual(result.message, "halfwallet: 2/30 trades, 1/3 days")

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

    def test_drawdown_uses_the_profile_starting_bankroll(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            small = [_trade(1.0, "2026-12-01") for _ in range(10)]
            small.extend(_trade(1.0, "2026-12-02") for _ in range(10))
            small.extend(_trade(1.0, "2026-12-03") for _ in range(9))
            small.append(_trade(-20.0, "2026-12-03"))
            folder = root / "fade"
            folder.mkdir(parents=True)
            (folder / "paper_state.json").write_text(
                json.dumps(
                    {
                        "trade_history": small,
                        "bankroll": 509.0,
                        "starting_bankroll": 500.0,
                    }
                ),
                encoding="utf-8",
            )
            quiet = evaluate(root, "fade")
            self.assertTrue(quiet.allowed)
            self.assertLess(quiet.drawdown_pct, 0.20)

            steep = [_trade(10.0, "2026-12-01") for _ in range(10)]
            steep.extend(_trade(10.0, "2026-12-02") for _ in range(10))
            steep.extend(_trade(10.0, "2026-12-03") for _ in range(9))
            steep.append(_trade(-200.0, "2026-12-03"))
            (folder / "paper_state.json").write_text(
                json.dumps(
                    {
                        "trade_history": steep,
                        "bankroll": 590.0,
                        "starting_bankroll": 500.0,
                    }
                ),
                encoding="utf-8",
            )
            blocked = evaluate(root, "fade")
            self.assertFalse(blocked.allowed)
            self.assertGreater(blocked.net_pnl, 0.0)
            self.assertGreater(blocked.drawdown_pct, 0.20)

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

    def test_flatten_closes_under_the_cap_and_reports_the_rest(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_mode(root, "sniper", "live", "enable")
            _write_live_position(root, "sniper", shares=40.0, price=0.50)
            client = FakeExchange()
            result = kill_live(
                root,
                profile="sniper",
                client=client,
                pause=lambda _seconds: None,
                flatten=True,
                quotes=lambda _slug: _book(0.50, 0.55),
                now=WHEN,
            )
            self.assertTrue(result.ok)
            self.assertFalse(is_live(root, "sniper"))
            self.assertEqual(len(client.orders), 1)
            body = client.orders[0]
            self.assertEqual(body["intent"], "ORDER_INTENT_SELL_LONG")
            notional = float(body["quantity"]) * float(body["price"]["value"])
            self.assertLessEqual(notional, 12.50 + 1e-6)
            self.assertIn("flattened: sniper game", result.message)
            self.assertIn("still open: sniper game", result.message)
            self.assertIn("max_per_bet", result.message)
            saved = json.loads((root / "sniper" / "live_state.json").read_text(encoding="utf-8"))
            self.assertGreater(saved["positions"]["game"]["shares"], 1.0)

    def test_flatten_closes_a_small_position_and_reports_none_left(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_mode(root, "fade", "live", "enable")
            _write_live_position(root, "fade", shares=10.0, price=0.40)
            client = FakeExchange()
            result = kill_live(
                root,
                profile="fade",
                client=client,
                pause=lambda _seconds: None,
                flatten=True,
                quotes=lambda _slug: _book(0.40, 0.46),
                now=WHEN,
            )
            self.assertTrue(result.ok)
            self.assertIn("flattened: fade game", result.message)
            self.assertIn("still open: none", result.message)
            saved = json.loads((root / "fade" / "live_state.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["positions"], {})
            self.assertEqual(len(client.orders), 1)

    def test_flatten_without_a_book_leaves_the_position_open(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_mode(root, "every15", "live", "enable")
            _write_live_position(root, "every15", shares=4.0, price=0.40)
            client = FakeExchange()
            result = kill_live(
                root,
                profile="every15",
                client=client,
                pause=lambda _seconds: None,
                flatten=True,
                quotes=lambda _slug: None,
                now=WHEN,
            )
            self.assertEqual(result.exit_code, 1)
            self.assertFalse(is_live(root, "every15"))
            self.assertEqual(client.orders, [])
            self.assertIn("still open: every15 game", result.message)
            self.assertIn("no book", result.message)

    def test_flatten_stops_when_the_daily_loss_cap_is_already_hit(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_mode(root, "five30", "live", "enable")
            _write_live_position(root, "five30", shares=4.0, price=0.40, day_realized=-20.0)
            client = FakeExchange()
            result = kill_live(
                root,
                profile="five30",
                client=client,
                pause=lambda _seconds: None,
                flatten=True,
                quotes=lambda _slug: _book(0.40, 0.46),
                now=WHEN,
            )
            self.assertTrue(result.ok)
            self.assertEqual(client.orders, [])
            self.assertIn("max_daily_loss", result.message)
            self.assertIn("still open: five30 game", result.message)


def _write_live_position(
    root: Path,
    profile: str,
    shares: float,
    price: float,
    day_realized: float = 0.0,
) -> None:
    folder = root / profile
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "live_state.json").write_text(
        json.dumps(
            {
                "cash": 50.0,
                "day": "2026-12-05",
                "day_realized": day_realized,
                "open_orders": [],
                "positions": {
                    "game": {
                        "shares": shares,
                        "cost": shares * price,
                        "avg_price": price,
                        "opened_at": "2026-12-05T14:00:00Z",
                        "side": "long",
                        "title": "game",
                    }
                },
            }
        ),
        encoding="utf-8",
    )


class UsBookTests(unittest.TestCase):
    def test_public_payload_becomes_a_us_candidate(self) -> None:
        from velocity.feeds.polymarket_us import (
            GATEWAY_URL,
            apply_bbo,
            apply_history,
            book_from_bbo,
            parse_sports_payload,
            to_candidate,
        )

        pending = parse_sports_payload(
            {
                "events": [
                    {
                        "title": "Lakers at Celtics",
                        "live": True,
                        "active": True,
                        "closed": False,
                        "category": "sports",
                        "markets": [
                            {
                                "slug": "aec-nba-lal-bos",
                                "question": "Lakers vs Celtics",
                                "active": True,
                                "closed": False,
                                "status": "MARKET_STATUS_OPEN",
                                "sportsMarketType": "SPORTS_MARKET_TYPE_MONEYLINE",
                                "bestBidQuote": {"value": "0.40", "currency": "USD"},
                                "bestAskQuote": {"value": "0.44", "currency": "USD"},
                                "volume24hr": 5000,
                            },
                            {
                                "slug": "prop-player",
                                "sportsMarketType": "SPORTS_MARKET_TYPE_PROP",
                                "active": True,
                                "bestAskQuote": {"value": "0.50", "currency": "USD"},
                            },
                        ],
                    }
                ]
            },
            WHEN,
        )
        self.assertEqual([item.market_id for item in pending], ["aec-nba-lal-bos"])
        apply_bbo(
            pending[0],
            {
                "marketData": {
                    "bestBid": {"value": "0.41", "currency": "USD"},
                    "bestAsk": {"value": "0.43", "currency": "USD"},
                    "bidDepth": "100",
                    "askDepth": "80",
                }
            },
        )
        apply_history(
            pending[0],
            {
                "history": [
                    {"timestamp": WHEN.timestamp() - 600, "longPrice": 0.30},
                    {"timestamp": WHEN.timestamp() - 60, "longPrice": 0.42},
                ]
            },
            WHEN.timestamp(),
        )
        candidate = to_candidate(pending[0])
        self.assertEqual(candidate.venue, "polymarket_us")
        self.assertEqual(candidate.market_id, "aec-nba-lal-bos")
        self.assertAlmostEqual(candidate.book.best_bid or 0.0, 0.41)
        self.assertGreater(candidate.price_velocity, 0.0)
        book = book_from_bbo({"bestBid": None, "bestAsk": None})
        self.assertIsNone(book)
        self.assertEqual(GATEWAY_URL, "https://gateway.polymarket.us")
        self.assertNotIn("api.polymarket.us", GATEWAY_URL)

    def test_today_games_and_winner_types_replace_long_dated_futures(self) -> None:
        from velocity.feeds.polymarket_us import (
            accepts_market_type,
            event_query_params,
            is_game_winner_type,
            live_event_query_params,
            parse_sports_payload,
        )

        self.assertTrue(accepts_market_type("basketball_team_full_game_winner"))
        self.assertTrue(accepts_market_type("moneyline"))
        self.assertTrue(is_game_winner_type("ufc_fight_winner"))
        self.assertFalse(accepts_market_type("SPORTS_MARKET_TYPE_PROP"))
        self.assertFalse(is_game_winner_type("basketball_point_spread"))
        params = event_query_params(WHEN)
        self.assertNotIn("eventDate", params)
        self.assertEqual(params["orderBy"], "startTime")
        self.assertEqual(params["orderDirection"], "asc")
        self.assertGreater(params["limit"], 20)
        self.assertIn("basketball_team_full_game_winner", params["sportsMarketTypes"])
        live = live_event_query_params(WHEN)
        self.assertNotIn("eventDate", live)
        self.assertEqual(live["live"], "true")

        pending = parse_sports_payload(
            {
                "events": [
                    {
                        "title": "2027 championship",
                        "live": False,
                        "active": True,
                        "endDate": "2027-06-01T00:00:00Z",
                        "markets": [
                            {
                                "slug": "aec-nba-futures",
                                "active": True,
                                "sportsMarketType": "basketball_team_full_game_winner",
                                "bestBidQuote": {"value": "0.20", "currency": "USD"},
                                "bestAskQuote": {"value": "0.22", "currency": "USD"},
                                "endDate": "2027-06-01T00:00:00Z",
                            }
                        ],
                    },
                    {
                        "title": "Lakers at Celtics",
                        "live": False,
                        "active": True,
                        "eventDate": "2026-12-05",
                        "startTime": "2026-12-05T23:00:00Z",
                        "markets": [
                            {
                                "slug": "aec-nba-today",
                                "question": "Lakers vs Celtics",
                                "active": True,
                                "sportsMarketType": "basketball_team_full_game_winner",
                                "bestBidQuote": {"value": "0.40", "currency": "USD"},
                                "bestAskQuote": {"value": "0.44", "currency": "USD"},
                                "eventDate": "2026-12-05",
                            }
                        ],
                    },
                ]
            },
            WHEN,
        )
        self.assertEqual([item.market_id for item in pending], ["aec-nba-today"])
        self.assertEqual(pending[0].market_type, "basketball_team_full_game_winner")

    def test_near_touch_ladder_replaces_a_zero_volume_field(self) -> None:
        from velocity.feeds.polymarket_us import apply_bbo, parse_sports_payload, to_candidate

        pending = parse_sports_payload(
            {
                "events": [
                    {
                        "title": "Lakers at Celtics",
                        "live": True,
                        "active": True,
                        "markets": [
                            {
                                "slug": "aec-nba-ladder",
                                "active": True,
                                "sportsMarketType": "basketball_team_full_game_winner",
                                "bestBidQuote": {"value": "0.40", "currency": "USD"},
                                "bestAskQuote": {"value": "0.44", "currency": "USD"},
                                "volume24hr": 0,
                            }
                        ],
                    }
                ]
            },
            WHEN,
        )
        apply_bbo(
            pending[0],
            {
                "bids": [
                    {"px": "0.40", "qty": "100"},
                    {"px": "0.38", "qty": "50"},
                    {"px": "0.36", "qty": "500"},
                ],
                "asks": [{"px": "0.44", "qty": "80"}],
            },
        )
        candidate = to_candidate(pending[0])
        self.assertAlmostEqual(candidate.book.bid_size, 150.0)
        self.assertAlmostEqual(candidate.book.ask_size, 80.0)
        self.assertAlmostEqual(candidate.bid_depth_dollars, 0.40 * 100 + 0.38 * 50)
        self.assertAlmostEqual(candidate.ask_depth_dollars, 0.44 * 80)
        self.assertGreater(candidate.volume_dollars, 0.0)
        self.assertAlmostEqual(
            candidate.volume_dollars,
            candidate.bid_depth_dollars + candidate.ask_depth_dollars,
        )

    def test_open_card_query_omits_event_date_and_parses_current_games(self) -> None:
        from velocity.feeds.polymarket_us import (
            EVENT_LIMIT,
            EVENT_MAX_PAGES,
            event_query_params,
            live_event_query_params,
            parse_sports_payload,
        )

        params = event_query_params(WHEN)
        self.assertNotIn("eventDate", params)
        self.assertEqual(params["active"], "true")
        self.assertEqual(params["closed"], "false")
        self.assertEqual(params["ended"], "false")
        self.assertEqual(params["categories"], "sports")
        self.assertEqual(params["offset"], 0)
        self.assertEqual(params["limit"], EVENT_LIMIT)
        last = event_query_params(WHEN, offset=(EVENT_MAX_PAGES - 1) * EVENT_LIMIT)
        self.assertEqual(last["offset"], 150)
        self.assertNotIn("eventDate", last)
        self.assertEqual(EVENT_MAX_PAGES * EVENT_LIMIT, 200)
        live = live_event_query_params(WHEN, offset=EVENT_LIMIT)
        self.assertNotIn("eventDate", live)
        self.assertEqual(live["live"], "true")
        self.assertEqual(live["offset"], EVENT_LIMIT)

        pending = parse_sports_payload(
            {
                "events": [
                    {
                        "title": "Lakers at Celtics",
                        "live": False,
                        "active": True,
                        "closed": False,
                        "eventDate": "2026-12-05",
                        "startTime": "2026-12-05T23:00:00Z",
                        "endDate": "2026-12-06T02:00:00Z",
                        "markets": [
                            {
                                "slug": "aec-nba-open",
                                "question": "Lakers vs Celtics",
                                "active": True,
                                "closed": False,
                                "sportsMarketType": "basketball_team_full_game_winner",
                                "bestBidQuote": {"value": "0.46", "currency": "USD"},
                                "bestAskQuote": {"value": "0.50", "currency": "USD"},
                                "endDate": "2026-12-20T02:00:00Z",
                                "gameStartTime": "2026-12-05T23:00:00Z",
                            }
                        ],
                    }
                ]
            },
            WHEN,
        )
        self.assertEqual([item.market_id for item in pending], ["aec-nba-open"])
        game_end = datetime(2026, 12, 6, 2, 0, tzinfo=timezone.utc)
        self.assertAlmostEqual(
            pending[0].seconds_to_resolution or 0.0,
            (game_end - WHEN).total_seconds(),
        )

    def test_event_pages_stop_when_a_page_is_short(self) -> None:
        from velocity.feeds.polymarket_us import EVENT_LIMIT, PolymarketUSMarketFeed

        feed = PolymarketUSMarketFeed()
        calls: List[dict] = []

        async def _get(path, params=None):
            query = dict(params or {})
            calls.append({"path": path, **query})
            offset = int(query.get("offset") or 0)
            count = EVENT_LIMIT if offset == 0 else 1
            return {"events": [{}] * count}

        feed._get = _get  # type: ignore[method-assign]

        async def _run():
            found = await feed.snapshots(WHEN)
            self.assertEqual(found, [])

        asyncio.run(_run())
        self.assertEqual(len(calls), 4)
        for query in calls:
            self.assertEqual(query["path"], "/v1/events")
            self.assertNotIn("eventDate", query)
        today = [query for query in calls if query.get("live") != "true"]
        live = [query for query in calls if query.get("live") == "true"]
        self.assertEqual(sorted(query["offset"] for query in today), [0, EVENT_LIMIT])
        self.assertEqual(sorted(query["offset"] for query in live), [0, EVENT_LIMIT])

    def test_game_day_event_end_is_not_long_dated(self) -> None:
        from datetime import timedelta

        from velocity.feeds.polymarket_us import apply_history, parse_sports_payload, to_candidate
        from velocity.scanner.rank import REASON_LONG_DATED, rank_markets

        now = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)
        event_end = datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc)
        market_end = datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc)
        start = datetime(2026, 12, 14, 0, 30, tzinfo=timezone.utc)
        pending = parse_sports_payload(
            {
                "events": [
                    {
                        "title": "Lakers at Celtics",
                        "live": False,
                        "active": True,
                        "closed": False,
                        "eventDate": "2026-12-14",
                        "startTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "endDate": event_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "markets": [
                            {
                                "slug": "aec-nba-lal-bos",
                                "question": "Lakers vs Celtics",
                                "active": True,
                                "closed": False,
                                "sportsMarketType": "basketball_team_full_game_winner",
                                "bestBidQuote": {"value": "0.46", "currency": "USD"},
                                "bestAskQuote": {"value": "0.52", "currency": "USD"},
                                "bidDepth": 3000,
                                "askDepth": 3000,
                                "volume24hr": 8000,
                                "endDate": market_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                "gameStartTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            }
                        ],
                    }
                ]
            },
            now,
        )
        self.assertEqual([item.market_id for item in pending], ["aec-nba-lal-bos"])
        self.assertAlmostEqual(
            pending[0].seconds_to_resolution or 0.0,
            (event_end - now).total_seconds(),
        )
        self.assertLess(pending[0].seconds_to_resolution or 0.0, 24.0 * 60.0 * 60.0)
        self.assertGreater(
            (market_end - now).total_seconds() - (pending[0].seconds_to_resolution or 0.0),
            10 * 24.0 * 60.0 * 60.0,
        )
        apply_history(
            pending[0],
            {
                "history": [
                    {"timestamp": now.timestamp() - 600, "longPrice": 0.40},
                    {"timestamp": now.timestamp() - 60, "longPrice": 0.50},
                ]
            },
            now.timestamp(),
        )
        candidate = to_candidate(pending[0])
        result = rank_markets([candidate])
        reasons = [item.reason for item in result.rejected]
        self.assertNotIn(REASON_LONG_DATED, reasons)
        self.assertEqual(
            [item.candidate.market_id for item in result.selected],
            ["aec-nba-lal-bos"],
        )

        tip = datetime(2026, 12, 13, 20, 0, tzinfo=timezone.utc)
        missing_end = parse_sports_payload(
            _dated_game(
                "aec-nba-buffer",
                event_end=None,
                market_end=tip + timedelta(days=14),
                start=tip,
            ),
            now,
        )
        self.assertEqual(len(missing_end), 1)
        self.assertAlmostEqual(
            missing_end[0].seconds_to_resolution or 0.0,
            (tip - now).total_seconds() + 4.0 * 60.0 * 60.0,
        )

        far_event = parse_sports_payload(
            _dated_game(
                "aec-nba-far-event",
                event_end=tip + timedelta(days=15),
                market_end=tip + timedelta(days=14),
                start=tip,
            ),
            now,
        )
        self.assertEqual(len(far_event), 1)
        self.assertAlmostEqual(
            far_event[0].seconds_to_resolution or 0.0,
            (tip - now).total_seconds() + 4.0 * 60.0 * 60.0,
        )


def _dated_game(slug: str, event_end, market_end, start) -> dict:
    event = {
        "title": "Lakers at Celtics",
        "live": False,
        "active": True,
        "closed": False,
        "startTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "markets": [
            {
                "slug": slug,
                "question": "Lakers vs Celtics",
                "active": True,
                "closed": False,
                "sportsMarketType": "basketball_team_full_game_winner",
                "bestBidQuote": {"value": "0.46", "currency": "USD"},
                "bestAskQuote": {"value": "0.52", "currency": "USD"},
                "bidDepth": 3000,
                "askDepth": 3000,
                "volume24hr": 8000,
                "endDate": market_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "gameStartTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        ],
    }
    if event_end is not None:
        event["endDate"] = event_end.strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"events": [event]}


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
                allow_live=True,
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
                allow_live=True,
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

    def test_paper_step_ignores_a_live_mode_file(self) -> None:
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

            def boom(*_args: object, **_kwargs: object) -> None:
                raise AssertionError("paper cycle reached the live broker")

            with patch("velocity.live.broker.LiveBroker", side_effect=boom):
                with patch("velocity.live.keys.load_keys", side_effect=boom):
                    asyncio.run(engine.step(WHEN, observation=Observation()))
            self.assertFalse(engine._allow_live)
            self.assertFalse(engine._routing_live())
            self.assertIsNone(engine._live)
            self.assertEqual(client.orders, [])
            self.assertTrue(is_live(root, "every15"))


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

    def test_run_paper_cannot_reach_the_live_broker(self) -> None:
        from velocity.__main__ import main

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_mode(root, "every15", "live", "enable")
            seen = {}

            async def fake_run(engines, poll_interval=30.0, max_cycles=None):
                seen["flags"] = [
                    (engine.profile.name, engine._allow_live, engine._routing_live())
                    for engine in engines
                ]

            with patch("velocity.live.broker.LiveBroker", side_effect=AssertionError("live broker")):
                with patch("velocity.engine.runner.run_profiles", fake_run):
                    code = main(["run", "--paper", "--profile", "all", "--state-dir", tmp])
            self.assertEqual(code, 0)
            self.assertTrue(seen["flags"])
            self.assertTrue(all(not flag and not routing for _name, flag, routing in seen["flags"]))
            self.assertTrue(is_live(root, "every15"))

    def test_run_live_refuses_a_paper_profile(self) -> None:
        from velocity.__main__ import main

        with TemporaryDirectory() as tmp:
            buf = StringIO()
            with redirect_stdout(buf):
                code = main(["run", "--live", "--profile", "every15", "--state-dir", tmp])
            self.assertEqual(code, 2)
            self.assertIn("not live", buf.getvalue())
            self.assertFalse((Path(tmp) / "every15" / "live_mode.json").exists())

    def test_run_live_arms_only_profiles_whose_mode_says_live(self) -> None:
        from velocity.__main__ import main

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_mode(root, "fade", "live", "enable")
            seen = {}

            async def fake_run(engines, poll_interval=30.0, max_cycles=None):
                seen["flags"] = {
                    engine.profile.name: (engine._allow_live, engine._routing_live())
                    for engine in engines
                }

            with patch("velocity.engine.runner.run_profiles", fake_run):
                code = main(["run", "--live", "--profile", "all", "--state-dir", tmp])
            self.assertEqual(code, 0)
            self.assertEqual(
                set(seen["flags"]),
                {"every15", "fade", "spread_mm", "venue_lag"},
            )
            self.assertEqual(seen["flags"]["fade"], (True, True))
            for name in ("every15", "spread_mm", "venue_lag"):
                self.assertEqual(seen["flags"][name], (False, False))
            self.assertNotIn("sniper", seen["flags"])
            self.assertNotIn("five30", seen["flags"])
            self.assertNotIn("halfwallet", seen["flags"])
            self.assertTrue(is_live(root, "fade"))

    def test_cli_kill_flatten_flag_is_forwarded(self) -> None:
        from velocity.__main__ import main
        from velocity.live.control import CommandResult

        with TemporaryDirectory() as tmp:
            with patch(
                "velocity.live.control.kill_live",
                return_value=CommandResult(True, "still open: none", 0),
            ) as mocked:
                with redirect_stdout(StringIO()):
                    code = main(["live", "kill", "sniper", "--flatten", "--state-dir", tmp])
            self.assertEqual(code, 0)
            self.assertTrue(mocked.call_args.kwargs["flatten"])

    def test_gitignore_blocks_key_material(self) -> None:
        root = Path(__file__).resolve().parents[2]
        text = (root / ".gitignore").read_text(encoding="utf-8")
        for line in ("*.pem", "*.key", "id_ed25519", "velocity/secrets/", "**/*private_key*"):
            self.assertIn(line, text)


if __name__ == "__main__":
    unittest.main()
