import type { PlatformNavId } from '../components/streak/types';

export type ConnectionState =
  | 'CONNECTED'
  | 'DISCONNECTED'
  | 'CONNECTING'
  | 'EXPIRED'
  | 'UNCONFIGURED'
  | 'PLANNED'
  | 'ERROR';

export interface BrokerCapabilities {
  supports_trading: boolean;
  supports_market_data: boolean;
  supports_websocket: boolean;
  requires_oauth: boolean;
}

export interface BrokerSnapshot {
  broker_id: string;
  display_name: string;
  stage: 'active' | 'planned' | 'standby';
  state: ConnectionState;
  is_connected: boolean;
  capabilities: BrokerCapabilities;
  latency_ms: number | null;
  account_name: string;
  client_id: string;
  token_expires_at_ist: string | null;
  last_checked_at: string;
  message: string;
  can_reconnect: boolean;
  has_credentials: boolean;
  auth_mode: string;
  roadmap_note: string;
}

export interface BrokerCredSummary {
  has_api_key: boolean;
  has_api_secret: boolean;
  api_key_preview: string;
  redirect_uri: string;
  key_source?: 'env' | 'local_vault' | 'keychain' | 'none';
  secret_source?: 'env' | 'local_vault' | 'keychain' | 'none';
  redirect_source?: 'env' | 'local_vault' | 'keychain' | 'none';
  has_analytics_token?: boolean;
  analytics_token_preview?: string;
  analytics_token_source?: 'env' | 'local_vault' | 'keychain' | 'none';
  data_token_mode?: 'analytics_token' | 'oauth2' | 'none';
}

export interface HostEnvironmentStatus {
  system: string;
  machine: string;
  python_version: string;
  is_workstation: boolean;
  is_supervised_server: boolean;
  supervisor: string;
  risk_level: 'OK' | 'WARNING' | 'HIGH';
  advisory: string;
}

export interface MasterSyncBrokerInfo {
  broker_id: string;
  display_name: string;
  stage: string;
}

export interface BrokerDescriptor {
  broker_id: string;
  display_name: string;
  stage: string;
  capabilities: BrokerCapabilities;
}

export interface OverviewPayload {
  brokers: BrokerSnapshot[];
  broker_descriptors?: BrokerDescriptor[];
  master_sync_brokers?: MasterSyncBrokerInfo[];
  selections: {
    trading_broker: string;
    data_connection: string;
    updated_at: string;
  };
  credentials: Record<string, BrokerCredSummary | undefined>;
  host_environment?: HostEnvironmentStatus;
  runtime: {
    python_version: string;
    machine: string;
    system: string;
    ist_time: string;
    eager_instruments_loaded: boolean;
  };
}

export interface InstrumentStats {
  db_path: string;
  db_size_mb: number;
  total_instruments: number;
  fno_instruments?: number;
  counts_by_broker: Record<string, number>;
}

export interface InstrumentItem {
  broker_id: string;
  exchange: string;
  segment: string;
  trading_symbol: string;
  asset_symbol?: string;
  name: string;
  instrument_type: string;
  instrument_key: string;
  instrument_token: string | null;
  expiry?: string | null;
  strike?: number | null;
  lot_size?: number;
  tick_size?: number;
}

export interface FnoContractsPayload {
  underlying: string;
  exchange: string;
  contract_type: string;
  underlyings: string[];
  expiries: string[];
  strikes: number[];
  contracts: InstrumentItem[];
  count: number;
}

export interface OhlcvRow {
  ts_ist: string;
  trade_date: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  oi: number;
  source: string;
}

export interface DataRecordsPayload {
  symbol: string;
  exchange: string;
  timeframe: string;
  view_mode: 'snapshot' | 'full';
  total_rows: number;
  returned_rows: number;
  is_truncated: boolean;
  summary: {
    start_ts: string | null;
    end_ts: string | null;
    min_low: number | null;
    max_high: number | null;
    latest_close: number | null;
    change_pct: number | null;
    total_volume: number;
    latest_oi?: number;
  };
  rows: OhlcvRow[];
}

export interface DownloadResultPayload {
  ok: boolean;
  symbol: string;
  exchange: string;
  timeframe: string;
  provider: string;
  total_weekdays_in_range: number;
  existing_days_skipped: number;
  missing_days_count: number;
  missing_ranges_fetched: Array<{ from: string; to: string }>;
  api_calls_made: number;
  rows_inserted: number;
  cache_hit_only: boolean;
  message: string;
  snapshot: DataRecordsPayload;
}

export interface CatalogDataset {
  symbol: string;
  exchange: string;
  timeframe: string;
  row_count: number;
  start_date: string;
  end_date: string;
  provider: string;
}

export interface FeedSlotHealth {
  feed_id: string;
  display_name: string;
  role: 'primary' | 'standby';
  transport: string;
  status: 'CONNECTED' | 'STANDBY' | 'FAILOVER' | 'DISCONNECTED';
  active: boolean;
  ticks_received: number;
  error_count: number;
  reconnect_count: number;
  latency_ms: number | null;
  last_tick_ist: string | null;
  last_error: string;
}

export interface LiveQuote {
  symbol: string;
  exchange?: string;
  ltp: number | null;
  change_pct: number | null;
  source: string;
  note?: string;
  ts_ist: string;
}

export interface FeedManagerStatus {
  primary_feed: string;
  active_feed: string;
  in_failover: boolean;
  forced_failover: boolean;
  failover_count: number;
  last_failover_reason: string;
  watchlist: string[];
  slots: FeedSlotHealth[];
  quotes: LiveQuote[];
}

export interface KillSwitchState {
  armed: boolean;
  engaged: boolean;
  reason: string;
  engaged_at_ist: string | null;
  actor: string;
}

export interface AuditVerifyResult {
  valid: boolean;
  total_events: number;
  broken_index: number | null;
  broken_event_id: string | null;
  reason: string;
  head_hash: string;
}

export interface AuditEvent {
  id: string;
  ts_ist: string;
  event_type: string;
  actor: string;
  payload: Record<string, unknown>;
  payload_hash: string;
  prev_hash: string;
  chain_hash: string;
}

export interface LiveStatusPayload {
  ok: boolean;
  feeds: FeedManagerStatus;
  kill_switch: KillSwitchState;
  audit_verify: AuditVerifyResult;
  audit_events: AuditEvent[];
}

export interface PreflightCheck {
  id: string;
  name: string;
  passed: boolean;
  status: 'PASS' | 'WARN' | 'FAIL';
  severity: 'ERROR' | 'WARNING';
  message: string;
}

export interface PreflightPayload {
  ok: boolean;
  overall_ready: boolean;
  passed_count: number;
  total_count: number;
  blocking_failures: number;
  checked_at_ist: string;
  checks: PreflightCheck[];
}

export const ROADMAP_PHASES = [
  {
    phase: 'Phase 01',
    title: 'Hardened Upstox Hub & Security Fixes',
    detail:
      'Fixed Upstox logout endpoint, IST 03:30 AM daily reset boundary validation, 0o600 local vault secret storage (opt-in Keychain), and decoupled M2-friendly broker health probing.',
  },
  {
    phase: 'Phase 02',
    title: 'Zerodha Kite Connect Adapter (Active)',
    detail:
      'Implemented Kite OAuth SHA-256 checksum login, 06:00 AM IST boundary validation, lazy KiteTicker WebSocket feed, and active BrokerRegistry routing.',
  },
  {
    phase: 'Phase 03',
    title: 'SQLite Instrument Index & Gap-Only Data Hub (Active)',
    detail:
      'Indexed SQLite instrument master under 5 MB RSS, consolidated canonical core runtime interfaces, gap-only historical OHLCV downloads (0 API calls for cached dates), and Snapshot/Full data inspection.',
  },
  {
    phase: 'Phase 04',
    title: 'Hot-Standby Feed Failover & Kill Switch (Active)',
    detail:
      'Hot-standby primary-to-fallback market feed failover, 6-gate preflight safety & margin checks, persisted emergency kill switch, and SEBI SHA-256 hash-chained audit ledger.',
  },
  {
    phase: 'Phase 05',
    title: 'Screener, Backtester & Risk Console (Active)',
    detail:
      'Pure O(N) asynchronous multi-symbol technical screener, strategy backtester with equity/drawdown curve, and persistent portfolio risk limits integrated with live broker exposure and kill switch.',
  },
  {
    phase: 'Phase 06',
    title: 'Full Algo Trading Suite — Visual + Python, Portfolio Backtest, Options & Deployments (Active)',
    detail:
      'Dual Visual Block + Python (.py) strategy & scanner authoring, Individual & Portfolio backtesting (Shared Pool, Equal Split, Risk-Based) with 2026 Zerodha/Upstox charges, Paper & Live deployments (1-Click Alerts & Gated Auto-Execute), Technicals, Options Payoff Builder, Discover, and Baskets.',
  },
];

export const PLATFORM_NAV_ITEMS: Array<{
  id: PlatformNavId;
  label: string;
  group: 'workspace' | 'infra';
  subtitle: string;
}> = [
  { id: 'dashboard', label: 'Dashboard', group: 'workspace', subtitle: 'Command overview & quick actions' },
  { id: 'discover_strategies', label: 'Discover Strategies', group: 'workspace', subtitle: 'Curated visual & Python (.py) strategies with backtest preview' },
  { id: 'create_strategy', label: 'Create Strategy', group: 'workspace', subtitle: 'Basic, Advance & Python strategy builder with candlestick chart' },
  { id: 'deployed', label: 'Live Strategies', group: 'workspace', subtitle: 'Notification based trading, paper trade & gated auto-execute' },
  { id: 'options', label: 'Options Builder', group: 'workspace', subtitle: 'Multi-leg payoff charts & Black-Scholes Greeks' },
  { id: 'discover_scanners', label: 'Discover Scanners', group: 'workspace', subtitle: 'Pre-built visual & Python (.py) live scanners' },
  { id: 'create_scanner', label: 'Create Scanner', group: 'workspace', subtitle: 'Basic, Advance & Python scanners with Live & As-of-Date search' },
  { id: 'scanner_alerts', label: 'Scanner Alerts', group: 'workspace', subtitle: 'Live ENTERED / EXITED symbol alert subscriptions' },
  { id: 'technicals', label: 'Technicals', group: 'workspace', subtitle: 'Multi-timeframe gauges, pivots & S&R zones' },
  { id: 'baskets', label: 'Baskets', group: 'workspace', subtitle: 'Custom symbol baskets & NSE CSV universes' },
  { id: 'risk', label: 'Risk Limits', group: 'infra', subtitle: 'Capital & drawdown caps, Kill Switch & 6-gate preflight' },
  { id: 'terminal', label: 'Live Terminal', group: 'infra', subtitle: 'Low-latency order execution & live feed' },
  { id: 'connections', label: 'Connections', group: 'infra', subtitle: 'Broker OAuth, routing & historical data cache' },
];

export function formatCredentialSource(src?: string): string {
  if (src === 'env') return '.env';
  if (src === 'local_vault') return 'Local 0o600 Vault';
  if (src === 'keychain') return 'macOS Keychain';
  return 'Default';
}

export function getStatusLabel(state: ConnectionState, isProbing: boolean): string {
  if (isProbing) return 'Checking';
  switch (state) {
    case 'CONNECTED':
      return 'Connected';
    case 'DISCONNECTED':
      return 'Disconnected';
    case 'EXPIRED':
      return 'Token Expired';
    case 'UNCONFIGURED':
      return 'Credentials Needed';
    case 'PLANNED':
      return 'Planned (Phase 2)';
    case 'CONNECTING':
      return 'Connecting';
    default:
      return 'Error';
  }
}

export function getLedColorClass(state: ConnectionState, isProbing: boolean): string {
  if (isProbing || state === 'CONNECTING') {
    return 'bg-amber-600 shadow-[0_0_10px_rgba(217,119,6,0.7)]';
  }
  switch (state) {
    case 'CONNECTED':
      return 'bg-emerald-600 shadow-[0_0_10px_rgba(22,163,74,0.7)]';
    case 'PLANNED':
      return 'bg-slate-600';
    default:
      return 'bg-red-600 shadow-[0_0_10px_rgba(220,38,38,0.65)]';
  }
}
