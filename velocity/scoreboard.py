"""Compare the paper profiles on realized results.

P&L, bankroll, and expectancy use ``net_pnl``: cash after fees and after
the fill price (the book walk or the liquidity penalty). Win rate ignores
scratches. Max drawdown is the largest peak-to-trough drop of that net
equity curve. ``total_fees`` and ``total_slippage`` are sums over closed
trades. Slippage is the dollars given up versus the mid, already inside
``net_pnl`` via the fill price, and is not subtracted a second time.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Sequence

from velocity.persistence.store import STATE_FILE, PaperState, load_state
from velocity.profiles import PROFILE_NAMES

STARTING_BANKROLL = 50.0


@dataclass
class ProfileScore:
    profile: str
    bankroll: float
    pnl: float
    pnl_pct: float
    trades: int
    wins: int
    losses: int
    win_rate: Optional[float]
    expectancy: Optional[float]
    max_drawdown: float
    max_drawdown_pct: float
    open_positions: int
    open_markets: List[str]
    halted: bool
    total_fees: float = 0.0
    total_slippage: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def _drawdown(nets: Sequence[float], start: float) -> tuple:
    equity = start
    peak = start
    worst = 0.0
    for net in nets:
        equity += net
        if equity > peak:
            peak = equity
        drop = peak - equity
        if drop > worst:
            worst = drop
    pct = (worst / peak) if peak > 0.0 else 0.0
    return worst, pct


def score_state(name: str, state: Optional[PaperState], start: float = STARTING_BANKROLL) -> ProfileScore:
    """Score one wallet. A missing state is a fresh $50 account.

    A wallet that recorded ``starting_bankroll`` (the ``--bankroll`` run)
    is scored against that figure. Older files leave it at 0 and stay on $50.
    """
    if state is not None and state.starting_bankroll > 0.0:
        start = state.starting_bankroll
    if state is None:
        return ProfileScore(
            profile=name,
            bankroll=start,
            pnl=0.0,
            pnl_pct=0.0,
            trades=0,
            wins=0,
            losses=0,
            win_rate=None,
            expectancy=None,
            max_drawdown=0.0,
            max_drawdown_pct=0.0,
            open_positions=0,
            open_markets=[],
            halted=False,
            total_fees=0.0,
            total_slippage=0.0,
        )
    nets = list(state.net_pnls)
    if not nets and state.trade_history:
        nets = [trade.net_pnl for trade in state.trade_history]
    wins = sum(1 for net in nets if net > 0.0)
    losses = sum(1 for net in nets if net < 0.0)
    decisive = wins + losses
    win_rate = (wins / float(decisive)) if decisive else None
    expectancy = (sum(nets) / float(len(nets))) if nets else None
    drawdown, drawdown_pct = _drawdown(nets, start)
    total_fees = sum(trade.fees for trade in state.trade_history)
    total_slippage = sum(
        trade.entry_slippage_cost + trade.exit_slippage_cost for trade in state.trade_history
    )
    if nets:
        pnl = sum(nets)
        bankroll = start + pnl
    else:
        bankroll = state.bankroll
        pnl = bankroll - start
    pnl_pct = (pnl / start) if start else 0.0
    markets = []
    for pos in state.positions.values():
        label = pos.title or pos.market_id
        if pos.side and pos.side != "long":
            label = "%s %s" % (pos.side, label)
        markets.append(label)
    return ProfileScore(
        profile=name,
        bankroll=bankroll,
        pnl=pnl,
        pnl_pct=pnl_pct,
        trades=len(nets) if nets else state.closed_count,
        wins=wins,
        losses=losses,
        win_rate=win_rate,
        expectancy=expectancy,
        max_drawdown=drawdown,
        max_drawdown_pct=drawdown_pct,
        open_positions=len(state.positions),
        open_markets=markets,
        halted=state.halted,
        total_fees=total_fees,
        total_slippage=total_slippage,
    )


def load_scoreboard(
    root: Path,
    names: Optional[Sequence[str]] = None,
) -> List[ProfileScore]:
    """Read each profile directory and sort by bankroll, high to low."""
    chosen = tuple(names) if names is not None else PROFILE_NAMES
    rows: List[ProfileScore] = []
    for name in chosen:
        path = root / name / STATE_FILE
        state = load_state(root / name) if path.is_file() else None
        rows.append(score_state(name, state))
    rows.sort(key=lambda row: (-row.bankroll, row.profile))
    return rows


def _pct(value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    return "%.1f%%" % (value * 100.0)


def _money(value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    return "%+.2f" % value


def format_scoreboard(rows: Sequence[ProfileScore]) -> str:
    """Plain-text table sorted the way ``rows`` are already sorted."""
    header = (
        "%-12s %10s %10s %8s %7s %7s %10s %9s %8s %8s %8s %5s"
        % (
            "profile",
            "bankroll",
            "pnl$",
            "pnl%",
            "trades",
            "win%",
            "expectancy",
            "maxDD$",
            "maxDD%",
            "fees",
            "slip",
            "open",
        )
    )
    lines = [header]
    for row in rows:
        lines.append(
            "%-12s %10.2f %10s %8s %7d %7s %10s %9.2f %8s %8.2f %8.2f %5d"
            % (
                row.profile,
                row.bankroll,
                _money(row.pnl),
                _pct(row.pnl_pct),
                row.trades,
                _pct(row.win_rate),
                _money(row.expectancy) if row.expectancy is not None else "n/a",
                row.max_drawdown,
                _pct(row.max_drawdown_pct),
                row.total_fees,
                row.total_slippage,
                row.open_positions,
            )
        )
        if row.open_markets:
            lines.append("  open: %s" % ", ".join(row.open_markets))
        if row.halted:
            lines.append("  halted for the day")
    return "\n".join(lines)


def write_scoreboard(rows: Sequence[ProfileScore], path: Path) -> None:
    """Write ``scoreboard.json`` for later comparison."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "starting_bankroll": STARTING_BANKROLL,
        "profiles": [row.to_dict() for row in rows],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
