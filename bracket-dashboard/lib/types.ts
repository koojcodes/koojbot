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
  mid_at_entry?: number;
  fill_entry_price?: number;
  entry_slippage_cost?: number;
  entry_fee?: number;
  depth_source?: string;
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
  gross_pnl?: number;
  fees?: number;
  net_pnl: number;
  mid_at_entry?: number;
  fill_entry_price?: number;
  entry_slippage_cost?: number;
  mid_at_exit?: number;
  fill_exit_price?: number;
  exit_slippage_cost?: number;
  entry_fee?: number;
  exit_fee?: number;
  depth_source?: string;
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
  total_fees?: number;
  total_slippage?: number;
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
