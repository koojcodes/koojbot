"""Upload the paper scoreboard after a bracket cycle.

Opt-in. With no ``BLOB_READ_WRITE_TOKEN`` this module returns without
touching the network. The upload runs after the wallets have already
decided, on a short timeout, and every failure is logged and dropped.
The payload is the scoreboard only: no tokens, no environment values.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlencode

from velocity.considering import considering_rows, derive_sport
from velocity.engine.loop import Observation
from velocity.scanner.rank import rank_markets
from velocity.scoreboard import STARTING_BANKROLL, score_state

LOGGER = logging.getLogger("velocity.publish")

BLOB_PATH = "bracket/scoreboard.json"
BLOB_API = "https://vercel.com/api/blob/"
API_VERSION = "13"
UPLOAD_TIMEOUT = 4.0
RECENT_LIMIT = 10

_UPLOAD_LOCK = threading.Lock()

try:
    import httpx
except ImportError:  # pragma: no cover - httpx is installed for the feeds
    httpx = None  # type: ignore


def publish_cycle(engines, observation=None, results=None) -> None:
    """Build the scoreboard and upload it. Never raises.

    A missing token is a no-op. The HTTP call runs on a background thread
    so a slow blob host cannot hold the next scan. The thread is not a
    daemon: process exit waits for the four-second timeout instead of
    dropping the last upload.
    """
    token = _token()
    if not token:
        return
    try:
        payload = build_scoreboard(engines, observation, results)
        body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except Exception as exc:
        _log_failure(exc, token)
        return
    if token in body.decode("utf-8"):
        _log_failure(RuntimeError("refusing to publish a payload that contains the blob token"), "")
        return
    try:
        _upload_in_background(body, token)
    except Exception as exc:
        _log_failure(exc, token)


def build_scoreboard(engines, observation=None, results=None) -> dict:
    """Scoreboard dict for the wallets that just finished a cycle."""
    if observation is None:
        observation = Observation()
    now = _cycle_time(results)
    now_ts = now.timestamp()
    events = list(observation.events)
    by_id = {item.market_id: item for item in observation.candidates}
    shortlist = _shortlist(engines, observation, results)
    notes = _notes(engines, results)
    stamp = now.isoformat()
    profiles = []
    for engine in engines:
        if engine._state is None:
            engine._init_state()
        name = engine.profile.name if engine.profile is not None else "velocity"
        held = set(engine._open_trades)
        profiles.append(
            _profile_payload(
                engine,
                name,
                by_id,
                events,
                shortlist,
                now_ts,
                held,
                notes.get(name, ""),
                stamp,
            )
        )
    profiles.sort(key=lambda row: (-row["bankroll"], row["profile"]))
    return {
        "updated_at": stamp,
        "starting_bankroll": STARTING_BANKROLL,
        "profiles": profiles,
    }


def upload_scoreboard(body: bytes, token: str) -> None:
    """PUT ``bracket/scoreboard.json``. Raises on failure; callers swallow it."""
    if httpx is None:
        raise RuntimeError("httpx is not installed")
    access = _access()
    headers = {
        "authorization": "Bearer %s" % token,
        "x-api-version": API_VERSION,
        "x-content-type": "application/json",
        "x-add-random-suffix": "0",
        "x-allow-overwrite": "1",
        "x-vercel-blob-access": access,
        "x-cache-control-max-age": "60",
    }
    store_id = _store_id(token)
    if store_id:
        headers["x-vercel-blob-store-id"] = store_id
    url = "%s?%s" % (BLOB_API, urlencode({"pathname": BLOB_PATH}))
    with httpx.Client(timeout=UPLOAD_TIMEOUT) as client:
        response = client.put(url, content=body, headers=headers)
    if response.status_code >= 400:
        raise RuntimeError("blob upload status %s" % response.status_code)


def _profile_payload(engine, name, by_id, events, shortlist, now_ts, held, note, stamp) -> dict:
    state = engine._state
    row = score_state(name, state)
    return {
        "profile": row.profile,
        "bankroll": row.bankroll,
        "pnl": row.pnl,
        "pnl_pct": row.pnl_pct,
        "trades": row.trades,
        "wins": row.wins,
        "losses": row.losses,
        "win_rate": row.win_rate,
        "expectancy": row.expectancy,
        "max_drawdown": row.max_drawdown,
        "max_drawdown_pct": row.max_drawdown_pct,
        "halted": row.halted,
        "total_fees": row.total_fees,
        "total_slippage": row.total_slippage,
        "updated_at": stamp,
        "note": note,
        "open_positions": _open_positions(engine, by_id, events),
        "recent_trades": _recent_trades(state, by_id, events),
        "considering": considering_rows(engine, shortlist, now_ts, events, held),
    }


def _open_positions(engine, by_id, events) -> list:
    rows = []
    for market_id, trade in engine._open_trades.items():
        candidate = by_id.get(market_id)
        category = candidate.category if candidate is not None else ""
        rows.append(
            {
                "market_id": market_id,
                "venue": trade.venue,
                "title": trade.title,
                "sport": derive_sport(trade.title, category, market_id, events),
                "side": trade.side,
                "entry_price": trade.entry_price,
                "cost": trade.cost,
                "mark": _mark(trade, candidate),
                "mid_at_entry": trade.mid_at_entry,
                "fill_entry_price": trade.fill_entry_price,
                "entry_slippage_cost": trade.entry_slippage_cost,
                "entry_fee": trade.entry_fee,
                "depth_source": trade.entry_depth_source,
            }
        )
    return rows


def _recent_trades(state, by_id, events) -> list:
    if state is None or not state.trade_history:
        return []
    tail = list(state.trade_history[-RECENT_LIMIT:])
    tail.reverse()
    rows = []
    for trade in tail:
        candidate = by_id.get(trade.market_id)
        category = candidate.category if candidate is not None else ""
        rows.append(
            {
                "market_id": trade.market_id,
                "venue": trade.venue,
                "title": trade.title,
                "sport": derive_sport(trade.title, category, trade.market_id, events),
                "side": trade.side,
                "entry_price": trade.entry_price,
                "exit_price": trade.exit_price,
                "cost": trade.cost,
                "gross_pnl": trade.gross_pnl,
                "fees": trade.fees,
                "net_pnl": trade.net_pnl,
                "mid_at_entry": trade.mid_at_entry,
                "fill_entry_price": trade.fill_entry_price,
                "entry_slippage_cost": trade.entry_slippage_cost,
                "mid_at_exit": trade.mid_at_exit,
                "fill_exit_price": trade.fill_exit_price,
                "exit_slippage_cost": trade.exit_slippage_cost,
                "entry_fee": trade.entry_fee,
                "exit_fee": trade.exit_fee,
                "depth_source": trade.depth_source,
                "exit_reason": trade.exit_reason,
                "exit_ts": trade.exit_ts,
            }
        )
    return rows


def _mark(trade, candidate) -> Optional[float]:
    if trade.price_history:
        price = trade.price_history[-1].price
        if price is not None and price > 0.0:
            return float(price)
    if candidate is None:
        return None
    if trade.side == "short":
        price = candidate.book.best_ask
    else:
        price = candidate.book.best_bid
    if price is None or price <= 0.0:
        return None
    return float(price)


def _shortlist(engines, observation, results):
    if results:
        return list(results[0].ranked)
    if not engines:
        return []
    return list(rank_markets(list(observation.candidates), engines[0].config.scanner).selected)


def _notes(engines, results) -> dict:
    notes = {}
    if not results:
        return notes
    for engine, result in zip(engines, results):
        name = engine.profile.name if engine.profile is not None else "velocity"
        notes[name] = result.note or ""
    return notes


def _cycle_time(results) -> datetime:
    if results:
        stamp = results[0].timestamp
        if stamp is not None:
            return stamp
    return datetime.now(timezone.utc)


def _token() -> str:
    raw = os.environ.get("BLOB_READ_WRITE_TOKEN", "")
    if not raw:
        return ""
    return raw.strip()


def _access() -> str:
    raw = os.environ.get("BLOB_ACCESS", "private")
    if not raw:
        return "private"
    value = raw.strip().lower()
    if value in ("public", "private"):
        return value
    return "private"


def _store_id(token: str) -> str:
    parts = token.split("_")
    if len(parts) < 4:
        return ""
    return parts[3]


def _upload_in_background(body: bytes, token: str) -> None:
    if not _UPLOAD_LOCK.acquire(blocking=False):
        LOGGER.warning("scoreboard upload still running; skipped this cycle")
        return

    def _run() -> None:
        try:
            upload_scoreboard(body, token)
        except Exception as exc:
            _log_failure(exc, token)
        finally:
            _UPLOAD_LOCK.release()

    thread = threading.Thread(target=_run, name="velocity-scoreboard", daemon=False)
    try:
        thread.start()
    except Exception:
        _UPLOAD_LOCK.release()
        raise


def _log_failure(exc: BaseException, token: str) -> None:
    text = str(exc)
    if token and token in text:
        text = text.replace(token, "[redacted]")
    LOGGER.warning("scoreboard publish failed: %s", text[:300])
