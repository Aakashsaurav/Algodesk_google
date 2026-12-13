"""
tests/test_oms_kill_switch_n06.py
=================================
Comprehensive regression suite for N-06 HIGH — OMS / Kill-Switch / Brokers:
  1. OMS cancel_order and cancel_all scoped by deployment, tenant, and global (+ untracked broker orders).
  2. Cancel races fill:
     - CANCEL_PENDING order receiving a fill updates position and logs CANCEL_RACE_FILL.
     - Prematurely-terminal CANCELLED order receiving a late fill is NOT ignored (updates filled_qty,
       invokes on_fill, emits LATE_FILL_AFTER_TERMINAL / OMS_LATE_FILL_DETECTED).
     - Stale snapshot with lower filled_qty on an already FILLED order remains ignored.
  3. Upstox multi-slice orders ("slice": True returning multiple order_ids):
     - All child slice IDs recorded on BrokerOrder and persisted in OMS metadata.
     - reconcile_orders groups broker orders by tag (list, not last-wins) and sums fills + weighted avg price.
     - cancel_order cancels every child slice ID.
  4. Unbounded reconcile_orders: >250 active orders (275) are all reconciled without limit=250 truncation.
  5. Kill-switch handler:
     - Cancels working OMS & untracked broker orders immediately.
     - Configurably flattens open positions (flatten_positions=True) or preserves SL/TP protection
       in PAUSED_PROTECTING (flatten_positions=False).
  6. Safe operator pause:
     - Default protect_only keeps stop_event unset and SL/TP evaluation active while blocking new entries,
       then auto-transitions to PAUSED once flat.
     - pause_mode="flatten" closes positions and stops.
     - pause_mode="broker_stops" transfers protection to broker-side SL-M stops, and refuses to drop
       tick protection if stop placement fails.
  7. UpstoxBroker & ZerodhaBroker modify_order / cancel_order log errors instead of silently swallowing them.
"""

from __future__ import annotations

import json
import logging
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

from broker.base import AccountBalance, BrokerBase, BrokerOrder, OrderRequest, OrderStatus
from broker.upstox.broker import UpstoxBroker
from broker.zerodha.broker import ZerodhaBroker
from core.audit import AuditTrail
from core.preflight import KillSwitchController
from deploy.manager import DeploymentManager
from execution.oms import OrderManagementSystem


class _StubBroker(BrokerBase):
    """Controllable in-memory broker stub supporting slices, races, cancels, and stop orders."""

    name = "stub"
    BROKER_ID = "stub"
    DISPLAY_NAME = "Stub Broker"

    def __init__(self, broker_id: str = "stub") -> None:
        self.name = broker_id
        self.BROKER_ID = broker_id
        self._orders: Dict[str, BrokerOrder] = {}
        self._trades: List[Dict[str, Any]] = []
        self.cancelled_ids: List[str] = []
        self.placed_requests: List[OrderRequest] = []
        self.next_order_ids: Optional[List[str]] = None
        self.fail_stop_orders: bool = False
        self.cancel_marks_cancelled: bool = False  # False simulates async exchange ack / race
        self._counter = 0

    def connect(self) -> bool:
        return True

    def is_authenticated(self) -> bool:
        return True

    def get_balance(self) -> AccountBalance:
        return AccountBalance(available_cash=1_000_000.0, used_margin=0.0, total_equity=1_000_000.0)

    def get_positions(self) -> List[Any]:
        return []

    def place_order(self, req: OrderRequest) -> BrokerOrder:
        self.placed_requests.append(req)
        if self.fail_stop_orders and req.order_type.upper() in {"SL-M", "SL", "STOP", "STOP_LIMIT"}:
            raise RuntimeError("Broker rejected SL-M order: exchange session closed")

        self._counter += 1
        if self.next_order_ids:
            ids = list(self.next_order_ids)
            self.next_order_ids = None
        else:
            ids = [f"BRK-{self._counter}"]

        if req.order_type.upper() == "MARKET" or (
            req.order_type.upper() == "LIMIT" and req.market_protection is not None
        ):
            status = OrderStatus.FILLED
            filled = req.quantity
            avg: Optional[float] = float(req.price or 100.0)
        else:
            status = OrderStatus.OPEN
            filled = 0
            avg = None

        primary = BrokerOrder(
            order_id=ids[0],
            request=req,
            status=status,
            filled_quantity=filled,
            average_fill_price=avg,
            order_ids=list(ids),
            raw={"order_ids": list(ids)},
        )

        per_slice = max(1, req.quantity // len(ids))
        rem = req.quantity
        for idx, oid in enumerate(ids):
            sqty = rem if idx == len(ids) - 1 else per_slice
            rem -= sqty
            slice_req = OrderRequest(
                symbol=req.symbol,
                exchange=req.exchange,
                side=req.side,
                quantity=sqty,
                order_type=req.order_type,
                price=req.price,
                trigger_price=req.trigger_price,
                product=req.product,
                tag=req.tag,
                client_order_id=req.client_order_id,
            )
            self._orders[oid] = BrokerOrder(
                order_id=oid,
                request=slice_req,
                status=status,
                filled_quantity=filled if len(ids) == 1 else 0,
                average_fill_price=avg if len(ids) == 1 else None,
                order_ids=[oid],
            )
        return primary

    def cancel_order(self, order_id: str) -> bool:
        self.cancelled_ids.append(order_id)
        if self.cancel_marks_cancelled and order_id in self._orders:
            cur = self._orders[order_id]
            if cur.status != OrderStatus.FILLED:
                cur.status = OrderStatus.CANCELLED
        return True

    def get_orders(self) -> List[BrokerOrder]:
        return list(self._orders.values())

    def get_order_status(self, order_id: str) -> Optional[BrokerOrder]:
        return self._orders.get(order_id)

    def get_trades(self) -> List[Dict[str, Any]]:
        return list(self._trades)


class TestOmsCancelAndLateFillRaces(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.audit = AuditTrail(db_path=self.tmp_path / "audit.db")
        self.oms = OrderManagementSystem(db_path=self.tmp_path / "oms.db", audit=self.audit)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_oms_cancel_all_scoped_by_deployment_and_tenant(self) -> None:
        broker = _StubBroker("upstox")
        broker.cancel_marks_cancelled = True

        r1, _, _ = self.oms.submit_order(
            OrderRequest(symbol="SBIN", exchange="NSE", side="BUY", quantity=10, order_type="LIMIT", price=800.0, tag="t1d1"),
            broker,
            deployment_id="dep_1",
            tenant_id="tenant_a",
        )
        r2, _, _ = self.oms.submit_order(
            OrderRequest(symbol="INFY", exchange="NSE", side="BUY", quantity=10, order_type="LIMIT", price=1500.0, tag="t1d2"),
            broker,
            deployment_id="dep_2",
            tenant_id="tenant_a",
        )
        r3, _, _ = self.oms.submit_order(
            OrderRequest(symbol="TCS", exchange="NSE", side="BUY", quantity=5, order_type="LIMIT", price=3900.0, tag="t2d3"),
            broker,
            deployment_id="dep_3",
            tenant_id="tenant_b",
        )
        # Untracked working order sitting on broker
        broker._orders["UNTRACKED-99"] = BrokerOrder(
            order_id="UNTRACKED-99",
            request=OrderRequest(
                symbol="RELIANCE",
                exchange="NSE",
                side="BUY",
                quantity=10,
                order_type="LIMIT",
                price=2500.0,
                tag="manual",
            ),
            status=OrderStatus.OPEN,
        )

        # 1) Cancel scoped to dep_1 only
        res_dep = self.oms.cancel_all(
            broker,
            deployment_id="dep_1",
            include_untracked_broker_orders=False,
        )
        self.assertEqual(res_dep["attempted"], 1)
        self.assertEqual(res_dep["cancel_requested"], 1)
        self.assertIn(r1["broker_order_id"], broker.cancelled_ids)
        self.assertEqual(self.oms.get_order_by_client_id(r1["client_order_id"])["status"], OrderStatus.CANCEL_PENDING.value)
        self.assertEqual(self.oms.get_order_by_client_id(r2["client_order_id"])["status"], OrderStatus.OPEN.value)
        self.assertEqual(self.oms.get_order_by_client_id(r3["client_order_id"])["status"], OrderStatus.OPEN.value)

        # 2) Cancel scoped to tenant_a -> cancels dep_2, leaves tenant_b intact
        res_tenant = self.oms.cancel_all(
            broker,
            tenant_id="tenant_a",
            include_untracked_broker_orders=False,
        )
        self.assertGreaterEqual(res_tenant["attempted"], 1)
        self.assertIn(r2["broker_order_id"], broker.cancelled_ids)
        self.assertEqual(self.oms.get_order_by_client_id(r3["client_order_id"])["status"], OrderStatus.OPEN.value)

        # 3) Global cancel_all includes untracked broker order too
        res_global = self.oms.cancel_all(
            broker,
            include_untracked_broker_orders=True,
        )
        self.assertIn(r3["broker_order_id"], broker.cancelled_ids)
        self.assertIn("UNTRACKED-99", broker.cancelled_ids)
        self.assertIn("UNTRACKED-99", res_global["untracked_cancelled"])

    def test_cancel_races_fill_from_cancel_pending_and_premature_terminal(self) -> None:
        broker = _StubBroker("upstox")
        fills: List[Dict[str, Any]] = []

        def on_fill(rec: Dict[str, Any], delta_qty: int, fill_px: float) -> None:
            fills.append(
                {
                    "cid": rec["client_order_id"],
                    "delta_qty": delta_qty,
                    "fill_px": fill_px,
                    "status": rec["status"],
                }
            )

        # Scenario A: cancel_order -> CANCEL_PENDING -> broker reports FILLED (cancel raced with fill)
        rec_a, _, _ = self.oms.submit_order(
            OrderRequest(symbol="SBIN", exchange="NSE", side="BUY", quantity=50, order_type="LIMIT", price=810.0, tag="race-a"),
            broker,
            deployment_id="dep_race",
            tenant_id="t1",
        )
        cancel_res = self.oms.cancel_order(rec_a["client_order_id"], broker, reason="operator_cancel")
        self.assertTrue(cancel_res["ok"], cancel_res)
        self.assertEqual(cancel_res["status"], OrderStatus.CANCEL_PENDING.value)

        # Broker fills the order before exchange processes cancel
        brk_a = broker._orders[rec_a["broker_order_id"]]
        brk_a.status = OrderStatus.FILLED
        brk_a.filled_quantity = 50
        brk_a.average_fill_price = 809.5

        recon_a = self.oms.reconcile_orders(broker, on_fill=on_fill)
        self.assertEqual(len(recon_a["fills_applied"]), 1)
        updated_a = self.oms.get_order_by_client_id(rec_a["client_order_id"])
        self.assertEqual(updated_a["status"], OrderStatus.FILLED.value)
        self.assertEqual(updated_a["filled_quantity"], 50)
        self.assertAlmostEqual(updated_a["average_fill_price"], 809.5, places=4)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]["delta_qty"], 50)
        events_a = self.oms.list_order_events(rec_a["client_order_id"])
        self.assertTrue(any(e["event_type"] == "CANCEL_RACE_FILL" for e in events_a))

        # Scenario B: order prematurely marked terminal CANCELLED, then broker snapshot arrives with a late fill!
        rec_b, _, _ = self.oms.submit_order(
            OrderRequest(symbol="INFY", exchange="NSE", side="BUY", quantity=40, order_type="LIMIT", price=1520.0, tag="race-b"),
            broker,
            deployment_id="dep_race",
            tenant_id="t1",
        )
        self.oms.resolve_manual_order(
            rec_b["client_order_id"],
            OrderStatus.CANCELLED.value,
            filled_quantity=0,
            note="premature cancel before exchange confirm",
        )
        self.assertEqual(self.oms.get_order_by_client_id(rec_b["client_order_id"])["status"], OrderStatus.CANCELLED.value)

        # Broker reports that 40 shares actually filled before the cancel arrived
        brk_b = broker._orders[rec_b["broker_order_id"]]
        brk_b.status = OrderStatus.FILLED
        brk_b.filled_quantity = 40
        brk_b.average_fill_price = 1519.25

        recon_b = self.oms.reconcile_orders(broker, on_fill=on_fill)
        self.assertEqual(len(recon_b["fills_applied"]), 1)
        updated_b = self.oms.get_order_by_client_id(rec_b["client_order_id"])
        self.assertEqual(updated_b["status"], OrderStatus.FILLED.value)
        self.assertEqual(updated_b["filled_quantity"], 40)
        self.assertAlmostEqual(updated_b["average_fill_price"], 1519.25, places=4)
        self.assertEqual(len(fills), 2)
        self.assertEqual(fills[1]["cid"], rec_b["client_order_id"])
        self.assertEqual(fills[1]["delta_qty"], 40)
        events_b = self.oms.list_order_events(rec_b["client_order_id"])
        self.assertTrue(any(e["event_type"] == "LATE_FILL_AFTER_TERMINAL" for e in events_b))
        audit_events = self.audit.list_events(limit=50)
        self.assertTrue(any(e["event_type"] == "OMS_LATE_FILL_DETECTED" for e in audit_events))

        # Scenario C: stale snapshot with lower filled_qty on terminal FILLED order is STILL ignored
        brk_b.status = OrderStatus.OPEN
        brk_b.filled_quantity = 10
        brk_b.average_fill_price = 1500.0
        self.oms.reconcile_orders(broker, on_fill=on_fill)
        still_b = self.oms.get_order_by_client_id(rec_b["client_order_id"])
        self.assertEqual(still_b["status"], OrderStatus.FILLED.value)
        self.assertEqual(still_b["filled_quantity"], 40)
        self.assertEqual(len(fills), 2)

    def test_upstox_sliced_order_tracks_all_slices_sums_fills_and_cancels_all(self) -> None:
        broker = _StubBroker("upstox")
        broker.next_order_ids = ["SLICE-1", "SLICE-2", "SLICE-3"]
        fills: List[Dict[str, Any]] = []

        rec, _, _ = self.oms.submit_order(
            OrderRequest(
                symbol="NIFTY26DECFUT",
                exchange="NFO",
                side="BUY",
                quantity=2500,
                order_type="LIMIT",
                price=24500.0,
                tag="ad:slice:001",
            ),
            broker,
            deployment_id="dep_slice",
            tenant_id="t1",
        )
        self.assertEqual(rec["broker_order_id"], "SLICE-1")
        meta = json.loads(rec.get("metadata_json") or "{}")
        self.assertEqual(meta.get("slice_order_ids"), ["SLICE-1", "SLICE-2", "SLICE-3"])
        self.assertIsNotNone(self.oms.get_order_by_broker_id("SLICE-3"))

        # Simulate staggered fills across all 3 slices sharing the exact same tag
        broker._orders["SLICE-1"].request.quantity = 1000
        broker._orders["SLICE-1"].filled_quantity = 1000
        broker._orders["SLICE-1"].average_fill_price = 24500.0
        broker._orders["SLICE-1"].status = OrderStatus.FILLED

        broker._orders["SLICE-2"].request.quantity = 1000
        broker._orders["SLICE-2"].filled_quantity = 1000
        broker._orders["SLICE-2"].average_fill_price = 24502.0
        broker._orders["SLICE-2"].status = OrderStatus.FILLED

        broker._orders["SLICE-3"].request.quantity = 500
        broker._orders["SLICE-3"].filled_quantity = 200
        broker._orders["SLICE-3"].average_fill_price = 24505.0
        broker._orders["SLICE-3"].status = OrderStatus.PARTIALLY_FILLED

        self.oms.reconcile_orders(
            broker,
            on_fill=lambda r, dq, px: fills.append({"dq": dq, "px": px, "status": r["status"]}),
        )
        updated = self.oms.get_order_by_client_id(rec["client_order_id"])
        self.assertEqual(updated["filled_quantity"], 2200)
        self.assertEqual(updated["status"], OrderStatus.PARTIALLY_FILLED.value)
        expected_avg = (1000 * 24500.0 + 1000 * 24502.0 + 200 * 24505.0) / 2200
        self.assertAlmostEqual(updated["average_fill_price"], expected_avg, places=2)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]["dq"], 2200)

        # Cancel remaining working order -> must cancel ALL slice IDs
        self.oms.cancel_order(rec["client_order_id"], broker, reason="cancel_slices")
        for sid in ("SLICE-1", "SLICE-2", "SLICE-3"):
            self.assertIn(sid, broker.cancelled_ids)

    def test_upstox_broker_place_order_extracts_all_slice_ids(self) -> None:
        upstox = UpstoxBroker.__new__(UpstoxBroker)
        upstox._connected = True
        upstox.access_token = "tok"
        upstox._orders = []
        upstox._sdk = None
        upstox._order_api = None
        upstox._api_client = None

        with patch.object(
            upstox,
            "_rest_request_json",
            return_value={"status": "success", "data": {"order_ids": ["U1", "U2", "U3"]}},
        ):
            order = upstox.place_order(
                OrderRequest(
                    symbol="SBIN",
                    exchange="NSE",
                    instrument_key="NSE_EQ|INE062A01020",
                    side="BUY",
                    quantity=5000,
                    order_type="LIMIT",
                    price=800.0,
                    tag="slice-test",
                )
            )
        self.assertEqual(order.order_id, "U1")
        self.assertEqual(order.all_order_ids, ["U1", "U2", "U3"])
        self.assertTrue(order.raw.get("is_sliced"))

    def test_reconcile_orders_handles_more_than_250_active_orders(self) -> None:
        broker = _StubBroker("upstox")
        total = 275
        cids: List[str] = []
        for idx in range(total):
            rec, _, _ = self.oms.submit_order(
                OrderRequest(
                    symbol=f"SYM{idx}",
                    exchange="NSE",
                    side="BUY",
                    quantity=1,
                    order_type="LIMIT",
                    price=100.0,
                    tag=f"bulk-{idx}",
                ),
                broker,
                deployment_id="dep_bulk",
            )
            cids.append(rec["client_order_id"])
            brk = broker._orders[rec["broker_order_id"]]
            brk.status = OrderStatus.FILLED
            brk.filled_quantity = 1
            brk.average_fill_price = 100.0

        summary = self.oms.reconcile_orders(broker)
        self.assertEqual(summary["checked"], total)
        self.assertEqual(len(summary["fills_applied"]), total)
        # Verify oldest order (index 0, which limit=250 would have silently truncated) is reconciled
        self.assertEqual(self.oms.get_order_by_client_id(cids[0])["status"], OrderStatus.FILLED.value)
        self.assertEqual(self.oms.get_order_by_client_id(cids[-1])["status"], OrderStatus.FILLED.value)


class TestKillSwitchAndSafePause(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.audit = AuditTrail(db_path=self.tmp_path / "audit.db")
        self.ks = KillSwitchController(state_file=self.tmp_path / "kill_switch.json", audit=self.audit)
        self.oms = OrderManagementSystem(db_path=self.tmp_path / "oms.db", audit=self.audit)
        self.broker = _StubBroker("upstox")
        self.broker.cancel_marks_cancelled = True

        self.mgr = DeploymentManager(
            db_path=self.tmp_path / "deployments.db",
            audit=self.audit,
            kill_switch=self.ks,
            oms=self.oms,
            broker_resolver=lambda _broker_id: self.broker,
            require_live_env_lock=False,
        )
        # Do not touch network/shared WS during unit tests
        self.mgr._refresh_deploy_ws_scope = lambda: None  # type: ignore[method-assign]

    def tearDown(self) -> None:
        self.ks.clear_engage_handlers()
        self._tmp.cleanup()

    def _seed_running_deployment_with_position(
        self,
        dep_id: str = "dep_test",
        *,
        exec_mode: str = "paper",
        entry_price: float = 100.0,
        qty: int = 10,
        sl_pct: float = 2.0,
        tp_pct: float = 5.0,
    ) -> Dict[str, Any]:
        stop_ev = threading.Event()
        spec = {
            "strategy_id": "ema_crossover",
            "strategy_name": "EMA Crossover",
            "strategy_mode": "python",
            "symbols": ["SBIN"],
            "exchange": "NSE",
            "timeframe": "5minute",
            "side": "BUY",
            "short_intraday_only": False,
            "allocation_mode": "equal_weight",
            "capital_per_trade": None,
            "max_open_positions": 2,
            "initial_capital": 100000.0,
            "stop_loss_pct": sl_pct,
            "take_profit_pct": tp_pct,
            "trailing_sl_pct": 0.0,
            "trail_trigger_pct": 0.0,
            "trail_step_pct": 0.0,
            "intraday_square_off_time": None,
            "charges_profile": "zerodha",
            "segment": "equity_intraday",
            "product": "MIS",
            "params": {},
        }
        rt: Dict[str, Any] = {
            "id": dep_id,
            "tenant_id": "tenant_alpha",
            "name": f"Test {dep_id}",
            "exec_mode": exec_mode,
            "evaluation_mode": "completed_bar",
            "product": "MIS",
            "status": "RUNNING",
            "strategy_id": "ema_crossover",
            "strategy_name": "EMA Crossover",
            "strategy_mode": "python",
            "timeframe": "5minute",
            "spec": spec,
            "exchange": "NSE",
            "charges_cfg": self.mgr._charges_cfg_for(spec),
            "initial_capital": 100000.0,
            "cash": 100000.0 - entry_price * qty,
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "total_charges": 0.0,
            "positions": {
                "SBIN": {
                    "symbol": "SBIN",
                    "qty": qty,
                    "side": "LONG",
                    "entry_price": entry_price,
                    "last_price": entry_price,
                    "highest_price": entry_price,
                    "lowest_price": entry_price,
                    "entry_charges": 0.0,
                    "entry_at_ist": "2026-12-12T09:30:00+05:30",
                    "active_stop": round(entry_price * (1.0 - sl_pct / 100.0), 4),
                    "trail_steps": 0,
                    "trail_armed": False,
                }
            },
            "last_signal_bar": {},
            "last_processed_bar": {},
            "pending_signals": {},
            "candle_buffers": {},
            "sym_state": {},
            "instrument_keys": {"SBIN": "NSE_EQ|SBIN"},
            "last_note": "Running",
            "created_at_ist": "2026-12-12T09:15:00+05:30",
            "updated_at_ist": "2026-12-12T09:30:00+05:30",
            "stop_event": stop_ev,
            "thread": None,
        }
        with self.mgr._lock:
            self.mgr._runtime[dep_id] = rt
        return rt

    def test_operator_pause_default_protect_only_keeps_sl_tp_active_and_auto_pauses_when_flat(self) -> None:
        rt = self._seed_running_deployment_with_position(
            "dep_protect", exec_mode="live_auto", entry_price=100.0, qty=10, sl_pct=2.0, tp_pct=5.0
        )
        entry_ord, _, _ = self.oms.submit_order(
            OrderRequest(symbol="INFY", exchange="NSE", side="BUY", quantity=5, order_type="LIMIT", price=1500.0, tag="entry-infy"),
            self.broker,
            deployment_id="dep_protect",
            tenant_id="tenant_alpha",
        )

        res = self.mgr.control("dep_protect", "pause")

        self.assertEqual(res["deployment"]["status"], "PAUSED_PROTECTING")
        self.assertEqual(res["deployment"]["protection_mode"], "tick_sl_tp")
        self.assertTrue(res["deployment"]["entries_blocked"])
        # Worker stop_event MUST stay unset so tick-driven SL/TP continues!
        self.assertFalse(rt["stop_event"].is_set())
        # Open working entry order was cancelled on the live broker
        self.assertIn(entry_ord["broker_order_id"], self.broker.cancelled_ids)
        self.assertEqual(len(rt["positions"]), 1)

        # Feed a stop-loss breach tick (97.5 <= 98.0 SL) -> MUST close the position and auto-transition to PAUSED!
        from datetime import datetime, timedelta, timezone

        now_ist = datetime.now(tz=timezone(timedelta(hours=5, minutes=30)))
        self.mgr.process_ticks(
            "dep_protect",
            {"SBIN": {"ltp": 97.5, "volume": 100, "ts_ist": now_ist.isoformat()}},
            now_ist=now_ist,
        )
        self.assertEqual(len(rt["positions"]), 0)
        self.assertEqual(rt["status"], "PAUSED")
        self.assertTrue(rt["stop_event"].is_set())

    def test_operator_pause_flatten_closes_positions_and_stops(self) -> None:
        rt = self._seed_running_deployment_with_position("dep_flat", entry_price=100.0, qty=10)
        res = self.mgr.control("dep_flat", "pause", pause_mode="flatten")
        self.assertEqual(res["deployment"]["status"], "PAUSED")
        self.assertEqual(len(rt["positions"]), 0)
        self.assertTrue(rt["stop_event"].is_set())

    def test_operator_pause_broker_stops_transfers_or_refuses_to_drop_protection(self) -> None:
        # 1) When broker accepts SL-M stop order, transfer succeeds and worker pauses cleanly
        rt_ok = self._seed_running_deployment_with_position(
            "dep_bstops_ok", exec_mode="live_auto", entry_price=100.0, qty=10, sl_pct=3.0
        )
        res_ok = self.mgr.control("dep_bstops_ok", "pause", pause_mode="broker_stops")
        self.assertEqual(res_ok["deployment"]["status"], "PAUSED")
        self.assertTrue(rt_ok["stop_event"].is_set())
        sl_orders = [r for r in self.broker.placed_requests if r.order_type == "SL-M"]
        self.assertEqual(len(sl_orders), 1)
        self.assertEqual(sl_orders[0].side, "SELL")
        self.assertAlmostEqual(float(sl_orders[0].trigger_price or 0.0), 97.0, places=2)

        # 2) When broker fails SL-M placement, MUST refuse to stop monitoring -> raises & stays PAUSED_PROTECTING!
        self.broker.fail_stop_orders = True
        rt_fail = self._seed_running_deployment_with_position(
            "dep_bstops_fail", exec_mode="live_auto", entry_price=100.0, qty=10, sl_pct=3.0
        )
        with self.assertRaises(ValueError) as ctx:
            self.mgr.control("dep_bstops_fail", "pause", pause_mode="broker_stops")
        self.assertIn("PAUSED_PROTECTING", str(ctx.exception))
        self.assertEqual(rt_fail["status"], "PAUSED_PROTECTING")
        self.assertFalse(rt_fail["stop_event"].is_set())

    def test_kill_switch_cancels_orders_and_configurably_flattens_or_protects(self) -> None:
        # Case 1: flatten_positions=True -> cancels working orders AND flattens open positions
        rt1 = self._seed_running_deployment_with_position("dep_ks_flat", exec_mode="paper", entry_price=100.0, qty=10)
        open_ord, _, _ = self.oms.submit_order(
            OrderRequest(symbol="TCS", exchange="NSE", side="BUY", quantity=5, order_type="LIMIT", price=3800.0, tag="ks-open"),
            self.broker,
            deployment_id="dep_ks_flat",
        )
        ev1 = self.ks.engage(
            reason="Daily loss breached",
            actor="risk_watchdog",
            trading_broker="upstox",
            broker_adapter=self.broker,
            cancel_open_orders=True,
            flatten_positions=True,
            oms=self.oms,
            deployment_manager=self.mgr,
        )
        self.assertTrue(ev1["engaged"])
        self.assertIn(open_ord["broker_order_id"], self.broker.cancelled_ids)
        self.assertEqual(len(rt1["positions"]), 0)
        self.assertEqual(rt1["status"], "PAUSED")
        self.assertTrue(rt1["stop_event"].is_set())

        # Case 2: flatten_positions=False -> cancels working orders, keeps open positions protected in PAUSED_PROTECTING
        self.ks.reset(reason="Reset for test 2")
        rt2 = self._seed_running_deployment_with_position("dep_ks_protect", exec_mode="paper", entry_price=200.0, qty=5)
        open_ord2, _, _ = self.oms.submit_order(
            OrderRequest(symbol="HDFCBANK", exchange="NSE", side="BUY", quantity=5, order_type="LIMIT", price=1600.0, tag="ks-open-2"),
            self.broker,
            deployment_id="dep_ks_protect",
        )
        ev2 = self.ks.engage(
            reason="Manual halt without flatten",
            actor="operator",
            trading_broker="upstox",
            broker_adapter=self.broker,
            cancel_open_orders=True,
            flatten_positions=False,
            oms=self.oms,
            deployment_manager=self.mgr,
        )
        self.assertTrue(ev2["engaged"])
        self.assertIn(open_ord2["broker_order_id"], self.broker.cancelled_ids)
        self.assertEqual(len(rt2["positions"]), 1)
        self.assertEqual(rt2["status"], "PAUSED_PROTECTING")
        self.assertFalse(rt2["stop_event"].is_set())


class TestBrokerModifyAndCancelLogging(unittest.TestCase):
    def test_upstox_modify_and_cancel_order_log_exceptions(self) -> None:
        upstox = UpstoxBroker.__new__(UpstoxBroker)
        upstox._connected = True
        upstox.access_token = "tok"
        upstox._orders = []
        upstox._sdk = None
        upstox._order_api = None
        upstox._api_client = None

        with patch.object(upstox, "_rest_request_json", side_effect=RuntimeError("upstox modify boom")):
            with self.assertLogs("broker.upstox.broker", level=logging.ERROR) as cm:
                ok_mod = upstox.modify_order("ORD-1", price=123.45)
            self.assertFalse(ok_mod)
            self.assertTrue(any("upstox modify boom" in msg for msg in cm.output))

        with patch.object(upstox, "_rest_request_json", side_effect=RuntimeError("upstox cancel boom")):
            with self.assertLogs("broker.upstox.broker", level=logging.ERROR) as cm2:
                ok_can = upstox.cancel_order("ORD-1")
            self.assertFalse(ok_can)
            self.assertTrue(any("upstox cancel boom" in msg for msg in cm2.output))

    def test_zerodha_modify_and_cancel_order_log_exceptions(self) -> None:
        kite = ZerodhaBroker.__new__(ZerodhaBroker)
        kite._connected = True
        kite.api_key = "key"
        kite.access_token = "tok"
        kite._orders = {}
        kite._kite = None

        with patch.object(kite, "_rest_request_json", side_effect=RuntimeError("kite modify boom")):
            with self.assertLogs("broker.zerodha.broker", level=logging.ERROR) as cm:
                ok_mod = kite.modify_order("K-1", price=456.75)
            self.assertFalse(ok_mod)
            self.assertTrue(any("kite modify boom" in msg for msg in cm.output))

        with patch.object(kite, "_rest_request_json", side_effect=RuntimeError("kite cancel boom")):
            with self.assertLogs("broker.zerodha.broker", level=logging.ERROR) as cm2:
                ok_can = kite.cancel_order("K-1")
            self.assertFalse(ok_can)
            self.assertTrue(any("kite cancel boom" in msg for msg in cm2.output))


if __name__ == "__main__":
    unittest.main()
