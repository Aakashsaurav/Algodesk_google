import { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '../../utils/authClient';
import { Plus, Trash2, RefreshCw, Download, AlertTriangle } from 'lucide-react';
import type { ChargeBreakdown } from './types';

interface OptionLeg {
  side: 'BUY' | 'SELL';
  option_type: 'CE' | 'PE';
  strike: number;
  lots: number;
  lot_size: number;
  premium: number;
  iv_pct: number;
  tradingsymbol?: string;
  instrument_key?: string;
  exchange?: string;
  pricing_source?: string;
}

interface OptionsChainRow {
  strike: number;
  option_type: 'CE' | 'PE';
  ltp?: number;
  bid?: number;
  ask?: number;
  iv_pct?: number;
  oi?: number;
  tradingsymbol?: string;
  instrument_key?: string;
}

interface OptionsAnalysis {
  ok: boolean;
  underlying?: string;
  expiry?: string | null;
  spot: number;
  forward_price?: number;
  dividend_yield_pct?: number;
  risk_free_rate_pct?: number;
  dte_days: number;
  net_premium: number;
  net_premium_label: string;
  max_profit: number;
  max_profit_net?: number;
  max_profit_gross?: number;
  max_profit_unlimited: boolean;
  max_loss: number;
  max_loss_net?: number;
  max_loss_gross?: number;
  max_loss_unlimited: boolean;
  risk_reward: number | null;
  risk_reward_net?: number | null;
  risk_reward_gross?: number | null;
  breakevens: number[];
  breakevens_net?: number[];
  breakevens_gross?: number[];
  estimated_margin_inr: number;
  margin_source?: string;
  margin_warning?: string | null;
  span_margin_inr?: number | null;
  exposure_margin_inr?: number | null;
  pricing_source?: string;
  pricing_warning?: string | null;
  lot_size_source?: string;
  warnings?: string[];
  estimated_spread_cost_inr?: number;
  estimated_itm_exercise_stt_at_spot_inr?: number;
  physical_settlement_required?: boolean;
  physical_settlement_warning?: string | null;
  charges: ChargeBreakdown;
  net_greeks: { delta: number; gamma: number; theta: number; vega: number };
  legs: Array<OptionLeg & { qty: number; bs_price: number; delta: number; gamma: number; theta: number; vega: number }>;
  payoff_curve: Array<{ spot: number; expiry_pnl: number; expiry_gross_pnl?: number; t0_pnl: number }>;
}

interface Props {
  templates:
    | Array<{ id: string; name: string; outlook?: string; description?: string }>
    | Record<string, { id: string; name: string; outlook?: string; description?: string }>;
  initialTemplate?: { id: string; spot?: number; step?: number; lotSize?: number; underlying?: string } | null;
}

const UNDERLYING_DEFAULTS: Record<string, { spot: number; step: number; lotSize: number }> = {
  NIFTY: { spot: 24200, step: 100, lotSize: 65 },
  BANKNIFTY: { spot: 51500, step: 100, lotSize: 30 },
  FINNIFTY: { spot: 23800, step: 100, lotSize: 60 },
  MIDCPNIFTY: { spot: 12200, step: 50, lotSize: 120 },
  SENSEX: { spot: 79500, step: 100, lotSize: 20 },
  BANKEX: { spot: 58500, step: 100, lotSize: 30 },
};

const fmtInr = (v: number | null | undefined) =>
  `₹${Number(v ?? 0).toLocaleString('en-IN', { maximumFractionDigits: 2 })}`;

export function OptionsStudio({ templates, initialTemplate }: Props) {
  const templateList = Array.isArray(templates)
    ? templates
    : templates && typeof templates === 'object'
      ? Object.values(templates)
      : [];
  const initUnderlying = (initialTemplate?.underlying || 'NIFTY').toUpperCase();
  const initDefaults = UNDERLYING_DEFAULTS[initUnderlying] || UNDERLYING_DEFAULTS.NIFTY;
  const [underlying, setUnderlying] = useState(initUnderlying);
  const [expiry, setExpiry] = useState('');
  const [availableExpiries, setAvailableExpiries] = useState<string[]>([]);
  const [spot, setSpot] = useState(initialTemplate?.spot ?? initDefaults.spot);
  const [step, setStep] = useState(initialTemplate?.step ?? initDefaults.step);
  const [lotSize, setLotSize] = useState(initialTemplate?.lotSize ?? initDefaults.lotSize);
  const [lotSizeSource, setLotSizeSource] = useState<string>('sebi_2026_fallback');
  const [dteDays, setDteDays] = useState(7);
  const [ivPct, setIvPct] = useState(15);
  const [chargesProfile, setChargesProfile] = useState<'zerodha' | 'upstox' | 'zero'>('zerodha');
  const [activeTemplate, setActiveTemplate] = useState(initialTemplate?.id ?? 'iron_condor');
  const [legs, setLegs] = useState<OptionLeg[]>([]);
  const [liveChain, setLiveChain] = useState<OptionsChainRow[]>([]);
  const [chainStatus, setChainStatus] = useState<{ source: string; broker?: string; warning?: string | null } | null>(null);
  const [analysis, setAnalysis] = useState<OptionsAnalysis | null>(null);
  const [loading, setLoading] = useState(false);
  const [chainLoading, setChainLoading] = useState(false);
  const [error, setError] = useState('');

  const loadTemplate = useCallback(
    async (
      tplId: string,
      opts?: {
        underlying?: string;
        expiry?: string;
        spot?: number;
        step?: number;
        lotSize?: number;
        dteDays?: number;
        ivPct?: number;
        chargesProfile?: 'zerodha' | 'upstox' | 'zero';
        liveChainRows?: OptionsChainRow[];
      }
    ) => {
      setLoading(true);
      setError('');
      try {
        const effUnderlying = opts?.underlying ?? underlying;
        const effExpiry = opts?.expiry ?? expiry;
        const effSpot = opts?.spot ?? spot;
        const effStep = opts?.step ?? step;
        const effLot = opts?.lotSize;
        const effDte = opts?.dteDays ?? dteDays;
        const effIv = opts?.ivPct ?? ivPct;
        const effProf = opts?.chargesProfile ?? chargesProfile;
        const effChain = opts?.liveChainRows ?? liveChain;

        const res = await apiFetch('/api/streak/options/template', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            template_id: tplId,
            underlying: effUnderlying,
            expiry: effExpiry || undefined,
            spot: effSpot,
            step: effStep,
            lot_size: effLot,
            dte_days: effDte,
            iv_pct: effIv,
            charges_profile: effProf,
            use_live_chain: effChain.length > 0,
            live_chain: effChain.length > 0 ? effChain : undefined,
            use_broker_margin: true,
          }),
        });
        const body = await res.json();
        if (!res.ok) throw new Error(body.detail || 'Could not build options template.');
        setActiveTemplate(tplId);
        if (typeof body.lot_size === 'number' && body.lot_size > 0) {
          setLotSize(body.lot_size);
        }
        if (typeof body.lot_size_source === 'string') {
          setLotSizeSource(body.lot_size_source);
        }
        setLegs(body.legs || []);
        setAnalysis(body.analysis || null);
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Options template failed.');
      } finally {
        setLoading(false);
      }
    },
    [underlying, expiry, spot, step, dteDays, ivPct, chargesProfile, liveChain]
  );

  const loadLiveChain = useCallback(
    async (targetUnderlying = underlying, targetExpiry = expiry) => {
      setChainLoading(true);
      setError('');
      try {
        const qs = new URLSearchParams({ underlying: targetUnderlying });
        if (targetExpiry) qs.set('expiry', targetExpiry);
        const res = await apiFetch(`/api/streak/options/chain?${qs.toString()}`);
        const body = await res.json();
        if (!res.ok) throw new Error(body.detail || 'Could not fetch option chain.');
        const nextExpiries: string[] = Array.isArray(body.expiries) ? body.expiries : [];
        setAvailableExpiries(nextExpiries);
        const nextExpiry = body.expiry || targetExpiry || nextExpiries[0] || '';
        setExpiry(nextExpiry);
        const nextLot = typeof body.lot_size === 'number' && body.lot_size > 0 ? body.lot_size : lotSize;
        setLotSize(nextLot);
        if (typeof body.lot_size_source === 'string') setLotSizeSource(body.lot_size_source);
        const nextSpot = typeof body.spot === 'number' && body.spot > 0 ? body.spot : spot;
        if (typeof body.spot === 'number' && body.spot > 0) setSpot(body.spot);
        const rows: OptionsChainRow[] = Array.isArray(body.chain) ? body.chain : [];
        setLiveChain(rows);
        setChainStatus({
          source: body.pricing_source || (rows.length > 0 ? 'live_chain' : 'theoretical_bsm_fallback'),
          broker: body.broker_id,
          warning: body.warning || null,
        });
        await loadTemplate(activeTemplate, {
          underlying: targetUnderlying,
          expiry: nextExpiry,
          spot: nextSpot,
          lotSize: nextLot,
          liveChainRows: rows,
        });
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Live option chain fetch failed.');
      } finally {
        setChainLoading(false);
      }
    },
    [underlying, expiry, lotSize, spot, activeTemplate, loadTemplate]
  );

  const analyzeLegs = useCallback(
    async (nextLegs: OptionLeg[]) => {
      if (nextLegs.length === 0) return;
      setLoading(true);
      setError('');
      try {
        const res = await apiFetch('/api/streak/options/analyze', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            underlying,
            expiry: expiry || undefined,
            spot,
            legs: nextLegs,
            dte_days: dteDays,
            charges_profile: chargesProfile,
            use_broker_margin: true,
          }),
        });
        const body = await res.json();
        if (!res.ok) throw new Error(body.detail || 'Options payoff calculation failed.');
        setAnalysis(body);
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Options calculation failed.');
      } finally {
        setLoading(false);
      }
    },
    [underlying, expiry, spot, dteDays, chargesProfile]
  );

  const handleUnderlyingChange = (nextU: string) => {
    const upper = nextU.toUpperCase();
    const defs = UNDERLYING_DEFAULTS[upper] || UNDERLYING_DEFAULTS.NIFTY;
    setUnderlying(upper);
    setExpiry('');
    setAvailableExpiries([]);
    setLiveChain([]);
    setChainStatus(null);
    setSpot(defs.spot);
    setStep(defs.step);
    setLotSize(defs.lotSize);
    void loadLiveChain(upper, '').catch(() =>
      loadTemplate(activeTemplate, {
        underlying: upper,
        expiry: '',
        spot: defs.spot,
        step: defs.step,
        liveChainRows: [],
      })
    );
  };

  useEffect(() => {
    const tid = initialTemplate?.id ?? 'iron_condor';
    const u = (initialTemplate?.underlying || 'NIFTY').toUpperCase();
    const defs = UNDERLYING_DEFAULTS[u] || UNDERLYING_DEFAULTS.NIFTY;
    const sp = initialTemplate?.spot ?? defs.spot;
    const st = initialTemplate?.step ?? defs.step;
    const ls = initialTemplate?.lotSize;
    setUnderlying(u);
    setActiveTemplate(tid);
    setSpot(sp);
    setStep(st);
    if (ls) setLotSize(ls);
    // C-12: Auto-sync live option chain & instrument-master lot size on mount instead of sitting on stale 24200 default
    if (!initialTemplate?.spot) {
      void loadLiveChain(u, '').catch(() =>
        loadTemplate(tid, {
          underlying: u,
          spot: sp,
          step: st,
          lotSize: ls,
          dteDays: 7,
          ivPct: 15,
          chargesProfile: 'zerodha',
        })
      );
    } else {
      void loadTemplate(tid, {
        underlying: u,
        spot: sp,
        step: st,
        lotSize: ls,
        dteDays: 7,
        ivPct: 15,
        chargesProfile: 'zerodha',
      });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialTemplate?.id, initialTemplate?.spot, initialTemplate?.underlying]);

  const updateLeg = (idx: number, patch: Partial<OptionLeg>) => {
    const next = legs.map((l, i) => (i === idx ? { ...l, ...patch } : l));
    setLegs(next);
  };

  const addLeg = () => {
    setLegs([
      ...legs,
      { side: 'BUY', option_type: 'CE', strike: Math.round(spot / step) * step, lots: 1, lot_size: lotSize, premium: 120, iv_pct: ivPct },
    ]);
  };

  const removeLeg = (idx: number) => {
    setLegs(legs.filter((_, i) => i !== idx));
  };

  // Render clean SVG Payoff Chart (Expiry solid + T+0 dashed + Breakeven markers)
  const renderPayoffSvg = () => {
    const pts = analysis?.payoff_curve || [];
    if (pts.length < 2) return null;
    const W = 760;
    const H = 260;
    const padL = 64;
    const padR = 20;
    const padT = 18;
    const padB = 34;

    const minX = pts[0].spot;
    const maxX = pts[pts.length - 1].spot;
    const allY = pts.flatMap((p) => [p.expiry_pnl, p.t0_pnl, 0]);
    const minY = Math.min(...allY);
    const maxY = Math.max(...allY);
    const spanY = Math.max(100, maxY - minY);

    const sx = (x: number) => padL + ((x - minX) / Math.max(1, maxX - minX)) * (W - padL - padR);
    const sy = (y: number) => padT + ((maxY - y) / spanY) * (H - padT - padB);
    const zeroY = sy(0);
    const spotX = sx(analysis!.spot);

    const expPath = pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${sx(p.spot).toFixed(1)},${sy(p.expiry_pnl).toFixed(1)}`).join(' ');
    const t0Path = pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${sx(p.spot).toFixed(1)},${sy(p.t0_pnl).toFixed(1)}`).join(' ');

    return (
      <svg viewBox={`0 0 ${W} ${H}`} className="h-[260px] w-full select-none">
        <rect x={padL} y={padT} width={W - padL - padR} height={H - padT - padB} fill="#090e1a" rx={6} />
        {/* Zero line */}
        <line x1={padL} y1={zeroY} x2={W - padR} y2={zeroY} stroke="#475569" strokeDasharray="4 4" strokeWidth={1} />
        {/* Spot vertical line */}
        <line x1={spotX} y1={padT} x2={spotX} y2={H - padB} stroke="#38bdf8" strokeDasharray="3 3" strokeWidth={1} />
        <text x={spotX + 4} y={padT + 12} fill="#38bdf8" fontSize="10" fontFamily="IBM Plex Mono">
          Spot {analysis!.spot.toLocaleString('en-IN')}
        </text>
        {/* T+0 dashed curve */}
        <path d={t0Path} fill="none" stroke="#94a3b8" strokeWidth={1.6} strokeDasharray="4 3" />
        {/* Expiry payoff curve */}
        <path d={expPath} fill="none" stroke="#34d399" strokeWidth={2.2} />
        {/* Breakevens */}
        {analysis!.breakevens.map((be, idx) => (
          <g key={idx}>
            <circle cx={sx(be)} cy={zeroY} r={4} fill="#f59e0b" />
            <text x={sx(be)} y={zeroY - 8} textAnchor="middle" fill="#fbbf24" fontSize="10" fontFamily="IBM Plex Mono">
              BE {be.toLocaleString('en-IN')}
            </text>
          </g>
        ))}
        {/* Axis labels */}
        <text x={padL - 8} y={padT + 10} textAnchor="end" fill="#94a3b8" fontSize="10" fontFamily="IBM Plex Mono">
          {Math.round(maxY).toLocaleString('en-IN')}
        </text>
        <text x={padL - 8} y={zeroY + 3} textAnchor="end" fill="#cbd5e1" fontSize="10" fontFamily="IBM Plex Mono">
          0
        </text>
        <text x={padL - 8} y={H - padB} textAnchor="end" fill="#94a3b8" fontSize="10" fontFamily="IBM Plex Mono">
          {Math.round(minY).toLocaleString('en-IN')}
        </text>
        <text x={padL} y={H - 10} fill="#64748b" fontSize="10" fontFamily="IBM Plex Mono">
          {Math.round(minX).toLocaleString('en-IN')}
        </text>
        <text x={W - padR} y={H - 10} textAnchor="end" fill="#64748b" fontSize="10" fontFamily="IBM Plex Mono">
          {Math.round(maxX).toLocaleString('en-IN')}
        </text>
      </svg>
    );
  };

  const pricingSource = analysis?.pricing_source || chainStatus?.source || 'theoretical_bsm_fallback';
  const marginSource = analysis?.margin_source || 'estimated_heuristic';
  const effLotSource = analysis?.lot_size_source || lotSizeSource;
  const isLivePricing = pricingSource === 'live_chain';
  const isBrokerMargin = marginSource === 'broker_span_api';

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight text-slate-100">Options Strategy Builder &amp; Payoff Charts</h1>
          <p className="text-sm text-slate-400">
            Live broker option chain quotes &amp; SPAN+Exposure margin when connected, with forward-adjusted Black-Scholes fallback (Rf {analysis?.risk_free_rate_pct ?? 6.5}%) and dynamic instrument-master lot sizes.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => void loadLiveChain(underlying, expiry)}
            disabled={chainLoading || loading}
            className="inline-flex h-9 items-center gap-2 rounded-lg border border-emerald-700/70 bg-emerald-950/30 px-3.5 text-xs font-semibold text-emerald-300 hover:border-emerald-400 disabled:opacity-50"
          >
            <Download className={`h-3.5 w-3.5 ${chainLoading ? 'animate-pulse' : ''}`} />
            {chainLoading ? 'Fetching Live Chain...' : 'Load Live Option Chain'}
          </button>
          <button
            type="button"
            onClick={() => void analyzeLegs(legs)}
            disabled={loading || legs.length === 0}
            className="inline-flex h-9 items-center gap-2 rounded-lg bg-sky-400 px-4 text-xs font-semibold text-sky-950 hover:bg-sky-300 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            Recalculate Payoff
          </button>
        </div>
      </div>

      {/* Explicit Pricing / Margin / Lot-Size Source Status Bar (N-07) */}
      <div className="flex flex-wrap items-center gap-2 rounded-xl border border-slate-800 bg-[#0b1120] px-4 py-2.5 font-mono text-[11px]">
        <span
          className={`rounded border px-2 py-0.5 font-semibold ${
            isLivePricing
              ? 'border-emerald-700/70 bg-emerald-950/40 text-emerald-300'
              : 'border-amber-700/70 bg-amber-950/40 text-amber-300'
          }`}
        >
          Pricing: {isLivePricing ? `LIVE CHAIN (${chainStatus?.broker || 'BROKER'})` : 'THEORETICAL BSM FALLBACK'}
        </span>
        <span
          className={`rounded border px-2 py-0.5 font-semibold ${
            isBrokerMargin
              ? 'border-emerald-700/70 bg-emerald-950/40 text-emerald-300'
              : 'border-amber-700/70 bg-amber-950/40 text-amber-300'
          }`}
        >
          Margin: {isBrokerMargin ? 'BROKER SPAN + EXPOSURE' : 'ESTIMATED HEURISTIC (NOT FOR LIVE SIZING)'}
        </span>
        <span className="rounded border border-slate-700 bg-[#111827] px-2 py-0.5 text-slate-300">
          Lot Size: {lotSize} ({effLotSource === 'instrument_master' ? 'Instrument Master' : 'SEBI 2026 Fallback'})
        </span>
        {analysis?.forward_price && (
          <span className="text-slate-400">
            Fwd {analysis.forward_price.toFixed(1)} · Div {analysis.dividend_yield_pct ?? 1.2}% · Rf {analysis.risk_free_rate_pct ?? 6.5}%
          </span>
        )}
        {typeof analysis?.estimated_spread_cost_inr === 'number' && analysis.estimated_spread_cost_inr > 0 && (
          <span className="rounded border border-slate-700 bg-[#111827] px-2 py-0.5 text-slate-300">
            Bid-Ask Spread: {fmtInr(analysis.estimated_spread_cost_inr)}
          </span>
        )}
        {typeof analysis?.span_margin_inr === 'number' && analysis.span_margin_inr > 0 && (
          <span className="text-slate-400">
            SPAN {fmtInr(analysis.span_margin_inr)} + Exp {fmtInr(analysis.exposure_margin_inr ?? 0)}
          </span>
        )}
      </div>

      {(analysis?.pricing_warning || analysis?.margin_warning || analysis?.physical_settlement_warning || chainStatus?.warning) && (
        <div className="flex items-start gap-2.5 rounded-lg border border-amber-800/70 bg-amber-950/30 px-4 py-2.5 text-xs text-amber-200">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-400" />
          <div className="space-y-0.5">
            {chainStatus?.warning && <p>{chainStatus.warning}</p>}
            {analysis?.pricing_warning && <p>{analysis.pricing_warning}</p>}
            {analysis?.margin_warning && <p>{analysis.margin_warning}</p>}
            {analysis?.physical_settlement_warning && <p>{analysis.physical_settlement_warning}</p>}
          </div>
        </div>
      )}

      {/* Templates Strip */}
      <div className="rounded-xl border border-slate-800 bg-[#111827] p-4 space-y-4">
        <div className="flex flex-wrap items-center gap-2">
          {templateList.map((t) => (
            <button
              key={t.id}
              type="button"
              onClick={() => void loadTemplate(t.id)}
              className={`rounded-md border px-3 py-1.5 text-xs font-medium transition-colors ${
                activeTemplate === t.id
                  ? 'border-sky-400 bg-sky-500/15 text-sky-300'
                  : 'border-slate-800 bg-[#0b1120] text-slate-300 hover:border-slate-600'
              }`}
              title={t.description}
            >
              {t.name}
            </button>
          ))}
        </div>

        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4 lg:grid-cols-8">
          <label className="space-y-1">
            <span className="block text-[11px] font-medium text-slate-400">Underlying</span>
            <select
              value={underlying}
              onChange={(e) => handleUnderlyingChange(e.target.value)}
              className="h-9 w-full rounded-md border border-slate-700 bg-[#0b1120] px-2 font-mono text-xs text-slate-100"
            >
              {Object.keys(UNDERLYING_DEFAULTS).map((sym) => (
                <option key={sym} value={sym}>
                  {sym}
                </option>
              ))}
            </select>
          </label>
          <label className="space-y-1">
            <span className="block text-[11px] font-medium text-slate-400">Expiry</span>
            {availableExpiries.length > 0 ? (
              <select
                value={expiry}
                onChange={(e) => {
                  setExpiry(e.target.value);
                  void loadLiveChain(underlying, e.target.value);
                }}
                className="h-9 w-full rounded-md border border-slate-700 bg-[#0b1120] px-2 font-mono text-xs text-slate-100"
              >
                {availableExpiries.map((ex) => (
                  <option key={ex} value={ex}>
                    {ex}
                  </option>
                ))}
              </select>
            ) : (
              <input
                type="text"
                placeholder="YYYY-MM-DD"
                value={expiry}
                onChange={(e) => setExpiry(e.target.value)}
                className="h-9 w-full rounded-md border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100"
              />
            )}
          </label>
          <label className="space-y-1">
            <span className="block text-[11px] font-medium text-slate-400">Underlying Spot</span>
            <input type="number" value={spot} onChange={(e) => setSpot(Number(e.target.value))} className="h-9 w-full rounded-md border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 tabular-nums" />
          </label>
          <label className="space-y-1">
            <span className="block text-[11px] font-medium text-slate-400">Strike Step</span>
            <input type="number" value={step} onChange={(e) => setStep(Number(e.target.value))} className="h-9 w-full rounded-md border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 tabular-nums" />
          </label>
          <label className="space-y-1">
            <span className="block text-[11px] font-medium text-slate-400">Lot Size</span>
            <input type="number" value={lotSize} onChange={(e) => setLotSize(Number(e.target.value))} className="h-9 w-full rounded-md border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 tabular-nums" />
          </label>
          <label className="space-y-1">
            <span className="block text-[11px] font-medium text-slate-400">Days to Expiry</span>
            <input type="number" step="0.5" min={0.5} value={dteDays} onChange={(e) => setDteDays(Number(e.target.value))} className="h-9 w-full rounded-md border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 tabular-nums" />
          </label>
          <label className="space-y-1">
            <span className="block text-[11px] font-medium text-slate-400">Default IV %</span>
            <input type="number" step="0.5" min={2} value={ivPct} onChange={(e) => setIvPct(Number(e.target.value))} className="h-9 w-full rounded-md border border-slate-700 bg-[#0b1120] px-2.5 font-mono text-xs text-slate-100 tabular-nums" />
          </label>
          <label className="space-y-1">
            <span className="block text-[11px] font-medium text-slate-400">Charges Preset</span>
            <select value={chargesProfile} onChange={(e) => setChargesProfile(e.target.value as 'zerodha' | 'upstox' | 'zero')} className="h-9 w-full rounded-md border border-slate-700 bg-[#0b1120] px-2 text-xs text-slate-100">
              <option value="zerodha">Zerodha (2026)</option>
              <option value="upstox">Upstox (2026)</option>
              <option value="zero">Zero Cost</option>
            </select>
          </label>
        </div>
      </div>

      {error && <div className="rounded-lg border border-red-900/60 bg-red-950/30 px-4 py-3 text-xs text-red-300">{error}</div>}

      {/* KPI Strip (Net after charges + Gross before charges) */}
      {analysis && (
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-6">
          <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
            <p className="text-[11px] uppercase tracking-wider text-slate-500">Max Profit (Net)</p>
            <p className="mt-1 font-mono text-lg font-semibold text-emerald-400 tabular-nums">
              {analysis.max_profit_unlimited ? 'Unlimited' : fmtInr(analysis.max_profit_net ?? analysis.max_profit)}
            </p>
            {!analysis.max_profit_unlimited && analysis.max_profit_gross !== undefined && (
              <p className="mt-0.5 font-mono text-[11px] text-slate-500 tabular-nums">
                Gross: {fmtInr(analysis.max_profit_gross)}
              </p>
            )}
          </div>
          <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
            <p className="text-[11px] uppercase tracking-wider text-slate-500">Max Loss (Net)</p>
            <p className="mt-1 font-mono text-lg font-semibold text-red-400 tabular-nums">
              {analysis.max_loss_unlimited ? 'Unlimited' : fmtInr(analysis.max_loss_net ?? analysis.max_loss)}
            </p>
            {!analysis.max_loss_unlimited && analysis.max_loss_gross !== undefined && (
              <p className="mt-0.5 font-mono text-[11px] text-slate-500 tabular-nums">
                Gross: {fmtInr(analysis.max_loss_gross)}
              </p>
            )}
          </div>
          <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
            <p className="text-[11px] uppercase tracking-wider text-slate-500">{analysis.net_premium_label}</p>
            <p className="mt-1 font-mono text-lg font-semibold text-slate-100 tabular-nums">{fmtInr(Math.abs(analysis.net_premium))}</p>
          </div>
          <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
            <p className="text-[11px] uppercase tracking-wider text-slate-500">Breakevens (Net)</p>
            <p className="mt-1 font-mono text-sm font-semibold text-amber-300 tabular-nums">
              {(analysis.breakevens_net ?? analysis.breakevens).length
                ? (analysis.breakevens_net ?? analysis.breakevens).map((b) => b.toLocaleString('en-IN')).join(' / ')
                : '—'}
            </p>
            {analysis.breakevens_gross && analysis.breakevens_gross.length > 0 && (
              <p className="mt-0.5 font-mono text-[10px] text-slate-500 tabular-nums">
                Gross: {analysis.breakevens_gross.map((b) => b.toLocaleString('en-IN')).join(' / ')}
              </p>
            )}
          </div>
          <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
            <p className="text-[11px] uppercase tracking-wider text-slate-500">
              {isBrokerMargin ? 'SPAN + Exp Margin' : 'Est. Margin (Heuristic)'}
            </p>
            <p className="mt-1 font-mono text-lg font-semibold text-slate-100 tabular-nums">{fmtInr(analysis.estimated_margin_inr)}</p>
            {isBrokerMargin && analysis.span_margin_inr != null && (
              <p className="mt-0.5 font-mono text-[10px] text-emerald-400 tabular-nums">
                SPAN {fmtInr(analysis.span_margin_inr)} · Exp {fmtInr(analysis.exposure_margin_inr ?? 0)}
              </p>
            )}
          </div>
          <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
            <p className="text-[11px] uppercase tracking-wider text-slate-500">2026 Charges</p>
            <p className="mt-1 font-mono text-lg font-semibold text-slate-200 tabular-nums">{fmtInr(analysis.charges.total_charges)}</p>
          </div>
        </div>
      )}

      {/* Payoff Diagram + Net Greeks */}
      {analysis && (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-[1fr_280px]">
          <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
            <div className="mb-2 flex items-center justify-between text-xs text-slate-400">
              <span className="font-semibold text-slate-200">Payoff Curve (Solid: Net Expiry · Dashed: T+0)</span>
              <span className="font-mono">
                DTE: {analysis.dte_days}d · RR (Net): {analysis.risk_reward_net ?? analysis.risk_reward ?? '—'}
                {analysis.risk_reward_gross != null ? ` · Gross: ${analysis.risk_reward_gross}` : ''}
              </span>
            </div>
            {renderPayoffSvg()}
          </div>

          <div className="rounded-xl border border-slate-800 bg-[#111827] p-4 space-y-4">
            <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-400">Portfolio Greeks (Net)</h3>
            <div className="grid grid-cols-2 gap-3 font-mono text-xs tabular-nums">
              <div className="rounded-lg border border-slate-800 bg-[#0b1120] p-3">
                <div className="text-slate-500">Delta</div>
                <div className="mt-1 text-base font-semibold text-slate-100">{analysis.net_greeks.delta.toFixed(4)}</div>
              </div>
              <div className="rounded-lg border border-slate-800 bg-[#0b1120] p-3">
                <div className="text-slate-500">Gamma</div>
                <div className="mt-1 text-base font-semibold text-slate-100">{analysis.net_greeks.gamma.toFixed(6)}</div>
              </div>
              <div className="rounded-lg border border-slate-800 bg-[#0b1120] p-3">
                <div className="text-slate-500">Theta / Day</div>
                <div className={`mt-1 text-base font-semibold ${analysis.net_greeks.theta >= 0 ? 'text-emerald-400' : 'text-red-400'}`}>
                  {analysis.net_greeks.theta.toFixed(4)}
                </div>
              </div>
              <div className="rounded-lg border border-slate-800 bg-[#0b1120] p-3">
                <div className="text-slate-500">Vega / 1% IV</div>
                <div className="mt-1 text-base font-semibold text-slate-100">{analysis.net_greeks.vega.toFixed(4)}</div>
              </div>
            </div>
            <div className="border-t border-slate-800 pt-3 text-xs text-slate-400 space-y-1 font-mono tabular-nums">
              <div className="flex justify-between"><span>Brokerage</span><span>{fmtInr(analysis.charges.brokerage)}</span></div>
              <div className="flex justify-between"><span>STT (0.15% sell)</span><span>{fmtInr(analysis.charges.stt)}</span></div>
              <div className="flex justify-between"><span>Exchange + SEBI</span><span>{fmtInr(analysis.charges.exchange_txn + analysis.charges.sebi_fee)}</span></div>
              <div className="flex justify-between"><span>GST (18%)</span><span>{fmtInr(analysis.charges.gst)}</span></div>
              <div className="flex justify-between"><span>Stamp Duty</span><span>{fmtInr(analysis.charges.stamp_duty)}</span></div>
            </div>
          </div>
        </div>
      )}

      {/* Multi-Leg Editor Table */}
      <div className="rounded-xl border border-slate-800 bg-[#111827] p-4 space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-semibold text-slate-200">Option Legs ({legs.length})</h3>
          <button
            type="button"
            onClick={addLeg}
            className="inline-flex items-center gap-1.5 rounded-md border border-slate-700 bg-slate-800/80 px-3 py-1.5 text-xs font-medium text-slate-200 hover:border-sky-500/50"
          >
            <Plus className="h-3.5 w-3.5" />
            Add Leg
          </button>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-800 text-[11px] uppercase tracking-wider text-slate-500">
              <tr>
                <th className="py-2 pr-2">Side</th>
                <th className="py-2 pr-2">Type</th>
                <th className="py-2 pr-2">Strike</th>
                <th className="py-2 pr-2">Lots</th>
                <th className="py-2 pr-2">Lot Size</th>
                <th className="py-2 pr-2">Premium (₹)</th>
                <th className="py-2 pr-2">IV %</th>
                <th className="py-2 text-right">Action</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/70">
              {legs.map((leg, idx) => (
                <tr key={idx}>
                  <td className="py-2 pr-2">
                    <select
                      value={leg.side}
                      onChange={(e) => updateLeg(idx, { side: e.target.value as 'BUY' | 'SELL' })}
                      className={`h-8 rounded border border-slate-700 bg-[#0b1120] px-2 font-semibold ${
                        leg.side === 'BUY' ? 'text-emerald-400' : 'text-red-400'
                      }`}
                    >
                      <option value="BUY">BUY</option>
                      <option value="SELL">SELL</option>
                    </select>
                  </td>
                  <td className="py-2 pr-2">
                    <select
                      value={leg.option_type}
                      onChange={(e) => updateLeg(idx, { option_type: e.target.value as 'CE' | 'PE' })}
                      className="h-8 rounded border border-slate-700 bg-[#0b1120] px-2 text-slate-100"
                    >
                      <option value="CE">CE</option>
                      <option value="PE">PE</option>
                    </select>
                  </td>
                  <td className="py-2 pr-2">
                    <input type="number" step={step} value={leg.strike} onChange={(e) => updateLeg(idx, { strike: Number(e.target.value) })} className="h-8 w-24 rounded border border-slate-700 bg-[#0b1120] px-2 font-mono text-slate-100 tabular-nums" />
                  </td>
                  <td className="py-2 pr-2">
                    <input type="number" min={1} value={leg.lots} onChange={(e) => updateLeg(idx, { lots: Math.max(1, Number(e.target.value)) })} className="h-8 w-16 rounded border border-slate-700 bg-[#0b1120] px-2 font-mono text-slate-100 tabular-nums" />
                  </td>
                  <td className="py-2 pr-2">
                    <input type="number" min={1} value={leg.lot_size} onChange={(e) => updateLeg(idx, { lot_size: Math.max(1, Number(e.target.value)) })} className="h-8 w-20 rounded border border-slate-700 bg-[#0b1120] px-2 font-mono text-slate-100 tabular-nums" />
                  </td>
                  <td className="py-2 pr-2">
                    <input type="number" step="0.5" min={0.05} value={leg.premium} onChange={(e) => updateLeg(idx, { premium: Number(e.target.value) })} className="h-8 w-24 rounded border border-slate-700 bg-[#0b1120] px-2 font-mono text-slate-100 tabular-nums" />
                  </td>
                  <td className="py-2 pr-2">
                    <input type="number" step="0.5" min={1} value={leg.iv_pct} onChange={(e) => updateLeg(idx, { iv_pct: Number(e.target.value) })} className="h-8 w-20 rounded border border-slate-700 bg-[#0b1120] px-2 font-mono text-slate-100 tabular-nums" />
                  </td>
                  <td className="py-2 text-right">
                    <button type="button" onClick={() => removeLeg(idx)} className="rounded p-1.5 text-slate-500 hover:bg-red-950/40 hover:text-red-400">
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
