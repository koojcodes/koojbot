"""Estimate what stored paper trades would have netted with fees and slippage.

The live broker now walks the book. Trades already on disk were filled at
the top of book and paid no fee, and the book from that moment was not
saved. This script prices each of those legacy trades with the current
taker schedule and a conservative impact (see ``docs/FILLS_AND_FEES.md``).
It prints a before/after table and leaves the files alone unless
``--apply`` is passed.

Usage:
    python -m velocity.scripts.reprice_history
    python -m velocity.scripts.reprice_history --profile sniper
    python -m velocity.scripts.reprice_history --state-dir ~/.velocity
    python -m velocity.scripts.reprice_history --apply
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from velocity.fees import taker_fee
from velocity.paper_broker.impact import ASSUMED_SPREAD, historical_impact_per_share, slippage_cost
from velocity.persistence.store import (
    DEFAULT_STATE_DIR,
    STATE_FILE,
    PaperState,
    TradeRecord,
    load_state,
    save_state,
)
from velocity.profiles import KNOWN_PROFILE_NAMES, PROFILE_NAMES
from velocity.scoreboard import STARTING_BANKROLL
from velocity.sizing.adaptive import AdaptiveSizer

_PRICE_FLOOR = 0.01
_PRICE_CAP = 0.99


@dataclass
class ProfileReprint:
    profile: str
    trades: int
    repriced: int
    before_net: float
    after_net: float
    fees: float
    slippage: float

    @property
    def delta(self) -> float:
        return self.after_net - self.before_net


def _clamp(price: float) -> float:
    return min(_PRICE_CAP, max(_PRICE_FLOOR, price))


def reprice_trade(trade: TradeRecord) -> Tuple[TradeRecord, bool]:
    """Return the estimated trade and whether it changed.

    A trade that already carries a book or penalty fill is left as it is,
    so ``--apply`` can be run twice without stacking the estimate.
    """
    if trade.depth_source in ("book", "penalty") or trade.fill_entry_price > 0.0:
        return trade, False
    shares = float(trade.shares)
    if shares <= 0.0:
        return trade, False
    impact = historical_impact_per_share(shares)
    half = ASSUMED_SPREAD / 2.0
    short = trade.side == "short"
    if short:
        fill_entry = _clamp(trade.entry_price - impact)
        fill_exit = _clamp(trade.exit_price + impact)
        gross = (fill_entry - fill_exit) * shares
        mid_entry = _clamp(trade.entry_price + half)
        mid_exit = _clamp(trade.exit_price - half)
        entry_side = "sell"
        exit_side = "buy"
    else:
        fill_entry = _clamp(trade.entry_price + impact)
        fill_exit = _clamp(trade.exit_price - impact)
        gross = (fill_exit - fill_entry) * shares
        mid_entry = _clamp(trade.entry_price - half)
        mid_exit = _clamp(trade.exit_price + half)
        entry_side = "buy"
        exit_side = "sell"
    entry_fee = taker_fee(trade.venue, shares, fill_entry, ticker=trade.market_id)
    exit_fee = taker_fee(trade.venue, shares, fill_exit, ticker=trade.market_id)
    fees = entry_fee + exit_fee
    net = gross - fees
    if short:
        cost = fill_entry * shares - entry_fee
    else:
        cost = fill_entry * shares + entry_fee
    updated = replace(
        trade,
        entry_price=fill_entry,
        exit_price=fill_exit,
        cost=cost,
        proceeds=fill_exit * shares,
        gross_pnl=gross,
        fees=fees,
        net_pnl=net,
        mid_at_entry=mid_entry,
        fill_entry_price=fill_entry,
        entry_slippage_cost=slippage_cost(entry_side, fill_entry, mid_entry, shares),
        mid_at_exit=mid_exit,
        fill_exit_price=fill_exit,
        exit_slippage_cost=slippage_cost(exit_side, fill_exit, mid_exit, shares),
        entry_fee=entry_fee,
        exit_fee=exit_fee,
        depth_source="penalty",
    )
    return updated, True


def reprice_state(state: PaperState) -> Tuple[PaperState, ProfileReprint, bool]:
    """Reprice one wallet in memory. The caller decides whether to save it."""
    updated: List[TradeRecord] = []
    changed = 0
    for trade in state.trade_history:
        new_trade, did = reprice_trade(trade)
        updated.append(new_trade)
        if did:
            changed += 1
    before = sum(trade.net_pnl for trade in state.trade_history)
    after = sum(trade.net_pnl for trade in updated)
    fees = sum(trade.fees for trade in updated)
    slip = sum(trade.entry_slippage_cost + trade.exit_slippage_cost for trade in updated)
    report = ProfileReprint(
        profile=state.profile,
        trades=len(state.trade_history),
        repriced=changed,
        before_net=before,
        after_net=after,
        fees=fees,
        slippage=slip,
    )
    if changed == 0:
        return state, report, False
    state.trade_history = updated
    _replay_bankroll(state)
    return state, report, True


def _replay_bankroll(state: PaperState) -> None:
    """Run the unchanged sizer over the new nets so stake and bankroll agree.

    The daily halt flag is left as it was. A replay has no day boundary, so
    it must not invent a halt. Daily summary files are not rewritten.
    """
    halted = state.halted
    day_start = state.day_start_bankroll
    sizer = AdaptiveSizer()
    for trade in state.trade_history:
        sizer.record_close(trade.gross_pnl, max(0.0, trade.fees))
    state.bankroll = sizer.bankroll
    state.peak = sizer.peak
    state.stake = sizer.size
    state.net_pnls = sizer.nets()
    state.closed_count = sizer.closed_count
    state.halved_at_200 = sizer.halved_for_bankroll
    state.halted = halted
    state.day_start_bankroll = day_start
    open_cost = sum(pos.cost for pos in state.positions.values())
    state.cash = state.bankroll - open_cost
    if state.cash <= 0.0:
        state.cash = 0.01


def format_report(rows: Sequence[ProfileReprint]) -> str:
    """Before/after table. Nets are dollars."""
    header = (
        "%-12s %7s %8s %12s %12s %10s %10s %10s"
        % ("profile", "trades", "repriced", "before_net", "after_net", "fees", "slippage", "delta")
    )
    lines = [header]
    for row in rows:
        lines.append(
            "%-12s %7d %8d %12.2f %12.2f %10.2f %10.2f %10.2f"
            % (
                row.profile or "?",
                row.trades,
                row.repriced,
                row.before_net,
                row.after_net,
                row.fees,
                row.slippage,
                row.delta,
            )
        )
    if rows:
        lines.append(
            "%-12s %7d %8d %12.2f %12.2f %10.2f %10.2f %10.2f"
            % (
                "TOTAL",
                sum(row.trades for row in rows),
                sum(row.repriced for row in rows),
                sum(row.before_net for row in rows),
                sum(row.after_net for row in rows),
                sum(row.fees for row in rows),
                sum(row.slippage for row in rows),
                sum(row.delta for row in rows),
            )
        )
    return "\n".join(lines)


def run(
    root: Path,
    names: Sequence[str],
    apply: bool,
) -> List[ProfileReprint]:
    """Reprice each profile. Write state only when ``apply`` is true."""
    reports: List[ProfileReprint] = []
    for name in names:
        directory = root / name
        if not (directory / STATE_FILE).is_file():
            reports.append(
                ProfileReprint(
                    profile=name,
                    trades=0,
                    repriced=0,
                    before_net=0.0,
                    after_net=0.0,
                    fees=0.0,
                    slippage=0.0,
                )
            )
            continue
        state = load_state(directory)
        if not state.profile:
            state.profile = name
        state, report, changed = reprice_state(state)
        report.profile = name
        if apply and changed:
            save_state(state, directory)
        reports.append(report)
    return reports


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m velocity.scripts.reprice_history",
        description=(
            "Estimate fees and conservative slippage on stored paper trades. "
            "Prints a before/after table. Does not write state unless --apply."
        ),
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Root directory for profile state (default: ~/.velocity)",
    )
    parser.add_argument(
        "--profile",
        default="all",
        help="every15, five30, halfwallet, sniper, fade, or all",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Rewrite paper_state.json. Omit this to preview only.",
    )
    args = parser.parse_args(argv)
    root = Path(args.state_dir) if args.state_dir else DEFAULT_STATE_DIR
    raw = (args.profile or "all").strip().lower()
    if raw == "all":
        names: Tuple[str, ...] = PROFILE_NAMES
    elif raw in KNOWN_PROFILE_NAMES:
        names = (raw,)
    else:
        print("unknown profile: %s" % raw)
        return 2
    reports = run(root, names, apply=bool(args.apply))
    print(format_report(reports))
    if args.apply:
        print("\nApplied. Daily summary files and trades.log were left as they were.")
    else:
        print("\nPreview only. Pass --apply to rewrite paper_state.json.")
    print(
        "after_net is the cash result, so fees and slippage are already inside it. "
        "slippage is measured from the estimated mid and is larger than the extra "
        "impact beyond the old touch prices."
    )
    print("Starting bankroll used by the scoreboard: $%.2f" % STARTING_BANKROLL)
    return 0


if __name__ == "__main__":
    sys.exit(main())
