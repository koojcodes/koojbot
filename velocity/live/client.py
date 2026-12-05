"""Polymarket US retail REST client.

Orders go to ``https://api.polymarket.us`` and are signed with the official
Ed25519 scheme (``timestamp + method + path``). This module does not talk
to the international CLOB and does not import ``py-clob-client``.

The default transport refuses to open a socket. Tests pass their own
transport. A real socket is constructed only when the owner has enabled a
profile and this process is not a test run.
"""

from __future__ import annotations

import base64
import logging
import sys
import uuid
from typing import Callable, Optional, Sequence, Tuple

from velocity.live.keys import Credentials, KeyLoadError, load_keys

log = logging.getLogger("velocity.live")

US_BASE = "https://api.polymarket.us"
Signer = Callable[[str, str], str]
KeyLoader = Callable[[], Credentials]


class LiveNetworkDisabled(Exception):
    """The process refused to open a socket. No order was sent."""


class ExchangeError(Exception):
    """The venue call failed. The message is a status code, not a body."""

    def __init__(self, status: int) -> None:
        super().__init__("polymarket us request failed status %s" % status)
        self.status = status


class SigningError(Exception):
    """The request could not be signed. The secret is not part of the message."""


def ed25519_sign(secret: str, message: str) -> str:
    """Base64 Ed25519 signature of ``message``, using the raw 32-byte seed."""
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError:
        raise SigningError("cryptography is required to sign Polymarket US requests")
    try:
        raw = base64.b64decode(secret)
        key = Ed25519PrivateKey.from_private_bytes(raw[:32])
        signed = key.sign(message.encode("utf-8"))
    except Exception:
        raise SigningError("could not sign the request")
    return base64.b64encode(signed).decode("ascii")


class RefuseNetwork:
    """Default transport. ``send`` never opens a socket."""

    def send(self, method: str, url: str, headers: dict, body: Optional[dict]) -> dict:
        raise LiveNetworkDisabled("live network is off")


class HttpxTransport:
    """Real HTTP. Blocked under pytest even if something constructs it."""

    def send(self, method: str, url: str, headers: dict, body: Optional[dict]) -> dict:
        if "pytest" in sys.modules:
            raise LiveNetworkDisabled("refusing live network under pytest")
        _assert_us_host(url)
        try:
            import httpx
        except ImportError:
            raise LiveNetworkDisabled("httpx is not installed")
        try:
            response = httpx.request(
                method,
                url,
                headers=headers,
                json=body,
                timeout=10.0,
            )
        except Exception:
            raise ExchangeError(0)
        if response.status_code >= 400:
            raise ExchangeError(response.status_code)
        try:
            payload = response.json()
        except Exception:
            raise ExchangeError(response.status_code)
        if not isinstance(payload, dict):
            raise ExchangeError(response.status_code)
        return payload


class PolymarketUSClient:
    """Signed REST calls. Credentials are loaded on the first call, not at init."""

    def __init__(
        self,
        transport: Optional[object] = None,
        signer: Optional[Signer] = None,
        key_loader: Optional[KeyLoader] = None,
        base_url: str = US_BASE,
        clock_ms: Optional[Callable[[], int]] = None,
    ) -> None:
        self.transport = transport if transport is not None else RefuseNetwork()
        self._signer = signer if signer is not None else ed25519_sign
        self._key_loader = key_loader if key_loader is not None else load_keys
        self._base_url = base_url.rstrip("/")
        self._clock_ms = clock_ms
        self._keys: Optional[Credentials] = None

    def __repr__(self) -> str:
        return "PolymarketUSClient(redacted)"

    def place_order(self, body: dict) -> dict:
        return self._request("POST", "/v1/orders", body)

    def list_open_orders(self) -> list:
        payload = self._request("GET", "/v1/orders/open", None)
        orders = payload.get("orders") or []
        if not isinstance(orders, list):
            return []
        return orders

    def cancel_order(self, order_id: str, market_slug: str) -> None:
        path = "/v1/order/%s/cancel" % order_id
        self._request("POST", path, {"marketSlug": market_slug})

    def _request(self, method: str, path: str, body: Optional[dict]) -> dict:
        keys = self._credentials()
        timestamp = str(self._now_ms())
        message = "%s%s%s" % (timestamp, method.upper(), path)
        signature = self._signer(keys.secret, message)
        headers = {
            "X-PM-Access-Key": keys.key_id,
            "X-PM-Timestamp": timestamp,
            "X-PM-Signature": signature,
            "Content-Type": "application/json",
        }
        if method.upper() == "POST":
            headers["Idempotency-Key"] = str(uuid.uuid4())
        url = self._base_url + path
        _assert_us_host(url)
        log.info("polymarket us %s %s", method.upper(), path)
        send = getattr(self.transport, "send")
        return send(method.upper(), url, headers, body)

    def _credentials(self) -> Credentials:
        if self._keys is None:
            self._keys = self._key_loader()
        return self._keys

    def _now_ms(self) -> int:
        if self._clock_ms is not None:
            return int(self._clock_ms())
        import time

        return int(time.time() * 1000)


def build_client(
    allow_network: bool = False,
    transport: Optional[object] = None,
    signer: Optional[Signer] = None,
    key_loader: Optional[KeyLoader] = None,
) -> PolymarketUSClient:
    """Return a client. The default, and every test run, cannot open a socket."""
    if transport is not None:
        chosen = transport
    elif allow_network and "pytest" not in sys.modules:
        chosen = HttpxTransport()
    else:
        chosen = RefuseNetwork()
    return PolymarketUSClient(transport=chosen, signer=signer, key_loader=key_loader)


def order_refs(rows: Sequence[object]) -> Tuple[Tuple[str, str], ...]:
    """``(order id, market slug)`` pairs from a list-open payload."""
    refs = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        order_id = str(row.get("id") or "")
        slug = str(row.get("marketSlug") or row.get("market_slug") or "")
        if order_id:
            refs.append((order_id, slug))
    return tuple(refs)


def _assert_us_host(url: str) -> None:
    parts = url.split("/")
    host = parts[2] if len(parts) > 2 else ""
    if host != "api.polymarket.us":
        raise LiveNetworkDisabled("refusing non-US Polymarket host")
