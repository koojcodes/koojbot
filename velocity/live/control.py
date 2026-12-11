"""Commands behind ``python -m velocity live``.

``enable`` flips one profile after a typed phrase, the paper gate, and a
credential check. It does not send an order. ``kill`` reverts to paper and
cancels resting orders. ``kill --flatten`` also closes filled positions up
to the same dollar caps and reports whatever is still open.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from velocity.live.broker import (
    LiveBroker,
    cancel_orders,
    fresh_state,
    read_state_file,
    tracked_orders,
)
from velocity.live.broker import LIVE_STATE_FILE
from velocity.live.client import build_client, order_refs
from velocity.live.gate import evaluate
from velocity.live.keys import Credentials, KeyLoadError, load_keys
from velocity.live.limits import load_limits
from velocity.live.mode import (
    halt_path,
    halt_present,
    is_live,
    read_mode,
    write_halt,
    write_mode,
)
from velocity.profiles import KNOWN_PROFILE_NAMES, get_profile

log = logging.getLogger("velocity.live")


@dataclass(frozen=True)
class CommandResult:
    ok: bool
    message: str
    exit_code: int


def expected_phrase(profile: str) -> str:
    return "ENABLE LIVE %s" % profile


def enable_live(
    root: Path,
    profile: str,
    phrase: str,
    key_loader: Optional[object] = None,
) -> CommandResult:
    """Turn one profile live. No order is sent."""
    try:
        get_profile(profile)
    except KeyError as exc:
        text = exc.args[0] if exc.args else "unknown profile"
        return CommandResult(False, text, 2)
    if (phrase or "").strip() != expected_phrase(profile):
        return CommandResult(False, "confirmation refused", 2)
    if is_live(root, profile):
        return CommandResult(
            True,
            "%s is already live. No order was sent." % profile,
            0,
        )
    if halt_present(root):
        return CommandResult(
            False,
            "halt file present; remove %s before enable" % halt_path(root),
            2,
        )
    gate = evaluate(root, profile, load_limits(root))
    if not gate.allowed:
        return CommandResult(False, gate.message, 2)
    loader = key_loader if key_loader is not None else load_keys
    try:
        creds = loader()
    except KeyLoadError as exc:
        return CommandResult(False, "keys not available (%s)" % exc, 2)
    if not isinstance(creds, Credentials) or not creds.key_id or not creds.secret:
        return CommandResult(False, "keys not available (incomplete env credentials)", 2)
    write_mode(root, profile, "live", "enable")
    _ensure_bankroll(root, profile)
    log.info("live enable %s", profile)
    return CommandResult(
        True,
        (
            "%s is live on Polymarket US with a $50.00 bankroll. "
            "No order was sent. Real orders start only with "
            "`python -m velocity run --live --profile %s`. "
            "`run --paper` stays paper."
        )
        % (profile, profile),
        0,
    )


def format_status(root: Path, profile: Optional[str] = None) -> str:
    """One screen of modes, gate results, and caps. No credentials."""
    if profile:
        get_profile(profile)
        names: Sequence[str] = (profile,)
    else:
        names = KNOWN_PROFILE_NAMES
    limits = load_limits(root)
    lines = [
        "Venue: polymarket_us",
        "HALT: %s" % ("yes" if halt_present(root) else "no"),
        (
            "Caps: bet $%.2f, profile daily loss $%.2f, total daily loss $%.2f, "
            "exposure $%.2f, bankroll $%.2f, size cap %.0f%%"
        )
        % (
            limits.max_per_bet,
            limits.max_daily_loss_profile,
            limits.max_daily_loss_total,
            limits.max_open_exposure,
            limits.starting_bankroll,
            limits.max_position_pct * 100.0,
        ),
    ]
    for name in names:
        gate = evaluate(root, name, limits)
        gate_text = "eligible" if gate.allowed else gate.message.split(": ", 1)[-1]
        status, data = read_state_file(root / name / LIVE_STATE_FILE)
        if status == "ok" and data is not None:
            cash = "$%.2f" % float(data.get("cash") or 0.0)
        else:
            cash = "n/a"
        lines.append(
            "%s: %s | gate %s | live cash %s" % (name, read_mode(root, name), gate_text, cash)
        )
    return "\n".join(lines)


def kill_live(
    root: Path,
    profile: Optional[str] = None,
    all_profiles: bool = False,
    client: Optional[object] = None,
    pause: Optional[object] = None,
    flatten: bool = False,
    quotes: Optional[object] = None,
    now: Optional[datetime] = None,
) -> CommandResult:
    """Revert to paper and cancel resting real orders.

    With ``flatten``, also close filled positions up to the live caps, then
    say what is still open. Mode is paper either way. ``--all`` writes HALT
    after the closes, so the flatten itself is not blocked by that file.
    """
    if all_profiles:
        names: Tuple[str, ...] = KNOWN_PROFILE_NAMES
    else:
        if not profile:
            return CommandResult(False, "name a profile or pass --all", 2)
        try:
            get_profile(profile)
        except KeyError as exc:
            text = exc.args[0] if exc.args else "unknown profile"
            return CommandResult(False, text, 2)
        names = (profile,)
    when = now if now is not None else datetime.now(timezone.utc)
    exchange = client if client is not None else build_client(allow_network=True)
    tracked = list(tracked_orders(root, names))
    listed, list_error = _try_list(exchange)
    if all_profiles:
        jobs = _union(tracked, order_refs(listed))
    else:
        jobs = _profile_jobs(tracked, order_refs(listed))
    limits = load_limits(root)
    report = cancel_orders(exchange, jobs, retries=limits.cancel_retries, pause=pause)
    flatten_lines: List[str] = []
    flatten_failed = False
    if flatten:
        flatten_lines, flatten_failed = _flatten_names(root, names, exchange, quotes, when)
    for name in names:
        write_mode(root, name, "paper", "kill")
    if all_profiles:
        write_halt(root, "kill")
    lines = ["reverted %s to paper" % ", ".join(names)]
    if report.cancelled:
        lines.append("cancelled: %s" % ", ".join(report.cancelled))
    else:
        lines.append("cancelled: none")
    if report.failed:
        lines.append(
            "could not cancel: %s"
            % ", ".join("%s (%s)" % (order_id, reason) for order_id, reason in report.failed)
        )
    if list_error:
        lines.append(list_error)
    lines.extend(flatten_lines)
    exit_code = 1 if report.failed or list_error or flatten_failed else 0
    return CommandResult(exit_code == 0, "\n".join(lines), exit_code)


def _flatten_names(
    root: Path,
    names: Sequence[str],
    exchange: object,
    quotes: Optional[object],
    when: datetime,
) -> Tuple[List[str], bool]:
    lines: List[str] = []
    failed = False
    any_left = False
    for name in names:
        status, data = read_state_file(root / name / LIVE_STATE_FILE)
        positions = data.get("positions") if status == "ok" and isinstance(data, dict) else None
        if not isinstance(positions, dict) or not positions:
            continue
        broker = LiveBroker(profile=name, root=root, client=exchange)
        market_ids = list(broker.positions)
        for market_id in market_ids:
            position = broker.positions.get(market_id)
            if position is None:
                continue
            before = position.shares
            book = _quote_for(market_id, quotes)
            if book is None:
                lines.append(
                    "still open: %s %s %.4f shares (no book)" % (name, market_id, before)
                )
                any_left = True
                failed = True
                continue
            cap_reason = broker._flatten_qty(position, book)[1]
            result = broker.close_capped(market_id, book, when)
            remaining = broker.positions.get(market_id)
            left = remaining.shares if remaining is not None else 0.0
            closed = before - left
            if closed > 1e-9:
                lines.append(
                    "flattened: %s %s %.4f shares" % (name, market_id, closed)
                )
            if left > 1e-6:
                why = result.reason if not result.accepted else (cap_reason or "partial_fill")
                lines.append(
                    "still open: %s %s %.4f shares (%s)" % (name, market_id, left, why)
                )
                any_left = True
                if why not in ("max_per_bet", "exceeds_position_cap", "max_daily_loss", "max_daily_loss_total"):
                    failed = True
            elif not result.accepted and closed <= 1e-9:
                lines.append(
                    "still open: %s %s %.4f shares (%s)"
                    % (name, market_id, before, result.reason)
                )
                any_left = True
                if result.reason not in (
                    "max_per_bet",
                    "exceeds_position_cap",
                    "max_daily_loss",
                    "max_daily_loss_total",
                ):
                    failed = True
    if not any_left:
        lines.append("still open: none")
    return lines, failed


def _quote_for(market_id: str, quotes: Optional[object]) -> object:
    if quotes is not None:
        return quotes(market_id)  # type: ignore[operator]
    from velocity.feeds.polymarket_us import fetch_bbo

    return fetch_bbo(market_id)


def _ensure_bankroll(root: Path, profile: str) -> None:
    path = root / profile / LIVE_STATE_FILE
    status, _data = read_state_file(path)
    if status != "missing":
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    from velocity.live.limits import LiveLimits

    payload = fresh_state(LiveLimits().starting_bankroll)
    import json
    import os

    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def _try_list(client: object) -> Tuple[list, str]:
    try:
        rows = client.list_open_orders()  # type: ignore[attr-defined]
    except Exception:
        log.info("could not list open orders")
        return [], "could not list open orders"
    if not isinstance(rows, list):
        return [], "could not list open orders"
    return rows, ""


def _union(tracked: Sequence[Tuple[str, str]], listed: Sequence[Tuple[str, str]]) -> Tuple[Tuple[str, str], ...]:
    found = {}
    for order_id, slug in list(tracked) + list(listed):
        if order_id and order_id not in found:
            found[order_id] = slug
    return tuple(found.items())


def _profile_jobs(
    tracked: Sequence[Tuple[str, str]],
    listed: Sequence[Tuple[str, str]],
) -> Tuple[Tuple[str, str], ...]:
    """Cancel this profile's recorded ids, including ones the venue still lists."""
    wanted = {order_id: slug for order_id, slug in tracked}
    for order_id, slug in listed:
        if order_id in wanted and slug:
            wanted[order_id] = slug
    return tuple(wanted.items())
