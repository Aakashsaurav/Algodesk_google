"""
web/api_dispatch.py
===================
Single canonical JSON API route dispatcher & parameter normalizer shared by
both `web/app.py` (FastAPI) and `web/local_server.py` (stdlib fallback) so
endpoint contracts never drift between the two server stacks (C-21).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from core.container import DEFAULT_INITIAL_CAPITAL_INR
from core.historical import UnadjustedCorporateActionError
from risk.schema import RiskLimitsValidationError
from web.security import RateLimitError

QueryDict = Dict[str, List[str]]
DispatchResult = Optional[Tuple[int, Dict[str, Any]]]


def _q1(query: QueryDict, key: str, default: Optional[str] = None) -> Optional[str]:
    vals = query.get(key)
    if not vals:
        return default
    return vals[0]


def _q_bool(query: QueryDict, key: str, default: bool = False) -> bool:
    raw = _q1(query, key)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _q_int(query: QueryDict, key: str, default: int) -> int:
    raw = _q1(query, key)
    if raw in (None, ""):
        return default
    return int(raw)


def _q_opt_int(query: QueryDict, key: str) -> Optional[int]:
    raw = _q1(query, key)
    if raw in (None, ""):
        return None
    return int(raw)


def _q_opt_float(query: QueryDict, key: str) -> Optional[float]:
    raw = _q1(query, key)
    if raw in (None, ""):
        return None
    return float(raw)


def dispatch_api_get(
    path: str,
    query: QueryDict,
    service: Any,
    *,
    spa_available: bool = False,
) -> DispatchResult:
    """
    Dispatch canonical JSON GET `/api/...` routes.
    Returns `(status_code, payload_dict)` if matched, or `None` for non-JSON /
    streaming / SPA / OAuth routes handled by the HTTP transport layer.
    """
    parts = path.strip("/").split("/")

    if path == "/api/health":
        return (
            200,
            {
                "ok": True,
                "service": "algodesk",
                "phase": 6,
                "live_terminal": True,
                "analytics": True,
                "spa": spa_available,
            },
        )

    if path == "/api/overview":
        refresh_raw = (_q1(query, "refresh", "true") or "true").lower()
        return 200, service.get_overview(refresh=(refresh_raw != "false"))

    if path == "/api/instruments/stats":
        return 200, service.instrument_stats()

    if path == "/api/instruments/search":
        return (
            200,
            service.search_instruments(
                query=_q1(query, "q", "") or "",
                broker_id=_q1(query, "broker_id"),
                exchange=_q1(query, "exchange"),
                instrument_type=_q1(query, "instrument_type"),
                expiry=_q1(query, "expiry"),
                strike=_q_opt_float(query, "strike"),
                limit=_q_int(query, "limit", 25),
            ),
        )

    if path == "/api/instruments/fno":
        return (
            200,
            service.list_fno_contracts(
                underlying=_q1(query, "underlying", "") or "",
                exchange=_q1(query, "exchange", "NFO") or "NFO",
                contract_type=_q1(query, "contract_type", "FO") or "FO",
                expiry=_q1(query, "expiry"),
                strike=_q_opt_float(query, "strike"),
                broker_id=_q1(query, "broker_id"),
                limit=_q_int(query, "limit", 40),
            ),
        )

    if path == "/api/data/catalog":
        return 200, service.list_historical_catalog()

    if path == "/api/data/records":
        try:
            symbol = _q1(query, "symbol", "") or ""
            if not symbol.strip():
                return 400, {"detail": "symbol query parameter is required."}
            return (
                200,
                service.get_historical_records(
                    symbol=symbol,
                    exchange=_q1(query, "exchange", "NSE") or "NSE",
                    timeframe=_q1(query, "timeframe", "1day") or "1day",
                    from_date=_q1(query, "from_date"),
                    to_date=_q1(query, "to_date"),
                    view=_q1(query, "view", "snapshot") or "snapshot",
                    limit=_q_opt_int(query, "limit"),
                    offset=_q_int(query, "offset", 0),
                    tail=_q_bool(query, "tail", False),
                ),
            )
        except Exception as exc:
            return 400, {"detail": str(exc)}

    if path == "/api/data/intraday-hub/status":
        return 200, service.get_intraday_ws_hub_status()

    if path == "/api/live/status":
        return 200, service.get_live_status()

    if path == "/api/live/subscriptions":
        return 200, service.get_subscriptions()

    if path == "/api/audit/verify":
        return 200, service.verify_audit_chain(limit=_q_int(query, "limit", 25))

    if path == "/api/analytics/meta":
        return 200, service.get_analytics_metadata()

    if path == "/api/analytics/universes":
        return 200, service.list_nse_universes()

    if path == "/api/analytics/live-screener/status":
        return 200, service.get_live_screener_status()

    if path == "/api/analytics/indicators/verify":
        return (
            200,
            service.verify_indicators(
                symbol=_q1(query, "symbol"),
                exchange=_q1(query, "exchange", "NSE") or "NSE",
                timeframe=_q1(query, "timeframe", "1day") or "1day",
            ),
        )

    if path == "/api/analytics/jobs":
        return 200, service.list_analytics_jobs(limit=_q_int(query, "limit", 15))

    if path == "/api/analytics/risk":
        return 200, service.get_risk_status()

    if len(parts) == 4 and parts[0] == "api" and parts[1] == "analytics" and parts[2] == "jobs":
        try:
            return 200, service.get_analytics_job(parts[3])
        except ValueError as exc:
            return 404, {"detail": str(exc)}

    if path == "/api/streak/meta":
        return 200, service.get_streak_meta()

    if path == "/api/streak/discover":
        return 200, service.list_discover(category=_q1(query, "category"), mode=_q1(query, "mode"))

    if path == "/api/streak/rules":
        return 200, service.list_visual_rules(kind=_q1(query, "kind"))

    if path == "/api/streak/baskets":
        return 200, service.list_baskets()

    if path == "/api/streak/backtest/runs":
        return 200, service.list_backtest_runs(limit=_q_int(query, "limit", 20))

    if len(parts) == 5 and parts[0] == "api" and parts[1] == "streak" and parts[2] == "backtest" and parts[4] == "chart":
        try:
            return (
                200,
                service.get_backtest_chart_series(
                    run_id=parts[3],
                    symbol=_q1(query, "symbol"),
                    max_bars=_q_int(query, "limit", 3000),
                ),
            )
        except KeyError as exc:
            return 404, {"detail": str(exc)}
        except Exception as exc:
            return 400, {"detail": str(exc)}

    if path == "/api/streak/options/chain":
        try:
            return (
                200,
                service.get_options_chain(
                    underlying=_q1(query, "underlying", "NIFTY") or "NIFTY",
                    expiry=_q1(query, "expiry"),
                    broker_id=_q1(query, "broker_id"),
                ),
            )
        except Exception as exc:
            return 400, {"detail": str(exc)}

    if path == "/api/streak/deployments":
        return (
            200,
            service.list_deployments(
                orders_limit=_q_int(query, "orders_limit", 200),
                orders_offset=_q_int(query, "orders_offset", 0),
                trades_limit=_q_int(query, "trades_limit", 200),
                trades_offset=_q_int(query, "trades_offset", 0),
            ),
        )

    if path == "/api/streak/deployments/drift-report":
        return (
            200,
            service.get_paper_drift_report(
                deployment_id=_q1(query, "deployment_id"),
                date_ist=_q1(query, "date_ist"),
            ),
        )

    if path == "/api/streak/plugins/source":
        try:
            return (
                200,
                service.get_python_plugin_source(
                    kind=_q1(query, "kind", "screen") or "screen",
                    plugin_id=_q1(query, "id", "") or "",
                ),
            )
        except Exception as exc:
            return 400, {"detail": str(exc)}

    if path == "/api/streak/scanners/alerts":
        return 200, service.list_scanner_alerts(subscription_id=_q1(query, "subscription_id"))

    if path == "/api/streak/oms/orders":
        return (
            200,
            service.list_oms_orders(
                deployment_id=_q1(query, "deployment_id"),
                limit=_q_int(query, "limit", 100),
                offset=_q_int(query, "offset", 0),
            ),
        )

    if path == "/api/streak/oms/events":
        return (
            200,
            service.list_oms_events(
                client_order_id=_q1(query, "client_order_id"),
                limit=_q_int(query, "limit", 200),
            ),
        )

    if path == "/api/live/depth":
        try:
            return (
                200,
                service.get_market_depth(
                    symbol=_q1(query, "symbol", "") or "",
                    exchange=_q1(query, "exchange", "NSE") or "NSE",
                    levels=_q_int(query, "levels", 5),
                    broker_id=_q1(query, "broker"),
                ),
            )
        except Exception as exc:
            return 400, {"detail": str(exc)}

    if path == "/api/data/quality":
        try:
            return (
                200,
                service.get_data_quality(
                    symbol=_q1(query, "symbol", "") or "",
                    exchange=_q1(query, "exchange", "NSE") or "NSE",
                    timeframe=_q1(query, "timeframe", "1day") or "1day",
                    from_date=_q1(query, "from_date"),
                    to_date=_q1(query, "to_date"),
                    provider=_q1(query, "provider"),
                    adjustment_mode=_q1(query, "adjustment_mode"),
                ),
            )
        except Exception as exc:
            return 400, {"detail": str(exc)}

    if path == "/api/data/corporate-actions":
        try:
            return (
                200,
                service.get_corporate_actions(
                    symbol=_q1(query, "symbol"),
                    exchange=_q1(query, "exchange", "NSE") or "NSE",
                ),
            )
        except Exception as exc:
            return 400, {"detail": str(exc)}

    if path == "/api/universes/snapshots":
        return 200, service.list_universe_snapshots(universe_id=_q1(query, "universe_id"))

    if path == "/api/admin/backups":
        return 200, service.list_db_backups()

    if path == "/api/data/history":
        return (
            200,
            service.get_asset_data_history(
                symbol=_q1(query, "symbol"),
                exchange=_q1(query, "exchange"),
                timeframe=_q1(query, "timeframe"),
            ),
        )

    if path == "/api/security/status":
        return 200, service.get_security_status()

    if path == "/api/notifications/telegram":
        return 200, service.get_telegram_settings()

    if path == "/api/telemetry/api-usage":
        return 200, service.get_outbound_api_usage()

    if len(parts) == 4 and parts[0] == "api" and parts[1] == "brokers" and parts[3] == "reconnect-status":
        return 200, service.get_reconnect_status(parts[2])

    return None


def dispatch_api_post(
    path: str,
    query: QueryDict,
    body: Dict[str, Any],
    service: Any,
    *,
    client_ip: str = "local",
    server_port: Optional[int] = None,
) -> DispatchResult:
    """Dispatch canonical JSON POST `/api/...` routes."""
    parts = path.strip("/").split("/")

    try:
        if path == "/api/selection":
            return (
                200,
                service.save_selection(
                    trading_broker=str(body.get("trading_broker", "")),
                    data_connection=str(body.get("data_connection", "")),
                ),
            )

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "brokers":
            broker_id, action = parts[2], parts[3]
            if action == "probe":
                return 200, {"ok": True, "broker": service.probe_one(broker_id)}
            if action == "credentials":
                return (
                    200,
                    service.save_credentials(
                        broker_id=broker_id,
                        api_key=str(body.get("api_key", "")),
                        api_secret=str(body.get("api_secret", "")),
                        redirect_uri=body.get("redirect_uri"),
                        analytics_token=body.get("analytics_token"),
                    ),
                )
            if action == "analytics-token":
                return (
                    200,
                    service.save_analytics_token(
                        broker_id=broker_id,
                        analytics_token=str(body.get("analytics_token", "")),
                    ),
                )
            if action == "reconnect":
                return (
                    200,
                    service.start_reconnect(
                        broker_id=broker_id,
                        redirect_uri=body.get("redirect_uri"),
                        server_port=server_port,
                    ),
                )
            if action == "reconnect-cancel":
                return 200, service.cancel_reconnect(broker_id)
            if action == "callback-exchange":
                return (
                    200,
                    service.complete_reconnect(
                        broker_id=broker_id,
                        code_or_url=str(body.get("code_or_url", "")),
                        redirect_uri=body.get("redirect_uri"),
                    ),
                )
            if action == "disconnect":
                return 200, service.disconnect_broker(broker_id)

        if path == "/api/instruments/sync":
            return 200, service.sync_instruments(str(body.get("broker_id", "upstox")))

        if path == "/api/data/download":
            return (
                200,
                service.download_historical(
                    symbol=str(body.get("symbol", "")),
                    exchange=str(body.get("exchange", "NSE")),
                    timeframe=str(body.get("timeframe", "1day")),
                    from_date=body.get("from_date"),
                    to_date=body.get("to_date"),
                    provider=body.get("provider"),
                    instrument_type=body.get("instrument_type"),
                    instrument_key=body.get("instrument_key"),
                ),
            )

        if path in {"/api/live/feeds/poll", "/api/live/poll"}:
            symbols = body.get("symbols") if isinstance(body.get("symbols"), list) else None
            return 200, service.poll_live_feeds(symbols=symbols)

        if path in {"/api/live/feeds/failover", "/api/live/failover"}:
            return 200, service.trigger_feed_failover(reason=body.get("reason"))

        if path in {"/api/live/feeds/recover", "/api/live/recover-primary"}:
            return 200, service.recover_primary_feed()

        if path == "/api/live/subscribe":
            return (
                200,
                service.subscribe_asset(
                    symbol=str(body.get("symbol", "")),
                    exchange=str(body.get("exchange", "NSE")),
                    instrument_type=body.get("instrument_type"),
                    instrument_key=body.get("instrument_key"),
                ),
            )

        if path == "/api/live/unsubscribe":
            return (
                200,
                service.unsubscribe_asset(
                    symbol=str(body.get("symbol", "")),
                    exchange=body.get("exchange"),
                ),
            )

        if path == "/api/live/preflight":
            symbols = body.get("symbols") if isinstance(body.get("symbols"), list) else None
            return 200, service.run_preflight(symbols=symbols, exchange=str(body.get("exchange") or "NSE"))

        if path == "/api/live/kill-switch":
            return (
                200,
                service.set_kill_switch(
                    engaged=bool(body.get("engaged", False)),
                    reason=str(body.get("reason", "")),
                    cancel_open_orders=bool(body.get("cancel_open_orders", True)),
                    flatten_positions=body.get("flatten_positions") if "flatten_positions" in body else None,
                ),
            )

        if path == "/api/analytics/reload":
            return 200, service.reload_analytics_plugins()

        if len(parts) == 5 and parts[0] == "api" and parts[1] == "analytics" and parts[2] == "jobs" and parts[4] == "cancel":
            try:
                return 200, service.cancel_analytics_job(parts[3])
            except ValueError as exc:
                return 404, {"detail": str(exc)}

        if path == "/api/analytics/universes/sync":
            u_ids = body.get("universes") if isinstance(body.get("universes"), list) else None
            return 200, service.sync_nse_universes(universe_ids=u_ids)

        if path == "/api/analytics/live-screener/start":
            return (
                200,
                service.start_live_screener(
                    symbols=body.get("symbols") if isinstance(body.get("symbols"), list) else None,
                    basket_id=body.get("basket_id"),
                    universe=str(body.get("universe", "CUSTOM")),
                    exchange=str(body.get("exchange", "NSE")),
                    timeframe=str(body.get("timeframe", "1day")),
                    screen_id=body.get("screen_id"),
                    preset=str(body.get("preset", "all_metrics")),
                    rule_def=body.get("rule_def") if isinstance(body.get("rule_def"), dict) else None,
                    params=body.get("params") if isinstance(body.get("params"), dict) else None,
                    provider=body.get("provider"),
                    backend=str(body.get("backend", "builtin")),
                    poll_interval_sec=float(body.get("poll_interval_sec", 2.0) or 2.0),
                    closed_bars_only=bool(body.get("closed_bars_only", True)),
                ),
            )

        if path == "/api/analytics/live-screener/stop":
            return 200, service.stop_live_screener()

        if path == "/api/analytics/screener":
            async_q = _q1(query, "async_job")
            is_async = bool(body.get("async_job", False)) if async_q is None else (async_q.lower() == "true")
            return (
                200,
                service.run_screener(
                    symbols=body.get("symbols") if isinstance(body.get("symbols"), list) else None,
                    basket_id=body.get("basket_id"),
                    universe=str(body.get("universe", "CUSTOM")),
                    exchange=str(body.get("exchange", "NSE")),
                    exchanges=body.get("exchanges") if isinstance(body.get("exchanges"), list) else None,
                    segments=body.get("segments") if isinstance(body.get("segments"), list) else None,
                    timeframe=str(body.get("timeframe", "1day")),
                    timeframes=body.get("timeframes") if isinstance(body.get("timeframes"), list) else None,
                    lookback_days=(
                        int(body["lookback_days"])
                        if body.get("lookback_days") not in (None, "", 0)
                        else None
                    ),
                    as_of_date=body.get("as_of_date"),
                    as_of_time=body.get("as_of_time"),
                    screen_id=body.get("screen_id"),
                    preset=str(body.get("preset", "all_metrics")),
                    rule_def=body.get("rule_def") if isinstance(body.get("rule_def"), dict) else None,
                    params=body.get("params") if isinstance(body.get("params"), dict) else None,
                    provider=body.get("provider"),
                    backend=str(body.get("backend", "builtin")),
                    adjustment_mode=body.get("adjustment_mode"),
                    max_stale_trading_days=(
                        int(body.get("max_stale_trading_days", 3))
                        if body.get("max_stale_trading_days") not in (None, "")
                        else 3
                    ),
                    async_job=is_async,
                ),
            )

        if path == "/api/analytics/sr/validate":
            raw_horizons = body.get("horizons")
            eff_horizons = (
                [int(h) for h in raw_horizons if str(h).strip().isdigit()]
                if isinstance(raw_horizons, list)
                else None
            )
            return (
                200,
                service.run_sr_validation(
                    symbols=body.get("symbols") if isinstance(body.get("symbols"), list) else None,
                    basket_id=body.get("basket_id"),
                    universe=str(body.get("universe", "CUSTOM")),
                    exchange=str(body.get("exchange", "NSE")),
                    timeframe=str(body.get("timeframe", "1day")),
                    from_date=body.get("from_date"),
                    to_date=body.get("to_date"),
                    horizons=eff_horizons,
                    primary_horizon=int(body.get("primary_horizon", 10) or 10),
                    htf_confluence=bool(body.get("htf_confluence", False)),
                    params=body.get("params") if isinstance(body.get("params"), dict) else None,
                    provider=body.get("provider"),
                ),
            )

        if path == "/api/analytics/backtest":
            async_q = _q1(query, "async_job")
            is_async = bool(body.get("async_job", False)) if async_q is None else (async_q.lower() == "true")
            return (
                200,
                service.run_backtest(
                    symbol=str(body.get("symbol", "")),
                    exchange=str(body.get("exchange", "NSE")),
                    strategy=str(body.get("strategy", "ema_crossover")),
                    params=body.get("params") if isinstance(body.get("params"), dict) else None,
                    timeframe=str(body.get("timeframe", "1day")),
                    from_date=body.get("from_date"),
                    to_date=body.get("to_date"),
                    initial_capital=float(body.get("initial_capital", DEFAULT_INITIAL_CAPITAL_INR) or DEFAULT_INITIAL_CAPITAL_INR),
                    capital_per_trade=None if body.get("capital_per_trade") in (None, "") else float(body.get("capital_per_trade")),
                    max_position_pct=None if body.get("max_position_pct") in (None, "") else float(body.get("max_position_pct")),
                    slippage_bps=None if body.get("slippage_bps") in (None, "") else float(body.get("slippage_bps")),
                    spread_bps=None if body.get("spread_bps") in (None, "") else float(body.get("spread_bps")),
                    max_volume_participation_pct=(
                        None
                        if body.get("max_volume_participation_pct") in (None, "")
                        else float(body.get("max_volume_participation_pct"))
                    ),
                    execution_profile=str(body.get("execution_profile") or "realistic_nse"),
                    fee_bps=0.0 if body.get("fee_bps") in (None, "") else float(body.get("fee_bps")),
                    stop_loss_pct=5.0 if body.get("stop_loss_pct") in (None, "") else float(body.get("stop_loss_pct")),
                    take_profit_pct=12.0 if body.get("take_profit_pct") in (None, "") else float(body.get("take_profit_pct")),
                    provider=body.get("provider"),
                    backend=str(body.get("backend", "builtin")),
                    adjustment_mode=(
                        str(body["adjustment_mode"]).strip()
                        if body.get("adjustment_mode") not in (None, "")
                        else None
                    ),
                    instrument_type=body.get("instrument_type"),
                    instrument_key=body.get("instrument_key"),
                    async_job=is_async,
                ),
            )

        if path == "/api/analytics/risk":
            try:
                return 200, service.update_risk_limits(body)
            except RiskLimitsValidationError as exc:
                return 422, {"detail": str(exc), "unknown_fields": exc.unknown_fields}

        if path == "/api/streak/rules":
            return 200, service.save_visual_rule(body)

        if path == "/api/streak/rules/export-python":
            rule_obj = body.get("rule_def") if isinstance(body.get("rule_def"), dict) else body
            return 200, service.export_visual_rule_to_python(rule_obj, save_to_disk=bool(body.get("save_to_disk", False)))

        if path == "/api/streak/baskets":
            return 200, service.save_basket(body)

        if path == "/api/streak/charges/preview":
            return (
                200,
                service.preview_charges(
                    entry_price=float(body.get("entry_price", 1000.0) or 1000.0),
                    exit_price=float(body.get("exit_price", 1025.0) or 1025.0),
                    quantity=int(body.get("quantity", 100) or 100),
                    profile=str(body.get("profile", "zerodha")),
                    segment=str(body.get("segment", "equity_intraday")),
                    exchange=str(body.get("exchange", "NSE")),
                    direction=str(body.get("direction", "LONG")),
                    overrides=body.get("overrides") if isinstance(body.get("overrides"), dict) else None,
                ),
            )

        if path == "/api/streak/formula/validate":
            return (
                200,
                service.validate_formula_expr(
                    str(body.get("expression") or body.get("expr") or ""),
                    expect_boolean=bool(body.get("expect_boolean", False)),
                ),
            )

        if path == "/api/streak/backtest":
            async_q = _q1(query, "async_job")
            is_async = bool(body.get("async_job", False)) if async_q is None else (async_q.lower() == "true")
            return (
                200,
                service.run_streak_backtest(
                    mode=str(body.get("mode", "portfolio")),
                    symbols=body.get("symbols") if isinstance(body.get("symbols"), list) else None,
                    basket_id=body.get("basket_id"),
                    universe=body.get("universe"),
                    exchange=str(body.get("exchange", "NSE")),
                    strategy=str(body.get("strategy", "ema_crossover")),
                    rule_def=body.get("rule_def") if isinstance(body.get("rule_def"), dict) else None,
                    params=body.get("params") if isinstance(body.get("params"), dict) else None,
                    timeframe=str(body.get("timeframe", "1day")),
                    from_date=body.get("from_date"),
                    to_date=body.get("to_date"),
                    start_time=body.get("start_time"),
                    end_time=body.get("end_time"),
                    holding_type=body.get("holding_type"),
                    strategy_cycle=int(body["strategy_cycle"]) if body.get("strategy_cycle") not in (None, "", "-") else None,
                    side=body.get("side"),
                    short_intraday_only=True if body.get("short_intraday_only") is None else bool(body.get("short_intraday_only")),
                    initial_capital=float(body.get("initial_capital", DEFAULT_INITIAL_CAPITAL_INR) or DEFAULT_INITIAL_CAPITAL_INR),
                    allocation_mode=str(body.get("allocation_mode", "shared_pool")),
                    capital_per_trade=(None if body.get("capital_per_trade") in (None, "") else float(body.get("capital_per_trade"))),
                    max_open_positions=int(body.get("max_open_positions", 5) or 5),
                    risk_per_trade_pct=float(body.get("risk_per_trade_pct", 1.5) or 1.5),
                    signal_ranking=str(body.get("signal_ranking", "momentum")),
                    stop_loss_pct=3.0 if body.get("stop_loss_pct") in (None, "") else float(body.get("stop_loss_pct")),
                    take_profit_pct=7.0 if body.get("take_profit_pct") in (None, "") else float(body.get("take_profit_pct")),
                    trailing_sl_pct=0.0 if body.get("trailing_sl_pct") in (None, "") else float(body.get("trailing_sl_pct")),
                    trail_trigger_pct=0.0 if body.get("trail_trigger_pct") in (None, "") else float(body.get("trail_trigger_pct")),
                    trail_step_pct=0.0 if body.get("trail_step_pct") in (None, "") else float(body.get("trail_step_pct")),
                    intraday_square_off_time=(str(body["intraday_square_off_time"]).strip() if body.get("intraday_square_off_time") not in (None, "") else None),
                    charges_profile=str(body.get("charges_profile", "zerodha")),
                    segment=(str(body["segment"]).strip() if body.get("segment") not in (None, "") else None),
                    charges_overrides=body.get("charges_overrides") if isinstance(body.get("charges_overrides"), dict) else None,
                    slippage_bps=None if body.get("slippage_bps") in (None, "") else float(body.get("slippage_bps")),
                    spread_bps=None if body.get("spread_bps") in (None, "") else float(body.get("spread_bps")),
                    max_volume_participation_pct=(
                        None
                        if body.get("max_volume_participation_pct") in (None, "")
                        else float(body.get("max_volume_participation_pct"))
                    ),
                    execution_profile=str(body.get("execution_profile") or "realistic_nse"),
                    provider=body.get("provider"),
                    backend=str(body.get("backend", "builtin")),
                    adjustment_mode=(
                        str(body["adjustment_mode"]).strip()
                        if body.get("adjustment_mode") not in (None, "")
                        else None
                    ),
                    risk_limits=body.get("risk_limits") if isinstance(body.get("risk_limits"), dict) else None,
                    apply_live_risk_limits=bool(body.get("apply_live_risk_limits", False)),
                    futures_margin_pct=float(body.get("futures_margin_pct", 15.0) or 15.0),
                    async_job=is_async,
                ),
            )

        if path == "/api/streak/backtest/optimize/params":
            return (
                200,
                service.get_optimizable_params(
                    strategy_mode=str(body.get("strategy_mode", "python")),
                    strategy=str(body.get("strategy", "ema_crossover")),
                    params=body.get("params") if isinstance(body.get("params"), dict) else None,
                    rule_def=body.get("rule_def") if isinstance(body.get("rule_def"), dict) else None,
                    risk_defaults=body.get("risk_defaults") if isinstance(body.get("risk_defaults"), dict) else None,
                    bt_mode=str(body.get("mode", "portfolio")),
                ),
            )

        if path == "/api/streak/backtest/optimize":
            async_q = _q1(query, "async_job")
            is_async = True if (async_q is None and body.get("async_job") is None) else (
                bool(body.get("async_job", True)) if async_q is None else (async_q.lower() == "true")
            )
            return (
                200,
                service.run_streak_backtest_optimize(
                    mode=str(body.get("mode", "portfolio")),
                    symbols=body.get("symbols") if isinstance(body.get("symbols"), list) else None,
                    basket_id=body.get("basket_id"),
                    universe=body.get("universe"),
                    oos_symbols=body.get("oos_symbols") if isinstance(body.get("oos_symbols"), list) else None,
                    oos_basket_id=body.get("oos_basket_id"),
                    oos_universe=body.get("oos_universe"),
                    exchange=str(body.get("exchange", "NSE")),
                    strategy=str(body.get("strategy", "ema_crossover")),
                    rule_def=body.get("rule_def") if isinstance(body.get("rule_def"), dict) else None,
                    params=body.get("params") if isinstance(body.get("params"), dict) else None,
                    timeframe=str(body.get("timeframe", "1day")),
                    from_date=body.get("from_date"),
                    to_date=body.get("to_date"),
                    start_time=body.get("start_time"),
                    end_time=body.get("end_time"),
                    holding_type=body.get("holding_type"),
                    strategy_cycle=int(body["strategy_cycle"]) if body.get("strategy_cycle") not in (None, "", "-") else None,
                    side=body.get("side"),
                    short_intraday_only=True if body.get("short_intraday_only") is None else bool(body.get("short_intraday_only")),
                    initial_capital=float(body.get("initial_capital", DEFAULT_INITIAL_CAPITAL_INR) or DEFAULT_INITIAL_CAPITAL_INR),
                    allocation_mode=str(body.get("allocation_mode", "shared_pool")),
                    capital_per_trade=(None if body.get("capital_per_trade") in (None, "") else float(body.get("capital_per_trade"))),
                    max_open_positions=int(body.get("max_open_positions", 5) or 5),
                    risk_per_trade_pct=float(body.get("risk_per_trade_pct", 1.5) or 1.5),
                    signal_ranking=str(body.get("signal_ranking", "momentum")),
                    stop_loss_pct=3.0 if body.get("stop_loss_pct") in (None, "") else float(body.get("stop_loss_pct")),
                    take_profit_pct=7.0 if body.get("take_profit_pct") in (None, "") else float(body.get("take_profit_pct")),
                    trailing_sl_pct=0.0 if body.get("trailing_sl_pct") in (None, "") else float(body.get("trailing_sl_pct")),
                    trail_trigger_pct=0.0 if body.get("trail_trigger_pct") in (None, "") else float(body.get("trail_trigger_pct")),
                    trail_step_pct=0.0 if body.get("trail_step_pct") in (None, "") else float(body.get("trail_step_pct")),
                    intraday_square_off_time=(str(body["intraday_square_off_time"]).strip() if body.get("intraday_square_off_time") not in (None, "") else None),
                    charges_profile=str(body.get("charges_profile", "zerodha")),
                    segment=(str(body["segment"]).strip() if body.get("segment") not in (None, "") else None),
                    charges_overrides=body.get("charges_overrides") if isinstance(body.get("charges_overrides"), dict) else None,
                    slippage_bps=None if body.get("slippage_bps") in (None, "") else float(body.get("slippage_bps")),
                    spread_bps=None if body.get("spread_bps") in (None, "") else float(body.get("spread_bps")),
                    max_volume_participation_pct=(
                        None
                        if body.get("max_volume_participation_pct") in (None, "")
                        else float(body.get("max_volume_participation_pct"))
                    ),
                    execution_profile=str(body.get("execution_profile") or "realistic_nse"),
                    provider=body.get("provider"),
                    backend=str(body.get("backend", "builtin")),
                    adjustment_mode=(
                        str(body["adjustment_mode"]).strip()
                        if body.get("adjustment_mode") not in (None, "")
                        else None
                    ),
                    param_space=body.get("param_space") if isinstance(body.get("param_space"), list) else [],
                    search_method=str(body.get("search_method", "grid")),
                    max_trials=int(body.get("max_trials", 120) or 120),
                    seed=int(body.get("seed", 42) or 42),
                    validation_mode=str(body.get("validation_mode", "date_split")),
                    train_ratio=float(body.get("train_ratio", 0.70) or 0.70),
                    final_test_pct=float(body.get("final_test_pct", 0.0) or 0.0),
                    allow_holdout_reuse=bool(body.get("allow_holdout_reuse", False)),
                    wf_folds=int(body.get("wf_folds", 4) or 4),
                    wf_mode=str(body.get("wf_mode", "rolling")),
                    objective=str(body.get("objective", "calmar")),
                    min_trades=int(body.get("min_trades", 5) if body.get("min_trades") not in (None, "") else 5),
                    max_drawdown_cap=(None if body.get("max_drawdown_cap") in (None, "", 0, "0") else float(body.get("max_drawdown_cap"))),
                    top_k_oos=int(body.get("top_k_oos", 8) or 8),
                    async_job=is_async,
                ),
            )

        if path == "/api/streak/backtest/optimize/monte-carlo":
            raw_trades = body.get("trades")
            if not isinstance(raw_trades, list):
                return 400, {"ok": False, "detail": "trades must be a list of trade objects."}
            if len(raw_trades) > 2000:
                raw_trades = raw_trades[:2000]
            return (
                200,
                service.run_monte_carlo_stress(
                    trades=raw_trades,
                    initial_capital=float(body.get("initial_capital", DEFAULT_INITIAL_CAPITAL_INR) or DEFAULT_INITIAL_CAPITAL_INR),
                    simulations=int(body.get("simulations", 500) or 500),
                    mode=str(body.get("mode", "shuffle") or "shuffle"),
                    skip_trade_pct=0.0 if body.get("skip_trade_pct") in (None, "") else float(body.get("skip_trade_pct")),
                    extra_slippage_bps=0.0 if body.get("extra_slippage_bps") in (None, "") else float(body.get("extra_slippage_bps")),
                    seed=int(body.get("seed", 42) if body.get("seed") not in (None, "") else 42),
                ),
            )

        if path == "/api/streak/technicals":
            return (
                200,
                service.analyze_technicals(
                    symbol=str(body.get("symbol", "RELIANCE")),
                    exchange=str(body.get("exchange", "NSE")),
                    timeframe=str(body.get("timeframe", "1day")),
                    provider=body.get("provider"),
                    backend=str(body.get("backend", "builtin")),
                ),
            )

        if path == "/api/streak/options/margin":
            return (
                200,
                service.calculate_options_margin(
                    legs=body.get("legs") if isinstance(body.get("legs"), list) else [],
                    underlying=str(body.get("underlying", "NIFTY")),
                    expiry=body.get("expiry"),
                    product=str(body.get("product", "NRML")),
                    broker_id=body.get("broker_id"),
                ),
            )

        if path == "/api/streak/options/template":
            raw_step = body.get("step")
            raw_lot = body.get("lot_size")
            return (
                200,
                service.build_options_template(
                    template_id=str(body.get("template_id", "iron_condor")),
                    spot=float(body.get("spot", 24000.0) or 24000.0),
                    step=(float(raw_step) if raw_step not in (None, "", 0) else None),
                    lot_size=(int(raw_lot) if raw_lot not in (None, "", 0) else None),
                    dte_days=float(body.get("dte_days", 7.0) or 7.0),
                    iv_pct=float(body.get("iv_pct", 15.0) or 15.0),
                    underlying=str(body.get("underlying", "NIFTY")),
                    expiry=body.get("expiry"),
                    use_live_chain=bool(body.get("use_live_chain", False)),
                    live_chain=body.get("live_chain") if isinstance(body.get("live_chain"), list) else None,
                    dividend_yield_pct=(
                        float(body["dividend_yield_pct"])
                        if body.get("dividend_yield_pct") not in (None, "")
                        else None
                    ),
                    forward_price=(
                        float(body["forward_price"])
                        if body.get("forward_price") not in (None, "")
                        else None
                    ),
                    charges_profile=str(body.get("charges_profile", "zerodha")),
                ),
            )

        if path == "/api/streak/options/analyze":
            raw_rf = body.get("risk_free_rate")
            return (
                200,
                service.analyze_options(
                    spot=float(body.get("spot", 24000.0) or 24000.0),
                    legs=body.get("legs") if isinstance(body.get("legs"), list) else [],
                    dte_days=float(body.get("dte_days", 7.0) or 7.0),
                    underlying=str(body.get("underlying", "NIFTY")),
                    expiry=body.get("expiry"),
                    risk_free_rate=(float(raw_rf) if raw_rf not in (None, "") else None),
                    dividend_yield_pct=(
                        float(body["dividend_yield_pct"])
                        if body.get("dividend_yield_pct") not in (None, "")
                        else None
                    ),
                    forward_price=(
                        float(body["forward_price"])
                        if body.get("forward_price") not in (None, "")
                        else None
                    ),
                    use_broker_margin=bool(body.get("use_broker_margin", True)),
                    charges_profile=str(body.get("charges_profile", "zerodha")),
                    charges_overrides=body.get("charges_overrides") if isinstance(body.get("charges_overrides"), dict) else None,
                ),
            )

        if path == "/api/streak/deployments/start":
            return 200, service.start_deployment(body)

        if len(parts) == 5 and parts[0] == "api" and parts[1] == "streak" and parts[2] == "deployments" and parts[4] == "action":
            return (
                200,
                service.control_deployment(
                    parts[3],
                    str(body.get("action", "")),
                    pause_mode=body.get("pause_mode"),
                    flatten_on_pause=bool(body.get("flatten_on_pause", False)),
                    transfer_to_broker_stops=bool(body.get("transfer_to_broker_stops", False)),
                ),
            )

        if len(parts) == 6 and parts[0] == "api" and parts[1] == "streak" and parts[2] == "deployments" and parts[3] == "alerts" and parts[5] == "action":
            return 200, service.resolve_deployment_alert(parts[4], str(body.get("action", "")))

        if path == "/api/streak/plugins/python":
            return (
                200,
                service.save_python_plugin(
                    kind=str(body.get("kind", "screen")),
                    filename=str(body.get("filename", "")),
                    code=str(body.get("code", "")),
                ),
            )

        if path == "/api/streak/scanners/alerts":
            return 200, service.save_scanner_alert(body)

        if len(parts) == 6 and parts[0] == "api" and parts[1] == "streak" and parts[2] == "scanners" and parts[3] == "alerts" and parts[5] == "action":
            return (
                200,
                service.control_scanner_alert(
                    parts[4],
                    str(body.get("action", "")),
                    force_off_hours=bool(body.get("force_off_hours", False)),
                ),
            )

        if path == "/api/streak/orders/quick":
            return 200, service.place_quick_order(body)

        if path == "/api/streak/deployments/reconcile":
            dep_id = body.get("deployment_id") if isinstance(body, dict) else None
            return 200, service.reconcile_deployments(deployment_id=dep_id)

        if path == "/api/streak/deployments/reconcile-stops":
            dep_id = body.get("deployment_id") if isinstance(body, dict) else None
            return (
                200,
                service.reconcile_protective_stops(
                    deployment_id=dep_id,
                    auto_place_missing_stops=bool(body.get("auto_place_missing_stops", True)) if isinstance(body, dict) else True,
                    auto_square_off_unprotected=bool(body.get("auto_square_off_unprotected", False)) if isinstance(body, dict) else False,
                ),
            )

        if path == "/api/streak/oms/resolve":
            return 200, service.resolve_manual_oms_order(body)

        if path == "/api/streak/oms/cancel":
            return 200, service.cancel_oms_order(body)

        if path == "/api/streak/oms/cancel-all":
            return 200, service.cancel_all_oms_orders(body)

        if path == "/api/live/depth/mode":
            return (
                200,
                service.set_market_depth_mode(
                    levels=int(body.get("levels", 5) or 5),
                    broker_id=body.get("broker_id") or body.get("broker"),
                ),
            )

        if path == "/api/universes/snapshots":
            return 200, service.save_universe_snapshot(body)

        if path == "/api/universes/snapshots/sync-history":
            indices = body.get("indices") if isinstance(body.get("indices"), list) else None
            return 200, service.sync_universe_history(indices=indices)

        if path == "/api/admin/backup":
            return (
                200,
                service.create_db_backup(
                    label=str(body.get("label") or ""),
                    include=body.get("include") if isinstance(body.get("include"), list) else None,
                ),
            )

        if path == "/api/admin/restore":
            return (
                200,
                service.restore_db_backup(
                    snapshot_id=str(body.get("snapshot_id") or ""),
                    targets=body.get("targets") if isinstance(body.get("targets"), list) else None,
                ),
            )

        if path == "/api/security/claim":
            try:
                return (
                    200,
                    service.claim_admin_passcode(
                        str(body.get("passcode", "")),
                        bootstrap_code=str(body.get("bootstrap_code") or "") or None,
                        client_key=client_ip,
                    ),
                )
            except RateLimitError as exc:
                return 429, {"detail": str(exc), "retry_after_sec": exc.retry_after_sec}
            except PermissionError as exc:
                return 401, {"detail": str(exc)}

        if path == "/api/security/login":
            try:
                return (
                    200,
                    service.login_admin(
                        str(body.get("passcode") or body.get("token") or ""),
                        client_key=client_ip,
                    ),
                )
            except RateLimitError as exc:
                return 429, {"detail": str(exc), "retry_after_sec": exc.retry_after_sec}
            except PermissionError as exc:
                return 401, {"detail": str(exc)}

        if path == "/api/notifications/telegram":
            return 200, service.update_telegram_settings(body)

        if path == "/api/notifications/telegram/test":
            return 200, service.send_telegram_test()

        if path == "/api/data/corporate-actions":
            return (
                200,
                service.record_corporate_action(
                    symbol=str(body.get("symbol") or ""),
                    exchange=str(body.get("exchange") or "NSE"),
                    ex_date=str(body.get("ex_date") or ""),
                    action_type=str(body.get("action_type") or ""),
                    ratio=(None if body.get("ratio") in (None, "") else float(body["ratio"])),
                    adjustment_factor=(
                        None
                        if body.get("adjustment_factor") in (None, "")
                        else float(body["adjustment_factor"])
                    ),
                    dividend_amount=float(body.get("dividend_amount") or 0.0),
                    purpose=str(body.get("purpose") or ""),
                    source=str(body.get("source") or "manual"),
                ),
            )

        if path == "/api/data/corporate-actions/sync":
            syms = body.get("symbols") if isinstance(body.get("symbols"), list) else None
            return (
                200,
                service.sync_corporate_actions(
                    symbol=(str(body["symbol"]).strip() if body.get("symbol") not in (None, "") else None),
                    symbols=syms,
                    exchange=str(body.get("exchange") or "NSE"),
                    force=True if body.get("force") is None else bool(body.get("force")),
                ),
            )

        return None
    except UnadjustedCorporateActionError as exc:
        return 422, {"detail": str(exc), **exc.to_dict()}
    except ValueError as exc:
        return 400, {"detail": str(exc)}
    except Exception as exc:
        return 500, {"detail": str(exc)}


def dispatch_api_delete(path: str, service: Any) -> DispatchResult:
    """Dispatch canonical JSON DELETE `/api/...` routes."""
    parts = path.strip("/").split("/")
    try:
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "streak" and parts[2] == "rules":
            return 200, service.delete_visual_rule(parts[3])
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "streak" and parts[2] == "baskets":
            return 200, service.delete_basket(parts[3])
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "streak" and parts[2] == "deployments":
            return 200, service.control_deployment(parts[3], "delete")
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "brokers" and parts[3] == "analytics-token":
            return 200, service.clear_analytics_token(parts[2])
        if len(parts) == 5 and parts[0] == "api" and parts[1] == "streak" and parts[2] == "scanners" and parts[3] == "alerts":
            return 200, service.delete_scanner_alert(parts[4])
        return None
    except ValueError as exc:
        return 400, {"detail": str(exc)}
    except Exception as exc:
        return 500, {"detail": str(exc)}
