"""
web/services/trading.py
=======================
Preflight checks, kill switch, audit-chain verification, risk limits, strategy
deployments, OMS orders/cancel/reconcile, and quick order execution.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Dict, List, Optional

from baskets.store import basket_store
from broker.base import OrderRequest, OrderStatus
from broker.registry import BrokerRegistry, resolve_default_data_provider
from config import config
from core.audit import audit_trail
from core.instruments import instrument_index
from core.preflight import PreflightChecker, kill_switch_controller
from execution.oms import oms_manager
from notifications.telegram import telegram_notifier
from risk.limits import risk_limit_manager
from screener.universes import universe_resolver
from web.security import is_live_trading_enabled

logger = logging.getLogger(__name__)


def _ws():
    import web.service as _mod

    return _mod



class TradingServiceMixin:
    """Trading execution, deployments, OMS, risk limits, kill switch, and preflight."""

    def run_preflight(
        self,
        symbols: Optional[List[str]] = None,
        exchange: str = "NSE",
    ) -> Dict[str, Any]:
        sel = self._store.load()
        res = PreflightChecker.run_all(
            trading_broker=sel.get("trading_broker", "upstox"),
            data_connection=sel.get("data_connection", "upstox"),
            symbols=symbols,
            exchange=exchange,
        )
        return {
            **res,
            "kill_switch": kill_switch_controller.status(),
            "live_trading_enabled": is_live_trading_enabled(),
            "audit_verify": audit_trail.verify_chain(),
            "audit_events": audit_trail.list_events(limit=20),
        }

    def set_kill_switch(
        self,
        engaged: bool,
        reason: str = "",
        *,
        cancel_open_orders: bool = True,
        flatten_positions: Optional[bool] = None,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        t_broker = sel.get("trading_broker", "upstox")
        if engaged:
            eff_flatten = (
                bool(risk_limit_manager.load_limits().get("flatten_on_kill_switch", False))
                if flatten_positions is None
                else bool(flatten_positions)
            )
            broker_adapter = None
            try:
                broker_adapter = BrokerRegistry.get(t_broker)
            except Exception:
                pass
            event = kill_switch_controller.engage(
                reason=reason.strip() or "Manual emergency stop triggered from dashboard",
                actor="operator",
                trading_broker=t_broker,
                broker_adapter=broker_adapter,
                cancel_open_orders=bool(cancel_open_orders),
                flatten_positions=eff_flatten,
                oms=oms_manager,
                deployment_manager=_ws().deployment_manager,
            )
        else:
            event = kill_switch_controller.reset(
                reason=reason.strip() or "Operator cleared emergency kill switch from dashboard",
                actor="operator",
                trading_broker=t_broker,
            )
        return {
            **self.get_live_status(audit_limit=20),
            "event": event,
        }

    def verify_audit_chain(self, limit: int = 25) -> Dict[str, Any]:
        return {
            "ok": True,
            "verification": audit_trail.verify_chain(),
            "events": audit_trail.list_events(limit=limit),
        }

    # ── Phase 5: Screener, O(N) Backtester, Risk Console & Async Jobs ────


    def get_risk_status(self) -> Dict[str, Any]:
        sel = self._store.load()
        res = risk_limit_manager.evaluate(trading_broker=sel.get("trading_broker", "upstox"))
        return {
            **res,
            "watchdog": _ws().risk_watchdog.status(),
            "live_trading_enabled": is_live_trading_enabled(),
            "telegram": telegram_notifier.get_status(),
        }

    def update_risk_limits(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        risk_limit_manager.save_limits(updates, actor="operator")
        return self.get_risk_status()

    # ── Security, Telegram, OMS Reconciliation & Data History Catalog ─────


    def list_deployments(
        self,
        *,
        orders_limit: int = 200,
        orders_offset: int = 0,
        trades_limit: int = 200,
        trades_offset: int = 0,
    ) -> Dict[str, Any]:
        data = _ws().deployment_manager.list_deployments(
            orders_limit=orders_limit,
            orders_offset=orders_offset,
            trades_limit=trades_limit,
            trades_offset=trades_offset,
        )
        return {
            **data,
            "live_trading_enabled": is_live_trading_enabled(),
            "oms_orders": data.get("orders") if isinstance(data.get("orders"), list) else oms_manager.list_orders(limit=orders_limit, offset=orders_offset),
        }

    def start_deployment(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = resolve_default_data_provider(payload.get("provider"), selection_store=self._store)
        eff_exchange = str(payload.get("exchange") or "NSE").strip().upper()
        eff_tf = str(payload.get("timeframe") or "1day").strip().lower()

        raw_symbols = payload.get("symbols") if isinstance(payload.get("symbols"), list) else []
        clean_symbols = [str(s).strip().upper() for s in raw_symbols if str(s).strip()]
        basket_id = str(payload.get("basket_id") or "").strip()
        universe_id = str(payload.get("universe") or "").strip().upper()

        if basket_id and not clean_symbols:
            b = basket_store.get(basket_id)
            if not b or not b.get("symbols"):
                raise ValueError(f"Basket '{basket_id}' not found or has no symbols.")
            clean_symbols = [str(s).strip().upper() for s in b["symbols"] if str(s).strip()]
        elif universe_id and universe_id != "CUSTOM" and not clean_symbols:
            bundle = universe_resolver.resolve(
                universe=universe_id,
                custom_symbols=None,
                exchange=eff_exchange,
                timeframe=eff_tf,
            )
            clean_symbols = list(bundle.get("symbols") or [])
            if not clean_symbols:
                raise ValueError(f"No symbols resolved for universe '{universe_id}'.")

        raw_cpt = payload.get("capital_per_trade")
        eff_cpt = None if raw_cpt in (None, "") else float(raw_cpt)
        raw_sq = payload.get("intraday_square_off_time")
        eff_sq = str(raw_sq).strip() if raw_sq not in (None, "") else None
        return _ws().deployment_manager.deploy(
            name=payload.get("name"),
            exec_mode=str(payload.get("exec_mode") or "paper"),
            strategy_id=str(payload.get("strategy_id") or payload.get("strategy") or "ema_crossover"),
            rule_def=payload.get("rule_def") if isinstance(payload.get("rule_def"), dict) else None,
            params=payload.get("params") if isinstance(payload.get("params"), dict) else None,
            symbols=clean_symbols if clean_symbols else None,
            exchange=eff_exchange,
            timeframe=eff_tf,
            initial_capital=float(payload.get("initial_capital") or 500000.0),
            allocation_mode=str(payload.get("allocation_mode") or "shared_pool"),
            capital_per_trade=eff_cpt,
            max_open_positions=int(payload.get("max_open_positions") or 5),
            risk_per_trade_pct=float(payload.get("risk_per_trade_pct") or 1.5),
            stop_loss_pct=3.0 if payload.get("stop_loss_pct") in (None, "") else float(payload.get("stop_loss_pct")),
            take_profit_pct=7.0 if payload.get("take_profit_pct") in (None, "") else float(payload.get("take_profit_pct")),
            trailing_sl_pct=0.0 if payload.get("trailing_sl_pct") in (None, "") else float(payload.get("trailing_sl_pct")),
            trail_trigger_pct=0.0 if payload.get("trail_trigger_pct") in (None, "") else float(payload.get("trail_trigger_pct")),
            trail_step_pct=0.0 if payload.get("trail_step_pct") in (None, "") else float(payload.get("trail_step_pct")),
            intraday_square_off_time=eff_sq,
            short_intraday_only=True if payload.get("short_intraday_only") is None else bool(payload.get("short_intraday_only")),
            charges_profile=str(payload.get("charges_profile") or "zerodha"),
            segment=(str(payload.get("segment")).strip() if payload.get("segment") not in (None, "") else None),
            charges_overrides=payload.get("charges_overrides") if isinstance(payload.get("charges_overrides"), dict) else None,
            product=(str(payload.get("product")).strip() if payload.get("product") not in (None, "") else None),
            side=str(payload.get("side") or "BUY"),
            evaluation_mode=str(payload.get("evaluation_mode") or "completed_bar"),
            provider=eff_provider,
            poll_interval_sec=float(payload.get("poll_interval_sec") or 2.0),
            backtest_run_id=payload.get("backtest_run_id"),
            indicator_backend=payload.get("indicator_backend") or payload.get("backend"),
            backtest_indicator_backend=payload.get("backtest_indicator_backend"),
            enforce_min_warmup=True if payload.get("enforce_min_warmup") is None else bool(payload.get("enforce_min_warmup")),
        )

    def reconcile_deployments(self, deployment_id: Optional[str] = None) -> Dict[str, Any]:
        return _ws().deployment_manager.reconcile_orders(deployment_id=deployment_id)

    def reconcile_protective_stops(
        self,
        *,
        deployment_id: Optional[str] = None,
        auto_place_missing_stops: bool = True,
        auto_square_off_unprotected: bool = False,
    ) -> Dict[str, Any]:
        return _ws().deployment_manager.reconcile_protective_stops_on_startup(
            deployment_id=deployment_id,
            auto_place_missing_stop=auto_place_missing_stops,
            auto_squareoff_unprotected=auto_square_off_unprotected,
        )

    def get_paper_drift_report(
        self,
        *,
        deployment_id: Optional[str] = None,
        date_ist: Optional[str] = None,
    ) -> Dict[str, Any]:
        return _ws().deployment_manager.generate_paper_drift_report(
            deployment_id=deployment_id,
            date_ist=date_ist,
        )

    def list_oms_orders(
        self,
        deployment_id: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        eff_limit = max(1, min(1000, int(limit)))
        eff_offset = max(0, int(offset))
        total_count = oms_manager.count_orders(deployment_id=deployment_id)
        orders = oms_manager.list_orders(deployment_id=deployment_id, limit=eff_limit, offset=eff_offset)
        return {
            "ok": True,
            "orders": orders,
            "total_count": total_count,
            "limit": eff_limit,
            "offset": eff_offset,
            "truncated": (eff_offset + len(orders)) < total_count,
        }

    def list_oms_events(
        self,
        client_order_id: Optional[str] = None,
        limit: int = 200,
    ) -> Dict[str, Any]:
        return {
            "ok": True,
            "events": oms_manager.list_order_events(client_order_id=client_order_id, limit=limit),
        }

    def resolve_manual_oms_order(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        cid = str(payload.get("client_order_id") or "").strip()
        final_status = str(payload.get("final_status") or "").strip().upper()
        if not cid or not final_status:
            raise ValueError("client_order_id and final_status are required.")
        rec = oms_manager.resolve_manual_order(
            cid,
            final_status=final_status,
            filled_qty=int(payload["filled_qty"]) if payload.get("filled_qty") is not None else None,
            average_price=float(payload["average_price"]) if payload.get("average_price") is not None else None,
            broker_order_id=str(payload.get("broker_order_id") or "").strip() or None,
            note=str(payload.get("note") or ""),
            actor="operator",
        )
        return {"ok": True, "order": rec}

    def cancel_oms_order(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        cid = str(payload.get("client_order_id") or "").strip() or None
        bid = str(payload.get("broker_order_id") or "").strip() or None
        reason = str(payload.get("reason") or "operator_cancel").strip() or "operator_cancel"
        if not cid and not bid:
            raise ValueError("client_order_id or broker_order_id is required.")
        return _ws().deployment_manager.cancel_order(
            client_order_id=cid,
            broker_order_id=bid,
            reason=reason,
            actor="operator",
        )

    def cancel_all_oms_orders(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        body = payload if isinstance(payload, dict) else {}
        return _ws().deployment_manager.cancel_all_orders(
            deployment_id=str(body.get("deployment_id") or "").strip() or None,
            tenant_id=str(body.get("tenant_id") or "").strip() or None,
            broker_id=str(body.get("broker_id") or body.get("broker") or "").strip() or None,
            symbol=str(body.get("symbol") or "").strip() or None,
            side=str(body.get("side") or "").strip() or None,
            reason=str(body.get("reason") or "operator_cancel_all").strip() or "operator_cancel_all",
            actor="operator",
            include_untracked_broker_orders=bool(body.get("include_untracked_broker_orders", True)),
        )

    # ── Market Depth (L5 / L30), Data Quality, Universe Snapshots, Backups ─


    def control_deployment(
        self,
        deployment_id: str,
        action: str,
        *,
        pause_mode: Optional[str] = None,
        flatten_on_pause: bool = False,
        transfer_to_broker_stops: bool = False,
    ) -> Dict[str, Any]:
        return _ws().deployment_manager.control(
            deployment_id,
            action,
            pause_mode=pause_mode,
            flatten_on_pause=bool(flatten_on_pause),
            transfer_to_broker_stops=bool(transfer_to_broker_stops),
        )

    def resolve_deployment_alert(self, alert_id: str, action: str) -> Dict[str, Any]:
        return _ws().deployment_manager.resolve_alert(alert_id, action)

    def register_deployments_listener(self):
        return _ws().deployment_manager.register_listener()

    def unregister_deployments_listener(self, q) -> None:
        _ws().deployment_manager.unregister_listener(q)

    # ── Python Plugin Source Viewer / Safe Writer ────────────────────────


    def place_quick_order(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        symbol = str(payload.get("symbol") or "").strip().upper()
        if not symbol:
            raise ValueError("Trading symbol is required.")
        exchange = str(payload.get("exchange") or "").strip().upper()
        if not exchange:
            raise ValueError("Exchange (e.g. NSE, BSE, NFO, MCX) is required for live orders.")
        side = str(payload.get("side") or "BUY").strip().upper()
        if side not in {"BUY", "SELL", "SHORT", "COVER"}:
            raise ValueError("Order side must be BUY, SELL, SHORT, or COVER.")
        qty = int(payload.get("quantity") or 0)
        if qty < 1 or qty > 100_000:
            raise ValueError("Quantity must be between 1 and 100,000.")
        order_type = str(payload.get("order_type") or "MARKET").strip().upper()
        if order_type not in {"MARKET", "LIMIT"}:
            raise ValueError("Order type must be MARKET or LIMIT.")
        price = float(payload.get("price") or 0.0)
        if order_type == "LIMIT" and price <= 0:
            raise ValueError("Limit price must be greater than 0.")
        product = str(payload.get("product") or "MIS").strip().upper()
        if product not in {"MIS", "CNC", "NRML"}:
            product = "MIS"

        # 0) Master live-trading opt-in lock
        if not is_live_trading_enabled():
            raise ValueError(
                "Live order routing is disabled by default (ALGODESK_ENABLE_LIVE_TRADING=false). "
                "Set ALGODESK_ENABLE_LIVE_TRADING=true in .env and restart to enable real broker orders."
            )

        # 1) Hard Kill Switch check
        ks = kill_switch_controller.status()
        if ks.get("engaged"):
            raise ValueError(f"Order blocked: Emergency Kill Switch is engaged ({ks.get('reason') or 'operator stop'}).")

        sel = self._store.load()
        trading_broker = str(sel.get("trading_broker") or "upstox").strip().lower()

        # 2) Portfolio Risk Limits check (entry + notional guard)
        risk_eval = risk_limit_manager.evaluate(trading_broker=trading_broker)
        if risk_eval.get("status") == "BREACHED":
            first_breach = (risk_eval.get("breaches") or [{}])[0].get("message", "Portfolio risk limit breached.")
            raise ValueError(f"Order blocked by Risk Limits: {first_breach}")

        # 3) Multi-exchange 6-Gate Preflight verification
        preflight = self.run_preflight(symbols=[symbol], exchange=exchange)
        if not preflight.get("overall_ready"):
            failed = [c["message"] for c in (preflight.get("checks") or []) if not c.get("passed") and c.get("severity") == "ERROR"]
            reason_txt = failed[0] if failed else "Preflight safety gates did not pass."
            raise ValueError(f"Order blocked by Preflight ({trading_broker.upper()}): {reason_txt}")

        # 4) Route order through OMS to active Trading Broker
        instrument_key = ""
        try:
            hits = instrument_index.search(q=symbol, broker_id=trading_broker, limit=5)
            exact = next(
                (h for h in hits if str(h.get("trading_symbol", "")).upper() == symbol and str(h.get("exchange", "")).upper() == exchange),
                hits[0] if hits else None,
            )
            if exact:
                instrument_key = str(exact.get("instrument_key") or "")
        except Exception:
            pass

        adapter = BrokerRegistry.get(trading_broker)
        cid = str(payload.get("client_order_id") or f"quick-{uuid.uuid4().hex[:12]}")
        req = OrderRequest(
            symbol=symbol,
            exchange=exchange,
            side=side,
            quantity=qty,
            instrument_key=instrument_key,
            order_type=order_type,
            price=price if order_type == "LIMIT" else None,
            product=product,
            tag=f"algodesk:quick:{cid[-6:]}",
            algo_tag="ALGODESK-QUICK",
            client_order_id=cid,
        )
        contract = None
        try:
            contract = instrument_index.get_contract(symbol, exchange=exchange)
        except Exception:
            contract = None
        oms_rec, _delta_qty, _fill_px = oms_manager.submit_order(
            req,
            adapter,
            deployment_id="quick_order",
            exec_mode="live_auto",
            reason="quick_order",
            reference_price=price,
            contract=contract,
        )
        oms_status = str(oms_rec.get("status") or "")
        if oms_status == OrderStatus.REJECTED.value:
            err_msg = str(oms_rec.get("rejection_reason") or "Order rejected by broker.")
            audit_trail.log(
                event_type="QUICK_ORDER_REJECTED",
                actor="operator",
                broker_id=trading_broker,
                details={
                    "client_order_id": oms_rec.get("client_order_id"),
                    "broker_order_id": oms_rec.get("broker_order_id"),
                    "symbol": symbol,
                    "exchange": exchange,
                    "side": side,
                    "quantity": qty,
                    "product": product,
                    "reason": err_msg,
                },
            )
            raise ValueError(f"Broker rejected quick order: {err_msg}")

        order_id = str(oms_rec.get("broker_order_id") or oms_rec.get("client_order_id") or "")
        audit_trail.log(
            event_type="QUICK_ORDER_PLACED",
            actor="operator",
            broker_id=trading_broker,
            details={
                "client_order_id": oms_rec.get("client_order_id"),
                "order_id": order_id,
                "status": oms_status,
                "symbol": symbol,
                "exchange": exchange,
                "side": side,
                "quantity": qty,
                "order_type": order_type,
                "price": price,
                "product": product,
            },
        )
        return {
            "ok": True,
            "broker": trading_broker,
            "order_id": order_id,
            "client_order_id": oms_rec.get("client_order_id"),
            "status": oms_status,
            "symbol": symbol,
            "exchange": exchange,
            "side": side,
            "quantity": qty,
            "order_type": order_type,
            "product": product,
            "message": f"{side} {qty} {exchange}:{symbol} ({product}) submitted to {trading_broker.upper()} ({oms_status}, ID: {order_id}).",
        }


