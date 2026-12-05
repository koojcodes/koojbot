"""Scoreboard for the paper account.

The daily target is a measurement, not a stop. Stake changes live in the
sizer. Reaction latency is the gap between a market move and our decision,
which is how the speed edge gets proven or disproven.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Sequence

DAILY_TARGET_LOW = 50.0
DAILY_TARGET_HIGH = 200.0


def mean_pnl(net_pnls: Sequence[float]) -> Optional[float]:
    """Arithmetic mean. None when the sample is empty."""
    if not net_pnls:
        return None
    return sum(net_pnls) / float(len(net_pnls))


def daily_target_band(
    day_pnl: float,
    low: float = DAILY_TARGET_LOW,
    high: float = DAILY_TARGET_HIGH,
) -> str:
    """``below``, ``inside``, or ``above`` the $50 to $200 daily goal."""
    if high < low:
        raise ValueError("daily target high must be at least the low")
    if day_pnl < low:
        return "below"
    if day_pnl > high:
        return "above"
    return "inside"


@dataclass(frozen=True)
class ReactionSample:
    """One measured reaction. ``decided_at`` cannot precede ``move_at``."""

    market_id: str
    move_at: datetime
    decided_at: datetime

    def __post_init__(self) -> None:
        if self.decided_at < self.move_at:
            raise ValueError("decision cannot precede the market move")

    @property
    def latency_seconds(self) -> float:
        return (self.decided_at - self.move_at).total_seconds()


class PerformanceBook:
    """Closed-trade P&L and reaction samples. The caller feeds both."""

    def __init__(self) -> None:
        self._nets: List[float] = []
        self._fees: List[float] = []
        self.reactions: List[ReactionSample] = []

    def record_trade(self, net_pnl: float, fees: float = 0.0) -> None:
        if fees < 0.0:
            raise ValueError("fees cannot be negative")
        self._nets.append(net_pnl)
        self._fees.append(fees)

    def record_reaction(
        self,
        market_id: str,
        move_at: datetime,
        decided_at: datetime,
    ) -> ReactionSample:
        sample = ReactionSample(
            market_id=market_id,
            move_at=move_at,
            decided_at=decided_at,
        )
        self.reactions.append(sample)
        return sample

    @property
    def nets(self) -> List[float]:
        return list(self._nets)

    def total_pnl(self) -> float:
        return sum(self._nets)

    def total_fees(self) -> float:
        return sum(self._fees)

    def expectancy(self, window: int = 20) -> Optional[float]:
        if window < 1:
            raise ValueError("window must be at least 1")
        if not self._nets:
            return None
        return mean_pnl(self._nets[-window:])

    def mean_latency_seconds(self) -> Optional[float]:
        if not self.reactions:
            return None
        total = sum(sample.latency_seconds for sample in self.reactions)
        return total / float(len(self.reactions))

    def max_drawdown(self) -> float:
        """Largest peak-to-trough drop of cumulative net P&L."""
        equity = 0.0
        peak = 0.0
        worst = 0.0
        for net in self._nets:
            equity += net
            if equity > peak:
                peak = equity
            drop = peak - equity
            if drop > worst:
                worst = drop
        return worst
