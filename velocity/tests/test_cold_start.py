"""Cold-start imports must not trip the quotes/engine cycle."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _python(*args: str) -> subprocess.CompletedProcess:
    """Run a fresh interpreter so an earlier import cannot hide the cycle."""
    env = dict(os.environ)
    prior = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(ROOT) if not prior else str(ROOT) + os.pathsep + prior
    return subprocess.run(
        [sys.executable, *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


class ColdStartImportTests(unittest.TestCase):
    def test_arb_scan_help_and_cold_imports(self) -> None:
        help_run = _python("-m", "velocity", "arb-scan", "--help")
        self.assertEqual(help_run.returncode, 0, help_run.stderr)
        self.assertNotIn("ImportError", help_run.stdout)
        self.assertNotIn("ImportError", help_run.stderr)
        self.assertIn("--once", help_run.stdout)

        liquidity_help = _python("-m", "velocity", "liquidity-log", "--help")
        self.assertEqual(liquidity_help.returncode, 0, liquidity_help.stderr)
        self.assertNotIn("ImportError", liquidity_help.stdout)
        self.assertNotIn("ImportError", liquidity_help.stderr)
        self.assertIn("--shadow", liquidity_help.stdout)
        self.assertIn("--once", liquidity_help.stdout)

        for statement in (
            "import velocity.arb",
            "import velocity.feeds.polymarket_us",
            "import velocity.liquidity",
        ):
            completed = _python("-c", statement)
            self.assertEqual(completed.returncode, 0, "%s\n%s" % (statement, completed.stderr))
            self.assertNotIn("ImportError", completed.stdout)
            self.assertNotIn("ImportError", completed.stderr)


if __name__ == "__main__":
    unittest.main()
