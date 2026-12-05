export type Check = {
  id: string;
  label: string;
  threshold: number;
  value: number | null;
  passed: boolean;
  compare: ">=" | ">" | "<=" | "<" | "==" | string;
  value_label?: string | null;
};

export type OpenBet = {
  market_id: string;
  venue: string;
  title: string;
  sport: string;
  side: string;
  entry_price: number;
  cost: number;
  mark: number | null;
};

export type ClosedTrade = {
  market_id: string;
  venue: string;
  title: string;
  sport: string;
  side: string;
  entry_price: number;
  exit_price: number;
  cost: number;
  net_pnl: number;
  exit_reason: string;
  exit_ts: string;
};

export type Candidate = {
  market_id: string;
  venue: string;
  title: string;
  sport: string;
  side: string | null;
  blocked_reason: string;
  checks: Check[];
};

export type Profile = {
  profile: string;
  bankroll: number;
  pnl: number;
  pnl_pct: number;
  trades: number;
  wins: number;
  losses: number;
  win_rate: number | null;
  expectancy: number | null;
  max_drawdown: number;
  max_drawdown_pct: number;
  halted: boolean;
  updated_at: string;
  note: string;
  open_positions: OpenBet[];
  recent_trades: ClosedTrade[];
  considering: Candidate[];
};

export type Scoreboard = {
  updated_at: string;
  starting_bankroll: number;
  source?: "blob" | "mock";
  profiles: Profile[];
};
