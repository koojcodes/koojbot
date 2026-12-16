# Velocity

Paper swing trading for liquid, fast-moving live sports markets on Kalshi and Polymarket. The edge is reacting to live game information and odds moves faster than a person can. **Real orders stay off** until you arm one profile. See [docs/LIVE_TRADING.md](../docs/LIVE_TRADING.md).

The existing `bot/` NFL engine is untouched. Nothing in this folder is wired into `start.sh`.

## Quick Start

```bash
# Install dependencies (httpx is required for live feeds)
pip install httpx

# One dry cycle for every profile, on one shared scan
python -m velocity run --once --profile all

# Run all five paper wallets until Ctrl+C
python -m velocity run --paper --profile all

# Or the same launcher
python -m velocity.scripts.run_all

# One profile only
python -m velocity run --paper --profile sniper

# Compare the wallets
python -m velocity scoreboard
python -m velocity scoreboard --json
```

## Hard Rules

- Paper fills are the default. `VelocityConfig` and `PaperBroker` still reject `paper_only=False`.
- A per-profile live switch exists and ships off. It talks only to the Polymarket US REST API. International Polymarket order SDKs are not imported. Keys are not read from the repo. `run --paper` ignores live mode.
- Buys walk the asks and sells walk the bids. A thin or missing ladder pays the top of that side plus the liquidity penalty in `docs/FILLS_AND_FEES.md`. A side with no price is refused. Marks used for the exit decision stay on the touch.
- A position comes off on a momentum reversal, at the end of the trade window, or on a hard stop. It is not held to resolution. `every15` uses a 30-minute hard cap instead of the adaptive window, ignores a reversal for the first 90 seconds, and still obeys the hard stop immediately.
- Adaptive profiles still cap one trade at 25% of the bankroll. `halfwallet` is the exception and bets 50% of current cash, still strictly under 100%. A profile never spends the whole bankroll.

## Strategy

Trade liquid sports contracts while the game is live. Rank candidates by book depth, volume, and intraday price velocity, and skip stale or long-dated markets such as elections. Score whoever survives on the sweet spot between hit probability and expected swing return.

The default trade window is 15 minutes. It tightens toward 5 minutes when the live tape is fast, and it widens toward 30 minutes when the market is quiet.

Start at $5 a trade on a $50 paper bankroll. The goal is profit, with a daily scoreboard of $50 to $200. That scoreboard does not stop trading. Reaction latency (decision time minus the market-move time) is how the speed edge is measured.

### Sizing Precedence

The stored stake changes only when a trade closes. Reading the current size does not compound it.

1. Net P&L is the cash result: fill prices (so the book walk or the penalty is already in them) minus taker fees. That net updates the bankroll and the peak.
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

A candidate is dropped, in this order, when the venue is not Kalshi, Polymarket, or Polymarket US, the category is election or politics, resolution is more than 24 hours away (or unknown and the game is not live), the quote is older than 90 seconds, depth is under $250 or volume is under $1,000, absolute velocity is under 0.005 per minute, hit probability is outside `(0, 1]`, or expected return is not positive.

What remains is ranked by depth, volume, and velocity. The top 10 go to the sweet-spot score. That score is the product of two Gaussians, one on hit probability and one on expected swing return. The default peak is a 62% hit and a 12% return, where the score is 1. A heavy favorite with almost no payoff, and a longshot with a huge payoff, both score worse. The shortlist is then sorted by that score.

`hit_probability` is the chance the swing works. `expected_return` is the fractional gain if it does, not the payoff of holding to resolution.

### Exits and the Window

Exit priority is hard stop, then reversal, then the window. A long reversal is a turn down from the local peak by the retrace threshold. A short reversal is a turn up from the local trough by that threshold. A print that is still the extreme has not turned.

The hard stop and the retrace distance are scaffold defaults (15% of cost, and 0.03 in price). The spec requires both exits and does not name the figures. Liquidity floors, the 24-hour horizon, and the sweet-spot centers are scaffold defaults too. Named stake, bankroll, window, halt, and Kelly rules are the spec.

## Profiles

Five paper experiments share each scan and keep separate $50 wallets. State for a profile lives in `~/.velocity/<profile>/` (`paper_state.json`, `trades.log`, `daily_summary.json`). A pre-profile `~/.velocity/paper_state.json` is copied into `every15` on first use and left where it was.

The window is a budget, not a timer. A profile trades when its setup shows up, and skips the window when nothing qualifies. Clock windows are aligned to unix time. Thresholds are the fields on each `ProfileSpec`. Drop a `thresholds.json` into that profile's directory to override them; `name` and `paper_only` stay locked. A bad overlay is ignored.

| Profile | Budget | What it does |
| --- | --- | --- |
| `every15` | 1 trade / 15 min cap | High-conviction only. Sweet-spot score at least 0.85, a sustained rise (3 prints over at least 60 seconds, not one tick), book depth at least $5,000, volume at least $10,000, spread at most 0.025, velocity at least 0.01 per minute, quote younger than 45 seconds, and both sides of the book strictly inside 0.10 and 0.90. Sit out when nothing clears. Adaptive size. Hold up to 30 minutes while the thesis is intact; hard stop still exits immediately. |
| `five30` | 5 trades / 30 min | One new name per cycle, adaptive size, up to five open. |
| `halfwallet` | 1 trade / 60 min | Half of current cash on the single best name. A score of 0.80 or better is taken immediately; otherwise the best name seen in the hour is taken in the last five minutes. A 20% drawdown bets the $5 base stake instead of half the wallet. |
| `sniper` | 1 trade / 15 min | Top sweet-spot score at least 0.80, and either a sharp velocity (0.03 per minute) or a live game that just started or just changed score. Adaptive size times 2, still inside the 25% cap. |
| `fade` | 1 trade / 15 min | A move of 0.06 or more over 3 minutes is faded: up is shorted, down is bought. Exit on a 40% retrace of that move, a momentum turn, a 15% hard stop, or the 15-minute hold. |

Every profile keeps the hard stop, the momentum-reversal exit, and the drawdown brake (20% off the peak resets the adaptive stake; a 40% day loss halts new trades). `halfwallet` uses the halt and, while the 20% drawdown is open, the $5 stake instead of a half-wallet bet.

```bash
python -m velocity run --paper --profile every15
python -m velocity run --paper --profile all
python -m velocity run --once --profile fade
python -m velocity scoreboard
python -m velocity scoreboard --json
python -m velocity status --profile five30
python -m velocity history --profile halfwallet
```

`scoreboard` prints bankroll, P&L in dollars and percent versus the $50 start, trade count, win rate, expectancy, max drawdown, total fees, total slippage, and open positions, best bankroll first. Bankroll, P&L, and expectancy use `net_pnl`. `--json` writes `~/.velocity/scoreboard.json` with `total_fees` and `total_slippage` on each profile.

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

# Preview fees and a conservative slippage estimate on stored trades
python -m velocity.scripts.reprice_history
python -m velocity.scripts.reprice_history --apply
```

## BTC 15-minute lead and US arb scan

These two runners are paper and read-only. They are not part of `--profile all`, and `btc15m_lead` cannot be armed with `live enable`. Neither one imports an order client.

`btc15m_lead` reads Polymarket US 15-minute BTC up/down markets from the public gateway and a public BTC spot print (Coinbase, then Kraken, then Binance, then CF Benchmarks). Each scan appends a JSON line to `~/.velocity/btc15m_lead/shadow.jsonl` with the window open, seconds left, lead in basis points, and the Yes book's best bid, best ask, and 3-cent depth. When the lead is at least 5 bps and at least 5 minutes remain, it rests a buy 1 cent inside a fair estimate, for 25 seconds, capped at 10 percent of the visible 3-cent ask depth. The fill, if the ask later trades through the limit, pays no maker fee. There is no hard stop and no exit into the book. At the window close the paper position settles at $1 or $0. A flat print pays Up.

```bash
python -m velocity run --once --profile btc15m_lead
python -m velocity run --paper --profile btc15m_lead
python -m velocity status --profile btc15m_lead
```

`arb-scan` checks multi-outcome Polymarket US events (sports game winners, crypto price-range buckets, and any event marked mutually exclusive, including weather). Buy-all is the sum of best asks under $1. Sell-all is the sum of best bids over $1. Both are net of the US taker fee on every leg, and the size is the thinnest leg's shares within 3 cents of the touch. Positive nets are appended to `~/.velocity/us_arb_scan/opportunities.jsonl`. Nothing is ordered.

```bash
python -m velocity arb-scan --once
python -m velocity arb-scan --loop --interval 30
```

## Shadow liquidity log

`liquidity-log` is off until you start it. It reads Polymarket US public books for sports game-winners that are in play (college football and other sports) and appends one JSON line per market. It does not place orders, fund a wallet, import an order client, or change position or loss limits. `--live` is refused.

Each line has the time, symbol, sport, league, game score and period when the gateway sends them, best bid, best ask, size at the touch, the book ladder (capped at 40 levels per side, with full share and dollar totals), cumulative shares traded, dollars traded, open interest, and the long and short prices. `shares_traded_delta` is the change in cumulative shares since the previous line for that market and source. The first line after a start has a null delta. Restarting continues the difference from the last line.

The book is where depth and dollars come from. The best-bid/offer read has no ladder and no dollar volume; its depth fields are stored raw next to the ladder and are not used as the touch size. Price history has no size. The trades endpoints are not called.

Shadow signals for the candidate underdog rule (any time left, buy at or below 40%, sell after a 5 cent rise within 5 minutes) go to a second file when a side crosses that level. They record the liquidity snapshot from that poll and `filled: false`. A game clock is not required for this rule. One shadow trade per market. No order is sent.

```bash
python -m velocity liquidity-log --shadow --once
python -m velocity liquidity-log --shadow
python -m velocity liquidity-log --shadow --interval 20 --state-dir ~/.velocity
```

Snapshots: `~/.velocity/liquidity/snapshots.jsonl`. Signals: `~/.velocity/liquidity/shadow.jsonl`.

## Data Feeds

The system fetches live data from public APIs (no authentication required for reads):

| Feed | Source | Data |
| --- | --- | --- |
| Polymarket | Gamma API + CLOB | Active markets, orderbooks |
| Kalshi | Public API | Open markets, orderbooks |
| ESPN | Scoreboard API | Live NFL, NBA games |
| Polymarket US BTC 15m | gateway.polymarket.us | Up/down windows and books |
| BTC spot | Coinbase, Kraken, Binance, CF Benchmarks | Public last price, no key |

Feeds handle rate limits and transient failures with exponential backoff.

## State Persistence

Each profile persists to `~/.velocity/<profile>/`:

- `paper_state.json` - Bankroll, positions, sizing state, window budget
- `trades.log` - Human-readable trade log
- `daily_summary.json` - Per-day P&L summaries
- `thresholds.json` - Optional overrides for that profile's knobs

`python -m velocity scoreboard --json` writes `~/.velocity/scoreboard.json`. State survives restarts. To reset one wallet, delete that profile directory. A legacy `~/.velocity/paper_state.json` from the single-wallet build is copied into `every15` once and is not deleted.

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
  signals/conviction.py   every15 high-conviction gates
  signals/exits.py        stop, reversal, window
  paper_broker/broker.py  cash ledger
  paper_broker/impact.py  book walk and liquidity penalty
  fees.py                 Kalshi and Polymarket taker fees
  metrics/performance.py  P&L, expectancy, latency
  engine/window.py        15-minute adaptive window
  engine/loop.py          main trading loop
  engine/runner.py        shared scan across profiles
  profiles.py             every15, five30, halfwallet, sniper, fade
  scoreboard.py           cross-profile comparison
  considering.py          why a name was not taken
  publish.py              scoreboard upload for the dashboard
  feeds/base.py           feed protocols
  feeds/polymarket.py     Polymarket Gamma + CLOB
  feeds/polymarket_us.py  Polymarket US gateway, including BTC 15m
  feeds/btc_spot.py       public BTC spot with fallbacks
  feeds/kalshi.py         Kalshi public API
  feeds/sports.py         ESPN scoreboard
  signals/btc15m_lead.py  paper BTC 15m lead logger and passive limits
  arb.py                  read-only US cross-outcome scan
  liquidity.py            shadow-only US in-play liquidity log
  persistence/store.py    JSON state persistence
  live/                    Polymarket US orders, off until `live enable`
  scripts/reprice_history.py  fees and slippage on stored trades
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
| Five isolated paper profiles | Implemented |
| Shared-scan runner and scoreboard | Implemented |

## Running the Paper Soak

```bash
pip install httpx
python -m velocity run --once --profile all
python -m velocity run --paper --profile all
python -m velocity scoreboard
python -m velocity status --profile every15
```

`--once --profile all` pulls public Polymarket and Kalshi sports books once, prints the ranked shortlist, and lets each profile paper-trade from that scan. `--paper --profile all` repeats that every 30 seconds. Each wallet lands in `~/.velocity/<profile>/`. A restart reloads that profile's cash, open positions, and sizer. `every15` will not stack a second trade inside the same 15-minute cap, and it leaves the cap unused when the scan has no high-conviction setup.

The book is long-only. It buys the outcome whose recent public prints are rising (the other side of a two-outcome market when the first outcome is falling). Velocity is the price change per minute over the last 5 minutes of public prints, or 15 minutes when the 5-minute tape is flat. Hit probability and expected swing return are paper heuristics from that speed and the adaptive window. They are not the payoff of holding to resolution. The scanner, sizer, and exit rules are unchanged.

## Known Gaps

- Polling only. There is no WebSocket, so reaction time includes the poll interval plus however old the latest public print is.
- ESPN is used to mark a candidate live when a team name matches a game in progress. Score changes do not yet adjust the signal.
- Kalshi's `close_time` is a settlement buffer that can sit days after the game. The feed uses the game date in the ticker instead, and only keeps games whose ticker date is today. The scanner still drops anything more than 24 hours from that estimated end.
- `every15`, `sniper`, `halfwallet`, and `fade` hold one position. `five30` holds up to five. A market that leaves the feed is closed at the last print when its hold ends, so a vanished quote does not block the next entry.
- `fade` shorts are paper inventory inside this process. They are not orders on a venue.
- Live orders are off until `live enable` and a later `run --live`. `run --paper` stays paper even if a mode file says live. The path is Polymarket US only. `py-clob-client`, `eth_account`, `web3`, and `kalshi_python` are not imported. Paper still reads international Polymarket and Kalshi books; those fills do not qualify the gate.

## Tests

From the repo root, on Python 3.9 or newer:

```bash
pip install httpx pytest pytest-asyncio
python -m pytest velocity/tests -q
```

Tests use recorded fixtures and do not open sockets. `httpx` is imported by the feed modules and is not required for the parser tests.

## Safety

- **Paper by default**: `paper_only=True` stays locked on the config, the sizer, and the paper broker.
- **Live is a separate switch**: `python -m velocity live enable <profile>` after the paper gate. It does not send an order. `run --paper` ignores live mode. Real orders start with `run --live --profile <profile>`. See `docs/LIVE_TRADING.md`.
- **No order SDKs**: py-clob-client, eth_account, and kalshi_python are not imported.
- **Keys stay out of the repo**: Polymarket US credentials load from the Keychain or the environment only when a profile goes live.
- **Read-only feeds**: Public market data for the scanner is separate from order placement.
