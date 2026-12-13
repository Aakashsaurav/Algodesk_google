import { useEffect, useMemo, useState } from 'react';
import { ArrowDown, ArrowUp, ArrowUpDown, BarChart2, Download, Filter, Radio, Search } from 'lucide-react';
import type { QuickOrderTarget } from './QuickOrderModal';
import type { DataAdjustmentSummary, ScannerColumnSpec, ScannerResultRow } from './types';

interface ScannerResultsTableProps {
  rows: ScannerResultRow[];
  columns?: ScannerColumnSpec[];
  loading?: boolean;
  error?: string;
  scannedAt?: string;
  evaluatedBarTs?: string;
  timeframeLabel?: string;
  asOfDate?: string;
  asOfTime?: string;
  dataAdjustment?: DataAdjustmentSummary | null;
  isLive?: boolean;
  liveTickCount?: number;
  liveStatusText?: string;
  totalScanned?: number;
  emptyTitle?: string;
  emptySubtitle?: string;
  onQuickOrder: (target: QuickOrderTarget) => void;
  onOpenChart: (symbol: string) => void;
  footerActions?: React.ReactNode;
}

function formatVolume(vol?: number): string {
  if (vol === undefined || vol === null || !Number.isFinite(vol)) return '—';
  if (vol >= 10_000_000) return `${(vol / 10_000_000).toFixed(2)}Cr`;
  if (vol >= 100_000) return `${(vol / 100_000).toFixed(2)}L`;
  if (vol >= 1_000) return `${(vol / 1_000).toFixed(1)}K`;
  return Math.round(vol).toLocaleString('en-IN');
}

export function formatIstTimestamp(raw?: string | null, includeSeconds = true): string {
  const s = String(raw || '').trim();
  if (!s) return '';
  // Date-only string (YYYY-MM-DD)
  if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return s;
  // Already IST offset (+05:30)
  if (s.includes('+05:30') && s.length >= 16) {
    const timePart = includeSeconds && s.length >= 19 ? s.slice(11, 19) : s.slice(11, 16);
    return `${s.slice(0, 10)} ${timePart} IST`;
  }
  // Parse ISO / UTC string and explicitly format in Asia/Kolkata (IST)
  const parsed = new Date(s);
  if (!Number.isNaN(parsed.getTime())) {
    const parts = new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Asia/Kolkata',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    }).formatToParts(parsed);
    const get = (t: string) => parts.find((p) => p.type === t)?.value || '00';
    const timeStr = includeSeconds
      ? `${get('hour')}:${get('minute')}:${get('second')}`
      : `${get('hour')}:${get('minute')}`;
    return `${get('year')}-${get('month')}-${get('day')} ${timeStr} IST`;
  }
  if (s.length >= 16 && (s[10] === 'T' || s[10] === ' ')) {
    const timePart = includeSeconds && s.length >= 19 ? s.slice(11, 19) : s.slice(11, 16);
    return `${s.slice(0, 10)} ${timePart} IST`;
  }
  return s;
}

function formatBarTimestamp(row: ScannerResultRow): string {
  const raw = String(row.last_ts || row.last_ts_ist || row.last_date || '').trim();
  if (!raw) return '';
  return formatIstTimestamp(raw, false);
}

function formatCellDisplay(value: unknown, col: ScannerColumnSpec): { text: string; toneClass: string } {
  if (value === null || value === undefined || value === '') {
    return { text: '—', toneClass: 'text-slate-500' };
  }
  if (typeof value === 'boolean') {
    return { text: value ? 'Yes' : 'No', toneClass: value ? 'text-emerald-400' : 'text-slate-400' };
  }
  const fmt = (col.fmt || col.format || 'number').toLowerCase();
  if (fmt === 'badge') {
    const raw = String(value).toUpperCase();
    const toneClass =
      raw === 'BULL' || raw === 'UP' || raw === 'STRONG' || raw === 'MAJOR'
        ? 'font-semibold text-emerald-400'
        : raw === 'BEAR' || raw === 'DOWN'
          ? 'font-semibold text-red-400'
          : 'text-slate-400';
    return { text: raw, toneClass };
  }
  if (fmt === 'text') {
    return { text: String(value), toneClass: 'text-slate-300' };
  }
  const num = typeof value === 'number' ? value : Number(value);
  if (Number.isFinite(num)) {
    const dec = col.decimals ?? col.digits ?? 2;
    if (fmt === 'signed_pct') {
      const sign = num >= 0 ? '+' : '';
      return {
        text: `${sign}${num.toFixed(dec)}%`,
        toneClass: num >= 0 ? 'font-semibold text-emerald-400' : 'font-semibold text-red-400',
      };
    }
    if (fmt === 'pct' || fmt === 'percent') {
      return {
        text: `${num.toFixed(dec)}%`,
        toneClass: 'text-slate-300',
      };
    }
    if (fmt === 'ratio') {
      return {
        text: `${num.toFixed(dec)}x`,
        toneClass: num >= 1.5 ? 'font-semibold text-sky-300' : 'text-slate-300',
      };
    }
    if (fmt === 'volume') {
      return { text: formatVolume(num), toneClass: 'text-slate-300' };
    }
    if (fmt === 'int') {
      return { text: Math.round(num).toLocaleString('en-IN'), toneClass: 'text-slate-300' };
    }
    return {
      text: num.toLocaleString('en-IN', {
        minimumFractionDigits: dec,
        maximumFractionDigits: dec,
      }),
      toneClass: 'text-slate-200',
    };
  }
  return { text: String(value), toneClass: 'text-slate-300' };
}

export function ScannerResultsTable({
  rows,
  columns = [],
  loading = false,
  error = '',
  scannedAt,
  evaluatedBarTs,
  timeframeLabel,
  asOfDate,
  asOfTime,
  dataAdjustment,
  isLive = false,
  liveTickCount = 0,
  liveStatusText,
  totalScanned,
  emptyTitle = 'No Results Found',
  emptySubtitle = 'Run on a different basket (Scan on) or adjust your conditions to see matching symbols.',
  onQuickOrder,
  onOpenChart,
  footerActions,
}: ScannerResultsTableProps) {
  const [search, setSearch] = useState('');
  const [matchedOnly, setMatchedOnly] = useState(isLive);
  const [sortKey, setSortKey] = useState<string | null>(null);
  const [sortDir, setSortDir] = useState<'asc' | 'desc' | null>(null);

  // Default to latest-bar matched-only whenever Live WS starts so stale/unmatched rows never clutter live view
  useEffect(() => {
    setMatchedOnly(isLive);
  }, [isLive]);

  const effectiveBarTs = useMemo(() => {
    if (evaluatedBarTs) return evaluatedBarTs;
    let latest = '';
    for (const r of rows) {
      const ts = String(r.last_ts || r.last_ts_ist || '').trim();
      if (ts && ts > latest) latest = ts;
    }
    return latest;
  }, [evaluatedBarTs, rows]);

  const toggleSort = (key: string, defaultDir: 'asc' | 'desc' = 'desc') => {
    if (sortKey !== key) {
      setSortKey(key);
      setSortDir(defaultDir);
    } else if (sortDir === defaultDir) {
      setSortDir(defaultDir === 'desc' ? 'asc' : 'desc');
    } else {
      setSortKey(null);
      setSortDir(null);
    }
  };

  // Filter out standard columns so we don't duplicate Symbol/LTP/Change/Volume
  const extraCols = useMemo(() => {
    const skip = new Set(['symbol', 'exchange', 'close', 'ltp', 'change_pct', 'volume', 'matched']);
    return columns.filter((c) => !skip.has(c.key.toLowerCase()));
  }, [columns]);

  const colSignature = useMemo(() => extraCols.map((c) => c.key).join('|'), [extraCols]);
  useEffect(() => {
    setSortKey(null);
    setSortDir(null);
  }, [colSignature]);

  const filteredRows = useMemo(() => {
    const q = search.trim().toUpperCase();
    const base = rows.filter((r) => {
      if (matchedOnly && r.matched === false) return false;
      if (isLive && matchedOnly && r.is_latest_bar === false) return false;
      if (q && !r.symbol.toUpperCase().includes(q)) return false;
      return true;
    });
    if (!sortKey || !sortDir) return base;

    const getVal = (r: ScannerResultRow, key: string): unknown => {
      if (key === 'symbol') return r.symbol || '';
      if (key === 'ltp') return Number(r.ltp ?? r.close ?? NaN);
      if (key === 'change_pct') return Number(r.change_pct ?? NaN);
      if (key === 'volume') return Number(r.volume ?? NaN);
      return r[key];
    };

    const dirMul = sortDir === 'asc' ? 1 : -1;
    return [...base].sort((a, b) => {
      const va = getVal(a, sortKey);
      const vb = getVal(b, sortKey);
      const aEmpty = va === null || va === undefined || va === '' || (typeof va === 'number' && Number.isNaN(va));
      const bEmpty = vb === null || vb === undefined || vb === '' || (typeof vb === 'number' && Number.isNaN(vb));
      if (aEmpty && bEmpty) return 0;
      if (aEmpty) return 1; // nulls always last
      if (bEmpty) return -1;

      const na = typeof va === 'number' ? va : Number(va);
      const nb = typeof vb === 'number' ? vb : Number(vb);
      if (sortKey !== 'symbol' && Number.isFinite(na) && Number.isFinite(nb)) {
        if (na === nb) return a.symbol.localeCompare(b.symbol);
        return (na - nb) * dirMul;
      }
      return String(va).localeCompare(String(vb), undefined, { numeric: true, sensitivity: 'base' }) * dirMul;
    });
  }, [rows, search, matchedOnly, isLive, sortKey, sortDir]);

  const matchedCount = useMemo(
    () => rows.filter((r) => r.matched !== false && (!isLive || r.is_latest_bar !== false)).length,
    [rows, isLive]
  );

  const renderSortIcon = (key: string) => {
    if (sortKey !== key || !sortDir) {
      return <ArrowUpDown className="h-3 w-3 opacity-40 group-hover:opacity-90" />;
    }
    return sortDir === 'asc' ? (
      <ArrowUp className="h-3 w-3 text-sky-400" />
    ) : (
      <ArrowDown className="h-3 w-3 text-sky-400" />
    );
  };

  const handleExportCsv = () => {
    if (!filteredRows.length) return;
    const headers = ['Symbol', 'Exchange', 'Bar Time', 'LTP', 'Change %', 'Volume', ...extraCols.map((c) => c.label)];
    const csvLines = [headers.join(',')];
    for (const r of filteredRows) {
      const ltp = Number(r.ltp ?? r.close ?? 0);
      const vals = [
        r.symbol,
        r.exchange || 'NSE',
        `"${formatBarTimestamp(r)}"`,
        ltp.toFixed(2),
        Number(r.change_pct || 0).toFixed(2),
        String(r.volume ?? ''),
        ...extraCols.map((c) => `"${String(r[c.key] ?? '').replace(/"/g, '""')}"`),
      ];
      csvLines.push(vals.join(','));
    }
    const blob = new Blob([csvLines.join('\n')], { type: 'text/csv;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `scanner_results_${asOfDate || 'latest'}.csv`;
    link.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="flex h-full flex-col overflow-hidden rounded-xl border border-slate-800 bg-[#111827]">
      {/* Header matching Streak Scanner Results card */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800 px-4 py-3">
        <div className="flex flex-wrap items-center gap-2.5">
          <h3 className="text-sm font-semibold text-slate-100">
            Scanner Results <span className="font-mono text-sky-400">({filteredRows.length})</span>
          </h3>
          {isLive && (
            <span className="inline-flex items-center gap-1.5 rounded bg-emerald-950/60 px-2 py-0.5 font-mono text-[11px] font-semibold text-emerald-300">
              <Radio className="h-3 w-3 text-emerald-400" />
              LIVE WS · {liveTickCount} ticks
            </span>
          )}
          {!isLive && (asOfDate || asOfTime) && (
            <span className="font-mono text-[11px] font-medium text-amber-300">
              As of {asOfDate || 'Today'}
              {asOfTime ? ` ${asOfTime} IST` : ''}
            </span>
          )}
          {scannedAt && (
            <span className="font-mono text-[11px] text-slate-400">
              {totalScanned ? `${matchedCount}/${totalScanned} matched · ` : ''}
              Updated {formatIstTimestamp(scannedAt, true)}
            </span>
          )}
        </div>

        <div className="flex items-center gap-2">
          {(rows.some((r) => r.matched === false) || isLive) && (
            <button
              type="button"
              onClick={() => setMatchedOnly((v) => !v)}
              title={matchedOnly ? 'Showing matched stocks on latest completed bar' : 'Showing all evaluated stocks'}
              className={`inline-flex min-h-[32px] items-center gap-1 rounded-lg border px-2.5 text-xs font-medium transition-colors ${
                matchedOnly
                  ? 'border-sky-500 bg-sky-500/15 text-sky-300'
                  : 'border-slate-700 bg-[#0b1120] text-slate-400 hover:text-slate-200'
              }`}
            >
              <Filter className="h-3.5 w-3.5" />
              <span>{matchedOnly ? 'Matched Only' : 'All Scanned'}</span>
            </button>
          )}

          <button
            type="button"
            onClick={handleExportCsv}
            disabled={filteredRows.length === 0}
            title="Download CSV"
            aria-label="Download CSV"
            className="flex h-8 w-8 items-center justify-center rounded-lg border border-slate-700 bg-[#0b1120] text-sky-400 hover:border-sky-400 disabled:opacity-40"
          >
            <Download className="h-4 w-4" />
          </button>

          <div className="relative">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-500" />
            <input
              type="text"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search"
              aria-label="Search scanner results"
              className="min-h-[32px] w-40 rounded-lg border border-slate-700 bg-[#0b1120] pl-8 pr-2.5 text-xs text-slate-100 placeholder-slate-500 focus:border-sky-400 focus:outline-none sm:w-48"
            />
          </div>
        </div>
      </div>

      {(effectiveBarTs || (liveStatusText && isLive) || dataAdjustment) && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800/80 bg-[#0b1120]/80 px-4 py-2 font-mono text-[11px]">
          <div className="flex flex-wrap items-center gap-3">
            {effectiveBarTs ? (
              <span className="font-semibold text-sky-300">
                Showing Completed Bar: {formatIstTimestamp(effectiveBarTs, false)}
                {timeframeLabel ? ` (${timeframeLabel})` : ''}
              </span>
            ) : liveStatusText && isLive ? (
              <span className="text-slate-400">Waiting for completed bar warmup...</span>
            ) : null}
            {dataAdjustment && (
              <span
                className={
                  dataAdjustment.status === 'ADJUSTED_VERIFIED' ||
                  dataAdjustment.status === 'ADJUSTED_NO_ACTIONS_IN_RANGE'
                    ? 'text-emerald-300'
                    : dataAdjustment.status === 'ADJUSTED_UNVERIFIED_DISCONTINUITY'
                      ? 'text-red-300'
                      : 'text-amber-300'
                }
              >
                Data: {dataAdjustment.status_label || dataAdjustment.mode_label || dataAdjustment.mode}
                {dataAdjustment.as_of_date ? ` · As of ${dataAdjustment.as_of_date}` : ''}
                {dataAdjustment.corporate_actions_as_of
                  ? ` · CA sync ${dataAdjustment.corporate_actions_as_of}`
                  : ''}
              </span>
            )}
          </div>
          {liveStatusText && isLive && (
            <span className="text-slate-400">{liveStatusText}</span>
          )}
        </div>
      )}

      {error && (
        <div className="border-b border-red-900/60 bg-red-950/40 px-4 py-2.5 text-xs text-red-200">
          {error}
        </div>
      )}

      {/* Table Body with overflow-anchor:none so live ticks don't jump scroll */}
      <div className="min-h-[360px] flex-1 overflow-auto [overflow-anchor:none]">
        {loading && filteredRows.length === 0 ? (
          <div className="flex h-72 flex-col items-center justify-center gap-2 text-xs text-slate-400">
            <div className="h-6 w-6 animate-spin rounded-full border-2 border-slate-700 border-t-sky-400" />
            <span>Evaluating scanner conditions across instruments...</span>
          </div>
        ) : filteredRows.length === 0 ? (
          <div className="flex h-80 flex-col items-center justify-center px-6 text-center">
            <div className="mb-3 flex h-14 w-14 items-center justify-center rounded-xl border border-slate-800 bg-[#0b1120] text-slate-500">
              <Search className="h-6 w-6" />
            </div>
            <p className="text-sm font-semibold text-slate-200">{emptyTitle}</p>
            <p className="mt-1 max-w-sm text-xs text-slate-400">{emptySubtitle}</p>
          </div>
        ) : (
          <table className="w-full border-collapse text-left">
            <thead className="sticky top-0 z-10 border-b border-slate-800 bg-[#0b1120] text-[11px] font-semibold uppercase tracking-wide text-slate-400">
              <tr>
                <th className="px-4 py-2.5">
                  <button
                    type="button"
                    onClick={() => toggleSort('symbol', 'asc')}
                    className={`group inline-flex items-center gap-1 uppercase tracking-wide transition-colors hover:text-slate-100 ${
                      sortKey === 'symbol' ? 'text-sky-300' : ''
                    }`}
                  >
                    <span>Symbol</span>
                    {renderSortIcon('symbol')}
                  </button>
                </th>
                <th className="px-3 py-2.5 text-right">
                  <button
                    type="button"
                    onClick={() => toggleSort('ltp', 'desc')}
                    className={`group inline-flex items-center justify-end gap-1 uppercase tracking-wide transition-colors hover:text-slate-100 ${
                      sortKey === 'ltp' ? 'text-sky-300' : ''
                    }`}
                  >
                    <span>LTP</span>
                    {renderSortIcon('ltp')}
                  </button>
                </th>
                <th className="px-3 py-2.5 text-right">
                  <button
                    type="button"
                    onClick={() => toggleSort('change_pct', 'desc')}
                    className={`group inline-flex items-center justify-end gap-1 uppercase tracking-wide transition-colors hover:text-slate-100 ${
                      sortKey === 'change_pct' ? 'text-sky-300' : ''
                    }`}
                  >
                    <span>Change %</span>
                    {renderSortIcon('change_pct')}
                  </button>
                </th>
                <th className="px-3 py-2.5 text-right">
                  <button
                    type="button"
                    onClick={() => toggleSort('volume', 'desc')}
                    className={`group inline-flex items-center justify-end gap-1 uppercase tracking-wide transition-colors hover:text-slate-100 ${
                      sortKey === 'volume' ? 'text-sky-300' : ''
                    }`}
                  >
                    <span>Volume</span>
                    {renderSortIcon('volume')}
                  </button>
                </th>
                {extraCols.map((col) => {
                  const isLeft = col.align === 'left';
                  return (
                    <th key={col.key} className={`whitespace-nowrap px-3 py-2.5 ${isLeft ? 'text-left' : 'text-right'}`}>
                      <button
                        type="button"
                        onClick={() => toggleSort(col.key, isLeft ? 'asc' : 'desc')}
                        className={`group inline-flex items-center gap-1 uppercase tracking-wide transition-colors hover:text-slate-100 ${
                          isLeft ? 'justify-start' : 'justify-end'
                        } ${sortKey === col.key ? 'text-sky-300' : ''}`}
                      >
                        <span>{col.label}</span>
                        {renderSortIcon(col.key)}
                      </button>
                    </th>
                  );
                })}
                <th className="px-4 py-2.5 text-right">Buy / Sell</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/70 text-xs">
              {filteredRows.map((row) => {
                const ltp = Number(row.ltp ?? row.close ?? 0);
                const chg = Number(row.change_pct ?? 0);
                const isUp = chg >= 0;
                const barTs = formatBarTimestamp(row);
                const tickBg =
                  row.tick_direction === 'up'
                    ? 'bg-emerald-950/20'
                    : row.tick_direction === 'down'
                      ? 'bg-red-950/20'
                      : '';
                return (
                  <tr
                    key={`${row.exchange || 'NSE'}:${row.symbol}`}
                    className={`transition-colors hover:bg-slate-800/50 ${tickBg}`}
                  >
                    <td className="px-4 py-2.5">
                      <div className="flex items-center gap-2">
                        <span className="font-mono text-xs font-semibold text-slate-100">
                          {row.symbol}
                        </span>
                        <span className="text-[10px] font-medium text-slate-500">
                          {row.exchange || 'NSE'}
                        </span>
                      </div>
                      <div className="mt-0.5 flex flex-wrap items-center gap-1.5 font-mono text-[10px] text-slate-400">
                        {barTs && <span className="text-slate-500">{barTs}</span>}
                        {row.signal && row.signal !== 'NEUTRAL' && (
                          <span className="text-sky-400/90">{row.signal}</span>
                        )}
                      </div>
                    </td>
                    <td className="px-3 py-2.5 text-right font-mono font-semibold text-slate-100 tabular-nums">
                      {ltp > 0 ? ltp.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : '—'}
                    </td>
                    <td
                      className={`px-3 py-2.5 text-right font-mono font-semibold tabular-nums ${
                        isUp ? 'text-emerald-400' : 'text-red-400'
                      }`}
                    >
                      {isUp ? '+' : ''}
                      {chg.toFixed(2)}%
                    </td>
                    <td className="px-3 py-2.5 text-right font-mono text-slate-300 tabular-nums">
                      {formatVolume(row.volume)}
                    </td>
                    {extraCols.map((col) => {
                      const cell = formatCellDisplay(row[col.key], col);
                      const isLeft = col.align === 'left';
                      return (
                        <td
                          key={col.key}
                          className={`whitespace-nowrap px-3 py-2.5 font-mono tabular-nums ${
                            isLeft ? 'text-left' : 'text-right'
                          } ${cell.toneClass}`}
                        >
                          {cell.text}
                        </td>
                      );
                    })}
                    <td className="px-4 py-2.5 text-right">
                      <div className="inline-flex items-center gap-1.5">
                        <button
                          type="button"
                          onClick={() =>
                            onQuickOrder({
                              symbol: row.symbol,
                              exchange: row.exchange || 'NSE',
                              side: 'BUY',
                              ltp,
                            })
                          }
                          title={`Buy ${row.symbol}`}
                          className="flex h-7 w-7 items-center justify-center rounded border border-sky-700/80 bg-sky-950/40 font-mono text-[11px] font-bold text-sky-300 hover:bg-sky-500 hover:text-slate-950"
                        >
                          B
                        </button>
                        <button
                          type="button"
                          onClick={() =>
                            onQuickOrder({
                              symbol: row.symbol,
                              exchange: row.exchange || 'NSE',
                              side: 'SELL',
                              ltp,
                            })
                          }
                          title={`Sell ${row.symbol}`}
                          className="flex h-7 w-7 items-center justify-center rounded border border-red-800/80 bg-red-950/40 font-mono text-[11px] font-bold text-red-300 hover:bg-red-500 hover:text-white"
                        >
                          S
                        </button>
                        <button
                          type="button"
                          onClick={() => onOpenChart(row.symbol)}
                          title={`Open ${row.symbol} Technicals`}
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

      {/* Optional Streak Bottom Action Bar (Copy / Set Alerts etc.) */}
      {footerActions && (
        <div className="flex flex-wrap items-center justify-end gap-2.5 border-t border-slate-800 bg-[#0b1120]/70 px-4 py-3">
          {footerActions}
        </div>
      )}
    </div>
  );
}
