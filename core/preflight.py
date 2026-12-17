"""
core/preflight.py
=================
Phase 4 Preflight Safety Gate & Emergency Kill-Switch Controller.

Runs live verification checks before permitting automated strategy execution:
1. Trading Broker Auth & Live Reachability
2. Data Connection / Failover Readiness
3. Live Margin & Capital Check (Upstox / Zerodha funds API when connected)
4. SQLite Instrument Key / Token Mapping Check
5. NSE Market Hours (09:15–15:30 IST, Mon–Fri)
6. Emergency Kill-Switch Armed & Clear
"""

from __future__ import annotations

import json
import logging
import os
import stat
import tempfile
import threading
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from broker.base import OrderRequest, OrderStatus
from broker.registry import BrokerRegistry
from broker.upstox.auth import auth_manager as upstox_auth
from broker.zerodha.auth import zerodha_auth_manager as zerodha_auth
from config import IST_TZ, config
from core.audit import AuditTrail, audit_trail
from core.calendar import (
    get_exchange_schedule,
    is_exchange_holiday,
    is_market_open,
    normalize_exchange,
)
from core.instruments import instrument_index
from notifications.telegram import telegram_notifier

logger = logging.getLogger(__name__)

_NSE_OPEN = time(9, 15)
_NSE_CLOSE = time(15, 30)


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    """Atomically write JSON via temp file + fsync + os.replace to prevent partial/corrupted state."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@dataclass
class PreflightCheckItem:
    id: str
    name: str
    passed: bool
    status: str  # "PASS" | "WARN" | "FAIL"
    severity: str  # "ERROR" | "WARNING"
    message: str
    detail: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class KillSwitchController:
    """Thread-safe persisted emergency trading kill switch backed by SEBI audit ledger."""

    def __init__(
        self,
        state_file: Optional[Path] = None,
        audit: Optional[AuditTrail] = None,
    ) -> None:
        self._explicit_path = state_file
        self._audit = audit or (
            AuditTrail(db_path=Path(state_file).parent / "audit_chain.db")
            if state_file is not None
            else audit_trail
        )
        self._lock = threading.RLock()
        self._engage_handlers: List[Callable[[Dict[str, Any]], Dict[str, Any]]] = []

    def register_engage_handler(
        self,
        handler: Callable[[Dict[str, Any]], Dict[str, Any]],
    ) -> None:
        """Register a handler invoked whenever the kill switch engages (cancels orders / flattens / protects deployments)."""
        with self._lock:
            if handler not in self._engage_handlers:
                self._engage_handlers.append(handler)

    def unregister_engage_handler(
        self,
        handler: Callable[[Dict[str, Any]], Dict[str, Any]],
    ) -> None:
        with self._lock:
            if handler in self._engage_handlers:
                self._engage_handlers.remove(handler)

    def clear_engage_handlers(self) -> None:
        with self._lock:
            self._engage_handlers.clear()

    @property
    def state_file(self) -> Path:
        return self._explicit_path or config.KILL_SWITCH_FILE

    def status(self) -> Dict[str, Any]:
        with self._lock:
            path = self.state_file
            if not path.exists():
                return {
                    "armed": True,
                    "engaged": False,
                    "corrupted": False,
                    "reason": "",
                    "engaged_at_ist": None,
                    "actor": "system",
                }
            try:
                raw_text = path.read_text(encoding="utf-8")
                data = json.loads(raw_text)
                if not isinstance(data, dict) or "engaged" not in data:
                    raise ValueError("Kill-switch state JSON missing required 'engaged' field")
                return {
                    "armed": True,
                    "engaged": bool(data.get("engaged", True)),
                    "corrupted": False,
                    "reason": str(data.get("reason", "")),
                    "engaged_at_ist": data.get("engaged_at_ist"),
                    "actor": str(data.get("actor", "system")),
                    "orders_cancelled": int(data.get("orders_cancelled") or 0),
                    "positions_flattened": int(data.get("positions_flattened") or 0),
                    "flatten_positions": bool(data.get("flatten_positions", False)),
                }
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                # Fail CLOSED: corrupted or unreadable state file must halt new entries!
                logger.error("Kill-switch state file %s corrupted/unreadable (%s); failing CLOSED.", path, exc)
                return {
                    "armed": True,
                    "engaged": True,
                    "corrupted": True,
                    "reason": f"Kill-switch state file corrupted or unreadable ({exc.__class__.__name__}); fail-closed safety halt active.",
                    "engaged_at_ist": None,
                    "actor": "system",
                }

    def is_engaged(self) -> bool:
        return bool(self.status().get("engaged", True))

    def engage(
        self,
        *,
        reason: str = "Manual emergency stop triggered by operator",
        actor: str = "operator",
        trading_broker: str = "upstox",
        broker_adapter: Optional[Any] = None,
        cancel_open_orders: bool = True,
        flatten_positions: bool = False,
        oms: Optional[Any] = None,
        deployment_manager: Optional[Any] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_reason = (reason or "").strip() or "Manual emergency kill switch triggered"
        now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")

        # 1) Persist engaged=True IMMEDIATELY (fail-closed before network cancel/flatten)
        initial_payload: Dict[str, Any] = {
            "armed": True,
            "engaged": True,
            "reason": clean_reason,
            "engaged_at_ist": now_ist,
            "actor": actor,
            "cancel_open_orders": bool(cancel_open_orders),
            "flatten_positions": bool(flatten_positions),
            "orders_cancelled": 0,
            "cancel_errors": [],
            "positions_flattened": 0,
            "flatten_errors": [],
            "deployments_affected": [],
        }
        with self._lock:
            _atomic_write_json(self.state_file, initial_payload)
            handlers = list(self._engage_handlers)

        orders_cancelled = 0
        cancel_errors: List[str] = []
        positions_flattened = 0
        flatten_errors: List[str] = []
        deployments_affected: List[str] = []
        handler_results: List[Dict[str, Any]] = []
        handled_broker_cancel = False
        handled_broker_flatten = False

        adapter: Optional[Any] = broker_adapter
        if adapter is None:
            try:
                adapter = BrokerRegistry.get(trading_broker)
            except Exception as exc:
                logger.warning("Kill-switch broker lookup failed for %s: %s", trading_broker, exc)

        # 2) Run OMS-level cancel_all first if an OMS instance was explicitly supplied
        if cancel_open_orders and oms is not None and adapter is not None:
            try:
                if getattr(getattr(adapter, "capabilities", None), "supports_trading", True):
                    if hasattr(oms, "emergency_cancel_all"):
                        c_res = oms.emergency_cancel_all(
                            adapter,
                            tenant_id=tenant_id,
                            reason=f"KILL_SWITCH: {clean_reason}",
                            actor=actor,
                            include_untracked_broker_orders=True,
                        )
                    else:
                        c_res = oms.cancel_all(
                            adapter,
                            tenant_id=tenant_id,
                            reason=f"KILL_SWITCH: {clean_reason}",
                            actor=actor,
                            include_untracked_broker_orders=True,
                        )
                    orders_cancelled += int(c_res.get("cancelled_slices") or 0)
                    for item in c_res.get("failed") or []:
                        cancel_errors.append(
                            f"{item.get('client_order_id') or item.get('broker_order_id')}: {item.get('detail') or item.get('failed_slices')}"
                        )
                    for item in c_res.get("untracked_failed") or []:
                        cancel_errors.append(f"{item.get('order_id')}: {item.get('error')}")
                    handled_broker_cancel = True
            except Exception as exc:
                logger.error("Kill-switch OMS cancel_all failed: %s", exc, exc_info=True)
                cancel_errors.append(f"oms.cancel_all: {exc}")

        # 3) Execute deployment_manager / registered emergency handlers (OMS cancel + configurable flatten + protect)
        ctx = {
            "reason": clean_reason,
            "actor": actor,
            "trading_broker": trading_broker,
            "broker_adapter": adapter,
            "cancel_open_orders": bool(cancel_open_orders),
            "flatten_positions": bool(flatten_positions),
            "tenant_id": tenant_id,
            "already_cancelled_broker": handled_broker_cancel,
        }
        all_callbacks: List[Callable[[Dict[str, Any]], Dict[str, Any]]] = []
        if deployment_manager is not None and hasattr(deployment_manager, "on_kill_switch_engaged"):
            all_callbacks.append(deployment_manager.on_kill_switch_engaged)
        for h in handlers:
            if h not in all_callbacks:
                all_callbacks.append(h)

        for cb in all_callbacks:
            try:
                res = cb(ctx) or {}
                if isinstance(res, dict):
                    handler_results.append(res)
                    orders_cancelled += int(res.get("orders_cancelled") or 0)
                    positions_flattened += int(res.get("positions_flattened") or 0)
                    cancel_errors.extend(str(e) for e in (res.get("cancel_errors") or []))
                    flatten_errors.extend(str(e) for e in (res.get("flatten_errors") or []))
                    deployments_affected.extend(str(d) for d in (res.get("deployments_affected") or []))
                    if res.get("handled_broker_cancel"):
                        handled_broker_cancel = True
                    if res.get("handled_broker_flatten"):
                        handled_broker_flatten = True
            except Exception as exc:
                logger.error("Kill-switch engage handler failed: %s", exc, exc_info=True)
                cancel_errors.append(f"handler: {exc}")

        # 4) Fallback direct broker-adapter cancel (covers standalone KillSwitchController usage without OMS/handlers)
        if cancel_open_orders and not handled_broker_cancel and adapter is not None:
            try:
                if getattr(getattr(adapter, "capabilities", None), "supports_trading", True):
                    open_orders = adapter.get_orders() or []
                    seen_oids = set()
                    for ord_obj in open_orders:
                        st = getattr(ord_obj, "status", OrderStatus.OPEN)
                        if isinstance(st, OrderStatus) and st.is_terminal:
                            continue
                        if isinstance(st, str) and st.upper() in {"FILLED", "CANCELLED", "REJECTED", "EXPIRED", "COMPLETE"}:
                            continue
                        oids = getattr(ord_obj, "all_order_ids", None) or [getattr(ord_obj, "order_id", "")]
                        for oid in oids:
                            oid_s = str(oid or "").strip()
                            if not oid_s or oid_s in seen_oids:
                                continue
                            seen_oids.add(oid_s)
                            try:
                                if adapter.cancel_order(oid_s):
                                    orders_cancelled += 1
                            except Exception as cancel_exc:
                                logger.error("Kill-switch cancel_order failed for %s: %s", oid_s, cancel_exc, exc_info=True)
                                cancel_errors.append(f"{oid_s}: {cancel_exc}")
            except Exception as exc:
                logger.warning("Kill-switch open order cancel probe note: %s", exc)

        # 5) Fallback direct broker-adapter flatten when flatten_positions=True and no handler flattened broker positions
        if flatten_positions and not handled_broker_flatten and adapter is not None:
            try:
                if getattr(getattr(adapter, "capabilities", None), "supports_trading", True):
                    for pos in list(adapter.get_positions() or []):
                        signed_q = int(getattr(pos, "signed_quantity", 0) or 0)
                        abs_q = abs(signed_q)
                        if abs_q <= 0:
                            continue
                        close_side = "COVER" if signed_q < 0 else "SELL"
                        sym = str(getattr(pos, "symbol", "") or "").strip().upper()
                        exch = str(getattr(pos, "exchange", "NSE") or "NSE").strip().upper()
                        prod = str(getattr(pos, "product", "MIS") or "MIS").strip().upper()
                        ikey = str(getattr(pos, "instrument_key", "") or "")
                        ref_px = float(getattr(pos, "last_price", 0.0) or getattr(pos, "average_price", 0.0) or 0.0)
                        try:
                            req = OrderRequest(
                                symbol=sym,
                                side=close_side,
                                quantity=abs_q,
                                exchange=exch,
                                instrument_key=ikey,
                                order_type="MARKET",
                                product=prod,
                                tag="KS_FLATTEN",
                                metadata={"reference_price": ref_px, "exchange": exch, "kill_switch_flatten": True},
                            )
                            if oms is not None:
                                rec, _dq, _px = oms.submit_order(
                                    req,
                                    adapter,
                                    tenant_id=str(tenant_id or ""),
                                    exec_mode="live_auto",
                                    reason=f"KILL_SWITCH_FLATTEN: {clean_reason}",
                                    reference_price=ref_px,
                                )
                                if str(rec.get("status") or "") != OrderStatus.REJECTED.value:
                                    positions_flattened += 1
                                else:
                                    flatten_errors.append(f"{sym}: {rec.get('rejection_reason') or 'rejected'}")
                            else:
                                bo = adapter.place_order(req)
                                if bo is not None and bo.status != OrderStatus.REJECTED:
                                    positions_flattened += 1
                                else:
                                    flatten_errors.append(f"{sym}: {getattr(bo, 'rejection_reason', 'rejected')}")
                        except Exception as fl_exc:
                            logger.error("Kill-switch flatten failed for %s: %s", sym, fl_exc, exc_info=True)
                            flatten_errors.append(f"{sym}: {fl_exc}")
            except Exception as exc:
                logger.warning("Kill-switch direct position flatten probe note: %s", exc)
                flatten_errors.append(str(exc))

        payload = {
            "armed": True,
            "engaged": True,
            "reason": clean_reason,
            "engaged_at_ist": now_ist,
            "actor": actor,
            "cancel_open_orders": bool(cancel_open_orders),
            "flatten_positions": bool(flatten_positions),
            "orders_cancelled": orders_cancelled,
            "cancel_errors": cancel_errors,
            "positions_flattened": positions_flattened,
            "flatten_errors": flatten_errors,
            "deployments_affected": sorted(set(deployments_affected)),
        }
        with self._lock:
            _atomic_write_json(self.state_file, payload)

        audit_event = self._audit.log_kill_switch(
            engaged=True,
            reason=clean_reason,
            actor=actor,
            trading_broker=trading_broker,
            orders_cancelled=orders_cancelled,
        )
        try:
            telegram_notifier.notify_event(
                "KILL_SWITCH",
                "Emergency Kill Switch ENGAGED",
                [
                    f"Reason: {clean_reason}",
                    f"Actor: {actor} | Broker: {trading_broker.upper()}",
                    f"Open Orders Cancelled: {orders_cancelled} | Positions Flattened: {positions_flattened}",
                ],
            )
        except Exception:
            pass
        return {**payload, "handler_results": handler_results, "audit_event": audit_event}

    def reset(
        self,
        *,
        reason: str = "Operator cleared emergency kill switch after verification",
        actor: str = "operator",
        trading_broker: str = "upstox",
    ) -> Dict[str, Any]:
        clean_reason = (reason or "").strip() or "Operator cleared kill switch"
        now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        payload = {
            "armed": True,
            "engaged": False,
            "reason": "",
            "engaged_at_ist": None,
            "reset_at_ist": now_ist,
            "actor": actor,
        }
        with self._lock:
            _atomic_write_json(self.state_file, payload)

        audit_event = self._audit.log_kill_switch(
            engaged=False,
            reason=clean_reason,
            actor=actor,
            trading_broker=trading_broker,
            orders_cancelled=0,
        )
        return {**payload, "audit_event": audit_event}


def fetch_broker_margin_summary(
    broker_id: str,
    timeout: float = 3.5,
    exchange: str = "NSE",
) -> Dict[str, Any]:
    """Fetch live segment-aware margin/balance snapshot (Equity for NSE/BSE, Commodity for MCX)."""
    bid = (broker_id or "upstox").strip().lower()
    sched = get_exchange_schedule(exchange)
    if bid == "upstox":
        token = upstox_auth.get_valid_token()
        seg = sched.upstox_margin_segment
        url = f"{config.UPSTOX_BASE_URL}/v2/user/get-funds-and-margin?segment={seg}"
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        bucket_key = "commodity" if seg == "COM" else "equity"
        eq = ((raw.get("data") or {}).get(bucket_key)) or {}
        avail = float(eq.get("available_margin") or 0.0)
        used = float(eq.get("used_margin") or 0.0)
        return {
            "broker": "upstox",
            "segment": sched.segment,
            "available_margin": round(avail, 2),
            "used_margin": round(used, 2),
        }

    if bid == "zerodha":
        token = zerodha_auth.get_valid_token()
        api_key = zerodha_auth.api_key
        seg = sched.zerodha_margin_segment
        url = f"{config.ZERODHA_BASE_URL}/user/margins?segment={seg}"
        req = urllib.request.Request(
            url,
            headers={
                "X-Kite-Version": "3",
                "Authorization": f"token {api_key}:{token}",
                "Accept": "application/json",
            },
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        data = raw.get("data") or {}
        avail = float(((data.get("available") or {}).get("live_balance")) or data.get("net") or 0.0)
        used = float(((data.get("utilised") or {}).get("debits")) or 0.0)
        return {
            "broker": "zerodha",
            "segment": sched.segment,
            "available_margin": round(avail, 2),
            "used_margin": round(used, 2),
        }

    raise ValueError(f"Live margin check not supported for '{broker_id}'.")


class PreflightChecker:
    """Runs Phase 4+ safety, segment-aware margin, symbol mapping, exchange calendar, and kill-switch checks."""

    @staticmethod
    def run_all(
        *,
        trading_broker: str = "upstox",
        data_connection: str = "upstox",
        symbols: Optional[List[str]] = None,
        exchange: str = "NSE",
        kill_switch: Optional[KillSwitchController] = None,
        now_ist: Optional[datetime] = None,
        audit: Optional[AuditTrail] = None,
        probe_brokers: bool = True,
    ) -> Dict[str, Any]:
        ks = kill_switch or kill_switch_controller
        trail = audit or audit_trail
        clean_exch = normalize_exchange(exchange)
        sched = get_exchange_schedule(clean_exch)
        target_symbols = [s.strip().upper() for s in (symbols or ["RELIANCE", "NIFTY"]) if s.strip()]
        ref_dt = now_ist.astimezone(IST_TZ) if now_ist else datetime.now(tz=IST_TZ)

        checks: List[PreflightCheckItem] = []

        # 1. Kill switch status check
        ks_status = ks.status()
        ks_engaged = bool(ks_status.get("engaged", False))
        checks.append(
            PreflightCheckItem(
                id="kill_switch",
                name="Emergency Kill Switch",
                passed=not ks_engaged,
                status="FAIL" if ks_engaged else "PASS",
                severity="ERROR",
                message=(
                    f"Kill switch is ENGAGED ({ks_status.get('reason') or 'operator stop'}). Orders blocked."
                    if ks_engaged
                    else "Kill switch is armed and clear for execution."
                ),
                detail=ks_status,
            )
        )

        # 2. Trading Broker Live Auth Check (+ proactive token expiry monitoring)
        t_adapter = BrokerRegistry.get(trading_broker)
        t_snap = t_adapter.health_check(timeout=3.0) if probe_brokers else None
        t_is_readonly_analytics = bool(t_snap and str(getattr(t_snap, "auth_mode", "") or "") == "analytics_token")
        t_ok = bool(t_snap and t_snap.is_connected and not t_is_readonly_analytics)
        expiry_detail: Optional[Dict[str, Any]] = None
        if trading_broker.strip().lower() == "upstox":
            expiry_detail = upstox_auth.get_token_expiry_status(now=ref_dt)
        elif trading_broker.strip().lower() == "zerodha":
            expiry_detail = zerodha_auth.get_token_expiry_status(now=ref_dt)

        if t_is_readonly_analytics:
            t_msg = (
                "Upstox is currently using a read-only 1-Year Analytics Token (Data & WebSocket only). "
                "Complete daily OAuth login before dispatching live orders."
            )
        else:
            t_msg = (
                f"Verified session for {t_snap.account_name} ({t_snap.client_id})."
                if t_snap and t_ok
                else (t_snap.message if t_snap else "Trading session not verified.")
            )
        t_status = "PASS" if t_ok else "FAIL"
        if t_ok and expiry_detail and expiry_detail.get("expiring_soon"):
            t_status = "WARN"
            t_msg += f" Token expires in {expiry_detail['minutes_remaining']:.0f} min ({expiry_detail['expires_at_ist']})."

        checks.append(
            PreflightCheckItem(
                id="trading_auth",
                name=f"Trading Connection ({t_adapter.display_name})",
                passed=t_ok,
                status=t_status,
                severity="ERROR",
                message=t_msg,
                detail={"token_expiry": expiry_detail} if expiry_detail else None,
            )
        )

        # 3. Data Connection Readiness Check
        d_adapter = BrokerRegistry.get(data_connection)
        d_snap = d_adapter.health_check(timeout=3.0) if probe_brokers else None
        d_ok = bool(d_snap and d_snap.is_connected)
        checks.append(
            PreflightCheckItem(
                id="data_connection",
                name=f"Data Feed ({d_adapter.display_name})",
                passed=d_ok,
                status="PASS" if d_ok else "WARN",
                severity="ERROR" if d_adapter.capabilities.requires_oauth else "WARNING",
                message=(
                    f"Data provider reachable ({round(d_snap.latency_ms or 0, 1)} ms)."
                    if d_snap and d_ok
                    else (d_snap.message if d_snap else "Data feed standby fallback ready (YFinance).")
                ),
            )
        )

        # 4. Segment-Aware Broker Live Margin / Risk Capital Check
        if t_ok:
            try:
                margin = fetch_broker_margin_summary(trading_broker, timeout=3.0, exchange=clean_exch)
                avail = float(margin.get("available_margin", 0.0))
                checks.append(
                    PreflightCheckItem(
                        id="margin_balance",
                        name=f"Margin & Capital Check ({sched.segment.title()})",
                        passed=avail > 0,
                        status="PASS" if avail > 0 else "WARN",
                        severity="WARNING",
                        message=f"Available {sched.segment} margin: ₹{avail:,.2f} (Used: ₹{margin.get('used_margin', 0.0):,.2f}).",
                        detail=margin,
                    )
                )
            except Exception as exc:
                checks.append(
                    PreflightCheckItem(
                        id="margin_balance",
                        name=f"Margin & Capital Check ({sched.segment.title()})",
                        passed=False,
                        status="WARN",
                        severity="WARNING",
                        message=f"Could not read live {sched.segment} margin ({exc}). Configured risk cap: ₹{config.TOTAL_CAPITAL:,.0f}.",
                    )
                )
        else:
            checks.append(
                PreflightCheckItem(
                    id="margin_balance",
                    name=f"Margin & Capital Check ({sched.segment.title()})",
                    passed=False,
                    status="WARN",
                    severity="WARNING",
                    message=f"Connect {t_adapter.display_name} to read live {sched.segment} margin (Configured capital: ₹{config.TOTAL_CAPITAL:,.0f}).",
                )
            )

        # 5. SQLite Instrument Key Mapping Check (Exchange-aware & broker-neutral)
        mapped: Dict[str, Optional[str]] = {}
        missing: List[str] = []
        trading_brokers = BrokerRegistry.list_trading_brokers()
        lookup_broker = trading_broker if trading_broker in trading_brokers else (trading_brokers[0] if trading_brokers else trading_broker)
        for sym in target_symbols:
            resolved = instrument_index.resolve_key(sym, broker_id=lookup_broker, exchange=clean_exch)
            mapped[sym] = resolved
            if not resolved:
                missing.append(sym)
        checks.append(
            PreflightCheckItem(
                id="symbol_mapping",
                name=f"SQLite Instrument Mapping ({clean_exch})",
                passed=len(missing) == 0,
                status="PASS" if len(missing) == 0 else "FAIL",
                severity="ERROR",
                message=(
                    f"Resolved {len(target_symbols)}/{len(target_symbols)} symbols on {clean_exch} in local SQLite for {lookup_broker}."
                    if not missing
                    else f"Missing {clean_exch} SQLite key/token for: {', '.join(missing)}. Run instrument master sync."
                ),
                detail={"broker": lookup_broker, "exchange": clean_exch, "mapped": mapped},
            )
        )

        # 6. Multi-Exchange Trading Hours & Holiday Calendar (IST)
        holiday = is_exchange_holiday(ref_dt.date(), exchange=clean_exch)
        market_open = is_market_open(ref_dt, exchange=clean_exch)
        window_str = f"{sched.open_time.strftime('%H:%M')}–{sched.close_time.strftime('%H:%M')} IST"
        if holiday:
            hours_msg = f"{clean_exch} is closed today ({ref_dt.date().isoformat()} is an exchange holiday). Safe for paper/dry runs."
        elif market_open:
            hours_msg = f"{clean_exch} {sched.segment} session active ({ref_dt.strftime('%H:%M:%S IST')}, window {window_str})."
        else:
            hours_msg = f"Outside {clean_exch} hours {window_str} ({ref_dt.strftime('%a %H:%M IST')}). Safe for paper/dry runs."

        checks.append(
            PreflightCheckItem(
                id="market_hours",
                name=f"{clean_exch} Trading Hours & Holiday Calendar (IST)",
                passed=market_open,
                status="PASS" if market_open else "WARN",
                severity="WARNING",
                message=hours_msg,
                detail={"exchange": clean_exch, "holiday": holiday, "window": window_str},
            )
        )

        # 7. Host Environment & Always-On Server Advisory
        host_env = get_host_environment_status()
        checks.append(
            PreflightCheckItem(
                id="host_environment",
                name="Host Environment & Process Supervision",
                passed=bool(host_env["is_supervised_server"]),
                status="PASS" if host_env["is_supervised_server"] else "WARN",
                severity="WARNING",
                message=host_env["advisory"],
                detail=host_env,
            )
        )

        blocking_failures = [c for c in checks if c.severity == "ERROR" and not c.passed]
        passed_count = sum(1 for c in checks if c.passed)
        overall_ready = len(blocking_failures) == 0

        trail.log_preflight(
            overall_ready=overall_ready,
            passed_count=passed_count,
            total_count=len(checks),
            trading_broker=trading_broker,
            data_connection=data_connection,
        )

        return {
            "ok": True,
            "exchange": clean_exch,
            "segment": sched.segment,
            "overall_ready": overall_ready,
            "passed_count": passed_count,
            "total_count": len(checks),
            "blocking_failures": len(blocking_failures),
            "checked_at_ist": ref_dt.isoformat(timespec="seconds"),
            "host_environment": host_env,
            "checks": [c.to_dict() for c in checks],
        }


def get_host_environment_status() -> Dict[str, Any]:
    """
    Evaluate whether AlgoDesk is running on an always-on supervised server vs a
    desktop/laptop workstation (e.g. macOS Darwin / Windows laptop).
    """
    import platform

    sys_name = platform.system() or "Unknown"
    machine = platform.machine() or ""
    py_ver = platform.python_version()
    supervised_env = str(os.environ.get("ALGODESK_SUPERVISED_SERVER", "")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    cloud_env = bool(
        os.environ.get("K_SERVICE")
        or os.environ.get("FLY_APP_NAME")
        or os.environ.get("RENDER")
        or os.environ.get("SYSTEMD_EXEC_PID")
        or os.environ.get("SUPERVISOR_ENABLED")
    )
    is_workstation = sys_name in {"Darwin", "Windows"} and not supervised_env
    is_supervised_server = (not is_workstation) and (supervised_env or cloud_env)

    if is_supervised_server:
        host_type = "supervised_server"
        risk_level = "OK"
        supervisor = "systemd/cloud" if cloud_env else "supervised_env"
        advisory = (
            f"Running on supervised server ({sys_name} {machine}, Python {py_ver}). "
            "Broker-side protective SL/SL-M orders and startup reconciliation remain active."
        )
    elif is_workstation:
        host_type = "workstation"
        risk_level = "HIGH"
        supervisor = "workstation"
        advisory = (
            f"Running on local workstation ({sys_name} {machine}, Python {py_ver}). "
            "Laptop sleep, lid close, or network drops pause local strategy workers; "
            "broker-side protective SL/SL-M stops guard open entries, and an always-on Linux server "
            "with a process supervisor (systemd/Docker) is recommended for unattended live auto-trading."
        )
    else:
        host_type = "unsupervised_host"
        risk_level = "WARNING"
        supervisor = "unsupervised"
        advisory = (
            f"Running on {sys_name} {machine} (Python {py_ver}) without process-supervisor confirmation "
            "(set ALGODESK_SUPERVISED_SERVER=1 under systemd/Docker). Broker-side SL/SL-M stops remain active."
        )

    return {
        "system": sys_name,
        "machine": machine,
        "python_version": py_ver,
        "host_type": host_type,
        "supervisor": supervisor,
        "risk_level": risk_level,
        "is_workstation": is_workstation,
        "is_supervised_server": is_supervised_server,
        "broker_side_stops_enabled": True,
        "advisory": advisory,
    }


from core.container import lazy_singleton as _lazy_singleton

kill_switch_controller = _lazy_singleton("kill_switch_controller", KillSwitchController)

__all__ = [
    "KillSwitchController",
    "PreflightCheckItem",
    "PreflightChecker",
    "fetch_broker_margin_summary",
    "get_host_environment_status",
    "kill_switch_controller",
]

