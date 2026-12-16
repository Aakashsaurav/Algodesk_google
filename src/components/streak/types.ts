export interface ChargeBreakdown {
  turnover: number;
  brokerage: number;
  stt: number;
  exchange_txn: number;
  ipft?: number;
  clearing_charges?: number;
  sebi_fee: number;
  gst: number;
  stamp_duty: number;
  dp_charges: number;
  slippage_cost: number;
  statutory_and_brokerage: number;
  total_charges: number;
  total_cost_including_slippage?: number;
}

export interface ChargesConfigPreset {
  profile: string;
  segment: string;
  exchange: string;
  brokerage_flat_per_order: number;
  brokerage_pct: number;
  brokerage_is_flat_only: boolean;
  stt_buy_pct: number;
  stt_sell_pct: number;
  exchange_txn_pct: number;
  sebi_pct: number;
  gst_pct: number;
  stamp_duty_buy_pct: number;
  dp_charge_per_sell_scrip: number;
  slippage_bps: number;
}

export interface VisualOperandSpec {
  type: string;
  period?: number;
  multiplier?: number;
  param2?: number;
  offset?: number;
  value?: number;
  expr?: string;
  left_bars?: number;
  right_bars?: number;
  cluster_atr_multiplier?: number;
  min_strength?: number;
  htf_confluence?: boolean;
  benchmark?: string;
}

export interface VisualCondition {
  kind?: 'formula' | 'structured';
  expression?: string;
  left: VisualOperandSpec;
  operator: string;
  right: VisualOperandSpec;
  pct?: number;
  enabled?: boolean;
  timeframe?: string;
}

export interface VisualConditionGroup {
  logic: 'AND' | 'OR';
  conditions: Array<VisualCondition | VisualConditionGroup>;
  enabled?: boolean;
}

export interface VisualRuleDef {
  id?: string;
  kind: 'strategy' | 'screen';
  mode?: 'visual';
  builder_mode?: 'basic' | 'advance';
  category?: string;
  name: string;
  description?: string;
  universe?: string;
  basket_id?: string;
  default_symbols?: string[];
  timeframe?: string;
  chart_type?: 'candlestick' | 'heikin_ashi';
  side?: 'BUY' | 'SELL' | 'BOTH';
  segment?: string;
  stop_loss_pct?: number;
  take_profit_pct?: number;
  trailing_sl_pct?: number;
  trail_trigger_pct?: number;
  trail_step_pct?: number;
  intraday_square_off_time?: string | null;
  exit_unit?: 'pct' | 'points' | 'pnl';
  entry: VisualConditionGroup;
  exit?: VisualConditionGroup;
  seeded?: boolean;
  updated_at_ist?: string;
}

export interface BasketItem {
  id: string;
  name: string;
  description: string;
  exchange: string;
  symbols: string[];
  updated_at_ist?: string;
}

export interface DiscoverItem {
  id: string;
  category: 'strategy' | 'screen' | 'options';
  mode: 'visual' | 'python' | 'options';
  name: string;
  tagline: string;
  timeframe: string;
  segment: string;
  tags: string[];
  target_id: string;
  default_symbols?: string[];
  default_params?: Record<string, number | string | boolean>;
  default_spot?: number;
  default_step?: number;
  default_lot_size?: number;
}

export interface ParamSpecMeta {
  name: string;
  label: string;
  kind?: string;
  type?: 'int' | 'float' | 'bool' | 'str';
  default: number | string | boolean;
  min?: number;
  max?: number;
  min_val?: number | null;
  max_val?: number | null;
  step?: number;
  options?: string[] | null;
  help?: string;
  description?: string;
}

export interface PluginContractStatus {
  ok: boolean;
  checks?: Array<{ name: string; ok: boolean; detail?: string }>;
  failed_checks?: string[];
  error?: string;
}

export interface CustomIndicatorSpecMeta {
  id: string;
  name: string;
  description: string;
  source_file?: string;
  params: ParamSpecMeta[];
  contract_status?: PluginContractStatus;
}

export interface ScreenSpecMeta {
  id: string;
  name: string;
  description: string;
  source_file?: string;
  min_bars?: number;
  supports_multi_timeframe?: boolean;
  default_timeframes?: string[];
  params?: ParamSpecMeta[];
  contract_status?: PluginContractStatus;
}

export interface StrategySpecMeta {
  id: string;
  name: string;
  description: string;
  source_file?: string;
  params: ParamSpecMeta[];
  default_config?: Record<string, unknown>;
  contract_status?: PluginContractStatus;
}

export interface UniverseMeta {
  id: string;
  label: string;
  count: number;
  source?: string;
}

export interface StreakMetaPayload {
  ok: boolean;
  selections: { trading_broker: string; trading_connection?: string; data_connection: string };
  default_charges_profile?: string;
  screens: ScreenSpecMeta[];
  strategy_specs: StrategySpecMeta[];
  custom_indicators?: CustomIndicatorSpecMeta[];
  universes: UniverseMeta[];
  timeframes: Array<{ id: string; label: string; base: string; resampled: boolean }>;
  indicator_backends: Record<string, { available?: boolean; version?: string; label?: string }> | string[];
  charge_presets: {
    segments: Array<{ id: string; label: string }>;
    profiles: Record<string, Record<string, ChargesConfigPreset>>;
  };
  allocation_modes: Array<{ id: string; label: string }>;
  signal_rankings: Array<{ id: string; label: string }>;
  visual_operands: Array<{ id: string; label: string; kind: string; default_period: number | null }>;
  visual_operators: Array<{ id: string; label: string }>;
  visual_rules: VisualRuleDef[];
  baskets: BasketItem[];
  discover: DiscoverItem[];
  options_templates: Array<{ id: string; name: string; outlook: string; description: string }>;
  recent_backtests: BacktestRunSummary[];
  deployments_summary: DeploymentSummary;
}

export interface ScannerColumnSpec {
  key: string;
  label: string;
  fmt?: string;
  format?: string;
  decimals?: number;
  digits?: number;
  align?: 'left' | 'right';
}

export interface ScannerResultRow {
  symbol: string;
  exchange: string;
  close: number;
  ltp?: number;
  change_pct: number;
  volume?: number;
  signal?: string;
  score?: number;
  matched?: boolean;
  last_date?: string;
  last_ts?: string;
  last_ts_ist?: string;
  is_latest_bar?: boolean;
  live_updated_ist?: string;
  tick_direction?: 'up' | 'down' | 'flat';
  is_live?: boolean;
  [key: string]: unknown;
}

export interface ScannerAlertSubscription {
  id: string;
  name: string;
  description: string;
  mode: 'basic' | 'advance' | 'python' | 'visual';
  screen_id: string;
  rule_def?: VisualRuleDef | null;
  params?: Record<string, unknown>;
  universe: string;
  basket_id?: string | null;
  symbols: string[];
  exchange: string;
  timeframe: string;
  chart_type: string;
  frequency_sec: number;
  status: 'ACTIVE' | 'PAUSED';
  last_checked_ist?: string | null;
  evaluated_bar_ts_ist?: string | null;
  last_error?: string | null;
  last_matched_symbols: string[];
  last_matched_count: number;
  alerts_triggered: number;
  created_at_ist: string;
  updated_at_ist: string;
}

export interface ScannerAlertEvent {
  id: string;
  subscription_id: string;
  scanner_name: string;
  symbol: string;
  exchange: string;
  transition: 'ENTERED' | 'EXITED';
  ltp: number;
  change_pct: number;
  volume: number;
  signal: string;
  timeframe: string;
  bar_ts_ist?: string | null;
  ts_ist: string;
}

export interface ScannerDraftPreset {
  mode: 'basic' | 'advance' | 'python';
  rule?: VisualRuleDef;
  pythonScreenId?: string;
  name?: string;
  description?: string;
  universe?: string;
  basketId?: string;
  timeframe?: string;
  chartType?: 'candlestick' | 'heikin_ashi';
  isCopy?: boolean;
}

export interface StrategyDraftPreset {
  mode: 'basic' | 'advance' | 'python';
  rule?: VisualRuleDef;
  pythonStrategyId?: string;
  name?: string;
  description?: string;
  symbols?: string[];
  universe?: string;
  timeframe?: string;
  chartType?: 'candlestick' | 'heikin_ashi';
  segment?: string;
  isCopy?: boolean;
  openFullResult?: BacktestFullResult | null;
}

export interface DeploySpec {
  backtest_run_id?: string;
  mode?: string;
  allocation_mode?: string;
  capital_per_trade?: number | null;
  strategy_id: string;
  strategy_name?: string;
  strategy_mode: 'visual' | 'python';
  rule_def?: VisualRuleDef | null;
  params?: Record<string, unknown>;
  symbols: string[];
  exchange: string;
  timeframe: string;
  side?: 'BUY' | 'SELL' | 'BOTH';
  short_intraday_only?: boolean;
  initial_capital: number;
  max_open_positions?: number;
  risk_per_trade_pct?: number;
  stop_loss_pct: number;
  take_profit_pct: number;
  trailing_sl_pct: number;
  trail_trigger_pct?: number;
  trail_step_pct?: number;
  intraday_square_off_time?: string | null;
  charges_profile: string;
  segment: string;
  product?: string;
  evaluation_mode?: 'completed_bar' | 'intrabar';
  charges_overrides?: Record<string, unknown>;
  indicator_backend?: string;
  backtest_indicator_backend?: string;
  indicator_library_versions?: Record<string, string>;
  warmup_bars_enforced?: number;
}

export interface BacktestRunSummary {
  run_id: string;
  mode: 'individual' | 'portfolio';
  allocation_mode?: string;
  strategy: string;
  strategy_label: string;
  strategy_mode: 'visual' | 'python';
  symbols: string[];
  symbol_source?: string;
  timeframe: string;
  from_date: string;
  to_date: string;
  initial_capital: number;
  final_equity: number;
  gross_pnl: number;
  total_charges: number;
  net_pnl: number;
  total_return_pct: number;
  max_drawdown_pct: number;
  win_rate_pct: number;
  total_trades: number;
  charges_profile: string;
  segment: string;
  deploy_spec: DeploySpec;
  generated_at_ist: string;
}

export interface BacktestTradeRow {
  symbol?: string;
  side?: 'LONG' | 'SHORT';
  entry_date: string;
  exit_date: string;
  entry_bar_idx?: number;
  exit_bar_idx?: number;
  qty: number;
  entry_price: number;
  exit_price: number;
  gross_pnl: number;
  charges: number;
  slippage_cost?: number;
  entry_slippage_cost?: number;
  exit_slippage_cost?: number;
  slippage_bps?: number;
  spread_bps?: number;
  liquidity_tier?: string;
  execution_profile?: string;
  stop_slippage_applied?: boolean;
  slippage_reason?: string;
  total_cost_including_slippage?: number;
  pnl: number;
  return_pct: number;
  exit_reason: string;
}

export interface BackendTradeStats {
  total_pnl: number;
  total_trades: number;
  winning_trades: number;
  losing_trades: number;
  breakeven_trades: number;
  win_rate_pct: number;
  profit_factor: number | null;
  profit_factor_infinite?: boolean;
  profit_factor_display?: string;
  realized_max_drawdown_pct?: number;
  realized_max_drawdown_inr?: number;
  max_winning_streak: number;
  max_losing_streak: number;
  max_gain: number;
  max_loss: number;
  avg_win: number;
  avg_loss: number;
  avg_trade_pnl: number;
  weekday_summary?: Array<{
    day: string;
    avg: number;
    max_profit: number;
    max_loss: number;
    count: number;
  }>;
}

export interface BackendMonthlyReturn {
  month_key: string;
  year: number;
  month: number;
  start_equity: number;
  end_equity: number;
  pnl: number;
  return_pct: number;
  trades: number;
}

export interface DataAdjustmentSummary {
  mode: string;
  mode_label?: string;
  status: string;
  status_label?: string;
  as_of_date?: string | null;
  corporate_actions_as_of?: string | null;
  corporate_actions_source?: string | null;
  actions_applied_count?: number;
  recorded_actions_count?: number;
  dataset_hash?: string;
  symbols_checked?: number;
  unadjusted_discontinuities_count?: number;
  summary?: string;
}

export interface BacktestFullResult extends BacktestRunSummary {
  ok: boolean;
  side?: 'LONG' | 'SHORT' | 'BOTH';
  short_intraday_only?: boolean;
  capital_per_trade?: number | null;
  trail_trigger_pct?: number;
  trail_step_pct?: number;
  intraday_square_off_time?: string | null;
  long_trades?: number;
  short_trades?: number;
  holding_type?: string;
  start_time?: string | null;
  end_time?: string | null;
  indicator_columns?: string[];
  has_ohlcv_export?: boolean;
  adjustment_mode?: string;
  data_adjustment?: DataAdjustmentSummary;
  dataset_hash?: string;
  as_of_date?: string;
  indicator_backend?: string;
  indicator_backend_requested?: string;
  indicator_backend_explicit_opt_in?: boolean;
  indicator_library_versions?: Record<string, string>;
  max_recursive_period?: number;
  warmup_bars_enforced?: number;
  cost_model?: {
    profile: string;
    segment: string;
    segment_label?: string;
    holding_type?: string;
    slippage_bps?: number;
    spread_bps?: number;
  };
  cagr_pct: number | null;
  annualized_return_pct?: number | null;
  duration_days?: number;
  cagr_methodology?: string;
  sample_warning?: string | null;
  reproducibility_manifest?: Record<string, unknown>;
  warnings?: string[];
  sharpe_ratio: number | null;
  daily_sharpe_ratio?: number | null;
  bar_sharpe_ratio?: number | null;
  sharpe_daily?: number | null;
  sharpe_bar?: number | null;
  sharpe_suppressed?: boolean;
  sharpe_warning?: string | null;
  sortino_ratio?: number | null;
  sortino_suppressed?: boolean;
  risk_free_rate_pct?: number;
  realized_max_drawdown_pct?: number;
  realized_max_drawdown_inr?: number;
  max_drawdown_inr?: number;
  max_drawdown_method?: string;
  universe_point_in_time?: boolean;
  survivorship_status?: 'point_in_time_verified' | 'survivor_biased' | string;
  survivorship_label?: string;
  survivorship_gated_entries?: number;
  futures_margin_pct?: number;
  risk_gate?: {
    enabled?: boolean;
    kill_switch_triggered?: boolean;
    daily_loss_halt_days?: string[];
    rejected_counts?: Record<string, number>;
    total_rejected?: number;
    effective_limits?: Record<string, unknown>;
  };
  execution_profile?: string;
  liquidity_tier?: string;
  statutory_and_brokerage_charges?: number;
  slippage_cost?: number;
  total_cost_including_slippage?: number;
  net_pnl_before_slippage?: number;
  pnl_breakdown?: {
    gross_pnl: number;
    statutory_and_brokerage_charges: number;
    net_pnl_before_slippage: number;
    slippage_cost: number;
    total_charges: number;
    total_cost_including_slippage?: number;
    net_pnl_after_slippage: number;
  };
  execution_assumptions?: {
    execution_profile?: string;
    liquidity_tier?: string;
    entry_fill?: string;
    stop_fill?: string;
    stop_slippage_applied?: boolean;
    same_bar_exit?: boolean;
    entry_bar_stop_checked?: boolean;
    no_same_bar_strategy_exit?: boolean;
    trailing_stop_extreme_rule?: string;
    sharpe_method?: string;
    risk_free_rate_pct?: number;
    slippage_bps?: number | null;
    spread_bps?: number | null;
    max_volume_participation_pct?: number | null;
    tick_alignment?: string;
  };
  profit_factor: number | null;
  profit_factor_infinite?: boolean;
  profit_factor_display?: string;
  winning_trades?: number;
  losing_trades?: number;
  breakeven_trades?: number;
  max_winning_streak?: number;
  max_losing_streak?: number;
  stats_net?: BackendTradeStats;
  stats_gross?: BackendTradeStats;
  monthly_returns?: BackendMonthlyReturn[];
  monthly_returns_gross?: BackendMonthlyReturn[];
  charges_breakdown: ChargeBreakdown;
  equity_curve: Array<{ date: string; equity: number; drawdown_pct: number; open_positions?: number }>;
  per_symbol: Array<{
    symbol: string;
    bars: number;
    trades: number;
    wins?: number;
    losses?: number;
    breakeven_trades?: number;
    win_rate_pct: number;
    max_win_streak?: number;
    max_loss_streak?: number;
    profit_factor?: number | null;
    profit_factor_infinite?: boolean;
    profit_factor_display?: string;
    gross_pnl: number;
    charges: number;
    statutory_and_brokerage_charges?: number;
    slippage_cost?: number;
    total_cost_including_slippage?: number;
    net_pnl_before_slippage?: number;
    charges_breakdown?: ChargeBreakdown;
    net_pnl: number;
    return_pct?: number;
    contribution_pct?: number;
    cagr_pct?: number;
    max_drawdown_pct?: number;
    stats_net?: BackendTradeStats;
    stats_gross?: BackendTradeStats;
    monthly_returns?: BackendMonthlyReturn[];
    monthly_returns_gross?: BackendMonthlyReturn[];
  }>;
  trades: BacktestTradeRow[];
  errors?: Array<{ symbol: string; error: string }>;
}

export interface DeploymentSummary {
  total_deployments: number;
  running_count: number;
  paper_count: number;
  live_count: number;
  paper_net_pnl: number;
  live_net_pnl: number;
  total_charges: number;
  pending_alerts_count: number;
  active_oms_orders_count?: number;
  total_orders_count?: number;
  total_trades_count?: number;
}

export interface OmsOrderRecord {
  client_order_id: string;
  broker_order_id: string;
  deployment_id: string;
  deployment_name?: string;
  broker_id: string;
  exec_mode?: string;
  mode?: string;
  symbol: string;
  exchange: string;
  side: string;
  product: string;
  order_type: string;
  quantity?: number;
  qty?: number;
  filled_quantity?: number;
  filled_qty?: number;
  average_fill_price?: number;
  avg_price?: number;
  limit_price?: number | null;
  status: string;
  reason?: string;
  rejection_reason?: string;
  error_class?: string;
  tenant_id?: string;
  slice_order_ids?: string[];
  created_at_ist: string;
  updated_at_ist: string;
}

export interface DeploymentTradeRow {
  id: string;
  deployment_id?: string;
  deployment_name?: string;
  exec_mode?: string;
  symbol: string;
  side: string;
  qty: number;
  entry_price: number;
  exit_price: number;
  gross_pnl: number;
  charges: number;
  net_pnl: number;
  reason: string;
  broker_order_id?: string;
  executed_at_ist: string;
}

export interface DeploymentRecord {
  id: string;
  name: string;
  exec_mode: 'paper' | 'live_alert' | 'live_auto';
  evaluation_mode?: 'completed_bar' | 'intrabar';
  product?: string;
  status: string;
  protection_mode?: string;
  entries_blocked?: boolean;
  strategy_id: string;
  strategy_name: string;
  strategy_mode: 'visual' | 'python';
  symbols: string[];
  exchange: string;
  timeframe: string;
  side?: string;
  short_intraday_only?: boolean;
  allocation_mode: string;
  capital_per_trade?: number | null;
  max_open_positions?: number;
  charges_profile: string;
  segment: string;
  stop_loss_pct: number;
  take_profit_pct: number;
  trailing_sl_pct: number;
  trail_trigger_pct?: number;
  trail_step_pct?: number;
  intraday_square_off_time?: string | null;
  initial_capital: number;
  cash: number;
  equity: number;
  realized_pnl: number;
  unrealized_pnl: number;
  net_pnl: number;
  return_pct: number;
  total_charges: number;
  open_positions_count: number;
  positions: Array<{
    symbol: string;
    qty: number;
    side?: string;
    entry_price: number;
    last_price: number;
    highest_price: number;
    entry_charges: number;
    entry_at_ist: string;
    active_stop?: number | null;
    trail_steps?: number;
    trail_armed?: boolean;
    broker_stop_client_order_id?: string | null;
    broker_stop_order_id?: string | null;
    broker_stop_trigger_price?: number | null;
    broker_stop_status?: string | null;
    broker_stop_updated_at_ist?: string | null;
  }>;
  orders_count?: number;
  orders?: OmsOrderRecord[];
  trades_count: number;
  trades: DeploymentTradeRow[];
  last_note: string;
  created_at_ist: string;
  updated_at_ist: string;
}

export interface ActionableAlert {
  id: string;
  deployment_id: string;
  deployment_name: string;
  symbol: string;
  exchange: string;
  instrument_key: string;
  side: 'BUY' | 'SELL';
  qty: number;
  signal_price: number;
  reason: string;
  product: string;
  status: 'PENDING' | 'EXECUTED' | 'DISMISSED' | 'BLOCKED' | 'FAILED';
  broker_order_id?: string;
  note?: string;
  created_at_ist: string;
  resolved_at_ist?: string;
}

export interface DeploymentsPayload {
  ok: boolean;
  summary: DeploymentSummary;
  deployments: DeploymentRecord[];
  trades?: DeploymentTradeRow[];
  total_trades_count?: number;
  trades_limit?: number;
  trades_offset?: number;
  trades_truncated?: boolean;
  orders?: OmsOrderRecord[];
  oms_orders?: OmsOrderRecord[];
  total_orders_count?: number;
  orders_limit?: number;
  orders_offset?: number;
  orders_truncated?: boolean;
  alerts: ActionableAlert[];
  pending_alerts: ActionableAlert[];
  kill_switch: { engaged: boolean; reason?: string };
  generated_at_ist: string;
}

export interface SRZoneSpan {
  zone_id: string;
  level_type: 'Support' | 'Resistance' | 'support' | 'resistance';
  zone_low: number;
  zone_high: number;
  representative_price: number;
  start_bar_index: number;
  start_ts: string;
  end_bar_index: number;
  end_ts: string;
  peak_strength: number;
  final_strength: number;
  classification: 'Major' | 'Minor' | 'Weak';
  touches: number;
  reactions: number;
  confluence_count: number;
  confluence_timeframes: string[];
  status: string;
  timeframe: string;
}

export interface SRValidationBucket {
  count: number;
  success_rate_pct: number;
  avg_mfe_atr: number;
  avg_mae_atr: number;
  avg_mfe_pct: number;
  avg_mae_pct: number;
  avg_return_pct: number;
  edge_ratio: number;
  avg_reaction_bars: number | null;
}

export interface SRValidationEventRow extends SRValidationBucket {
  event: string;
}

export interface SRValidationTierRow extends SRValidationBucket {
  tier: string;
}

export interface SRValidationRegimeRow extends SRValidationBucket {
  regime: string;
}

export interface SRValidationHorizonRow extends SRValidationBucket {
  horizon_bars: number;
}

export interface SRValidationSummary {
  total_events: number;
  overall_success_rate_pct: number;
  bounce_success_rate_pct: number;
  bounce_count: number;
  rejection_success_rate_pct: number;
  rejection_count: number;
  breakout_success_rate_pct: number;
  breakout_count: number;
  retest_success_rate_pct: number;
  retest_count: number;
  false_breakout_rate_pct: number;
  avg_mfe_atr: number;
  avg_mae_atr: number;
  avg_mfe_pct: number;
  avg_mae_pct: number;
  edge_ratio: number;
  avg_reaction_bars: number | null;
}

export interface SRValidationBaselineRow extends SRValidationBucket {
  id: string;
  label: string;
  lift_vs_baseline_pp: number;
  edge_ratio_lift: number;
}

export interface SRValidationReport {
  ok: boolean;
  timeframe: string;
  canonical_timeframe?: string;
  exchange?: string;
  universe?: string;
  universe_label?: string;
  from_date?: string;
  to_date?: string;
  provider?: string;
  symbols_evaluated: string[];
  symbol_count: number;
  total_bars_analyzed: number;
  horizons: number[];
  primary_horizon_bars: number;
  htf_confluence: boolean;
  weights: Record<string, number>;
  summary: SRValidationSummary;
  by_event: SRValidationEventRow[];
  by_strength_tier: SRValidationTierRow[];
  by_regime: SRValidationRegimeRow[];
  by_horizon: SRValidationHorizonRow[];
  baselines: SRValidationBaselineRow[];
  missing_symbols?: Array<{ symbol: string; reason: string }>;
  generated_at_ist?: string;
}

export type PlatformNavId =
  | 'dashboard'
  | 'discover_strategies'
  | 'create_strategy'
  | 'deployed'
  | 'options'
  | 'discover_scanners'
  | 'create_scanner'
  | 'scanner_alerts'
  | 'technicals'
  | 'baskets'
  | 'risk'
  | 'terminal'
  | 'connections';

export interface OptimizableParamSpec {
  key: string;
  label: string;
  group: 'strategy' | 'visual_rule' | 'risk';
  type: 'int' | 'float' | 'str';
  default: number | string;
  min?: number;
  max?: number;
  step?: number;
  min_bound?: number | null;
  max_bound?: number | null;
  options?: string[];
}

export interface OptimizerScoreMetrics {
  score: number;
  net_pnl: number;
  gross_pnl: number;
  total_charges: number;
  total_return_pct: number;
  max_drawdown_pct: number;
  sharpe_ratio: number | null;
  profit_factor: number | null;
  profit_factor_infinite?: boolean;
  profit_factor_display?: string;
  calmar: number;
  win_rate_pct: number;
  total_trades: number;
  initial_capital: number;
  final_equity: number;
  feasible: boolean;
  constraint_reason?: string;
}

export interface MonteCarloTradeInput {
  pnl: number;
  entry_price?: number;
  exit_price?: number;
  qty?: number;
}

export interface MonteCarloQuantiles {
  p5: number;
  p25: number;
  p50: number;
  p75: number;
  p95: number;
  p99?: number;
  mean: number;
}

export interface MonteCarloFanPoint {
  step: number;
  trade_idx: number;
  actual: number;
  p5: number;
  p25: number;
  p50: number;
  p75: number;
  p95: number;
}

export interface MonteCarloHistBin {
  bin_from: number;
  bin_to: number;
  label: string;
  count: number;
  pct: number;
}

export interface MonteCarloResult {
  ok: boolean;
  insufficient_trades: boolean;
  config: {
    simulations: number;
    mode: 'shuffle' | 'resample';
    skip_trade_pct: number;
    extra_slippage_bps: number;
    seed: number;
    trade_count: number;
    avg_trades_per_sim?: number;
    initial_capital: number;
  };
  baseline: {
    final_equity: number;
    net_pnl: number;
    return_pct: number;
    max_drawdown_pct: number;
    total_trades: number;
  };
  final_equity: MonteCarloQuantiles;
  return_pct: MonteCarloQuantiles;
  max_drawdown_pct: MonteCarloQuantiles;
  probabilities: {
    profit_pct: number;
    beat_baseline_pct: number;
    dd_over_10_pct: number;
    dd_over_20_pct: number;
    ruin_pct: number;
  };
  fan_curve: MonteCarloFanPoint[];
  dd_histogram: MonteCarloHistBin[];
  verdict: string;
  assumptions?: {
    is_forecast: boolean;
    methodology: string;
    sampling_mode: string;
    summary: string;
    modeled_stresses: string[];
    not_modeled: string[];
  };
}

export interface BayesianHistoryPoint {
  trial: number;
  score: number;
  best_score: number;
  phase: 'explore' | 'tpe';
  feasible: boolean;
}

export interface OptimizerTrialRow {
  rank?: number;
  trial_id: number;
  params: Record<string, number | string>;
  is_metrics: OptimizerScoreMetrics;
  oos_metrics?: OptimizerScoreMetrics | null;
  oos_efficiency_pct?: number | null;
  stability_score?: number | null;
  stability_label?: string;
  wf_wins?: number;
  mc_trades?: MonteCarloTradeInput[];
  mc_source?: string;
  mc_initial_capital?: number;
}

export interface OptimizerAxis {
  key: string;
  label: string;
  type: string;
  values: Array<number | string>;
}

export interface OptimizerHeatmapPayload {
  x_key: string;
  x_label: string;
  x_values: Array<number | string>;
  y_key: string;
  y_label: string;
  y_values: Array<number | string>;
  fixed_params: Record<string, number | string>;
  cells: Array<{
    trial_id: number;
    x: number | string;
    y: number | string;
    score: number;
    total_return_pct: number;
    profit_factor: number | null;
    profit_factor_infinite?: boolean;
    profit_factor_display?: string;
    max_drawdown_pct: number;
    total_trades: number;
    feasible: boolean;
  }>;
}

export interface WalkForwardFoldRow {
  fold: number;
  is_from: string;
  is_to: string;
  is_days: number;
  oos_from: string;
  oos_to: string;
  oos_days: number;
  best_params: Record<string, number | string>;
  is_metrics: OptimizerScoreMetrics;
  oos_metrics: OptimizerScoreMetrics;
  fold_wfe_pct: number;
}

export interface WalkForwardSummary {
  folds: WalkForwardFoldRow[];
  wf_mode: 'rolling' | 'anchored';
  overall_wfe_pct: number;
  stitched_initial_capital: number;
  stitched_final_equity: number;
  stitched_net_pnl: number;
  stitched_return_pct: number;
  stitched_max_drawdown_pct: number;
  stitched_profit_factor: number | null;
  stitched_profit_factor_infinite?: boolean;
  stitched_profit_factor_display?: string;
  stitched_win_rate_pct: number;
  stitched_total_trades: number;
  stitched_total_charges: number;
  stitched_equity_curve: Array<{
    date: string;
    equity: number;
    drawdown_pct: number;
    fold?: number;
  }>;
  verdict: string;
}

export interface OptimizerResult {
  ok: boolean;
  optimization_id: string;
  mode: 'portfolio' | 'individual';
  strategy: string;
  strategy_label: string;
  strategy_mode: 'python' | 'visual';
  timeframe: string;
  from_date: string;
  to_date: string;
  validation_mode: 'date_split' | 'three_way_split' | 'symbol_split' | 'combined_split' | 'walk_forward';
  wf_mode?: 'rolling' | 'anchored';
  split_summary?: {
    is_from: string;
    is_to: string;
    is_days: number;
    is_symbols: string[];
    is_symbol_source: string;
    oos_from: string;
    oos_to: string;
    oos_days: number;
    oos_symbols: string[];
    oos_symbol_source: string;
    validation_role?: string;
    final_test_from?: string;
    final_test_to?: string;
    final_test_days?: number;
    final_test_role?: string;
  };
  holdout_governance?: {
    holdout_key: string;
    status: 'SEALED_SINGLE_EVAL' | 'BLOCKED_ALREADY_REVEALED' | 'REUSED_HOLDOUT_NOT_INDEPENDENT';
    holdout_compromised: boolean;
    blocked: boolean;
    allow_holdout_reuse: boolean;
    reveal_count: number;
    first_opt_id?: string | null;
    last_opt_id?: string | null;
    first_revealed_at_ist?: string | null;
    last_revealed_at_ist?: string | null;
    message?: string;
  } | null;
  search_method: string;
  objective: string;
  min_trades: number;
  max_drawdown_cap?: number | null;
  total_grid_size: number;
  evaluated_trials: number;
  oos_validated_count?: number;
  is_symbols: string[];
  oos_symbols: string[];
  axes: OptimizerAxis[];
  recommended_params: Record<string, number | string>;
  final_test_metrics?: OptimizerScoreMetrics | null;
  final_test_selected_trial_id?: number | null;
  overfitting_diagnostics?: {
    evaluated_trials: number;
    observed_sharpe: number;
    trial_sharpe_std: number;
    expected_max_sharpe_null: number;
    deflated_sharpe_ratio: number;
    dsr_method?: string;
    dsr_gaussian_approx?: number;
    return_skewness?: number | null;
    return_excess_kurtosis?: number | null;
    sample_observations?: number;
    cscv_pbo?: number | null;
    cscv_slices?: number | null;
    cscv_combinations?: number | null;
    cscv_median_logit?: number | null;
    oos_rank_degradation: number;
    pbo_method: string;
    multiple_testing_risk: 'low' | 'moderate' | 'high';
    warning?: string | null;
  };
  walk_forward?: WalkForwardSummary;
  monte_carlo?: MonteCarloResult;
  mc_trades?: MonteCarloTradeInput[];
  mc_initial_capital?: number;
  mc_source?: string;
  bayesian_history?: BayesianHistoryPoint[];
  trials: OptimizerTrialRow[];
  heatmap?: OptimizerHeatmapPayload | null;
  load_errors?: Array<{ symbol: string; error: string }>;
  elapsed_ms: number;
  generated_at_ist: string;
}

