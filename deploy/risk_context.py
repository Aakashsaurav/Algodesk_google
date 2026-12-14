"""
deploy/risk_context.py
======================
Authoritative paper-scoped and account-wide live risk snapshots (`RiskContext`),
including fail-closed broker position/funds/order queries and IST daily net P&L.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from broker.base import BrokerBase, build_position_identity
from config import IST_TZ
from deploy.helpers import RiskInputUnavailableError

logger = logging.getLogger(__name__)


class RiskContext:
    """Authoritative portfolio risk-context builder for paper and live gates."""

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
        Build an authoritative account-wide risk snapshot (C-02 / C-07 FAIL-CLOSED):
        1. Internal AlgoDesk live deployments (attribution layer).
        2. Authoritative IST today realized NET P&L from SQLite `deployment_trades.net_pnl`
           (NO test-only in-memory fallback; fails closed on DB error).
        3. Authoritative broker positions (`broker.get_positions()`), funds (`broker.get_funds()`),
           and open working orders (`broker.get_orders()`).
        4. ANY exception while loading DB P&L or broker positions/funds/orders raises
           `RiskInputUnavailableError` so live entries are BLOCKED (fail closed) while
           exits remain permitted.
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

        # Authoritative trading-day bounded realized NET P&L from SQLite (NO in-memory test fallback!)
        today_realized = self._today_realized_pnl_locked(exec_mode_scope="live")
        total_day_pnl = today_realized + internal_unrealized

        open_positions = len(internal_identities)
        gross_exposure = sum(v["notional"] for v in internal_identities.values())
        pending_exposure = self._oms.get_pending_exposure_inr(exclude_paper=True)
        avail_margin: Optional[float] = None

        # Resolve authoritative trading broker adapter
        adapter = broker_adapter
        if adapter is None:
            try:
                trading_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
                cand = self._broker_resolver(trading_broker)
                if getattr(cand, "_connected", False) or (hasattr(cand, "is_authenticated") and cand.is_authenticated()):
                    adapter = cand
            except Exception as exc:
                failures.append(f"Broker adapter lookup failed: {exc.__class__.__name__}: {exc}")

        if adapter is not None:
            try:
                broker_positions = list(adapter.get_positions() or [])
                internal_syms = {v["symbol"] for v in internal_identities.values()}
                external_pnl = 0.0
                for bp in broker_positions:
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
                logger.error("C-07 FAIL-CLOSED: %s", msg)
                failures.append(msg)

            try:
                funds = adapter.get_funds()
                if isinstance(funds, dict) and funds.get("available") is not None:
                    avail_margin = float(funds["available"])
            except Exception as exc:
                msg = f"Broker get_funds() failed ({exc.__class__.__name__}: {exc})"
                logger.error("C-07 FAIL-CLOSED: %s", msg)
                failures.append(msg)

            try:
                broker_orders = list(adapter.get_orders() or [])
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
                logger.error("C-07 FAIL-CLOSED: %s", msg)
                failures.append(msg)

        if failures:
            raise RiskInputUnavailableError(
                f"Risk inputs unavailable (fail-closed): {'; '.join(failures)}",
                failures=failures,
            )

        daily_loss = max(0.0, -total_day_pnl)
        wd_degraded = bool(self._watchdog.is_degraded) if self._watchdog is not None else False
        if avail_margin is None and self._watchdog is not None:
            try:
                wd_st = self._watchdog.status()
                last_eval = wd_st.get("last_evaluation") if isinstance(wd_st, dict) else None
                if isinstance(last_eval, dict) and last_eval.get("broker_connected"):
                    tel = last_eval.get("telemetry") or {}
                    if "available_margin_inr" in tel and tel["available_margin_inr"] is not None:
                        avail_margin = float(tel["available_margin_inr"])
            except Exception:
                avail_margin = None
        return open_positions, round(gross_exposure, 2), round(pending_exposure, 2), round(daily_loss, 2), wd_degraded, avail_margin

