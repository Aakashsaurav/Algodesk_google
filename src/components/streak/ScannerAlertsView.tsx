import { useCallback, useEffect, useMemo, useState } from 'react';
import { apiFetch } from '../../utils/authClient';
import {
  BarChart2,
  Bell,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Search,
  Trash2,
  X,
} from 'lucide-react';
import type { QuickOrderTarget } from './QuickOrderModal';
import { formatIstTimestamp } from './ScannerResultsTable';
import type {
  ScannerAlertEvent,
  ScannerAlertSubscription,
  ScannerDraftPreset,
  StreakMetaPayload,
} from './types';

interface ScannerAlertsViewProps {
  meta?: StreakMetaPayload;
  onOpenCreateScanner: (draft?: ScannerDraftPreset) => void;
  onQuickOrder: (target: QuickOrderTarget) => void;
  onOpenChart: (symbol: string) => void;
}

const ALERT_TF_OPTIONS = [
  { value: '1minute', label: '1 Min' },
  { value: '3minute', label: '3 Min' },
  { value: '5minute', label: '5 Min' },
  { value: '15minute', label: '15 Min' },
  { value: '30minute', label: '30 Min' },
  { value: '60minute', label: '1 Hour' },
  { value: '1day', label: '1 Day' },
];

export function ScannerAlertsView({
  meta,
  onOpenCreateScanner,
  onQuickOrder,
  onOpenChart,
}: ScannerAlertsViewProps) {
  const [subscriptions, setSubscriptions] = useState<ScannerAlertSubscription[]>([]);
  const [history, setHistory] = useState<ScannerAlertEvent[]>([]);
  const [selectedId, setSelectedId] = useState<string>('');
  const [search, setSearch] = useState('');
  const [statusFilter, setStatusFilter] = useState<'ALL' | 'ACTIVE' | 'PAUSED'>('ALL');
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [skippedNotice, setSkippedNotice] = useState<{ subId: string; reason: string; marketClosed?: boolean } | null>(null);

  // New Alert creator modal state
  const [createOpen, setCreateOpen] = useState(false);
  const [newScannerKey, setNewScannerKey] = useState('');
  const [newTargetKey, setNewTargetKey] = useState('universe:DEFAULT_WATCHLIST');
  const [newCustomSymbols, setNewCustomSymbols] = useState('');
  const [newTimeframe, setNewTimeframe] = useState('5minute');
  const [newFreqSec, setNewFreqSec] = useState(300);
  const [createBusy, setCreateBusy] = useState(false);
  const [createMsg, setCreateMsg] = useState('');

  const availableScanners = useMemo(() => {
    const list: Array<{
      key: string;
      name: string;
      description: string;
      mode: 'basic' | 'advance' | 'python';
      screen_id: string;
      timeframe: string;
      rule_def: Record<string, unknown> | null;
      params: Record<string, unknown>;
    }> = [];
    for (const s of meta?.screens || []) {
      const defaults: Record<string, unknown> = {};
      for (const p of s.params || []) defaults[p.name] = p.default;
      list.push({
        key: `python:${s.id}`,
        name: s.name,
        description: s.description || 'Python (.py) screen',
        mode: 'python',
        screen_id: s.id,
        timeframe: s.default_timeframes?.[0] || '5minute',
        rule_def: null,
        params: defaults,
      });
    }
    for (const r of (meta?.visual_rules || []).filter((x) => x.kind === 'screen')) {
      const rid = r.id || r.name;
      list.push({
        key: `visual:${rid}`,
        name: r.name,
        description: r.description || 'Visual scanner',
        mode: r.builder_mode === 'advance' ? 'advance' : 'basic',
        screen_id: `visual:${rid}`,
        timeframe: r.timeframe || '1day',
        rule_def: r as unknown as Record<string, unknown>,
        params: {},
      });
    }
    return list;
  }, [meta?.screens, meta?.visual_rules]);

  const loadAlerts = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    setError('');
    try {
      const res = await apiFetch('/api/streak/scanners/alerts');
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Could not load scanner alerts.');
      setSubscriptions(Array.isArray(body.subscriptions) ? body.subscriptions : []);
      const evList = Array.isArray(body.history)
        ? body.history
        : Array.isArray(body.events)
          ? body.events
          : [];
      setHistory(evList);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Load failed.');
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadAlerts(false);
  }, [loadAlerts]);

  // Auto-refresh alerts desk (3s while an active alert is completing its initial scan, 10s otherwise)
  useEffect(() => {
    const hasPendingInit = subscriptions.some((s) => s.status === 'ACTIVE' && !s.last_checked_ist);
    const intervalMs = hasPendingInit ? 3000 : 10000;
    const timer = window.setInterval(() => {
      void loadAlerts(true);
    }, intervalMs);
    return () => window.clearInterval(timer);
  }, [subscriptions, loadAlerts]);

  const filteredSubs = useMemo(() => {
    const q = search.trim().toLowerCase();
    return subscriptions.filter((sub) => {
      if (statusFilter !== 'ALL' && sub.status !== statusFilter) return false;
      if (
        q &&
        !sub.name.toLowerCase().includes(q) &&
        !sub.universe.toLowerCase().includes(q) &&
        !(sub.symbols || []).some((sym) => sym.toLowerCase().includes(q))
      ) {
        return false;
      }
      return true;
    });
  }, [subscriptions, search, statusFilter]);

  const selectedSub = useMemo(() => {
    return subscriptions.find((s) => s.id === selectedId) || filteredSubs[0] || null;
  }, [subscriptions, filteredSubs, selectedId]);

  const visibleHistory = useMemo(() => {
    if (!selectedSub) return history;
    return history.filter((h) => h.subscription_id === selectedSub.id);
  }, [history, selectedSub]);

  const runAction = async (
    subId: string,
    action: 'pause' | 'resume' | 'scan_now' | 'clear_history',
    forceOffHours = false,
  ) => {
    setBusyId(subId);
    setError('');
    setSkippedNotice(null);
    try {
      const res = await apiFetch(`/api/streak/scanners/alerts/${encodeURIComponent(subId)}/action`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action, force_off_hours: forceOffHours }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Action failed.');
      if (body.skipped && body.skipped_reason) {
        setSkippedNotice({
          subId,
          reason: String(body.skipped_reason),
          marketClosed: Boolean(body.market_closed),
        });
      }
      await loadAlerts(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Action failed.');
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = async (subId: string) => {
    setBusyId(subId);
    try {
      await apiFetch(`/api/streak/scanners/alerts/${encodeURIComponent(subId)}`, { method: 'DELETE' });
      if (selectedId === subId) setSelectedId('');
      await loadAlerts(true);
    } finally {
      setBusyId(null);
    }
  };

  const openCreateModal = () => {
    const first = availableScanners[0];
    if (first) {
      setNewScannerKey(first.key);
      setNewTimeframe(first.timeframe || '5minute');
    }
    setCreateMsg('');
    setCreateOpen(true);
  };

  const handleCreateAlert = async () => {
    const sc = availableScanners.find((x) => x.key === newScannerKey) || availableScanners[0];
    if (!sc) {
      setCreateMsg('No scanners available.');
      return;
    }
    setCreateBusy(true);
    setCreateMsg('');
    try {
      let universe = 'DEFAULT_WATCHLIST';
      let basketId: string | null = null;
      let symbols: string[] = [];
      if (newTargetKey === 'custom') {
        symbols = newCustomSymbols
          .split(/[\s,]+/)
          .map((s) => s.trim().toUpperCase())
          .filter(Boolean);
        if (symbols.length === 0) {
          throw new Error('Enter at least one stock symbol (e.g. RELIANCE, TCS, INFY).');
        }
        universe = 'CUSTOM';
      } else if (newTargetKey.startsWith('basket:')) {
        basketId = newTargetKey.slice(7);
        universe = 'CUSTOM';
      } else {
        universe = newTargetKey.replace(/^universe:/, '') || 'DEFAULT_WATCHLIST';
      }

      const res = await apiFetch('/api/streak/scanners/alerts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: sc.name,
          description: sc.description,
          mode: sc.mode,
          screen_id: sc.screen_id,
          rule_def: sc.rule_def ? { ...sc.rule_def, timeframe: newTimeframe } : null,
          params: sc.params,
          universe,
          basket_id: basketId,
          symbols,
          exchange: 'NSE',
          timeframe: newTimeframe,
          chart_type: 'candlestick',
          frequency_sec: newFreqSec,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Could not create scanner alert.');
      if (body.subscription?.id) setSelectedId(String(body.subscription.id));
      setCreateOpen(false);
      await loadAlerts(true);
    } catch (err) {
      setCreateMsg(err instanceof Error ? err.message : 'Failed to create alert.');
    } finally {
      setCreateBusy(false);
    }
  };

  const formatTargetLabel = (sub: ScannerAlertSubscription) => {
    if (sub.symbols && sub.symbols.length > 0) {
      return sub.symbols.length <= 3
        ? sub.symbols.join(', ')
        : `${sub.symbols.slice(0, 2).join(', ')} +${sub.symbols.length - 2}`;
    }
    if (sub.basket_id) {
      const b = (meta?.baskets || []).find((x) => x.id === sub.basket_id);
      return b ? `Basket: ${b.name}` : `Basket`;
    }
    return sub.universe;
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-xl font-bold tracking-tight text-slate-100">Scanner Alerts</h2>
          <p className="mt-0.5 text-xs text-slate-400">
            Scheduled completed-bar alerts across your selected stock universe, basket, or custom watchlist.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => void loadAlerts(false)}
            className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-slate-700 bg-[#111827] px-3 text-xs font-semibold text-slate-200 hover:border-sky-400"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            <span>Refresh</span>
          </button>
          {availableScanners.length > 0 && (
            <button
              type="button"
              onClick={openCreateModal}
              className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg bg-sky-500 px-4 text-xs font-semibold text-slate-950 hover:bg-sky-400"
            >
              <Bell className="h-3.5 w-3.5" />
              <span>New Alert</span>
            </button>
          )}
          <button
            type="button"
            onClick={() => onOpenCreateScanner({ mode: 'basic', name: 'Untitled Scanner' })}
            className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-sky-700/70 bg-sky-950/30 px-3.5 text-xs font-semibold text-sky-300 hover:border-sky-400"
          >
            <Plus className="h-4 w-4" />
            <span>Create Scanner</span>
          </button>
        </div>
      </div>

      {error && (
        <div className="rounded-lg border border-red-900/70 bg-red-950/40 px-4 py-2.5 text-xs text-red-200">
          {error}
        </div>
      )}

      {skippedNotice && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-800/70 bg-amber-950/35 px-4 py-2.5 text-xs text-amber-200">
          <span>{skippedNotice.reason}</span>
          {skippedNotice.marketClosed && (
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => void runAction(skippedNotice.subId, 'scan_now', true)}
                disabled={busyId === skippedNotice.subId}
                className="rounded border border-amber-500/70 bg-amber-900/50 px-2.5 py-1 text-[11px] font-semibold text-amber-100 hover:bg-amber-800/70 disabled:opacity-50"
              >
                Run Historical Check Anyway
              </button>
              <button
                type="button"
                onClick={() => setSkippedNotice(null)}
                className="text-amber-300/80 hover:text-amber-100"
                aria-label="Dismiss notice"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          )}
        </div>
      )}

      {/* Streak Split-Pane */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
        {/* Left List Pane (4 cols) */}
        <div className="flex flex-col overflow-hidden rounded-xl border border-slate-800 bg-[#111827] lg:col-span-4">
          <div className="space-y-2.5 border-b border-slate-800 p-3.5">
            <div className="flex items-center gap-2">
              <div className="relative flex-1">
                <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-500" />
                <input
                  type="text"
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  placeholder="Search for Scanners"
                  className="min-h-[36px] w-full rounded-lg border border-slate-700 bg-[#0b1120] pl-8 pr-2.5 text-xs text-slate-100 placeholder-slate-500 focus:border-sky-400 focus:outline-none"
                />
              </div>
              <select
                value={statusFilter}
                onChange={(e) => setStatusFilter(e.target.value as 'ALL' | 'ACTIVE' | 'PAUSED')}
                aria-label="Filter alert status"
                className="min-h-[36px] rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 text-xs text-slate-200"
              >
                <option value="ALL">All</option>
                <option value="ACTIVE">Active</option>
                <option value="PAUSED">Paused</option>
              </select>
            </div>
          </div>

          <div className="min-h-[420px] flex-1 divide-y divide-slate-800/70 overflow-y-auto">
            {filteredSubs.length === 0 ? (
              <div className="flex h-80 flex-col items-center justify-center px-6 text-center">
                <div className="mb-3 flex h-12 w-12 items-center justify-center rounded-xl border border-slate-800 bg-[#0b1120] text-slate-500">
                  <Bell className="h-5 w-5" />
                </div>
                <p className="text-sm font-semibold text-slate-200">No Scanner Live!</p>
                <p className="mt-1 text-xs text-slate-400">
                  Subscribe to alerts with a chosen stock universe or custom symbols to track live entries.
                </p>
                <button
                  type="button"
                  onClick={availableScanners.length > 0 ? openCreateModal : () => onOpenCreateScanner({ mode: 'basic', name: 'Untitled Scanner' })}
                  className="mt-4 rounded-lg bg-sky-500 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-sky-400"
                >
                  {availableScanners.length > 0 ? 'Set New Scanner Alert' : 'Create Scanner'}
                </button>
              </div>
            ) : (
              filteredSubs.map((sub) => {
                const isSel = selectedSub?.id === sub.id;
                return (
                  <div
                    key={sub.id}
                    onClick={() => setSelectedId(sub.id)}
                    role="button"
                    tabIndex={0}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') setSelectedId(sub.id);
                    }}
                    className={`cursor-pointer px-4 py-3.5 transition-colors ${
                      isSel ? 'bg-sky-950/40' : 'hover:bg-slate-800/40'
                    }`}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <div className="truncate text-sm font-semibold text-slate-100">{sub.name}</div>
                        <div className="mt-0.5 font-mono text-[11px] text-slate-400">
                          {formatTargetLabel(sub)} · {sub.timeframe} · every {Math.round(sub.frequency_sec / 60)}m
                        </div>
                      </div>
                      <span
                        className={`shrink-0 font-mono text-[11px] font-semibold ${
                          sub.status === 'ACTIVE' ? 'text-emerald-400' : 'text-amber-400'
                        }`}
                      >
                        {sub.status}
                      </span>
                    </div>

                    {sub.last_error && (
                      <div className="mt-1.5 truncate font-mono text-[10px] text-amber-300">
                        Last check warning: {sub.last_error}
                      </div>
                    )}

                    <div className="mt-2.5 flex items-center justify-between text-[11px] text-slate-400">
                      <span className="font-mono">
                        Matched: <strong className="text-slate-200">{sub.last_matched_count}</strong> · Alerts:{' '}
                        <strong className="text-sky-300">{sub.alerts_triggered}</strong>
                        {!sub.last_checked_ist && sub.status === 'ACTIVE' ? (
                          <span className="ml-1.5 text-amber-300">· Scanning...</span>
                        ) : null}
                      </span>
                      <div className="flex items-center gap-1" onClick={(e) => e.stopPropagation()}>
                        <button
                          type="button"
                          onClick={() => void runAction(sub.id, 'scan_now')}
                          disabled={busyId === sub.id}
                          title="Check now"
                          className="rounded border border-slate-700 p-1 text-sky-300 hover:border-sky-400"
                        >
                          <RefreshCw className={`h-3 w-3 ${busyId === sub.id ? 'animate-spin' : ''}`} />
                        </button>
                        <button
                          type="button"
                          onClick={() => void runAction(sub.id, sub.status === 'ACTIVE' ? 'pause' : 'resume')}
                          disabled={busyId === sub.id}
                          title={sub.status === 'ACTIVE' ? 'Pause alert' : 'Resume alert'}
                          className="rounded border border-slate-700 p-1 text-slate-300 hover:border-amber-400"
                        >
                          {sub.status === 'ACTIVE' ? <Pause className="h-3 w-3" /> : <Play className="h-3 w-3" />}
                        </button>
                        <button
                          type="button"
                          onClick={() => void handleDelete(sub.id)}
                          disabled={busyId === sub.id}
                          title="Delete alert"
                          className="rounded border border-slate-700 p-1 text-slate-400 hover:border-red-700 hover:text-red-400"
                        >
                          <Trash2 className="h-3 w-3" />
                        </button>
                      </div>
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>

        {/* Right Alert History Pane (8 cols) */}
        <div className="flex flex-col overflow-hidden rounded-xl border border-slate-800 bg-[#111827] lg:col-span-8">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 px-5 py-3.5">
            <div>
              <h3 className="text-sm font-semibold text-slate-100">
                {selectedSub ? `Alert History — ${selectedSub.name}` : 'Alert History'}
              </h3>
              <div className="mt-0.5 flex flex-wrap items-center gap-x-3 gap-y-0.5 font-mono text-[11px] text-slate-400">
                {selectedSub?.evaluated_bar_ts_ist && (
                  <span className="text-sky-300">
                    Latest Bar: {formatIstTimestamp(selectedSub.evaluated_bar_ts_ist, false)}
                  </span>
                )}
                {selectedSub?.last_checked_ist ? (
                  <span className="text-slate-500">
                    Checked: {formatIstTimestamp(selectedSub.last_checked_ist, true)}
                  </span>
                ) : selectedSub && selectedSub.status === 'ACTIVE' ? (
                  <span className="text-amber-300">Initial scan in progress...</span>
                ) : null}
              </div>
            </div>
            {selectedSub && (
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => void runAction(selectedSub.id, 'scan_now')}
                  disabled={busyId === selectedSub.id}
                  className="inline-flex min-h-[32px] items-center gap-1.5 rounded-lg bg-sky-500 px-3 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${busyId === selectedSub.id ? 'animate-spin' : ''}`} />
                  <span>Check Now</span>
                </button>
                <button
                  type="button"
                  onClick={() => void runAction(selectedSub.id, 'clear_history')}
                  className="min-h-[32px] rounded-lg border border-slate-700 px-3 text-xs font-medium text-slate-300 hover:border-slate-500"
                >
                  Clear Log
                </button>
              </div>
            )}
          </div>

          {selectedSub?.last_error && (
            <div className="border-b border-amber-900/60 bg-amber-950/30 px-5 py-2 text-xs text-amber-200">
              Last scan error: {selectedSub.last_error}
            </div>
          )}

          {selectedSub && selectedSub.last_matched_symbols && selectedSub.last_matched_symbols.length > 0 && (
            <div className="flex flex-wrap items-center gap-2 border-b border-slate-800/80 bg-[#0b1120]/70 px-5 py-2 text-xs">
              <span className="font-mono text-[11px] font-semibold text-slate-400">
                Currently Matching ({selectedSub.last_matched_symbols.length}):
              </span>
              {selectedSub.last_matched_symbols.slice(0, 15).map((sym) => (
                <button
                  key={sym}
                  type="button"
                  onClick={() => onOpenChart(sym)}
                  className="rounded border border-emerald-800/70 bg-emerald-950/40 px-2 py-0.5 font-mono text-[11px] font-semibold text-emerald-300 hover:border-emerald-400"
                >
                  {sym}
                </button>
              ))}
              {selectedSub.last_matched_symbols.length > 15 && (
                <span className="font-mono text-[11px] text-slate-500">
                  +{selectedSub.last_matched_symbols.length - 15} more
                </span>
              )}
            </div>
          )}

          <div className="min-h-[420px] flex-1 overflow-auto">
            {visibleHistory.length === 0 ? (
              <div className="flex h-80 flex-col items-center justify-center px-6 text-center">
                <p className="text-sm font-semibold text-slate-300">No Alert Events Yet</p>
                <p className="mt-1 max-w-sm text-xs text-slate-500">
                  {selectedSub?.last_checked_ist
                    ? 'No stocks matched on the latest completed bar. Alerts automatically trigger when symbols enter or exit.'
                    : 'Waiting for the initial completed-bar check to finish. You can also click Check Now.'}
                </p>
              </div>
            ) : (
              <table className="w-full border-collapse text-left">
                <thead className="sticky top-0 border-b border-slate-800 bg-[#0b1120] text-[11px] font-semibold uppercase tracking-wide text-slate-400">
                  <tr>
                    <th className="px-4 py-2.5">Alert / Bar Time (IST)</th>
                    <th className="px-3 py-2.5">Symbol</th>
                    <th className="px-3 py-2.5">Event</th>
                    <th className="px-3 py-2.5 text-right">LTP</th>
                    <th className="px-3 py-2.5 text-right">Change %</th>
                    <th className="px-4 py-2.5 text-right">Buy / Sell</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/70 text-xs">
                  {visibleHistory.map((ev) => {
                    const isEntered = ev.transition === 'ENTERED';
                    const isUp = ev.change_pct >= 0;
                    return (
                      <tr key={ev.id} className="hover:bg-slate-800/40">
                        <td className="px-4 py-2.5 font-mono text-[11px] text-slate-300">
                          <div>{formatIstTimestamp(ev.ts_ist, true)}</div>
                          {ev.bar_ts_ist && (
                            <div className="text-[10px] text-sky-400/90">
                              Bar: {formatIstTimestamp(ev.bar_ts_ist, false)}
                            </div>
                          )}
                        </td>
                        <td className="px-3 py-2.5 font-mono font-semibold text-slate-100">
                          {ev.symbol}
                          <span className="ml-1.5 text-[10px] font-normal text-slate-500">
                            {ev.exchange}
                          </span>
                        </td>
                        <td className="px-3 py-2.5">
                          <span
                            className={`font-mono text-[11px] font-bold ${
                              isEntered ? 'text-emerald-400' : 'text-amber-400'
                            }`}
                          >
                            {ev.transition}
                          </span>
                          {ev.signal && ev.signal !== 'MATCH' && ev.signal !== 'EXIT' && (
                            <div className="font-mono text-[10px] text-slate-400">{ev.signal}</div>
                          )}
                        </td>
                        <td className="px-3 py-2.5 text-right font-mono text-slate-200 tabular-nums">
                          {ev.ltp.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                        </td>
                        <td
                          className={`px-3 py-2.5 text-right font-mono font-semibold tabular-nums ${
                            isUp ? 'text-emerald-400' : 'text-red-400'
                          }`}
                        >
                          {isUp ? '+' : ''}
                          {ev.change_pct.toFixed(2)}%
                        </td>
                        <td className="px-4 py-2.5 text-right">
                          <div className="inline-flex items-center gap-1.5">
                            <button
                              type="button"
                              onClick={() =>
                                onQuickOrder({
                                  symbol: ev.symbol,
                                  exchange: ev.exchange || 'NSE',
                                  side: 'BUY',
                                  ltp: ev.ltp,
                                })
                              }
                              className="flex h-7 w-7 items-center justify-center rounded border border-sky-700/80 bg-sky-950/40 font-mono text-[11px] font-bold text-sky-300 hover:bg-sky-500 hover:text-slate-950"
                            >
                              B
                            </button>
                            <button
                              type="button"
                              onClick={() =>
                                onQuickOrder({
                                  symbol: ev.symbol,
                                  exchange: ev.exchange || 'NSE',
                                  side: 'SELL',
                                  ltp: ev.ltp,
                                })
                              }
                              className="flex h-7 w-7 items-center justify-center rounded border border-red-800/80 bg-red-950/40 font-mono text-[11px] font-bold text-red-300 hover:bg-red-500 hover:text-white"
                            >
                              S
                            </button>
                            <button
                              type="button"
                              onClick={() => onOpenChart(ev.symbol)}
                              className="flex h-7 w-7 items-center justify-center rounded border border-slate-700 bg-[#0b1120] text-slate-300 hover:border-sky-400 hover:text-sky-300"
                            >
                              <BarChart2 className="h-3.5 w-3.5" />
                            </button>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
          </div>
        </div>
      </div>

      {/* New Scanner Alert Modal */}
      {createOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4 backdrop-blur-sm">
          <div className="w-full max-w-md rounded-xl border border-slate-700 bg-[#111827] shadow-2xl">
            <div className="flex items-center justify-between border-b border-slate-800 px-5 py-3.5">
              <h3 className="text-sm font-semibold text-slate-100">New Scanner Alert</h3>
              <button
                type="button"
                onClick={() => setCreateOpen(false)}
                className="text-slate-400 hover:text-slate-100"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="space-y-4 p-5 text-xs">
              <div>
                <label className="mb-1.5 block font-semibold text-slate-300">Scanner</label>
                <select
                  value={newScannerKey}
                  onChange={(e) => {
                    const nextKey = e.target.value;
                    setNewScannerKey(nextKey);
                    const found = availableScanners.find((x) => x.key === nextKey);
                    if (found?.timeframe) setNewTimeframe(found.timeframe);
                  }}
                  className="min-h-[38px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                >
                  {availableScanners.map((sc) => (
                    <option key={sc.key} value={sc.key}>
                      {sc.name} ({sc.mode === 'python' ? '.py' : sc.mode})
                    </option>
                  ))}
                </select>
              </div>

              <div>
                <label className="mb-1.5 block font-semibold text-slate-300">Stock Universe / Basket / Custom Stocks</label>
                <select
                  value={newTargetKey}
                  onChange={(e) => setNewTargetKey(e.target.value)}
                  className="min-h-[38px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                >
                  <optgroup label="NSE Universes">
                    {(meta?.universes || []).map((u) => (
                      <option key={u.id} value={`universe:${u.id}`}>
                        {u.label} ({u.count})
                      </option>
                    ))}
                  </optgroup>
                  {(meta?.baskets || []).length > 0 && (
                    <optgroup label="My Baskets">
                      {(meta?.baskets || []).map((b) => (
                        <option key={b.id} value={`basket:${b.id}`}>
                          Basket: {b.name} ({b.symbols.length})
                        </option>
                      ))}
                    </optgroup>
                  )}
                  <option value="custom">Custom Symbols...</option>
                </select>
                {newTargetKey === 'custom' && (
                  <input
                    type="text"
                    value={newCustomSymbols}
                    onChange={(e) => setNewCustomSymbols(e.target.value)}
                    placeholder="RELIANCE, TCS, HDFCBANK, INFY"
                    className="mt-2 min-h-[36px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 font-mono text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                  />
                )}
              </div>

              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="mb-1.5 block font-semibold text-slate-300">Candle Timeframe</label>
                  <select
                    value={newTimeframe}
                    onChange={(e) => setNewTimeframe(e.target.value)}
                    className="min-h-[38px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                  >
                    {ALERT_TF_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label className="mb-1.5 block font-semibold text-slate-300">Check Frequency</label>
                  <select
                    value={newFreqSec}
                    onChange={(e) => setNewFreqSec(Number(e.target.value))}
                    className="min-h-[38px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                  >
                    <option value={60}>Every 1 Minute</option>
                    <option value={300}>Every 5 Minutes</option>
                    <option value={900}>Every 15 Minutes</option>
                    <option value={3600}>Every 1 Hour</option>
                  </select>
                </div>
              </div>

              {createMsg && <p className="font-medium text-red-400">{createMsg}</p>}

              <div className="flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => setCreateOpen(false)}
                  className="min-h-[36px] rounded-lg border border-slate-700 px-4 text-xs font-semibold text-slate-300"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={() => void handleCreateAlert()}
                  disabled={createBusy}
                  className="min-h-[36px] rounded-lg bg-sky-500 px-4 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
                >
                  {createBusy ? 'Starting...' : 'Take Live & Run Scan'}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
