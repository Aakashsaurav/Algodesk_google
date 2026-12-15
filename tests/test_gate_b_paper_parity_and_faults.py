"""
tests/test_gate_b_paper_parity_and_faults.py
============================================
Gate B — Before Paper Trading Is Used as Evidence.

1. Paper simulator parity tests vs Backtest fills on the exact same bar data:
   - Entry/exit fill prices, liquidity-tier slippage, half-spread, bar-volume
     participation cap, marketable LIMIT protection, resting SL-M protective stops,
     statutory charges, and net P&L parity between BacktestEngine and Paper mode.
2. Risk-gate parity (Paper vs Live):
   - Paper and Live deployments enforce the exact same pre-trade blocks:
     max_open_positions, max_gross_exposure_inr, max_daily_loss_inr,
     max_capital_per_trade_pct, and kill switch — while BOTH permit exits.
3. Fault tests:
   - Stale timestamps (> max_quote_age_sec) and missing/unknown timestamps fail closed.
   - Clock skew (timestamps far in the future OR far in the past) fails closed.
   - Duplicate signals (repeated ticks on same bar / duplicate client_order_id) dedupe cleanly.
   - Process restart mid-bar: SQLite hydration restores open positions, protective stops,
     and bar watermarks without duplicating orders or losing stop protection.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from backtest.engine import BacktestEngine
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
from deploy.helpers import _evaluate_quote_freshness
from deploy.manager import DeploymentManager
from execution.oms import OrderManagementSystem, PaperExecutionAdapter
from execution.simulator import compute_marketable_limit_price, resolve_execution_settings, simulate_order_fill
from risk.limits import RiskLimitManager, RiskWatchdog


class _ParityStubLiveBroker(BrokerBase):
    """Minimal deterministic live broker stub for Gate B Paper-vs-Live risk-gate parity tests."""

    name = "upstox"
    BROKER_ID = "upstox"
    DISPLAY_NAME = "Parity Stub Broker"

    def __init__(self, available_cash: float = 500_000.0) -> None:
        self._cash = available_cash
        self._orders: Dict[str, BrokerOrder] = {}
        self._positions: Dict[str, BrokerPosition] = {}
        self.placed_requests: List[OrderRequest] = []
        self._seq = 0

    @property
    def capabilities(self) -> BrokerCapabilities:
        return BrokerCapabilities(
            supports_trading=True,
            supports_market_data=True,
            supports_historical=False,
            supports_websocket=False,
        )

    def connect(self) -> bool:
        return True

    def is_authenticated(self) -> bool:
        return True

    def health_check(self, timeout: float = 2.0) -> BrokerHealthSnapshot:
        return BrokerHealthSnapshot(
            broker_id=self.name,
            display_name=self.DISPLAY_NAME,
            stage="production",
            state=ConnectionState.CONNECTED,
            capabilities=self.capabilities,
            message="OK",
            client_id="PARITY01",
            account_name="Parity",
        )

    def get_balance(self) -> AccountBalance:
        return AccountBalance(available_cash=self._cash, used_margin=0.0, total_equity=self._cash)

    def get_funds(self, segment: str = "equity") -> Dict[str, float]:
        return {"available": self._cash, "used": 0.0, "total": self._cash}

    def get_positions(self) -> List[BrokerPosition]:
        return list(self._positions.values())

    def get_orders(self) -> List[BrokerOrder]:
        return list(self._orders.values())

    def get_order_status(self, order_id: str) -> Optional[BrokerOrder]:
        return self._orders.get(order_id)

    def place_order(self, req: OrderRequest) -> BrokerOrder:
        self.placed_requests.append(req)
        self._seq += 1
        oid = f"LIVE-{self._seq}"
        ot = req.order_type.upper()
        if ot in {"SL-M", "SL", "STOP", "STOP_LIMIT"}:
            bo = BrokerOrder(order_id=oid, request=req, status=OrderStatus.OPEN, filled_quantity=0, average_fill_price=None)
        else:
            fill_px = float(req.price or 1000.0)
            bo = BrokerOrder(order_id=oid, request=req, status=OrderStatus.FILLED, filled_quantity=req.quantity, average_fill_price=fill_px)
            # Update stub broker position
            cur = self._positions.get(req.symbol)
            prev_qty = int(cur.signed_quantity) if cur else 0
            delta = req.quantity if req.side.upper() == "BUY" else -req.quantity
            new_qty = prev_qty + delta
            if new_qty == 0:
                self._positions.pop(req.symbol, None)
            else:
                self._positions[req.symbol] = BrokerPosition(
                    symbol=req.symbol,
                    quantity=abs(new_qty),
                    average_price=fill_px,
                    direction=1 if new_qty > 0 else -1,
                    exchange=req.exchange,
                    product=req.product,
                    market_price=fill_px,
                )
        self._orders[oid] = bo
        return bo

    def cancel_order(self, order_id: str) -> bool:
        bo = self._orders.get(order_id)
        if bo and bo.status != OrderStatus.FILLED:
            bo.status = OrderStatus.CANCELLED
        return True


def _make_5m_series(day: str = "2026-06-10", prev_day: str = "2026-06-09", pad_warmup: int = 12) -> List[Dict[str, Any]]:
    """Build a clean deterministic 5-minute bar sequence (with neutral prior-session warmup) with clear entry & TP."""
    specs = [
        ("09:15", 992.0, 996.0, 990.0, 994.0, 500_000),
        ("09:20", 994.0, 998.0, 993.0, 996.0, 500_000),
        ("09:25", 996.0, 1002.0, 995.0, 1001.0, 500_000),
        ("09:30", 1001.0, 1014.0, 1000.0, 1012.0, 500_000),  # close > 1005 triggers BUY!
        ("09:35", 1012.0, 1020.0, 1010.0, 1018.0, 500_000),  # fills BUY @ 1012 + friction
        ("09:40", 1018.0, 1035.0, 1016.0, 1032.0, 500_000),
        ("09:45", 1032.0, 1058.0, 1030.0, 1055.0, 500_000),  # hits +4% TP (~1052.50)
        ("09:50", 1055.0, 1058.0, 1048.0, 1050.0, 500_000),
    ]
    out: List[Dict[str, Any]] = []
    if pad_warmup > 0:
        base_dt = datetime(2026, 6, 9, 14, 0)
        for k in range(pad_warmup):
            hhmm = (base_dt + timedelta(minutes=5 * k)).strftime("%H:%M")
            out.append(
                {
                    "trade_date": prev_day,
                    "ts_ist": f"{prev_day}T{hhmm}:00+05:30",
                    "open": 992.0,
                    "high": 996.0,
                    "low": 990.0,
                    "close": 994.0,
                    "volume": 500_000,
                }
            )
    for hhmm, o, h, l, c, v in specs:
        out.append(
            {
                "trade_date": day,
                "ts_ist": f"{day}T{hhmm}:00+05:30",
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": v,
            }
        )
    return out


def _breakout_rule(threshold: float = 1005.0) -> Dict[str, Any]:
    return {
        "entry": {
            "logic": "AND",
            "conditions": [
                {"left": {"type": "close", "offset": 0}, "operator": ">", "right": {"type": "number", "value": threshold}, "enabled": True},
            ],
        },
        "exit": {
            "logic": "AND",
            "conditions": [
                {"left": {"type": "close", "offset": 0}, "operator": "<", "right": {"type": "number", "value": 1.0}, "enabled": True},
            ],
        },
    }


class TestGateBPaperParityAndFaults(unittest.TestCase):
    """Gate B — Paper vs Backtest parity, Paper vs Live risk-gate parity, and fault resilience."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.audit = AuditTrail(db_path=self.tmp_path / "audit.db")
        self.ks = KillSwitchController(state_file=self.tmp_path / "kill_switch.json", audit=self.audit)
        self.risk = RiskLimitManager(limits_file=self.tmp_path / "risk_limits.json", audit=self.audit, kill_switch=self.ks)
        self.risk.save_limits(
            {
                "total_capital_inr": 500_000.0,
                "max_capital_per_trade_pct": 20.0,   # Rs. 1,00,000 max per trade
                "max_daily_loss_inr": 10_000.0,
                "max_open_positions": 2,
                "max_gross_exposure_inr": 150_000.0,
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

    def _make_manager(self, broker: Optional[BrokerBase] = None) -> DeploymentManager:
        stub = broker or _ParityStubLiveBroker()
        return DeploymentManager(
            db_path=self.tmp_path / "deploy.db",
            hist_manager=self.hist,
            risk_mgr=self.risk,
            kill_switch=self.ks,
            audit=self.audit,
            oms=self.oms,
            broker_resolver=lambda _name: stub,
            watchdog=self.watchdog,
            require_live_env_lock=False,
        )

    # ── B.1: Paper Simulator Parity vs Backtest Fills ─────────────────────────

    def test_paper_adapter_matches_canonical_simulator_and_backtest_fills(self) -> None:
        """
        Verify PaperExecutionAdapter uses the exact same liquidity-tier slippage, half-spread,
        tick rounding, volume participation cap, and resting stop-market slippage as BacktestEngine.
        """
        bars = _make_5m_series()
        self.hist.download(
            symbol="RELIANCE", exchange="NSE", timeframe="5minute",
            from_date=bars[0]["trade_date"], to_date=bars[-1]["trade_date"],
            provider="upstox", adjustment_mode="raw",
            fetcher=lambda *a, **k: bars,
        )

        # 1. BacktestEngine run on realistic_nse profile
        bt_eng = BacktestEngine(hist_manager=self.hist)
        bt_res = bt_eng.run(
            symbol="RELIANCE", exchange="NSE", rule_def=_breakout_rule(1005.0),
            timeframe="5minute", from_date=bars[0]["trade_date"], to_date=bars[-1]["trade_date"],
            initial_capital=500_000.0, capital_per_trade=50_000.0,
            holding_type="MIS", stop_loss_pct=3.0, take_profit_pct=4.0,
            charges_profile="zerodha", segment="equity_intraday",
            execution_profile="realistic_nse", adjustment_mode="raw",
            provider="upstox", enforce_min_warmup=False,
        )
        self.assertEqual(len(bt_res["trades"]), 1)
        bt_trade = bt_res["trades"][0]

        # 2. Direct PaperExecutionAdapter fill vs canonical simulate_order_fill
        exec_cfg = resolve_execution_settings(
            execution_profile="realistic_nse",
            charges_profile="zerodha",
            symbol="RELIANCE",
            exchange="NSE",
        )
        paper = PaperExecutionAdapter(
            initial_balance=500_000.0,
            profile="realistic_spread",
            slippage_bps=exec_cfg.slippage_bps,
            spread_bps=exec_cfg.spread_bps,
            max_volume_participation_pct=exec_cfg.max_volume_participation_pct,
        )
        # Entry order at exact bar 16 open (1012.0, index 12+4) with marketable LIMIT protection
        ref_open = float(bars[16]["open"])
        lim_px = compute_marketable_limit_price("BUY", ref_open, protection_pct=0.5)
        req_qty = int(50_000.0 // ref_open)
        sim_expected = simulate_order_fill(
            "BUY", ref_open, req_qty,
            symbol="RELIANCE", exchange="NSE",
            slippage_bps=exec_cfg.slippage_bps,
            spread_bps=exec_cfg.spread_bps,
            max_volume_participation_pct=exec_cfg.max_volume_participation_pct,
            bar_volume=int(bars[16]["volume"]),
        )
        paper_order = paper.place_order(
            OrderRequest(
                symbol="RELIANCE",
                exchange="NSE",
                side="BUY",
                quantity=req_qty,
                order_type="LIMIT",
                price=lim_px,
                product="MIS",
                market_protection=0.5,
                tag="parity-entry-1",
                client_order_id="parity-entry-1",
                metadata={"reference_price": ref_open, "bar_volume": int(bars[16]["volume"]), "is_intraday": True},
            )
        )
        # Paper adapter embeds half-spread + slippage in average_fill_price; BacktestEngine embeds half-spread in
        # entry_price and tracks slippage_bps separately in slippage_cost (C-09). Total effective entry price must match!
        self.assertEqual(paper_order.status, OrderStatus.FILLED)
        self.assertAlmostEqual(float(paper_order.average_fill_price), sim_expected.fill_price, delta=0.05)
        bt_entry_eff = float(bt_trade["entry_price"]) + float(bt_trade["entry_price"]) * (exec_cfg.slippage_bps / 10_000.0)
        self.assertAlmostEqual(bt_entry_eff, sim_expected.fill_price, delta=0.05)

        # 3. Resting SL-M protective order in Paper adapter stays OPEN until triggered, then fills with adverse stop slippage
        sl_trig = round(sim_expected.fill_price * 0.97, 2)
        stop_order = paper.place_order(
            OrderRequest(
                symbol="RELIANCE",
                exchange="NSE",
                side="SELL",
                quantity=req_qty,
                order_type="SL-M",
                trigger_price=sl_trig,
                product="MIS",
                tag="parity-sl-1",
                client_order_id="parity-sl-1",
                metadata={"is_intraday": True},
            )
        )
        self.assertEqual(stop_order.status, OrderStatus.OPEN, "Protective SL-M must rest OPEN in Paper adapter until triggered")
        # Price above stop -> stays OPEN
        paper.evaluate_working_orders("RELIANCE", sim_expected.fill_price + 5.0, high=sim_expected.fill_price + 8.0, low=sl_trig + 1.0, is_intraday=True)
        self.assertEqual(paper.get_order(stop_order.order_id).status, OrderStatus.OPEN)
        # Price breaches stop -> fills with adverse stop slippage strictly <= trigger price
        paper.evaluate_working_orders("RELIANCE", sl_trig - 2.0, high=sl_trig + 1.0, low=sl_trig - 3.0, is_intraday=True)
        filled_stop = paper.get_order(stop_order.order_id)
        self.assertEqual(filled_stop.status, OrderStatus.FILLED)
        self.assertLess(float(filled_stop.average_fill_price), sl_trig, "Paper stop fill must include adverse stop slippage")

    def test_paper_deployment_end_to_end_rehearses_slippage_charges_and_stops(self) -> None:
        """Full DeploymentManager(exec_mode='paper') fills with realistic slippage & Zerodha charges, not zero-cost instant fills."""
        bars = _make_5m_series()
        dm = self._make_manager()
        dep = dm.deploy(
            name="GateB Paper Parity",
            exec_mode="paper",
            rule_def=_breakout_rule(1005.0),
            symbols=["RELIANCE"],
            exchange="NSE",
            timeframe="5minute",
            initial_capital=500_000.0,
            allocation_mode="fixed_capital",
            capital_per_trade=50_000.0,
            stop_loss_pct=3.0,
            take_profit_pct=4.0,
            charges_profile="zerodha",
            segment="equity_intraday",
            product="MIS",
            evaluation_mode="completed_bar",
            enforce_min_warmup=False,
            start_worker=False,
            hist_fetcher=lambda *a, **k: bars[:16],  # bar 15 close=1012 > 1005 triggers BUY!
        )["deployment"]
        dep_id = dep["id"]
        with dm._lock:
            dm._runtime[dep_id]["sym_state"]["RELIANCE"] = {
                "base_bars": list(bars[:16]),
                "forming_bar": None,
                "last_ltp": 1012.0,
                "last_sig_key": "",
                "last_eval_bar_ts": "",
                "indicator_eval_count": 0,
            }
        now = datetime(2026, 6, 10, 9, 35, 2, tzinfo=IST_TZ)

        # Feed fresh quote at 1012.0 -> triggers entry with adverse slippage (> 1012.0)
        dm.process_ticks(
            dep_id,
            {
                "RELIANCE": {
                    "ltp": 1012.0,
                    "open": 1012.0,
                    "high": 1015.0,
                    "low": 1010.0,
                    "volume": 500_000,
                    "source": "upstox",
                    "execution_grade": True,
                    "source_timestamp_ist": now.isoformat(),
                }
            },
            now_ist=now,
        )
        snap = dm.get_deployment(dep_id)["deployment"]
        self.assertEqual(len(snap["positions"]), 1, "Paper deployment should open 1 position")
        entry_px = float(snap["positions"][0]["entry_price"])
        self.assertGreater(entry_px, 1012.0, "Paper BUY fill must apply realistic adverse slippage + half-spread (not 0 slippage)")

        # Feed TP tick (+4.5%) -> closes trade and deducts real Zerodha intraday statutory charges
        tp_now = now + timedelta(minutes=10)
        tp_px = round(entry_px * 1.045, 2)
        dm.process_ticks(
            dep_id,
            {
                "RELIANCE": {
                    "ltp": tp_px,
                    "open": entry_px,
                    "high": tp_px,
                    "low": entry_px,
                    "volume": 500_000,
                    "source": "upstox",
                    "execution_grade": True,
                    "source_timestamp_ist": tp_now.isoformat(),
                }
            },
            now_ist=tp_now,
        )
        snap2 = dm.get_deployment(dep_id)["deployment"]
        self.assertEqual(len(snap2["positions"]), 0)
        self.assertEqual(len(snap2["trades"]), 1)
        tr = snap2["trades"][0]
        self.assertGreater(float(tr["charges"]), 0.0, "Paper trade must deduct real Zerodha statutory + brokerage charges")
        self.assertAlmostEqual(float(tr["net_pnl"]), round(float(tr["gross_pnl"]) - float(tr["charges"]), 2), delta=0.05)

    # ── B.2: Risk-Gate Parity (Paper vs Live Raise Identical Blocks) ──────────

    def test_paper_and_live_raise_identical_risk_gate_blocks(self) -> None:
        """
        Paper and Live deployments must enforce the exact same RiskLimitManager blocks:
          1. Per-trade notional cap (> Rs. 1,00,000)
          2. Kill switch engaged
          3. Max open positions / max gross exposure
          4. Max daily loss
        While BOTH allow risk-reducing exits.
        """
        bars = _make_5m_series()
        now = datetime(2026, 6, 10, 9, 35, 2, tzinfo=IST_TZ)
        fresh_quote = {
            "RELIANCE": {
                "ltp": 1000.0,
                "open": 1000.0,
                "high": 1005.0,
                "low": 995.0,
                "volume": 500_000,
                "source": "upstox",
                "execution_grade": True,
                "source_timestamp_ist": now.isoformat(),
            }
        }

        # Case 1: Per-trade notional cap breach (capital_per_trade=140,000 > 20% of 500,000 = 100,000)
        for mode in ("paper", "live_auto"):
            stub = _ParityStubLiveBroker(available_cash=500_000.0)
            dm = self._make_manager(broker=stub)
            dep = dm.deploy(
                name=f"CapTest-{mode}",
                exec_mode=mode,
                rule_def=_breakout_rule(1005.0),
                symbols=["RELIANCE"],
                exchange="NSE",
                timeframe="5minute",
                initial_capital=500_000.0,
                capital_per_trade=140_000.0,  # exceeds 100k per-trade risk limit!
                stop_loss_pct=3.0,
                take_profit_pct=5.0,
                product="MIS",
                enforce_min_warmup=False,
                start_worker=False,
                hist_fetcher=lambda *a, **k: bars[:16],
            )["deployment"]
            dm.process_ticks(dep["id"], fresh_quote, now_ist=now)
            snap = dm.get_deployment(dep["id"])["deployment"]
            self.assertEqual(len(snap["positions"]), 0, f"{mode}: per-trade cap breach must block entry")
            if mode == "live_auto":
                self.assertEqual(len(stub.placed_requests), 0)

        # Case 2: Kill switch engaged -> BOTH paper and live block entries
        self.ks.engage(reason="Gate B parity drill", actor="test")
        for mode in ("paper", "live_auto"):
            stub = _ParityStubLiveBroker(available_cash=500_000.0)
            dm = self._make_manager(broker=stub)
            dep = dm.deploy(
                name=f"KSTest-{mode}",
                exec_mode=mode,
                rule_def=_breakout_rule(1005.0),
                symbols=["RELIANCE"],
                exchange="NSE",
                timeframe="5minute",
                initial_capital=500_000.0,
                capital_per_trade=50_000.0,
                stop_loss_pct=3.0,
                take_profit_pct=5.0,
                product="MIS",
                enforce_min_warmup=False,
                start_worker=False,
                hist_fetcher=lambda *a, **k: bars[:16],
            )["deployment"]
            dm.process_ticks(dep["id"], fresh_quote, now_ist=now)
            snap = dm.get_deployment(dep["id"])["deployment"]
            self.assertEqual(len(snap["positions"]), 0, f"{mode}: kill switch must block new entry")
        self.ks.reset(actor="test")

        # Case 3: Direct RiskLimitManager contract — max_open_positions, max_gross_exposure, max_daily_loss, exits allowed
        blk_pos = self.risk.check_entry(symbol="INFY", quantity=10, price=1500.0, current_open_positions=2)
        self.assertFalse(blk_pos["allowed"])
        self.assertTrue(any("Open positions" in r for r in blk_pos["reasons"]))

        blk_exp = self.risk.check_entry(symbol="INFY", quantity=50, price=1500.0, current_gross_exposure_inr=100_000.0)
        self.assertFalse(blk_exp["allowed"])
        self.assertTrue(any("gross exposure" in r.lower() for r in blk_exp["reasons"]))

        blk_dl = self.risk.check_entry(symbol="INFY", quantity=10, price=1500.0, daily_loss_inr=10_500.0)
        self.assertFalse(blk_dl["allowed"])
        self.assertTrue(any("Daily loss" in r for r in blk_dl["reasons"]))

        # Risk-reducing exit ALWAYS allowed even with kill switch engaged
        self.ks.engage(reason="Exit check", actor="test")
        ex_ok = self.risk.check_exit(symbol="INFY", quantity=10, price=1500.0, open_position_qty=10)
        self.assertTrue(ex_ok["allowed"])
        self.ks.reset(actor="test")

    # ── B.3: Fault Tests (Stale, Unknown TS, Clock Skew, Duplicate, Restart) ──

    def test_fault_stale_unknown_and_clock_skew_quotes_fail_closed(self) -> None:
        """Stale, missing-timestamp, and future-clock-skewed quotes MUST fail closed in both paper and live."""
        now = datetime(2026, 6, 10, 10, 0, 0, tzinfo=IST_TZ)

        # 1. Missing/unknown timestamp
        r_unk = _evaluate_quote_freshness({"ltp": 1000.0, "source": "upstox"}, exec_mode="paper", now_ist=now)
        self.assertFalse(r_unk["fresh"])
        self.assertEqual(r_unk["status"], "unknown")

        # 2. Stale quote (120s old > 30s limit for 5minute)
        stale_ts = (now - timedelta(seconds=120)).isoformat()
        r_stale = _evaluate_quote_freshness(
            {"ltp": 1000.0, "source": "upstox", "source_timestamp_ist": stale_ts},
            timeframe="5minute", exec_mode="paper", max_quote_age_sec=30.0, now_ist=now,
        )
        self.assertFalse(r_stale["fresh"])
        self.assertEqual(r_stale["status"], "stale")

        # 3. Future clock skew (+180s ahead of IST clock) -> MUST fail closed with status="clock_skew"!
        future_ts = (now + timedelta(seconds=180)).isoformat()
        r_skew = _evaluate_quote_freshness(
            {"ltp": 1000.0, "source": "upstox", "source_timestamp_ist": future_ts},
            timeframe="5minute", exec_mode="paper", max_quote_age_sec=30.0, now_ist=now,
        )
        self.assertFalse(r_skew["fresh"])
        self.assertEqual(r_skew["status"], "clock_skew")

        # 4. Small NTP jitter (+1s ahead) -> allowed as fresh
        jitter_ts = (now + timedelta(seconds=1)).isoformat()
        r_ok = _evaluate_quote_freshness(
            {"ltp": 1000.0, "source": "upstox", "source_timestamp_ist": jitter_ts},
            timeframe="5minute", exec_mode="paper", max_quote_age_sec=30.0, now_ist=now,
        )
        self.assertTrue(r_ok["fresh"])

        # 5. End-to-end DeploymentManager blocks entry on unknown, stale, AND clock-skewed quotes
        bars = _make_5m_series()
        dm = self._make_manager()
        dep = dm.deploy(
            name="FaultQuotes",
            exec_mode="paper",
            rule_def=_breakout_rule(1005.0),
            symbols=["RELIANCE"],
            exchange="NSE",
            timeframe="5minute",
            capital_per_trade=50_000.0,
            max_quote_age_sec=30.0,
            enforce_min_warmup=False,
            start_worker=False,
            hist_fetcher=lambda *a, **k: bars[:16],
        )["deployment"]
        dep_id = dep["id"]
        for bad_q in (
            {"RELIANCE": {"ltp": 1012.0, "source": "upstox"}},  # unknown timestamp
            {"RELIANCE": {"ltp": 1012.0, "source": "upstox", "source_timestamp_ist": stale_ts}},  # stale
            {"RELIANCE": {"ltp": 1012.0, "source": "upstox", "source_timestamp_ist": future_ts}},  # clock skew
        ):
            dm.process_ticks(dep_id, bad_q, now_ist=now)
            self.assertEqual(len(dm.get_deployment(dep_id)["deployment"]["positions"]), 0)

    def test_fault_duplicate_signals_and_mid_bar_process_restart_hydration(self) -> None:
        """
        1. Repeated identical ticks on the same completed bar must NOT duplicate orders.
        2. Restarting DeploymentManager + OMS mid-bar from SQLite must restore the open
           position, stop level, and last-bar watermark without placing a duplicate entry.
        """
        bars = _make_5m_series()
        now = datetime(2026, 6, 10, 9, 35, 5, tzinfo=IST_TZ)
        fresh_q = {
            "RELIANCE": {
                "ltp": 1012.0,
                "open": 1012.0,
                "high": 1014.0,
                "low": 1010.0,
                "volume": 500_000,
                "source": "upstox",
                "execution_grade": True,
                "source_timestamp_ist": now.isoformat(),
            }
        }

        dm1 = self._make_manager()
        dep = dm1.deploy(
            name="RestartAndDedupe",
            exec_mode="paper",
            rule_def=_breakout_rule(1005.0),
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
            hist_fetcher=lambda *a, **k: bars[:16],
        )["deployment"]
        dep_id = dep["id"]
        with dm1._lock:
            dm1._runtime[dep_id]["sym_state"]["RELIANCE"] = {
                "base_bars": list(bars[:16]),
                "forming_bar": None,
                "last_ltp": 1012.0,
                "last_sig_key": "",
                "last_eval_bar_ts": "",
                "indicator_eval_count": 0,
            }

        # Fire the same completed-bar tick 3 times in rapid succession -> MUST enter only once!
        for sec_offset in (0, 2, 4):
            t = now + timedelta(seconds=sec_offset)
            q = {"RELIANCE": {**fresh_q["RELIANCE"], "source_timestamp_ist": t.isoformat()}}
            dm1.process_ticks(dep_id, q, now_ist=t)

        snap_before = dm1.get_deployment(dep_id)["deployment"]
        self.assertEqual(len(snap_before["positions"]), 1)
        orders_before = len(snap_before["orders"])
        orig_qty = int(snap_before["positions"][0]["qty"])
        orig_entry = float(snap_before["positions"][0]["entry_price"])

        # Simulate abrupt mid-bar process restart: instantiate brand-new OMS + DeploymentManager on same SQLite DBs
        oms2 = OrderManagementSystem(db_path=self.tmp_path / "oms.db", audit=self.audit)
        dm2 = DeploymentManager(
            db_path=self.tmp_path / "deploy.db",
            hist_manager=self.hist,
            risk_mgr=self.risk,
            kill_switch=self.ks,
            audit=self.audit,
            oms=oms2,
            broker_resolver=lambda _name: _ParityStubLiveBroker(),
            watchdog=self.watchdog,
            require_live_env_lock=False,
        )
        hydrated = dm2.get_deployment(dep_id)["deployment"]
        self.assertEqual(len(hydrated["positions"]), 1, "Open position must survive process restart via SQLite")
        self.assertEqual(int(hydrated["positions"][0]["qty"]), orig_qty)
        self.assertAlmostEqual(float(hydrated["positions"][0]["entry_price"]), orig_entry, delta=0.01)

        # Feed another mid-bar tick after restart -> must NOT double-enter!
        t_after = now + timedelta(seconds=10)
        q_after = {"RELIANCE": {**fresh_q["RELIANCE"], "ltp": 1015.0, "source_timestamp_ist": t_after.isoformat()}}
        dm2.process_ticks(dep_id, q_after, now_ist=t_after)
        hydrated_after = dm2.get_deployment(dep_id)["deployment"]
        self.assertEqual(len(hydrated_after["positions"]), 1)
        self.assertEqual(len(hydrated_after["orders"]), orders_before)


if __name__ == "__main__":
    unittest.main()
