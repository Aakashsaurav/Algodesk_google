/*
 * AUTO-GENERATED FILE — DO NOT EDIT MANUALLY.
 * Source of truth: risk/schema.py (Pydantic RiskLimitsPolicy / RiskLimitsUpdateRequest)
 * Regenerate via:  python3 scripts/generate_risk_types.py
 */

/** Effective risk policy returned by GET /api/analytics/risk and POST /api/analytics/risk. */
export interface RiskLimitsPolicy {
  /** Total account risk capital envelope in INR. */
  total_capital_inr: number;
  /** Maximum single-order / single-position notional as a percentage of total capital. */
  max_capital_per_trade_pct: number;
  /** Maximum combined exposure across all open positions and pending orders in INR. */
  max_gross_exposure_inr: number;
  /** Daily realized + MTM loss cap in INR before blocking entries and triggering Kill Switch. */
  max_daily_loss_inr: number;
  /** Maximum simultaneous open positions allowed across the account. */
  max_open_positions: number;
  /** Percentage of available broker margin kept in reserve and excluded from order sizing. */
  min_margin_buffer_pct: number;
  /** Automatically engage the Emergency Kill Switch if daily loss breaches max_daily_loss_inr. */
  auto_engage_kill_switch: boolean;
  /** When Kill Switch engages (manual or automatic), flatten all open positions via market exit orders after cancelling working orders. */
  flatten_on_kill_switch: boolean;
  /** Derived single-order cap: total_capital_inr * (max_capital_per_trade_pct / 100). */
  effective_max_order_value_inr: number;
  /** ISO-8601 IST timestamp of the last persisted policy update. */
  updated_at_ist: string | null;
}

/** Strict write payload accepted by POST /api/analytics/risk (unknown fields rejected with HTTP 422). */
export interface RiskLimitsUpdateRequest {
  /** Total account risk capital envelope in INR. */
  total_capital_inr?: number;
  /** Maximum single-order / single-position notional as a percentage of total capital. */
  max_capital_per_trade_pct?: number;
  /** Maximum combined exposure across all open positions and pending orders in INR. */
  max_gross_exposure_inr?: number;
  /** Daily realized + MTM loss cap in INR before blocking entries and triggering Kill Switch. */
  max_daily_loss_inr?: number;
  /** Maximum simultaneous open positions allowed across the account. */
  max_open_positions?: number;
  /** Percentage of available broker margin kept in reserve and excluded from order sizing. */
  min_margin_buffer_pct?: number;
  /** Automatically engage the Emergency Kill Switch if daily loss breaches max_daily_loss_inr. */
  auto_engage_kill_switch?: boolean;
  /** When Kill Switch engages (manual or automatic), flatten all open positions via market exit orders after cancelling working orders. */
  flatten_on_kill_switch?: boolean;
}

export const WRITABLE_RISK_LIMIT_KEYS = [
  'total_capital_inr',
  'max_capital_per_trade_pct',
  'max_gross_exposure_inr',
  'max_daily_loss_inr',
  'max_open_positions',
  'min_margin_buffer_pct',
  'auto_engage_kill_switch',
  'flatten_on_kill_switch',
] as const;

export type WritableRiskLimitKey = (typeof WRITABLE_RISK_LIMIT_KEYS)[number];

export const DEFAULT_RISK_LIMITS_POLICY: RiskLimitsPolicy = {
  total_capital_inr: 500000.0,
  max_capital_per_trade_pct: 15.0,
  max_gross_exposure_inr: 400000.0,
  max_daily_loss_inr: 15000.0,
  max_open_positions: 5,
  min_margin_buffer_pct: 10.0,
  auto_engage_kill_switch: true,
  flatten_on_kill_switch: false,
  effective_max_order_value_inr: 75000.0,
  updated_at_ist: null,
};

export interface RiskTelemetry {
  capital_base_inr: number;
  available_margin_inr: number;
  used_margin_inr: number;
  open_positions_count: number;
  open_orders_count: number;
  pending_order_exposure_inr: number;
  gross_exposure_inr: number;
  exposure_utilization_pct: number;
  daily_pnl_inr: number;
  daily_loss_inr: number;
  daily_loss_utilization_pct: number;
  max_single_position_pct: number;
}

export interface RiskBreach {
  rule: string;
  severity: string;
  message: string;
}

export interface RiskKillSwitchState {
  engaged: boolean;
  reason?: string;
  engaged_at_ist?: string | null;
  updated_at_ist?: string | null;
}

export interface RiskEvaluationResponse {
  ok: boolean;
  trading_broker: string;
  broker_connected: boolean;
  broker_note: string;
  limits: RiskLimitsPolicy;
  telemetry: RiskTelemetry;
  breaches: RiskBreach[];
  status: 'HEALTHY' | 'STANDBY' | 'BREACHED' | string;
  kill_switch: RiskKillSwitchState;
  kill_switch_auto_triggered?: boolean;
  evaluated_at_ist: string;
}
