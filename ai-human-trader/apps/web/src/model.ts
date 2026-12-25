export type Frame = '1h' | '15m' | '5m' | '1m' | '15s';
export const frames: Frame[] = ['1h', '15m', '5m', '1m', '15s'];

export interface Config {
  instrument: 'NQ' | 'MNQ'; contract_expiry: string; mode: 'SIMULATION' | 'OBSERVE_ONLY';
  contracts: number; maximum_position_size: number; tp_ticks: number; sl_ticks: number;
  direction: 'LONG' | 'SHORT' | 'BOTH'; timeframes: Frame[]; confidence: number;
  max_daily_loss: number; max_daily_profit: number | null; max_trades: number;
  max_consecutive_losses: number; cooldown_s: number; session: 'RTH' | 'ETH';
  trading_start: string; trading_end: string; max_slippage_ticks: number;
  max_spread_ticks: number; max_data_age_s: number; max_decision_age_s: number; max_ai_cost: number;
  max_open_positions: 1; news_filter: boolean; ai_interval_s: number;
  sim_latency_ms: number; sim_slippage_ticks: number; commission_per_side: number; participation: number;
}
export interface Candle { time: number; open: number; high: number; low: number; close: number; volume: number; vwap: number }
export interface Tick { timestamp: string; bid: number | null; ask: number | null; last: number; volume: number }
export interface Intelligence {
  regime: string; atr?: number; support?: number | null; resistance?: number | null;
  volatility_ratio?: number; swing_highs?: number[]; swing_lows?: number[];
}
export interface Decision {
  action: string; market_regime: string; higher_timeframe_bias: string; market_structure: string;
  setup_type: string; confidence_score: number; key_observations: string[];
  supporting_evidence: string[]; conflicting_evidence: string[];
  entry_zone_min: number | null; entry_zone_max: number | null;
  setup_status: string; entry_trigger: string; decision_reason: string; next_observation: string;
  estimated_available_room_ticks: number | null; valid_until_utc: string;
}
export interface Lot { id: string; quantity: number; price: number; tp: number; sl: number }
export interface Journal { id: string; kind: string; timestamp: string; message: string; action?: string; risk_result?: string }
export interface Levels {
  vwap?: number; session_high?: number; session_low?: number; previous_day_high?: number | null;
  previous_day_low?: number | null; opening_range?: [number, number] | null;
  poc?: number; vah?: number; val?: number; profile?: [number, number][];
  order_flow?: { level1: boolean; classified_trades_complete: boolean; cumulative_delta: number | null }
}
export interface Snapshot {
  configuration: Config; mode: string; state: string; running: boolean; source: string | null;
  run_id: string | null; replay: [number, number]; data_status: string; broker_status: string;
  cross_demo: {
    configured: boolean; armed: boolean; busy: boolean;
    run: { account: string; stage: string; detail: string | null; strategy_id: number | null;
      entry_order_id: number | null; fill_price: number | null; target_order_id: number | null;
      stop_order_id: number | null; target_price: number | null; stop_price: number | null } | null;
  };
  ai_status: string; tick: Tick | null; market_day: string | null;
  features: Partial<Record<Frame, Intelligence>>; levels: Levels;
  charts: Partial<Record<Frame, Candle[]>>; decision: Decision | null; opportunity_score: number | null;
  risk_reason: string | null; position: Lot[]; position_side: string | null; pending_quantity: number;
  realized: number; unrealized: number | null; trades_today: number; loss_streak: number;
  ai_cost: number; latencies: Record<string, number>; journal: Journal[];
  contract: { instrument: string; contract_expiry: string; tick_size: number; point_value: number };
}
export interface Trade {
  id: string; instrument: string; contract_expiry: string; side: string; quantity: number;
  entry_price: number; exit_price: number; pnl: number; commissions: number; mae_ticks: number;
  mfe_ticks: number; entry_at: string; exit_at: string; exit_reason: string;
  entry_images: string[]; exit_images: string[]; entry_slippage_ticks: number; tp_ticks: number;
  sl_ticks: number; regime: string; setup: string; model: string; prompt: string;
}
export interface TradeEvent { sequence: number; data: { trade: Trade; source: string; run_id: string | null } }
export interface TradeDetail { trade: Trade; source: string; decision: { proposal: Decision; input_context: unknown } | null }
export interface Stats {
  total_trades: number; net_profit: number; win_rate: number | null; profit_factor: number | null;
  expectancy: number | null; maximum_drawdown: number; average_mae_ticks?: number; average_mfe_ticks?: number;
  sharpe?: number | null; sortino?: number | null; api_cost: number; history_limit_reached: boolean;
  segments: Record<string, Record<string, string | number>[]>;
}
