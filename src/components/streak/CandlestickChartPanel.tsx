import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { apiFetch } from '../../utils/authClient';
import {
  ChevronLeft,
  ChevronRight,
  Maximize2,
  RefreshCw,
  RotateCcw,
  TrendingUp,
  ZoomIn,
  ZoomOut,
} from 'lucide-react';
import type { BacktestTradeRow, SRZoneSpan } from './types';
import type { QuickOrderTarget } from './QuickOrderModal';

interface OhlcvBar {
  ts_ist: string;
  trade_date: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

interface StrategyIndicatorSeries {
  id: string;
  label: string;
  pane: 'overlay' | 'oscillator';
  kind: 'line' | 'histogram';
  levels?: number[];
  values: Array<number | null>;
}

interface ChartOrderMarker {
  bar_index: number;
  ts_ist: string;
  kind: 'EN' | 'TP' | 'SL' | 'EX';
  action?: string;
  price: number;
  reason?: string;
}

interface CandlestickChartPanelProps {
  symbols: string[];
  activeSymbol: string;
  onSelectSymbol?: (sym: string) => void;
  exchange?: string;
  timeframe: string;
  onTimeframeChange?: (tf: string) => void;
  trades?: BacktestTradeRow[];
  backtestRunId?: string;
  fromDate?: string;
  toDate?: string;
  onQuickOrder?: (target: QuickOrderTarget) => void;
  height?: number;
  compactHeader?: boolean;
}

const CHART_TFS = [
  { id: '1minute', label: '1 Minute' },
  { id: '5minute', label: '5 Minutes' },
  { id: '15minute', label: '15 Minutes' },
  { id: '60minute', label: '1 Hour' },
  { id: '1day', label: '1 Day' },
];

const INDICATOR_COLORS = [
  '#38bdf8', // sky
  '#f59e0b', // amber
  '#a78bfa', // violet
  '#f472b6', // pink
  '#34d399', // emerald
  '#fb923c', // orange
  '#22d3ee', // cyan
  '#e879f9', // fuchsia
  '#facc15', // yellow
  '#fb7185', // rose
];

const MAX_LOADED_BARS = 3000;
const MIN_VISIBLE_BARS = 10;
const DEFAULT_VISIBLE_BARS = 100;
const OSC_PANE_HEIGHT = 82;
const OSC_PANE_GAP = 8;

function computeEma(bars: OhlcvBar[], period: number): Array<number | null> {
  if (bars.length < period) return bars.map(() => null);
  const k = 2 / (period + 1);
  const out: Array<number | null> = new Array(bars.length).fill(null);
  let sum = 0;
  for (let i = 0; i < period; i += 1) sum += bars[i].close;
  let ema = sum / period;
  out[period - 1] = ema;
  for (let i = period; i < bars.length; i += 1) {
    ema = bars[i].close * k + ema * (1 - k);
    out[i] = ema;
  }
  return out;
}

function normalizeTs(value: string): string {
  return (value || '').trim().replace('T', ' ').slice(0, 16);
}

function oscillatorGroupKey(label: string): string {
  const norm = label.toLowerCase().replace(/\s+/g, '');
  if (norm.startsWith('macd')) return 'macd';
  if (norm.startsWith('rs(') || norm.startsWith('relative_strength')) return 'rs';
  if (norm.startsWith('rsi')) return 'rsi';
  if (norm.startsWith('stoch')) return 'stoch';
  if (norm.startsWith('adx') || norm.startsWith('plus_di') || norm.startsWith('minus_di')) return 'adx';
  if (norm.startsWith('atr_pct')) return 'atr_pct';
  if (norm.startsWith('atr')) return 'atr';
  if (norm.startsWith('vol')) return 'vol';
  return norm.split('(')[0] || norm;
}

function formatIndicatorVal(val: number, label = ''): string {
  const abs = Math.abs(val);
  const isVol = /vol/i.test(label);
  if (isVol || abs >= 100_000) {
    return Math.round(val).toLocaleString('en-IN');
  }
  if (abs >= 1000) return val.toFixed(1);
  if (abs >= 10) return val.toFixed(2);
  return val.toFixed(3);
}

function formatCompactAxisVal(val: number): string {
  const abs = Math.abs(val);
  if (abs >= 10_000_000) return `${(val / 10_000_000).toFixed(2)}Cr`;
  if (abs >= 100_000) return `${(val / 100_000).toFixed(2)}L`;
  if (abs >= 10_000) return `${(val / 1_000).toFixed(1)}K`;
  if (abs >= 1000) return val.toFixed(0);
  if (abs >= 10) return val.toFixed(1);
  return val.toFixed(2);
}

function dedupeIndicatorSeries(seriesList: StrategyIndicatorSeries[]): StrategyIndicatorSeries[] {
  const out: StrategyIndicatorSeries[] = [];
  const seriesEqual = (a: Array<number | null>, b: Array<number | null>) => {
    if (a.length !== b.length) return false;
    let seenNum = false;
    for (let i = 0; i < a.length; i += 1) {
      const va = a[i];
      const vb = b[i];
      if (va === null && vb === null) continue;
      if (va === null || vb === null) return false;
      if (Math.abs(va - vb) > 1e-6) return false;
      seenNum = true;
    }
    return seenNum;
  };
  for (const ind of seriesList) {
    const dupIdx = out.findIndex((existing) => seriesEqual(existing.values, ind.values));
    if (dupIdx >= 0) {
      // Prefer canonical toolkit names like RollingHigh(15) over RangeHigh_15 aliases
      if (ind.label.includes('(') && !out[dupIdx].label.includes('(')) {
        out[dupIdx] = { ...out[dupIdx], id: ind.id, label: ind.label };
      }
      continue;
    }
    out.push(ind);
  }
  return out;
}

export function CandlestickChartPanel({
  symbols,
  activeSymbol,
  onSelectSymbol,
  exchange = 'NSE',
  timeframe,
  onTimeframeChange,
  trades = [],
  backtestRunId,
  fromDate,
  toDate,
  onQuickOrder,
  height = 380,
  compactHeader = false,
}: CandlestickChartPanelProps) {
  const [bars, setBars] = useState<OhlcvBar[]>([]);
  const [strategyIndicators, setStrategyIndicators] = useState<StrategyIndicatorSeries[]>([]);
  const [chartOrderMarkers, setChartOrderMarkers] = useState<ChartOrderMarker[]>([]);
  const [srZones, setSrZones] = useState<SRZoneSpan[]>([]);
  const [showSupportZones, setShowSupportZones] = useState(true);
  const [showResistanceZones, setShowResistanceZones] = useState(true);
  const [showMinorZones, setShowMinorZones] = useState(true);
  const [usingStrategyIndicators, setUsingStrategyIndicators] = useState(false);
  const [enabledIndicators, setEnabledIndicators] = useState<Record<string, boolean>>({});
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [dataSourceMeta, setDataSourceMeta] = useState<{
    source: string;
    timeframe: string;
    adjustmentMode: string;
    isSynthetic: boolean;
    isStale: boolean;
    latestBarDate: string;
  } | null>(null);
  // Default overlays used ONLY when no backtestRunId is provided (e.g. Create Strategy preview)
  const [showEma20, setShowEma20] = useState(true);
  const [showEma50, setShowEma50] = useState(false);
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const [hoverPriceY, setHoverPriceY] = useState<number | null>(null);
  const [isDragging, setIsDragging] = useState(false);
  const [viewRange, setViewRange] = useState<{ start: number; end: number }>({ start: 0, end: 0 });

  const clipPathId = `candle-plot-${useId().replace(/:/g, '')}`;
  const chartWrapRef = useRef<HTMLDivElement | null>(null);
  const svgRef = useRef<SVGSVGElement | null>(null);
  const viewRangeRef = useRef(viewRange);
  const barsLenRef = useRef(0);
  const wheelPanAccumRef = useRef(0);
  const lastRunIdRef = useRef<string | undefined>(undefined);
  const fetchSeqRef = useRef(0);
  const dragRef = useRef<{
    pointerId: number;
    startClientX: number;
    startViewStart: number;
    startViewEnd: number;
    rectWidth: number;
  } | null>(null);

  viewRangeRef.current = viewRange;
  barsLenRef.current = bars.length;

  const computeDefaultRange = useCallback(
    (total: number) => {
      if (total <= 0) return { start: 0, end: 0 };
      if (total <= 45) return { start: 0, end: total };
      // Start with a comfortable ~70-100 bar window so pan/drag and zoom in/out both work immediately
      const span = Math.min(total - Math.min(12, Math.floor(total * 0.2)), DEFAULT_VISIBLE_BARS);
      const effSpan = Math.max(MIN_VISIBLE_BARS, Math.min(total, span));
      return { start: Math.max(0, total - effSpan), end: total };
    },
    []
  );

  const fetchBars = useCallback(
    async (sym: string, tf: string, forceDownload = false) => {
      const clean = sym.trim().toUpperCase();
      if (!clean) return;
      const reqId = ++fetchSeqRef.current;
      setLoading(true);
      setError('');

      const isBarDateStale = (dateStr: string): boolean => {
        if (!dateStr || !/^\d{4}-\d{2}-\d{2}/.test(dateStr)) return false;
        const barMs = Date.parse(`${dateStr.slice(0, 10)}T00:00:00Z`);
        if (Number.isNaN(barMs)) return false;
        const ageDays = (Date.now() - barMs) / 86400_000;
        return ageDays > 5;
      };

      try {
        // When viewing a backtest result, load the exact backtest candles + strategy indicators first
        if (backtestRunId) {
          const chartRes = await apiFetch(
            `/api/streak/backtest/${encodeURIComponent(backtestRunId)}/chart?symbol=${encodeURIComponent(clean)}&limit=${MAX_LOADED_BARS}`
          );
          if (reqId !== fetchSeqRef.current) return;
          if (chartRes.ok) {
            const chartBody = await chartRes.json();
            if (reqId !== fetchSeqRef.current) return;
            if (Array.isArray(chartBody.bars) && chartBody.bars.length > 0) {
              const loadedBars: OhlcvBar[] = chartBody.bars;
              const loadedInds: StrategyIndicatorSeries[] = Array.isArray(chartBody.indicators)
                ? dedupeIndicatorSeries(chartBody.indicators)
                : [];
              const loadedZones: SRZoneSpan[] = Array.isArray(chartBody.sr_zones)
                ? chartBody.sr_zones
                : [];
              const loadedOrderMarkers: ChartOrderMarker[] = Array.isArray(chartBody.order_markers)
                ? chartBody.order_markers
                : [];
              const lastBar = loadedBars[loadedBars.length - 1];
              const lastDate = String(lastBar?.trade_date || lastBar?.ts_ist?.slice(0, 10) || '');
              setBars(loadedBars);
              setDataSourceMeta({
                source: String(chartBody.data_source || 'backtest'),
                timeframe: String(chartBody.timeframe || tf),
                adjustmentMode: String(chartBody.adjustment_mode || 'split_adjusted'),
                isSynthetic: Boolean(chartBody.is_synthetic),
                isStale: false,
                latestBarDate: lastDate,
              });
              setStrategyIndicators(loadedInds);
              setChartOrderMarkers(loadedOrderMarkers);
              setSrZones(loadedZones);
              setUsingStrategyIndicators(true);
              setEnabledIndicators((prev) => {
                const isNewRun = lastRunIdRef.current !== backtestRunId;
                lastRunIdRef.current = backtestRunId;
                const next: Record<string, boolean> = {};
                for (const ind of loadedInds) {
                  next[ind.id] = isNewRun || prev[ind.id] === undefined ? true : prev[ind.id];
                }
                return next;
              });
              setViewRange(computeDefaultRange(loadedBars.length));
              setHoverIdx(null);
              setLoading(false);
              return;
            }
          }
        }

        // Standalone chart (Create Strategy preview or pruned historical run fallback)
        setStrategyIndicators([]);
        setChartOrderMarkers([]);
        setSrZones([]);
        setUsingStrategyIndicators(false);

        let paddedFrom = fromDate;
        if (fromDate && /^\d{4}-\d{2}-\d{2}$/.test(fromDate)) {
          const d = new Date(`${fromDate}T00:00:00Z`);
          if (!Number.isNaN(d.getTime())) {
            const padDays = tf.includes('minute') ? 10 : 90;
            d.setUTCDate(d.getUTCDate() - padDays);
            paddedFrom = d.toISOString().slice(0, 10);
          }
        }
        const params = new URLSearchParams({
          symbol: clean,
          exchange,
          timeframe: tf,
          view: 'full',
          limit: String(MAX_LOADED_BARS),
          tail: 'true',
        });
        if (paddedFrom) params.set('from_date', paddedFrom);
        if (toDate) params.set('to_date', toDate);

        let cachedFallback: { rows: OhlcvBar[]; body: Record<string, unknown> } | null = null;
        if (!forceDownload) {
          const recRes = await apiFetch(`/api/data/records?${params.toString()}`);
          if (reqId !== fetchSeqRef.current) return;
          if (recRes.ok) {
            const recBody = await recRes.json();
            if (reqId !== fetchSeqRef.current) return;
            if (Array.isArray(recBody.rows) && recBody.rows.length >= 5) {
              const loaded: OhlcvBar[] =
                recBody.rows.length > MAX_LOADED_BARS
                  ? recBody.rows.slice(-MAX_LOADED_BARS)
                  : recBody.rows;
              const lastDate = String(
                recBody.latest_bar_date ||
                  loaded[loaded.length - 1]?.trade_date ||
                  loaded[loaded.length - 1]?.ts_ist?.slice(0, 10) ||
                  ''
              );
              const stale = !toDate && isBarDateStale(lastDate);
              if (!stale) {
                setBars(loaded);
                setDataSourceMeta({
                  source: String(recBody.data_source || recBody.storage_backend || 'local_cache'),
                  timeframe: String(recBody.timeframe || tf),
                  adjustmentMode: String(recBody.adjustment_mode || 'raw'),
                  isSynthetic: Boolean(recBody.is_synthetic),
                  isStale: false,
                  latestBarDate: lastDate,
                });
                setViewRange(computeDefaultRange(loaded.length));
                setHoverIdx(null);
                setLoading(false);
                return;
              }
              cachedFallback = { rows: loaded, body: recBody };
            }
          }
        }

        // Gap-only download if not cached locally or if cached preview bars are stale (>5 days old)
        const toIso = toDate || new Date().toISOString().slice(0, 10);
        const lookbackMs = tf.includes('minute') ? 35 * 86400_000 : 365 * 86400_000;
        const fromIso = fromDate || new Date(Date.now() - lookbackMs).toISOString().slice(0, 10);
        const dlRes = await apiFetch('/api/data/download', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            symbol: clean,
            exchange,
            timeframe: tf,
            from_date: fromIso,
            to_date: toIso,
          }),
        });
        if (reqId !== fetchSeqRef.current) return;
        const dlBody = await dlRes.json().catch(() => ({}));
        if (!dlRes.ok) {
          if (cachedFallback) {
            const lastDate = String(
              cachedFallback.body.latest_bar_date ||
                cachedFallback.rows[cachedFallback.rows.length - 1]?.trade_date ||
                ''
            );
            setBars(cachedFallback.rows);
            setDataSourceMeta({
              source: String(cachedFallback.body.data_source || 'local_cache'),
              timeframe: String(cachedFallback.body.timeframe || tf),
              adjustmentMode: String(cachedFallback.body.adjustment_mode || 'raw'),
              isSynthetic: Boolean(cachedFallback.body.is_synthetic),
              isStale: true,
              latestBarDate: lastDate,
            });
            setViewRange(computeDefaultRange(cachedFallback.rows.length));
            setHoverIdx(null);
            setLoading(false);
            return;
          }
          throw new Error(dlBody.detail || `Could not load ${clean} candles.`);
        }

        const recRes2 = await apiFetch(`/api/data/records?${params.toString()}`);
        if (reqId !== fetchSeqRef.current) return;
        const recBody2 = await recRes2.json().catch(() => ({}));
        if (reqId !== fetchSeqRef.current) return;
        const loaded2: OhlcvBar[] = Array.isArray(recBody2.rows)
          ? recBody2.rows.length > MAX_LOADED_BARS
            ? recBody2.rows.slice(-MAX_LOADED_BARS)
            : recBody2.rows
          : [];
        const lastDate2 = String(
          recBody2.latest_bar_date ||
            loaded2[loaded2.length - 1]?.trade_date ||
            loaded2[loaded2.length - 1]?.ts_ist?.slice(0, 10) ||
            ''
        );
        setBars(loaded2);
        setDataSourceMeta({
          source: String(recBody2.data_source || recBody2.storage_backend || 'local_cache'),
          timeframe: String(recBody2.timeframe || tf),
          adjustmentMode: String(recBody2.adjustment_mode || 'raw'),
          isSynthetic: Boolean(recBody2.is_synthetic),
          isStale: !toDate && isBarDateStale(lastDate2),
          latestBarDate: lastDate2,
        });
        setViewRange(computeDefaultRange(loaded2.length));
        setHoverIdx(null);
      } catch (err) {
        if (reqId !== fetchSeqRef.current) return;
        setError(err instanceof Error ? err.message : 'Unable to load chart candles.');
        setBars([]);
        setDataSourceMeta(null);
        setStrategyIndicators([]);
        setUsingStrategyIndicators(false);
        setViewRange({ start: 0, end: 0 });
      } finally {
        if (reqId === fetchSeqRef.current) {
          setLoading(false);
        }
      }
    },
    [backtestRunId, exchange, fromDate, toDate, computeDefaultRange]
  );

  useEffect(() => {
    if (activeSymbol) {
      void fetchBars(activeSymbol, timeframe, false);
    }
  }, [activeSymbol, timeframe, fetchBars]);

  // Clamp viewport whenever bar count changes
  const clampedStart = Math.max(0, Math.min(viewRange.start, Math.max(0, bars.length - 1)));
  const clampedEnd = Math.max(clampedStart + Math.min(bars.length, 1), Math.min(viewRange.end, bars.length));
  const visibleBars = useMemo(
    () => (bars.length > 0 ? bars.slice(clampedStart, clampedEnd) : []),
    [bars, clampedStart, clampedEnd]
  );

  // Assign stable colors to strategy indicators
  const coloredStrategyIndicators = useMemo(
    () =>
      strategyIndicators.map((ind, idx) => ({
        ...ind,
        color: INDICATOR_COLORS[idx % INDICATOR_COLORS.length],
        enabled: enabledIndicators[ind.id] ?? true,
      })),
    [strategyIndicators, enabledIndicators]
  );

  // Active price overlays (strategy overlays in backtest mode; EMA20/EMA50 in standalone preview)
  const fallbackEma20Full = useMemo(
    () => (!usingStrategyIndicators && showEma20 ? computeEma(bars, 20) : []),
    [bars, usingStrategyIndicators, showEma20]
  );
  const fallbackEma50Full = useMemo(
    () => (!usingStrategyIndicators && showEma50 ? computeEma(bars, 50) : []),
    [bars, usingStrategyIndicators, showEma50]
  );

  const activeOverlays = useMemo(() => {
    if (usingStrategyIndicators) {
      return coloredStrategyIndicators
        .filter((ind) => ind.pane === 'overlay' && ind.enabled)
        .map((ind) => ({
          id: ind.id,
          label: ind.label,
          color: ind.color,
          fullValues: ind.values,
          visibleValues: ind.values.slice(clampedStart, clampedEnd),
        }));
    }
    const list: Array<{
      id: string;
      label: string;
      color: string;
      fullValues: Array<number | null>;
      visibleValues: Array<number | null>;
    }> = [];
    if (showEma20 && fallbackEma20Full.length > 0) {
      list.push({
        id: 'EMA(20)',
        label: 'EMA20',
        color: '#38bdf8',
        fullValues: fallbackEma20Full,
        visibleValues: fallbackEma20Full.slice(clampedStart, clampedEnd),
      });
    }
    if (showEma50 && fallbackEma50Full.length > 0) {
      list.push({
        id: 'EMA(50)',
        label: 'EMA50',
        color: '#f59e0b',
        fullValues: fallbackEma50Full,
        visibleValues: fallbackEma50Full.slice(clampedStart, clampedEnd),
      });
    }
    return list;
  }, [
    usingStrategyIndicators,
    coloredStrategyIndicators,
    showEma20,
    showEma50,
    fallbackEma20Full,
    fallbackEma50Full,
    clampedStart,
    clampedEnd,
  ]);

  // Group enabled oscillator indicators into dedicated sub-panes (up to 3 panes) so scales never collide
  const oscillatorPanes = useMemo(() => {
    if (!usingStrategyIndicators) return [];
    const activeOsc = coloredStrategyIndicators.filter((ind) => ind.pane === 'oscillator' && ind.enabled);
    const groups = new Map<string, typeof activeOsc>();
    for (const ind of activeOsc) {
      const gKey = oscillatorGroupKey(ind.label);
      const arr = groups.get(gKey) || [];
      arr.push(ind);
      groups.set(gKey, arr);
    }
    return Array.from(groups.entries())
      .slice(0, 3)
      .map(([groupKey, items]) => {
        const levelsSet = new Set<number>();
        let lo = Infinity;
        let hi = -Infinity;
        const series = items.map((ind) => {
          (ind.levels || []).forEach((lv) => levelsSet.add(lv));
          const vis = ind.values.slice(clampedStart, clampedEnd);
          for (const v of vis) {
            if (v !== null && Number.isFinite(v)) {
              if (v < lo) lo = v;
              if (v > hi) hi = v;
            }
          }
          return {
            id: ind.id,
            label: ind.label,
            color: ind.color,
            kind: ind.kind,
            fullValues: ind.values,
            visibleValues: vis,
          };
        });
        const levels = Array.from(levelsSet);
        for (const lv of levels) {
          if (lv < lo) lo = lv;
          if (lv > hi) hi = lv;
        }
        if (!Number.isFinite(lo) || !Number.isFinite(hi)) {
          lo = 0;
          hi = 100;
        }
        const pad = (hi - lo) * 0.12 || 1;
        return {
          groupKey,
          series,
          levels,
          minVal: lo - pad,
          maxVal: hi + pad,
        };
      });
  }, [usingStrategyIndicators, coloredStrategyIndicators, clampedStart, clampedEnd]);

  // SVG Layout Constants (dynamically extended when strategy uses oscillator sub-panes)
  const svgW = 760;
  const padL = 14;
  const padR = 72;
  const padT = 16;
  const padB = 26;
  const volH = 48;
  const mainChartH = height;
  const priceH = mainChartH - padT - padB - volH - 10;
  const volTop = padT + priceH + 8;
  const oscTotalH = oscillatorPanes.length * (OSC_PANE_HEIGHT + OSC_PANE_GAP);
  const svgH = mainChartH + oscTotalH;
  const plotW = svgW - padL - padR;

  const zoomAt = useCallback((scaleFactor: number, anchorRatio = 0.5) => {
    const total = barsLenRef.current;
    if (total <= 1) return;
    const minSpan = Math.min(total, MIN_VISIBLE_BARS);
    setViewRange((prev) => {
      const curStart = Math.max(0, Math.min(prev.start, total - 1));
      const curEnd = Math.max(curStart + 1, Math.min(prev.end, total));
      const curSpan = curEnd - curStart;
      let nextSpan = Math.round(curSpan * scaleFactor);
      if (scaleFactor < 1 && nextSpan >= curSpan) nextSpan = curSpan - 2;
      if (scaleFactor > 1 && nextSpan <= curSpan) nextSpan = curSpan + 2;
      nextSpan = Math.max(minSpan, Math.min(total, nextSpan));
      if (nextSpan === curSpan) return prev;
      const clampedAnchor = Math.max(0, Math.min(1, anchorRatio));
      const anchorBar = curStart + clampedAnchor * curSpan;
      let nextStart = Math.round(anchorBar - clampedAnchor * nextSpan);
      nextStart = Math.max(0, Math.min(total - nextSpan, nextStart));
      return { start: nextStart, end: nextStart + nextSpan };
    });
  }, []);

  const panByBars = useCallback((deltaBars: number) => {
    const total = barsLenRef.current;
    if (total <= 1 || deltaBars === 0) return;
    setViewRange((prev) => {
      const curStart = Math.max(0, Math.min(prev.start, total - 1));
      const curEnd = Math.max(curStart + 1, Math.min(prev.end, total));
      const span = curEnd - curStart;
      const nextStart = Math.max(0, Math.min(total - span, curStart + deltaBars));
      if (nextStart === curStart) return prev;
      return { start: nextStart, end: nextStart + span };
    });
  }, []);

  const fitAll = useCallback(() => {
    const total = barsLenRef.current;
    if (total <= 0) return;
    setViewRange({ start: 0, end: total });
  }, []);

  const resetView = useCallback(() => {
    const total = barsLenRef.current;
    setViewRange(computeDefaultRange(total));
  }, [computeDefaultRange]);

  // Attach non-passive wheel listener so mouse wheel / trackpad zoom doesn't scroll the page
  useEffect(() => {
    const el = chartWrapRef.current;
    if (!el) return;
    const handleWheel = (e: WheelEvent) => {
      if (barsLenRef.current <= 1) return;
      e.preventDefault();

      const svgEl = svgRef.current;
      const rect = svgEl ? svgEl.getBoundingClientRect() : el.getBoundingClientRect();
      const relSvgX = rect.width > 0 ? ((e.clientX - rect.left) / rect.width) * svgW : svgW / 2;
      const anchorRatio = Math.max(0, Math.min(1, (relSvgX - padL) / plotW));

      // Horizontal trackpad scroll -> pan
      if (Math.abs(e.deltaX) > Math.abs(e.deltaY) && !e.ctrlKey && !e.metaKey) {
        const { start, end } = viewRangeRef.current;
        const span = Math.max(1, end - start);
        const barsPerPx = span / Math.max(120, rect.width * (plotW / svgW));
        wheelPanAccumRef.current += e.deltaX * barsPerPx;
        const whole = wheelPanAccumRef.current > 0
          ? Math.floor(wheelPanAccumRef.current)
          : Math.ceil(wheelPanAccumRef.current);
        if (whole !== 0) {
          wheelPanAccumRef.current -= whole;
          panByBars(whole);
        }
        return;
      }

      // Vertical scroll or trackpad pinch -> zoom anchored at cursor
      const rawDelta = e.deltaY;
      if (rawDelta === 0) return;
      const intensity = Math.min(1, Math.max(0.25, Math.abs(rawDelta) / 100));
      const factor = rawDelta < 0 ? 1 - 0.18 * intensity : 1 + 0.22 * intensity;
      zoomAt(factor, anchorRatio);
    };

    el.addEventListener('wheel', handleWheel, { passive: false });
    return () => el.removeEventListener('wheel', handleWheel);
  }, [panByBars, plotW, svgW, zoomAt]);

  const activeFullIdx =
    hoverIdx !== null && visibleBars[hoverIdx]
      ? clampedStart + hoverIdx
      : bars.length > 0
        ? clampedEnd - 1
        : -1;
  const activeBar = activeFullIdx >= 0 ? bars[activeFullIdx] : null;
  const prevBar =
    activeFullIdx > 0 ? bars[activeFullIdx - 1] : activeBar;
  const chg = activeBar && prevBar ? activeBar.close - prevBar.close : 0;
  const chgPct = activeBar && prevBar && prevBar.close > 0 ? (chg / prevBar.close) * 100 : 0;

  // Map trades (plus complete backend per-bar order_markers) to full bar indices for EN / TP / SL / EX markers
  const markersByBar = useMemo(() => {
    const map = new Map<number, Array<{ kind: 'EN' | 'TP' | 'SL' | 'EX'; price: number }>>();
    if (!bars.length) return map;
    const addMarker = (idx: number, kind: 'EN' | 'TP' | 'SL' | 'EX', price: number) => {
      if (idx < 0 || idx >= bars.length) return;
      const arr = map.get(idx) || [];
      if (!arr.some((m) => m.kind === kind)) {
        arr.push({ kind, price });
        map.set(idx, arr);
      }
    };

    const symTrades = trades.filter(
      (t) => !t.symbol || t.symbol.toUpperCase() === activeSymbol.toUpperCase()
    );
    const isIntraday = timeframe.includes('minute');
    const findIdx = (dt: string) => {
      if (!dt) return -1;
      const norm = normalizeTs(dt);
      if (isIntraday && norm.length > 10) {
        const idx = bars.findIndex((b) => normalizeTs(b.ts_ist || b.trade_date) >= norm);
        if (idx >= 0) return idx;
      }
      const targetDate = dt.slice(0, 10);
      return bars.findIndex((b) => (b.trade_date || b.ts_ist.slice(0, 10)) >= targetDate);
    };
    for (const tr of symTrades) {
      const eIdx = findIdx(tr.entry_date);
      if (eIdx >= 0) addMarker(eIdx, 'EN', tr.entry_price);
      const xIdx = findIdx(tr.exit_date);
      if (xIdx >= 0) {
        const reason = (tr.exit_reason || '').toUpperCase();
        const k: 'TP' | 'SL' | 'EX' =
          reason.includes('TARGET') || reason.includes('TP')
            ? 'TP'
            : reason.includes('STOP') || reason.includes('SL')
              ? 'SL'
              : 'EX';
        addMarker(xIdx, k, tr.exit_price);
      }
    }
    for (const om of chartOrderMarkers) {
      if (om.bar_index >= 0 && om.bar_index < bars.length) {
        addMarker(om.bar_index, om.kind, om.price);
      } else if (om.ts_ist) {
        addMarker(findIdx(om.ts_ist), om.kind, om.price);
      }
    }
    return map;
  }, [trades, chartOrderMarkers, bars, activeSymbol, timeframe]);

  // Dynamic Y-axis auto-scale based on visible bars AND active price overlays
  const { minP, maxP, maxVol } = useMemo(() => {
    if (!visibleBars.length) return { minP: 0, maxP: 100, maxVol: 1 };
    let lo = Infinity;
    let hi = -Infinity;
    let mv = 1;
    for (const b of visibleBars) {
      if (b.low < lo) lo = b.low;
      if (b.high > hi) hi = b.high;
      if (b.volume > mv) mv = b.volume;
    }
    const barLo = lo;
    const barHi = hi;
    // Include enabled price-scale overlays within a sane band around visible price range
    for (const ov of activeOverlays) {
      for (const v of ov.visibleValues) {
        if (v !== null && Number.isFinite(v) && v >= barLo * 0.5 && v <= barHi * 1.8) {
          if (v < lo) lo = v;
          if (v > hi) hi = v;
        }
      }
    }
    const pad = (hi - lo) * 0.08 || 1;
    return { minP: lo - pad, maxP: hi + pad, maxVol: mv };
  }, [visibleBars, activeOverlays]);

  const stepX = visibleBars.length > 0 ? plotW / Math.max(visibleBars.length, 1) : 10;
  const candleW = Math.max(1.5, Math.min(18, stepX * 0.68));

  const yForPrice = (p: number) =>
    padT + ((maxP - p) / Math.max(0.0001, maxP - minP)) * priceH;

  const priceForY = (y: number) =>
    maxP - ((y - padT) / Math.max(1, priceH)) * (maxP - minP);

  const buildLinePath = (
    series: Array<number | null>,
    yMap: (v: number) => number = yForPrice
  ) => {
    const pts: string[] = [];
    let drawing = false;
    series.forEach((v, i) => {
      if (v === null || !Number.isFinite(v)) {
        drawing = false;
        return;
      }
      const x = padL + i * stepX + stepX / 2;
      const y = yMap(v);
      pts.push(`${drawing ? 'L' : 'M'}${x.toFixed(1)},${y.toFixed(1)}`);
      drawing = true;
    });
    return pts.join(' ');
  };

  const priceTicks = useMemo(() => {
    const out: number[] = [];
    const steps = 5;
    for (let i = 0; i <= steps; i += 1) {
      out.push(minP + ((maxP - minP) * i) / steps);
    }
    return out;
  }, [minP, maxP]);

  const spansMultiYear = useMemo(() => {
    if (visibleBars.length < 2) return false;
    const firstY = (visibleBars[0].trade_date || visibleBars[0].ts_ist).slice(0, 4);
    const lastY = (
      visibleBars[visibleBars.length - 1].trade_date ||
      visibleBars[visibleBars.length - 1].ts_ist
    ).slice(0, 4);
    return firstY !== lastY;
  }, [visibleBars]);

  // Build evenly spaced, collision-free X-axis ticks with intraday timestamps
  const xTicks = useMemo(() => {
    const n = visibleBars.length;
    if (n === 0) return [];
    const isIntraday = timeframe.includes('minute');
    const uniqueDays = new Set(visibleBars.map((b) => (b.trade_date || b.ts_ist.slice(0, 10))));
    const showTime = isIntraday && uniqueDays.size <= 15;
    const maxTicks = showTime ? 6 : 7;
    const stride = Math.max(1, Math.ceil((n - 1) / Math.max(1, maxTicks - 1)));
    const indices: number[] = [];
    for (let i = 0; i < n; i += stride) {
      indices.push(i);
    }
    const lastIdx = n - 1;
    if (indices.length > 0 && lastIdx - indices[indices.length - 1] >= Math.max(2, Math.floor(stride * 0.65))) {
      indices.push(lastIdx);
    }

    let prevDate = '';
    return indices.map((i) => {
      const b = visibleBars[i];
      const rawDate = (b.trade_date || b.ts_ist.slice(0, 10));
      const cleanTs = (b.ts_ist || '').replace('T', ' ');
      const hhmm = cleanTs.length >= 16 ? cleanTs.slice(11, 16) : '';
      let label: string;
      if (showTime && hhmm) {
        label = rawDate !== prevDate ? `${rawDate.slice(5)} ${hhmm}` : hhmm;
      } else {
        label = spansMultiYear ? rawDate.slice(2) : rawDate.slice(5);
      }
      prevDate = rawDate;
      const rawX = padL + i * stepX + stepX / 2;
      const x = Math.max(padL + 30, Math.min(svgW - padR - 30, rawX));
      return { key: `x-${clampedStart + i}`, x, label };
    });
  }, [visibleBars, timeframe, spansMultiYear, padL, padR, stepX, svgW, clampedStart]);

  // Visible S&R zone spans filtered by toggle buttons and current viewport
  const visibleSrZones = useMemo(() => {
    if (!srZones.length || !visibleBars.length) return [];
    const totalBars = bars.length;
    return srZones
      .filter((z) => {
        const lt = String(z.level_type || '').toLowerCase();
        if (lt === 'support' && !showSupportZones) return false;
        if (lt === 'resistance' && !showResistanceZones) return false;
        if (z.classification !== 'Major' && !showMinorZones) return false;
        const zStart = Math.max(0, Math.min(totalBars - 1, Number(z.start_bar_index ?? 0)));
        const zEnd = Math.max(zStart, Math.min(totalBars - 1, Number(z.end_bar_index ?? totalBars - 1)));
        return zEnd >= clampedStart && zStart < clampedEnd;
      })
      .map((z) => {
        const zStart = Math.max(clampedStart, Number(z.start_bar_index ?? 0));
        const zEnd = Math.min(clampedEnd - 1, Number(z.end_bar_index ?? bars.length - 1));
        const localStart = zStart - clampedStart;
        const localEnd = Math.max(localStart, zEnd - clampedStart);
        return {
          ...z,
          localStart,
          localEnd,
        };
      });
  }, [srZones, visibleBars.length, bars.length, showSupportZones, showResistanceZones, showMinorZones, clampedStart, clampedEnd]);

  // Active S&R zones spanning the hovered / latest bar (for crosshair readout)
  const activeBarZones = useMemo(() => {
    if (activeFullIdx < 0 || !srZones.length) return [];
    return srZones
      .filter((z) => {
        const lt = String(z.level_type || '').toLowerCase();
        if (lt === 'support' && !showSupportZones) return false;
        if (lt === 'resistance' && !showResistanceZones) return false;
        if (z.classification !== 'Major' && !showMinorZones) return false;
        return activeFullIdx >= Number(z.start_bar_index ?? 0) && activeFullIdx <= Number(z.end_bar_index ?? bars.length - 1);
      })
      .sort((a, b) => (b.final_strength || 0) - (a.final_strength || 0))
      .slice(0, 3);
  }, [activeFullIdx, srZones, showSupportZones, showResistanceZones, showMinorZones, bars.length]);

  // Live indicator readout values at hovered / latest bar
  const indicatorReadouts = useMemo(() => {
    if (activeFullIdx < 0) return [];
    const items: Array<{ id: string; label: string; color: string; value: number | null }> = [];
    for (const ov of activeOverlays) {
      items.push({
        id: ov.id,
        label: ov.label,
        color: ov.color,
        value: ov.fullValues[activeFullIdx] ?? null,
      });
    }
    for (const pane of oscillatorPanes) {
      for (const s of pane.series) {
        items.push({
          id: s.id,
          label: s.label,
          color: s.color,
          value: s.fullValues[activeFullIdx] ?? null,
        });
      }
    }
    return items;
  }, [activeFullIdx, activeOverlays, oscillatorPanes]);

  const visibleCount = visibleBars.length;
  const minSpan = Math.min(bars.length, MIN_VISIBLE_BARS);
  const canPanLeft = clampedStart > 0;
  const canPanRight = clampedEnd < bars.length;
  const canZoomIn = visibleCount > minSpan;
  const canZoomOut = visibleCount < bars.length;
  const latestBar = bars.length > 0 ? bars[bars.length - 1] : null;
  const latestInViewPriceRange =
    latestBar !== null && latestBar.close >= minP && latestBar.close <= maxP;

  const panStep = Math.max(3, Math.round(visibleCount * 0.25));

  return (
    <div className="flex flex-col overflow-hidden rounded-xl border border-slate-800 bg-[#111827]">
      {/* Instrument tabs bar */}
      {symbols.length > 0 && !compactHeader && (
        <div className="flex items-center gap-1.5 overflow-x-auto border-b border-slate-800 bg-[#0b1120] px-3 py-2">
          {symbols.slice(0, 12).map((sym) => {
            const isSel = sym.toUpperCase() === activeSymbol.toUpperCase();
            return (
              <button
                key={sym}
                type="button"
                onClick={() => onSelectSymbol?.(sym)}
                className={`min-h-[30px] shrink-0 whitespace-nowrap rounded-md px-3 font-mono text-xs font-semibold transition-colors ${
                  isSel
                    ? 'bg-sky-500 text-slate-950'
                    : 'text-slate-400 hover:bg-slate-800 hover:text-slate-100'
                }`}
              >
                {sym}
              </button>
            );
          })}
        </div>
      )}

      {/* Chart toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 px-4 py-2.5">
        <div className="flex flex-wrap items-center gap-3">
          <div className="flex items-center gap-1.5">
            <span className="font-mono text-sm font-bold text-slate-100">{activeSymbol || 'SYMBOL'}</span>
            <span className="text-[11px] text-slate-500">{exchange}</span>
          </div>
          {activeBar && (
            <div className="flex flex-wrap items-center gap-2 font-mono text-[11px] tabular-nums">
              <span className="text-slate-400">O <strong className="text-slate-200">{activeBar.open.toFixed(2)}</strong></span>
              <span className="text-slate-400">H <strong className="text-emerald-400">{activeBar.high.toFixed(2)}</strong></span>
              <span className="text-slate-400">L <strong className="text-red-400">{activeBar.low.toFixed(2)}</strong></span>
              <span className="text-slate-400">C <strong className="text-slate-100">{activeBar.close.toFixed(2)}</strong></span>
              <span className={chg >= 0 ? 'font-semibold text-emerald-400' : 'font-semibold text-red-400'}>
                {chg >= 0 ? '+' : ''}{chg.toFixed(2)} ({chgPct >= 0 ? '+' : ''}{chgPct.toFixed(2)}%)
              </span>
              <span className="text-slate-500">Vol {(activeBar.volume || 0).toLocaleString('en-IN')}</span>
            </div>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {onQuickOrder && activeSymbol && (
            <div className="mr-1 flex items-center gap-1">
              <button
                type="button"
                onClick={() => onQuickOrder({ symbol: activeSymbol, exchange, side: 'BUY', ltp: activeBar?.close })}
                className="min-h-[28px] rounded bg-sky-500 px-2.5 text-[11px] font-bold text-slate-950 hover:bg-sky-400"
              >
                BUY
              </button>
              <button
                type="button"
                onClick={() => onQuickOrder({ symbol: activeSymbol, exchange, side: 'SELL', ltp: activeBar?.close })}
                className="min-h-[28px] rounded bg-red-500 px-2.5 text-[11px] font-bold text-white hover:bg-red-400"
              >
                SELL
              </button>
            </div>
          )}

          {onTimeframeChange && (
            <select
              value={timeframe}
              onChange={(e) => onTimeframeChange(e.target.value)}
              className="min-h-[28px] rounded-md border border-slate-700 bg-[#0b1120] px-2 text-xs text-slate-200 focus:border-sky-400 focus:outline-none"
            >
              {CHART_TFS.map((t) => (
                <option key={t.id} value={t.id}>{t.label}</option>
              ))}
            </select>
          )}

          {/* Pan & Zoom controls */}
          {bars.length > 0 && (
            <div className="flex items-center rounded-md border border-slate-700 bg-[#0b1120] p-0.5">
              <button
                type="button"
                onClick={() => panByBars(-panStep)}
                disabled={!canPanLeft}
                title="Pan left (older bars)"
                className="flex h-6 w-6 items-center justify-center rounded text-slate-300 hover:bg-slate-800 hover:text-white disabled:opacity-30"
              >
                <ChevronLeft className="h-3.5 w-3.5" />
              </button>
              <button
                type="button"
                onClick={() => panByBars(panStep)}
                disabled={!canPanRight}
                title="Pan right (newer bars)"
                className="flex h-6 w-6 items-center justify-center rounded text-slate-300 hover:bg-slate-800 hover:text-white disabled:opacity-30"
              >
                <ChevronRight className="h-3.5 w-3.5" />
              </button>
              <span className="mx-0.5 h-3.5 w-px bg-slate-700" />
              <button
                type="button"
                onClick={() => zoomAt(0.75, 0.5)}
                disabled={!canZoomIn}
                title="Zoom in (or scroll up)"
                className="flex h-6 w-6 items-center justify-center rounded text-slate-300 hover:bg-slate-800 hover:text-white disabled:opacity-30"
              >
                <ZoomIn className="h-3.5 w-3.5" />
              </button>
              <button
                type="button"
                onClick={() => zoomAt(1.33, 0.5)}
                disabled={!canZoomOut}
                title="Zoom out (or scroll down)"
                className="flex h-6 w-6 items-center justify-center rounded text-slate-300 hover:bg-slate-800 hover:text-white disabled:opacity-30"
              >
                <ZoomOut className="h-3.5 w-3.5" />
              </button>
              <button
                type="button"
                onClick={fitAll}
                disabled={!canZoomOut}
                title="Fit all loaded bars"
                className="flex h-6 w-6 items-center justify-center rounded text-slate-300 hover:bg-slate-800 hover:text-white disabled:opacity-30"
              >
                <Maximize2 className="h-3 w-3" />
              </button>
              <button
                type="button"
                onClick={resetView}
                title="Reset chart zoom (or double-click chart)"
                className="flex h-6 w-6 items-center justify-center rounded text-slate-300 hover:bg-slate-800 hover:text-white"
              >
                <RotateCcw className="h-3 w-3" />
              </button>
            </div>
          )}

          {/* Strategy Indicator Toggles (in Backtest mode) or default EMA20/EMA50 (in standalone preview) */}
          {usingStrategyIndicators ? (
            coloredStrategyIndicators.length > 0 ? (
              coloredStrategyIndicators.map((ind) => (
                <button
                  key={ind.id}
                  type="button"
                  onClick={() =>
                    setEnabledIndicators((prev) => ({ ...prev, [ind.id]: !ind.enabled }))
                  }
                  title={`Toggle ${ind.label} (${ind.pane === 'overlay' ? 'price overlay' : 'oscillator pane'})`}
                  className={`inline-flex min-h-[28px] items-center gap-1.5 rounded-md border px-2 font-mono text-[11px] font-semibold transition-colors ${
                    ind.enabled
                      ? 'border-slate-600 bg-slate-800/80 text-slate-100'
                      : 'border-slate-800 bg-[#0b1120] text-slate-500 hover:text-slate-300'
                  }`}
                >
                  <span
                    className="h-2 w-2 rounded-full"
                    style={{
                      backgroundColor: ind.color,
                      opacity: ind.enabled ? 1 : 0.35,
                    }}
                  />
                  <span>{ind.label}</span>
                </button>
              ))
            ) : (
              <span className="rounded-md border border-slate-800 bg-[#0b1120] px-2 py-1 font-mono text-[11px] text-slate-500">
                Price Action
              </span>
            )
          ) : (
            <>
              <button
                type="button"
                onClick={() => setShowEma20((v) => !v)}
                className={`min-h-[28px] rounded-md border px-2 font-mono text-[11px] font-semibold ${
                  showEma20 ? 'border-sky-500/70 bg-sky-500/15 text-sky-300' : 'border-slate-700 text-slate-400'
                }`}
              >
                EMA20
              </button>
              <button
                type="button"
                onClick={() => setShowEma50((v) => !v)}
                className={`min-h-[28px] rounded-md border px-2 font-mono text-[11px] font-semibold ${
                  showEma50 ? 'border-amber-500/70 bg-amber-500/15 text-amber-300' : 'border-slate-700 text-slate-400'
                }`}
              >
                EMA50
              </button>
            </>
          )}

          {/* S&R Zone Band Overlay Toggles (when strategy computes causal S&R zones) */}
          {srZones.length > 0 && (
            <div className="flex items-center gap-1 border-l border-slate-800 pl-1.5">
              <button
                type="button"
                onClick={() => setShowSupportZones((v) => !v)}
                className={`min-h-[28px] rounded-md border px-2 font-mono text-[11px] font-semibold transition-colors ${
                  showSupportZones
                    ? 'border-emerald-600/70 bg-emerald-950/40 text-emerald-300'
                    : 'border-slate-800 bg-[#0b1120] text-slate-500 hover:text-slate-300'
                }`}
              >
                Support Zones
              </button>
              <button
                type="button"
                onClick={() => setShowResistanceZones((v) => !v)}
                className={`min-h-[28px] rounded-md border px-2 font-mono text-[11px] font-semibold transition-colors ${
                  showResistanceZones
                    ? 'border-red-600/70 bg-red-950/40 text-red-300'
                    : 'border-slate-800 bg-[#0b1120] text-slate-500 hover:text-slate-300'
                }`}
              >
                Resistance Zones
              </button>
              <button
                type="button"
                onClick={() => setShowMinorZones((v) => !v)}
                className={`min-h-[28px] rounded-md border px-2 font-mono text-[11px] font-semibold transition-colors ${
                  showMinorZones
                    ? 'border-slate-600 bg-slate-800/80 text-slate-200'
                    : 'border-slate-800 bg-[#0b1120] text-slate-500 hover:text-slate-300'
                }`}
              >
                Minor
              </button>
            </div>
          )}

          <button
            type="button"
            onClick={() => void fetchBars(activeSymbol, timeframe, !backtestRunId)}
            disabled={loading}
            title="Refresh candles"
            className="flex h-7 w-7 items-center justify-center rounded-md border border-slate-700 text-slate-400 hover:border-sky-400 hover:text-slate-100"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
          </button>
        </div>
      </div>

      {/* Live indicator & S&R zone readout bar for hovered / active candle */}
      {bars.length > 0 && (indicatorReadouts.length > 0 || activeBarZones.length > 0) && (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 border-b border-slate-800/70 bg-[#0d1424] px-4 py-1.5 font-mono text-[11px] tabular-nums">
          {indicatorReadouts.map((item) => (
            <span key={item.id} className="inline-flex items-center gap-1.5 text-slate-300">
              <span className="h-1.5 w-3 rounded-sm" style={{ backgroundColor: item.color }} />
              <span className="text-slate-400">{item.label}:</span>
              <strong style={{ color: item.color }}>
                {item.value !== null && Number.isFinite(item.value) ? formatIndicatorVal(item.value, item.label) : '—'}
              </strong>
            </span>
          ))}
          {activeBarZones.map((z) => {
            const isSup = String(z.level_type || '').toLowerCase() === 'support';
            return (
              <span
                key={z.zone_id}
                className={`inline-flex items-center gap-1.5 ${isSup ? 'text-emerald-300' : 'text-red-300'}`}
              >
                <span className="text-slate-500">·</span>
                <span className="font-semibold">
                  {z.classification} {isSup ? 'SUP' : 'RES'}
                </span>
                <span>
                  {z.zone_low.toFixed(1)}–{z.zone_high.toFixed(1)}
                </span>
                <span className="text-slate-400">
                  (Str {z.final_strength.toFixed(0)} · {z.touches}t
                  {z.confluence_count > 1 ? ` · ${z.confluence_timeframes.join('+')}` : ''})
                </span>
              </span>
            );
          })}
        </div>
      )}

      {/* Candlestick Canvas */}
      <div
        ref={chartWrapRef}
        className="relative bg-[#0b1120]"
        style={{ minHeight: svgH }}
      >
        {loading && bars.length === 0 ? (
          <div className="flex h-full min-h-[320px] items-center justify-center text-xs text-slate-400">
            Loading {activeSymbol} ({timeframe}) candlesticks...
          </div>
        ) : error && bars.length === 0 ? (
          <div className="flex h-full min-h-[320px] flex-col items-center justify-center gap-2 p-6 text-center text-xs text-slate-400">
            <TrendingUp className="h-6 w-6 text-slate-600" />
            <p>{error}</p>
            <button
              type="button"
              onClick={() => void fetchBars(activeSymbol, timeframe, !backtestRunId)}
              className="rounded-md border border-slate-700 px-3 py-1.5 font-semibold text-sky-300 hover:border-sky-400"
            >
              Fetch Candles
            </button>
          </div>
        ) : bars.length === 0 ? (
          <div className="flex h-full min-h-[320px] items-center justify-center text-xs text-slate-500">
            Select an instrument to render candlestick chart.
          </div>
        ) : (
          <>
            <svg
              ref={svgRef}
              viewBox={`0 0 ${svgW} ${svgH}`}
              className={`block w-full select-none touch-none ${
                isDragging ? 'cursor-grabbing' : 'cursor-grab'
              }`}
              onDoubleClick={resetView}
              onPointerDown={(e) => {
                if (e.button !== 0 && e.pointerType === 'mouse') return;
                const rect = e.currentTarget.getBoundingClientRect();
                e.currentTarget.setPointerCapture(e.pointerId);
                dragRef.current = {
                  pointerId: e.pointerId,
                  startClientX: e.clientX,
                  startViewStart: clampedStart,
                  startViewEnd: clampedEnd,
                  rectWidth: Math.max(1, rect.width),
                };
                setIsDragging(true);
                setHoverIdx(null);
                setHoverPriceY(null);
              }}
              onPointerMove={(e) => {
                const rect = e.currentTarget.getBoundingClientRect();
                if (dragRef.current) {
                  const d = dragRef.current;
                  const dxPx = e.clientX - d.startClientX;
                  const dxSvg = (dxPx / d.rectWidth) * svgW;
                  const span = Math.max(1, d.startViewEnd - d.startViewStart);
                  const barStepSvg = plotW / span;
                  const barDelta = Math.round(-dxSvg / Math.max(0.5, barStepSvg));
                  const nextStart = Math.max(
                    0,
                    Math.min(bars.length - span, d.startViewStart + barDelta)
                  );
                  setViewRange((prev) =>
                    prev.start === nextStart && prev.end === nextStart + span
                      ? prev
                      : { start: nextStart, end: nextStart + span }
                  );
                  return;
                }
                const relX = ((e.clientX - rect.left) / Math.max(1, rect.width)) * svgW;
                const relY = ((e.clientY - rect.top) / Math.max(1, rect.height)) * svgH;
                const idx = Math.floor((relX - padL) / stepX);
                if (idx >= 0 && idx < visibleBars.length) {
                  setHoverIdx(idx);
                } else {
                  setHoverIdx(null);
                }
                if (relY >= padT && relY <= padT + priceH) {
                  setHoverPriceY(relY);
                } else {
                  setHoverPriceY(null);
                }
              }}
              onPointerUp={(e) => {
                if (dragRef.current && dragRef.current.pointerId === e.pointerId) {
                  try {
                    e.currentTarget.releasePointerCapture(e.pointerId);
                  } catch {
                    // ignore if capture already released
                  }
                  dragRef.current = null;
                  setIsDragging(false);
                }
              }}
              onPointerCancel={() => {
                dragRef.current = null;
                setIsDragging(false);
              }}
              onPointerLeave={() => {
                if (!dragRef.current) {
                  setHoverIdx(null);
                  setHoverPriceY(null);
                }
              }}
            >
              <defs>
                <clipPath id={clipPathId}>
                  <rect x={padL} y={padT} width={plotW} height={priceH} />
                </clipPath>
                {oscillatorPanes.map((pane, pIdx) => {
                  const pTop = mainChartH - padB + OSC_PANE_GAP + pIdx * (OSC_PANE_HEIGHT + OSC_PANE_GAP);
                  return (
                    <clipPath key={`clip-${pane.groupKey}`} id={`${clipPathId}-osc-${pIdx}`}>
                      <rect x={padL} y={pTop} width={plotW} height={OSC_PANE_HEIGHT} />
                    </clipPath>
                  );
                })}
              </defs>

              {/* Horizontal grid & right Y-axis */}
              {priceTicks.map((pt, i) => {
                const y = yForPrice(pt);
                return (
                  <g key={i}>
                    <line x1={padL} y1={y} x2={svgW - padR} y2={y} stroke="#1e293b" strokeWidth="1" />
                    <text
                      x={svgW - padR + 6}
                      y={y + 3}
                      fill="#64748b"
                      fontSize="10"
                      fontFamily="IBM Plex Mono, monospace"
                    >
                      {pt.toFixed(1)}
                    </text>
                  </g>
                );
              })}

              {/* Volume bars */}
              {visibleBars.map((b, i) => {
                const x = padL + i * stepX + (stepX - candleW) / 2;
                const vh = (b.volume / Math.max(1, maxVol)) * volH;
                const y = volTop + volH - vh;
                const up = b.close >= b.open;
                return (
                  <rect
                    key={`v-${clampedStart + i}`}
                    x={x}
                    y={y}
                    width={candleW}
                    height={Math.max(1, vh)}
                    fill={up ? 'rgba(16, 185, 129, 0.25)' : 'rgba(239, 68, 68, 0.25)'}
                  />
                );
              })}

              {/* Candlesticks, Causal S&R Zone Bands, Trade Markers & Price Overlays */}
              <g clipPath={`url(#${clipPathId})`}>
                {/* Horizontal Support & Resistance Zone Bands (rendered behind candlesticks) */}
                {visibleSrZones.map((z) => {
                  const isSup = String(z.level_type || '').toLowerCase() === 'support';
                  const isMajor = z.classification === 'Major';
                  const x1 = padL + z.localStart * stepX;
                  const x2 = padL + (z.localEnd + 1) * stepX;
                  const yTop = yForPrice(z.zone_high);
                  const yBot = yForPrice(z.zone_low);
                  const rectY = Math.min(yTop, yBot);
                  const rectH = Math.max(3, Math.abs(yBot - yTop));
                  const fill = isSup
                    ? isMajor
                      ? 'rgba(16, 185, 129, 0.17)'
                      : 'rgba(16, 185, 129, 0.08)'
                    : isMajor
                      ? 'rgba(239, 68, 68, 0.17)'
                      : 'rgba(239, 68, 68, 0.08)';
                  const stroke = isSup
                    ? isMajor
                      ? 'rgba(16, 185, 129, 0.65)'
                      : 'rgba(16, 185, 129, 0.35)'
                    : isMajor
                      ? 'rgba(239, 68, 68, 0.65)'
                      : 'rgba(239, 68, 68, 0.35)';
                  return (
                    <g key={`srz-${z.zone_id}`}>
                      <rect
                        x={x1}
                        y={rectY}
                        width={Math.max(4, x2 - x1)}
                        height={rectH}
                        fill={fill}
                        stroke={stroke}
                        strokeWidth={isMajor ? 1.1 : 0.7}
                        strokeDasharray={isMajor ? undefined : '3 2'}
                      />
                      {isMajor && (x2 - x1) > 42 && (
                        <text
                          x={Math.min(svgW - padR - 4, x2 - 4)}
                          y={rectY + 9}
                          textAnchor="end"
                          fill={isSup ? '#34d399' : '#f87171'}
                          fontSize="8.5"
                          fontWeight="600"
                          fontFamily="IBM Plex Mono, monospace"
                        >
                          {isSup ? 'SUP' : 'RES'} {z.representative_price.toFixed(1)} · S{z.final_strength.toFixed(0)}
                        </text>
                      )}
                    </g>
                  );
                })}

                {visibleBars.map((b, i) => {
                  const fullIdx = clampedStart + i;
                  const cx = padL + i * stepX + stepX / 2;
                  const x = cx - candleW / 2;
                  const yHigh = yForPrice(b.high);
                  const yLow = yForPrice(b.low);
                  const yOpen = yForPrice(b.open);
                  const yClose = yForPrice(b.close);
                  const bodyTop = Math.min(yOpen, yClose);
                  const bodyH = Math.max(1.5, Math.abs(yClose - yOpen));
                  const up = b.close >= b.open;
                  const color = up ? '#10b981' : '#ef4444';
                  const barMarkers = markersByBar.get(fullIdx);
                  return (
                    <g key={`c-${fullIdx}`}>
                      <line x1={cx} y1={yHigh} x2={cx} y2={yLow} stroke={color} strokeWidth="1.1" />
                      <rect x={x} y={bodyTop} width={candleW} height={bodyH} fill={color} rx="0.5" />
                      {barMarkers?.map((m, mi) => {
                        const rawY = m.kind === 'EN' ? yLow + 14 + mi * 14 : yHigh - 10 - mi * 14;
                        const cy = Math.max(padT + 10, Math.min(padT + priceH - 8, rawY));
                        const stroke =
                          m.kind === 'EN' ? '#38bdf8' : m.kind === 'TP' ? '#10b981' : '#f87171';
                        const bg =
                          m.kind === 'EN' ? 'rgba(12, 74, 110, 0.92)' : m.kind === 'TP' ? 'rgba(6, 78, 59, 0.92)' : 'rgba(127, 29, 29, 0.92)';
                        return (
                          <g key={`m-${mi}`}>
                            <rect
                              x={cx - 10}
                              y={cy - 7}
                              width={20}
                              height={13}
                              rx="3"
                              fill={bg}
                              stroke={stroke}
                              strokeWidth="0.9"
                            />
                            <text
                              x={cx}
                              y={cy + 2.5}
                              textAnchor="middle"
                              fill={stroke}
                              fontSize="8.5"
                              fontWeight="700"
                              fontFamily="IBM Plex Mono, monospace"
                            >
                              {m.kind}
                            </text>
                          </g>
                        );
                      })}
                    </g>
                  );
                })}

                {/* Active Price-Scale Indicator Overlays */}
                {activeOverlays.map((ov) => (
                  <path
                    key={ov.id}
                    d={buildLinePath(ov.visibleValues)}
                    fill="none"
                    stroke={ov.color}
                    strokeWidth="1.5"
                    opacity="0.92"
                  />
                ))}
              </g>

              {/* Latest close horizontal dashed guide (only if in visible price range) */}
              {latestBar && latestInViewPriceRange && (
                <g>
                  <line
                    x1={padL}
                    y1={yForPrice(latestBar.close)}
                    x2={svgW - padR}
                    y2={yForPrice(latestBar.close)}
                    stroke="#38bdf8"
                    strokeDasharray="3 3"
                    strokeWidth="1"
                    opacity="0.6"
                  />
                  <rect
                    x={svgW - padR + 2}
                    y={yForPrice(latestBar.close) - 9}
                    width={60}
                    height={18}
                    rx="3"
                    fill="#0284c7"
                  />
                  <text
                    x={svgW - padR + 6}
                    y={yForPrice(latestBar.close) + 3}
                    fill="#f8fafc"
                    fontSize="10"
                    fontWeight="600"
                    fontFamily="IBM Plex Mono, monospace"
                  >
                    {latestBar.close.toFixed(1)}
                  </text>
                </g>
              )}

              {/* Dedicated Synchronized Oscillator Sub-Panes (RSI, MACD, ADX, Stoch, ATR, etc.) */}
              {oscillatorPanes.map((pane, pIdx) => {
                const pTop = mainChartH - padB + OSC_PANE_GAP + pIdx * (OSC_PANE_HEIGHT + OSC_PANE_GAP);
                const pBot = pTop + OSC_PANE_HEIGHT;
                const yForOsc = (v: number) =>
                  pTop + 6 + ((pane.maxVal - v) / Math.max(0.0001, pane.maxVal - pane.minVal)) * (OSC_PANE_HEIGHT - 12);
                const midTick = (pane.minVal + pane.maxVal) / 2;
                const oscTicks = [pane.maxVal, midTick, pane.minVal];
                const zeroY = yForOsc(0);
                return (
                  <g key={`osc-${pane.groupKey}`}>
                    <line x1={padL} y1={pTop} x2={svgW - padR} y2={pTop} stroke="#1e293b" strokeWidth="1" />
                    <rect
                      x={padL}
                      y={pTop}
                      width={plotW}
                      height={OSC_PANE_HEIGHT}
                      fill="rgba(15, 23, 42, 0.35)"
                    />

                    {/* Reference levels (e.g. 30/70 for RSI, 0 for MACD) */}
                    {pane.levels.map((lv) => {
                      const ly = yForOsc(lv);
                      return (
                        <line
                          key={`lv-${lv}`}
                          x1={padL}
                          y1={ly}
                          x2={svgW - padR}
                          y2={ly}
                          stroke="#334155"
                          strokeDasharray="3 3"
                          strokeWidth="0.9"
                        />
                      );
                    })}

                    {/* Oscillator right Y-axis labels */}
                    {oscTicks.map((tv, ti) => {
                      const ty = yForOsc(tv);
                      return (
                        <text
                          key={`ot-${ti}`}
                          x={svgW - padR + 6}
                          y={ty + 3}
                          fill="#64748b"
                          fontSize="9"
                          fontFamily="IBM Plex Mono, monospace"
                        >
                          {formatCompactAxisVal(tv)}
                        </text>
                      );
                    })}

                    {/* Pane series label in top-left */}
                    <text
                      x={padL + 4}
                      y={pTop + 11}
                      fill="#94a3b8"
                      fontSize="9"
                      fontWeight="600"
                      fontFamily="IBM Plex Mono, monospace"
                    >
                      {pane.series.map((s) => s.label).join(' · ')}
                    </text>

                    <g clipPath={`url(#${clipPathId}-osc-${pIdx})`}>
                      {pane.series.map((s) =>
                        s.kind === 'histogram' ? (
                          <g key={`hist-${s.id}`}>
                            {s.visibleValues.map((v, i) => {
                              if (v === null || !Number.isFinite(v)) return null;
                              const x = padL + i * stepX + (stepX - candleW) / 2;
                              const vy = yForOsc(v);
                              const topY = Math.min(zeroY, vy);
                              const bh = Math.max(1, Math.abs(vy - zeroY));
                              return (
                                <rect
                                  key={`h-${clampedStart + i}`}
                                  x={x}
                                  y={topY}
                                  width={candleW}
                                  height={bh}
                                  fill={v >= 0 ? 'rgba(16, 185, 129, 0.55)' : 'rgba(239, 68, 68, 0.55)'}
                                />
                              );
                            })}
                          </g>
                        ) : (
                          <path
                            key={`line-${s.id}`}
                            d={buildLinePath(s.visibleValues, yForOsc)}
                            fill="none"
                            stroke={s.color}
                            strokeWidth="1.4"
                            opacity="0.92"
                          />
                        )
                      )}
                    </g>

                    <line x1={padL} y1={pBot} x2={svgW - padR} y2={pBot} stroke="#1e293b" strokeWidth="0.7" />
                  </g>
                );
              })}

              {/* Bottom X-axis labels (rendered BEFORE hover crosshair badge so tooltip never bleeds through) */}
              {xTicks.map((t) => (
                <text
                  key={t.key}
                  x={t.x}
                  y={svgH - 8}
                  textAnchor="middle"
                  fill="#64748b"
                  fontSize="9.5"
                  fontFamily="IBM Plex Mono, monospace"
                >
                  {t.label}
                </text>
              ))}

              {/* Hover crosshair (vertical across price + oscillators, horizontal price guide) */}
              {!isDragging && hoverIdx !== null && visibleBars[hoverIdx] && (
                <g pointerEvents="none">
                  <line
                    x1={padL + hoverIdx * stepX + stepX / 2}
                    y1={padT}
                    x2={padL + hoverIdx * stepX + stepX / 2}
                    y2={svgH - padB}
                    stroke="#64748b"
                    strokeDasharray="3 3"
                    strokeWidth="1"
                  />
                  {hoverPriceY !== null && (
                    <>
                      <line
                        x1={padL}
                        y1={hoverPriceY}
                        x2={svgW - padR}
                        y2={hoverPriceY}
                        stroke="#64748b"
                        strokeDasharray="3 3"
                        strokeWidth="1"
                      />
                      <rect
                        x={svgW - padR + 2}
                        y={hoverPriceY - 9}
                        width={66}
                        height={18}
                        rx="3"
                        fill="#1e293b"
                        stroke="#475569"
                        strokeWidth="0.7"
                      />
                      <text
                        x={svgW - padR + 6}
                        y={hoverPriceY + 3}
                        fill="#e2e8f0"
                        fontSize="9.5"
                        fontFamily="IBM Plex Mono, monospace"
                      >
                        {priceForY(hoverPriceY).toFixed(1)}
                      </text>
                    </>
                  )}
                  <rect
                    x={Math.min(svgW - padR - 114, Math.max(padL, padL + hoverIdx * stepX - 54))}
                    y={svgH - padB + 4}
                    width={112}
                    height={18}
                    rx="3"
                    fill="#0f172a"
                    stroke="#475569"
                    strokeWidth="0.8"
                  />
                  <text
                    x={Math.min(svgW - padR - 58, Math.max(padL + 56, padL + hoverIdx * stepX + 2))}
                    y={svgH - padB + 16}
                    textAnchor="middle"
                    fill="#f8fafc"
                    fontSize="9.5"
                    fontWeight="600"
                    fontFamily="IBM Plex Mono, monospace"
                  >
                    {(visibleBars[hoverIdx].ts_ist || visibleBars[hoverIdx].trade_date)
                      .slice(0, 16)
                      .replace('T', ' ')}
                  </text>
                </g>
              )}
            </svg>

            {/* Interactive Timeline Scrubber / Pan Bar */}
            {bars.length > MIN_VISIBLE_BARS && (
              <div className="border-t border-slate-800/80 bg-[#090f1d] px-3 py-2">
                <div
                  role="slider"
                  aria-label="Chart timeline navigator"
                  aria-valuemin={1}
                  aria-valuemax={bars.length}
                  aria-valuenow={clampedStart + 1}
                  tabIndex={0}
                  onPointerDown={(e) => {
                    const track = e.currentTarget;
                    const rect = track.getBoundingClientRect();
                    const span = Math.max(1, clampedEnd - clampedStart);
                    const total = bars.length;
                    const jumpToClientX = (clientX: number) => {
                      const frac = Math.max(0, Math.min(1, (clientX - rect.left) / Math.max(1, rect.width)));
                      const centerIdx = Math.round(frac * total);
                      const nextStart = Math.max(0, Math.min(total - span, centerIdx - Math.floor(span / 2)));
                      setViewRange({ start: nextStart, end: nextStart + span });
                    };
                    jumpToClientX(e.clientX);
                    const onMove = (ev: PointerEvent) => jumpToClientX(ev.clientX);
                    const onUp = () => {
                      window.removeEventListener('pointermove', onMove);
                      window.removeEventListener('pointerup', onUp);
                    };
                    window.addEventListener('pointermove', onMove);
                    window.addEventListener('pointerup', onUp);
                  }}
                  className="relative h-4 w-full cursor-pointer select-none rounded bg-slate-900/90 ring-1 ring-inset ring-slate-800"
                >
                  <div
                    className="absolute top-0.5 bottom-0.5 rounded bg-sky-500/35 ring-1 ring-sky-400/70 transition-[left,width] duration-75"
                    style={{
                      left: `${(clampedStart / Math.max(1, bars.length)) * 100}%`,
                      width: `${Math.max(4, ((clampedEnd - clampedStart) / Math.max(1, bars.length)) * 100)}%`,
                    }}
                  />
                </div>
              </div>
            )}

            {/* Compact interactive status footer with data-source provenance (C-18) */}
            {dataSourceMeta && (dataSourceMeta.isSynthetic || dataSourceMeta.isStale) && (
              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-amber-900/60 bg-amber-950/35 px-3 py-1.5 text-[11px] text-amber-200">
                <span>
                  {dataSourceMeta.isSynthetic
                    ? `Synthetic / sample preview data (${dataSourceMeta.source}). Connect a live market data provider before building rules.`
                    : `Cached preview data ends ${dataSourceMeta.latestBarDate || 'earlier'} (>5 days old). Click refresh to pull latest real bars.`}
                </span>
                <button
                  type="button"
                  onClick={() => void fetchBars(activeSymbol, timeframe, true)}
                  className="rounded border border-amber-600/70 bg-amber-900/40 px-2 py-0.5 font-mono text-[10px] font-semibold text-amber-100 hover:bg-amber-800/60"
                >
                  Refresh Latest
                </button>
              </div>
            )}
            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-800/80 bg-[#0b1120] px-3 py-1.5 font-mono text-[10px] text-slate-500">
              <span>
                Bars {clampedStart + 1}–{clampedEnd} of {bars.length}
                {visibleBars.length > 0 && (
                  <>
                    {' · '}
                    {(visibleBars[0].trade_date || visibleBars[0].ts_ist.slice(0, 10))} →{' '}
                    {(visibleBars[visibleBars.length - 1].trade_date ||
                      visibleBars[visibleBars.length - 1].ts_ist.slice(0, 10))}
                  </>
                )}
                {dataSourceMeta && (
                  <>
                    {' · '}
                    <span className={dataSourceMeta.isSynthetic || dataSourceMeta.isStale ? 'text-amber-400' : 'text-sky-400/90'}>
                      {dataSourceMeta.timeframe} · Source: {dataSourceMeta.source.toUpperCase()} ({dataSourceMeta.adjustmentMode})
                    </span>
                  </>
                )}
              </span>
              <span className="font-sans">
                Scroll to zoom · Drag chart or timeline bar to pan · Double-click to reset
              </span>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
