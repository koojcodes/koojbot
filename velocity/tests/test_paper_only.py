"""The package stays paper-only: no live clients, no network imports."""

from __future__ import annotations

import ast
import pathlib
import unittest
from datetime import datetime, timezone

from velocity.config import VelocityConfig
from velocity.engine.loop import VelocityEngine
from velocity.feeds.kalshi import KalshiMarketFeed
from velocity.feeds.polymarket import PolymarketMarketFeed
from velocity.feeds.sports import SportsFeed

ROOT = pathlib.Path(__file__).resolve().parents[1]

FORBIDDEN_MODULES = {
    "requests",
    "httpx",
    "aiohttp",
    "websockets",
    "urllib",
    "socket",
    "kalshi",
    "kalshi_python",
    "py_clob_client",
    "clob",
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
    def test_package_sources_do_not_import_network_clients(self) -> None:
        offenders = []
        for path in ROOT.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            used = _imported_roots(tree) & FORBIDDEN_MODULES
            if used:
                offenders.append("%s -> %s" % (path.name, sorted(used)))
        self.assertEqual(offenders, [])

    def test_config_rejects_live_mode(self) -> None:
        with self.assertRaises(ValueError):
            VelocityConfig(paper_only=False)
        config = VelocityConfig()
        self.assertTrue(config.paper_only)

    def test_engine_loop_is_a_stub(self) -> None:
        engine = VelocityEngine()
        with self.assertRaises(NotImplementedError):
            engine.step(None)
        with self.assertRaises(NotImplementedError):
            engine.run()

    def test_feeds_are_stubs(self) -> None:
        now = datetime(2026, 12, 5, tzinfo=timezone.utc)
        with self.assertRaises(NotImplementedError):
            KalshiMarketFeed().snapshots(now)
        with self.assertRaises(NotImplementedError):
            PolymarketMarketFeed().snapshots(now)
        with self.assertRaises(NotImplementedError):
            SportsFeed().live_events(now)


if __name__ == "__main__":
    unittest.main()
