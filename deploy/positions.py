"""
deploy/positions.py
===================
Open position ledger, verified fill accounting, MTM/charges calculation,
flatten/square-off, and pause-time stop transfer (`PositionBook`).
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from backtest.risk_rules import initial_stop_price
from broker.base import BrokerBase, OrderRequest, OrderStatus, make_broker_tag
from charges.calculator import ChargesConfig, charges_engine
from deploy.helpers import _deterministic_client_order_id, _now_ist
from execution.simulator import EMERGENCY_FLATTEN_PROTECTION_PCT

logger = logging.getLogger(__name__)


class PositionBook:
    """Position ledger and verified fill accounting collaborator."""

    def _apply_verified_fill_locked(
        self,
        rt: Dict[str, Any],
        symbol: str,
        side: str,
        qty: int,
        price: float,
        reason: str,
        cfg: ChargesConfig,
        broker_order_id: str = "",
    ) -> Dict[str, Any]:
        """
        Update deployment cash, signed position (+qty long, -qty short), charges,
        and realized P&L STRICTLY from a verified fill delta (`qty > 0`).
        Supports both full and partial fills cleanly.
        """
        clean_side = side.strip().upper()
        txn = "BUY" if clean_side in {"BUY", "COVER"} else "SELL"
        leg = charges_engine.calculate_leg(side=txn, price=price, quantity=qty, cfg=cfg, include_slippage=False)
        leg_charges = leg.statutory_and_brokerage
        rt["total_charges"] = round(rt["total_charges"] + leg_charges, 2)

        pos = rt["positions"].get(symbol)
        sl_pct = float((rt.get("spec") or {}).get("stop_loss_pct") or 0.0)
        if clean_side == "BUY":
            outlay = (qty * price) + leg_charges
            rt["cash"] = round(rt["cash"] - outlay, 2)
            if pos is not None and int(pos["qty"]) > 0:
                old_qty = int(pos["qty"])
                new_qty = old_qty + qty
                avg_px = ((old_qty * float(pos["entry_price"])) + (qty * price)) / float(new_qty)
                pos["qty"] = new_qty
                pos["entry_price"] = round(avg_px, 4)
                pos["last_price"] = price
                pos["highest_price"] = max(float(pos["highest_price"]), price)
                pos["entry_charges"] = float(pos.get("entry_charges", 0.0)) + leg_charges
                if int(pos.get("trail_steps", -1)) < 0:
                    pos["active_stop"] = initial_stop_price(pos["entry_price"], False, sl_pct)
            else:
                rt["positions"][symbol] = {
                    "symbol": symbol,
                    "qty": qty,
                    "entry_price": price,
                    "last_price": price,
                    "highest_price": price,
                    "entry_charges": leg_charges,
                    "entry_at_ist": _now_ist(),
                    "active_stop": initial_stop_price(price, False, sl_pct),
                    "trail_steps": -1,
                    "broker_stop_order_id": "",
                    "broker_stop_coid": "",
                    "broker_stop_trigger_price": None,
                    "broker_stop_limit_price": None,
                    "broker_stop_order_type": "",
                }
            pos_now = rt["positions"][symbol]
            stop_info: Optional[Dict[str, Any]] = None
            if rt["exec_mode"] in {"live_auto", "paper"} and pos_now.get("active_stop") is not None:
                stop_info = self._place_or_update_protective_stop_locked(
                    rt,
                    symbol,
                    pos_now,
                    reason="AUTO_PROTECTIVE_STOP_ON_ENTRY",
                    broker_adapter=self._paper_adapter if rt["exec_mode"] == "paper" else None,
                )
            rt["last_note"] = f"BUY {qty} {symbol} @ ₹{price:.2f} (Charges ₹{leg_charges:.2f})."
            out_ev: Dict[str, Any] = {"kind": "fill", "side": "BUY", "symbol": symbol, "qty": qty, "price": price, "charges": round(leg_charges, 2), "broker_order_id": broker_order_id}
            if stop_info:
                out_ev["protective_stop"] = stop_info
            return out_ev

        if clean_side == "SHORT":
            outlay = (qty * price) + leg_charges
            rt["cash"] = round(rt["cash"] - outlay, 2)
            if pos is not None and int(pos["qty"]) < 0:
                old_abs = abs(int(pos["qty"]))
                new_abs = old_abs + qty
                avg_px = ((old_abs * float(pos["entry_price"])) + (qty * price)) / float(new_abs)
                pos["qty"] = -new_abs
                pos["entry_price"] = round(avg_px, 4)
                pos["last_price"] = price
                pos["highest_price"] = min(float(pos["highest_price"]), price)
                pos["entry_charges"] = float(pos.get("entry_charges", 0.0)) + leg_charges
                if int(pos.get("trail_steps", -1)) < 0:
                    pos["active_stop"] = initial_stop_price(pos["entry_price"], True, sl_pct)
            else:
                rt["positions"][symbol] = {
                    "symbol": symbol,
                    "qty": -qty,
                    "entry_price": price,
                    "last_price": price,
                    "highest_price": price,
                    "entry_charges": leg_charges,
                    "entry_at_ist": _now_ist(),
                    "active_stop": initial_stop_price(price, True, sl_pct),
                    "trail_steps": -1,
                    "broker_stop_order_id": "",
                    "broker_stop_coid": "",
                    "broker_stop_trigger_price": None,
                    "broker_stop_limit_price": None,
                    "broker_stop_order_type": "",
                }
            pos_now = rt["positions"][symbol]
            stop_info = None
            if rt["exec_mode"] in {"live_auto", "paper"} and pos_now.get("active_stop") is not None:
                stop_info = self._place_or_update_protective_stop_locked(
                    rt,
                    symbol,
                    pos_now,
                    reason="AUTO_PROTECTIVE_STOP_ON_ENTRY",
                    broker_adapter=self._paper_adapter if rt["exec_mode"] == "paper" else None,
                )
            rt["last_note"] = f"SHORT {qty} {symbol} @ ₹{price:.2f} (Charges ₹{leg_charges:.2f})."
            out_ev = {"kind": "fill", "side": "SHORT", "symbol": symbol, "qty": qty, "price": price, "charges": round(leg_charges, 2), "broker_order_id": broker_order_id}
            if stop_info:
                out_ev["protective_stop"] = stop_info
            return out_ev

        # Closing legs: SELL closes long (+qty), COVER closes short (-qty)
        if clean_side == "COVER" or (pos is not None and int(pos["qty"]) < 0):
            old_abs = abs(int(pos["qty"])) if pos else qty
            close_qty = min(qty, old_abs) if pos else qty
            entry_px = float(pos["entry_price"]) if pos else price
            prop_entry_chg = (float(pos.get("entry_charges", 0.0)) * (close_qty / float(old_abs))) if (pos and old_abs > 0) else 0.0
            gross_pnl = (entry_px - price) * close_qty
            total_rt_chg = prop_entry_chg + leg_charges
            net_pnl = gross_pnl - total_rt_chg
            rt["cash"] = round(rt["cash"] + (close_qty * entry_px) + gross_pnl - leg_charges, 2)
            rt["realized_pnl"] = round(rt["realized_pnl"] + net_pnl, 2)
            if pos is not None:
                rem_abs = old_abs - close_qty
                if rem_abs <= 0:
                    rt["positions"].pop(symbol, None)
                else:
                    pos["qty"] = -rem_abs
                    pos["entry_charges"] = max(0.0, float(pos.get("entry_charges", 0.0)) - prop_entry_chg)
            rt["last_note"] = f"COVER {close_qty} {symbol} @ ₹{price:.2f} | Net ₹{net_pnl:+,.2f} ({reason})."
            trade = self._record_trade_db(
                deployment_id=rt["id"],
                symbol=symbol,
                side="COVER",
                qty=close_qty,
                entry_price=entry_px,
                exit_price=price,
                gross_pnl=gross_pnl,
                charges=total_rt_chg,
                net_pnl=net_pnl,
                reason=reason,
                broker_order_id=broker_order_id,
            )
            return {"kind": "trade", "trade": trade, "broker_order_id": broker_order_id}

        # SELL closing LONG position (supports partial exit)
        old_qty = int(pos["qty"]) if pos else qty
        close_qty = min(qty, old_qty) if pos else qty
        entry_px = float(pos["entry_price"]) if pos else price
        prop_entry_chg = (float(pos.get("entry_charges", 0.0)) * (close_qty / float(old_qty))) if (pos and old_qty > 0) else 0.0
        gross_pnl = (price - entry_px) * close_qty
        total_rt_chg = prop_entry_chg + leg_charges
        net_pnl = gross_pnl - total_rt_chg
        rt["cash"] = round(rt["cash"] + (close_qty * price) - leg_charges, 2)
        rt["realized_pnl"] = round(rt["realized_pnl"] + net_pnl, 2)
        if pos is not None:
            rem_qty = old_qty - close_qty
            if rem_qty <= 0:
                rt["positions"].pop(symbol, None)
            else:
                pos["qty"] = rem_qty
                pos["entry_charges"] = max(0.0, float(pos.get("entry_charges", 0.0)) - prop_entry_chg)
        rt["last_note"] = f"SELL {close_qty} {symbol} @ ₹{price:.2f} | Net ₹{net_pnl:+,.2f} ({reason})."
        trade = self._record_trade_db(
            deployment_id=rt["id"],
            symbol=symbol,
            side="SELL",
            qty=close_qty,
            entry_price=entry_px,
            exit_price=price,
            gross_pnl=gross_pnl,
            charges=total_rt_chg,
            net_pnl=net_pnl,
            reason=reason,
            broker_order_id=broker_order_id,
        )
        return {"kind": "trade", "trade": trade, "broker_order_id": broker_order_id}

    def _execute_paper_fill_locked(
        self,
        rt: Dict[str, Any],
        symbol: str,
        side: str,
        qty: int,
        price: float,
        reason: str,
        cfg: ChargesConfig,
        broker_order_id: str = "",
    ) -> Dict[str, Any]:
        """Backwards-compatible alias delegating to `_apply_verified_fill_locked`."""
        return self._apply_verified_fill_locked(
            rt, symbol, side, qty, price, reason, cfg, broker_order_id=broker_order_id
        )


    def _flatten_deployment_positions_locked(
        self,
        rt: Dict[str, Any],
        *,
        reason: str = "OPERATOR_SQUARE_OFF",
        broker_adapter: Optional[BrokerBase] = None,
    ) -> Tuple[int, List[str]]:
        """Close all open positions on a deployment via opposing MARKET exit orders."""
        cfg = self._charges_cfg_for(rt["spec"])
        flattened = 0
        errors: List[str] = []
        for psym in list(rt["positions"].keys()):
            pos = rt["positions"].get(psym)
            if not pos:
                continue
            signed_q = int(pos["qty"])
            abs_q = abs(signed_q)
            if abs_q <= 0:
                continue
            close_side = "COVER" if signed_q < 0 else "SELL"
            px = float(pos.get("last_price") or pos.get("entry_price") or 0.0)
            sq_coid = _deterministic_client_order_id(
                rt["id"], psym, close_side, reason[:24], f"{pos.get('entry_at_ist') or _now_ist()}:{_now_ist()}"
            )
            try:
                if rt["exec_mode"] == "live_auto":
                    if pos.get("broker_stop_coid") or pos.get("broker_stop_order_id"):
                        self._cancel_protective_stop_locked(
                            rt, psym, pos, reason=f"FLATTEN:{reason[:20]}", broker_adapter=broker_adapter
                        )
                    contract = self._resolve_contract_locked(rt, psym)
                    adapter = self._adapter_for_mode("live_auto", broker_adapter=broker_adapter)
                    ord_type, lim_px, mp_pct = self._build_protected_order_spec_locked(
                        rt, close_side, px, contract, is_emergency=True
                    )
                    req = OrderRequest(
                        symbol=psym,
                        side=close_side,
                        quantity=abs_q,
                        exchange=rt["exchange"],
                        instrument_key=rt["instrument_keys"].get(psym, ""),
                        order_type=ord_type,
                        price=lim_px,
                        product=str(rt["spec"].get("product") or "MIS"),
                        client_order_id=sq_coid,
                        tag=f"adk:{rt['id'][:8]}",
                        market_protection=mp_pct,
                        metadata={
                            "reference_price": px,
                            "exchange": rt["exchange"],
                            "lot_size": contract.effective_lot_size,
                            "market_protection": mp_pct,
                            "emergency_flatten": reason.startswith("KILL_SWITCH"),
                        },
                    )
                    order_rec, delta_qty, fill_px = self._oms.submit_order(
                        req,
                        adapter,
                        deployment_id=rt["id"],
                        exec_mode="live_auto",
                        reason=reason,
                        reference_price=px,
                        contract=contract,
                    )
                    if str(order_rec.get("status") or "") == OrderStatus.REJECTED.value:
                        errors.append(f"{rt['id']}:{psym}: {order_rec.get('rejection_reason') or 'rejected'}")
                    else:
                        flattened += 1
                        if delta_qty > 0:
                            self._apply_verified_fill_locked(
                                rt,
                                psym,
                                close_side,
                                delta_qty,
                                fill_px or px,
                                reason,
                                cfg,
                                broker_order_id=str(order_rec.get("broker_order_id") or ""),
                            )
                elif rt["exec_mode"] == "live_alert":
                    self._create_alert_db(
                        deployment_id=rt["id"],
                        deployment_name=rt["name"],
                        symbol=psym,
                        exchange=rt["exchange"],
                        instrument_key=rt["instrument_keys"].get(psym, ""),
                        side=close_side,
                        qty=abs_q,
                        signal_price=px,
                        reason=reason,
                        product=str(rt["spec"].get("product") or "MIS"),
                    )
                    flattened += 1
                else:
                    self._execute_paper_fill_locked(rt, psym, close_side, abs_q, px, reason, cfg)
                    flattened += 1
            except Exception as exc:
                logger.error("Flatten failed for deployment=%s symbol=%s: %s", rt["id"], psym, exc, exc_info=True)
                errors.append(f"{rt['id']}:{psym}: {exc}")

        unreal = sum(
            (float(p["last_price"]) - float(p["entry_price"])) * int(p["qty"])
            for p in rt["positions"].values()
        )
        rt["unrealized_pnl"] = round(unreal, 2)
        return flattened, errors

    def _transfer_positions_to_broker_stops_locked(
        self,
        rt: Dict[str, Any],
        *,
        broker_adapter: Optional[BrokerBase] = None,
    ) -> Tuple[bool, List[Dict[str, Any]], List[str]]:
        """
        Transfer open deployment positions to resting broker-side SL-M stop orders before
        halting tick-driven SL/TP monitoring. Refuses to succeed if any position lacks a
        valid stop level or if the broker rejects the stop order.
        """
        sl_pct = float(rt["spec"].get("stop_loss_pct") or 0.0)
        adapter = self._adapter_for_mode(rt["exec_mode"], broker_adapter=broker_adapter)
        placed: List[Dict[str, Any]] = []
        errors: List[str] = []

        for psym, pos in list(rt["positions"].items()):
            signed_q = int(pos["qty"])
            abs_q = abs(signed_q)
            if abs_q <= 0:
                continue
            is_short = signed_q < 0
            entry_px = float(pos.get("entry_price") or 0.0)
            active_stop = pos.get("active_stop")
            if active_stop is not None and float(active_stop) > 0:
                stop_px = float(active_stop)
            elif sl_pct > 0 and entry_px > 0:
                stop_px = entry_px * (1.0 + sl_pct / 100.0) if is_short else entry_px * (1.0 - sl_pct / 100.0)
            else:
                errors.append(f"{psym}: no stop_loss_pct or active_stop configured")
                continue

            contract = self._resolve_contract_locked(rt, psym)
            stop_px = contract.normalize_price(stop_px)
            if stop_px <= 0:
                errors.append(f"{psym}: computed stop price <= 0")
                continue

            close_side = "COVER" if is_short else "SELL"
            stop_coid = _deterministic_client_order_id(
                rt["id"], psym, close_side, "BROKER_STOP", f"{pos.get('entry_at_ist') or _now_ist()}:{stop_px:.2f}"
            )
            req = OrderRequest(
                symbol=psym,
                side=close_side,
                quantity=abs_q,
                exchange=rt["exchange"],
                instrument_key=rt["instrument_keys"].get(psym, ""),
                order_type="SL-M",
                product=str(rt["spec"].get("product") or "MIS"),
                trigger_price=stop_px,
                client_order_id=stop_coid,
                tag=f"sl:{rt['id'][:8]}",
                metadata={
                    "reference_price": float(pos.get("last_price") or entry_px),
                    "exchange": rt["exchange"],
                    "lot_size": contract.effective_lot_size,
                    "broker_side_stop": True,
                },
            )
            try:
                order_rec, _dq, _px = self._oms.submit_order(
                    req,
                    adapter,
                    deployment_id=rt["id"],
                    exec_mode=rt["exec_mode"],
                    reason="PAUSE_TRANSFER_BROKER_STOP",
                    reference_price=stop_px,
                    contract=contract,
                )
                if str(order_rec.get("status") or "") == OrderStatus.REJECTED.value:
                    errors.append(f"{psym}: {order_rec.get('rejection_reason') or 'broker stop rejected'}")
                    continue
                pos["broker_stop_order_id"] = str(order_rec.get("broker_order_id") or order_rec.get("client_order_id") or "")
                pos["broker_stop_trigger_price"] = stop_px
                placed.append(
                    {
                        "symbol": psym,
                        "side": close_side,
                        "qty": abs_q,
                        "trigger_price": stop_px,
                        "broker_order_id": pos["broker_stop_order_id"],
                        "client_order_id": order_rec["client_order_id"],
                        "status": order_rec["status"],
                    }
                )
            except Exception as exc:
                logger.error("Broker stop transfer failed for %s:%s: %s", rt["id"], psym, exc, exc_info=True)
                errors.append(f"{psym}: {exc}")

        return (len(errors) == 0 and len(placed) == len(rt["positions"])), placed, errors

