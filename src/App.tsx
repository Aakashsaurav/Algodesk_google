import { lazy, Suspense, useCallback, useEffect, useState } from 'react';
import {
  Bell,
  Compass,
  FilePlus2,
  FolderKanban,
  Gauge,
  LayoutDashboard,
  Lock,
  PanelLeftClose,
  PanelLeftOpen,
  Plug,
  PlusSquare,
  Radar,
  RefreshCw,
  Rocket,
  ShieldAlert,
  ShieldCheck,
  Sliders,
  Terminal,
  Unlock,
} from 'lucide-react';
import { PlatformDashboard } from './components/streak/PlatformDashboard';
import { QuickOrderModal, type QuickOrderTarget } from './components/streak/QuickOrderModal';
import { AdminAuthModal, OperatorAuthGate } from './components/streak/AdminAuthModal';
import {
  ApiUsageHeaderPopover,
  useOutboundApiUsage,
} from './components/streak/ApiUsageCounter';
import {
  apiFetch,
  fetchSecurityStatus,
  hasSessionToken,
  subscribeAuthRequired,
  subscribeTokenChange,
  type SecurityStatus,
} from './utils/authClient';
import type {
  BasketItem,
  DiscoverItem,
  PlatformNavId,
  ScannerDraftPreset,
  StrategyDraftPreset,
  StreakMetaPayload,
} from './components/streak/types';
import {
  PLATFORM_NAV_ITEMS,
  type LiveStatusPayload,
  type OverviewPayload,
} from './types/brokerHub';

const LiveTerminal = lazy(() =>
  import('./components/LiveTerminal').then((m) => ({ default: m.LiveTerminal }))
);
const ConnectionsHubView = lazy(() =>
  import('./components/ConnectionsHubView').then((m) => ({ default: m.ConnectionsHubView }))
);
const BasketsView = lazy(() =>
  import('./components/streak/DiscoverAndBasketsView').then((m) => ({ default: m.BasketsView }))
);
const DiscoverScannersView = lazy(() =>
  import('./components/streak/DiscoverScannersView').then((m) => ({ default: m.DiscoverScannersView }))
);
const CreateScannerView = lazy(() =>
  import('./components/streak/CreateScannerView').then((m) => ({ default: m.CreateScannerView }))
);
const ScannerAlertsView = lazy(() =>
  import('./components/streak/ScannerAlertsView').then((m) => ({ default: m.ScannerAlertsView }))
);
const DiscoverStrategiesView = lazy(() =>
  import('./components/streak/DiscoverStrategiesView').then((m) => ({ default: m.DiscoverStrategiesView }))
);
const CreateStrategyView = lazy(() =>
  import('./components/streak/CreateStrategyView').then((m) => ({ default: m.CreateStrategyView }))
);
const RiskLimitsView = lazy(() =>
  import('./components/streak/RiskLimitsView').then((m) => ({ default: m.RiskLimitsView }))
);
const OptionsStudio = lazy(() =>
  import('./components/streak/OptionsStudio').then((m) => ({ default: m.OptionsStudio }))
);
const TechnicalsView = lazy(() =>
  import('./components/streak/TechnicalsView').then((m) => ({ default: m.TechnicalsView }))
);
const DeploymentsConsole = lazy(() =>
  import('./components/streak/DeploymentsConsole').then((m) => ({ default: m.DeploymentsConsole }))
);

export default function App() {
  const [routePath, setRoutePath] = useState<string>(() =>
    typeof window !== 'undefined' ? window.location.pathname.replace(/\/+$/, '') || '/' : '/'
  );
  const [overview, setOverview] = useState<OverviewPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);

  useEffect(() => {
    const onPop = () => setRoutePath(window.location.pathname.replace(/\/+$/, '') || '/');
    window.addEventListener('popstate', onPop);
    return () => window.removeEventListener('popstate', onPop);
  }, []);

  const navigateTo = useCallback((nextPath: string) => {
    if (window.location.pathname !== nextPath) {
      window.history.pushState({}, '', nextPath);
    }
    setRoutePath(nextPath);
    window.scrollTo({ top: 0, behavior: 'auto' });
  }, []);

  // Platform navigation & shared cross-view workspace state
  const [activeNav, setActiveNav] = useState<PlatformNavId>('dashboard');
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [streakMeta, setStreakMeta] = useState<StreakMetaPayload | null>(null);
  const [streakMetaError, setStreakMetaError] = useState<string | null>(null);
  const [scannerDraft, setScannerDraft] = useState<ScannerDraftPreset | null>(null);
  const [strategyDraft, setStrategyDraft] = useState<StrategyDraftPreset | null>(null);
  const [technicalsSymbol, setTechnicalsSymbol] = useState<string | undefined>(undefined);
  const [quickOrderTarget, setQuickOrderTarget] = useState<QuickOrderTarget | null>(null);
  const [optionsPreset, setOptionsPreset] = useState<{
    id: string;
    spot?: number;
    step?: number;
    lotSize?: number;
  } | null>(null);

  const [tradingSelection, setTradingSelection] = useState('upstox');
  const [dataSelection, setDataSelection] = useState('upstox');
  const [liveStatus, setLiveStatus] = useState<LiveStatusPayload | null>(null);

  // Operator session & security modal state
  const [securityStatus, setSecurityStatus] = useState<SecurityStatus | null>(null);
  const [securityStatusError, setSecurityStatusError] = useState<string | null>(null);
  const [authReady, setAuthReady] = useState(false);
  const [authModalOpen, setAuthModalOpen] = useState(false);
  const [authPromptReason, setAuthPromptReason] = useState('');
  const [hasAuthSession, setHasAuthSession] = useState(() => hasSessionToken());

  // Fail-closed: protected APIs and WebSockets stay blocked until securityStatus is fetched
  // and either auth is explicitly disabled or the operator holds a valid in-memory session token.
  const canQueryProtectedApi =
    authReady && securityStatus !== null && (!securityStatus.auth_enforced || hasAuthSession);

  const apiUsage = useOutboundApiUsage(Boolean(canQueryProtectedApi), 5000);

  const refreshSecurityStatus = useCallback(async (): Promise<SecurityStatus | null> => {
    const st = await fetchSecurityStatus();
    if (st) {
      setSecurityStatus(st);
      setSecurityStatusError(null);
    } else {
      setSecurityStatusError(
        'Unable to verify server security status (/api/security/status). Confirm the AlgoDesk Python server is running cleanly and retry.'
      );
    }
    setAuthReady(true);
    return st;
  }, []);

  useEffect(() => {
    let cancelled = false;
    const initSecurity = async () => {
      let st = await refreshSecurityStatus();
      if (!st && !cancelled) {
        await new Promise((r) => window.setTimeout(r, 500));
        if (!cancelled) st = await refreshSecurityStatus();
      }
      if (!cancelled && st?.auth_enforced && !hasSessionToken()) {
        setAuthPromptReason(
          st.needs_claim
            ? 'Set your operator admin passcode to unlock AlgoDesk.'
            : 'Sign in with your admin passcode or ALGODESK_API_TOKEN to load broker & market data.'
        );
        setAuthModalOpen(true);
      }
    };
    void initSecurity();
    const unsubReq = subscribeAuthRequired((detail) => {
      setAuthPromptReason(detail || 'Unlock your operator session to continue.');
      void refreshSecurityStatus();
      setAuthModalOpen(true);
    });
    const unsubTok = subscribeTokenChange((active) => {
      setHasAuthSession(active);
    });
    return () => {
      cancelled = true;
      unsubReq();
      unsubTok();
    };
  }, [refreshSecurityStatus]);

  const fetchStreakMeta = useCallback(async () => {
    setStreakMetaError(null);
    try {
      const res = await apiFetch('/api/streak/meta');
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        setStreakMetaError(body.detail || `Unable to load strategy & scanner catalog (${res.status}).`);
        return;
      }
      setStreakMeta((await res.json()) as StreakMetaPayload);
    } catch (err) {
      setStreakMetaError(err instanceof Error ? err.message : 'Unable to reach /api/streak/meta.');
    }
  }, []);

  const fetchOverview = useCallback(
    async (refresh = true): Promise<OverviewPayload | null> => {
      setRefreshing(true);
      setLoadError(null);
      try {
        const res = await apiFetch(`/api/overview?refresh=${refresh}`);
        if (!res.ok) {
          const body = await res.json().catch(() => ({}));
          const detail = body.detail || `Server error (${res.status})`;
          if (res.status === 401) {
            setAuthPromptReason(detail);
            void refreshSecurityStatus();
            setAuthModalOpen(true);
          }
          throw new Error(detail);
        }
        const data: OverviewPayload = await res.json();
        setOverview(data);
        setTradingSelection(data.selections.trading_broker);
        setDataSelection(data.selections.data_connection);
        return data;
      } catch (err) {
        setLoadError(err instanceof Error ? err.message : 'Unable to reach Python broker service.');
        return null;
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [refreshSecurityStatus]
  );

  const fetchLiveStatus = useCallback(async () => {
    try {
      const res = await apiFetch('/api/live/status');
      if (!res.ok) return;
      const body: LiveStatusPayload = await res.json();
      setLiveStatus(body);
    } catch {
      // ignore transient startup polling error
    }
  }, []);

  useEffect(() => {
    if (!canQueryProtectedApi) {
      if (authReady) setLoading(false);
      return;
    }
    setLoadError(null);
    void fetchOverview(true);
    void fetchStreakMeta();
    void fetchLiveStatus();
  }, [authReady, canQueryProtectedApi, fetchOverview, fetchStreakMeta, fetchLiveStatus]);

  const handleOpenInCreateScanner = useCallback((draft: ScannerDraftPreset) => {
    setScannerDraft({ ...draft });
    setActiveNav('create_scanner');
  }, []);

  const handleOpenInCreateStrategy = useCallback((draft: StrategyDraftPreset) => {
    setStrategyDraft({ ...draft });
    setActiveNav('create_strategy');
  }, []);

  const handleOpenChart = useCallback((symbol: string) => {
    setTechnicalsSymbol(symbol);
    setActiveNav('technicals');
  }, []);

  const handleOpenDiscoverItem = useCallback(
    (item: DiscoverItem) => {
      if (item.category === 'options') {
        setOptionsPreset({
          id: item.target_id,
          spot: item.default_spot,
          step: item.default_step,
          lotSize: item.default_lot_size,
        });
        setActiveNav('options');
        return;
      }
      if (item.category === 'screen') {
        const matchedRule = streakMeta?.visual_rules?.find((r) => r.id === item.target_id);
        setScannerDraft({
          mode: item.mode === 'python' ? 'python' : matchedRule?.builder_mode === 'advance' ? 'advance' : 'basic',
          rule: matchedRule ? JSON.parse(JSON.stringify(matchedRule)) : undefined,
          pythonScreenId: item.mode === 'python' ? item.target_id : undefined,
          name: item.name,
          description: item.tagline,
          timeframe: item.timeframe,
        });
        setActiveNav('create_scanner');
        return;
      }
      const matchedStrat = streakMeta?.visual_rules?.find((r) => r.id === item.target_id);
      setStrategyDraft({
        mode: item.mode === 'python' ? 'python' : matchedStrat?.builder_mode === 'advance' ? 'advance' : 'basic',
        rule: matchedStrat ? JSON.parse(JSON.stringify(matchedStrat)) : undefined,
        pythonStrategyId: item.mode === 'python' ? item.target_id : undefined,
        name: item.name,
        description: item.tagline,
        symbols: item.default_symbols,
        timeframe: item.timeframe,
        segment: item.segment,
      });
      setActiveNav('create_strategy');
    },
    [streakMeta]
  );

  const handleBacktestBasket = useCallback((basket: BasketItem) => {
    setStrategyDraft({
      mode: 'basic',
      name: `${basket.name} Strategy`,
      symbols: basket.symbols,
      timeframe: '1day',
      segment: 'equity_delivery',
    });
    setActiveNav('create_strategy');
  }, []);

  const brokers = overview?.brokers ?? [];
  const activeNavMeta = PLATFORM_NAV_ITEMS.find((n) => n.id === activeNav) || PLATFORM_NAV_ITEMS[0];
  const connectedBrokerCount = brokers.filter((b) => b.is_connected).length;
  const pendingAlertsCount = streakMeta?.deployments_summary?.pending_alerts_count ?? 0;

  const handleAuthenticated = useCallback(
    (next: SecurityStatus | null) => {
      const wasUnlocked = hasAuthSession;
      const hadProtectedAccess =
        authReady && securityStatus !== null && (!securityStatus.auth_enforced || wasUnlocked);
      if (next) {
        setSecurityStatus(next);
        setSecurityStatusError(null);
      } else {
        void refreshSecurityStatus();
      }
      const unlockedNow = hasSessionToken();
      setHasAuthSession(unlockedNow);
      if (unlockedNow) {
        setAuthPromptReason('');
        setLoadError(null);
        setAuthModalOpen(false);
        if (hadProtectedAccess && !overview) {
          void fetchOverview(true);
          void fetchStreakMeta();
          void fetchLiveStatus();
        }
      }
    },
    [
      authReady,
      fetchLiveStatus,
      fetchOverview,
      fetchStreakMeta,
      hasAuthSession,
      overview,
      refreshSecurityStatus,
      securityStatus,
    ]
  );

  // Fail-closed gate: block workspace and terminal until security status is verified and unlocked.
  if (!canQueryProtectedApi) {
    return (
      <OperatorAuthGate
        authReady={authReady}
        securityStatus={securityStatus}
        securityStatusError={securityStatusError}
        promptReason={authPromptReason}
        onRetry={() => {
          setAuthReady(false);
          void refreshSecurityStatus();
        }}
        onAuthenticated={handleAuthenticated}
      />
    );
  }

  if (routePath === '/terminal') {
    return (
      <Suspense
        fallback={
          <div className="flex min-h-screen items-center justify-center bg-[#0b1120] text-xs text-slate-400">
            Loading Live Terminal...
          </div>
        }
      >
        <LiveTerminal
          onNavigateHome={() => navigateTo('/')}
          masterSyncBrokers={overview?.master_sync_brokers}
        />
      </Suspense>
    );
  }

  const renderNavIcon = (id: PlatformNavId) => {
    const cls = 'h-4 w-4 shrink-0';
    switch (id) {
      case 'dashboard':
        return <LayoutDashboard className={cls} />;
      case 'discover_strategies':
        return <Compass className={cls} />;
      case 'create_strategy':
        return <PlusSquare className={cls} />;
      case 'deployed':
        return <Rocket className={cls} />;
      case 'options':
        return <Sliders className={cls} />;
      case 'discover_scanners':
        return <Radar className={cls} />;
      case 'create_scanner':
        return <FilePlus2 className={cls} />;
      case 'scanner_alerts':
        return <Bell className={cls} />;
      case 'technicals':
        return <Gauge className={cls} />;
      case 'baskets':
        return <FolderKanban className={cls} />;
      case 'risk':
        return <ShieldCheck className={cls} />;
      case 'terminal':
        return <Terminal className={cls} />;
      case 'connections':
        return <Plug className={cls} />;
    }
  };

  return (
    <div className="flex min-h-screen bg-[#0b1120] text-slate-100">
      {/* Persistent Collapsible Sidebar */}
      <aside
        className={`sticky top-0 flex h-screen shrink-0 flex-col border-r border-slate-800 bg-[#0d1424] transition-[width] duration-150 ${
          sidebarCollapsed ? 'w-[68px]' : 'w-[244px]'
        }`}
      >
        <div className="flex h-14 items-center justify-between border-b border-slate-800 px-3.5">
          {!sidebarCollapsed && (
            <button
              type="button"
              onClick={() => setActiveNav('dashboard')}
              className="flex items-center gap-2 text-left"
            >
              <span className="text-base font-bold tracking-tight text-slate-100">AlgoDesk</span>
              <span className="font-mono text-[10px] font-semibold uppercase tracking-wider text-sky-400">
                PRO
              </span>
            </button>
          )}
          <button
            type="button"
            onClick={() => setSidebarCollapsed((c) => !c)}
            aria-label={sidebarCollapsed ? 'Expand sidebar' : 'Collapse sidebar'}
            className="flex h-8 w-8 items-center justify-center rounded-lg text-slate-400 hover:bg-slate-800 hover:text-slate-100"
          >
            {sidebarCollapsed ? <PanelLeftOpen className="h-4 w-4" /> : <PanelLeftClose className="h-4 w-4" />}
          </button>
        </div>

        <nav className="flex-1 space-y-5 overflow-y-auto px-2.5 py-4" aria-label="Platform Navigation">
          <div className="space-y-1">
            {!sidebarCollapsed && (
              <div className="px-2.5 pb-1 text-[10px] font-semibold uppercase tracking-wider text-slate-500">
                Trading Workspace
              </div>
            )}
            {PLATFORM_NAV_ITEMS.filter((item) => item.group === 'workspace').map((item) => {
              const isActive = activeNav === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  title={item.label}
                  onClick={() => setActiveNav(item.id)}
                  className={`flex w-full items-center justify-between gap-2.5 rounded-lg px-2.5 py-2 text-[13px] font-medium transition-colors ${
                    isActive
                      ? 'bg-sky-500/15 text-sky-300'
                      : 'text-slate-400 hover:bg-slate-800/70 hover:text-slate-100'
                  }`}
                >
                  <span className="flex items-center gap-2.5 truncate">
                    {renderNavIcon(item.id)}
                    {!sidebarCollapsed && <span className="truncate">{item.label}</span>}
                  </span>
                  {!sidebarCollapsed && item.id === 'deployed' && pendingAlertsCount > 0 && (
                    <span className="rounded bg-amber-500/20 px-1.5 py-0.5 font-mono text-[10px] font-bold text-amber-300 tabular-nums">
                      {pendingAlertsCount}
                    </span>
                  )}
                </button>
              );
            })}
          </div>

          <div className="space-y-1 border-t border-slate-800/80 pt-4">
            {!sidebarCollapsed && (
              <div className="px-2.5 pb-1 text-[10px] font-semibold uppercase tracking-wider text-slate-500">
                Desk &amp; Infrastructure
              </div>
            )}
            {PLATFORM_NAV_ITEMS.filter((item) => item.group === 'infra').map((item) => {
              const isActive = activeNav === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  title={item.label}
                  onClick={() => setActiveNav(item.id)}
                  className={`flex w-full items-center justify-between gap-2.5 rounded-lg px-2.5 py-2 text-[13px] font-medium transition-colors ${
                    isActive
                      ? 'bg-sky-500/15 text-sky-300'
                      : 'text-slate-400 hover:bg-slate-800/70 hover:text-slate-100'
                  }`}
                >
                  <span className="flex items-center gap-2.5 truncate">
                    {renderNavIcon(item.id)}
                    {!sidebarCollapsed && <span className="truncate">{item.label}</span>}
                  </span>
                </button>
              );
            })}
          </div>
        </nav>

        {!sidebarCollapsed && (
          <div className="border-t border-slate-800 px-3.5 py-3 text-[11px] text-slate-400">
            <div className="flex items-center justify-between font-mono">
              <span className="text-slate-500">TRADING</span>
              <span className="font-semibold uppercase text-slate-200">{tradingSelection}</span>
            </div>
            <div className="mt-1 flex items-center justify-between font-mono">
              <span className="text-slate-500">DATA FEED</span>
              <span className="font-semibold uppercase text-slate-200">{dataSelection}</span>
            </div>
            <div className="mt-1 flex items-center justify-between font-mono">
              <span className="text-slate-500">BROKERS</span>
              <span className="tabular-nums text-emerald-400">
                {connectedBrokerCount}/{brokers.length || 2} online
              </span>
            </div>
          </div>
        )}
      </aside>

      {/* Main Content Shell */}
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-20 flex h-14 items-center justify-between gap-4 border-b border-slate-800 bg-[#0b1120]/95 px-6 backdrop-blur">
          <div className="flex min-w-0 items-center gap-2.5">
            <span className="truncate text-sm font-semibold text-slate-100">{activeNavMeta.label}</span>
            <span className="hidden text-slate-700 sm:inline">/</span>
            <span className="hidden truncate text-xs text-slate-400 sm:inline">{activeNavMeta.subtitle}</span>
          </div>

          <div className="flex shrink-0 items-center gap-2.5">
            <ApiUsageHeaderPopover
              data={apiUsage.data}
              loading={apiUsage.loading}
              error={apiUsage.error}
              dayResetRemaining={apiUsage.dayResetRemaining}
              onRefresh={() => void apiUsage.refresh(true)}
              onOpenFullView={() => {
                setActiveNav('connections');
                window.setTimeout(() => {
                  document.getElementById('outbound-api-usage')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
                }, 80);
              }}
            />
            {securityStatus && (
              <button
                type="button"
                onClick={() => {
                  setAuthPromptReason('');
                  setAuthModalOpen(true);
                }}
                title={
                  securityStatus.live_trading_enabled
                    ? 'Live broker order routing is enabled (ALGODESK_ENABLE_LIVE_TRADING=true)'
                    : 'Live broker orders are disabled by default (ALGODESK_ENABLE_LIVE_TRADING=false)'
                }
                className={`hidden h-8 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg border px-2.5 text-xs font-semibold sm:inline-flex ${
                  securityStatus.live_trading_enabled
                    ? 'border-emerald-700/70 bg-emerald-950/40 text-emerald-300 hover:border-emerald-400'
                    : 'border-amber-800/70 bg-amber-950/40 text-amber-300 hover:border-amber-500'
                }`}
              >
                {securityStatus.live_trading_enabled ? <Unlock className="h-3 w-3" /> : <Lock className="h-3 w-3" />}
                <span>{securityStatus.live_trading_enabled ? 'Live orders: ENABLED' : 'Live orders: DISABLED'}</span>
              </button>
            )}
            {securityStatus && (
              <button
                type="button"
                onClick={() => {
                  setAuthPromptReason('');
                  setAuthModalOpen(true);
                }}
                title={
                  securityStatus.needs_claim
                    ? 'Set local operator admin passcode'
                    : hasAuthSession
                      ? 'Operator session unlocked (in-memory)'
                      : 'Operator session locked — click to unlock'
                }
                className={`inline-flex h-8 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg border px-2.5 text-xs font-semibold transition-colors ${
                  hasAuthSession
                    ? 'border-emerald-700/70 bg-emerald-950/40 text-emerald-300 hover:border-emerald-400'
                    : securityStatus.auth_enforced
                      ? 'border-sky-700/70 bg-sky-950/40 text-sky-300 hover:border-sky-400'
                      : 'border-slate-700 bg-[#111827] text-slate-300 hover:border-sky-400'
                }`}
              >
                {hasAuthSession ? <Unlock className="h-3.5 w-3.5" /> : <Lock className="h-3.5 w-3.5" />}
                <span className="hidden md:inline">
                  {securityStatus.needs_claim
                    ? 'Set Passcode'
                    : hasAuthSession
                      ? 'Session: unlocked'
                      : 'Session: locked'}
                </span>
              </button>
            )}
            {liveStatus?.kill_switch?.engaged && (
              <button
                type="button"
                onClick={() => setActiveNav('risk')}
                className="inline-flex h-8 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg border border-red-800 bg-red-950/60 px-2.5 text-xs font-semibold text-red-300"
              >
                <ShieldAlert className="h-3.5 w-3.5" />
                Trading HALTED by kill switch
              </button>
            )}
            <button
              type="button"
              onClick={() => {
                void fetchOverview(true);
                void fetchStreakMeta();
                void refreshSecurityStatus();
                void apiUsage.refresh(true);
              }}
              disabled={refreshing}
              className="inline-flex h-9 shrink-0 items-center gap-2 whitespace-nowrap rounded-lg bg-sky-400 px-3.5 text-xs font-semibold text-sky-950 transition-colors hover:bg-sky-300 disabled:opacity-50"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? 'animate-spin' : ''}`} />
              <span>{refreshing ? 'Refreshing' : 'Refresh Status'}</span>
            </button>
          </div>
        </header>

        {activeNav === 'terminal' ? (
          <div className="flex-1">
            <Suspense
              fallback={
                <div className="flex min-h-[320px] items-center justify-center text-xs text-slate-400">
                  Loading Live Terminal...
                </div>
              }
            >
              <LiveTerminal
                onNavigateHome={() => setActiveNav('dashboard')}
                masterSyncBrokers={overview?.master_sync_brokers}
              />
            </Suspense>
          </div>
        ) : (
          <main className="mx-auto flex w-full max-w-[1320px] flex-1 flex-col gap-8 px-6 py-7 pb-16">
            <Suspense
              fallback={
                <div className="flex min-h-[260px] items-center justify-center text-xs text-slate-400">
                  Loading workspace...
                </div>
              }
            >
              {activeNav === 'dashboard' && (
                <PlatformDashboard
                  meta={streakMeta}
                  enabled={canQueryProtectedApi}
                  brokerSummary={{
                    trading: tradingSelection,
                    data: dataSelection,
                    connectedCount: connectedBrokerCount,
                    totalCount: brokers.length,
                  }}
                  onNavigate={(tab) => setActiveNav(tab)}
                  onOpenDiscoverItem={handleOpenDiscoverItem}
                />
              )}

              {!streakMeta &&
                ['discover_strategies', 'create_strategy', 'discover_scanners', 'create_scanner'].includes(activeNav) && (
                  <div className="flex min-h-[260px] flex-col items-center justify-center gap-3 rounded-xl border border-slate-800 bg-[#111827] p-8 text-center text-xs text-slate-400">
                    <p>{streakMetaError || 'Loading strategy & scanner catalog...'}</p>
                    {streakMetaError && (
                      <button type="button" onClick={() => void fetchStreakMeta()} className="rounded-lg bg-sky-400 px-3.5 py-2 font-semibold text-sky-950 hover:bg-sky-300">
                        Retry
                      </button>
                    )}
                  </div>
                )}

              {activeNav === 'discover_strategies' && streakMeta && (
                <DiscoverStrategiesView
                  meta={streakMeta}
                  onRefreshMeta={() => void fetchStreakMeta()}
                  onOpenInCreateStrategy={handleOpenInCreateStrategy}
                  onDeployed={() => {
                    void fetchStreakMeta();
                    setActiveNav('deployed');
                  }}
                  onQuickOrder={(t) => setQuickOrderTarget(t)}
                />
              )}

              {activeNav === 'create_strategy' && streakMeta && (
                <CreateStrategyView
                  meta={streakMeta}
                  draft={strategyDraft}
                  onRefreshMeta={() => void fetchStreakMeta()}
                  onNavigateDiscover={() => setActiveNav('discover_strategies')}
                  onDeployed={() => {
                    void fetchStreakMeta();
                    setActiveNav('deployed');
                  }}
                  onQuickOrder={(t) => setQuickOrderTarget(t)}
                />
              )}

              {activeNav === 'discover_scanners' && streakMeta && (
                <DiscoverScannersView
                  meta={streakMeta}
                  onRefreshMeta={() => void fetchStreakMeta()}
                  onOpenInCreateScanner={handleOpenInCreateScanner}
                  onNavigateAlerts={() => setActiveNav('scanner_alerts')}
                  onQuickOrder={(t) => setQuickOrderTarget(t)}
                  onOpenChart={handleOpenChart}
                />
              )}

              {activeNav === 'create_scanner' && streakMeta && (
                <CreateScannerView
                  meta={streakMeta}
                  draft={scannerDraft}
                  onRefreshMeta={() => void fetchStreakMeta()}
                  onNavigateDiscover={() => setActiveNav('discover_scanners')}
                  onNavigateAlerts={() => setActiveNav('scanner_alerts')}
                  onQuickOrder={(t) => setQuickOrderTarget(t)}
                  onOpenChart={handleOpenChart}
                />
              )}

              {activeNav === 'scanner_alerts' && (
                <ScannerAlertsView
                  meta={streakMeta || undefined}
                  onOpenCreateScanner={(d) => {
                    if (d) setScannerDraft(d);
                    setActiveNav('create_scanner');
                  }}
                  onQuickOrder={(t) => setQuickOrderTarget(t)}
                  onOpenChart={handleOpenChart}
                />
              )}

              {activeNav === 'options' && (
                <OptionsStudio
                  templates={streakMeta?.options_templates || []}
                  initialTemplate={optionsPreset}
                />
              )}

              {activeNav === 'technicals' && <TechnicalsView initialSymbol={technicalsSymbol} />}

              {activeNav === 'deployed' && (
                <DeploymentsConsole
                  hostEnvironment={overview?.host_environment}
                  onGoToStrategies={() => setActiveNav('discover_strategies')}
                  onGoToRisk={() => setActiveNav('risk')}
                />
              )}

              {activeNav === 'baskets' && (
                <BasketsView
                  meta={streakMeta}
                  onRefreshMeta={() => void fetchStreakMeta()}
                  onBacktestBasket={handleBacktestBasket}
                />
              )}

              {activeNav === 'risk' && <RiskLimitsView />}

              {activeNav === 'connections' && (
                <ConnectionsHubView
                  overview={overview}
                  loading={loading}
                  loadError={loadError}
                  tradingSelection={tradingSelection}
                  dataSelection={dataSelection}
                  setTradingSelection={setTradingSelection}
                  setDataSelection={setDataSelection}
                  liveStatus={liveStatus}
                  setLiveStatus={setLiveStatus}
                  securityStatus={securityStatus}
                  hasAuthSession={hasAuthSession}
                  canQueryProtectedApi={canQueryProtectedApi}
                  apiUsage={apiUsage}
                  onRefreshOverview={fetchOverview}
                  onRefreshLiveStatus={fetchLiveStatus}
                  onOpenAuthModal={(reason) => {
                    if (reason) setAuthPromptReason(reason);
                    void refreshSecurityStatus();
                    setAuthModalOpen(true);
                  }}
                  onNavigateTo={navigateTo}
                  onUpdateOverview={setOverview}
                />
              )}
            </Suspense>
          </main>
        )}
      </div>

      <QuickOrderModal
        target={quickOrderTarget}
        tradingBroker={tradingSelection}
        onClose={() => setQuickOrderTarget(null)}
      />

      <AdminAuthModal
        open={authModalOpen}
        securityStatus={securityStatus}
        promptReason={authPromptReason}
        onClose={() => setAuthModalOpen(false)}
        onAuthenticated={handleAuthenticated}
      />
    </div>
  );
}
