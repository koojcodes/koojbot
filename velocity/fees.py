"""Per-venue taker and maker fees for paper fills.

The numbers are the published schedules cited in ``docs/FILLS_AND_FEES.md``.
Paper orders cross the book, so the broker charges the taker schedule.
Maker functions are here so the other schedule is tested, not so a resting
order can be sent. This module does not place orders.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from typing import Optional, Tuple, Union

# Kalshi general taker coefficient. Maker coefficient is a quarter of that.
# Series multiplier M scales both. See the July 7, 2026 fee schedule.
_KALSHI_TAKER_COEF = Decimal("0.07")
_KALSHI_MAKER_COEF = Decimal("0.0175")

# International Polymarket CLOB sports taker rate, read 2026-12-05.
# Makers on that venue pay nothing. Geopolitics is 0; we do not trade it.
POLYMARKET_SPORTS_TAKER_RATE = Decimal("0.05")
_POLY_FEE_QUANTUM = Decimal("0.00001")

# Polymarket US API taker coefficient. Makers pay nothing in this paper
# book (the exchange's maker rebate is not modeled as a credit).
# Through 2026-12-31 the API rebates 70% of the taker fee, so the cash
# charge is 0.02085 * p * (1-p). After that date the full 0.0695 applies.
POLYMARKET_US_TAKER_COEF = Decimal("0.0695")
POLYMARKET_US_REBATE = Decimal("0.70")
POLYMARKET_US_REBATE_THROUGH = date(2026, 12, 31)
POLYMARKET_US_EFFECTIVE_COEF = Decimal("0.02085")

# Live ``fee_multiplier`` on the public series endpoint, read 2026-12-05.
# ``quadratic_with_maker_fees`` means the maker schedule uses the same M.
# KXMLBGAME is 0.5 on the API even though the July 7, 2026 PDF listed 1.
_SERIES_MULTIPLIER = {
    "KXNFLGAME": Decimal("1"),
    "KXNBAGAME": Decimal("1"),
    "KXNHLGAME": Decimal("1"),
    "KXMLBGAME": Decimal("0.5"),
    "KXNCAAFGAME": Decimal("1"),
}


def _decimal(value: float) -> Decimal:
    return Decimal(str(value))


def _ceil_cent(amount: Decimal) -> Decimal:
    """Round a dollar amount up to the next cent. An exact cent stays put."""
    if amount <= 0:
        return Decimal("0")
    return amount.quantize(Decimal("0.01"), rounding=ROUND_CEILING)


def kalshi_series(ticker: Optional[str]) -> str:
    """Series prefix of a market ticker, or ``\"\"`` when there is none."""
    text = (ticker or "").strip().upper()
    if not text:
        return ""
    return text.split("-", 1)[0]


def kalshi_multipliers(ticker: Optional[str] = None) -> Tuple[float, float]:
    """``(taker_multiplier, maker_multiplier)`` for a ticker.

    Sports series we read charge maker fees and use the live series
    multiplier on both sides. Any other series keeps the general taker
    multiplier of 1 and the default maker multiplier of 0.
    """
    series = kalshi_series(ticker)
    if series in _SERIES_MULTIPLIER:
        multiplier = _SERIES_MULTIPLIER[series]
        return float(multiplier), float(multiplier)
    return 1.0, 0.0


def kalshi_taker_fee(
    contracts: float,
    price: float,
    multiplier: float = 1.0,
) -> float:
    """``ceil_cent(M × 0.07 × C × P × (1−P))``.

    ``C`` may be fractional because a paper stake is a dollar budget, not
    a whole-contract order. The ceiling is still the published one.
    """
    return _kalshi_fee(contracts, price, multiplier, _KALSHI_TAKER_COEF)


def kalshi_maker_fee(
    contracts: float,
    price: float,
    multiplier: float = 0.0,
) -> float:
    """``ceil_cent(M × 0.0175 × C × P × (1−P))``. Default ``M`` is 0."""
    return _kalshi_fee(contracts, price, multiplier, _KALSHI_MAKER_COEF)


def _kalshi_fee(
    contracts: float,
    price: float,
    multiplier: float,
    coefficient: Decimal,
) -> float:
    if contracts <= 0.0 or price <= 0.0 or price >= 1.0 or multiplier <= 0.0:
        return 0.0
    raw = (
        _decimal(multiplier)
        * coefficient
        * _decimal(contracts)
        * _decimal(price)
        * (Decimal("1") - _decimal(price))
    )
    return float(_ceil_cent(raw))


def polymarket_taker_fee(
    shares: float,
    price: float,
    fee_rate: float = float(POLYMARKET_SPORTS_TAKER_RATE),
) -> float:
    """``C × feeRate × p × (1−p)``, rounded to 5 decimal places.

    A rounded fee below 0.00001 USDC is 0, matching the published minimum.
    The default rate is the international sports rate.
    """
    if shares <= 0.0 or price <= 0.0 or price >= 1.0 or fee_rate <= 0.0:
        return 0.0
    raw = (
        _decimal(shares)
        * _decimal(fee_rate)
        * _decimal(price)
        * (Decimal("1") - _decimal(price))
    )
    rounded = raw.quantize(_POLY_FEE_QUANTUM, rounding=ROUND_HALF_UP)
    if rounded < _POLY_FEE_QUANTUM:
        return 0.0
    return float(rounded)


def polymarket_maker_fee(
    shares: float,
    price: float,
    fee_rate: float = 0.0,
) -> float:
    """Makers are not charged on the international CLOB. Always 0."""
    return 0.0


def _as_date(when: Optional[Union[date, datetime]]) -> date:
    if when is None:
        return datetime.now(timezone.utc).date()
    if isinstance(when, datetime):
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when.astimezone(timezone.utc).date()
    return when


def polymarket_us_taker_rate(when: Optional[Union[date, datetime]] = None) -> float:
    """API taker coefficient after the 2026 rebate, per share.

    ``0.02085`` on dates through 2026-12-31. ``0.0695`` after that.
    """
    day = _as_date(when)
    if day <= POLYMARKET_US_REBATE_THROUGH:
        return float(POLYMARKET_US_EFFECTIVE_COEF)
    return float(POLYMARKET_US_TAKER_COEF)


def polymarket_us_taker_fee(
    shares: float,
    price: float,
    when: Optional[Union[date, datetime]] = None,
) -> float:
    """``C × Θ × p × (1−p)`` for a Polymarket US API taker fill.

    Θ is ``0.02085`` through 2026-12-31 (the 0.0695 coefficient with the
    70% rebate already applied) and ``0.0695`` after that date. Rounded
    the same way as the international sports fee.
    """
    return polymarket_taker_fee(shares, price, fee_rate=polymarket_us_taker_rate(when))


def polymarket_us_maker_fee(shares: float, price: float) -> float:
    """Resting Polymarket US paper orders pay no maker fee."""
    return 0.0


def taker_fee(
    venue: str,
    shares: float,
    price: float,
    ticker: str = "",
) -> float:
    """Taker fee in dollars for one paper order on ``venue``."""
    name = (venue or "").strip().lower()
    if name == "kalshi":
        multiplier, _maker = kalshi_multipliers(ticker)
        return kalshi_taker_fee(shares, price, multiplier)
    if name == "polymarket":
        return polymarket_taker_fee(shares, price)
    if name == "polymarket_us":
        return polymarket_us_taker_fee(shares, price)
    return 0.0


def maker_fee(
    venue: str,
    shares: float,
    price: float,
    ticker: str = "",
) -> float:
    """Maker fee in dollars. Paper crosses, so the broker does not call this."""
    name = (venue or "").strip().lower()
    if name == "kalshi":
        _taker, multiplier = kalshi_multipliers(ticker)
        return kalshi_maker_fee(shares, price, multiplier)
    if name == "polymarket":
        return polymarket_maker_fee(shares, price)
    if name == "polymarket_us":
        return polymarket_us_maker_fee(shares, price)
    return 0.0
