"""
Comprehensive regression tests for audit findings:
  - C-03 CRITICAL: Broker-side protective SL orders, marketable LIMIT + market_protection,
    trailing stop broker modification, cancel before exit, startup reconciliation.
  - C-05 HIGH: Realistic NSE default backtest costs, adverse stop-market slippage,
    liquidity tiers (large/mid/small/derivatives), single-symbol capital_per_trade,
    and 3-way P&L breakdown (Gross -> Net before slippage -> Net after slippage).
  - C-06 HIGH: Unified execution/simulator.py for PaperExecutionAdapter (realistic_spread
    default, real simulated positions, working LIMIT/SL/PARTIALLY_FILLED orders),
    paper RiskLimitManager enforcement, fail-closed missing quote timestamps for paper,
    and daily Paper-vs-Backtest Fill Drift Report.
  - C-07 HIGH: Risk guards fail closed on DB realized P&L errors (fixed SQL columns
    net_pnl / executed_at_ist), broker get_positions/get_funds/get_orders errors,
    removed in_mem_realized fallback, entries blocked while exits remain allowed.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

from backtest.engine import BacktestEngine
from backtest.portfolio import PortfolioBacktestEngine
from broker.base import (
    AccountBalance,
    BrokerBase,
    BrokerOrder,
    BrokerPosition,
    OrderRequest,
    OrderStatus,
)
from broker.upstox.broker import UpstoxBroker
from broker.zerodha.broker import ZerodhaBroker
from core.audit import AuditTrail
from core.historical import HistoricalDataManager
from core.preflight import KillSwitchController
from deploy.manager import (
    DeploymentManager,
    IST_TZ,
    _evaluate_quote_freshness,
)
from execution.oms import OrderManagementSystem, PaperExecutionAdapter
from execution.simulator import (
    classify_liquidity_tier,
    compute_stop_fill_price,
    resolve_execution_settings,
)
from risk.limits import RiskLimitManager, RiskWatchdog


def _now_ist_iso() -> str:
    return datetime.now(tz=IST_TZ).isoformat(timespec="seconds")


class _StubSelectionStore:
    def __init__(self, trading_broker: str = "fakebroker", data_conn: str = "yfinance") -> None:
        self._data = {"trading_broker": trading_broker, "data_connection": data_conn}

    def load(self) -> Dict[str, Any]:
        return dict(self._data)


class _StubNotifier:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def notify_event(self, event_type: str, title: str, lines: List[str], **kwargs: Any) -> None:
        self.events.append({"event_type": event_type, "title": title, "lines": list(lines), **kwargs})


class _StubBroker(BrokerBase):
    """Stateful fake broker recording order payloads, stop orders, modifications, and cancellations."""

    def __init__(
        self,
        *,
        available_cash: float = 500000.0,
        fail_positions: bool = False,
        fail_funds: bool = False,
        fail_orders: bool = False,
        auto_fill_non_stops: bool = True,
    ) -> None:
        self.available_cash = available_cash
        self.fail_positions = fail_positions
        self.fail_funds = fail_funds
        self.fail_orders = fail_orders
        self.auto_fill_non_stops = auto_fill_non_stops
        self._seq = 0
        self.placed_requests: List[OrderRequest] = []
        self.orders: Dict[str, BrokerOrder] = {}
        self.modified: List[Dict[str, Any]] = []
        self.cancelled: List[str] = []
        self.positions: List[BrokerPosition] = []

    @property
    def name(self) -> str:
        return "fakebroker"

    def connect(self) -> None:
        return None

    def is_authenticated(self) -> bool:
        return True

    def get_quote(self, symbol: str, exchange: str = "NSE") -> Dict[str, Any]:
        return {"symbol": symbol, "exchange": exchange, "ltp": 1000.0, "volume": 100000}

    def get_positions(self) -> List[BrokerPosition]:
        if self.fail_positions:
            raise RuntimeError("broker positions API 503 unavailable")
        return list(self.positions)

    def get_balance(self) -> AccountBalance:
        if self.fail_funds:
            raise RuntimeError("broker funds API timeout")
        return AccountBalance(cash=self.available_cash, available_cash=self.available_cash, equity=self.available_cash)

    def get_funds(self) -> AccountBalance:
        return self.get_balance()

    def get_orders(self) -> List[BrokerOrder]:
        if self.fail_orders:
            raise RuntimeError("broker orderbook API 502 bad gateway")
        return list(self.orders.values())

    def place_order(self, order: OrderRequest) -> BrokerOrder:
        self._seq += 1
        oid = f"BRK-{self._seq:04d}"
        self.placed_requests.append(order)
        ot = str(order.order_type or "").upper()
        is_stop = ot in {"SL", "SL-M", "STOP", "STOP_LIMIT"} or (order.trigger_price is not None and order.trigger_price > 0)
        if is_stop or not self.auto_fill_non_stops:
            bo = BrokerOrder(
                order_id=oid,
                request=order,
                status=OrderStatus.OPEN,
                filled_quantity=0,
                average_fill_price=0.0,
                raw={"message": "Resting stop order"},
            )
        else:
            fill_px = float(order.price or 1000.0)
            bo = BrokerOrder(
                order_id=oid,
                request=order,
                status=OrderStatus.FILLED,
                filled_quantity=int(order.quantity),
                average_fill_price=fill_px,
                raw={"message": "Filled"},
            )
        self.orders[oid] = bo
        return bo

    def modify_order(
        self,
        order_id: str,
        *,
        quantity: Optional[int] = None,
        price: Optional[float] = None,
        trigger_price: Optional[float] = None,
        order_type: Optional[str] = None,
    ) -> BrokerOrder:
        bo = self.orders[order_id]
        if quantity is not None:
            bo.request.quantity = int(quantity)
        if price is not None:
            bo.request.price = float(price)
        if trigger_price is not None:
            bo.request.trigger_price = float(trigger_price)
        if order_type is not None:
            bo.request.order_type = str(order_type)
        self.modified.append(
            {
                "order_id": order_id,
                "quantity": bo.request.quantity,
                "price": bo.request.price,
                "trigger_price": bo.request.trigger_price,
                "order_type": bo.request.order_type,
            }
        )
        return bo

    def cancel_order(self, order_id: str) -> bool:
        self.cancelled.append(order_id)
        if order_id in self.orders:
            self.orders[order_id].status = OrderStatus.CANCELLED
            return True
        return False


def _make_runtime_dict(
    *,
    dep_id: str,
    name: str,
    exec_mode: str = "live_auto",
    symbol: str = "RELIANCE",
    initial_capital: float = 200000.0,
    sl_pct: float = 2.0,
    tp_pct: float = 6.0,
    tsl_pct: float = 0.0,
) -> Dict[str, Any]:
    now = _now_ist_iso()
    spec = {
        "strategy_name": "EMA Crossover",
        "symbols": [symbol],
        "product": "MIS",
        "side": "BUY",
        "short_intraday_only": True,
        "allocation_mode": "equal_split",
        "capital_per_trade": 50000.0,
        "max_open_positions": 3,
        "charges_profile": "zerodha",
        "segment": "equity_intraday",
        "charges_overrides": {},
        "stop_loss_pct": sl_pct,
        "take_profit_pct": tp_pct,
        "trailing_sl_pct": tsl_pct,
        "trail_trigger_pct": 0.0,
        "trail_step_pct": 0.0,
        "intraday_square_off_time": None,
        "evaluation_mode": "completed_bar",
        "provider": "yfinance",
        "poll_interval_sec": 2.0,
        "params": {},
        "rule_def": None,
    }
    return {
        "id": dep_id,
        "name": name,
        "exec_mode": exec_mode,
        "status": "RUNNING",
        "strategy_id": "ema_crossover",
        "strategy_name": "EMA Crossover",
        "strategy_mode": "python",
        "rule_def": None,
        "params": {},
        "symbols": [symbol],
        "exchange": "NSE",
        "timeframe": "1day",
        "product": "MIS",
        "side": "BUY",
        "short_intraday_only": True,
        "allocation_mode": "equal_split",
        "capital_per_trade": 50000.0,
        "max_open_positions": 3,
        "charges_profile": "zerodha",
        "segment": "equity_intraday",
        "charges_overrides": {},
        "stop_loss_pct": sl_pct,
        "take_profit_pct": tp_pct,
        "trailing_sl_pct": tsl_pct,
        "trail_trigger_pct": 0.0,
        "trail_step_pct": 0.0,
        "intraday_square_off_time": None,
        "initial_capital": initial_capital,
        "cash": initial_capital,
        "realized_pnl": 0.0,
        "unrealized_pnl": 0.0,
        "total_charges": 0.0,
        "spec": spec,
        "instrument_keys": {symbol: f"NSE_EQ|{symbol}"},
        "positions": {},
        "trades": [],
        "bars": {},
        "sym_state": {},
        "signal_bar_ts": {},
        "last_note": "",
        "created_at_ist": now,
        "updated_at_ist": now,
        "evaluation_mode": "completed_bar",
        "provider": "yfinance",
        "poll_interval_sec": 2.0,
    }


def _make_synthetic_bars(
    prices: List[float],
    *,
    start_date: str = "2024-01-01",
    volume: int = 500000,
) -> List[Dict[str, Any]]:
    dt = datetime.strptime(start_date, "%Y-%m-%d")
    bars: List[Dict[str, Any]] = []
    for i, close in enumerate(prices):
        d_str = (dt + timedelta(days=i)).strftime("%Y-%m-%d")
        op = prices[i - 1] if i > 0 else close
        hi = max(op, close) * 1.005
        lo = min(op, close) * 0.995
        bars.append(
            {
                "trade_date": d_str,
                "date": d_str,
                "ts_ist": f"{d_str}T09:15:00+05:30",
                "timestamp": f"{d_str}T09:15:00+05:30",
                "open": round(op, 2),
                "high": round(hi, 2),
                "low": round(lo, 2),
                "close": round(close, 2),
                "volume": volume,
            }
        )
    return bars


class TestC03BrokerProtectiveStopsAndMarketableLimits(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.audit = AuditTrail(db_path=self.root / "audit.db")
        self.ks = KillSwitchController(state_file=self.root / "kill_switch.json")
        self.risk = RiskLimitManager(limits_file=self.root / "risk_policy.json", audit=self.audit, kill_switch=self.ks)
        self.risk.save_limits(
            {
                "total_capital_inr": 500000.0,
                "max_capital_per_trade_pct": 50.0,
                "max_daily_loss_inr": 25000.0,
                "max_open_positions": 5,
                "max_gross_exposure_inr": 400000.0,
                "auto_engage_kill_switch": False,
            }
        )
        self.oms = OrderManagementSystem(db_path=self.root / "oms.db", audit=self.audit)
        self.notifier = _StubNotifier()
        self.broker = _StubBroker()
        self.mgr = DeploymentManager(
            db_path=self.root / "deployments.db",
            risk_mgr=self.risk,
            kill_switch=self.ks,
            audit=self.audit,
            selection_store=_StubSelectionStore("fakebroker"),
            oms=self.oms,
            broker_resolver=lambda _bid: self.broker,
            watchdog=RiskWatchdog(),
            notifier=self.notifier,
            require_live_env_lock=False,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _create_live_rt(self, symbol: str = "RELIANCE", sl_pct: float = 2.0, tsl_pct: float = 1.0) -> Dict[str, Any]:
        rt = _make_runtime_dict(
            dep_id="dep_c03_live",
            name="C03 Live Test",
            exec_mode="live_auto",
            symbol=symbol,
            sl_pct=sl_pct,
            tsl_pct=tsl_pct,
        )
        with self.mgr._lock:
            self.mgr._runtime[rt["id"]] = rt
            self.mgr._persist_deployment_locked(rt)
        return rt

    def test_live_entry_uses_marketable_limit_and_places_broker_sl_then_trails_and_cancels(self) -> None:
        rt = self._create_live_rt("RELIANCE", sl_pct=2.0, tsl_pct=1.0)
        with self.mgr._lock:
            res = self.mgr._handle_signal_locked(
                rt,
                symbol="RELIANCE",
                side="BUY",
                qty=20,
                price=1000.0,
                reason="ENTRY_SIGNAL",
            )
        self.assertEqual(res["kind"], "fill")
        # 1) Entry order must be marketable LIMIT (NOT naked MARKET) with market_protection
        self.assertGreaterEqual(len(self.broker.placed_requests), 2)
        entry_req = self.broker.placed_requests[0]
        self.assertEqual(entry_req.order_type, "LIMIT")
        self.assertIsNotNone(entry_req.price)
        self.assertGreater(float(entry_req.price), 1000.0)
        self.assertIsNotNone(entry_req.market_protection)
        self.assertGreater(float(entry_req.market_protection), 0.0)

        # 2) Protective SL order must be auto-placed on the broker immediately upon verified fill
        stop_req = self.broker.placed_requests[1]
        self.assertEqual(stop_req.side, "SELL")
        self.assertEqual(stop_req.order_type, "SL")
        self.assertIsNotNone(stop_req.trigger_price)
        self.assertLess(float(stop_req.trigger_price), float(entry_req.price))
        pos = rt["positions"]["RELIANCE"]
        self.assertTrue(pos.get("broker_stop_order_id"))
        initial_stop_oid = pos["broker_stop_order_id"]
        initial_stop_trig = float(pos["broker_stop_trigger_price"])

        # 3) Trailing stop ratchet on a rising tick must modify the live broker SL upward
        tick_ts = _now_ist_iso()
        self.mgr.process_ticks(
            rt["id"],
            {
                "NSE:RELIANCE": {
                    "symbol": "RELIANCE",
                    "exchange": "NSE",
                    "ltp": 1050.0,
                    "high": 1050.0,
                    "low": 1000.0,
                    "volume": 500000,
                    "ts_ist": tick_ts,
                    "source": "fakebroker",
                    "execution_grade": True,
                }
            },
        )
        self.assertGreaterEqual(len(self.broker.modified), 1)
        self.assertEqual(self.broker.modified[-1]["order_id"], initial_stop_oid)
        self.assertGreater(float(self.broker.modified[-1]["trigger_price"]), initial_stop_trig)

        # 4) Explicit strategy exit must cancel the broker-side protective SL first (preventing double-exit)
        with self.mgr._lock:
            exit_res = self.mgr._handle_signal_locked(
                rt,
                symbol="RELIANCE",
                side="SELL",
                qty=20,
                price=1045.0,
                reason="STRATEGY_EXIT",
            )
        self.assertEqual(exit_res["kind"], "trade")
        self.assertIn(initial_stop_oid, self.broker.cancelled)
        self.assertNotIn("RELIANCE", rt["positions"])

    def test_startup_reconcile_detects_unprotected_live_position_and_repairs_or_squares_off(self) -> None:
        rt = self._create_live_rt("TCS", sl_pct=2.0, tsl_pct=0.0)
        # Simulate crash recovery where a live position exists in DB without any live broker stop order
        rt["positions"]["TCS"] = {
            "qty": 10,
            "entry_price": 3500.0,
            "last_price": 3500.0,
            "highest_price": 3500.0,
            "entry_charges": 20.0,
            "entry_at_ist": _now_ist_iso(),
            "active_stop": 3430.0,
            "trail_steps": -1,
            "broker_stop_order_id": "",
            "broker_stop_coid": "",
        }
        with self.mgr._lock:
            self.mgr._persist_deployment_locked(rt)

        rep = self.mgr.reconcile_protective_stops_on_startup(
            broker_adapter=self.broker,
            auto_place_missing_stop=True,
            auto_squareoff_unprotected=False,
        )
        self.assertEqual(rep["checked_positions"], 1)
        self.assertEqual(len(rep["unprotected_positions"]), 1)
        self.assertEqual(len(rep["stops_placed"]), 1)
        self.assertEqual(rep["alerts_raised"], 1)
        self.assertTrue(any(e["event_type"] == "UNPROTECTED_LIVE_POSITION" for e in self.notifier.events))
        # Second reconcile sees the newly placed stop and reports 0 unprotected
        rep2 = self.mgr.reconcile_protective_stops_on_startup(
            broker_adapter=self.broker,
            auto_place_missing_stop=True,
        )
        self.assertEqual(len(rep2["unprotected_positions"]), 0)
        self.assertEqual(len(rep2["protected_positions"]), 1)

        # Now clear broker orders and verify auto_squareoff_unprotected flattens immediately
        self.broker.orders.clear()
        rep3 = self.mgr.reconcile_protective_stops_on_startup(
            broker_adapter=self.broker,
            auto_place_missing_stop=False,
            auto_squareoff_unprotected=True,
        )
        self.assertEqual(len(rep3["positions_squared_off"]), 1)
        self.assertNotIn("TCS", rt["positions"])

    def test_upstox_and_zerodha_forward_market_protection(self) -> None:
        # Upstox V3 payload check via _order_api
        upstox = UpstoxBroker(access_token="tok")
        upstox._connected = True
        upstox._sdk = object()
        captured: Dict[str, Any] = {}

        class _FakeUpstoxOrderApi:
            def place_order(self, payload: Dict[str, Any]) -> Dict[str, Any]:
                captured["payload"] = payload
                return {"data": {"order_ids": ["UPX-1"]}}

        upstox._order_api = _FakeUpstoxOrderApi()
        upstox.place_order(
            OrderRequest(
                symbol="RELIANCE",
                exchange="NSE",
                instrument_key="NSE_EQ|INE002A01018",
                side="BUY",
                quantity=5,
                order_type="LIMIT",
                price=1005.0,
                market_protection=0.5,
            )
        )
        self.assertEqual(captured["payload"]["market_protection"], 0.5)

        # Zerodha Kite SDK kwargs check
        zerodha = ZerodhaBroker()
        zerodha._connected = True
        z_captured: Dict[str, Any] = {}

        class _FakeKite:
            VARIETY_REGULAR = "regular"

            def place_order(self, **kwargs: Any) -> str:
                z_captured["kwargs"] = kwargs
                return "KITE-1"

        zerodha._kite = _FakeKite()
        zerodha.place_order(
            OrderRequest(
                symbol="RELIANCE",
                exchange="NSE",
                side="BUY",
                quantity=5,
                order_type="LIMIT",
                price=1005.0,
                market_protection=0.5,
            )
        )
        self.assertEqual(z_captured["kwargs"]["market_protection"], 0.5)


class TestC05RealisticBacktestCostsAndStopSlippage(unittest.TestCase):
    def test_liquidity_tier_classification_and_realistic_defaults(self) -> None:
        self.assertEqual(classify_liquidity_tier("RELIANCE"), "large_cap")
        self.assertEqual(classify_liquidity_tier("HAL"), "mid_cap")
        self.assertEqual(classify_liquidity_tier("SMALLCAPXYZ"), "small_cap")
        self.assertEqual(classify_liquidity_tier("NIFTY25JANFUT", exchange="NFO"), "derivatives")

        s_large = resolve_execution_settings(symbol="RELIANCE")
        s_mid = resolve_execution_settings(symbol="HAL")
        s_small = resolve_execution_settings(symbol="SMALLCAPXYZ")
        self.assertEqual(s_large.slippage_bps, 3.0)
        self.assertEqual(s_mid.slippage_bps, 8.0)
        self.assertEqual(s_small.slippage_bps, 15.0)
        self.assertEqual(s_large.spread_bps, 5.0)
        self.assertEqual(s_large.max_volume_participation_pct, 2.0)

        # Explicit 0.0 override must still work
        s_zero = resolve_execution_settings(
            symbol="RELIANCE", slippage_bps=0.0, spread_bps=0.0, max_volume_participation_pct=0.0
        )
        self.assertEqual(s_zero.slippage_bps, 0.0)
        self.assertEqual(s_zero.spread_bps, 0.0)

    def test_stop_fill_price_never_fills_at_exact_trigger_under_realistic_profile(self) -> None:
        # Long SL (SELL exit) at 980.0 with realistic slippage fills worse (< 980.0), tick aligned
        px_long = compute_stop_fill_price(980.0, "SELL", bar_open=995.0, slippage_bps=3.0, spread_bps=5.0, tick_size=0.05)
        self.assertLess(px_long, 980.0)
        # Gap-through open below trigger fills worse than open
        px_gap = compute_stop_fill_price(980.0, "SELL", bar_open=960.0, slippage_bps=3.0, spread_bps=5.0, tick_size=0.05)
        self.assertLess(px_gap, 960.0)
        # Short SL (BUY cover exit) at 1020.0 fills worse (> 1020.0)
        px_short = compute_stop_fill_price(1020.0, "BUY", bar_open=1005.0, slippage_bps=3.0, spread_bps=5.0, tick_size=0.05)
        self.assertGreater(px_short, 1020.0)

    def test_engine_default_has_non_zero_slippage_stop_slippage_and_three_way_pnl(self) -> None:
        # 210 bars: flat/down through warm-up, steady uptrend for bull crossover, then sharp drop to hit 2% SL
        prices = (
            [1000.0] * 95
            + [995.0 - i * 1.0 for i in range(30)]
            + [965.0 + i * 3.5 for i in range(18)]
            + [1028.0, 1030.0, 990.0, 960.0]
            + [960.0] * 63
        )
        bars = _make_synthetic_bars(prices, start_date="2024-01-01", volume=1000000)

        with tempfile.TemporaryDirectory() as tmpdir:
            hist = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            engine = BacktestEngine(hist_manager=hist)
            res_real = engine.run(
                symbol="RELIANCE",
                exchange="NSE",
                strategy="ema_crossover",
                params={"fast_period": 5, "slow_period": 12},
                timeframe="1day",
                from_date="2024-01-01",
                to_date="2024-09-30",
                initial_capital=500000.0,
                capital_per_trade=100000.0,
                stop_loss_pct=2.0,
                take_profit_pct=20.0,
                fetcher=lambda *args, **kwargs: bars,
            )
            self.assertEqual(res_real["execution_profile"], "realistic_nse")
            self.assertEqual(res_real["liquidity_tier"], "large_cap")
            self.assertGreater(res_real["total_trades"], 0)
            self.assertGreater(res_real["slippage_cost"], 0.0)
            self.assertGreater(res_real["execution_assumptions"]["slippage_bps"], 0.0)
            self.assertGreater(res_real["execution_assumptions"]["spread_bps"], 0.0)
            self.assertGreater(res_real["execution_assumptions"]["max_volume_participation_pct"], 0.0)

            # Verify capital_per_trade capped position sizing (notional <= ~100,500)
            first_trade = res_real["trades"][0]
            self.assertLessEqual(first_trade["qty"] * first_trade["entry_price"], 100500.0)

            # Verify 3-way P&L breakdown identity
            pb = res_real["pnl_breakdown"]
            self.assertAlmostEqual(
                pb["gross_pnl"] - pb["statutory_and_brokerage_charges"],
                pb["net_pnl_before_slippage"],
                places=1,
            )
            self.assertAlmostEqual(
                pb["net_pnl_before_slippage"] - pb["slippage_cost"],
                pb["net_pnl_after_slippage"],
                places=1,
            )
            self.assertAlmostEqual(pb["net_pnl_after_slippage"], res_real["net_pnl"], places=1)

            # Verify stop-loss trade filled worse than exact stop trigger
            sl_trades = [t for t in res_real["trades"] if "STOP_LOSS" in str(t.get("exit_reason") or "")]
            self.assertGreater(len(sl_trades), 0)
            for st in sl_trades:
                exact_stop = round(st["entry_price"] * 0.98, 2)
                self.assertLess(st["exit_price"], exact_stop)

            # Compare small-cap vs large-cap slippage cost on identical bars
            res_small = engine.run(
                symbol="SMALLCAPXYZ",
                exchange="NSE",
                strategy="ema_crossover",
                params={"fast_period": 5, "slow_period": 12},
                timeframe="1day",
                from_date="2024-01-01",
                to_date="2024-09-30",
                initial_capital=500000.0,
                capital_per_trade=100000.0,
                stop_loss_pct=2.0,
                take_profit_pct=20.0,
                fetcher=lambda *args, **kwargs: bars,
            )
            self.assertEqual(res_small["liquidity_tier"], "small_cap")
            self.assertGreater(res_small["slippage_cost"], res_real["slippage_cost"])

    def test_portfolio_default_applies_realistic_nse_and_three_way_pnl(self) -> None:
        prices = (
            [1000.0] * 95
            + [995.0 - i * 1.0 for i in range(30)]
            + [965.0 + i * 3.5 for i in range(35)]
            + [1085.0 - i * 8.0 for i in range(18)]
            + [940.0] * 32
        )
        bars = _make_synthetic_bars(prices, start_date="2024-01-01", volume=1000000)

        with tempfile.TemporaryDirectory() as tmpdir:
            hist = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            pf = PortfolioBacktestEngine(hist_manager=hist)
            res = pf.run(
                mode="portfolio",
                symbols=["RELIANCE", "SMALLCAPXYZ"],
                exchange="NSE",
                strategy="ema_crossover",
                params={"fast_period": 5, "slow_period": 12},
                timeframe="1day",
                from_date="2024-01-01",
                to_date="2024-09-30",
                initial_capital=500000.0,
                stop_loss_pct=2.0,
                take_profit_pct=20.0,
                fetcher=lambda *args, **kwargs: bars,
                persist_run=False,
            )
            self.assertEqual(res["execution_profile"], "realistic_nse")
            self.assertGreater(res["slippage_cost"], 0.0)
            pb = res["pnl_breakdown"]
            self.assertAlmostEqual(
                pb["net_pnl_before_slippage"] - pb["slippage_cost"],
                pb["net_pnl_after_slippage"],
                places=1,
            )
            self.assertIn("RELIANCE", res["liquidity_tiers_by_symbol"])
            self.assertEqual(res["liquidity_tiers_by_symbol"]["RELIANCE"]["liquidity_tier"], "large_cap")
            self.assertEqual(res["liquidity_tiers_by_symbol"]["SMALLCAPXYZ"]["liquidity_tier"], "small_cap")


class TestC06PaperRehearsalRiskGateAndDriftReport(unittest.TestCase):
    def test_paper_adapter_defaults_realistic_positions_and_working_orders(self) -> None:
        adapter = PaperExecutionAdapter()
        self.assertEqual(adapter.profile, "realistic_spread")

        # 1) Market buy updates simulated positions and fills worse than reference price (spread + slippage)
        bo = adapter.place_order(
            OrderRequest(symbol="RELIANCE", exchange="NSE", side="BUY", quantity=10, order_type="MARKET", price=1000.0)
        )
        self.assertEqual(bo.status, OrderStatus.FILLED)
        self.assertGreater(bo.average_fill_price, 1000.0)
        positions = adapter.get_positions()
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0].symbol, "RELIANCE")
        self.assertEqual(positions[0].quantity, 10)

        # 2) Resting LIMIT order sits OPEN until tick crosses limit price
        lim = adapter.place_order(
            OrderRequest(symbol="TCS", exchange="NSE", side="BUY", quantity=5, order_type="LIMIT", price=3400.0)
        )
        self.assertEqual(lim.status, OrderStatus.OPEN)
        # Non-crossing tick keeps it open
        updates_none = adapter.evaluate_working_orders("TCS", ltp=3450.0, high=3460.0, low=3420.0, volume=100000)
        self.assertEqual(len(updates_none), 0)
        # Crossing tick fills it
        updates_hit = adapter.evaluate_working_orders("TCS", ltp=3395.0, high=3410.0, low=3390.0, volume=100000)
        self.assertEqual(len(updates_hit), 1)
        self.assertEqual(updates_hit[0]["status"], "FILLED")
        self.assertEqual(updates_hit[0]["delta_qty"], 5)

        # 3) Resting SL-M order triggers with adverse stop slippage on crossing tick
        sl = adapter.place_order(
            OrderRequest(
                symbol="RELIANCE",
                exchange="NSE",
                side="SELL",
                quantity=10,
                order_type="SL-M",
                trigger_price=980.0,
            )
        )
        self.assertEqual(sl.status, OrderStatus.OPEN)
        sl_updates = adapter.evaluate_working_orders("RELIANCE", ltp=978.0, high=990.0, low=975.0, volume=500000)
        self.assertEqual(len(sl_updates), 1)
        self.assertEqual(sl_updates[0]["status"], "FILLED")
        self.assertLess(sl_updates[0]["fill_price"], 980.0)
        # RELIANCE position is now closed
        rem_rel = [p for p in adapter.get_positions() if p.symbol == "RELIANCE"]
        self.assertEqual(len(rem_rel), 0)

    def test_missing_quote_timestamp_fails_closed_for_both_paper_and_live(self) -> None:
        res_paper = _evaluate_quote_freshness(
            {"ltp": 1000.0, "ts_ist": ""},
            exec_mode="paper",
            max_quote_age_sec=15.0,
        )
        self.assertFalse(res_paper["fresh"])
        self.assertEqual(res_paper["status"], "unknown")

        res_live = _evaluate_quote_freshness(
            {"ltp": 1000.0},
            exec_mode="live_auto",
            max_quote_age_sec=15.0,
        )
        self.assertFalse(res_live["fresh"])
        self.assertEqual(res_live["status"], "unknown")

    def test_paper_deployment_enforces_risk_limits_and_generates_drift_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            audit = AuditTrail(db_path=root / "audit.db")
            ks = KillSwitchController(state_file=root / "ks.json")
            risk = RiskLimitManager(limits_file=root / "risk.json", audit=audit, kill_switch=ks)
            # Tight cap: max 10% of 100,000 = 10,000 INR per trade
            risk.save_limits(
                {
                    "total_capital_inr": 100000.0,
                    "max_capital_per_trade_pct": 10.0,
                    "max_daily_loss_inr": 5000.0,
                    "max_open_positions": 1,
                    "max_gross_exposure_inr": 15000.0,
                    "auto_engage_kill_switch": False,
                }
            )
            oms = OrderManagementSystem(db_path=root / "oms.db", audit=audit)
            mgr = DeploymentManager(
                db_path=root / "dep.db",
                risk_mgr=risk,
                kill_switch=ks,
                audit=audit,
                selection_store=_StubSelectionStore("fakebroker"),
                oms=oms,
                watchdog=RiskWatchdog(),
                notifier=_StubNotifier(),
                require_live_env_lock=False,
            )
            rt = _make_runtime_dict(
                dep_id="dep_paper_risk",
                name="Paper Risk Parity",
                exec_mode="paper",
                symbol="RELIANCE",
                initial_capital=100000.0,
            )
            with mgr._lock:
                mgr._runtime[rt["id"]] = rt
                mgr._persist_deployment_locked(rt)
                # Oversized paper order (50 * 1000 = 50,000 > 10,000 cap) must be BLOCKED by RiskLimitManager
                blocked = mgr._handle_signal_locked(
                    rt,
                    symbol="RELIANCE",
                    side="BUY",
                    qty=50,
                    price=1000.0,
                    reason="ENTRY_SIGNAL",
                )
            self.assertIsNotNone(blocked)
            self.assertEqual(blocked.get("kind"), "blocked")
            self.assertNotIn("RELIANCE", rt["positions"])

            # Compliant paper order (5 * 1000 = 5,000 <= 10,000 cap) succeeds
            with mgr._lock:
                ok_res = mgr._handle_signal_locked(
                    rt,
                    symbol="RELIANCE",
                    side="BUY",
                    qty=5,
                    price=1000.0,
                    reason="ENTRY_SIGNAL",
                )
            self.assertIsNotNone(ok_res)
            self.assertEqual(ok_res.get("kind"), "fill")
            self.assertIn("RELIANCE", rt["positions"])

            # Drift report compares executed paper fill against backtest simulator
            drift = mgr.generate_paper_drift_report(deployment_id=rt["id"])
            self.assertTrue(drift["ok"])
            self.assertEqual(drift["fills_compared"], 1)
            self.assertTrue(drift["within_parity_band"])
            self.assertLessEqual(drift["mean_abs_drift_bps"], 5.0)


class TestC07RiskGuardsFailClosedAndFixedSql(unittest.TestCase):
    def _build_env(self, root: Path, broker: _StubBroker) -> tuple[DeploymentManager, _StubNotifier, AuditTrail]:
        audit = AuditTrail(db_path=root / "audit.db")
        ks = KillSwitchController(state_file=root / "ks.json")
        risk = RiskLimitManager(limits_file=root / "risk.json", audit=audit, kill_switch=ks)
        risk.save_limits(
            {
                "total_capital_inr": 500000.0,
                "max_capital_per_trade_pct": 50.0,
                "max_daily_loss_inr": 5000.0,
                "max_open_positions": 5,
                "max_gross_exposure_inr": 400000.0,
                "auto_engage_kill_switch": False,
            }
        )
        oms = OrderManagementSystem(db_path=root / "oms.db", audit=audit)
        notifier = _StubNotifier()
        mgr = DeploymentManager(
            db_path=root / "dep.db",
            risk_mgr=risk,
            kill_switch=ks,
            audit=audit,
            selection_store=_StubSelectionStore("fakebroker"),
            oms=oms,
            broker_resolver=lambda _bid: broker,
            watchdog=RiskWatchdog(),
            notifier=notifier,
            require_live_env_lock=False,
        )
        return mgr, notifier, audit

    def _make_live_rt(self, mgr: DeploymentManager) -> Dict[str, Any]:
        rt = _make_runtime_dict(
            dep_id="dep_c07_live",
            name="C07 Fail-Closed Live",
            exec_mode="live_auto",
            symbol="RELIANCE",
        )
        with mgr._lock:
            mgr._runtime[rt["id"]] = rt
            mgr._persist_deployment_locked(rt)
        return rt

    def test_today_realized_pnl_sql_sums_net_pnl_and_ignores_in_mem_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            broker = _StubBroker()
            mgr, _, _ = self._build_env(root, broker)
            rt = self._make_live_rt(mgr)

            # Mutate in-memory realized_pnl without DB trade -> must NOT be used as fake fallback
            rt["realized_pnl"] = -9999.0
            with mgr._lock:
                self.assertEqual(mgr._today_realized_pnl_locked(exec_mode_scope="live"), 0.0)

            # Insert real today trade into deployment_trades using actual schema columns (net_pnl, executed_at_ist)
            today_iso = _now_ist_iso()
            with sqlite3.connect(str(root / "dep.db")) as conn:
                conn.execute(
                    """
                    INSERT INTO deployment_trades
                    (id, deployment_id, symbol, side, qty, entry_price, exit_price, gross_pnl, charges, net_pnl, reason, broker_order_id, executed_at_ist)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    ("tr_1", rt["id"], "RELIANCE", "SELL", 10, 1000.0, 400.0, -6000.0, 50.0, -6050.0, "STOP_LOSS", "B1", today_iso),
                )
                conn.commit()

            with mgr._lock:
                pnl = mgr._today_realized_pnl_locked(exec_mode_scope="live")
            self.assertAlmostEqual(pnl, -6050.0, places=2)

            # Because daily loss is -6050 <= -5000 limit, live entry MUST be blocked!
            with mgr._lock:
                res = mgr._handle_signal_locked(
                    rt,
                    symbol="RELIANCE",
                    side="BUY",
                    qty=5,
                    price=1000.0,
                    reason="ENTRY_SIGNAL",
                )
            self.assertEqual(res["kind"], "blocked")
            self.assertEqual(len(broker.placed_requests), 0)

    def test_risk_guards_fail_closed_on_db_or_broker_errors_while_allowing_exits(self) -> None:
        cases = [
            ("broker_positions_error", {"fail_positions": True}),
            ("broker_funds_error", {"fail_funds": True}),
            ("broker_orders_error", {"fail_orders": True}),
            ("db_realized_pnl_error", {"fail_db": True}),
        ]
        for label, cfg in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                broker = _StubBroker(
                    fail_positions=cfg.get("fail_positions", False),
                    fail_funds=cfg.get("fail_funds", False),
                    fail_orders=cfg.get("fail_orders", False),
                )
                mgr, notifier, _ = self._build_env(root, broker)
                rt = self._make_live_rt(mgr)

                if cfg.get("fail_db"):
                    # Drop deployment_trades table to trigger sqlite3.OperationalError
                    with sqlite3.connect(str(root / "dep.db")) as conn:
                        conn.execute("DROP TABLE deployment_trades")
                        conn.commit()

                # Entry MUST fail closed (blocked, 0 broker orders, audit + alert emitted)
                with mgr._lock:
                    entry_res = mgr._handle_signal_locked(
                        rt,
                        symbol="RELIANCE",
                        side="BUY",
                        qty=5,
                        price=1000.0,
                        reason="ENTRY_SIGNAL",
                    )
                self.assertEqual(entry_res["kind"], "blocked", f"{label} failed to block entry")
                self.assertTrue(entry_res.get("risk_input_failure"), f"{label} missing risk_input_failure flag")
                self.assertEqual(len(broker.placed_requests), 0)
                self.assertTrue(
                    any(e["event_type"] == "RISK_INPUT_FAILURE" for e in notifier.events),
                    f"{label} did not emit RISK_INPUT_FAILURE alert",
                )

                # Risk-reducing EXIT (SELL) MUST remain permitted even when broker risk queries fail
                rt["positions"]["RELIANCE"] = {
                    "qty": 5,
                    "entry_price": 1000.0,
                    "last_price": 990.0,
                    "highest_price": 1000.0,
                    "entry_charges": 10.0,
                    "entry_at_ist": _now_ist_iso(),
                    "active_stop": 980.0,
                    "trail_steps": -1,
                }
                if cfg.get("fail_db"):
                    continue
                with mgr._lock:
                    exit_res = mgr._handle_signal_locked(
                        rt,
                        symbol="RELIANCE",
                        side="SELL",
                        qty=5,
                        price=990.0,
                        reason="STOP_LOSS",
                    )
                self.assertEqual(exit_res["kind"], "trade", f"{label} incorrectly blocked risk-reducing exit")
                self.assertEqual(len(broker.placed_requests), 1)


if __name__ == "__main__":
    unittest.main()
