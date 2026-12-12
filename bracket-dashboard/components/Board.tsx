"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { checkLine, clock, money, percent, price, updatedLabel, winRate } from "@/lib/format";
import type { Candidate, ClosedTrade, OpenBet, Profile, Scoreboard } from "@/lib/types";

type Phase = "loading" | "ready" | "locked" | "down";

const RED_AFTER_SECONDS = 600;

export function Board() {
  const [board, setBoard] = useState<Scoreboard | null>(null);
  const [phase, setPhase] = useState<Phase>("loading");
  const [now, setNow] = useState(() => Date.now());
  const hasData = useRef(false);

  useEffect(() => {
    let stop = false;

    async function load() {
      try {
        const response = await fetch("/api/scoreboard", { cache: "no-store" });
        if (stop) return;
        if (response.status === 401) {
          setPhase("locked");
          return;
        }
        if (!response.ok) {
          if (!hasData.current) setPhase("down");
          return;
        }
        const body = (await response.json()) as Scoreboard;
        if (stop || !Array.isArray(body.profiles)) {
          if (!hasData.current) setPhase("down");
          return;
        }
        hasData.current = true;
        setBoard(body);
        setPhase("ready");
      } catch {
        if (!stop && !hasData.current) setPhase("down");
      }
    }

    void load();
    const poll = window.setInterval(() => void load(), 5000);
    const tick = window.setInterval(() => setNow(Date.now()), 1000);
    return () => {
      stop = true;
      window.clearInterval(poll);
      window.clearInterval(tick);
    };
  }, []);

  const profiles = (board?.profiles ?? []).toSorted((a, b) => {
    if (b.bankroll !== a.bankroll) return b.bankroll - a.bankroll;
    return a.profile.localeCompare(b.profile);
  });
  const age = board ? updatedLabel(board.updated_at, now) : null;
  const stats = totals(profiles);

  return (
    <main className="mx-auto w-full max-w-[1600px] px-6 py-5">
      <header className="z-10 -mx-6 mb-5 border-b border-line/70 bg-ink/95 px-6 py-3 backdrop-blur md:sticky md:top-0">
        <div className="flex flex-wrap items-center justify-between gap-x-8 gap-y-3">
          <div className="flex items-center gap-3">
            <h1 className="text-xl font-semibold tracking-tight">Bracket</h1>
            <Freshness age={age} phase={phase} />
          </div>
          {phase === "ready" && profiles.length > 0 ? <Stats stats={stats} /> : null}
        </div>
        {board?.source === "mock" ? (
          <p className="mt-2 text-[13px] text-muted">Sample data. The blob is not connected.</p>
        ) : null}
      </header>

      {phase === "locked" ? <p className="text-[15px] text-muted">This scoreboard is locked.</p> : null}
      {phase === "down" ? <p className="text-[15px] text-muted">Scoreboard is not up yet.</p> : null}
      {phase === "ready" && profiles.length === 0 ? (
        <p className="text-[15px] text-muted">No profiles yet.</p>
      ) : null}

      {phase === "ready" && profiles.length > 0 ? (
        <>
          <ol className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-4">
            {profiles.map((profile, index) => (
              <li key={profile.profile} className="min-w-0">
                <BotCard profile={profile} rank={index + 1} />
              </li>
            ))}
          </ol>
          <TradeTable profiles={profiles} />
        </>
      ) : null}
    </main>
  );
}

function totals(profiles: Profile[]) {
  let bankroll = 0;
  let pnl = 0;
  let open = 0;
  let trades = 0;
  let basis = 0;
  for (const profile of profiles) {
    bankroll += profile.bankroll;
    pnl += profile.pnl;
    open += profile.open_positions.length;
    trades += profile.trades;
    basis += profile.bankroll - profile.pnl;
  }
  return {
    bankroll,
    pnl,
    pnlPct: basis !== 0 ? pnl / basis : null,
    open,
    trades,
  };
}

function Freshness({
  age,
  phase,
}: {
  age: { text: string; stale: boolean; seconds: number } | null;
  phase: Phase;
}) {
  if (!age) {
    const label = phase === "loading" ? "Loading" : phase === "locked" ? "Locked" : "Offline";
    return (
      <span className="rounded-full border border-line px-2.5 py-1 text-[12px] text-muted">{label}</span>
    );
  }
  const hot = age.seconds >= RED_AFTER_SECONDS;
  const tone = hot
    ? "border-down/40 bg-down/15 text-down"
    : age.stale
      ? "border-warn/40 bg-warn/15 text-warn"
      : "border-line text-muted";
  return (
    <span className={`rounded-full border px-2.5 py-1 text-[12px] font-medium tabular-nums ${tone}`}>
      {age.text}
      {age.stale ? " · stale" : ""}
    </span>
  );
}

function Stats({ stats }: { stats: ReturnType<typeof totals> }) {
  const tone = pnlTone(stats.pnl);
  return (
    <dl className="grid grid-cols-2 gap-x-6 gap-y-2 sm:grid-cols-4">
      <Stat label="Bankroll">{money(stats.bankroll)}</Stat>
      <Stat label="P&L">
        <span className={tone}>
          {money(stats.pnl, true)}
          <span className="ml-2">{percent(stats.pnlPct)}</span>
        </span>
      </Stat>
      <Stat label="Open bets">{stats.open}</Stat>
      <Stat label="Trades">{stats.trades}</Stat>
    </dl>
  );
}

function Stat({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="min-w-[5.5rem]">
      <dt className="text-[11px] text-muted">{label}</dt>
      <dd className="text-[15px] font-semibold tabular-nums">{children}</dd>
    </div>
  );
}

function BotCard({ profile, rank }: { profile: Profile; rank: number }) {
  return (
    <article className="flex h-full min-w-0 flex-col rounded-2xl border border-line bg-card px-4 py-3.5">
      <div className="flex items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <span className="flex h-5 w-5 shrink-0 items-center justify-center rounded-md bg-ink text-[11px] font-semibold tabular-nums text-muted">
            {rank}
          </span>
          <h2 className="truncate text-[15px] font-semibold tracking-tight">{profile.profile}</h2>
        </div>
        <StatusBadge profile={profile} />
      </div>
      <p className="mt-3 text-[28px] font-semibold leading-none tabular-nums">{money(profile.bankroll)}</p>
      <p className={`mt-1.5 text-[15px] font-semibold tabular-nums ${pnlTone(profile.pnl)}`}>
        {money(profile.pnl, true)}
        <span className="ml-2">{percent(profile.pnl_pct)}</span>
      </p>
      <dl className="mt-3 grid grid-cols-2 gap-2">
        <Metric label="W–L" value={`${profile.wins}–${profile.losses}`} />
        <Metric label="Win %" value={winRate(profile.win_rate)} />
        <Metric label="Trades" value={String(profile.trades)} />
        <Metric label="Fees / Slip" value={`${money(profile.total_fees ?? 0)} / ${money(profile.total_slippage ?? 0)}`} />
      </dl>
      <OpenBets bets={profile.open_positions} />
      <Considering candidates={profile.considering} />
    </article>
  );
}

function StatusBadge({ profile }: { profile: Profile }) {
  if (profile.halted) {
    return <span className="shrink-0 rounded-full bg-down/15 px-2 py-0.5 text-[11px] font-medium text-down">halted</span>;
  }
  const note = profile.note && profile.note !== "opened" ? profile.note : "";
  if (note) {
    return (
      <span
        title={note}
        className="max-w-[7.5rem] shrink-0 truncate rounded-full bg-warn/15 px-2 py-0.5 text-[11px] font-medium text-warn"
      >
        {note}
      </span>
    );
  }
  return <span className="shrink-0 rounded-full bg-up/15 px-2 py-0.5 text-[11px] font-medium text-up">active</span>;
}

function Metric({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0 rounded-lg bg-ink/50 px-2.5 py-1.5">
      <dt className="text-[11px] text-muted">{label}</dt>
      <dd className="truncate text-[14px] font-semibold tabular-nums" title={value}>
        {value}
      </dd>
    </div>
  );
}

function OpenBets({ bets }: { bets: OpenBet[] }) {
  if (bets.length === 0) {
    return (
      <p className="mt-3 w-fit rounded-full border border-line px-2.5 py-1 text-[12px] text-muted">No open bets</p>
    );
  }
  return (
    <div className="mt-3">
      <p className="text-[11px] font-medium text-muted">Open {bets.length}</p>
      <ul className="mt-1.5 flex flex-col gap-1.5">
        {bets.map((bet, index) => (
          <li key={`${bet.market_id}-${index}`}>
            <OpenRow bet={bet} />
          </li>
        ))}
      </ul>
    </div>
  );
}

function OpenRow({ bet }: { bet: OpenBet }) {
  const short = bet.side.toLowerCase() === "short";
  return (
    <div className="rounded-lg bg-ink/50 px-2.5 py-1.5">
      <div className="flex items-center gap-2">
        <span className={`shrink-0 text-[11px] font-semibold ${short ? "text-down" : "text-up"}`}>
          {bet.side.toUpperCase()}
        </span>
        <p className="min-w-0 flex-1 truncate text-[13px]" title={bet.title}>
          {bet.title}
        </p>
        <span className="shrink-0 text-[13px] font-semibold tabular-nums">{money(bet.cost)}</span>
      </div>
      <p className="mt-0.5 truncate text-[12px] tabular-nums text-muted">
        {price(bet.entry_price)}
        {bet.mark != null ? ` → ${price(bet.mark)}` : ""}
        <span className="px-1.5">·</span>
        fee {money(bet.entry_fee ?? 0)}
        <span className="px-1.5">·</span>
        slip {money(bet.entry_slippage_cost ?? 0)}
      </p>
    </div>
  );
}

function Considering({ candidates }: { candidates: Candidate[] }) {
  return (
    <details className="mt-auto border-t border-line pt-2.5">
      <summary className="flex cursor-pointer items-center justify-between gap-2 pt-1 text-[13px] font-medium">
        <span>Considering ({candidates.length})</span>
        <Chevron />
      </summary>
      <div className="pt-2">
        {candidates.length === 0 ? (
          <p className="text-[12px] text-muted">Nothing on this scan</p>
        ) : (
          <ul className="flex flex-col gap-2">
            {candidates.map((candidate) => (
              <li key={candidate.market_id}>
                <CandidateRow candidate={candidate} />
              </li>
            ))}
          </ul>
        )}
      </div>
    </details>
  );
}

function CandidateRow({ candidate }: { candidate: Candidate }) {
  const failed = gateFailed(candidate);
  return (
    <div>
      <div className="flex items-center gap-2">
        <p className="min-w-0 flex-1 truncate text-[13px]" title={candidate.title}>
          {candidate.title}
        </p>
        <span
          className={`shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-semibold uppercase ${
            failed ? "bg-down/15 text-down" : "bg-up/15 text-up"
          }`}
        >
          {failed ? "fail" : "pass"}
        </span>
      </div>
      {candidate.blocked_reason ? (
        <p className="mt-0.5 line-clamp-2 text-[12px] leading-snug text-muted" title={candidate.blocked_reason}>
          {candidate.blocked_reason}
        </p>
      ) : null}
      {candidate.checks.length > 0 ? (
        <details className="mt-1">
          <summary className="flex cursor-pointer items-center gap-1 text-[12px] text-muted">
            Bars
            <Chevron />
          </summary>
          <ul className="mt-1 flex flex-col gap-0.5">
            {candidate.checks.map((check) => (
              <li key={check.id} className="flex items-baseline justify-between gap-2 text-[12px]">
                <span className="min-w-0 truncate text-muted">{check.label}</span>
                <span className="shrink-0 text-right tabular-nums">
                  {checkLine(check)}
                  <span className={check.passed ? "text-muted" : "text-down"}>{check.passed ? " pass" : " fail"}</span>
                </span>
              </li>
            ))}
          </ul>
        </details>
      ) : null}
    </div>
  );
}

function Chevron() {
  return (
    <span aria-hidden className="chevron text-muted">
      ▸
    </span>
  );
}

function gateFailed(candidate: Candidate): boolean {
  if (candidate.checks.length === 0) return candidate.blocked_reason.length > 0;
  return candidate.checks.some((check) => !check.passed);
}

function pnlTone(value: number): string {
  if (value > 0) return "text-up";
  if (value < 0) return "text-down";
  return "text-text";
}

function TradeTable({ profiles }: { profiles: Profile[] }) {
  const rows = profiles
    .flatMap((profile) => profile.recent_trades.map((trade) => ({ ...trade, profile: profile.profile })))
    .toSorted((a, b) => (a.exit_ts < b.exit_ts ? 1 : a.exit_ts > b.exit_ts ? -1 : 0));

  return (
    <section className="mt-6">
      <h2 className="text-[13px] font-medium text-muted">Recent trades</h2>
      {rows.length === 0 ? (
        <p className="mt-3 text-[13px] text-muted">No closed trades yet.</p>
      ) : (
        <div className="mt-2 overflow-x-auto rounded-2xl border border-line">
          <table className="w-full min-w-[980px] border-collapse text-left text-[13px]">
            <thead className="bg-card text-[12px] text-muted">
              <tr>
                <th scope="col" className="px-3 py-2 font-medium">
                  Time
                </th>
                <th scope="col" className="px-3 py-2 font-medium">
                  Profile
                </th>
                <th scope="col" className="px-3 py-2 font-medium">
                  Market
                </th>
                <th scope="col" className="px-3 py-2 font-medium">
                  Side
                </th>
                <th scope="col" className="px-3 py-2 text-right font-medium">
                  Stake
                </th>
                <th scope="col" className="px-3 py-2 text-right font-medium">
                  Entry → Exit
                </th>
                <th scope="col" className="px-3 py-2 text-right font-medium">
                  Fees
                </th>
                <th scope="col" className="px-3 py-2 text-right font-medium">
                  Slip
                </th>
                <th scope="col" className="px-3 py-2 text-right font-medium">
                  Net P&L
                </th>
              </tr>
            </thead>
            <tbody>
              {rows.map((trade, index) => (
                <TradeLine key={`${trade.profile}-${trade.market_id}-${trade.exit_ts}-${index}`} trade={trade} />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function TradeLine({ trade }: { trade: ClosedTrade & { profile: string } }) {
  const slip = (trade.entry_slippage_cost ?? 0) + (trade.exit_slippage_cost ?? 0);
  const short = trade.side.toLowerCase() === "short";
  return (
    <tr className="border-t border-line/70 even:bg-card/40">
      <td className="whitespace-nowrap px-3 py-2 tabular-nums text-muted">{clock(trade.exit_ts)}</td>
      <td className="whitespace-nowrap px-3 py-2 font-medium">{trade.profile}</td>
      <td className="max-w-[360px] truncate px-3 py-2" title={trade.title}>
        {trade.title}
      </td>
      <td className={`whitespace-nowrap px-3 py-2 font-medium ${short ? "text-down" : "text-up"}`}>
        {trade.side.toUpperCase()}
      </td>
      <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">{money(trade.cost)}</td>
      <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">
        {price(trade.entry_price)} → {price(trade.exit_price)}
      </td>
      <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">{money(trade.fees ?? 0)}</td>
      <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">{money(slip)}</td>
      <td className={`whitespace-nowrap px-3 py-2 text-right font-semibold tabular-nums ${pnlTone(trade.net_pnl)}`}>
        {money(trade.net_pnl, true)}
      </td>
    </tr>
  );
}
