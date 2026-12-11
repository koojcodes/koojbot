"""Cross-venue lag, read only.

Kalshi and any other reference book are compared to a Polymarket US mid.
Nothing in this module places an order, imports an exchange client, or
returns a size that a broker should send.
"""

from __future__ import annotations

import re
from typing import Optional, Sequence

from velocity.models import MarketCandidate
from velocity.paper_broker.impact import quote_mid

_WORD = re.compile(r"[a-z0-9]+")
_STOP = {
    "the",
    "and",
    "vs",
    "at",
    "to",
    "win",
    "wins",
    "will",
    "game",
    "over",
    "under",
    "moneyline",
    "winner",
}


def title_tokens(text: str) -> set:
    found = set()
    for token in _WORD.findall((text or "").lower()):
        if len(token) < 3 or token in _STOP:
            continue
        found.add(token)
    return found


def titles_match(left: str, right: str) -> bool:
    """True when two titles name the same game."""
    a = title_tokens(left)
    b = title_tokens(right)
    if not a or not b:
        return False
    if a == b:
        return True
    shared = a & b
    return len(shared) >= 2 or (len(shared) == 1 and (len(a) == 1 or len(b) == 1))


def lag_side(us_mid: float, reference_mid: float, threshold: float) -> Optional[str]:
    """``buy`` when US is cheap versus the reference, ``sell`` when it is rich."""
    if threshold <= 0.0:
        raise ValueError("threshold must be positive")
    if us_mid <= 0.0 or reference_mid <= 0.0:
        return None
    gap = reference_mid - us_mid
    if gap + 1e-12 >= threshold:
        return "buy"
    if -gap + 1e-12 >= threshold:
        return "sell"
    return None


def markout(side: str, entry_mid: float, later_mid: float) -> float:
    """Price points gained after a hypothetical maker entry. Positive is favorable."""
    if entry_mid <= 0.0 or later_mid <= 0.0:
        return 0.0
    move = later_mid - entry_mid
    if side == "sell":
        return -move
    return move


def best_reference(
    us: MarketCandidate,
    others: Sequence[MarketCandidate],
) -> Optional[MarketCandidate]:
    """Prefer a Kalshi book that names the same game. Never a US book."""
    matches = [
        item
        for item in others
        if item.venue != "polymarket_us"
        and item.market_id != us.market_id
        and titles_match(us.title, item.title)
        and quote_mid(item.book) > 0.0
    ]
    if not matches:
        return None
    for item in matches:
        if item.venue.strip().lower() == "kalshi":
            return item
    return matches[0]
