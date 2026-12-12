# Bracket dashboard

Wide scoreboard for the paper velocity wallets (`halfwallet`, `sniper`, `fade`, `five30`, `every15`). The Mac bracket uploads one JSON file to Vercel Blob at the end of each cycle. This app reads that file on the server and the page polls it every 5 seconds.

Nothing here places an order. Do not deploy until the pull request is approved.

## What you see

A header bar shows the title, `updated Ns ago` (amber after 2 minutes, red after 10), and totals across every profile: bankroll, P&L in dollars and percent, open bets, and trades.

Each bot is one card, ranked by bankroll. On a wide screen the cards sit in one row (`xl`: four columns, `md`: two, phone: one):

- Rank, name, and a status pill (active, halted, or the cycle note)
- Balance, P&L in dollars and percent, W–L, win rate, trade count, fees, and slippage
- **Open** — shown when there is a bet (side, market, stake, entry, mark, fee, slip). Zero open bets is a single “No open bets” line
- **Considering** — collapsed until you open it, on desktop and on a phone. Each name is one line: market, pass or fail, and why it was blocked. The bars stay behind a second toggle

The bars are read from the loaded profile, including a `thresholds.json` overlay, plus the shared scanner floors (depth, volume, momentum, quote age, time to event, edge). Below the cards, recent trades are a full-width table: time, profile, market, side, stake, entry to exit, fees, slippage, and net P&L.

## Local

```bash
cd bracket-dashboard
npm install
export DASHBOARD_TOKEN=dev
npm run dev
```

Open `http://localhost:3000/?key=dev`. The first visit sets an httpOnly cookie named `bracket_key` and redirects to `/`, so a refresh does not need the query string.

With no blob configured, `next dev` serves sample data and the page says so. `npm run build` does not need the blob. A production server with no blob returns 503 from `/api/scoreboard` instead of sample numbers.

If `DASHBOARD_TOKEN` is unset, every page and `/api/scoreboard` returns 401.

## Environment variables

Set these on the Vercel project (Production, and Preview if you use it) and, for the token and access flag, on the Mac that runs the bracket.

| Name | Where | Purpose |
| --- | --- | --- |
| `DASHBOARD_TOKEN` | Vercel | Shared password. Visitors open `/?key=<this value>`. Unset means 401. |
| `BLOB_READ_WRITE_TOKEN` | Vercel and the Mac | Read-write token for the Blob store. The Mac uploads with it. The app reads with it. The value is never written into the JSON. |
| `BLOB_ACCESS` | Vercel and the Mac | `private` (default) or `public`. Both sides must match the store. Private reads bypass the CDN cache (`cache=0`) so a poll sees the latest file. |
| `BLOB_SCOREBOARD_URL` | Vercel, optional | Public blob URL, only if you are not reading with the token. Example: `https://<store-id>.public.blob.vercel-storage.com/bracket/scoreboard.json`. Public blobs cache for at least 60 seconds. |

The object path is fixed: `bracket/scoreboard.json`. Uploads overwrite that path.

Create `DASHBOARD_TOKEN` yourself (`openssl rand -hex 24`). Do not commit it.

## Deploy

Do this in the **koojcodes-projects** team after the pull request is approved. This repo does not deploy itself.

1. Vercel → switch the team to **koojcodes-projects** → Add New → Project → Import `koojcodes/koojbot`.
2. Set **Root Directory** to `bracket-dashboard`. Framework preset is Next.js. Leave the build command as `npm run build` and the output as the Next.js default. Do not set a root directory of `/` or the app will try to build the rest of the repo.
3. Storage → Create → Blob. Name it `bracket`, access **Private** (that matches the default `BLOB_ACCESS`), and connect it to this project. Connecting a store adds `BLOB_STORE_ID` for the Blob SDK’s short-lived OIDC token. This app does not use that path. In the store settings, create a **read-write token** and put it in `BLOB_READ_WRITE_TOKEN` if the connection did not already.
4. Project → Settings → Environment Variables. Add:
   - `BLOB_READ_WRITE_TOKEN` = that read-write token (skip if the Blob connection already injected it)
   - `DASHBOARD_TOKEN` = the password from above
   - `BLOB_ACCESS` = `private` or `public`, same value you will export on the Mac
   - `BLOB_SCOREBOARD_URL` only when the store is public and the app should GET that URL instead of using the token
5. Deploy. Then open `https://<deployment-host>/?key=<DASHBOARD_TOKEN>`.

The HTML sets `robots: noindex`, and `/robots.txt` disallows `/`.

CLI equivalent, from a machine logged into the same team:

```bash
cd bracket-dashboard
npx vercel link --scope koojcodes-projects --project bracket-dashboard
npx vercel blob create-store bracket --access private --yes
```

`vercel link` from this folder keeps the project root at `bracket-dashboard`. If you linked from the repo root instead, set Root Directory to `bracket-dashboard` in the project settings before deploying. Add each env var with `npx vercel env add <NAME> production`. `npx vercel --prod` deploys. Skip that until the pull request is approved. The read-write token still has to be created in the store and saved as `BLOB_READ_WRITE_TOKEN`; `--yes` connects the store and injects `BLOB_STORE_ID`, which this app does not read.

## Run the bracket on the Mac

The publisher is off unless `BLOB_READ_WRITE_TOKEN` is set. Trading and sizing are unchanged either way. Python 3.9 is enough. `httpx` does the upload.

```bash
cd /path/to/koojbot
python3 -m venv .venv
source .venv/bin/activate
pip install httpx
export BLOB_READ_WRITE_TOKEN='the same read-write token'
export BLOB_ACCESS=private
python -m velocity run --paper --profile all
```

State stays in `~/.velocity/<profile>/paper_state.json`. Each cycle, after all five profiles have decided, the process uploads `bracket/scoreboard.json`. The request times out after 4 seconds, runs off the trading thread, and a failure is logged and ignored. Unset `BLOB_READ_WRITE_TOKEN` to run the same bracket with no upload.

`python -m velocity scoreboard --json` still writes the local summary. The blob payload adds open-bet detail, the last 10 closed trades per wallet, and the considering list.
