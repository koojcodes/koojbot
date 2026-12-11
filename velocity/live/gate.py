"""Paper-history gate for turning one profile live.

Profitability, expectancy, and drawdown are judged on ``net_pnl``. A trade
counts only when it has a ``depth_source`` and ``venue`` is
``polymarket_us``. International Polymarket and Kalshi paper fills, and
older fills from before realistic fees, cannot qualify a profile. Missing
``fees``, ``entry_slippage_cost``, and ``exit_slippage_cost`` are 0 and
are not subtracted a second time when ``net_pnl`` is already present.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from velocity.live.limits import LiveLimits, normalize
from velocity.persistence.store import STATE_FILE

US_VENUE = "polymarket_us"


@dataclass(frozen=True)
class GateResult:
    profile: str
    allowed: bool
    counted: int
    days: int
    net_pnl: float
    expectancy: Optional[float]
    drawdown_pct: float
    reasons: Tuple[str, ...]

    @property
    def message(self) -> str:
        if self.allowed:
            return "%s: eligible" % self.profile
        return "%s: %s" % (self.profile, ", ".join(self.reasons))


def evaluate(root: Path, profile: str, limits: Optional[LiveLimits] = None) -> GateResult:
    """Judge ``<root>/<profile>/paper_state.json`` against the live gate."""
    chosen = normalize(limits if limits is not None else LiveLimits())
    payload = _load_payload(root / profile / STATE_FILE)
    rows = payload.get("trade_history") or []
    if not isinstance(rows, list):
        rows = []
    rows = [row for row in rows if isinstance(row, dict)]
    counted = [row for row in rows if _qualifies(row)]
    ordered = sorted(
        enumerate(counted),
        key=lambda item: (str(item[1].get("exit_ts") or ""), item[0]),
    )
    nets = [_trade_net(row) for _, row in ordered]
    day_set = set()
    for _, row in ordered:
        day = _day(row.get("exit_ts"))
        if day:
            day_set.add(day)
    total = sum(nets)
    expectancy = (total / float(len(nets))) if nets else None
    # Drawdown is measured from the paper wallet's own starting bankroll.
    # The live cap stays $50 and is not the denominator for this percent.
    drawdown = _drawdown(_paper_start(payload, chosen.starting_bankroll), nets)
    reasons = _reasons(
        chosen,
        counted=len(nets),
        days=len(day_set),
        total=total,
        expectancy=expectancy,
        drawdown=drawdown,
    )
    return GateResult(
        profile=profile,
        allowed=not reasons,
        counted=len(nets),
        days=len(day_set),
        net_pnl=total,
        expectancy=expectancy,
        drawdown_pct=drawdown,
        reasons=tuple(reasons),
    )


def _reasons(
    limits: LiveLimits,
    counted: int,
    days: int,
    total: float,
    expectancy: Optional[float],
    drawdown: float,
) -> List[str]:
    reasons = []
    if counted < limits.min_closed_trades:
        reasons.append("%d/%d trades" % (counted, limits.min_closed_trades))
    if days < limits.min_distinct_days:
        reasons.append("%d/%d days" % (days, limits.min_distinct_days))
    if total <= 0.0:
        reasons.append("net pnl $%.2f" % total)
    if expectancy is None:
        reasons.append("expectancy n/a")
    elif expectancy <= 0.0:
        reasons.append("expectancy $%.2f" % expectancy)
    if drawdown >= limits.max_drawdown_pct - 1e-12:
        reasons.append(
            "drawdown %.1f%%>%.1f%%" % (drawdown * 100.0, limits.max_drawdown_pct * 100.0)
        )
    return reasons


def _drawdown(start: float, nets: Sequence[float]) -> float:
    equity = float(start)
    peak = equity
    worst = 0.0
    for net in nets:
        equity += net
        if equity > peak:
            peak = equity
        if peak > 0.0:
            drop = (peak - equity) / peak
            if drop > worst:
                worst = drop
    return worst


def _trade_net(row: dict) -> float:
    """Use ``net_pnl`` when it is present. Otherwise derive it once."""
    if "net_pnl" in row and row.get("net_pnl") is not None:
        return _amount(row, "net_pnl")
    return (
        _amount(row, "gross_pnl")
        - _amount(row, "fees")
        - _amount(row, "entry_slippage_cost")
        - _amount(row, "exit_slippage_cost")
    )


def _amount(row: dict, key: str) -> float:
    if key not in row or row.get(key) is None or row.get(key) == "":
        return 0.0
    try:
        return float(row[key])
    except (TypeError, ValueError):
        return 0.0


def _qualifies(row: dict) -> bool:
    return _has_depth_source(row) and _is_us_venue(row)


def _is_us_venue(row: dict) -> bool:
    value = row.get("venue")
    if not isinstance(value, str):
        return False
    return value.strip().lower() == US_VENUE


def _has_depth_source(row: dict) -> bool:
    if "depth_source" not in row:
        return False
    value = row.get("depth_source")
    if value is None:
        return False
    return str(value).strip() != ""


def _day(value: object) -> Optional[str]:
    if not isinstance(value, str) or len(value) < 10:
        return None
    day = value[:10]
    if len(day) == 10 and day[4] == "-" and day[7] == "-":
        return day
    return None


def _paper_start(payload: dict, fallback: float) -> float:
    """Profile starting bankroll, or ``fallback`` when the file never stored one."""
    raw = payload.get("starting_bankroll")
    if raw is None or raw == "":
        return float(fallback)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(fallback)
    if value <= 0.0:
        return float(fallback)
    return value


def _load_payload(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return data
