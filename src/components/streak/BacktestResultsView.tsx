import { useEffect, useMemo, useState } from 'react';
import { apiFetch } from '../../utils/authClient';
import {
  ArrowLeft,
  Bell,
  Calendar,
  Copy,
  Download,
  Eye,
  FileSpreadsheet,
  Lock,
  Receipt,
  Rocket,
  SlidersHorizontal,
  X,
} from 'lucide-react';
import { BarChart3 } from 'lucide-react';
import { CandlestickChartPanel } from './CandlestickChartPanel';
import { PortfolioPnlChart } from './PortfolioPnlChart';
import { SRValidationLab } from './SRValidationLab';
import type { QuickOrderTarget } from './QuickOrderModal';
import type { BacktestFullResult, BacktestTradeRow, StreakMetaPayload } from './types';
import { fetchSecurityStatus, type SecurityStatus } from '../../utils/authClient';

interface BacktestResultsViewProps {
  result: BacktestFullResult;
  meta?: StreakMetaPayload;
  autoOpenDeploy?: boolean;
  onBack?: () => void;
  onViewStrategy?: () => void;
  onOptimize?: () => void;
  onCopyStrategy?: () => void;
  onDeployed?: () => void;
  onQuickOrder?: (target: QuickOrderTarget) => void;
}

const WEEKDAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'];
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

export interface MonthlyBucketCell {
  monthKey: string;
  year: string;
  label: string;
  pnl: number;
  retPct: number;
  count: number;
  hasEquity: boolean;
}

export interface BacktestViewMetrics {
  totalPnl: number;
  wins: number;
  losses: number;
  breakevens: number;
  totalTrades: number;
  maxWStreak: number;
  maxLStreak: number;
  maxGain: number;
  maxLoss: number;
  winAvg: number;
  lossAvg: number;
  maxDdPct: number;
  dailySummary: Array<{ day: string; avg: number; maxProfit: number; maxLoss: number; count: number }>;
  availableYears: string[];
  monthlyByYear: Record<string, MonthlyBucketCell[]>;
  monthlyChronological: MonthlyBucketCell[];
  cumSeries: Array<{ label: string; pnl: number; symbol?: string; tradePnl?: number }>;
}

const EMPTY_DAILY_SUMMARY = WEEKDAYS.map((day) => ({
  day,
  avg: 0,
  maxProfit: 0,
  maxLoss: 0,
  count: 0,
}));

export function selectBacktestViewMetrics(
  result: BacktestFullResult | null | undefined,
  selectedSymbol: string = 'COMBINED',
  includeCharges: boolean = true
): BacktestViewMetrics {
  if (!result) {
    return {
      totalPnl: 0,
      wins: 0,
      losses: 0,
      breakevens: 0,
      totalTrades: 0,
      maxWStreak: 0,
      maxLStreak: 0,
      maxGain: 0,
      maxLoss: 0,
      winAvg: 0,
      lossAvg: 0,
      maxDdPct: 0,
      dailySummary: EMPTY_DAILY_SUMMARY,
      availableYears: [],
      monthlyByYear: {},
      monthlyChronological: [],
      cumSeries: [{ label: 'Start', pnl: 0 }],
    };
  }

  const isCombined = !selectedSymbol || selectedSymbol === 'COMBINED';
  const symRow = isCombined
    ? undefined
    : (result.per_symbol || []).find((s) => s.symbol.toUpperCase() === selectedSymbol.toUpperCase());

  const backendStats = isCombined
    ? includeCharges
      ? result.stats_net
      : result.stats_gross ?? result.stats_net
    : includeCharges
      ? symRow?.stats_net
      : symRow?.stats_gross ?? symRow?.stats_net;

  const totalPnl = isCombined
    ? includeCharges
      ? Number(result.net_pnl ?? backendStats?.total_pnl ?? 0)
      : Number(result.gross_pnl ?? backendStats?.total_pnl ?? 0)
    : includeCharges
      ? Number(symRow?.net_pnl ?? backendStats?.total_pnl ?? 0)
      : Number(symRow?.gross_pnl ?? backendStats?.total_pnl ?? 0);

  const maxDdPct = isCombined
    ? Number(result.max_drawdown_pct ?? 0)
    : Number(symRow?.max_drawdown_pct ?? 0);

  const dailySummary =
    backendStats?.weekday_summary && backendStats.weekday_summary.length > 0
      ? backendStats.weekday_summary.map((d) => ({
          day: d.day,
          avg: Number(d.avg ?? 0),
          maxProfit: Number(d.max_profit ?? 0),
          maxLoss: Number(d.max_loss ?? 0),
          count: Number(d.count ?? 0),
        }))
      : EMPTY_DAILY_SUMMARY;

  const rawMonthlyRows = isCombined
    ? includeCharges
      ? result.monthly_returns || []
      : result.monthly_returns_gross || result.monthly_returns || []
    : includeCharges
      ? symRow?.monthly_returns || []
      : symRow?.monthly_returns_gross || symRow?.monthly_returns || [];

  const sortedRows = [...rawMonthlyRows].sort((a, b) =>
    String(a.month_key || `${a.year}-${String(a.month).padStart(2, '0')}`).localeCompare(
      String(b.month_key || `${b.year}-${String(b.month).padStart(2, '0')}`)
    )
  );

  const yearsSet = new Set<string>();
  const monthlyByYear: Record<string, MonthlyBucketCell[]> = {};
  for (const r of sortedRows) {
    const yr = String(r.year);
    const mIdx = Math.max(0, Math.min(11, Number(r.month) - 1));
    const monthKey = r.month_key || `${yr}-${String(mIdx + 1).padStart(2, '0')}`;
    yearsSet.add(yr);
    if (!monthlyByYear[yr]) {
      monthlyByYear[yr] = MONTHS.map((label, idx) => ({
        monthKey: `${yr}-${String(idx + 1).padStart(2, '0')}`,
        year: yr,
        label,
        pnl: 0,
        retPct: 0,
        count: 0,
        hasEquity: false,
      }));
    }
    monthlyByYear[yr][mIdx] = {
      monthKey,
      year: yr,
      label: MONTHS[mIdx],
      pnl: Number(r.pnl ?? 0),
      retPct: Number(r.return_pct ?? 0),
      count: Number(r.trades ?? 0),
      hasEquity: true,
    };
  }

  const availableYears = Array.from(yearsSet).sort();
  const isMultiYear = availableYears.length > 1;
  const monthlyChronological: MonthlyBucketCell[] = sortedRows.map((r) => {
    const yr = String(r.year);
    const mIdx = Math.max(0, Math.min(11, Number(r.month) - 1));
    const monthKey = r.month_key || `${yr}-${String(mIdx + 1).padStart(2, '0')}`;
    return {
      monthKey,
      year: yr,
      label: isMultiYear ? `${MONTHS[mIdx]} '${yr.slice(-2)}` : MONTHS[mIdx],
      pnl: Number(r.pnl ?? 0),
      retPct: Number(r.return_pct ?? 0),
      count: Number(r.trades ?? 0),
      hasEquity: true,
    };
  });

  // Display-only cumulative realized P&L series for per-symbol chart plotting (not used for any KPI/returns)
  const scopedTrades = isCombined
    ? result.trades || []
    : (result.trades || []).filter(
        (t) => (t.symbol || '').toUpperCase() === selectedSymbol.toUpperCase()
      );
  const cumSeries: Array<{ label: string; pnl: number; symbol?: string; tradePnl?: number }> = [
    { label: 'Start', pnl: 0 },
  ];
  let runningPnl = 0;
  for (const t of scopedTrades) {
    const val = includeCharges ? Number(t.pnl ?? 0) : Number(t.gross_pnl ?? t.pnl ?? 0);
    runningPnl += val;
    cumSeries.push({
      label: (t.exit_date || t.entry_date || '').slice(0, 10),
      pnl: runningPnl,
      symbol: t.symbol,
      tradePnl: val,
    });
  }

  return {
    totalPnl,
    wins: Number(backendStats?.winning_trades ?? (isCombined ? result.winning_trades : symRow?.wins) ?? 0),
    losses: Number(backendStats?.losing_trades ?? (isCombined ? result.losing_trades : symRow?.losses) ?? 0),
    breakevens: Number(backendStats?.breakeven_trades ?? (isCombined ? result.breakeven_trades : symRow?.breakeven_trades) ?? 0),
    totalTrades: Number(backendStats?.total_trades ?? (isCombined ? result.total_trades : symRow?.trades) ?? 0),
    maxWStreak: Number(backendStats?.max_winning_streak ?? (isCombined ? result.max_winning_streak : symRow?.max_win_streak) ?? 0),
    maxLStreak: Number(backendStats?.max_losing_streak ?? (isCombined ? result.max_losing_streak : symRow?.max_loss_streak) ?? 0),
    maxGain: Number(backendStats?.max_gain ?? 0),
    maxLoss: Number(backendStats?.max_loss ?? 0),
    winAvg: Number(backendStats?.avg_win ?? 0),
    lossAvg: Number(backendStats?.avg_loss ?? 0),
    maxDdPct,
    dailySummary,
    availableYears,
    monthlyByYear,
    monthlyChronological,
    cumSeries,
  };
}

export function BacktestResultsView({
  result,
  meta,
  autoOpenDeploy = false,
  onBack,
  onViewStrategy,
  onOptimize,
  onCopyStrategy,
  onDeployed,
  onQuickOrder,
}: BacktestResultsViewProps) {
  const [selectedSymbol, setSelectedSymbol] = useState<string>('COMBINED');
  const [includeCharges, setIncludeCharges] = useState<boolean>(true);
  const [showChargesBreakdown, setShowChargesBreakdown] = useState<boolean>(false);
  const [showAllTrades, setShowAllTrades] = useState<boolean>(false);
  const [selectedYear, setSelectedYear] = useState<string>('ALL');
  const isSrStrategy = useMemo(
    () =>
      (result.strategy || '').includes('support_resistance') ||
      (result.indicator_columns || []).some((c) => c.toUpperCase().startsWith('SR_')),
    [result.strategy, result.indicator_columns]
  );
  const [showSrValidation, setShowSrValidation] = useState<boolean>(false);

  // Deploy modal state
  const [deployOpen, setDeployOpen] = useState(autoOpenDeploy);
  const [deployExecMode, setDeployExecMode] = useState<'live_alert' | 'paper' | 'live_auto'>('paper');
  const [deployEvalMode, setDeployEvalMode] = useState<'completed_bar' | 'intrabar'>(
    result.deploy_spec?.evaluation_mode || 'completed_bar'
  );
  const [deployExchange, setDeployExchange] = useState<string>(result.deploy_spec?.exchange || 'NSE');
  const [deployProduct, setDeployProduct] = useState<string>(
    result.deploy_spec?.product || (result.holding_type === 'CNC' ? 'CNC' : 'MIS')
  );
  const [deployCapital, setDeployCapital] = useState<number>(
    result.deploy_spec?.initial_capital || result.initial_capital || 500000
  );
  const [deployCapPerTrade, setDeployCapPerTrade] = useState<number>(
    result.deploy_spec?.capital_per_trade || result.capital_per_trade || 100000
  );
  const [deployMaxPositions, setDeployMaxPositions] = useState<number>(
    result.deploy_spec?.max_open_positions || 5
  );
  const [deployTargetMode, setDeployTargetMode] = useState<'backtest' | 'universe' | 'basket' | 'custom'>('backtest');
  const [deployUniverse, setDeployUniverse] = useState<string>(meta?.universes?.[0]?.id || 'NIFTY_50');
  const [deployBasketId, setDeployBasketId] = useState<string>(meta?.baskets?.[0]?.id || '');
  const [deploySymbolsList, setDeploySymbolsList] = useState<string[]>(
    result.deploy_spec?.symbols || result.symbols || []
  );
  const [deployCustomInput, setDeployCustomInput] = useState<string>('');
  const [deployName, setDeployName] = useState(`${result.strategy_label} — Paper`);
  const [deployBusy, setDeployBusy] = useState(false);
  const [deployMsg, setDeployMsg] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);
  const [securityStatus, setSecurityStatus] = useState<SecurityStatus | null>(null);
  const [ohlcvExporting, setOhlcvExporting] = useState(false);
  const [ohlcvError, setOhlcvError] = useState('');

  useEffect(() => {
    if (!deployOpen) return;
    setDeployCapital(result.deploy_spec?.initial_capital || result.initial_capital || 500000);
    setDeployCapPerTrade(result.deploy_spec?.capital_per_trade || result.capital_per_trade || 100000);
    setDeployMaxPositions(result.deploy_spec?.max_open_positions || 5);
    setDeploySymbolsList(result.deploy_spec?.symbols || result.symbols || []);
    if (meta?.universes?.length && !meta.universes.some((u) => u.id === deployUniverse)) {
      setDeployUniverse(meta.universes[0].id);
    }
    if (meta?.baskets?.length && !deployBasketId) {
      setDeployBasketId(meta.baskets[0].id);
    }
    void fetchSecurityStatus().then((st) => {
      if (st) setSecurityStatus(st);
    });
  }, [deployOpen, result, meta, deployUniverse, deployBasketId]);

  const combinedStats = useMemo(
    () => selectBacktestViewMetrics(result, 'COMBINED', includeCharges),
    [result, includeCharges]
  );

  const activeTrades = useMemo(() => {
    const all = result.trades || [];
    if (selectedSymbol === 'COMBINED') return all;
    return all.filter((t) => (t.symbol || '').toUpperCase() === selectedSymbol.toUpperCase());
  }, [result.trades, selectedSymbol]);

  const activeStats = useMemo(
    () => selectBacktestViewMetrics(result, selectedSymbol, includeCharges),
    [result, selectedSymbol, includeCharges]
  );

  const chartSymbol = useMemo(() => {
    if (selectedSymbol !== 'COMBINED') return selectedSymbol;
    return result.per_symbol?.[0]?.symbol || result.symbols?.[0] || '';
  }, [selectedSymbol, result.per_symbol, result.symbols]);

  const maxDdPctDisplay = activeStats.maxDdPct;

  const yearLabel = (result.to_date || result.from_date || '').slice(0, 4) || '—';

  const handleDownloadCsv = () => {
    if (!activeTrades.length) return;
    const survStatus =
      result.survivorship_status ||
      (result.universe_point_in_time ? 'point_in_time_verified' : 'survivor_biased');
    const headers = [
      'Symbol',
      'Side',
      'Entry Date',
      'Exit Date',
      'Qty',
      'Entry Price',
      'Exit Price',
      'Gross P&L',
      'Statutory & Brokerage Charges',
      'Slippage Cost',
      'Slippage Reason',
      'Net P&L',
      'Return %',
      'Exit Reason',
      'Survivorship Status',
    ];
    const lines = [headers.join(',')];
    for (const t of activeTrades) {
      lines.push(
        [
          t.symbol || chartSymbol,
          t.side || 'LONG',
          t.entry_date,
          t.exit_date,
          t.qty,
          t.entry_price.toFixed(2),
          t.exit_price.toFixed(2),
          t.gross_pnl.toFixed(2),
          t.charges.toFixed(2),
          Number(t.slippage_cost ?? 0).toFixed(2),
          `"${(t.slippage_reason || '').replace(/"/g, '""')}"`,
          t.pnl.toFixed(2),
          t.return_pct.toFixed(2),
          `"${(t.exit_reason || '').replace(/"/g, '""')}"`,
          survStatus,
        ].join(',')
      );
    }
    const blob = new Blob([lines.join('\n')], { type: 'text/csv;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `trade_log_${result.strategy}_${selectedSymbol}.csv`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const handleAddDeploySymbols = () => {
    const parsed = deployCustomInput
      .split(/[\s,]+/)
      .map((s) => s.trim().toUpperCase())
      .filter(Boolean);
    if (!parsed.length) return;
    setDeploySymbolsList((prev) => Array.from(new Set([...prev, ...parsed])));
    setDeployCustomInput('');
  };

  const handleDeploySubmit = async () => {
    setDeployBusy(true);
    setDeployMsg(null);
    try {
      const allocMode = result.deploy_spec?.allocation_mode || result.allocation_mode || 'shared_pool';
      const targetPayload: Record<string, unknown> = {};
      if (deployTargetMode === 'universe') {
        targetPayload.universe = deployUniverse;
        targetPayload.symbols = [];
        targetPayload.basket_id = null;
      } else if (deployTargetMode === 'basket') {
        if (!deployBasketId) throw new Error('Select a basket to deploy.');
        targetPayload.basket_id = deployBasketId;
        targetPayload.symbols = [];
        targetPayload.universe = 'CUSTOM';
      } else {
        const extra = deployCustomInput
          .split(/[\s,]+/)
          .map((s) => s.trim().toUpperCase())
          .filter(Boolean);
        const merged = Array.from(new Set([...deploySymbolsList, ...extra]));
        if (merged.length === 0) {
          throw new Error('Select at least one stock symbol or choose an NSE Universe.');
        }
        targetPayload.symbols = merged;
        targetPayload.universe = 'CUSTOM';
        targetPayload.basket_id = null;
      }

      const res = await apiFetch('/api/streak/deployments/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          ...(result.deploy_spec || {}),
          ...targetPayload,
          name: deployName.trim() || `${result.strategy_label} Paper`,
          exec_mode: deployExecMode,
          evaluation_mode: deployEvalMode,
          exchange: deployExchange,
          product: deployProduct,
          initial_capital: deployCapital,
          capital_per_trade: allocMode === 'fixed_capital' ? deployCapPerTrade : result.deploy_spec?.capital_per_trade,
          max_open_positions: deployMaxPositions,
          indicator_backend: result.deploy_spec?.indicator_backend || result.indicator_backend || 'builtin',
          backtest_indicator_backend:
            result.deploy_spec?.backtest_indicator_backend ||
            result.deploy_spec?.indicator_backend ||
            result.indicator_backend ||
            'builtin',
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || 'Deployment failed.');
      setDeployMsg({ type: 'ok', text: `Deployed "${deployName}" in ${deployExecMode.replace('_', ' ')} mode.` });
      window.setTimeout(() => {
        setDeployOpen(false);
        setDeployMsg(null);
        onDeployed?.();
      }, 700);
    } catch (err) {
      setDeployMsg({ type: 'err', text: err instanceof Error ? err.message : 'Deployment failed.' });
    } finally {
      setDeployBusy(false);
    }
  };

  const handleDownloadOhlcvCsv = async (scope: 'active' | 'all') => {
    if (!result.run_id) return;
    setOhlcvExporting(true);
    setOhlcvError('');
    try {
      const symParam = scope === 'all' || selectedSymbol === 'COMBINED' ? 'ALL' : selectedSymbol;
      const res = await apiFetch(
        `/api/streak/backtest/${encodeURIComponent(result.run_id)}/ohlcv.csv?symbol=${encodeURIComponent(symParam)}`
      );
      if (!res.ok) {
        const errBody = await res.json().catch(() => ({}));
        throw new Error(errBody.detail || 'OHLCV + Indicator export not available for this run.');
      }
      const csvText = await res.text();
      const blob = new Blob([csvText], { type: 'text/csv;charset=utf-8;' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      const slug = (result.strategy || 'strategy').replace(/[^a-zA-Z0-9_-]+/g, '_');
      a.download = `${slug}_${symParam.toLowerCase()}_ohlcv_indicators.csv`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (err) {
      setOhlcvError(err instanceof Error ? err.message : 'Could not download OHLCV CSV.');
    } finally {
      setOhlcvExporting(false);
    }
  };

  const monthlyAvailableYears = activeStats.availableYears;

  const displayedMonthly = useMemo(() => {
    if (selectedYear !== 'ALL' && activeStats.monthlyByYear[selectedYear]) {
      return activeStats.monthlyByYear[selectedYear];
    }
    if (monthlyAvailableYears.length === 1 && activeStats.monthlyByYear[monthlyAvailableYears[0]]) {
      return activeStats.monthlyByYear[monthlyAvailableYears[0]];
    }
    return activeStats.monthlyChronological;
  }, [selectedYear, monthlyAvailableYears, activeStats.monthlyByYear, activeStats.monthlyChronological]);

  const displayedTrades = showAllTrades ? activeTrades : activeTrades.slice(0, 15);
  const selectedSymbolRow = useMemo(() => {
    if (selectedSymbol === 'COMBINED') return null;
    return (result.per_symbol || []).find(
      (r) => (r.symbol || '').toUpperCase() === selectedSymbol.toUpperCase()
    ) || null;
  }, [result.per_symbol, selectedSymbol]);

  const activeCostSummary = useMemo(() => {
    const basketCb = result.charges_breakdown;
    if (selectedSymbol === 'COMBINED') {
      const gross = Number(result.pnl_breakdown?.gross_pnl ?? result.gross_pnl ?? 0);
      const slip = Number(result.pnl_breakdown?.slippage_cost ?? result.slippage_cost ?? basketCb?.slippage_cost ?? 0);
      const statBrok = Number(
        result.pnl_breakdown?.statutory_and_brokerage_charges ??
          result.statutory_and_brokerage_charges ??
          basketCb?.statutory_and_brokerage ??
          Math.max(0, Number(result.total_charges || 0) - slip)
      );
      const netBeforeSlip = Number(
        result.pnl_breakdown?.net_pnl_before_slippage ?? result.net_pnl_before_slippage ?? (gross - statBrok)
      );
      const netAfterSlip = Number(
        result.pnl_breakdown?.net_pnl_after_slippage ?? result.net_pnl ?? (netBeforeSlip - slip)
      );
      return {
        scopeLabel: 'Basket',
        gross,
        statBrok,
        slip,
        netBeforeSlip,
        netAfterSlip,
        breakdown: basketCb || null,
      };
    }

    const tradesGross = activeTrades.reduce((acc, t) => acc + Number(t.gross_pnl ?? 0), 0);
    const tradesStat = activeTrades.reduce((acc, t) => acc + Number(t.charges ?? 0), 0);
    const tradesSlip = activeTrades.reduce((acc, t) => acc + Number(t.slippage_cost ?? 0), 0);
    const tradesNet = activeTrades.reduce((acc, t) => acc + Number(t.pnl ?? 0), 0);
    const rowCb = selectedSymbolRow?.charges_breakdown || null;
    const gross = Number(selectedSymbolRow?.gross_pnl ?? tradesGross);
    const statBrok = Number(
      selectedSymbolRow?.statutory_and_brokerage_charges ??
        rowCb?.statutory_and_brokerage ??
        selectedSymbolRow?.charges ??
        tradesStat
    );
    const slip = Number(
      selectedSymbolRow?.slippage_cost ?? rowCb?.slippage_cost ?? tradesSlip
    );
    const netBeforeSlip = Number(
      selectedSymbolRow?.net_pnl_before_slippage ?? (gross - statBrok)
    );
    const netAfterSlip = Number(selectedSymbolRow?.net_pnl ?? tradesNet);
    return {
      scopeLabel: selectedSymbol,
      gross,
      statBrok,
      slip,
      netBeforeSlip,
      netAfterSlip,
      breakdown: rowCb,
    };
  }, [result, selectedSymbol, selectedSymbolRow, activeTrades]);

  const activeSlippageExplain = useMemo(() => {
    const prof = (
      result.execution_profile ||
      result.execution_assumptions?.execution_profile ||
      'realistic_nse'
    ).toUpperCase();
    const firstTrade = activeTrades.find((t) => t.slippage_reason || t.slippage_bps !== undefined);
    const slipBps = firstTrade?.slippage_bps ?? result.execution_assumptions?.slippage_bps ?? result.cost_model?.slippage_bps;
    const spreadBps = firstTrade?.spread_bps ?? result.execution_assumptions?.spread_bps ?? result.cost_model?.spread_bps;
    const tier = firstTrade?.liquidity_tier || result.liquidity_tier || result.execution_assumptions?.liquidity_tier;
    const parts: string[] = [`Model: ${prof}`];
    if (tier) parts.push(`Tier: ${tier.replace(/_/g, ' ')}`);
    if (slipBps !== undefined && slipBps !== null) parts.push(`Impact: ${slipBps} bps/leg`);
    if (spreadBps !== undefined && spreadBps !== null) parts.push(`Spread: ${spreadBps} bps (${Number(spreadBps) / 2} bps/leg in fill price)`);
    if (result.execution_assumptions?.stop_slippage_applied) parts.push('Adverse stop-market exit slip active');
    return parts.join(' · ');
  }, [result, activeTrades]);

  const cb = activeCostSummary.breakdown;
  const costProfileLabel = (result.cost_model?.profile || result.charges_profile || 'zerodha').toUpperCase();
  const costSegmentLabel = result.cost_model?.segment_label || result.cost_model?.segment || result.segment;
  const costHoldingLabel = result.cost_model?.holding_type || result.holding_type || '';
  const dataAdj = result.data_adjustment;
  const effAdjMode = dataAdj?.mode || result.adjustment_mode || 'split_adjusted';
  const adjStatus = dataAdj?.status || (effAdjMode === 'raw' ? 'RAW_UNADJUSTED' : 'ADJUSTED_VERIFIED');
  const adjStatusLabel =
    dataAdj?.status_label ||
    (adjStatus === 'ADJUSTED_VERIFIED'
      ? 'Split-Adjusted (Verified)'
      : adjStatus === 'RAW_DISCONTINUITY_DETECTED'
        ? 'Raw (Unadjusted — Split/Bonus Jump Detected)'
        : adjStatus === 'RAW_UNADJUSTED'
          ? 'Raw (Unadjusted)'
          : 'Adjustment Unverified');
  const isAdjVerified = adjStatus === 'ADJUSTED_VERIFIED' || adjStatus === 'ADJUSTED_NO_ACTIONS_IN_RANGE';
  const adjToneClass = isAdjVerified
    ? 'border-emerald-700/60 bg-emerald-950/30 text-emerald-300'
    : adjStatus === 'ADJUSTED_UNVERIFIED_DISCONTINUITY'
      ? 'border-red-700/70 bg-red-950/35 text-red-300'
      : 'border-amber-700/60 bg-amber-950/30 text-amber-300';
  const adjAsOfDate = dataAdj?.as_of_date || result.as_of_date || result.to_date;
  const caAsOfDate = dataAdj?.corporate_actions_as_of;
  const actionsApplied = dataAdj?.actions_applied_count ?? 0;
  const datasetHashShort = (dataAdj?.dataset_hash || result.dataset_hash || '').slice(0, 10);

  return (
    <div className="space-y-4">
      {/* Top Header */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          {onBack && (
            <button
              type="button"
              onClick={onBack}
              className="flex h-9 w-9 items-center justify-center rounded-lg border border-slate-700 bg-[#111827] text-slate-300 hover:border-sky-400 hover:text-slate-100"
              title="Back to editor"
            >
              <ArrowLeft className="h-4 w-4" />
            </button>
          )}
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-xl font-bold tracking-tight text-slate-100">
                {result.strategy_label}
              </h2>
              <span className="font-mono text-xs text-slate-400">
                · {result.mode === 'portfolio' ? `Portfolio (${result.allocation_mode || 'equal'})` : 'Individual'} · {result.timeframe}
              </span>
            </div>
            <p className="mt-0.5 font-mono text-xs text-slate-400">
              {result.from_date} to {result.to_date} · Capital ₹{result.initial_capital.toLocaleString('en-IN')} · Cost Model: {costProfileLabel} / {costSegmentLabel}{costHoldingLabel ? ` (${costHoldingLabel})` : ''}
            </p>
            <div className="mt-1.5 flex flex-wrap items-center gap-2 font-mono text-[11px]">
              <span className={`inline-flex items-center rounded border px-2 py-0.5 font-semibold ${adjToneClass}`}>
                Data: {adjStatusLabel}
              </span>
              {(() => {
                const isPit =
                  result.survivorship_status === 'point_in_time_verified' ||
                  Boolean(result.universe_point_in_time);
                const sLabel =
                  result.survivorship_label || (isPit ? 'Point-in-Time Verified' : 'Survivor-Biased');
                return (
                  <span
                    className={`inline-flex items-center rounded border px-2 py-0.5 font-semibold ${
                      isPit
                        ? 'border-emerald-700/60 bg-emerald-950/30 text-emerald-300'
                        : 'border-amber-700/70 bg-amber-950/35 text-amber-300'
                    }`}
                    title={
                      isPit
                        ? 'Historical index constituents were enforced point-in-time on each rebalance date.'
                        : 'No point-in-time historical constituent snapshot was used; results may reflect survivorship bias.'
                    }
                  >
                    Universe: {sLabel}
                  </span>
                );
              })()}
              <span className="inline-flex items-center rounded border border-sky-700/50 bg-sky-950/30 px-2 py-0.5 font-semibold text-sky-300">
                Exec: {(result.execution_profile || result.execution_assumptions?.execution_profile || 'realistic_nse').toUpperCase()}
                {result.liquidity_tier ? ` · ${result.liquidity_tier}` : ''}
              </span>
              <span className="text-slate-400">
                As of <strong className="text-slate-200">{adjAsOfDate}</strong>
                {caAsOfDate ? ` · CA sync ${caAsOfDate}` : ''}
                {actionsApplied > 0 ? ` · ${actionsApplied} CA applied` : ''}
                {datasetHashShort ? ` · Hash ${datasetHashShort}` : ''}
              </span>
            </div>
            <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 rounded-lg border border-slate-800/90 bg-[#0b1120] px-3 py-1.5 font-mono text-[11px] tabular-nums">
              <span className="rounded border border-slate-700/80 bg-slate-900 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-sky-300">
                {activeCostSummary.scopeLabel}
              </span>
              <span className="text-slate-400">
                Gross P&amp;L:{' '}
                <strong className={activeCostSummary.gross >= 0 ? 'text-emerald-300' : 'text-red-300'}>
                  {activeCostSummary.gross >= 0 ? '+' : ''}₹{activeCostSummary.gross.toLocaleString('en-IN', { maximumFractionDigits: 2 })}
                </strong>
              </span>
              <span className="text-slate-500">→</span>
              <span className="text-slate-400">
                Net (pre-slippage):{' '}
                <strong className={activeCostSummary.netBeforeSlip >= 0 ? 'text-emerald-300' : 'text-red-300'}>
                  {activeCostSummary.netBeforeSlip >= 0 ? '+' : ''}₹{activeCostSummary.netBeforeSlip.toLocaleString('en-IN', { maximumFractionDigits: 2 })}
                </strong>
                <span className="text-slate-500"> (−₹{activeCostSummary.statBrok.toLocaleString('en-IN', { maximumFractionDigits: 2 })} taxes/brok)</span>
              </span>
              <span className="text-slate-500">→</span>
              <span className="text-slate-400">
                Net (after slippage):{' '}
                <strong className={activeCostSummary.netAfterSlip >= 0 ? 'text-emerald-400' : 'text-red-400'}>
                  {activeCostSummary.netAfterSlip >= 0 ? '+' : ''}₹{activeCostSummary.netAfterSlip.toLocaleString('en-IN', { maximumFractionDigits: 2 })}
                </strong>
                <span className="text-amber-300/80"> (−₹{activeCostSummary.slip.toLocaleString('en-IN', { maximumFractionDigits: 2 })} slip)</span>
              </span>
            </div>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {onViewStrategy && (
            <button
              type="button"
              onClick={onViewStrategy}
              className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-slate-700 bg-[#111827] px-3.5 text-xs font-semibold text-sky-300 hover:border-sky-400"
            >
              <Eye className="h-3.5 w-3.5" />
              <span>View Strategy</span>
            </button>
          )}
          {onOptimize && (
            <button
              type="button"
              onClick={onOptimize}
              className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-sky-700/70 bg-sky-950/30 px-3.5 text-xs font-semibold text-sky-300 hover:border-sky-400"
            >
              <SlidersHorizontal className="h-3.5 w-3.5" />
              <span>Optimize</span>
            </button>
          )}
          {onCopyStrategy && (
            <button
              type="button"
              onClick={onCopyStrategy}
              className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-sky-700/70 bg-sky-950/30 px-3.5 text-xs font-semibold text-sky-300 hover:border-sky-400"
            >
              <Copy className="h-3.5 w-3.5" />
              <span>Copy Strategy</span>
            </button>
          )}
          <button
            type="button"
            onClick={() => setShowSrValidation((v) => !v)}
            className={`inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border px-3.5 text-xs font-semibold transition-colors ${
              showSrValidation || isSrStrategy
                ? 'border-emerald-700/70 bg-emerald-950/30 text-emerald-300 hover:border-emerald-400'
                : 'border-slate-700 bg-[#111827] text-slate-300 hover:border-sky-400 hover:text-sky-300'
            }`}
          >
            <BarChart3 className="h-3.5 w-3.5" />
            <span>{showSrValidation ? 'Hide S&R Validation' : 'S&R Validation Lab'}</span>
          </button>
          <button
            type="button"
            onClick={() => setDeployOpen(true)}
            className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg bg-sky-500 px-4 text-xs font-semibold text-slate-950 hover:bg-sky-400"
          >
            <Bell className="h-3.5 w-3.5" />
            <span>Deploy / Paper Trade</span>
          </button>
        </div>
      </div>

      {Array.isArray(result.errors) && result.errors.length > 0 && (
        <div className="rounded-xl border border-red-800/70 bg-red-950/35 px-4 py-2.5 text-xs text-red-200 space-y-1">
          <div className="font-semibold text-red-300">
            {result.errors.length} symbol{result.errors.length > 1 ? 's' : ''} excluded due to errors:
          </div>
          {result.errors.map((err, idx) => (
            <div key={idx} className="font-mono text-[11px]">
              <span className="font-bold text-red-300">{err.symbol}:</span> {err.error}
            </div>
          ))}
        </div>
      )}

      {Array.isArray(result.warnings) && result.warnings.length > 0 && (
        <div className="rounded-xl border border-amber-800/60 bg-amber-950/25 px-4 py-2.5 text-xs text-amber-200 space-y-1">
          {result.warnings.map((w, idx) => (
            <div key={idx} className="font-mono text-[11px]">{w}</div>
          ))}
        </div>
      )}

      {/* Main Split Grid: Left Combined + Instrument List (3 cols) | Right Analytics & Charts (9 cols) */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
        {/* Left Instrument Rail */}
        <div className="flex flex-col gap-3 lg:col-span-3">
          {/* Combined Results Card */}
          <button
            type="button"
            onClick={() => setSelectedSymbol('COMBINED')}
            className={`w-full rounded-xl border p-4 text-left transition-colors ${
              selectedSymbol === 'COMBINED'
                ? 'border-sky-500/80 bg-sky-950/30'
                : 'border-slate-800 bg-[#111827] hover:border-slate-700'
            }`}
          >
            <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
              <span className="text-sm font-bold text-slate-100">Combined Results</span>
              <span
                className={`whitespace-nowrap font-mono text-sm font-bold tabular-nums ${
                  combinedStats.totalPnl >= 0 ? 'text-emerald-400' : 'text-red-400'
                }`}
              >
                {combinedStats.totalPnl >= 0 ? '+' : ''}
                {combinedStats.totalPnl.toLocaleString('en-IN', { maximumFractionDigits: 2 })} ₹
              </span>
            </div>
            <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 font-mono text-xs text-slate-400">
              <span className="whitespace-nowrap">
                Wins: <strong className="text-emerald-400">{combinedStats.wins}</strong>
              </span>
              <span className="whitespace-nowrap">
                Losses: <strong className="text-red-400">{combinedStats.losses}</strong>
              </span>
              <span className="whitespace-nowrap">
                Trades: <strong className="text-slate-200">{combinedStats.totalTrades}</strong>
              </span>
            </div>
          </button>

          {/* Per-Instrument P&L List */}
          <div className="flex flex-col overflow-hidden rounded-xl border border-slate-800 bg-[#111827]">
            <div className="flex items-center justify-between border-b border-slate-800 bg-[#0b1120] px-4 py-2.5 text-[11px] font-semibold uppercase tracking-wide text-slate-400">
              <span>Instrument</span>
              <span>P&amp;L</span>
            </div>
            <div className="max-h-[680px] divide-y divide-slate-800/70 overflow-y-auto">
              {(result.per_symbol || []).map((row) => {
                const pnl = includeCharges ? row.net_pnl : row.gross_pnl;
                const isSel = selectedSymbol === row.symbol;
                return (
                  <button
                    key={row.symbol}
                    type="button"
                    onClick={() => setSelectedSymbol(row.symbol)}
                    className={`flex w-full items-center justify-between px-4 py-3 text-left transition-colors ${
                      isSel ? 'bg-sky-950/40' : 'hover:bg-slate-800/40'
                    }`}
                  >
                    <div>
                      <div className={`font-mono text-xs font-semibold ${isSel ? 'text-sky-300' : 'text-slate-100'}`}>
                        {row.symbol}
                      </div>
                      <div className="mt-0.5 font-mono text-[10px] text-slate-500">
                        {row.trades} trades · {row.win_rate_pct.toFixed(0)}% win
                      </div>
                    </div>
                    <span
                      className={`font-mono text-xs font-semibold tabular-nums ${
                        pnl >= 0 ? 'text-emerald-400' : 'text-red-400'
                      }`}
                    >
                      {pnl >= 0 ? '+' : ''}
                      {pnl.toLocaleString('en-IN', { maximumFractionDigits: 2 })}
                    </span>
                  </button>
                );
              })}
            </div>
          </div>
        </div>

        {/* Right Detailed Analytics Pane */}
        <div className="space-y-4 lg:col-span-9">
          {/* Header + Trading Charges Gross/Net Toggle + 9-Column Metrics Strip */}
          <div className="overflow-hidden rounded-xl border border-slate-800 bg-[#111827]">
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800 px-5 py-3.5">
              <div className="flex flex-wrap items-center gap-2.5">
                <h3 className="font-mono text-base font-bold text-slate-100">
                  {selectedSymbol === 'COMBINED' ? 'COMBINED PORTFOLIO' : selectedSymbol}
                </h3>
                <span className="text-xs text-slate-500">{result.deploy_spec?.exchange || 'NSE'}</span>
                <span className="font-mono text-xs text-slate-400">
                  · {includeCharges ? 'Net (After Statutory, Brokerage & Slippage)' : 'Gross (Before Costs)'}
                </span>
                {(result.from_date || result.to_date) && (
                  <span className="inline-flex items-center gap-1 rounded-md border border-slate-800 bg-[#0b1120] px-2 py-0.5 font-mono text-[11px] text-slate-300">
                    <Calendar className="h-3 w-3 text-sky-400" />
                    {result.from_date} → {result.to_date}
                  </span>
                )}
                <span
                  className="inline-flex items-center gap-1 rounded-md border border-slate-800 bg-[#0b1120] px-2 py-0.5 font-mono text-[11px] text-slate-400"
                  title={`Canonical indicator backend: ${result.indicator_backend || 'builtin'}${result.warmup_bars_enforced ? ` · Min warm-up: ${result.warmup_bars_enforced} bars` : ''}`}
                >
                  Engine: {result.indicator_backend || 'builtin'}
                  {result.warmup_bars_enforced ? ` · Warm-up ${result.warmup_bars_enforced}b` : ''}
                </span>
              </div>

              <div className="flex items-center gap-3">
                <button
                  type="button"
                  onClick={() => setShowChargesBreakdown((v) => !v)}
                  className="inline-flex items-center gap-1 font-mono text-xs text-slate-400 hover:text-sky-300"
                  title={`${activeCostSummary.scopeLabel} statutory + brokerage charges & modeled slippage (click for breakdown)`}
                >
                  <Receipt className="h-3.5 w-3.5" />
                  <span>
                    Statutory &amp; Brok: ₹
                    {activeCostSummary.statBrok.toLocaleString('en-IN', {
                      maximumFractionDigits: 2,
                    })}
                    {activeCostSummary.slip > 0
                      ? ` · Slip: ₹${activeCostSummary.slip.toLocaleString('en-IN', {
                          maximumFractionDigits: 2,
                        })}`
                      : ' · Slip: ₹0'}
                  </span>
                </button>
                <div className="flex items-center gap-2">
                  <span className="text-xs font-medium text-slate-300">Include Costs</span>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={includeCharges}
                    onClick={() => setIncludeCharges((v) => !v)}
                    className={`relative inline-flex h-5 w-9 items-center rounded-full transition-colors ${
                      includeCharges ? 'bg-sky-500' : 'bg-slate-700'
                    }`}
                  >
                    <span
                      className={`inline-block h-3.5 w-3.5 transform rounded-full bg-white transition-transform ${
                        includeCharges ? 'translate-x-4' : 'translate-x-1'
                      }`}
                    />
                  </button>
                </div>
              </div>
            </div>

            {showChargesBreakdown && (
              <div className="border-b border-slate-800 bg-[#0b1120] px-5 py-3 font-mono text-[11px]">
                <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-[10px] text-slate-400">
                  <span className="font-semibold uppercase tracking-wide text-sky-300">
                    {activeCostSummary.scopeLabel} Cost &amp; Slippage Breakdown
                  </span>
                  <span className="text-amber-300/90">{activeSlippageExplain}</span>
                </div>
                {cb ? (
                  <div className="grid grid-cols-2 gap-3 sm:grid-cols-5 lg:grid-cols-9">
                    <div>
                      <span className="text-slate-500">Brokerage</span>
                      <div className="text-slate-200">₹{Number(cb.brokerage ?? 0).toFixed(2)}</div>
                    </div>
                    <div>
                      <span className="text-slate-500">STT</span>
                      <div className="text-slate-200">₹{Number(cb.stt ?? 0).toFixed(2)}</div>
                    </div>
                    <div>
                      <span className="text-slate-500">Exchange Txn</span>
                      <div className="text-slate-200">₹{Number(cb.exchange_txn ?? 0).toFixed(2)}</div>
                    </div>
                    <div>
                      <span className="text-slate-500">IPFT (NSE)</span>
                      <div className="text-slate-200">₹{Number(cb.ipft ?? 0).toFixed(2)}</div>
                    </div>
                    <div>
                      <span className="text-slate-500">Clearing</span>
                      <div className="text-slate-200">₹{Number(cb.clearing_charges ?? 0).toFixed(2)}</div>
                    </div>
                    <div>
                      <span className="text-slate-500">SEBI Fee</span>
                      <div className="text-slate-200">₹{Number(cb.sebi_fee ?? 0).toFixed(2)}</div>
                    </div>
                    <div>
                      <span className="text-slate-500">GST</span>
                      <div className="text-slate-200">₹{Number(cb.gst ?? 0).toFixed(2)}</div>
                    </div>
                    <div>
                      <span className="text-slate-500">Stamp + DP</span>
                      <div className="text-slate-200">₹{(Number(cb.stamp_duty ?? 0) + Number(cb.dp_charges ?? 0)).toFixed(2)}</div>
                    </div>
                    <div>
                      <span className="text-amber-400/90">Slippage (Est.)</span>
                      <div className="text-amber-300">₹{Number(cb.slippage_cost ?? activeCostSummary.slip).toFixed(2)}</div>
                    </div>
                  </div>
                ) : (
                  <div className="flex flex-wrap items-center gap-6 text-slate-300">
                    <div>
                      <span className="text-slate-500">Statutory &amp; Brokerage Total</span>
                      <div>₹{activeCostSummary.statBrok.toFixed(2)}</div>
                    </div>
                    <div>
                      <span className="text-amber-400/90">Slippage Total</span>
                      <div className="text-amber-300">₹{activeCostSummary.slip.toFixed(2)}</div>
                    </div>
                  </div>
                )}
              </div>
            )}

            {/* Responsive 9-Metric Strip (C-20: spacious columns prevent Total P&L / W-L overlap) */}
            <div className="grid grid-cols-2 gap-x-5 gap-y-4 px-5 py-4 sm:grid-cols-3 xl:grid-cols-5">
              <div className="min-w-0">
                <div className="text-[11px] text-slate-400">Total P&amp;L</div>
                <div
                  className={`mt-1 whitespace-nowrap font-mono text-sm font-bold tabular-nums ${
                    activeStats.totalPnl >= 0 ? 'text-emerald-400' : 'text-red-400'
                  }`}
                >
                  {activeStats.totalPnl >= 0 ? '+' : ''}
                  {activeStats.totalPnl.toLocaleString('en-IN', { maximumFractionDigits: 2 })} ₹
                </div>
              </div>
              <div className="min-w-0">
                <div className="text-[11px] text-slate-400">W / L Count</div>
                <div className="mt-1 whitespace-nowrap font-mono text-sm font-semibold tabular-nums">
                  <span className="text-emerald-400">{activeStats.wins}</span>
                  <span className="mx-1 text-slate-600">/</span>
                  <span className="text-red-400">{activeStats.losses}</span>
                </div>
              </div>
              <div className="min-w-0">
                <div className="text-[11px] text-slate-400">Trades</div>
                <div className="mt-1 whitespace-nowrap font-mono text-sm font-semibold text-slate-100 tabular-nums">
                  {activeStats.totalTrades}
                </div>
              </div>
              <div className="min-w-0">
                <div className="text-[11px] text-slate-400">W / L Streak</div>
                <div className="mt-1 whitespace-nowrap font-mono text-sm font-semibold tabular-nums">
                  <span className="text-emerald-400">{activeStats.maxWStreak}</span>
                  <span className="mx-1 text-slate-600">/</span>
                  <span className="text-red-400">{activeStats.maxLStreak}</span>
                </div>
              </div>
              <div className="min-w-0">
                <div className="text-[11px] text-slate-400">Max Gain</div>
                <div className="mt-1 whitespace-nowrap font-mono text-sm font-semibold text-emerald-400 tabular-nums">
                  {activeStats.maxGain.toFixed(2)}
                </div>
              </div>
              <div className="min-w-0">
                <div className="text-[11px] text-slate-400">Max Loss</div>
                <div className="mt-1 whitespace-nowrap font-mono text-sm font-semibold text-red-400 tabular-nums">
                  {activeStats.maxLoss.toFixed(2)}
                </div>
              </div>
              <div className="min-w-0">
                <div className="text-[11px] text-slate-400">Winning Avg.</div>
                <div className="mt-1 whitespace-nowrap font-mono text-sm font-semibold text-slate-100 tabular-nums">
                  {activeStats.winAvg.toFixed(2)}
                </div>
              </div>
              <div className="min-w-0">
                <div className="text-[11px] text-slate-400">Losing Avg.</div>
                <div className="mt-1 whitespace-nowrap font-mono text-sm font-semibold text-slate-100 tabular-nums">
                  {activeStats.lossAvg.toFixed(2)}
                </div>
              </div>
              <div
                className="min-w-0"
                title={
                  typeof result.realized_max_drawdown_pct === 'number'
                    ? `MTM Max DD: ${maxDdPctDisplay.toFixed(2)}% · Closed-Trade Realized DD: ${result.realized_max_drawdown_pct.toFixed(2)}%`
                    : 'Peak-to-trough mark-to-market equity drawdown'
                }
              >
                <div className="text-[11px] text-slate-400">Max DD (MTM)</div>
                <div className="mt-1 whitespace-nowrap font-mono text-sm font-semibold text-amber-300 tabular-nums">
                  {maxDdPctDisplay.toFixed(2)}%
                </div>
              </div>
            </div>

            {/* Sharpe / Sortino (Daily √252) & Execution Realism Footnote */}
            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-800/80 bg-[#0b1120]/70 px-5 py-2 font-mono text-[11px] text-slate-400">
              <div className="flex flex-wrap items-center gap-3">
                <span title={result.sharpe_warning || `Excess Sharpe using Rf=${result.risk_free_rate_pct ?? 6.5}%`}>
                  Sharpe (Daily √252, Rf {result.risk_free_rate_pct ?? 6.5}%):{' '}
                  <strong className="text-slate-200">
                    {(() => {
                      const sh = result.daily_sharpe_ratio ?? result.sharpe_daily ?? result.sharpe_ratio;
                      return typeof sh === 'number' && !result.sharpe_suppressed
                        ? sh.toFixed(2)
                        : 'N/A (<60d / <30t)';
                    })()}
                  </strong>
                </span>
                <span title="Annualized Sortino ratio using downside deviation below daily Rf">
                  Sortino:{' '}
                  <strong className="text-slate-200">
                    {typeof result.sortino_ratio === 'number' && !result.sortino_suppressed
                      ? result.sortino_ratio.toFixed(2)
                      : 'N/A'}
                  </strong>
                </span>
                {typeof (result.bar_sharpe_ratio ?? result.sharpe_bar) === 'number' && !result.sharpe_suppressed && (
                  <span>
                    Bar Sharpe:{' '}
                    <strong className="text-slate-300">
                      {Number(result.bar_sharpe_ratio ?? result.sharpe_bar).toFixed(2)}
                    </strong>
                  </span>
                )}
                <span>
                  Profit Factor:{' '}
                  <strong className="text-slate-200">
                    {result.profit_factor_display ??
                      (result.profit_factor_infinite
                        ? '∞'
                        : result.profit_factor === null || result.profit_factor === undefined
                          ? '—'
                          : Number(result.profit_factor).toFixed(2))}
                  </strong>
                </span>
                {((result.long_trades ?? 0) > 0 || (result.short_trades ?? 0) > 0) && (
                  <span>
                    Long / Short:{' '}
                    <strong className="text-emerald-400">{result.long_trades ?? 0}</strong>
                    <span className="mx-1 text-slate-600">/</span>
                    <strong className="text-red-400">{result.short_trades ?? 0}</strong>
                  </span>
                )}
                {result.risk_gate?.enabled && (
                  <span
                    className={
                      result.risk_gate.kill_switch_triggered
                        ? 'text-red-300'
                        : (result.risk_gate.total_rejected ?? 0) > 0
                          ? 'text-amber-300'
                          : 'text-emerald-400'
                    }
                  >
                    Risk Gate:{' '}
                    {result.risk_gate.kill_switch_triggered
                      ? 'Daily-Loss Kill Switch Engaged'
                      : `${result.risk_gate.total_rejected ?? 0} blocked`}
                  </span>
                )}
              </div>
              <span className="text-[10px] text-slate-500">
                Next-bar open fills · Tick-aligned stops/targets · Stop before target
                {(result.trail_trigger_pct ?? 0) > 0
                  ? ` · BE +${result.trail_trigger_pct}% / Step ${result.trail_step_pct ?? 0.1}%`
                  : ''}
                {result.intraday_square_off_time ? ` · Intraday ${result.intraday_square_off_time} Open Sq-Off` : ''}
              </span>
            </div>
          </div>

          {/* Hypothetical Daily Summary + Hypothetical Monthly Performance */}
          <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
            {/* Daily Summary */}
            <div className="overflow-hidden rounded-xl border border-slate-800 bg-[#111827] p-4">
              <h4 className="mb-3 text-xs font-semibold text-slate-300">Hypothetical Daily Summary</h4>
              <div className="overflow-hidden rounded-lg border border-slate-800">
                <table className="w-full border-collapse text-center text-xs">
                  <thead className="bg-[#0b1120] text-[11px] font-semibold text-slate-400">
                    <tr>
                      <th className="px-3 py-2 text-left">Day</th>
                      <th className="px-3 py-2">Avg. Return %</th>
                      <th className="px-3 py-2">Max Profit %</th>
                      <th className="px-3 py-2">Max Loss %</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/70 font-mono tabular-nums">
                    {activeStats.dailySummary.map((d) => (
                      <tr key={d.day} className="hover:bg-slate-800/30">
                        <td className="px-3 py-2 text-left font-sans font-medium text-slate-300">{d.day}</td>
                        <td
                          className={`px-3 py-2 font-semibold ${
                            d.avg > 0 ? 'text-emerald-400' : d.avg < 0 ? 'text-red-400' : 'text-slate-400'
                          }`}
                        >
                          {d.avg >= 0 ? '+' : ''}
                          {d.avg.toFixed(2)}%
                        </td>
                        <td className="px-3 py-2 text-emerald-400">{d.maxProfit.toFixed(2)}%</td>
                        <td className="px-3 py-2 text-red-400">{d.maxLoss.toFixed(2)}%</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>

            {/* Monthly Performance Heatmap */}
            <div className="overflow-hidden rounded-xl border border-slate-800 bg-[#111827] p-4">
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h4 className="text-xs font-semibold text-slate-300">Monthly Equity Performance</h4>
                  <span className="font-mono text-[10px] text-slate-500">
                    Server equity-curve returns ({includeCharges ? 'Net' : 'Gross'})
                  </span>
                </div>
                {monthlyAvailableYears.length > 1 ? (
                  <div className="flex items-center gap-1 font-mono text-[11px]">
                    <button
                      type="button"
                      onClick={() => setSelectedYear('ALL')}
                      className={`rounded px-2 py-0.5 font-semibold ${
                        selectedYear === 'ALL'
                          ? 'bg-sky-500/20 text-sky-300'
                          : 'text-slate-400 hover:text-slate-200'
                      }`}
                    >
                      All
                    </button>
                    {monthlyAvailableYears.map((yr) => (
                      <button
                        key={yr}
                        type="button"
                        onClick={() => setSelectedYear(yr)}
                        className={`rounded px-2 py-0.5 font-semibold ${
                          selectedYear === yr
                            ? 'bg-sky-500/20 text-sky-300'
                            : 'text-slate-400 hover:text-slate-200'
                        }`}
                      >
                        {yr}
                      </button>
                    ))}
                  </div>
                ) : (
                  <span className="font-mono text-xs font-semibold text-slate-400">
                    {monthlyAvailableYears[0] || yearLabel}
                  </span>
                )}
              </div>
              <div className="grid grid-cols-6 gap-2.5">
                {displayedMonthly.map((m) => {
                  const hasData = m.hasEquity;
                  const pos = m.retPct >= 0;
                  const bg = !hasData
                    ? 'border-slate-800 bg-[#0b1120] text-slate-600'
                    : pos
                      ? 'border-emerald-700/70 bg-emerald-600/25 text-emerald-300'
                      : 'border-red-800/70 bg-red-600/25 text-red-300';
                  return (
                    <div key={m.monthKey} className="flex flex-col items-center gap-1">
                      <div
                        className={`flex h-12 w-full items-center justify-center rounded-lg border font-mono text-[11px] font-bold tabular-nums ${bg}`}
                        title={`${m.monthKey}: ${m.count} trades, ₹${m.pnl.toFixed(2)}`}
                      >
                        {hasData ? `${pos ? '+' : ''}${m.retPct.toFixed(1)}%` : '—'}
                      </div>
                      <span className="text-[11px] text-slate-400">{m.label}</span>
                    </div>
                  );
                })}
              </div>
            </div>
          </div>

          {/* Chart / Trade Log Section */}
          <div className="space-y-3 rounded-xl border border-slate-800 bg-[#111827] p-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <h4 className="text-xs font-semibold text-slate-200">Chart / Trade Log ({chartSymbol})</h4>
                {result.indicator_columns && result.indicator_columns.length > 0 && (
                  <span className="font-mono text-[10px] text-slate-500">
                    Indicators: {result.indicator_columns.slice(0, 5).join(', ')}
                    {result.indicator_columns.length > 5 ? ` +${result.indicator_columns.length - 5}` : ''}
                  </span>
                )}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  onClick={() => void handleDownloadOhlcvCsv('active')}
                  disabled={ohlcvExporting || !result.run_id}
                  className="inline-flex min-h-[32px] items-center gap-1.5 rounded-lg border border-emerald-700/70 bg-emerald-950/30 px-3 text-xs font-semibold text-emerald-300 hover:border-emerald-400 disabled:opacity-40"
                >
                  <FileSpreadsheet className="h-3.5 w-3.5" />
                  <span>
                    {ohlcvExporting
                      ? 'Exporting...'
                      : selectedSymbol === 'COMBINED'
                        ? 'Download All OHLCV + Indicators CSV'
                        : `Download ${selectedSymbol} OHLCV + Indicators CSV`}
                  </span>
                </button>
                {selectedSymbol !== 'COMBINED' && (result.symbols?.length || 0) > 1 && (
                  <button
                    type="button"
                    onClick={() => void handleDownloadOhlcvCsv('all')}
                    disabled={ohlcvExporting || !result.run_id}
                    className="inline-flex min-h-[32px] items-center gap-1.5 rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 text-xs font-semibold text-slate-300 hover:border-emerald-400 hover:text-emerald-300 disabled:opacity-40"
                  >
                    <Download className="h-3.5 w-3.5" />
                    <span>All Symbols CSV</span>
                  </button>
                )}
                <button
                  type="button"
                  onClick={handleDownloadCsv}
                  disabled={activeTrades.length === 0}
                  className="inline-flex min-h-[32px] items-center gap-1.5 rounded-lg border border-sky-700/70 bg-sky-950/30 px-3 text-xs font-semibold text-sky-300 hover:border-sky-400 disabled:opacity-40"
                >
                  <Download className="h-3.5 w-3.5" />
                  <span>Download Trade Log</span>
                </button>
              </div>
            </div>
            {ohlcvError && (
              <div className="rounded-lg border border-red-900/70 bg-red-950/40 px-3 py-2 text-xs text-red-200">
                {ohlcvError}
              </div>
            )}

            {chartSymbol && (
              <CandlestickChartPanel
                symbols={result.symbols || [chartSymbol]}
                activeSymbol={chartSymbol}
                onSelectSymbol={(sym) => setSelectedSymbol(sym)}
                exchange={result.deploy_spec?.exchange || 'NSE'}
                timeframe={result.timeframe || '1day'}
                fromDate={result.from_date}
                toDate={result.to_date}
                trades={activeTrades}
                backtestRunId={result.run_id}
                onQuickOrder={onQuickOrder}
                height={320}
                compactHeader
              />
            )}

            {/* Trade Log Table */}
            <div className="overflow-x-auto rounded-lg border border-slate-800">
              <table className="w-full border-collapse text-left text-xs">
                <thead className="border-b border-slate-800 bg-[#0b1120] text-[11px] font-semibold uppercase tracking-wide text-slate-400">
                  <tr>
                    <th className="px-3 py-2.5">Symbol</th>
                    <th className="px-3 py-2.5">Side</th>
                    <th className="px-3 py-2.5">Entry Date</th>
                    <th className="px-3 py-2.5">Exit Date</th>
                    <th className="px-3 py-2.5">Exit Reason</th>
                    <th className="px-3 py-2.5 text-right">Qty</th>
                    <th className="px-3 py-2.5 text-right">Entry</th>
                    <th className="px-3 py-2.5 text-right">Exit</th>
                    <th className="px-3 py-2.5 text-right">Charges</th>
                    <th className="px-3 py-2.5 text-right">Slippage</th>
                    <th className="px-3 py-2.5 text-right">P&amp;L</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/70 font-mono tabular-nums">
                  {displayedTrades.length === 0 ? (
                    <tr>
                      <td colSpan={11} className="px-4 py-6 text-center font-sans text-slate-500">
                        No trades executed for this selection.
                      </td>
                    </tr>
                  ) : (
                    displayedTrades.map((tr, i) => {
                      const pnl = includeCharges ? tr.pnl : tr.gross_pnl;
                      const slipVal = Number(tr.slippage_cost ?? 0);
                      const slipBpsLabel =
                        tr.slippage_bps !== undefined
                          ? `${tr.slippage_bps} bps`
                          : result.execution_assumptions?.slippage_bps !== undefined &&
                              result.execution_assumptions?.slippage_bps !== null
                            ? `${result.execution_assumptions.slippage_bps} bps`
                            : '';
                      const slipShortTag = tr.stop_slippage_applied
                        ? `${slipBpsLabel || 'Slip'} · Stop`
                        : tr.liquidity_tier
                          ? `${slipBpsLabel || 'Slip'} · ${tr.liquidity_tier.replace(/_/g, ' ')}`
                          : slipBpsLabel || (slipVal <= 0 ? '0 bps' : '');
                      const slipTooltip =
                        tr.slippage_reason ||
                        (slipVal > 0
                          ? `Modeled slippage ₹${slipVal.toFixed(2)} (${activeSlippageExplain})`
                          : 'No modeled slippage attached');
                      const sideLabel = (tr.side || 'LONG').toUpperCase();
                      const reason = (tr.exit_reason || 'EXIT').toUpperCase();
                      const tagColor =
                        reason.includes('TAKE_PROFIT') || reason.includes('TP') || reason.includes('TARGET') || reason.includes('STEP_TRAILING')
                          ? 'text-emerald-400'
                          : reason.includes('BREAKEVEN') || reason.includes('INTRADAY_')
                            ? 'text-amber-300'
                            : reason.includes('SL') || reason.includes('STOP')
                              ? 'text-red-400'
                              : 'text-sky-300';
                      return (
                        <tr key={`${tr.symbol}-${tr.entry_date}-${i}`} className="hover:bg-slate-800/40">
                          <td className="px-3 py-2 font-semibold text-slate-100">{tr.symbol || chartSymbol}</td>
                          <td
                            className={`px-3 py-2 font-semibold ${
                              sideLabel === 'SHORT' ? 'text-red-400' : 'text-emerald-400'
                            }`}
                          >
                            {sideLabel}
                          </td>
                          <td className="px-3 py-2 text-slate-400">{tr.entry_date.slice(0, 16).replace('T', ' ')}</td>
                          <td className="px-3 py-2 text-slate-400">{tr.exit_date.slice(0, 16).replace('T', ' ')}</td>
                          <td className={`px-3 py-2 font-semibold ${tagColor}`}>{reason}</td>
                          <td className="px-3 py-2 text-right text-slate-300">{tr.qty}</td>
                          <td className="px-3 py-2 text-right text-slate-200">{tr.entry_price.toFixed(2)}</td>
                          <td className="px-3 py-2 text-right text-slate-200">{tr.exit_price.toFixed(2)}</td>
                          <td className="px-3 py-2 text-right text-slate-400">₹{tr.charges.toFixed(2)}</td>
                          <td
                            className="px-3 py-2 text-right"
                            title={slipTooltip}
                          >
                            <div className={slipVal > 0 ? 'text-amber-300' : 'text-slate-500'}>
                              ₹{slipVal.toFixed(2)}
                            </div>
                            {slipShortTag && (
                              <div className="font-sans text-[10px] leading-tight text-slate-400">
                                {slipShortTag}
                              </div>
                            )}
                          </td>
                          <td
                            className={`px-3 py-2 text-right font-semibold ${
                              pnl >= 0 ? 'text-emerald-400' : 'text-red-400'
                            }`}
                          >
                            {pnl >= 0 ? '+' : ''}₹{pnl.toFixed(2)}
                          </td>
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            </div>

            {activeTrades.length > 15 && (
              <div className="text-right">
                <button
                  type="button"
                  onClick={() => setShowAllTrades((v) => !v)}
                  className="text-xs font-semibold text-sky-400 hover:text-sky-300"
                >
                  {showAllTrades ? 'Show Top 15 Trades' : `See All Transactions (${activeTrades.length})`}
                </button>
              </div>
            )}
          </div>

          {/* Interactive Portfolio Equity & Cumulative P&L Chart with Dates */}
          <PortfolioPnlChart
            title={`${selectedSymbol === 'COMBINED' ? 'Portfolio Cumulative P&L' : `${selectedSymbol} Cumulative P&L`} (${includeCharges ? 'Net' : 'Gross'})`}
            initialCapital={result.initial_capital}
            fromDate={result.from_date}
            toDate={result.to_date}
            includeCharges={includeCharges}
            isCombined={selectedSymbol === 'COMBINED'}
            equityCurve={result.equity_curve}
            tradeSeries={activeStats.cumSeries}
            totalPnl={activeStats.totalPnl}
          />

          {/* Statistical Support & Resistance Event Validation Report */}
          {(showSrValidation || isSrStrategy) && (
            <SRValidationLab
              defaultSymbols={result.symbols}
              defaultExchange={result.deploy_spec?.exchange || 'NSE'}
              defaultTimeframe={result.timeframe || '1day'}
              defaultFromDate={result.from_date}
              defaultToDate={result.to_date}
              defaultParams={result.deploy_spec?.params}
              compact
            />
          )}
        </div>
      </div>

      {/* Deploy / Notification Based Trading Modal */}
      {deployOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4 backdrop-blur-sm">
          <div className="flex max-h-[92vh] w-full max-w-lg flex-col overflow-hidden rounded-xl border border-slate-700 bg-[#111827] shadow-2xl">
            <div className="flex items-center justify-between border-b border-slate-800 px-5 py-4">
              <div className="flex items-center gap-2">
                <Rocket className="h-4 w-4 text-sky-400" />
                <h3 className="text-sm font-semibold text-slate-100">Deploy Strategy Live</h3>
              </div>
              <button
                type="button"
                onClick={() => setDeployOpen(false)}
                className="text-slate-400 hover:text-slate-100"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="flex-1 space-y-4 overflow-y-auto p-5 text-xs">
              <div>
                <label className="mb-1.5 block font-semibold text-slate-300">Deployment Name</label>
                <input
                  type="text"
                  value={deployName}
                  onChange={(e) => setDeployName(e.target.value)}
                  className="min-h-[38px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                />
              </div>

              {/* Target Stock Universe / Basket / Custom Stocks */}
              <div className="space-y-2.5 rounded-lg border border-slate-800 bg-[#0b1120]/70 p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <label className="font-semibold text-slate-200">Target Stocks / Universe</label>
                  <span className="font-mono text-[10px] text-slate-500">All universe symbols subscribed</span>
                </div>
                <div className="grid grid-cols-2 gap-1 rounded-md border border-slate-800 bg-[#111827] p-0.5 sm:grid-cols-4">
                  {(
                    [
                      { id: 'backtest', label: `Backtest (${deploySymbolsList.length})` },
                      { id: 'universe', label: 'NSE Universe' },
                      { id: 'basket', label: 'My Basket' },
                      { id: 'custom', label: 'Custom Stocks' },
                    ] as const
                  ).map((tab) => (
                    <button
                      key={tab.id}
                      type="button"
                      onClick={() => setDeployTargetMode(tab.id)}
                      className={`min-h-[28px] rounded px-2 text-[11px] font-semibold transition-colors ${
                        deployTargetMode === tab.id
                          ? 'bg-sky-500 text-slate-950'
                          : 'text-slate-400 hover:text-slate-100'
                      }`}
                    >
                      {tab.label}
                    </button>
                  ))}
                </div>

                {deployTargetMode === 'universe' && (
                  <select
                    value={deployUniverse}
                    onChange={(e) => setDeployUniverse(e.target.value)}
                    className="min-h-[36px] w-full rounded-lg border border-slate-700 bg-[#111827] px-2.5 text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                  >
                    {(meta?.universes || [{ id: 'NIFTY_50', label: 'NIFTY 50', count: 50 }]).map((u) => (
                      <option key={u.id} value={u.id}>
                        {u.label} ({u.count})
                      </option>
                    ))}
                  </select>
                )}

                {deployTargetMode === 'basket' && (
                  (meta?.baskets || []).length > 0 ? (
                    <select
                      value={deployBasketId}
                      onChange={(e) => setDeployBasketId(e.target.value)}
                      className="min-h-[36px] w-full rounded-lg border border-slate-700 bg-[#111827] px-2.5 text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                    >
                      {(meta?.baskets || []).map((b) => (
                        <option key={b.id} value={b.id}>
                          {b.name} ({b.symbols.length} symbols)
                        </option>
                      ))}
                    </select>
                  ) : (
                    <p className="text-[11px] text-slate-400">
                      No custom baskets saved yet. Choose NSE Universe or Custom Stocks.
                    </p>
                  )
                )}

                {(deployTargetMode === 'backtest' || deployTargetMode === 'custom') && (
                  <div className="space-y-2">
                    <div className="flex gap-1.5">
                      <input
                        type="text"
                        value={deployCustomInput}
                        onChange={(e) => setDeployCustomInput(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') {
                            e.preventDefault();
                            handleAddDeploySymbols();
                          }
                        }}
                        placeholder="Add symbols (e.g. RELIANCE, TCS, SBIN)"
                        className="min-h-[34px] flex-1 rounded-lg border border-slate-700 bg-[#111827] px-2.5 font-mono text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                      />
                      <button
                        type="button"
                        onClick={handleAddDeploySymbols}
                        className="min-h-[34px] rounded-lg border border-sky-700/70 bg-sky-950/40 px-3 text-xs font-semibold text-sky-300 hover:border-sky-400"
                      >
                        Add
                      </button>
                    </div>
                    {deploySymbolsList.length > 0 && (
                      <div className="flex max-h-24 flex-wrap gap-1.5 overflow-y-auto">
                        {deploySymbolsList.map((sym) => (
                          <span
                            key={sym}
                            className="inline-flex items-center gap-1 rounded border border-slate-700 bg-[#111827] px-2 py-0.5 font-mono text-[11px] text-slate-200"
                          >
                            {sym}
                            <button
                              type="button"
                              onClick={() => setDeploySymbolsList((prev) => prev.filter((s) => s !== sym))}
                              className="text-slate-500 hover:text-red-400"
                              aria-label={`Remove ${sym}`}
                            >
                              ×
                            </button>
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>

              <div>
                <label className="mb-1.5 block font-semibold text-slate-300">Execution Workflow</label>
                <div className="space-y-2">
                  {[
                    {
                      id: 'live_alert' as const,
                      title: 'Notification Based Trading (1-Click Alerts)',
                      desc: 'Generates actionable BUY/SELL alerts; you approve execution in 1 click.',
                    },
                    {
                      id: 'paper' as const,
                      title: 'Paper Trading (Virtual Portfolio)',
                      desc: 'Simulates real-time fills with Zerodha/Upstox real trading charges.',
                    },
                    {
                      id: 'live_auto' as const,
                      title: 'Gated Auto-Execute (Broker Live)',
                      desc: 'Routes orders automatically after passing Kill Switch, Risk Limits & 6-Gate Preflight.',
                    },
                  ].map((opt) => (
                    <button
                      key={opt.id}
                      type="button"
                      onClick={() => setDeployExecMode(opt.id)}
                      className={`w-full rounded-lg border p-3 text-left transition-colors ${
                        deployExecMode === opt.id
                          ? 'border-sky-500 bg-sky-950/40'
                          : 'border-slate-800 bg-[#0b1120] hover:border-slate-700'
                      }`}
                    >
                      <div className="font-semibold text-slate-100">{opt.title}</div>
                      <div className="mt-0.5 text-[11px] text-slate-400">{opt.desc}</div>
                    </button>
                  ))}
                </div>
              </div>

              {/* Position Sizing & Inherited Risk Rules */}
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                <div>
                  <label className="mb-1.5 block font-semibold text-slate-300">Total Capital (₹)</label>
                  <input
                    type="number"
                    min={5000}
                    step={25000}
                    value={deployCapital}
                    onChange={(e) => setDeployCapital(Math.max(5000, Number(e.target.value) || 5000))}
                    className="min-h-[36px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 tabular-nums focus:border-sky-400 focus:outline-none"
                  />
                </div>
                {(result.deploy_spec?.allocation_mode || result.allocation_mode) === 'fixed_capital' && (
                  <div>
                    <label className="mb-1.5 block font-semibold text-slate-300">Capital / Trade (₹)</label>
                    <input
                      type="number"
                      min={1000}
                      step={10000}
                      value={deployCapPerTrade}
                      onChange={(e) => setDeployCapPerTrade(Math.max(1000, Number(e.target.value) || 1000))}
                      className="min-h-[36px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 tabular-nums focus:border-sky-400 focus:outline-none"
                    />
                  </div>
                )}
                <div>
                  <label className="mb-1.5 block font-semibold text-slate-300">Max Positions</label>
                  <input
                    type="number"
                    min={1}
                    max={50}
                    value={deployMaxPositions}
                    onChange={(e) => setDeployMaxPositions(Math.max(1, Math.min(50, Number(e.target.value) || 1)))}
                    className="min-h-[36px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 tabular-nums focus:border-sky-400 focus:outline-none"
                  />
                </div>
              </div>

              <div className="rounded-lg border border-slate-800 bg-[#0b1120] px-3 py-2 font-mono text-[11px] text-slate-400">
                <div>
                  {result.timeframe} · Side {result.deploy_spec?.side || result.side || 'BUY'} · SL{' '}
                  {result.deploy_spec?.stop_loss_pct ?? 0}% · TP {result.deploy_spec?.take_profit_pct ?? 0}% · Engine{' '}
                  {result.deploy_spec?.indicator_backend || result.indicator_backend || 'builtin'}
                  {result.warmup_bars_enforced ? ` (Warm-up ${result.warmup_bars_enforced} bars)` : ''}
                </div>
                {((result.deploy_spec?.trail_trigger_pct ?? 0) > 0 || result.deploy_spec?.intraday_square_off_time) && (
                  <div className="mt-0.5 text-amber-300/90">
                    {(result.deploy_spec?.trail_trigger_pct ?? 0) > 0
                      ? `Breakeven +${result.deploy_spec?.trail_trigger_pct}% · Step-Trail ${result.deploy_spec?.trail_step_pct ?? 0.1}%`
                      : ''}
                    {result.deploy_spec?.intraday_square_off_time
                      ? `${(result.deploy_spec?.trail_trigger_pct ?? 0) > 0 ? ' · ' : ''}Intraday Sq-Off ${result.deploy_spec.intraday_square_off_time} Open`
                      : ''}
                  </div>
                )}
              </div>

              {/* Evaluation Mode, Exchange & Product */}
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                <div className="sm:col-span-1">
                  <label className="mb-1.5 block font-semibold text-slate-300">Exchange</label>
                  <select
                    value={deployExchange}
                    onChange={(e) => setDeployExchange(e.target.value)}
                    className="min-h-[36px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                  >
                    <option value="NSE">NSE</option>
                    <option value="BSE">BSE</option>
                    <option value="NFO">NFO</option>
                    <option value="BFO">BFO</option>
                    <option value="MCX">MCX</option>
                  </select>
                </div>
                <div className="sm:col-span-1">
                  <label className="mb-1.5 block font-semibold text-slate-300">Product</label>
                  <select
                    value={deployProduct}
                    onChange={(e) => setDeployProduct(e.target.value)}
                    className="min-h-[36px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                  >
                    <option value="MIS">MIS (Intraday)</option>
                    <option value="CNC">CNC (Delivery)</option>
                    <option value="NRML">NRML (F&amp;O/MCX)</option>
                  </select>
                </div>
                <div className="sm:col-span-1">
                  <label className="mb-1.5 block font-semibold text-slate-300">Signal Evaluation</label>
                  <select
                    value={deployEvalMode}
                    onChange={(e) => setDeployEvalMode(e.target.value as 'completed_bar' | 'intrabar')}
                    className="min-h-[36px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                  >
                    <option value="completed_bar">Completed Candle Close (Recommended)</option>
                    <option value="intrabar">Intrabar Live Tick</option>
                  </select>
                </div>
              </div>

              {securityStatus && !securityStatus.live_trading_enabled && (
                <div className="flex items-start gap-2 rounded-lg border border-amber-800/70 bg-amber-950/30 px-3 py-2 text-[11px] text-amber-200">
                  <Lock className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-400" />
                  <span>
                    <strong>Live Trading Locked</strong> (<code>ALGODESK_ENABLE_LIVE_TRADING=false</code>). Paper Trading and 1-Click Alerts are ready; enable the server env flag before Gated Auto-Execute.
                  </span>
                </div>
              )}

              {deployMsg && (
                <div
                  className={`rounded-lg border px-3 py-2 text-xs ${
                    deployMsg.type === 'ok'
                      ? 'border-emerald-800 bg-emerald-950/40 text-emerald-200'
                      : 'border-red-900 bg-red-950/40 text-red-200'
                  }`}
                >
                  {deployMsg.text}
                </div>
              )}

              <div className="flex justify-end gap-2 pt-1">
                <button
                  type="button"
                  onClick={() => setDeployOpen(false)}
                  className="min-h-[36px] rounded-lg border border-slate-700 px-4 font-semibold text-slate-300"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={() => void handleDeploySubmit()}
                  disabled={deployBusy}
                  className="min-h-[36px] rounded-lg bg-sky-500 px-5 font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
                >
                  {deployBusy ? 'Deploying...' : 'Take Live'}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
