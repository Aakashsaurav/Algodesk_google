import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AlertCircle, Check, Database, Download, Search } from 'lucide-react';
import { apiFetch } from '../utils/authClient';
import type {
  BrokerSnapshot,
  CatalogDataset,
  DataRecordsPayload,
  DownloadResultPayload,
  FnoContractsPayload,
  InstrumentItem,
  InstrumentStats,
  MasterSyncBrokerInfo,
} from '../types/brokerHub';

interface DataHubSectionProps {
  brokers: BrokerSnapshot[];
  masterSyncBrokers?: MasterSyncBrokerInfo[];
  dataSelection: string;
  canQueryProtectedApi: boolean;
  onActiveSymbolChange?: (symbol: string) => void;
}

export function DataHubSection({
  brokers,
  masterSyncBrokers,
  dataSelection,
  canQueryProtectedApi,
  onActiveSymbolChange,
}: DataHubSectionProps) {
  const todayIso = useMemo(() => new Date().toISOString().slice(0, 10), []);
  const thirtyDaysAgoIso = useMemo(
    () => new Date(Date.now() - 30 * 86400_000).toISOString().slice(0, 10),
    []
  );

  // Derive instrument-master sync brokers dynamically from BrokerRegistry metadata
  const syncableBrokers = useMemo<MasterSyncBrokerInfo[]>(() => {
    if (masterSyncBrokers && masterSyncBrokers.length > 0) {
      return masterSyncBrokers;
    }
    const fromOverview = brokers
      .filter((b) => b.capabilities.supports_trading && b.stage !== 'planned')
      .map((b) => ({
        broker_id: b.broker_id,
        display_name: b.display_name,
        stage: b.stage,
      }));
    return fromOverview;
  }, [brokers, masterSyncBrokers]);

  const dataProviders = useMemo(
    () => brokers.filter((b) => b.capabilities.supports_market_data && b.stage !== 'planned'),
    [brokers]
  );

  const [instrQuery, setInstrQuery] = useState('');
  const [instrTypeFilter, setInstrTypeFilter] = useState('ALL');
  const [instrResults, setInstrResults] = useState<InstrumentItem[]>([]);
  const [instrStats, setInstrStats] = useState<InstrumentStats | null>(null);
  const [syncingMaster, setSyncingMaster] = useState<string | null>(null);
  const [instrFeedback, setInstrFeedback] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);

  // F&O Contract Finder state
  const [fnoOpen, setFnoOpen] = useState(false);
  const [fnoExchange, setFnoExchange] = useState('NFO');
  const [fnoUnderlying, setFnoUnderlying] = useState('');
  const [fnoContractType, setFnoContractType] = useState('FUT');
  const [fnoExpiry, setFnoExpiry] = useState('');
  const [fnoStrike, setFnoStrike] = useState('');
  const [fnoData, setFnoData] = useState<FnoContractsPayload | null>(null);
  const [loadingFno, setLoadingFno] = useState(false);

  const [histSymbol, setHistSymbol] = useState('RELIANCE');
  const [histExchange, setHistExchange] = useState('NSE');
  const [histContractType, setHistContractType] = useState('');
  const [histInstrumentKey, setHistInstrumentKey] = useState('');
  const [histTfNum, setHistTfNum] = useState('1');
  const [histTfUnit, setHistTfUnit] = useState<'minute' | 'day'>('day');
  const histTimeframe = `${Math.max(1, Number.parseInt(histTfNum, 10) || 1)}${histTfUnit}`;

  const setHistTimeframe = useCallback((rawTf: string) => {
    const m = String(rawTf || '1day')
      .trim()
      .toLowerCase()
      .match(/^(\d+)\s*(minute|min|m|day|d|week|w|month|mo)/);
    if (!m) {
      setHistTfNum('1');
      setHistTfUnit('day');
      return;
    }
    const n = Math.max(1, Number.parseInt(m[1], 10) || 1);
    const u = m[2];
    if (u.startsWith('m') && u !== 'mo' && u !== 'month') {
      setHistTfNum(String(n));
      setHistTfUnit('minute');
    } else if (u.startsWith('w')) {
      setHistTfNum(String(n * 7));
      setHistTfUnit('day');
    } else if (u === 'mo' || u === 'month') {
      setHistTfNum(String(n * 30));
      setHistTfUnit('day');
    } else {
      setHistTfNum(String(n));
      setHistTfUnit('day');
    }
  }, []);

  const [histFrom, setHistFrom] = useState(thirtyDaysAgoIso);
  const [histTo, setHistTo] = useState(todayIso);
  const [histProvider, setHistProvider] = useState('auto');
  const [downloadingHist, setDownloadingHist] = useState(false);
  const [exportingHistCsv, setExportingHistCsv] = useState(false);
  const [downloadAudit, setDownloadAudit] = useState<DownloadResultPayload | null>(null);
  const [dataFeedback, setDataFeedback] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);

  const [viewMode, setViewMode] = useState<'snapshot' | 'full'>('snapshot');
  const [dataRecords, setDataRecords] = useState<DataRecordsPayload | null>(null);
  const [loadingRecords, setLoadingRecords] = useState(false);
  const [catalog, setCatalog] = useState<CatalogDataset[]>([]);
  const [catalogExpanded, setCatalogExpanded] = useState(false);
  const [catalogFilter, setCatalogFilter] = useState('');

  useEffect(() => {
    onActiveSymbolChange?.(histSymbol);
  }, [histSymbol, onActiveSymbolChange]);

  const instrSearchSeq = useRef(0);
  const searchInstruments = useCallback(async (q: string, instType = 'ALL') => {
    const seq = ++instrSearchSeq.current;
    try {
      const params = new URLSearchParams({ q, limit: '16' });
      if (instType && instType !== 'ALL') {
        params.set('instrument_type', instType);
      }
      const res = await apiFetch(`/api/instruments/search?${params.toString()}`);
      if (seq !== instrSearchSeq.current) return;
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        setInstrFeedback({
          type: 'err',
          text: err.detail || `Instrument search failed (HTTP ${res.status}).`,
        });
        return;
      }
      const body = await res.json();
      if (seq !== instrSearchSeq.current) return;
      const rows = body.results || [];
      setInstrResults(rows);
      if (body.stats) setInstrStats(body.stats);
      if (q.trim() && rows.length === 0) {
        setInstrFeedback({
          type: 'err',
          text: `No matching ${instType === 'ALL' ? '' : `${instType} `}symbol for "${q.trim().toUpperCase()}" in local SQLite yet. Sync a broker instrument master above.`,
        });
      } else {
        setInstrFeedback((prev) => (prev?.type === 'err' ? null : prev));
      }
    } catch {
      // ignore transient startup polling error
    }
  }, []);

  const fnoFetchSeq = useRef(0);
  const fetchFnoContracts = useCallback(
    async (
      opts?: {
        underlying?: string;
        exchange?: string;
        contractType?: string;
        expiry?: string;
        strike?: string;
      },
      syncDownloadTarget = false
    ) => {
      const seq = ++fnoFetchSeq.current;
      const ul = opts?.underlying ?? fnoUnderlying;
      const exch = opts?.exchange ?? fnoExchange;
      const ctype = opts?.contractType ?? fnoContractType;
      const exp = opts?.expiry ?? fnoExpiry;
      const stk = opts?.strike ?? fnoStrike;
      setLoadingFno(true);
      try {
        const params = new URLSearchParams({
          underlying: ul.trim().toUpperCase(),
          exchange: exch || 'NFO',
          contract_type: ctype || 'FO',
          limit: '40',
        });
        if (exp) params.set('expiry', exp);
        if (stk && !Number.isNaN(Number(stk))) params.set('strike', stk);
        const res = await apiFetch(`/api/instruments/fno?${params.toString()}`);
        if (seq !== fnoFetchSeq.current || !res.ok) return;
        const payload: FnoContractsPayload = await res.json();
        if (seq !== fnoFetchSeq.current) return;
        setFnoData(payload);

        if (syncDownloadTarget) {
          const contracts = payload.contracts || [];
          const preferredBroker = histProvider === 'auto' ? dataSelection : histProvider;
          const exactType = ctype && ['FUT', 'CE', 'PE'].includes(ctype.toUpperCase()) ? ctype.toUpperCase() : '';
          const match =
            contracts.find(
              (c) =>
                c.broker_id === preferredBroker &&
                (!exactType || c.instrument_type.toUpperCase() === exactType) &&
                (!exp || c.expiry === exp) &&
                (!stk || String(c.strike ?? '') === stk)
            ) ||
            contracts.find(
              (c) =>
                (!exactType || c.instrument_type.toUpperCase() === exactType) &&
                (!exp || c.expiry === exp) &&
                (!stk || String(c.strike ?? '') === stk)
            ) ||
            contracts.find((c) => c.broker_id === preferredBroker) ||
            contracts[0];

          if (match) {
            setHistSymbol(match.trading_symbol);
            setHistExchange(match.exchange || exch || 'NFO');
            setHistContractType(match.instrument_type || exactType);
            setHistInstrumentKey(match.instrument_key || '');
          } else {
            setHistExchange(exch || 'NFO');
            setHistContractType(exactType);
            setHistInstrumentKey('');
          }
        }
      } catch {
        // ignore transient error
      } finally {
        if (seq === fnoFetchSeq.current) setLoadingFno(false);
      }
    },
    [dataSelection, fnoContractType, fnoExchange, fnoExpiry, fnoStrike, fnoUnderlying, histProvider]
  );

  const fetchCatalog = useCallback(async () => {
    try {
      const res = await apiFetch('/api/data/catalog');
      if (!res.ok) return;
      const body = await res.json();
      setCatalog(body.datasets || []);
    } catch {
      // ignore
    }
  }, []);

  const fetchDataRecords = useCallback(
    async (
      sym: string,
      exch: string,
      tf: string,
      mode: 'snapshot' | 'full',
      fromD?: string,
      toD?: string
    ) => {
      if (!sym.trim()) return;
      setLoadingRecords(true);
      try {
        const params = new URLSearchParams({
          symbol: sym.trim().toUpperCase(),
          exchange: exch,
          timeframe: tf,
          view: mode,
        });
        if (fromD) params.set('from_date', fromD);
        if (toD) params.set('to_date', toD);
        const res = await apiFetch(`/api/data/records?${params.toString()}`);
        if (!res.ok) {
          const err = await res.json().catch(() => ({}));
          throw new Error(err.detail || 'Could not load stored records.');
        }
        const payload: DataRecordsPayload = await res.json();
        setDataRecords(payload);
      } catch (err) {
        setDataFeedback({
          type: 'err',
          text: err instanceof Error ? err.message : 'Could not load records.',
        });
      } finally {
        setLoadingRecords(false);
      }
    },
    []
  );

  useEffect(() => {
    if (!canQueryProtectedApi) return;
    void searchInstruments('', 'ALL');
    void fetchCatalog();
  }, [canQueryProtectedApi, searchInstruments, fetchCatalog]);

  const handleSyncInstruments = async (brokerId: string) => {
    const label =
      syncableBrokers.find((b) => b.broker_id === brokerId)?.display_name || brokerId.toUpperCase();
    setSyncingMaster(brokerId);
    setInstrFeedback(null);
    try {
      const res = await apiFetch('/api/instruments/sync', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ broker_id: brokerId }),
      });
      const body = await res.json();
      if (!res.ok) throw new Error(body.detail || `Failed to sync ${label} instruments.`);
      if (body.stats) setInstrStats(body.stats);
      setInstrFeedback({
        type: 'ok',
        text: `Indexed ${Number(body.indexed_count || 0).toLocaleString()} ${label} instruments (Equity + F&O) into SQLite.`,
      });
      await searchInstruments(instrQuery, instrTypeFilter);
      if (fnoOpen) {
        await fetchFnoContracts();
      }
    } catch (err) {
      setInstrFeedback({
        type: 'err',
        text: err instanceof Error ? err.message : 'Instrument sync failed.',
      });
    } finally {
      setSyncingMaster(null);
    }
  };

  const handleSelectInstrument = (item: InstrumentItem) => {
    setHistSymbol(item.trading_symbol);
    setHistExchange(item.exchange);
    setHistContractType(item.instrument_type || '');
    setHistInstrumentKey(item.instrument_key || '');
    const uType = (item.instrument_type || '').toUpperCase();
    const isFnoItem =
      ['NFO', 'BFO', 'MCX', 'NSE_FO', 'BSE_FO', 'MCX_FO'].includes(item.exchange) ||
      ['FUT', 'CE', 'PE'].includes(uType) ||
      uType.startsWith('FUT') ||
      uType.startsWith('OPT');
    if (isFnoItem) {
      const nextEx = ['NFO', 'BFO', 'MCX'].includes(item.exchange) ? item.exchange : 'NFO';
      const nextUl = (item.asset_symbol || '').toUpperCase();
      const nextType = ['FUT', 'CE', 'PE'].includes(uType) ? uType : 'FO';
      const nextExp = item.expiry || '';
      const nextStrike = item.strike && item.strike > 0 ? String(item.strike) : '';
      setFnoOpen(true);
      setFnoExchange(nextEx);
      if (nextUl) setFnoUnderlying(nextUl);
      setFnoContractType(nextType);
      setFnoExpiry(nextExp);
      setFnoStrike(nextStrike);
      void fetchFnoContracts(
        {
          exchange: nextEx,
          underlying: nextUl,
          contractType: nextType,
          expiry: nextExp,
          strike: nextStrike,
        },
        false
      );
    }
    void fetchDataRecords(item.trading_symbol, item.exchange, histTimeframe, viewMode, histFrom, histTo);
  };

  const handleDownloadHistorical = async () => {
    if (!histSymbol.trim()) {
      setDataFeedback({ type: 'err', text: 'Enter a trading symbol or pick a contract before downloading.' });
      return;
    }
    setDownloadingHist(true);
    setDataFeedback(null);
    try {
      const res = await apiFetch('/api/data/download', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          symbol: histSymbol.trim().toUpperCase(),
          exchange: histExchange,
          timeframe: histTimeframe,
          from_date: histFrom,
          to_date: histTo,
          provider: histProvider === 'auto' ? null : histProvider,
          instrument_type: histContractType || null,
          instrument_key: histInstrumentKey || null,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(body.detail || 'Historical download failed.');
      }
      const payload = body as DownloadResultPayload;
      setDownloadAudit(payload);
      setDataFeedback({ type: 'ok', text: payload.message });
      await fetchCatalog();
      if (viewMode === 'snapshot' && payload.snapshot) {
        setDataRecords(payload.snapshot);
      } else {
        await fetchDataRecords(histSymbol, histExchange, histTimeframe, viewMode, histFrom, histTo);
      }
    } catch (err) {
      setDataFeedback({
        type: 'err',
        text: err instanceof Error ? err.message : 'Historical download failed.',
      });
    } finally {
      setDownloadingHist(false);
    }
  };

  const handleExportHistoricalCsv = async () => {
    const cleanSym = histSymbol.trim().toUpperCase();
    if (!cleanSym) {
      setDataFeedback({ type: 'err', text: 'Select or enter a symbol before exporting CSV.' });
      return;
    }
    setExportingHistCsv(true);
    setDataFeedback(null);
    try {
      const qs = new URLSearchParams({
        symbol: cleanSym,
        exchange: histExchange,
        timeframe: histTimeframe,
      });
      if (histFrom) qs.set('from_date', histFrom);
      if (histTo) qs.set('to_date', histTo);
      const res = await apiFetch(`/api/data/export.csv?${qs.toString()}`);
      if (!res.ok) {
        const errBody = await res.json().catch(() => ({}));
        throw new Error(errBody.detail || `CSV export failed (HTTP ${res.status}).`);
      }
      const csvText = await res.text();
      const cd = res.headers.get('content-disposition') || '';
      const fnMatch = cd.match(/filename="?([^"]+)"?/i);
      const filename = fnMatch?.[1] || `${cleanSym}_${histTimeframe}.csv`;
      const blob = new Blob([csvText], { type: 'text/csv;charset=utf-8;' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      setDataFeedback({
        type: 'err',
        text: err instanceof Error ? err.message : 'Historical CSV export failed.',
      });
    } finally {
      setExportingHistCsv(false);
    }
  };

  const handleSwitchViewMode = async (mode: 'snapshot' | 'full') => {
    setViewMode(mode);
    await fetchDataRecords(histSymbol, histExchange, histTimeframe, mode, histFrom, histTo);
  };

  return (
    <section id="historical-data" className="space-y-4">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h2 className="text-lg font-semibold tracking-tight text-slate-100">
            Historical Data &amp; SQLite Instrument Index
          </h2>
          <p className="text-sm text-slate-400">
            Supports Equity, Index, Futures &amp; Options (NFO/BFO/MCX). Downloads only missing trading days and supports Snapshot or Full Data inspection.
          </p>
        </div>
        {instrStats && (
          <div className="font-mono text-xs tabular-nums text-slate-400">
            Indexed Symbols: {instrStats.total_instruments.toLocaleString()}
            {typeof instrStats.fno_instruments === 'number'
              ? ` · F&O Contracts: ${instrStats.fno_instruments.toLocaleString()}`
              : ''}{' '}
            · DB: {instrStats.db_size_mb} MB
          </div>
        )}
      </div>

      <div className="space-y-6 rounded-xl border border-slate-800 bg-[#111827] p-6">
        {/* Instrument Lookup & Dynamic Broker-Registry Master Sync */}
        <div className="space-y-3 border-b border-slate-800 pb-6">
          <div className="flex flex-wrap items-end gap-3">
            <div className="min-w-[240px] flex-1">
              <label htmlFor="instr-search" className="mb-1.5 block text-[13px] font-semibold text-slate-200">
                SQLite Instrument Lookup (Under 5 MB RAM)
              </label>
              <div className="relative">
                <Search className="pointer-events-none absolute top-1/2 left-3 h-4 w-4 -translate-y-1/2 text-slate-500" />
                <input
                  id="instr-search"
                  type="text"
                  value={instrQuery}
                  onChange={(e) => {
                    const val = e.target.value;
                    setInstrQuery(val);
                    void searchInstruments(val, instrTypeFilter);
                  }}
                  placeholder="Search Equity or F&O (e.g. RELIANCE, NIFTY FUT, NIFTY 24500 CE)..."
                  className="min-h-[42px] w-full rounded-lg border border-slate-700 bg-[#0b1120] py-2 pr-3 pl-9 text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
                />
              </div>
            </div>

            <div className="w-full sm:w-[200px]">
              <label htmlFor="instr-type-filter" className="mb-1.5 block text-[13px] font-semibold text-slate-200">
                Segment / Contract
              </label>
              <select
                id="instr-type-filter"
                value={instrTypeFilter}
                onChange={(e) => {
                  const nextType = e.target.value;
                  setInstrTypeFilter(nextType);
                  void searchInstruments(instrQuery, nextType);
                  if (['FO', 'FUT', 'OPT', 'CE', 'PE'].includes(nextType)) {
                    const mappedType = nextType === 'OPT' ? 'CE' : nextType;
                    const guessedUl =
                      fnoUnderlying.trim() ||
                      (instrQuery.trim().split(/\s+/)[0] || '').toUpperCase();
                    setFnoOpen(true);
                    setFnoContractType(mappedType);
                    if (guessedUl && !fnoUnderlying) setFnoUnderlying(guessedUl);
                    void fetchFnoContracts(
                      {
                        underlying: guessedUl,
                        contractType: mappedType,
                        expiry: '',
                        strike: '',
                      },
                      true
                    );
                  }
                }}
                className="min-h-[42px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
              >
                <option value="ALL">All Instruments</option>
                <option value="EQUITY">Equity &amp; Index</option>
                <option value="FO">Futures &amp; Options (F&amp;O)</option>
                <option value="FUT">Futures (FUT)</option>
                <option value="OPT">Options (CE / PE)</option>
                <option value="CE">Call Options (CE)</option>
                <option value="PE">Put Options (PE)</option>
              </select>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              {syncableBrokers.map((broker) => (
                <button
                  key={broker.broker_id}
                  type="button"
                  onClick={() => void handleSyncInstruments(broker.broker_id)}
                  disabled={syncingMaster !== null}
                  className="inline-flex min-h-[42px] shrink-0 items-center gap-2 whitespace-nowrap rounded-lg border border-slate-700 bg-[#0b1120] px-4 py-2 text-[13px] font-semibold text-slate-200 transition-colors hover:border-slate-500 hover:bg-slate-800 disabled:opacity-50"
                >
                  <Database className="h-3.5 w-3.5" />
                  <span>
                    {syncingMaster === broker.broker_id
                      ? `Syncing ${broker.display_name}...`
                      : `Sync ${broker.display_name} Master`}
                  </span>
                </button>
              ))}
            </div>
          </div>

          {instrFeedback && (
            <div
              className={`flex items-center gap-2 text-[13px] ${
                instrFeedback.type === 'ok' ? 'text-emerald-400' : 'text-red-400'
              }`}
            >
              {instrFeedback.type === 'ok' ? <Check className="h-4 w-4" /> : <AlertCircle className="h-4 w-4" />}
              <span>{instrFeedback.text}</span>
            </div>
          )}

          {instrResults.length > 0 && (instrQuery.trim().length > 0 || instrTypeFilter !== 'ALL') && (
            <div className="flex max-h-[96px] flex-wrap items-center gap-1.5 overflow-y-auto pt-1">
              {instrResults.slice(0, 12).map((item) => {
                const metaBits = [item.exchange];
                if (item.instrument_type && item.instrument_type !== 'EQUITY') {
                  metaBits.push(item.instrument_type);
                }
                if (item.expiry) metaBits.push(`Exp ${item.expiry}`);
                if (item.strike && item.strike > 0) metaBits.push(`@${item.strike}`);
                return (
                  <button
                    key={`${item.broker_id}-${item.instrument_key}`}
                    type="button"
                    onClick={() => handleSelectInstrument(item)}
                    className={`min-h-[30px] shrink-0 whitespace-nowrap rounded-md border px-2.5 py-1 font-mono text-xs tabular-nums transition-colors ${
                      histSymbol === item.trading_symbol && histExchange === item.exchange
                        ? 'border-sky-400 bg-sky-400/15 text-sky-300'
                        : 'border-slate-700 bg-[#0b1120] text-slate-300 hover:border-slate-500'
                    }`}
                  >
                    {item.trading_symbol} · {metaBits.join(' · ')} ({item.broker_id})
                  </button>
                );
              })}
            </div>
          )}
        </div>

        {/* Futures & Options (F&O) Contract Finder */}
        <div className="space-y-4 border-b border-slate-800 pb-6">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <div className="text-sm font-semibold text-slate-100">
                Futures &amp; Options Contract Finder (NFO / BFO / MCX)
              </div>
              <p className="text-xs text-slate-400">
                Pick an underlying, contract type (FUT / CE / PE), expiry, and strike from local SQLite before downloading OHLCV + OI.
              </p>
            </div>
            <button
              type="button"
              onClick={() => {
                const next = !fnoOpen;
                setFnoOpen(next);
                if (next) {
                  const targetEx = ['NFO', 'BFO', 'MCX'].includes(histExchange) ? histExchange : fnoExchange;
                  setFnoExchange(targetEx);
                  void fetchFnoContracts({ exchange: targetEx });
                }
              }}
              className="min-h-[36px] shrink-0 whitespace-nowrap rounded-lg border border-slate-700 bg-[#0b1120] px-3.5 py-1.5 text-xs font-semibold text-slate-200 transition-colors hover:border-sky-400 hover:bg-slate-800"
            >
              {fnoOpen ? 'Hide F&O Finder' : 'Open F&O Contract Finder'}
            </button>
          </div>

          {fnoOpen && (
            <div className="space-y-4 pt-1">
              <div className="grid grid-cols-1 items-end gap-3 sm:grid-cols-2 lg:grid-cols-[0.8fr_1.1fr_0.9fr_1fr_1fr_auto]">
                <div>
                  <label htmlFor="fno-exchange" className="mb-1.5 block text-xs font-semibold text-slate-300">
                    F&amp;O Exchange
                  </label>
                  <select
                    id="fno-exchange"
                    value={fnoExchange}
                    onChange={(e) => {
                      const ex = e.target.value;
                      setFnoExchange(ex);
                      setHistExchange(ex);
                      setFnoExpiry('');
                      setFnoStrike('');
                      void fetchFnoContracts({ exchange: ex, expiry: '', strike: '' }, true);
                    }}
                    className="min-h-[40px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
                  >
                    <option value="NFO">NFO (NSE F&amp;O)</option>
                    <option value="BFO">BFO (BSE F&amp;O)</option>
                    <option value="MCX">MCX (Commodities)</option>
                  </select>
                </div>

                <div>
                  <label htmlFor="fno-underlying" className="mb-1.5 block text-xs font-semibold text-slate-300">
                    Underlying
                  </label>
                  <input
                    id="fno-underlying"
                    type="text"
                    list="fno-underlying-list"
                    value={fnoUnderlying}
                    onChange={(e) => {
                      const ul = e.target.value.toUpperCase();
                      setFnoUnderlying(ul);
                      setFnoExpiry('');
                      setFnoStrike('');
                      void fetchFnoContracts({ underlying: ul, expiry: '', strike: '' }, true);
                    }}
                    placeholder="NIFTY, BANKNIFTY, RELIANCE..."
                    className="min-h-[40px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 font-mono text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
                  />
                  <datalist id="fno-underlying-list">
                    {(fnoData?.underlyings ?? []).map((ul) => (
                      <option key={ul} value={ul} />
                    ))}
                  </datalist>
                </div>

                <div>
                  <label htmlFor="fno-type" className="mb-1.5 block text-xs font-semibold text-slate-300">
                    Contract Type
                  </label>
                  <select
                    id="fno-type"
                    value={fnoContractType}
                    onChange={(e) => {
                      const ct = e.target.value;
                      setFnoContractType(ct);
                      const nextStrike = ct === 'FUT' ? '' : fnoStrike;
                      if (ct === 'FUT') setFnoStrike('');
                      void fetchFnoContracts({ contractType: ct, strike: nextStrike }, true);
                    }}
                    className="min-h-[40px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
                  >
                    <option value="FUT">Futures (FUT)</option>
                    <option value="CE">Call Options (CE)</option>
                    <option value="PE">Put Options (PE)</option>
                    <option value="FO">All F&amp;O</option>
                  </select>
                </div>

                <div>
                  <label htmlFor="fno-expiry" className="mb-1.5 block text-xs font-semibold text-slate-300">
                    Expiry Date
                  </label>
                  <select
                    id="fno-expiry"
                    value={fnoExpiry}
                    onChange={(e) => {
                      const exp = e.target.value;
                      setFnoExpiry(exp);
                      setFnoStrike('');
                      void fetchFnoContracts({ expiry: exp, strike: '' }, true);
                    }}
                    className="min-h-[40px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 font-mono text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
                  >
                    <option value="">All Expiries ({fnoData?.expiries.length ?? 0})</option>
                    {(fnoData?.expiries ?? []).map((exp) => (
                      <option key={exp} value={exp}>
                        {exp}
                      </option>
                    ))}
                  </select>
                </div>

                <div>
                  <label htmlFor="fno-strike" className="mb-1.5 block text-xs font-semibold text-slate-300">
                    Strike Price
                  </label>
                  <select
                    id="fno-strike"
                    value={fnoStrike}
                    disabled={fnoContractType === 'FUT'}
                    onChange={(e) => {
                      const stk = e.target.value;
                      setFnoStrike(stk);
                      void fetchFnoContracts({ strike: stk }, true);
                    }}
                    className="min-h-[40px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 font-mono text-sm text-slate-100 focus:border-sky-400 focus:outline-none disabled:opacity-50"
                  >
                    <option value="">
                      {fnoContractType === 'FUT'
                        ? 'N/A (Futures)'
                        : `All Strikes (${fnoData?.strikes.length ?? 0})`}
                    </option>
                    {(fnoData?.strikes ?? []).map((stk) => (
                      <option key={stk} value={String(stk)}>
                        {stk}
                      </option>
                    ))}
                  </select>
                </div>

                <button
                  type="button"
                  onClick={() => void fetchFnoContracts(undefined, true)}
                  disabled={loadingFno}
                  className="min-h-[40px] shrink-0 whitespace-nowrap rounded-lg border border-slate-700 bg-[#0b1120] px-3.5 py-2 text-xs font-semibold text-slate-200 hover:border-slate-500 hover:bg-slate-800 disabled:opacity-50"
                >
                  {loadingFno ? 'Loading...' : 'Refresh Contracts'}
                </button>
              </div>

              {fnoData && fnoData.contracts.length > 0 ? (
                <div className="space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-400">
                    <span>
                      Matching F&amp;O Contracts ({fnoData.count}) — click one to bind exact contract symbol &amp; instrument key:
                    </span>
                    {fnoData.underlyings.length > 0 && !fnoUnderlying && (
                      <span className="font-mono text-slate-500">
                        Underlyings: {fnoData.underlyings.slice(0, 6).join(', ')}
                      </span>
                    )}
                  </div>
                  <div className="flex max-h-[168px] flex-wrap gap-1.5 overflow-y-auto pt-0.5">
                    {fnoData.contracts.map((item) => (
                      <button
                        key={`fno-${item.broker_id}-${item.instrument_key}`}
                        type="button"
                        onClick={() => handleSelectInstrument(item)}
                        className={`min-h-[32px] shrink-0 whitespace-nowrap rounded-md border px-2.5 py-1 font-mono text-xs tabular-nums transition-colors ${
                          histSymbol === item.trading_symbol && histInstrumentKey === item.instrument_key
                            ? 'border-sky-400 bg-sky-400/15 text-sky-300'
                            : 'border-slate-700 bg-[#0b1120] text-slate-300 hover:border-slate-500'
                        }`}
                      >
                        {item.trading_symbol}
                        {item.expiry ? ` · Exp ${item.expiry}` : ''}
                        {item.strike && item.strike > 0 ? ` · ${item.strike}` : ''}
                        {item.lot_size && item.lot_size > 1 ? ` · Lot ${item.lot_size}` : ''} · {item.broker_id}
                      </button>
                    ))}
                  </div>
                </div>
              ) : (
                <div className="flex flex-wrap items-center justify-between gap-3 border-t border-slate-800/80 pt-3 text-xs text-slate-400">
                  <span>
                    No {fnoExchange} {fnoContractType} contracts found in SQLite for the current filter. Sync a connected broker instrument master to load live Futures &amp; Options contracts.
                  </span>
                  <div className="flex flex-wrap items-center gap-2">
                    {syncableBrokers.map((broker) => (
                      <button
                        key={broker.broker_id}
                        type="button"
                        onClick={() => void handleSyncInstruments(broker.broker_id)}
                        disabled={syncingMaster !== null}
                        className="shrink-0 whitespace-nowrap rounded-md border border-slate-700 bg-[#0b1120] px-3 py-1.5 text-xs font-semibold text-slate-200 hover:border-sky-400 disabled:opacity-50"
                      >
                        Sync {broker.display_name} Master
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </div>
          )}
        </div>

        {/* Gap-Only Historical Downloader Form */}
        <div className="space-y-4">
          <div className="grid grid-cols-1 items-end gap-4 sm:grid-cols-2 lg:grid-cols-[1.15fr_0.85fr_0.85fr_0.95fr_0.95fr_1fr_auto]">
            <div>
              <label htmlFor="hist-symbol" className="mb-1.5 block text-[13px] font-semibold text-slate-200">
                Symbol / Contract
              </label>
              <input
                id="hist-symbol"
                type="text"
                value={histSymbol}
                onChange={(e) => {
                  setHistSymbol(e.target.value.toUpperCase());
                  setHistInstrumentKey('');
                  setHistContractType('');
                }}
                placeholder="RELIANCE or NIFTY26NOVFUT"
                className="min-h-[42px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 font-mono text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
              />
            </div>

            <div>
              <label htmlFor="hist-exchange" className="mb-1.5 block text-[13px] font-semibold text-slate-200">
                Exchange
              </label>
              <select
                id="hist-exchange"
                value={histExchange}
                onChange={(e) => {
                  const ex = e.target.value;
                  setHistExchange(ex);
                  setHistInstrumentKey('');
                  if (['NFO', 'BFO', 'MCX'].includes(ex)) {
                    setFnoOpen(true);
                    setFnoExchange(ex);
                    void fetchFnoContracts({ exchange: ex, expiry: '', strike: '' }, true);
                  }
                }}
                className="min-h-[42px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
              >
                <option value="NSE">NSE (Equity / Index)</option>
                <option value="BSE">BSE (Equity)</option>
                <option value="NFO">NFO (NSE F&amp;O)</option>
                <option value="BFO">BFO (BSE F&amp;O)</option>
                <option value="MCX">MCX (Commodity F&amp;O)</option>
              </select>
            </div>

            <div>
              <label htmlFor="hist-tf-num" className="mb-1.5 block text-[13px] font-semibold text-slate-200">
                Timeframe
              </label>
              <div className="flex gap-1.5">
                <input
                  id="hist-tf-num"
                  type="number"
                  min={1}
                  max={histTfUnit === 'minute' ? 1440 : 365}
                  step={1}
                  value={histTfNum}
                  onChange={(e) => setHistTfNum(e.target.value)}
                  onBlur={() => {
                    const n = Number.parseInt(histTfNum, 10);
                    setHistTfNum(String(Number.isFinite(n) && n >= 1 ? n : 1));
                  }}
                  aria-label="Historical timeframe interval"
                  className="min-h-[42px] w-20 rounded-lg border border-slate-700 bg-[#0b1120] px-2.5 py-2 font-mono text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
                />
                <select
                  id="hist-tf-unit"
                  value={histTfUnit}
                  onChange={(e) => setHistTfUnit(e.target.value === 'minute' ? 'minute' : 'day')}
                  aria-label="Historical timeframe unit"
                  className="min-h-[42px] flex-1 rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
                >
                  <option value="minute">minute</option>
                  <option value="day">day</option>
                </select>
              </div>
            </div>

            <div>
              <label htmlFor="hist-from" className="mb-1.5 block text-[13px] font-semibold text-slate-200">
                From Date
              </label>
              <input
                id="hist-from"
                type="date"
                value={histFrom}
                onChange={(e) => setHistFrom(e.target.value)}
                className="min-h-[42px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 font-mono text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
              />
            </div>

            <div>
              <label htmlFor="hist-to" className="mb-1.5 block text-[13px] font-semibold text-slate-200">
                To Date
              </label>
              <input
                id="hist-to"
                type="date"
                value={histTo}
                onChange={(e) => setHistTo(e.target.value)}
                className="min-h-[42px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 font-mono text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
              />
            </div>

            <div>
              <label htmlFor="hist-provider" className="mb-1.5 block text-[13px] font-semibold text-slate-200">
                Source
              </label>
              <select
                id="hist-provider"
                value={histProvider}
                onChange={(e) => setHistProvider(e.target.value)}
                className="min-h-[42px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
              >
                <option value="auto">Assigned ({dataSelection})</option>
                {dataProviders.map((p) => (
                  <option key={p.broker_id} value={p.broker_id}>
                    {p.display_name}
                  </option>
                ))}
              </select>
            </div>

            <button
              type="button"
              onClick={() => void handleDownloadHistorical()}
              disabled={downloadingHist}
              className="inline-flex min-h-[42px] shrink-0 items-center justify-center gap-2 whitespace-nowrap rounded-lg bg-sky-400 px-4 py-2 text-sm font-semibold text-sky-950 transition-colors hover:bg-sky-300 disabled:opacity-50"
            >
              <Download className="h-4 w-4" />
              <span>{downloadingHist ? 'Syncing...' : 'Download Missing Days'}</span>
            </button>
          </div>

          {(histInstrumentKey || ['NFO', 'BFO', 'MCX'].includes(histExchange)) && (
            <div className="flex flex-wrap items-center justify-between gap-2 font-mono text-xs text-slate-400">
              <span>
                {histInstrumentKey
                  ? `Bound Contract Key: ${histInstrumentKey}${histContractType ? ` (${histContractType})` : ''}`
                  : `F&O Segment Selected: ${histExchange}`}
              </span>
              {(histProvider === 'yfinance' || (histProvider === 'auto' && dataSelection === 'yfinance')) &&
                ['NFO', 'BFO', 'MCX'].includes(histExchange) && (
                  <span className="font-sans text-amber-400">
                    Yahoo Finance does not serve NSE/BSE F&amp;O — switch Source to a connected broker feed.
                  </span>
                )}
            </div>
          )}

          {dataFeedback && (
            <div
              className={`flex flex-wrap items-center justify-between gap-3 text-[13px] ${
                dataFeedback.type === 'ok' ? 'text-emerald-400' : 'text-red-400'
              }`}
              role="status"
              aria-live="polite"
            >
              <span className="inline-flex items-center gap-2">
                {dataFeedback.type === 'ok' ? <Check className="h-4 w-4" /> : <AlertCircle className="h-4 w-4" />}
                <span>{dataFeedback.text}</span>
              </span>
              {downloadAudit && (
                <span className="font-mono text-xs tabular-nums text-slate-300">
                  API Calls Made: {downloadAudit.api_calls_made} · Existing Days Skipped:{' '}
                  {downloadAudit.existing_days_skipped} · Rows Inserted: {downloadAudit.rows_inserted}
                </span>
              )}
            </div>
          )}

          {/* Compact collapsible Cached Datasets browser */}
          {catalog.length > 0 &&
            (() => {
              const q = catalogFilter.trim().toLowerCase();
              const filteredCatalog = q
                ? catalog.filter(
                    (ds) =>
                      ds.symbol.toLowerCase().includes(q) ||
                      ds.exchange.toLowerCase().includes(q) ||
                      ds.timeframe.toLowerCase().includes(q)
                  )
                : catalog;
              const previewItems = catalogExpanded ? filteredCatalog.slice(0, 200) : filteredCatalog.slice(0, 6);
              return (
                <div className="space-y-2 rounded-lg border border-slate-800/90 bg-[#0b1120]/70 p-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <span className="text-xs font-semibold text-slate-300">
                        Cached Datasets ({catalog.length.toLocaleString()})
                      </span>
                      {q && (
                        <span className="font-mono text-[11px] text-slate-500">
                          · {filteredCatalog.length} matched
                        </span>
                      )}
                    </div>
                    <div className="flex items-center gap-2">
                      {(catalogExpanded || catalog.length > 6) && (
                        <input
                          type="text"
                          value={catalogFilter}
                          onChange={(e) => {
                            setCatalogFilter(e.target.value);
                            if (e.target.value.trim() && !catalogExpanded) setCatalogExpanded(true);
                          }}
                          placeholder="Filter cached symbols..."
                          aria-label="Filter cached datasets"
                          className="h-7 w-44 rounded-md border border-slate-700 bg-[#111827] px-2.5 text-xs text-slate-200 placeholder-slate-500 focus:border-sky-400 focus:outline-none"
                        />
                      )}
                      {catalog.length > 6 && (
                        <button
                          type="button"
                          onClick={() => setCatalogExpanded((v) => !v)}
                          className="h-7 shrink-0 whitespace-nowrap rounded-md border border-slate-700 bg-[#111827] px-2.5 text-xs font-semibold text-sky-300 transition-colors hover:border-sky-400"
                        >
                          {catalogExpanded ? 'Collapse' : `Show All (${catalog.length})`}
                        </button>
                      )}
                    </div>
                  </div>

                  {previewItems.length === 0 ? (
                    <div className="py-1 text-xs text-slate-500">
                      No cached datasets match &ldquo;{catalogFilter}&rdquo;.
                    </div>
                  ) : (
                    <div
                      className={`flex flex-wrap items-center gap-1.5 ${
                        catalogExpanded ? 'max-h-[190px] overflow-y-auto pr-1' : ''
                      }`}
                    >
                      {previewItems.map((ds) => {
                        const isActive =
                          histSymbol.toUpperCase() === ds.symbol.toUpperCase() &&
                          histExchange === ds.exchange &&
                          histTimeframe === ds.timeframe;
                        return (
                          <button
                            key={`${ds.symbol}-${ds.exchange}-${ds.timeframe}`}
                            type="button"
                            onClick={() => {
                              setHistSymbol(ds.symbol);
                              setHistExchange(ds.exchange);
                              setHistInstrumentKey('');
                              setHistContractType('');
                              setHistTimeframe(ds.timeframe);
                              setHistFrom(ds.start_date);
                              setHistTo(ds.end_date);
                              void fetchDataRecords(
                                ds.symbol,
                                ds.exchange,
                                ds.timeframe,
                                viewMode,
                                ds.start_date,
                                ds.end_date
                              );
                            }}
                            className={`min-h-[28px] shrink-0 whitespace-nowrap rounded-md border px-2 py-0.5 font-mono text-[11px] tabular-nums transition-colors ${
                              isActive
                                ? 'border-sky-400 bg-sky-400/15 text-sky-300'
                                : 'border-slate-700/80 bg-[#111827] text-slate-300 hover:border-sky-400'
                            }`}
                          >
                            {ds.symbol} · {ds.exchange} · {ds.timeframe} ({ds.row_count.toLocaleString()})
                          </button>
                        );
                      })}
                      {catalogExpanded && filteredCatalog.length > 200 && (
                        <span className="px-1.5 font-mono text-[11px] text-slate-500">
                          Showing first 200 of {filteredCatalog.length} — type above to narrow.
                        </span>
                      )}
                    </div>
                  )}
                </div>
              );
            })()}
        </div>

        {/* Snapshot vs Full Data Viewer */}
        <div className="space-y-4 border-t border-slate-800 pt-5">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-1 rounded-lg bg-[#0b1120] p-1">
              <button
                type="button"
                onClick={() => void handleSwitchViewMode('snapshot')}
                className={`min-h-[34px] shrink-0 whitespace-nowrap rounded-md px-3 py-1.5 text-xs font-semibold transition-colors ${
                  viewMode === 'snapshot'
                    ? 'bg-slate-800 text-slate-100'
                    : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                Snapshot View
              </button>
              <button
                type="button"
                onClick={() => void handleSwitchViewMode('full')}
                className={`min-h-[34px] shrink-0 whitespace-nowrap rounded-md px-3 py-1.5 text-xs font-semibold transition-colors ${
                  viewMode === 'full'
                    ? 'bg-slate-800 text-slate-100'
                    : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                Full Data View
              </button>
            </div>

            <div className="flex flex-wrap items-center gap-3">
              {dataRecords && (
                <span className="font-mono text-xs tabular-nums text-slate-400">
                  Showing {dataRecords.returned_rows} of {dataRecords.total_rows} stored rows
                  {dataRecords.is_truncated && (
                    <>
                      {' '}
                      (Snapshot sample —{' '}
                      <button
                        type="button"
                        onClick={() => void handleSwitchViewMode('full')}
                        className="font-sans font-semibold text-sky-400 underline underline-offset-2 hover:text-sky-300"
                      >
                        View all {dataRecords.total_rows} rows
                      </button>
                      )
                    </>
                  )}
                </span>
              )}
              <button
                type="button"
                onClick={() => void handleExportHistoricalCsv()}
                disabled={exportingHistCsv}
                className="inline-flex min-h-[36px] shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-1.5 text-xs font-semibold text-slate-200 transition-colors hover:border-slate-500 hover:bg-slate-800 disabled:opacity-50"
              >
                <Download className="h-3.5 w-3.5" />
                <span>{exportingHistCsv ? 'Exporting...' : 'Export CSV'}</span>
              </button>
            </div>
          </div>

          {dataRecords && dataRecords.total_rows > 0 && (
            <div className="grid grid-cols-2 gap-4 border-y border-slate-800 py-3 font-mono text-xs tabular-nums sm:grid-cols-3 lg:grid-cols-6">
              <div>
                <div className="text-slate-500">Latest Close</div>
                <div className="mt-0.5 text-sm font-semibold text-slate-100">
                  {dataRecords.summary.latest_close ?? '—'}
                </div>
              </div>
              <div>
                <div className="text-slate-500">Period Change</div>
                <div
                  className={`mt-0.5 text-sm font-semibold ${
                    (dataRecords.summary.change_pct || 0) >= 0 ? 'text-emerald-400' : 'text-red-400'
                  }`}
                >
                  {dataRecords.summary.change_pct !== null
                    ? `${dataRecords.summary.change_pct > 0 ? '+' : ''}${dataRecords.summary.change_pct}%`
                    : '—'}
                </div>
              </div>
              <div>
                <div className="text-slate-500">Range Low</div>
                <div className="mt-0.5 text-sm font-semibold text-slate-100">
                  {dataRecords.summary.min_low ?? '—'}
                </div>
              </div>
              <div>
                <div className="text-slate-500">Range High</div>
                <div className="mt-0.5 text-sm font-semibold text-slate-100">
                  {dataRecords.summary.max_high ?? '—'}
                </div>
              </div>
              <div>
                <div className="text-slate-500">Total Volume</div>
                <div className="mt-0.5 text-sm font-semibold text-slate-100">
                  {dataRecords.summary.total_volume.toLocaleString()}
                </div>
              </div>
              <div>
                <div className="text-slate-500">Latest OI</div>
                <div className="mt-0.5 text-sm font-semibold text-slate-100">
                  {(dataRecords.summary.latest_oi ?? 0).toLocaleString()}
                </div>
              </div>
            </div>
          )}

          {loadingRecords ? (
            <div className="space-y-2 py-4">
              {[0, 1, 2, 3].map((idx) => (
                <div key={idx} className="h-9 animate-pulse rounded bg-slate-800/60" />
              ))}
            </div>
          ) : !dataRecords || dataRecords.rows.length === 0 ? (
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-slate-800 bg-[#0b1120] px-4 py-4 text-sm text-slate-400">
              <span>
                No locally stored candles yet for {histSymbol} ({histExchange} · {histTimeframe}). Click Download Missing Days or Load Stored Data.
              </span>
              <button
                type="button"
                onClick={() => void fetchDataRecords(histSymbol, histExchange, histTimeframe, viewMode, histFrom, histTo)}
                className="shrink-0 whitespace-nowrap rounded-lg border border-slate-700 px-3 py-1.5 text-xs font-semibold text-slate-200 hover:bg-slate-800"
              >
                Load Stored Data
              </button>
            </div>
          ) : (
            <div className="max-h-[420px] overflow-auto rounded-lg border border-slate-800 bg-[#0b1120]">
              <table className="w-full border-collapse text-left font-mono text-xs tabular-nums">
                <thead className="sticky top-0 bg-[#111827] text-slate-400">
                  <tr className="border-b border-slate-800">
                    <th className="px-3.5 py-2.5 font-semibold">Timestamp (IST)</th>
                    <th className="px-3.5 py-2.5 text-right font-semibold">Open</th>
                    <th className="px-3.5 py-2.5 text-right font-semibold">High</th>
                    <th className="px-3.5 py-2.5 text-right font-semibold">Low</th>
                    <th className="px-3.5 py-2.5 text-right font-semibold">Close</th>
                    <th className="px-3.5 py-2.5 text-right font-semibold">Volume</th>
                    <th className="px-3.5 py-2.5 text-right font-semibold">OI</th>
                    <th className="px-3.5 py-2.5 text-right font-semibold">Source</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/80 text-slate-200">
                  {dataRecords.rows.map((row) => (
                    <tr key={row.ts_ist} className="hover:bg-slate-900/60">
                      <td className="px-3.5 py-2 whitespace-nowrap text-slate-300">{row.ts_ist}</td>
                      <td className="px-3.5 py-2 text-right">{row.open != null ? Number(row.open).toFixed(2) : '—'}</td>
                      <td className="px-3.5 py-2 text-right">{row.high != null ? Number(row.high).toFixed(2) : '—'}</td>
                      <td className="px-3.5 py-2 text-right">{row.low != null ? Number(row.low).toFixed(2) : '—'}</td>
                      <td className="px-3.5 py-2 text-right font-semibold text-slate-100">
                        {row.close != null ? Number(row.close).toFixed(2) : '—'}
                      </td>
                      <td className="px-3.5 py-2 text-right text-slate-300">{row.volume.toLocaleString()}</td>
                      <td className="px-3.5 py-2 text-right text-slate-300">{(row.oi ?? 0).toLocaleString()}</td>
                      <td className="px-3.5 py-2 text-right text-slate-400">{row.source}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>
    </section>
  );
}
