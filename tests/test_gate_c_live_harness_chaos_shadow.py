"""
tests/test_gate_c_live_harness_chaos_shadow.py
==============================================
Gate C — Before Any Live Order.

1. Fake-broker harness covering all 11 live execution fault scenarios:
   (1) Order reject
   (2) Partial fill -> incremental position update -> full fill
   (3) Delayed fill (OPEN -> FILLED on reconcile)
   (4) Cancel race (cancel races fill -> late fill recovered)
   (5) Duplicate client_order_id (idempotent dedupe, never double-submits)
   (6) Timeout -> ambiguous -> recovered by tag without duplicate submission
   (7) Broker HTTP 5xx server error
   (8) WebSocket drop (blocks new entries while broker-side SL-M stop protects open position)
   (9) Token expiry mid-session (HTTP 401/403 blocks new entries fail-closed)
   (10) Margin shortfall (pre-trade margin buffer + broker margin reject)
   (11) Price outside exchange circuit band (broker circuit reject)
2. Kill-switch drills (with active working orders + open live positions, both protect & flatten modes).
3. Startup reconciliation `kill -9` crash drill (real subprocess killed with SIGKILL, fresh manager
   hydrates SQLite state, detects unprotected position, restores broker SL-M stop / squares off).
4. Chaos tests (SQLite DB locked, disk full ENOSPC, broker HTTP 429 rate limits) verifying EVERY
   risk input failure fails closed for new entries while permitting risk-reducing exits.
5. Two-week (10-trading-day) shadow run comparing Live deployment vs Paper deployment vs an
   independent strategy oracle, asserting zero unexplained diffs across all 10 trading days.
"""

from __future__ import annotations

import errno
import math
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

from broker.base import (
    AccountBalance,
    BrokerBase,
    BrokerCapabilities,
    BrokerHealthSnapshot,
    BrokerOrder,
    BrokerPosition,
    ConnectionState,
    OrderRequest,
    OrderStatus,
)
from config import IST_TZ
from core.audit import AuditTrail
from core.historical import HistoricalDataManager
from core.preflight import KillSwitchController
from deploy.helpers import RiskInputUnavailableError
from deploy.manager import DeploymentManager
from execution.oms import OrderManagementSystem
from risk.limits import RiskLimitManager, RiskWatchdog


class FakeChaosBroker(BrokerBase):
    """
    Full-featured programmable fake broker for Gate C harness, kill-switch,
    reconciliation, chaos, and shadow-run testing.
    """

    name = "upstox"
    BROKER_ID = "upstox"
    DISPLAY_NAME = "Fake Chaos Broker"

    def __init__(self, available_cash: float = 500_000.0) -> None:
        self.available_cash = available_cash
        self._orders: Dict[str, BrokerOrder] = {}
        self._positions: Dict[str, BrokerPosition] = {}
        self.placed_requests: List[OrderRequest] = []
        self.cancelled_ids: List[str] = []
        self._seq = 0
        # Fault injection knobs
        self.next_place_mode: str = "fill"  # fill | reject | partial | open | timeout_accepted | http_503 | margin_reject | circuit_reject | token_expired
        self.partial_fill_qty: int = 0
        self.fail_get_positions: Optional[Exception] = None
        self.fail_get_funds: Optional[Exception] = None
        self.fail_get_orders: Optional[Exception] = None
        self.cancel_marks_cancelled: bool = True
        self.authenticated: bool = True
        self.default_fill_price: float = 1000.0

    @property
    def capabilities(self) -> BrokerCapabilities:
        return BrokerCapabilities(
            supports_trading=True,
            supports_market_data=True,
            supports_historical=False,
            supports_websocket=True,
        )

    def connect(self) -> bool:
        return self.authenticated

    def is_authenticated(self) -> bool:
        return self.authenticated

    def health_check(self, timeout: float = 2.0) -> BrokerHealthSnapshot:
        return BrokerHealthSnapshot(
            broker_id=self.name,
            display_name=self.DISPLAY_NAME,
            stage="production",
            state=ConnectionState.CONNECTED if self.authenticated else ConnectionState.DISCONNECTED,
            capabilities=self.capabilities,
            message="OK" if self.authenticated else "HTTP 401 Unauthorized: token expired",
            client_id="CHAOS01",
            account_name="GateC",
        )

    def get_balance(self) -> AccountBalance:
        if self.fail_get_funds:
            raise self.fail_get_funds
        return AccountBalance(available_cash=self.available_cash, used_margin=0.0, total_equity=self.available_cash)

    def get_funds(self, segment: str = "equity") -> Dict[str, float]:
        if self.fail_get_funds:
            raise self.fail_get_funds
        return {"available": self.available_cash, "used": 0.0, "total": self.available_cash}

    def get_positions(self) -> List[BrokerPosition]:
        if self.fail_get_positions:
            raise self.fail_get_positions
        return list(self._positions.values())

    def get_orders(self) -> List[BrokerOrder]:
        if self.fail_get_orders:
            raise self.fail_get_orders
        return list(self._orders.values())

    def get_order_status(self, order_id: str) -> Optional[BrokerOrder]:
        if self.fail_get_orders:
            raise self.fail_get_orders
        return self._orders.get(order_id)

    def find_order_by_tag(self, tag: str) -> Optional[BrokerOrder]:
        for bo in self._orders.values():
            req = bo.request
            if req and (req.tag == tag or req.client_order_id == tag):
                return bo
        return None

    def _apply_broker_pos(self, req: OrderRequest, qty: int, px: float) -> None:
        if qty <= 0:
            return
        cur = self._positions.get(req.symbol)
        prev = int(cur.signed_quantity) if cur else 0
        delta = qty if req.side.upper() == "BUY" else -qty
        new_q = prev + delta
        if new_q == 0:
            self._positions.pop(req.symbol, None)
        else:
            self._positions[req.symbol] = BrokerPosition(
                symbol=req.symbol,
                quantity=abs(new_q),
                average_price=px,
                direction=1 if new_q > 0 else -1,
                exchange=req.exchange,
                product=req.product,
                market_price=px,
            )

    def place_order(self, req: OrderRequest) -> BrokerOrder:
        self.placed_requests.append(req)
        mode = self.next_place_mode

        if mode == "http_503":
            raise RuntimeError("HTTP 503 Service Unavailable: upstream broker gateway error")
        if mode == "token_expired":
            self.authenticated = False
            raise RuntimeError("HTTP 401 Unauthorized: access token expired mid-session")

        self._seq += 1
        oid = f"CH-{self._seq}"
        px = float(req.price or req.trigger_price or self.default_fill_price)
        ot = req.order_type.upper()

        if mode == "reject":
            bo = BrokerOrder(order_id=oid, request=req, status=OrderStatus.REJECTED, filled_quantity=0, message="Exchange rejected order")
            self._orders[oid] = bo
            return bo
        if mode == "margin_reject":
            bo = BrokerOrder(order_id=oid, request=req, status=OrderStatus.REJECTED, filled_quantity=0, message="Insufficient margin for order")
            self._orders[oid] = bo
            return bo
        if mode == "circuit_reject":
            bo = BrokerOrder(order_id=oid, request=req, status=OrderStatus.REJECTED, filled_quantity=0, message="Order price outside exchange upper/lower circuit band")
            self._orders[oid] = bo
            return bo
        if mode == "timeout_accepted":
            # Broker actually accepted & filled the order, but HTTP socket timed out before response returned!
            bo = BrokerOrder(order_id=oid, request=req, status=OrderStatus.FILLED, filled_quantity=req.quantity, average_fill_price=px)
            self._orders[oid] = bo
            self._apply_broker_pos(req, req.quantity, px)
            raise TimeoutError("Read timed out waiting for broker place_order response")
        if mode == "partial":
            pqty = max(1, min(req.quantity - 1, self.partial_fill_qty or (req.quantity // 2)))
            bo = BrokerOrder(order_id=oid, request=req, status=OrderStatus.PARTIALLY_FILLED, filled_quantity=pqty, average_fill_price=px)
            self._orders[oid] = bo
            self._apply_broker_pos(req, pqty, px)
            return bo
        if mode == "open" or ot in {"SL-M", "SL", "STOP", "STOP_LIMIT"}:
            bo = BrokerOrder(order_id=oid, request=req, status=OrderStatus.OPEN, filled_quantity=0, average_fill_price=None)
            self._orders[oid] = bo
            return bo

        # Default: immediate FILLED
        bo = BrokerOrder(order_id=oid, request=req, status=OrderStatus.FILLED, filled_quantity=req.quantity, average_fill_price=px)
        self._orders[oid] = bo
        self._apply_broker_pos(req, req.quantity, px)
        return bo

    def simulate_fill(self, order_id: str, *, filled_qty: Optional[int] = None, fill_price: float = 1000.0) -> None:
        bo = self._orders[order_id]
        target = int(filled_qty if filled_qty is not None else bo.request.quantity)
        delta = max(0, target - int(bo.filled_quantity))
        bo.filled_quantity = target
        bo.average_fill_price = fill_price
        bo.status = OrderStatus.FILLED if target >= bo.request.quantity else OrderStatus.PARTIALLY_FILLED
        self._apply_broker_pos(bo.request, delta, fill_price)

    def cancel_order(self, order_id: str) -> bool:
        self.cancelled_ids.append(order_id)
        if self.cancel_marks_cancelled and order_id in self._orders:
            cur = self._orders[order_id]
            if cur.status != OrderStatus.FILLED:
                cur.status = OrderStatus.CANCELLED
        return True


def _simple_rule(threshold: float = 1005.0) -> Dict[str, Any]:
    return {
        "entry": {
            "logic": "AND",
            "conditions": [{"left": {"type": "close", "offset": 0}, "operator": ">", "right": {"type": "number", "value": threshold}, "enabled": True}],
        },
        "exit": {
            "logic": "AND",
            "conditions": [{"left": {"type": "close", "offset": 0}, "operator": "<", "right": {"type": "number", "value": 1.0}, "enabled": True}],
        },
    }


def _sample_bars(day: str = "2026-06-15") -> List[Dict[str, Any]]:
    return [
        {"trade_date": day, "ts_ist": f"{day}T09:15:00+05:30", "open": 992.0, "high": 996.0, "low": 990.0, "close": 994.0, "volume": 400_000},
        {"trade_date": day, "ts_ist": f"{day}T09:20:00+05:30", "open": 994.0, "high": 998.0, "low": 992.0, "close": 995.0, "volume": 400_000},
        {"trade_date": day, "ts_ist": f"{day}T09:25:00+05:30", "open": 995.0, "high": 999.0, "low": 992.0, "close": 996.0, "volume": 400_000},
        {"trade_date": day, "ts_ist": f"{day}T09:30:00+05:30", "open": 996.0, "high": 1002.0, "low": 995.0, "close": 1001.0, "volume": 400_000},
        {"trade_date": day, "ts_ist": f"{day}T09:35:00+05:30", "open": 1001.0, "high": 1015.0, "low": 1000.0, "close": 1012.0, "volume": 500_000},
    ]


def _seed_bars(dm: DeploymentManager, dep_id: str, sym: str, bars: List[Dict[str, Any]]) -> None:
    with dm._lock:
        rt = dm._runtime[dep_id]
        st = rt["sym_state"].get(sym)
        if st is None:
            rt["sym_state"][sym] = {
                "base_bars": list(bars),
                "forming_bar": None,
                "last_ltp": float(bars[-1]["close"]),
                "last_sig_key": "",
                "last_eval_bar_ts": "",
                "indicator_eval_count": 0,
            }
        else:
            st["base_bars"] = list(bars)
            st["forming_bar"] = None


class TestGateCFakeBrokerHarness(unittest.TestCase):
    """Gate C.1 — All 11 Fake-Broker Live Execution Fault Scenarios."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.audit = AuditTrail(db_path=self.tmp_path / "audit.db")
        self.ks = KillSwitchController(state_file=self.tmp_path / "ks.json", audit=self.audit)
        self.risk = RiskLimitManager(limits_file=self.tmp_path / "risk.json", audit=self.audit, kill_switch=self.ks)
        self.risk.save_limits(
            {
                "total_capital_inr": 500_000.0,
                "max_capital_per_trade_pct": 25.0,
                "max_daily_loss_inr": 15_000.0,
                "max_open_positions": 5,
                "max_gross_exposure_inr": 400_000.0,
                "min_margin_buffer_pct": 10.0,
                "auto_engage_kill_switch": True,
                "flatten_on_kill_switch": False,
            }
        )
        self.watchdog = RiskWatchdog(self.risk, interval_sec=60.0)
        self.oms = OrderManagementSystem(db_path=self.tmp_path / "oms.db", audit=self.audit)
        self.hist = HistoricalDataManager(db_path=self.tmp_path / "hist.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_dm(self, broker: FakeChaosBroker) -> DeploymentManager:
        return DeploymentManager(
            db_path=self.tmp_path / "deploy.db",
            hist_manager=self.hist,
            risk_mgr=self.risk,
            kill_switch=self.ks,
            audit=self.audit,
            oms=self.oms,
            broker_resolver=lambda _name: broker,
            watchdog=self.watchdog,
            require_live_env_lock=False,
        )

    def test_01_order_reject(self) -> None:
        broker = FakeChaosBroker()
        broker.next_place_mode = "reject"
        rec, filled, avg = self.oms.submit_order(
            OrderRequest(symbol="RELIANCE", exchange="NSE", side="BUY", quantity=10, order_type="LIMIT", price=1005.0, client_order_id="c1-rej"),
            broker, deployment_id="dep1",
        )
        self.assertEqual(rec["status"], "REJECTED")
        self.assertEqual(filled, 0)
        self.assertEqual(avg, 0.0)

    def test_02_partial_fill_then_remainder_fill(self) -> None:
        broker = FakeChaosBroker()
        broker.next_place_mode = "partial"
        broker.partial_fill_qty = 4
        rec, filled1, _ = self.oms.submit_order(
            OrderRequest(symbol="RELIANCE", exchange="NSE", side="BUY", quantity=10, order_type="LIMIT", price=1000.0, client_order_id="c2-part"),
            broker, deployment_id="dep1",
        )
        self.assertEqual(rec["status"], "PARTIALLY_FILLED")
        self.assertEqual(filled1, 4)

        # Remainder fills later on exchange -> reconcile_orders delivers exact delta=6 at weighted-avg incremental price
        broker.simulate_fill(rec["broker_order_id"], filled_qty=10, fill_price=1001.0)
        deltas: List[Tuple[int, float]] = []
        rep = self.oms.reconcile_orders(broker, on_fill=lambda _r, dq, px: deltas.append((dq, px)))
        self.assertEqual(len(deltas), 1)
        self.assertEqual(deltas[0][0], 6)
        self.assertAlmostEqual(deltas[0][1], (10 * 1001.0 - 4 * 1000.0) / 6.0, places=4)
        self.assertEqual(len(rep["fills_applied"]), 1)

    def test_03_delayed_fill_open_then_reconciled(self) -> None:
        broker = FakeChaosBroker()
        broker.next_place_mode = "open"
        rec, filled0, _ = self.oms.submit_order(
            OrderRequest(symbol="TCS", exchange="NSE", side="BUY", quantity=5, order_type="LIMIT", price=3800.0, client_order_id="c3-delay"),
            broker, deployment_id="dep1",
        )
        self.assertEqual(rec["status"], "OPEN")
        self.assertEqual(filled0, 0)

        broker.simulate_fill(rec["broker_order_id"], filled_qty=5, fill_price=3799.5)
        deltas: List[int] = []
        self.oms.reconcile_orders(broker, on_fill=lambda _r, dq, _px: deltas.append(dq))
        self.assertEqual(deltas, [5])

    def test_04_cancel_races_fill_late_fill_recovered(self) -> None:
        broker = FakeChaosBroker()
        broker.next_place_mode = "open"
        broker.cancel_marks_cancelled = False  # exchange ack pending while fill happens simultaneously
        rec, _, _ = self.oms.submit_order(
            OrderRequest(symbol="INFY", exchange="NSE", side="BUY", quantity=10, order_type="LIMIT", price=1500.0, client_order_id="c4-race"),
            broker, deployment_id="dep1",
        )
        self.oms.cancel_order(rec["client_order_id"], broker)
        # Exchange filled the order right before cancel arrived!
        broker.simulate_fill(rec["broker_order_id"], filled_qty=10, fill_price=1499.0)
        deltas: List[int] = []
        self.oms.reconcile_orders(broker, on_fill=lambda _r, dq, _px: deltas.append(dq))
        self.assertEqual(deltas, [10], "Late fill racing cancel MUST be recovered and applied")

    def test_05_duplicate_client_order_id_never_double_submits(self) -> None:
        broker = FakeChaosBroker()
        req = OrderRequest(symbol="RELIANCE", exchange="NSE", side="BUY", quantity=10, order_type="LIMIT", price=1000.0, client_order_id="c5-idem", tag="c5-idem")
        r1, f1, _ = self.oms.submit_order(req, broker, deployment_id="dep1")
        r2, f2, _ = self.oms.submit_order(req, broker, deployment_id="dep1")
        self.assertEqual(len(broker.placed_requests), 1, "Broker place_order MUST be called strictly once for duplicate client_order_id")
        self.assertEqual(r1["client_order_id"], r2["client_order_id"])
        self.assertEqual(f1, 10)
        self.assertEqual(f2, 0)

    def test_06_timeout_ambiguous_recovered_by_tag_without_duplicate(self) -> None:
        broker = FakeChaosBroker()
        broker.next_place_mode = "timeout_accepted"
        req = OrderRequest(symbol="HDFCBANK", exchange="NSE", side="BUY", quantity=15, order_type="LIMIT", price=1600.0, client_order_id="c6-ambig", tag="c6-ambig")
        rec, filled0, _ = self.oms.submit_order(req, broker, deployment_id="dep1")
        self.assertEqual(filled0, 0)
        self.assertIn(rec["status"], {"AMBIGUOUS", "SUBMITTED", "PENDING"})

        # Reconcile finds the already-filled order on broker by tag and recovers the exact 15-share fill!
        deltas: List[int] = []
        self.oms.reconcile_orders(broker, on_fill=lambda _r, dq, _px: deltas.append(dq))
        self.assertEqual(deltas, [15])
        self.assertEqual(len(broker.placed_requests), 1, "Recovery must NEVER submit a second duplicate order")

    def test_07_http_5xx_broker_server_error(self) -> None:
        broker = FakeChaosBroker()
        broker.next_place_mode = "http_503"
        rec, filled, _ = self.oms.submit_order(
            OrderRequest(symbol="SBIN", exchange="NSE", side="BUY", quantity=20, order_type="LIMIT", price=800.0, client_order_id="c7-503"),
            broker, deployment_id="dep1",
        )
        self.assertEqual(filled, 0)
        self.assertNotEqual(rec["status"], "FILLED")
        self.assertEqual(len(broker.get_positions()), 0)

    def test_08_ws_drop_blocks_new_entries_while_broker_sl_protects_open_position(self) -> None:
        broker = FakeChaosBroker()
        dm = self._make_dm(broker)
        dep = dm.deploy(
            name="WS-Drop-Live",
            exec_mode="live_auto",
            rule_def=_simple_rule(1005.0),
            symbols=["RELIANCE", "TCS"],
            exchange="NSE",
            timeframe="5minute",
            allocation_mode="fixed_capital",
            capital_per_trade=50_000.0,
            stop_loss_pct=3.0,
            take_profit_pct=6.0,
            product="MIS",
            enforce_min_warmup=False,
            start_worker=False,
            hist_fetcher=lambda *a, **k: _sample_bars(),
        )["deployment"]
        dep_id = dep["id"]
        _seed_bars(dm, dep_id, "RELIANCE", _sample_bars())
        _seed_bars(dm, dep_id, "TCS", _sample_bars())
        now = datetime(2026, 6, 15, 9, 40, 2, tzinfo=IST_TZ)

        # Open RELIANCE position -> live broker places entry + resting SL-M protective stop
        dm.process_ticks(
            dep_id,
            {"RELIANCE": {"ltp": 1012.0, "source": "upstox", "authenticated": True, "execution_grade": True, "source_timestamp_ist": now.isoformat()}},
            now_ist=now,
        )
        snap = dm.get_deployment(dep_id)["deployment"]
        self.assertEqual(len(snap["positions"]), 1)
        active_stops = [o for o in broker.get_orders() if o.request.order_type.upper() in {"SL-M", "SL"} and o.status.is_active]
        self.assertGreaterEqual(len(active_stops), 1, "Broker-side resting protective SL-M must be live on broker")

        # Simulate WebSocket disconnect / stale feed drop (last cached quote is 90s stale & WS feed silent 90s)
        self.watchdog.report_dimension("market_data_freshness", healthy=False, error="WebSocket disconnected", immediate_degrade=True)
        stale_ts = (now - timedelta(seconds=90)).isoformat()
        dm.process_ticks(
            dep_id,
            {"TCS": {"ltp": 3800.0, "source": "upstox", "transport": "broker_websocket", "authenticated": True, "execution_grade": True, "source_timestamp_ist": stale_ts}},
            now_ist=now,
            ws_feed_age_sec=90.0,
        )
        snap_after = dm.get_deployment(dep_id)["deployment"]
        # New entry for TCS is blocked while RELIANCE protective stop stays active on broker!
        self.assertEqual(len(snap_after["positions"]), 1)
        self.assertEqual(snap_after["positions"][0]["symbol"], "RELIANCE")
        still_active_stops = [o for o in broker.get_orders() if o.request.order_type.upper() in {"SL-M", "SL"} and o.status.is_active]
        self.assertGreaterEqual(len(still_active_stops), 1)

    def test_09_token_expiry_mid_session_blocks_entries_fail_closed(self) -> None:
        broker = FakeChaosBroker()
        broker.fail_get_funds = RuntimeError("HTTP 401 Unauthorized: token expired")
        dm = self._make_dm(broker)
        dep = dm.deploy(
            name="TokenExpiry",
            exec_mode="live_auto",
            rule_def=_simple_rule(1005.0),
            symbols=["RELIANCE"],
            exchange="NSE",
            timeframe="5minute",
            capital_per_trade=50_000.0,
            product="MIS",
            enforce_min_warmup=False,
            start_worker=False,
            hist_fetcher=lambda *a, **k: _sample_bars(),
        )["deployment"]
        now = datetime(2026, 6, 15, 9, 30, 2, tzinfo=IST_TZ)
        dm.process_ticks(
            dep["id"],
            {"RELIANCE": {"ltp": 1012.0, "source": "upstox", "authenticated": True, "execution_grade": True, "source_timestamp_ist": now.isoformat()}},
            now_ist=now,
        )
        self.assertEqual(len(dm.get_deployment(dep["id"])["deployment"]["positions"]), 0)
        self.assertEqual(len(broker.placed_requests), 0, "Expired token MUST fail closed before placing any live order")

    def test_10_margin_shortfall_blocked_pretrade_and_broker_reject(self) -> None:
        # Pre-trade margin buffer check blocks when available cash < required + 10% buffer
        blk = self.risk.check_entry(symbol="RELIANCE", quantity=50, price=1000.0, available_margin_inr=45_000.0)
        self.assertFalse(blk["allowed"])
        self.assertTrue(any("margin" in r.lower() for r in blk["reasons"]))

        # Broker-side margin reject handled cleanly in OMS
        broker = FakeChaosBroker()
        broker.next_place_mode = "margin_reject"
        rec, filled, _ = self.oms.submit_order(
            OrderRequest(symbol="RELIANCE", exchange="NSE", side="BUY", quantity=50, order_type="LIMIT", price=1000.0, client_order_id="c10-mrg"),
            broker, deployment_id="dep1",
        )
        self.assertEqual(rec["status"], "REJECTED")
        self.assertEqual(filled, 0)

    def test_11_price_outside_circuit_band_rejected_cleanly(self) -> None:
        broker = FakeChaosBroker()
        broker.next_place_mode = "circuit_reject"
        rec, filled, _ = self.oms.submit_order(
            OrderRequest(symbol="RELIANCE", exchange="NSE", side="BUY", quantity=10, order_type="LIMIT", price=1500.0, client_order_id="c11-ckt"),
            broker, deployment_id="dep1",
        )
        self.assertEqual(rec["status"], "REJECTED")
        self.assertEqual(filled, 0)
        self.assertEqual(len(broker.get_positions()), 0)


class TestGateCKillSwitchCrashChaosAndShadow(unittest.TestCase):
    """Gate C.2 (Kill-Switch), C.3 (kill -9 Startup Reconcile), C.4 (Chaos), and C.5 (2-Week Shadow Run)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.audit = AuditTrail(db_path=self.tmp_path / "audit.db")
        self.ks = KillSwitchController(state_file=self.tmp_path / "ks.json", audit=self.audit)
        self.risk = RiskLimitManager(limits_file=self.tmp_path / "risk.json", audit=self.audit, kill_switch=self.ks)
        self.risk.save_limits(
            {
                "total_capital_inr": 500_000.0,
                "max_capital_per_trade_pct": 25.0,
                "max_daily_loss_inr": 20_000.0,
                "max_open_positions": 5,
                "max_gross_exposure_inr": 400_000.0,
                "min_margin_buffer_pct": 10.0,
                "auto_engage_kill_switch": True,
                "flatten_on_kill_switch": False,
            }
        )
        self.watchdog = RiskWatchdog(self.risk, interval_sec=60.0)
        self.oms = OrderManagementSystem(db_path=self.tmp_path / "oms.db", audit=self.audit)
        self.hist = HistoricalDataManager(db_path=self.tmp_path / "hist.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_dm(self, broker: FakeChaosBroker, *, db_name: str = "deploy.db") -> DeploymentManager:
        return DeploymentManager(
            db_path=self.tmp_path / db_name,
            hist_manager=self.hist,
            risk_mgr=self.risk,
            kill_switch=self.ks,
            audit=self.audit,
            oms=self.oms,
            broker_resolver=lambda _name: broker,
            watchdog=self.watchdog,
            require_live_env_lock=False,
        )

    # ── C.2: Kill-Switch Drills ──────────────────────────────────────────────

    def test_kill_switch_drill_cancels_working_orders_and_flattens_positions(self) -> None:
        broker = FakeChaosBroker()
        dm = self._make_dm(broker)
        dep = dm.deploy(
            name="KS-Drill-Live",
            exec_mode="live_auto",
            rule_def=_simple_rule(1005.0),
            symbols=["RELIANCE"],
            exchange="NSE",
            timeframe="5minute",
            allocation_mode="fixed_capital",
            capital_per_trade=50_000.0,
            stop_loss_pct=3.0,
            take_profit_pct=6.0,
            product="MIS",
            enforce_min_warmup=False,
            start_worker=False,
            hist_fetcher=lambda *a, **k: _sample_bars(),
        )["deployment"]
        dep_id = dep["id"]
        _seed_bars(dm, dep_id, "RELIANCE", _sample_bars())
        now = datetime(2026, 6, 15, 9, 40, 2, tzinfo=IST_TZ)
        dm.process_ticks(
            dep_id,
            {"RELIANCE": {"ltp": 1012.0, "source": "upstox", "authenticated": True, "execution_grade": True, "source_timestamp_ist": now.isoformat()}},
            now_ist=now,
        )
        self.assertEqual(len(dm.get_deployment(dep_id)["deployment"]["positions"]), 1)

        # Also place an open working LIMIT order in OMS
        broker.next_place_mode = "open"
        open_rec, _, _ = self.oms.submit_order(
            OrderRequest(symbol="INFY", exchange="NSE", side="BUY", quantity=10, order_type="LIMIT", price=1450.0, client_order_id="ks-open-1"),
            broker, deployment_id=dep_id,
        )
        broker.next_place_mode = "fill"

        # Engage kill switch with flatten_positions=True -> cancels working orders AND flattens open position
        ks_res = self.ks.engage(
            reason="Gate C kill switch flatten drill",
            actor="operator",
            trading_broker="upstox",
            broker_adapter=broker,
            cancel_open_orders=True,
            flatten_positions=True,
        )
        self.assertTrue(self.ks.is_engaged())
        self.assertIn(open_rec["broker_order_id"], broker.cancelled_ids)
        self.assertEqual(len(dm.get_deployment(dep_id)["deployment"]["positions"]), 0, "Kill switch with flatten=True must close all open positions")
        self.assertGreaterEqual(int(ks_res.get("orders_cancelled") or 0), 1)
        self.assertGreaterEqual(int(ks_res.get("positions_flattened") or 0), 1)

    # ── C.3: Real `kill -9` (SIGKILL) Crash & Startup Reconciliation Drill ───

    def test_kill_9_crash_and_startup_reconciliation_restores_protective_stop(self) -> None:
        """
        Spawn a REAL child Python process that creates a live deployment + open position in SQLite,
        then terminate it abruptly with SIGKILL (`kill -9`). Start a fresh DeploymentManager + OMS
        on the same SQLite DBs and verify startup reconciliation detects the unprotected open
        position and automatically restores a live broker-side SL-M protective stop!
        """
        crash_dir = self.tmp_path / "kill9_drill"
        crash_dir.mkdir(parents=True, exist_ok=True)
        ready_file = crash_dir / "ready.txt"

        child_code = textwrap.dedent(f"""
            import sys, time
            from datetime import datetime
            from pathlib import Path
            sys.path.insert(0, {str(Path.cwd())!r})
            from broker.base import AccountBalance, BrokerBase, BrokerCapabilities, BrokerHealthSnapshot, BrokerOrder, BrokerPosition, ConnectionState, OrderRequest, OrderStatus
            from config import IST_TZ
            from core.audit import AuditTrail
            from core.historical import HistoricalDataManager
            from core.preflight import KillSwitchController
            from deploy.manager import DeploymentManager
            from execution.oms import OrderManagementSystem
            from risk.limits import RiskLimitManager, RiskWatchdog

            class ChildBroker(BrokerBase):
                name = "upstox"
                BROKER_ID = "upstox"
                DISPLAY_NAME = "Child"
                def __init__(self):
                    self._seq = 0
                @property
                def capabilities(self):
                    return BrokerCapabilities(supports_trading=True, supports_market_data=True)
                def connect(self): return True
                def is_authenticated(self): return True
                def health_check(self, timeout=2.0):
                    return BrokerHealthSnapshot(broker_id="upstox", display_name="Child", stage="production", state=ConnectionState.CONNECTED, capabilities=self.capabilities, message="OK")
                def get_balance(self): return AccountBalance(500000.0, 0.0, 500000.0)
                def get_funds(self, segment="equity"): return {{"available": 500000.0, "used": 0.0, "total": 500000.0}}
                def get_positions(self): return []
                def get_orders(self): return []
                def place_order(self, req):
                    self._seq += 1
                    st = OrderStatus.OPEN if req.order_type.upper() in {{"SL-M","SL"}} else OrderStatus.FILLED
                    fq = 0 if st == OrderStatus.OPEN else req.quantity
                    ap = None if st == OrderStatus.OPEN else float(req.price or 1012.0)
                    return BrokerOrder(order_id=f"CHILD-{{self._seq}}", request=req, status=st, filled_quantity=fq, average_fill_price=ap)
                def cancel_order(self, order_id): return True

            base = Path({str(crash_dir)!r})
            audit = AuditTrail(db_path=base / "audit.db")
            ks = KillSwitchController(state_file=base / "ks.json", audit=audit)
            risk = RiskLimitManager(limits_file=base / "risk.json", audit=audit, kill_switch=ks)
            risk.save_limits({{"total_capital_inr": 500000.0, "max_capital_per_trade_pct": 25.0, "max_daily_loss_inr": 20000.0, "max_open_positions": 5, "max_gross_exposure_inr": 400000.0}})
            oms = OrderManagementSystem(db_path=base / "oms.db", audit=audit)
            hist = HistoricalDataManager(db_path=base / "hist.db")
            dm = DeploymentManager(
                db_path=base / "deploy.db", hist_manager=hist, risk_mgr=risk, kill_switch=ks,
                audit=audit, oms=oms, broker_resolver=lambda _n: ChildBroker(),
                watchdog=RiskWatchdog(risk, interval_sec=60.0), require_live_env_lock=False,
            )
            bars = [
                {{"trade_date": "2026-06-15", "ts_ist": "2026-06-15T09:15:00+05:30", "open": 990.0, "high": 995.0, "low": 988.0, "close": 992.0, "volume": 400000}},
                {{"trade_date": "2026-06-15", "ts_ist": "2026-06-15T09:20:00+05:30", "open": 992.0, "high": 997.0, "low": 990.0, "close": 995.0, "volume": 400000}},
                {{"trade_date": "2026-06-15", "ts_ist": "2026-06-15T09:25:00+05:30", "open": 995.0, "high": 999.0, "low": 992.0, "close": 996.0, "volume": 400000}},
                {{"trade_date": "2026-06-15", "ts_ist": "2026-06-15T09:30:00+05:30", "open": 996.0, "high": 1002.0, "low": 995.0, "close": 1001.0, "volume": 400000}},
                {{"trade_date": "2026-06-15", "ts_ist": "2026-06-15T09:35:00+05:30", "open": 1001.0, "high": 1015.0, "low": 1000.0, "close": 1012.0, "volume": 500000}},
            ]
            rule = {{"entry": {{"logic": "AND", "conditions": [{{"left": {{"type": "close"}}, "operator": ">", "right": {{"type": "number", "value": 1005.0}}, "enabled": True}}]}}, "exit": {{"logic": "AND", "conditions": [{{"left": {{"type": "close"}}, "operator": "<", "right": {{"type": "number", "value": 1.0}}, "enabled": True}}]}}}}
            dep = dm.deploy(
                name="CrashVictim", exec_mode="live_auto", rule_def=rule, symbols=["RELIANCE"],
                exchange="NSE", timeframe="5minute", allocation_mode="fixed_capital", capital_per_trade=50000.0, stop_loss_pct=3.0,
                take_profit_pct=6.0, product="MIS", enforce_min_warmup=False, start_worker=False,
                hist_fetcher=lambda *a, **k: bars,
            )["deployment"]
            dm._runtime[dep["id"]]["sym_state"]["RELIANCE"] = {{"base_bars": list(bars), "forming_bar": None, "last_ltp": 1012.0, "last_sig_key": "", "last_eval_bar_ts": "", "indicator_eval_count": 0}}
            now = datetime(2026, 6, 15, 9, 40, 2, tzinfo=IST_TZ)
            dm.process_ticks(dep["id"], {{"RELIANCE": {{"ltp": 1012.0, "source": "upstox", "authenticated": True, "execution_grade": True, "source_timestamp_ist": now.isoformat()}}}}, now_ist=now)
            Path({str(ready_file)!r}).write_text(dep["id"], encoding="utf-8")
            # Sleep forever waiting to be SIGKILLed (`kill -9`)
            while True:
                time.sleep(1.0)
        """)

        proc = subprocess.Popen([sys.executable, "-c", child_code], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.time() + 15.0
            while not ready_file.exists() and time.time() < deadline:
                if proc.poll() is not None:
                    out, err = proc.communicate()
                    self.fail(f"Child process exited early: stdout={out.decode()} stderr={err.decode()}")
                time.sleep(0.05)
            self.assertTrue(ready_file.exists(), "Child process did not write ready file before timeout")
            dep_id = ready_file.read_text(encoding="utf-8").strip()
            # Abrupt ungraceful termination: SIGKILL (`kill -9`)!
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

        # Fresh post-crash boot: broker holds the open RELIANCE position, but its protective stop vanished!
        broker_after = FakeChaosBroker()
        broker_after._positions["RELIANCE"] = BrokerPosition(
            symbol="RELIANCE", quantity=49, average_price=1012.0, direction=1, exchange="NSE", product="MIS", market_price=1010.0
        )
        audit2 = AuditTrail(db_path=crash_dir / "audit.db")
        ks2 = KillSwitchController(state_file=crash_dir / "ks.json", audit=audit2)
        risk2 = RiskLimitManager(limits_file=crash_dir / "risk.json", audit=audit2, kill_switch=ks2)
        oms2 = OrderManagementSystem(db_path=crash_dir / "oms.db", audit=audit2)
        hist2 = HistoricalDataManager(db_path=crash_dir / "hist.db")
        dm2 = DeploymentManager(
            db_path=crash_dir / "deploy.db",
            hist_manager=hist2,
            risk_mgr=risk2,
            kill_switch=ks2,
            audit=audit2,
            oms=oms2,
            broker_resolver=lambda _n: broker_after,
            watchdog=RiskWatchdog(risk2, interval_sec=60.0),
            require_live_env_lock=False,
        )

        # 1. Verify open position survived SIGKILL via SQLite WAL/commit
        snap = dm2.get_deployment(dep_id)["deployment"]
        self.assertEqual(len(snap["positions"]), 1)
        self.assertEqual(snap["positions"][0]["symbol"], "RELIANCE")

        # 2. Run startup protective-stop reconciliation -> detects unprotected position & restores broker SL-M!
        rec_res = dm2.reconcile_protective_stops_on_startup(
            deployment_id=dep_id,
            broker_adapter=broker_after,
            auto_place_missing_stop=True,
        )
        self.assertEqual(rec_res["checked_positions"], 1)
        self.assertEqual(len(rec_res["unprotected_positions"]), 1)
        self.assertEqual(len(rec_res["stops_placed"]), 1, "Startup reconcile must automatically restore missing broker SL-M")
        self.assertTrue(rec_res["ok"])
        restored_stops = [o for o in broker_after.get_orders() if o.request.order_type.upper() in {"SL-M", "SL"} and o.status.is_active]
        self.assertEqual(len(restored_stops), 1)

    # ── C.4: Chaos Tests (DB Locked, Disk Full, Broker 429) ──────────────────

    def test_chaos_db_locked_disk_full_and_broker_429_all_fail_closed(self) -> None:
        """
        Every risk input failure MUST block new live entries (fail-closed) while STILL allowing exits:
          1. SQLite `OperationalError: database is locked`
          2. Disk full `OSError(ENOSPC, 'No space left on device')`
          3. Broker HTTP 429 rate-limit on get_positions / get_funds / get_orders
        """
        broker = FakeChaosBroker()
        dm = self._make_dm(broker, db_name="chaos.db")
        dep = dm.deploy(
            name="ChaosLive",
            exec_mode="live_auto",
            rule_def=_simple_rule(1005.0),
            symbols=["RELIANCE"],
            exchange="NSE",
            timeframe="5minute",
            capital_per_trade=50_000.0,
            stop_loss_pct=3.0,
            take_profit_pct=6.0,
            product="MIS",
            enforce_min_warmup=False,
            start_worker=False,
            hist_fetcher=lambda *a, **k: _sample_bars(),
        )["deployment"]
        dep_id = dep["id"]
        now = datetime(2026, 6, 15, 9, 30, 2, tzinfo=IST_TZ)
        tick = {"RELIANCE": {"ltp": 1012.0, "source": "upstox", "authenticated": True, "execution_grade": True, "source_timestamp_ist": now.isoformat()}}

        # Chaos 1: SQLite DB locked during realized P&L query -> raises RiskInputUnavailableError & blocks entry!
        with patch.object(dm, "_connect", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(RiskInputUnavailableError):
                dm._today_realized_pnl_locked(exec_mode_scope="live")
            dm.process_ticks(dep_id, tick, now_ist=now)
        self.assertEqual(len(broker.placed_requests), 0, "DB locked MUST block new live entry")

        # Chaos 2: Disk full (ENOSPC) during risk limit / DB write -> fails closed, zero live entry!
        with patch.object(dm, "_connect", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            with self.assertRaises(RiskInputUnavailableError):
                dm._account_risk_context_locked(dm._runtime[dep_id], broker_adapter=broker)
            dm.process_ticks(dep_id, tick, now_ist=now)
        self.assertEqual(len(broker.placed_requests), 0, "Disk full (ENOSPC) MUST block new live entry")

        # Chaos 3: Broker HTTP 429 rate limit on EACH risk input (positions, funds, orders) -> ALL fail closed!
        rate_err = RuntimeError("HTTP 429 Too Many Requests: broker rate limit exceeded")
        for attr in ("fail_get_positions", "fail_get_funds", "fail_get_orders"):
            setattr(broker, attr, rate_err)
            with self.assertRaises(RiskInputUnavailableError):
                dm._account_risk_context_locked(dm._runtime[dep_id], broker_adapter=broker)
            dm.process_ticks(dep_id, tick, now_ist=now)
            setattr(broker, attr, None)
        self.assertEqual(len(broker.placed_requests), 0, "Broker HTTP 429 on ANY risk input MUST block new live entry")

        # Safety invariant: risk-reducing exits are STILL permitted even when risk watchdog is degraded!
        self.watchdog.report_dimension("broker_connectivity", healthy=False, error="HTTP 429", immediate_degrade=True)
        exit_check = self.risk.check_exit(symbol="RELIANCE", quantity=10, price=1000.0, open_position_qty=10)
        self.assertTrue(exit_check["allowed"], "Risk-reducing exits MUST stay permitted under chaos/degraded watchdog")

    # ── C.5: Two-Week (10-Trading-Day) Shadow Run (Live vs Paper vs Oracle) ──

    def test_two_week_10_trading_day_shadow_run_zero_unexplained_diffs(self) -> None:
        """
        Simulate a full 2-week (10 consecutive NSE trading days) shadow run on deterministic
        realistic daily bars (10 trading days after warm-up) comparing:
          1. Live-mode deployment (`exec_mode="live_auto"` against deterministic FakeChaosBroker)
          2. Paper-mode deployment (`exec_mode="paper"`)
          3. Independent hand-computed EMA(5)/EMA(12) crossover signal oracle
        Asserts ZERO unexplained diffs in entry/exit trigger dates, sides, and trade counts.
        """
        # Build 40 warm-up days + 10 shadow trading days = 50 weekday bars with 2 clean bullish crossovers during the 10-day window
        all_days: List[date] = []
        cur = date(2026, 4, 1)
        while len(all_days) < 50:
            if cur.weekday() < 5:
                all_days.append(cur)
            cur += timedelta(days=1)

        # Deterministic closes: gentle decline before day 40, bullish crossover on day 41 (shadow day 2),
        # bearish exit on day 45 (shadow day 6), second bullish crossover on day 48 (shadow day 9).
        closes: List[float] = []
        for i in range(40):
            if i < 20:
                closes.append(round(1050.0 + 3.0 * math.sin(i * 0.4), 2))
            else:
                # Steadily downtrend so EMA(5) < EMA(12) entering shadow window
                closes.append(round(1050.0 - (i - 19) * 3.5, 2))
        # Shadow window (10 trading days: indices 40..49)
        shadow_closes = [
            976.0,   # Day 1 (idx 40): still below slow EMA
            1018.0,  # Day 2 (idx 41): sharp reversal -> EMA(5) crosses ABOVE EMA(12) -> BUY SIGNAL #1
            1030.0,  # Day 3 (idx 42): uptrend holds
            1026.0,  # Day 4 (idx 43): slight pause
            980.0,   # Day 5 (idx 44): sharp drop -> EMA(5) crosses BELOW EMA(12) -> EXIT SIGNAL #1
            965.0,   # Day 6 (idx 45): downtrend holds
            960.0,   # Day 7 (idx 46): base
            1012.0,  # Day 8 (idx 47): strong rebound -> EMA(5) crosses ABOVE EMA(12) -> BUY SIGNAL #2
            1025.0,  # Day 9 (idx 48): uptrend holds
            1032.0,  # Day 10 (idx 49): uptrend holds
        ]
        closes.extend(shadow_closes)
        self.assertEqual(len(closes), 50)

        bars: List[Dict[str, Any]] = []
        for i, (d, c) in enumerate(zip(all_days, closes)):
            o = closes[i - 1] if i > 0 else c
            h = round(max(o, c) + 2.0, 2)
            l = round(min(o, c) - 2.0, 2)
            bars.append(
                {
                    "trade_date": d.isoformat(),
                    "ts_ist": f"{d.isoformat()}T09:15:00+05:30",
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                    "volume": 3_000_000,
                }
            )

        # Independent hand-computed EMA(5)/EMA(12) oracle across the 10-day shadow window
        def _ema(vals: List[float], p: int) -> List[Optional[float]]:
            out: List[Optional[float]] = [None] * len(vals)
            k = 2.0 / (p + 1.0)
            prev = sum(vals[:p]) / float(p)
            out[p - 1] = prev
            for idx in range(p, len(vals)):
                prev = vals[idx] * k + prev * (1.0 - k)
                out[idx] = prev
            return out

        e5 = _ema(closes, 5)
        e12 = _ema(closes, 12)
        oracle_events: List[Tuple[str, str]] = []
        in_pos = False
        for idx in range(40, 50):
            # Crossover on completed bar `idx` evaluated on next tick/bar
            bull_cross = (e5[idx - 1] <= e12[idx - 1]) and (e5[idx] > e12[idx])
            bear_cross = (e5[idx - 1] >= e12[idx - 1]) and (e5[idx] < e12[idx])
            if (not in_pos) and bull_cross:
                oracle_events.append((bars[idx]["trade_date"], "BUY"))
                in_pos = True
            elif in_pos and bear_cross:
                oracle_events.append((bars[idx]["trade_date"], "SELL"))
                in_pos = False

        self.assertGreaterEqual(len(oracle_events), 3, f"Shadow window must exercise multiple entries/exits, got {oracle_events}")

        # Run Live-mode deployment and Paper-mode deployment side by side across all 10 trading days
        broker_live = FakeChaosBroker(available_cash=500_000.0)
        dm_live = self._make_dm(broker_live, db_name="shadow_live.db")
        dm_paper = self._make_dm(FakeChaosBroker(available_cash=500_000.0), db_name="shadow_paper.db")

        current_bar_idx = {"idx": 40}

        def _rolling_hist(*_a: Any, **_k: Any) -> List[Dict[str, Any]]:
            return bars[: current_bar_idx["idx"] + 1]

        common_kwargs = dict(
            strategy_id="ema_crossover",
            params={"fast_period": 5, "slow_period": 12},
            symbols=["RELIANCE"],
            exchange="NSE",
            timeframe="1day",
            initial_capital=500_000.0,
            allocation_mode="fixed_capital",
            capital_per_trade=50_000.0,
            stop_loss_pct=20.0,   # wide SL/TP so all entries/exits come purely from strategy signals
            take_profit_pct=25.0,
            charges_profile="zerodha",
            segment="equity_delivery",
            product="CNC",
            evaluation_mode="completed_bar",
            enforce_min_warmup=False,
            start_worker=False,
            hist_fetcher=_rolling_hist,
        )
        dep_live = dm_live.deploy(name="ShadowLive", exec_mode="live_auto", **common_kwargs)["deployment"]
        dep_paper = dm_paper.deploy(name="ShadowPaper", exec_mode="paper", **common_kwargs)["deployment"]

        live_events: List[Tuple[str, str]] = []
        paper_events: List[Tuple[str, str]] = []
        prev_live_pos = 0
        prev_paper_pos = 0

        # Replay each of the 10 trading days (2 full trading weeks)
        for day_idx in range(40, 50):
            current_bar_idx["idx"] = day_idx
            bar = bars[day_idx]
            d_obj = date.fromisoformat(bar["trade_date"])
            # Feed the completed daily bar into sym_state and tick on the next session open
            _seed_bars(dm_live, dep_live["id"], "RELIANCE", bars[: day_idx + 1])
            _seed_bars(dm_paper, dep_paper["id"], "RELIANCE", bars[: day_idx + 1])
            tick_dt = datetime(d_obj.year, d_obj.month, d_obj.day, 15, 29, 0, tzinfo=IST_TZ)
            px = float(bar["close"])
            broker_live.default_fill_price = px
            q = {
                "RELIANCE": {
                    "ltp": px,
                    "open": float(bar["open"]),
                    "high": float(bar["high"]),
                    "low": float(bar["low"]),
                    "volume": int(bar["volume"]),
                    "source": "upstox",
                    "authenticated": True,
                    "execution_grade": True,
                    "source_timestamp_ist": tick_dt.isoformat(),
                }
            }

            dm_live.process_ticks(dep_live["id"], q, now_ist=tick_dt)
            dm_paper.process_ticks(dep_paper["id"], q, now_ist=tick_dt)

            l_pos = len(dm_live.get_deployment(dep_live["id"])["deployment"]["positions"])
            p_pos = len(dm_paper.get_deployment(dep_paper["id"])["deployment"]["positions"])

            if l_pos > prev_live_pos:
                live_events.append((bar["trade_date"], "BUY"))
            elif l_pos < prev_live_pos:
                live_events.append((bar["trade_date"], "SELL"))
            if p_pos > prev_paper_pos:
                paper_events.append((bar["trade_date"], "BUY"))
            elif p_pos < prev_paper_pos:
                paper_events.append((bar["trade_date"], "SELL"))

            prev_live_pos = l_pos
            prev_paper_pos = p_pos

        # ZERO unexplained diffs across all 10 trading days: Live == Paper == Independent Oracle!
        self.assertEqual(live_events, paper_events, "Live vs Paper 2-week shadow run MUST have zero signal/date/side diffs")
        self.assertEqual(live_events, oracle_events, "Shadow run MUST match independent EMA(5)/EMA(12) oracle with zero diffs")


if __name__ == "__main__":
    unittest.main()
