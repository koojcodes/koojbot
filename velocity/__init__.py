"""Velocity swing trading on live sports markets.

Paper trading is the default. Real orders stay off until the owner runs
``python -m velocity live enable <profile>``. See docs/LIVE_TRADING.md.
The package does not read secrets unless that switch is turned on, and it
does not import an exchange order SDK.
"""

from __future__ import annotations

__version__ = "0.2.0"

PAPER_ONLY = True
