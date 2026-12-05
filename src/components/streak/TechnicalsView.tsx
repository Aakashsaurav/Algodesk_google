import { useEffect, useState } from 'react';
import { apiFetch } from '../../utils/authClient';
import { Search, RefreshCw } from 'lucide-react';

interface TechnicalsViewProps {
  initialSymbol?: string;
}

interface TechnicalsResult {
  ok: boolean;
  symbol: string;
  exchange: string;
  timeframe: string;
  provider: string;
  close: number;
  last_cached_close?: number;
  price_label?: string;
  price_source?: string;
  change_pct: number;
  bars_analyzed: number;
  as_of_date: string;
  summary: {
    rating: string;
    score: number;
    buy: number;
    neutral: number;
    sell: number;
  };
  moving_averages: {
    summary: { rating: string; buy: number; neutral: number; sell: number };
    rows: Array<{ name: string; value: number | null; signal: string }>;
  };
  oscillators: {
    summary: { rating: string; buy: number; neutral: number; sell: number };
    rows: Array<{ name: string; value: number | null; value_label?: string; unit?: string; signal: string; note?: string }>;
  };
  volatility?: {
    atr_14: number | null;
    atr_pct_14: number | null;
    excluded_from_votes?: boolean;
  };
  pivots: {
    classic: Record<string, number>;
    camarilla: Record<string, number>;
  };
  pivots_basis?: string;
  sr_zones: Array<{
    type: string;
    classification: string;
    lower: number;
    upper: number;
    representative_price: number;
    strength: number;
    touches: number;
  }>;
}

const TF_OPTIONS = [
  { id: '5minute', label: '5m' },
  { id: '15minute', label: '15m' },
  { id: '60minute', label: '1h' },
  { id: '1day', label: '1D' },
  { id: '1week', label: '1W' },
];

const PIVOT_ROWS: Array<{ label: string; keys: string[] }> = [
  { label: 'R3', keys: ['r3', 'R3'] },
  { label: 'R2', keys: ['r2', 'R2'] },
  { label: 'R1', keys: ['r1', 'R1'] },
  { label: 'P', keys: ['pivot', 'P', 'p'] },
  { label: 'S1', keys: ['s1', 'S1'] },
  { label: 'S2', keys: ['s2', 'S2'] },
  { label: 'S3', keys: ['s3', 'S3'] },
];

function getPivotValue(map: Record<string, number> | undefined, keys: string[]): number | undefined {
  if (!map) return undefined;
  for (const k of keys) {
    if (typeof map[k] === 'number' && Number.isFinite(map[k])) return map[k];
  }
  return undefined;
}

export function TechnicalsView({ initialSymbol }: TechnicalsViewProps = {}) {
  const [symbol, setSymbol] = useState(initialSymbol || '');
  const [exchange, setExchange] = useState('NSE');
  const [timeframe, setTimeframe] = useState('1day');
  const [data, setData] = useState<TechnicalsResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const runAnalysis = async (tf = timeframe, sym = symbol) => {
    const clean = sym.trim().toUpperCase();
    if (!clean) return;
    setLoading(true);
    setError('');
    try {
      const res = await apiFetch('/api/streak/technicals', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbol: clean, exchange, timeframe: tf }),
      });
      const body = await res.json();
      if (!res.ok) throw new Error(body.detail || 'Technicals analysis failed.');
      setData(body);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Technicals analysis failed.');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (initialSymbol) {
      const clean = initialSymbol.trim().toUpperCase();
      setSymbol(clean);
      void runAnalysis(timeframe, clean);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialSymbol]);

  const signalColor = (sig: string) => {
    const u = sig.toUpperCase();
    if (u.includes('BUY')) return 'text-emerald-400';
    if (u.includes('SELL')) return 'text-red-400';
    return 'text-slate-400';
  };

  // Semicircle SVG Gauge: handles both [-100, +100] backend score and [-1, +1] normalized score
  const renderGauge = (score: number, rating: string) => {
    const normalized = Math.abs(score) > 1 ? score / 100 : score;
    const clamped = Math.max(-1, Math.min(1, normalized));
    const angleDeg = clamped * 80;
    return (
      <div className="flex flex-col items-center">
        <svg viewBox="0 0 220 125" className="h-[125px] w-[220px]">
          <path d="M 20 110 A 90 90 0 0 1 65 32" fill="none" stroke="#ef4444" strokeWidth="10" strokeLinecap="round" />
          <path d="M 70 29 A 90 90 0 0 1 150 29" fill="none" stroke="#64748b" strokeWidth="10" />
          <path d="M 155 32 A 90 90 0 0 1 200 110" fill="none" stroke="#10b981" strokeWidth="10" strokeLinecap="round" />
          <g transform={`translate(110, 110) rotate(${angleDeg})`}>
            <line x1="0" y1="0" x2="0" y2="-74" stroke="#f8fafc" strokeWidth="2.5" strokeLinecap="round" />
            <circle cx="0" cy="0" r="5" fill="#38bdf8" />
          </g>
        </svg>
        <p className={`-mt-2 text-base font-bold tracking-tight ${signalColor(rating)}`}>{rating}</p>
      </div>
    );
  };

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-bold tracking-tight text-slate-100">Technicals &amp; Multi-Timeframe Gauges</h1>
        <p className="text-sm text-slate-400">
          Moving averages, oscillators, Classic &amp; Camarilla pivots, and ATR-clustered Major/Minor Support &amp; Resistance zones.
        </p>
      </div>

      {/* Controls */}
      <div className="flex flex-wrap items-end gap-3 rounded-xl border border-slate-800 bg-[#111827] p-4">
        <label className="space-y-1">
          <span className="block text-xs font-medium text-slate-400">Symbol</span>
          <div className="relative">
            <Search className="pointer-events-none absolute left-2.5 top-2.5 h-4 w-4 text-slate-500" />
            <input
              type="text"
              value={symbol}
              onChange={(e) => setSymbol(e.target.value.toUpperCase())}
              onKeyDown={(e) => e.key === 'Enter' && void runAnalysis()}
              placeholder="Enter NSE/BSE symbol"
              className="h-9 w-48 rounded-md border border-slate-700 bg-[#0b1120] pl-8 pr-3 font-mono text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
            />
          </div>
        </label>
        <label className="space-y-1">
          <span className="block text-xs font-medium text-slate-400">Exchange</span>
          <select value={exchange} onChange={(e) => setExchange(e.target.value)} className="h-9 rounded-md border border-slate-700 bg-[#0b1120] px-2.5 text-xs text-slate-100">
            <option value="NSE">NSE</option>
            <option value="BSE">BSE</option>
          </select>
        </label>
        <div className="space-y-1">
          <span className="block text-xs font-medium text-slate-400">Timeframe</span>
          <div className="inline-flex rounded-md border border-slate-700 bg-[#0b1120] p-0.5">
            {TF_OPTIONS.map((t) => (
              <button
                key={t.id}
                type="button"
                onClick={() => {
                  setTimeframe(t.id);
                  if (data) void runAnalysis(t.id, symbol);
                }}
                className={`rounded px-3 py-1.5 font-mono text-xs font-semibold transition-colors ${
                  timeframe === t.id ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                {t.label}
              </button>
            ))}
          </div>
        </div>
        <button
          type="button"
          onClick={() => void runAnalysis()}
          disabled={loading || !symbol.trim()}
          className="inline-flex h-9 items-center gap-2 rounded-lg bg-sky-400 px-4 text-xs font-semibold text-sky-950 hover:bg-sky-300 disabled:opacity-50"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
          {loading ? 'Analyzing...' : 'Analyze Technicals'}
        </button>
      </div>

      {error && <div className="rounded-lg border border-red-900/60 bg-red-950/30 px-4 py-3 text-xs text-red-300">{error}</div>}

      {!data && !loading && (
        <div className="rounded-xl border border-slate-800 bg-[#111827] p-8 text-center text-sm text-slate-400">
          Enter any NSE/BSE symbol above and click <strong className="text-slate-200">Analyze Technicals</strong> to compute indicator gauges, pivots, and S&amp;R zones from historical OHLCV bars.
        </div>
      )}

      {data && (
        <>
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
            <div className="rounded-xl border border-slate-800 bg-[#111827] p-5 flex flex-col items-center justify-center">
              <p className="text-xs font-semibold uppercase tracking-wider text-slate-400">Overall Technical Summary</p>
              {renderGauge(data.summary.score, data.summary.rating)}
              <p className="mt-2 font-mono text-xs text-slate-400 tabular-nums">
                Buy {data.summary.buy} · Neutral {data.summary.neutral} · Sell {data.summary.sell}
              </p>
            </div>

            <div className="rounded-xl border border-slate-800 bg-[#111827] p-5 space-y-3">
              <div className="flex items-baseline justify-between gap-3">
                <div>
                  <h2 className="text-lg font-bold text-slate-100">{data.symbol}</h2>
                  <p className="font-mono text-xs text-slate-500">
                    {data.exchange} · {data.timeframe} · {data.bars_analyzed} bars · {data.provider.toUpperCase()}
                  </p>
                </div>
                <div className="text-right font-mono tabular-nums">
                  <div className="text-[10px] uppercase tracking-wider text-slate-500">
                    {data.price_label || 'Last Cached Close'} ({data.as_of_date})
                  </div>
                  <div className="text-lg font-bold text-slate-100">
                    ₹{(data.last_cached_close ?? data.close).toLocaleString('en-IN')}
                  </div>
                  <div className={`text-xs font-semibold ${data.change_pct >= 0 ? 'text-emerald-400' : 'text-red-400'}`}>
                    {data.change_pct >= 0 ? '+' : ''}{data.change_pct}%
                  </div>
                </div>
              </div>
              <div className="border-t border-slate-800 pt-3 grid grid-cols-2 gap-3 text-xs">
                <div>
                  <div className="text-slate-500">Moving Averages</div>
                  <div className={`font-semibold ${signalColor(data.moving_averages.summary.rating)}`}>{data.moving_averages.summary.rating}</div>
                  <div className="font-mono text-[11px] text-slate-500">B {data.moving_averages.summary.buy} · N {data.moving_averages.summary.neutral} · S {data.moving_averages.summary.sell}</div>
                </div>
                <div>
                  <div className="text-slate-500">Oscillators</div>
                  <div className={`font-semibold ${signalColor(data.oscillators.summary.rating)}`}>{data.oscillators.summary.rating}</div>
                  <div className="font-mono text-[11px] text-slate-500">B {data.oscillators.summary.buy} · N {data.oscillators.summary.neutral} · S {data.oscillators.summary.sell}</div>
                </div>
              </div>
              {data.volatility && (data.volatility.atr_14 !== null || data.volatility.atr_pct_14 !== null) && (
                <div className="border-t border-slate-800 pt-2.5 flex items-center justify-between font-mono text-[11px] text-slate-400 tabular-nums">
                  <span>
                    Volatility (not in votes):{' '}
                    <strong className="text-slate-200">
                      ATR(14) {data.volatility.atr_14 != null ? `₹${data.volatility.atr_14}` : '—'}
                    </strong>
                  </span>
                  <strong className="text-sky-300">
                    {data.volatility.atr_pct_14 != null ? `${data.volatility.atr_pct_14.toFixed(2)}%` : '—'}
                  </strong>
                </div>
              )}
            </div>

            <div className="rounded-xl border border-slate-800 bg-[#111827] p-5 space-y-2">
              <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-400">Classic vs Camarilla Pivots</h3>
                <span className="font-mono text-[10px] text-slate-500">{data.pivots_basis || 'Previous Bar Pivots'}</span>
              </div>
              <div className="grid grid-cols-3 gap-y-1 font-mono text-xs tabular-nums">
                <span className="text-slate-500">Level</span>
                <span className="text-right text-slate-500">Classic</span>
                <span className="text-right text-slate-500">Camarilla</span>
                {PIVOT_ROWS.map((row) => {
                  const classicVal = getPivotValue(data.pivots.classic, row.keys);
                  const camVal = getPivotValue(data.pivots.camarilla, row.keys);
                  return (
                    <div key={row.label} className="contents">
                      <span className={row.label.startsWith('R') ? 'text-red-400' : row.label.startsWith('S') ? 'text-emerald-400' : 'text-sky-400'}>
                        {row.label}
                      </span>
                      <span className="text-right text-slate-200">{classicVal != null ? classicVal.toLocaleString('en-IN') : '—'}</span>
                      <span className="text-right text-slate-200">{camVal != null ? camVal.toLocaleString('en-IN') : '—'}</span>
                    </div>
                  );
                })}
              </div>
            </div>
          </div>

          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
              <h3 className="mb-3 text-sm font-semibold text-slate-200">Moving Averages</h3>
              <table className="w-full text-xs">
                <thead className="border-b border-slate-800 text-[11px] uppercase text-slate-500">
                  <tr><th className="py-1.5 text-left">Indicator</th><th className="py-1.5 text-right">Value</th><th className="py-1.5 text-right">Signal</th></tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60 font-mono tabular-nums">
                  {data.moving_averages.rows.map((r) => (
                    <tr key={r.name}>
                      <td className="py-2 font-sans text-slate-200">{r.name}</td>
                      <td className="py-2 text-right text-slate-300">{r.value != null ? r.value.toLocaleString('en-IN') : '—'}</td>
                      <td className={`py-2 text-right font-sans font-semibold ${signalColor(r.signal)}`}>{r.signal}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
              <h3 className="mb-3 text-sm font-semibold text-slate-200">Oscillators &amp; Trend</h3>
              <table className="w-full text-xs">
                <thead className="border-b border-slate-800 text-[11px] uppercase text-slate-500">
                  <tr><th className="py-1.5 text-left">Indicator</th><th className="py-1.5 text-right">Value</th><th className="py-1.5 text-right">Signal</th></tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60 font-mono tabular-nums">
                  {data.oscillators.rows.map((r) => (
                    <tr key={r.name}>
                      <td className="py-2 font-sans text-slate-200">
                        <div>{r.name}</div>
                        {r.note && <div className="font-mono text-[10px] text-slate-500">{r.note}</div>}
                      </td>
                      <td className="py-2 text-right text-slate-300">
                        {r.value_label ?? (r.value != null ? (r.unit === 'pct' ? `${r.value.toFixed(2)}%` : r.value.toLocaleString('en-IN')) : '—')}
                      </td>
                      <td className={`py-2 text-right font-sans font-semibold ${signalColor(r.signal)}`}>{r.signal}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          {data.sr_zones.length > 0 && (
            <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
              <h3 className="mb-3 text-sm font-semibold text-slate-200">Detected Support &amp; Resistance Zones</h3>
              <div className="overflow-x-auto">
                <table className="w-full text-xs">
                  <thead className="border-b border-slate-800 text-[11px] uppercase text-slate-500">
                    <tr>
                      <th className="py-1.5 text-left">Type</th>
                      <th className="py-1.5 text-left">Tier</th>
                      <th className="py-1.5 text-right">Zone Band</th>
                      <th className="py-1.5 text-right">Median</th>
                      <th className="py-1.5 text-right">Strength</th>
                      <th className="py-1.5 text-right">Touches</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/60 font-mono tabular-nums">
                    {data.sr_zones.map((z, i) => (
                      <tr key={i}>
                        <td className={`py-2 font-sans font-semibold ${z.type.toUpperCase() === 'SUPPORT' ? 'text-emerald-400' : 'text-red-400'}`}>{z.type}</td>
                        <td className="py-2 font-sans text-slate-300">{z.classification}</td>
                        <td className="py-2 text-right text-slate-300">₹{z.lower} – ₹{z.upper}</td>
                        <td className="py-2 text-right text-slate-100">₹{z.representative_price}</td>
                        <td className="py-2 text-right text-sky-300">{z.strength}/100</td>
                        <td className="py-2 text-right text-slate-400">{z.touches}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
}
