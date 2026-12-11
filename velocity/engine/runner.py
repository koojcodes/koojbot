"""Run several paper profiles on one shared scan.

Each profile keeps its own wallet, state directory, and trade log. The
books are fetched once per cycle and handed to every profile.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Sequence

from velocity.engine.loop import CycleResult, VelocityEngine
from velocity.profiles import (
    PROFILE_NAMES,
    load_profile,
    migrate_legacy_state,
    velocity_config_for,
)


def build_profile_engines(
    root: Path,
    names: Optional[Sequence[str]] = None,
    allow_live: bool = False,
    bankroll: Optional[float] = None,
) -> List[VelocityEngine]:
    """One engine per profile, each writing to ``root/<profile>/``.

    A legacy ``root/paper_state.json`` is copied into ``every15`` the first
    time, and left in place. ``allow_live`` is set only by ``run --live``,
    and only on profiles whose mode file says live. The default leaves
    every engine on the paper broker and does not read ``live_mode.json``.
    """
    migrate_legacy_state(root)
    chosen = tuple(names) if names is not None else PROFILE_NAMES
    live_names = set()
    if allow_live:
        from velocity.live.mode import is_live

        live_names = {name for name in chosen if is_live(root, name)}
    engines: List[VelocityEngine] = []
    for name in chosen:
        spec = load_profile(root, name)
        engines.append(
            VelocityEngine(
                config=velocity_config_for(spec, bankroll=bankroll),
                state_dir=root / spec.name,
                profile=spec,
                allow_live=spec.name in live_names,
            )
        )
    return engines


async def run_cycle(
    engines: Sequence[VelocityEngine],
    now: Optional[datetime] = None,
) -> List[CycleResult]:
    """Fetch once on the first engine, then let every profile decide."""
    if not engines:
        return []
    if now is None:
        now = datetime.now(timezone.utc)
    primary = engines[0]
    primary._init_state()
    errors: List[str] = []
    if primary._polymarket_feed is None and primary._kalshi_feed is None:
        errors.extend(await primary._init_feeds())
    observation = await primary.gather(now, errors)
    results: List[CycleResult] = []
    for engine in engines:
        results.append(await engine.step(now, observation=observation))
    _publish_cycle(engines, observation, results)
    return results


def _publish_cycle(engines, observation, results) -> None:
    """Upload the scoreboard after the wallets have already decided.

    A blob failure, a missing token, or an import error stops here. It does
    not change the cycle that just ran.
    """
    try:
        from velocity.publish import publish_cycle

        publish_cycle(engines, observation, results)
    except Exception as exc:
        import logging

        logging.getLogger("velocity.publish").warning(
            "scoreboard publish failed (%s)", type(exc).__name__
        )


def format_cycle(engines: Sequence[VelocityEngine], results: Sequence[CycleResult]) -> str:
    """One shared scan line, then a line per profile."""
    if not results:
        return ""
    lines: List[str] = []
    first = results[0]
    stamp = first.timestamp.strftime("%H:%M:%S")
    lines.append(
        "[%s] shared scan %d candidates, %d qualified"
        % (stamp, first.candidates_found, first.candidates_qualified)
    )
    if first.ranked:
        top = first.ranked[0]
        lines.append(
            "  top: %s (%.2f)" % (top.candidate.title[:64], top.sweet_spot)
        )
    for err in first.errors:
        lines.append("  [ERROR] %s" % err)
    for engine, result in zip(engines, results):
        name = engine.profile.name if engine.profile is not None else "velocity"
        bankroll = engine._sizer.bankroll if engine._sizer is not None else 0.0
        open_count = len(engine._open_trades)
        piece = "%s bankroll=$%.2f open=%d" % (name, bankroll, open_count)
        if result.trade_opened:
            piece += " opened=%s" % result.trade_opened
        if result.trades_closed:
            piece += " closed=%s" % ",".join(result.trades_closed)
        if result.note and not result.trade_opened:
            piece += " (%s)" % result.note
        lines.append("  " + piece)
    return "\n".join(lines)


async def run_profiles(
    engines: Sequence[VelocityEngine],
    poll_interval: float = 30.0,
    max_cycles: Optional[int] = None,
) -> None:
    """Paper loop for every engine. Ctrl+C stops the whole set."""
    if not engines:
        return
    primary = engines[0]
    for engine in engines:
        engine._running = True
        engine._init_state()
    for err in await primary._init_feeds():
        print("[WARN] %s" % err)

    cycle = 0
    try:
        while any(engine._running for engine in engines):
            if max_cycles is not None and cycle >= max_cycles:
                break
            now = datetime.now(timezone.utc)
            results = await run_cycle(engines, now)
            cycle += 1
            print(format_cycle(engines, results))
            print()
            if any(engine._running for engine in engines) and (
                max_cycles is None or cycle < max_cycles
            ):
                await asyncio.sleep(poll_interval)
    finally:
        for engine in engines:
            engine._running = False
            engine._save_state()
        await primary._close_feeds()


def stop_profiles(engines: Sequence[VelocityEngine]) -> None:
    for engine in engines:
        engine.stop()
