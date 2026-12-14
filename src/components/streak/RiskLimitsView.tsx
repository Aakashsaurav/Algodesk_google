import { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '../../utils/authClient';
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  OctagonAlert,
  RefreshCw,
  Save,
  Send,
  ShieldCheck,
  ShieldOff,
} from 'lucide-react';

import {
  DEFAULT_RISK_LIMITS_POLICY,
  type RiskBreach,
  type RiskEvaluationResponse,
  type RiskLimitsPolicy,
  type RiskLimitsUpdateRequest,
  type RiskTelemetry,
} from '../../types/riskPolicy.generated';

interface PreflightCheck {
  gate?: string;
  name?: string;
  passed?: boolean;
  ok?: boolean;
  detail?: string;
  message?: string;
}

interface WatchdogStatus {
  running?: boolean;
  interval_sec?: number;
  checks_run?: number;
  last_check_ist?: string | null;
  last_breach?: string | null;
  last_evaluation?: {
    status?: string;
    evaluated_at_ist?: string;
    breaches?: unknown[];
  } | null;
}

interface TelegramStatus {
  configured: boolean;
  bot_token_configured: boolean;
  bot_token_source?: string;
  chat_id_masked?: string;
  chat_id_configured?: boolean;
  enabled: boolean;
  notify_fills: boolean;
  notify_rejections: boolean;
  notify_daily_loss_breach: boolean;
  notify_kill_switch: boolean;
  notify_scanner_alerts: boolean;
}

export function RiskLimitsView() {
  const [limits, setLimits] = useState<RiskLimitsPolicy>(DEFAULT_RISK_LIMITS_POLICY);
  const [policyLoaded, setPolicyLoaded] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [telemetry, setTelemetry] = useState<Partial<RiskTelemetry>>({});
  const [breaches, setBreaches] = useState<RiskBreach[]>([]);
  const [killSwitch, setKillSwitch] = useState<{ engaged: boolean; reason?: string }>({ engaged: false });
  const [watchdog, setWatchdog] = useState<WatchdogStatus | null>(null);
  const [killReason, setKillReason] = useState('Manual operator halt');

  // Telegram alert preferences (bot token stays strictly in server .env)
  const [tg, setTg] = useState<TelegramStatus>({
    configured: false,
    bot_token_configured: false,
    enabled: true,
    notify_fills: true,
    notify_rejections: true,
    notify_daily_loss_breach: true,
    notify_kill_switch: true,
    notify_scanner_alerts: true,
  });
  const [tgChatIdInput, setTgChatIdInput] = useState('');
  const [tgBusy, setTgBusy] = useState(false);
  const [tgFeedback, setTgFeedback] = useState<{ ok: boolean; text: string } | null>(null);

  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [killBusy, setKillBusy] = useState(false);
  const [feedback, setFeedback] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);

  // 6-Gate Preflight Dry-Run state
  const [pfSymbol, setPfSymbol] = useState('RELIANCE');
  const [pfExchange, setPfExchange] = useState<'NSE' | 'BSE' | 'NFO' | 'BFO' | 'MCX'>('NSE');
  const [pfProduct, setPfProduct] = useState<'MIS' | 'CNC' | 'NRML'>('MIS');
  const [pfSide, setPfSide] = useState<'BUY' | 'SELL' | 'SHORT' | 'COVER'>('BUY');
  const [pfQty, setPfQty] = useState('10');
  const [pfPrice, setPfPrice] = useState('2500');
  const [pfBusy, setPfBusy] = useState(false);
  const [pfResult, setPfResult] = useState<{ allowed?: boolean; checks?: PreflightCheck[]; summary?: string } | null>(
    null
  );

  const applyEvaluationPayload = useCallback((riskBody: Partial<RiskEvaluationResponse>) => {
    if (riskBody.limits) {
      const src = riskBody.limits;
      const cap = Number(src.total_capital_inr ?? DEFAULT_RISK_LIMITS_POLICY.total_capital_inr);
      const pct = Number(src.max_capital_per_trade_pct ?? DEFAULT_RISK_LIMITS_POLICY.max_capital_per_trade_pct);
      setLimits({
        total_capital_inr: cap,
        max_capital_per_trade_pct: pct,
        max_gross_exposure_inr: Number(src.max_gross_exposure_inr ?? DEFAULT_RISK_LIMITS_POLICY.max_gross_exposure_inr),
        max_daily_loss_inr: Number(src.max_daily_loss_inr ?? DEFAULT_RISK_LIMITS_POLICY.max_daily_loss_inr),
        max_open_positions: Number(src.max_open_positions ?? DEFAULT_RISK_LIMITS_POLICY.max_open_positions),
        min_margin_buffer_pct: Number(src.min_margin_buffer_pct ?? DEFAULT_RISK_LIMITS_POLICY.min_margin_buffer_pct),
        auto_engage_kill_switch: Boolean(
          src.auto_engage_kill_switch ?? DEFAULT_RISK_LIMITS_POLICY.auto_engage_kill_switch
        ),
        flatten_on_kill_switch: Boolean(
          src.flatten_on_kill_switch ?? DEFAULT_RISK_LIMITS_POLICY.flatten_on_kill_switch
        ),
        effective_max_order_value_inr: Number(
          src.effective_max_order_value_inr ?? Math.round(cap * (pct / 100) * 100) / 100
        ),
        updated_at_ist: src.updated_at_ist ?? null,
      });
      setPolicyLoaded(true);
    }
    if (riskBody.telemetry) {
      setTelemetry(riskBody.telemetry);
    }
    if (Array.isArray(riskBody.breaches)) {
      setBreaches(
        riskBody.breaches.map((b) =>
          typeof b === 'string'
            ? { rule: 'policy', severity: 'WARNING', message: b }
            : {
                rule: String(b.rule || 'policy'),
                severity: String(b.severity || 'WARNING'),
                message: String(b.message || ''),
              }
        )
      );
    }
    if (riskBody.kill_switch) {
      setKillSwitch({
        engaged: Boolean(riskBody.kill_switch.engaged),
        reason: riskBody.kill_switch.reason,
      });
    }
  }, []);

  const loadRisk = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const [riskRes, ksRes, tgRes] = await Promise.all([
        apiFetch('/api/analytics/risk'),
        apiFetch('/api/live/status'),
        apiFetch('/api/notifications/telegram'),
      ]);
      const riskBody = (await riskRes.json().catch(() => ({}))) as Partial<RiskEvaluationResponse> & {
        detail?: string;
        watchdog?: WatchdogStatus;
      };
      const ksBody = await ksRes.json().catch(() => ({}));
      const tgBody = await tgRes.json().catch(() => null);

      if (!riskRes.ok) {
        setLoadError(riskBody.detail || `Could not load effective risk policy (HTTP ${riskRes.status}).`);
      } else {
        applyEvaluationPayload(riskBody);
      }

      const ks = riskBody.kill_switch || ksBody.kill_switch || (typeof ksBody.engaged === 'boolean' ? ksBody : null);
      if (ks) {
        setKillSwitch({ engaged: Boolean(ks.engaged), reason: ks.reason });
      }
      if (ksBody.watchdog || riskBody.watchdog) {
        setWatchdog((ksBody.watchdog || riskBody.watchdog) as WatchdogStatus);
      }
      if (tgBody && typeof tgBody === 'object' && typeof tgBody.enabled === 'boolean') {
        setTg(tgBody as TelegramStatus);
      }
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : 'Failed to reach risk policy endpoint.');
    } finally {
      setLoading(false);
    }
  }, [applyEvaluationPayload]);

  useEffect(() => {
    void loadRisk();
  }, [loadRisk]);

  const handleSaveTelegram = async () => {
    setTgBusy(true);
    setTgFeedback(null);
    try {
      const payload: Record<string, unknown> = {
        enabled: tg.enabled,
        notify_fills: tg.notify_fills,
        notify_rejections: tg.notify_rejections,
        notify_daily_loss_breach: tg.notify_daily_loss_breach,
        notify_kill_switch: tg.notify_kill_switch,
        notify_scanner_alerts: tg.notify_scanner_alerts,
      };
      if (tgChatIdInput.trim()) {
        payload.chat_id = tgChatIdInput.trim();
      }
      const res = await apiFetch('/api/notifications/telegram', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Could not update Telegram settings.');
      setTg(body as TelegramStatus);
      setTgChatIdInput('');
      setTgFeedback({ ok: true, text: 'Telegram alert preferences saved.' });
    } catch (err) {
      setTgFeedback({ ok: false, text: err instanceof Error ? err.message : 'Save failed.' });
    } finally {
      setTgBusy(false);
    }
  };

  const handleSendTelegramTest = async () => {
    setTgBusy(true);
    setTgFeedback(null);
    try {
      const res = await apiFetch('/api/notifications/telegram/test', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok || body.sent === false) {
        throw new Error(body.reason || body.detail || 'Test alert could not be delivered.');
      }
      setTgFeedback({ ok: true, text: 'Test alert delivered to your Telegram chat.' });
    } catch (err) {
      setTgFeedback({ ok: false, text: err instanceof Error ? err.message : 'Test alert failed.' });
    } finally {
      setTgBusy(false);
    }
  };

  const handleSaveLimits = async () => {
    setSaving(true);
    setFeedback(null);
    try {
      // Strictly construct the canonical RiskLimitsUpdateRequest (extra fields are forbidden by the API)
      const payload: RiskLimitsUpdateRequest = {
        total_capital_inr: Number(limits.total_capital_inr),
        max_capital_per_trade_pct: Number(limits.max_capital_per_trade_pct),
        max_gross_exposure_inr: Number(limits.max_gross_exposure_inr),
        max_daily_loss_inr: Number(limits.max_daily_loss_inr),
        max_open_positions: Math.trunc(Number(limits.max_open_positions)),
        min_margin_buffer_pct: Number(limits.min_margin_buffer_pct),
        auto_engage_kill_switch: Boolean(limits.auto_engage_kill_switch),
        flatten_on_kill_switch: Boolean(limits.flatten_on_kill_switch),
      };
      const res = await apiFetch('/api/analytics/risk', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const body = (await res.json().catch(() => ({}))) as Partial<RiskEvaluationResponse> & {
        detail?: string | Array<{ loc?: unknown[]; msg?: string }>;
      };
      if (!res.ok) {
        const errDetail = Array.isArray(body.detail)
          ? body.detail.map((d) => d.msg || JSON.stringify(d)).join('; ')
          : body.detail;
        throw new Error(errDetail || 'Could not update risk limits.');
      }
      applyEvaluationPayload(body);
      setFeedback({
        type: 'ok',
        text: 'Risk policy saved and verified against backend pre-trade & watchdog guardrails.',
      });
    } catch (err) {
      setFeedback({ type: 'err', text: err instanceof Error ? err.message : 'Save failed.' });
    } finally {
      setSaving(false);
    }
  };

  const handleToggleKillSwitch = async (engage: boolean) => {
    setKillBusy(true);
    setFeedback(null);
    try {
      const res = await apiFetch('/api/live/kill-switch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          engaged: engage,
          reason: engage ? killReason : 'Operator resumed trading',
          cancel_open_orders: engage,
          flatten_positions: engage ? Boolean(limits.flatten_on_kill_switch) : false,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Kill switch toggle failed.');
      setKillSwitch({ engaged: engage, reason: engage ? killReason : undefined });
      setFeedback({
        type: 'ok',
        text: engage
          ? limits.flatten_on_kill_switch
            ? 'Emergency Kill Switch ENGAGED — working orders cancelled and open positions flattened.'
            : 'Emergency Kill Switch ENGAGED — working orders cancelled and remaining positions kept on SL/TP protection.'
          : 'Kill Switch released.',
      });
    } catch (err) {
      setFeedback({ type: 'err', text: err instanceof Error ? err.message : 'Toggle failed.' });
    } finally {
      setKillBusy(false);
    }
  };

  const handleRunPreflight = async () => {
    setPfBusy(true);
    setPfResult(null);
    try {
      const res = await apiFetch('/api/live/preflight', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          symbol: pfSymbol.trim().toUpperCase() || 'RELIANCE',
          exchange: pfExchange,
          side: pfSide,
          quantity: Math.max(1, Number.parseInt(pfQty, 10) || 1),
          price: Math.max(0, Number(pfPrice) || 0),
          product: pfProduct,
        }),
      });
      const body = await res.json().catch(() => ({}));
      setPfResult({
        allowed: Boolean(body.allowed ?? body.passed ?? res.ok),
        checks: Array.isArray(body.checks) ? body.checks : Array.isArray(body.gates) ? body.gates : [],
        summary: body.message || body.detail || (body.allowed ? 'All preflight safety gates passed.' : 'Blocked by preflight gate.'),
      });
    } catch (err) {
      setPfResult({
        allowed: false,
        checks: [],
        summary: err instanceof Error ? err.message : 'Preflight check failed.',
      });
    } finally {
      setPfBusy(false);
    }
  };

  const effectiveMaxOrderValue =
    Math.round(limits.total_capital_inr * (limits.max_capital_per_trade_pct / 100) * 100) / 100;
  const exposureUsed = Number(telemetry.gross_exposure_inr ?? 0);
  const exposurePct =
    limits.max_gross_exposure_inr > 0
      ? Math.min(100, (exposureUsed / limits.max_gross_exposure_inr) * 100)
      : 0;
  const dailyLoss = Number(telemetry.daily_loss_inr ?? 0);
  const lossPct =
    limits.max_daily_loss_inr > 0
      ? Math.min(100, (dailyLoss / limits.max_daily_loss_inr) * 100)
      : 0;

  return (
    <div className="space-y-5">
      {/* Page Header */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-xl font-bold tracking-tight text-slate-100">Risk Limits &amp; Execution Guardrails</h2>
          <p className="mt-0.5 text-xs text-slate-400">
            Centralized capital caps, daily drawdown limits, emergency Kill Switch, and 6-gate order preflight verification.
          </p>
        </div>
        <button
          type="button"
          onClick={() => void loadRisk()}
          className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-slate-700 bg-[#111827] px-3.5 text-xs font-semibold text-slate-200 hover:border-sky-400"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
          <span>Refresh Policy</span>
        </button>
      </div>

      {/* Load Failure Warning (never silently mask failed GET with local defaults) */}
      {loadError && (
        <div className="rounded-xl border border-amber-800/80 bg-amber-950/40 p-4 text-xs text-amber-200">
          <div className="flex items-center gap-2 font-semibold text-amber-300">
            <AlertTriangle className="h-4 w-4" />
            <span>Could Not Load Active Server Risk Policy</span>
          </div>
          <p className="mt-1 text-amber-200/90">{loadError}</p>
        </div>
      )}

      {/* Active Breaches Banner */}
      {(breaches.length > 0 || killSwitch.engaged) && (
        <div className="rounded-xl border border-red-800/80 bg-red-950/40 p-4 text-xs text-red-200">
          <div className="flex items-center gap-2 font-semibold text-red-300">
            <AlertTriangle className="h-4 w-4" />
            <span>{killSwitch.engaged ? 'Emergency Kill Switch Engaged' : 'Active Risk Breaches Detected'}</span>
          </div>
          {killSwitch.engaged && killSwitch.reason && <p className="mt-1 text-red-200/90">{killSwitch.reason}</p>}
          {breaches.length > 0 && (
            <ul className="mt-2 list-disc space-y-1 pl-5">
              {breaches.map((b, i) => (
                <li key={`${b.rule}-${i}`}>
                  <span className="font-mono font-semibold text-red-300">[{b.severity}]</span> {b.message}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

      {/* KPI & Utilization Strip */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
          <div className="text-xs font-medium text-slate-400">Account Risk Capital</div>
          <div className="mt-1.5 font-mono text-xl font-bold text-slate-100 tabular-nums">
            ₹{limits.total_capital_inr.toLocaleString('en-IN')}
          </div>
          <div className="mt-1 font-mono text-[11px] text-slate-400 tabular-nums">
            Max Single Order ({limits.max_capital_per_trade_pct}%): ₹
            {effectiveMaxOrderValue.toLocaleString('en-IN', { maximumFractionDigits: 2 })}
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
          <div className="flex items-center justify-between text-xs font-medium text-slate-400">
            <span>Gross Exposure</span>
            <span className="font-mono text-slate-300 tabular-nums">{exposurePct.toFixed(1)}%</span>
          </div>
          <div className="mt-1.5 font-mono text-xl font-bold text-slate-100 tabular-nums">
            ₹{exposureUsed.toLocaleString('en-IN', { maximumFractionDigits: 0 })} / ₹
            {limits.max_gross_exposure_inr.toLocaleString('en-IN', { maximumFractionDigits: 0 })}
          </div>
          <div className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
            <div className="h-full bg-sky-500" style={{ width: `${exposurePct}%` }} />
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
          <div className="flex items-center justify-between text-xs font-medium text-slate-400">
            <span>Daily Loss Utilization</span>
            <span className="font-mono text-slate-300 tabular-nums">{lossPct.toFixed(1)}%</span>
          </div>
          <div className="mt-1.5 font-mono text-xl font-bold text-slate-100 tabular-nums">
            ₹{dailyLoss.toLocaleString('en-IN', { maximumFractionDigits: 0 })} / ₹
            {limits.max_daily_loss_inr.toLocaleString('en-IN', { maximumFractionDigits: 0 })}
          </div>
          <div className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
            <div
              className={`h-full ${lossPct > 75 ? 'bg-red-500' : 'bg-emerald-500'}`}
              style={{ width: `${lossPct}%` }}
            />
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
          <div className="text-xs font-medium text-slate-400">Kill Switch Status</div>
          <div
            className={`mt-1.5 flex items-center gap-2 font-mono text-lg font-bold ${
              killSwitch.engaged ? 'text-red-400' : 'text-emerald-400'
            }`}
          >
            {killSwitch.engaged ? <ShieldOff className="h-5 w-5" /> : <ShieldCheck className="h-5 w-5" />}
            <span>{killSwitch.engaged ? 'HALTED' : 'ARMED & READY'}</span>
          </div>
          <div className="mt-1 font-mono text-[11px] text-slate-400 tabular-nums">
            Open Positions: {telemetry.open_positions_count ?? 0} / {limits.max_open_positions} · Buffer{' '}
            {limits.min_margin_buffer_pct}%
          </div>
        </div>
      </div>

      {/* Main 2-Column Controls: Left Risk Policy Editor | Right Kill Switch + 6-Gate Preflight */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-12">
        {/* Editable Risk Policy Form */}
        <div className="overflow-hidden rounded-xl border border-slate-800 bg-[#111827] xl:col-span-7">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 px-5 py-3.5">
            <h3 className="text-sm font-semibold text-slate-100">Capital &amp; Exposure Risk Policy</h3>
            {limits.updated_at_ist && (
              <span className="font-mono text-[11px] text-slate-500 tabular-nums">
                Active policy saved: {limits.updated_at_ist}
              </span>
            )}
          </div>
          <div className="space-y-4 p-5">
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              {(
                [
                  {
                    key: 'total_capital_inr',
                    label: 'Allocated Capital (₹)',
                    min: 1,
                    step: 25000,
                    helper: 'Total capital envelope used for per-trade sizing caps.',
                  },
                  {
                    key: 'max_capital_per_trade_pct',
                    label: 'Max Capital Per Trade (%)',
                    min: 0.1,
                    max: 100,
                    step: 0.5,
                    helper: `Effective max single order: ₹${effectiveMaxOrderValue.toLocaleString('en-IN', { maximumFractionDigits: 2 })}`,
                  },
                  {
                    key: 'max_gross_exposure_inr',
                    label: 'Max Gross Portfolio Exposure (₹)',
                    min: 1,
                    step: 25000,
                    helper: 'Combined open positions + pending order notional cap.',
                  },
                  {
                    key: 'max_daily_loss_inr',
                    label: 'Max Daily Loss Stop (₹)',
                    min: 1,
                    step: 2500,
                    helper: 'Blocks new entries once daily loss reaches this cap.',
                  },
                  {
                    key: 'max_open_positions',
                    label: 'Max Open Positions',
                    min: 1,
                    step: 1,
                    integer: true,
                    helper: 'Maximum concurrent open positions across the account.',
                  },
                  {
                    key: 'min_margin_buffer_pct',
                    label: 'Min Broker Margin Buffer (%)',
                    min: 0,
                    max: 95,
                    step: 1,
                    helper: 'Reserve % of available broker margin kept unused.',
                  },
                ] as Array<{
                  key:
                    | 'total_capital_inr'
                    | 'max_capital_per_trade_pct'
                    | 'max_gross_exposure_inr'
                    | 'max_daily_loss_inr'
                    | 'max_open_positions'
                    | 'min_margin_buffer_pct';
                  label: string;
                  min: number;
                  max?: number;
                  step: number;
                  integer?: boolean;
                  helper: string;
                }>
              ).map((field) => (
                <div key={field.key}>
                  <label className="mb-1.5 block text-xs font-medium text-slate-300">{field.label}</label>
                  <input
                    type="number"
                    min={field.min}
                    max={field.max}
                    step={field.step}
                    value={limits[field.key]}
                    onChange={(e) => {
                      const raw = Number(e.target.value);
                      const nextVal = Number.isFinite(raw) ? (field.integer ? Math.trunc(raw) : raw) : 0;
                      setLimits((prev) => ({
                        ...prev,
                        [field.key]: Math.max(0, nextVal),
                      }));
                    }}
                    className="min-h-[40px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 font-mono text-sm text-slate-100 tabular-nums focus:border-sky-400 focus:outline-none"
                  />
                  <div className="mt-1 text-[11px] text-slate-500">{field.helper}</div>
                </div>
              ))}
            </div>

            <label className="flex cursor-pointer items-start gap-2.5 rounded-lg border border-slate-800 bg-[#0b1120] px-3.5 py-3 text-xs text-slate-200">
              <input
                type="checkbox"
                checked={limits.auto_engage_kill_switch}
                onChange={(e) =>
                  setLimits((prev) => ({
                    ...prev,
                    auto_engage_kill_switch: e.target.checked,
                  }))
                }
                className="mt-0.5 h-4 w-4 rounded border-slate-600 bg-[#111827] accent-sky-500"
              />
              <span>
                <span className="font-semibold text-slate-100">Auto-Engage Kill Switch on Daily Loss Breach</span>
                <span className="mt-0.5 block text-[11px] text-slate-400">
                  Automatically halts new entries and cancels open orders if broker MTM loss hits ₹
                  {limits.max_daily_loss_inr.toLocaleString('en-IN')}.
                </span>
              </span>
            </label>

            <label className="flex cursor-pointer items-start gap-2.5 rounded-lg border border-slate-800 bg-[#0b1120] px-3.5 py-3 text-xs text-slate-200">
              <input
                type="checkbox"
                checked={limits.flatten_on_kill_switch}
                onChange={(e) =>
                  setLimits((prev) => ({
                    ...prev,
                    flatten_on_kill_switch: e.target.checked,
                  }))
                }
                className="mt-0.5 h-4 w-4 rounded border-slate-600 bg-[#111827] accent-red-500"
              />
              <span>
                <span className="font-semibold text-slate-100">Flatten Open Positions When Kill Switch Engages</span>
                <span className="mt-0.5 block text-[11px] text-slate-400">
                  When enabled, engaging the Kill Switch cancels all working orders and immediately squares off open positions. When disabled, working orders are cancelled while remaining positions stay on active SL/TP protection.
                </span>
              </span>
            </label>

            {feedback && (
              <div
                className={`flex items-center gap-2 rounded-lg border px-3.5 py-2.5 text-xs ${
                  feedback.type === 'ok'
                    ? 'border-emerald-800/70 bg-emerald-950/40 text-emerald-200'
                    : 'border-red-900/70 bg-red-950/40 text-red-200'
                }`}
              >
                <CheckCircle2 className="h-4 w-4 shrink-0" />
                <span>{feedback.text}</span>
              </div>
            )}

            <div className="flex items-center justify-between pt-1">
              <span className="font-mono text-[11px] text-slate-500">
                {policyLoaded ? 'Synced with server policy' : loading ? 'Loading server policy...' : 'Policy not loaded'}
              </span>
              <button
                type="button"
                onClick={() => void handleSaveLimits()}
                disabled={saving || loading}
                className="inline-flex min-h-[40px] items-center gap-1.5 rounded-lg bg-sky-500 px-5 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
              >
                <Save className="h-4 w-4" />
                <span>{saving ? 'Saving Policy...' : 'Save Risk Limits'}</span>
              </button>
            </div>
          </div>
        </div>

        {/* Right Column: Emergency Kill Switch + 6-Gate Preflight Dry-Run */}
        <div className="space-y-4 xl:col-span-5">
          {/* Kill Switch Card */}
          <div className="rounded-xl border border-slate-800 bg-[#111827] p-5">
            <div className="flex items-center gap-2">
              <OctagonAlert className="h-4 w-4 text-red-400" />
              <h3 className="text-sm font-semibold text-slate-100">Emergency Kill Switch</h3>
            </div>
            <p className="mt-1.5 text-xs text-slate-400">
              Immediately halts all new quick orders, 1-click alert executions, and gated auto-execute strategies on the server.
            </p>
            <div className="mt-3 space-y-3">
              {killSwitch.engaged && (
                <div className="rounded-lg border border-red-900/70 bg-red-950/35 px-3 py-2 text-xs text-red-200">
                  <div className="font-mono text-[10px] uppercase tracking-wider text-red-300">
                    Active Server Halt Reason
                  </div>
                  <div className="mt-0.5 font-medium text-red-100">
                    {killSwitch.reason || 'Operator halt'}
                  </div>
                </div>
              )}
              <div>
                <label className="mb-1 block text-[11px] font-medium text-slate-400">
                  {killSwitch.engaged
                    ? 'Audit note for releasing kill switch'
                    : 'Reason to record when engaging kill switch'}
                </label>
                <input
                  type="text"
                  value={killReason}
                  onChange={(e) => setKillReason(e.target.value)}
                  placeholder={killSwitch.engaged ? 'Operator resumed trading after review' : 'Reason for halting trading'}
                  className="min-h-[38px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                />
              </div>
              <div className="flex gap-2">
                {killSwitch.engaged ? (
                  <button
                    type="button"
                    onClick={() => void handleToggleKillSwitch(false)}
                    disabled={killBusy}
                    className="min-h-[38px] flex-1 rounded-lg bg-emerald-500 px-4 text-xs font-semibold text-slate-950 hover:bg-emerald-400 disabled:opacity-50"
                  >
                    Release Kill Switch &amp; Resume
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={() => void handleToggleKillSwitch(true)}
                    disabled={killBusy}
                    className="min-h-[38px] flex-1 rounded-lg bg-red-600 px-4 text-xs font-semibold text-white hover:bg-red-500 disabled:opacity-50"
                  >
                    Engage Emergency Kill Switch
                  </button>
                )}
              </div>
            </div>
          </div>

          {/* 6-Gate Preflight Verifier */}
          <div className="rounded-xl border border-slate-800 bg-[#111827] p-5">
            <div className="flex items-center gap-2">
              <ShieldCheck className="h-4 w-4 text-sky-400" />
              <h3 className="text-sm font-semibold text-slate-100">6-Gate Order Preflight Verifier</h3>
            </div>
            <p className="mt-1 text-xs text-slate-400">
              Dry-run an order through the exact server-side safety gates before live execution.
            </p>
            <div className="mt-3 grid grid-cols-2 gap-2.5 text-xs">
              <input
                type="text"
                value={pfSymbol}
                onChange={(e) => setPfSymbol(e.target.value)}
                placeholder="Symbol"
                className="min-h-[36px] rounded-lg border border-slate-700 bg-[#0b1120] px-3 font-mono text-slate-100"
              />
              <select
                value={pfExchange}
                onChange={(e) => setPfExchange(e.target.value as 'NSE' | 'BSE' | 'NFO' | 'BFO' | 'MCX')}
                className="min-h-[36px] rounded-lg border border-slate-700 bg-[#0b1120] px-3 font-mono text-slate-100"
              >
                <option value="NSE">NSE (09:15–15:30)</option>
                <option value="BSE">BSE (09:15–15:30)</option>
                <option value="NFO">NFO (09:15–15:30)</option>
                <option value="BFO">BFO (09:15–15:30)</option>
                <option value="MCX">MCX (09:00–23:30)</option>
              </select>
              <select
                value={pfSide}
                onChange={(e) => setPfSide(e.target.value as 'BUY' | 'SELL' | 'SHORT' | 'COVER')}
                className="min-h-[36px] rounded-lg border border-slate-700 bg-[#0b1120] px-3 text-slate-100"
              >
                <option value="BUY">BUY</option>
                <option value="SELL">SELL</option>
                <option value="SHORT">SHORT</option>
                <option value="COVER">COVER</option>
              </select>
              <select
                value={pfProduct}
                onChange={(e) => setPfProduct(e.target.value as 'MIS' | 'CNC' | 'NRML')}
                className="min-h-[36px] rounded-lg border border-slate-700 bg-[#0b1120] px-3 font-mono text-slate-100"
              >
                <option value="MIS">MIS</option>
                <option value="CNC">CNC</option>
                <option value="NRML">NRML</option>
              </select>
              <input
                type="number"
                value={pfQty}
                onChange={(e) => setPfQty(e.target.value)}
                placeholder="Qty"
                className="min-h-[36px] rounded-lg border border-slate-700 bg-[#0b1120] px-3 font-mono text-slate-100"
              />
              <input
                type="number"
                value={pfPrice}
                onChange={(e) => setPfPrice(e.target.value)}
                placeholder="Est Price"
                className="min-h-[36px] rounded-lg border border-slate-700 bg-[#0b1120] px-3 font-mono text-slate-100"
              />
            </div>
            <button
              type="button"
              onClick={() => void handleRunPreflight()}
              disabled={pfBusy}
              className="mt-3 min-h-[36px] w-full rounded-lg border border-sky-700/70 bg-sky-950/30 text-xs font-semibold text-sky-300 hover:border-sky-400 disabled:opacity-50"
            >
              {pfBusy ? 'Running 6 Gates...' : 'Run Preflight Dry-Run'}
            </button>

            {pfResult && (
              <div className="mt-3 space-y-1.5 rounded-lg border border-slate-800 bg-[#0b1120] p-3 text-xs">
                <div className={`font-semibold ${pfResult.allowed ? 'text-emerald-400' : 'text-red-400'}`}>
                  {pfResult.summary}
                </div>
                {pfResult.checks && pfResult.checks.length > 0 && (
                  <div className="space-y-1 pt-1">
                    {pfResult.checks.map((c, i) => {
                      const ok = Boolean(c.passed ?? c.ok);
                      return (
                        <div key={i} className="flex items-center justify-between gap-2 font-mono text-[11px]">
                          <span className="text-slate-300">{c.gate || c.name || `Gate ${i + 1}`}</span>
                          <span className={ok ? 'text-emerald-400' : 'text-red-400'}>
                            {ok ? 'PASS' : 'BLOCK'} {c.detail || c.message ? `· ${c.detail || c.message}` : ''}
                          </span>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      </div>
      {/* Headless Risk Watchdog & Telegram Outbound Alerts */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-12">
        <div className="rounded-xl border border-slate-800 bg-[#111827] p-5 xl:col-span-5">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Activity className="h-4 w-4 text-sky-400" />
              <h3 className="text-sm font-semibold text-slate-100">Headless Risk Watchdog</h3>
            </div>
            <span
              className={`font-mono text-[11px] font-semibold ${
                watchdog?.running ? 'text-emerald-400' : 'text-slate-400'
              }`}
            >
              {watchdog?.running ? 'RUNNING' : 'STANDBY'}
            </span>
          </div>
          <p className="mt-1.5 text-xs text-slate-400">
            Continuously monitors broker MTM drawdown and pending exposure in the background, automatically engaging the Kill Switch and cancelling open orders on daily loss breach.
          </p>
          <div className="mt-3 grid grid-cols-2 gap-2.5 rounded-lg border border-slate-800 bg-[#0b1120] p-3 font-mono text-[11px]">
            <div>
              <div className="text-slate-500">Poll Interval</div>
              <div className="mt-0.5 text-slate-200">{watchdog?.interval_sec ?? 15}s</div>
            </div>
            <div>
              <div className="text-slate-500">Last State</div>
              <div className="mt-0.5 text-slate-200">{watchdog?.last_evaluation?.status || 'STANDBY'}</div>
            </div>
            <div className="col-span-2">
              <div className="text-slate-500">Last Evaluation (IST)</div>
              <div className="mt-0.5 text-slate-300">
                {watchdog?.last_evaluation?.evaluated_at_ist || watchdog?.last_check_ist || 'Awaiting first cycle'}
              </div>
            </div>
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-[#111827] p-5 xl:col-span-7">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Send className="h-4 w-4 text-sky-400" />
              <h3 className="text-sm font-semibold text-slate-100">Telegram Outbound Alerts</h3>
            </div>
            <span
              className={`font-mono text-[11px] font-semibold ${
                tg.configured ? 'text-emerald-400' : 'text-amber-300'
              }`}
            >
              {tg.configured
                ? `READY (${tg.chat_id_masked || 'Chat configured'})`
                : tg.bot_token_configured
                  ? 'BOT TOKEN READY · SET CHAT ID'
                  : 'SET TELEGRAM_BOT_TOKEN IN SERVER .ENV'}
            </span>
          </div>
          <p className="mt-1 text-xs text-slate-400">
            Outbound HTTPS notifications for MacBook Air M2 &amp; cloud hosting (zero inbound ports required). Bot token stays strictly in server <code>.env</code>.
          </p>

          <div className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label className="mb-1 block text-xs font-medium text-slate-300">
                Allowlisted Chat ID {tg.chat_id_masked ? `(Current: ${tg.chat_id_masked})` : ''}
              </label>
              <input
                type="text"
                value={tgChatIdInput}
                onChange={(e) => setTgChatIdInput(e.target.value)}
                placeholder="Enter Telegram numeric Chat ID to update"
                className="min-h-[36px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 font-mono text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
              />
            </div>
            <div className="flex flex-wrap items-center gap-3 pt-4 text-xs text-slate-300">
              {(
                [
                  ['enabled', 'Master Enable'],
                  ['notify_fills', 'Fills'],
                  ['notify_rejections', 'Rejections'],
                  ['notify_daily_loss_breach', 'Loss Breach'],
                  ['notify_kill_switch', 'Kill Switch'],
                  ['notify_scanner_alerts', 'Scanner Alerts'],
                ] as const
              ).map(([key, label]) => (
                <label key={key} className="inline-flex cursor-pointer items-center gap-1.5">
                  <input
                    type="checkbox"
                    checked={Boolean(tg[key])}
                    onChange={(e) => setTg((prev) => ({ ...prev, [key]: e.target.checked }))}
                    className="h-3.5 w-3.5 rounded border-slate-600 bg-[#0b1120] text-sky-500"
                  />
                  <span>{label}</span>
                </label>
              ))}
            </div>
          </div>

          {tgFeedback && (
            <div
              className={`mt-3 rounded-lg border px-3 py-2 text-xs ${
                tgFeedback.ok
                  ? 'border-emerald-800/70 bg-emerald-950/30 text-emerald-200'
                  : 'border-red-900/70 bg-red-950/30 text-red-200'
              }`}
            >
              {tgFeedback.text}
            </div>
          )}

          <div className="mt-3 flex flex-wrap justify-end gap-2">
            <button
              type="button"
              disabled={tgBusy}
              onClick={() => void handleSendTelegramTest()}
              className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-sky-700/70 bg-sky-950/30 px-3.5 text-xs font-semibold text-sky-300 hover:border-sky-400 disabled:opacity-50"
            >
              <Send className="h-3.5 w-3.5" />
              <span>Send Test Alert</span>
            </button>
            <button
              type="button"
              disabled={tgBusy}
              onClick={() => void handleSaveTelegram()}
              className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg bg-sky-500 px-4 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
            >
              <Save className="h-3.5 w-3.5" />
              <span>Save Telegram Preferences</span>
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
