# Live trading

Real orders ship **off**. Nothing in this package sends one until Logan types a confirmation phrase for a profile that has already made money on paper. This note is the venue choice, the legality picture as of 5 December 2026, and the exact steps to arm a profile. It is not legal advice.

Logan Downs lives in Los Angeles, California. The question is which venue a California resident can use, today, for sports event contracts, through an official API.

## Recommendation

**Wire Polymarket US. Do not wire Kalshi. Do not wire international Polymarket.**

Polymarket US (`polymarket.us`, API host `api.polymarket.us`) is a CFTC-regulated designated contract market with a retail REST API and Ed25519 request signing. As of 4 December 2026 it was reported open to California residents, including for sports contracts, and it was not a defendant in the California Attorney General's 2 December 2026 sports-contract lawsuit. That is the combination this code uses.

Kalshi is also a CFTC DCM, and on 4 December 2026 it was still listed as reachable in California. It is the wrong venue to arm this week: on 2 December 2026 California sued Kalshi to stop sports contracts as illegal gambling, and a federal injunction already bars those contracts on certain tribal lands. Los Angeles is not those lands, but the product the bot would trade is the one the state just asked a court to shut down.

International Polymarket (`polymarket.com`, the CLOB, `py-clob-client`) treats the United States as close-only. US persons cannot open new positions there. This package does not call it and does not import that client. Public Gamma and CLOB reads already used by the paper scanner stay read-only.

Sports betting is still not legalized in California. Both US venues argue that CFTC event contracts are not state-law wagers. Courts are actively disagreeing, especially about sports. Availability can change with a geofence or an injunction. Re-check Polymarket US and the California case before typing the confirmation phrase. Do not enable live trading from tribal land where a court has restricted these contracts.

## What the sources say

### Polymarket US (chosen)

- Polymarket US says it operates as a CFTC designated contract market. Regulatory page viewed 5 December 2026: <https://www.polymarketexchange.com/regulatory.html>
- Retail trading API, viewed 5 December 2026. Authenticated host `https://api.polymarket.us`. Each request sends `X-PM-Access-Key` (key id), `X-PM-Timestamp` (milliseconds), and `X-PM-Signature` (base64 Ed25519 of `timestamp + METHOD + path`). Timestamps must be within 30 seconds of the server. Create a key at <https://polymarket.us/developer> after the app finishes identity verification. Secret is shown once. Docs: <https://docs.polymarket.us/api-reference/authentication> and the API overview at <https://docs.polymarket.us/trader-guide/api-overview>
- Orders: `POST /v1/orders`, `GET /v1/orders/open`, `POST /v1/order/{orderId}/cancel`. Viewed 5 December 2026: <https://docs.polymarket.us/api-reference/orders/create-order> and <https://docs.polymarket.us/api-reference/orders/cancel-order>
- CBS Sports, Ryan Wooden, 4 December 2026, 2:51 pm ET. California row: prediction markets including Polymarket "remain unrestricted." <https://www.cbssports.com/prediction/news/prediction-market-legal-states/>
- CBS Sports, 4 December 2026, 2:03 pm ET. "Is Polymarket Legal in California?" answers yes, as a CFTC-regulated exchange, and says sports contracts are offered there. A footnote lists sports limits in MI, NV, and WA and says Polymarket does not operate in "LA". That abbreviation sits with other state codes and means Louisiana, not Los Angeles. <https://www.cbssports.com/prediction/news/polymarket-california/>
- Secondary check, Tom Hill, last updated 2 December 2026: California listed as available, with no California enforcement action found against Polymarket. The same page lists Nevada as unavailable, Michigan as no sports, Louisiana as close-only from 13 November 2026, and Utah as close-only on sports from 2 December 2026. <https://startpolymarket.com/countries/united-states/>

### Kalshi (not wired)

- CFTC DCM with its own signed REST API (Ed25519 or RSA). Docs viewed 5 December 2026: <https://docs.kalshi.com/getting_started/api_keys>. Usable as an API, and still listed as live in California on 4 December 2026 by the CBS survey above. Not chosen.
- California Department of Justice, 2 December 2026. Attorney General Bonta sued KalshiEX LLC in Sacramento Superior Court. The complaint says sports "event contracts" are illegal bookmaking and pool selling under California law, and it asks the court to stop Kalshi's sports business in the state. <https://oag.ca.gov/news/press-releases/attorney-general-bonta-files-lawsuit-against-kalshi-operating-illegal-sports>
- AFP, 2 December 2026. The suit is against Kalshi. Polymarket was not named. <https://www.afp.com/en/california-sues-kalshi-running-illegal-sports-gambling>
- U.S. District Court, Northern District of California, 4 November 2026. *Blue Lake Rancheria v. Kalshi*, No. 3:25-cv-06162-JSC, Document 106. Preliminary injunction: Kalshi may not offer sports contracts on the plaintiff tribes' Indian lands. The order is not statewide. <https://storage.courtlistener.com/recap/gov.uscourts.cand.453216/gov.uscourts.cand.453216.106.0_2.pdf>
- The 2 December DOJ release also describes two Ninth Circuit rulings (including 16 September 2026 in the tribal case) that treated Kalshi's sports contracts as likely outside the "swap" label Kalshi uses for federal preemption. That is the state's account of those opinions.

### International Polymarket (not wired)

- Geographic restrictions, docs viewed 5 December 2026. The United States is close-only on the frontend and the API: existing positions can be closed, new orders cannot be opened. Check `GET https://polymarket.com/api/geoblock`. <https://docs.polymarket.com/api-reference/geoblock>
- The international stack (Gamma, CLOB, Polygon wallets, `py-clob-client`) is a different company surface from Polymarket US. This package does not sign those orders.

## What "go live" does

One command, one profile, one typed phrase. It does **not** send an order.

```bash
python -m velocity live enable halfwallet
```

The process asks you to type this exact line:

```text
ENABLE LIVE halfwallet
```

Use the profile name you passed (`every15`, `five30`, `halfwallet`, `sniper`, or `fade`). Anything else, including a different case, is refused and the profile stays paper.

If the phrase matches, the command then:

1. Refuses while `~/.velocity/HALT` exists. Delete that file by hand before trying again. There is no resume command.
2. Reads `~/.velocity/<profile>/paper_state.json` and applies the gate below. On failure it prints the reasons and stays paper. Example: `halfwallet: 2/30 trades, 1/3 days`.
3. Loads the Polymarket US key id and secret from the environment, or else from the macOS Keychain. It does not write them to disk. If they are missing, the profile stays paper.
4. Writes `~/.velocity/<profile>/live_mode.json` with `"mode": "live"` and, if the profile has no live ledger yet, creates one with **$50** cash.

Success looks like: the profile is live on Polymarket US with a $50 bankroll, and no order was sent.

Check it any time:

```bash
python -m velocity live status
```

`python -m velocity run --paper` (and `run --once`) never reads `live_mode.json` and never constructs the live broker. The bracket on the Mac runs `run --paper --profile all`. A restart after `live enable` stays paper.

Real orders start only with an explicit second command:

```bash
python -m velocity run --live --profile halfwallet
```

That process routes a profile to the live broker only when its mode file says live. If the named profile is not live, the command exits and sends nothing. `run --live --profile all` keeps every profile that is still paper on the paper broker in that same process, and exits if none of them are live. International Polymarket and Kalshi candidates are not sent. Only a candidate whose venue is `polymarket_us` can become a live order.

Market ids on the public scanner are not guaranteed to be Polymarket US slugs. The order's `marketSlug` is the candidate's market id. If that id is not a US market, the exchange rejects the order. Fix the id before relying on a fill. This path never falls back to the international CLOB.

## Eligibility gate

A profile can be switched only when its **paper** history clears every line. The numbers below are the loosest the loader will accept. `~/.velocity/live_limits.json` may tighten them (more trades, fewer dollars, a smaller drawdown). It cannot loosen them.

| Check | Default | What it uses |
| --- | --- | --- |
| Closed trades | 30 | Trades with a non-empty `depth_source` and `venue` equal to `polymarket_us` |
| Distinct days | 3 | UTC dates on those trades' `exit_ts` |
| Net profitable | sum of `net_pnl` > 0 | Same trades |
| Expectancy | mean of `net_pnl` > 0 | Same trades |
| Drawdown | under 20% | Peak-to-trough of a curve that starts at $50 and adds those nets, in exit order |

`depth_source` is the marker the realistic-fill work writes when a fill was priced off a real book. `venue` is the book that price came from. A trade needs both. Trades from before realistic fills have no `depth_source`. Trades priced on the international Polymarket CLOB or on Kalshi have a different `venue`. Either kind is ignored for the count, the days, the sum, the mean, and the drawdown. A long winning history on those books cannot qualify a bot. A history of 40 international winners plus 2 realistic Polymarket US fills is `2/30 trades`, not 42.

`net_pnl` is the number that is judged. It is expected to already include fees and slippage. If `fees`, `entry_slippage_cost`, or `exit_slippage_cost` is missing, it is treated as 0 and is **not** subtracted again when `net_pnl` is present. If `net_pnl` itself is missing, the gate uses `gross_pnl - fees - entry_slippage_cost - exit_slippage_cost` with those same zeros.

The refusal line lists only the checks that failed, in this order: trades, days, net pnl, expectancy, drawdown.

## Hard caps

Adaptive sizing is still capped at 25% of the live cash. The live broker applies that cap and these dollar caps on its own, whatever the sizer asked for. The live ledger starts at $50 and is not the paper wallet.

| Cap | Default | What a breach does |
| --- | --- | --- |
| Per bet | $12.50 | Order is not sent. That profile reverts to paper. |
| Over 25% of live cash | 25% | Order is not sent. Profile stays live. |
| Daily loss, one profile | $20 net realized, UTC day | Profile reverts to paper. A close that crosses the line is already filled; the next open is refused. |
| Daily loss, all profiles | $50 | The profile that hits it reverts. Winners do not offset losers. |
| Open exposure, all profiles | $100 cost basis | The order that would go through $100 is not sent, and that profile reverts. |

Reverting also tries to cancel that profile's resting orders. It does not flatten a filled position unless you pass `--flatten`. Without that flag, filled contracts stay at the venue until you close them in the Polymarket US app, run `live kill --flatten`, or the profile is live again and an exit sends a sell.

A normal adaptive stake under $12.50 on a $50 live wallet is inside the caps. `halfwallet`'s 50% paper bet is cut to 25% of live cash by the engine before the broker sees it. A direct request above $12.50 is a breach, not a silent resize.

## Kill switch and HALT

```bash
python -m velocity live kill halfwallet
python -m velocity live kill halfwallet --flatten
python -m velocity live kill --all
```

Both put the named profile, or every profile, back to paper immediately. `--all` also writes `~/.velocity/HALT` after any flatten, so the close is not blocked by that file.

Cancels are best effort, three tries, with a short pause between tries. The command prints the ids it cancelled and the ids it could not cancel. Exit code 0 means every targeted cancel succeeded (or there was nothing to cancel) and, when `--flatten` was set, every filled position was either closed or left open only because a cap stopped the slice. Exit code 1 means a cancel failed, the open-order list could not be read, or a flatten could not be sent (no public book, or the exchange rejected it). The mode is paper either way.

`--flatten` closes filled positions with the same caps as a live order. Each close is clipped to $12.50. A short cover is also clipped to 25% of that profile's live cash. One slice is sent per position. The command prints `flattened:` for what closed and `still open:` for what remains, with the reason (`max_per_bet`, `exceeds_position_cap`, `max_daily_loss`, `max_daily_loss_total`, `no book`, or the exchange reason). A remainder left by a cap is expected. A missing book does not invent a price. The public BBO used for the close comes from `https://gateway.polymarket.us` and does not use the API key. Under the test runner that fetch is disabled and the quote is injected.

- `kill <profile>` cancels orders that profile recorded.
- `kill --all` cancels those plus every open order the account lists, including ones this process did not record.

Neither command places a flattening order.

The engine reads `~/.velocity/HALT` at the start of every cycle. If the file is there, any profile still marked live is reverted to paper before new orders are considered. Dropping that file in place is the same switch as `kill --all`, without the cancel attempt. The engine's cancel happens when a live broker reverts, or when you run `live kill`.

Removing `HALT` does not turn a profile back on. You have to run `live enable` again, phrase and gate included.

## What Logan has to set up

1. **Account and KYC.** Install the Polymarket US app, create the account, and finish identity verification. The developer portal will not issue a key before that is approved. Sign in at <https://polymarket.us/developer> with the same Apple, Google, or email login used in the app. Switching login methods can break an existing key.
2. **Fund the exchange account.** Each profile's bot ledger starts at $50. The caps do not grow if you deposit more: $12.50 per bet, $20 daily loss per profile, $50 daily loss across profiles, $100 open exposure. Deposit at least $50 before enabling one profile. Depositing more than $100 does not raise the exposure cap.
3. **Create an API key.** On the developer portal, create a key. Copy the Key ID and the Secret Key before closing the dialog. The secret is not shown again. This bot signs with Ed25519, which is the retail scheme in the docs above. Install the signer on the machine that will run the bot: `pip install cryptography`. `httpx` is the HTTP client (`pip install httpx`), same library the paper feeds use.
4. **Store the key outside the repo.** Prefer the macOS Keychain. These commands prompt for the secret instead of putting it on the command line, where it would land in shell history:

   ```bash
   security add-generic-password -s "velocity.polymarket.us" -a "key-id" -U
   security add-generic-password -s "velocity.polymarket.us" -a "secret-key" -U
   ```

   Service name: `velocity.polymarket.us`. Account names: `key-id` and `secret-key`.

   Or export both variables in the shell that runs velocity. If either one is set, both are required, and they override the Keychain:

   ```bash
   export VELOCITY_PMUS_KEY_ID="the key id"
   export VELOCITY_PMUS_SECRET_KEY="the secret"
   ```

   Do not put those values in a file in this repo, in `~/.velocity`, or in a prompt. The process loads them only when you enable a profile, when a live order is signed, or when a kill has to call the venue. Log lines on the `velocity.live` logger are scrubbed of those values. They are not written into `live_mode.json` or `live_state.json`.

5. **Paper first.** Run `python -m velocity run --paper` until `python -m velocity live status` shows the profile as eligible. Then enable it and type the phrase. Orders start only when you later run `python -m velocity run --live --profile <profile>`.

## Paper books and Polymarket US books

The paper scan still prices two other venues, and those prices are not the Polymarket US book:

- International Polymarket, public Gamma and CLOB (`gamma-api.polymarket.com`, `clob.polymarket.com`). Venue on those candidates is `polymarket`. This is the close-only international exchange. The live broker never sends those token ids.
- Kalshi public market data. Venue `kalshi`. Kalshi is not wired for orders.

Polymarket US public market data does not need an API key. The read-only feed uses `https://gateway.polymarket.us` (viewed 5 December 2026): `GET /v1/events` for sports, `GET /v1/markets/{slug}/bbo` for the touch, and `GET /v1/price-history` for the tape. The trading host `https://api.polymarket.us` is separate and stays signed. Candidates from this feed use venue `polymarket_us` and the US market slug as the market id, which is what an order sends as `marketSlug`.

The scanner accepts `polymarket_us` next to `polymarket` and `kalshi`. A paper fill on a US candidate stores `venue: polymarket_us`. The gate counts that trade only when it also has `depth_source`. A winning paper history priced on the international CLOB or on Kalshi does not qualify a profile, even when those rows have `depth_source`.

`run --paper` can paper-trade a US candidate. It still cannot send the order. `run --live` sends only `polymarket_us` candidates, and only for profiles whose mode file says live.

## Files

| Path | What it is |
| --- | --- |
| `~/.velocity/<profile>/live_mode.json` | `paper` or `live`. Default is paper when the file is missing. |
| `~/.velocity/<profile>/live_state.json` | Live cash, positions, day's realized P&L, resting order ids. No keys. |
| `~/.velocity/<profile>/paper_state.json` | Paper history the gate reads. Live fills are not written here. |
| `~/.velocity/live_limits.json` | Optional tighter caps. |
| `~/.velocity/HALT` | Presence stops live trading on the next cycle. |

State root override: `--state-dir` on the live subcommands, same idea as the paper commands.
