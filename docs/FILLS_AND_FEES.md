# Paper fills and fees

Velocity stays paper-only. A fill is a cash debit or credit inside this process. Nothing here signs an order or imports an exchange client. The prices and fees are the ones a marketable order of the same size would have paid on the public book, as of the sources dated below.

Checked 2026-12-05.

## What a fill walks

Buys and covers take the asks, lowest price first. Sells and shorts take the bids, highest price first. That is the book of the outcome being traded. A fade that buys a dump walks asks. A fade that shorts a spike walks bids, and the cover walks asks. The share count walked is the bet: a dollar budget turned into shares at the touch for an entry, or the open share count for an exit.

When those levels cover the whole order, the fill is the volume-weighted price. `depth_source` is `book`. Slippage versus the touch is whatever the walk paid to get past the first level.

When the side has a price but not enough size, the order is not cut down to the visible size and it is not filled at the mid. The whole order is priced at the top of that side plus a penalty:

```
spread = best_ask - best_bid          when both are quoted and the ask is above the bid
spread = 0.01                         otherwise (one tick)
penalty = spread × (order_shares / visible_shares)
penalty is capped at 0.25
buy fill  = min(0.99, touch + penalty)
sell fill = max(0.01, touch - penalty)
```

`order_shares` is the size the budget would have bought at the touch. `depth_source` is `penalty`.

When the side has a price and no size at all, visible depth is treated as 25 shares and the penalty is at least one tick. The same helper prices old trades whose books were never stored:

```
penalty = max(0.01, min(0.25, spread × (shares / 25)))
```

with `spread` of 0.02 when no live spread was saved. A live quote with a wider spread uses that wider spread if it is larger.

When the side has no price and no levels, the fill is refused. The broker logs `refusing paper fill for <market>: no_ask` or `no_bid`. It does not substitute a mid.

Exit decisions still look at the touch (a long is marked on the bid, a short on the ask). Only the fill price changed. Stake rules are unchanged: $5 to start on $50, and one trade still cannot be more than 25% of cash (`halfwallet` remains 50%).

## What gets stored

Each closed trade keeps the old fields and adds:

| Field | Meaning |
| --- | --- |
| `mid_at_entry`, `mid_at_exit` | Average of the bid and the ask at that moment. One missing side uses the side that is there. |
| `fill_entry_price`, `fill_exit_price` | Volume-weighted fill, or the penalized top. |
| `entry_slippage_cost`, `exit_slippage_cost` | Dollars given up versus the mid. Already inside the fill price, so it is not subtracted again. |
| `entry_fee`, `exit_fee` | Taker fee on each order. |
| `fees` | `entry_fee + exit_fee`. |
| `gross_pnl` | Fill-to-fill price result, before fees. |
| `net_pnl` | Cash after fees and after the fill price. `gross_pnl - fees`. |
| `depth_source` | `book` if both legs walked a book that covered the size. `penalty` if either leg used the penalty. |

An older `paper_state.json` that lacks these keys loads them as 0 (and `depth_source` as an empty string).

`python -m velocity scoreboard` and `--json` report `total_fees` and `total_slippage` per profile. Bankroll, P&L, and expectancy are computed from `net_pnl`.

## Kalshi

Sources, read 2026-12-05:

- Fee schedule PDF, last updated and effective July 7, 2026: <https://kalshi.com/docs/kalshi-fee-schedule.pdf>
- Fee schedule page: <https://kalshi.com/fee-schedule>
- Help center “Fees”, April 19, 2026: <https://help.kalshi.com/en/articles/13823805-fees>
- Live series records: `GET https://api.elections.kalshi.com/trade-api/v2/series/{ticker}`

The PDF states the general taker fee as

```
fees = round up(M × 0.07 × C × P × (1−P))
```

and the maker fee as

```
fees = round up(M × 0.0175 × C × P × (1−P))
```

`P` is the contract price in dollars, `C` is contracts, and `M` is the series multiplier. The default taker multiplier is 1. The default maker multiplier is 0, so a resting order on an ordinary series pays nothing. Maker fees are charged only if that resting order actually trades.

The PDF’s “round up” sentence says the fee plus the position cost is rounded to a centicent. The general fee table in the same PDF does not match that reading. It matches ceiling the fee itself to the next cent, which is also the rule in the older CFTC filing of the schedule. This code follows the table:

| Contracts | Price | Raw taker fee (M = 1) | Charged |
| --- | --- | --- | --- |
| 1 | $0.50 | $0.0175 | $0.02 |
| 100 | $0.50 | $1.75 | $1.75 |
| 100 | $0.05 | $0.3325 | $0.34 |
| 100 | $0.10 | $0.63 | $0.63 |
| 100 | $0.30 | $1.47 | $1.47 |

A maker with `M = 1` on 100 contracts at $0.50 is `ceil($0.4375) = $0.44`. `M = 0` is $0. There is no settlement fee.

Paper orders cross, so they pay the taker formula. `C` may be fractional because the stake is a dollar budget. The ceiling is unchanged.

The five sports series this package reads, from the public series endpoint on 2026-12-05. All five are `quadratic_with_maker_fees`, so the maker schedule uses the same multiplier as the taker schedule:

| Series | `fee_multiplier` |
| --- | --- |
| `KXNFLGAME` | 1 |
| `KXNBAGAME` | 1 |
| `KXNHLGAME` | 1 |
| `KXNCAAFGAME` | 1 |
| `KXMLBGAME` | 0.5 |

The July 7, 2026 PDF listed `KXMLBGAME` at multiplier 1. The live API on 2026-12-05 returns 0.5, and the paper fee uses 0.5. Any other series keeps taker `M = 1` and maker `M = 0`.

## Polymarket

The books velocity reads are the international CLOB: `https://gamma-api.polymarket.com` and `https://clob.polymarket.com`. That is not the Polymarket US exchange. The international schedule is the one that applies.

Sources, read 2026-12-05:

- Fees: <https://docs.polymarket.com/trading/fees>
- Changelog (sports rate moved from 0.03 to 0.05 at midnight UTC on July 10, 2026): <https://docs.polymarket.com/changelog/predictions>

```
fee = C × feeRate × p × (1−p)
```

`C` is shares and `p` is the share price. Makers are not charged. Sports, including NFL and college football, use taker rate `0.05`. The fee is rounded to 5 decimal places. Anything smaller than 0.00001 USDC is 0.

The published sports table is the same formula, displayed to the cent. Exact values this code charges:

| Shares | Price | Fee |
| --- | --- | --- |
| 100 | $0.50 | $1.25 |
| 100 | $0.30 | $1.05 |
| 100 | $0.01 | $0.0495 |

The table shows $0.05 for the last row because it rounds the display to the cent. $0.0495 is the 5-decimal charge.

Geopolitics is fee-free on that page. The scanner does not trade it. Category rates other than sports are in `polymarket_taker_fee` via the `fee_rate` argument. The broker’s default for a Polymarket fill is the sports rate.

## Polymarket US

The US books come from the public gateway `https://gateway.polymarket.us`. Paper accounting uses the US API schedule. This package does not send US orders.

```
taker fee = C × Θ × p × (1−p)
maker fee = 0
```

Θ is `0.0695`. Through 2026-12-31 the API rebates 70% of that taker fee, so the cash charge uses `0.02085`. From 2027-01-01 the full `0.0695` applies. The fee is rounded to 5 decimal places, same as the international sports fee. A resting paper limit that fills as a maker pays nothing and does not take the slippage penalty. Its `depth_source` is `maker`.

| Shares | Price | Through 2026-12-31 | From 2027-01-01 |
| --- | --- | --- | --- |
| 100 | $0.50 | $0.52125 | $1.7375 |

A `btc15m_lead` paper position is not sold into the book. At the window close it settles inside the paper wallet at $1 or $0 per share, with no fee and no liquidity penalty. That credit is not an order. The US arb scan prices a hypothetical take of every leg with the taker schedule above and does not send those orders either.

## Repricing old trades

```
python -m velocity.scripts.reprice_history
python -m velocity.scripts.reprice_history --profile sniper
python -m velocity.scripts.reprice_history --state-dir ~/.velocity
python -m velocity.scripts.reprice_history --apply
```

Without `--apply` the command only prints a before/after table. `--apply` rewrites each profile’s `paper_state.json`. It does not rewrite `trades.log` or `daily_summary.json`.

A legacy trade has no stored book, so both legs take the unknown-depth penalty above (2 cent assumed spread, 25 shares, at least one tick, at most 25 cents) and the taker fee at the estimated fill. The recorded touch is treated as the ask on a long entry and the bid on a long exit, and the other way around for a short. The mid used for the slippage fields is half that assumed spread inside the touch. Trades that already have `depth_source` of `book` or `penalty` are left alone, so a second `--apply` does not stack the estimate.

Bankroll, peak, stake, and the net list are replayed through the existing sizer. The daily halt flag is not recomputed, because the replay has no day boundary.
