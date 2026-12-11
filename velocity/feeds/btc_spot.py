"""Public BTC spot reference. No API keys and no order endpoints.

Coinbase, Kraken, Binance, and CF Benchmarks are tried in that order.
The first positive price wins. A failure, a non-200, or a body that does
not parse is skipped. ``fetch_btc_spot`` refuses to open a socket under
pytest; tests pass payloads to the parsers instead.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, List, Optional, Sequence, Tuple

try:
    import httpx

    _HTTPX_AVAILABLE = True
except ImportError:
    httpx = None  # type: ignore
    _HTTPX_AVAILABLE = False

SPOT_TIMEOUT = 4.0

# Public REST endpoints. None of these take an API key.
SPOT_ENDPOINTS: Tuple[Tuple[str, str], ...] = (
    ("coinbase", "https://api.exchange.coinbase.com/products/BTC-USD/ticker"),
    ("kraken", "https://api.kraken.com/0/public/Ticker?pair=XBTUSD"),
    ("binance", "https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT"),
    ("cfbenchmarks", "https://www.cfbenchmarks.com/api/v1/latest_values?id=BRTI"),
)


@dataclass(frozen=True)
class SpotQuote:
    """One public BTC print. ``price`` is dollars per bitcoin."""

    price: float
    source: str


def _num(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, dict):
        return _num(value.get("value") if "value" in value else value.get("amount"))
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    if price <= 0.0:
        return None
    return price


def parse_coinbase(payload: Any) -> Optional[float]:
    """Exchange ticker ``price``, or the v2 spot ``data.amount``."""
    if not isinstance(payload, dict):
        return None
    price = _num(payload.get("price"))
    if price is not None:
        return price
    data = payload.get("data")
    if isinstance(data, dict):
        return _num(data.get("amount") or data.get("price"))
    return None


def parse_kraken(payload: Any) -> Optional[float]:
    """Last trade from ``result.*.c[0]``. The pair key is not assumed."""
    if not isinstance(payload, dict):
        return None
    result = payload.get("result")
    if not isinstance(result, dict):
        return None
    for value in result.values():
        if not isinstance(value, dict):
            continue
        close = value.get("c")
        if isinstance(close, (list, tuple)) and close:
            price = _num(close[0])
            if price is not None:
                return price
    return None


def parse_binance(payload: Any) -> Optional[float]:
    """Ticker ``price`` field."""
    if not isinstance(payload, dict):
        return None
    return _num(payload.get("price"))


def parse_cfbenchmarks(payload: Any) -> Optional[float]:
    """A BRTI latest-value body. Several public shapes are accepted.

    The value is used only as a spot fallback. Settlement still follows
    the market's own ``priceToBeat`` when the gateway has stamped it.
    """
    if not isinstance(payload, dict):
        return None
    direct = _num(payload.get("value") or payload.get("latest"))
    if direct is not None:
        return direct
    for key in ("payload", "data", "latest_values", "values"):
        body = payload.get(key)
        price = _from_cf_body(body)
        if price is not None:
            return price
    return _from_cf_body(payload)


def _from_cf_body(body: Any) -> Optional[float]:
    if isinstance(body, dict):
        for key in ("BRTI", "brti", "value", "latest"):
            if key in body:
                price = _num(body.get(key))
                if price is not None:
                    return price
        for value in body.values():
            price = _num(value)
            if price is not None:
                return price
    if isinstance(body, list):
        for item in body:
            if not isinstance(item, dict):
                continue
            label = str(item.get("id") or item.get("index") or item.get("symbol") or "")
            if label and label.upper() not in ("BRTI", "BTC", "XBT"):
                continue
            price = _num(item.get("value") or item.get("price") or item.get("latest"))
            if price is not None:
                return price
    return None


_PARSERS = {
    "coinbase": parse_coinbase,
    "kraken": parse_kraken,
    "binance": parse_binance,
    "cfbenchmarks": parse_cfbenchmarks,
}


def spot_from_payloads(sources: Sequence[Tuple[str, Any]]) -> Optional[SpotQuote]:
    """First positive parse wins. ``None`` payloads and parser misses are skipped."""
    for name, payload in sources:
        parser: Optional[Callable[[Any], Optional[float]]] = _PARSERS.get(name)
        if parser is None or payload is None:
            continue
        try:
            price = parser(payload)
        except Exception:
            continue
        if price is not None and price > 0.0:
            return SpotQuote(price=price, source=name)
    return None


def _get_payload(url: str) -> Any:
    if not _HTTPX_AVAILABLE:
        return None
    try:
        response = httpx.get(url, timeout=SPOT_TIMEOUT)
    except Exception:
        return None
    if response.status_code != 200:
        return None
    try:
        return response.json()
    except ValueError:
        return None


def fetch_btc_spot() -> Optional[SpotQuote]:
    """One public spot print. No credentials. Does not run under pytest."""
    import sys

    if "pytest" in sys.modules:
        return None
    sources: List[Tuple[str, Any]] = []
    for name, url in SPOT_ENDPOINTS:
        sources.append((name, _get_payload(url)))
    return spot_from_payloads(sources)
