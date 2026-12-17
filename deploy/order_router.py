"""
deploy/order_router.py
======================
Protected marketable-LIMIT order builder, broker-side & paper-side resting
protective SL/SL-M order lifecycle, live & paper OMS dispatch, order
cancellation, and kill-switch emergency handling (`OrderRouter`).
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

from backtest.risk_rules import initial_stop_price, is_intraday_timeframe
from broker.base import BrokerBase, InstrumentContract, OrderRequest, OrderStatus, make_broker_tag
from broker.registry import BrokerRegistry
from charges.calculator import ChargesConfig
from config import is_live_trading_enabled
from deploy.helpers import RiskInputUnavailableError, _deterministic_client_order_id, _now_ist
from execution.simulator import (
    DEFAULT_DERIVATIVE_MARKET_PROTECTION_PCT,
    DEFAULT_EQUITY_MARKET_PROTECTION_PCT,
    EMERGENCY_FLATTEN_PROTECTION_PCT,
    compute_marketable_limit_price,
)

logger = logging.getLogger(__name__)


class OrderRouter:
    """Order routing, protective-stop lifecycle, cancellation, and kill-switch collaborator."""

    def _handle_signal_locked(
        self,
        rt: Dict[str, Any],
        symbol: str,
        side: str,
        qty: int,
        price: float,
        reason: str,
        *,
        client_order_id: str = "",
    ) -> Optional[Dict[str, Any]]:
        mode = rt["exec_mode"]
        cfg = self._charges_cfg_for(rt["spec"])
        side_u = side.strip().upper()

        if mode == "paper":
            # C-06: Paper trading runs through the EXACT SAME RiskLimitManager gate,
            # canonical OrderRequest, shared execution simulator, and OMS pipeline as live!
            contract = self._resolve_contract_locked(rt, symbol)
            if side_u in {"SELL", "COVER"}:
                pos_obj = rt["positions"].get(symbol)
                open_abs = abs(int(pos_obj["qty"])) if pos_obj is not None else None
                check = self._risk.check_exit(
                    symbol=symbol,
                    quantity=qty,
                    price=price,
                    transaction_type=side_u,
                    open_position_qty=open_abs,
                )
            else:
                try:
                    p_open, p_gross, p_pend, p_loss = self._paper_risk_context_locked(rt)
                except RiskInputUnavailableError as exc:
                    block_reasons = list(exc.failures)
                    rt["last_note"] = f"Paper entry BLOCKED (risk input failure): {'; '.join(block_reasons)}"
                    self._audit.log(
                        event_type="RISK_INPUT_FAILURE",
                        actor="deploy_engine",
                        payload={"deployment_id": rt["id"], "exec_mode": "paper", "symbol": symbol, "side": side_u, "errors": block_reasons},
                    )
                    return {"kind": "blocked", "symbol": symbol, "side": side_u, "reasons": block_reasons}
                _ord_type_preview, lim_px_preview, _mp_preview = self._build_protected_order_spec_locked(
                    rt, side=side_u, ref_price=price, contract=contract
                )
                sym_exp_inr, strat_exp_inr = self._symbol_strategy_exposure_locked(rt, symbol, exec_mode_scope="paper")
                check = self._risk.check_entry(
                    symbol=symbol,
                    quantity=qty,
                    price=price,
                    transaction_type=side_u,
                    current_open_positions=p_open,
                    current_gross_exposure_inr=p_gross,
                    pending_exposure_inr=p_pend,
                    daily_loss_inr=p_loss,
                    watchdog_degraded=False,
                    exchange=rt["exchange"],
                    instrument_key=rt["instrument_keys"].get(symbol, ""),
                    contract=contract,
                    limit_price=lim_px_preview,
                    ltp=price,
                    symbol_exposure_inr=sym_exp_inr,
                    strategy_id=str(rt.get("strategy_id") or ""),
                    strategy_exposure_inr=strat_exp_inr,
                )
            if not check["allowed"]:
                block_reason = "; ".join(check["reasons"])
                rt["last_note"] = f"Paper order BLOCKED by risk gate ({block_reason})."
                return {"kind": "blocked", "symbol": symbol, "side": side_u, "reasons": check["reasons"]}

            # Cancel any active protective stop before manual/strategy exit in paper mode too
            if side_u in {"SELL", "COVER"}:
                pos_obj = rt["positions"].get(symbol)
                if pos_obj is not None and (pos_obj.get("broker_stop_coid") or pos_obj.get("broker_stop_order_id")):
                    cancel_res = self._cancel_protective_stop_locked(
                        rt, symbol, pos_obj, reason=f"SUPERSEDED_BY_{reason[:24]}", broker_adapter=self._paper_adapter
                    )
                    if cancel_res.get("already_filled"):
                        return {"kind": "already_closed_by_stop", "symbol": symbol, "side": side_u}

            order_type, limit_px, mp_pct = self._build_protected_order_spec_locked(
                rt,
                side=side_u,
                ref_price=price,
                contract=contract,
            )
            req = OrderRequest(
                symbol=symbol,
                side=side_u,
                quantity=qty,
                exchange=rt["exchange"],
                instrument_key=rt["instrument_keys"].get(symbol, ""),
                order_type=order_type,
                price=limit_px,
                market_protection=mp_pct,
                product=str(rt["spec"].get("product") or "MIS"),
                client_order_id=client_order_id,
                tag=f"paper:{rt['id']}",
                metadata={
                    "reference_price": price,
                    "market_protection": mp_pct,
                    "exchange": rt["exchange"],
                    "lot_size": contract.effective_lot_size,
                    "tick_size": contract.effective_tick_size,
                    "segment": contract.segment,
                    "is_intraday": is_intraday_timeframe(rt["timeframe"]),
                },
            )
            order_rec, delta_qty, fill_px = self._oms.submit_order(
                req,
                self._paper_adapter,
                deployment_id=rt["id"],
                exec_mode="paper",
                reason=reason,
                reference_price=price,
                contract=contract,
            )
            if delta_qty > 0:
                res = self._apply_verified_fill_locked(
                    rt,
                    symbol,
                    side_u,
                    delta_qty,
                    fill_px or price,
                    reason,
                    cfg,
                    broker_order_id=order_rec["broker_order_id"],
                )
                res["order"] = order_rec
                return res
            if str(order_rec.get("status") or "") in {OrderStatus.OPEN.value, OrderStatus.SUBMITTED.value, OrderStatus.PENDING.value}:
                return {"kind": "submitted", "symbol": symbol, "side": side_u, "status": order_rec["status"], "order": order_rec}
            return {"kind": "rejected", "order": order_rec, "error": order_rec.get("rejection_reason", "")}

        if mode == "live_alert":
            alert = self._create_alert_db(
                deployment_id=rt["id"],
                deployment_name=rt["name"],
                symbol=symbol,
                exchange=rt["exchange"],
                instrument_key=rt["instrument_keys"].get(symbol, ""),
                side=side_u,
                qty=qty,
                signal_price=price,
                reason=reason,
                product=str(rt["spec"].get("product") or "MIS"),
            )
            rt["last_note"] = f"1-Click Alert queued: {side_u} {qty} {symbol} @ ₹{price:.2f} ({reason})."
            self._audit.log(
                event_type="ACTIONABLE_ALERT_CREATED",
                actor="deploy_engine",
                payload={"deployment_id": rt["id"], "alert_id": alert["id"], "symbol": symbol, "side": side_u, "qty": qty, "price": price},
            )
            return {"kind": "alert", "alert": alert}

        # mode == "live_auto": Strictly split check_exit (always allowed) vs check_entry (account-wide, FAIL CLOSED on C-07!)
        contract = self._resolve_contract_locked(rt, symbol)
        if side_u in {"SELL", "COVER"}:
            pos_obj = rt["positions"].get(symbol)
            open_abs = abs(int(pos_obj["qty"])) if pos_obj is not None else None
            check = self._risk.check_exit(
                symbol=symbol,
                quantity=qty,
                price=price,
                transaction_type=side_u,
                open_position_qty=open_abs,
            )
        else:
            if contract.is_derivative:
                trading_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
                deriv_errs = contract.validate_for_live_execution(broker_id=trading_broker)
                if deriv_errs:
                    rt["last_note"] = f"Live entry BLOCKED — invalid derivative contract ({'; '.join(deriv_errs)})."
                    self._audit.log(
                        event_type="DERIVATIVE_CONTRACT_INVALID",
                        actor="deploy_engine",
                        payload={
                            "deployment_id": rt["id"],
                            "symbol": symbol,
                            "exchange": rt["exchange"],
                            "side": side_u,
                            "errors": deriv_errs,
                        },
                    )
                    return {"kind": "blocked", "symbol": symbol, "side": side_u, "reasons": deriv_errs}
            try:
                acct_open, acct_gross, pending_exp, daily_loss, wd_degraded, avail_margin = self._account_risk_context_locked(rt)
            except RiskInputUnavailableError as exc:
                block_reasons = list(exc.failures)
                msg = "; ".join(block_reasons)
                rt["last_note"] = f"Live entry BLOCKED — risk input unavailable ({msg})."
                logger.error(
                    "C-07 FAIL-CLOSED: Blocking live entry %s %s %s on deployment %s due to risk input failure: %s",
                    side_u, qty, symbol, rt["id"], msg,
                )
                self._audit.log(
                    event_type="RISK_INPUT_FAILURE",
                    actor="deploy_engine",
                    payload={
                        "deployment_id": rt["id"],
                        "symbol": symbol,
                        "side": side_u,
                        "qty": qty,
                        "errors": block_reasons,
                    },
                )
                try:
                    self._notifier.notify_event(
                        "RISK_INPUT_FAILURE",
                        f"Live Entry Blocked (Risk Input Error) — {rt['name']} ({symbol})",
                        block_reasons,
                    )
                except Exception:
                    pass
                return {"kind": "blocked", "symbol": symbol, "side": side_u, "reasons": block_reasons, "risk_input_failure": True}

            _ord_type_preview, lim_px_preview, _mp_preview = self._build_protected_order_spec_locked(
                rt, side=side_u, ref_price=price, contract=contract
            )
            sym_exp_inr, strat_exp_inr = self._symbol_strategy_exposure_locked(rt, symbol, exec_mode_scope="live")
            check = self._risk.check_entry(
                symbol=symbol,
                quantity=qty,
                price=price,
                transaction_type=side_u,
                current_open_positions=acct_open,
                current_gross_exposure_inr=acct_gross,
                pending_exposure_inr=pending_exp,
                daily_loss_inr=daily_loss,
                watchdog_degraded=wd_degraded,
                available_margin_inr=avail_margin,
                exchange=rt["exchange"],
                instrument_key=rt["instrument_keys"].get(symbol, ""),
                contract=contract,
                limit_price=lim_px_preview,
                ltp=price,
                symbol_exposure_inr=sym_exp_inr,
                strategy_id=str(rt.get("strategy_id") or ""),
                strategy_exposure_inr=strat_exp_inr,
            )
        if not check["allowed"]:
            block_reason = "; ".join(check["reasons"])
            rt["last_note"] = f"Auto-order BLOCKED by safety gate ({block_reason})."
            return {"kind": "blocked", "symbol": symbol, "side": side_u, "reasons": check["reasons"]}

        # C-03: Before dispatching a live exit, cancel the position's resting broker-side protective stop!
        if side_u in {"SELL", "COVER"}:
            pos_obj = rt["positions"].get(symbol)
            if pos_obj is not None and (pos_obj.get("broker_stop_coid") or pos_obj.get("broker_stop_order_id")):
                cancel_res = self._cancel_protective_stop_locked(
                    rt, symbol, pos_obj, reason=f"SUPERSEDED_BY_{reason[:24]}"
                )
                if cancel_res.get("already_filled"):
                    rt["last_note"] = f"Broker-side protective stop already closed {symbol}; skipped duplicate exit."
                    return {"kind": "already_closed_by_stop", "symbol": symbol, "side": side_u}

        return self._dispatch_live_broker_order_locked(
            rt, symbol, side_u, qty, price, reason, cfg, client_order_id=client_order_id
        )

    def _symbol_strategy_exposure_locked(
        self,
        rt: Dict[str, Any],
        symbol: str,
        *,
        exec_mode_scope: str = "live",
    ) -> Tuple[float, float]:
        """Compute current INR notional exposure for `symbol` and `rt['strategy_id']` across matching deployments."""
        sym_u = str(symbol or "").strip().upper()
        strat_id = str(rt.get("strategy_id") or "").strip()
        sym_exp = 0.0
        strat_exp = 0.0
        for dep in getattr(self, "_runtime", {}).values():
            is_paper = dep.get("exec_mode") == "paper"
            if (exec_mode_scope == "paper" and not is_paper) or (exec_mode_scope != "paper" and is_paper):
                continue
            dep_strat = str(dep.get("strategy_id") or "").strip()
            for p_sym, pos in (dep.get("positions") or {}).items():
                q_abs = abs(int(pos.get("qty") or 0))
                if q_abs <= 0:
                    continue
                px = float(pos.get("last_price") or pos.get("entry_price") or 0.0)
                val = q_abs * max(0.0, px)
                if str(p_sym).strip().upper() == sym_u:
                    sym_exp += val
                if strat_id and dep_strat == strat_id:
                    strat_exp += val
        return round(sym_exp, 2), round(strat_exp, 2)


    def _build_protected_order_spec_locked(
        self,
        rt: Dict[str, Any],
        side: str,
        ref_price: float,
        contract: InstrumentContract,
        *,
        is_emergency: bool = False,
    ) -> Tuple[str, Optional[float], float]:
        """
        C-03: Build protected marketable LIMIT parameters instead of raw naked MARKET orders.
        Returns `(order_type, limit_price, market_protection_pct)`.
        """
        spec = rt.get("spec") or {}
        default_band = (
            DEFAULT_DERIVATIVE_MARKET_PROTECTION_PCT
            if contract.is_derivative
            else DEFAULT_EQUITY_MARKET_PROTECTION_PCT
        )
        raw_band = spec.get("market_protection_pct")
        band_pct = float(raw_band) if raw_band is not None and float(raw_band) > 0 else default_band
        if is_emergency:
            band_pct = max(EMERGENCY_FLATTEN_PROTECTION_PCT, band_pct)

        exec_style = str(spec.get("live_order_type") or "MARKETABLE_LIMIT").strip().upper()
        if exec_style == "MARKET" or float(ref_price or 0.0) <= 0:
            return "MARKET", None, round(band_pct, 2)

        lim_px = compute_marketable_limit_price(
            side,
            float(ref_price),
            protection_pct=band_pct,
            tick_size=contract.effective_tick_size,
        )
        return "LIMIT", lim_px, round(band_pct, 2)

    def _place_or_update_protective_stop_locked(
        self,
        rt: Dict[str, Any],
        symbol: str,
        pos: Dict[str, Any],
        *,
        broker_adapter: Optional[BrokerBase] = None,
        reason: str = "AUTO_PROTECTIVE_STOP",
        force_new_order: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        C-03: Place or modify a broker-side protective SL / SL-M order for an open position.
        - Placed immediately upon verified live entry fill.
        - Modified in place on trailing stop ratchets or partial fill additions (with
          cancel-and-replace fallback if broker modify fails).
        """
        signed_q = int(pos.get("qty") or 0)
        abs_q = abs(signed_q)
        if abs_q <= 0:
            return None
        is_short = signed_q < 0
        spec = rt.get("spec") or {}
        sl_pct = float(spec.get("stop_loss_pct") or 0.0)
        active_stop = pos.get("active_stop")
        if active_stop is None or float(active_stop) <= 0:
            if sl_pct > 0 and float(pos.get("entry_price") or 0.0) > 0:
                active_stop = initial_stop_price(float(pos["entry_price"]), is_short, sl_pct)
                pos["active_stop"] = active_stop
            else:
                return None

        contract = self._resolve_contract_locked(rt, symbol)
        stop_px = contract.normalize_price(float(active_stop))
        if stop_px <= 0:
            return None

        close_side = "COVER" if is_short else "SELL"
        stop_type = str(spec.get("protective_stop_order_type") or "SL").strip().upper()
        if stop_type not in {"SL", "SL-M"}:
            stop_type = "SL"
        default_band = (
            DEFAULT_DERIVATIVE_MARKET_PROTECTION_PCT
            if contract.is_derivative
            else DEFAULT_EQUITY_MARKET_PROTECTION_PCT
        )
        band_pct = float(spec.get("market_protection_pct") or default_band)
        stop_limit_px: Optional[float] = (
            compute_marketable_limit_price(
                close_side, stop_px, protection_pct=band_pct, tick_size=contract.effective_tick_size
            )
            if stop_type == "SL"
            else None
        )

        adapter = self._adapter_for_mode(rt["exec_mode"], broker_adapter=broker_adapter)
        existing_coid = str(pos.get("broker_stop_coid") or "").strip()
        existing_oid = str(pos.get("broker_stop_order_id") or "").strip()
        existing_ident = existing_coid or existing_oid

        # If a protective stop is already active on this position, modify it in place!
        if existing_ident:
            prev_trig = pos.get("broker_stop_trigger_price")
            if prev_trig is not None and abs(float(prev_trig) - stop_px) < (contract.effective_tick_size / 2.0):
                rec_existing = self._oms.get_order_by_client_id(existing_coid) if existing_coid else self._oms.get_order_by_broker_id(existing_oid)
                if rec_existing and int(rec_existing.get("quantity") or 0) == abs_q and str(rec_existing.get("status") or "") in {"OPEN", "SUBMITTED", "PENDING"}:
                    return {
                        "action": "unchanged",
                        "broker_order_id": existing_oid,
                        "client_order_id": existing_coid,
                        "trigger_price": stop_px,
                        "limit_price": stop_limit_px,
                        "order_type": stop_type,
                    }
            mod = self._oms.modify_order(
                existing_ident,
                adapter,
                quantity=abs_q,
                trigger_price=stop_px,
                price=stop_limit_px,
                order_type=stop_type,
                reason=reason,
            )
            if mod.get("ok"):
                pos["broker_stop_trigger_price"] = stop_px
                pos["broker_stop_limit_price"] = stop_limit_px
                pos["broker_stop_order_type"] = stop_type
                self._audit.log(
                    event_type="PROTECTIVE_STOP_MODIFIED",
                    actor="deploy_engine",
                    payload={
                        "deployment_id": rt["id"],
                        "symbol": symbol,
                        "broker_order_id": existing_oid,
                        "trigger_price": stop_px,
                        "limit_price": stop_limit_px,
                        "qty": abs_q,
                        "reason": reason,
                    },
                )
                return {
                    "action": "modified",
                    "broker_order_id": existing_oid,
                    "client_order_id": existing_coid,
                    "trigger_price": stop_px,
                    "limit_price": stop_limit_px,
                    "order_type": stop_type,
                }
            # Modify failed (or broker requires cancel-replace) -> cancel old stop before placing fresh one
            try:
                self._oms.cancel_order(existing_ident, adapter, reason=f"REPLACE_STOP:{reason}", actor="deploy_engine")
            except Exception as exc:
                logger.warning("Failed cancelling old protective stop %s during replace: %s", existing_ident, exc)
            force_new_order = True

        stop_rev = int(pos.get("broker_stop_revision") or 0)
        if force_new_order:
            stop_rev += 1
            pos["broker_stop_revision"] = stop_rev
        rev_suffix = f":rev{stop_rev}" if stop_rev > 0 else ""
        stop_coid = _deterministic_client_order_id(
            rt["id"],
            symbol,
            close_side,
            "PROT_SL",
            f"{pos.get('entry_at_ist') or _now_ist()}:{stop_px:.2f}:{abs_q}{rev_suffix}",
        )
        req = OrderRequest(
            symbol=symbol,
            side=close_side,
            quantity=abs_q,
            exchange=rt["exchange"],
            instrument_key=rt["instrument_keys"].get(symbol, ""),
            order_type=stop_type,
            product=str(spec.get("product") or "MIS"),
            price=stop_limit_px,
            trigger_price=stop_px,
            client_order_id=stop_coid,
            tag=make_broker_tag(stop_coid, max_len=20),
            market_protection=round(band_pct, 2),
            metadata={
                "reference_price": float(pos.get("last_price") or pos.get("entry_price") or stop_px),
                "exchange": rt["exchange"],
                "lot_size": contract.effective_lot_size,
                "tick_size": contract.effective_tick_size,
                "broker_side_stop": True,
                "protective_stop": True,
                "market_protection": round(band_pct, 2),
            },
        )
        try:
            order_rec, _dq, _px = self._oms.submit_order(
                req,
                adapter,
                deployment_id=rt["id"],
                exec_mode=rt["exec_mode"],
                reason=reason,
                reference_price=stop_px,
                contract=contract,
            )
            if str(order_rec.get("status") or "") == OrderStatus.REJECTED.value:
                err_msg = str(order_rec.get("rejection_reason") or "protective stop rejected")
                logger.error("C-03 PROTECTIVE STOP REJECTED for %s:%s: %s", rt["id"], symbol, err_msg)
                self._audit.log(
                    event_type="PROTECTIVE_STOP_REJECTED",
                    actor="deploy_engine",
                    payload={"deployment_id": rt["id"], "symbol": symbol, "trigger_price": stop_px, "error": err_msg},
                )
                return {"action": "rejected", "error": err_msg, "trigger_price": stop_px}
            oid = str(order_rec.get("broker_order_id") or order_rec.get("client_order_id") or "")
            pos["broker_stop_order_id"] = oid
            pos["broker_stop_coid"] = str(order_rec.get("client_order_id") or stop_coid)
            pos["broker_stop_trigger_price"] = stop_px
            pos["broker_stop_limit_price"] = stop_limit_px
            pos["broker_stop_order_type"] = stop_type
            self._audit.log(
                event_type="PROTECTIVE_STOP_PLACED",
                actor="deploy_engine",
                payload={
                    "deployment_id": rt["id"],
                    "symbol": symbol,
                    "broker_order_id": oid,
                    "client_order_id": pos["broker_stop_coid"],
                    "order_type": stop_type,
                    "trigger_price": stop_px,
                    "limit_price": stop_limit_px,
                    "qty": abs_q,
                    "reason": reason,
                },
            )
            return {
                "action": "placed",
                "broker_order_id": oid,
                "client_order_id": pos["broker_stop_coid"],
                "order_type": stop_type,
                "trigger_price": stop_px,
                "limit_price": stop_limit_px,
                "status": order_rec.get("status"),
            }
        except Exception as exc:
            logger.error("C-03 protective stop submission error for %s:%s: %s", rt["id"], symbol, exc, exc_info=True)
            return {"action": "error", "error": str(exc), "trigger_price": stop_px}

    def _cancel_protective_stop_locked(
        self,
        rt: Dict[str, Any],
        symbol: str,
        pos: Dict[str, Any],
        *,
        reason: str = "EXIT_SUPERSEDED",
        broker_adapter: Optional[BrokerBase] = None,
    ) -> Dict[str, Any]:
        """C-03: Cancel active broker-side protective stop before submitting an opposing exit order."""
        ident = str(pos.get("broker_stop_coid") or pos.get("broker_stop_order_id") or "").strip()
        if not ident:
            return {"ok": True, "skipped": True}
        adapter = self._adapter_for_mode(rt["exec_mode"], broker_adapter=broker_adapter)
        rec = self._oms.get_order_by_client_id(ident) or self._oms.get_order_by_broker_id(ident)
        if rec and str(rec.get("status") or "") == OrderStatus.FILLED.value:
            return {"ok": False, "already_filled": True, "order": rec}
        try:
            res = self._oms.cancel_order(ident, adapter, reason=reason, actor="deploy_engine")
            pos["broker_stop_order_id"] = ""
            pos["broker_stop_coid"] = ""
            pos["broker_stop_trigger_price"] = None
            pos["broker_stop_limit_price"] = None
            pos["broker_stop_order_type"] = ""
            return res
        except Exception as exc:
            logger.warning("Failed cancelling protective stop %s for %s:%s: %s", ident, rt["id"], symbol, exc)
            return {"ok": False, "error": str(exc)}

    def _dispatch_live_broker_order_locked(
        self,
        rt: Dict[str, Any],
        symbol: str,
        side: str,
        qty: int,
        price: float,
        reason: str,
        cfg: ChargesConfig,
        *,
        client_order_id: str = "",
    ) -> Dict[str, Any]:
        if self._require_live_env_lock and not is_live_trading_enabled():
            msg = "Live trading master lock is ON (set ALGODESK_ENABLE_LIVE_TRADING=true to enable real broker orders)."
            rt["last_note"] = f"Live order blocked: {msg}"
            self._audit.log(
                event_type="LIVE_ORDER_BLOCKED_MASTER_LOCK",
                actor="deploy_engine",
                payload={"deployment_id": rt["id"], "symbol": symbol, "side": side, "qty": qty},
            )
            return {"kind": "blocked", "symbol": symbol, "side": side, "reasons": [msg]}

        trading_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
        adapter = self._broker_resolver(trading_broker)
        eff_coid = (client_order_id or "").strip() or f"adk-{uuid.uuid4().hex[:14]}"
        broker_tag = make_broker_tag(eff_coid, max_len=20)
        contract = self._resolve_contract_locked(rt, symbol)
        # C-03: Use marketable LIMIT with configured protection band (never raw naked MARKET by default!)
        ord_type, lim_px, mp_pct = self._build_protected_order_spec_locked(
            rt, side, price, contract, is_emergency=reason.startswith("KILL_SWITCH")
        )
        req = OrderRequest(
            symbol=symbol,
            side=side,
            quantity=qty,
            exchange=rt["exchange"],
            instrument_key=rt["instrument_keys"].get(symbol, ""),
            order_type=ord_type,
            price=lim_px,
            product=str(rt["spec"].get("product") or "MIS"),
            client_order_id=eff_coid,
            tag=broker_tag,
            algo_tag=f"ALGODESK-{rt['strategy_id'][:12].upper()}",
            market_protection=mp_pct,
            metadata={
                "exchange": rt["exchange"],
                "deployment_id": rt["id"],
                "reason": reason,
                "lot_size": contract.effective_lot_size,
                "tick_size": contract.effective_tick_size,
                "reference_price": price,
                "market_protection": mp_pct,
                "marketable_limit_price": lim_px,
            },
        )
        order_rec, delta_qty, fill_px = self._oms.submit_order(
            req,
            adapter,
            deployment_id=rt["id"],
            exec_mode=rt["exec_mode"],
            reason=reason,
            reference_price=price,
            contract=contract,
        )
        oid = str(order_rec.get("broker_order_id") or order_rec.get("client_order_id") or "")
        status = str(order_rec.get("status") or "")

        if status == OrderStatus.REJECTED.value:
            err_msg = str(order_rec.get("rejection_reason") or "Order rejected by broker")
            rt["last_note"] = f"Live order REJECTED on {trading_broker.upper()}: {err_msg}"
            return {
                "kind": "rejected",
                "symbol": symbol,
                "side": side,
                "broker_order_id": oid,
                "order": order_rec,
                "error": err_msg,
            }

        self._audit.log(
            event_type="LIVE_ORDER_SUBMITTED",
            actor="deploy_engine",
            payload={
                "deployment_id": rt["id"],
                "broker": trading_broker,
                "client_order_id": order_rec["client_order_id"],
                "broker_order_id": oid,
                "symbol": symbol,
                "exchange": rt["exchange"],
                "product": req.product,
                "side": side,
                "qty": qty,
                "status": status,
                "filled_qty": int(order_rec.get("filled_quantity") or 0),
                "reason": reason,
            },
        )

        # CRITICAL P0 INVARIANT: ONLY update positions/cash when broker explicitly reports a verified fill delta!
        if delta_qty > 0:
            res = self._apply_verified_fill_locked(
                rt,
                symbol,
                side,
                delta_qty,
                fill_px or price,
                reason,
                cfg,
                broker_order_id=oid,
            )
            res["order"] = order_rec
            return res

        rt["last_note"] = (
            f"Live order {status} on {trading_broker.upper()}: {side} {qty} {rt['exchange']}:{symbol} "
            f"(Order {oid}, awaiting broker fill confirmation)."
        )
        return {
            "kind": "submitted",
            "symbol": symbol,
            "side": side,
            "status": status,
            "broker_order_id": oid,
            "order": order_rec,
        }


    def _adapter_for_mode(
        self,
        exec_mode: str,
        *,
        broker_adapter: Optional[BrokerBase] = None,
    ) -> BrokerBase:
        if str(exec_mode or "").strip().lower() == "paper":
            return self._paper_adapter
        if broker_adapter is not None:
            return broker_adapter
        trading_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
        return self._broker_resolver(trading_broker)

    def cancel_order(
        self,
        order_identifier: str,
        *,
        reason: str = "Operator cancel",
        actor: str = "operator",
        broker_adapter: Optional[BrokerBase] = None,
        confirm_from_broker: bool = False,
    ) -> Dict[str, Any]:
        """Cancel a single OMS order (including all child slices) using the matching broker or paper adapter."""
        rec = self._oms.get_order_by_client_id(order_identifier) or self._oms.get_order_by_broker_id(order_identifier)
        if rec is None:
            raise ValueError(f"OMS order '{order_identifier}' not found.")
        adapter = self._adapter_for_mode(str(rec.get("exec_mode") or "live_auto"), broker_adapter=broker_adapter)
        res = self._oms.cancel_order(
            rec["client_order_id"],
            adapter,
            reason=reason,
            actor=actor,
            confirm_from_broker=confirm_from_broker,
        )
        self._broadcast("deployments:update")
        return res

    def cancel_all_orders(
        self,
        *,
        deployment_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        symbol: Optional[str] = None,
        side: Optional[str] = None,
        reason: str = "Cancel all active orders",
        actor: str = "operator",
        broker_adapter: Optional[BrokerBase] = None,
        include_paper: bool = True,
        include_untracked_broker_orders: bool = False,
        confirm_from_broker: bool = False,
    ) -> Dict[str, Any]:
        """Cancel all working OMS orders for a deployment, tenant, or globally across live & paper adapters."""
        summaries: List[Dict[str, Any]] = []
        total_cancelled_orders = 0
        total_cancelled_slices = 0
        all_failed: List[Any] = []

        # Live broker adapter
        live_adapter: Optional[BrokerBase] = broker_adapter
        if live_adapter is None:
            try:
                trading_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
                live_adapter = self._broker_resolver(trading_broker)
            except Exception as exc:
                logger.warning("cancel_all_orders live broker lookup skipped: %s", exc)

        if live_adapter is not None and getattr(live_adapter, "name", "") != "paper":
            live_res = self._oms.cancel_all(
                live_adapter,
                deployment_id=deployment_id,
                tenant_id=tenant_id,
                symbol=symbol,
                side=side,
                reason=reason,
                actor=actor,
                include_untracked_broker_orders=include_untracked_broker_orders,
                confirm_from_broker=confirm_from_broker,
            )
            summaries.append(live_res)
            total_cancelled_orders += int(live_res.get("cancelled_orders") or 0)
            total_cancelled_slices += int(live_res.get("cancelled_slices") or 0)
            all_failed.extend(live_res.get("failed") or [])
            all_failed.extend(live_res.get("untracked_failed") or [])

        if include_paper:
            paper_res = self._oms.cancel_all(
                self._paper_adapter,
                deployment_id=deployment_id,
                tenant_id=tenant_id,
                broker_id="paper",
                symbol=symbol,
                side=side,
                reason=reason,
                actor=actor,
                include_untracked_broker_orders=False,
                confirm_from_broker=confirm_from_broker,
            )
            summaries.append(paper_res)
            total_cancelled_orders += int(paper_res.get("cancelled_orders") or 0)
            total_cancelled_slices += int(paper_res.get("cancelled_slices") or 0)
            all_failed.extend(paper_res.get("failed") or [])

        self._broadcast("deployments:update")
        return {
            "ok": len(all_failed) == 0,
            "deployment_id": deployment_id,
            "tenant_id": tenant_id,
            "cancelled_orders": total_cancelled_orders,
            "cancelled_slices": total_cancelled_slices,
            "failed": all_failed,
            "summaries": summaries,
            "cancelled_at_ist": _now_ist(),
        }


    def on_kill_switch_engaged(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        """
        Emergency handler invoked automatically by KillSwitchController.engage():
        1. Cancels all active working orders via OMS (live + paper + untracked broker orders).
        2. Configurably flattens all open positions (if `flatten_positions=True`).
        3. Pauses deployments cleanly — keeping `PAUSED_PROTECTING` active for any remaining
           open positions when `flatten_positions=False` so positions are never left unmonitored.
        """
        reason = str(ctx.get("reason") or "Emergency kill switch engaged")
        actor = str(ctx.get("actor") or "operator")
        cancel_open = bool(ctx.get("cancel_open_orders", True))
        flatten = bool(ctx.get("flatten_positions", False))
        tenant_id = ctx.get("tenant_id")
        broker_adapter = ctx.get("broker_adapter")
        already_cancelled_broker = bool(ctx.get("already_cancelled_broker", False))

        orders_cancelled = 0
        cancel_errors: List[str] = []
        positions_flattened = 0
        flatten_errors: List[str] = []
        deployments_affected: List[str] = []
        handled_broker_cancel = already_cancelled_broker
        handled_broker_flatten = False

        live_adapter: Optional[BrokerBase] = broker_adapter
        if live_adapter is None:
            try:
                trading_broker = str(ctx.get("trading_broker") or self._selections.load().get("trading_broker") or "upstox").strip().lower()
                live_adapter = self._broker_resolver(trading_broker)
            except Exception as exc:
                logger.warning("Kill-switch deployment handler live broker lookup skipped: %s", exc)

        # 1) Cancel ALL working OMS orders via dedicated lock-free emergency path (live + paper) (I-01)
        if cancel_open:
            if not already_cancelled_broker and live_adapter is not None and getattr(live_adapter, "name", "") != "paper":
                try:
                    if getattr(getattr(live_adapter, "capabilities", None), "supports_trading", True):
                        if hasattr(self._oms, "emergency_cancel_all"):
                            c_live = self._oms.emergency_cancel_all(
                                live_adapter,
                                tenant_id=tenant_id,
                                reason=f"KILL_SWITCH: {reason}",
                                actor=actor,
                                include_untracked_broker_orders=True,
                            )
                        else:
                            c_live = self._oms.cancel_all(
                                live_adapter,
                                tenant_id=tenant_id,
                                reason=f"KILL_SWITCH: {reason}",
                                actor=actor,
                                include_untracked_broker_orders=True,
                            )
                        orders_cancelled += int(c_live.get("cancelled_slices") or 0)
                        for item in c_live.get("failed") or []:
                            cancel_errors.append(f"{item.get('client_order_id')}: {item.get('detail') or item.get('failed_slices')}")
                        for item in c_live.get("untracked_failed") or []:
                            cancel_errors.append(f"{item.get('order_id')}: {item.get('error')}")
                        handled_broker_cancel = True
                except Exception as exc:
                    logger.error("Kill-switch live OMS cancel_all failed: %s", exc, exc_info=True)
                    cancel_errors.append(f"live cancel_all: {exc}")

            try:
                if hasattr(self._oms, "emergency_cancel_all"):
                    c_paper = self._oms.emergency_cancel_all(
                        self._paper_adapter,
                        tenant_id=tenant_id,
                        reason=f"KILL_SWITCH: {reason}",
                        actor=actor,
                        include_untracked_broker_orders=False,
                    )
                else:
                    c_paper = self._oms.cancel_all(
                        self._paper_adapter,
                        tenant_id=tenant_id,
                        broker_id="paper",
                        reason=f"KILL_SWITCH: {reason}",
                        actor=actor,
                    )
                orders_cancelled += int(c_paper.get("cancelled_slices") or 0)
                for item in c_paper.get("failed") or []:
                    cancel_errors.append(f"paper:{item.get('client_order_id')}: {item.get('detail') or item.get('failed_slices')}")
            except Exception as exc:
                logger.error("Kill-switch paper OMS cancel_all failed: %s", exc, exc_info=True)
                cancel_errors.append(f"paper cancel_all: {exc}")

        # 2) Flatten (if configured) or switch running deployments into PAUSED_PROTECTING / PAUSED
        flattened_live_syms: Set[str] = set()
        with self._lock:
            for did, rt in list(self._runtime.items()):
                if rt["status"] == "STOPPED":
                    continue
                deployments_affected.append(did)
                if flatten and rt["positions"]:
                    if rt["exec_mode"] == "live_auto":
                        flattened_live_syms.update(rt["positions"].keys())
                    fl_cnt, fl_errs = self._flatten_deployment_positions_locked(
                        rt,
                        reason=f"KILL_SWITCH_FLATTEN: {reason}",
                        broker_adapter=live_adapter,
                    )
                    positions_flattened += fl_cnt
                    flatten_errors.extend(fl_errs)
                    if not rt["positions"]:
                        rt["stop_event"].set()
                        rt["status"] = "PAUSED"
                        rt["protection_mode"] = "flattened"
                        rt["last_note"] = f"Kill switch engaged: working orders cancelled and {fl_cnt} position(s) flattened."
                    else:
                        # Live market exit orders submitted awaiting broker fill confirmation -> keep protecting until flat
                        rt["status"] = "PAUSED_PROTECTING"
                        rt["protection_mode"] = "flattening"
                        rt["last_note"] = f"Kill switch engaged: flatten order(s) submitted for {len(rt['positions'])} position(s)."
                elif rt["positions"]:
                    # Keep tick-driven SL/TP protection active; block all new entries!
                    rt["status"] = "PAUSED_PROTECTING"
                    rt["protection_mode"] = "tick_sl_tp"
                    rt["last_note"] = (
                        f"Kill switch engaged (entries halted): tick-driven SL/TP protection active for "
                        f"{len(rt['positions'])} open position(s)."
                    )
                else:
                    rt["stop_event"].set()
                    rt["status"] = "PAUSED"
                    rt["protection_mode"] = "flat"
                    rt["last_note"] = f"Kill switch engaged: paused cleanly ({reason})."
                self._persist_deployment_locked(rt)

        # 3) If flatten_positions=True, also flatten any remaining open positions directly on live broker
        if flatten and live_adapter is not None and getattr(live_adapter, "name", "") != "paper":
            try:
                if getattr(getattr(live_adapter, "capabilities", None), "supports_trading", True):
                    handled_broker_flatten = True
                    for pos in list(live_adapter.get_positions() or []):
                        sym = str(getattr(pos, "symbol", "") or "").strip().upper()
                        if not sym or sym in flattened_live_syms:
                            continue
                        signed_q = int(getattr(pos, "signed_quantity", 0) or 0)
                        abs_q = abs(signed_q)
                        if abs_q <= 0:
                            continue
                        close_side = "COVER" if signed_q < 0 else "SELL"
                        exch = str(getattr(pos, "exchange", "NSE") or "NSE").strip().upper()
                        prod = str(getattr(pos, "product", "MIS") or "MIS").strip().upper()
                        ikey = str(getattr(pos, "instrument_key", "") or "")
                        ref_px = float(getattr(pos, "last_price", 0.0) or getattr(pos, "average_price", 0.0) or 0.0)
                        lim_px = (
                            compute_marketable_limit_price(close_side, ref_px, protection_pct=EMERGENCY_FLATTEN_PROTECTION_PCT)
                            if ref_px > 0
                            else None
                        )
                        req = OrderRequest(
                            symbol=sym,
                            side=close_side,
                            quantity=abs_q,
                            exchange=exch,
                            instrument_key=ikey,
                            order_type="LIMIT" if lim_px else "MARKET",
                            price=lim_px,
                            product=prod,
                            tag="KS_FLATTEN",
                            market_protection=EMERGENCY_FLATTEN_PROTECTION_PCT,
                            metadata={
                                "reference_price": ref_px,
                                "exchange": exch,
                                "market_protection": EMERGENCY_FLATTEN_PROTECTION_PCT,
                                "kill_switch_flatten": True,
                            },
                        )
                        rec, _dq, _px = self._oms.submit_order(
                            req,
                            live_adapter,
                            tenant_id=str(tenant_id or ""),
                            exec_mode="live_auto",
                            reason=f"KILL_SWITCH_FLATTEN: {reason}",
                            reference_price=ref_px,
                        )
                        if str(rec.get("status") or "") != OrderStatus.REJECTED.value:
                            positions_flattened += 1
                        else:
                            flatten_errors.append(f"broker:{sym}: {rec.get('rejection_reason') or 'rejected'}")
            except Exception as exc:
                logger.error("Kill-switch broker position flatten failed: %s", exc, exc_info=True)
                flatten_errors.append(f"broker flatten: {exc}")

        self._refresh_deploy_ws_scope()
        self._broadcast("deployments:update")
        return {
            "ok": len(cancel_errors) == 0 and len(flatten_errors) == 0,
            "orders_cancelled": orders_cancelled,
            "cancel_errors": cancel_errors,
            "positions_flattened": positions_flattened,
            "flatten_errors": flatten_errors,
            "deployments_affected": deployments_affected,
            "handled_broker_cancel": handled_broker_cancel,
            "handled_broker_flatten": handled_broker_flatten,
        }

    # ── Operator Controls (Pause / Resume / Square-Off / Stop / Alerts) ──

