"""
deploy/reconciliation.py
------------------------
Order, protective-stop, position, startup reconciliation, and daily paper-vs-backtest
fill drift reporting extracted from `deploy/manager.py` (C-21).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from broker.base import BrokerBase, build_position_identity
from config import IST_TZ, config
from deploy.helpers import _now_ist
from execution.simulator import simulate_order_fill

logger = logging.getLogger(__name__)


def reconcile_orders(
    manager: Any,
    *,
    deployment_id: Optional[str] = None,
    broker_adapter: Optional[BrokerBase] = None,
    check_protective_stops: bool = False,
    auto_place_missing_stop: bool = True,
    auto_squareoff_unprotected: bool = False,
) -> Dict[str, Any]:
    """Reconcile active OMS orders against the authoritative broker order book and apply verified fill deltas."""
    trading_broker = str(manager._selections.load().get("trading_broker") or "upstox").strip().lower()
    adapter = broker_adapter or manager._broker_resolver(trading_broker)

    def _on_fill(order_rec: Dict[str, Any], delta_qty: int, fill_px: float) -> None:
        did = str(order_rec.get("deployment_id") or "")
        if not did:
            return
        with manager._lock:
            rt = manager._runtime.get(did)
            if not rt:
                return
            cfg = manager._charges_cfg_for(rt["spec"])
            manager._apply_verified_fill_locked(
                rt,
                str(order_rec["symbol"]),
                str(order_rec["side"]),
                int(delta_qty),
                float(fill_px or order_rec.get("limit_price") or 0.0),
                str(order_rec.get("reason") or "BROKER_RECONCILED_FILL"),
                cfg,
                broker_order_id=str(order_rec.get("broker_order_id") or ""),
            )
            unreal = sum(
                (float(p["last_price"]) - float(p["entry_price"])) * int(p["qty"])
                for p in rt["positions"].values()
            )
            rt["unrealized_pnl"] = round(unreal, 2)
            manager._persist_deployment_locked(rt)

    result = manager._oms.reconcile_orders(adapter, deployment_id=deployment_id, on_fill=_on_fill)
    if check_protective_stops:
        result["protective_stops_reconcile"] = manager.reconcile_protective_stops_on_startup(
            broker_adapter=adapter,
            auto_place_missing_stop=auto_place_missing_stop,
            auto_squareoff_unprotected=auto_squareoff_unprotected,
        )
    if result.get("fills_applied"):
        manager._broadcast("deployments:update")
    return result


def reconcile_protective_stops_on_startup(
    manager: Any,
    *,
    deployment_id: Optional[str] = None,
    broker_adapter: Optional[BrokerBase] = None,
    auto_place_missing_stop: bool = True,
    auto_squareoff_unprotected: bool = False,
    squareoff_on_stop_failure: bool = False,
) -> Dict[str, Any]:
    """
    C-03 Startup Reconciliation:
    Inspects every open `live_auto` position against active OMS & broker working stop orders.
    """
    trading_broker = str(manager._selections.load().get("trading_broker") or "upstox").strip().lower()
    adapter = broker_adapter
    if adapter is None:
        try:
            adapter = manager._broker_resolver(trading_broker)
        except Exception:
            adapter = None

    active_broker_stops: Dict[str, List[Dict[str, Any]]] = {}
    broker_order_error = ""
    if adapter is not None:
        try:
            for bo in list(adapter.get_orders() or []):
                st = getattr(bo, "status", None)
                if st is None or not getattr(st, "is_active", False):
                    continue
                req = getattr(bo, "request", None)
                if req is None:
                    continue
                ot = str(getattr(req, "order_type", "") or "").upper()
                trig = float(getattr(req, "trigger_price", 0.0) or 0.0)
                if ot in {"SL", "SL-M", "STOP", "STOP_LIMIT"} or trig > 0:
                    sym_k = str(getattr(req, "symbol", "") or "").strip().upper()
                    active_broker_stops.setdefault(sym_k, []).append(
                        {
                            "order_id": str(getattr(bo, "order_id", "")),
                            "side": str(getattr(req, "side", "")).upper(),
                            "qty": int(getattr(req, "quantity", 0) or 0),
                            "order_type": ot,
                            "trigger_price": trig,
                        }
                    )
        except Exception as exc:
            broker_order_error = f"{exc.__class__.__name__}: {exc}"
            logger.error("Startup protective-stop reconcile failed reading broker orders: %s", exc)

    checked = 0
    protected: List[Dict[str, Any]] = []
    unprotected: List[Dict[str, Any]] = []
    stops_placed: List[Dict[str, Any]] = []
    squared_off: List[Dict[str, Any]] = []
    errors: List[str] = []
    if broker_order_error:
        errors.append(f"broker.get_orders(): {broker_order_error}")

    with manager._lock:
        for did, rt in list(manager._runtime.items()):
            if deployment_id and did != deployment_id:
                continue
            if rt.get("exec_mode") != "live_auto" or not rt.get("positions"):
                continue
            for sym, pos in list(rt["positions"].items()):
                signed_q = int(pos.get("qty") or 0)
                abs_q = abs(signed_q)
                if abs_q <= 0:
                    continue
                checked += 1
                expected_close_side = "COVER" if signed_q < 0 else "SELL"
                expected_txn = "BUY" if signed_q < 0 else "SELL"
                broker_stops_for_sym = [
                    s
                    for s in active_broker_stops.get(sym.upper(), [])
                    if s["side"] in {expected_close_side, expected_txn} and s["qty"] >= abs_q
                ]
                if broker_stops_for_sym:
                    best = broker_stops_for_sym[0]
                    pos["broker_stop_order_id"] = best["order_id"]
                    pos["broker_stop_trigger_price"] = best["trigger_price"]
                    pos["broker_stop_order_type"] = best["order_type"]
                    protected.append({"deployment_id": did, "symbol": sym, "qty": abs_q, "stop_order": best})
                    continue

                item = {
                    "deployment_id": did,
                    "deployment_name": rt["name"],
                    "symbol": sym,
                    "qty": signed_q,
                    "entry_price": float(pos.get("entry_price") or 0.0),
                    "active_stop": pos.get("active_stop"),
                }
                unprotected.append(item)
                alert_msg = (
                    f"UNPROTECTED LIVE POSITION: {rt['name']} holds {signed_q} {sym} "
                    f"with NO live broker-side protective stop order!"
                )
                logger.critical("C-03 %s", alert_msg)
                manager._audit.log(
                    event_type="UNPROTECTED_LIVE_POSITION",
                    actor="startup_reconcile",
                    payload=item,
                )
                try:
                    manager._notifier.notify_event(
                        "UNPROTECTED_LIVE_POSITION",
                        f"Unprotected Live Position — {sym}",
                        [alert_msg],
                    )
                except Exception:
                    pass

                if auto_squareoff_unprotected and adapter is not None:
                    sq_cnt, sq_errs = manager._flatten_deployment_positions_locked(
                        rt,
                        reason="STARTUP_UNPROTECTED_SQUAREOFF",
                        broker_adapter=adapter,
                    )
                    if sq_cnt > 0:
                        squared_off.append({"deployment_id": did, "symbol": sym, "qty": abs_q})
                    errors.extend(sq_errs)
                    manager._persist_deployment_locked(rt)
                elif auto_place_missing_stop and adapter is not None:
                    pos["broker_stop_order_id"] = ""
                    pos["broker_stop_coid"] = ""
                    placed = manager._place_or_update_protective_stop_locked(
                        rt,
                        sym,
                        pos,
                        broker_adapter=adapter,
                        reason="STARTUP_RECONCILE_STOP",
                        force_new_order=True,
                    )
                    if placed and placed.get("action") in {"placed", "modified"}:
                        stops_placed.append({"deployment_id": did, "symbol": sym, **placed})
                    else:
                        err_txt = f"{did}:{sym}: failed to place missing protective stop ({placed})"
                        errors.append(err_txt)
                        if squareoff_on_stop_failure:
                            sq_cnt, sq_errs = manager._flatten_deployment_positions_locked(
                                rt,
                                reason="STARTUP_STOP_FAILED_SQUAREOFF",
                                broker_adapter=adapter,
                            )
                            if sq_cnt > 0:
                                squared_off.append({"deployment_id": did, "symbol": sym, "qty": abs_q})
                            errors.extend(sq_errs)
                    manager._persist_deployment_locked(rt)

    return {
        "ok": len(errors) == 0 and (len(unprotected) == 0 or len(stops_placed) + len(squared_off) >= len(unprotected)),
        "checked_positions": checked,
        "protected_positions": protected,
        "unprotected_positions": unprotected,
        "stops_placed": stops_placed,
        "positions_squared_off": squared_off,
        "alerts_raised": len(unprotected),
        "errors": errors,
        "checked_at_ist": _now_ist(),
    }


def generate_paper_drift_report(
    manager: Any,
    *,
    deployment_id: Optional[str] = None,
    date_ist: Optional[str] = None,
) -> Dict[str, Any]:
    """C-06 Daily Paper-vs-Backtest Fill Drift Report."""
    target_day = (date_ist or datetime.now(tz=IST_TZ).strftime("%Y-%m-%d")).strip()[:10]
    orders = manager._oms.list_orders(
        deployment_id=deployment_id,
        broker_id="paper",
        limit=500,
    )
    rows: List[Dict[str, Any]] = []
    abs_drifts: List[float] = []
    signed_drifts: List[float] = []
    paper_slippages: List[float] = []
    bt_slippages: List[float] = []

    for rec in orders:
        created = str(rec.get("created_at_ist") or "")
        if target_day and not created.startswith(target_day):
            continue
        filled_qty = int(rec.get("filled_quantity") or 0)
        paper_px = float(rec.get("average_fill_price") or 0.0)
        if filled_qty <= 0 or paper_px <= 0:
            continue
        meta_raw = rec.get("metadata_json") or "{}"
        try:
            meta = json.loads(meta_raw) if isinstance(meta_raw, str) else dict(meta_raw)
        except Exception:
            meta = {}
        ref_px = float(meta.get("reference_price") or rec.get("limit_price") or paper_px)
        if ref_px <= 0:
            continue
        sym = str(rec.get("symbol") or "").upper()
        side = str(rec.get("side") or "BUY").upper()
        exch = str(rec.get("exchange") or "NSE").upper()
        is_buy = side in {"BUY", "COVER"}

        bt_sim = simulate_order_fill(
            side,
            ref_px,
            filled_qty,
            symbol=sym,
            exchange=exch,
            segment=str(meta.get("segment") or "EQUITY"),
            tick_size=float(meta.get("tick_size") or config.DEFAULT_TICK_SIZE),
            lot_size=max(1, int(meta.get("lot_size") or 1)),
        )
        bt_px = bt_sim.fill_price
        drift_bps = ((paper_px - bt_px) / bt_px) * 10000.0 if bt_px > 0 else 0.0
        paper_slip_bps = (
            ((paper_px - ref_px) / ref_px) * 10000.0
            if is_buy
            else ((ref_px - paper_px) / ref_px) * 10000.0
        )
        abs_drifts.append(abs(drift_bps))
        signed_drifts.append(drift_bps)
        paper_slippages.append(paper_slip_bps)
        bt_slippages.append(bt_sim.total_adverse_bps)
        rows.append(
            {
                "client_order_id": rec.get("client_order_id"),
                "deployment_id": rec.get("deployment_id"),
                "symbol": sym,
                "side": side,
                "qty": filled_qty,
                "reference_price": round(ref_px, 4),
                "paper_fill_price": round(paper_px, 4),
                "backtest_modeled_price": round(bt_px, 4),
                "drift_bps": round(drift_bps, 2),
                "paper_slippage_bps": round(paper_slip_bps, 2),
                "backtest_slippage_bps": round(bt_sim.total_adverse_bps, 2),
                "liquidity_tier": bt_sim.liquidity_tier,
                "executed_at_ist": created,
            }
        )

    n = len(rows)
    return {
        "ok": True,
        "date_ist": target_day,
        "deployment_id": deployment_id,
        "paper_simulator_profile": getattr(manager._paper_adapter, "profile", "realistic_spread"),
        "fills_compared": n,
        "mean_abs_drift_bps": round(sum(abs_drifts) / n, 2) if n else 0.0,
        "max_abs_drift_bps": round(max(abs_drifts), 2) if n else 0.0,
        "mean_signed_drift_bps": round(sum(signed_drifts) / n, 2) if n else 0.0,
        "avg_paper_slippage_bps": round(sum(paper_slippages) / n, 2) if n else 0.0,
        "avg_backtest_slippage_bps": round(sum(bt_slippages) / n, 2) if n else 0.0,
        "within_parity_band": (max(abs_drifts) <= 5.0) if n else True,
        "rows": rows,
        "generated_at_ist": _now_ist(),
    }


def reconcile_positions(
    manager: Any,
    *,
    deployment_id: Optional[str] = None,
    broker_adapter: Optional[BrokerBase] = None,
    notifier: Optional[Any] = None,
    isolate_external_positions: bool = False,
) -> Dict[str, Any]:
    """Compare expected live deployment positions against authoritative broker `get_positions()`."""
    with manager._lock:
        target_deps = [
            rt
            for rt in manager._runtime.values()
            if rt["exec_mode"] != "paper"
            and (deployment_id is None or rt["id"] == deployment_id)
            and (rt["status"] in {"RUNNING", "PAUSED_PROTECTING"} or bool(rt["positions"]))
        ]
        if not target_deps:
            return {
                "ok": True,
                "checked_deployments": 0,
                "mismatches": [],
                "external_positions": [],
                "halted_deployments": [],
            }

        expected_by_ident: Dict[str, int] = {}
        ident_meta: Dict[str, Dict[str, Any]] = {}
        deps_by_ident: Dict[str, List[str]] = {}
        managed_syms: Set[str] = set()
        cnc_idents: Set[str] = set()
        cnc_syms: Set[str] = set()
        for rt in target_deps:
            dep_exch = str(rt.get("exchange") or "NSE").strip().upper()
            dep_prod = str((rt.get("spec") or {}).get("product") or "MIS").strip().upper()
            for sym, pos in rt["positions"].items():
                sym_u = sym.strip().upper()
                managed_syms.add(sym_u)
                if dep_prod == "CNC":
                    cnc_syms.add(sym_u)
                contract = manager._resolve_contract_locked(rt, sym_u)
                ident = build_position_identity(
                    symbol=sym_u,
                    exchange=dep_exch,
                    segment=contract.segment,
                    instrument_key=str(rt.get("instrument_keys", {}).get(sym_u) or ""),
                    product=dep_prod,
                    expiry=contract.expiry,
                    strike=contract.strike,
                    option_type=contract.option_type,
                )
                if dep_prod == "CNC":
                    cnc_idents.add(ident)
                q_signed = int(pos.get("qty") or 0)
                expected_by_ident[ident] = expected_by_ident.get(ident, 0) + q_signed
                ident_meta[ident] = {
                    "identity_key": ident,
                    "symbol": sym_u,
                    "exchange": dep_exch,
                    "product": dep_prod,
                    "expiry": contract.expiry,
                    "strike": contract.strike,
                    "option_type": contract.option_type,
                }
                deps_by_ident.setdefault(ident, []).append(rt["id"])
            for sym in rt["spec"].get("symbols") or []:
                sym_u = str(sym).strip().upper()
                managed_syms.add(sym_u)
                if dep_prod == "CNC":
                    cnc_syms.add(sym_u)
                contract = manager._resolve_contract_locked(rt, sym_u)
                ident = build_position_identity(
                    symbol=sym_u,
                    exchange=dep_exch,
                    segment=contract.segment,
                    instrument_key=str(rt.get("instrument_keys", {}).get(sym_u) or ""),
                    product=dep_prod,
                    expiry=contract.expiry,
                    strike=contract.strike,
                    option_type=contract.option_type,
                )
                if dep_prod == "CNC":
                    cnc_idents.add(ident)
                deps_by_ident.setdefault(ident, []).append(rt["id"])

    trading_broker = str(manager._selections.load().get("trading_broker") or "upstox").strip().lower()
    adapter = broker_adapter or manager._broker_resolver(trading_broker)

    if broker_adapter is None:
        try:
            if not adapter.health_check(timeout=2.5).is_connected:
                reason = f"{adapter.display_name} disconnected"
                if manager._watchdog is not None:
                    manager._watchdog.report_dimension(
                        "position_reconciliation",
                        healthy=False,
                        error=reason,
                    )
                return {
                    "ok": False,
                    "skipped": True,
                    "position_error": reason,
                    "reason": reason,
                    "checked_deployments": len(target_deps),
                    "mismatches": [],
                    "external_positions": [],
                    "external_holdings": [],
                    "halted_deployments": [],
                }
        except Exception as exc:
            if manager._watchdog is not None:
                manager._watchdog.report_dimension("position_reconciliation", healthy=False, error=str(exc))
            return {
                "ok": False,
                "skipped": True,
                "position_error": str(exc),
                "reason": str(exc),
                "checked_deployments": len(target_deps),
                "mismatches": [],
                "external_positions": [],
                "external_holdings": [],
                "halted_deployments": [],
            }

    broker_positions = list(adapter.get_positions() or [])
    broker_holdings: List[Any] = []
    holdings_error = ""
    if hasattr(adapter, "get_holdings"):
        try:
            broker_holdings = list(adapter.get_holdings() or [])
        except NotImplementedError:
            broker_holdings = []
        except Exception as exc:
            holdings_error = f"{exc.__class__.__name__}: {exc}"
            logger.warning("Broker holdings read failed during reconciliation: %s", exc)
            if cnc_idents or cnc_syms:
                if manager._watchdog is not None:
                    manager._watchdog.report_dimension("position_reconciliation", healthy=False, error=holdings_error)
                return {
                    "ok": False,
                    "skipped": True,
                    "holdings_error": holdings_error,
                    "reason": holdings_error,
                    "checked_deployments": len(target_deps),
                    "mismatches": [],
                    "external_positions": [],
                    "external_holdings": [],
                    "halted_deployments": [],
                }

    def _ident_match_tuple(ident: str) -> Optional[Tuple[str, str, str, str, str, str, str]]:
        if "|" not in ident:
            return None
        try:
            ex_p, seg_p, rest_p = ident.split("|", 2)
            _ikey_p, sym_p, prod_p, exp_p, strike_p, opt_p = rest_p.rsplit("|", 5)
            return (ex_p, seg_p, sym_p, prod_p, exp_p, strike_p, opt_p)
        except ValueError:
            return None

    def _resolve_matching_ident(raw_ident: str) -> str:
        if raw_ident in expected_by_ident or raw_ident in deps_by_ident:
            return raw_ident
        target_tup = _ident_match_tuple(raw_ident)
        if target_tup is None:
            return raw_ident
        for cand in list(expected_by_ident.keys()) + [k for k in deps_by_ident.keys() if k not in expected_by_ident]:
            if _ident_match_tuple(cand) == target_tup:
                return cand
        return raw_ident

    broker_by_ident: Dict[str, int] = {}
    for bp in broker_positions:
        sym_u = str(getattr(bp, "symbol", "") or "").strip().upper()
        if not sym_u:
            continue
        bp_meta = getattr(bp, "metadata", None) or {}
        bp_exch = str(getattr(bp, "exchange", "NSE") or "NSE").strip().upper()
        bp_prod = str(getattr(bp, "product", "MIS") or "MIS").strip().upper()
        bp_ikey = str(getattr(bp, "instrument_key", "") or "")
        bp_ident = build_position_identity(
            symbol=sym_u,
            exchange=bp_exch,
            segment=str(bp_meta.get("segment") or ""),
            instrument_key=bp_ikey,
            product=bp_prod,
            expiry=bp_meta.get("expiry"),
            strike=bp_meta.get("strike"),
            option_type=bp_meta.get("option_type"),
        )
        matched_ident = _resolve_matching_ident(bp_ident)
        signed_q = int(getattr(bp, "signed_quantity", getattr(bp, "quantity", 0)))
        broker_by_ident[matched_ident] = broker_by_ident.get(matched_ident, 0) + signed_q
        ident_meta.setdefault(
            matched_ident,
            {
                "identity_key": matched_ident,
                "symbol": sym_u,
                "exchange": bp_exch,
                "product": bp_prod,
                "expiry": bp_meta.get("expiry"),
                "strike": bp_meta.get("strike"),
                "option_type": bp_meta.get("option_type"),
            },
        )

    external_holdings: List[Dict[str, Any]] = []
    for bh in broker_holdings:
        sym_u = str(getattr(bh, "symbol", "") or "").strip().upper()
        if not sym_u:
            continue
        bh_meta = getattr(bh, "metadata", None) or {}
        bh_exch = str(getattr(bh, "exchange", "NSE") or "NSE").strip().upper()
        bh_ikey = str(getattr(bh, "instrument_key", "") or "")
        bh_ident = build_position_identity(
            symbol=sym_u,
            exchange=bh_exch,
            segment=str(bh_meta.get("segment") or ""),
            instrument_key=bh_ikey,
            product="CNC",
            expiry=bh_meta.get("expiry"),
            strike=bh_meta.get("strike"),
            option_type=bh_meta.get("option_type"),
        )
        matched_ident = _resolve_matching_ident(bh_ident)
        signed_q = int(getattr(bh, "signed_quantity", getattr(bh, "quantity", 0)))
        if signed_q == 0:
            continue
        bh_row_meta = {
            "identity_key": matched_ident,
            "symbol": sym_u,
            "exchange": bh_exch,
            "product": "CNC",
            "expiry": bh_meta.get("expiry"),
            "strike": bh_meta.get("strike"),
            "option_type": bh_meta.get("option_type"),
        }
        if matched_ident in cnc_idents or sym_u in cnc_syms:
            # Reconcile managed CNC strategies against authoritative demat holdings
            # (avoid double-counting if broker already included the exact same CNC qty in positions)
            if matched_ident not in broker_by_ident:
                broker_by_ident[matched_ident] = signed_q
                ident_meta.setdefault(matched_ident, bh_row_meta)
        else:
            # Long-term demat CNC holding with no active CNC deployment: track as external without halting MIS/NRML strategies
            external_holdings.append(
                {
                    **bh_row_meta,
                    "broker_qty": signed_q,
                    "externally_managed": True,
                    "holding": True,
                    "policy": "demat_cnc_holding_isolated",
                }
            )

    all_idents = sorted(set(expected_by_ident.keys()) | set(broker_by_ident.keys()))
    mismatches: List[Dict[str, Any]] = []
    external_positions: List[Dict[str, Any]] = []
    affected_ids: Set[str] = set()
    mismatch_broker_open_syms: Set[str] = set()
    for ident in all_idents:
        local_q = expected_by_ident.get(ident, 0)
        broker_q = broker_by_ident.get(ident, 0)
        meta_row = ident_meta.get(ident) or {"identity_key": ident, "symbol": ident}
        sym_u = str(meta_row.get("symbol") or ident)
        if local_q == broker_q:
            continue
        is_unowned_external = local_q == 0 and sym_u not in managed_syms
        if is_unowned_external:
            external_positions.append(
                {
                    **meta_row,
                    "broker_qty": broker_q,
                    "externally_managed": True,
                    "policy": "tracked_in_account_risk_no_auto_modify",
                }
            )
            if isolate_external_positions:
                continue
        mismatches.append(
            {
                **meta_row,
                "local_qty": local_q,
                "broker_qty": broker_q,
                "delta": broker_q - local_q,
                "externally_managed": is_unowned_external,
            }
        )
        if broker_q != 0:
            mismatch_broker_open_syms.add(sym_u)
        for did in deps_by_ident.get(ident, []):
            affected_ids.add(did)
        if not deps_by_ident.get(ident):
            for rt in target_deps:
                affected_ids.add(rt["id"])

    halted_deployments: List[str] = []
    if mismatches:
        summary_lines = [
            f"{m['exchange']}:{m['symbol']}({m['product']}): local={m['local_qty']} vs broker={m['broker_qty']}"
            for m in mismatches[:5]
        ]
        summary_txt = "; ".join(summary_lines)
        with manager._lock:
            for did in sorted(affected_ids):
                rt = manager._runtime.get(did)
                if not rt:
                    continue
                dep_syms = {str(s).strip().upper() for s in (rt.get("spec") or {}).get("symbols") or []}
                has_open = bool(rt.get("positions")) or bool(dep_syms & mismatch_broker_open_syms)
                rt["last_error"] = f"Broker position mismatch: {summary_txt}"
                if has_open:
                    # Keep worker loop running in PAUSED_PROTECTING so SL/TP/TSL and 15:15 EOD
                    # square-off continue protecting open exposure while blocking all new entries (I-17).
                    rt["status"] = "PAUSED_PROTECTING"
                    rt["protection_mode"] = "mismatch_protect_only"
                    rt["last_note"] = (
                        f"PAUSED (Protect-Only): Broker position mismatch detected ({summary_txt}). "
                        "New entries blocked; SL/TP & EOD protection remain active."
                    )
                else:
                    rt["stop_event"].set()
                    rt["status"] = "PAUSED"
                    rt["protection_mode"] = "flat"
                    rt["last_note"] = f"HALTED: Broker position mismatch detected ({summary_txt}). Reconcile manually before resuming."
                manager._persist_deployment_locked(rt)
                halted_deployments.append(did)

        if manager._watchdog is not None:
            manager._watchdog.report_dimension(
                "position_reconciliation",
                healthy=False,
                error=f"Position mismatch: {summary_txt}",
                immediate_degrade=True,
            )

        manager._audit.log(
            event_type="POSITION_MISMATCH_HALT",
            actor="reconciler",
            payload={
                "broker": adapter.name,
                "mismatches": mismatches,
                "external_positions": external_positions,
                "external_holdings": external_holdings,
                "halted_deployments": halted_deployments,
            },
        )
        eff_notifier = notifier or manager._notifier
        try:
            eff_notifier.notify_event(
                "POSITION_MISMATCH",
                f"Position Mismatch on {adapter.name.upper()} — Deployments Locked in Protect-Only / Halted",
                [
                    *summary_lines,
                    f"Affected deployments: {', '.join(halted_deployments)}",
                ],
            )
        except Exception:
            pass
        manager._refresh_deploy_ws_scope()
        manager._broadcast("deployments:update")

    elif manager._watchdog is not None:
        manager._watchdog.report_dimension("position_reconciliation", healthy=True)

    return {
        "ok": True,
        "broker": adapter.name,
        "checked_deployments": len(target_deps),
        "mismatches": mismatches,
        "external_positions": external_positions,
        "external_holdings": external_holdings,
        "holdings_error": holdings_error or None,
        "halted_deployments": halted_deployments,
        "reconciled_at_ist": _now_ist(),
    }


def reconcile_startup(manager: Any, *, broker_adapter: Optional[BrokerBase] = None) -> Dict[str, Any]:
    """Run startup order + position reconciliation for any persisted live deployments."""
    has_live = any(rt["exec_mode"] != "paper" for rt in manager._runtime.values())
    active_live_orders = [
        o for o in manager._oms.list_orders(active_only=True, limit=50) if o.get("exec_mode") != "paper"
    ]
    if not has_live and not active_live_orders:
        return {"ok": True, "skipped": True, "reason": "No persisted live deployments or active live orders."}
    orders_res = manager.reconcile_orders(broker_adapter=broker_adapter)
    pos_res = manager.reconcile_positions(broker_adapter=broker_adapter)
    return {"ok": True, "orders": orders_res, "positions": pos_res}
