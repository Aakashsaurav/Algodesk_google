import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { apiFetch, createAuthenticatedWebSocket } from '../../utils/authClient';
import {
  Bell,
  BookOpen,
  CheckCircle2,
  Compass,
  Download,
  ListChecks,
  LogOut,
  Pause,
  Play,
  RefreshCw,
  ShieldAlert,
  Square,
  Trash2,
  XCircle,
} from 'lucide-react';
import type {
  ActionableAlert,
  DeploymentRecord,
  DeploymentsPayload,
  DeploymentTradeRow,
  OmsOrderRecord,
} from './types';

import type { HostEnvironmentStatus } from '../../types/brokerHub';

interface Props {
  hostEnvironment?: HostEnvironmentStatus | null;
  onGoToStrategies: () => void;
  onGoToRisk?: () => void;
}

const fmtInr = (v: number) => `₹${v.toLocaleString('en-IN', { maximumFractionDigits: 2 })}`;
const fmtIstTime = (iso?: string | null) => {
  if (!iso) return '—';
  const s = String(iso);
  if (s.length >= 19 && s.includes('T')) return `${s.slice(5, 10)} ${s.slice(11, 19)}`;
  return s.slice(0, 19);
};

const escapeCsvCell = (val: unknown): string => {
  if (val === null || val === undefined) return '';
  let s = String(val);
  // Prevent CSV formula injection in spreadsheet apps for non-numeric strings
  if (typeof val === 'string' && /^[=+\-@\t\r]/.test(s) && !/^-?\d+(\.\d+)?$/.test(s)) {
    s = `'${s}`;
  }
  if (/[",\r\n]/.test(s)) {
    return `"${s.replace(/"/g, '""')}"`;
  }
  return s;
};

const triggerCsvDownload = (filename: string, headers: string[], rows: unknown[][]) => {
  const lines = [
    headers.map(escapeCsvCell).join(','),
    ...rows.map((r) => r.map(escapeCsvCell).join(',')),
  ];
  const blob = new Blob([`\uFEFF${lines.join('\r\n')}`], { type: 'text/csv;charset=utf-8;' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
};

const csvFileStamp = (): string => {
  const now = new Date();
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}_${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
};

export function DeploymentsConsole({ hostEnvironment, onGoToStrategies, onGoToRisk }: Props) {
  const [data, setData] = useState<DeploymentsPayload | null>(null);
  const [omsOrders, setOmsOrders] = useState<OmsOrderRecord[]>([]);
  const [tab, setTab] = useState<'live_alert' | 'paper' | 'live_auto' | 'all' | 'trades' | 'alerts' | 'oms'>('all');
  const [bookSubTab, setBookSubTab] = useState<'orders' | 'positions' | 'trades'>('orders');
  const [modeFilter, setModeFilter] = useState<'all' | 'paper' | 'live'>('all');
  const [busyId, setBusyId] = useState<string | null>(null);
  const [reconciling, setReconciling] = useState(false);
  const [verifyingStops, setVerifyingStops] = useState(false);
  const [driftLoading, setDriftLoading] = useState(false);
  const [driftReport, setDriftReport] = useState<{
    date_ist?: string;
    fills_compared?: number;
    mean_abs_drift_bps?: number;
    max_abs_drift_bps?: number;
    avg_paper_slippage_bps?: number;
    avg_backtest_slippage_bps?: number;
    within_parity_band?: boolean;
    rows?: Array<{
      symbol: string;
      side: string;
      paper_slippage_bps: number;
      backtest_slippage_bps: number;
      drift_bps: number;
    }>;
  } | null>(null);
  const [expandedLogId, setExpandedLogId] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<{ ok: boolean; text: string } | null>(null);
  const [ordersOffset, setOrdersOffset] = useState(0);
  const [tradesOffset, setTradesOffset] = useState(0);
  const [totalOrdersCount, setTotalOrdersCount] = useState(0);
  const [totalTradesCount, setTotalTradesCount] = useState(0);
  const PAGE_SIZE = 200;
  const wsRef = useRef<WebSocket | null>(null);
  const ordersOffsetRef = useRef(0);
  const tradesOffsetRef = useRef(0);
  ordersOffsetRef.current = ordersOffset;
  tradesOffsetRef.current = tradesOffset;

  const syncOrdersFromPayload = useCallback((payload: DeploymentsPayload) => {
    const incoming = Array.isArray(payload.orders)
      ? payload.orders
      : Array.isArray(payload.oms_orders)
        ? payload.oms_orders
        : null;
    if (incoming) {
      setOmsOrders(incoming);
    }
    const srvOrdersTotal =
      typeof payload.total_orders_count === 'number'
        ? payload.total_orders_count
        : typeof payload.summary?.total_orders_count === 'number'
          ? payload.summary.total_orders_count
          : incoming
            ? incoming.length
            : 0;
    const srvTradesTotal =
      typeof payload.total_trades_count === 'number'
        ? payload.total_trades_count
        : typeof payload.summary?.total_trades_count === 'number'
          ? payload.summary.total_trades_count
          : Array.isArray(payload.trades)
            ? payload.trades.length
            : 0;
    setTotalOrdersCount(srvOrdersTotal);
    setTotalTradesCount(srvTradesTotal);
  }, []);

  const fetchOmsOrders = useCallback(async (nextOffset?: number) => {
    const effOff = nextOffset ?? ordersOffsetRef.current;
    try {
      const res = await apiFetch(`/api/streak/oms/orders?limit=${PAGE_SIZE}&offset=${effOff}`);
      if (res.ok) {
        const body = await res.json();
        const rows = Array.isArray(body.orders) ? (body.orders as OmsOrderRecord[]) : [];
        setOmsOrders(rows);
        if (typeof body.total_count === 'number') {
          setTotalOrdersCount(body.total_count);
        }
      }
    } catch {
      // ignore
    }
  }, []);

  const fetchDeployments = useCallback(async (opts?: { ordersOff?: number; tradesOff?: number }) => {
    const ordOff = opts?.ordersOff ?? ordersOffsetRef.current;
    const trdOff = opts?.tradesOff ?? tradesOffsetRef.current;
    try {
      const res = await apiFetch(
        `/api/streak/deployments?orders_limit=${PAGE_SIZE}&orders_offset=${ordOff}&trades_limit=${PAGE_SIZE}&trades_offset=${trdOff}`
      );
      if (res.ok) {
        const body = (await res.json()) as DeploymentsPayload;
        setData(body);
        syncOrdersFromPayload(body);
        if (!Array.isArray(body.orders) && !Array.isArray(body.oms_orders)) {
          void fetchOmsOrders(ordOff);
        }
        return;
      }
    } catch {
      // ignore transient network glitches
    }
    void fetchOmsOrders(ordOff);
  }, [fetchOmsOrders, syncOrdersFromPayload]);

  const handleReconcileBroker = async () => {
    setReconciling(true);
    setFeedback(null);
    try {
      const res = await apiFetch('/api/streak/deployments/reconcile', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Broker reconciliation failed.');
      const synced = Number(body.reconciled_count ?? body.reconciled_orders ?? body.updated_orders ?? 0);
      setFeedback({
        ok: true,
        text: `Broker orderbook synchronized (${synced} order update${synced === 1 ? '' : 's'} applied).`,
      });
      await fetchDeployments();
    } catch (err) {
      setFeedback({ ok: false, text: err instanceof Error ? err.message : 'Reconciliation failed.' });
    } finally {
      setReconciling(false);
    }
  };

  const handleVerifyProtectiveStops = async () => {
    setVerifyingStops(true);
    setFeedback(null);
    try {
      const res = await apiFetch('/api/streak/deployments/reconcile-stops', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ auto_place_missing_stops: true, auto_square_off_unprotected: false }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Protective stop verification failed.');
      const checked = Number(body.checked_positions ?? 0);
      const unprot = Array.isArray(body.unprotected_positions) ? body.unprotected_positions.length : 0;
      const repaired = Array.isArray(body.stops_placed) ? body.stops_placed.length : 0;
      setFeedback({
        ok: Boolean(body.ok),
        text: `Broker SL audit: checked ${checked} live position(s), ${unprot} unprotected found, ${repaired} broker stop(s) placed.`,
      });
      await fetchDeployments();
    } catch (err) {
      setFeedback({ ok: false, text: err instanceof Error ? err.message : 'Stop verification failed.' });
    } finally {
      setVerifyingStops(false);
    }
  };

  const handleLoadDriftReport = async () => {
    setDriftLoading(true);
    try {
      const res = await apiFetch('/api/streak/deployments/drift-report');
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Failed to load paper drift report.');
      setDriftReport(body);
    } catch (err) {
      setFeedback({ ok: false, text: err instanceof Error ? err.message : 'Failed to load drift report.' });
    } finally {
      setDriftLoading(false);
    }
  };

  useEffect(() => {
    void fetchDeployments();
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = createAuthenticatedWebSocket(`${proto}//${window.location.host}/ws/deployments`);
    wsRef.current = ws;
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data) as DeploymentsPayload;
        if (msg && Array.isArray(msg.deployments)) {
          // Only overwrite paginated order/trade slices when viewing page 1 (offset 0)
          if (ordersOffsetRef.current === 0 && tradesOffsetRef.current === 0) {
            setData(msg);
            syncOrdersFromPayload(msg);
          } else {
            setData((prev) => (prev ? { ...prev, summary: msg.summary, deployments: msg.deployments, alerts: msg.alerts, pending_alerts: msg.pending_alerts, kill_switch: msg.kill_switch } : msg));
            if (typeof msg.total_orders_count === 'number') setTotalOrdersCount(msg.total_orders_count);
            if (typeof msg.total_trades_count === 'number') setTotalTradesCount(msg.total_trades_count);
          }
        }
      } catch {
        // ignore
      }
    };
    const pollTimer = window.setInterval(() => {
      if (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) {
        void fetchDeployments();
      }
    }, 5000);
    return () => {
      window.clearInterval(pollTimer);
      try {
        ws.close();
      } catch {
        // ignore
      }
    };
  }, [fetchDeployments, syncOrdersFromPayload]);

  const handleControl = async (id: string, action: 'pause' | 'resume' | 'square_off' | 'stop' | 'delete') => {
    setBusyId(id);
    setFeedback(null);
    try {
      const res =
        action === 'delete'
          ? await apiFetch(`/api/streak/deployments/${encodeURIComponent(id)}`, { method: 'DELETE' })
          : await apiFetch(`/api/streak/deployments/${encodeURIComponent(id)}/action`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ action }),
            });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || `Action '${action}' failed.`);
      setFeedback({ ok: true, text: `Deployment ${action.replace('_', ' ')} completed.` });
      await fetchDeployments();
    } catch (err) {
      setFeedback({ ok: false, text: err instanceof Error ? err.message : 'Action failed.' });
    } finally {
      setBusyId(null);
    }
  };

  const handleAlertAction = async (alertId: string, action: 'execute' | 'dismiss') => {
    setBusyId(alertId);
    setFeedback(null);
    try {
      const res = await apiFetch(`/api/streak/deployments/alerts/${encodeURIComponent(alertId)}/action`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Alert action failed.');
      setFeedback({
        ok: Boolean(body.ok !== false),
        text:
          body.status === 'EXECUTED'
            ? `Order executed (${body.broker_order_id || alertId}).`
            : body.status === 'BLOCKED'
              ? `Order blocked by safety gate: ${(body.reasons || []).join('; ')}`
              : `Alert ${alertId}: ${body.status}.`,
      });
      await fetchDeployments();
    } catch (err) {
      setFeedback({ ok: false, text: err instanceof Error ? err.message : 'Alert action failed.' });
    } finally {
      setBusyId(null);
    }
  };

  const handleResolveManualOrder = async (
    clientOrderId: string,
    status: 'FILLED' | 'REJECTED' | 'CANCELLED',
    defaultQty: number,
    defaultPrice: number,
  ) => {
    setBusyId(clientOrderId);
    setFeedback(null);
    try {
      const payload: Record<string, unknown> = {
        client_order_id: clientOrderId,
        status,
        note: `Resolved via operator console as ${status}`,
      };
      if (status === 'FILLED') {
        payload.filled_qty = defaultQty;
        if (defaultPrice > 0) payload.avg_price = defaultPrice;
      }
      const res = await apiFetch('/api/streak/oms/resolve', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Manual order resolution failed.');
      setFeedback({ ok: true, text: `OMS order ${clientOrderId} resolved as ${status}.` });
      await fetchDeployments();
    } catch (err) {
      setFeedback({ ok: false, text: err instanceof Error ? err.message : 'Manual order resolution failed.' });
    } finally {
      setBusyId(null);
    }
  };

  const deployments = data?.deployments || [];
  const filtered = deployments.filter((d) => {
    if (tab === 'paper') return d.exec_mode === 'paper';
    if (tab === 'live_alert') return d.exec_mode === 'live_alert';
    if (tab === 'live_auto') return d.exec_mode === 'live_auto';
    return true;
  });
  const pendingAlerts = data?.pending_alerts || [];
  const allAlerts = data?.alerts || [];

  const depNameById = useMemo(() => {
    const map = new Map<string, { name: string; exec_mode: string }>();
    for (const d of deployments) {
      map.set(d.id, { name: d.name, exec_mode: d.exec_mode });
    }
    return map;
  }, [deployments]);

  const allTrades: DeploymentTradeRow[] = useMemo(() => {
    if (Array.isArray(data?.trades) && data.trades.length > 0) {
      return data.trades;
    }
    const merged: DeploymentTradeRow[] = [];
    for (const d of deployments) {
      for (const t of d.trades || []) {
        merged.push({
          ...t,
          deployment_id: t.deployment_id || d.id,
          deployment_name: t.deployment_name || d.name,
          exec_mode: t.exec_mode || d.exec_mode,
        });
      }
    }
    merged.sort((a, b) => String(b.executed_at_ist || '').localeCompare(String(a.executed_at_ist || '')));
    return merged;
  }, [data?.trades, deployments]);

  const scopedOrders = useMemo(() => {
    const depIds = new Set(filtered.map((d) => d.id));
    if (tab === 'all') return omsOrders;
    return omsOrders.filter((o) => {
      const m = (o.exec_mode || o.mode || depNameById.get(o.deployment_id)?.exec_mode || '').toLowerCase();
      if (tab === 'paper') return m === 'paper' || depIds.has(o.deployment_id);
      if (tab === 'live_alert') return m === 'live_alert' || depIds.has(o.deployment_id);
      if (tab === 'live_auto') return m === 'live_auto' || depIds.has(o.deployment_id);
      return true;
    });
  }, [filtered, omsOrders, tab, depNameById]);

  const scopedTrades = useMemo(() => {
    if (tab === 'all') return allTrades;
    const depIds = new Set(filtered.map((d) => d.id));
    return allTrades.filter((t) => {
      const m = (t.exec_mode || '').toLowerCase();
      if (tab === 'paper') return m === 'paper' || (t.deployment_id ? depIds.has(t.deployment_id) : false);
      if (tab === 'live_alert') return m === 'live_alert' || (t.deployment_id ? depIds.has(t.deployment_id) : false);
      if (tab === 'live_auto') return m === 'live_auto' || (t.deployment_id ? depIds.has(t.deployment_id) : false);
      return true;
    });
  }, [allTrades, filtered, tab]);

  const scopedPositions = useMemo(() => {
    const rows: Array<{
      deploymentId: string;
      deploymentName: string;
      execMode: string;
      stopLossPct: number;
      trailStepPct: number;
      symbol: string;
      qty: number;
      side: string;
      entryPrice: number;
      lastPrice: number;
      activeStop: number | null;
      trailSteps: number;
      unrealizedPnl: number;
      entryAtIst: string;
    }> = [];
    for (const d of filtered) {
      for (const p of d.positions || []) {
        const side = p.side || (p.qty < 0 ? 'SHORT' : 'LONG');
        const unreal = (p.last_price - p.entry_price) * p.qty;
        rows.push({
          deploymentId: d.id,
          deploymentName: d.name,
          execMode: d.exec_mode,
          stopLossPct: d.stop_loss_pct,
          trailStepPct: d.trail_step_pct || 0.1,
          symbol: p.symbol,
          qty: Math.abs(p.qty),
          side,
          entryPrice: p.entry_price,
          lastPrice: p.last_price,
          activeStop: p.active_stop ?? null,
          trailSteps: p.trail_steps ?? -1,
          unrealizedPnl: unreal,
          entryAtIst: p.entry_at_ist,
        });
      }
    }
    return rows;
  }, [filtered]);

  const filteredOmsTabOrders = useMemo(() => {
    if (modeFilter === 'all') return omsOrders;
    return omsOrders.filter((o) => {
      const m = (o.exec_mode || o.mode || depNameById.get(o.deployment_id)?.exec_mode || '').toLowerCase();
      return modeFilter === 'paper' ? m === 'paper' : m !== 'paper';
    });
  }, [omsOrders, modeFilter, depNameById]);

  const filteredTradesTabRows = useMemo(() => {
    if (modeFilter === 'all') return allTrades;
    return allTrades.filter((t) => {
      const m = (t.exec_mode || '').toLowerCase();
      return modeFilter === 'paper' ? m === 'paper' : m !== 'paper';
    });
  }, [allTrades, modeFilter]);

  const handleDownloadOrderBookCsv = useCallback(
    async (ordersToExport: OmsOrderRecord[], scope: 'all' | 'paper' | 'live' | 'live_alert' | 'live_auto') => {
      let rowsSource = ordersToExport;
      // If UI list hit the default 200-row snapshot cap, fetch full OMS order history before exporting
      if (omsOrders.length >= 200) {
        try {
          const res = await apiFetch('/api/streak/oms/orders?limit=10000');
          if (res.ok) {
            const body = await res.json();
            const fullList = Array.isArray(body.orders) ? (body.orders as OmsOrderRecord[]) : [];
            if (fullList.length > 0) {
              const depIds = new Set(filtered.map((d) => d.id));
              rowsSource =
                scope === 'all'
                  ? fullList
                  : fullList.filter((o) => {
                      const m = (o.exec_mode || o.mode || depNameById.get(o.deployment_id)?.exec_mode || '').toLowerCase();
                      if (scope === 'paper') return m === 'paper' || depIds.has(o.deployment_id);
                      if (scope === 'live') return m !== 'paper';
                      if (scope === 'live_alert') return m === 'live_alert' || depIds.has(o.deployment_id);
                      if (scope === 'live_auto') return m === 'live_auto' || depIds.has(o.deployment_id);
                      return true;
                    });
            }
          }
        } catch {
          // Fall back cleanly to already-loaded orders
        }
      }
      if (rowsSource.length === 0) return;

      const headers = [
        'Time (IST)',
        'Created At (IST)',
        'Strategy',
        'Deployment ID',
        'Mode',
        'Broker',
        'Client Order ID',
        'Broker Order ID',
        'Symbol',
        'Exchange',
        'Side',
        'Product',
        'Order Type',
        'Filled Qty',
        'Total Qty',
        'Fill Price',
        'Limit Price',
        'Status',
        'Reason',
      ];
      const rows = rowsSource.map((o) => {
        const totalQty = Number(o.quantity ?? o.qty ?? 0);
        const filledQty = Number(o.filled_quantity ?? o.filled_qty ?? 0);
        const avgPx = Number(o.average_fill_price ?? o.avg_price ?? o.limit_price ?? 0);
        const modeLabel = o.exec_mode || o.mode || depNameById.get(o.deployment_id)?.exec_mode || 'paper';
        const stratLabel = o.deployment_name || depNameById.get(o.deployment_id)?.name || o.deployment_id || '';
        return [
          o.updated_at_ist || o.created_at_ist || '',
          o.created_at_ist || '',
          stratLabel,
          o.deployment_id || '',
          modeLabel,
          o.broker_id || '',
          o.client_order_id || '',
          o.broker_order_id || '',
          o.symbol || '',
          o.exchange || '',
          o.side || '',
          o.product || '',
          o.order_type || '',
          filledQty,
          totalQty,
          avgPx > 0 ? Number(avgPx.toFixed(2)) : '',
          o.limit_price != null ? Number(Number(o.limit_price).toFixed(2)) : '',
          (o.status || '').toUpperCase(),
          o.rejection_reason || o.reason || '',
        ];
      });
      triggerCsvDownload(`order_book_${scope}_${csvFileStamp()}.csv`, headers, rows);
    },
    [omsOrders.length, filtered, depNameById]
  );

  const handleDownloadTradeListCsv = useCallback(
    (tradesToExport: DeploymentTradeRow[], scope: string) => {
      if (tradesToExport.length === 0) return;
      const headers = [
        'Closed At (IST)',
        'Strategy',
        'Deployment ID',
        'Mode',
        'Symbol',
        'Leg',
        'Qty',
        'Entry Price',
        'Exit Price',
        'Gross PnL',
        'Charges',
        'Net PnL',
        'Exit Reason',
      ];
      const rows = tradesToExport.map((t) => [
        t.executed_at_ist || '',
        t.deployment_name || t.deployment_id || '',
        t.deployment_id || '',
        t.exec_mode || 'paper',
        t.symbol || '',
        t.side || '',
        t.qty ?? 0,
        Number(t.entry_price || 0).toFixed(2),
        Number(t.exit_price || 0).toFixed(2),
        Number(t.gross_pnl || 0).toFixed(2),
        Number(t.charges || 0).toFixed(2),
        Number(t.net_pnl || 0).toFixed(2),
        t.reason || '',
      ]);
      triggerCsvDownload(`trade_list_${scope}_${csvFileStamp()}.csv`, headers, rows);
    },
    []
  );

  const nbtCount = deployments.filter((d) => d.exec_mode === 'live_alert').length;
  const paperCount = deployments.filter((d) => d.exec_mode === 'paper').length;
  const autoCount = deployments.filter((d) => d.exec_mode === 'live_auto').length;
  const bookScopeLabel =
    tab === 'paper'
      ? 'Paper Trading'
      : tab === 'live_alert'
        ? 'Notification Based Trading'
        : tab === 'live_auto'
          ? 'Gated Auto-Execute'
          : 'All Deployments';

  return (
    <div className="space-y-5">
      {/* Header matching Streak Live Strategy.png */}
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight text-slate-100">Live Strategies</h1>
          <p className="mt-0.5 text-xs text-slate-400">
            Real-time MTM tracking across Notification Based Trading (1-click), Paper Trading, and Gated Auto-Execute deployments.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={reconciling}
            onClick={() => void handleReconcileBroker()}
            className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-emerald-700/70 bg-emerald-950/30 px-3 text-xs font-semibold text-emerald-300 hover:border-emerald-400 disabled:opacity-50"
          >
            <ListChecks className={`h-3.5 w-3.5 ${reconciling ? 'animate-pulse' : ''}`} />
            <span>{reconciling ? 'Syncing Broker...' : 'Sync Broker Now'}</span>
          </button>
          <button
            type="button"
            disabled={verifyingStops}
            onClick={() => void handleVerifyProtectiveStops()}
            className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-amber-700/70 bg-amber-950/30 px-3 text-xs font-semibold text-amber-300 hover:border-amber-400 disabled:opacity-50"
          >
            <ShieldAlert className={`h-3.5 w-3.5 ${verifyingStops ? 'animate-pulse' : ''}`} />
            <span>{verifyingStops ? 'Verifying Stops...' : 'Verify Broker Stops'}</span>
          </button>
          <button
            type="button"
            disabled={driftLoading}
            onClick={() => void handleLoadDriftReport()}
            className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-sky-700/70 bg-sky-950/30 px-3 text-xs font-semibold text-sky-300 hover:border-sky-400 disabled:opacity-50"
          >
            <span>{driftLoading ? 'Loading Drift...' : 'Paper Drift Report'}</span>
          </button>
          <button
            type="button"
            onClick={() => void fetchDeployments()}
            className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-slate-700 bg-[#111827] px-3 text-xs font-semibold text-slate-200 hover:border-sky-400"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>Refresh</span>
          </button>
          <button
            type="button"
            onClick={onGoToStrategies}
            className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg bg-sky-500 px-4 text-xs font-semibold text-slate-950 hover:bg-sky-400"
          >
            <Compass className="h-3.5 w-3.5" />
            <span>Go to Discover Strategies</span>
          </button>
        </div>
      </div>

      {data?.kill_switch?.engaged && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-red-800/80 bg-red-950/40 px-4 py-3 text-xs text-red-200">
          <div className="flex items-center gap-2.5">
            <ShieldAlert className="h-4 w-4 shrink-0 text-red-400" />
            <span>
              <strong>Emergency Kill Switch ENGAGED</strong> — All Live Auto-Execute and 1-Click Live Order dispatches are halted.
            </span>
          </div>
          {onGoToRisk && (
            <button
              type="button"
              onClick={onGoToRisk}
              className="rounded-md border border-red-700 px-3 py-1 font-semibold text-red-200 hover:bg-red-900/50"
            >
              Open Risk Limits
            </button>
          )}
        </div>
      )}

      {hostEnvironment && (hostEnvironment.is_workstation || !hostEnvironment.is_supervised_server) && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-800/70 bg-amber-950/30 px-4 py-3 text-xs text-amber-200">
          <div className="flex items-start gap-2.5">
            <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-amber-400" />
            <span>
              <strong>
                {hostEnvironment.is_workstation
                  ? `Workstation Host (${hostEnvironment.system} ${hostEnvironment.machine})`
                  : `Unsupervised Host (${hostEnvironment.system} ${hostEnvironment.machine})`}
                :
              </strong>{' '}
              {hostEnvironment.advisory}
            </span>
          </div>
          <span className="shrink-0 font-mono text-[11px] font-semibold text-amber-300">
            Broker SL/SL-M Active
          </span>
        </div>
      )}

      {/* KPI Strip */}
      <div className="grid grid-cols-2 gap-3 md:grid-cols-5">
        <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
          <p className="text-[11px] uppercase tracking-wider text-slate-500">Running / Total</p>
          <p className="mt-1 font-mono text-lg font-bold text-slate-100 tabular-nums">
            {data?.summary.running_count ?? 0} / {data?.summary.total_deployments ?? 0}
          </p>
        </div>
        <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
          <p className="text-[11px] uppercase tracking-wider text-slate-500">Paper Net P&amp;L</p>
          <p
            className={`mt-1 font-mono text-lg font-bold tabular-nums ${
              (data?.summary.paper_net_pnl ?? 0) >= 0 ? 'text-emerald-400' : 'text-red-400'
            }`}
          >
            {fmtInr(data?.summary.paper_net_pnl ?? 0)}
          </p>
        </div>
        <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
          <p className="text-[11px] uppercase tracking-wider text-slate-500">Live Net P&amp;L</p>
          <p
            className={`mt-1 font-mono text-lg font-bold tabular-nums ${
              (data?.summary.live_net_pnl ?? 0) >= 0 ? 'text-emerald-400' : 'text-red-400'
            }`}
          >
            {fmtInr(data?.summary.live_net_pnl ?? 0)}
          </p>
        </div>
        <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
          <p className="text-[11px] uppercase tracking-wider text-slate-500">Charges Accrued</p>
          <p className="mt-1 font-mono text-lg font-semibold text-amber-300 tabular-nums">
            {fmtInr(data?.summary.total_charges ?? 0)}
          </p>
        </div>
        <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
          <p className="text-[11px] uppercase tracking-wider text-slate-500">Pending 1-Click Alerts</p>
          <p
            className={`mt-1 font-mono text-lg font-bold tabular-nums ${
              pendingAlerts.length > 0 ? 'text-sky-400' : 'text-slate-400'
            }`}
          >
            {pendingAlerts.length}
          </p>
        </div>
      </div>

      {driftReport && (
        <div className="rounded-xl border border-sky-800/60 bg-[#111827] p-4 text-xs">
          <div className="flex items-center justify-between gap-2">
            <div className="font-semibold text-sky-300">
              Daily Paper vs Backtest Fill Drift Report ({driftReport.date_ist || 'Today IST'})
            </div>
            <button
              type="button"
              onClick={() => setDriftReport(null)}
              className="text-[11px] text-slate-400 hover:text-slate-200"
            >
              Dismiss
            </button>
          </div>
          <div className="mt-2 flex flex-wrap gap-6 font-mono text-[11px] text-slate-300 tabular-nums">
            <span>Paper fills compared: <strong>{driftReport.fills_compared ?? 0}</strong></span>
            <span>Avg paper slip: <strong>{(driftReport.avg_paper_slippage_bps ?? 0).toFixed(2)} bps</strong></span>
            <span>Avg backtest model: <strong>{(driftReport.avg_backtest_slippage_bps ?? 0).toFixed(2)} bps</strong></span>
            <span>Mean |drift|: <strong>{(driftReport.mean_abs_drift_bps ?? 0).toFixed(2)} bps</strong></span>
            <span className={driftReport.within_parity_band !== false ? 'text-emerald-300' : 'text-amber-300'}>
              {driftReport.within_parity_band !== false ? 'Within Parity Band (≤5 bps)' : 'Drift Exceeds Parity Band'}
            </span>
          </div>
          {Array.isArray(driftReport.rows) && driftReport.rows.length > 0 && (
            <div className="mt-2 flex flex-wrap gap-2 font-mono text-[11px]">
              {driftReport.rows.slice(0, 12).map((row, idx) => (
                <span key={`${row.symbol}-${idx}`} className="rounded border border-slate-700 bg-[#0b1120] px-2 py-0.5 text-slate-300">
                  {row.symbol} {row.side}: paper {row.paper_slippage_bps.toFixed(1)} bps vs bt {row.backtest_slippage_bps.toFixed(1)} bps (Δ {row.drift_bps.toFixed(1)} bps)
                </span>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Pending 1-Click Actionable Alerts Queue */}
      {pendingAlerts.length > 0 && (
        <div className="space-y-3 rounded-xl border border-sky-500/40 bg-[#111827] p-4">
          <div className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wider text-sky-300">
            <Bell className="h-3.5 w-3.5" />
            <span>Action Required — Pending 1-Click Order Alerts ({pendingAlerts.length})</span>
          </div>
          <div className="space-y-2">
            {pendingAlerts.map((a: ActionableAlert) => (
              <div
                key={a.id}
                className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-slate-800 bg-[#0b1120] px-4 py-3"
              >
                <div className="space-y-0.5">
                  <div className="flex flex-wrap items-center gap-2 text-xs font-semibold">
                    <span className={a.side === 'BUY' ? 'text-emerald-400' : 'text-red-400'}>{a.side}</span>
                    <span className="font-mono text-slate-100">
                      {a.qty} × {a.symbol}
                    </span>
                    <span className="font-mono text-slate-300">@ ₹{a.signal_price}</span>
                    <span className="text-slate-500">
                      · {a.product} · {a.deployment_name}
                    </span>
                  </div>
                  <p className="text-[11px] text-slate-500">
                    {a.reason} · {a.created_at_ist}
                  </p>
                </div>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={busyId === a.id}
                    onClick={() => void handleAlertAction(a.id, 'execute')}
                    className="inline-flex h-8 items-center gap-1.5 rounded-md bg-emerald-500 px-3 text-xs font-semibold text-slate-950 hover:bg-emerald-400 disabled:opacity-50"
                  >
                    <CheckCircle2 className="h-3.5 w-3.5" />
                    <span>Execute Order</span>
                  </button>
                  <button
                    type="button"
                    disabled={busyId === a.id}
                    onClick={() => void handleAlertAction(a.id, 'dismiss')}
                    className="inline-flex h-8 items-center gap-1.5 rounded-md border border-slate-700 px-3 text-xs font-semibold text-slate-300 hover:bg-slate-800 disabled:opacity-50"
                  >
                    <XCircle className="h-3.5 w-3.5" />
                    <span>Dismiss</span>
                  </button>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {feedback && (
        <div
          className={`rounded-lg border px-4 py-2 text-xs ${
            feedback.ok
              ? 'border-emerald-800/70 bg-emerald-950/30 text-emerald-300'
              : 'border-red-900/70 bg-red-950/30 text-red-300'
          }`}
        >
          {feedback.text}
        </div>
      )}

      {/* Streak Live Strategy Tabs */}
      <div className="flex flex-wrap items-center gap-1.5 border-b border-slate-800 pb-2 text-xs">
        {(
          [
            ['all', `All (${deployments.length})`],
            ['paper', `Paper Trading (${paperCount})`],
            ['live_alert', `Notification Based Trading (${nbtCount})`],
            ['live_auto', `Gated Auto-Execute (${autoCount})`],
            ['oms', `Order Book / OMS (${Math.max(totalOrdersCount, omsOrders.length)})`],
            ['trades', `Trade List (${Math.max(totalTradesCount, allTrades.length)})`],
            ['alerts', `Alert Log (${allAlerts.length})`],
          ] as const
        ).map(([id, label]) => (
          <button
            key={id}
            type="button"
            onClick={() => setTab(id)}
            className={`min-h-[32px] rounded-md px-3 font-semibold transition-colors ${
              tab === id ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200'
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      {tab === 'oms' ? (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-xs text-slate-400">
              Complete order book across Paper Trading, Quick Orders, and Live Deployments (both entry &amp; exit legs).
            </p>
            <div className="flex flex-wrap items-center gap-2">
              <div className="flex items-center gap-1 rounded-lg border border-slate-800 bg-[#0b1120] p-1 text-[11px]">
                {(['all', 'paper', 'live'] as const).map((m) => (
                  <button
                    key={m}
                    type="button"
                    onClick={() => setModeFilter(m)}
                    className={`rounded px-2.5 py-1 font-semibold capitalize ${
                      modeFilter === m ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200'
                    }`}
                  >
                    {m}
                  </button>
                ))}
              </div>
              <button
                type="button"
                disabled={filteredOmsTabOrders.length === 0}
                onClick={() => void handleDownloadOrderBookCsv(filteredOmsTabOrders, modeFilter)}
                className="inline-flex min-h-[32px] items-center gap-1.5 rounded-lg border border-slate-700 bg-[#111827] px-3 text-xs font-semibold text-slate-200 hover:border-sky-400 hover:text-sky-300 disabled:cursor-not-allowed disabled:opacity-40"
              >
                <Download className="h-3.5 w-3.5" />
                <span>Download CSV</span>
              </button>
            </div>
          </div>
          {totalOrdersCount > PAGE_SIZE && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-800 bg-[#0b1120] px-3.5 py-2 font-mono text-[11px] text-slate-300">
              <span>
                Showing {ordersOffset + 1}–{Math.min(ordersOffset + omsOrders.length, totalOrdersCount)} of{' '}
                <strong className="text-sky-300">{totalOrdersCount.toLocaleString('en-IN')}</strong> total orders
              </span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  disabled={ordersOffset === 0}
                  onClick={() => {
                    const next = Math.max(0, ordersOffset - PAGE_SIZE);
                    setOrdersOffset(next);
                    void fetchDeployments({ ordersOff: next });
                  }}
                  className="rounded border border-slate-700 px-2.5 py-1 text-slate-200 hover:border-sky-400 disabled:opacity-40"
                >
                  Previous
                </button>
                <button
                  type="button"
                  disabled={ordersOffset + PAGE_SIZE >= totalOrdersCount}
                  onClick={() => {
                    const next = ordersOffset + PAGE_SIZE;
                    setOrdersOffset(next);
                    void fetchDeployments({ ordersOff: next });
                  }}
                  className="rounded border border-slate-700 px-2.5 py-1 text-slate-200 hover:border-sky-400 disabled:opacity-40"
                >
                  Next
                </button>
              </div>
            </div>
          )}
          {filteredOmsTabOrders.some((o) => {
            const st = (o.status || '').toUpperCase();
            return st === 'MANUAL_INTERVENTION' || st === 'UNCERTAIN';
          }) && (
            <div className="flex items-center gap-2.5 rounded-xl border border-amber-700/70 bg-amber-950/35 px-4 py-3 text-xs text-amber-200">
              <ShieldAlert className="h-4 w-4 shrink-0 text-amber-400" />
              <span>
                <strong>Operator Verification Required</strong> — One or more orders are in{' '}
                <span className="font-mono font-semibold">UNCERTAIN</span> or{' '}
                <span className="font-mono font-semibold">MANUAL_INTERVENTION</span> state after an ambiguous broker
                response. Verify status directly in your broker terminal before resolving below.
              </span>
            </div>
          )}
          <div className="overflow-x-auto rounded-xl border border-slate-800 bg-[#111827] p-4">
            {filteredOmsTabOrders.length === 0 ? (
              <p className="py-8 text-center text-xs text-slate-500">
                No {modeFilter === 'all' ? '' : `${modeFilter} `}orders recorded yet. Paper, quick, and live orders appear here in real time as strategies trigger signals.
              </p>
            ) : (
              <table className="w-full text-xs">
                <thead className="border-b border-slate-800 text-[11px] uppercase text-slate-500">
                  <tr>
                    <th className="py-2 text-left">Time (IST)</th>
                    <th className="py-2 text-left">Strategy / Order ID</th>
                    <th className="py-2 text-left">Instrument</th>
                    <th className="py-2 text-left">Side / Product</th>
                    <th className="py-2 text-right">Filled / Qty</th>
                    <th className="py-2 text-right">Avg ₹</th>
                    <th className="py-2 pl-3 text-left">Lifecycle State</th>
                    <th className="py-2 text-left">Reason / Action</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60 font-mono tabular-nums">
                  {filteredOmsTabOrders.map((o) => {
                    const st = (o.status || '').toUpperCase();
                    const statusBadge =
                      st === 'FILLED'
                        ? { label: 'FILLED (Confirmed)', cls: 'border-emerald-700/70 bg-emerald-950/40 text-emerald-300' }
                        : st === 'PARTIALLY_FILLED'
                          ? { label: 'PARTIAL FILL', cls: 'border-amber-700/70 bg-amber-950/40 text-amber-300' }
                          : st === 'SUBMITTED' || st === 'PENDING' || st === 'OPEN'
                            ? {
                                label: st === 'SUBMITTED' ? 'SUBMITTED (Unfilled)' : `${st} (Working)`,
                                cls: 'border-sky-700/70 bg-sky-950/40 text-sky-300',
                              }
                            : st === 'UNCERTAIN' || st === 'MANUAL_INTERVENTION'
                              ? {
                                  label: st === 'MANUAL_INTERVENTION' ? 'MANUAL INTERVENTION' : 'UNCERTAIN (Verify)',
                                  cls: 'border-amber-600/80 bg-amber-950/60 text-amber-200',
                                }
                              : st === 'REJECTED' || st === 'CANCELLED' || st === 'EXPIRED'
                                ? { label: st, cls: 'border-red-800/70 bg-red-950/40 text-red-300' }
                                : { label: st || 'UNKNOWN', cls: 'border-slate-700 bg-slate-900 text-slate-300' };
                    const totalQty = Number(o.quantity ?? o.qty ?? 0);
                    const filledQty = Number(o.filled_quantity ?? o.filled_qty ?? 0);
                    const avgPx = Number(o.average_fill_price ?? o.avg_price ?? o.limit_price ?? 0);
                    const modeLabel = o.exec_mode || o.mode || depNameById.get(o.deployment_id)?.exec_mode || '';
                    const stratLabel = o.deployment_name || depNameById.get(o.deployment_id)?.name || o.deployment_id || '—';
                    const needsManualResolve = st === 'MANUAL_INTERVENTION' || st === 'UNCERTAIN';
                    return (
                      <tr key={o.client_order_id} className="hover:bg-slate-800/30">
                        <td className="py-2 pr-3 text-[11px] text-slate-400 whitespace-nowrap">
                          {fmtIstTime(o.updated_at_ist || o.created_at_ist)}
                        </td>
                        <td className="py-2 pr-3 text-[11px] text-slate-300">
                          <div className="font-sans font-semibold text-slate-100">{stratLabel}</div>
                          <div className="text-[10px] text-slate-500">
                            {o.broker_order_id || o.client_order_id} · {modeLabel || 'paper'}
                          </div>
                        </td>
                        <td className="py-2 pr-3 text-slate-100">
                          {o.symbol} <span className="text-slate-500">({o.exchange})</span>
                        </td>
                        <td className="py-2 pr-3">
                          <span className={o.side === 'BUY' || o.side === 'COVER' ? 'text-emerald-400' : 'text-red-400'}>
                            {o.side}
                          </span>{' '}
                          <span className="text-slate-400">{o.product}</span>
                        </td>
                        <td className="py-2 pr-3 text-right text-slate-200">
                          {filledQty} / {totalQty}
                        </td>
                        <td className="py-2 pr-3 text-right text-slate-200">
                          {avgPx > 0 ? `₹${avgPx.toFixed(2)}` : '—'}
                        </td>
                        <td className="py-2 pl-3 pr-3 font-sans">
                          <span
                            className={`inline-block rounded border px-2 py-0.5 text-[11px] font-semibold ${statusBadge.cls}`}
                          >
                            {statusBadge.label}
                          </span>
                        </td>
                        <td className="py-2 font-sans text-slate-400">
                          <div>{o.rejection_reason || o.reason || '—'}</div>
                          {needsManualResolve && (
                            <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                              <button
                                type="button"
                                disabled={busyId === o.client_order_id}
                                onClick={() =>
                                  void handleResolveManualOrder(o.client_order_id, 'FILLED', totalQty, avgPx)
                                }
                                className="rounded border border-emerald-700/70 bg-emerald-950/40 px-2 py-0.5 text-[10px] font-semibold text-emerald-300 hover:bg-emerald-900/50 disabled:opacity-50"
                              >
                                Confirm Filled
                              </button>
                              <button
                                type="button"
                                disabled={busyId === o.client_order_id}
                                onClick={() =>
                                  void handleResolveManualOrder(o.client_order_id, 'CANCELLED', 0, 0)
                                }
                                className="rounded border border-slate-700 bg-slate-900 px-2 py-0.5 text-[10px] font-semibold text-slate-300 hover:bg-slate-800 disabled:opacity-50"
                              >
                                Mark Cancelled
                              </button>
                              <button
                                type="button"
                                disabled={busyId === o.client_order_id}
                                onClick={() =>
                                  void handleResolveManualOrder(o.client_order_id, 'REJECTED', 0, 0)
                                }
                                className="rounded border border-red-800/70 bg-red-950/40 px-2 py-0.5 text-[10px] font-semibold text-red-300 hover:bg-red-900/50 disabled:opacity-50"
                              >
                                Mark Rejected
                              </button>
                            </div>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
          </div>
        </div>
      ) : tab === 'trades' ? (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-xs text-slate-400">
              Completed round-trip trades with entry/exit fill prices, 2026 Indian brokerage/STT/GST charges, and net P&amp;L.
            </p>
            <div className="flex flex-wrap items-center gap-2">
              <div className="flex items-center gap-1 rounded-lg border border-slate-800 bg-[#0b1120] p-1 text-[11px]">
                {(['all', 'paper', 'live'] as const).map((m) => (
                  <button
                    key={m}
                    type="button"
                    onClick={() => setModeFilter(m)}
                    className={`rounded px-2.5 py-1 font-semibold capitalize ${
                      modeFilter === m ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200'
                    }`}
                  >
                    {m}
                  </button>
                ))}
              </div>
              <button
                type="button"
                disabled={filteredTradesTabRows.length === 0}
                onClick={() => handleDownloadTradeListCsv(filteredTradesTabRows, modeFilter)}
                className="inline-flex min-h-[32px] items-center gap-1.5 rounded-lg border border-slate-700 bg-[#111827] px-3 text-xs font-semibold text-slate-200 hover:border-sky-400 hover:text-sky-300 disabled:cursor-not-allowed disabled:opacity-40"
              >
                <Download className="h-3.5 w-3.5" />
                <span>Download CSV</span>
              </button>
            </div>
          </div>
          {totalTradesCount > PAGE_SIZE && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-800 bg-[#0b1120] px-3.5 py-2 font-mono text-[11px] text-slate-300">
              <span>
                Showing {tradesOffset + 1}–{Math.min(tradesOffset + allTrades.length, totalTradesCount)} of{' '}
                <strong className="text-sky-300">{totalTradesCount.toLocaleString('en-IN')}</strong> total closed trades
              </span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  disabled={tradesOffset === 0}
                  onClick={() => {
                    const next = Math.max(0, tradesOffset - PAGE_SIZE);
                    setTradesOffset(next);
                    void fetchDeployments({ tradesOff: next });
                  }}
                  className="rounded border border-slate-700 px-2.5 py-1 text-slate-200 hover:border-sky-400 disabled:opacity-40"
                >
                  Previous
                </button>
                <button
                  type="button"
                  disabled={tradesOffset + PAGE_SIZE >= totalTradesCount}
                  onClick={() => {
                    const next = tradesOffset + PAGE_SIZE;
                    setTradesOffset(next);
                    void fetchDeployments({ tradesOff: next });
                  }}
                  className="rounded border border-slate-700 px-2.5 py-1 text-slate-200 hover:border-sky-400 disabled:opacity-40"
                >
                  Next
                </button>
              </div>
            </div>
          )}
          <div className="overflow-x-auto rounded-xl border border-slate-800 bg-[#111827] p-4">
            {filteredTradesTabRows.length === 0 ? (
              <p className="py-8 text-center text-xs text-slate-500">
                No closed {modeFilter === 'all' ? '' : `${modeFilter} `}trades yet. Open entries appear immediately in the Order Book / Open Positions panel.
              </p>
            ) : (
              <table className="w-full text-xs">
                <thead className="border-b border-slate-800 text-[11px] uppercase text-slate-500">
                  <tr>
                    <th className="py-2 text-left">Closed (IST)</th>
                    <th className="py-2 text-left">Strategy</th>
                    <th className="py-2 text-left">Symbol</th>
                    <th className="py-2 text-left">Leg</th>
                    <th className="py-2 text-right">Qty</th>
                    <th className="py-2 text-right">Entry ₹</th>
                    <th className="py-2 text-right">Exit ₹</th>
                    <th className="py-2 text-right">Gross P&amp;L</th>
                    <th className="py-2 text-right">Charges</th>
                    <th className="py-2 text-right">Net P&amp;L</th>
                    <th className="py-2 pl-3 text-left">Exit Reason</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60 font-mono tabular-nums">
                  {filteredTradesTabRows.map((t) => (
                    <tr key={t.id} className="hover:bg-slate-800/30">
                      <td className="py-2 pr-3 text-[11px] text-slate-400 whitespace-nowrap">
                        {fmtIstTime(t.executed_at_ist)}
                      </td>
                      <td className="py-2 pr-3 font-sans text-slate-200">
                        <div>{t.deployment_name || t.deployment_id || '—'}</div>
                        <div className="font-mono text-[10px] text-slate-500">{t.exec_mode || 'paper'}</div>
                      </td>
                      <td className="py-2 pr-3 font-semibold text-slate-100">{t.symbol}</td>
                      <td className="py-2 pr-3">
                        <span className={t.side === 'COVER' ? 'text-amber-300' : 'text-sky-300'}>{t.side}</span>
                      </td>
                      <td className="py-2 pr-3 text-right text-slate-200">{t.qty}</td>
                      <td className="py-2 pr-3 text-right text-slate-300">₹{Number(t.entry_price || 0).toFixed(2)}</td>
                      <td className="py-2 pr-3 text-right text-slate-200">₹{Number(t.exit_price || 0).toFixed(2)}</td>
                      <td
                        className={`py-2 pr-3 text-right ${
                          t.gross_pnl >= 0 ? 'text-emerald-400' : 'text-red-400'
                        }`}
                      >
                        {t.gross_pnl >= 0 ? '+' : ''}
                        {fmtInr(t.gross_pnl)}
                      </td>
                      <td className="py-2 pr-3 text-right text-amber-300">{fmtInr(t.charges)}</td>
                      <td
                        className={`py-2 pr-3 text-right font-semibold ${
                          t.net_pnl >= 0 ? 'text-emerald-400' : 'text-red-400'
                        }`}
                      >
                        {t.net_pnl >= 0 ? '+' : ''}
                        {fmtInr(t.net_pnl)}
                      </td>
                      <td className="py-2 pl-3 font-sans text-slate-400">{t.reason}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </div>
      ) : tab === 'alerts' ? (
        <div className="overflow-x-auto rounded-xl border border-slate-800 bg-[#111827] p-4">
          {allAlerts.length === 0 ? (
            <p className="py-8 text-center text-xs text-slate-500">No actionable alerts recorded yet.</p>
          ) : (
            <table className="w-full text-xs">
              <thead className="border-b border-slate-800 text-[11px] uppercase text-slate-500">
                <tr>
                  <th className="py-2 text-left">Time</th>
                  <th className="py-2 text-left">Deployment</th>
                  <th className="py-2 text-left">Order</th>
                  <th className="py-2 text-right">Signal ₹</th>
                  <th className="py-2 pl-3 text-left">Status</th>
                  <th className="py-2 text-left">Note</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60 font-mono tabular-nums">
                {allAlerts.map((a) => (
                  <tr key={a.id}>
                    <td className="py-2 text-slate-400">{a.created_at_ist.slice(11, 19)}</td>
                    <td className="py-2 font-sans text-slate-200">{a.deployment_name}</td>
                    <td className="py-2">
                      <span className={a.side === 'BUY' ? 'text-emerald-400' : 'text-red-400'}>{a.side}</span> {a.qty}{' '}
                      {a.symbol}
                    </td>
                    <td className="py-2 text-right text-slate-200">{a.signal_price}</td>
                    <td className="py-2 pl-3 font-sans font-semibold text-slate-300">{a.status}</td>
                    <td className="py-2 font-sans text-slate-400">{a.note || a.reason}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      ) : (
        <div className="overflow-hidden rounded-xl border border-slate-800 bg-[#111827]">
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-left text-xs">
              <thead className="border-b border-slate-800 bg-[#0b1120] text-[11px] font-semibold uppercase tracking-wide text-slate-400">
                <tr>
                  <th className="px-4 py-3">Strategy / Instrument</th>
                  <th className="px-3 py-3 text-right">Avg. Price</th>
                  <th className="px-3 py-3 text-right">LTP</th>
                  <th className="px-3 py-3 text-right">TP</th>
                  <th className="px-3 py-3 text-right">SL</th>
                  <th className="px-3 py-3 text-right">P&amp;L</th>
                  <th className="px-3 py-3 text-right">Net Change</th>
                  <th className="px-3 py-3">Status / Mode</th>
                  <th className="px-4 py-3 text-right">Controls / Log</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/70">
                {filtered.length === 0 ? (
                  <tr>
                    <td colSpan={9} className="px-6 py-16 text-center">
                      <div className="mx-auto max-w-sm space-y-2.5">
                        <p className="text-sm font-semibold text-slate-200">No Strategies Deployed</p>
                        <p className="text-xs text-slate-400">
                          Backtest a strategy in Discover Strategies or Create Strategy, then click Notification Based Trading to take it live.
                        </p>
                        <div className="pt-2">
                          <button
                            type="button"
                            onClick={onGoToStrategies}
                            className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg bg-sky-500 px-4 text-xs font-semibold text-slate-950 hover:bg-sky-400"
                          >
                            Go to Discover Strategies
                          </button>
                        </div>
                      </div>
                    </td>
                  </tr>
                ) : (
                  filtered.map((d: DeploymentRecord) => {
                    const primaryPos = d.positions?.[0];
                    const isLogOpen = expandedLogId === d.id;
                    const primaryStop = primaryPos?.active_stop;
                    const primarySteps = primaryPos?.trail_steps ?? -1;
                    const stepTrailLabel =
                      (d.trail_trigger_pct ?? 0) > 0
                        ? `Trail +${d.trail_trigger_pct}% / ${d.trail_step_pct ?? 0.1}%`
                        : '';
                    const isIntradayTf = !['1day', '1week', '1month'].includes((d.timeframe || '').toLowerCase());
                    return (
                      <tr key={d.id} className="align-top hover:bg-slate-800/35">
                        <td className="px-4 py-3">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="font-semibold text-slate-100">{d.name}</span>
                            {d.side && (
                              <span className="font-mono text-[10px] font-semibold uppercase text-slate-400">
                                {d.side === 'BOTH'
                                  ? d.short_intraday_only && !isIntradayTf
                                    ? 'LONG ONLY (1D+)'
                                    : 'LONG / SHORT'
                                  : d.side}
                              </span>
                            )}
                          </div>
                          <div className="mt-0.5 font-mono text-[11px] text-slate-400">
                            {d.symbols.slice(0, 4).join(', ')}
                            {d.symbols.length > 4 ? ` +${d.symbols.length - 4}` : ''} · {d.timeframe} ·{' '}
                            {d.allocation_mode === 'fixed_capital' && d.capital_per_trade
                              ? `Fixed ${fmtInr(d.capital_per_trade)} (Max ${d.max_open_positions ?? 5})`
                              : d.strategy_mode}
                            {isIntradayTf && d.intraday_square_off_time
                              ? ` · Sq-Off ${d.intraday_square_off_time} Open`
                              : ''}
                          </div>
                          {isLogOpen && (
                            <div className="mt-2.5 space-y-1 rounded-lg border border-slate-800 bg-[#0b1120] p-2.5 font-mono text-[11px] text-slate-300">
                              <div>
                                Capital: {fmtInr(d.initial_capital)} · Equity: {fmtInr(d.equity)} · Charges:{' '}
                                {fmtInr(d.total_charges)}
                                {stepTrailLabel ? ` · ${stepTrailLabel}` : ''}
                              </div>
                              {d.last_note && <div className="text-slate-400">Note: {d.last_note}</div>}
                              {d.positions.length > 0 && (
                                <div className="space-y-0.5 pt-1">
                                  {d.positions.map((p) => {
                                    const pSide = p.side || (p.qty < 0 ? 'SHORT' : 'LONG');
                                    const pSteps = p.trail_steps ?? -1;
                                    const stopTag =
                                      pSteps === 0
                                        ? 'BE'
                                        : pSteps > 0
                                          ? `TRAIL +${(pSteps * (d.trail_step_pct || 0.1)).toFixed(1)}%`
                                          : 'INIT SL';
                                    return (
                                      <div key={p.symbol} className="text-sky-300">
                                        <span className={pSide === 'SHORT' ? 'text-red-400' : 'text-emerald-400'}>
                                          {pSide}
                                        </span>{' '}
                                        {p.symbol} × {Math.abs(p.qty)} @ ₹{p.entry_price.toFixed(2)} (LTP ₹
                                        {p.last_price.toFixed(2)})
                                        {p.active_stop != null && (
                                          <span className={pSteps >= 0 ? ' text-amber-300' : ' text-slate-400'}>
                                            {' '}
                                            · Active SL ₹{p.active_stop.toFixed(2)} ({stopTag})
                                          </span>
                                        )}
                                        {d.exec_mode === 'live_auto' && (
                                          <span
                                            className={
                                              p.broker_stop_order_id && p.broker_stop_status !== 'FAILED'
                                                ? ' ml-1.5 rounded border border-emerald-700/60 bg-emerald-950/30 px-1.5 py-0.5 text-[10px] text-emerald-300'
                                                : ' ml-1.5 rounded border border-red-700/60 bg-red-950/30 px-1.5 py-0.5 text-[10px] text-red-300'
                                            }
                                          >
                                            {p.broker_stop_order_id && p.broker_stop_status !== 'FAILED'
                                              ? `Broker SL ${p.broker_stop_trigger_price ? `₹${Number(p.broker_stop_trigger_price).toFixed(2)}` : p.broker_stop_order_id}`
                                              : 'UNPROTECTED (No Broker SL)'}
                                          </span>
                                        )}
                                      </div>
                                    );
                                  })}
                                </div>
                              )}
                              {(d.orders || []).length > 0 && (
                                <div className="space-y-0.5 border-t border-slate-800/80 pt-1.5">
                                  <div className="text-[10px] font-semibold uppercase tracking-wider text-slate-500">
                                    Recent Orders ({(d.orders || []).length})
                                  </div>
                                  {(d.orders || []).slice(0, 15).map((o) => (
                                    <div key={o.client_order_id} className="text-slate-300">
                                      {fmtIstTime(o.updated_at_ist || o.created_at_ist)}{' '}
                                      <span
                                        className={
                                          o.side === 'BUY' || o.side === 'COVER' ? 'text-emerald-400' : 'text-red-400'
                                        }
                                      >
                                        {o.side}
                                      </span>{' '}
                                      {o.symbol} × {o.filled_quantity ?? o.quantity ?? 0} @ ₹
                                      {Number(o.average_fill_price ?? o.avg_price ?? o.limit_price ?? 0).toFixed(2)} ·{' '}
                                      {o.status}
                                      {o.reason ? ` · ${o.reason}` : ''}
                                    </div>
                                  ))}
                                </div>
                              )}
                              {d.trades.length > 0 && (
                                <div className="space-y-0.5 border-t border-slate-800/80 pt-1.5">
                                  <div className="text-[10px] font-semibold uppercase tracking-wider text-slate-500">
                                    Recent Closed Trades ({d.trades.length})
                                  </div>
                                  {d.trades.slice(0, 15).map((t) => (
                                    <div key={t.id} className="text-slate-400">
                                      {fmtIstTime(t.executed_at_ist)} {t.side} {t.symbol} × {t.qty} (₹
                                      {Number(t.entry_price || 0).toFixed(2)} → ₹{Number(t.exit_price || 0).toFixed(2)}) ·{' '}
                                      {t.reason} ·{' '}
                                      <span className={t.net_pnl >= 0 ? 'text-emerald-400' : 'text-red-400'}>
                                        {t.net_pnl >= 0 ? '+' : ''}
                                        {fmtInr(t.net_pnl)}
                                      </span>
                                    </div>
                                  ))}
                                </div>
                              )}
                            </div>
                          )}
                        </td>
                        <td className="px-3 py-3 text-right font-mono text-slate-300 tabular-nums">
                          {primaryPos ? (
                            <div>
                              <div>₹{primaryPos.entry_price.toFixed(2)}</div>
                              <div
                                className={`text-[10px] font-semibold ${
                                  primaryPos.qty < 0 ? 'text-red-400' : 'text-emerald-400'
                                }`}
                              >
                                {primaryPos.side || (primaryPos.qty < 0 ? 'SHORT' : 'LONG')} × {Math.abs(primaryPos.qty)}
                              </div>
                            </div>
                          ) : (
                            '—'
                          )}
                        </td>
                        <td className="px-3 py-3 text-right font-mono text-slate-100 tabular-nums">
                          {primaryPos ? `₹${primaryPos.last_price.toFixed(2)}` : '—'}
                        </td>
                        <td className="px-3 py-3 text-right font-mono text-emerald-400 tabular-nums">
                          {d.take_profit_pct}%
                        </td>
                        <td className="px-3 py-3 text-right font-mono tabular-nums">
                          {primaryPos && primaryStop != null ? (
                            <div>
                              <div className={primarySteps >= 0 ? 'text-amber-300' : 'text-red-400'}>
                                ₹{primaryStop.toFixed(2)}
                              </div>
                              <div className="text-[10px] text-slate-400">
                                {primarySteps === 0
                                  ? 'BE (0.0%)'
                                  : primarySteps > 0
                                    ? `TRAIL +${(primarySteps * (d.trail_step_pct || 0.1)).toFixed(1)}%`
                                    : `INIT -${d.stop_loss_pct}%`}
                              </div>
                            </div>
                          ) : (
                            <div>
                              <div className="text-red-400">{d.stop_loss_pct}%</div>
                              {stepTrailLabel && (
                                <div className="text-[10px] text-amber-300/90">
                                  BE +{d.trail_trigger_pct}% · {d.trail_step_pct}%
                                </div>
                              )}
                            </div>
                          )}
                        </td>
                        <td
                          className={`px-3 py-3 text-right font-mono font-semibold tabular-nums ${
                            d.net_pnl >= 0 ? 'text-emerald-400' : 'text-red-400'
                          }`}
                        >
                          {d.net_pnl >= 0 ? '+' : ''}
                          {fmtInr(d.net_pnl)}
                        </td>
                        <td
                          className={`px-3 py-3 text-right font-mono font-semibold tabular-nums ${
                            d.return_pct >= 0 ? 'text-emerald-400' : 'text-red-400'
                          }`}
                        >
                          {d.return_pct >= 0 ? '+' : ''}
                          {d.return_pct.toFixed(2)}%
                        </td>
                        <td className="px-3 py-3 font-mono text-[11px]">
                          <div
                            className={
                              d.status === 'RUNNING'
                                ? 'font-semibold text-emerald-400'
                                : d.status === 'PAUSED_PROTECTING'
                                  ? 'font-semibold text-amber-300'
                                  : d.status === 'PAUSED'
                                    ? 'font-semibold text-amber-400'
                                    : 'text-slate-400'
                            }
                          >
                            {d.status === 'PAUSED_PROTECTING' ? 'PAUSED (SL/TP ACTIVE)' : d.status}
                          </div>
                          <div className="text-[10px] text-slate-500">
                            {d.exec_mode === 'live_alert'
                              ? '1-Click Alerts'
                              : d.exec_mode === 'live_auto'
                                ? 'Gated Auto'
                                : 'Paper'}{' '}
                            · {d.evaluation_mode === 'intrabar' ? 'Intrabar' : 'Candle Close'}
                          </div>
                          <div className="text-[10px] text-slate-600">
                            {d.exchange || 'NSE'} · {d.product || 'MIS'}
                          </div>
                        </td>
                        <td className="px-4 py-3 text-right">
                          <div className="inline-flex items-center gap-1">
                            {d.status === 'RUNNING' ? (
                              <button
                                type="button"
                                disabled={busyId === d.id}
                                onClick={() => void handleControl(d.id, 'pause')}
                                title="Pause new entries (keeps SL/TP active for open positions)"
                                className="rounded border border-slate-700 p-1.5 text-slate-300 hover:border-amber-400"
                              >
                                <Pause className="h-3.5 w-3.5" />
                              </button>
                            ) : d.status === 'PAUSED' || d.status === 'PAUSED_PROTECTING' ? (
                              <button
                                type="button"
                                disabled={busyId === d.id}
                                onClick={() => void handleControl(d.id, 'resume')}
                                title="Resume"
                                className="rounded border border-sky-700/70 p-1.5 text-sky-300 hover:border-sky-400"
                              >
                                <Play className="h-3.5 w-3.5" />
                              </button>
                            ) : null}
                            {d.open_positions_count > 0 && (
                              <button
                                type="button"
                                disabled={busyId === d.id}
                                onClick={() => void handleControl(d.id, 'square_off')}
                                title="Square-off positions"
                                className="rounded border border-amber-700/70 p-1.5 text-amber-300 hover:border-amber-400"
                              >
                                <LogOut className="h-3.5 w-3.5" />
                              </button>
                            )}
                            {d.status !== 'STOPPED' && (
                              <button
                                type="button"
                                disabled={busyId === d.id}
                                onClick={() => void handleControl(d.id, 'stop')}
                                title="Stop deployment"
                                className="rounded border border-red-800/70 p-1.5 text-red-400 hover:border-red-500"
                              >
                                <Square className="h-3.5 w-3.5" />
                              </button>
                            )}
                            <button
                              type="button"
                              onClick={() => setExpandedLogId(isLogOpen ? null : d.id)}
                              className="rounded border border-slate-700 px-2 py-1 text-[11px] font-medium text-sky-300 hover:border-sky-400"
                            >
                              {isLogOpen ? 'Hide' : 'Log'}
                            </button>
                            <button
                              type="button"
                              disabled={busyId === d.id}
                              onClick={() => void handleControl(d.id, 'delete')}
                              title="Remove deployment"
                              className="rounded border border-slate-800 p-1.5 text-slate-500 hover:text-red-400"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </div>
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Always-Visible Trade List & Order Book Panel for Active Strategy Tab (All / Paper / Alerts / Auto) */}
      {(tab === 'all' || tab === 'paper' || tab === 'live_alert' || tab === 'live_auto') && (
        <section className="overflow-hidden rounded-xl border border-slate-800 bg-[#111827]">
          <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800 bg-[#0b1120] px-4 py-3">
            <div className="flex items-center gap-2">
              <BookOpen className="h-4 w-4 text-sky-400" />
              <h2 className="text-sm font-semibold text-slate-100">
                {bookScopeLabel} — Order Book &amp; Trade List
              </h2>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <div className="flex flex-wrap items-center gap-1 rounded-lg border border-slate-800 bg-[#111827] p-1 text-xs">
                {(
                  [
                    [
                      'orders',
                      tab === 'all' && totalOrdersCount > scopedOrders.length
                        ? `Order Book (${scopedOrders.length} of ${totalOrdersCount})`
                        : `Order Book (${scopedOrders.length})`,
                    ],
                    ['positions', `Open Positions (${scopedPositions.length})`],
                    [
                      'trades',
                      tab === 'all' && totalTradesCount > scopedTrades.length
                        ? `Closed Trades (${scopedTrades.length} of ${totalTradesCount})`
                        : `Closed Trades (${scopedTrades.length})`,
                    ],
                  ] as const
                ).map(([subId, subLabel]) => (
                  <button
                    key={subId}
                    type="button"
                    onClick={() => setBookSubTab(subId)}
                    className={`rounded-md px-3 py-1 font-semibold transition-colors ${
                      bookSubTab === subId ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200'
                    }`}
                  >
                    {subLabel}
                  </button>
                ))}
              </div>
              {bookSubTab === 'trades' ? (
                <button
                  type="button"
                  disabled={scopedTrades.length === 0}
                  onClick={() => handleDownloadTradeListCsv(scopedTrades, tab)}
                  className="inline-flex min-h-[32px] items-center gap-1.5 rounded-lg border border-slate-700 bg-[#111827] px-3 text-xs font-semibold text-slate-200 hover:border-sky-400 hover:text-sky-300 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  <Download className="h-3.5 w-3.5" />
                  <span>Download CSV</span>
                </button>
              ) : (
                <button
                  type="button"
                  disabled={scopedOrders.length === 0}
                  onClick={() =>
                    void handleDownloadOrderBookCsv(
                      scopedOrders,
                      tab === 'paper' || tab === 'live_alert' || tab === 'live_auto' ? tab : 'all'
                    )
                  }
                  className="inline-flex min-h-[32px] items-center gap-1.5 rounded-lg border border-slate-700 bg-[#111827] px-3 text-xs font-semibold text-slate-200 hover:border-sky-400 hover:text-sky-300 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  <Download className="h-3.5 w-3.5" />
                  <span>Download Order Book CSV</span>
                </button>
              )}
            </div>
          </div>

          <div className="overflow-x-auto p-4">
            {bookSubTab === 'orders' ? (
              scopedOrders.length === 0 ? (
                <p className="py-6 text-center text-xs text-slate-500">
                  No {tab === 'paper' ? 'paper ' : ''}orders executed yet. As soon as a running strategy enters or exits a trade, every order fill appears here in real time.
                </p>
              ) : (
                <table className="w-full text-xs">
                  <thead className="border-b border-slate-800 text-[11px] uppercase text-slate-500">
                    <tr>
                      <th className="py-2 text-left">Time (IST)</th>
                      <th className="py-2 text-left">Strategy</th>
                      <th className="py-2 text-left">Symbol</th>
                      <th className="py-2 text-left">Side / Product</th>
                      <th className="py-2 text-right">Filled / Qty</th>
                      <th className="py-2 text-right">Fill Price ₹</th>
                      <th className="py-2 pl-3 text-left">Status</th>
                      <th className="py-2 text-left">Reason / Order ID</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/60 font-mono tabular-nums">
                    {scopedOrders.map((o) => {
                      const st = (o.status || '').toUpperCase();
                      const totalQty = Number(o.quantity ?? o.qty ?? 0);
                      const filledQty = Number(o.filled_quantity ?? o.filled_qty ?? 0);
                      const avgPx = Number(o.average_fill_price ?? o.avg_price ?? o.limit_price ?? 0);
                      const stratLabel =
                        o.deployment_name || depNameById.get(o.deployment_id)?.name || o.deployment_id || '—';
                      return (
                        <tr key={o.client_order_id} className="hover:bg-slate-800/30">
                          <td className="py-2 pr-3 text-[11px] text-slate-400 whitespace-nowrap">
                            {fmtIstTime(o.updated_at_ist || o.created_at_ist)}
                          </td>
                          <td className="py-2 pr-3 font-sans text-slate-200">{stratLabel}</td>
                          <td className="py-2 pr-3 font-semibold text-slate-100">
                            {o.symbol} <span className="font-normal text-slate-500">({o.exchange})</span>
                          </td>
                          <td className="py-2 pr-3">
                            <span
                              className={
                                o.side === 'BUY' || o.side === 'COVER'
                                  ? 'font-semibold text-emerald-400'
                                  : 'font-semibold text-red-400'
                              }
                            >
                              {o.side}
                            </span>{' '}
                            <span className="text-slate-400">{o.product}</span>
                          </td>
                          <td className="py-2 pr-3 text-right text-slate-200">
                            {filledQty} / {totalQty}
                          </td>
                          <td className="py-2 pr-3 text-right text-slate-100">
                            {avgPx > 0 ? `₹${avgPx.toFixed(2)}` : '—'}
                          </td>
                          <td className="py-2 pl-3 pr-3 font-sans">
                            <span
                              className={`inline-block rounded border px-2 py-0.5 text-[11px] font-semibold ${
                                st === 'FILLED'
                                  ? 'border-emerald-700/70 bg-emerald-950/40 text-emerald-300'
                                  : st === 'REJECTED' || st === 'CANCELLED'
                                    ? 'border-red-800/70 bg-red-950/40 text-red-300'
                                    : 'border-sky-700/70 bg-sky-950/40 text-sky-300'
                              }`}
                            >
                              {st || 'UNKNOWN'}
                            </span>
                          </td>
                          <td className="py-2 font-sans text-slate-400">
                            <div>{o.rejection_reason || o.reason || '—'}</div>
                            <div className="font-mono text-[10px] text-slate-500">
                              {o.broker_order_id || o.client_order_id}
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )
            ) : bookSubTab === 'positions' ? (
              scopedPositions.length === 0 ? (
                <p className="py-6 text-center text-xs text-slate-500">
                  No open {tab === 'paper' ? 'paper ' : ''}positions right now.
                </p>
              ) : (
                <table className="w-full text-xs">
                  <thead className="border-b border-slate-800 text-[11px] uppercase text-slate-500">
                    <tr>
                      <th className="py-2 text-left">Entry (IST)</th>
                      <th className="py-2 text-left">Strategy</th>
                      <th className="py-2 text-left">Symbol</th>
                      <th className="py-2 text-left">Side</th>
                      <th className="py-2 text-right">Qty</th>
                      <th className="py-2 text-right">Entry ₹</th>
                      <th className="py-2 text-right">LTP ₹</th>
                      <th className="py-2 text-right">Active SL</th>
                      <th className="py-2 text-right">Unrealized P&amp;L</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/60 font-mono tabular-nums">
                    {scopedPositions.map((p) => {
                      const stopTag =
                        p.trailSteps === 0
                          ? 'BE'
                          : p.trailSteps > 0
                            ? `TRAIL +${(p.trailSteps * p.trailStepPct).toFixed(1)}%`
                            : `INIT -${p.stopLossPct}%`;
                      return (
                        <tr key={`${p.deploymentId}:${p.symbol}`} className="hover:bg-slate-800/30">
                          <td className="py-2 pr-3 text-[11px] text-slate-400 whitespace-nowrap">
                            {fmtIstTime(p.entryAtIst)}
                          </td>
                          <td className="py-2 pr-3 font-sans text-slate-200">{p.deploymentName}</td>
                          <td className="py-2 pr-3 font-semibold text-slate-100">{p.symbol}</td>
                          <td className="py-2 pr-3">
                            <span
                              className={
                                p.side === 'SHORT'
                                  ? 'font-semibold text-red-400'
                                  : 'font-semibold text-emerald-400'
                              }
                            >
                              {p.side}
                            </span>
                          </td>
                          <td className="py-2 pr-3 text-right text-slate-200">{p.qty}</td>
                          <td className="py-2 pr-3 text-right text-slate-300">₹{p.entryPrice.toFixed(2)}</td>
                          <td className="py-2 pr-3 text-right text-slate-100">₹{p.lastPrice.toFixed(2)}</td>
                          <td className="py-2 pr-3 text-right">
                            {p.activeStop != null ? (
                              <span className={p.trailSteps >= 0 ? 'text-amber-300' : 'text-red-400'}>
                                ₹{p.activeStop.toFixed(2)}{' '}
                                <span className="text-[10px] text-slate-500">({stopTag})</span>
                              </span>
                            ) : (
                              '—'
                            )}
                          </td>
                          <td
                            className={`py-2 text-right font-semibold ${
                              p.unrealizedPnl >= 0 ? 'text-emerald-400' : 'text-red-400'
                            }`}
                          >
                            {p.unrealizedPnl >= 0 ? '+' : ''}
                            {fmtInr(p.unrealizedPnl)}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )
            ) : scopedTrades.length === 0 ? (
              <p className="py-6 text-center text-xs text-slate-500">
                No closed {tab === 'paper' ? 'paper ' : ''}trades yet. Completed trades with net P&amp;L and exit reason appear here once a position closes.
              </p>
            ) : (
              <table className="w-full text-xs">
                <thead className="border-b border-slate-800 text-[11px] uppercase text-slate-500">
                  <tr>
                    <th className="py-2 text-left">Closed (IST)</th>
                    <th className="py-2 text-left">Strategy</th>
                    <th className="py-2 text-left">Symbol</th>
                    <th className="py-2 text-left">Exit Leg</th>
                    <th className="py-2 text-right">Qty</th>
                    <th className="py-2 text-right">Entry ₹</th>
                    <th className="py-2 text-right">Exit ₹</th>
                    <th className="py-2 text-right">Charges</th>
                    <th className="py-2 text-right">Net P&amp;L</th>
                    <th className="py-2 pl-3 text-left">Reason</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60 font-mono tabular-nums">
                  {scopedTrades.map((t) => (
                    <tr key={t.id} className="hover:bg-slate-800/30">
                      <td className="py-2 pr-3 text-[11px] text-slate-400 whitespace-nowrap">
                        {fmtIstTime(t.executed_at_ist)}
                      </td>
                      <td className="py-2 pr-3 font-sans text-slate-200">
                        {t.deployment_name || t.deployment_id || '—'}
                      </td>
                      <td className="py-2 pr-3 font-semibold text-slate-100">{t.symbol}</td>
                      <td className="py-2 pr-3">
                        <span className={t.side === 'COVER' ? 'text-amber-300' : 'text-sky-300'}>{t.side}</span>
                      </td>
                      <td className="py-2 pr-3 text-right text-slate-200">{t.qty}</td>
                      <td className="py-2 pr-3 text-right text-slate-300">₹{Number(t.entry_price || 0).toFixed(2)}</td>
                      <td className="py-2 pr-3 text-right text-slate-200">₹{Number(t.exit_price || 0).toFixed(2)}</td>
                      <td className="py-2 pr-3 text-right text-amber-300">{fmtInr(t.charges)}</td>
                      <td
                        className={`py-2 pr-3 text-right font-semibold ${
                          t.net_pnl >= 0 ? 'text-emerald-400' : 'text-red-400'
                        }`}
                      >
                        {t.net_pnl >= 0 ? '+' : ''}
                        {fmtInr(t.net_pnl)}
                      </td>
                      <td className="py-2 pl-3 font-sans text-slate-400">{t.reason}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </section>
      )}
    </div>
  );
}
