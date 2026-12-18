"""
deploy/manager.py
=================
Unified Strategy Deployment Engine: Backtest -> Paper Trade -> Live Trade.

Orchestrator class `DeploymentManager` composed from 5 focused collaborators:
- `DeploymentStore` (`deploy/store.py`) — SQLite persistence, hydration, pagination
- `SignalEngine` (`deploy/signals.py`) — tick-to-candle merging & strategy evaluation
- `PositionBook` (`deploy/positions.py`) — verified fill accounting, MTM, flatten/stop transfer
- `RiskContext` (`deploy/risk_context.py`) — paper & fail-closed live portfolio risk snapshots
- `OrderRouter` (`deploy/order_router.py`) — marketable-LIMIT & protective SL/SL-M lifecycle
- `deploy/reconciliation.py` — OMS, position, paper drift, and startup stop reconciliation
"""

from __future__ import annotations

import logging
import queue
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from backtest.registry import StrategyRegistry, strategy_registry
from backtest.risk_rules import is_intraday_timeframe, parse_hhmm
from broker.base import BrokerBase
from broker.registry import BrokerRegistry, SelectionStore, resolve_default_data_provider
from charges.calculator import infer_segment_and_holding
from config import IST_TZ, config, is_live_trading_enabled
from core.audit import AuditTrail, audit_trail
from core.container import lazy_singleton as _lazy_singleton
from core.feed_manager import HotStandbyFeedManager, feed_manager
from core.historical import (
    HistoricalDataManager,
    historical_data_manager,
    normalize_timeframe,
    resample_ohlcv_rows,
    resolve_base_timeframe,
)
from core.historical.adjustments.corporate_actions import (
    _normalize_adjustment_mode,
    apply_corporate_actions,
    default_adjustment_mode,
)
from core.instruments import InstrumentIndex, instrument_index
from core.preflight import KillSwitchController, kill_switch_controller
from deploy import reconciliation as _reconciliation
from deploy.helpers import (
    RiskInputUnavailableError,
    _TIMEFRAME_MAX_LATENCY_SEC,
    _deterministic_client_order_id,
    _evaluate_quote_freshness,
    _now_ist,
    _quote_age_seconds,
)
from deploy.order_router import OrderRouter
from deploy.positions import PositionBook
from deploy.risk_context import RiskContext
from deploy.signals import SignalEngine
from deploy.store import DeploymentStore
from execution.oms import OrderManagementSystem, PaperExecutionAdapter, oms_manager
from indicators.toolkit import (
    CANONICAL_INDICATOR_BACKEND,
    available_backends,
    build_indicator_backend_manifest,
    compute_min_warmup_bars,
    resolve_indicator_backend,
)
from notifications.telegram import TelegramNotifier, telegram_notifier
from risk.limits import RiskLimitManager, RiskWatchdog, risk_limit_manager, risk_watchdog
from rules.engine import visual_rule_store
from screener.engine import compute_auto_lookback_days

logger = logging.getLogger(__name__)


class DeploymentManager(
    DeploymentStore,
    SignalEngine,
    PositionBook,
    RiskContext,
    OrderRouter,
):
    """
    Orchestrates concurrent Paper Trade & Live Trade strategy deployments by
    composing DeploymentStore, SignalEngine, PositionBook, RiskContext, and OrderRouter.
    """

    def __init__(
        self,
        *,
        db_path: Optional[Path] = None,
        hist_manager: Optional[HistoricalDataManager] = None,
        registry: Optional[StrategyRegistry] = None,
        feed_mgr: Optional[HotStandbyFeedManager] = None,
        instruments: Optional[InstrumentIndex] = None,
        risk_mgr: Optional[RiskLimitManager] = None,
        kill_switch: Optional[KillSwitchController] = None,
        audit: Optional[AuditTrail] = None,
        selection_store: Optional[SelectionStore] = None,
        oms: Optional[OrderManagementSystem] = None,
        broker_resolver: Optional[Callable[[str], BrokerBase]] = None,
        watchdog: Optional[RiskWatchdog] = None,
        notifier: Optional[TelegramNotifier] = None,
        require_live_env_lock: bool = True,
    ) -> None:
        self._db_path = db_path or (config.DATA_DIR / "deployments.db")
        self._hist = hist_manager or historical_data_manager
        self._registry = registry or strategy_registry
        self._feed = feed_mgr or feed_manager
        self._instruments = instruments or instrument_index
        self._risk = risk_mgr or risk_limit_manager
        self._kill_switch = kill_switch or kill_switch_controller
        self._audit = audit or (
            AuditTrail(db_path=self._db_path.parent / "audit_chain.db")
            if db_path is not None
            else audit_trail
        )
        self._selections = selection_store or SelectionStore()
        self._oms = oms or (
            OrderManagementSystem(db_path=self._db_path.parent / "oms.db", audit=self._audit)
            if db_path is not None
            else oms_manager
        )
        self._broker_resolver = broker_resolver or BrokerRegistry.get
        self._watchdog = watchdog or risk_watchdog
        self._notifier = notifier or telegram_notifier
        self._require_live_env_lock = require_live_env_lock
        self._paper_adapter = PaperExecutionAdapter(profile="realistic_spread")

        self._lock = threading.RLock()
        self._listeners: Set[queue.Queue] = set()
        self._runtime: Dict[str, Dict[str, Any]] = {}  # deployment_id -> live state & threads
        self.store: DeploymentStore = self
        self.signals: SignalEngine = self
        self.positions: PositionBook = self
        self.risk_context: RiskContext = self
        self.order_router: OrderRouter = self
        self._init_db()
        self._load_persisted_into_memory()
        try:
            self._kill_switch.register_engage_handler(self.on_kill_switch_engaged)
        except Exception as exc:
            logger.debug("Kill-switch engage handler registration skipped: %s", exc)

    # ── SQLite Persistence ───────────────────────────────────────────────


    def register_listener(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=32)
        with self._lock:
            self._listeners.add(q)
        return q

    def unregister_listener(self, q: queue.Queue) -> None:
        with self._lock:
            self._listeners.discard(q)

    def _broadcast(self, event_type: str, extra: Optional[Dict[str, Any]] = None) -> None:
        snapshot = self.list_deployments()
        msg = {"type": event_type, **snapshot, **(extra or {})}
        with self._lock:
            listeners = list(self._listeners)
        for q in listeners:
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                q.put_nowait(msg)
            except Exception:
                pass

    # ── Strategy & Instrument Helpers ────────────────────────────────────


    def _refresh_deploy_ws_scope(self) -> None:
        """Keep the shared broker WebSocket subscribed to all RUNNING / PAUSED_PROTECTING deployments."""
        subs: List[Dict[str, str]] = []
        seen: set[str] = set()
        with self._lock:
            for rt in self._runtime.values():
                if rt["status"] not in {"RUNNING", "WARMING_UP", "PAUSED_PROTECTING"}:
                    continue
                exch = rt["exchange"]
                ikeys = rt.get("instrument_keys") or {}
                for sym in rt["spec"].get("symbols") or []:
                    sk = f"{exch}:{sym}"
                    if sk in seen:
                        continue
                    seen.add(sk)
                    subs.append(
                        {
                            "symbol": sym,
                            "exchange": exch,
                            "instrument_type": "EQUITY",
                            "instrument_key": ikeys.get(sym, ""),
                        }
                    )
        try:
            if subs:
                provider = str(self._selections.load().get("data_connection") or config.ACTIVE_DATA_CONNECTION or "upstox")
                self._feed.ensure_deploy_ws(provider, subs)
            else:
                self._feed.release_deploy_ws()
        except Exception:
            pass

    # ── Deployment Lifecycle ─────────────────────────────────────────────

    def deploy(
        self,
        *,
        name: Optional[str] = None,
        exec_mode: str = "paper",
        strategy_id: str = "ema_crossover",
        rule_def: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        symbols: Optional[List[str]] = None,
        exchange: str = "NSE",
        timeframe: str = "1day",
        initial_capital: float = 500000.0,
        allocation_mode: str = "shared_pool",
        capital_per_trade: Optional[float] = None,
        max_open_positions: int = 5,
        risk_per_trade_pct: float = 1.5,
        stop_loss_pct: float = 3.0,
        take_profit_pct: float = 7.0,
        trailing_sl_pct: float = 0.0,
        trail_trigger_pct: float = 0.0,
        trail_step_pct: float = 0.0,
        intraday_square_off_time: Optional[str] = None,
        short_intraday_only: bool = True,
        charges_profile: str = "zerodha",
        segment: Optional[str] = None,
        charges_overrides: Optional[Dict[str, Any]] = None,
        product: Optional[str] = None,
        evaluation_mode: str = "completed_bar",
        side: str = "BUY",
        provider: Optional[str] = None,
        adjustment_mode: Optional[str] = None,
        poll_interval_sec: float = 2.0,
        max_quote_age_sec: float = 30.0,
        backtest_run_id: Optional[str] = None,
        indicator_backend: Optional[str] = None,
        backtest_indicator_backend: Optional[str] = None,
        enforce_min_warmup: bool = True,
        start_worker: bool = True,
        hist_fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        live_fetcher: Optional[Callable[[List[str]], Dict[str, Dict[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        mode = (exec_mode or "paper").strip().lower()
        if mode not in {"paper", "live_alert", "live_auto"}:
            raise ValueError("exec_mode must be 'paper', 'live_alert', or 'live_auto'.")
        if mode == "live_auto" and self._require_live_env_lock and not is_live_trading_enabled():
            raise PermissionError(
                "Live trading is locked by default (ALGODESK_ENABLE_LIVE_TRADING=false). "
                "Use 'paper' or 'live_alert' mode, or set ALGODESK_ENABLE_LIVE_TRADING=true in server .env."
            )

        eval_mode = (evaluation_mode or "completed_bar").strip().lower()
        if eval_mode not in {"completed_bar", "intrabar"}:
            eval_mode = "completed_bar"

        clean_syms: List[str] = []
        seen: set[str] = set()
        for raw in symbols or ["RELIANCE"]:
            s = str(raw or "").strip().upper()
            if s and s not in seen:
                seen.add(s)
                clean_syms.append(s)
        if not clean_syms:
            raise ValueError("At least one symbol is required to deploy.")

        clean_exch = (exchange or "NSE").strip().upper()
        tf = normalize_timeframe(timeframe)
        cap = max(5000.0, float(initial_capital or 500000.0))
        eff_max_slots = max(1, min(len(clean_syms), int(max_open_positions or 5)))
        eff_cpt = (
            max(1000.0, float(capital_per_trade))
            if capital_per_trade is not None and float(capital_per_trade) > 0
            else None
        )
        clean_sq_time = str(intraday_square_off_time or "").strip()
        if clean_sq_time and parse_hhmm(clean_sq_time) is None:
            clean_sq_time = ""

        # Resolve & enforce strict backtest-vs-deployment indicator backend equality (N-02)
        inferred_bt_backend = str(backtest_indicator_backend or "").strip().lower()
        if not inferred_bt_backend and backtest_run_id:
            try:
                from backtest.portfolio import portfolio_backtest_engine

                bt_run = portfolio_backtest_engine.get_run(str(backtest_run_id))
                if isinstance(bt_run, dict):
                    bt_manifest = bt_run.get("reproducibility_manifest") or {}
                    inferred_bt_backend = str(
                        bt_run.get("indicator_backend")
                        or bt_manifest.get("indicator_backend")
                        or (bt_run.get("deploy_spec") or {}).get("indicator_backend")
                        or ""
                    ).strip().lower()
            except Exception:
                inferred_bt_backend = ""

        bt_backend_resolved: Optional[str] = None
        if inferred_bt_backend:
            bt_backend_resolved, _, _ = resolve_indicator_backend(
                inferred_bt_backend, strict_opt_in=False
            )
            # Preserve explicit external backend name even if uninstalled so mismatch check catches it
            if inferred_bt_backend in {"talib", "pandas_ta", "ta"}:
                bt_backend_resolved = inferred_bt_backend

        requested_dep_backend = (
            indicator_backend
            if (indicator_backend is not None and str(indicator_backend).strip() != "")
            else (bt_backend_resolved or CANONICAL_INDICATOR_BACKEND)
        )
        resolved_dep_backend, req_dep_backend, _ = resolve_indicator_backend(
            requested_dep_backend, strict_opt_in=True
        )
        if bt_backend_resolved and resolved_dep_backend != bt_backend_resolved:
            raise ValueError(
                f"Indicator backend mismatch: backtest used '{bt_backend_resolved}' but deployment requested "
                f"'{resolved_dep_backend}'. Backtest and deployment must use the exact same indicator backend."
            )

        eff_seg: Optional[str] = None
        eff_prod: Optional[str] = None
        for sym_chk in clean_syms:
            try:
                c_probe = self._instruments.get_contract(sym_chk, exchange=clean_exch)
                c_seg_u = str(getattr(c_probe, "segment", "") or "").upper()
                c_it_u = str(getattr(c_probe, "instrument_type", "") or "").upper()
            except Exception:
                c_seg_u = ""
                c_it_u = ""
            sym_seg, sym_prod = infer_segment_and_holding(
                tf,
                segment=segment,
                holding_type=product,
                symbol=sym_chk,
                exchange=clean_exch,
                instrument_type=c_it_u or None,
                contract_segment=c_seg_u or None,
            )
            if eff_seg is None:
                eff_seg, eff_prod = sym_seg, sym_prod
            elif sym_seg != eff_seg:
                eff_seg = eff_seg  # Mixed-contract deployment falls back to per-symbol resolution at cost time

        spec = {
            "backtest_run_id": backtest_run_id or "",
            "strategy_id": strategy_id,
            "rule_def": rule_def,
            "params": dict(params or {}),
            "symbols": clean_syms,
            "exchange": clean_exch,
            "timeframe": tf,
            "allocation_mode": allocation_mode or "shared_pool",
            "capital_per_trade": eff_cpt,
            "max_open_positions": eff_max_slots,
            "risk_per_trade_pct": max(0.1, float(risk_per_trade_pct or 1.5)),
            "stop_loss_pct": max(0.0, float(stop_loss_pct or 0.0)),
            "take_profit_pct": max(0.0, float(take_profit_pct or 0.0)),
            "trailing_sl_pct": max(0.0, float(trailing_sl_pct or 0.0)),
            "trail_trigger_pct": max(0.0, float(trail_trigger_pct or 0.0)),
            "trail_step_pct": max(0.0, float(trail_step_pct or 0.0)),
            "intraday_square_off_time": clean_sq_time or None,
            "short_intraday_only": bool(short_intraday_only),
            "charges_profile": charges_profile or "zerodha",
            "segment": eff_seg or "equity_intraday",
            "charges_overrides": dict(charges_overrides or {}),
            "product": (eff_prod or "MIS").strip().upper(),
            "evaluation_mode": eval_mode,
            "side": (side or "BUY").strip().upper(),
            "provider": resolve_default_data_provider(
                provider,
                selection_store=self._selections,
                require_realtime=(mode == "live_auto"),
            ),
            "adjustment_mode": _normalize_adjustment_mode(adjustment_mode) if adjustment_mode else None,
            "poll_interval_sec": max(1.0, min(30.0, float(poll_interval_sec or 2.0))),
            "max_quote_age_sec": max(1.0, float(max_quote_age_sec or 30.0)),
            "indicator_backend": resolved_dep_backend,
            "indicator_backend_requested": req_dep_backend,
            "backtest_indicator_backend": bt_backend_resolved or resolved_dep_backend,
            "enforce_min_warmup": bool(enforce_min_warmup),
        }

        strat_inst, strat_mode = self._build_strategy(spec)
        spec["params"] = strat_inst.resolve_params(spec["params"])
        spec["strategy_id"] = strat_inst.id
        spec["strategy_name"] = strat_inst.name
        req_bars = int(strat_inst.required_bars(spec["params"])) if hasattr(strat_inst, "required_bars") else 0
        min_warmup_bars = (
            compute_min_warmup_bars(
                params=spec["params"],
                rule_def=spec.get("rule_def"),
                required_bars=req_bars,
            )
            if enforce_min_warmup
            else 0
        )
        dep_backend_manifest = build_indicator_backend_manifest(
            requested=req_dep_backend,
            resolved=resolved_dep_backend,
            warmup_bars_enforced=min_warmup_bars,
        )
        spec["warmup_bars_enforced"] = min_warmup_bars
        spec["indicator_library_versions"] = dep_backend_manifest["library_versions"]
        spec["ta_backends"] = dep_backend_manifest["ta_backends"]

        did = f"dep-{uuid.uuid4().hex[:8]}"
        disp_name = (name or "").strip() or f"{strat_inst.name} ({mode.replace('_', ' ').upper()})"
        now = _now_ist()

        trading_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
        if mode == "live_auto":
            for sym in spec["symbols"]:
                self._instruments.get_contract(
                    sym,
                    exchange=clean_exch,
                    require_verified_derivative=True,
                    broker_id=trading_broker,
                )
        pre_keys = self._preresolve_keys(spec["symbols"], clean_exch, trading_broker)
        spec["resolved_instrument_keys"] = dict(pre_keys)

        rt: Dict[str, Any] = {
            "id": did,
            "name": disp_name,
            "exec_mode": mode,
            "status": "WARMING_UP" if start_worker else "RUNNING",
            "strategy_id": strat_inst.id,
            "strategy_mode": strat_mode,
            "exchange": clean_exch,
            "timeframe": tf,
            "initial_capital": round(cap, 2),
            "cash": round(cap, 2),
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "total_charges": 0.0,
            "spec": spec,
            "positions": {},
            "sym_state": {},
            "instrument_keys": pre_keys,
            "last_note": f"Deployed ({len(spec['symbols'])} symbols). Warming up historical indicators...",
            "error_count": 0,
            "last_error": "",
            "stale_alerted_syms": set(),
            "created_at_ist": now,
            "updated_at_ist": now,
            "stop_event": threading.Event(),
            "thread": None,
        }

        with self._lock:
            self._runtime[did] = rt
            self._persist_deployment_locked(rt)

        self._audit.log(
            event_type="STRATEGY_DEPLOYED",
            actor="operator",
            payload={
                "deployment_id": did,
                "name": disp_name,
                "exec_mode": mode,
                "strategy_id": strat_inst.id,
                "strategy_mode": strat_mode,
                "symbols": spec["symbols"],
                "capital": round(cap, 2),
            },
        )

        if start_worker:
            self._start_worker(did, hist_fetcher=hist_fetcher, live_fetcher=live_fetcher)

        self._broadcast("deployments:update")
        return self.get_deployment(did)

    def _start_worker(
        self,
        did: str,
        *,
        hist_fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        live_fetcher: Optional[Callable[[List[str]], Dict[str, Dict[str, Any]]]] = None,
    ) -> None:
        with self._lock:
            rt = self._runtime.get(did)
            if not rt:
                return
            rt["stop_event"] = threading.Event()
            stop_ev = rt["stop_event"]
            th = threading.Thread(
                target=self._worker_loop,
                args=(did, stop_ev, hist_fetcher, live_fetcher),
                name=f"algodesk-deploy-{did}",
                daemon=True,
            )
            rt["thread"] = th
            th.start()

    def _worker_loop(
        self,
        did: str,
        stop_ev: threading.Event,
        hist_fetcher: Optional[Callable[..., List[Dict[str, Any]]]],
        live_fetcher: Optional[Callable[[List[str]], Dict[str, Dict[str, Any]]]],
    ) -> None:
        with self._lock:
            rt = self._runtime.get(did)
            if not rt:
                return
            spec = dict(rt["spec"])
            syms = list(spec["symbols"])
            tf = rt["timeframe"]
            exch = rt["exchange"]
            mode = rt["exec_mode"]
            provider = resolve_default_data_provider(
                spec.get("provider"),
                selection_store=self._selections,
                require_realtime=(mode == "live_auto"),
            )
            interval = float(spec.get("poll_interval_sec") or 2.0)

        # 1) Historical Warmup (0 REST API calls when Nifty 500 WS hub covers symbol)
        now_ist_dt = datetime.now(tz=IST_TZ)
        today_ist = now_ist_dt.date()
        to_date = today_ist.isoformat()
        target_warmup_bars = max(220, int(spec.get("warmup_bars_enforced") or 0) + 40)
        lookback_days = compute_auto_lookback_days(target_warmup_bars, tf)
        from_date = (today_ist - timedelta(days=lookback_days)).isoformat()
        base_tf = resolve_base_timeframe(tf)

        warmed = 0
        warmup_errors: List[str] = []
        for sym in syms:
            if stop_ev.is_set():
                return
            try:
                eff_adj = (
                    _normalize_adjustment_mode(spec.get("adjustment_mode"))
                    if spec.get("adjustment_mode")
                    else default_adjustment_mode(sym, exch, tf)
                )
                bars: List[Dict[str, Any]] = []
                ws_covered = False
                if hist_fetcher is None:
                    try:
                        from core.intraday_ws_hub import intraday_ws_hub

                        if intraday_ws_hub.is_symbol_live_covered(sym, exch, provider):
                            ws_covered = True
                            intraday_ws_hub.flush_dirty_bars([sym])
                            if base_tf == "1minute":
                                rec_1m = self._hist.get_records(
                                    symbol=sym,
                                    exchange=exch,
                                    timeframe="1minute",
                                    from_date=None,
                                    to_date=to_date,
                                    view="full",
                                    provider=provider,
                                    adjustment_mode=eff_adj,
                                )
                                hist_1m_rows = list(rec_1m.get("rows", []))
                                if not hist_1m_rows and eff_adj != "raw":
                                    rec_1m_raw = self._hist.get_records(
                                        symbol=sym,
                                        exchange=exch,
                                        timeframe="1minute",
                                        from_date=None,
                                        to_date=to_date,
                                        view="full",
                                        provider=provider,
                                        adjustment_mode="raw",
                                    )
                                    hist_1m_rows = list(rec_1m_raw.get("rows", []))
                                    if hist_1m_rows and hasattr(self._hist, "list_corporate_actions"):
                                        actions = self._hist.list_corporate_actions(sym, exch)
                                        if actions:
                                            hist_1m_rows = apply_corporate_actions(hist_1m_rows, actions, eff_adj)
                                raw_1m = intraday_ws_hub.merge_today_1m_bars(
                                    hist_1m_rows,
                                    sym,
                                    include_forming=False,
                                )
                                bars = (
                                    resample_ohlcv_rows(
                                        raw_1m,
                                        tf,
                                        exchange=exch,
                                        drop_incomplete=True,
                                        as_of_ist=now_ist_dt,
                                    )
                                    if tf != "1minute"
                                    else raw_1m
                                )
                            else:
                                rec_1d = self._hist.get_records(
                                    symbol=sym,
                                    exchange=exch,
                                    timeframe="1day",
                                    from_date=None,
                                    to_date=to_date,
                                    view="full",
                                    provider=provider,
                                    adjustment_mode=eff_adj,
                                )
                                rows_1d = list(rec_1d.get("rows", []))
                                rec_1m_today = self._hist.get_records(
                                    symbol=sym,
                                    exchange=exch,
                                    timeframe="1minute",
                                    from_date=to_date,
                                    to_date=to_date,
                                    view="full",
                                    provider=provider,
                                    adjustment_mode=eff_adj,
                                )
                                today_1d_rows = list(rec_1m_today.get("rows", []))
                                if not today_1d_rows and eff_adj != "raw":
                                    today_1d_rows = list(
                                        self._hist.get_records(
                                            symbol=sym,
                                            exchange=exch,
                                            timeframe="1minute",
                                            from_date=to_date,
                                            to_date=to_date,
                                            view="full",
                                            provider=provider,
                                            adjustment_mode="raw",
                                        ).get("rows", [])
                                    )
                                today_1d = intraday_ws_hub.synthesize_today_1d_bar(sym, today_1d_rows)
                                if today_1d is not None:
                                    by_td = {str(r.get("trade_date") or str(r.get("ts_ist", ""))[:10])[:10]: r for r in rows_1d}
                                    by_td[to_date] = today_1d
                                    rows_1d = [by_td[k] for k in sorted(by_td.keys())]
                                bars = (
                                    resample_ohlcv_rows(
                                        rows_1d,
                                        tf,
                                        exchange=exch,
                                        drop_incomplete=True,
                                        as_of_ist=now_ist_dt,
                                    )
                                    if tf != "1day"
                                    else rows_1d
                                )
                    except Exception:
                        ws_covered = False

                if not ws_covered:
                    dl_meta = self._hist.download(
                        symbol=sym,
                        exchange=exch,
                        timeframe=tf,
                        from_date=from_date,
                        to_date=to_date,
                        provider=provider,
                        adjustment_mode=eff_adj,
                        fetcher=hist_fetcher,
                        refresh_today_intraday=(hist_fetcher is None),
                    )
                    rec = self._hist.get_records(
                        symbol=dl_meta["symbol"],
                        exchange=dl_meta["exchange"],
                        timeframe=dl_meta["timeframe"],
                        from_date=None,
                        to_date=to_date,
                        view="full",
                        provider=dl_meta.get("provider") or provider,
                        adjustment_mode=str(dl_meta.get("adjustment_mode") or eff_adj),
                    )
                    bars = rec.get("rows", [])
                    while tf != base_tf and len(bars) > 1 and bars[-1].get("is_complete") is False:
                        bars.pop()
                if bars:
                    with self._lock:
                        rt["sym_state"][sym] = {
                            "base_bars": list(bars),
                            "forming_bar": None,
                            "last_ltp": float(bars[-1]["close"]),
                            "last_sig_key": "",
                        }
                    warmed += 1
                else:
                    warmup_errors.append(f"{sym}: empty historical series")
            except Exception as exc:
                err_txt = f"{sym}: {exc.__class__.__name__}: {exc}"
                warmup_errors.append(err_txt)
                logger.error("Deployment %s warmup failed for %s: %s", did, sym, exc)

        if stop_ev.is_set():
            return

        if warmed == 0:
            err_summary = "; ".join(warmup_errors[:3]) or "No historical bars available."
            with self._lock:
                rt["status"] = "ERROR"
                rt["error_count"] = int(rt.get("error_count") or 0) + max(1, len(warmup_errors))
                rt["last_error"] = f"Warmup failed: {err_summary}"
                rt["last_note"] = f"Warmup FAILED (0/{len(syms)} symbols): {err_summary}"
                self._persist_deployment_locked(rt)
            self._audit.log(
                event_type="DEPLOYMENT_WARMUP_FAILED",
                actor="deploy_engine",
                payload={"deployment_id": did, "symbols": syms, "errors": warmup_errors[:5]},
            )
            try:
                self._notifier.notify_event(
                    "DEPLOYMENT_ERROR",
                    f"Deployment {rt['name']} Warmup FAILED — Refused to Start",
                    [f"Symbols: {', '.join(syms[:5])}", f"Error: {err_summary}"],
                )
            except Exception:
                pass
            self._broadcast("deployments:update")
            return

        with self._lock:
            rt["status"] = "RUNNING"
            if warmup_errors:
                rt["error_count"] = int(rt.get("error_count") or 0) + len(warmup_errors)
                rt["last_error"] = warmup_errors[-1]
            rt["last_note"] = f"Live ({warmed}/{len(syms)} symbols warmed). Streaming via {provider.upper()}."
            self._persist_deployment_locked(rt)
        self._refresh_deploy_ws_scope()
        self._broadcast("deployments:update")

        # 2) Live Inspection Loop (reads from shared Broker WS cache first, zero REST polling when live)
        while not stop_ev.is_set():
            with self._lock:
                cur_status = rt["status"]
            if cur_status not in {"RUNNING", "PAUSED_PROTECTING"}:
                break
            try:
                ws_feed_age_sec: Optional[float] = None
                feed_trusted_source: Optional[str] = None
                feed_healthy: Optional[bool] = None
                if live_fetcher is not None:
                    quotes = live_fetcher(syms) or {}
                else:
                    res = self._feed.fetch_live_quotes_for(
                        syms,
                        exchange=exch,
                        provider=provider,
                        ws_scope="deploy",
                    )
                    quotes = res.get("quotes") or {} if res.get("ok") else {}
                    transport_str = str(res.get("transport") or "").strip().lower()
                    feed_trusted_source = (
                        str(res.get("trusted_source") or res.get("active_feed") or "").strip().lower() or None
                    )
                    feed_healthy = (
                        bool(res.get("ok"))
                        and (transport_str != "rest_rate_limited_cache")
                        and (transport_str != "broker_websocket" or bool(res.get("ws_connected", False)))
                    )
                    if res.get("feed_healthy") is False:
                        feed_healthy = False
                    if res.get("ok") and res.get("transport") == "broker_websocket" and res.get("ws_connected"):
                        raw_ws_age = res.get("ws_last_tick_age_sec")
                        if raw_ws_age is not None:
                            ws_feed_age_sec = float(raw_ws_age)
                if quotes:
                    self.process_ticks(
                        did,
                        quotes,
                        ws_feed_age_sec=ws_feed_age_sec,
                        trusted_source=feed_trusted_source,
                        feed_healthy=feed_healthy,
                    )
                else:
                    self._check_intraday_squareoff(did)
            except Exception as exc:
                logger.error("Deployment %s tick loop error: %s", did, exc)
                with self._lock:
                    rt["error_count"] = int(rt.get("error_count") or 0) + 1
                    rt["last_error"] = f"Tick loop error: {exc.__class__.__name__}: {exc}"
            stop_ev.wait(interval)

    # ── Signal & Execution Evaluation ────────────────────────────────────


    def trigger_manual_signal(
        self,
        deployment_id: str,
        *,
        symbol: str,
        side: str,
        price: float,
        qty: Optional[int] = None,
        reason: str = "SIGNAL_TRIGGER",
        client_order_id: str = "",
    ) -> Dict[str, Any]:
        """Deterministic signal trigger (useful for testing & manual simulation)."""
        sym_u = symbol.strip().upper()
        side_u = side.strip().upper()
        with self._lock:
            rt = self._runtime.get(deployment_id)
            if not rt:
                raise ValueError(f"Deployment '{deployment_id}' not found.")
            if rt["status"] != "RUNNING":
                raise ValueError(f"Deployment '{deployment_id}' is {rt['status']}, not RUNNING.")
            eff_qty = int(qty) if (qty and int(qty) > 0) else (
                abs(int(rt["positions"][sym_u]["qty"]))
                if (side_u in {"SELL", "COVER"} and sym_u in rt["positions"])
                else max(1, self._compute_order_qty(rt, price))
            )
            ev = self._handle_signal_locked(
                rt, sym_u, side_u, eff_qty, float(price), reason, client_order_id=client_order_id
            )
            unreal = sum((float(p["last_price"]) - float(p["entry_price"])) * int(p["qty"]) for p in rt["positions"].values())
            rt["unrealized_pnl"] = round(unreal, 2)
            self._persist_deployment_locked(rt)
        self._broadcast("deployments:update")
        return ev or {"ok": False}


    def has_live_trading_activity(self) -> bool:
        """
        Return True only when at least one non-paper (live) deployment is RUNNING,
        holds an open live position, or has an active non-terminal live OMS order.
        Used by RiskWatchdog to stay in zero-API idle standby when no live trading is active.
        """
        with self._lock:
            for rt in self._runtime.values():
                if rt.get("exec_mode") != "paper" and (
                    rt.get("status") in {"RUNNING", "PAUSED_PROTECTING"} or bool(rt.get("positions"))
                ):
                    return True
        try:
            active_orders = self._oms.list_orders(active_only=True, limit=None)
            if any(str(o.get("exec_mode") or "").lower() != "paper" for o in active_orders):
                return True
        except Exception:
            pass
        return False

    def reconcile_orders(
        self,
        *,
        deployment_id: Optional[str] = None,
        broker_adapter: Optional[BrokerBase] = None,
        check_protective_stops: bool = False,
        auto_place_missing_stop: bool = True,
        auto_squareoff_unprotected: bool = False,
    ) -> Dict[str, Any]:
        return _reconciliation.reconcile_orders(
            self,
            deployment_id=deployment_id,
            broker_adapter=broker_adapter,
            check_protective_stops=check_protective_stops,
            auto_place_missing_stop=auto_place_missing_stop,
            auto_squareoff_unprotected=auto_squareoff_unprotected,
        )

    def reconcile_protective_stops_on_startup(
        self,
        *,
        deployment_id: Optional[str] = None,
        broker_adapter: Optional[BrokerBase] = None,
        auto_place_missing_stop: bool = True,
        auto_squareoff_unprotected: bool = False,
        squareoff_on_stop_failure: bool = False,
    ) -> Dict[str, Any]:
        return _reconciliation.reconcile_protective_stops_on_startup(
            self,
            deployment_id=deployment_id,
            broker_adapter=broker_adapter,
            auto_place_missing_stop=auto_place_missing_stop,
            auto_squareoff_unprotected=auto_squareoff_unprotected,
            squareoff_on_stop_failure=squareoff_on_stop_failure,
        )

    def generate_paper_drift_report(
        self,
        *,
        deployment_id: Optional[str] = None,
        date_ist: Optional[str] = None,
    ) -> Dict[str, Any]:
        return _reconciliation.generate_paper_drift_report(
            self,
            deployment_id=deployment_id,
            date_ist=date_ist,
        )

    def reconcile_positions(
        self,
        *,
        deployment_id: Optional[str] = None,
        broker_adapter: Optional[BrokerBase] = None,
        notifier: Optional[Any] = None,
        isolate_external_positions: bool = False,
    ) -> Dict[str, Any]:
        return _reconciliation.reconcile_positions(
            self,
            deployment_id=deployment_id,
            broker_adapter=broker_adapter,
            notifier=notifier,
            isolate_external_positions=isolate_external_positions,
        )

    def reconcile_startup(self, *, broker_adapter: Optional[BrokerBase] = None) -> Dict[str, Any]:
        return _reconciliation.reconcile_startup(self, broker_adapter=broker_adapter)


    # ── OMS Order Cancellation & Kill-Switch Emergency Handler ───────────


    def control(
        self,
        deployment_id: str,
        action: str,
        *,
        pause_mode: Optional[str] = None,
        flatten_on_pause: bool = False,
        transfer_to_broker_stops: bool = False,
        broker_adapter: Optional[BrokerBase] = None,
    ) -> Dict[str, Any]:
        act = (action or "").strip().lower()
        with self._lock:
            rt = self._runtime.get(deployment_id)
            if not rt:
                raise ValueError(f"Deployment '{deployment_id}' not found.")

            if act == "pause":
                # 1) Always cancel open entry working orders (BUY / SHORT) via OMS
                try:
                    adapter = self._adapter_for_mode(rt["exec_mode"], broker_adapter=broker_adapter)
                    for entry_side in ("BUY", "SHORT"):
                        self._oms.cancel_all(
                            adapter,
                            deployment_id=deployment_id,
                            side=entry_side,
                            reason="Deployment paused by operator",
                            actor="operator",
                        )
                except Exception as exc:
                    logger.warning("Pause entry-order cancel note for %s: %s", deployment_id, exc)

                eff_pause_mode = (pause_mode or "").strip().lower()
                if flatten_on_pause or eff_pause_mode == "flatten":
                    eff_pause_mode = "flatten"
                elif transfer_to_broker_stops or eff_pause_mode in {"broker_stops", "transfer_stops"}:
                    eff_pause_mode = "broker_stops"
                else:
                    eff_pause_mode = "protect_only"

                if not rt["positions"]:
                    rt["stop_event"].set()
                    rt["status"] = "PAUSED"
                    rt["protection_mode"] = "flat"
                    rt["last_note"] = "Paused by operator (no open positions; working entry orders cancelled)."
                elif eff_pause_mode == "flatten":
                    fl_cnt, fl_errs = self._flatten_deployment_positions_locked(
                        rt,
                        reason="OPERATOR_PAUSE_FLATTEN",
                        broker_adapter=broker_adapter,
                    )
                    if not rt["positions"] and not fl_errs:
                        rt["stop_event"].set()
                        rt["status"] = "PAUSED"
                        rt["protection_mode"] = "flattened"
                        rt["last_note"] = f"Paused & flattened by operator ({fl_cnt} position(s) closed)."
                    else:
                        # Keep protection active until pending live flatten orders confirm flat
                        rt["status"] = "PAUSED_PROTECTING"
                        rt["protection_mode"] = "flattening"
                        rt["last_note"] = (
                            f"Pause flatten submitted ({fl_cnt} order(s)); keeping protection active until flat"
                            + (f" (errors: {'; '.join(fl_errs)})" if fl_errs else ".")
                        )
                elif eff_pause_mode == "broker_stops":
                    ok_stops, placed_stops, stop_errs = self._transfer_positions_to_broker_stops_locked(
                        rt,
                        broker_adapter=broker_adapter,
                    )
                    if ok_stops:
                        rt["stop_event"].set()
                        rt["status"] = "PAUSED"
                        rt["protection_mode"] = "broker_stops"
                        rt["last_note"] = (
                            f"Paused by operator; {len(placed_stops)} open position(s) transferred to broker-side SL-M stops."
                        )
                    else:
                        # Refuse to stop tick monitoring without confirmed broker-side stops!
                        rt["status"] = "PAUSED_PROTECTING"
                        rt["protection_mode"] = "tick_sl_tp"
                        rt["last_note"] = (
                            f"Broker-side stop transfer failed ({'; '.join(stop_errs)}); keeping tick-driven SL/TP active."
                        )
                        self._persist_deployment_locked(rt)
                        self._refresh_deploy_ws_scope()
                        self._broadcast("deployments:update")
                        raise ValueError(
                            f"Failed to transfer all positions to broker-side stops ({'; '.join(stop_errs)}). "
                            "Keeping deployment in PAUSED_PROTECTING so positions remain monitored."
                        )
                else:
                    # DEFAULT SAFE PAUSE: DO NOT set stop_event while positions are open!
                    # Block all new entries, keep tick-driven SL/TP/TSL/square-off active.
                    rt["status"] = "PAUSED_PROTECTING"
                    rt["protection_mode"] = "tick_sl_tp"
                    rt["last_note"] = (
                        f"Paused (Protect-Only): new entries blocked; tick-driven SL/TP/TSL monitoring "
                        f"remains active for {len(rt['positions'])} open position(s)."
                    )
                self._persist_deployment_locked(rt)
            elif act == "resume":
                if rt["status"] == "STOPPED":
                    raise ValueError("Stopped deployments cannot be resumed; deploy a fresh instance.")
                worker_alive = bool(rt.get("thread") is not None and rt["thread"].is_alive() and not rt["stop_event"].is_set())
                if rt["status"] == "PAUSED_PROTECTING" and worker_alive:
                    rt["status"] = "RUNNING"
                    rt["protection_mode"] = "running"
                    rt["last_note"] = "Resumed from protect-only pause; new entries re-enabled."
                    self._persist_deployment_locked(rt)
                else:
                    rt["status"] = "WARMING_UP"
                    rt["protection_mode"] = "running"
                    rt["last_note"] = "Resuming strategy stream..."
                    self._persist_deployment_locked(rt)
                    self._start_worker(deployment_id)
            elif act == "square_off":
                self._flatten_deployment_positions_locked(
                    rt,
                    reason="OPERATOR_SQUARE_OFF",
                    broker_adapter=broker_adapter,
                )
                if rt["status"] == "PAUSED_PROTECTING" and not rt["positions"]:
                    rt["status"] = "PAUSED"
                    rt["protection_mode"] = "flat"
                    rt["stop_event"].set()
                rt["last_note"] = "Square-off processed."
                self._persist_deployment_locked(rt)
            elif act == "cancel_orders":
                adapter = self._adapter_for_mode(rt["exec_mode"], broker_adapter=broker_adapter)
                c_res = self._oms.cancel_all(
                    adapter,
                    deployment_id=deployment_id,
                    reason="Operator cancelled deployment working orders",
                    actor="operator",
                )
                rt["last_note"] = (
                    f"Cancelled {c_res.get('cancelled_orders', 0)} working order(s) "
                    f"({c_res.get('cancelled_slices', 0)} slice(s))."
                )
                self._persist_deployment_locked(rt)
            elif act == "stop":
                try:
                    adapter = self._adapter_for_mode(rt["exec_mode"], broker_adapter=broker_adapter)
                    self._oms.cancel_all(
                        adapter,
                        deployment_id=deployment_id,
                        reason="Deployment stopped by operator",
                        actor="operator",
                    )
                except Exception as exc:
                    logger.warning("Stop order cancel note for %s: %s", deployment_id, exc)
                if flatten_on_pause or (pause_mode or "").strip().lower() == "flatten":
                    self._flatten_deployment_positions_locked(
                        rt,
                        reason="OPERATOR_STOP_FLATTEN",
                        broker_adapter=broker_adapter,
                    )
                rt["stop_event"].set()
                rt["status"] = "STOPPED"
                rt["protection_mode"] = "stopped"
                rt["last_note"] = "Stopped by operator (working orders cancelled)."
                self._persist_deployment_locked(rt)
            elif act == "delete":
                try:
                    adapter = self._adapter_for_mode(rt["exec_mode"], broker_adapter=broker_adapter)
                    self._oms.cancel_all(
                        adapter,
                        deployment_id=deployment_id,
                        reason="Deployment deleted by operator",
                        actor="operator",
                    )
                except Exception:
                    pass
                rt["stop_event"].set()
                self._runtime.pop(deployment_id, None)
                with self._connect() as conn:
                    conn.execute("DELETE FROM deployment_positions WHERE deployment_id=?", (deployment_id,))
                    conn.execute("DELETE FROM deployment_trades WHERE deployment_id=?", (deployment_id,))
                    conn.execute("DELETE FROM actionable_alerts WHERE deployment_id=?", (deployment_id,))
                    conn.execute("DELETE FROM deployments WHERE id=?", (deployment_id,))
                self._refresh_deploy_ws_scope()
                self._broadcast("deployments:update")
                return {"ok": True, "deleted": deployment_id}
            else:
                raise ValueError(f"Unsupported deployment action '{action}'.")

        self._refresh_deploy_ws_scope()
        self._broadcast("deployments:update")
        return self.get_deployment(deployment_id)

    def resolve_alert(self, alert_id: str, action: str) -> Dict[str, Any]:
        act = (action or "").strip().lower()
        if act not in {"execute", "dismiss"}:
            raise ValueError("Alert action must be 'execute' or 'dismiss'.")

        with self._connect() as conn:
            row = conn.execute("SELECT * FROM actionable_alerts WHERE id=?", (alert_id,)).fetchone()
            if not row:
                raise ValueError(f"Alert '{alert_id}' not found.")
            if str(row["status"]) != "PENDING":
                raise ValueError(f"Alert '{alert_id}' is already {row['status']}.")
            alert = dict(row)

        now = _now_ist()
        if act == "dismiss":
            with self._connect() as conn:
                conn.execute(
                    "UPDATE actionable_alerts SET status='DISMISSED', note='Dismissed by operator', resolved_at_ist=? WHERE id=?",
                    (now, alert_id),
                )
            self._broadcast("deployments:update")
            return {"ok": True, "alert_id": alert_id, "status": "DISMISSED"}

        # Execute 1-Click Actionable Order (still strictly gated by Kill Switch & Risk Limits!)
        did = str(alert["deployment_id"])
        with self._lock:
            rt = self._runtime.get(did)
            if not rt:
                raise ValueError(f"Parent deployment '{did}' not found.")
            alert_side = str(alert["side"]).strip().upper()
            alert_sym = str(alert["symbol"]).strip().upper()
            if alert_side in {"SELL", "COVER"}:
                pos_obj = rt["positions"].get(alert_sym)
                open_abs = abs(int(pos_obj["qty"])) if pos_obj is not None else None
                check = self._risk.check_exit(
                    symbol=alert_sym,
                    quantity=int(alert["qty"]),
                    price=float(alert["signal_price"]),
                    transaction_type=alert_side,
                    open_position_qty=open_abs,
                )
            else:
                if self._kill_switch.is_engaged:
                    ks_st = self._kill_switch.status()
                    check = {
                        "allowed": False,
                        "reasons": [
                            f"Kill Switch is ENGAGED ({ks_st.get('reason') or 'operator safety lock'}); new entries blocked."
                        ],
                    }
                else:
                    try:
                        acct_open, acct_gross, pending_exp, daily_loss, wd_degraded, avail_margin = self._account_risk_context_locked(rt)
                    except RiskInputUnavailableError as exc:
                        check = {"allowed": False, "reasons": [str(exc)]}
                    else:
                        check = self._risk.check_entry(
                            symbol=alert_sym,
                            quantity=int(alert["qty"]),
                            price=float(alert["signal_price"]),
                            transaction_type=alert_side,
                            current_open_positions=acct_open,
                            current_gross_exposure_inr=acct_gross,
                            pending_exposure_inr=pending_exp,
                            daily_loss_inr=daily_loss,
                            watchdog_degraded=wd_degraded,
                            available_margin_inr=avail_margin,
                        )
            if not check["allowed"]:
                reason_txt = "; ".join(check["reasons"])
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE actionable_alerts SET status='BLOCKED', note=?, resolved_at_ist=? WHERE id=?",
                        (reason_txt, now, alert_id),
                    )
                self._broadcast("deployments:update")
                return {"ok": False, "alert_id": alert_id, "status": "BLOCKED", "reasons": check["reasons"]}

            cfg = self._charges_cfg_for(rt["spec"])
            exec_res = self._dispatch_live_broker_order_locked(
                rt,
                alert_sym,
                alert_side,
                int(alert["qty"]),
                float(alert["signal_price"]),
                f"1CLICK_APPROVED:{alert['reason']}",
                cfg,
                client_order_id=_deterministic_client_order_id(rt["id"], alert_sym, alert_side, "ALERT", alert_id),
            )
            self._persist_deployment_locked(rt)

        if exec_res.get("kind") in {"error", "rejected", "blocked"}:
            err_txt = str(
                exec_res.get("error")
                or ("; ".join(exec_res.get("reasons") or []))
                or "Broker order failed"
            )
            st_val = "BLOCKED" if exec_res.get("kind") == "blocked" else "FAILED"
            with self._connect() as conn:
                conn.execute(
                    "UPDATE actionable_alerts SET status=?, note=?, resolved_at_ist=? WHERE id=?",
                    (st_val, err_txt, now, alert_id),
                )
            self._broadcast("deployments:update")
            return {"ok": False, "alert_id": alert_id, "status": st_val, "error": err_txt}

        oid = str(exec_res.get("broker_order_id") or "")
        with self._connect() as conn:
            conn.execute(
                "UPDATE actionable_alerts SET status='EXECUTED', broker_order_id=?, note='Submitted via 1-Click Live Order', resolved_at_ist=? WHERE id=?",
                (oid, now, alert_id),
            )
        self._broadcast("deployments:update")
        return {"ok": True, "alert_id": alert_id, "status": "EXECUTED", "broker_order_id": oid, "order": exec_res.get("order")}

    # ── Read Views ───────────────────────────────────────────────────────




deployment_manager = _lazy_singleton("deployment_manager", DeploymentManager)

__all__ = [
    "DeploymentManager",
    "DeploymentStore",
    "OrderRouter",
    "PositionBook",
    "RiskContext",
    "RiskInputUnavailableError",
    "SignalEngine",
    "_TIMEFRAME_MAX_LATENCY_SEC",
    "_deterministic_client_order_id",
    "_evaluate_quote_freshness",
    "_now_ist",
    "_quote_age_seconds",
    "deployment_manager",
]
