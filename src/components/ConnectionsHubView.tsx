import { useCallback, useState } from 'react';
import {
  Activity,
  AlertCircle,
  Check,
  Server,
  ShieldAlert,
  ShieldCheck,
} from 'lucide-react';
import { apiFetch, type SecurityStatus } from '../utils/authClient';
import { ApiUsageSection, type OutboundApiUsageSnapshot } from './streak/ApiUsageCounter';
import { DataHubSection } from './DataHubSection';
import { BrokerReconnectModal } from './BrokerReconnectModal';
import {
  getLedColorClass,
  getStatusLabel,
  ROADMAP_PHASES,
  type AuditEvent,
  type LiveStatusPayload,
  type OverviewPayload,
  type PreflightPayload,
} from '../types/brokerHub';

function formatAuditDetail(ev: AuditEvent): string {
  const p = ev.payload ?? {};
  const et = String(ev.event_type || '').toUpperCase();

  if (
    et === 'OMS_ORDER_FILL_DELTA' ||
    et === 'OMS_LATE_FILL_DETECTED' ||
    et === 'OMS_CANCEL_RACE_FILL'
  ) {
    const side = String(p.side || '').trim().toUpperCase();
    const qtyNum = Number(p.delta_qty ?? p.filled_total ?? p.order_qty);
    const symbol = String(p.symbol || p.trading_symbol || '').trim();
    const priceNum = Number(p.fill_price);
    const filledTotal = Number(p.filled_total);
    const orderQty = Number(p.order_qty);
    const qtyText = Number.isFinite(qtyNum) && qtyNum > 0 ? String(qtyNum) : '';
    const priceText =
      Number.isFinite(priceNum) && priceNum > 0
        ? `₹${priceNum.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
        : '';
    const partialText =
      Number.isFinite(filledTotal) &&
      Number.isFinite(orderQty) &&
      orderQty > 0 &&
      filledTotal < orderQty
        ? ` (${filledTotal}/${orderQty})`
        : '';
    const head = [side, qtyText, symbol].filter(Boolean).join(' ');
    if (head && priceText) {
      return `${head} @ ${priceText}${partialText}`;
    }
    if (head) {
      return `${head}${partialText}`;
    }
  }

  if (et === 'PROTECTIVE_STOP_PLACED') {
    const symbol = String(p.symbol || '').trim();
    const qtyNum = Number(p.qty);
    const trig = Number(p.trigger_price);
    if (symbol && Number.isFinite(trig) && trig > 0) {
      const qtyPart = Number.isFinite(qtyNum) && qtyNum > 0 ? `${qtyNum} ` : '';
      return `SL ${qtyPart}${symbol} @ ₹${trig.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
    }
  }

  if (et === 'STRATEGY_DEPLOYED') {
    const name = String(p.name || p.strategy_id || '').trim();
    const syms = Array.isArray(p.symbols) ? p.symbols.map((s) => String(s)).join(', ') : '';
    const mode = String(p.exec_mode || '').trim();
    if (name) {
      return [name, syms ? `(${syms})` : '', mode ? `[${mode}]` : ''].filter(Boolean).join(' ');
    }
  }

  if (et === 'PRETRADE_RISK_BLOCKED') {
    const side = String(p.side || '').trim().toUpperCase();
    const symbol = String(p.symbol || '').trim();
    const reasons = Array.isArray(p.reasons) ? p.reasons : [];
    const firstReason = reasons.length > 0 ? String(reasons[0]) : '';
    const head = [side, symbol].filter(Boolean).join(' ');
    if (head || firstReason) {
      return [head, firstReason].filter(Boolean).join(' — ');
    }
  }

  if (et === 'PREFLIGHT_CHECK') {
    const broker = String(p.trading_broker || '').trim().toUpperCase();
    const passed = p.passed_count;
    const total = p.total_count;
    if (broker && passed !== undefined && total !== undefined) {
      return `${broker} (${String(passed)}/${String(total)} passed)`;
    }
  }

  const reason = p.reason ? String(p.reason) : '';
  const symbol = String(p.symbol || p.trading_symbol || '').trim();
  const side = String(p.side || '').trim().toUpperCase();
  if (reason && (side || symbol)) {
    return `${[side, symbol].filter(Boolean).join(' ')} — ${reason}`;
  }

  return String(
    p.reason || p.trading_broker || p.trading_symbol || p.symbol || '—'
  );
}

interface ConnectionsHubViewProps {
  overview: OverviewPayload | null;
  loading: boolean;
  loadError: string | null;
  tradingSelection: string;
  dataSelection: string;
  setTradingSelection: (v: string) => void;
  setDataSelection: (v: string) => void;
  liveStatus: LiveStatusPayload | null;
  setLiveStatus: React.Dispatch<React.SetStateAction<LiveStatusPayload | null>>;
  securityStatus: SecurityStatus | null;
  hasAuthSession: boolean;
  canQueryProtectedApi: boolean;
  apiUsage: {
    data: OutboundApiUsageSnapshot | null;
    loading: boolean;
    error: string;
    dayResetRemaining: number | null;
    refresh: (showSpinner?: boolean) => Promise<void>;
  };
  onRefreshOverview: (refresh?: boolean) => Promise<OverviewPayload | null>;
  onRefreshLiveStatus: () => Promise<void>;
  onOpenAuthModal: (reason?: string) => void;
  onNavigateTo: (path: string) => void;
  onUpdateOverview: React.Dispatch<React.SetStateAction<OverviewPayload | null>>;
}

export function ConnectionsHubView({
  overview,
  loading,
  loadError,
  tradingSelection,
  dataSelection,
  setTradingSelection,
  setDataSelection,
  liveStatus,
  setLiveStatus,
  securityStatus,
  hasAuthSession,
  canQueryProtectedApi,
  apiUsage,
  onRefreshOverview,
  onRefreshLiveStatus,
  onOpenAuthModal,
  onNavigateTo,
  onUpdateOverview,
}: ConnectionsHubViewProps) {
  const [savingRouting, setSavingRouting] = useState(false);
  const [routingFeedback, setRoutingFeedback] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);
  const [probingIds, setProbingIds] = useState<Record<string, boolean>>({});
  const [modalBrokerId, setModalBrokerId] = useState<string | null>(null);

  const [activeSymbol, setActiveSymbol] = useState('RELIANCE');
  const [feedActionLoading, setFeedActionLoading] = useState(false);
  const [feedFeedback, setFeedFeedback] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);
  const [preflight, setPreflight] = useState<PreflightPayload | null>(null);
  const [runningPreflight, setRunningPreflight] = useState(false);
  const [killReason, setKillReason] = useState('');
  const [killBusy, setKillBusy] = useState(false);
  const [verifyingAudit, setVerifyingAudit] = useState(false);

  const brokers = overview?.brokers ?? [];
  const hostEnv = overview?.host_environment;

  const handleSaveRouting = async () => {
    setSavingRouting(true);
    setRoutingFeedback(null);
    try {
      const res = await apiFetch('/api/selection', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          trading_broker: tradingSelection,
          data_connection: dataSelection,
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Could not save routing assignment.');
      onUpdateOverview((prev) => (prev ? { ...prev, selections: data.selections } : prev));
      setRoutingFeedback({
        type: 'ok',
        text: `Saved: Trading=${data.selections.trading_broker.toUpperCase()} · Data=${data.selections.data_connection.toUpperCase()}`,
      });
      void onRefreshLiveStatus();
    } catch (err) {
      setRoutingFeedback({
        type: 'err',
        text: err instanceof Error ? err.message : 'Save failed.',
      });
    } finally {
      setSavingRouting(false);
    }
  };

  const handleProbeBroker = async (brokerId: string) => {
    setProbingIds((prev) => ({ ...prev, [brokerId]: true }));
    try {
      const res = await apiFetch(`/api/brokers/${brokerId}/probe`, { method: 'POST' });
      const data = await res.json();
      if (data.broker) {
        onUpdateOverview((prev) =>
          prev
            ? {
                ...prev,
                brokers: prev.brokers.map((b) => (b.broker_id === brokerId ? data.broker : b)),
              }
            : prev
        );
      }
    } finally {
      setProbingIds((prev) => ({ ...prev, [brokerId]: false }));
    }
  };

  const handleDisconnectBroker = async (brokerId: string) => {
    setProbingIds((prev) => ({ ...prev, [brokerId]: true }));
    try {
      const res = await apiFetch(`/api/brokers/${brokerId}/disconnect`, { method: 'POST' });
      const data = await res.json();
      if (data.broker) {
        onUpdateOverview((prev) =>
          prev
            ? {
                ...prev,
                brokers: prev.brokers.map((b) => (b.broker_id === brokerId ? data.broker : b)),
              }
            : prev
        );
      }
    } finally {
      setProbingIds((prev) => ({ ...prev, [brokerId]: false }));
    }
  };

  const handlePollFeeds = async () => {
    setFeedActionLoading(true);
    setFeedFeedback(null);
    try {
      const res = await apiFetch('/api/live/feeds/poll', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Live quote poll failed.');
      setLiveStatus((prev) => ({
        ok: true,
        feeds: body,
        kill_switch: prev?.kill_switch ?? {
          armed: true,
          engaged: false,
          reason: '',
          engaged_at_ist: null,
          actor: 'system',
        },
        audit_verify: body.audit_verify ?? prev?.audit_verify,
        audit_events: body.audit_events ?? prev?.audit_events ?? [],
      }));
      setFeedFeedback({ type: body.ok ? 'ok' : 'err', text: body.message || 'Feed polled.' });
    } catch (err) {
      setFeedFeedback({ type: 'err', text: err instanceof Error ? err.message : 'Feed poll failed.' });
    } finally {
      setFeedActionLoading(false);
    }
  };

  const handleTriggerFailover = async () => {
    setFeedActionLoading(true);
    setFeedFeedback(null);
    try {
      const res = await apiFetch('/api/live/feeds/failover', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ reason: 'Operator hot-standby failover drill from dashboard' }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Failover trigger failed.');
      setLiveStatus((prev) => ({
        ok: true,
        feeds: body,
        kill_switch: prev?.kill_switch ?? {
          armed: true,
          engaged: false,
          reason: '',
          engaged_at_ist: null,
          actor: 'system',
        },
        audit_verify: body.audit_verify ?? prev?.audit_verify,
        audit_events: body.audit_events ?? prev?.audit_events ?? [],
      }));
      setFeedFeedback({ type: 'ok', text: body.message || 'Failover triggered.' });
    } catch (err) {
      setFeedFeedback({ type: 'err', text: err instanceof Error ? err.message : 'Failover failed.' });
    } finally {
      setFeedActionLoading(false);
    }
  };

  const handleRecoverPrimary = async () => {
    setFeedActionLoading(true);
    setFeedFeedback(null);
    try {
      const res = await apiFetch('/api/live/feeds/recover', { method: 'POST' });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Primary recovery failed.');
      setLiveStatus((prev) => ({
        ok: true,
        feeds: body,
        kill_switch: prev?.kill_switch ?? {
          armed: true,
          engaged: false,
          reason: '',
          engaged_at_ist: null,
          actor: 'system',
        },
        audit_verify: body.audit_verify ?? prev?.audit_verify,
        audit_events: body.audit_events ?? prev?.audit_events ?? [],
      }));
      setFeedFeedback({ type: body.ok ? 'ok' : 'err', text: body.message || 'Primary restore attempted.' });
    } catch (err) {
      setFeedFeedback({ type: 'err', text: err instanceof Error ? err.message : 'Recovery failed.' });
    } finally {
      setFeedActionLoading(false);
    }
  };

  const handleRunPreflight = useCallback(async () => {
    setRunningPreflight(true);
    try {
      const res = await apiFetch('/api/live/preflight', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbols: [activeSymbol.trim().toUpperCase() || 'RELIANCE', 'NIFTY'] }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Preflight check failed.');
      setPreflight(body as PreflightPayload);
      setLiveStatus((prev) =>
        prev
          ? {
              ...prev,
              kill_switch: body.kill_switch ?? prev.kill_switch,
              audit_verify: body.audit_verify ?? prev.audit_verify,
              audit_events: body.audit_events ?? prev.audit_events,
            }
          : prev
      );
    } catch (err) {
      setFeedFeedback({ type: 'err', text: err instanceof Error ? err.message : 'Preflight failed.' });
    } finally {
      setRunningPreflight(false);
    }
  }, [activeSymbol, setLiveStatus]);

  const handleToggleKillSwitch = async (engage: boolean) => {
    setKillBusy(true);
    try {
      const res = await apiFetch('/api/live/kill-switch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          engaged: engage,
          reason:
            killReason.trim() ||
            (engage
              ? 'Emergency stop engaged by operator via AlgoDesk console'
              : 'Operator cleared kill switch after inspection'),
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Kill switch update failed.');
      setLiveStatus(body as LiveStatusPayload);
      if (!engage) setKillReason('');
      await handleRunPreflight();
    } catch (err) {
      setFeedFeedback({ type: 'err', text: err instanceof Error ? err.message : 'Kill switch update failed.' });
    } finally {
      setKillBusy(false);
    }
  };

  const handleVerifyAuditChain = async () => {
    setVerifyingAudit(true);
    try {
      const res = await apiFetch('/api/audit/verify?limit=20');
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Audit verification failed.');
      setLiveStatus((prev) =>
        prev
          ? {
              ...prev,
              audit_verify: body.verification,
              audit_events: body.events ?? prev.audit_events,
            }
          : prev
      );
    } finally {
      setVerifyingAudit(false);
    }
  };

  return (
    <>
      {/* Page Heading */}
      <div className="space-y-2">
        <h1 className="text-[clamp(1.5rem,3vw,2rem)] font-bold tracking-tight text-slate-100 text-balance">
          Broker &amp; Data Connectivity
        </h1>
        <p className="max-w-[68ch] text-[15px] text-slate-400">
          Verify live broker sessions, recover disconnected OAuth links, manage canonical 1m/1d historical cache, and enforce emergency kill-switch controls.
        </p>
        {overview?.runtime && (
          <p className="pt-1 font-mono text-xs text-slate-500">
            Python {overview.runtime.python_version} · {overview.runtime.system} {overview.runtime.machine} ·{' '}
            {overview.runtime.ist_time} · Supervisor: {hostEnv?.supervisor || 'unsupervised'} · Instrument Master: Lazy
          </p>
        )}
      </div>

      {/* Host Environment / Always-On Supervised Server Advisory */}
      {hostEnv && (hostEnv.is_workstation || !hostEnv.is_supervised_server) && (
        <div className="flex flex-wrap items-start justify-between gap-4 rounded-xl border border-amber-800/70 bg-amber-950/30 px-5 py-4 text-xs text-amber-200">
          <div className="flex items-start gap-3">
            <Server className="mt-0.5 h-4 w-4 shrink-0 text-amber-400" />
            <div className="space-y-1">
              <div className="font-semibold text-amber-100">
                {hostEnv.is_workstation
                  ? `Local Workstation Detected (${hostEnv.system} ${hostEnv.machine}) — Live Auto-Trading Hosting Advisory`
                  : `Unsupervised Runtime Host (${hostEnv.system} ${hostEnv.machine}) — Process Supervision Advisory`}
              </div>
              <p className="leading-relaxed text-amber-200/90">{hostEnv.advisory}</p>
            </div>
          </div>
          <span className="shrink-0 font-mono text-[11px] font-semibold text-amber-300">
            Broker SL/SL-M Protection: ACTIVE
          </span>
        </div>
      )}

      {loadError && (
        <div className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-red-900/70 bg-red-950/40 px-5 py-4 text-sm text-red-200">
          <div className="flex items-center gap-2.5">
            <AlertCircle className="h-4 w-4 shrink-0 text-red-400" />
            <span>{loadError}</span>
          </div>
          <div className="flex items-center gap-2">
            {((securityStatus?.auth_enforced && !hasAuthSession) ||
              (!hasAuthSession && /auth|passcode|token|401/i.test(loadError))) && (
              <button
                type="button"
                onClick={() => onOpenAuthModal(loadError)}
                className="shrink-0 whitespace-nowrap rounded-lg bg-sky-400 px-3 py-1.5 text-xs font-semibold text-sky-950 hover:bg-sky-300"
              >
                Unlock Session
              </button>
            )}
            <button
              type="button"
              onClick={() => {
                if (
                  !hasAuthSession &&
                  (securityStatus?.auth_enforced || /auth|passcode|token|401/i.test(loadError))
                ) {
                  onOpenAuthModal(loadError);
                  return;
                }
                void onRefreshOverview(true);
              }}
              className="shrink-0 whitespace-nowrap rounded-lg border border-red-700/60 px-3 py-1.5 text-xs font-semibold text-red-100 hover:bg-red-900/40"
            >
              Retry
            </button>
          </div>
        </div>
      )}

      {/* Section 1: Active Connection Routing */}
      <section id="routing" className="space-y-4">
        <div>
          <h2 className="text-lg font-semibold tracking-tight text-slate-100">Active Connection Routing</h2>
          <p className="text-sm text-slate-400">
            Assign one verified broker for order execution and one provider for historical and live market data.
          </p>
        </div>

        <div className="rounded-xl border border-slate-800 bg-[#111827] p-6">
          <div className="grid grid-cols-1 items-end gap-5 md:grid-cols-[1fr_1fr_auto]">
            <div>
              <label htmlFor="trading-select" className="mb-1.5 block text-[13px] font-semibold text-slate-200">
                Trading Connection (Order Execution)
              </label>
              <select
                id="trading-select"
                value={tradingSelection}
                onChange={(e) => setTradingSelection(e.target.value)}
                disabled={loading}
                className="min-h-[42px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
              >
                {brokers
                  .filter((b) => b.capabilities.supports_trading)
                  .map((b) => (
                    <option key={b.broker_id} value={b.broker_id} disabled={b.stage === 'planned'}>
                      {b.stage === 'planned'
                        ? `${b.display_name} — Planned`
                        : `${b.display_name} (${getStatusLabel(b.state, false)})`}
                    </option>
                  ))}
              </select>
              <span className="mt-1.5 block text-xs text-slate-500">
                Only brokers with active execution support can be selected.
              </span>
            </div>

            <div>
              <label htmlFor="data-select" className="mb-1.5 block text-[13px] font-semibold text-slate-200">
                Data Connection (Market Feed &amp; OHLCV)
              </label>
              <select
                id="data-select"
                value={dataSelection}
                onChange={(e) => setDataSelection(e.target.value)}
                disabled={loading}
                className="min-h-[42px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
              >
                {brokers
                  .filter((b) => b.capabilities.supports_market_data)
                  .map((b) => (
                    <option key={b.broker_id} value={b.broker_id} disabled={b.stage === 'planned'}>
                      {b.stage === 'planned'
                        ? `${b.display_name} — Planned`
                        : `${b.display_name} (${getStatusLabel(b.state, false)})`}
                    </option>
                  ))}
              </select>
              <span className="mt-1.5 block text-xs text-slate-500">
                Supports registered broker feeds or historical market data fallback.
              </span>
            </div>

            <button
              type="button"
              onClick={() => void handleSaveRouting()}
              disabled={loading || savingRouting}
              className="inline-flex min-h-[42px] shrink-0 items-center justify-center whitespace-nowrap rounded-lg bg-sky-400 px-5 py-2 text-sm font-semibold text-sky-950 transition-colors hover:bg-sky-300 disabled:opacity-50"
            >
              {savingRouting ? 'Saving...' : 'Save Assignment'}
            </button>
          </div>

          {routingFeedback && (
            <div
              className={`mt-3.5 flex items-center gap-2 text-[13px] ${
                routingFeedback.type === 'ok' ? 'text-emerald-400' : 'text-red-400'
              }`}
              role="status"
              aria-live="polite"
            >
              {routingFeedback.type === 'ok' ? <Check className="h-4 w-4" /> : <AlertCircle className="h-4 w-4" />}
              <span>{routingFeedback.text}</span>
            </div>
          )}
        </div>
      </section>

      {/* Outbound Third-Party API Call Counter */}
      <ApiUsageSection
        data={apiUsage.data}
        loading={apiUsage.loading}
        error={apiUsage.error}
        dayResetRemaining={apiUsage.dayResetRemaining}
        onRefresh={() => void apiUsage.refresh(true)}
      />

      {/* Section 2: Broker & Provider Directory */}
      <section id="connections" className="space-y-4">
        <div>
          <h2 className="text-lg font-semibold tracking-tight text-slate-100">Broker &amp; Provider Directory</h2>
          <p className="text-sm text-slate-400">
            Live connection status probed directly against registered broker adapters. Disconnected sessions provide an immediate Reconnect action.
          </p>
        </div>

        <div className="overflow-hidden rounded-xl border border-slate-800 bg-[#111827]">
          {loading ? (
            <div className="divide-y divide-slate-800">
              {[0, 1, 2].map((idx) => (
                <div key={idx} className="grid grid-cols-1 gap-4 px-6 py-5 md:grid-cols-[1.4fr_1.1fr_1.1fr_auto]">
                  <div className="h-10 animate-pulse rounded bg-slate-800/70" />
                  <div className="h-10 animate-pulse rounded bg-slate-800/60" />
                  <div className="h-10 animate-pulse rounded bg-slate-800/50" />
                  <div className="h-10 w-28 animate-pulse rounded bg-slate-800/70" />
                </div>
              ))}
            </div>
          ) : (
            <div className="divide-y divide-slate-800">
              {brokers.map((b) => {
                const isProbing = Boolean(probingIds[b.broker_id]);
                const capLabels: string[] = [];
                if (b.capabilities.supports_trading) capLabels.push('Trading');
                if (b.capabilities.supports_market_data) capLabels.push('Market Data');
                if (b.capabilities.supports_websocket) capLabels.push('WebSocket');

                const assignments: string[] = [];
                if (overview?.selections.trading_broker === b.broker_id) assignments.push('Assigned: Trading');
                if (overview?.selections.data_connection === b.broker_id) assignments.push('Assigned: Data');

                return (
                  <div
                    key={b.broker_id}
                    className="grid grid-cols-1 items-center gap-5 px-6 py-5 md:grid-cols-[1.4fr_1.1fr_1.1fr_auto]"
                  >
                    <div>
                      <div className="text-base font-semibold text-slate-100">{b.display_name}</div>
                      <div className="mt-0.5 text-[13px] text-slate-400">
                        {capLabels.join(' · ')}
                        {assignments.length > 0 ? ` · ${assignments.join(' · ')}` : ''}
                      </div>
                      <div className="mt-1 text-[13px] text-slate-500">{b.message}</div>
                    </div>

                    <div className="space-y-1">
                      <div className="inline-flex items-center gap-2.5 text-sm font-semibold text-slate-100">
                        <span
                          className={`h-2.5 w-2.5 shrink-0 rounded-full ${getLedColorClass(b.state, isProbing)}`}
                          aria-hidden="true"
                        />
                        <span>{getStatusLabel(b.state, isProbing)}</span>
                      </div>
                      <div className="font-mono text-xs text-slate-400">
                        {b.account_name || 'Session Inactive'}
                        {b.client_id ? ` · ${b.client_id}` : ''}
                      </div>
                    </div>

                    <div className="space-y-0.5 font-mono text-xs text-slate-400">
                      <div>Probe: {b.latency_ms !== null ? `${b.latency_ms} ms` : '—'}</div>
                      <div>Reset: {b.token_expires_at_ist || 'N/A'}</div>
                      {b.broker_id === 'upstox' && (
                        <div
                          className={
                            overview?.credentials?.upstox?.has_analytics_token ? 'text-emerald-400' : 'text-slate-400'
                          }
                        >
                          Data Auth:{' '}
                          {overview?.credentials?.upstox?.has_analytics_token
                            ? '1-Yr Analytics Token'
                            : b.is_connected
                              ? 'Daily OAuth'
                              : 'None'}
                        </div>
                      )}
                      <div>Checked: {b.last_checked_at ? b.last_checked_at.slice(11, 19) : '—'} IST</div>
                    </div>

                    <div className="flex flex-wrap items-center justify-start gap-2.5 md:justify-end">
                      {b.stage === 'planned' ? (
                        <button
                          type="button"
                          disabled
                          className="min-h-[40px] shrink-0 whitespace-nowrap rounded-lg border border-slate-700 bg-slate-900 px-4 py-2 text-[13px] font-semibold text-slate-500 opacity-60"
                        >
                          Planned
                        </button>
                      ) : (
                        <>
                          <button
                            type="button"
                            onClick={() => void handleProbeBroker(b.broker_id)}
                            disabled={isProbing}
                            className="min-h-[40px] shrink-0 whitespace-nowrap rounded-lg border border-slate-700 bg-[#0b1120] px-4 py-2 text-[13px] font-semibold text-slate-200 transition-colors hover:border-slate-500 hover:bg-slate-800 disabled:opacity-50"
                          >
                            {isProbing ? 'Checking...' : 'Test'}
                          </button>

                          {b.capabilities.requires_oauth && (b.is_connected || !b.can_reconnect) && (
                            <button
                              type="button"
                              onClick={() => setModalBrokerId(b.broker_id)}
                              className="min-h-[40px] shrink-0 whitespace-nowrap rounded-lg border border-slate-700 bg-[#0b1120] px-4 py-2 text-[13px] font-semibold text-slate-200 transition-colors hover:border-slate-500 hover:bg-slate-800"
                            >
                              {b.broker_id === 'upstox' && b.auth_mode === 'analytics_token'
                                ? 'OAuth / Token'
                                : 'Configure'}
                            </button>
                          )}

                          {!b.is_connected && b.can_reconnect && (
                            <button
                              type="button"
                              onClick={() => setModalBrokerId(b.broker_id)}
                              className="min-h-[40px] shrink-0 whitespace-nowrap rounded-lg bg-sky-400 px-4 py-2 text-[13px] font-semibold text-sky-950 transition-colors hover:bg-sky-300"
                            >
                              Reconnect
                            </button>
                          )}

                          {b.is_connected && b.capabilities.requires_oauth && b.auth_mode !== 'analytics_token' && (
                            <button
                              type="button"
                              onClick={() => void handleDisconnectBroker(b.broker_id)}
                              disabled={isProbing}
                              className="min-h-[40px] shrink-0 whitespace-nowrap rounded-lg border border-red-800/70 bg-transparent px-4 py-2 text-[13px] font-semibold text-red-300 transition-colors hover:bg-red-950/50 disabled:opacity-50"
                            >
                              Disconnect
                            </button>
                          )}
                        </>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </section>

      {/* Section 3: Historical Data & Broker-Neutral SQLite Instrument Index */}
      <DataHubSection
        brokers={brokers}
        masterSyncBrokers={overview?.master_sync_brokers}
        dataSelection={dataSelection}
        canQueryProtectedApi={canQueryProtectedApi}
        onActiveSymbolChange={setActiveSymbol}
      />

      {/* Section 4: Hot-Standby Feed Failover, Preflight & SEBI Kill Switch */}
      <section id="live-controls" className="space-y-5">
        <div className="flex flex-wrap items-end justify-between gap-4">
          <div>
            <h2 className="text-lg font-semibold tracking-tight text-slate-100">
              Live Feed Failover, Preflight &amp; Kill Switch
            </h2>
            <p className="text-sm text-slate-400">
              Automatic primary-to-standby market data failover, pre-trade broker margin &amp; symbol gate checks, and SEBI SHA-256 hash-chained safety ledger.
            </p>
          </div>
          {liveStatus?.feeds && (
            <div className="font-mono text-xs tabular-nums text-slate-400">
              Primary: {liveStatus.feeds.primary_feed.toUpperCase()} · Active Feed:{' '}
              {liveStatus.feeds.active_feed.toUpperCase()} · Failovers: {liveStatus.feeds.failover_count}
            </div>
          )}
        </div>

        {/* Hot-Standby Feed Priority Table & Live Quotes */}
        <div className="space-y-5 rounded-xl border border-slate-800 bg-[#111827] p-6">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
              <Activity className="h-4 w-4 text-sky-400" />
              <span>Hot-Standby Market Data Failover Chain</span>
            </div>
            <div className="flex flex-wrap items-center gap-2.5">
              <button
                type="button"
                onClick={() => onNavigateTo('/terminal')}
                className="min-h-[38px] shrink-0 whitespace-nowrap rounded-lg border border-sky-500/60 bg-[#0b1120] px-4 py-2 text-xs font-semibold text-sky-400 transition-colors hover:bg-slate-800"
              >
                Open Live Terminal
              </button>
              <button
                type="button"
                onClick={() => void handlePollFeeds()}
                disabled={feedActionLoading}
                className="min-h-[38px] shrink-0 whitespace-nowrap rounded-lg bg-sky-400 px-4 py-2 text-xs font-semibold text-sky-950 transition-colors hover:bg-sky-300 disabled:opacity-50"
              >
                {feedActionLoading ? 'Polling...' : 'Poll Live Quotes'}
              </button>
              <button
                type="button"
                onClick={() => void handleTriggerFailover()}
                disabled={feedActionLoading}
                className="min-h-[38px] shrink-0 whitespace-nowrap rounded-lg border border-slate-700 bg-[#0b1120] px-4 py-2 text-xs font-semibold text-slate-200 transition-colors hover:border-amber-500/70 hover:bg-slate-800 disabled:opacity-50"
              >
                Simulate Failover
              </button>
              <button
                type="button"
                onClick={() => void handleRecoverPrimary()}
                disabled={feedActionLoading}
                className="min-h-[38px] shrink-0 whitespace-nowrap rounded-lg border border-slate-700 bg-[#0b1120] px-4 py-2 text-xs font-semibold text-slate-200 transition-colors hover:border-sky-400 hover:bg-slate-800 disabled:opacity-50"
              >
                Restore Primary
              </button>
            </div>
          </div>

          {feedFeedback && (
            <div
              className={`flex items-center gap-2 text-[13px] ${
                feedFeedback.type === 'ok' ? 'text-emerald-400' : 'text-red-400'
              }`}
              role="status"
              aria-live="polite"
            >
              {feedFeedback.type === 'ok' ? <Check className="h-4 w-4" /> : <AlertCircle className="h-4 w-4" />}
              <span>{feedFeedback.text}</span>
            </div>
          )}

          <div className="overflow-x-auto border-t border-slate-800 pt-3">
            <table className="w-full border-collapse text-left font-mono text-xs tabular-nums">
              <thead className="text-slate-400">
                <tr className="border-b border-slate-800">
                  <th className="py-2.5 pr-4 font-semibold">Provider</th>
                  <th className="py-2.5 pr-4 font-semibold">Role</th>
                  <th className="py-2.5 pr-4 font-semibold">Transport</th>
                  <th className="py-2.5 pr-4 font-semibold">State</th>
                  <th className="py-2.5 pr-4 text-right font-semibold">Ticks / Errs</th>
                  <th className="py-2.5 pr-4 text-right font-semibold">Latency</th>
                  <th className="py-2.5 text-right font-semibold">Last Tick (IST)</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/80 text-slate-200">
                {(liveStatus?.feeds?.slots ?? []).map((slot) => (
                  <tr key={slot.feed_id}>
                    <td className="py-2.5 pr-4 font-sans text-[13px] font-semibold text-slate-100">
                      {slot.display_name}
                    </td>
                    <td className="py-2.5 pr-4 text-slate-400">{slot.role}</td>
                    <td className="py-2.5 pr-4 text-slate-400">{slot.transport}</td>
                    <td
                      className={`py-2.5 pr-4 font-semibold ${
                        slot.status === 'CONNECTED'
                          ? 'text-emerald-400'
                          : slot.status === 'FAILOVER' || slot.status === 'DISCONNECTED'
                            ? 'text-amber-400'
                            : 'text-slate-400'
                      }`}
                    >
                      {slot.status}
                    </td>
                    <td className="py-2.5 pr-4 text-right">
                      {slot.ticks_received} / {slot.error_count}
                    </td>
                    <td className="py-2.5 pr-4 text-right text-slate-300">
                      {slot.latency_ms !== null ? `${slot.latency_ms} ms` : '—'}
                    </td>
                    <td className="py-2.5 text-right text-slate-400">
                      {slot.last_tick_ist ? slot.last_tick_ist.slice(11, 19) : '—'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {liveStatus?.feeds?.quotes && liveStatus.feeds.quotes.length > 0 && (
            <div className="grid grid-cols-2 gap-4 border-t border-slate-800 pt-4 font-mono text-xs tabular-nums sm:grid-cols-5">
              {liveStatus.feeds.quotes.map((q, idx) => (
                <div key={`${q.exchange || 'NSE'}-${q.symbol}-${idx}`} title={q.note || undefined}>
                  <div className="text-slate-400">
                    {q.symbol} · {q.source}
                  </div>
                  <div className="mt-0.5 text-sm font-semibold text-slate-100">
                    {q.ltp !== null && q.ltp !== undefined && Number.isFinite(Number(q.ltp))
                      ? `₹${Number(q.ltp).toFixed(2)}`
                      : '—'}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Preflight Gate & Emergency Kill Switch */}
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
          <div className="flex flex-col justify-between space-y-4 rounded-xl border border-slate-800 bg-[#111827] p-6">
            <div className="space-y-4">
              <div className="flex items-center justify-between gap-3">
                <div>
                  <h3 className="text-base font-semibold text-slate-100">Preflight Safety &amp; Margin Gate</h3>
                  <p className="text-xs text-slate-400">
                    {preflight
                      ? `${preflight.passed_count}/${preflight.total_count} passed · ${
                          preflight.overall_ready ? 'Ready for execution' : 'Execution blocked until ERROR checks pass'
                        }`
                      : 'Verify auth, live equity margin, SQLite symbol mapping, host environment, market hours, and kill switch.'}
                  </p>
                </div>
                <button
                  type="button"
                  onClick={() => void handleRunPreflight()}
                  disabled={runningPreflight}
                  className="min-h-[38px] shrink-0 whitespace-nowrap rounded-lg border border-slate-700 bg-[#0b1120] px-3.5 py-2 text-xs font-semibold text-slate-200 transition-colors hover:border-sky-400 hover:bg-slate-800 disabled:opacity-50"
                >
                  {runningPreflight ? 'Checking...' : 'Run Preflight Checks'}
                </button>
              </div>

              {preflight ? (
                <div className="divide-y divide-slate-800 border-t border-slate-800">
                  {preflight.checks.map((chk) => (
                    <div key={chk.id} className="flex items-start justify-between gap-4 py-2.5 text-xs">
                      <div>
                        <div className="font-semibold text-slate-200">{chk.name}</div>
                        <div className="mt-0.5 text-slate-400">{chk.message}</div>
                      </div>
                      <span
                        className={`shrink-0 font-mono font-semibold ${
                          chk.status === 'PASS'
                            ? 'text-emerald-400'
                            : chk.status === 'WARN'
                              ? 'text-amber-400'
                              : 'text-red-400'
                        }`}
                      >
                        {chk.status}
                      </span>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="border-t border-slate-800 pt-3 text-xs text-slate-500">
                  Click Run Preflight Checks to probe broker margin, host supervision, instrument mapping, and kill-switch state.
                </div>
              )}
            </div>
          </div>

          <div className="flex flex-col justify-between space-y-4 rounded-xl border border-slate-800 bg-[#111827] p-6">
            <div className="space-y-4">
              <div className="flex items-start justify-between gap-4">
                <div>
                  <h3 className="text-base font-semibold text-slate-100">Emergency Kill Switch</h3>
                  <p className="text-xs text-slate-400">
                    Persists immediately to disk, cancels active open orders on the trading broker, and blocks all new strategy signals.
                  </p>
                </div>
                <div
                  className={`inline-flex shrink-0 items-center gap-1.5 font-mono text-xs font-semibold ${
                    liveStatus?.kill_switch?.engaged ? 'text-red-400' : 'text-emerald-400'
                  }`}
                >
                  {liveStatus?.kill_switch?.engaged ? (
                    <>
                      <ShieldAlert className="h-4 w-4" />
                      <span>ENGAGED</span>
                    </>
                  ) : (
                    <>
                      <ShieldCheck className="h-4 w-4" />
                      <span>ARMED / CLEAR</span>
                    </>
                  )}
                </div>
              </div>

              {liveStatus?.kill_switch?.engaged && (
                <div className="border-y border-red-900/60 py-2.5 text-xs text-red-300">
                  Stopped at {liveStatus.kill_switch.engaged_at_ist || 'now'} ·{' '}
                  {liveStatus.kill_switch.reason || 'Operator halt'}
                </div>
              )}

              <div>
                <label htmlFor="kill-reason-input" className="mb-1.5 block text-xs font-semibold text-slate-300">
                  Operator Audit Reason
                </label>
                <input
                  id="kill-reason-input"
                  type="text"
                  value={killReason}
                  onChange={(e) => setKillReason(e.target.value)}
                  placeholder="Reason for emergency halt or reset (logged to SHA-256 chain)..."
                  className="min-h-[40px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                />
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-3 pt-2">
              {liveStatus?.kill_switch?.engaged ? (
                <button
                  type="button"
                  onClick={() => void handleToggleKillSwitch(false)}
                  disabled={killBusy}
                  className="min-h-[40px] shrink-0 whitespace-nowrap rounded-lg bg-emerald-500 px-4 py-2 text-xs font-semibold text-emerald-950 transition-colors hover:bg-emerald-400 disabled:opacity-50"
                >
                  {killBusy ? 'Resetting...' : 'Reset Kill Switch'}
                </button>
              ) : (
                <button
                  type="button"
                  onClick={() => void handleToggleKillSwitch(true)}
                  disabled={killBusy}
                  className="min-h-[40px] shrink-0 whitespace-nowrap rounded-lg bg-red-600 px-4 py-2 text-xs font-semibold text-white transition-colors hover:bg-red-500 disabled:opacity-50"
                >
                  {killBusy ? 'Engaging...' : 'Engage Emergency Kill Switch'}
                </button>
              )}
            </div>
          </div>
        </div>

        {/* SEBI Hash-Chained Audit Ledger */}
        <div className="space-y-4 rounded-xl border border-slate-800 bg-[#111827] p-6">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <h3 className="text-base font-semibold text-slate-100">SEBI Hash-Chained Audit Trail</h3>
              <p className="font-mono text-xs tabular-nums text-slate-400">
                {liveStatus?.audit_verify
                  ? `${liveStatus.audit_verify.valid ? 'VERIFIED' : 'TAMPER ALERT'} · ${liveStatus.audit_verify.total_events} events · Head: ${liveStatus.audit_verify.head_hash.slice(0, 14)}…`
                  : 'Append-only SHA-256 ledger'}
              </p>
            </div>
            <button
              type="button"
              onClick={() => void handleVerifyAuditChain()}
              disabled={verifyingAudit}
              className="min-h-[36px] shrink-0 whitespace-nowrap rounded-lg border border-slate-700 bg-[#0b1120] px-3.5 py-1.5 text-xs font-semibold text-slate-200 transition-colors hover:border-sky-400 hover:bg-slate-800 disabled:opacity-50"
            >
              {verifyingAudit ? 'Verifying...' : 'Verify SHA-256 Chain'}
            </button>
          </div>

          {!liveStatus?.audit_events || liveStatus.audit_events.length === 0 ? (
            <div className="border-t border-slate-800 pt-3 text-xs text-slate-500">
              No audit events recorded yet. Trigger a preflight check, feed failover, or kill-switch test to append a SHA-256 linked record.
            </div>
          ) : (
            <div className="max-h-[260px] overflow-auto border-t border-slate-800">
              <table className="w-full border-collapse text-left font-mono text-xs tabular-nums">
                <thead className="sticky top-0 bg-[#111827] text-slate-400">
                  <tr className="border-b border-slate-800">
                    <th className="py-2 pr-4 font-semibold">Timestamp (IST)</th>
                    <th className="py-2 pr-4 font-semibold">Event</th>
                    <th className="py-2 pr-4 font-semibold">Actor</th>
                    <th className="py-2 pr-4 font-semibold">Detail</th>
                    <th className="py-2 text-right font-semibold">SHA-256 Chain Hash</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/80 text-slate-300">
                  {liveStatus.audit_events.map((ev) => (
                    <tr key={ev.id}>
                      <td className="py-2 pr-4 whitespace-nowrap text-slate-400">{ev.ts_ist.slice(0, 19)}</td>
                      <td className="py-2 pr-4 font-semibold text-slate-100">{ev.event_type}</td>
                      <td className="py-2 pr-4 text-slate-400">{ev.actor}</td>
                      <td className="py-2 pr-4 font-sans text-slate-300">
                        {formatAuditDetail(ev)}
                      </td>
                      <td className="py-2 text-right text-sky-400">{ev.chain_hash.slice(0, 16)}…</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </section>

      {/* Section 6: Modular Expansion Roadmap */}
      <section id="roadmap" className="space-y-4">
        <div>
          <h2 className="text-lg font-semibold tracking-tight text-slate-100">Modular Expansion Roadmap</h2>
          <p className="text-sm text-slate-400">
            Every broker adapter satisfies a unified plugin contract via BrokerRegistry, keeping routing, data, and execution vendor-neutral.
          </p>
        </div>

        <div className="divide-y divide-slate-800 border-t border-slate-800">
          {ROADMAP_PHASES.map((item) => (
            <div key={item.phase} className="grid grid-cols-1 gap-3 py-4 md:grid-cols-[110px_1fr] md:gap-5">
              <div className="font-mono text-[13px] font-semibold text-sky-400">{item.phase}</div>
              <div>
                <div className="font-semibold text-slate-100">{item.title}</div>
                <div className="mt-1 text-sm text-slate-400">{item.detail}</div>
              </div>
            </div>
          ))}
        </div>
      </section>

      <BrokerReconnectModal
        brokerId={modalBrokerId}
        overview={overview}
        onClose={() => setModalBrokerId(null)}
        onRefreshOverview={onRefreshOverview}
      />
    </>
  );
}
