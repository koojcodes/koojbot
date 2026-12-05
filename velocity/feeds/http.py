"""Small read-only JSON getter with backoff. No order methods."""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

try:
    import httpx
except ImportError:  # pragma: no cover - exercised only without the dep
    httpx = None  # type: ignore


async def get_json(
    client: "httpx.AsyncClient",
    url: str,
    params: Optional[Dict[str, Any]] = None,
    retries: int = 2,
) -> Optional[Any]:
    """GET JSON. Return None on rate limits that persist, or on any error."""
    delay = 0.4
    last_status = None
    for attempt in range(retries + 1):
        try:
            response = await client.get(url, params=params)
        except Exception:
            if attempt >= retries:
                return None
            await asyncio.sleep(delay * (attempt + 1))
            continue
        last_status = response.status_code
        if response.status_code == 429:
            if attempt >= retries:
                return None
            await asyncio.sleep(delay * (attempt + 1))
            continue
        if response.status_code >= 400:
            return None
        try:
            return response.json()
        except ValueError:
            return None
    return None if last_status != 200 else None
