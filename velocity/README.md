# Velocity

Paper swing trading for liquid, fast-moving live sports markets on Kalshi and Polymarket. The edge is reacting to live game information and odds moves faster than a person can. This package is a clean scaffold. It does not place live orders.

The existing `bot/` NFL engine is untouched. Nothing in this folder is wired into `start.sh`.

## Hard rules

- Paper fills only. Constructors reject `paper_only=False`.
- No live order path, no exchange SDK, no API keys, no network calls.
- Buys pay the best ask. Sells hit the best bid. Marks use the bid.
- A position comes off on a momentum reversal, at the end of the trade window, or on a hard stop. It is not held to resolution.
- One trade is at most 25% of the bankroll, and it never spends the whole bankroll.

## Strategy

Trade liquid sports contracts while the game is live. Rank candidates by book depth, volume, and intraday price velocity, and skip stale or long-dated markets such as elections. Score whoever survives on the sweet spot between hit probability and expected swing return.

The default trade window is 15 minutes. It tightens toward 5 minutes when the live tape is fast, and it widens toward 30 minutes when the market is quiet.

Start at $5 a trade on a $50 paper bankroll. The goal is profit, with a daily scoreboard of $50 to $200. That scoreboard does not stop trading. Reaction latency (decision time minus the market-move time) is how the speed edge is measured.

### Sizing precedence

The stored stake changes only when a trade closes. Reading the current size does not compound it.

1. Net P&L is gross minus fees. That net updates the bankroll and the peak.
2. A bankroll at least 20% under its peak resets the stored stake to $5. This outranks a raise, a cut, and the $200 halve.
3. With fewer than 20 closed trades, the stake stays where it is (it starts at $5).
4. After 20 closes, the rules use the last 20 nets:
   - Cut 50%, with a $2 floor, after two straight losses or when expectancy is zero or negative. Two straight losses cut even if the last three trades are still net positive.
   - Otherwise raise 25% when expectancy is positive and the last three nets sum to more than zero. Cap that result at half-Kelly times the current bankroll.
   - If neither fires, hold the stake.
5. The first close that carries the bankroll from below $200 to $200 or more halves the stake once, then applies the $2 floor. Later closes do not halve again. An account created already at $200 is treated as past that event. A drawdown reset on the same close restores $5.
6. A day that loses 40% of its starting bankroll halts new trades until `roll_day`. The halt stays on even if a later close earns some back.

Expectancy is the mean net P&L of the window. Half-Kelly is `0.5 * (W - (1 - W) / R)` on the non-zero nets in that window. Scratches stay in the expectancy mean and stay out of the Kelly ratio. If the window has no win or no loss, there is no Kelly cap. A Kelly cap under $2 is kept; the $2 floor belongs to the cut. The 25% bankroll cap is applied to the order and can sit under $2.

### Scanner

A candidate is dropped, in this order, when the venue is not Kalshi or Polymarket, the category is election or politics, resolution is more than 24 hours away (or unknown and the game is not live), the quote is older than 90 seconds, depth is under $250 or volume is under $1,000, absolute velocity is under 0.005 per minute, hit probability is outside `(0, 1]`, or expected return is not positive.

What remains is ranked by depth, volume, and velocity. The top 10 go to the sweet-spot score. That score is the product of two Gaussians, one on hit probability and one on expected swing return. The default peak is a 62% hit and a 12% return, where the score is 1. A heavy favorite with almost no payoff, and a longshot with a huge payoff, both score worse. The shortlist is then sorted by that score.

`hit_probability` is the chance the swing works. `expected_return` is the fractional gain if it does, not the payoff of holding to resolution.

### Exits and the window

Exit priority is hard stop, then reversal, then the window. A long reversal is a turn down from the local peak by the retrace threshold. A short reversal is a turn up from the local trough by that threshold. A print that is still the extreme has not turned.

The hard stop and the retrace distance are scaffold defaults (15% of cost, and 0.03 in price). The spec requires both exits and does not name the figures. Liquidity floors, the 24-hour horizon, and the sweet-spot centers are scaffold defaults too. Named stake, bankroll, window, halt, and Kelly rules are the spec.

## Layout

```
velocity/
  README.md
  __init__.py
  config.py                 paper defaults
  models.py                 books, candidates, prints
  sizing/adaptive.py        stake rules and half-Kelly
  scanner/score.py          sweet-spot score
  scanner/rank.py           filter, rank, shortlist
  signals/momentum.py       momentum and reversal
  signals/exits.py          stop, reversal, window
  paper_broker/broker.py    bid/ask fills and ledger
  metrics/performance.py    P&L, expectancy, latency
  engine/window.py          15-minute adaptive window
  engine/loop.py            loop stub
  feeds/                    sports, Kalshi, Polymarket stubs
  tests/                    unittest, no network
```

## What is implemented

| Piece | State |
| --- | --- |
| Config, including the paper-only lock | Implemented |
| Adaptive sizing and half-Kelly | Implemented |
| Scanner filter, liquidity/velocity rank, sweet spot | Implemented |
| Momentum, reversal, exit priority | Implemented |
| Adaptive trade window | Implemented |
| Paper broker and ledger | Implemented |
| P&L, expectancy, drawdown, reaction latency, daily target band | Implemented |
| Sports, Kalshi, and Polymarket feeds | Stub. Calling them raises `FeedNotWired` |
| `VelocityEngine.step` and `VelocityEngine.run` | Stub. They raise `NotImplementedError` |

The engine, once wired, should pull snapshots from injected feeds, scan, buy the ask when the sizer allows, and sell the bid on the exit rules. It should pass realized nets back to the sizer and record latency. It should not grow an order client.

## Build plan

1. **This tree.** Pure rules, a local paper ledger, and stubs. Unit tests stay offline.
2. **Replay.** Drive the scanner, sizer, and broker from recorded books and game tapes. Still no sockets in tests.
3. **Read-only adapters.** Public Kalshi and Polymarket quotes, plus a sports tape, behind the feed interfaces. Keep those clients out of the unit-test import path.
4. **Paper loop.** Implement `VelocityEngine.step` on those feeds. Measure reaction latency against the move that triggered the decision.
5. **Calibrate.** Adjust the sweet-spot centers, retrace, hard stop, and window from paper results.

Live order placement is out of scope.

## Tests

From the repo root, on Python 3.9 or newer:

```
python -m unittest discover -s velocity/tests -t . -p 'test_*.py'
```

The tests use the standard library only. They do not open sockets.
