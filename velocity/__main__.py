"""CLI entry point for velocity paper trading.

Usage:
    python -m velocity run --paper           # Run continuous paper trading loop
    python -m velocity run --once            # Run a single cycle (dry run)
    python -m velocity status                # Show current state
    python -m velocity history               # Show trade history
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


def _run_loop(args: argparse.Namespace) -> int:
    """Run the paper trading loop."""
    from velocity.config import VelocityConfig
    from velocity.engine.loop import VelocityEngine

    state_dir: Optional[Path] = None
    if args.state_dir:
        state_dir = Path(args.state_dir)

    config = VelocityConfig()
    engine = VelocityEngine(config=config, state_dir=state_dir)

    if args.once:
        print("Running single cycle (--once mode)...")
        result = asyncio.run(engine.step())

        print("\n=== Cycle Result @ %s ===" % result.timestamp.strftime("%Y-%m-%d %H:%M:%S UTC"))
        print("Candidates found:     %s" % result.candidates_found)
        print("Candidates qualified: %s" % result.candidates_qualified)

        if result.ranked:
            print("\nRanked candidates:")
            for index, item in enumerate(result.ranked, start=1):
                book = item.candidate.book
                print(
                    "  %d. [%s] %s"
                    % (index, item.candidate.venue, item.candidate.title)
                )
                print(
                    "     score=%.3f  vel=%+.4f/min  hit=%.2f  ret=%.2f  bid=%.3f  ask=%.3f"
                    % (
                        item.sweet_spot,
                        item.candidate.price_velocity,
                        item.candidate.hit_probability,
                        item.candidate.expected_return,
                        book.best_bid or 0.0,
                        book.best_ask or 0.0,
                    )
                )
        else:
            print("\nRanked candidates: none qualified")
            if result.rejections:
                parts = ["%s=%d" % (reason, count) for reason, count in sorted(result.rejections.items())]
                print("Rejections: " + ", ".join(parts))

        if result.trade_opened:
            print("\nTrade opened:         %s" % result.trade_opened)
        else:
            print("\nTrade opened:         None")

        if result.trades_closed:
            print(f"Trades closed:        {', '.join(result.trades_closed)}")
        else:
            print("Trades closed:        None")

        summary = engine.get_state_summary()
        print(f"\n=== Current State ===")
        print("Bankroll:    $%.2f" % summary.get("bankroll", 0))
        print("Cash:        $%.2f" % summary.get("cash", 0))
        print(f"Peak:        ${summary.get('peak', 0):.2f}")
        print(f"Stake:       ${summary.get('stake', 0):.2f}")
        print(f"Closed:      {summary.get('closed_trades', 0)} trades")
        print(f"Open:        {summary.get('open_positions', 0)} positions")
        exp = summary.get('expectancy')
        if exp is not None:
            print(f"Expectancy:  ${exp:.2f}")
        if summary.get('halted'):
            print("Status:      HALTED (daily loss limit)")
        else:
            print("Status:      Active")

        if result.errors:
            print(f"\nErrors:")
            for err in result.errors:
                print(f"  - {err}")

        return 0

    else:
        print("Starting paper trading loop (--paper mode)...")
        print("Press Ctrl+C to stop.\n")

        try:
            asyncio.run(engine.run(poll_interval=args.interval))
        except KeyboardInterrupt:
            print("\nStopping...")
            engine.stop()

        return 0


def _show_status(args: argparse.Namespace) -> int:
    """Show current state."""
    from velocity.config import VelocityConfig
    from velocity.engine.loop import VelocityEngine
    from velocity.persistence.store import load_state

    state_dir: Optional[Path] = None
    if args.state_dir:
        state_dir = Path(args.state_dir)

    state = load_state(state_dir)

    print("=== Velocity Paper Trading Status ===\n")
    print(f"Bankroll:        ${state.bankroll:.2f}")
    print(f"Peak:            ${state.peak:.2f}")
    print(f"Current stake:   ${state.stake:.2f}")
    print(f"Closed trades:   {state.closed_count}")
    print(f"Open positions:  {len(state.positions)}")
    print(f"Day start:       ${state.day_start_bankroll:.2f}")
    print(f"Current day:     {state.current_day}")
    print(f"Halted:          {'Yes' if state.halted else 'No'}")
    print(f"Halved at $200:  {'Yes' if state.halved_at_200 else 'No'}")
    print(f"Last updated:    {state.last_updated or 'Never'}")

    if state.positions:
        print(f"\n=== Open Positions ===")
        for mid, pos in state.positions.items():
            print(f"  {pos.venue}:{mid}")
            print(f"    {pos.shares:.2f} shares @ ${pos.avg_price:.4f} = ${pos.cost:.2f}")

    if state.net_pnls:
        recent = state.net_pnls[-10:]
        total = sum(state.net_pnls)
        print(f"\n=== P&L Summary ===")
        print(f"Total net P&L:   ${total:.2f}")
        print(f"Recent trades:   {[f'${p:.2f}' for p in recent]}")

    return 0


def _show_history(args: argparse.Namespace) -> int:
    """Show trade history."""
    from velocity.persistence.store import load_state

    state_dir: Optional[Path] = None
    if args.state_dir:
        state_dir = Path(args.state_dir)

    state = load_state(state_dir)

    if not state.trade_history:
        print("No trade history found.")
        return 0

    limit = args.limit or 20
    trades = state.trade_history[-limit:]

    print(f"=== Last {len(trades)} Trades ===\n")

    for trade in trades:
        pnl_sign = "+" if trade.net_pnl >= 0 else ""
        print(f"{trade.exit_ts}")
        print(f"  {trade.venue}:{trade.market_id}")
        print(f"  {trade.side.upper()} {trade.shares:.2f} @ {trade.entry_price:.4f} -> {trade.exit_price:.4f}")
        print(f"  P&L: {pnl_sign}${trade.net_pnl:.2f} ({trade.exit_reason})")
        if trade.decision_latency_ms:
            print(f"  Latency: {trade.decision_latency_ms:.0f}ms")
        print()

    if state.daily_summaries:
        print("=== Daily Summaries ===\n")
        for summary in state.daily_summaries[-7:]:
            print(f"{summary.date}: {summary.trades} trades, "
                  f"${summary.pnl:+.2f} P&L, "
                  f"{summary.win_rate:.0%} win rate")

    return 0


def main() -> int:
    """Main entry point."""
    parser = argparse.ArgumentParser(
        prog="velocity",
        description="Velocity paper trading for fast sports markets",
    )
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument(
        "--state-dir",
        help="Directory for state files (default: ~/.velocity)",
    )

    subparsers = parser.add_subparsers(dest="command", help="Commands")

    run_parser = subparsers.add_parser("run", parents=[shared], help="Run the trading loop")
    run_group = run_parser.add_mutually_exclusive_group(required=True)
    run_group.add_argument(
        "--paper",
        action="store_true",
        help="Run continuous paper trading",
    )
    run_group.add_argument(
        "--once",
        action="store_true",
        help="Run a single cycle then exit",
    )
    run_parser.add_argument(
        "--interval",
        type=float,
        default=30.0,
        help="Poll interval in seconds (default: 30)",
    )

    status_parser = subparsers.add_parser("status", parents=[shared], help="Show current state")

    history_parser = subparsers.add_parser("history", parents=[shared], help="Show trade history")
    history_parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Number of trades to show (default: 20)",
    )

    args = parser.parse_args()

    if args.command == "run":
        return _run_loop(args)
    elif args.command == "status":
        return _show_status(args)
    elif args.command == "history":
        return _show_history(args)
    else:
        parser.print_help()
        return 1


if __name__ == "__main__":
    sys.exit(main())
