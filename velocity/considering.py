"""Read-only view of markets a profile looked at and did not take.

The bars are the same gates the engine uses. Thresholds come from the
profile object already loaded for that wallet, so a ``thresholds.json``
overlay shows up here without a second copy of the numbers. Nothing in
this module places a trade or writes state.
"""

from __future__ import annotations

import math
import re
from typing import Dict, List, Optional, Sequence

from velocity.config import ScannerConfig
from velocity.models import LiveEvent, MarketCandidate
from velocity.scanner.rank import RankedMarket
from velocity.signals.fade import detect_overreaction

CONSIDERING_LIMIT = 5

_SPORTS = {
    "nba": "NBA",
    "nfl": "NFL",
    "nhl": "NHL",
    "mlb": "MLB",
    "ncaaf": "NCAAF",
    "ncaab": "NCAAB",
    "ncaamb": "NCAAB",
}

_TICKER_SPORTS = (
    ("KXNCAAMBGAME", "NCAAB"),
    ("KXNCAAFGAME", "NCAAF"),
    ("KXNCAABGAME", "NCAAB"),
    ("KXNBAGAME", "NBA"),
    ("KXNFLGAME", "NFL"),
    ("KXNHLGAME", "NHL"),
    ("KXMLBGAME", "MLB"),
)

_WORD = re.compile(r"[a-z0-9]+")

_REASONS = {
    "min_depth": "below min depth",
    "min_volume": "below min volume",
    "min_velocity": "move too small",
    "quote_age": "quote is stale",
    "time_to_event": "too far from the event",
    "min_edge": "no edge",
    "min_score": "below min score",
    "top_name": "not the top name",
    "fade_move": "move inside the fade band",
    "quote": "no quote",
    "daily_halt": "halted for the day",
    "window_budget": "window budget used",
    "max_open": "max open",
    "commit": "waiting for the commit window",
    "trigger": "no fresh trigger",
}


def derive_sport(
    title: str,
    category: str = "",
    market_id: str = "",
    events: Optional[Sequence[LiveEvent]] = None,
) -> str:
    """NBA, NHL, NFL, and the other feed sports, or ``other``."""
    cat = (category or "").strip().lower()
    if cat in _SPORTS:
        return _SPORTS[cat]
    upper = "%s %s" % (market_id or "", title or "")
    upper = upper.upper()
    for needle, label in _TICKER_SPORTS:
        if needle in upper:
            return label
    words = set(_WORD.findall((title or "").lower()))
    for key, label in _SPORTS.items():
        if key in words:
            return label
    if events:
        text = (title or "").lower()
        for event in events:
            if _event_matches(text, event):
                sport = (event.sport or "").strip().lower()
                if sport in _SPORTS:
                    return _SPORTS[sport]
                if sport:
                    return sport.upper()
    return "other"


def considering_rows(
    engine: object,
    shortlist: Sequence[RankedMarket],
    now_ts: float,
    events: Sequence[LiveEvent],
    opened_ids: Sequence[str],
) -> List[dict]:
    """Up to five scan names this profile did not take, with every bar."""
    spec = getattr(engine, "profile", None)
    if spec is None:
        return []
    scanner = engine.config.scanner
    state = engine._state
    held = set(opened_ids)
    rows: List[dict] = []
    for rank, item in enumerate(shortlist, start=1):
        market_id = item.candidate.market_id
        if market_id in held:
            continue
        rows.append(_row(engine, spec, scanner, item, rank, now_ts, events, state))
        if len(rows) >= CONSIDERING_LIMIT:
            break
    return rows


def _row(engine, spec, scanner, item, rank, now_ts, events, state) -> dict:
    candidate = item.candidate
    checks = _checks(engine, spec, scanner, item, rank, now_ts, events, state)
    side = _planned_side(engine, spec, candidate, now_ts)
    return {
        "market_id": candidate.market_id,
        "venue": candidate.venue,
        "title": candidate.title,
        "sport": derive_sport(candidate.title, candidate.category, candidate.market_id, events),
        "side": side,
        "blocked_reason": _blocked_reason(spec, checks),
        "checks": checks,
    }


def _checks(engine, spec, scanner, item, rank, now_ts, events, state) -> List[dict]:
    candidate = item.candidate
    checks: List[dict] = []
    depth = candidate.bid_depth_dollars + candidate.ask_depth_dollars
    depth_ok = (
        _finite(candidate.bid_depth_dollars)
        and candidate.bid_depth_dollars >= 0.0
        and _finite(candidate.ask_depth_dollars)
        and candidate.ask_depth_dollars >= 0.0
        and depth + 1e-9 >= scanner.min_book_depth_dollars
    )
    checks.append(
        _bar(
            "min_depth",
            "Min depth",
            scanner.min_book_depth_dollars,
            depth,
            depth_ok,
            ">=",
        )
    )
    volume_ok = _finite(candidate.volume_dollars) and (
        candidate.volume_dollars + 1e-9 >= scanner.min_volume_dollars
    )
    checks.append(
        _bar(
            "min_volume",
            "Min volume",
            scanner.min_volume_dollars,
            candidate.volume_dollars,
            volume_ok,
            ">=",
        )
    )
    velocity = candidate.price_velocity
    velocity_ok = _finite(velocity) and abs(velocity) + 1e-12 >= scanner.min_abs_velocity
    checks.append(
        _bar(
            "min_velocity",
            "Momentum",
            scanner.min_abs_velocity,
            abs(velocity) if _finite(velocity) else None,
            velocity_ok,
            ">=",
        )
    )
    age = candidate.last_update_age_seconds
    age_ok = _finite(age) and age <= scanner.stale_after_seconds
    checks.append(
        _bar(
            "quote_age",
            "Quote age",
            scanner.stale_after_seconds,
            age if _finite(age) else None,
            age_ok,
            "<=",
        )
    )
    checks.append(_time_bar(candidate, scanner))
    edge = candidate.expected_return
    edge_ok = _finite(edge) and edge > 0.0
    checks.append(
        _bar("min_edge", "Min edge", 0.0, edge if _finite(edge) else None, edge_ok, ">")
    )
    floor = spec.sniper_score if spec.sniper else spec.min_score
    score = item.sweet_spot
    score_ok = _finite(score) and score + 1e-12 >= floor
    checks.append(
        _bar(
            "min_score",
            "Min score",
            floor,
            score if _finite(score) else None,
            score_ok,
            ">=",
        )
    )
    if spec.top_only and not spec.fade:
        checks.append(
            _bar("top_name", "Top name", 1, rank, rank == 1, "==")
        )
    if spec.sniper:
        sharp_ok = _finite(velocity) and abs(velocity) >= spec.sharp_velocity
        checks.append(
            _bar(
                "sharp_velocity",
                "Sharp velocity",
                spec.sharp_velocity,
                abs(velocity) if _finite(velocity) else None,
                sharp_ok,
                ">=",
            )
        )
        fresh_ok = _title_has_fresh_name(candidate.title, engine)
        fresh_age = _fresh_age(engine, candidate, events, now_ts, spec.fresh_event_seconds)
        label = None
        if fresh_ok and fresh_age is None:
            label = "matched"
        checks.append(
            _bar(
                "fresh_event",
                "Fresh live event",
                spec.fresh_event_seconds,
                fresh_age,
                fresh_ok,
                "<=",
                label,
            )
        )
    if spec.fade:
        move, fade_ok = _fade_status(engine, spec, candidate, now_ts)
        checks.append(
            _bar("fade_move", "Fade move", spec.fade_move, move, fade_ok, ">=")
        )
    if spec.defer_for_best and state is not None:
        immediate_ok = _finite(score) and score + 1e-12 >= spec.immediate_score
        checks.append(
            _bar(
                "immediate_score",
                "Immediate score",
                spec.immediate_score,
                score if _finite(score) else None,
                immediate_ok,
                ">=",
            )
        )
        remaining = (state.budget_window_start + spec.budget_seconds) - now_ts
        checks.append(
            _bar(
                "commit_window",
                "Seconds left",
                spec.commit_tail_seconds,
                remaining if remaining > 0.0 else 0.0,
                remaining <= spec.commit_tail_seconds,
                "<=",
            )
        )
    side = _planned_side(engine, spec, candidate, now_ts)
    quote = _quote_price(candidate, side)
    checks.append(
        _bar(
            "quote",
            "Bid" if side == "short" else "Ask",
            0.0,
            quote,
            quote is not None and quote > 0.0,
            ">",
        )
    )
    halted = bool(engine._sizer.halted) if engine._sizer is not None else bool(
        state.halted if state is not None else False
    )
    entries = state.entries_this_window if state is not None else 0
    open_count = len(engine._open_trades)
    checks.append(_bar("daily_halt", "Daily halt", 0, 1 if halted else 0, not halted, "=="))
    checks.append(
        _bar(
            "window_budget",
            "Window budget",
            spec.max_entries,
            entries,
            entries < spec.max_entries,
            "<",
        )
    )
    checks.append(
        _bar(
            "max_open",
            "Max open",
            spec.max_open,
            open_count,
            open_count < spec.max_open,
            "<",
        )
    )
    return checks


def _blocked_reason(spec, checks: Sequence[dict]) -> str:
    by_id: Dict[str, dict] = {item["id"]: item for item in checks}

    def failed(check_id: str) -> bool:
        row = by_id.get(check_id)
        return row is not None and not row["passed"]

    for check_id in (
        "min_depth",
        "min_volume",
        "min_velocity",
        "quote_age",
        "time_to_event",
        "min_edge",
        "min_score",
        "top_name",
    ):
        if failed(check_id):
            return _REASONS[check_id]
    if spec.sniper and failed("sharp_velocity") and failed("fresh_event"):
        return _REASONS["trigger"]
    if failed("fade_move"):
        return _REASONS["fade_move"]
    if spec.defer_for_best and failed("immediate_score") and failed("commit_window"):
        return _REASONS["commit"]
    if failed("quote"):
        return _REASONS["quote"]
    for check_id in ("daily_halt", "window_budget", "max_open"):
        if failed(check_id):
            return _REASONS[check_id]
    return "not selected this cycle"


def _time_bar(candidate: MarketCandidate, scanner: ScannerConfig) -> dict:
    horizon = candidate.seconds_to_resolution
    limit = scanner.max_seconds_to_resolution
    if horizon is None:
        return _bar(
            "time_to_event",
            "Time to event",
            limit,
            None,
            bool(candidate.is_live),
            "<=",
            "live" if candidate.is_live else "unknown",
        )
    ok = _finite(horizon) and horizon <= limit
    return _bar(
        "time_to_event",
        "Time to event",
        limit,
        horizon if _finite(horizon) else None,
        ok,
        "<=",
    )


def _fade_status(engine, spec, candidate: MarketCandidate, now_ts: float):
    """Measured move, and whether ``detect_overreaction`` would take it.

    Pass/fail follows the detector. The value is still the measured move
    when the move sits inside the band, so the dashboard can show it.
    """
    tape = engine._tapes.get(candidate.market_id, [])
    price = _tape_price(candidate)
    setup = detect_overreaction(
        tape,
        now_ts,
        spec.fade_lookback_seconds,
        spec.fade_move,
        candidate.price_velocity,
        price,
    )
    if setup is not None:
        return abs(setup.move), True
    window = [
        point for point in tape if now_ts - spec.fade_lookback_seconds <= point.ts <= now_ts
    ]
    if len(window) >= 2:
        ordered = sorted(window, key=lambda point: point.ts)
        if ordered[-1].ts > ordered[0].ts:
            return abs(ordered[-1].price - ordered[0].price), False
    if _finite(candidate.price_velocity):
        return abs(candidate.price_velocity * (spec.fade_lookback_seconds / 60.0)), False
    return None, False


def _planned_side(engine, spec, candidate: MarketCandidate, now_ts: float) -> Optional[str]:
    if not spec.fade:
        return "long"
    tape = engine._tapes.get(candidate.market_id, [])
    price = _tape_price(candidate)
    setup = detect_overreaction(
        tape,
        now_ts,
        spec.fade_lookback_seconds,
        spec.fade_move,
        candidate.price_velocity,
        price,
    )
    if setup is not None:
        return setup.side
    signed = candidate.price_velocity * (spec.fade_lookback_seconds / 60.0)
    if signed > 0.0:
        return "short"
    if signed < 0.0:
        return "long"
    return None


def _quote_price(candidate: MarketCandidate, side: Optional[str]) -> Optional[float]:
    if side == "short":
        price = candidate.book.best_bid
    else:
        price = candidate.book.best_ask
    if price is None or not _finite(price) or price <= 0.0:
        return None
    return float(price)


def _tape_price(candidate: MarketCandidate) -> Optional[float]:
    book = candidate.book
    if book.best_bid is not None and book.best_bid > 0.0:
        return book.best_bid
    if book.best_ask is not None and book.best_ask > 0.0:
        return book.best_ask
    return None


def _title_has_fresh_name(title: str, engine) -> bool:
    text = (title or "").lower()
    return any(name in text for name in getattr(engine, "_fresh_names", []) or [])


def _fresh_age(engine, candidate, events, now_ts, horizon) -> Optional[float]:
    text = (candidate.title or "").lower()
    best: Optional[float] = None
    for event in events:
        if not event.is_live or not _event_matches(text, event):
            continue
        info = engine._event_state.get(event.event_id) or {}
        stamps = []
        changed = info.get("changed_at")
        if changed is not None:
            stamps.append(float(changed))
        if event.start_time is not None:
            stamps.append(float(event.start_time))
        for stamp in stamps:
            age = now_ts - stamp
            if 0.0 <= age <= horizon and (best is None or age < best):
                best = age
    return best


def _event_matches(text: str, event: LiveEvent) -> bool:
    for part in (event.home, event.away):
        for token in (part or "").replace("-", " ").split():
            word = token.strip(".,").lower()
            if len(word) >= 4 and word in text:
                return True
    return False


def _bar(check_id, label, threshold, value, passed, compare, value_label=None) -> dict:
    return {
        "id": check_id,
        "label": label,
        "threshold": _num(threshold) if _num(threshold) is not None else 0.0,
        "value": _num(value),
        "passed": bool(passed),
        "compare": compare,
        "value_label": value_label,
    }


def _num(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _finite(value) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False
