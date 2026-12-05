"""Adaptive stake for the paper bankroll.

The stored size changes only inside ``record_close``. ``decide`` reads that
size and applies the hard caps, so calling it twice cannot compound a raise.

Precedence on each closed trade
--------------------------------
1. Apply net P&L (gross minus fees) to the bankroll and update the peak.
2. If the bankroll is at least 20% under its peak, reset the stored size to
   the base stake ($5). This outranks raise, cut, and the $200 halve.
3. Otherwise, with fewer than 20 closed trades, leave the stored size alone.
4. With 20 or more, use the last 20 nets:
   - cut 50% (floor $2) after two straight losses, or when expectancy is
     zero or negative. A cut outranks a raise when both could apply.
   - otherwise raise 25% when expectancy is positive and the last three
     nets sum to more than zero. Cap that result at half-Kelly times the
     current bankroll. A half-Kelly cap under the $2 floor is kept; the
     floor belongs to the cut.
   - if neither rule fires, hold the stored size.
5. The first time a close carries the bankroll from below $200 to $200 or
   more, halve the stored size once and then apply the $2 floor. Later
   closes do not halve again. An account that already starts at $200 is
   treated as past that event. A drawdown reset on the same close restores
   $5 after the halve.
6. Halt for the rest of the day when the day's loss reaches 40% of the
   bankroll at the day start. The halt latches until ``roll_day``. The
   order size is then zero. The stored size is left for the next day.

Every recommendation is also capped at 25% of the current bankroll and is
never allowed to spend the whole bankroll. That cap outranks the $2 floor.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Sequence

from velocity.config import SizingConfig

REASON_BASE = "base"
REASON_WARMUP = "warmup"
REASON_RAISED = "raised"
REASON_CUT = "cut"
REASON_HOLD = "hold"
REASON_DRAWDOWN = "drawdown_reset"
REASON_HALVED = "halved_at_200"
REASON_KELLY_CAP = "kelly_cap"
REASON_POSITION_CAP = "position_cap"
REASON_DAILY_HALT = "daily_halt"
REASON_NO_BANKROLL = "no_bankroll"
REASON_ALL_IN = "all_in_blocked"


def half_kelly_fraction(net_pnls: Sequence[float]) -> Optional[float]:
    """Half of the classic Kelly fraction for a sample of net P&Ls.

    Scratches (exactly zero) stay out of the win rate and the payoff ratio.
    Returns None when the sample has no win or no loss, so the caller does
    not invent a cap. Returns 0 when the formula is not positive.
    """
    wins = [pnl for pnl in net_pnls if pnl > 0.0]
    losses = [pnl for pnl in net_pnls if pnl < 0.0]
    if not wins or not losses:
        return None
    win_rate = len(wins) / float(len(wins) + len(losses))
    average_win = sum(wins) / float(len(wins))
    average_loss = abs(sum(losses) / float(len(losses)))
    if average_loss == 0.0:
        return None
    payoff = average_win / average_loss
    kelly = win_rate - (1.0 - win_rate) / payoff
    if kelly <= 0.0:
        return 0.0
    return 0.5 * kelly


@dataclass(frozen=True)
class ClosedTradeRecord:
    gross_pnl: float
    fees: float
    net_pnl: float


@dataclass(frozen=True)
class SizeDecision:
    size: float
    allowed: bool
    reason: str
    stored_size: float
    bankroll: float
    peak: float
    expectancy: Optional[float]
    halted: bool
    closed_trades: int


class AdaptiveSizer:
    """Paper stake that starts at $5 on a $50 bankroll and then adapts."""

    def __init__(self, config: Optional[SizingConfig] = None) -> None:
        self.config = config if config is not None else SizingConfig()
        self.bankroll = float(self.config.starting_bankroll)
        self.peak = self.bankroll
        self.day_start = self.bankroll
        self.size = float(self.config.base_size)
        self.halted = False
        # Already at the threshold: the one-time halve is in the past.
        self._halved_at_200 = self.bankroll >= self.config.bankroll_halve_at
        self._last_adjustment = REASON_BASE
        self._trades: List[ClosedTradeRecord] = []

    @property
    def halved_for_bankroll(self) -> bool:
        return self._halved_at_200

    @property
    def closed_count(self) -> int:
        return len(self._trades)

    def nets(self) -> List[float]:
        return [trade.net_pnl for trade in self._trades]

    def expectancy(self) -> Optional[float]:
        """Mean net P&L of the last ``window`` closes, after fees.

        Returns None until the window is full, because the raise and cut
        rules wait for that sample.
        """
        if len(self._trades) < self.config.window:
            return None
        window = self.nets()[-self.config.window :]
        return sum(window) / float(len(window))

    def record_close(self, gross_pnl: float, fees: float = 0.0) -> SizeDecision:
        """Book one closed trade and adapt the stored size at most once."""
        if not math.isfinite(gross_pnl) or not math.isfinite(fees):
            raise ValueError("pnl and fees must be finite")
        if fees < 0.0:
            raise ValueError("fees cannot be negative")

        net = gross_pnl - fees
        previous = self.bankroll
        self.bankroll = previous + net
        if self.bankroll > self.peak:
            self.peak = self.bankroll
        self._trades.append(ClosedTradeRecord(gross_pnl, fees, net))

        already_halted = self.halted
        if self._in_drawdown():
            self.size = float(self.config.base_size)
            self._last_adjustment = REASON_DRAWDOWN
        elif not already_halted and len(self._trades) >= self.config.window:
            self._raise_or_cut()
        elif not already_halted:
            self._last_adjustment = REASON_WARMUP

        if not already_halted:
            self._maybe_halve(previous)
        if self._in_drawdown():
            self.size = float(self.config.base_size)
            self._last_adjustment = REASON_DRAWDOWN

        self._refresh_halt()
        return self.decide()

    def roll_day(self) -> SizeDecision:
        """Start a new day from the current bankroll and clear the halt."""
        self.day_start = self.bankroll
        self.halted = False
        return self.decide()

    def decide(self) -> SizeDecision:
        """Recommended order size. Does not change stored state."""
        expectancy = self.expectancy()
        closed = len(self._trades)
        if self.bankroll <= 0.0:
            return self._decision(0.0, False, REASON_NO_BANKROLL, expectancy, closed)
        if self.halted:
            return self._decision(0.0, False, REASON_DAILY_HALT, expectancy, closed)

        order = self.size
        reason = self._last_adjustment
        cap = self.bankroll * self.config.max_position_pct
        if order > cap:
            order = cap
            reason = reason + "+" + REASON_POSITION_CAP
        if order <= 0.0:
            return self._decision(0.0, False, reason, expectancy, closed)
        if order >= self.bankroll:
            return self._decision(0.0, False, REASON_ALL_IN, expectancy, closed)
        return self._decision(order, True, reason, expectancy, closed)

    def _decision(
        self,
        size: float,
        allowed: bool,
        reason: str,
        expectancy: Optional[float],
        closed: int,
    ) -> SizeDecision:
        return SizeDecision(
            size=size,
            allowed=allowed,
            reason=reason,
            stored_size=self.size,
            bankroll=self.bankroll,
            peak=self.peak,
            expectancy=expectancy,
            halted=self.halted,
            closed_trades=closed,
        )

    def _in_drawdown(self) -> bool:
        if self.peak <= 0.0:
            return False
        drop = (self.peak - self.bankroll) / self.peak
        return drop >= self.config.drawdown_reset_pct

    def _day_loss_fraction(self) -> float:
        if self.day_start <= 0.0:
            return 0.0
        return (self.day_start - self.bankroll) / self.day_start

    def _refresh_halt(self) -> None:
        if self._day_loss_fraction() >= self.config.daily_halt_pct:
            self.halted = True

    def _raise_or_cut(self) -> None:
        window = self.nets()[-self.config.window :]
        mean = sum(window) / float(len(window))
        last_two_losses = (
            self._trades[-1].net_pnl < 0.0 and self._trades[-2].net_pnl < 0.0
        )
        last_three_positive = sum(self.nets()[-3:]) > 0.0

        if last_two_losses or mean <= 0.0:
            self.size = max(self.config.size_floor, self.size * self.config.cut_factor)
            self._last_adjustment = REASON_CUT
            return

        if mean > 0.0 and last_three_positive:
            raised = self.size * self.config.raise_factor
            fraction = half_kelly_fraction(window)
            if fraction is None:
                self.size = raised
                self._last_adjustment = REASON_RAISED
            else:
                kelly_cap = fraction * self.bankroll
                if kelly_cap < raised:
                    self.size = max(0.0, kelly_cap)
                    self._last_adjustment = REASON_KELLY_CAP
                else:
                    self.size = raised
                    self._last_adjustment = REASON_RAISED
            return

        self._last_adjustment = REASON_HOLD

    def _maybe_halve(self, previous_bankroll: float) -> None:
        threshold = self.config.bankroll_halve_at
        if self._halved_at_200:
            return
        if previous_bankroll < threshold <= self.bankroll:
            self._halved_at_200 = True
            if self.size > 0.0:
                self.size = max(self.config.size_floor, self.size * 0.5)
            self._last_adjustment = REASON_HALVED
