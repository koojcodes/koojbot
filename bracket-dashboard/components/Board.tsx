"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { checkLine, money, percent, price, updatedLabel, winRate } from "@/lib/format";
import type { Candidate, ClosedTrade, OpenBet, Profile, Scoreboard } from "@/lib/types";

type Phase = "loading" | "ready" | "locked" | "down";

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

  const profiles = [...(board?.profiles ?? [])].sort((a, b) => {
    if (b.bankroll !== a.bankroll) return b.bankroll - a.bankroll;
    return a.profile.localeCompare(b.profile);
  });
  const age = board ? updatedLabel(board.updated_at, now) : null;

  return (
    <main className="mx-auto w-full max-w-lg px-4 pb-12 pt-5">
      <header className="sticky top-0 z-10 -mx-4 mb-4 border-b border-line/70 bg-ink/95 px-4 py-3 backdrop-blur">
        <div className="flex items-baseline justify-between gap-3">
          <h1 className="text-lg font-semibold tracking-tight">Bracket</h1>
          {age ? (
            <p className={age.stale ? "text-[13px] text-warn" : "text-[13px] text-muted"}>
              {age.text}
              {age.stale ? " · stale" : ""}
            </p>
          ) : (
            <p className="text-[13px] text-muted">
              {phase === "loading" ? "Loading" : phase === "locked" ? "Locked" : "Offline"}
            </p>
          )}
        </div>
        {board?.source === "mock" ? (
          <p className="mt-1 text-[13px] text-muted">Sample data. The blob is not connected.</p>
        ) : null}
      </header>

      {phase === "locked" ? (
        <p className="text-[15px] text-muted">This scoreboard is locked.</p>
      ) : null}
      {phase === "down" ? (
        <p className="text-[15px] text-muted">Scoreboard is not up yet.</p>
      ) : null}

      {phase === "ready" && profiles.length > 0 ? (
        <>
          <ol className="flex flex-col gap-3">
            {profiles.map((profile, index) => (
              <li key={profile.profile}>
                <BotCard profile={profile} rank={index + 1} />
              </li>
            ))}
          </ol>
          <TradeFeed profiles={profiles} />
        </>
      ) : null}
    </main>
  );
}

function BotCard({ profile, rank }: { profile: Profile; rank: number }) {
  const up = profile.pnl >= 0;
  const note = profile.note && profile.note !== "opened" ? profile.note : "";
  return (
    <article className="rounded-2xl border border-line bg-card px-4 py-4">
      <div className="flex items-start justify-between gap-3">
        <div className="flex min-w-0 items-baseline gap-2">
          <span className="text-[13px] tabular-nums text-muted">{rank}</span>
          <h2 className="truncate text-[17px] font-semibold tracking-tight">{profile.profile}</h2>
        </div>
        <p className="text-xl font-semibold tabular-nums">{money(profile.bankroll)}</p>
      </div>
      <p className={`mt-1 text-[15px] font-medium tabular-nums ${up ? "text-up" : "text-down"}`}>
        {money(profile.pnl, true)}
        <span className="ml-2">{percent(profile.pnl_pct)}</span>
      </p>
      <p className="mt-1 text-[13px] text-muted">
        {profile.wins}–{profile.losses}
        <span className="px-1.5">·</span>
        {winRate(profile.win_rate)} win
        <span className="px-1.5">·</span>
        {profile.trades} {profile.trades === 1 ? "trade" : "trades"}
      </p>
      <p className="mt-1 text-[13px] text-muted">
        fees {money(profile.total_fees ?? 0)}
        <span className="px-1.5">·</span>
        slip {money(profile.total_slippage ?? 0)}
      </p>
      {profile.halted ? <p className="mt-2 text-[13px] text-warn">Halted for the day</p> : null}
      {note ? <p className="mt-2 text-[13px] text-muted">{note}</p> : null}

      <Fold title={`Open · ${profile.open_positions.length}`}>
        {profile.open_positions.length === 0 ? (
          <p className="text-[13px] text-muted">No open bets</p>
        ) : (
          <ul className="flex flex-col gap-3">
            {profile.open_positions.map((bet) => (
              <li key={bet.market_id}>
                <OpenRow bet={bet} />
              </li>
            ))}
          </ul>
        )}
      </Fold>
      <Fold title={`Considering · ${profile.considering.length}`}>
        {profile.considering.length === 0 ? (
          <p className="text-[13px] text-muted">Nothing on this scan</p>
        ) : (
          <ul className="flex flex-col gap-4">
            {profile.considering.map((candidate) => (
              <li key={candidate.market_id}>
                <ConsideringRow candidate={candidate} />
              </li>
            ))}
          </ul>
        )}
      </Fold>
    </article>
  );
}

function OpenRow({ bet }: { bet: OpenBet }) {
  return (
    <div>
      <p className="text-[11px] uppercase tracking-[0.08em] text-muted">{bet.sport || "other"}</p>
      <p className="mt-0.5 text-[15px] leading-snug">{bet.title}</p>
      <p className="mt-1 text-[13px] tabular-nums text-muted">
        {bet.side.toUpperCase()}
        <span className="px-1.5">·</span>
        {money(bet.cost)}
        <span className="px-1.5">·</span>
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

function ConsideringRow({ candidate }: { candidate: Candidate }) {
  return (
    <div>
      <p className="text-[11px] uppercase tracking-[0.08em] text-muted">
        {candidate.sport || "other"}
      </p>
      <p className="mt-0.5 text-[15px] leading-snug">{candidate.title}</p>
      <p className="mt-1 text-[13px] text-text">{candidate.blocked_reason}</p>
      <ul className="mt-2 flex flex-col gap-1">
        {candidate.checks.map((check) => (
          <li key={check.id} className="flex items-baseline justify-between gap-3 text-[13px]">
            <span className="text-muted">{check.label}</span>
            <span className="text-right tabular-nums">
              {checkLine(check)}
              <span className={check.passed ? "text-muted" : "text-down"}>
                {check.passed ? " pass" : " fail"}
              </span>
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

function Fold({ title, children }: { title: string; children: ReactNode }) {
  const ref = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    if (window.matchMedia("(min-width: 768px)").matches && ref.current) {
      ref.current.open = true;
    }
  }, []);
  return (
    <details ref={ref} className="mt-4 border-t border-line pt-3">
      <summary className="flex cursor-pointer items-center justify-between text-[13px] font-medium text-text">
        {title}
        <span aria-hidden className="chevron text-muted">
          ▾
        </span>
      </summary>
      <div className="pt-3">{children}</div>
    </details>
  );
}

function TradeFeed({ profiles }: { profiles: Profile[] }) {
  const rows = profiles
    .flatMap((profile) =>
      profile.recent_trades.map((trade) => ({ ...trade, profile: profile.profile })),
    )
    .sort((a, b) => (a.exit_ts < b.exit_ts ? 1 : a.exit_ts > b.exit_ts ? -1 : 0))
    .slice(0, 12);

  return (
    <section className="mt-6">
      <h2 className="text-[13px] font-medium uppercase tracking-[0.08em] text-muted">Recent</h2>
      {rows.length === 0 ? (
        <p className="mt-3 text-[13px] text-muted">No closed trades yet.</p>
      ) : (
        <ul className="mt-3 flex flex-col gap-3">
          {rows.map((trade, index) => (
            <li key={`${trade.profile}-${trade.market_id}-${trade.exit_ts}-${index}`}>
              <TradeRow trade={trade} />
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function TradeRow({ trade }: { trade: ClosedTrade & { profile: string } }) {
  const up = trade.net_pnl >= 0;
  return (
    <div className="flex items-start justify-between gap-3">
      <div className="min-w-0">
        <p className="text-[11px] uppercase tracking-[0.08em] text-muted">
          {trade.profile}
          <span className="px-1.5 normal-case tracking-normal">·</span>
          {trade.sport || "other"}
        </p>
        <p className="mt-0.5 truncate text-[15px]">{trade.title}</p>
        <p className="mt-0.5 text-[13px] text-muted">
          {trade.side.toUpperCase()}
          <span className="px-1.5">·</span>
          {trade.exit_reason}
          <span className="px-1.5">·</span>
          fees {money(trade.fees ?? 0)}
          <span className="px-1.5">·</span>
          slip {money((trade.entry_slippage_cost ?? 0) + (trade.exit_slippage_cost ?? 0))}
        </p>
      </div>
      <p className={`shrink-0 text-[15px] font-medium tabular-nums ${up ? "text-up" : "text-down"}`}>
        {money(trade.net_pnl, true)}
      </p>
    </div>
  );
}
