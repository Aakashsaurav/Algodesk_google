from __future__ import annotations

import random
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from backtest.base import BacktestStrategy
from backtest.engine import BacktestEngine
from backtest.metrics import (
    compute_daily_weekday_summary,
    compute_sharpe_metrics,
    compute_trade_summary_stats,
    downsample_curve_preserving_extrema,
)
from backtest.portfolio import PortfolioBacktestEngine
from backtest.registry import StrategyRegistry
from broker.base import (
    AccountBalance,
    AmbiguousSubmissionError,
    BrokerBase,
    BrokerCapabilities,
    BrokerOrder,
    BrokerPosition,
    OrderRejectedError,
    OrderRequest,
    OrderStatus,
    TransientBrokerError,
)
from charges.calculator import ChargesEngine
from core.historical import HistoricalDataManager
from core.instruments import InstrumentIndex, InstrumentRecord
from execution.oms import OrderManagementSystem
from options.payoff import analyze_options_strategy, resolve_option_lot_size
from screener.universes import UniverseResolver


def _make_daily_bars(
    start: date,
    ohlc_rows: List[tuple[float, float, float, float]],
    volume: int = 1_000_000,
) -> List[Dict[str, Any]]:
    bars: List[Dict[str, Any]] = []
    cur = start
    for o, h, l, c in ohlc_rows:
        while cur.weekday() >= 5:
            cur += timedelta(days=1)
        bars.append(
            {
                "ts_ist": f"{cur.isoformat()}T09:15:00+05:30",
                "timestamp": f"{cur.isoformat()}T09:15:00+05:30",
                "trade_date": cur.isoformat(),
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
                "volume": int(volume),
                "oi": 0,
            }
        )
        cur += timedelta(days=1)
    return bars


class _FixedIndexStrategy(BacktestStrategy):
    """Deterministic strategy emitting BUY/SELL entry or exit signals at exact bar indices."""

    params = []

    def __init__(
        self,
        buy_indices: List[int],
        sell_indices: List[int],
        *,
        sid: str = "fixed_idx",
        entry_mode: str = "LONG",
    ) -> None:
        self.id = sid
        self.name = f"Fixed Index ({sid})"
        self.description = "Deterministic signal generator for audit tests."
        self._buys = set(buy_indices)
        self._sells = set(sell_indices)
        self._entry_mode = entry_mode

    def prepare(self, candles: List[Dict[str, Any]], params: Dict[str, Any], toolkit: Any) -> None:
        return None

    def signal_at(self, index: int, bar: Dict[str, Any]) -> tuple[bool, bool]:
        return (index in self._buys, index in self._sells)

    def signal_direction_at(self, index: int, bar: Dict[str, Any]) -> tuple[Optional[str], bool]:
        if self._entry_mode == "SHORT":
            return ("SELL" if index in self._sells else None, index in self._buys)
        return ("BUY" if index in self._buys else None, index in self._sells)


class _TestStrategyRegistry(StrategyRegistry):
    def __init__(self) -> None:
        super().__init__()
        self._instances: Dict[str, BacktestStrategy] = {}

    def register(self, strat: BacktestStrategy) -> None:
        self._instances[strat.id.lower()] = strat

    def create(self, strategy_id: str) -> BacktestStrategy:
        key = (strategy_id or "").strip().lower()
        if key in self._instances:
            return self._instances[key]
        return super().create(strategy_id)


class _ThreadSafeFakeBroker(BrokerBase):
    """Thread-safe simulated broker supporting failure injection and cancel/fill races."""

    name = "fake_live"
    display_name = "Fake Live Broker"

    def __init__(self, *, fail_mode: Optional[str] = None) -> None:
        super().__init__()
        self._lock = threading.RLock()
        self._fail_mode = fail_mode
        self._seq = 0
        self._orders: Dict[str, BrokerOrder] = {}
        self.placed_count = 0
        self.cancelled_count = 0

    def connect(self) -> bool:
        return True

    def capabilities(self) -> BrokerCapabilities:
        return BrokerCapabilities(
            broker=self.name,
            supports_live_orders=True,
            supports_historical=False,
            supports_websocket=False,
            supports_modify_order=True,
            supports_cancel_order=True,
            supports_gtt=False,
            supports_market_protection=True,
        )

    def set_fail_mode(self, mode: Optional[str]) -> None:
        with self._lock:
            self._fail_mode = mode

    def place_order(self, req: OrderRequest) -> BrokerOrder:
        with self._lock:
            mode = self._fail_mode
            if mode == "transient":
                raise TransientBrokerError("Simulated broker HTTP 503 timeout")
            if mode == "rejected":
                raise OrderRejectedError("Simulated RMS margin rejection")
            if mode == "ambiguous":
                self._seq += 1
                oid = f"BRK-{self._seq:05d}"
                # Broker actually accepted it despite network timeout
                self._orders[oid] = BrokerOrder(
                    order_id=oid,
                    request=req,
                    status=OrderStatus.FILLED,
                    filled_quantity=req.quantity,
                    average_fill_price=req.price or 100.0,
                )
                raise AmbiguousSubmissionError("Simulated socket read timeout after POST")

            self._seq += 1
            oid = f"BRK-{self._seq:05d}"
            self.placed_count += 1
            if mode == "partial":
                filled = max(1, req.quantity // 2)
                status = OrderStatus.PARTIALLY_FILLED
            elif mode == "open":
                filled = 0
                status = OrderStatus.OPEN
            else:
                filled = req.quantity
                status = OrderStatus.FILLED
            bo = BrokerOrder(
                order_id=oid,
                request=req,
                status=status,
                filled_quantity=filled,
                average_fill_price=req.price or 100.0 if filled > 0 else 0.0,
            )
            self._orders[oid] = bo
            return bo

    def cancel_order(self, broker_order_id: str) -> bool:
        with self._lock:
            bo = self._orders.get(broker_order_id)
            if not bo:
                return False
            if self._fail_mode == "cancel_races_fill":
                # Simulate exchange filling the order right as cancel arrives
                bo.filled_quantity = bo.request.quantity
                bo.average_fill_price = bo.average_fill_price or 101.5
                bo.status = OrderStatus.FILLED
                return False
            if bo.status in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED, OrderStatus.SUBMITTED):
                bo.status = OrderStatus.CANCELLED
                self.cancelled_count += 1
                return True
            return False

    def get_orders(self) -> List[BrokerOrder]:
        with self._lock:
            return list(self._orders.values())

    def get_order_status(self, broker_order_id: str) -> Optional[BrokerOrder]:
        with self._lock:
            return self._orders.get(broker_order_id)

    def get_positions(self) -> List[BrokerPosition]:
        return []

    def get_balance(self) -> AccountBalance:
        return AccountBalance(available_cash=1_000_000.0, used_margin=0.0, net_equity=1_000_000.0)


class TestC08IntrabarTrailingOrdering(unittest.TestCase):
    """C-08: Non-step trailing SL must evaluate against previous bar's extreme before updating."""

    def test_backtest_engine_long_and_short_trailing_stop_uses_prev_extreme(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hist = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            reg = _TestStrategyRegistry()
            # Entry signal at bar 0 -> enters at bar 1 open = 100.0 (initial extreme = 100.0)
            # Bar 2: high = 120.0, low = 109.0, close = 115.0
            # With trailing_sl_pct = 5%:
            #   - Buggy same-bar order: extreme=120 -> tsl=114 -> low 109 <= 114 -> STOPPED OUT on bar 2!
            #   - Fixed prev-bar order: prev extreme=101 -> tsl=95.95 -> low 109 > 95.95 -> NOT stopped on bar 2!
            #   - After bar 2 closes, extreme updates to 120 -> bar 3 tsl=114 -> bar 3 low=112 <= 114 -> exits on bar 3!
            long_rows = [
                (100.0, 100.5, 99.5, 100.0),   # bar 0: BUY signal
                (100.0, 101.0, 99.5, 100.5),   # bar 1: fill LONG @ 100.0, extreme becomes 101.0
                (101.0, 120.0, 109.0, 115.0),  # bar 2: big range; must NOT stop out using bar 2's own high=120
                (115.0, 116.0, 112.0, 113.0),  # bar 3: prev extreme=120 -> TSL=114 -> low 112 triggers TSL here!
            ] + [(113.0, 114.0, 112.0, 113.5)] * 14
            long_bars = _make_daily_bars(date(2025, 1, 1), long_rows)
            reg.register(_FixedIndexStrategy([0], [], sid="c08_long"))
            eng = BacktestEngine(hist_manager=hist, registry=reg)
            res = eng.run(
                symbol="TESTLONG",
                strategy="c08_long",
                timeframe="1day",
                from_date="2025-01-01",
                to_date="2025-02-15",
                side="LONG",
                stop_loss_pct=15.0,
                take_profit_pct=50.0,
                trailing_sl_pct=5.0,
                execution_profile="ideal",
                slippage_bps=0.0,
                spread_bps=0.0,
                charges_profile="zero",
                enforce_min_warmup=False,
                fetcher=lambda *a, **kw: long_bars,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["trades"]), 1)
            trade = res["trades"][0]
            self.assertTrue(trade["exit_reason"].startswith("TRAILING_SL"), trade["exit_reason"])
            # Must exit on bar 3 (index 3), NOT bar 2!
            self.assertEqual(trade["exit_date"][:10], long_bars[3]["trade_date"])
            self.assertIn("previous", res["execution_assumptions"]["trailing_stop_extreme_rule"].lower())

            # Mirror test for SHORT:
            short_rows = [
                (100.0, 100.5, 99.5, 100.0),  # bar 0: SELL signal
                (100.0, 100.5, 99.0, 99.5),   # bar 1: fill SHORT @ 100.0, extreme low becomes 99.0
                (99.5, 91.0, 80.0, 85.0),     # bar 2: low=80, high=91; prev extreme=99 -> TSL=103.95 -> NOT stopped on bar 2
                (85.0, 86.0, 83.0, 85.5),     # bar 3: prev extreme=80 -> TSL=84.0 -> high=86 triggers TSL!
            ] + [(85.5, 86.0, 84.0, 85.0)] * 14
            short_bars = _make_daily_bars(date(2025, 1, 1), short_rows)
            reg.register(_FixedIndexStrategy([], [0], sid="c08_short", entry_mode="SHORT"))
            res_s = eng.run(
                symbol="TESTSHORT",
                strategy="c08_short",
                timeframe="1day",
                from_date="2025-01-01",
                to_date="2025-02-15",
                side="SHORT",
                short_intraday_only=False,
                stop_loss_pct=15.0,
                take_profit_pct=50.0,
                trailing_sl_pct=5.0,
                execution_profile="ideal",
                slippage_bps=0.0,
                spread_bps=0.0,
                charges_profile="zero",
                enforce_min_warmup=False,
                fetcher=lambda *a, **kw: short_bars,
            )
            self.assertTrue(res_s["ok"])
            self.assertEqual(len(res_s["trades"]), 1)
            self.assertTrue(res_s["trades"][0]["exit_reason"].startswith("TRAILING_SL"), res_s["trades"][0]["exit_reason"])
            self.assertEqual(res_s["trades"][0]["exit_date"][:10], short_bars[3]["trade_date"])

    def test_portfolio_engine_trailing_stop_uses_prev_extreme(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hist = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            reg = _TestStrategyRegistry()
            reg.register(_FixedIndexStrategy([0], [], sid="c08_port"))
            rows = [
                (100.0, 100.5, 99.5, 100.0),
                (100.0, 101.0, 99.5, 100.5),
                (101.0, 120.0, 109.0, 115.0),
                (115.0, 116.0, 112.0, 113.0),
            ] + [(113.0, 114.0, 112.0, 113.5)] * 14
            bars = _make_daily_bars(date(2025, 1, 1), rows)
            peng = PortfolioBacktestEngine(hist_manager=hist, registry=reg, runs_file=Path(tmpdir) / "runs.json")
            res = peng.run(
                mode="portfolio",
                symbols=["TESTLONG"],
                strategy="c08_port",
                timeframe="1day",
                from_date="2025-01-01",
                to_date="2025-02-15",
                side="LONG",
                stop_loss_pct=15.0,
                take_profit_pct=50.0,
                trailing_sl_pct=5.0,
                execution_profile="ideal",
                slippage_bps=0.0,
                spread_bps=0.0,
                charges_profile="zero",
                enforce_min_warmup=False,
                persist_run=False,
                fetcher=lambda *a, **kw: bars,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["trades"]), 1)
            self.assertTrue(res["trades"][0]["exit_reason"].startswith("TRAILING_SL"), res["trades"][0]["exit_reason"])
            self.assertEqual(res["trades"][0]["exit_date"][:10], bars[3]["trade_date"])
            self.assertIn("previous", res["execution_assumptions"]["trailing_stop_extreme_rule"].lower())


class TestC09ChargesSeparationAndIPFT(unittest.TestCase):
    """C-09: NSE IPFT + clearing charges + strict separation of statutory_and_brokerage vs slippage."""

    def test_zerodha_nse_ipft_clearing_and_slippage_separation(self) -> None:
        ce = ChargesEngine()
        # Golden Zerodha NSE Equity Intraday: 240 qty @ 500 buy, 510 sell (turnover = 242,400)
        cfg = ce.resolve_config(
            profile="zerodha",
            segment="equity_intraday",
            exchange="NSE",
            overrides={"slippage_bps": 10.0, "clearing_pct": 0.00001},
        )
        rt = ce.calculate_round_trip(entry_price=500.0, exit_price=510.0, quantity=240, cfg=cfg, direction="LONG")
        total = rt["charges"]
        # Expected buy turnover = 120,000; sell turnover = 122,400; total = 242,400
        self.assertAlmostEqual(total["turnover"], 242400.0, places=2)
        # NSE IPFT EQ = 0.000001 * 242,400 = 0.2424 -> ~0.24
        self.assertAlmostEqual(total["ipft"], 0.24, places=2)
        # Clearing = 0.00001 * 242,400 = 2.424 -> ~2.42
        self.assertAlmostEqual(total["clearing_charges"], 2.42, places=2)
        # Slippage = 10 bps on buy (120) + 10 bps on sell (122.40) = 242.40
        self.assertAlmostEqual(total["slippage_cost"], 242.40, places=2)
        # Critical C-09 invariant: total_charges == statutory_and_brokerage (EXCLUDES slippage)
        self.assertAlmostEqual(total["total_charges"], total["statutory_and_brokerage"], places=4)
        self.assertAlmostEqual(
            total["total_cost_including_slippage"],
            round(total["statutory_and_brokerage"] + total["slippage_cost"], 2),
            places=2,
        )
        self.assertGreater(total["total_cost_including_slippage"], total["total_charges"] + 200.0)

        # BSE IPFT must be 0.0
        cfg_bse = ce.resolve_config(profile="upstox", segment="equity_delivery", exchange="BSE")
        rt_bse = ce.calculate_round_trip(entry_price=1000.0, exit_price=1050.0, quantity=100, cfg=cfg_bse)
        self.assertEqual(rt_bse["charges"]["ipft"], 0.0)
        # NSE Options IPFT = 0.000005 (₹50 per crore)
        cfg_opt = ce.resolve_config(profile="zerodha", segment="equity_options", exchange="NSE")
        rt_opt = ce.calculate_round_trip(entry_price=100.0, exit_price=120.0, quantity=1000, cfg=cfg_opt)
        # Turnover = 220,000 -> IPFT = 1.10
        self.assertAlmostEqual(rt_opt["charges"]["ipft"], 1.10, places=2)


class TestC10CanonicalMetrics(unittest.TestCase):
    """C-10: Canonical metrics suppression thresholds, infinite PF, Muhurat Saturday, and extrema downsampling."""

    def test_sharpe_and_sortino_suppression_thresholds(self) -> None:
        # 40 trading days (<60) -> suppressed even with 35 trades
        curve_40 = [
            {"date": (date(2025, 1, 1) + timedelta(days=i)).isoformat(), "equity": 100000.0 + i * 200.0 + (50.0 if i % 2 else -30.0)}
            for i in range(40)
        ]
        s40 = compute_sharpe_metrics(curve_40, 100000.0, "1day", trades_count=35)
        self.assertTrue(s40["sharpe_suppressed"])
        self.assertIsNone(s40["sharpe_ratio"])
        self.assertIsNone(s40["sortino_ratio"])

        # 80 trading days (>=60) but only 15 trades (<30) -> suppressed!
        curve_80 = [
            {"date": (date(2025, 1, 1) + timedelta(days=i)).isoformat(), "equity": 100000.0 + i * 150.0 + (80.0 if i % 2 else -50.0)}
            for i in range(80)
        ]
        s80_low_trades = compute_sharpe_metrics(curve_80, 100000.0, "1day", trades_count=15)
        self.assertTrue(s80_low_trades["sharpe_suppressed"])
        self.assertIsNone(s80_low_trades["sharpe_ratio"])
        self.assertIsNone(s80_low_trades["sortino_ratio"])

        # 80 trading days (>=60) AND 35 trades (>=30) -> computed!
        s80_ok = compute_sharpe_metrics(curve_80, 100000.0, "1day", trades_count=35)
        self.assertFalse(s80_ok["sharpe_suppressed"])
        self.assertIsNotNone(s80_ok["sharpe_ratio"])
        self.assertIsNotNone(s80_ok["sortino_ratio"])

    def test_profit_factor_infinite_and_muhurat_saturday_and_extrema_downsample(self) -> None:
        # Winning-only trades: profit_factor must be None + infinite=True + display="∞" (NEVER 99.0)
        wins_only = [
            {"pnl": 1500.0, "gross_pnl": 1550.0},
            {"pnl": 2200.0, "gross_pnl": 2250.0},
        ]
        st = compute_trade_summary_stats(wins_only, initial_capital=100000.0)
        self.assertIsNone(st["profit_factor"])
        self.assertTrue(st["profit_factor_infinite"])
        self.assertEqual(st["profit_factor_display"], "∞")
        self.assertNotEqual(st["profit_factor"], 99.0)

        # Saturday Muhurat trading session (2025-11-01 is a Saturday)
        curve_sat = [
            {"date": "2025-10-31", "equity": 100000.0},  # Friday
            {"date": "2025-11-01", "equity": 102000.0},  # Saturday Muhurat (+2%)
            {"date": "2025-11-03", "equity": 101000.0},  # Monday
        ]
        wd = compute_daily_weekday_summary(curve_sat, 100000.0)
        days_present = {row["day"]: row for row in wd}
        self.assertIn("Saturday", days_present)
        self.assertEqual(days_present["Saturday"]["count"], 1)
        self.assertAlmostEqual(days_present["Saturday"]["avg"], 2.0, places=2)

        # Downsampling must preserve exact peak & max-DD trough even when 600 points -> 50 points
        raw_curve: List[Dict[str, Any]] = []
        for i in range(600):
            eq = 100000.0 + i * 10.0
            if i == 237:
                eq = 150000.0  # Sharp peak
            elif i == 241:
                eq = 90000.0   # Sharp 40% trough
            raw_curve.append({"date": f"2025-01-01T{i:04d}", "equity": eq, "drawdown_pct": 0.0})
        ds = downsample_curve_preserving_extrema(raw_curve, max_points=50, initial_capital=100000.0)
        equities = [p["equity"] for p in ds]
        self.assertIn(150000.0, equities)
        self.assertIn(90000.0, equities)


class TestC11PointInTimeUniverses(unittest.TestCase):
    """C-11: Point-in-time constituent snapshots, rebalance gating, and survivorship labeling."""

    def test_niftyhistory_sync_and_portfolio_rebalance_gating(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "snapshots.db"
            resolver = UniverseResolver(snapshots_db_path=db_path)

            # Mock niftyhistory /api/archive response:
            # - Nifty500 has full inception list (>= 40 symbols) + rebalance -> forward replay
            # - Nifty50 has rebalance only -> backward reconstruction from current constituents
            inception_500 = ", ".join(["ALPHA", "BETA"] + [f"N500S{i:02d}" for i in range(45)])
            fake_archive = {
                "events": [
                    {"index": "Nifty500", "date": "2024-01-01", "inclusions": inception_500, "exclusions": ""},
                    {"index": "Nifty500", "date": "2024-06-01", "inclusions": "GAMMA", "exclusions": "ALPHA"},
                    {"index": "Nifty50", "date": "2025-01-08", "inclusions": "NEWCO", "exclusions": "OLDCO"},
                ]
            }
            sync_res = resolver.sync_historical_snapshots_from_niftyhistory(
                indices=["Nifty500", "Nifty50"],
                current_constituents_override={"NIFTY_50": ["CORECO", "NEWCO"]},
                fetcher=lambda _url: fake_archive,
            )
            self.assertTrue(sync_res["ok"])
            self.assertGreaterEqual(sync_res["total_snapshots_saved"], 4)

            # Verify point-in-time resolution before and after 2025-01-08 rebalance for NIFTY_50
            pre = resolver.resolve_universe_as_of("NIFTY_50", as_of_date="2025-01-03")
            post = resolver.resolve_universe_as_of("NIFTY_50", as_of_date="2025-01-10")
            self.assertEqual(set(pre["symbols"]), {"CORECO", "OLDCO"})
            self.assertEqual(set(post["symbols"]), {"CORECO", "NEWCO"})

            sched = resolver.get_universe_schedule("NIFTY_50", "2025-01-01", "2025-01-31")
            self.assertTrue(sched["point_in_time"])
            self.assertGreaterEqual(len(sched["snapshots"]), 2)

            # Run PortfolioBacktestEngine across the 2025-01-08 rebalance date:
            # Signals fire on bar 0 (2025-01-01 -> entry 2025-01-02: OLDCO allowed, NEWCO blocked!)
            # and bar 6 (2025-01-09 -> entry 2025-01-10: OLDCO blocked, NEWCO allowed!)
            hist = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            reg = _TestStrategyRegistry()
            reg.register(_FixedIndexStrategy([0, 6], [2, 9], sid="c11_rebal"))
            ohlc = [(100.0 + i, 101.0 + i, 99.0 + i, 100.5 + i) for i in range(18)]
            bars = _make_daily_bars(date(2025, 1, 1), ohlc)
            peng = PortfolioBacktestEngine(
                hist_manager=hist,
                registry=reg,
                runs_file=Path(tmpdir) / "runs.json",
            )
            with patch("backtest.portfolio.universe_resolver", resolver):
                res = peng.run(
                    mode="portfolio",
                    universe="NIFTY_50",
                    strategy="c11_rebal",
                    timeframe="1day",
                    from_date="2025-01-01",
                    to_date="2025-02-15",
                    side="LONG",
                    stop_loss_pct=20.0,
                    take_profit_pct=50.0,
                    execution_profile="ideal",
                    slippage_bps=0.0,
                    spread_bps=0.0,
                    charges_profile="zero",
                    enforce_min_warmup=False,
                    persist_run=False,
                    fetcher=lambda *a, **kw: bars,
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["survivorship_status"], "point_in_time_verified")
            self.assertTrue(res["universe_point_in_time"])
            self.assertGreaterEqual(res["survivorship_gated_entries"], 2)
            # OLDCO must only enter before 2025-01-08; NEWCO must only enter on/after 2025-01-08!
            for tr in res["trades"]:
                if tr["symbol"] == "OLDCO":
                    self.assertLess(tr["entry_date"][:10], "2025-01-08")
                elif tr["symbol"] == "NEWCO":
                    self.assertGreaterEqual(tr["entry_date"][:10], "2025-01-08")

            # Custom un-snapshotted run must be labeled Survivor-Biased!
            res_custom = peng.run(
                mode="portfolio",
                symbols=["CORECO", "NEWCO"],
                strategy="c11_rebal",
                timeframe="1day",
                from_date="2025-01-01",
                to_date="2025-02-15",
                side="LONG",
                execution_profile="ideal",
                slippage_bps=0.0,
                spread_bps=0.0,
                charges_profile="zero",
                enforce_min_warmup=False,
                persist_run=False,
                fetcher=lambda *a, **kw: bars,
            )
            self.assertEqual(res_custom["survivorship_status"], "survivor_biased")
            self.assertIn("Survivor-Biased", res_custom["survivorship_label"])


class TestC12FnOAndOptionsHardening(unittest.TestCase):
    """C-12: Fail-closed derivative lot sizing, futures SPAN+Exposure margin, expiry & roll, and Options Builder."""

    def test_derivative_missing_lot_size_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hist = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            reg = _TestStrategyRegistry()
            reg.register(_FixedIndexStrategy([0], [3], sid="c12_fut"))
            bars = _make_daily_bars(date(2025, 1, 1), [(24000.0, 24100.0, 23900.0, 24050.0)] * 18)
            eng = BacktestEngine(hist_manager=hist, registry=reg)
            # Mock empty instrument index so derivative lookup fails closed (never silent lot_size=1)
            empty_idx = InstrumentIndex(db_path=Path(tmpdir) / "empty_inst.db")
            with patch("core.instruments.instrument_index", empty_idx):
                with self.assertRaises(ValueError) as ctx:
                    eng.run(
                        symbol="UNKNOWNFUT25JANFUT",
                        exchange="NFO",
                        instrument_type="FUT",
                        segment="equity_futures",
                        strategy="c12_fut",
                        timeframe="1day",
                        from_date="2025-01-01",
                        to_date="2025-02-15",
                        enforce_min_warmup=False,
                        fetcher=lambda *a, **kw: bars,
                    )
                self.assertIn("lot size", str(ctx.exception).lower())

                with self.assertRaises(ValueError):
                    resolve_option_lot_size("UNKNOWNUNDERLYING", require_instrument_master=True)

    def test_futures_span_exposure_margin_expiry_and_continuous_roll(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hist = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            reg = _TestStrategyRegistry()
            reg.register(_FixedIndexStrategy([0], [], sid="c12_roll"))
            # 16 daily bars starting 2025-01-08:
            # bar 0=Jan08, bar 1=Jan09 (entry), ..., 2025-01-16 (explicit roll date), ..., 2025-01-29
            rows = [(20000.0 + i * 50.0, 20100.0 + i * 50.0, 19950.0 + i * 50.0, 20050.0 + i * 50.0) for i in range(16)]
            bars = _make_daily_bars(date(2025, 1, 8), rows)
            roll_day = bars[5]["trade_date"]
            expiry_day = bars[-2]["trade_date"]

            inst_idx = InstrumentIndex(db_path=Path(tmpdir) / "inst.db")
            inst_idx.upsert_records(
                "upstox",
                [
                    InstrumentRecord(
                        broker_id="upstox",
                        exchange="NFO",
                        segment="NSE_FO",
                        trading_symbol="NIFTY25JANFUT",
                        asset_symbol="NIFTY",
                        name="NIFTY JAN FUT",
                        instrument_type="FUT",
                        instrument_key="NSE_FO|NIFTY25JANFUT",
                        instrument_token="999001",
                        expiry=expiry_day,
                        strike=0.0,
                        lot_size=75,
                        tick_size=0.05,
                    )
                ],
            )
            eng = BacktestEngine(hist_manager=hist, registry=reg)
            with patch("core.instruments.instrument_index", inst_idx):
                # 1 lot notional = 75 * 20,050 = ₹15,03,750, but SPAN+Exposure margin (18.5%) = ₹2,78,194
                # With initial_capital=₹4,00,000, equity-notional sizing could buy 0 lots,
                # whereas SPAN+Exposure futures margin correctly allows 1 lot (qty=75)!
                res = eng.run(
                    symbol="NIFTY25JANFUT",
                    exchange="NFO",
                    instrument_type="FUT",
                    segment="equity_futures",
                    strategy="c12_roll",
                    timeframe="1day",
                    from_date="2025-01-01",
                    to_date="2025-02-15",
                    initial_capital=400000.0,
                    stop_loss_pct=15.0,
                    take_profit_pct=50.0,
                    execution_profile="ideal",
                    slippage_bps=0.0,
                    spread_bps=0.0,
                    charges_profile="zero",
                    futures_span_margin_pct=15.0,
                    futures_exposure_margin_pct=3.5,
                    roll_rule="explicit_dates",
                    roll_dates=[roll_day],
                    roll_cost_bps=10.0,
                    enforce_min_warmup=False,
                    fetcher=lambda *a, **kw: bars,
                )
            self.assertTrue(res["ok"])
            # Leg 1 rolls on roll_day (CONTINUOUS_ROLL_EXIT), Leg 2 settles on expiry_day (EXPIRY_SETTLEMENT)
            self.assertEqual(len(res["trades"]), 2)
            self.assertEqual(res["trades"][0]["qty"], 75)
            self.assertEqual(res["trades"][0]["exit_reason"], "CONTINUOUS_ROLL_EXIT")
            self.assertTrue(res["trades"][1]["exit_reason"].startswith("EXPIRY_SETTLEMENT"), res["trades"][1]["exit_reason"])
            # Continuous roll event must be recorded and roll cost > 0 deducted
            self.assertEqual(len(res["roll_events"]), 1)
            self.assertEqual(res["roll_events"][0]["date"], roll_day)
            self.assertGreater(res["roll_events"][0]["roll_cost_inr"], 0.0)
            self.assertEqual(res["fno_margin_model"]["roll_events_count"], 1)
            self.assertAlmostEqual(res["fno_margin_model"]["total_margin_pct"], 18.5, places=2)

    def test_options_iron_condor_margin_spread_exercise_stt_and_physical_delivery(self) -> None:
        # NIFTY Iron Condor (1 lot = 75): Sell 24200 CE / Buy 24400 CE / Sell 23800 PE / Buy 23600 PE
        # Width = 200 pts -> max gross risk = 200 * 75 = ₹15,000.
        # Realistic hedged SPAN+Exposure margin should be ~₹40k–₹55k (NOT ₹1.72L!).
        condor = analyze_options_strategy(
            spot=24000.0,
            underlying="NIFTY",
            dte_days=7.0,
            legs=[
                {"option_type": "CE", "side": "SELL", "strike": 24200, "premium": 95.0, "lots": 1, "lot_size": 75, "iv": 0.14},
                {"option_type": "CE", "side": "BUY", "strike": 24400, "premium": 35.0, "lots": 1, "lot_size": 75, "iv": 0.14},
                {"option_type": "PE", "side": "SELL", "strike": 23800, "premium": 90.0, "lots": 1, "lot_size": 75, "iv": 0.14},
                {"option_type": "PE", "side": "BUY", "strike": 23600, "premium": 30.0, "lots": 1, "lot_size": 75, "iv": 0.14},
            ],
            option_spread_bps=30.0,
        )
        self.assertTrue(condor["ok"])
        margin = condor["estimated_margin_inr"]
        self.assertGreater(margin, 20000.0)
        self.assertLess(margin, 65000.0)  # Fixes the old ₹1.72L double-counted wing margin bug
        self.assertGreater(condor["estimated_spread_cost_inr"], 0.0)
        self.assertFalse(condor["is_stock_option"])
        self.assertIsNone(condor["physical_settlement_warning"])

        # Deep ITM Long Stock Option (RELIANCE): must compute 0.15% ITM exercise STT & emit physical delivery warning
        stock_opt = analyze_options_strategy(
            spot=1400.0,
            underlying="RELIANCE",
            dte_days=5.0,
            legs=[
                {"option_type": "CE", "side": "BUY", "strike": 1300, "premium": 115.0, "lots": 1, "lot_size": 500, "iv": 0.25},
            ],
            model_exercise_stt=True,
        )
        self.assertTrue(stock_opt["ok"])
        self.assertTrue(stock_opt["is_stock_option"])
        self.assertTrue(stock_opt["physical_settlement_required"])
        self.assertIsNotNone(stock_opt["physical_settlement_warning"])
        # Intrinsic value = (1400 - 1300) * 500 = ₹50,000; 0.15% STT = ₹75.00
        self.assertAlmostEqual(stock_opt["estimated_itm_exercise_stt_at_spot_inr"], 75.0, places=2)


class TestC13GoldenPropertyConcurrencyFailureAndCI(unittest.TestCase):
    """C-13: Hand-computed golden ledger, randomized accounting conservation, OMS concurrency, failure injection, CI sanity."""

    def test_golden_hand_computed_three_trade_ledger(self) -> None:
        """Verify exact hand-calculated 3-trade accounting to ₹0.02 precision."""
        with tempfile.TemporaryDirectory() as tmpdir:
            hist = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            reg = _TestStrategyRegistry()
            # Trade 1: signal bar 0 -> enter bar 1 open=100, exit signal bar 2 -> exit bar 3 open=110 (+10%)
            # Trade 2: signal bar 4 -> enter bar 5 open=100, exit signal bar 6 -> exit bar 7 open=95  (-5%)
            # Trade 3: signal bar 8 -> enter bar 9 open=100, exit signal bar 10 -> exit bar 11 open=120 (+20%)
            reg.register(_FixedIndexStrategy([0, 4, 8], [2, 6, 10], sid="golden3"))
            rows = [
                (100, 101, 99, 100),   # 0 BUY
                (100, 102, 99, 101),   # 1 enter T1 @ 100, qty=1000
                (108, 111, 107, 110),  # 2 SELL
                (110, 111, 109, 110),  # 3 exit T1 @ 110 -> gross +10,000
                (100, 101, 99, 100),   # 4 BUY
                (100, 101, 98, 99),    # 5 enter T2 @ 100, qty=1000
                (96, 97, 94, 95),      # 6 SELL
                (95, 96, 94, 95),      # 7 exit T2 @ 95 -> gross -5,000
                (100, 101, 99, 100),   # 8 BUY
                (100, 105, 99, 104),   # 9 enter T3 @ 100, qty=1000
                (118, 121, 117, 120),  # 10 SELL
                (120, 121, 119, 120),  # 11 exit T3 @ 120 -> gross +20,000
            ] + [(120, 121, 119, 120)] * 5
            bars = _make_daily_bars(date(2025, 2, 1), rows)
            eng = BacktestEngine(hist_manager=hist, registry=reg)
            res = eng.run(
                symbol="GOLDEN",
                strategy="golden3",
                timeframe="1day",
                from_date="2025-02-01",
                to_date="2025-03-15",
                initial_capital=200000.0,
                capital_per_trade=100000.0,
                side="LONG",
                stop_loss_pct=50.0,
                take_profit_pct=50.0,
                execution_profile="ideal",
                slippage_bps=0.0,
                spread_bps=0.0,
                charges_profile="zero",
                enforce_min_warmup=False,
                fetcher=lambda *a, **kw: bars,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["total_trades"], 3)
            # Each trade allocates capital_per_trade=100,000 with zero fees/slippage -> exact qty = 1000 shares
            # Hand-computed: T1 = 1000*(110-100)=+10,000, T2 = 1000*(95-100)=-5,000, T3 = 1000*(120-100)=+20,000
            # Total gross/net P&L = +25,000.00; final_equity = 200,000 + 25,000 = 225,000.00
            self.assertEqual([t["qty"] for t in res["trades"]], [1000, 1000, 1000])
            self.assertAlmostEqual(res["gross_pnl"], 25000.0, places=2)
            self.assertAlmostEqual(res["total_charges"], 0.0, places=2)
            self.assertAlmostEqual(res["slippage_cost"], 0.0, places=2)
            self.assertAlmostEqual(res["net_pnl"], 25000.0, places=2)
            self.assertAlmostEqual(res["final_equity"], 225000.0, places=2)
            # Profit factor = (10,000 + 20,000) / 5,000 = 6.00
            self.assertAlmostEqual(res["profit_factor"], 6.0, places=2)
            # Win rate = 2 / 3 = 66.7%
            self.assertAlmostEqual(res["win_rate_pct"], 66.7, places=1)

    def test_property_based_accounting_conservation_40_random_series(self) -> None:
        """Randomized property test: equity conservation holds across 40 seeded price & cost scenarios."""
        with tempfile.TemporaryDirectory() as tmpdir:
            hist = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            for seed in range(40):
                rng = random.Random(1000 + seed)
                n_bars = rng.randint(25, 45)
                price = rng.uniform(80.0, 2500.0)
                ohlc: List[tuple[float, float, float, float]] = []
                for _ in range(n_bars):
                    ret = rng.uniform(-0.04, 0.042)
                    o = max(5.0, round(price, 2))
                    c = max(5.0, round(o * (1.0 + ret), 2))
                    h = round(max(o, c) * (1.0 + rng.uniform(0.0, 0.025)), 2)
                    l = max(1.0, round(min(o, c) * (1.0 - rng.uniform(0.0, 0.025)), 2))
                    ohlc.append((o, h, l, c))
                    price = c
                bars = _make_daily_bars(date(2025, 1, 1), ohlc)
                buys = sorted(rng.sample(range(0, n_bars - 4), k=rng.randint(2, 5)))
                sells = sorted(rng.sample(range(1, n_bars - 2), k=rng.randint(2, 5)))
                reg = _TestStrategyRegistry()
                reg.register(_FixedIndexStrategy(buys, sells, sid=f"prop_{seed}"))
                eng = BacktestEngine(hist_manager=hist, registry=reg)
                res = eng.run(
                    symbol=f"PROP{seed}",
                    strategy=f"prop_{seed}",
                    timeframe="1day",
                    from_date="2025-01-01",
                    to_date="2025-04-01",
                    initial_capital=250000.0,
                    stop_loss_pct=rng.uniform(2.0, 8.0),
                    take_profit_pct=rng.uniform(4.0, 15.0),
                    trailing_sl_pct=rng.choice([0.0, 3.0]),
                    charges_profile=rng.choice(["zerodha", "upstox", "zero"]),
                    slippage_bps=rng.uniform(0.0, 12.0),
                    spread_bps=rng.uniform(0.0, 8.0),
                    enforce_min_warmup=False,
                    fetcher=lambda *a, **kw: bars,
                )
                self.assertTrue(res["ok"])
                # Conservation law 1: final_equity == initial_capital + net_pnl
                self.assertAlmostEqual(
                    res["final_equity"],
                    res["initial_capital"] + res["net_pnl"],
                    delta=0.25,
                    msg=f"Seed {seed}: final_equity mismatch",
                )
                # Conservation law 2: net_pnl == gross_pnl - statutory_and_brokerage - slippage_cost
                self.assertAlmostEqual(
                    res["net_pnl"],
                    res["gross_pnl"] - res["statutory_and_brokerage_charges"] - res["slippage_cost"],
                    delta=0.35,
                    msg=f"Seed {seed}: net_pnl conservation mismatch",
                )
                # Conservation law 3: sum of individual trade PnLs == net_pnl
                trade_sum = sum(t["pnl"] for t in res["trades"])
                self.assertAlmostEqual(trade_sum, res["net_pnl"], delta=0.35, msg=f"Seed {seed}: trade PnL sum mismatch")

    def test_oms_multithreaded_concurrency_stress(self) -> None:
        """16 concurrent threads submitting, cancelling, and reconciling OMS orders without races or duplicates."""
        with tempfile.TemporaryDirectory() as tmpdir:
            oms = OrderManagementSystem(db_path=Path(tmpdir) / "oms.db")
            broker = _ThreadSafeFakeBroker(fail_mode="open")
            errors: List[Exception] = []
            barrier = threading.Barrier(16)

            def _worker(tid: int) -> None:
                try:
                    barrier.wait(timeout=5.0)
                    for i in range(4):
                        req = OrderRequest(
                            symbol=f"SYM{tid % 4}",
                            exchange="NSE",
                            side="BUY",
                            quantity=10,
                            order_type="LIMIT",
                            price=100.0 + i,
                            product="MIS",
                            tag=f"t{tid}_{i}",
                        )
                        rec, _, _ = oms.submit_order(
                            req,
                            broker,
                            deployment_id=f"dep-{tid % 3}",
                            exec_mode="live_auto",
                            reference_price=100.0 + i,
                        )
                        if i % 2 == 0:
                            oms.cancel_order(rec["client_order_id"], broker, reason="stress cancel")
                    oms.reconcile_orders(broker)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(16)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15.0)
            self.assertEqual(errors, [], f"Concurrency errors occurred: {errors}")
            orders = oms.list_orders(limit=200)
            self.assertEqual(len(orders), 64)
            oms.close_connections()

    def test_live_dispatch_failure_injection_and_cancel_races_fill(self) -> None:
        """Inject transient 503, RMS reject, ambiguous timeout, partial fill, and cancel-races-fill."""
        with tempfile.TemporaryDirectory() as tmpdir:
            oms = OrderManagementSystem(db_path=Path(tmpdir) / "oms_fail.db")
            broker = _ThreadSafeFakeBroker()

            # 1) Transient 503 -> conservatively kept pending reconciliation (never dropped silently) with 0 fills
            broker.set_fail_mode("transient")
            rec_t, fq_t, _ = oms.submit_order(
                OrderRequest(symbol="RELIANCE", exchange="NSE", side="BUY", quantity=10, price=1500.0, order_type="LIMIT"),
                broker,
                deployment_id="dep-fail",
            )
            self.assertEqual(fq_t, 0)
            self.assertIn(rec_t["status"], ("SUBMITTED", "FAILED", "UNKNOWN_PENDING_RECONCILE"))

            # 2) RMS Reject -> REJECTED
            broker.set_fail_mode("rejected")
            rec_r, fq_r, _ = oms.submit_order(
                OrderRequest(symbol="TCS", exchange="NSE", side="BUY", quantity=5, price=3500.0, order_type="LIMIT"),
                broker,
                deployment_id="dep-fail",
            )
            self.assertEqual(fq_r, 0)
            self.assertEqual(rec_r["status"], "REJECTED")

            # 3) Ambiguous network timeout -> SUBMITTED (uncertain), then reconcile recovers the broker fill!
            broker.set_fail_mode("ambiguous")
            rec_a, fq_a, _ = oms.submit_order(
                OrderRequest(symbol="INFY", exchange="NSE", side="BUY", quantity=20, price=1600.0, order_type="LIMIT"),
                broker,
                deployment_id="dep-fail",
            )
            self.assertEqual(fq_a, 0)
            self.assertEqual(rec_a["status"], "SUBMITTED")
            recovered_fills: List[int] = []
            oms.reconcile_orders(broker, on_fill=lambda rec, dq, px: recovered_fills.append(dq))
            self.assertEqual(sum(recovered_fills), 20)
            updated_a = oms.get_order_by_client_id(rec_a["client_order_id"])
            self.assertEqual(updated_a["status"], "FILLED")

            # 4) Cancel races fill -> broker fills while cancel is sent; reconcile captures the fill!
            broker.set_fail_mode("open")
            rec_c, fq_c, _ = oms.submit_order(
                OrderRequest(symbol="SBIN", exchange="NSE", side="BUY", quantity=50, price=800.0, order_type="LIMIT"),
                broker,
                deployment_id="dep-fail",
            )
            self.assertEqual(fq_c, 0)
            broker.set_fail_mode("cancel_races_fill")
            race_fills: List[int] = []
            oms.cancel_order(
                rec_c["client_order_id"],
                broker,
                confirm_from_broker=True,
                on_fill=lambda rec, dq, px: race_fills.append(dq),
            )
            oms.reconcile_orders(broker, on_fill=lambda rec, dq, px: race_fills.append(dq))
            self.assertEqual(sum(race_fills), 50)
            updated_c = oms.get_order_by_client_id(rec_c["client_order_id"])
            self.assertEqual(updated_c["status"], "FILLED")
            oms.close_connections()

    def test_ci_workflow_and_requirements_hygiene(self) -> None:
        root = Path(__file__).resolve().parent.parent
        ci_text = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("3.13", ci_text)
        self.assertIn("requirements-web.txt", ci_text)
        self.assertIn("requirements-analytics.txt", ci_text)
        self.assertNotIn(" strategies ", ci_text)

        req_analytics = (root / "requirements-analytics.txt").read_text(encoding="utf-8")
        active_lines = [ln.strip() for ln in req_analytics.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        self.assertFalse(any("pandas-ta" in ln for ln in active_lines), "Beta pandas-ta pin must not be active")


if __name__ == "__main__":
    unittest.main()
