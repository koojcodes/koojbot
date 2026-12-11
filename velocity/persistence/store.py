"""JSON-based persistence for paper trading state.

Keeps bankroll, positions, and trade history across restarts.
Writes a human-readable trade log and daily summaries.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_STATE_DIR = Path.home() / ".velocity"
STATE_FILE = "paper_state.json"
TRADE_LOG_FILE = "trades.log"
DAILY_SUMMARY_FILE = "daily_summary.json"


@dataclass
class TradeRecord:
    """A single closed paper trade."""

    trade_id: str
    market_id: str
    venue: str
    title: str
    side: str
    entry_price: float
    exit_price: float
    shares: float
    cost: float
    proceeds: float
    gross_pnl: float
    fees: float
    net_pnl: float
    entry_ts: str
    exit_ts: str
    exit_reason: str
    decision_latency_ms: Optional[float] = None
    # Missing keys on an older state file stay at 0. Prices are the fill.
    # ``depth_source`` is empty unless the fill was priced off a real book
    # or the liquidity penalty. The live gate ignores an empty value.
    mid_at_entry: float = 0.0
    fill_entry_price: float = 0.0
    entry_slippage_cost: float = 0.0
    mid_at_exit: float = 0.0
    fill_exit_price: float = 0.0
    exit_slippage_cost: float = 0.0
    entry_fee: float = 0.0
    exit_fee: float = 0.0
    depth_source: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "TradeRecord":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class OpenPosition:
    """An open paper position."""

    market_id: str
    venue: str
    title: str
    shares: float
    cost: float
    avg_price: float
    opened_at: str
    signal_ts: Optional[str] = None
    side: str = "long"
    fade_anchor: Optional[float] = None
    fade_extreme: Optional[float] = None
    mid_at_entry: float = 0.0
    fill_entry_price: float = 0.0
    entry_slippage_cost: float = 0.0
    entry_fee: float = 0.0
    entry_depth_source: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "OpenPosition":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class DailySummary:
    """Summary for a single trading day."""

    date: str
    starting_bankroll: float
    ending_bankroll: float
    pnl: float
    trades: int
    wins: int
    losses: int
    scratches: int
    win_rate: float
    expectancy: float
    avg_latency_ms: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "DailySummary":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class PaperState:
    """Complete paper trading state."""

    bankroll: float = 50.0
    peak: float = 50.0
    stake: float = 5.0
    day_start_bankroll: float = 50.0
    current_day: str = ""
    halted: bool = False
    halved_at_200: bool = False
    closed_count: int = 0
    positions: Dict[str, OpenPosition] = field(default_factory=dict)
    trade_history: List[TradeRecord] = field(default_factory=list)
    daily_summaries: List[DailySummary] = field(default_factory=list)
    net_pnls: List[float] = field(default_factory=list)
    cash: float = 50.0
    last_updated: str = ""
    profile: str = ""
    budget_window_start: float = 0.0
    entries_this_window: int = 0
    watched_market_id: str = ""
    watched_score: float = 0.0
    # 0 means an older file that was opened on the $50 book.
    starting_bankroll: float = 0.0
    resting_orders: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bankroll": self.bankroll,
            "peak": self.peak,
            "stake": self.stake,
            "day_start_bankroll": self.day_start_bankroll,
            "current_day": self.current_day,
            "halted": self.halted,
            "halved_at_200": self.halved_at_200,
            "closed_count": self.closed_count,
            "positions": {k: v.to_dict() for k, v in self.positions.items()},
            "trade_history": [t.to_dict() for t in self.trade_history],
            "daily_summaries": [s.to_dict() for s in self.daily_summaries],
            "net_pnls": self.net_pnls,
            "cash": self.cash,
            "last_updated": self.last_updated,
            "profile": self.profile,
            "budget_window_start": self.budget_window_start,
            "entries_this_window": self.entries_this_window,
            "watched_market_id": self.watched_market_id,
            "watched_score": self.watched_score,
            "starting_bankroll": self.starting_bankroll,
            "resting_orders": list(self.resting_orders),
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "PaperState":
        positions = {
            k: OpenPosition.from_dict(v) for k, v in d.get("positions", {}).items()
        }
        trade_history = [TradeRecord.from_dict(t) for t in d.get("trade_history", [])]
        daily_summaries = [
            DailySummary.from_dict(s) for s in d.get("daily_summaries", [])
        ]
        return cls(
            bankroll=d.get("bankroll", 50.0),
            peak=d.get("peak", 50.0),
            stake=d.get("stake", 5.0),
            day_start_bankroll=d.get("day_start_bankroll", 50.0),
            current_day=d.get("current_day", ""),
            halted=d.get("halted", False),
            halved_at_200=d.get("halved_at_200", False),
            closed_count=d.get("closed_count", 0),
            positions=positions,
            trade_history=trade_history,
            daily_summaries=daily_summaries,
            net_pnls=d.get("net_pnls", []),
            cash=float(d.get("cash", d.get("bankroll", 50.0))),
            last_updated=d.get("last_updated", ""),
            profile=d.get("profile", ""),
            budget_window_start=float(d.get("budget_window_start", 0.0)),
            entries_this_window=int(d.get("entries_this_window", 0)),
            watched_market_id=d.get("watched_market_id", ""),
            watched_score=float(d.get("watched_score", 0.0)),
            starting_bankroll=float(d.get("starting_bankroll") or 0.0),
            resting_orders=[
                item for item in (d.get("resting_orders") or []) if isinstance(item, dict)
            ],
        )


def _ensure_dir(state_dir: Path) -> None:
    """Create state directory if needed."""
    state_dir.mkdir(parents=True, exist_ok=True)


def state_file_exists(state_dir: Optional[Path] = None) -> bool:
    """True when this profile already has a paper wallet on disk."""
    if state_dir is None:
        state_dir = DEFAULT_STATE_DIR
    return (state_dir / STATE_FILE).is_file()


def archive_profile_state(state_dir: Path) -> Optional[Path]:
    """Move the paper wallet into ``archive/<timestamp>/`` and leave the mode files.

    ``live_mode.json``, ``live_state.json``, and a ``HALT`` file stay put.
    Returns the archive directory, or None when there was nothing to move.
    """
    if not state_dir.is_dir():
        return None
    movable = [
        name
        for name in (
            STATE_FILE,
            TRADE_LOG_FILE,
            DAILY_SUMMARY_FILE,
            "shadow_log.jsonl",
            "shadow.jsonl",
            "session.json",
        )
        if (state_dir / name).is_file()
    ]
    if not movable:
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = state_dir / "archive" / stamp
    suffix = 0
    while dest.exists():
        suffix += 1
        dest = state_dir / "archive" / ("%s-%d" % (stamp, suffix))
    dest.mkdir(parents=True)
    for name in movable:
        source = state_dir / name
        source.replace(dest / name)
    return dest


def load_state(state_dir: Optional[Path] = None) -> PaperState:
    """Load state from disk, or return fresh state if none exists."""
    if state_dir is None:
        state_dir = DEFAULT_STATE_DIR
    state_path = state_dir / STATE_FILE

    if not state_path.exists():
        state = PaperState()
        state.current_day = date.today().isoformat()
        return state

    try:
        with open(state_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return PaperState.from_dict(data)
    except (json.JSONDecodeError, OSError):
        state = PaperState()
        state.current_day = date.today().isoformat()
        return state


def save_state(state: PaperState, state_dir: Optional[Path] = None) -> None:
    """Save state to disk."""
    if state_dir is None:
        state_dir = DEFAULT_STATE_DIR
    _ensure_dir(state_dir)

    state.last_updated = datetime.now(timezone.utc).isoformat()
    state_path = state_dir / STATE_FILE

    temp_path = state_path.with_suffix(".tmp")
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(state.to_dict(), f, indent=2)
    temp_path.replace(state_path)


def append_trade_log(
    trade: TradeRecord,
    state_dir: Optional[Path] = None,
) -> None:
    """Append a trade to the human-readable log."""
    if state_dir is None:
        state_dir = DEFAULT_STATE_DIR
    _ensure_dir(state_dir)

    log_path = state_dir / TRADE_LOG_FILE
    pnl_sign = "+" if trade.net_pnl >= 0 else ""
    slip = trade.entry_slippage_cost + trade.exit_slippage_cost
    line = (
        f"{trade.exit_ts} | {trade.venue}:{trade.market_id} | "
        f"{trade.side} {trade.shares:.2f} @ {trade.entry_price:.4f} -> "
        f"{trade.exit_price:.4f} | {pnl_sign}${trade.net_pnl:.2f} | "
        f"fees=${trade.fees:.2f} slip=${slip:.2f} | "
        f"{trade.exit_reason}"
    )
    if trade.decision_latency_ms is not None:
        line += f" | latency={trade.decision_latency_ms:.0f}ms"
    line += "\n"

    with open(log_path, "a", encoding="utf-8") as f:
        f.write(line)


def save_daily_summary(
    summary: DailySummary,
    state_dir: Optional[Path] = None,
) -> None:
    """Save or update daily summary."""
    if state_dir is None:
        state_dir = DEFAULT_STATE_DIR
    _ensure_dir(state_dir)

    summary_path = state_dir / DAILY_SUMMARY_FILE

    summaries: List[Dict[str, Any]] = []
    if summary_path.exists():
        try:
            with open(summary_path, "r", encoding="utf-8") as f:
                summaries = json.load(f)
        except (json.JSONDecodeError, OSError):
            pass

    updated = False
    for i, s in enumerate(summaries):
        if s.get("date") == summary.date:
            summaries[i] = summary.to_dict()
            updated = True
            break

    if not updated:
        summaries.append(summary.to_dict())

    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(summaries, f, indent=2)


def compute_daily_summary(
    state: PaperState,
    day: str,
    starting_bankroll: float,
) -> DailySummary:
    """Compute summary for a given day from trade history."""
    day_trades = [t for t in state.trade_history if t.exit_ts.startswith(day)]

    if not day_trades:
        return DailySummary(
            date=day,
            starting_bankroll=starting_bankroll,
            ending_bankroll=state.bankroll,
            pnl=0.0,
            trades=0,
            wins=0,
            losses=0,
            scratches=0,
            win_rate=0.0,
            expectancy=0.0,
        )

    pnl = sum(t.net_pnl for t in day_trades)
    wins = sum(1 for t in day_trades if t.net_pnl > 0)
    losses = sum(1 for t in day_trades if t.net_pnl < 0)
    scratches = sum(1 for t in day_trades if t.net_pnl == 0)
    total = len(day_trades)

    win_rate = wins / max(1, wins + losses)
    expectancy = pnl / total if total > 0 else 0.0

    latencies = [t.decision_latency_ms for t in day_trades if t.decision_latency_ms]
    avg_latency = sum(latencies) / len(latencies) if latencies else None

    return DailySummary(
        date=day,
        starting_bankroll=starting_bankroll,
        ending_bankroll=state.bankroll,
        pnl=pnl,
        trades=total,
        wins=wins,
        losses=losses,
        scratches=scratches,
        win_rate=win_rate,
        expectancy=expectancy,
        avg_latency_ms=avg_latency,
    )
