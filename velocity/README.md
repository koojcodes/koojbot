# Velocity

Paper swing trading for liquid, fast-moving live sports markets on Kalshi and Polymarket. The edge is reacting to live game information and odds moves faster than a person can. **This package is paper-only and does not place live orders.**

The existing `bot/` NFL engine is untouched. Nothing in this folder is wired into `start.sh`.

## Quick Start

```bash
# Install dependencies (httpx is required for live feeds)
pip install httpx

# Run a single cycle to test connectivity
python -m velocity run --once

# Run continuous paper trading
python -m velocity run --paper

# Check current state
python -m velocity status

# View trade history
python -m velocity history --limit 50
```

## Hard Rules

- Paper fills only. Constructors reject `paper_only=False`.
- No live order path, no exchange SDK, no API keys for order placement.
- Buys pay the best ask. Sells hit the best bid. Marks use the bid.
- A position comes off on a momentum reversal, at the end of the trade window, or on a hard stop. It is not held to resolution.
- One trade is at most 25% of the bankroll, and it never spends the whole bankroll.

## Strategy

Trade liquid sports contracts while the game is live. Rank candidates by book depth, volume, and intraday price velocity, and skip stale or long-dated markets such as elections. Score whoever survives on the sweet spot between hit probability and expected swing return.

The default trade window is 15 minutes. It tightens toward 5 minutes when the live tape is fast, and it widens toward 30 minutes when the market is quiet.

Start at $5 a trade on a $50 paper bankroll. The goal is profit, with a daily scoreboard of $50 to $200. That scoreboard does not stop trading. Reaction latency (decision time minus the market-move time) is how the speed edge is measured.

### Sizing Precedence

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

### Exits and the Window

Exit priority is hard stop, then reversal, then the window. A long reversal is a turn down from the local peak by the retrace threshold. A short reversal is a turn up from the local trough by that threshold. A print that is still the extreme has not turned.

The hard stop and the retrace distance are scaffold defaults (15% of cost, and 0.03 in price). The spec requires both exits and does not name the figures. Liquidity floors, the 24-hour horizon, and the sweet-spot centers are scaffold defaults too. Named stake, bankroll, window, halt, and Kelly rules are the spec.

## CLI Usage

```bash
# Run once (dry cycle) - fetches live data, scores markets, may paper-trade
python -m velocity run --once

# Run continuous paper loop with 30-second poll interval (default)
python -m velocity run --paper

# Custom poll interval
python -m velocity run --paper --interval 60

# Custom state directory
python -m velocity run --paper --state-dir /path/to/state

# View current state
python -m velocity status

# View trade history
python -m velocity history
python -m velocity history --limit 100
```

## Data Feeds

The system fetches live data from public APIs (no authentication required for reads):

| Feed | Source | Data |
| --- | --- | --- |
| Polymarket | Gamma API + CLOB | Active markets, orderbooks |
| Kalshi | Public API | Open markets, orderbooks |
| ESPN | Scoreboard API | Live NFL, NBA games |

Feeds handle rate limits and transient failures with exponential backoff.

## State Persistence

State is persisted to `~/.velocity/` by default:

- `paper_state.json` - Bankroll, positions, sizing state
- `trades.log` - Human-readable trade log
- `daily_summary.json` - Per-day P&L summaries

State survives restarts. To reset, delete the state directory.

## Layout

```
velocity/
  README.md
  __init__.py
  __main__.py             CLI entry point
  config.py               paper defaults
  models.py               books, candidates, prints
  sizing/adaptive.py      stake rules and half-Kelly
  scanner/score.py        sweet-spot score
  scanner/rank.py         filter, rank, shortlist
  signals/momentum.py     momentum and reversal
  signals/exits.py        stop, reversal, window
  paper_broker/broker.py  bid/ask fills and ledger
  metrics/performance.py  P&L, expectancy, latency
  engine/window.py        15-minute adaptive window
  engine/loop.py          main trading loop
  feeds/base.py           feed protocols
  feeds/polymarket.py     Polymarket Gamma + CLOB
  feeds/kalshi.py         Kalshi public API
  feeds/sports.py         ESPN scoreboard
  persistence/store.py    JSON state persistence
  tests/                   pytest, no network
  tests/fixtures/          recorded API responses
```

## What is Implemented

| Piece | State |
| --- | --- |
| Config, including the paper-only lock | Implemented |
| Adaptive sizing and half-Kelly | Implemented |
| Scanner filter, liquidity/velocity rank, sweet spot | Implemented |
| Momentum, reversal, exit priority | Implemented |
| Adaptive trade window | Implemented |
| Paper broker and ledger | Implemented |
| P&L, expectancy, drawdown, reaction latency, daily target band | Implemented |
| Polymarket feed (Gamma + CLOB) | Implemented |
| Kalshi feed (public API) | Implemented |
| ESPN sports feed | Implemented |
| `VelocityEngine.step` and `VelocityEngine.run` | Implemented |
| State persistence (JSON) | Implemented |
| CLI (`python -m velocity`) | Implemented |

## Running the Paper Soak

```bash
pip install httpx
python -m velocity run --once
python -m velocity run --paper
python -m velocity status
python -m velocity history
```

`--once` pulls public Polymarket and Kalshi sports books, prints the ranked shortlist, and paper-buys the top name when one qualifies and the book is flat. `--paper` repeats that every 30 seconds. State lands in `~/.velocity/` (`paper_state.json`, `trades.log`, `daily_summary.json`). A restart reloads cash, the open position, and the sizer. One position at a time: a second cycle will not stack another trade on top.

The book is long-only. It buys the outcome whose recent public prints are rising (the other side of a two-outcome market when the first outcome is falling). Velocity is the price change per minute over the last 5 minutes of public prints, or 15 minutes when the 5-minute tape is flat. Hit probability and expected swing return are paper heuristics from that speed and the adaptive window. They are not the payoff of holding to resolution. The scanner, sizer, and exit rules are unchanged.

## Known Gaps

- Polling only. There is no WebSocket, so reaction time includes the poll interval plus however old the latest public print is.
- ESPN is used to mark a candidate live when a team name matches a game in progress. Score changes do not yet adjust the signal.
- Kalshi's `close_time` is a settlement buffer that can sit days after the game. The feed uses the game date in the ticker instead, and only keeps games whose ticker date is today. The scanner still drops anything more than 24 hours from that estimated end.
- One open paper position. A market that leaves the feed is sold at the last print when its window ends, so a vanished quote does not block the next entry.
- No live order path. `py-clob-client`, `eth_account`, `web3`, and `kalshi_python` are not imported.

## Tests

From the repo root, on Python 3.9 or newer:

```bash
pip install httpx pytest pytest-asyncio
python -m pytest velocity/tests -q
```

Tests use recorded fixtures and do not open sockets. `httpx` is imported by the feed modules and is not required for the parser tests.

## Safety

- **PAPER ONLY**: The `paper_only=True` constraint is enforced at multiple levels.
- **No order SDKs**: py-clob-client, eth_account, and kalshi_python are not imported.
- **No signing code**: No private keys, no wallet operations.
- **Read-only feeds**: Only public market data endpoints are used.
