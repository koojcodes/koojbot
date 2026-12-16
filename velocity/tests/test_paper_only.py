"""The package stays paper-only: no order-placement code, no signing libraries.

Read-only network access (httpx for public feeds) is allowed.
Order-placement SDKs and signing libraries remain forbidden.
"""

from __future__ import annotations

import ast
import pathlib
import unittest
from datetime import datetime, timezone

from velocity.config import VelocityConfig
from velocity.engine.loop import VelocityEngine

ROOT = pathlib.Path(__file__).resolve().parents[1]

FORBIDDEN_MODULES = {
    "kalshi_python",
    "py_clob_client",
    "clob",
    "eth_account",
    "web3",
}

ALLOWED_READ_ONLY = {
    "httpx",
    "aiohttp",
}


def _imported_roots(tree: ast.AST) -> set:
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            roots.add(module.split(".")[0])
    return roots


class PaperOnlyTests(unittest.TestCase):
    def test_package_sources_do_not_import_order_clients(self) -> None:
        """Order-placement SDKs and signing libraries must not be imported."""
        offenders = []
        for path in ROOT.rglob("*.py"):
            if "test" in path.name:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            used = _imported_roots(tree) & FORBIDDEN_MODULES
            if used:
                offenders.append("%s -> %s" % (path.name, sorted(used)))
        self.assertEqual(offenders, [])

    def test_config_rejects_live_mode(self) -> None:
        """VelocityConfig must reject paper_only=False."""
        with self.assertRaises(ValueError):
            VelocityConfig(paper_only=False)
        config = VelocityConfig()
        self.assertTrue(config.paper_only)

    def test_engine_rejects_live_mode(self) -> None:
        """VelocityEngine must reject non-paper configs."""
        with self.assertRaises(ValueError):
            class FakeConfig:
                paper_only = False
            VelocityEngine(config=FakeConfig())

    def test_broker_rejects_live_mode(self) -> None:
        """PaperBroker must reject paper_only=False."""
        from velocity.paper_broker.broker import PaperBroker

        with self.assertRaises(ValueError):
            PaperBroker(cash=100.0, paper_only=False)

    def test_sizing_config_rejects_live_mode(self) -> None:
        """SizingConfig must reject paper_only=False."""
        from velocity.config import SizingConfig

        with self.assertRaises(ValueError):
            SizingConfig(paper_only=False)

    def test_no_place_order_method_in_feeds(self) -> None:
        """Feed classes must not have order placement methods."""
        from velocity.feeds.kalshi import KalshiMarketFeed
        from velocity.feeds.polymarket import PolymarketMarketFeed
        from velocity.feeds.polymarket_us import PolymarketUSMarketFeed
        from velocity.feeds.sports import SportsFeed

        order_methods = {"place_order", "submit_order", "create_order", "send_order"}

        for feed_cls in [KalshiMarketFeed, PolymarketMarketFeed, PolymarketUSMarketFeed, SportsFeed]:
            methods = set(dir(feed_cls))
            forbidden = methods & order_methods
            self.assertEqual(
                forbidden,
                set(),
                f"{feed_cls.__name__} has forbidden methods: {forbidden}",
            )

    def test_liquidity_logger_has_no_order_methods(self) -> None:
        """The shadow liquidity logger must not grow an order method."""
        from velocity.liquidity import LiquidityLogger

        order_methods = {"place_order", "submit_order", "create_order", "send_order"}
        self.assertEqual(set(dir(LiquidityLogger)) & order_methods, set())


if __name__ == "__main__":
    unittest.main()
