import { useEffect, useMemo, useRef, useState } from 'react';
import { ArrowLeft, Check, Play, RefreshCw, SlidersHorizontal, Square } from 'lucide-react';
import { apiFetch } from '../../utils/authClient';
import type {
  MonteCarloResult,
  MonteCarloTradeInput,
  OptimizableParamSpec,
  OptimizerResult,
  OptimizerTrialRow,
  StreakMetaPayload,
  VisualRuleDef,
} from './types';

export interface OptimizerBaseConfig {
  strategyMode: 'python' | 'visual';
  strategyId: string;
  strategyName: string;
  pythonParams?: Record<string, unknown>;
  ruleDef?: VisualRuleDef;
  btMode: 'portfolio' | 'individual';
  allocationMode: string;
  capitalPerTrade?: number;
  maxOpenPositions: number;
  initialCapital: number;
  symbols: string[];
  universe?: string;
  timeframe: string;
  fromDate: string;
  toDate: string;
  startTime?: string;
  endTime?: string;
  holdingType: 'MIS' | 'CNC';
  strategyCycle?: number;
  side: 'BUY' | 'SELL' | 'BOTH';
  shortIntradayOnly: boolean;
  stopLossPct: number;
  takeProfitPct: number;
  trailingSlPct: number;
  trailTriggerPct: number;
  trailStepPct: number;
  intradaySquareOffTime?: string;
  chargesProfile: string;
  segment: string;
}

interface ParamRowState extends OptimizableParamSpec {
  enabled: boolean;
  minVal: number;
  maxVal: number;
  stepVal: number;
  selectedOptions: string[];
}

interface Props {
  meta: StreakMetaPayload;
  baseConfig: OptimizerBaseConfig;
  onBack: () => void;
  onApplyParams: (
    candidate: Record<string, number | string>,
    opts?: { runBacktest?: boolean; overrideSymbols?: string[]; overrideFrom?: string; overrideTo?: string; overrideBtMode?: 'portfolio' | 'individual' }
  ) => void;
}

const fmtInr = (v: number) =>
  `₹${v.toLocaleString('en-IN', { maximumFractionDigits: 2 })}`;

const fmtPct = (v: number) => `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`;

const fmtPf = (
  val: number | null | undefined,
  infinite?: boolean,
  display?: string,
): string => {
  if (display) return display;
  if (infinite) return '∞';
  if (val === null || val === undefined) return '—';
  return String(val);
};

function countSteps(row: ParamRowState): number {
  if (!row.enabled) return 1;
  if (row.type === 'str') return Math.max(1, row.selectedOptions.length);
  const step = row.stepVal > 0 ? row.stepVal : row.type === 'int' ? 1 : 0.5;
  const lo = Math.min(row.minVal, row.maxVal);
  const hi = Math.max(row.minVal, row.maxVal);
  return Math.max(1, Math.min(40, Math.floor((hi - lo) / step + 1e-9) + 1));
}

function formatParamShort(key: string, val: number | string, axes: Array<{ key: string; label: string }>): string {
  const ax = axes.find((a) => a.key === key);
  let shortLabel = ax?.label || key;
  shortLabel = shortLabel
    .replace(/^Entry #(\d+)\s*·\s*/i, 'E$1 ')
    .replace(/^Exit #(\d+)\s*·\s*/i, 'X$1 ')
    .replace(/\s*\(%\)\s*$/i, '')
    .replace(/Volume Multiple \(x Vol SMA\)/i, 'Vol×')
    .replace(/Volume SMA Period/i, 'VolSMA')
    .replace(/Prior High Range Bars/i, 'HiRng')
    .replace(/Prior Low Range Bars/i, 'LoRng')
    .replace(/Breakeven \/ Trail Trigger/i, 'TrailTrig')
    .replace(/Max Open Positions/i, 'MaxPos');
  return `${shortLabel}=${val}`;
}

export function BacktestOptimizerPanel({ meta, baseConfig, onBack, onApplyParams }: Props) {
  const [paramRows, setParamRows] = useState<ParamRowState[]>([]);
  const [loadingParams, setLoadingParams] = useState(true);

  // Mode & Date overrides inside Optimizer
  const [optBtMode, setOptBtMode] = useState<'portfolio' | 'individual'>(baseConfig.btMode);
  const [optFromDate, setOptFromDate] = useState(baseConfig.fromDate);
  const [optToDate, setOptToDate] = useState(baseConfig.toDate);
  const [optCapital, setOptCapital] = useState(baseConfig.initialCapital);
  const [optCharges, setOptCharges] = useState(baseConfig.chargesProfile);

  // Validation & Search settings
  const [validationMode, setValidationMode] = useState<'date_split' | 'symbol_split' | 'combined_split' | 'walk_forward'>('date_split');
  const [trainRatioPct, setTrainRatioPct] = useState(70);
  const [wfMode, setWfMode] = useState<'rolling' | 'anchored'>('rolling');
  const [wfFolds, setWfFolds] = useState(4);

  // OOS symbol selection (for symbol_split and combined_split)
  const [oosSourceType, setOosSourceType] = useState<'custom' | 'basket' | 'universe'>('custom');
  const [oosCustomText, setOosCustomText] = useState('AXISBANK, ICICIBANK, LT, SUNPHARMA, WIPRO');
  const [oosBasketId, setOosBasketId] = useState(() => meta.baskets?.[0]?.id || '');
  const [oosUniverse, setOosUniverse] = useState('NIFTY50');

  // Search method & objective
  const [searchMethod, setSearchMethod] = useState<'grid' | 'random' | 'bayesian'>('grid');
  const [maxTrials, setMaxTrials] = useState(80);
  const [objective, setObjective] = useState<'calmar' | 'profit_factor' | 'sharpe' | 'composite' | 'net_return'>('calmar');
  const [minTrades, setMinTrades] = useState(5);
  const [maxDdCap, setMaxDdCap] = useState<string>('');
  const [topKOos, setTopKOos] = useState(8);

  // Job execution state
  const [running, setRunning] = useState(false);
  const [activeJobId, setActiveJobId] = useState<string | null>(null);
  const [progressPct, setProgressPct] = useState(0);
  const [progressMsg, setProgressMsg] = useState('');
  const [error, setError] = useState('');
  const [result, setResult] = useState<OptimizerResult | null>(null);

  // Result display tabs & interactive heatmap axes
  const [resultTab, setResultTab] = useState<'ranked' | 'heatmap' | 'walk_forward' | 'monte_carlo'>('ranked');
  const [heatXKey, setHeatXKey] = useState('');
  const [heatYKey, setHeatYKey] = useState('');
  const [selectedTrialId, setSelectedTrialId] = useState<number | null>(null);
  const pollRef = useRef<number | null>(null);

  // Phase 2: Interactive Monte Carlo stress controls
  const [mcResult, setMcResult] = useState<MonteCarloResult | null>(null);
  const [mcTargetKey, setMcTargetKey] = useState<string>('recommended');
  const [mcMode, setMcMode] = useState<'shuffle' | 'resample'>('shuffle');
  const [mcSims, setMcSims] = useState<number>(500);
  const [mcSkipPct, setMcSkipPct] = useState<number>(5);
  const [mcExtraSlipBps, setMcExtraSlipBps] = useState<number>(2);
  const [mcRunning, setMcRunning] = useState(false);
  const [mcError, setMcError] = useState('');

  // Fetch auto-discovered tunable parameters for this strategy (Python or Visual)
  useEffect(() => {
    let cancelled = false;
    setLoadingParams(true);
    setError('');
    (async () => {
      try {
        const res = await apiFetch('/api/streak/backtest/optimize/params', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            strategy_mode: baseConfig.strategyMode,
            strategy: baseConfig.strategyId,
            params: baseConfig.pythonParams,
            rule_def: baseConfig.ruleDef,
            mode: optBtMode,
            risk_defaults: {
              stop_loss_pct: baseConfig.stopLossPct,
              take_profit_pct: baseConfig.takeProfitPct,
              trailing_sl_pct: baseConfig.trailingSlPct,
              trail_trigger_pct: baseConfig.trailTriggerPct,
              trail_step_pct: baseConfig.trailStepPct,
              max_open_positions: baseConfig.maxOpenPositions,
            },
          }),
        });
        const body = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(body.detail || 'Could not load tunable parameters.');
        if (cancelled) return;
        const specs: OptimizableParamSpec[] = Array.isArray(body.params) ? body.params : [];
        // Enable the first 2 strategy/rule params (or 1 strategy + Stop Loss) by default for instant usability
        let autoEnabled = 0;
        const nextRows: ParamRowState[] = specs.map((sp) => {
          const isNumeric = sp.type === 'int' || sp.type === 'float';
          const shouldEnable = isNumeric && autoEnabled < 2 && (sp.group !== 'risk' || sp.key === 'risk:stop_loss_pct');
          if (shouldEnable) autoEnabled += 1;
          return {
            ...sp,
            enabled: shouldEnable,
            minVal: sp.min ?? Number(sp.default ?? 1),
            maxVal: sp.max ?? Number(sp.default ?? 5),
            stepVal: sp.step ?? (sp.type === 'int' ? 1 : 0.5),
            selectedOptions: sp.options ? [...sp.options] : [],
          };
        });
        if (autoEnabled === 0 && nextRows.length > 0) {
          nextRows[0].enabled = true;
        }
        setParamRows(nextRows);
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : 'Failed to inspect strategy parameters.');
        }
      } finally {
        if (!cancelled) setLoadingParams(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [
    baseConfig.strategyMode,
    baseConfig.strategyId,
    optBtMode,
    baseConfig.stopLossPct,
    baseConfig.takeProfitPct,
    baseConfig.trailingSlPct,
    baseConfig.trailTriggerPct,
    baseConfig.trailStepPct,
    baseConfig.maxOpenPositions,
  ]);

  // Cleanup polling interval on unmount
  useEffect(() => {
    return () => {
      if (pollRef.current !== null) {
        window.clearInterval(pollRef.current);
      }
    };
  }, []);

  const enabledRows = useMemo(() => paramRows.filter((r) => r.enabled), [paramRows]);

  const totalGridCombos = useMemo(() => {
    if (enabledRows.length === 0) return 0;
    return enabledRows.reduce((acc, r) => acc * countSteps(r), 1);
  }, [enabledRows]);

  const updateRow = (key: string, patch: Partial<ParamRowState>) => {
    setParamRows((prev) => prev.map((r) => (r.key === key ? { ...r, ...patch } : r)));
  };

  const stopPolling = () => {
    if (pollRef.current !== null) {
      window.clearInterval(pollRef.current);
      pollRef.current = null;
    }
  };

  const handleCancelJob = async () => {
    if (!activeJobId) return;
    try {
      await apiFetch(`/api/analytics/jobs/${encodeURIComponent(activeJobId)}/cancel`, {
        method: 'POST',
      });
      setProgressMsg('Cancelling optimization job...');
    } catch {
      // Ignore cancel error if already finished
    }
  };

  const handleRunOptimization = async () => {
    if (enabledRows.length === 0) {
      setError('Enable at least one parameter to optimize.');
      return;
    }
    setError('');
    setRunning(true);
    setProgressPct(2);
    setProgressMsg('Submitting optimization job...');
    setSelectedTrialId(null);

    const paramSpace = enabledRows.map((r) => {
      if (r.type === 'str') {
        return {
          key: r.key,
          label: r.label,
          type: 'str',
          values: r.selectedOptions.length ? r.selectedOptions : r.options || [String(r.default)],
        };
      }
      return {
        key: r.key,
        label: r.label,
        type: r.type,
        min: r.minVal,
        max: r.maxVal,
        step: r.stepVal,
      };
    });

    const parsedOosSyms = oosCustomText
      .split(/[\s,]+/)
      .map((s) => s.trim().toUpperCase())
      .filter(Boolean);

    const payload: Record<string, unknown> = {
      mode: optBtMode,
      allocation_mode: baseConfig.allocationMode,
      capital_per_trade: baseConfig.allocationMode === 'fixed_capital' ? baseConfig.capitalPerTrade : undefined,
      max_open_positions: baseConfig.maxOpenPositions,
      strategy: baseConfig.strategyMode === 'python' ? baseConfig.strategyId : (baseConfig.ruleDef?.id ? `visual:${baseConfig.ruleDef.id}` : 'visual:inline'),
      rule_def: baseConfig.strategyMode === 'visual' ? baseConfig.ruleDef : undefined,
      params: baseConfig.strategyMode === 'python' ? baseConfig.pythonParams : undefined,
      symbols: baseConfig.universe ? undefined : baseConfig.symbols,
      universe: baseConfig.universe,
      exchange: 'NSE',
      timeframe: baseConfig.timeframe,
      from_date: optFromDate,
      to_date: optToDate,
      start_time: baseConfig.startTime,
      end_time: baseConfig.endTime,
      holding_type: baseConfig.holdingType,
      strategy_cycle: baseConfig.strategyCycle,
      side: baseConfig.side,
      short_intraday_only: baseConfig.shortIntradayOnly,
      initial_capital: optCapital,
      stop_loss_pct: baseConfig.stopLossPct,
      take_profit_pct: baseConfig.takeProfitPct,
      trailing_sl_pct: baseConfig.trailTriggerPct > 0 ? 0 : baseConfig.trailingSlPct,
      trail_trigger_pct: baseConfig.trailTriggerPct,
      trail_step_pct: baseConfig.trailStepPct,
      intraday_square_off_time: baseConfig.intradaySquareOffTime,
      charges_profile: optCharges,
      segment: baseConfig.segment,
      param_space: paramSpace,
      search_method: searchMethod,
      max_trials: maxTrials,
      validation_mode: validationMode,
      train_ratio: trainRatioPct / 100.0,
      wf_folds: wfFolds,
      wf_mode: wfMode,
      objective,
      min_trades: minTrades,
      max_drawdown_cap: maxDdCap.trim() ? Number(maxDdCap) : undefined,
      top_k_oos: topKOos,
      async_job: true,
    };

    if (validationMode === 'symbol_split' || validationMode === 'combined_split') {
      if (oosSourceType === 'basket') {
        payload.oos_basket_id = oosBasketId;
      } else if (oosSourceType === 'universe') {
        payload.oos_universe = oosUniverse;
      } else {
        payload.oos_symbols = parsedOosSyms;
      }
    }

    try {
      const res = await apiFetch('/api/streak/backtest/optimize', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Optimization failed to start.');

      if (!body.async && body.optimization_id) {
        handleCompletedResult(body as OptimizerResult);
        setRunning(false);
        return;
      }

      const jobId = body.job?.job_id as string | undefined;
      if (!jobId) throw new Error('Server did not return a job ID.');
      setActiveJobId(jobId);

      stopPolling();
      pollRef.current = window.setInterval(async () => {
        try {
          const jr = await apiFetch(`/api/analytics/jobs/${encodeURIComponent(jobId)}`);
          const jb = await jr.json().catch(() => ({}));
          if (!jr.ok) {
            stopPolling();
            setRunning(false);
            setActiveJobId(null);
            setError(jb.detail || 'Failed polling optimization job.');
            return;
          }
          const job = jb.job || jb;
          setProgressPct(Number(job.progress_pct ?? 0));
          setProgressMsg(String(job.progress_message || 'Running optimization...'));
          if (job.status === 'COMPLETED') {
            stopPolling();
            setRunning(false);
            setActiveJobId(null);
            if (job.result) {
              handleCompletedResult(job.result as OptimizerResult);
            }
          } else if (job.status === 'FAILED' || job.status === 'CANCELLED') {
            stopPolling();
            setRunning(false);
            setActiveJobId(null);
            setError(job.error || (job.status === 'CANCELLED' ? 'Optimization cancelled.' : 'Optimization failed.'));
          }
        } catch (pollErr) {
          stopPolling();
          setRunning(false);
          setActiveJobId(null);
          setError(pollErr instanceof Error ? pollErr.message : 'Lost connection while polling job.');
        }
      }, 650);
    } catch (err) {
      setRunning(false);
      setActiveJobId(null);
      setError(err instanceof Error ? err.message : 'Optimization failed.');
    }
  };

  const handleCompletedResult = (res: OptimizerResult) => {
    setResult(res);
    setMcResult(res.monte_carlo || null);
    setMcTargetKey('recommended');
    setMcMode(res.monte_carlo?.config?.mode || 'shuffle');
    setMcSims(res.monte_carlo?.config?.simulations || 500);
    setMcSkipPct(res.monte_carlo?.config?.skip_trade_pct ?? 5);
    setMcExtraSlipBps(res.monte_carlo?.config?.extra_slippage_bps ?? 2);
    setMcError('');
    const multiAxes = (res.axes || []).filter((a) => a.values.length >= 2);
    if (multiAxes.length >= 2) {
      setHeatXKey(multiAxes[0].key);
      setHeatYKey(multiAxes[1].key);
    } else {
      setHeatXKey('');
      setHeatYKey('');
    }
    if (res.validation_mode === 'walk_forward' && res.walk_forward) {
      setResultTab('walk_forward');
    } else {
      setResultTab('ranked');
    }
  };

  // Resolve Monte Carlo candidate options (Recommended / WF Stitched + any Top-K trial with trades)
  const mcCandidateOptions = useMemo(() => {
    if (!result) return [];
    const opts: Array<{
      key: string;
      label: string;
      sourceLabel: string;
      trades: MonteCarloTradeInput[];
      initialCapital: number;
    }> = [];
    if (result.mc_trades && result.mc_trades.length > 0) {
      opts.push({
        key: 'recommended',
        label: result.walk_forward ? 'Walk-Forward Stitched OOS' : 'Top #1 Recommended',
        sourceLabel:
          result.mc_source === 'walk_forward_oos'
            ? 'Stitched OOS Trades'
            : result.mc_source === 'oos'
              ? 'Out-of-Sample Trades'
              : 'In-Sample Trades',
        trades: result.mc_trades,
        initialCapital: result.mc_initial_capital || optCapital,
      });
    }
    for (const tr of result.trials) {
      if (!tr.mc_trades || tr.mc_trades.length < 2) continue;
      if (tr.rank === 1 && !result.walk_forward && opts.length > 0) continue;
      const summary = Object.entries(tr.params)
        .map(([k, v]) => formatParamShort(k, v, result.axes))
        .join(' · ');
      opts.push({
        key: `trial:${tr.trial_id}`,
        label: `#${tr.rank ?? tr.trial_id} · ${summary}`,
        sourceLabel: tr.mc_source === 'oos' ? 'Out-of-Sample Trades' : 'In-Sample Trades',
        trades: tr.mc_trades,
        initialCapital: tr.mc_initial_capital || tr.is_metrics.initial_capital || optCapital,
      });
    }
    return opts;
  }, [result, optCapital]);

  const handleRunMonteCarlo = async (overrideTargetKey?: string) => {
    if (!result) return;
    const keyToUse = overrideTargetKey ?? mcTargetKey;
    const chosen = mcCandidateOptions.find((o) => o.key === keyToUse) || mcCandidateOptions[0];
    if (!chosen || chosen.trades.length < 2) {
      setMcError('At least 2 realized trades are required to run Monte Carlo stress testing.');
      return;
    }
    setMcError('');
    setMcRunning(true);
    try {
      const res = await apiFetch('/api/streak/backtest/optimize/monte-carlo', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          trades: chosen.trades,
          initial_capital: chosen.initialCapital,
          simulations: mcSims,
          mode: mcMode,
          skip_trade_pct: mcSkipPct,
          extra_slippage_bps: mcExtraSlipBps,
          seed: 42,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Monte Carlo stress test failed.');
      setMcResult(body as MonteCarloResult);
    } catch (err) {
      setMcError(err instanceof Error ? err.message : 'Monte Carlo stress test failed.');
    } finally {
      setMcRunning(false);
    }
  };

  // Dynamic 2D Heatmap computed from all returned trials for any chosen (X, Y) axes
  const heatmapData = useMemo(() => {
    if (!result) return null;
    const multiAxes = result.axes.filter((a) => a.values.length >= 2);
    if (multiAxes.length < 2) return null;
    const xAxis = multiAxes.find((a) => a.key === heatXKey) || multiAxes[0];
    const yAxis = multiAxes.find((a) => a.key === heatYKey && a.key !== xAxis.key) || multiAxes.find((a) => a.key !== xAxis.key)!;
    const otherKeys = result.axes.map((a) => a.key).filter((k) => k !== xAxis.key && k !== yAxis.key);
    const anchor = result.recommended_params || result.trials[0]?.params || {};

    const cellMap = new Map<string, OptimizerTrialRow>();
    const scores: number[] = [];
    for (const tr of result.trials) {
      const matchesFixed = otherKeys.every((ok) => tr.params[ok] === anchor[ok]);
      if (!matchesFixed) continue;
      const k = `${String(tr.params[xAxis.key])}__${String(tr.params[yAxis.key])}`;
      cellMap.set(k, tr);
      if (tr.is_metrics.score > -500) scores.push(tr.is_metrics.score);
    }
    const minS = scores.length ? Math.min(...scores) : 0;
    const maxS = scores.length ? Math.max(...scores) : 1;
    return { xAxis, yAxis, otherKeys, anchor, cellMap, minS, maxS };
  }, [result, heatXKey, heatYKey]);

  const renderStitchedCurve = () => {
    const wf = result?.walk_forward;
    if (!wf || wf.stitched_equity_curve.length < 2) return null;
    const pts = wf.stitched_equity_curve;
    const W = 860;
    const H = 220;
    const padL = 72;
    const padR = 16;
    const padT = 18;
    const padB = 28;
    const vals = pts.map((p) => p.equity);
    const minY = Math.min(...vals, wf.stitched_initial_capital);
    const maxY = Math.max(...vals, wf.stitched_initial_capital);
    const spanY = Math.max(100, maxY - minY);
    const sx = (i: number) => padL + (i / Math.max(1, pts.length - 1)) * (W - padL - padR);
    const sy = (v: number) => padT + ((maxY - v) / spanY) * (H - padT - padB);
    const baseY = sy(wf.stitched_initial_capital);
    const dPath = pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${sx(i).toFixed(1)},${sy(p.equity).toFixed(1)}`).join(' ');
    const isUp = wf.stitched_net_pnl >= 0;

    // Fold boundary markers
    const foldStarts: Array<{ idx: number; fold: number }> = [];
    let lastFold: number | undefined;
    pts.forEach((p, idx) => {
      if (p.fold !== undefined && p.fold !== lastFold) {
        if (lastFold !== undefined) foldStarts.push({ idx, fold: p.fold });
        lastFold = p.fold;
      }
    });

    return (
      <div className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-400">
          <span className="font-semibold text-slate-200">Stitched Out-of-Sample Equity Curve (Strictly Unseen Folds)</span>
          <span className="font-mono tabular-nums text-[11px]">
            {pts[0].date} → {pts[pts.length - 1].date} · {wf.folds.length} {wf.wf_mode} folds
          </span>
        </div>
        <svg viewBox={`0 0 ${W} ${H}`} className="h-[220px] w-full">
          <rect x={padL} y={padT} width={W - padL - padR} height={H - padT - padB} fill="#090e1a" rx={6} />
          <line x1={padL} y1={baseY} x2={W - padR} y2={baseY} stroke="#475569" strokeDasharray="4 4" strokeWidth={1} />
          {foldStarts.map((fs) => (
            <g key={fs.fold}>
              <line x1={sx(fs.idx)} y1={padT} x2={sx(fs.idx)} y2={H - padB} stroke="#1e293b" strokeDasharray="3 3" strokeWidth={1} />
              <text x={sx(fs.idx) + 4} y={padT + 12} fill="#64748b" fontSize="9.5" fontFamily="IBM Plex Mono">
                F{fs.fold}
              </text>
            </g>
          ))}
          <path d={dPath} fill="none" stroke={isUp ? '#34d399' : '#f87171'} strokeWidth={2} />
          <text x={padL - 8} y={padT + 10} textAnchor="end" fill="#94a3b8" fontSize="10" fontFamily="IBM Plex Mono">
            {Math.round(maxY).toLocaleString('en-IN')}
          </text>
          <text x={padL - 8} y={baseY + 3} textAnchor="end" fill="#cbd5e1" fontSize="10" fontFamily="IBM Plex Mono">
            Base
          </text>
          <text x={padL - 8} y={H - padB} textAnchor="end" fill="#94a3b8" fontSize="10" fontFamily="IBM Plex Mono">
            {Math.round(minY).toLocaleString('en-IN')}
          </text>
          <text x={padL} y={H - 8} fill="#64748b" fontSize="10" fontFamily="IBM Plex Mono">
            {pts[0].date}
          </text>
          <text x={W - padR} y={H - 8} textAnchor="end" fill="#64748b" fontSize="10" fontFamily="IBM Plex Mono">
            {pts[pts.length - 1].date}
          </text>
        </svg>
      </div>
    );
  };

  const renderBayesianConvergence = () => {
    const hist = result?.bayesian_history;
    if (!hist || hist.length < 2) return null;
    const validPts = hist.filter((p) => p.score > -500);
    if (validPts.length < 2) return null;
    const W = 860;
    const H = 148;
    const padL = 58;
    const padR = 16;
    const padT = 16;
    const padB = 24;
    const allScores = validPts.flatMap((p) => [p.score, p.best_score]);
    const minY = Math.min(...allScores);
    const maxY = Math.max(...allScores);
    const spanY = Math.max(0.1, maxY - minY);
    const maxTrial = Math.max(2, hist[hist.length - 1].trial);
    const sx = (t: number) => padL + ((t - 1) / Math.max(1, maxTrial - 1)) * (W - padL - padR);
    const sy = (v: number) => padT + ((maxY - v) / spanY) * (H - padT - padB);

    const bestPath = validPts
      .map((p, i) => `${i === 0 ? 'M' : 'L'}${sx(p.trial).toFixed(1)},${sy(p.best_score).toFixed(1)}`)
      .join(' ');
    const firstTpe = hist.find((p) => p.phase === 'tpe');
    const finalBest = validPts[validPts.length - 1].best_score;

    return (
      <div className="rounded-xl border border-slate-800 bg-[#111827] px-5 py-4 space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
          <span className="font-semibold text-slate-200">
            Bayesian TPE Adaptive Convergence ({result.validation_mode === 'walk_forward' ? 'Final Fold' : 'In-Sample'})
          </span>
          <div className="flex items-center gap-4 font-mono text-[11px] text-slate-400 tabular-nums">
            <span className="inline-flex items-center gap-1.5">
              <span className="inline-block h-2 w-2 rounded-full bg-amber-400" />
              Warmup Explore
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="inline-block h-2 w-2 rounded-full bg-sky-400" />
              TPE Guided
            </span>
            <span className="inline-flex items-center gap-1.5 text-emerald-300">
              Best {result.objective}: {finalBest.toFixed(2)}
            </span>
          </div>
        </div>
        <svg viewBox={`0 0 ${W} ${H}`} className="h-[148px] w-full">
          <rect x={padL} y={padT} width={W - padL - padR} height={H - padT - padB} fill="#090e1a" rx={6} />
          {firstTpe && (
            <g>
              <line
                x1={sx(firstTpe.trial)}
                y1={padT}
                x2={sx(firstTpe.trial)}
                y2={H - padB}
                stroke="#334155"
                strokeDasharray="3 3"
                strokeWidth={1}
              />
              <text
                x={sx(firstTpe.trial) + 5}
                y={padT + 11}
                fill="#7dd3fc"
                fontSize="9.5"
                fontFamily="IBM Plex Mono"
              >
                TPE Start (#{firstTpe.trial})
              </text>
            </g>
          )}
          <path d={bestPath} fill="none" stroke="#34d399" strokeWidth={2} />
          {validPts.map((p) => (
            <circle
              key={p.trial}
              cx={sx(p.trial)}
              cy={sy(p.score)}
              r={2.8}
              fill={p.phase === 'tpe' ? '#38bdf8' : '#fbbf24'}
              opacity={p.feasible ? 0.9 : 0.35}
            />
          ))}
          <text x={padL - 8} y={padT + 10} textAnchor="end" fill="#94a3b8" fontSize="10" fontFamily="IBM Plex Mono">
            {maxY.toFixed(2)}
          </text>
          <text x={padL - 8} y={H - padB} textAnchor="end" fill="#94a3b8" fontSize="10" fontFamily="IBM Plex Mono">
            {minY.toFixed(2)}
          </text>
          <text x={padL} y={H - 6} fill="#64748b" fontSize="10" fontFamily="IBM Plex Mono">
            Trial 1
          </text>
          <text x={W - padR} y={H - 6} textAnchor="end" fill="#64748b" fontSize="10" fontFamily="IBM Plex Mono">
            Trial {maxTrial}
          </text>
        </svg>
      </div>
    );
  };

  const renderMonteCarloFanChart = (mc: MonteCarloResult) => {
    const pts = mc.fan_curve;
    if (!pts || pts.length < 2) return null;
    const W = 860;
    const H = 240;
    const padL = 74;
    const padR = 16;
    const padT = 18;
    const padB = 28;
    const initCap = mc.config.initial_capital;
    const allVals = pts.flatMap((p) => [p.p5, p.p95, p.actual, initCap]);
    const minY = Math.min(...allVals);
    const maxY = Math.max(...allVals);
    const spanY = Math.max(100, maxY - minY);
    const sx = (i: number) => padL + (i / Math.max(1, pts.length - 1)) * (W - padL - padR);
    const sy = (v: number) => padT + ((maxY - v) / spanY) * (H - padT - padB);
    const baseY = sy(initCap);

    const buildBandPath = (upperKey: 'p95' | 'p75', lowerKey: 'p5' | 'p25') => {
      const top = pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${sx(i).toFixed(1)},${sy(p[upperKey]).toFixed(1)}`).join(' ');
      const bot = [...pts]
        .reverse()
        .map((p, ri) => {
          const origI = pts.length - 1 - ri;
          return `L${sx(origI).toFixed(1)},${sy(p[lowerKey]).toFixed(1)}`;
        })
        .join(' ');
      return `${top} ${bot} Z`;
    };

    const p50Path = pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${sx(i).toFixed(1)},${sy(p.p50).toFixed(1)}`).join(' ');
    const actualPath = pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${sx(i).toFixed(1)},${sy(p.actual).toFixed(1)}`).join(' ');

    return (
      <div className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
          <span className="font-semibold text-slate-200">
            Equity Confidence Fan ({mc.config.simulations.toLocaleString('en-IN')} Simulated Paths)
          </span>
          <div className="flex flex-wrap items-center gap-3 font-mono text-[11px] text-slate-400">
            <span className="inline-flex items-center gap-1.5">
              <span className="inline-block h-2.5 w-2.5 rounded-sm bg-sky-400/20 border border-sky-400/40" />
              P5–P95
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="inline-block h-2.5 w-2.5 rounded-sm bg-sky-400/35" />
              P25–P75
            </span>
            <span className="inline-flex items-center gap-1.5 text-sky-300">
              <span className="inline-block h-0.5 w-3 bg-sky-400" />
              P50 Median
            </span>
            <span className="inline-flex items-center gap-1.5 text-emerald-300">
              <span className="inline-block h-0.5 w-3 border-t border-dashed border-emerald-400" />
              Actual Order
            </span>
          </div>
        </div>
        <svg viewBox={`0 0 ${W} ${H}`} className="h-[240px] w-full">
          <rect x={padL} y={padT} width={W - padL - padR} height={H - padT - padB} fill="#090e1a" rx={6} />
          <line x1={padL} y1={baseY} x2={W - padR} y2={baseY} stroke="#475569" strokeDasharray="4 4" strokeWidth={1} />
          <path d={buildBandPath('p95', 'p5')} fill="rgba(56, 189, 248, 0.12)" />
          <path d={buildBandPath('p75', 'p25')} fill="rgba(56, 189, 248, 0.22)" />
          <path d={p50Path} fill="none" stroke="#38bdf8" strokeWidth={2.2} />
          <path d={actualPath} fill="none" stroke="#34d399" strokeDasharray="5 3" strokeWidth={1.6} />
          <text x={padL - 8} y={padT + 10} textAnchor="end" fill="#94a3b8" fontSize="10" fontFamily="IBM Plex Mono">
            {Math.round(maxY).toLocaleString('en-IN')}
          </text>
          <text x={padL - 8} y={baseY + 3} textAnchor="end" fill="#cbd5e1" fontSize="10" fontFamily="IBM Plex Mono">
            Base
          </text>
          <text x={padL - 8} y={H - padB} textAnchor="end" fill="#94a3b8" fontSize="10" fontFamily="IBM Plex Mono">
            {Math.round(minY).toLocaleString('en-IN')}
          </text>
          <text x={padL} y={H - 8} fill="#64748b" fontSize="10" fontFamily="IBM Plex Mono">
            Trade 0
          </text>
          <text x={W - padR} y={H - 8} textAnchor="end" fill="#64748b" fontSize="10" fontFamily="IBM Plex Mono">
            Trade {mc.config.trade_count}
          </text>
        </svg>
      </div>
    );
  };

  const renderDrawdownHistogram = (mc: MonteCarloResult) => {
    const bins = mc.dd_histogram;
    if (!bins || bins.length === 0) return null;
    const maxPct = Math.max(5, ...bins.map((b) => b.pct));
    const p95 = mc.max_drawdown_pct.p95;
    return (
      <div className="space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
          <span className="font-semibold text-slate-200">Max Drawdown Distribution</span>
          <span className="font-mono text-[11px] text-slate-400 tabular-nums">
            P50: -{mc.max_drawdown_pct.p50}% · P95: -{mc.max_drawdown_pct.p95}% · P99: -{mc.max_drawdown_pct.p99 ?? mc.max_drawdown_pct.p95}%
          </span>
        </div>
        <div className="grid grid-cols-10 gap-1.5 items-end rounded-lg border border-slate-800/80 bg-[#090e1a] px-3 pt-4 pb-2 h-[156px]">
          {bins.map((b, i) => {
            const hPct = Math.max(4, (b.pct / maxPct) * 100);
            const isTail = b.bin_from >= p95 * 0.92;
            return (
              <div key={`${b.label}-${i}`} className="flex h-full flex-col items-center justify-end gap-1">
                <div className="font-mono text-[9.5px] text-slate-400 tabular-nums">
                  {b.pct >= 1 ? `${Math.round(b.pct)}%` : ''}
                </div>
                <div className="flex w-full flex-1 items-end">
                  <div
                    title={`${b.label}: ${b.count} paths (${b.pct}%)`}
                    style={{ height: `${hPct}%` }}
                    className={`w-full rounded-t ${isTail ? 'bg-red-500/75' : 'bg-sky-500/65'}`}
                  />
                </div>
                <div className="w-full truncate text-center font-mono text-[9px] text-slate-500 tabular-nums">
                  {b.bin_from.toFixed(1)}%
                </div>
              </div>
            );
          })}
        </div>
      </div>
    );
  };

  const selectedTrial = useMemo(
    () => (selectedTrialId != null && result ? result.trials.find((t) => t.trial_id === selectedTrialId) || null : null),
    [result, selectedTrialId]
  );

  const topTrial = result?.trials?.[0] || null;
  const bestOosTrial = useMemo(() => {
    if (!result?.trials?.length) return null;
    const withOos = result.trials.filter((t) => t.oos_metrics);
    if (!withOos.length) return null;
    return withOos.reduce((best, cur) =>
      (cur.oos_metrics!.score > best.oos_metrics!.score ? cur : best)
    );
  }, [result]);

  return (
    <div className="space-y-5">
      {/* Top Action Header */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800 pb-4">
        <div className="flex min-w-0 items-center gap-3">
          <button
            type="button"
            onClick={onBack}
            className="inline-flex min-h-[36px] shrink-0 items-center gap-1.5 rounded-lg border border-slate-700 bg-[#111827] px-3 text-xs font-semibold text-slate-200 hover:border-sky-400"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            <span>Back to Strategy</span>
          </button>
          <div className="min-w-0">
            <h1 className="truncate text-lg font-bold tracking-tight text-slate-100">
              Optimize · {baseConfig.strategyName}
            </h1>
            <p className="font-mono text-xs text-slate-400">
              {baseConfig.strategyMode === 'python' ? 'Python Plugin' : 'Visual Strategy'} · {baseConfig.timeframe} ·{' '}
              {baseConfig.universe ? `Universe ${baseConfig.universe}` : `${baseConfig.symbols.length} IS symbols`} ·{' '}
              {optBtMode === 'portfolio' ? 'Portfolio Mode' : 'Individual Mode'}
            </p>
          </div>
        </div>

        <div className="flex shrink-0 items-center gap-2">
          {running && activeJobId ? (
            <button
              type="button"
              onClick={() => void handleCancelJob()}
              className="inline-flex min-h-[38px] items-center gap-1.5 rounded-lg border border-red-700/80 bg-red-950/40 px-4 text-xs font-semibold text-red-200 hover:bg-red-900/50"
            >
              <Square className="h-3.5 w-3.5" />
              <span>Cancel Run</span>
            </button>
          ) : (
            <button
              type="button"
              onClick={() => void handleRunOptimization()}
              disabled={loadingParams || enabledRows.length === 0}
              className="inline-flex min-h-[38px] items-center gap-1.5 rounded-lg bg-sky-500 px-5 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
            >
              <Play className="h-3.5 w-3.5" />
              <span>Run Optimization</span>
            </button>
          )}
        </div>
      </div>

      {/* Configuration Workspace: Left Parameter Space + Right Validation & Guardrails */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-12">
        {/* Left: Tunable Parameters Table */}
        <div className="rounded-xl border border-slate-800 bg-[#111827] p-5 xl:col-span-7 space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <SlidersHorizontal className="h-4 w-4 text-sky-400" />
              <h2 className="text-sm font-semibold text-slate-100">Parameter Search Space</h2>
            </div>
            <div className="font-mono text-xs text-slate-400 tabular-nums">
              {enabledRows.length} active · {totalGridCombos.toLocaleString('en-IN')} grid combos
              {totalGridCombos > maxTrials && (
                <span className="ml-1.5 text-amber-300">(will sample {maxTrials})</span>
              )}
            </div>
          </div>

          {loadingParams ? (
            <div className="space-y-2 py-6">
              {[0, 1, 2, 3].map((i) => (
                <div key={i} className="h-9 animate-pulse rounded-lg bg-slate-800/60" />
              ))}
            </div>
          ) : (
            <div className="max-h-[340px] overflow-y-auto border-y border-slate-800/80">
              <table className="w-full text-xs">
                <thead className="sticky top-0 bg-[#111827] text-[11px] text-slate-400 border-b border-slate-800">
                  <tr>
                    <th className="py-2 pr-2 text-left font-medium w-7">Use</th>
                    <th className="py-2 pr-2 text-left font-medium">Parameter</th>
                    <th className="py-2 px-1.5 text-right font-medium w-20">Min</th>
                    <th className="py-2 px-1.5 text-right font-medium w-20">Max</th>
                    <th className="py-2 px-1.5 text-right font-medium w-20">Step</th>
                    <th className="py-2 pl-2 text-right font-medium w-14">Pts</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60">
                  {paramRows.map((row) => (
                    <tr key={row.key} className={row.enabled ? 'bg-sky-500/[0.04]' : 'opacity-65 hover:opacity-100'}>
                      <td className="py-2 pr-2">
                        <input
                          type="checkbox"
                          checked={row.enabled}
                          onChange={(e) => updateRow(row.key, { enabled: e.target.checked })}
                          aria-label={`Optimize ${row.label}`}
                          className="h-4 w-4 accent-sky-500"
                        />
                      </td>
                      <td className="py-2 pr-2">
                        <div className="font-medium text-slate-200">{row.label}</div>
                        <div className="font-mono text-[11px] text-slate-500">
                          {row.group === 'risk' ? 'Risk Exit' : row.group === 'visual_rule' ? 'Visual Rule' : 'Strategy'} · Default {String(row.default)}
                        </div>
                      </td>
                      {row.type === 'str' ? (
                        <td colSpan={3} className="py-2 px-1.5">
                          <div className="flex flex-wrap justify-end gap-1.5">
                            {(row.options || []).map((opt) => {
                              const active = row.selectedOptions.includes(opt);
                              return (
                                <button
                                  key={opt}
                                  type="button"
                                  disabled={!row.enabled}
                                  onClick={() => {
                                    const next = active
                                      ? row.selectedOptions.filter((x) => x !== opt)
                                      : [...row.selectedOptions, opt];
                                    if (next.length > 0) updateRow(row.key, { selectedOptions: next });
                                  }}
                                  className={`rounded border px-2 py-0.5 font-mono text-[11px] ${
                                    active
                                      ? 'border-sky-500/70 bg-sky-500/15 text-sky-200'
                                      : 'border-slate-700 bg-[#0b1120] text-slate-400'
                                  }`}
                                >
                                  {opt}
                                </button>
                              );
                            })}
                          </div>
                        </td>
                      ) : (
                        <>
                          <td className="py-2 px-1">
                            <input
                              type="number"
                              disabled={!row.enabled}
                              step={row.type === 'int' ? 1 : 0.1}
                              value={row.minVal}
                              onChange={(e) => updateRow(row.key, { minVal: Number(e.target.value) })}
                              className="h-8 w-full rounded border border-slate-700 bg-[#0b1120] px-2 text-right font-mono text-xs text-slate-100 tabular-nums disabled:opacity-40"
                            />
                          </td>
                          <td className="py-2 px-1">
                            <input
                              type="number"
                              disabled={!row.enabled}
                              step={row.type === 'int' ? 1 : 0.1}
                              value={row.maxVal}
                              onChange={(e) => updateRow(row.key, { maxVal: Number(e.target.value) })}
                              className="h-8 w-full rounded border border-slate-700 bg-[#0b1120] px-2 text-right font-mono text-xs text-slate-100 tabular-nums disabled:opacity-40"
                            />
                          </td>
                          <td className="py-2 px-1">
                            <input
                              type="number"
                              disabled={!row.enabled}
                              step={row.type === 'int' ? 1 : 0.05}
                              min={row.type === 'int' ? 1 : 0.01}
                              value={row.stepVal}
                              onChange={(e) => updateRow(row.key, { stepVal: Math.max(row.type === 'int' ? 1 : 0.01, Number(e.target.value) || 0.1) })}
                              className="h-8 w-full rounded border border-slate-700 bg-[#0b1120] px-2 text-right font-mono text-xs text-slate-100 tabular-nums disabled:opacity-40"
                            />
                          </td>
                        </>
                      )}
                      <td className="py-2 pl-2 text-right font-mono text-xs text-slate-300 tabular-nums">
                        {row.enabled ? countSteps(row) : '—'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {/* Search Controls Footer */}
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
            <label className="space-y-1">
              <span className="block text-[11px] text-slate-400">Search Engine</span>
              <select
                value={searchMethod}
                onChange={(e) => setSearchMethod(e.target.value as 'grid' | 'random' | 'bayesian')}
                className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 text-xs text-slate-100"
              >
                <option value="grid">Grid Search (Exhaustive)</option>
                <option value="random">Random / Stratified</option>
                <option value="bayesian">Bayesian (TPE Adaptive)</option>
              </select>
            </label>
            <label className="space-y-1">
              <span className="block text-[11px] text-slate-400">Max Trials Cap</span>
              <input
                type="number"
                min={5}
                max={400}
                value={maxTrials}
                onChange={(e) => setMaxTrials(Math.max(5, Math.min(400, Number(e.target.value) || 80)))}
                className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 tabular-nums"
              />
            </label>
            <label className="space-y-1">
              <span className="block text-[11px] text-slate-400">Objective Metric</span>
              <select
                value={objective}
                onChange={(e) => setObjective(e.target.value as typeof objective)}
                className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 text-xs text-slate-100"
              >
                <option value="calmar">Calmar (Return / Max DD)</option>
                <option value="profit_factor">Profit Factor</option>
                <option value="sharpe">Sharpe Ratio</option>
                <option value="composite">Composite Risk-Adjusted</option>
                <option value="net_return">Net Return (%)</option>
              </select>
            </label>
            <label className="space-y-1">
              <span className="block text-[11px] text-slate-400">Backtest Mode</span>
              <select
                value={optBtMode}
                onChange={(e) => setOptBtMode(e.target.value as 'portfolio' | 'individual')}
                className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 text-xs text-slate-100"
              >
                <option value="portfolio">Portfolio (Shared Capital)</option>
                <option value="individual">Individual (Per Symbol)</option>
              </select>
            </label>
          </div>
        </div>

        {/* Right: Validation Framework & Guardrails */}
        <div className="rounded-xl border border-slate-800 bg-[#111827] p-5 xl:col-span-5 space-y-4">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold text-slate-100">Out-of-Sample &amp; Walk-Forward Validation</h2>
          </div>

          {/* 4 Validation Modes */}
          <div className="grid grid-cols-2 gap-1.5 rounded-lg border border-slate-800 bg-[#0b1120] p-1">
            {([
              ['date_split', 'Date Split (IS → OOS)'],
              ['symbol_split', 'Symbol Split (Sample → Others)'],
              ['combined_split', 'Combined (Date + Symbol)'],
              ['walk_forward', 'Walk-Forward Windows'],
            ] as const).map(([id, label]) => (
              <button
                key={id}
                type="button"
                onClick={() => setValidationMode(id)}
                className={`rounded-md px-2.5 py-2 text-xs font-semibold transition-colors whitespace-nowrap truncate ${
                  validationMode === id
                    ? 'bg-sky-500/20 text-sky-300'
                    : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                {label}
              </button>
            ))}
          </div>

          {/* Date Range & Capital */}
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
            <label className="space-y-1">
              <span className="block text-[11px] text-slate-400">From Date</span>
              <input
                type="date"
                value={optFromDate}
                onChange={(e) => setOptFromDate(e.target.value)}
                className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2 font-mono text-xs text-slate-100"
              />
            </label>
            <label className="space-y-1">
              <span className="block text-[11px] text-slate-400">To Date</span>
              <input
                type="date"
                value={optToDate}
                onChange={(e) => setOptToDate(e.target.value)}
                className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2 font-mono text-xs text-slate-100"
              />
            </label>
            <label className="space-y-1">
              <span className="block text-[11px] text-slate-400">Capital (₹)</span>
              <input
                type="number"
                step={10000}
                min={5000}
                value={optCapital}
                onChange={(e) => setOptCapital(Math.max(5000, Number(e.target.value) || 5000))}
                className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2 font-mono text-xs text-slate-100 tabular-nums"
              />
            </label>
            <label className="space-y-1">
              <span className="block text-[11px] text-slate-400">Charges</span>
              <select
                value={optCharges}
                onChange={(e) => setOptCharges(e.target.value)}
                className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2 text-xs text-slate-100"
              >
                <option value="zerodha">Zerodha</option>
                <option value="upstox">Upstox</option>
                <option value="zero">Zero Cost</option>
              </select>
            </label>
          </div>

          {/* Mode-Specific Controls */}
          {(validationMode === 'date_split' || validationMode === 'combined_split') && (
            <div className="space-y-1.5 border-t border-slate-800/80 pt-3">
              <div className="flex items-center justify-between text-xs">
                <span className="text-slate-300">In-Sample Train Window</span>
                <span className="font-mono text-sky-300 tabular-nums">
                  {trainRatioPct}% IS / {100 - trainRatioPct}% OOS
                </span>
              </div>
              <input
                type="range"
                min={50}
                max={85}
                step={5}
                value={trainRatioPct}
                onChange={(e) => setTrainRatioPct(Number(e.target.value))}
                className="w-full accent-sky-500"
              />
            </div>
          )}

          {validationMode === 'walk_forward' && (
            <div className="grid grid-cols-3 gap-3 border-t border-slate-800/80 pt-3">
              <label className="space-y-1">
                <span className="block text-[11px] text-slate-400">Window Style</span>
                <select
                  value={wfMode}
                  onChange={(e) => setWfMode(e.target.value as 'rolling' | 'anchored')}
                  className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2 text-xs text-slate-100"
                >
                  <option value="rolling">Rolling (Sliding)</option>
                  <option value="anchored">Anchored (Expanding)</option>
                </select>
              </label>
              <label className="space-y-1">
                <span className="block text-[11px] text-slate-400">Rolling Folds</span>
                <input
                  type="number"
                  min={2}
                  max={8}
                  value={wfFolds}
                  onChange={(e) => setWfFolds(Math.max(2, Math.min(8, Number(e.target.value) || 4)))}
                  className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 tabular-nums"
                />
              </label>
              <label className="space-y-1">
                <span className="block text-[11px] text-slate-400">IS Ratio (%)</span>
                <input
                  type="number"
                  min={50}
                  max={85}
                  step={5}
                  value={trainRatioPct}
                  onChange={(e) => setTrainRatioPct(Math.max(50, Math.min(85, Number(e.target.value) || 70)))}
                  className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 tabular-nums"
                />
              </label>
            </div>
          )}

          {(validationMode === 'symbol_split' || validationMode === 'combined_split') && (
            <div className="space-y-2.5 border-t border-slate-800/80 pt-3">
              <div className="flex items-center justify-between text-xs">
                <span className="font-medium text-slate-300">Out-of-Sample Validation Symbols</span>
                <span className="font-mono text-[11px] text-slate-500">IS overlaps auto-excluded</span>
              </div>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                <select
                  value={oosSourceType}
                  onChange={(e) => setOosSourceType(e.target.value as typeof oosSourceType)}
                  className="h-9 rounded-lg border border-slate-700 bg-[#0b1120] px-2 text-xs text-slate-100"
                >
                  <option value="custom">Custom List</option>
                  <option value="basket">Saved Basket</option>
                  <option value="universe">NSE Universe</option>
                </select>
                <div className="sm:col-span-2">
                  {oosSourceType === 'basket' ? (
                    <select
                      value={oosBasketId}
                      onChange={(e) => setOosBasketId(e.target.value)}
                      className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 text-xs text-slate-100"
                    >
                      {(meta.baskets || []).map((b) => (
                        <option key={b.id} value={b.id}>
                          {b.name} ({b.symbols.length})
                        </option>
                      ))}
                    </select>
                  ) : oosSourceType === 'universe' ? (
                    <select
                      value={oosUniverse}
                      onChange={(e) => setOosUniverse(e.target.value)}
                      className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 text-xs text-slate-100"
                    >
                      {(meta.universes || []).filter((u) => u.id !== 'CUSTOM').map((u) => (
                        <option key={u.id} value={u.id}>
                          {u.label} ({u.count})
                        </option>
                      ))}
                    </select>
                  ) : (
                    <input
                      type="text"
                      value={oosCustomText}
                      onChange={(e) => setOosCustomText(e.target.value.toUpperCase())}
                      placeholder="INFY, LT, AXISBANK..."
                      className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100"
                    />
                  )}
                </div>
              </div>
            </div>
          )}

          {/* Guardrails */}
          <div className="grid grid-cols-3 gap-3 border-t border-slate-800/80 pt-3">
            <label className="space-y-1">
              <span className="block text-[11px] text-slate-400">Min Trades</span>
              <input
                type="number"
                min={0}
                max={500}
                value={minTrades}
                onChange={(e) => setMinTrades(Math.max(0, Number(e.target.value) || 0))}
                className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 tabular-nums"
              />
            </label>
            <label className="space-y-1">
              <span className="block text-[11px] text-slate-400">Max DD Cap (%)</span>
              <input
                type="number"
                min={0}
                max={100}
                step={1}
                placeholder="No cap"
                value={maxDdCap}
                onChange={(e) => setMaxDdCap(e.target.value)}
                className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 tabular-nums"
              />
            </label>
            {validationMode !== 'walk_forward' && (
              <label className="space-y-1">
                <span className="block text-[11px] text-slate-400">OOS Check Top K</span>
                <input
                  type="number"
                  min={1}
                  max={15}
                  value={topKOos}
                  onChange={(e) => setTopKOos(Math.max(1, Math.min(15, Number(e.target.value) || 8)))}
                  className="h-9 w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 tabular-nums"
                />
              </label>
            )}
          </div>
        </div>
      </div>

      {/* Live Progress Bar */}
      {running && (
        <div className="rounded-xl border border-sky-800/60 bg-[#111827] px-5 py-4 space-y-2">
          <div className="flex items-center justify-between text-xs">
            <span className="font-medium text-slate-200">{progressMsg || 'Running optimization...'}</span>
            <span className="font-mono font-semibold text-sky-300 tabular-nums">{progressPct}%</span>
          </div>
          <div className="h-2 w-full overflow-hidden rounded-full bg-slate-800">
            <div
              className="h-full bg-sky-400 transition-all duration-200"
              style={{ width: `${Math.max(3, Math.min(100, progressPct))}%` }}
            />
          </div>
        </div>
      )}

      {error && (
        <div className="rounded-lg border border-red-900/70 bg-red-950/40 px-4 py-3 text-xs text-red-200">
          {error}
        </div>
      )}

      {/* Results Workspace */}
      {result && (
        <div className="space-y-4">
          {/* KPI Summary Strip */}
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
            {result.walk_forward ? (
              <>
                <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
                  <div className="text-xs text-slate-400">Stitched OOS Return</div>
                  <div
                    className={`mt-1 font-mono text-xl font-bold tabular-nums ${
                      result.walk_forward.stitched_return_pct >= 0 ? 'text-emerald-400' : 'text-red-400'
                    }`}
                  >
                    {fmtPct(result.walk_forward.stitched_return_pct)}
                  </div>
                  <div className="mt-0.5 font-mono text-[11px] text-slate-400 tabular-nums">
                    {fmtInr(result.walk_forward.stitched_net_pnl)} · Max DD -{result.walk_forward.stitched_max_drawdown_pct}%
                  </div>
                </div>
                <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
                  <div className="text-xs text-slate-400">Walk-Forward Efficiency (WFE)</div>
                  <div
                    className={`mt-1 font-mono text-xl font-bold tabular-nums ${
                      result.walk_forward.overall_wfe_pct >= 50
                        ? 'text-emerald-400'
                        : result.walk_forward.overall_wfe_pct >= 25
                          ? 'text-amber-300'
                          : 'text-red-400'
                    }`}
                  >
                    {result.walk_forward.overall_wfe_pct}%
                  </div>
                  <div className="mt-0.5 text-xs text-slate-300">{result.walk_forward.verdict}</div>
                </div>
                <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
                  <div className="text-xs text-slate-400">Stitched OOS Trades</div>
                  <div className="mt-1 font-mono text-xl font-bold text-slate-100 tabular-nums">
                    {result.walk_forward.stitched_total_trades}
                  </div>
                  <div className="mt-0.5 font-mono text-[11px] text-slate-400 tabular-nums">
                    PF {fmtPf(result.walk_forward.stitched_profit_factor, result.walk_forward.stitched_profit_factor_infinite, result.walk_forward.stitched_profit_factor_display)} · Win {result.walk_forward.stitched_win_rate_pct}%
                  </div>
                </div>
              </>
            ) : (
              <>
                <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
                  <div className="text-xs text-slate-400">Top In-Sample (#1)</div>
                  <div
                    className={`mt-1 font-mono text-xl font-bold tabular-nums ${
                      (topTrial?.is_metrics.total_return_pct ?? 0) >= 0 ? 'text-emerald-400' : 'text-red-400'
                    }`}
                  >
                    {topTrial ? fmtPct(topTrial.is_metrics.total_return_pct) : '—'}
                  </div>
                  <div className="mt-0.5 font-mono text-[11px] text-slate-400 tabular-nums">
                    PF {fmtPf(topTrial?.is_metrics.profit_factor, topTrial?.is_metrics.profit_factor_infinite, topTrial?.is_metrics.profit_factor_display)} · DD -{topTrial?.is_metrics.max_drawdown_pct ?? 0}% · {topTrial?.is_metrics.total_trades ?? 0} trades
                  </div>
                </div>
                <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
                  <div className="text-xs text-slate-400">Best Out-of-Sample Verified</div>
                  <div
                    className={`mt-1 font-mono text-xl font-bold tabular-nums ${
                      (bestOosTrial?.oos_metrics?.total_return_pct ?? 0) >= 0 ? 'text-emerald-400' : 'text-red-400'
                    }`}
                  >
                    {bestOosTrial?.oos_metrics ? fmtPct(bestOosTrial.oos_metrics.total_return_pct) : '—'}
                  </div>
                  <div className="mt-0.5 font-mono text-[11px] text-slate-400 tabular-nums">
                    Eff {bestOosTrial?.oos_efficiency_pct ?? 0}% · PF {fmtPf(bestOosTrial?.oos_metrics?.profit_factor, bestOosTrial?.oos_metrics?.profit_factor_infinite, bestOosTrial?.oos_metrics?.profit_factor_display)} · {bestOosTrial?.oos_metrics?.total_trades ?? 0} trades
                  </div>
                </div>
                <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
                  <div className="text-xs text-slate-400">Top #1 Plateau Stability</div>
                  <div
                    className={`mt-1 text-lg font-bold ${
                      topTrial?.stability_label === 'Robust Plateau'
                        ? 'text-emerald-400'
                        : topTrial?.stability_label === 'Moderate'
                          ? 'text-amber-300'
                          : 'text-red-400'
                    }`}
                  >
                    {topTrial?.stability_label || 'Sampled'}
                  </div>
                  <div className="mt-0.5 font-mono text-[11px] text-slate-400 tabular-nums">
                    Neighbor Score {topTrial?.stability_score ?? '—'} / 100
                  </div>
                </div>
              </>
            )}

            <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
              <div className="text-xs text-slate-400">Run Coverage</div>
              <div className="mt-1 font-mono text-xl font-bold text-slate-100 tabular-nums">
                {result.evaluated_trials} <span className="text-xs font-normal text-slate-400">/ {result.total_grid_size}</span>
              </div>
              <div className="mt-0.5 font-mono text-[11px] text-slate-400 tabular-nums">
                {(result.elapsed_ms / 1000).toFixed(2)}s · {result.mode} · {result.search_method}
              </div>
            </div>
          </div>

          {/* Split Summary Metadata Line */}
          {result.split_summary && (
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-slate-400 font-mono">
              <span>
                IS: {result.split_summary.is_from} → {result.split_summary.is_to} ({result.split_summary.is_symbols.length} sym)
              </span>
              <span aria-hidden="true">·</span>
              <span className="text-sky-300">
                OOS: {result.split_summary.oos_from} → {result.split_summary.oos_to} ({result.split_summary.oos_symbols.length} sym)
              </span>
            </div>
          )}

          {/* Bayesian TPE Convergence Chart (shown automatically when Bayesian TPE search was used) */}
          {result.search_method === 'bayesian' && renderBayesianConvergence()}

          {/* Tabs + Content Panel */}
          <div className="rounded-xl border border-slate-800 bg-[#111827] p-5 space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 pb-3">
              <div className="flex flex-wrap items-center gap-1.5">
                {result.walk_forward && (
                  <button
                    type="button"
                    onClick={() => setResultTab('walk_forward')}
                    className={`rounded-md px-3 py-1.5 text-xs font-semibold ${
                      resultTab === 'walk_forward' ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200'
                    }`}
                  >
                    Walk-Forward Folds ({result.walk_forward.folds.length})
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => setResultTab('ranked')}
                  className={`rounded-md px-3 py-1.5 text-xs font-semibold ${
                    resultTab === 'ranked' ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200'
                  }`}
                >
                  Ranked Candidates ({result.trials.length})
                </button>
                {heatmapData && (
                  <button
                    type="button"
                    onClick={() => setResultTab('heatmap')}
                    className={`rounded-md px-3 py-1.5 text-xs font-semibold ${
                      resultTab === 'heatmap' ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200'
                    }`}
                  >
                    2D Parameter Heatmap
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => setResultTab('monte_carlo')}
                  className={`rounded-md px-3 py-1.5 text-xs font-semibold ${
                    resultTab === 'monte_carlo' ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200'
                  }`}
                >
                  Monte Carlo Stress
                </button>
              </div>
              <button
                type="button"
                onClick={() =>
                  onApplyParams(result.recommended_params, {
                    runBacktest: true,
                    overrideFrom: optFromDate,
                    overrideTo: optToDate,
                    overrideBtMode: optBtMode,
                  })
                }
                className="inline-flex h-8 items-center gap-1.5 rounded-md bg-emerald-500/20 px-3 text-xs font-semibold text-emerald-300 hover:bg-emerald-500/30"
              >
                <Check className="h-3.5 w-3.5" />
                <span>Apply Recommended &amp; Run Full Backtest</span>
              </button>
            </div>

            {/* TAB 1: Walk-Forward Rolling / Anchored Folds + Stitched OOS Equity Curve */}
            {resultTab === 'walk_forward' && result.walk_forward && (
              <div className="space-y-5">
                {renderStitchedCurve()}
                <div className="overflow-x-auto">
                  <table className="w-full text-xs">
                    <thead className="border-b border-slate-800 text-[11px] text-slate-400">
                      <tr>
                        <th className="py-2 text-left font-medium">Fold</th>
                        <th className="py-2 text-left font-medium">IS Window</th>
                        <th className="py-2 text-left font-medium">OOS Window</th>
                        <th className="py-2 text-left font-medium">Locked Best Parameters</th>
                        <th className="py-2 text-right font-medium">IS Ret</th>
                        <th className="py-2 text-right font-medium">OOS Ret</th>
                        <th className="py-2 text-right font-medium">OOS PF</th>
                        <th className="py-2 text-right font-medium">OOS DD</th>
                        <th className="py-2 text-right font-medium">OOS Trd</th>
                        <th className="py-2 text-right font-medium">WFE</th>
                        <th className="py-2 pl-2 text-right font-medium">Action</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-800/60 font-mono tabular-nums">
                      {result.walk_forward.folds.map((f) => (
                        <tr key={f.fold} className="hover:bg-slate-800/30">
                          <td className="py-2.5 font-sans font-semibold text-slate-200">Fold {f.fold}</td>
                          <td className="py-2.5 text-slate-400">{f.is_from} → {f.is_to}</td>
                          <td className="py-2.5 text-sky-300">{f.oos_from} → {f.oos_to}</td>
                          <td className="py-2.5 text-[11px] text-slate-200">
                            {Object.entries(f.best_params)
                              .map(([k, v]) => formatParamShort(k, v, result.axes))
                              .join(' · ')}
                          </td>
                          <td className={`py-2.5 text-right ${f.is_metrics.total_return_pct >= 0 ? 'text-emerald-400' : 'text-red-400'}`}>
                            {fmtPct(f.is_metrics.total_return_pct)}
                          </td>
                          <td className={`py-2.5 text-right font-semibold ${f.oos_metrics.total_return_pct >= 0 ? 'text-emerald-400' : 'text-red-400'}`}>
                            {fmtPct(f.oos_metrics.total_return_pct)}
                          </td>
                          <td className="py-2.5 text-right text-slate-300">
                            {fmtPf(f.oos_metrics.profit_factor, f.oos_metrics.profit_factor_infinite, f.oos_metrics.profit_factor_display)}
                          </td>
                          <td className="py-2.5 text-right text-red-400">-{f.oos_metrics.max_drawdown_pct}%</td>
                          <td className="py-2.5 text-right text-slate-300">{f.oos_metrics.total_trades}</td>
                          <td
                            className={`py-2.5 text-right font-semibold ${
                              f.fold_wfe_pct >= 50 ? 'text-emerald-400' : f.fold_wfe_pct >= 25 ? 'text-amber-300' : 'text-red-400'
                            }`}
                          >
                            {f.fold_wfe_pct}%
                          </td>
                          <td className="py-2.5 pl-2 text-right">
                            <button
                              type="button"
                              onClick={() =>
                                onApplyParams(f.best_params, {
                                  runBacktest: false,
                                  overrideBtMode: optBtMode,
                                })
                              }
                              className="rounded border border-slate-700 bg-[#0b1120] px-2.5 py-1 font-sans text-[11px] font-semibold text-sky-300 hover:border-sky-400"
                            >
                              Apply
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            {/* TAB 2: Ranked Candidates (IS vs OOS) */}
            {resultTab === 'ranked' && (
              <div className="max-h-[460px] overflow-auto">
                <table className="w-full text-xs">
                  <thead className="sticky top-0 bg-[#111827] border-b border-slate-800 text-[11px] text-slate-400">
                    <tr>
                      <th className="py-2 pr-2 text-left font-medium">#</th>
                      <th className="py-2 pr-3 text-left font-medium">Parameters</th>
                      <th className="py-2 px-2 text-right font-medium">Score</th>
                      <th className="py-2 px-2 text-right font-medium">IS Ret</th>
                      <th className="py-2 px-2 text-right font-medium">IS PF</th>
                      <th className="py-2 px-2 text-right font-medium">IS DD</th>
                      <th className="py-2 px-2 text-right font-medium">IS Trd</th>
                      {result.validation_mode !== 'walk_forward' ? (
                        <>
                          <th className="py-2 px-2 text-right font-medium text-sky-300">OOS Ret</th>
                          <th className="py-2 px-2 text-right font-medium text-sky-300">OOS PF</th>
                          <th className="py-2 px-2 text-right font-medium text-sky-300">OOS DD</th>
                          <th className="py-2 px-2 text-right font-medium text-sky-300">OOS Eff</th>
                        </>
                      ) : (
                        <th className="py-2 px-2 text-right font-medium text-sky-300">WF Wins</th>
                      )}
                      <th className="py-2 px-2 text-left font-medium">Stability</th>
                      <th className="py-2 pl-2 text-right font-medium">Actions</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/60 font-mono tabular-nums">
                    {result.trials.map((tr) => {
                      const ism = tr.is_metrics;
                      const oosm = tr.oos_metrics;
                      return (
                        <tr
                          key={tr.trial_id}
                          className={`hover:bg-slate-800/35 ${!ism.feasible ? 'opacity-55' : ''}`}
                        >
                          <td className="py-2 pr-2 text-slate-400">{tr.rank}</td>
                          <td className="py-2 pr-3 text-[11px] text-slate-100">
                            <div>
                              {Object.entries(tr.params)
                                .map(([k, v]) => formatParamShort(k, v, result.axes))
                                .join(' · ')}
                            </div>
                            {!ism.feasible && ism.constraint_reason && (
                              <div className="font-sans text-[10px] text-amber-300">{ism.constraint_reason}</div>
                            )}
                          </td>
                          <td className="py-2 px-2 text-right text-slate-200">{ism.score.toFixed(2)}</td>
                          <td className={`py-2 px-2 text-right font-semibold ${ism.total_return_pct >= 0 ? 'text-emerald-400' : 'text-red-400'}`}>
                            {fmtPct(ism.total_return_pct)}
                          </td>
                          <td className="py-2 px-2 text-right text-slate-300">
                            {fmtPf(ism.profit_factor, ism.profit_factor_infinite, ism.profit_factor_display)}
                          </td>
                          <td className="py-2 px-2 text-right text-red-400">-{ism.max_drawdown_pct}%</td>
                          <td className="py-2 px-2 text-right text-slate-300">{ism.total_trades}</td>
                          {result.validation_mode !== 'walk_forward' ? (
                            <>
                              <td
                                className={`py-2 px-2 text-right font-semibold ${
                                  oosm ? (oosm.total_return_pct >= 0 ? 'text-emerald-400' : 'text-red-400') : 'text-slate-600'
                                }`}
                              >
                                {oosm ? fmtPct(oosm.total_return_pct) : '—'}
                              </td>
                              <td className="py-2 px-2 text-right text-slate-300">
                                {oosm ? fmtPf(oosm.profit_factor, oosm.profit_factor_infinite, oosm.profit_factor_display) : '—'}
                              </td>
                              <td className="py-2 px-2 text-right text-red-400">{oosm ? `-${oosm.max_drawdown_pct}%` : '—'}</td>
                              <td
                                className={`py-2 px-2 text-right font-semibold ${
                                  tr.oos_efficiency_pct != null
                                    ? tr.oos_efficiency_pct >= 50
                                      ? 'text-emerald-400'
                                      : tr.oos_efficiency_pct >= 25
                                        ? 'text-amber-300'
                                        : 'text-red-400'
                                    : 'text-slate-600'
                                }`}
                              >
                                {tr.oos_efficiency_pct != null ? `${tr.oos_efficiency_pct}%` : '—'}
                              </td>
                            </>
                          ) : (
                            <td className="py-2 px-2 text-right text-sky-300">{tr.wf_wins ?? 0}</td>
                          )}
                          <td className="py-2 px-2 font-sans text-[11px]">
                            <span
                              className={
                                tr.stability_label === 'Robust Plateau'
                                  ? 'text-emerald-400'
                                  : tr.stability_label === 'Moderate'
                                    ? 'text-amber-300'
                                    : 'text-slate-400'
                              }
                            >
                              {tr.stability_label || '—'}
                            </span>
                            {tr.stability_score != null && (
                              <span className="ml-1 font-mono text-slate-500">({tr.stability_score})</span>
                            )}
                          </td>
                          <td className="py-2 pl-2 text-right whitespace-nowrap">
                            <div className="inline-flex items-center gap-1.5">
                              <button
                                type="button"
                                onClick={() =>
                                  onApplyParams(tr.params, {
                                    runBacktest: false,
                                    overrideBtMode: optBtMode,
                                  })
                                }
                                className="rounded border border-slate-700 bg-[#0b1120] px-2 py-1 font-sans text-[11px] font-semibold text-slate-200 hover:border-sky-400 hover:text-sky-300"
                              >
                                Apply
                              </button>
                              <button
                                type="button"
                                onClick={() =>
                                  onApplyParams(tr.params, {
                                    runBacktest: true,
                                    overrideSymbols:
                                      result.validation_mode === 'symbol_split' || result.validation_mode === 'combined_split'
                                        ? result.oos_symbols
                                        : undefined,
                                    overrideFrom: result.split_summary?.oos_from || optFromDate,
                                    overrideTo: result.split_summary?.oos_to || optToDate,
                                    overrideBtMode: optBtMode,
                                  })
                                }
                                className="rounded border border-emerald-700/70 bg-emerald-950/30 px-2 py-1 font-sans text-[11px] font-semibold text-emerald-300 hover:bg-emerald-900/40"
                              >
                                {result.validation_mode === 'walk_forward' ? 'Backtest' : 'Test OOS'}
                              </button>
                              {tr.mc_trades && tr.mc_trades.length >= 2 && (
                                <button
                                  type="button"
                                  onClick={() => {
                                    const nextKey = tr.rank === 1 && !result.walk_forward ? 'recommended' : `trial:${tr.trial_id}`;
                                    setMcTargetKey(nextKey);
                                    setResultTab('monte_carlo');
                                    void handleRunMonteCarlo(nextKey);
                                  }}
                                  className="rounded border border-sky-700/70 bg-sky-950/30 px-2 py-1 font-sans text-[11px] font-semibold text-sky-300 hover:bg-sky-900/40"
                                >
                                  Stress
                                </button>
                              )}
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}

            {/* TAB 3: 2D Parameter Plateau Heatmap */}
            {resultTab === 'heatmap' && heatmapData && (
              <div className="space-y-4">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div className="flex flex-wrap items-center gap-3 text-xs">
                    <label className="flex items-center gap-1.5">
                      <span className="text-slate-400">X-Axis:</span>
                      <select
                        value={heatmapData.xAxis.key}
                        onChange={(e) => setHeatXKey(e.target.value)}
                        className="h-8 rounded border border-slate-700 bg-[#0b1120] px-2 text-xs text-slate-100"
                      >
                        {result.axes.filter((a) => a.values.length >= 2).map((a) => (
                          <option key={a.key} value={a.key}>{a.label}</option>
                        ))}
                      </select>
                    </label>
                    <label className="flex items-center gap-1.5">
                      <span className="text-slate-400">Y-Axis:</span>
                      <select
                        value={heatmapData.yAxis.key}
                        onChange={(e) => setHeatYKey(e.target.value)}
                        className="h-8 rounded border border-slate-700 bg-[#0b1120] px-2 text-xs text-slate-100"
                      >
                        {result.axes
                          .filter((a) => a.values.length >= 2 && a.key !== heatmapData.xAxis.key)
                          .map((a) => (
                            <option key={a.key} value={a.key}>{a.label}</option>
                          ))}
                      </select>
                    </label>
                  </div>
                  <div className="text-[11px] text-slate-400">
                    Look for a broad green plateau rather than a single isolated bright cell. Click any cell to inspect &amp; apply.
                  </div>
                </div>

                <div className="overflow-x-auto">
                  <table className="border-collapse font-mono text-xs tabular-nums">
                    <thead>
                      <tr>
                        <th className="p-2 text-left text-[11px] font-sans text-slate-400 border border-slate-800 bg-[#0b1120]">
                          {heatmapData.yAxis.label} \ {heatmapData.xAxis.label}
                        </th>
                        {heatmapData.xAxis.values.map((xv) => (
                          <th key={String(xv)} className="p-2 text-center text-[11px] text-slate-300 border border-slate-800 bg-[#0b1120] min-w-[76px]">
                            {String(xv)}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {heatmapData.yAxis.values.map((yv) => (
                        <tr key={String(yv)}>
                          <td className="p-2 text-right font-semibold text-slate-300 border border-slate-800 bg-[#0b1120]">
                            {String(yv)}
                          </td>
                          {heatmapData.xAxis.values.map((xv) => {
                            const cell = heatmapData.cellMap.get(`${String(xv)}__${String(yv)}`);
                            if (!cell) {
                              return (
                                <td key={String(xv)} className="p-2 text-center text-slate-600 border border-slate-800 bg-[#090e1a]">
                                  —
                                </td>
                              );
                            }
                            const ratio =
                              heatmapData.maxS > heatmapData.minS
                                ? (cell.is_metrics.score - heatmapData.minS) / (heatmapData.maxS - heatmapData.minS)
                                : 0.5;
                            const isSelected = selectedTrialId === cell.trial_id;
                            const bgColor = !cell.is_metrics.feasible
                              ? 'rgba(51, 65, 85, 0.35)'
                              : cell.is_metrics.total_return_pct >= 0
                                ? `rgba(16, 185, 129, ${(0.12 + ratio * 0.42).toFixed(2)})`
                                : `rgba(239, 68, 68, ${(0.14 + (1 - ratio) * 0.36).toFixed(2)})`;
                            return (
                              <td
                                key={String(xv)}
                                onClick={() => setSelectedTrialId(cell.trial_id)}
                                style={{ backgroundColor: bgColor }}
                                className={`cursor-pointer p-2 text-center border transition-opacity hover:opacity-90 ${
                                  isSelected ? 'border-sky-400 ring-1 ring-sky-400' : 'border-slate-800'
                                }`}
                              >
                                <div className="font-semibold text-slate-100">{fmtPct(cell.is_metrics.total_return_pct)}</div>
                                <div className="text-[10px] text-slate-300/85">
                                  PF {fmtPf(cell.is_metrics.profit_factor, cell.is_metrics.profit_factor_infinite, cell.is_metrics.profit_factor_display)} · {cell.is_metrics.total_trades}t
                                </div>
                              </td>
                            );
                          })}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>

                {selectedTrial && (
                  <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-slate-700 bg-[#0b1120] px-4 py-3 text-xs">
                    <div className="space-y-0.5">
                      <div className="font-mono font-semibold text-slate-100">
                        {Object.entries(selectedTrial.params)
                          .map(([k, v]) => formatParamShort(k, v, result.axes))
                          .join(' · ')}
                      </div>
                      <div className="font-mono text-[11px] text-slate-400 tabular-nums">
                        IS: {fmtPct(selectedTrial.is_metrics.total_return_pct)} · PF {fmtPf(selectedTrial.is_metrics.profit_factor, selectedTrial.is_metrics.profit_factor_infinite, selectedTrial.is_metrics.profit_factor_display)} · DD -{selectedTrial.is_metrics.max_drawdown_pct}% · {selectedTrial.is_metrics.total_trades} trades · Stability: {selectedTrial.stability_label || '—'}
                      </div>
                    </div>
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={() => onApplyParams(selectedTrial.params, { runBacktest: false, overrideBtMode: optBtMode })}
                        className="rounded-md border border-slate-700 px-3 py-1.5 font-semibold text-slate-200 hover:border-sky-400"
                      >
                        Apply to Strategy
                      </button>
                      <button
                        type="button"
                        onClick={() =>
                          onApplyParams(selectedTrial.params, {
                            runBacktest: true,
                            overrideFrom: optFromDate,
                            overrideTo: optToDate,
                            overrideBtMode: optBtMode,
                          })
                        }
                        className="rounded-md bg-sky-500 px-3 py-1.5 font-semibold text-slate-950 hover:bg-sky-400"
                      >
                        Apply &amp; Run Backtest
                      </button>
                    </div>
                  </div>
                )}
              </div>
            )}

            {/* TAB 4: Monte Carlo Stress Testing */}
            {resultTab === 'monte_carlo' && (
              <div className="space-y-5">
                {/* Stress Parameters Bar */}
                <div className="grid grid-cols-2 gap-3 rounded-lg border border-slate-800 bg-[#0b1120] p-3.5 lg:grid-cols-6">
                  <label className="space-y-1 col-span-2 lg:col-span-2">
                    <span className="block text-[11px] text-slate-400">Trade Sample Source</span>
                    <select
                      value={mcTargetKey}
                      onChange={(e) => setMcTargetKey(e.target.value)}
                      className="h-8 w-full rounded border border-slate-700 bg-[#111827] px-2 text-xs text-slate-100"
                    >
                      {mcCandidateOptions.length === 0 ? (
                        <option value="recommended">No trade sequence available</option>
                      ) : (
                        mcCandidateOptions.map((opt) => (
                          <option key={opt.key} value={opt.key}>
                            {opt.label} ({opt.trades.length}t · {opt.sourceLabel})
                          </option>
                        ))
                      )}
                    </select>
                  </label>
                  <label className="space-y-1">
                    <span className="block text-[11px] text-slate-400">Sampling Mode</span>
                    <select
                      value={mcMode}
                      onChange={(e) => setMcMode(e.target.value as 'shuffle' | 'resample')}
                      className="h-8 w-full rounded border border-slate-700 bg-[#111827] px-2 text-xs text-slate-100"
                    >
                      <option value="shuffle">Shuffle Order</option>
                      <option value="resample">Bootstrap Resample</option>
                    </select>
                  </label>
                  <label className="space-y-1">
                    <span className="block text-[11px] text-slate-400">Simulations</span>
                    <select
                      value={mcSims}
                      onChange={(e) => setMcSims(Number(e.target.value))}
                      className="h-8 w-full rounded border border-slate-700 bg-[#111827] px-2 font-mono text-xs text-slate-100 tabular-nums"
                    >
                      <option value={250}>250 paths</option>
                      <option value={500}>500 paths</option>
                      <option value={1000}>1,000 paths</option>
                      <option value={2000}>2,000 paths</option>
                    </select>
                  </label>
                  <label className="space-y-1">
                    <span className="block text-[11px] text-slate-400">Missed Fills (%)</span>
                    <input
                      type="number"
                      min={0}
                      max={30}
                      step={1}
                      value={mcSkipPct}
                      onChange={(e) => setMcSkipPct(Math.max(0, Math.min(30, Number(e.target.value) || 0)))}
                      className="h-8 w-full rounded border border-slate-700 bg-[#111827] px-2 font-mono text-xs text-slate-100 tabular-nums"
                    />
                  </label>
                  <label className="space-y-1">
                    <span className="block text-[11px] text-slate-400">Extra Slip (bps/leg)</span>
                    <div className="flex items-center gap-1.5">
                      <input
                        type="number"
                        min={0}
                        max={100}
                        step={1}
                        value={mcExtraSlipBps}
                        onChange={(e) => setMcExtraSlipBps(Math.max(0, Math.min(100, Number(e.target.value) || 0)))}
                        className="h-8 w-full rounded border border-slate-700 bg-[#111827] px-2 font-mono text-xs text-slate-100 tabular-nums"
                      />
                      <button
                        type="button"
                        disabled={mcRunning || mcCandidateOptions.length === 0}
                        onClick={() => void handleRunMonteCarlo()}
                        className="inline-flex h-8 shrink-0 items-center gap-1 rounded bg-sky-500 px-3 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
                      >
                        <RefreshCw className={`h-3.5 w-3.5 ${mcRunning ? 'animate-spin' : ''}`} />
                        <span>Run</span>
                      </button>
                    </div>
                  </label>
                </div>

                {/* H-08: Explicit Monte Carlo Stress-Analysis Disclaimer */}
                <div className="rounded-lg border border-amber-500/35 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-100">
                  <div className="font-semibold text-amber-300">
                    Trade-Sequence Stress Analysis — Not a Performance Forecast
                  </div>
                  <p className="mt-1 text-[11px] leading-relaxed text-amber-100/90">
                    {mcResult?.assumptions?.summary ||
                      'Permutes or resamples realized per-trade PnLs independently to test sequence risk. It does not forecast future account performance or probability of profit.'}
                  </p>
                  <div className="mt-1.5 text-[11px] text-amber-200/80">
                    <span className="font-medium text-amber-300">Not modeled:</span>{' '}
                    {(
                      mcResult?.assumptions?.not_modeled || [
                        'Correlated/concurrent multi-symbol positions',
                        'Dynamic capital utilization, leverage, and margin constraints',
                        'Market regime shifts and volatility clustering',
                        'Liquidity and gap-through execution risk',
                      ]
                    ).join(' · ')}
                  </div>
                </div>

                {mcError && (
                  <div className="rounded-lg border border-red-900/70 bg-red-950/40 px-3.5 py-2.5 text-xs text-red-200">
                    {mcError}
                  </div>
                )}

                {mcResult && mcResult.insufficient_trades ? (
                  <div className="rounded-lg border border-slate-800 bg-[#0b1120] p-6 text-center text-xs text-slate-400">
                    Insufficient realized trades ({mcResult.config.trade_count}) to run Monte Carlo stress paths. Try widening the date range or selecting a candidate with more trades.
                  </div>
                ) : mcResult ? (
                  <div className="space-y-5">
                    {/* 4 Stress KPI Cards */}
                    <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
                      <div className="rounded-lg border border-slate-800 bg-[#0b1120] p-3.5">
                        <div className="text-[11px] text-slate-400">Median Stressed Return (P50)</div>
                        <div
                          className={`mt-1 font-mono text-lg font-bold tabular-nums ${
                            mcResult.return_pct.p50 >= 0 ? 'text-emerald-400' : 'text-red-400'
                          }`}
                        >
                          {fmtPct(mcResult.return_pct.p50)}
                        </div>
                        <div className="mt-0.5 font-mono text-[11px] text-slate-400 tabular-nums">
                          Baseline {fmtPct(mcResult.baseline.return_pct)} · {fmtInr(mcResult.final_equity.p50)}
                        </div>
                      </div>

                      <div className="rounded-lg border border-slate-800 bg-[#0b1120] p-3.5">
                        <div className="text-[11px] text-slate-400">5th Percentile (Worst Case)</div>
                        <div
                          className={`mt-1 font-mono text-lg font-bold tabular-nums ${
                            mcResult.return_pct.p5 >= 0 ? 'text-emerald-400' : 'text-amber-300'
                          }`}
                        >
                          {fmtPct(mcResult.return_pct.p5)}
                        </div>
                        <div className="mt-0.5 font-mono text-[11px] text-slate-400 tabular-nums">
                          P95 Best: {fmtPct(mcResult.return_pct.p95)}
                        </div>
                      </div>

                      <div className="rounded-lg border border-slate-800 bg-[#0b1120] p-3.5">
                        <div className="text-[11px] text-slate-400">95th Percentile Max Drawdown</div>
                        <div
                          className={`mt-1 font-mono text-lg font-bold tabular-nums ${
                            mcResult.max_drawdown_pct.p95 <= 15
                              ? 'text-emerald-400'
                              : mcResult.max_drawdown_pct.p95 <= 25
                                ? 'text-amber-300'
                                : 'text-red-400'
                          }`}
                        >
                          -{mcResult.max_drawdown_pct.p95}%
                        </div>
                        <div className="mt-0.5 font-mono text-[11px] text-slate-400 tabular-nums">
                          P50 DD -{mcResult.max_drawdown_pct.p50}% · P(DD&gt;20%) {mcResult.probabilities.dd_over_20_pct}%
                        </div>
                      </div>

                      <div className="rounded-lg border border-slate-800 bg-[#0b1120] p-3.5">
                        <div className="text-[11px] text-slate-400">Probability of Profit</div>
                        <div
                          className={`mt-1 font-mono text-lg font-bold tabular-nums ${
                            mcResult.probabilities.profit_pct >= 75
                              ? 'text-emerald-400'
                              : mcResult.probabilities.profit_pct >= 55
                                ? 'text-amber-300'
                                : 'text-red-400'
                          }`}
                        >
                          {mcResult.probabilities.profit_pct}%
                        </div>
                        <div className="mt-0.5 text-[11px] font-semibold text-slate-200">
                          {mcResult.verdict}
                          <span className="ml-1.5 font-mono font-normal text-slate-400">
                            · Ruin {mcResult.probabilities.ruin_pct}%
                          </span>
                        </div>
                      </div>
                    </div>

                    {/* Fan Chart + Histogram */}
                    <div className="grid grid-cols-1 gap-5 xl:grid-cols-12">
                      <div className="xl:col-span-8">{renderMonteCarloFanChart(mcResult)}</div>
                      <div className="xl:col-span-4">{renderDrawdownHistogram(mcResult)}</div>
                    </div>

                    {/* Percentile Distribution Table */}
                    <div className="overflow-x-auto border-t border-slate-800/80 pt-3">
                      <table className="w-full text-xs font-mono tabular-nums">
                        <thead className="text-[11px] font-sans text-slate-400 border-b border-slate-800">
                          <tr>
                            <th className="py-1.5 text-left font-medium">Metric</th>
                            <th className="py-1.5 text-right font-medium">Actual Baseline</th>
                            <th className="py-1.5 text-right font-medium">P5 (Tail)</th>
                            <th className="py-1.5 text-right font-medium">P25</th>
                            <th className="py-1.5 text-right font-medium text-sky-300">P50 (Median)</th>
                            <th className="py-1.5 text-right font-medium">P75</th>
                            <th className="py-1.5 text-right font-medium">P95</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-800/60">
                          <tr>
                            <td className="py-2 font-sans text-slate-300">Final Equity</td>
                            <td className="py-2 text-right text-slate-200">{fmtInr(mcResult.baseline.final_equity)}</td>
                            <td className="py-2 text-right text-amber-300">{fmtInr(mcResult.final_equity.p5)}</td>
                            <td className="py-2 text-right text-slate-300">{fmtInr(mcResult.final_equity.p25)}</td>
                            <td className="py-2 text-right font-semibold text-sky-300">{fmtInr(mcResult.final_equity.p50)}</td>
                            <td className="py-2 text-right text-slate-300">{fmtInr(mcResult.final_equity.p75)}</td>
                            <td className="py-2 text-right text-emerald-400">{fmtInr(mcResult.final_equity.p95)}</td>
                          </tr>
                          <tr>
                            <td className="py-2 font-sans text-slate-300">Net Return (%)</td>
                            <td className="py-2 text-right text-slate-200">{fmtPct(mcResult.baseline.return_pct)}</td>
                            <td className="py-2 text-right text-amber-300">{fmtPct(mcResult.return_pct.p5)}</td>
                            <td className="py-2 text-right text-slate-300">{fmtPct(mcResult.return_pct.p25)}</td>
                            <td className="py-2 text-right font-semibold text-sky-300">{fmtPct(mcResult.return_pct.p50)}</td>
                            <td className="py-2 text-right text-slate-300">{fmtPct(mcResult.return_pct.p75)}</td>
                            <td className="py-2 text-right text-emerald-400">{fmtPct(mcResult.return_pct.p95)}</td>
                          </tr>
                          <tr>
                            <td className="py-2 font-sans text-slate-300">Max Drawdown (%)</td>
                            <td className="py-2 text-right text-slate-200">-{mcResult.baseline.max_drawdown_pct}%</td>
                            <td className="py-2 text-right text-emerald-400">-{mcResult.max_drawdown_pct.p5}%</td>
                            <td className="py-2 text-right text-slate-300">-{mcResult.max_drawdown_pct.p25}%</td>
                            <td className="py-2 text-right font-semibold text-sky-300">-{mcResult.max_drawdown_pct.p50}%</td>
                            <td className="py-2 text-right text-slate-300">-{mcResult.max_drawdown_pct.p75}%</td>
                            <td className="py-2 text-right text-red-400">-{mcResult.max_drawdown_pct.p95}%</td>
                          </tr>
                        </tbody>
                      </table>
                    </div>
                  </div>
                ) : (
                  <div className="rounded-lg border border-slate-800 bg-[#0b1120] p-6 text-center text-xs text-slate-400">
                    Click Run to stress-test the selected candidate&apos;s realized trades.
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
