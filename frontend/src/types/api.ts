export interface PolicyCenterEvent {
  id: string;
  title: string;
  published_at: string;
  confidence: number | null;
  summary: string;
  source_url?: string | null;
}

export interface IndustryExposureNode {
  id: string;
  name: string;
  exposure_delta_pct: number | null;
  weight: number;
  direction: 'long' | 'short' | 'neutral';
}

export interface ProposalOrbitNode {
  id: string;
  ticker: string;
  industry_id: string;
  direction: 'long' | 'short';
  delta_pct: number | null;
  confidence: number | null;
  scheme_id: string | null;
  experiment_id: string | null;
}

export interface GraphPulseResponse {
  mode: 'live' | 'degraded' | 'demo';
  center_event: PolicyCenterEvent | null;
  industries: IndustryExposureNode[];
  proposals: ProposalOrbitNode[];
  kpis: {
    trigger_rate_pct: number | null;
    win_rate_30d_pct: number | null;
    sync_latency_ms: number | null;
    active_proposals_count: number | null;
  };
}

export type Numeric = string | number;

export interface Signal {
  id: string;
  title: string;
  url?: string;
  published_at?: string;
  priority: string;
  latency_seconds?: number;
  strategy?: { summary: string };
  verification?: { summary: string };
}

export interface Dashboard {
  quota: {
    model: string;
    configured: boolean;
    rpd_remaining?: number;
    buckets_allocated?: Record<string, number>;
  };
  recent: Signal[];
  review: { session: string; review: { summary: string; corrections: string[]; unresolved: string[] } } | null;
}

export interface PortfolioAccount {
  account_id: string;
  code: string;
  label: string;
  version: string;
  account_version?: string;
  active?: boolean;
  initial_cny: Numeric;
  initial_usd: Numeric;
  nav_cny: Numeric;
  nav_usd: Numeric;
  as_of: string | null;
  return_cny: Numeric | null;
  alpha_cny: Numeric | null;
  alpha_usd: Numeric | null;
  max_drawdown: Numeric;
  fills: number;
  benchmark_invested_at?: string | null;
  curve: { at: string; nav_cny: Numeric; nav_usd?: Numeric; drawdown: Numeric }[];
}

interface PortfolioRow {
  account_id: string;
  symbol: string;
  quantity: Numeric;
}

export interface Position extends PortfolioRow {
  average_cost: Numeric;
  realized_pnl: Numeric;
  sector: string | null;
}

export interface Order extends PortfolioRow {
  order_id: string;
  event_id: string | null;
  status: string;
  order_type: string;
  limit_price: Numeric | null;
  filled_quantity: Numeric;
  submitted_at: string;
}

export interface Fill extends PortfolioRow {
  fill_id: string;
  order_id: string;
  price: Numeric;
  commission: Numeric;
  realized_pnl_usd: Numeric;
  at: string;
}

export interface Decision {
  id: string;
  event_id: string;
  account_id: string;
  symbol: string;
  action: string;
  status: string;
  decided_at: string;
  confidence: Numeric | null;
  decision_reason?: string;
  detail?: string;
  source_urls?: string[];
}

export interface Controls {
  paused: boolean;
  cancel: boolean;
  flatten: boolean;
}

export interface Portfolio {
  version: string;
  as_of?: string;
  last_execution_at?: string | null;
  controls: Controls;
  accounts: PortfolioAccount[];
  positions: Position[];
  orders: Order[];
  fills: Fill[];
  decisions: Decision[];
  feed: { connected?: boolean; feed?: string; last_message_at?: string };
}

export interface Research {
  registry: {
    champion: { version: string; description?: string } | null;
    candidates: { version: string; stage: string }[];
  };
  calibration: {
    as_of: string;
    model_version: string | null;
    mature: number;
    positives: number;
    brier_score: number | null;
    bins: {
      mean_probability: number | null;
      observed_rate: number | null;
      observed_rate_ci95: [number, number] | null;
    }[];
  } | null;
}

export interface SettingsStatus {
  mode: 'full' | 'portfolio_only';
  bus_backend: 'kafka' | 'sqlite';
  portfolio_enabled: boolean;
  control_token_required: boolean;
  risk: { intraday_leverage: number; overnight_leverage: number };
  graph: { status: 'ready' | 'unavailable'; nodes: number | null; edges: number | null };
}

export interface Health {
  status: 'ready' | 'degraded';
  problems?: Record<string, string>;
  portfolio_problems?: Record<string, string>;
}
