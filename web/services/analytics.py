"""
web/services/analytics.py
=========================
Screeners, live screener, scanner alerts, backtests, portfolio backtests,
parameter optimization, Monte Carlo stress tests, technical analysis, options
chain/margin/payoff, visual rules, baskets, Python plugins, and Discover catalog.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from backtest.optimizer import backtest_optimizer, extract_tunable_params, run_monte_carlo_stress_test
from backtest.portfolio import VALID_ALLOCATION_MODES, VALID_SIGNAL_RANKINGS, portfolio_backtest_engine
from backtest.registry import strategy_registry
from baskets.store import basket_store
from broker.registry import BrokerRegistry, resolve_default_data_provider
from charges.calculator import charges_engine, list_charge_presets
from config import IST_TZ, config
from core.feed_manager import feed_manager
from core.instruments import instrument_index
from core.jobs import analytics_job_runner
from discover.catalog import list_discover_catalog
from indicators.registry import indicator_registry
from indicators.toolkit import available_backends, backend_diagnostics, refresh_backend_cache
from options.payoff import (
    OPTIONS_TEMPLATES,
    UNDERLYING_UPSTOX_INDEX_KEY,
    analyze_options_strategy,
    build_template_legs,
    list_options_templates,
    resolve_option_lot_size,
)
from rules.engine import (
    SUPPORTED_OPERANDS,
    SUPPORTED_OPERATORS,
    export_rule_to_python,
    visual_rule_store,
)
from screener.engine import screener_engine
from screener.live_engine import live_screener_engine
from screener.nse_universe_sync import nse_universe_sync
from screener.registry import screen_registry
from screener.universes import DEFAULT_WATCHLIST, universe_resolver
from technicals.analyzer import technicals_analyzer
from web.security import (
    PLUGIN_TRUST_NOTICE,
    is_python_plugin_execution_allowed,
    validate_python_plugin_ast,
    verify_python_plugin_subprocess,
)

logger = logging.getLogger(__name__)


def _ws():
    import web.service as _mod

    return _mod



class AnalyticsServiceMixin:
    """Screening, backtesting, optimization, technicals, options, rules, and alerts."""

    def get_analytics_metadata(self) -> Dict[str, Any]:
        from core.historical import VALID_TIMEFRAMES

        sel = self._store.load()
        custom_indicators = indicator_registry.list_indicators()
        screens = screen_registry.list_screens()
        strat_specs = strategy_registry.list_strategies()
        timeframes = [
            {"id": k, "label": str(v["label"]), "base": str(v["base"]), "resampled": k != v["base"]}
            for k, v in VALID_TIMEFRAMES.items()
        ]
        return {
            "ok": True,
            "selections": sel,
            "presets": {s["id"]: s["name"] for s in screens},
            "screens": screens,
            "strategies": {s["id"]: s["name"] for s in strat_specs},
            "strategy_specs": strat_specs,
            "custom_indicators": custom_indicators,
            "universes": universe_resolver.list_universes(),
            "timeframes": timeframes,
            "indicator_backends": available_backends(),
            "indicator_backend_diagnostics": backend_diagnostics(),
            "storage": _ws().historical_data_manager.storage_info(),
            "file_errors": {
                "indicators": indicator_registry.get_errors(),
                "screens": screen_registry.get_errors(),
                "strategies": strategy_registry.get_errors(),
            },
            "indicators_dir": str(indicator_registry.indicators_dir),
            "screens_dir": str(screen_registry.screens_dir),
            "strategies_dir": str(strategy_registry.strategies_dir),
            "universes_dir": str(nse_universe_sync.universes_dir),
            "default_watchlist": DEFAULT_WATCHLIST,
        }

    def list_nse_universes(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "universes_dir": str(nse_universe_sync.universes_dir),
            "universes": universe_resolver.list_universes(),
        }

    def sync_nse_universes(self, universe_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        summary = nse_universe_sync.sync_all(universe_ids=universe_ids)
        return {
            **summary,
            "universes": universe_resolver.list_universes(),
        }

    def start_live_screener(
        self,
        *,
        symbols: Optional[List[str]] = None,
        basket_id: Optional[str] = None,
        universe: str = "CUSTOM",
        exchange: str = "NSE",
        timeframe: str = "1day",
        screen_id: Optional[str] = None,
        preset: str = "all_metrics",
        rule_def: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        provider: Optional[str] = None,
        backend: str = "builtin",
        poll_interval_sec: float = 2.0,
        closed_bars_only: bool = True,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = resolve_default_data_provider(provider, selection_store=self._store)
        eff_symbols = symbols
        eff_universe = (universe or "CUSTOM").strip().upper()
        if basket_id:
            b = basket_store.get(basket_id)
            if b and b.get("symbols"):
                eff_symbols = list(b["symbols"])
                eff_universe = "CUSTOM"
        return live_screener_engine.start(
            symbols=eff_symbols,
            universe=eff_universe,
            exchange=exchange,
            timeframe=timeframe,
            screen_id=screen_id or preset or "all_metrics",
            rule_def=rule_def,
            params=params,
            provider=eff_provider,
            backend=backend,
            poll_interval_sec=poll_interval_sec,
            closed_bars_only=closed_bars_only,
        )

    def stop_live_screener(self) -> Dict[str, Any]:
        return live_screener_engine.stop()

    def get_live_screener_status(self) -> Dict[str, Any]:
        return live_screener_engine.status()

    def register_live_screener_listener(self):
        return live_screener_engine.register_listener()

    def unregister_live_screener_listener(self, q) -> None:
        live_screener_engine.unregister_listener(q)

    def verify_indicators(
        self,
        *,
        symbol: Optional[str] = None,
        exchange: str = "NSE",
        timeframe: str = "1day",
    ) -> Dict[str, Any]:
        from indicators.verify import cross_check_backends, verify_golden_indicators

        candles = None
        if symbol and symbol.strip():
            rec = _ws().historical_data_manager.get_records(
                symbol=symbol.strip(),
                exchange=exchange,
                timeframe=timeframe,
                view="full",
            )
            candles = rec.get("rows", [])
        golden = verify_golden_indicators()
        parity = cross_check_backends(candles)
        return {
            "ok": bool(golden["ok"]),
            "golden_reference": golden,
            "backend_parity": parity,
        }

    def reload_analytics_plugins(self) -> Dict[str, Any]:
        refresh_backend_cache()
        indicator_registry.refresh_if_changed(force=True)
        screen_registry.refresh_if_changed(force=True)
        strategy_registry.refresh_if_changed(force=True)
        return self.get_analytics_metadata()

    def run_screener(
        self,
        *,
        symbols: Optional[List[str]] = None,
        basket_id: Optional[str] = None,
        universe: str = "CUSTOM",
        exchange: str = "NSE",
        exchanges: Optional[List[str]] = None,
        segments: Optional[List[str]] = None,
        timeframe: str = "1day",
        timeframes: Optional[List[str]] = None,
        lookback_days: Optional[int] = None,
        as_of_date: Optional[str] = None,
        as_of_time: Optional[str] = None,
        screen_id: Optional[str] = None,
        preset: str = "all_metrics",
        rule_def: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        provider: Optional[str] = None,
        backend: str = "builtin",
        adjustment_mode: Optional[str] = None,
        max_stale_trading_days: int = 3,
        async_job: bool = False,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = resolve_default_data_provider(provider, selection_store=self._store)
        target_screen = screen_id or preset or "all_metrics"
        eff_symbols = symbols
        eff_universe = (universe or "CUSTOM").strip().upper()
        if basket_id:
            b = basket_store.get(basket_id)
            if b and b.get("symbols"):
                eff_symbols = list(b["symbols"])
                eff_universe = "CUSTOM"
        meta = {
            "screen_id": target_screen,
            "preset": target_screen,
            "universe": eff_universe,
            "as_of_date": as_of_date or "LATEST",
            "as_of_time": as_of_time,
            "provider": eff_provider,
            "exchange": exchange,
            "exchanges": exchanges,
            "segments": segments,
            "timeframe": ",".join(timeframes) if timeframes else timeframe,
        }

        def _task(progress_cb, cancel_ev):
            return screener_engine.scan(
                symbols=eff_symbols,
                universe=eff_universe,
                exchange=exchange,
                exchanges=exchanges,
                segments=segments,
                timeframe=timeframe,
                timeframes=timeframes,
                lookback_days=lookback_days,
                as_of_date=as_of_date,
                as_of_time=as_of_time,
                screen_id=target_screen,
                rule_def=rule_def,
                params=params,
                provider=eff_provider,
                backend=backend,
                adjustment_mode=adjustment_mode,
                max_stale_trading_days=max_stale_trading_days,
                progress_cb=progress_cb,
                cancel_event=cancel_ev,
            )

        if async_job:
            job = analytics_job_runner.submit("screener", meta, _task)
            return {"ok": True, "async": True, "job": job}

        job = analytics_job_runner.run_sync("screener", meta, _task)
        return {"ok": True, "async": False, "job": job, **(job["result"] or {})}

    def run_sr_validation(
        self,
        *,
        symbols: Optional[List[str]] = None,
        basket_id: Optional[str] = None,
        universe: str = "CUSTOM",
        exchange: str = "NSE",
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        horizons: Optional[List[int]] = None,
        primary_horizon: int = 10,
        htf_confluence: bool = False,
        params: Optional[Dict[str, Any]] = None,
        provider: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run statistical S&R event validation (bounce, rejection, breakout, retest, MFE/MAE & 4 baselines)."""
        from datetime import timedelta

        from core.historical import normalize_timeframe
        from screener.sr_engine import slice_candles_as_of
        from screener.sr_validation import evaluate_sr_validation
        from screener.universes import universe_resolver

        sel = self._store.load()
        eff_provider = resolve_default_data_provider(provider, selection_store=self._store)
        eff_exch = (exchange or "NSE").strip().upper()
        tf = normalize_timeframe(timeframe or "1day")

        today_ist = datetime.now(tz=IST_TZ).date()
        end_str = (to_date or "").strip() or today_ist.isoformat()
        start_str = (from_date or "").strip() or (today_ist - timedelta(days=540)).isoformat()

        eff_symbols = symbols
        eff_universe = (universe or "CUSTOM").strip().upper()
        if basket_id:
            b = basket_store.get(basket_id)
            if b and b.get("symbols"):
                eff_symbols = list(b["symbols"])
                eff_universe = "CUSTOM"

        if eff_symbols and len(eff_symbols) > 0:
            clean_syms = [str(s).strip().upper() for s in eff_symbols if str(s or "").strip()]
            uni_label = "Custom Symbols"
        elif eff_universe and eff_universe != "CUSTOM":
            bundle = universe_resolver.resolve(
                universe=eff_universe,
                custom_symbols=None,
                exchange=eff_exch,
                timeframe=tf,
            )
            clean_syms = list(bundle.get("symbols") or [])
            uni_label = str(bundle.get("label") or eff_universe)
        else:
            clean_syms = ["RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK"]
            uni_label = "Default Watchlist"

        if not clean_syms:
            raise ValueError("At least one symbol is required for S&R statistical validation.")

        candles_by_symbol: Dict[str, List[Dict[str, Any]]] = {}
        missing_symbols: List[Dict[str, str]] = []
        total_api_calls = 0

        for sym in clean_syms:
            try:
                dl_meta = _ws().historical_data_manager.download(
                    symbol=sym,
                    exchange=eff_exch,
                    timeframe=tf,
                    from_date=start_str,
                    to_date=end_str,
                    provider=eff_provider,
                )
                total_api_calls += int(dl_meta.get("api_calls_made", 0))
                rec = _ws().historical_data_manager.get_records(
                    symbol=dl_meta["symbol"],
                    exchange=dl_meta["exchange"],
                    timeframe=dl_meta["timeframe"],
                    from_date=start_str,
                    to_date=end_str,
                    view="full",
                )
                rows = slice_candles_as_of(rec.get("rows", []), end_str)
                if len(rows) < 40:
                    missing_symbols.append(
                        {
                            "symbol": dl_meta["symbol"],
                            "reason": f"Insufficient bars ({len(rows)} < 40) between {start_str} and {end_str}.",
                        }
                    )
                    continue
                candles_by_symbol[dl_meta["symbol"]] = rows
            except Exception as exc:
                missing_symbols.append({"symbol": sym, "reason": str(exc)})

        if not candles_by_symbol:
            detail = missing_symbols[0]["reason"] if missing_symbols else "No historical OHLCV bars available."
            raise ValueError(f"S&R validation could not load candles: {detail}")

        eff_horizons = [int(h) for h in (horizons or [5, 10, 20]) if int(h) >= 1][:5]
        if not eff_horizons:
            eff_horizons = [5, 10, 20]

        report = evaluate_sr_validation(
            candles_by_symbol=candles_by_symbol,
            timeframe=tf,
            exchange=eff_exch,
            params=params or {},
            horizons=eff_horizons,
            primary_horizon=int(primary_horizon or eff_horizons[len(eff_horizons) // 2]),
            htf_confluence=bool(htf_confluence),
        )
        report["universe"] = eff_universe
        report["universe_label"] = uni_label
        report["exchange"] = eff_exch
        report["from_date"] = start_str
        report["to_date"] = end_str
        report["provider"] = eff_provider
        report["api_calls_made"] = total_api_calls
        report["missing_symbols"] = missing_symbols
        report["generated_at_ist"] = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        return report

    def run_backtest(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        strategy: str = "ema_crossover",
        params: Optional[Dict[str, Any]] = None,
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        initial_capital: float = 500000.0,
        slippage_bps: Optional[float] = None,
        spread_bps: Optional[float] = None,
        max_volume_participation_pct: Optional[float] = None,
        execution_profile: str = "realistic_nse",
        capital_per_trade: Optional[float] = None,
        max_position_pct: Optional[float] = None,
        fee_bps: float = 0.0,
        stop_loss_pct: float = 5.0,
        take_profit_pct: float = 12.0,
        provider: Optional[str] = None,
        backend: str = "builtin",
        adjustment_mode: Optional[str] = None,
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
        async_job: bool = False,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = resolve_default_data_provider(provider, selection_store=self._store)
        meta = {
            "symbol": (symbol or "").strip().upper(),
            "exchange": exchange,
            "strategy": strategy,
            "timeframe": timeframe,
            "provider": eff_provider,
            "adjustment_mode": adjustment_mode,
            "execution_profile": execution_profile,
        }

        def _task(progress_cb, cancel_ev):
            return _ws().backtest_engine.run(
                symbol=symbol,
                exchange=exchange,
                strategy=strategy,
                params=params,
                timeframe=timeframe,
                from_date=from_date,
                to_date=to_date,
                initial_capital=initial_capital,
                capital_per_trade=capital_per_trade,
                max_position_pct=max_position_pct,
                slippage_bps=slippage_bps,
                spread_bps=spread_bps,
                max_volume_participation_pct=max_volume_participation_pct,
                execution_profile=execution_profile,
                fee_bps=fee_bps,
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                provider=eff_provider,
                backend=backend,
                adjustment_mode=adjustment_mode,
                instrument_type=instrument_type,
                instrument_key=instrument_key,
                progress_cb=progress_cb,
                cancel_event=cancel_ev,
            )

        if async_job:
            job = analytics_job_runner.submit("backtest", meta, _task)
            return {"ok": True, "async": True, "job": job}

        job = analytics_job_runner.run_sync("backtest", meta, _task)
        return {"ok": True, "async": False, "job": job, **(job["result"] or {})}

    def get_analytics_job(self, job_id: str) -> Dict[str, Any]:
        job = analytics_job_runner.get_job(job_id)
        if not job:
            raise ValueError(f"Job '{job_id}' not found.")
        return {"ok": True, "job": job}

    def cancel_analytics_job(self, job_id: str) -> Dict[str, Any]:
        job = analytics_job_runner.cancel_job(job_id)
        return {"ok": True, "job": job}

    def list_analytics_jobs(self, limit: int = 15) -> Dict[str, Any]:
        return {"ok": True, "jobs": analytics_job_runner.list_jobs(limit=limit)}


    def _default_charges_profile(self, selections: Optional[Dict[str, Any]] = None) -> str:
        sel = selections if isinstance(selections, dict) else self._store.load()
        trading_broker = str(sel.get("trading_broker") or sel.get("trading_connection") or "").strip().lower()
        if trading_broker in {"upstox", "zerodha"}:
            return trading_broker
        return "zerodha"

    def get_streak_meta(self) -> Dict[str, Any]:
        analytics = self.get_analytics_metadata()
        default_charges_profile = self._default_charges_profile(analytics.get("selections"))
        return {
            "ok": True,
            "selections": analytics["selections"],
            "default_charges_profile": default_charges_profile,
            "screens": analytics["screens"],
            "strategy_specs": analytics["strategy_specs"],
            "custom_indicators": analytics["custom_indicators"],
            "universes": analytics["universes"],
            "timeframes": analytics["timeframes"],
            "indicator_backends": analytics["indicator_backends"],
            "charge_presets": list_charge_presets(),
            "allocation_modes": [
                {"id": "fixed_capital", "label": "Fixed Capital / Trade (Max Positions Cap)"},
                {"id": "shared_pool", "label": "Shared Pool + Max Positions + Signal Ranking"},
                {"id": "equal_split", "label": "Equal Capital Split Across Slots"},
                {"id": "risk_based", "label": "Risk-Based Sizing (% Risk / Stop-Loss)"},
            ],
            "signal_rankings": [
                {"id": "momentum", "label": "Momentum (10-Bar ROC)"},
                {"id": "score", "label": "Signal Strength / Score"},
                {"id": "alphabetical", "label": "Alphabetical (Deterministic)"},
            ],
            "visual_operands": SUPPORTED_OPERANDS,
            "visual_operators": SUPPORTED_OPERATORS,
            "visual_rules": visual_rule_store.list_rules(),
            "baskets": basket_store.list_baskets(),
            "discover": list_discover_catalog(),
            "options_templates": list_options_templates(),
            "recent_backtests": portfolio_backtest_engine.list_runs(limit=15),
            "deployments_summary": _ws().deployment_manager.list_deployments()["summary"],
        }

    def list_discover(self, category: Optional[str] = None, mode: Optional[str] = None) -> Dict[str, Any]:
        return {"ok": True, "items": list_discover_catalog(category=category, mode=mode)}

    def list_visual_rules(self, kind: Optional[str] = None) -> Dict[str, Any]:
        return {"ok": True, "rules": visual_rule_store.list_rules(kind=kind)}

    def save_visual_rule(self, rule_def: Dict[str, Any]) -> Dict[str, Any]:
        saved = visual_rule_store.save(rule_def)
        return {"ok": True, "rule": saved, "rules": visual_rule_store.list_rules()}

    def delete_visual_rule(self, rule_id: str) -> Dict[str, Any]:
        res = visual_rule_store.delete(rule_id)
        return {**res, "rules": visual_rule_store.list_rules()}

    def export_visual_rule_to_python(self, rule_def: Dict[str, Any], save_to_disk: bool = False) -> Dict[str, Any]:
        import tempfile

        kind = str(rule_def.get("kind") or "strategy").strip().lower()
        if save_to_disk:
            target_dir = screen_registry.screens_dir if kind == "screen" else strategy_registry.strategies_dir
            exported = export_rule_to_python(rule_def, kind=kind, target_dir=target_dir)
            if kind == "screen":
                screen_registry.refresh_if_changed(force=True)
            else:
                strategy_registry.refresh_if_changed(force=True)
            return {"ok": True, "code": exported["code"], "saved_path": exported["path"], "filename": exported["filename"]}

        with tempfile.TemporaryDirectory() as tmp_dir:
            exported = export_rule_to_python(rule_def, kind=kind, target_dir=Path(tmp_dir))
            return {"ok": True, "code": exported["code"], "saved_path": "", "filename": exported["filename"]}

    def list_baskets(self) -> Dict[str, Any]:
        return {"ok": True, "baskets": basket_store.list_baskets()}

    def save_basket(self, basket_def: Dict[str, Any]) -> Dict[str, Any]:
        raw_syms = basket_def.get("symbols") or []
        if isinstance(raw_syms, str):
            raw_syms = [s.strip() for s in raw_syms.replace("\n", ",").split(",") if s.strip()]
        saved = basket_store.save(
            name=str(basket_def.get("name") or ""),
            symbols=list(raw_syms),
            exchange=str(basket_def.get("exchange") or "NSE"),
            description=str(basket_def.get("description") or ""),
            basket_id=basket_def.get("id") or basket_def.get("basket_id"),
        )
        return {"ok": True, "basket": saved, "baskets": basket_store.list_baskets()}

    def delete_basket(self, basket_id: str) -> Dict[str, Any]:
        res = basket_store.delete(basket_id)
        return {**res, "baskets": basket_store.list_baskets()}

    def run_streak_backtest(
        self,
        *,
        mode: str = "portfolio",
        symbols: Optional[List[str]] = None,
        basket_id: Optional[str] = None,
        universe: Optional[str] = None,
        exchange: str = "NSE",
        strategy: str = "ema_crossover",
        rule_def: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        holding_type: Optional[str] = None,
        strategy_cycle: Optional[int] = None,
        side: Optional[str] = None,
        short_intraday_only: bool = True,
        initial_capital: float = 500000.0,
        allocation_mode: str = "shared_pool",
        capital_per_trade: Optional[float] = None,
        max_open_positions: int = 5,
        risk_per_trade_pct: float = 1.5,
        signal_ranking: str = "momentum",
        stop_loss_pct: float = 3.0,
        take_profit_pct: float = 7.0,
        trailing_sl_pct: float = 0.0,
        trail_trigger_pct: float = 0.0,
        trail_step_pct: float = 0.0,
        intraday_square_off_time: Optional[str] = None,
        charges_profile: str = "zerodha",
        segment: Optional[str] = None,
        charges_overrides: Optional[Dict[str, Any]] = None,
        slippage_bps: Optional[float] = None,
        spread_bps: Optional[float] = None,
        max_volume_participation_pct: Optional[float] = None,
        execution_profile: str = "realistic_nse",
        provider: Optional[str] = None,
        backend: str = "builtin",
        adjustment_mode: Optional[str] = None,
        risk_limits: Optional[Dict[str, Any]] = None,
        apply_live_risk_limits: bool = False,
        futures_margin_pct: float = 15.0,
        async_job: bool = False,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = resolve_default_data_provider(provider, selection_store=self._store)
        meta = {
            "mode": mode,
            "strategy": strategy,
            "allocation_mode": allocation_mode,
            "timeframe": timeframe,
            "provider": eff_provider,
            "charges_profile": charges_profile,
            "execution_profile": execution_profile,
            "adjustment_mode": adjustment_mode,
        }

        def _task(progress_cb, cancel_ev):
            return portfolio_backtest_engine.run(
                mode=mode,
                symbols=symbols,
                basket_id=basket_id,
                universe=universe,
                exchange=exchange,
                strategy=strategy,
                rule_def=rule_def,
                params=params,
                timeframe=timeframe,
                from_date=from_date,
                to_date=to_date,
                start_time=start_time,
                end_time=end_time,
                holding_type=holding_type,
                strategy_cycle=strategy_cycle,
                side=side,
                short_intraday_only=short_intraday_only,
                initial_capital=initial_capital,
                allocation_mode=allocation_mode,
                capital_per_trade=capital_per_trade,
                max_open_positions=max_open_positions,
                risk_per_trade_pct=risk_per_trade_pct,
                signal_ranking=signal_ranking,
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                trailing_sl_pct=trailing_sl_pct,
                trail_trigger_pct=trail_trigger_pct,
                trail_step_pct=trail_step_pct,
                intraday_square_off_time=intraday_square_off_time,
                charges_profile=charges_profile,
                segment=segment,
                charges_overrides=charges_overrides,
                slippage_bps=slippage_bps,
                spread_bps=spread_bps,
                max_volume_participation_pct=max_volume_participation_pct,
                execution_profile=execution_profile,
                risk_limits=risk_limits,
                apply_live_risk_limits=apply_live_risk_limits,
                futures_margin_pct=futures_margin_pct,
                provider=eff_provider,
                backend=backend,
                adjustment_mode=adjustment_mode,
                progress_cb=progress_cb,
                cancel_event=cancel_ev,
            )

        if async_job:
            job = analytics_job_runner.submit("portfolio_backtest", meta, _task)
            return {"ok": True, "async": True, "job": job}

        job = analytics_job_runner.run_sync("portfolio_backtest", meta, _task)
        return {"ok": True, "async": False, "job": job, **(job["result"] or {})}

    def get_optimizable_params(
        self,
        *,
        strategy_mode: str = "python",
        strategy: str = "ema_crossover",
        params: Optional[Dict[str, Any]] = None,
        rule_def: Optional[Dict[str, Any]] = None,
        risk_defaults: Optional[Dict[str, Any]] = None,
        bt_mode: str = "portfolio",
    ) -> Dict[str, Any]:
        spec_dict: Optional[Dict[str, Any]] = None
        if (strategy_mode or "python").lower() == "python":
            try:
                strat_obj = strategy_registry.create(strategy)
                spec_dict = strat_obj.metadata()
            except ValueError:
                spec_dict = None
        tunable = extract_tunable_params(
            strategy_mode=(strategy_mode or "python").lower(),
            strategy_spec=spec_dict,
            current_params=params,
            rule_def=rule_def,
            risk_defaults=risk_defaults,
            bt_mode=bt_mode,
        )
        return {"ok": True, "params": tunable}

    def run_streak_backtest_optimize(
        self,
        *,
        mode: str = "portfolio",
        symbols: Optional[List[str]] = None,
        basket_id: Optional[str] = None,
        universe: Optional[str] = None,
        oos_symbols: Optional[List[str]] = None,
        oos_basket_id: Optional[str] = None,
        oos_universe: Optional[str] = None,
        exchange: str = "NSE",
        strategy: str = "ema_crossover",
        rule_def: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        holding_type: Optional[str] = None,
        strategy_cycle: Optional[int] = None,
        side: Optional[str] = None,
        short_intraday_only: bool = True,
        initial_capital: float = 500000.0,
        allocation_mode: str = "shared_pool",
        capital_per_trade: Optional[float] = None,
        max_open_positions: int = 5,
        risk_per_trade_pct: float = 1.5,
        signal_ranking: str = "momentum",
        stop_loss_pct: float = 3.0,
        take_profit_pct: float = 7.0,
        trailing_sl_pct: float = 0.0,
        trail_trigger_pct: float = 0.0,
        trail_step_pct: float = 0.0,
        intraday_square_off_time: Optional[str] = None,
        charges_profile: str = "zerodha",
        segment: Optional[str] = None,
        charges_overrides: Optional[Dict[str, Any]] = None,
        slippage_bps: Optional[float] = None,
        spread_bps: Optional[float] = None,
        max_volume_participation_pct: Optional[float] = None,
        execution_profile: str = "realistic_nse",
        provider: Optional[str] = None,
        backend: str = "builtin",
        adjustment_mode: Optional[str] = None,
        param_space: Optional[List[Dict[str, Any]]] = None,
        search_method: str = "grid",
        max_trials: int = 120,
        seed: int = 42,
        validation_mode: str = "date_split",
        train_ratio: float = 0.70,
        final_test_pct: float = 0.0,
        allow_holdout_reuse: bool = False,
        wf_folds: int = 4,
        wf_mode: str = "rolling",
        objective: str = "calmar",
        min_trades: int = 5,
        max_drawdown_cap: Optional[float] = None,
        top_k_oos: int = 8,
        async_job: bool = True,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = resolve_default_data_provider(provider, selection_store=self._store)
        meta = {
            "mode": mode,
            "strategy": strategy,
            "timeframe": timeframe,
            "validation_mode": validation_mode,
            "search_method": search_method,
            "objective": objective,
            "provider": eff_provider,
            "execution_profile": execution_profile,
        }

        def _task(progress_cb, cancel_ev):
            return backtest_optimizer.run(
                mode=mode,
                symbols=symbols,
                basket_id=basket_id,
                universe=universe,
                oos_symbols=oos_symbols,
                oos_basket_id=oos_basket_id,
                oos_universe=oos_universe,
                exchange=exchange,
                strategy=strategy,
                rule_def=rule_def,
                params=params,
                timeframe=timeframe,
                from_date=from_date,
                to_date=to_date,
                start_time=start_time,
                end_time=end_time,
                holding_type=holding_type,
                strategy_cycle=strategy_cycle,
                side=side,
                short_intraday_only=short_intraday_only,
                initial_capital=initial_capital,
                allocation_mode=allocation_mode,
                capital_per_trade=capital_per_trade,
                max_open_positions=max_open_positions,
                risk_per_trade_pct=risk_per_trade_pct,
                signal_ranking=signal_ranking,
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                trailing_sl_pct=trailing_sl_pct,
                trail_trigger_pct=trail_trigger_pct,
                trail_step_pct=trail_step_pct,
                intraday_square_off_time=intraday_square_off_time,
                charges_profile=charges_profile,
                segment=segment,
                charges_overrides=charges_overrides,
                slippage_bps=slippage_bps,
                spread_bps=spread_bps,
                max_volume_participation_pct=max_volume_participation_pct,
                execution_profile=execution_profile,
                provider=eff_provider,
                backend=backend,
                adjustment_mode=adjustment_mode,
                param_space=param_space or [],
                search_method=search_method,
                max_trials=max_trials,
                seed=seed,
                validation_mode=validation_mode,
                train_ratio=train_ratio,
                final_test_pct=final_test_pct,
                allow_holdout_reuse=allow_holdout_reuse,
                wf_folds=wf_folds,
                wf_mode=wf_mode,
                objective=objective,
                min_trades=min_trades,
                max_drawdown_cap=max_drawdown_cap,
                top_k_oos=top_k_oos,
                progress_cb=progress_cb,
                cancel_event=cancel_ev,
            )

        if async_job:
            job = analytics_job_runner.submit("backtest_optimize", meta, _task)
            return {"ok": True, "async": True, "job": job}

        job = analytics_job_runner.run_sync("backtest_optimize", meta, _task)
        return {"ok": True, "async": False, "job": job, **(job["result"] or {})}

    def run_monte_carlo_stress(
        self,
        *,
        trades: List[Dict[str, Any]],
        initial_capital: float = 500000.0,
        simulations: int = 500,
        mode: str = "shuffle",
        skip_trade_pct: float = 5.0,
        extra_slippage_bps: float = 2.0,
        seed: int = 42,
    ) -> Dict[str, Any]:
        return run_monte_carlo_stress_test(
            trades=trades,
            initial_capital=initial_capital,
            simulations=simulations,
            mode=mode,
            skip_trade_pct=skip_trade_pct,
            extra_slippage_bps=extra_slippage_bps,
            seed=seed,
        )

    def list_backtest_runs(self, limit: int = 20) -> Dict[str, Any]:
        return {"ok": True, "runs": portfolio_backtest_engine.list_runs(limit=limit)}

    def export_backtest_ohlcv_csv(self, run_id: str, symbol: Optional[str] = None) -> tuple[str, str]:
        return portfolio_backtest_engine.export_ohlcv_csv(run_id=run_id, symbol=symbol)

    def get_backtest_chart_series(
        self,
        run_id: str,
        symbol: Optional[str] = None,
        max_bars: int = 3000,
    ) -> Dict[str, Any]:
        return portfolio_backtest_engine.get_chart_series(
            run_id=run_id,
            symbol=symbol,
            max_bars=max_bars,
        )

    def validate_formula_expr(self, expression: str, *, expect_boolean: bool = False) -> Dict[str, Any]:
        from rules.formula import validate_formula

        return validate_formula(expression, expect_boolean=expect_boolean)

    def analyze_technicals(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        provider: Optional[str] = None,
        backend: str = "builtin",
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = resolve_default_data_provider(provider, selection_store=self._store)
        return technicals_analyzer.analyze(
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            provider=eff_provider,
            backend=backend,
        )

    def get_options_chain(
        self,
        *,
        underlying: str = "NIFTY",
        expiry: Optional[str] = None,
        broker_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Fetch live option chain from active connected broker (Upstox `/v2/option/chain` or
        Zerodha Kite NFO/BFO quotes + instrument master). Falls back cleanly to instrument-master
        metadata + `theoretical_bsm_fallback` label when no live broker is authenticated.
        """
        u = (underlying or "NIFTY").strip().upper()
        exch = "BFO" if u in {"SENSEX", "BANKEX"} else "NFO"
        expiries = instrument_index.get_option_expiries(u, exchange=exch)
        target_exp = str(expiry)[:10] if expiry else (expiries[0] if expiries else None)
        lot_meta = resolve_option_lot_size(u, expiry=target_exp, exchange=exch)

        sel = self._store.load()
        preferred = (broker_id or sel.get("broker_connection") or sel.get("data_connection") or "").strip().lower()
        candidates = [b for b in [preferred, "upstox", "zerodha"] if b in {"upstox", "zerodha"}]
        seen: set[str] = set()
        ordered_brokers = [b for b in candidates if not (b in seen or seen.add(b))]

        for bid in ordered_brokers:
            if not BrokerRegistry.has(bid):
                continue
            adapter = BrokerRegistry.get(bid)
            if bid == "upstox" and hasattr(adapter, "get_option_chain") and target_exp:
                ikey = UNDERLYING_UPSTOX_INDEX_KEY.get(u)
                if ikey:
                    rows = adapter.get_option_chain(ikey, target_exp)
                    if rows:
                        spot_val = next((r["underlying_spot"] for r in rows if float(r.get("underlying_spot") or 0) > 0), None)
                        for r in rows:
                            for opt_k in ("CE", "PE"):
                                if isinstance(r.get(opt_k), dict):
                                    r[opt_k]["lot_size"] = lot_meta["lot_size"]
                        return {
                            "ok": True,
                            "underlying": u,
                            "exchange": exch,
                            "expiry": target_exp,
                            "expiries": expiries or [target_exp],
                            "spot": round(float(spot_val), 2) if spot_val else None,
                            "lot_size": lot_meta["lot_size"],
                            "lot_size_source": lot_meta["lot_size_source"],
                            "strike_step": lot_meta["strike_step"],
                            "pricing_source": "live_chain",
                            "broker": "upstox",
                            "chain": rows,
                        }
            elif bid == "zerodha" and hasattr(adapter, "fetch_option_quotes") and target_exp:
                contracts = instrument_index.get_option_chain_contracts(u, expiry=target_exp, exchange=exch, broker_id="zerodha")
                if contracts:
                    syms = [c["trading_symbol"] for c in contracts if c.get("trading_symbol")]
                    quotes = adapter.fetch_option_quotes(syms, exchange=exch)
                    if quotes:
                        by_strike: Dict[float, Dict[str, Any]] = {}
                        for c in contracts:
                            st = float(c.get("strike") or 0.0)
                            opt_t = str(c.get("instrument_type") or "").upper()
                            tsym = str(c.get("trading_symbol") or "").upper()
                            q = quotes.get(tsym)
                            if st <= 0 or opt_t not in {"CE", "PE"} or not q:
                                continue
                            entry = by_strike.setdefault(st, {"strike": st, "expiry": target_exp, "CE": None, "PE": None})
                            entry[opt_t] = {
                                "instrument_key": str(c.get("instrument_key") or ""),
                                "trading_symbol": tsym,
                                "lot_size": int(c.get("lot_size") or lot_meta["lot_size"]),
                                "ltp": q["ltp"],
                                "bid": q["bid"],
                                "ask": q["ask"],
                                "oi": q["oi"],
                                "volume": q["volume"],
                                "iv_pct": None,
                            }
                        rows = [by_strike[k] for k in sorted(by_strike.keys())]
                        if rows:
                            return {
                                "ok": True,
                                "underlying": u,
                                "exchange": exch,
                                "expiry": target_exp,
                                "expiries": expiries or [target_exp],
                                "spot": None,
                                "lot_size": lot_meta["lot_size"],
                                "lot_size_source": lot_meta["lot_size_source"],
                                "strike_step": lot_meta["strike_step"],
                                "pricing_source": "live_chain",
                                "broker": "zerodha",
                                "chain": rows,
                            }

        return {
            "ok": True,
            "underlying": u,
            "exchange": exch,
            "expiry": target_exp,
            "expiries": expiries,
            "spot": None,
            "lot_size": lot_meta["lot_size"],
            "lot_size_source": lot_meta["lot_size_source"],
            "strike_step": lot_meta["strike_step"],
            "pricing_source": "theoretical_bsm_fallback",
            "broker": None,
            "chain": [],
            "message": "No authenticated broker option-chain feed available; using forward-adjusted BSM fallback.",
        }

    def calculate_options_margin(
        self,
        *,
        legs: List[Dict[str, Any]],
        underlying: str = "NIFTY",
        expiry: Optional[str] = None,
        product: str = "NRML",
        broker_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Compute live SPAN + Exposure margin via connected broker API (Upstox / Zerodha)."""
        u = (underlying or "NIFTY").strip().upper()
        exch = "BFO" if u in {"SENSEX", "BANKEX"} else "NFO"
        lot_meta = resolve_option_lot_size(u, expiry=expiry, exchange=exch)
        sel = self._store.load()
        preferred = (broker_id or sel.get("broker_connection") or "").strip().lower()
        candidates = [b for b in [preferred, "upstox", "zerodha"] if b in {"upstox", "zerodha"}]
        seen: set[str] = set()
        ordered_brokers = [b for b in candidates if not (b in seen or seen.add(b))]

        contracts = (
            instrument_index.get_option_chain_contracts(u, expiry=expiry, exchange=exch)
            if expiry
            else []
        )
        by_key = {
            (round(float(c.get("strike") or 0.0), 2), str(c.get("instrument_type") or "").upper(), str(c.get("broker_id") or "").lower()): c
            for c in contracts
        }

        for bid in ordered_brokers:
            if not BrokerRegistry.has(bid):
                continue
            adapter = BrokerRegistry.get(bid)
            if not hasattr(adapter, "calculate_margin"):
                continue
            orders: List[Dict[str, Any]] = []
            for lg in legs or []:
                qty = max(1, int(lg.get("lots") or 1)) * max(1, int(lg.get("lot_size") or lot_meta["lot_size"]))
                side = str(lg.get("side") or "BUY").strip().upper()
                strike = round(float(lg.get("strike") or 0.0), 2)
                opt_t = str(lg.get("option_type") or "CE").strip().upper()
                c_match = by_key.get((strike, opt_t, bid))
                if bid == "upstox":
                    ikey = str(lg.get("instrument_key") or (c_match.get("instrument_key") if c_match else "") or "").strip()
                    if ikey:
                        orders.append(
                            {
                                "instrument_key": ikey,
                                "quantity": qty,
                                "transaction_type": side,
                                "product": "I" if str(product).upper() == "MIS" else "D",
                            }
                        )
                elif bid == "zerodha":
                    tsym = str(lg.get("trading_symbol") or (c_match.get("trading_symbol") if c_match else "") or "").strip().upper()
                    if tsym:
                        orders.append(
                            {
                                "exchange": exch,
                                "tradingsymbol": tsym,
                                "transaction_type": side,
                                "variety": "regular",
                                "product": product or "NRML",
                                "order_type": "MARKET",
                                "quantity": qty,
                                "price": float(lg.get("premium") or 0.0),
                            }
                        )
            if len(orders) == len(legs) and orders:
                res = adapter.calculate_margin(orders)
                if isinstance(res, dict) and float(res.get("total_margin") or 0.0) > 0:
                    return {"ok": True, "margin_source": "broker_span_api", **res}

        return {
            "ok": True,
            "margin_source": "estimated_heuristic",
            "broker": None,
            "total_margin": None,
            "span_margin": None,
            "exposure_margin": None,
            "warning": "No authenticated broker SPAN/Exposure margin API available for these legs; using heuristic estimate.",
        }

    def build_options_template(
        self,
        *,
        template_id: str,
        spot: float,
        step: Optional[float] = None,
        lot_size: Optional[int] = None,
        dte_days: float = 7.0,
        iv_pct: float = 16.0,
        underlying: str = "NIFTY",
        expiry: Optional[str] = None,
        use_live_chain: bool = False,
        live_chain: Optional[List[Dict[str, Any]]] = None,
        dividend_yield_pct: Optional[float] = None,
        forward_price: Optional[float] = None,
        charges_profile: str = "zerodha",
    ) -> Dict[str, Any]:
        eff_chain = live_chain
        eff_spot = float(spot)
        chain_meta: Optional[Dict[str, Any]] = None
        if use_live_chain and eff_chain is None:
            chain_meta = self.get_options_chain(underlying=underlying, expiry=expiry)
            if chain_meta.get("chain"):
                eff_chain = chain_meta["chain"]
                if chain_meta.get("spot"):
                    eff_spot = float(chain_meta["spot"])
            if not expiry and chain_meta.get("expiry"):
                expiry = chain_meta["expiry"]

        legs = build_template_legs(
            template_id=template_id,
            spot=eff_spot,
            step=step,
            lot_size=lot_size,
            dte_days=dte_days,
            iv_pct=iv_pct,
            underlying=underlying,
            expiry=expiry,
            live_chain=eff_chain,
            dividend_yield_pct=dividend_yield_pct,
            forward_price=forward_price,
        )
        margin_res = self.calculate_options_margin(legs=legs, underlying=underlying, expiry=expiry)
        broker_margin = margin_res if margin_res.get("margin_source") == "broker_span_api" else None
        analysis = analyze_options_strategy(
            spot=eff_spot,
            legs=legs,
            dte_days=dte_days,
            underlying=underlying,
            expiry=expiry,
            dividend_yield_pct=dividend_yield_pct,
            forward_price=forward_price,
            broker_margin=broker_margin,
            charges_profile=charges_profile,
        )
        return {
            "ok": True,
            "template_id": template_id,
            "underlying": underlying.upper(),
            "expiry": expiry,
            "spot": eff_spot,
            "legs": legs,
            "analysis": analysis,
            "chain_meta": chain_meta,
        }

    def analyze_options(
        self,
        *,
        spot: float,
        legs: List[Dict[str, Any]],
        dte_days: float = 7.0,
        underlying: str = "NIFTY",
        expiry: Optional[str] = None,
        risk_free_rate: Optional[float] = None,
        dividend_yield_pct: Optional[float] = None,
        forward_price: Optional[float] = None,
        use_broker_margin: bool = True,
        charges_profile: str = "zerodha",
        charges_overrides: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        eff_rf = config.RISK_FREE_RATE if risk_free_rate is None else float(risk_free_rate)
        broker_margin = None
        if use_broker_margin:
            margin_res = self.calculate_options_margin(legs=legs, underlying=underlying, expiry=expiry)
            if margin_res.get("margin_source") == "broker_span_api":
                broker_margin = margin_res
        return analyze_options_strategy(
            spot=spot,
            legs=legs,
            dte_days=dte_days,
            underlying=underlying,
            expiry=expiry,
            risk_free_rate=eff_rf,
            dividend_yield_pct=dividend_yield_pct,
            forward_price=forward_price,
            broker_margin=broker_margin,
            charges_profile=charges_profile,
            charges_overrides=charges_overrides,
        )

    def preview_charges(
        self,
        *,
        entry_price: float,
        exit_price: float,
        quantity: int,
        profile: str = "zerodha",
        segment: str = "equity_intraday",
        exchange: str = "NSE",
        direction: str = "LONG",
        overrides: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        cfg = charges_engine.resolve_config(
            profile=profile,
            segment=segment,
            exchange=exchange,
            overrides=overrides,
        )
        return {
            "ok": True,
            "config": cfg.to_dict(),
            **charges_engine.calculate_round_trip(
                entry_price=entry_price,
                exit_price=exit_price,
                quantity=quantity,
                cfg=cfg,
                direction=direction,
            ),
        }


    def get_python_plugin_source(self, kind: str, plugin_id: str) -> Dict[str, Any]:
        clean_kind = (kind or "screen").strip().lower()
        if clean_kind not in {"screen", "strategy", "indicator"}:
            raise ValueError("kind must be 'screen', 'strategy', or 'indicator'.")
        allowed_dirs = {
            screen_registry.screens_dir.resolve(),
            strategy_registry.strategies_dir.resolve(),
            indicator_registry.indicators_dir.resolve(),
        }
        if clean_kind == "indicator":
            indicator_registry.refresh_if_changed(force=False)
            try:
                plugin_obj = indicator_registry.get(plugin_id)
            except (KeyError, ValueError):
                plugin_obj = None
            src_path = indicator_registry.get_source_path(plugin_id)
            contract_status = indicator_registry.get_contract_status(plugin_id)
        elif clean_kind == "screen":
            screen_registry.refresh_if_changed(force=False)
            try:
                plugin_obj = screen_registry.get(plugin_id)
            except (KeyError, ValueError):
                plugin_obj = None
            src_path = screen_registry.get_source_path(plugin_id)
            contract_status = screen_registry.get_contract_status(plugin_id)
        else:
            strategy_registry.refresh_if_changed(force=False)
            try:
                plugin_obj = strategy_registry.create(plugin_id)
            except (KeyError, ValueError):
                plugin_obj = None
            src_path = strategy_registry.get_source_path(plugin_id)
            contract_status = strategy_registry.get_contract_status(plugin_id)

        if plugin_obj is None or src_path is None:
            raise ValueError(f"Python {clean_kind} plugin '{plugin_id}' not found.")

        candidate = Path(src_path).resolve()
        if not any(candidate.parent == d or str(candidate).startswith(str(d) + "/") for d in allowed_dirs):
            raise ValueError("Invalid plugin path.")
        if not candidate.exists():
            raise ValueError(f"Source file '{candidate.name}' does not exist.")
        return {
            "ok": True,
            "kind": clean_kind,
            "id": getattr(plugin_obj, "id", plugin_id),
            "name": getattr(plugin_obj, "name", plugin_id),
            "filename": candidate.name,
            "code": candidate.read_text(encoding="utf-8"),
            "contract_status": contract_status,
        }

    def save_python_plugin(
        self,
        *,
        kind: str,
        filename: str,
        code: str,
    ) -> Dict[str, Any]:
        clean_kind = (kind or "screen").strip().lower()
        if clean_kind not in {"screen", "strategy", "indicator"}:
            raise ValueError("kind must be 'screen', 'strategy', or 'indicator'.")
        raw_filename = str(filename or "").strip()
        if not raw_filename or "/" in raw_filename or "\\" in raw_filename or ".." in raw_filename:
            raise ValueError("Invalid filename: path separators and '..' are not allowed.")
        raw_code = str(code or "")
        if not raw_code.strip():
            raise ValueError("Python source code cannot be empty.")
        if len(raw_code) > 200_000:
            raise ValueError("Python file exceeds 200 KB safety limit.")

        stem = re.sub(r"[^a-z0-9_]+", "_", Path(raw_filename).stem.strip().lower()).strip("_")
        if not stem or stem.startswith("_"):
            raise ValueError("Filename must start with a letter or digit (e.g. my_custom_screen.py).")

        if not is_python_plugin_execution_allowed():
            raise PermissionError(
                "Custom Python plugin execution is disabled in cloud/restricted mode; use the Rule DSL."
            )

        # Validate Python syntax, static AST safety policy, AND resource-limited subprocess compile check BEFORE writing
        ast_violations = verify_python_plugin_subprocess(raw_code, filename=f"{stem}.py")
        if ast_violations:
            raise ValueError("Plugin rejected by safety policy: " + "; ".join(ast_violations[:3]))

        if clean_kind == "indicator":
            base_dir = indicator_registry.indicators_dir.resolve()
        elif clean_kind == "screen":
            base_dir = screen_registry.screens_dir.resolve()
        else:
            base_dir = strategy_registry.strategies_dir.resolve()
        base_dir.mkdir(parents=True, exist_ok=True)
        out_path = (base_dir / f"{stem}.py").resolve()
        if out_path.parent != base_dir:
            raise ValueError("Target filename escapes plugin directory.")

        out_path.write_text(raw_code, encoding="utf-8")
        # Refresh all three registries (indicators first so screens/strategies can call toolkit.custom())
        indicator_registry.refresh_if_changed(force=True)
        screen_registry.refresh_if_changed(force=True)
        strategy_registry.refresh_if_changed(force=True)

        ind_specs = indicator_registry.list_indicators()
        scr_specs = screen_registry.list_screens()
        strat_specs = strategy_registry.list_strategies()

        if clean_kind == "indicator":
            specs = ind_specs
        elif clean_kind == "screen":
            specs = scr_specs
        else:
            specs = strat_specs

        return {
            "ok": True,
            "kind": clean_kind,
            "filename": out_path.name,
            "specs": specs,
            "custom_indicators": ind_specs,
            "screens": scr_specs,
            "strategy_specs": strat_specs,
            "file_errors": {
                "indicators": indicator_registry.get_errors(),
                "screens": screen_registry.get_errors(),
                "strategies": strategy_registry.get_errors(),
            },
            "plugin_trust_notice": PLUGIN_TRUST_NOTICE,
        }

    # ── Streak-style Scanner Alerts ──────────────────────────────────────

    def list_scanner_alerts(self, subscription_id: Optional[str] = None) -> Dict[str, Any]:
        return _ws().scanner_alerts_manager.list_alerts(subscription_id=subscription_id)

    def save_scanner_alert(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = resolve_default_data_provider(None, selection_store=self._store)
        run_init = bool(payload.get("run_initial_scan", True))
        return _ws().scanner_alerts_manager.create_or_update(
            payload,
            run_initial_scan=run_init,
            async_initial_scan=True,
            provider=eff_provider,
        )

    def control_scanner_alert(
        self,
        alert_id: str,
        action: str,
        *,
        force_off_hours: bool = False,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = resolve_default_data_provider(None, selection_store=self._store)
        return _ws().scanner_alerts_manager.control(
            alert_id,
            action,
            provider=eff_provider,
            force_off_hours=bool(force_off_hours),
        )

    def delete_scanner_alert(self, alert_id: str) -> Dict[str, Any]:
        return _ws().scanner_alerts_manager.delete(alert_id)

    # ── Quick Order Execution (Scanner/Strategy B/S Modal) ───────────────


