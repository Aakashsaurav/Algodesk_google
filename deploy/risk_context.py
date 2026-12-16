"""
deploy/risk_context.py
======================
Authoritative paper-scoped and account-wide live risk snapshots (`RiskContext`),
including fail-closed broker position/funds/order queries and IST daily net P&L.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from broker.base import BrokerBase, build_position_identity
from config import IST_TZ
from deploy.helpers import RiskInputUnavailableError

logger = logging.getLogger(__name__)

_MAX_SNAPSHOT_AGE_SEC: float = 30.0
_KNOWN_CONFLICTING_BROKERS = {"upstox", "zerodha", "fyers", "fyers_demo", "paper", "yfinance"}


class RiskContext:
    """Authoritative portfolio risk-context builder for paper and live gates."""

    @staticmethod
    def _validate_adapter_identity_and_session(
        adapter: Any,
        *,
        expected_broker: str,
        expected_account_id: str = "",
    ) -> Tuple[bool, List[str]]:
        """
        H-03 / H-04: Verify broker identity match and active trading authentication without
        relying on stale local `_connected` boolean flags.
        """
        errs: List[str] = []
        raw_name = str(getattr(adapter, "name", "") or getattr(adapter, "BROKER_ID", "") or "").strip().lower()
        exp_broker = (expected_broker or "upstox").strip().lower()

        if raw_name:
            try:
                from broker.registry import BrokerRegistry

                registered = {str(b).strip().lower() for b in BrokerRegistry.list_brokers()} | _KNOWN_CONFLICTING_BROKERS
            except Exception:
                registered = set(_KNOWN_CONFLICTING_BROKERS)
            if raw_name in registered and raw_name != exp_broker:
                errs.append(
                    f"Broker adapter identity mismatch: expected '{exp_broker}' for trading execution, got '{raw_name}'."
                )

        has_custom_health = (
            hasattr(adapter, "health_check")
            and callable(getattr(adapter, "health_check"))
            and getattr(type(adapter), "health_check", None) is not BrokerBase.health_check
        )
        if has_custom_health:
            try:
                snap = adapter.health_check()
                snap_broker = str(getattr(snap, "broker_id", "") or "").strip().lower()
                if snap_broker and raw_name and snap_broker != raw_name:
                    errs.append(
                        f"Broker health identity mismatch: adapter='{raw_name}', health='{snap_broker}'."
                    )
                if snap_broker and snap_broker in _KNOWN_CONFLICTING_BROKERS and snap_broker != exp_broker:
                    errs.append(
                        f"Broker health identity mismatch: expected '{exp_broker}', got '{snap_broker}'."
                    )
                auth_mode = str(getattr(snap, "auth_mode", "") or "").strip().lower()
                if auth_mode == "analytics_token":
                    errs.append(
                        "Read-only analytics token cannot authorize live trading risk context (daily OAuth session required)."
                    )
                if not bool(getattr(snap, "is_connected", False)):
                    msg_detail = str(getattr(snap, "message", "") or getattr(snap, "state", "DISCONNECTED"))
                    errs.append(
                        f"Trading broker '{raw_name or exp_broker}' live session check failed ({msg_detail})."
                    )
                if expected_account_id:
                    verified_uid = str(getattr(adapter, "_verified_user_id", "") or "").strip()
                    client_id = str(getattr(snap, "client_id", "") or "").strip()
                    if verified_uid and verified_uid != expected_account_id:
                        errs.append(
                            f"Bound account mismatch: expected '{expected_account_id}', verified '{verified_uid}'."
                        )
                    elif (not verified_uid) and client_id and "•" not in client_id and client_id != expected_account_id:
                        errs.append(
                            f"Bound account mismatch: expected '{expected_account_id}', health client_id='{client_id}'."
                        )
            except Exception as exc:
                errs.append(f"Broker health_check() failed ({exc.__class__.__name__}: {exc})")

        if hasattr(adapter, "is_authenticated"):
            try:
                if not bool(adapter.is_authenticated()):
                    errs.append(
                        f"Trading broker '{raw_name or exp_broker}' is not authenticated (fail-closed)."
                    )
            except Exception as exc:
                errs.append(f"Broker is_authenticated() check failed ({exc.__class__.__name__}: {exc})")
        elif not has_custom_health:
            errs.append(
                f"Trading broker '{raw_name or exp_broker}' does not implement session authentication checks (fail-closed)."
            )

        return (len(errs) == 0), errs

    @staticmethod
    def _validate_snapshot_freshness(
        adapter: Any,
        *,
        kind: str,
        payload: Any = None,
        max_age_sec: float = _MAX_SNAPSHOT_AGE_SEC,
    ) -> Optional[str]:
        """C-01: Reject any cached, incomplete, or stale broker snapshot."""
        if isinstance(payload, dict):
            if payload.get("cached") is True or payload.get("fresh") is False:
                return f"Broker '{kind}' snapshot is cached/non-authoritative (fail-closed)."
            src = str(payload.get("source") or "").strip().lower()
            if src.endswith("_cache"):
                return f"Broker '{kind}' snapshot came from cache '{src}' (fail-closed)."
        if hasattr(adapter, "get_snapshot_metadata"):
            try:
                meta = adapter.get_snapshot_metadata(kind)
            except Exception as exc:
                return f"Broker snapshot metadata check failed for '{kind}': {exc}"
            if isinstance(meta, dict) and meta:
                if meta.get("cached") is True or meta.get("fresh") is False:
                    return f"Broker '{kind}' metadata flagged cached/stale snapshot (fail-closed)."
                if not str(meta.get("retrieved_at_ist") or "").strip():
                    return f"Broker '{kind}' snapshot missing retrieval timestamp (fail-closed)."
                ts_mono = meta.get("retrieved_at_mono")
                if ts_mono is not None:
                    age_s = time.monotonic() - float(ts_mono)
                    if age_s > max(1.0, float(max_age_sec)):
                        return (
                            f"Broker '{kind}' snapshot expired ({int(age_s)}s > {int(max_age_sec)}s); fail-closed."
                        )
        return None

    def _today_realized_pnl_locked(self, *, exec_mode_scope: str = "live") -> float:
        """
        Compute today's IST trading-day realized NET P&L (after charges) from SQLite (C-02 / C-07).
        Strictly fails closed: raises RiskInputUnavailableError on ANY DB error rather than returning 0.0.
        """
        today_prefix = datetime.now(tz=IST_TZ).strftime("%Y-%m-%d")
        scope = (exec_mode_scope or "live").strip().lower()
        mode_clause = "d.exec_mode = 'paper'" if scope == "paper" else "d.exec_mode != 'paper'"
        try:
            with self._connect() as conn:
                row = conn.execute(
                    f"""
                    SELECT COALESCE(SUM(t.net_pnl), 0.0) AS day_pnl
                    FROM deployment_trades t
                    JOIN deployments d ON d.id = t.deployment_id
                    WHERE {mode_clause} AND t.executed_at_ist LIKE ?
                    """,
                    (f"{today_prefix}%",),
                ).fetchone()
            return float(row["day_pnl"] or 0.0) if row else 0.0
        except Exception as exc:
            msg = f"Authoritative today IST realized P&L query failed ({exc.__class__.__name__}: {exc})"
            logger.error("C-07 FAIL-CLOSED: %s", msg, exc_info=True)
            raise RiskInputUnavailableError(msg, failures=[msg]) from exc

    def _paper_risk_context_locked(
        self,
        rt: Dict[str, Any],
    ) -> Tuple[int, float, float, float]:
        """Build paper-scoped portfolio risk snapshot so Paper enforces RiskLimitManager identically to live (C-06)."""
        identities: Dict[str, Dict[str, Any]] = {}
        unrealized = 0.0
        for dep in self._runtime.values():
            if dep["exec_mode"] != "paper":
                continue
            dep_exch = str(dep.get("exchange") or "NSE").strip().upper()
            dep_prod = str((dep.get("spec") or {}).get("product") or "MIS").strip().upper()
            for sym, p in dep["positions"].items():
                q_abs = abs(int(p.get("qty") or 0))
                if q_abs <= 0:
                    continue
                px = float(p.get("last_price") or p.get("entry_price") or 0.0)
                c = self._resolve_contract_locked(dep, sym)
                ident = build_position_identity(
                    symbol=sym,
                    exchange=dep_exch,
                    segment=c.segment,
                    instrument_key=str(dep.get("instrument_keys", {}).get(sym) or c.primary_broker_key or ""),
                    product=dep_prod,
                    expiry=c.expiry,
                    strike=c.strike,
                    option_type=c.option_type,
                )
                entry = identities.get(ident)
                if entry is None:
                    identities[ident] = {"symbol": sym.upper(), "qty": q_abs, "notional": q_abs * px}
                else:
                    entry["qty"] += q_abs
                    entry["notional"] += q_abs * px
            unrealized += float(dep.get("unrealized_pnl") or 0.0)

        today_realized = self._today_realized_pnl_locked(exec_mode_scope="paper")
        total_day_pnl = today_realized + unrealized
        open_positions = len(identities)
        gross_exposure = sum(v["notional"] for v in identities.values())
        pending_exposure = self._oms.get_pending_exposure_inr(broker_id="paper", exclude_paper=False)
        daily_loss = max(0.0, -total_day_pnl)
        return open_positions, round(gross_exposure, 2), round(pending_exposure, 2), round(daily_loss, 2)

    def _account_risk_context_locked(
        self,
        rt: Dict[str, Any],
        *,
        broker_adapter: Optional[BrokerBase] = None,
    ) -> Tuple[int, float, float, float, bool, Optional[float]]:
        """
        Build an authoritative account-wide risk snapshot (C-01 / H-03 / H-04 FAIL-CLOSED):
        1. Internal AlgoDesk live deployments (attribution layer).
        2. Authoritative IST today realized NET P&L from SQLite `deployment_trades.net_pnl`
           (NO test-only in-memory fallback; fails closed on DB error).
        3. Live verified adapter identity + session check (NO stale `_connected` fallback).
        4. Fresh, authoritative broker positions, funds, and orders (rejects cached/stale snapshots).
        5. ANY failure raises `RiskInputUnavailableError` so live entries are BLOCKED while exits proceed.
        """
        failures: List[str] = []
        internal_identities: Dict[str, Dict[str, Any]] = {}
        internal_unrealized = 0.0
        for dep in self._runtime.values():
            if dep["exec_mode"] == "paper":
                continue
            dep_exch = str(dep.get("exchange") or "NSE").strip().upper()
            dep_prod = str((dep.get("spec") or {}).get("product") or "MIS").strip().upper()
            for sym, p in dep["positions"].items():
                q_abs = abs(int(p.get("qty") or 0))
                if q_abs <= 0:
                    continue
                px = float(p.get("last_price") or p.get("entry_price") or 0.0)
                c = self._resolve_contract_locked(dep, sym)
                ident = build_position_identity(
                    symbol=sym,
                    exchange=dep_exch,
                    segment=c.segment,
                    instrument_key=str(dep.get("instrument_keys", {}).get(sym) or c.primary_broker_key or ""),
                    product=dep_prod,
                    expiry=c.expiry,
                    strike=c.strike,
                    option_type=c.option_type,
                )
                entry = internal_identities.get(ident)
                if entry is None:
                    internal_identities[ident] = {"symbol": sym.upper(), "qty": q_abs, "notional": q_abs * px}
                else:
                    entry["qty"] += q_abs
                    entry["notional"] += q_abs * px
            internal_unrealized += float(dep.get("unrealized_pnl") or 0.0)

        today_realized = self._today_realized_pnl_locked(exec_mode_scope="live")
        total_day_pnl = today_realized + internal_unrealized

        open_positions = len(internal_identities)
        gross_exposure = sum(v["notional"] for v in internal_identities.values())
        pending_exposure = self._oms.get_pending_exposure_inr(exclude_paper=True)
        avail_margin: Optional[float] = None

        spec_obj = rt.get("spec") or {}
        spec_broker = str(spec_obj.get("trading_broker") or "").strip().lower()
        store_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
        trading_broker = spec_broker or store_broker
        if spec_broker and store_broker and spec_broker != store_broker and broker_adapter is None:
            failures.append(
                f"Configured deployment broker '{spec_broker}' does not match active trading broker '{store_broker}'."
            )
        expected_account_id = str(spec_obj.get("account_id") or "").strip()

        adapter = broker_adapter
        broker_disconnected = False
        if adapter is None:
            try:
                cand = self._broker_resolver(trading_broker)
                if cand is None:
                    broker_disconnected = True
                    failures.append(
                        f"Trading broker '{trading_broker}' adapter is unavailable (not configured); "
                        "authoritative account snapshot cannot be loaded (fail-closed)."
                    )
                else:
                    ok_id, id_errs = self._validate_adapter_identity_and_session(
                        cand,
                        expected_broker=trading_broker,
                        expected_account_id=expected_account_id,
                    )
                    if ok_id:
                        adapter = cand
                    else:
                        broker_disconnected = True
                        failures.extend(id_errs)
            except Exception as exc:
                broker_disconnected = True
                failures.append(f"Broker adapter lookup failed: {exc.__class__.__name__}: {exc}")
        else:
            ok_id, id_errs = self._validate_adapter_identity_and_session(
                adapter,
                expected_broker=trading_broker,
                expected_account_id=expected_account_id,
            )
            if not ok_id:
                broker_disconnected = True
                failures.extend(id_errs)
                adapter = None

        if adapter is not None:
            try:
                raw_positions = adapter.get_positions()
                if raw_positions is None:
                    raise RiskInputUnavailableError("Broker get_positions() returned None (incomplete snapshot).")
                stale_err = self._validate_snapshot_freshness(adapter, kind="positions", payload=raw_positions)
                if stale_err:
                    raise RiskInputUnavailableError(stale_err)
                broker_positions = list(raw_positions)
                internal_syms = {v["symbol"] for v in internal_identities.values()}
                external_pnl = 0.0
                for bp in broker_positions:
                    bp_meta = getattr(bp, "metadata", None)
                    if isinstance(bp_meta, dict):
                        snap = bp_meta.get("snapshot")
                        if isinstance(snap, dict) and (snap.get("cached") is True or snap.get("fresh") is False):
                            raise RiskInputUnavailableError("Broker position item carried cached/non-fresh snapshot.")
                    q_abs = abs(int(getattr(bp, "quantity", 0) or 0))
                    if q_abs <= 0:
                        continue
                    bp_ident = getattr(bp, "identity_key", "") or build_position_identity(
                        symbol=str(getattr(bp, "symbol", "")),
                        exchange=str(getattr(bp, "exchange", "NSE")),
                        instrument_key=str(getattr(bp, "instrument_key", "")),
                        product=str(getattr(bp, "product", "MIS")),
                    )
                    bp_sym = str(getattr(bp, "symbol", "") or "").strip().upper()
                    bp_notional = float(getattr(bp, "market_value", 0.0) or 0.0)
                    if bp_ident in internal_identities:
                        diff = bp_notional - internal_identities[bp_ident]["notional"]
                        if diff > 0:
                            gross_exposure += diff
                    elif bp_sym in internal_syms:
                        open_positions += 1
                        gross_exposure += bp_notional
                        external_pnl += float(getattr(bp, "realized_pnl", 0.0) or 0.0) + float(
                            getattr(bp, "unrealized_pnl", 0.0) or 0.0
                        )
                    else:
                        open_positions += 1
                        gross_exposure += bp_notional
                        external_pnl += float(getattr(bp, "realized_pnl", 0.0) or 0.0) + float(
                            getattr(bp, "unrealized_pnl", 0.0) or 0.0
                        )
                total_day_pnl += external_pnl
            except Exception as exc:
                msg = f"Broker get_positions() failed ({exc.__class__.__name__}: {exc})"
                logger.error("C-01/C-07 FAIL-CLOSED: %s", msg)
                failures.append(msg)

            try:
                funds = adapter.get_funds()
                stale_err = self._validate_snapshot_freshness(adapter, kind="funds", payload=funds)
                if stale_err:
                    raise RiskInputUnavailableError(stale_err)
                if isinstance(funds, dict) and funds.get("available") is not None:
                    avail_margin = float(funds["available"])
                elif hasattr(adapter, "get_balance"):
                    bal = adapter.get_balance()
                    if bal is not None and getattr(bal, "available_cash", None) is not None:
                        bal_meta = getattr(bal, "metadata", None)
                        if isinstance(bal_meta, dict) and (bal_meta.get("cached") is True or bal_meta.get("fresh") is False):
                            raise RiskInputUnavailableError("Broker balance snapshot flagged cached/non-fresh.")
                        avail_margin = float(bal.available_cash)
                if avail_margin is None:
                    msg = "Broker funds snapshot is missing authoritative 'available' margin (fail-closed)."
                    logger.error("C-01 FAIL-CLOSED: %s", msg)
                    failures.append(msg)
            except Exception as exc:
                msg = f"Broker get_funds() failed ({exc.__class__.__name__}: {exc})"
                logger.error("C-01/C-07 FAIL-CLOSED: %s", msg)
                failures.append(msg)

            try:
                raw_orders = adapter.get_orders()
                if raw_orders is None:
                    raise RiskInputUnavailableError("Broker get_orders() returned None (incomplete snapshot).")
                stale_err = self._validate_snapshot_freshness(adapter, kind="orders", payload=raw_orders)
                if stale_err:
                    raise RiskInputUnavailableError(stale_err)
                broker_orders = list(raw_orders)
                broker_pending = 0.0
                for bo in broker_orders:
                    st = getattr(bo, "status", None)
                    if st is not None and getattr(st, "is_active", False):
                        req = getattr(bo, "request", None)
                        rem = int(getattr(bo, "remaining_quantity", 0) or 0)
                        px = float(getattr(req, "price", 0.0) or getattr(bo, "average_fill_price", 0.0) or 0.0)
                        if rem > 0 and px > 0 and str(getattr(req, "side", "")).upper() in {"BUY", "SHORT"}:
                            broker_pending += rem * px
                pending_exposure = max(pending_exposure, round(broker_pending, 2))
            except Exception as exc:
                msg = f"Broker get_orders() failed ({exc.__class__.__name__}: {exc})"
                logger.error("C-01/C-07 FAIL-CLOSED: %s", msg)
                failures.append(msg)

        if failures:
            if self._watchdog is not None:
                try:
                    self._watchdog.report_dimension(
                        "broker_connectivity",
                        healthy=False,
                        error=failures[0],
                        immediate_degrade=True,
                    )
                except Exception:
                    pass
            try:
                self._audit.log(
                    event_type="RISK_INPUT_UNAVAILABLE",
                    actor="risk_context",
                    payload={
                        "deployment_id": rt.get("id"),
                        "trading_broker": trading_broker,
                        "broker_disconnected": broker_disconnected,
                        "failures": list(failures),
                    },
                )
            except Exception:
                pass
            if broker_disconnected:
                try:
                    self._notifier.notify_event(
                        "RISK_INPUT_UNAVAILABLE",
                        f"Broker Disconnected — Live Entries Blocked ({trading_broker.upper()})",
                        list(failures),
                    )
                except Exception:
                    pass
            raise RiskInputUnavailableError(
                f"Risk inputs unavailable (fail-closed): {'; '.join(failures)}",
                failures=failures,
            )

        daily_loss = max(0.0, -total_day_pnl)
        wd_degraded = bool(self._watchdog.is_degraded) if self._watchdog is not None else False
        return open_positions, round(gross_exposure, 2), round(pending_exposure, 2), round(daily_loss, 2), wd_degraded, avail_margin

