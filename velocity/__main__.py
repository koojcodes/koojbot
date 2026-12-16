"""CLI entry point for velocity paper trading.

Usage:
    python -m velocity run --paper --profile every15
    python -m velocity run --paper --profile all
    python -m velocity run --live --profile sniper
    python -m velocity run --once --profile all
    python -m velocity scoreboard
    python -m velocity scoreboard --json
    python -m velocity status --profile sniper
    python -m velocity history --profile fade
    python -m velocity live status
    python -m velocity live enable sniper
    python -m velocity live kill --all
    python -m velocity live kill sniper --flatten
    python -m velocity run --once --profile btc15m_lead
    python -m velocity arb-scan --once
    python -m velocity arb-scan --loop
    python -m velocity liquidity-log --shadow
    python -m velocity liquidity-log --shadow --once
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Optional, Sequence, Tuple


def _state_root(args: argparse.Namespace) -> Path:
    from velocity.persistence.store import DEFAULT_STATE_DIR

    if args.state_dir:
        return Path(args.state_dir)
    return DEFAULT_STATE_DIR


def _profile_names(args: argparse.Namespace, default: str) -> Tuple[str, ...]:
    from velocity.profiles import PROFILE_NAMES, get_profile

    raw = (args.profile or default).strip().lower()
    if raw == "all":
        return PROFILE_NAMES
    get_profile(raw)
    return (raw,)


def _print_ranked(result: object) -> None:
    ranked = getattr(result, "ranked", ())
    if not ranked:
        print("Ranked candidates: none qualified")
        rejections = getattr(result, "rejections", {})
        if rejections:
            parts = ["%s=%d" % (reason, count) for reason, count in sorted(rejections.items())]
            print("Rejections: " + ", ".join(parts))
        return
    print("Ranked candidates:")
    for index, item in enumerate(ranked, start=1):
        book = item.candidate.book
        print("  %d. [%s] %s" % (index, item.candidate.venue, item.candidate.title))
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


def _print_summary(summary: dict) -> None:
    name = summary.get("profile") or "velocity"
    print("=== %s ===" % name)
    print("Bankroll:    $%.2f" % summary.get("bankroll", 0))
    print("Cash:        $%.2f" % summary.get("cash", 0))
    print("Peak:        $%.2f" % summary.get("peak", 0))
    print("Stake:       $%.2f" % summary.get("stake", 0))
    print("Closed:      %s trades" % summary.get("closed_trades", 0))
    print("Open:        %s positions" % summary.get("open_positions", 0))
    exp = summary.get("expectancy")
    if exp is not None:
        print("Expectancy:  $%.2f" % exp)
    if summary.get("halted"):
        print("Status:      HALTED (daily loss limit)")
    else:
        print("Status:      Active")


def _run_loop(args: argparse.Namespace) -> int:
    """Run one profile, or all five on a shared scan.

    ``--paper`` and ``--once`` never read ``live_mode.json``. ``--live``
    routes only profiles whose mode file says live, and refuses to start
    when none of the named profiles are live. The others stay on paper.
    """
    from velocity.engine.runner import (
        build_profile_engines,
        format_cycle,
        run_cycle,
        run_profiles,
        stop_profiles,
    )

    try:
        names = _profile_names(args, "every15")
    except KeyError as exc:
        print(exc.args[0] if exc.args else "unknown profile")
        return 2

    root = _state_root(args)
    if "btc15m_lead" in names:
        if names != ("btc15m_lead",):
            print("btc15m_lead runs on its own. It is not part of --profile all.")
            return 2
        if getattr(args, "live", False):
            print("btc15m_lead is paper-only. Refusing to start.")
            return 2
        if getattr(args, "reset", False):
            from velocity.persistence.store import archive_profile_state

            archive_profile_state(root / "btc15m_lead")
        return _run_btc15m(args, root)
    allow_live = bool(getattr(args, "live", False))
    if allow_live:
        from velocity.live.mode import is_live

        live_names = tuple(name for name in names if is_live(root, name))
        if not live_names:
            if len(names) == 1:
                print("%s is not live. Refusing to start." % names[0])
            else:
                print("no requested profile is live. Refusing to start.")
            print("run --paper ignores live mode and stays paper.")
            return 2
    if getattr(args, "reset", False):
        from velocity.persistence.store import archive_profile_state

        for name in names:
            archive_profile_state(root / name)
    engines = build_profile_engines(
        root,
        names,
        allow_live=allow_live,
        bankroll=getattr(args, "bankroll", None),
    )
    if allow_live:
        paper_names = [name for name in names if name not in live_names]
        print("Starting live profiles: %s" % ", ".join(live_names))
        if paper_names:
            print("Staying paper in this process: %s" % ", ".join(paper_names))
        print("State root: %s" % root)
        print("Press Ctrl+C to stop.\n")
        try:
            asyncio.run(run_profiles(engines, poll_interval=args.interval))
        except KeyboardInterrupt:
            print("\nStopping...")
            stop_profiles(engines)
        return 0

    if args.once:
        print("Running one paper cycle for: %s" % ", ".join(names))
        results = asyncio.run(run_cycle(engines))
        if results:
            print(
                "\n=== Cycle @ %s ==="
                % results[0].timestamp.strftime("%Y-%m-%d %H:%M:%S UTC")
            )
            _print_ranked(results[0])
        print()
        print(format_cycle(engines, results))
        print()
        for engine in engines:
            _print_summary(engine.get_state_summary())
            print()
        return 0

    print("Starting paper profiles: %s" % ", ".join(names))
    print("State root: %s" % root)
    print("Press Ctrl+C to stop.\n")
    try:
        asyncio.run(run_profiles(engines, poll_interval=args.interval))
    except KeyboardInterrupt:
        print("\nStopping...")
        stop_profiles(engines)
    return 0


def _show_status(args: argparse.Namespace) -> int:
    """Show one profile's state."""
    from velocity.persistence.store import load_state
    from velocity.profiles import migrate_legacy_state

    try:
        names = _profile_names(args, "every15")
    except KeyError as exc:
        print(exc.args[0] if exc.args else "unknown profile")
        return 2
    if len(names) != 1:
        print("status shows one profile. Use `scoreboard` to compare all five.")
        return 2

    root = _state_root(args)
    if names == ("btc15m_lead",):
        from velocity.signals.btc15m_lead import format_status

        print(format_status(root / "btc15m_lead"))
        return 0
    migrate_legacy_state(root)
    state = load_state(root / names[0])

    print("=== Velocity Paper Status (%s) ===\n" % names[0])
    print("Bankroll:        $%.2f" % state.bankroll)
    print("Cash:            $%.2f" % state.cash)
    print("Peak:            $%.2f" % state.peak)
    print("Current stake:   $%.2f" % state.stake)
    print("Closed trades:   %s" % state.closed_count)
    print("Open positions:  %s" % len(state.positions))
    print("Day start:       $%.2f" % state.day_start_bankroll)
    print("Current day:     %s" % state.current_day)
    print("Halted:          %s" % ("Yes" if state.halted else "No"))
    print("Halved at $200:  %s" % ("Yes" if state.halved_at_200 else "No"))
    print("Window entries:  %s" % state.entries_this_window)
    print("Last updated:    %s" % (state.last_updated or "Never"))

    if state.positions:
        print("\n=== Open Positions ===")
        for mid, pos in state.positions.items():
            print("  %s %s:%s" % (pos.side, pos.venue, mid))
            print("    %.2f shares @ $%.4f = $%.2f" % (pos.shares, pos.avg_price, pos.cost))

    if state.net_pnls:
        recent = state.net_pnls[-10:]
        total = sum(state.net_pnls)
        print("\n=== P&L Summary ===")
        print("Total net P&L:   $%.2f" % total)
        print("Recent trades:   %s" % ["$%.2f" % pnl for pnl in recent])
    return 0


def _show_history(args: argparse.Namespace) -> int:
    """Show one profile's trade history."""
    from velocity.persistence.store import load_state
    from velocity.profiles import migrate_legacy_state

    try:
        names = _profile_names(args, "every15")
    except KeyError as exc:
        print(exc.args[0] if exc.args else "unknown profile")
        return 2
    if len(names) != 1:
        print("history shows one profile. Pass --profile <name>.")
        return 2

    root = _state_root(args)
    migrate_legacy_state(root)
    state = load_state(root / names[0])

    if not state.trade_history:
        print("No trade history for %s." % names[0])
        return 0

    limit = args.limit or 20
    trades = state.trade_history[-limit:]
    print("=== Last %d Trades (%s) ===\n" % (len(trades), names[0]))

    for trade in trades:
        pnl_sign = "+" if trade.net_pnl >= 0 else ""
        print(trade.exit_ts)
        print("  %s:%s" % (trade.venue, trade.market_id))
        print(
            "  %s %.2f @ %.4f -> %.4f"
            % (trade.side.upper(), trade.shares, trade.entry_price, trade.exit_price)
        )
        slip = trade.entry_slippage_cost + trade.exit_slippage_cost
        print(
            "  P&L: %s$%.2f  fees $%.2f  slippage $%.2f (%s, %s)"
            % (
                pnl_sign,
                trade.net_pnl,
                trade.fees,
                slip,
                trade.depth_source or "legacy",
                trade.exit_reason,
            )
        )
        if trade.decision_latency_ms:
            print("  Latency: %.0fms" % trade.decision_latency_ms)
        print()

    if state.daily_summaries:
        print("=== Daily Summaries ===\n")
        for summary in state.daily_summaries[-7:]:
            print(
                "%s: %d trades, $%+.2f P&L, %.0f%% win rate"
                % (summary.date, summary.trades, summary.pnl, summary.win_rate * 100.0)
            )
    return 0


def _show_scoreboard(args: argparse.Namespace) -> int:
    """Print every profile, best bankroll first."""
    from velocity.profiles import migrate_legacy_state
    from velocity.scoreboard import format_scoreboard, load_scoreboard, write_scoreboard

    root = _state_root(args)
    migrate_legacy_state(root)
    try:
        if args.profile and args.profile != "all":
            names: Optional[Sequence[str]] = _profile_names(args, "all")
        else:
            names = None
    except KeyError as exc:
        print(exc.args[0] if exc.args else "unknown profile")
        return 2

    rows = load_scoreboard(root, names)
    print(format_scoreboard(rows))
    if args.json:
        path = Path(args.json_path) if args.json_path else root / "scoreboard.json"
        write_scoreboard(rows, path)
        print("\nWrote %s" % path)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Main entry point."""
    parser = argparse.ArgumentParser(
        prog="velocity",
        description="Velocity paper trading for fast sports markets",
    )
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument(
        "--state-dir",
        help="Root directory for profile state (default: ~/.velocity)",
    )
    shared.add_argument(
        "--profile",
        default=None,
        help=(
            "every15, fade, spread_mm, venue_lag, btc15m_lead, or all. "
            "btc15m_lead is paper-only and is not part of all. "
            "Legacy names five30, halfwallet, and sniper still load. "
            "Default is every15 for run/status/history and all for scoreboard."
        ),
    )

    subparsers = parser.add_subparsers(dest="command", help="Commands")

    run_parser = subparsers.add_parser("run", parents=[shared], help="Run the paper loop")
    run_group = run_parser.add_mutually_exclusive_group(required=True)
    run_group.add_argument(
        "--paper",
        action="store_true",
        help="Run continuous paper trading. Ignores live mode.",
    )
    run_group.add_argument(
        "--once",
        action="store_true",
        help="Run a single paper cycle then exit. Ignores live mode.",
    )
    run_group.add_argument(
        "--live",
        action="store_true",
        help=(
            "Run profiles whose mode file says live. Refuses when none do. "
            "Other named profiles stay paper in this process."
        ),
    )
    run_parser.add_argument(
        "--interval",
        type=float,
        default=30.0,
        help="Poll interval in seconds (default: 30)",
    )
    run_parser.add_argument(
        "--bankroll",
        type=float,
        default=500.0,
        help=(
            "Paper starting bankroll. Scales the $50 stake, floor, and "
            "halve point. Default 500 (stake $50, floor $20, halve at $2000)."
        ),
    )
    run_parser.add_argument(
        "--reset",
        action="store_true",
        help=(
            "Archive the paper wallet (state, trade log, daily summary) "
            "and start clean at --bankroll. Leaves live_mode.json and HALT."
        ),
    )

    subparsers.add_parser("status", parents=[shared], help="Show one profile's state")

    history_parser = subparsers.add_parser(
        "history", parents=[shared], help="Show one profile's trades"
    )
    history_parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Number of trades to show (default: 20)",
    )

    board = subparsers.add_parser(
        "scoreboard",
        parents=[shared],
        help="Compare profile bankrolls",
    )
    board.add_argument(
        "--json",
        action="store_true",
        help="Also write scoreboard.json",
    )
    board.add_argument(
        "--json-path",
        default=None,
        help="Where to write scoreboard.json (default: <state-dir>/scoreboard.json)",
    )

    arb = subparsers.add_parser(
        "arb-scan",
        help="Read-only Polymarket US cross-outcome scan. Places no orders.",
    )
    arb.add_argument(
        "--state-dir",
        help="Root directory for the opportunity log (default: ~/.velocity)",
    )
    arb_group = arb.add_mutually_exclusive_group()
    arb_group.add_argument(
        "--once",
        action="store_true",
        help="Scan once and exit. This is the default.",
    )
    arb_group.add_argument(
        "--loop",
        action="store_true",
        help="Keep scanning until Ctrl+C. Still places no orders.",
    )
    arb.add_argument(
        "--interval",
        type=float,
        default=30.0,
        help="Seconds between scans when --loop is set (default: 30)",
    )

    liq = subparsers.add_parser(
        "liquidity-log",
        help="Shadow-only Polymarket US in-play liquidity log. Places no orders.",
    )
    liq.add_argument(
        "--state-dir",
        help="Root directory for the log (default: ~/.velocity)",
    )
    liq_mode = liq.add_mutually_exclusive_group(required=True)
    liq_mode.add_argument(
        "--shadow",
        action="store_true",
        help="Record liquidity and underdog shadow signals. Places no orders.",
    )
    liq_mode.add_argument(
        "--live",
        action="store_true",
        help="Refused. This logger cannot place orders or change limits.",
    )
    liq_run = liq.add_mutually_exclusive_group()
    liq_run.add_argument(
        "--once",
        action="store_true",
        help="Poll once and exit.",
    )
    liq_run.add_argument(
        "--loop",
        action="store_true",
        help="Keep polling until Ctrl+C. This is the default.",
    )
    liq.add_argument(
        "--interval",
        type=float,
        default=20.0,
        help="Seconds between polls, from 10 to 30 (default: 20).",
    )

    live_shared = argparse.ArgumentParser(add_help=False)
    live_shared.add_argument(
        "--state-dir",
        help="Root directory for profile state (default: ~/.velocity)",
    )
    live = subparsers.add_parser(
        "live",
        help="Real-money switch. Off until you enable one profile.",
    )
    live_sub = live.add_subparsers(dest="live_command", required=True)
    enable = live_sub.add_parser(
        "enable",
        parents=[live_shared],
        help="Arm one profile after a typed confirmation",
    )
    enable.add_argument("profile_name", metavar="profile")
    live_sub.add_parser(
        "status",
        parents=[live_shared],
        help="Show paper/live mode and the eligibility gate",
    )
    kill = live_sub.add_parser(
        "kill",
        parents=[live_shared],
        help="Revert to paper and cancel resting real orders",
    )
    kill.add_argument("profile_name", nargs="?", metavar="profile")
    kill.add_argument("--all", action="store_true", help="Revert every profile and write HALT")
    kill.add_argument(
        "--flatten",
        action="store_true",
        help="Also close filled positions up to the live caps, and print what remains open",
    )

    args = parser.parse_args(argv)

    if args.command == "run":
        return _run_loop(args)
    if args.command == "status":
        return _show_status(args)
    if args.command == "history":
        return _show_history(args)
    if args.command == "scoreboard":
        return _show_scoreboard(args)
    if args.command == "arb-scan":
        return _run_arb(args)
    if args.command == "liquidity-log":
        return _run_liquidity(args)
    if args.command == "live":
        return _live_command(args)
    parser.print_help()
    return 1


def _live_command(args: argparse.Namespace) -> int:
    """Enable, status, or kill. Enabling does not send an order."""
    from velocity.live.control import (
        enable_live,
        expected_phrase,
        format_status,
        kill_live,
    )
    from velocity.profiles import get_profile

    root = _state_root(args)
    try:
        if args.live_command == "status":
            print(format_status(root))
            return 0
        if args.live_command == "enable":
            if str(args.profile_name).strip().lower() == "btc15m_lead":
                print("btc15m_lead is paper-only and cannot be armed.")
                return 2
            try:
                get_profile(args.profile_name)
            except KeyError as exc:
                print(exc.args[0] if exc.args else "unknown profile")
                return 2
            expected = expected_phrase(args.profile_name)
            try:
                typed = input("Type %s to confirm:\n" % expected)
            except EOFError:
                typed = ""
            result = enable_live(root, args.profile_name, typed)
            print(result.message)
            return result.exit_code
        if args.live_command == "kill":
            if args.all and args.profile_name:
                print("name one profile or pass --all")
                return 2
            result = kill_live(
                root,
                profile=args.profile_name,
                all_profiles=bool(args.all),
                flatten=bool(args.flatten),
            )
            print(result.message)
            return result.exit_code
    except KeyError as exc:
        print(exc.args[0] if exc.args else "unknown profile")
        return 2
    print("unknown live command")
    return 2


def _run_btc15m(args: argparse.Namespace, root: Path) -> int:
    """Paper BTC 15-minute loop. Does not read live mode and does not trade sports."""
    from velocity.feeds.base import FeedNotWired
    from velocity.profiles import get_profile
    from velocity.signals.btc15m_lead import (
        Btc15mLeadSession,
        format_cycle,
        run_network_once,
    )

    spec = get_profile("btc15m_lead")
    bankroll = getattr(args, "bankroll", None) or 500.0
    session = Btc15mLeadSession(root / spec.name, spec, bankroll=bankroll)

    async def _once() -> str:
        records = await run_network_once(session)
        return format_cycle(records)

    if args.once:
        try:
            print(asyncio.run(_once()))
        except FeedNotWired as exc:
            print(exc)
            return 1
        return 0

    print("Starting paper btc15m_lead")
    print("State: %s" % (root / spec.name))
    print("Press Ctrl+C to stop.\n")

    async def _loop() -> None:
        while True:
            print(await _once())
            print()
            await asyncio.sleep(args.interval)

    try:
        asyncio.run(_loop())
    except FeedNotWired as exc:
        print(exc)
        return 1
    except KeyboardInterrupt:
        print("\nStopping...")
    return 0


def _run_liquidity(args: argparse.Namespace) -> int:
    """Append US liquidity snapshots. Refuses live mode and places no orders."""
    if getattr(args, "live", False) or not getattr(args, "shadow", False):
        print(
            "liquidity logger is shadow-only. Refusing to start. "
            "It does not place orders, fund a wallet, or change position or loss limits."
        )
        return 2
    from velocity.liquidity import check_interval

    try:
        interval = check_interval(args.interval)
    except ValueError as exc:
        print(exc)
        return 2

    from velocity.feeds.base import FeedNotWired
    from velocity.liquidity import run_shadow_loop, run_shadow_once

    root = _state_root(args)
    print("Shadow liquidity logger. No orders will be placed.")
    print("Log: %s" % (root / "liquidity"))

    async def _once() -> str:
        return await run_shadow_once(root)

    if getattr(args, "once", False):
        try:
            print(asyncio.run(_once()))
        except FeedNotWired as exc:
            print(exc)
            return 1
        return 0

    try:
        asyncio.run(run_shadow_loop(root, interval=interval))
    except FeedNotWired as exc:
        print(exc)
        return 1
    except KeyboardInterrupt:
        print("\nStopping...")
    return 0


def _run_arb(args: argparse.Namespace) -> int:
    """Log positive after-fee US arbs. Places no orders."""
    from datetime import datetime, timezone

    from velocity.arb import (
        append_opportunities,
        format_scan,
        opportunity_path,
        scan_gateway,
    )
    from velocity.feeds.base import FeedNotWired

    root = _state_root(args)
    path = opportunity_path(root)

    async def _once() -> str:
        now = datetime.now(timezone.utc)
        quotes = await scan_gateway(now)
        logged = append_opportunities(path, quotes, now)
        text = format_scan(quotes, logged)
        if logged:
            text = "%s\nWrote %s" % (text, path)
        return text

    if getattr(args, "loop", False):
        print("Scanning Polymarket US books. No orders will be placed.")
        print("Press Ctrl+C to stop.\n")

        async def _loop() -> None:
            while True:
                print(await _once())
                print()
                await asyncio.sleep(args.interval)

        try:
            asyncio.run(_loop())
        except FeedNotWired as exc:
            print(exc)
            return 1
        except KeyboardInterrupt:
            print("\nStopping...")
        return 0

    try:
        print(asyncio.run(_once()))
    except FeedNotWired as exc:
        print(exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
