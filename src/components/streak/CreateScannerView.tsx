import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { apiFetch, createAuthenticatedWebSocket } from '../../utils/authClient';
import {
  BarChart3,
  Bell,
  Calendar,
  Compass,
  FolderOpen,
  Play,
  Radio,
  RefreshCw,
  Save,
  Square,
  Trash2,
  X,
} from 'lucide-react';
import type { QuickOrderTarget } from './QuickOrderModal';
import { ScannerResultsTable } from './ScannerResultsTable';
import { SRValidationLab } from './SRValidationLab';
import { StreakConditionBuilder, type BuilderEngineMode } from './StreakConditionBuilder';
import type {
  DataAdjustmentSummary,
  ScannerColumnSpec,
  ScannerDraftPreset,
  ScannerResultRow,
  StreakMetaPayload,
  VisualConditionGroup,
  VisualRuleDef,
} from './types';

interface CreateScannerViewProps {
  meta: StreakMetaPayload;
  draft: ScannerDraftPreset | null;
  onRefreshMeta: () => void;
  onNavigateDiscover: () => void;
  onNavigateAlerts: () => void;
  onQuickOrder: (target: QuickOrderTarget) => void;
  onOpenChart: (symbol: string) => void;
}

const DEFAULT_GROUP: VisualConditionGroup = {
  logic: 'AND',
  conditions: [
    {
      left: { type: 'close', offset: 0 },
      operator: '>',
      right: { type: 'ema', period: 20, offset: 0 },
      enabled: true,
      timeframe: '1day',
    },
  ],
};

const TIMEFRAME_OPTIONS = [
  { id: '1minute', label: '1 Minute' },
  { id: '5minute', label: '5 Minutes' },
  { id: '15minute', label: '15 Minutes' },
  { id: '60minute', label: '1 Hour' },
  { id: '1day', label: '1 Day' },
];

export function CreateScannerView({
  meta,
  draft,
  onRefreshMeta,
  onNavigateDiscover,
  onNavigateAlerts,
  onQuickOrder,
  onOpenChart,
}: CreateScannerViewProps) {
  const [ruleId, setRuleId] = useState<string | undefined>(undefined);
  const [name, setName] = useState('Untitled Scanner');
  const [description, setDescription] = useState('');
  const [mode, setMode] = useState<BuilderEngineMode>('basic');
  const [scanOnKey, setScanOnKey] = useState('universe:DEFAULT_WATCHLIST');
  const [customSymbolsText, setCustomSymbolsText] = useState('');
  const [chartType, setChartType] = useState<'candlestick' | 'heikin_ashi'>('candlestick');
  const [timeframe, setTimeframe] = useState('1day');

  // Addition #2: Live/Latest vs Historical As-of Date & Time (IST)
  const [scanDateMode, setScanDateMode] = useState<'latest' | 'as_of'>('latest');
  const [asOfDate, setAsOfDate] = useState(() =>
    new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kolkata' }).format(new Date())
  );
  const [asOfTime, setAsOfTime] = useState('');
  const [indicatorBackend, setIndicatorBackend] = useState('builtin');

  // Visual conditions state
  const [group, setGroup] = useState<VisualConditionGroup>(DEFAULT_GROUP);

  // Addition #1: Python (.py) screen state
  const [selectedPythonId, setSelectedPythonId] = useState(meta.screens?.[0]?.id || 'support_resistance');
  const [pythonParams, setPythonParams] = useState<Record<string, unknown>>({});
  const [mtfTimeframes, setMtfTimeframes] = useState<string[]>(['5m', '15m', '1h', '1d', '1w']);
  const [segmentMode, setSegmentMode] = useState<'EQ' | 'FUT' | 'EQ+FUT'>('EQ');
  const [scanExchanges, setScanExchanges] = useState<string[]>(['NSE']);
  const [optionsNotice, setOptionsNotice] = useState('');
  const [showSrValidationLab, setShowSrValidationLab] = useState(false);

  // Results & Execution
  const [rows, setRows] = useState<ScannerResultRow[]>([]);
  const [columns, setColumns] = useState<ScannerColumnSpec[]>([]);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [exportingPy, setExportingPy] = useState(false);
  const [syncingNse, setSyncingNse] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [scannedAt, setScannedAt] = useState('');
  const [evaluatedBarTs, setEvaluatedBarTs] = useState('');
  const [totalScanned, setTotalScanned] = useState<number | undefined>(undefined);
  const [dataAdjustment, setDataAdjustment] = useState<DataAdjustmentSummary | null>(null);
  const scanSeqRef = useRef(0);

  // Live WS state
  const [liveSessionId, setLiveSessionId] = useState<string | null>(null);
  const liveSessionIdRef = useRef<string | null>(null);
  const [liveTickCount, setLiveTickCount] = useState(0);
  const [liveStatusText, setLiveStatusText] = useState('');
  const wsRef = useRef<WebSocket | null>(null);

  // Modals
  const [myScannersOpen, setMyScannersOpen] = useState(false);
  const [alertModalOpen, setAlertModalOpen] = useState(false);
  const [alertTargetKey, setAlertTargetKey] = useState('universe:DEFAULT_WATCHLIST');
  const [alertCustomSymbols, setAlertCustomSymbols] = useState('');
  const [alertTimeframe, setAlertTimeframe] = useState('1day');
  const [alertFreqSec, setAlertFreqSec] = useState(300);
  const [alertBusy, setAlertBusy] = useState(false);
  const [alertFeedback, setAlertFeedback] = useState('');

  // Load draft preset when navigated from Discover Scanners / Copy / My Scanners
  useEffect(() => {
    if (!draft) return;
    setMode(draft.mode || 'basic');
    setName(draft.name || draft.rule?.name || 'Untitled Scanner');
    setDescription(draft.description || draft.rule?.description || '');
    setTimeframe(draft.timeframe || draft.rule?.timeframe || '1day');
    setChartType(draft.chartType || draft.rule?.chart_type || 'candlestick');
    if (draft.basketId) {
      setScanOnKey(`basket:${draft.basketId}`);
    } else if (draft.universe || draft.rule?.universe) {
      setScanOnKey(`universe:${draft.universe || draft.rule?.universe}`);
    }
    if (draft.rule) {
      setRuleId(draft.isCopy ? undefined : draft.rule.id);
      setGroup(
        draft.rule.entry?.conditions?.length
          ? JSON.parse(JSON.stringify(draft.rule.entry))
          : DEFAULT_GROUP
      );
    } else {
      setRuleId(undefined);
    }
    if (draft.pythonScreenId) {
      setSelectedPythonId(draft.pythonScreenId);
    }
  }, [draft]);

  // Populate default params when Python screen changes
  useEffect(() => {
    const spec = (meta.screens || []).find((s) => s.id === selectedPythonId);
    if (!spec?.params) return;
    const defaults: Record<string, unknown> = {};
    for (const p of spec.params) {
      defaults[p.name] = p.default;
    }
    setPythonParams(defaults);
  }, [selectedPythonId, meta.screens]);

  const stopLiveWs = useCallback(async () => {
    if (wsRef.current) {
      try {
        wsRef.current.close();
      } catch {
        // ignore
      }
      wsRef.current = null;
    }
    if (liveSessionIdRef.current) {
      liveSessionIdRef.current = null;
      setLiveSessionId(null);
      setLiveStatusText('');
      await apiFetch('/api/analytics/live-screener/stop', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      }).catch(() => {});
    }
  }, []);

  useEffect(() => {
    return () => {
      if (wsRef.current) {
        try {
          wsRef.current.close();
        } catch {
          // ignore
        }
        wsRef.current = null;
      }
      if (liveSessionIdRef.current) {
        liveSessionIdRef.current = null;
        void apiFetch('/api/analytics/live-screener/stop', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({}),
        }).catch(() => {});
      }
    };
  }, []);

  const buildScanTarget = () => {
    if (scanOnKey === 'custom') {
      const syms = customSymbolsText
        .split(/[\s,]+/)
        .map((s) => s.trim().toUpperCase())
        .filter(Boolean);
      return { universe: 'custom', symbols: syms, basket_id: undefined };
    }
    if (scanOnKey.startsWith('basket:')) {
      return { universe: 'DEFAULT_WATCHLIST', symbols: undefined, basket_id: scanOnKey.slice(7) };
    }
    return { universe: scanOnKey.replace(/^universe:/, '') || 'DEFAULT_WATCHLIST', symbols: undefined, basket_id: undefined };
  };

  const buildVisualRuleDef = (): VisualRuleDef => ({
    id: ruleId,
    kind: 'screen',
    mode: 'visual',
    builder_mode: mode === 'advance' ? 'advance' : 'basic',
    name: name.trim() || 'Untitled Scanner',
    description: description.trim() || 'Custom visual scanner',
    universe: scanOnKey.startsWith('universe:') ? scanOnKey.slice(9) : 'DEFAULT_WATCHLIST',
    basket_id: scanOnKey.startsWith('basket:') ? scanOnKey.slice(7) : undefined,
    timeframe,
    chart_type: chartType,
    entry: group,
  });

  const handleRunScan = async () => {
    const reqSeq = ++scanSeqRef.current;
    await stopLiveWs();
    if (reqSeq !== scanSeqRef.current) return;
    setLoading(true);
    setError('');
    setNotice('');
    try {
      const target = buildScanTarget();
      if (scanOnKey === 'custom' && (!target.symbols || target.symbols.length === 0)) {
        throw new Error('Enter at least one custom symbol (e.g. RELIANCE, TCS, INFY).');
      }
      const payload: Record<string, unknown> = {
        screen_id: mode === 'python' ? selectedPythonId : ruleId ? `visual:${ruleId}` : 'visual:inline',
        universe: target.universe,
        basket_id: target.basket_id,
        symbols: target.symbols,
        exchange: scanExchanges[0] || 'NSE',
        exchanges: scanExchanges,
        segments: segmentMode === 'EQ+FUT' ? ['EQ', 'FUT'] : [segmentMode],
        timeframe,
        backend: indicatorBackend,
        as_of_date: scanDateMode === 'as_of' ? asOfDate : undefined,
        as_of_time: scanDateMode === 'as_of' && asOfTime ? asOfTime : undefined,
      };
      if (mode === 'python') {
        payload.params = pythonParams;
        const spec = (meta.screens || []).find((s) => s.id === selectedPythonId);
        if (spec?.supports_multi_timeframe || selectedPythonId === 'support_resistance') {
          payload.timeframes = mtfTimeframes;
        }
      } else {
        payload.rule_def = buildVisualRuleDef();
      }
      const res = await apiFetch('/api/analytics/screener', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const body = await res.json().catch(() => ({}));
      if (reqSeq !== scanSeqRef.current) return;
      if (!res.ok) throw new Error(body.detail || 'Scanner run failed.');
      const resRows = Array.isArray(body.results)
        ? body.results
        : Array.isArray(body.rows)
          ? body.rows
          : [];
      setRows(resRows);
      setColumns(Array.isArray(body.columns) ? body.columns : []);
      setEvaluatedBarTs(String(body.evaluated_bar_ts_ist || ''));
      setScannedAt(body.generated_at_ist || body.as_of_datetime || body.as_of_date || new Date().toISOString());
      setTotalScanned(body.total_scanned ?? body.symbols_scanned ?? body.scanned_count);
      setDataAdjustment(body.data_adjustment || null);
      setOptionsNotice(typeof body.options_excluded_notice === 'string' ? body.options_excluded_notice : '');
    } catch (err) {
      if (reqSeq !== scanSeqRef.current) return;
      setError(err instanceof Error ? err.message : 'Scan failed.');
      setRows([]);
    } finally {
      if (reqSeq === scanSeqRef.current) {
        setLoading(false);
      }
    }
  };

  const handleStartLiveWs = async () => {
    if (scanDateMode === 'as_of') {
      setScanDateMode('latest');
    }
    await stopLiveWs();
    setError('');
    setRows([]);
    setEvaluatedBarTs('');
    setLiveTickCount(0);
    setLiveStatusText('Warming up latest completed bars & connecting to Live WS...');
    try {
      const target = buildScanTarget();
      const res = await apiFetch('/api/analytics/live-screener/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          screen_id: mode === 'python' ? selectedPythonId : ruleId ? `visual:${ruleId}` : 'visual:inline',
          rule_def: mode !== 'python' ? buildVisualRuleDef() : undefined,
          params: mode === 'python' ? pythonParams : undefined,
          universe: target.universe,
          basket_id: target.basket_id,
          symbols: target.symbols,
          exchange: 'NSE',
          timeframe,
          closed_bars_only: true,
          backend: indicatorBackend,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Live WebSocket failed to start.');
      const sid = String(body.session_id || 'active');
      liveSessionIdRef.current = sid;
      setLiveSessionId(sid);
      const initRows = Array.isArray(body.results) ? body.results : Array.isArray(body.rows) ? body.rows : null;
      if (initRows) setRows(initRows);
      if (Array.isArray(body.columns)) setColumns(body.columns);
      if (body.evaluated_bar_ts_ist) setEvaluatedBarTs(String(body.evaluated_bar_ts_ist));
      if (body.last_tick_ist || body.ts_ist || body.started_at_ist) {
        setScannedAt(String(body.last_tick_ist || body.ts_ist || body.started_at_ist));
      }
      if (typeof body.evaluated_count === 'number') setTotalScanned(body.evaluated_count);

      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const ws = createAuthenticatedWebSocket(`${proto}//${window.location.host}/ws/live-screener`);
      wsRef.current = ws;
      ws.onmessage = (evt) => {
        try {
          const msg = JSON.parse(evt.data);
          const snapRows = Array.isArray(msg.results) ? msg.results : Array.isArray(msg.rows) ? msg.rows : null;
          const msgTsIst = String(
            msg.last_tick_ist || msg.ts_ist || msg.live?.last_tick_ist || msg.updated_at_ist || msg.started_at_ist || ''
          );
          if (msg.evaluated_bar_ts_ist) {
            setEvaluatedBarTs(String(msg.evaluated_bar_ts_ist));
          }
          if (Array.isArray(msg.columns) && msg.columns.length > 0) {
            setColumns(msg.columns);
          }
          if (typeof msg.evaluated_count === 'number') {
            setTotalScanned(msg.evaluated_count);
          }
          if (msg.type === 'live_screen:warmup') {
            if (snapRows) setRows(snapRows);
            if (msgTsIst) setScannedAt(msgTsIst);
            if (msg.warmup?.message) setLiveStatusText(String(msg.warmup.message));
          } else if (
            (msg.type === 'snapshot' || msg.type === 'update' || msg.type === 'live_screen:state' || msg.type === 'live_screen:snapshot') &&
            snapRows
          ) {
            if (typeof msg.live?.tick_seq === 'number') {
              setLiveTickCount(msg.live.tick_seq);
            } else if (msg.type === 'update' || msg.type === 'live_screen:state') {
              setLiveTickCount((c) => c + 1);
            }
            setRows(snapRows);
            if (msgTsIst) setScannedAt(msgTsIst);
            const feedLabel = msg.live?.active_feed || msg.active_feed || msg.provider || 'feed';
            const transportLabel = msg.live?.transport || msg.transport || msg.phase || 'streaming';
            setLiveStatusText(
              msg.phase === 'warming_up' && msg.warmup?.message
                ? String(msg.warmup.message)
                : `Live WS · ${String(feedLabel).toUpperCase()} (${transportLabel})`
            );
          } else if (msg.type === 'tick' || msg.type === 'live_screen:tick') {
            setLiveTickCount((c) => (typeof msg.tick_seq === 'number' ? msg.tick_seq : c + 1));
            if (msgTsIst) setScannedAt(msgTsIst);
            const feedLabel = msg.active_feed || 'feed';
            const transportLabel = msg.transport || 'streaming';
            setLiveStatusText(`Live WS · ${String(feedLabel).toUpperCase()} (${transportLabel})`);
            if (snapRows) {
              setRows(snapRows);
            } else if (msg.row) {
              const updated = msg.row as ScannerResultRow;
              setRows((prev) => {
                const idx = prev.findIndex((r) => r.symbol === updated.symbol);
                if (idx >= 0) {
                  const next = [...prev];
                  next[idx] = { ...next[idx], ...updated };
                  return next;
                }
                return [updated, ...prev];
              });
            }
          }
        } catch {
          // ignore
        }
      };
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Live WS failed.');
      setLiveStatusText('');
    }
  };

  const handleSaveScanner = async (): Promise<VisualRuleDef | null> => {
    if (mode === 'python') {
      setNotice('Python (.py) plugins are saved directly inside the Python code editor above.');
      return null;
    }
    setSaving(true);
    setError('');
    setNotice('');
    try {
      const ruleDef = buildVisualRuleDef();
      const res = await apiFetch('/api/streak/rules', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(ruleDef),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Could not save scanner.');
      const saved = body.rule as VisualRuleDef;
      setRuleId(saved.id);
      setNotice(`Saved "${saved.name}" to My Scanners.`);
      onRefreshMeta();
      return saved;
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Save failed.');
      return null;
    } finally {
      setSaving(false);
    }
  };

  const handleExportToPython = async () => {
    setExportingPy(true);
    setError('');
    try {
      const saved = await handleSaveScanner();
      if (!saved?.id) return;
      const res = await apiFetch('/api/streak/rules/export-python', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ rule_def: saved, save_to_disk: true }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Export to .py failed.');
      setNotice(`Exported Python screen: ${body.saved_path || body.filename || body.file || body.module_id || 'saved'}`);
      onRefreshMeta();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Export failed.');
    } finally {
      setExportingPy(false);
    }
  };

  const openAlertModal = () => {
    setAlertTargetKey(scanOnKey);
    setAlertCustomSymbols(customSymbolsText);
    setAlertTimeframe(timeframe);
    setAlertFeedback('');
    setAlertModalOpen(true);
  };

  const handleSetAlert = async () => {
    setAlertBusy(true);
    setAlertFeedback('');
    setError('');
    setNotice('');
    try {
      let universe = 'DEFAULT_WATCHLIST';
      let basketId: string | null = null;
      let symbols: string[] = [];
      if (alertTargetKey === 'custom') {
        symbols = alertCustomSymbols
          .split(/[\s,]+/)
          .map((s) => s.trim().toUpperCase())
          .filter(Boolean);
        if (symbols.length === 0) {
          throw new Error('Enter at least one stock symbol (e.g. RELIANCE, TCS, INFY).');
        }
        universe = 'CUSTOM';
      } else if (alertTargetKey.startsWith('basket:')) {
        basketId = alertTargetKey.slice(7);
        universe = 'CUSTOM';
      } else {
        universe = alertTargetKey.replace(/^universe:/, '') || 'DEFAULT_WATCHLIST';
      }

      const effTf = alertTimeframe || timeframe;
      const res = await apiFetch('/api/streak/scanners/alerts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: name.trim() || 'Untitled Scanner',
          description: description.trim() || 'Scanner alert subscription',
          mode,
          screen_id: mode === 'python' ? selectedPythonId : ruleId ? `visual:${ruleId}` : 'visual:inline',
          rule_def: mode !== 'python' ? { ...buildVisualRuleDef(), timeframe: effTf } : null,
          params: mode === 'python' ? pythonParams : {},
          universe,
          basket_id: basketId,
          symbols,
          exchange: 'NSE',
          timeframe: effTf,
          chart_type: chartType,
          frequency_sec: alertFreqSec,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Could not create scanner alert.');
      setAlertFeedback('Scanner alert live! Running initial scan and opening Scanner Alerts...');
      window.setTimeout(() => {
        setAlertModalOpen(false);
        setAlertFeedback('');
        onNavigateAlerts();
      }, 600);
    } catch (err) {
      setAlertFeedback(err instanceof Error ? err.message : 'Alert setup failed.');
    } finally {
      setAlertBusy(false);
    }
  };

  const handleSyncNse = async () => {
    setSyncingNse(true);
    try {
      await apiFetch('/api/analytics/universes/sync', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      onRefreshMeta();
      setNotice('Synced NSE Index constituents.');
    } finally {
      setSyncingNse(false);
    }
  };

  const backendOptions = useMemo(() => {
    const raw = meta.indicator_backends;
    const allowedExternal = new Set(['talib', 'pandas_ta', 'ta']);
    let extra: string[] = [];
    if (Array.isArray(raw)) {
      extra = raw.filter((k) => allowedExternal.has(k));
    } else if (raw && typeof raw === 'object') {
      extra = Object.entries(raw)
        .filter(([k, info]) => allowedExternal.has(k) && info && info.available !== false)
        .map(([k]) => k);
    }
    return ['builtin', ...extra].filter((v, i, arr) => arr.indexOf(v) === i);
  }, [meta.indicator_backends]);

  const mySavedScanners = useMemo(
    () => (meta.visual_rules || []).filter((r) => r.kind === 'screen'),
    [meta.visual_rules]
  );

  return (
    <div className="space-y-4">
      {/* Top Bar matching Streak Create_scanner_advance_8da0abb1.png */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 flex-1 items-center gap-3">
          <input
            type="text"
            value={name}
            onChange={(e) => setName(e.target.value)}
            aria-label="Scanner name"
            className="min-h-[40px] w-full max-w-md rounded-lg border border-transparent bg-transparent px-2 text-xl font-bold tracking-tight text-slate-100 hover:border-slate-700 focus:border-sky-400 focus:bg-[#111827] focus:outline-none"
          />
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => setShowSrValidationLab((v) => !v)}
            className={`inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border px-3.5 text-xs font-semibold transition-colors ${
              showSrValidationLab
                ? 'border-emerald-600/80 bg-emerald-950/40 text-emerald-300'
                : 'border-slate-700 bg-[#111827] text-slate-200 hover:border-sky-400'
            }`}
          >
            <BarChart3 className="h-3.5 w-3.5 text-emerald-400" />
            <span>{showSrValidationLab ? 'Hide S&R Validation' : 'S&R Validation Lab'}</span>
          </button>
          <button
            type="button"
            onClick={onNavigateDiscover}
            className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-slate-700 bg-[#111827] px-3.5 text-xs font-semibold text-slate-200 hover:border-sky-400"
          >
            <Compass className="h-3.5 w-3.5 text-sky-400" />
            <span>Discover</span>
          </button>
          <button
            type="button"
            onClick={() => setMyScannersOpen(true)}
            className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-sky-700/70 bg-sky-950/30 px-3.5 text-xs font-semibold text-sky-300 hover:border-sky-400"
          >
            <FolderOpen className="h-3.5 w-3.5" />
            <span>My Scanners</span>
          </button>
        </div>
      </div>

      {/* Main Split-Pane: Left Conditions Builder (5 cols) + Right Scanner Results (7 cols) */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-12">
        {/* Left Builder Card */}
        <div className="flex flex-col overflow-hidden rounded-xl border border-slate-800 bg-[#111827] xl:col-span-5">
          <div className="flex items-center justify-between border-b border-slate-800 px-5 py-3.5">
            <h3 className="text-sm font-semibold text-slate-100">Scanner Conditions</h3>
            <button
              type="button"
              onClick={() => void handleSyncNse()}
              disabled={syncingNse}
              className="inline-flex items-center gap-1 text-[11px] font-medium text-slate-400 hover:text-sky-300"
            >
              <RefreshCw className={`h-3 w-3 ${syncingNse ? 'animate-spin' : ''}`} />
              <span>Sync NSE CSV</span>
            </button>
          </div>

          <div className="flex-1 space-y-5 p-5">
            {/* Row 1: Scan On + Chart Settings */}
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <div>
                <label className="mb-1.5 block text-xs font-semibold text-slate-300">Scan On</label>
                <select
                  value={scanOnKey}
                  onChange={(e) => setScanOnKey(e.target.value)}
                  className="min-h-[38px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 text-xs font-medium text-slate-100 focus:border-sky-400 focus:outline-none"
                >
                  <optgroup label="NSE Universes">
                    {(meta.universes || []).map((u) => (
                      <option key={u.id} value={`universe:${u.id}`}>
                        {u.label} ({u.count})
                      </option>
                    ))}
                  </optgroup>
                  {(meta.baskets || []).length > 0 && (
                    <optgroup label="My Baskets">
                      {meta.baskets.map((b) => (
                        <option key={b.id} value={`basket:${b.id}`}>
                          Basket: {b.name} ({b.symbols.length})
                        </option>
                      ))}
                    </optgroup>
                  )}
                  <option value="custom">Custom Symbols...</option>
                </select>
                {scanOnKey === 'custom' && (
                  <input
                    type="text"
                    value={customSymbolsText}
                    onChange={(e) => setCustomSymbolsText(e.target.value)}
                    placeholder="RELIANCE, TCS, HDFCBANK, INFY"
                    className="mt-2 min-h-[36px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 font-mono text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                  />
                )}
              </div>

              <div>
                <label className="mb-1.5 block text-xs font-semibold text-slate-300">Chart Settings</label>
                <div className="grid grid-cols-2 gap-2">
                  <select
                    value={chartType}
                    onChange={(e) => setChartType(e.target.value as 'candlestick' | 'heikin_ashi')}
                    aria-label="Chart Type"
                    className="min-h-[38px] rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 text-xs font-medium text-slate-100 focus:border-sky-400 focus:outline-none"
                  >
                    <option value="candlestick">Candlestick</option>
                    <option value="heikin_ashi">Heikin-Ashi</option>
                  </select>
                  <select
                    value={timeframe}
                    onChange={(e) => setTimeframe(e.target.value)}
                    aria-label="Candle Timeframe"
                    className="min-h-[38px] rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 text-xs font-medium text-slate-100 focus:border-sky-400 focus:outline-none"
                  >
                    {TIMEFRAME_OPTIONS.map((t) => (
                      <option key={t.id} value={t.id}>
                        {t.label}
                      </option>
                    ))}
                  </select>
                </div>
              </div>
            </div>

            {/* Row 2: Addition #2 — Scan Date Mode (Live/Latest vs As-of Date) & Indicator Engine */}
            <div className="grid grid-cols-1 gap-3 rounded-lg border border-slate-800 bg-[#0b1120]/70 p-3 sm:grid-cols-2">
              <div>
                <label className="mb-1.5 flex items-center gap-1.5 text-[11px] font-semibold text-slate-300">
                  <Calendar className="h-3.5 w-3.5 text-sky-400" />
                  <span>Scan Evaluation Date</span>
                </label>
                <div className="flex items-center gap-1.5">
                  <div className="inline-flex rounded-md border border-slate-800 bg-[#111827] p-0.5">
                    <button
                      type="button"
                      onClick={() => setScanDateMode('latest')}
                      className={`min-h-[28px] rounded px-2.5 text-[11px] font-semibold ${
                        scanDateMode === 'latest'
                          ? 'bg-sky-500 text-slate-950'
                          : 'text-slate-400 hover:text-slate-100'
                      }`}
                    >
                      Live / Latest
                    </button>
                    <button
                      type="button"
                      onClick={() => setScanDateMode('as_of')}
                      className={`min-h-[28px] rounded px-2.5 text-[11px] font-semibold ${
                        scanDateMode === 'as_of'
                          ? 'bg-amber-400 text-slate-950'
                          : 'text-slate-400 hover:text-slate-100'
                      }`}
                    >
                      As-of Date/Time
                    </button>
                  </div>
                  {scanDateMode === 'as_of' && (
                    <div className="flex flex-1 flex-wrap items-center gap-1.5">
                      <input
                        type="date"
                        value={asOfDate}
                        onChange={(e) => setAsOfDate(e.target.value)}
                        aria-label="As-of date"
                        className="min-h-[30px] min-w-[130px] flex-1 rounded-md border border-amber-600/70 bg-[#111827] px-2 font-mono text-xs text-amber-200 focus:outline-none"
                      />
                      <input
                        type="time"
                        value={asOfTime}
                        onChange={(e) => setAsOfTime(e.target.value)}
                        aria-label="As-of time (IST)"
                        title="Optional intraday cutoff time in IST (e.g. 10:30)"
                        className="min-h-[30px] w-[108px] rounded-md border border-amber-600/70 bg-[#111827] px-2 font-mono text-xs text-amber-200 focus:outline-none"
                      />
                      {asOfTime && (
                        <button
                          type="button"
                          onClick={() => setAsOfTime('')}
                          className="min-h-[30px] rounded-md border border-slate-700 bg-[#111827] px-2 text-[10px] text-slate-400 hover:text-slate-100"
                          title="Clear time (full day EOD)"
                        >
                          EOD
                        </button>
                      )}
                    </div>
                  )}
                </div>
              </div>

              <div>
                <label className="mb-1.5 block text-[11px] font-semibold text-slate-300">
                  Indicator Engine
                </label>
                <select
                  value={indicatorBackend}
                  onChange={(e) => setIndicatorBackend(e.target.value)}
                  className="min-h-[32px] w-full rounded-md border border-slate-700 bg-[#111827] px-2.5 text-xs text-slate-200 focus:border-sky-400 focus:outline-none"
                >
                  {backendOptions.map((b) => (
                    <option key={b} value={b}>
                      {b === 'builtin'
                        ? 'Builtin (Canonical TA-Lib Parity)'
                        : `${b} (Optional Opt-In)`}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            {/* Row 2b: Market Segment (EQ / FUT / EQ+FUT) & Exchange Selector for S&R Multi-TF Screening */}
            {mode === 'python' && selectedPythonId === 'support_resistance' && (
              <div className="space-y-2 rounded-lg border border-slate-800 bg-[#0b1120]/70 p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <div className="text-[11px] font-semibold text-slate-300">Market Segment &amp; Exchanges</div>
                    <div className="text-[10px] text-slate-500">
                      Option premiums (CE/PE/OPT) are excluded; screen spot equities or active NSE/BSE futures contracts.
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <div className="inline-flex rounded-md border border-slate-800 bg-[#111827] p-0.5">
                      {(['EQ', 'FUT', 'EQ+FUT'] as const).map((seg) => (
                        <button
                          key={seg}
                          type="button"
                          onClick={() => setSegmentMode(seg)}
                          className={`min-h-[26px] rounded px-2.5 font-mono text-[11px] font-semibold ${
                            segmentMode === seg
                              ? 'bg-sky-500 text-slate-950'
                              : 'text-slate-400 hover:text-slate-100'
                          }`}
                        >
                          {seg}
                        </button>
                      ))}
                    </div>
                    <div className="flex items-center gap-1">
                      {(['NSE', 'BSE'] as const).map((ex) => {
                        const active = scanExchanges.includes(ex);
                        return (
                          <button
                            key={ex}
                            type="button"
                            onClick={() => {
                              const next = active
                                ? scanExchanges.filter((x) => x !== ex)
                                : [...scanExchanges, ex];
                              setScanExchanges(next.length > 0 ? next : ['NSE']);
                            }}
                            className={`min-h-[26px] rounded border px-2 font-mono text-[11px] font-semibold ${
                              active
                                ? 'border-sky-500/70 bg-sky-500/15 text-sky-300'
                                : 'border-slate-700 bg-[#111827] text-slate-400 hover:text-slate-200'
                            }`}
                          >
                            {ex}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                </div>
              </div>
            )}

            {/* Row 3: Addition #1 — Basic / Advance / Python (.py) Condition Builder */}
            <div className="border-t border-slate-800 pt-4">
              <StreakConditionBuilder
                kind="screen"
                mode={mode}
                onModeChange={setMode}
                group={group}
                onGroupChange={setGroup}
                defaultTimeframe={timeframe}
                operands={meta.visual_operands}
                operators={meta.visual_operators}
                pythonPlugins={meta.screens || []}
                selectedPythonId={selectedPythonId}
                onSelectPythonId={setSelectedPythonId}
                pythonParams={pythonParams}
                onPythonParamsChange={setPythonParams}
                mtfTimeframes={mtfTimeframes}
                onMtfTimeframesChange={setMtfTimeframes}
                onRefreshPlugins={onRefreshMeta}
                onExportVisualToPython={handleExportToPython}
                exportingPython={exportingPy}
              />
            </div>

            {notice && (
              <div className="rounded-lg border border-emerald-800/70 bg-emerald-950/40 px-3.5 py-2 text-xs text-emerald-200">
                {notice}
              </div>
            )}
          </div>

          {/* Bottom Action Bar matching Streak Create Scanner */}
          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-800 bg-[#0b1120]/80 px-5 py-3.5">
            <button
              type="button"
              onClick={openAlertModal}
              className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-slate-700 bg-[#111827] px-3 text-xs font-semibold text-slate-200 hover:border-sky-400"
            >
              <Bell className="h-3.5 w-3.5 text-sky-400" />
              <span>Set Alerts</span>
            </button>

            <div className="flex flex-wrap items-center gap-2">
              {mode !== 'python' && (
                <button
                  type="button"
                  onClick={() => void handleSaveScanner()}
                  disabled={saving}
                  className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-sky-700/70 bg-sky-950/30 px-4 text-xs font-semibold text-sky-300 hover:border-sky-400 disabled:opacity-50"
                >
                  <Save className="h-3.5 w-3.5" />
                  <span>{saving ? 'Saving...' : 'Save'}</span>
                </button>
              )}

              {liveSessionId ? (
                <button
                  type="button"
                  onClick={() => void stopLiveWs()}
                  className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg bg-red-600 px-4 text-xs font-semibold text-white hover:bg-red-500"
                >
                  <Square className="h-3.5 w-3.5" />
                  <span>Stop Live</span>
                </button>
              ) : (
                <button
                  type="button"
                  onClick={() => void handleStartLiveWs()}
                  title="Stream real-time ticks over WebSocket"
                  className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-emerald-700/70 bg-emerald-950/30 px-3.5 text-xs font-semibold text-emerald-300 hover:border-emerald-400"
                >
                  <Radio className="h-3.5 w-3.5" />
                  <span>Live WS</span>
                </button>
              )}

              <button
                type="button"
                onClick={() => void handleRunScan()}
                disabled={loading}
                className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg bg-sky-500 px-5 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
              >
                <Play className="h-3.5 w-3.5" />
                <span>{loading ? 'Scanning...' : 'Run Scan'}</span>
              </button>
            </div>
          </div>
        </div>

        {/* Right Results Table Card */}
        <div className="space-y-3 xl:col-span-7">
          {optionsNotice && (
            <div className="rounded-lg border border-slate-800 bg-[#0b1120] px-3.5 py-2 text-xs text-slate-300">
              {optionsNotice}
            </div>
          )}
          <ScannerResultsTable
            rows={rows}
            columns={columns}
            loading={loading}
            error={error}
            scannedAt={scannedAt}
            evaluatedBarTs={evaluatedBarTs}
            timeframeLabel={TIMEFRAME_OPTIONS.find((t) => t.id === timeframe)?.label || timeframe}
            asOfDate={scanDateMode === 'as_of' ? asOfDate : undefined}
            asOfTime={scanDateMode === 'as_of' && asOfTime ? asOfTime : undefined}
            dataAdjustment={dataAdjustment}
            isLive={Boolean(liveSessionId)}
            liveTickCount={liveTickCount}
            liveStatusText={liveStatusText}
            totalScanned={totalScanned}
            onQuickOrder={onQuickOrder}
            onOpenChart={onOpenChart}
          />
        </div>
      </div>

      {/* Statistical S&R Event Validation Lab (accessible directly from Scanner workspace) */}
      {showSrValidationLab && (
        <SRValidationLab
          defaultSymbols={
            scanOnKey === 'custom'
              ? customSymbolsText
                  .split(/[\s,]+/)
                  .map((s) => s.trim().toUpperCase())
                  .filter(Boolean)
              : undefined
          }
          defaultUniverse={scanOnKey.startsWith('universe:') ? scanOnKey.slice(9) : 'CUSTOM'}
          defaultExchange={scanExchanges[0] || 'NSE'}
          defaultTimeframe={timeframe}
          defaultParams={mode === 'python' ? pythonParams : undefined}
        />
      )}

      {/* My Scanners Modal */}
      {myScannersOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4 backdrop-blur-sm">
          <div className="flex max-h-[80vh] w-full max-w-2xl flex-col overflow-hidden rounded-xl border border-slate-700 bg-[#111827] shadow-2xl">
            <div className="flex items-center justify-between border-b border-slate-800 px-5 py-4">
              <h3 className="text-sm font-semibold text-slate-100">
                My Scanners ({mySavedScanners.length})
              </h3>
              <button
                type="button"
                onClick={() => setMyScannersOpen(false)}
                className="text-slate-400 hover:text-slate-100"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="flex-1 divide-y divide-slate-800 overflow-y-auto">
              {mySavedScanners.map((r) => (
                <div key={r.id || r.name} className="flex items-center justify-between gap-3 px-5 py-3">
                  <div className="min-w-0">
                    <div className="truncate text-sm font-semibold text-slate-100">{r.name}</div>
                    <div className="mt-0.5 text-xs text-slate-400">
                      {r.timeframe || '1day'} · {r.builder_mode || 'basic'} · {r.universe || 'nifty50'}
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => {
                        setRuleId(r.id);
                        setName(r.name);
                        setDescription(r.description || '');
                        setMode(r.builder_mode === 'advance' ? 'advance' : 'basic');
                        setTimeframe(r.timeframe || '1day');
                        setChartType(r.chart_type || 'candlestick');
                        setScanOnKey(`universe:${r.universe || 'nifty50'}`);
                        setGroup(r.entry ? JSON.parse(JSON.stringify(r.entry)) : DEFAULT_GROUP);
                        setMyScannersOpen(false);
                      }}
                      className="rounded-lg border border-sky-700/70 bg-sky-950/30 px-3 py-1.5 text-xs font-semibold text-sky-300 hover:border-sky-400"
                    >
                      Load
                    </button>
                    {r.id && !r.seeded && (
                      <button
                        type="button"
                        onClick={async () => {
                          await apiFetch(`/api/streak/rules/${encodeURIComponent(r.id!)}`, { method: 'DELETE' });
                          onRefreshMeta();
                        }}
                        className="rounded-lg border border-slate-700 p-1.5 text-slate-400 hover:border-red-700 hover:text-red-400"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>
      )}
      {/* Set Alerts Modal */}
      {alertModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4 backdrop-blur-sm">
          <div className="w-full max-w-md rounded-xl border border-slate-700 bg-[#111827] shadow-2xl">
            <div className="flex items-center justify-between border-b border-slate-800 px-5 py-3.5">
              <h3 className="text-sm font-semibold text-slate-100">Set Scanner Alerts — {name || 'Untitled Scanner'}</h3>
              <button
                type="button"
                onClick={() => setAlertModalOpen(false)}
                className="text-slate-400 hover:text-slate-100"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="space-y-4 p-5 text-xs">
              <p className="text-slate-400">
                Select which stock universe, basket, or custom symbols to monitor and how often to evaluate completed bars.
              </p>

              <div>
                <label className="mb-1.5 block font-semibold text-slate-300">Stock Universe / Basket / Custom Stocks</label>
                <select
                  value={alertTargetKey}
                  onChange={(e) => setAlertTargetKey(e.target.value)}
                  className="min-h-[38px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                >
                  <optgroup label="NSE Universes">
                    {(meta.universes || []).map((u) => (
                      <option key={u.id} value={`universe:${u.id}`}>
                        {u.label} ({u.count})
                      </option>
                    ))}
                  </optgroup>
                  {(meta.baskets || []).length > 0 && (
                    <optgroup label="My Baskets">
                      {meta.baskets.map((b) => (
                        <option key={b.id} value={`basket:${b.id}`}>
                          Basket: {b.name} ({b.symbols.length})
                        </option>
                      ))}
                    </optgroup>
                  )}
                  <option value="custom">Custom Symbols...</option>
                </select>
                {alertTargetKey === 'custom' && (
                  <input
                    type="text"
                    value={alertCustomSymbols}
                    onChange={(e) => setAlertCustomSymbols(e.target.value)}
                    placeholder="RELIANCE, TCS, HDFCBANK, INFY"
                    className="mt-2 min-h-[36px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 font-mono text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                  />
                )}
              </div>

              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="mb-1.5 block font-semibold text-slate-300">Candle Timeframe</label>
                  <select
                    value={alertTimeframe}
                    onChange={(e) => setAlertTimeframe(e.target.value)}
                    className="min-h-[38px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                  >
                    {TIMEFRAME_OPTIONS.map((t) => (
                      <option key={t.id} value={t.id}>
                        {t.label}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label className="mb-1.5 block font-semibold text-slate-300">Alert Check Frequency</label>
                  <select
                    value={alertFreqSec}
                    onChange={(e) => setAlertFreqSec(Number(e.target.value))}
                    className="min-h-[38px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                  >
                    <option value={60}>Every 1 Minute</option>
                    <option value={300}>Every 5 Minutes</option>
                    <option value={900}>Every 15 Minutes</option>
                    <option value={3600}>Every 1 Hour</option>
                  </select>
                </div>
              </div>

              {alertFeedback && (
                <p className={`font-medium ${alertFeedback.includes('live') ? 'text-emerald-400' : 'text-red-400'}`}>
                  {alertFeedback}
                </p>
              )}

              <div className="flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => setAlertModalOpen(false)}
                  className="min-h-[36px] rounded-lg border border-slate-700 px-4 text-xs font-semibold text-slate-300"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={() => void handleSetAlert()}
                  disabled={alertBusy}
                  className="min-h-[36px] rounded-lg bg-sky-500 px-4 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
                >
                  {alertBusy ? 'Starting...' : 'Take Live & Set Alert'}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
