"""
tests/test_audit_reaudit_fixes.py
=================================
Comprehensive offline acceptance & regression test suite for all findings in
the AlgoDesk Re-Audit (N-01 through N-20) and Section 7 (Custom Indicator
Plugin System, Automatic Load-Time Contract Tests & Single-File Authoring).
"""

from __future__ import annotations

import math
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backtest.base import BacktestStrategy
from backtest.engine import (
    BacktestEngine,
    compute_monthly_returns,
    compute_trade_summary_stats,
)
from backtest.portfolio import PortfolioBacktestEngine
from backtest.registry import StrategyRegistry
from charges.calculator import charges_engine, infer_segment_and_holding
from config import IST_TZ
from core.historical import HistoricalDataManager
from core.instruments import InstrumentIndex
from indicators.base import BaseIndicator
from indicators.contracts import (
    build_synthetic_candles,
    run_indicator_contracts,
    run_screen_contracts,
    run_strategy_contracts,
)
from indicators.registry import IndicatorRegistry
from indicators.toolkit import IndicatorToolkit
from indicators.verify import cross_check_backends, verify_golden_indicators
from options.payoff import analyze_options_strategy, black_scholes_greeks
from screener.engine import ScreenerEngine
from screener.live_engine import LiveScreenerEngine
from screener.registry import ScreenRegistry
from screener.universes import UniverseResolver
from technicals.analyzer import TechnicalsAnalyzer


def _make_daily_series(
    *,
    n_bars: int = 800,
    end_date: date = date(2026, 6, 30),
    base_price: float = 500.0,
    drift: float = 0.25,
    amp: float = 18.0,
    split_at: Optional[int] = None,
    split_factor: float = 5.0,
) -> List[Dict[str, Any]]:
    dates: List[date] = []
    cur = end_date
    while len(dates) < n_bars:
        if cur.weekday() < 5:
            dates.append(cur)
        cur -= timedelta(days=1)
    dates.reverse()

    rows: List[Dict[str, Any]] = []
    for i, d in enumerate(dates):
        px = max(20.0, base_price + i * drift + amp * math.sin(i / 14.0) + (amp * 0.4) * math.cos(i / 5.0))
        if split_at is not None and i >= split_at:
            px = px / split_factor
        hi = px * 1.015
        lo = px * 0.985
        op = px * (1.0 + 0.004 * math.sin(i))
        vol = int(200_000 + (i % 15) * 12_000)
        if split_at is not None and i >= split_at:
            vol = int(vol * split_factor)
        rows.append(
            {
                "ts_ist": f"{d.isoformat()}T15:30:00+05:30",
                "trade_date": d.isoformat(),
                "open": round(op, 4),
                "high": round(max(hi, op, px), 4),
                "low": round(min(lo, op, px), 4),
                "close": round(px, 4),
                "volume": vol,
                "oi": 0,
            }
        )
    return rows


class TestAuditIndicatorsAndToolkit(unittest.TestCase):
    """N-01, N-02, N-03, N-05."""

    def test_n01_n02_verify_indicators_golden_reference(self) -> None:
        golden = verify_golden_indicators()
        self.assertTrue(golden["ok"], f"Golden reference failed: {golden}")
        self.assertEqual(golden["passed_count"], golden["total_count"])
        stoch_checks = [c for c in golden["checks"] if "Stochastic" in c["indicator"]]
        self.assertEqual(len(stoch_checks), 1)
        self.assertTrue(stoch_checks[0]["passed"])
        parity = cross_check_backends()
        self.assertTrue(parity["ok"], f"Backend parity failed: {parity}")

    def test_n03_slow_stochastic_default_and_flat_bar_zero(self) -> None:
        candles = build_synthetic_candles(120)
        tk = IndicatorToolkit(candles, backend="builtin")
        slow = tk.stoch(14, 3, 3)
        fast = tk.stoch(14, 3, 1)

        # Slow %K is SMA(3) of Fast %K; Fast %D == Slow %K
        compared = 0
        for fk_d, sk in zip(fast["d"], slow["k"]):
            if fk_d is not None and sk is not None:
                self.assertAlmostEqual(fk_d, sk, places=4)
                compared += 1
        self.assertGreater(compared, 50)

        # Flat bars (high == low) produce 0.0, not 50.0
        flat_bars = [
            {
                "ts_ist": f"2026-01-{(i % 28) + 1:02d}T15:30:00+05:30",
                "trade_date": (date(2026, 1, 1) + timedelta(days=i)).isoformat(),
                "open": 100.0,
                "high": 100.0,
                "low": 100.0,
                "close": 100.0,
                "volume": 1000,
                "oi": 0,
            }
            for i in range(40)
        ]
        tk_flat = IndicatorToolkit(flat_bars, backend="builtin")
        st_flat = tk_flat.stoch(14, 3, 3)
        self.assertEqual(st_flat["k"][-1], 0.0)
        self.assertEqual(st_flat["d"][-1], 0.0)

    def test_n05_rolling_extrema_include_current_flag(self) -> None:
        candles = [
            {
                "ts_ist": f"2026-01-{i + 1:02d}T15:30:00+05:30",
                "trade_date": f"2026-01-{i + 1:02d}",
                "open": 100.0,
                "high": 100.0 + i * 10.0,
                "low": 90.0 - i * 2.0,
                "close": 100.0 + i * 5.0,
                "volume": 1000,
                "oi": 0,
            }
            for i in range(10)
        ]
        tk = IndicatorToolkit(candles, backend="builtin")
        # Default include_current=False excludes current bar's high (190) -> prior 5 bars max is 180
        rh_excl = tk.rolling_high(5)
        rh_incl = tk.rolling_high(5, include_current=True)
        self.assertEqual(rh_excl[-1], 180.0)
        self.assertEqual(rh_incl[-1], 190.0)
        rl_excl = tk.rolling_low(5)
        rl_incl = tk.rolling_low(5, include_current=True)
        self.assertEqual(rl_excl[-1], 74.0)
        self.assertEqual(rl_incl[-1], 72.0)


class TestAuditScreenerHardening(unittest.TestCase):
    """N-06, N-07, N-08, N-09, N-10, N-11."""

    def test_n06_stale_halted_symbol_excluded_into_missing_data(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hist = HistoricalDataManager(root / "hist.db", parquet_dir=root / "parquet")
            engine = ScreenerEngine(hist_manager=hist, registry=ScreenRegistry())

            as_of = date(2026, 6, 30)
            fresh_rows = _make_daily_series(n_bars=400, end_date=as_of)
            stale_rows = _make_daily_series(n_bars=400, end_date=as_of - timedelta(days=36))

            def _fetch(sym: str, exch: str, tf: str, s: date, e: date):
                src = fresh_rows if sym == "FRESHCO" else stale_rows
                return [r for r in src if s.isoformat() <= r["trade_date"] <= e.isoformat()]

            res = engine.scan(
                symbols=["FRESHCO", "HALTEDCO"],
                exchange="NSE",
                timeframe="1day",
                as_of_date=as_of.isoformat(),
                screen_id="all_metrics",
                provider="upstox",
                backend="builtin",
                fetcher=_fetch,
            )
            self.assertTrue(res["ok"])
            self.assertIn("ta_backends", res)
            syms_out = [r["symbol"] for r in res["results"]]
            self.assertEqual(syms_out, ["FRESHCO"])
            missing_syms = [m["symbol"] for m in res["missing_data"]]
            self.assertIn("HALTEDCO", missing_syms)
            halted_reason = next(m["reason"] for m in res["missing_data"] if m["symbol"] == "HALTEDCO")
            self.assertIn("stale", halted_reason.lower())

    def test_n07_n08_warmup_invariance_across_all_single_tf_screens(self) -> None:
        reg = ScreenRegistry()
        full_candles = _make_daily_series(n_bars=800, end_date=date(2026, 6, 30), drift=0.3, amp=25.0)
        for meta in reg.list_screens():
            sid = meta["id"]
            screen = reg.get(sid)
            if getattr(screen, "supports_multi_timeframe", False):
                continue
            params = screen.resolve_params({})
            lb = max(screen.min_bars, screen.lookback_bars(params))
            self.assertLessEqual(lb, len(full_candles), f"Screen {sid} lookback_bars={lb} exceeds fixture length")

            m_full = screen.evaluate(full_candles, params, IndicatorToolkit(full_candles, backend="builtin"))
            trimmed = full_candles[-lb:]
            m_trim = screen.evaluate(trimmed, params, IndicatorToolkit(trimmed, backend="builtin"))
            self.assertEqual(
                m_full.matched,
                m_trim.matched,
                f"Screen {sid} matched flipped between full ({len(full_candles)}) and lookback_bars ({lb})",
            )
            for k, v_full in m_full.metrics.items():
                v_trim = m_trim.metrics.get(k)
                if isinstance(v_full, (int, float)) and isinstance(v_trim, (int, float)):
                    self.assertAlmostEqual(
                        float(v_full),
                        float(v_trim),
                        delta=0.02,
                        msg=f"Screen {sid} metric '{k}' drifted ({v_full} vs {v_trim}) at lookback_bars={lb}",
                    )

    def test_n09_parameter_consistent_metric_and_column_keys(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hist = HistoricalDataManager(root / "hist.db", parquet_dir=root / "parquet")
            engine = ScreenerEngine(hist_manager=hist, registry=ScreenRegistry())
            as_of = date(2026, 6, 30)
            rows = _make_daily_series(n_bars=450, end_date=as_of)

            scan = engine.scan(
                symbols=["KEYCO"],
                exchange="NSE",
                timeframe="1day",
                as_of_date=as_of.isoformat(),
                screen_id="all_metrics",
                params={"ema_fast": 9, "ema_slow": 21, "rsi_period": 10},
                provider="upstox",
                backend="builtin",
                fetcher=lambda s, e, tf, c0, c1: [r for r in rows if c0.isoformat() <= r["trade_date"] <= c1.isoformat()],
            )
            col_keys = [c["key"] for c in scan["columns"]]
            self.assertIn("ema_9", col_keys)
            self.assertIn("ema_21", col_keys)
            self.assertIn("rsi_10", col_keys)
            self.assertNotIn("ema20", col_keys)
            self.assertNotIn("ema50", col_keys)
            self.assertNotIn("rsi14", col_keys)
            row = scan["results"][0]
            self.assertIn("ema_9", row)
            self.assertIn("ema_21", row)
            self.assertIn("rsi_10", row)
            self.assertNotIn("ema20", row)

    def test_n10_golden_cross_recency_vs_state(self) -> None:
        reg = ScreenRegistry()
        gc = reg.get("golden_cross")
        # Construct a series that crosses up ~60 bars ago and stays monotonically above
        dates: List[date] = []
        cur = date(2026, 6, 30)
        while len(dates) < 320:
            if cur.weekday() < 5:
                dates.append(cur)
            cur -= timedelta(days=1)
        dates.reverse()
        rows: List[Dict[str, Any]] = []
        for i, d in enumerate(dates):
            px = 200.0 - i * 0.35 if i < 230 else 119.5 + (i - 230) * 2.2
            rows.append(
                {
                    "ts_ist": f"{d.isoformat()}T15:30:00+05:30",
                    "trade_date": d.isoformat(),
                    "open": px,
                    "high": px * 1.01,
                    "low": px * 0.99,
                    "close": px,
                    "volume": 200000,
                    "oi": 0,
                }
            )
        tk = IndicatorToolkit(rows, backend="builtin")
        # Default cross_within_bars=5 must NOT match an old golden cross
        m_recent = gc.evaluate(rows, gc.resolve_params({"cross_within_bars": 5}), tk)
        self.assertFalse(m_recent.matched)
        self.assertIsNotNone(m_recent.metrics["crossed_bars_ago"])
        self.assertGreater(m_recent.metrics["crossed_bars_ago"], 5)
        # State mode (cross_within_bars=0) DOES match because SMA50 > SMA200
        m_state = gc.evaluate(rows, gc.resolve_params({"cross_within_bars": 0}), tk)
        self.assertTrue(m_state.matched)

    def test_n11_live_screener_closed_bars_only_prevents_midbar_flapping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hist = HistoricalDataManager(root / "hist.db", parquet_dir=root / "parquet")
            instr = InstrumentIndex(db_path=root / "instruments.db")
            uni = UniverseResolver(instr_idx=instr, hist_mgr=hist, auto_sync_missing=False)
            live_eng = LiveScreenerEngine(hist_manager=hist, registry=ScreenRegistry(), universes=uni)

            today_d = datetime.now(tz=IST_TZ).date()
            yesterday_d = today_d - timedelta(days=1)
            base_rows = _make_daily_series(n_bars=260, end_date=yesterday_d, base_price=1000.0, drift=0.0, amp=2.0)

            def fake_live(_syms):
                return {
                    "FLAPCO": {
                        "symbol": "FLAPCO",
                        "ltp": 1150.0,  # Massive mid-bar spike
                        "prev_close": 1000.0,
                        "open": 1001.0,
                        "high": 1155.0,
                        "low": 1000.0,
                        "volume": 900000,
                        "source": "upstox",
                        "ts_ist": datetime.now(tz=IST_TZ).isoformat(timespec="seconds"),
                    }
                }

            try:
                live_eng.start(
                    symbols=["FLAPCO"],
                    universe="CUSTOM",
                    exchange="NSE",
                    timeframe="1day",
                    screen_id="momentum_breakout",
                    params={"ema_fast": 10, "ema_slow": 25, "rsi_min": 55.0, "rsi_max": 95.0},
                    provider="upstox",
                    backend="builtin",
                    poll_interval_sec=0.5,
                    closed_bars_only=True,
                    hist_fetcher=lambda s, e, tf, c0, c1: [
                        r for r in base_rows if c0.isoformat() <= r["trade_date"] <= c1.isoformat()
                    ],
                    live_fetcher=fake_live,
                )
                deadline = time.time() + 4.0
                while time.time() < deadline:
                    st = live_eng.status()
                    if st["phase"] == "streaming" and st["live"]["tick_seq"] >= 1:
                        break
                    time.sleep(0.1)
                st = live_eng.status()
                self.assertTrue(st["closed_bars_only"])
                self.assertEqual(st["matched_count"], 0)
                self.assertEqual(len(st["alerts"]), 0)
                # Display price still updates live
                self.assertEqual(st["results"][0]["ltp"], 1150.0)
                self.assertTrue(st["results"][0]["is_live"])
            finally:
                live_eng.stop()


class TestAuditBacktestAndCorporateActions(unittest.TestCase):
    """N-12, N-13, N-14, N-15, N-17."""

    def test_n12_ema_crossover_short_history_no_silent_9_21_substitution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hist = HistoricalDataManager(root / "hist.db", parquet_dir=root / "parquet")
            engine = BacktestEngine(hist_manager=hist)
            rows = _make_daily_series(n_bars=45, end_date=date(2026, 6, 30), drift=2.0, amp=15.0)
            res = engine.run(
                symbol="SHORTCO",
                exchange="NSE",
                strategy="ema_crossover",
                params={"fast_period": 20, "slow_period": 50},
                timeframe="1day",
                from_date=rows[0]["trade_date"],
                to_date=rows[-1]["trade_date"],
                provider="synthetic",
                fetcher=lambda *args: list(rows),
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["total_trades"], 0)
            self.assertEqual(res["params"]["fast_period"], 20)
            self.assertEqual(res["params"]["slow_period"], 50)
            self.assertTrue(any("insufficient" in w.lower() or "requires" in w.lower() for w in res["warnings"]))

    def test_n13_entry_bar_stop_loss_and_stop_before_target_tiebreak(self) -> None:
        class EnterBar10Strategy(BacktestStrategy):
            id = "enter_bar_10"
            name = "Enter Bar 10"

            def prepare(self, candles, params, toolkit):
                pass

            def signal_at(self, index, bar):
                return (index == 10), False

        dates = [date(2026, 1, 1) + timedelta(days=i) for i in range(40)]
        bars = [
            {
                "ts_ist": f"{d.isoformat()}T15:30:00+05:30",
                "trade_date": d.isoformat(),
                "open": 100.0,
                "high": 102.0,
                "low": 98.0,
                "close": 100.0,
                "volume": 100000,
                "oi": 0,
            }
            for d in dates
        ]
        # Bar 11 (entry bar after bar-10 signal): breaches BOTH -10% low and +10% high -> SL (-3%) must win!
        bars[11]["open"] = 100.0
        bars[11]["high"] = 110.0
        bars[11]["low"] = 90.0
        bars[11]["close"] = 105.0

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hist = HistoricalDataManager(root / "hist.db", parquet_dir=root / "parquet")
            engine = BacktestEngine(hist_manager=hist)
            res = engine.run(
                symbol="STOPCO",
                exchange="NSE",
                strategy=EnterBar10Strategy(),
                timeframe="1day",
                from_date=bars[0]["trade_date"],
                to_date=bars[-1]["trade_date"],
                initial_capital=100_000.0,
                stop_loss_pct=3.0,
                take_profit_pct=5.0,
                charges_profile="zero",
                provider="synthetic",
                fetcher=lambda *args: list(bars),
            )
            self.assertEqual(len(res["trades"]), 1)
            tr = res["trades"][0]
            self.assertEqual(tr["entry_bar_idx"], 11)
            self.assertEqual(tr["exit_bar_idx"], 11)
            self.assertIn("STOP_LOSS", tr["exit_reason"])
            self.assertAlmostEqual(tr["exit_price"], 97.0, places=2)

    def test_n14_timeframe_inferred_segment_and_strict_profile_validation(self) -> None:
        self.assertEqual(infer_segment_and_holding("1day"), ("equity_delivery", "CNC"))
        self.assertEqual(infer_segment_and_holding("1week"), ("equity_delivery", "CNC"))
        self.assertEqual(infer_segment_and_holding("5minute"), ("equity_intraday", "MIS"))
        self.assertEqual(infer_segment_and_holding("15minute"), ("equity_intraday", "MIS"))

        with self.assertRaises(ValueError):
            charges_engine.resolve_config(profile="zero_cost", segment="equity_delivery")

        rows = _make_daily_series(n_bars=160, end_date=date(2026, 6, 30), drift=0.5, amp=25.0)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hist = HistoricalDataManager(root / "hist.db", parquet_dir=root / "parquet")
            single = BacktestEngine(hist_manager=hist)
            port = PortfolioBacktestEngine(hist_manager=hist, single_engine=single, runs_file=root / "runs.json")

            res_single = single.run(
                symbol="SWINGCO",
                exchange="NSE",
                strategy="ema_crossover",
                timeframe="1day",
                from_date=rows[0]["trade_date"],
                to_date=rows[-1]["trade_date"],
                provider="synthetic",
                fetcher=lambda *args: list(rows),
            )
            self.assertEqual(res_single["segment"], "equity_delivery")
            self.assertEqual(res_single["holding_type"], "CNC")
            self.assertEqual(res_single["charges_profile"], "zerodha")
            self.assertEqual(res_single["cost_model"]["segment"], "equity_delivery")

            res_port = port.run(
                symbols=["SWINGCO"],
                exchange="NSE",
                strategy="ema_crossover",
                timeframe="1day",
                from_date=rows[0]["trade_date"],
                to_date=rows[-1]["trade_date"],
                mode="portfolio",
                provider="synthetic",
                fetcher=lambda *args: list(rows),
            )
            self.assertEqual(res_port["segment"], "equity_delivery")
            self.assertEqual(res_port["holding_type"], "CNC")
            self.assertEqual(res_port["cost_model"]["segment"], "equity_delivery")

    def test_n15_corporate_action_split_adjustment_and_honest_labels(self) -> None:
        n_bars = 260
        split_idx = 180
        clean_rows = _make_daily_series(n_bars=n_bars, end_date=date(2026, 6, 30), base_price=1000.0, drift=0.5, amp=20.0)
        raw_split_rows = _make_daily_series(
            n_bars=n_bars,
            end_date=date(2026, 6, 30),
            base_price=1000.0,
            drift=0.5,
            amp=20.0,
            split_at=split_idx,
            split_factor=5.0,
        )
        ex_date = raw_split_rows[split_idx]["trade_date"]

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hist = HistoricalDataManager(root / "hist.db", parquet_dir=root / "parquet")
            hist.record_corporate_action(
                symbol="SPLITCO",
                exchange="NSE",
                ex_date=ex_date,
                action_type="split",
                ratio=5.0,
                source="test_fixture",
            )
            dl = hist.download(
                symbol="SPLITCO",
                exchange="NSE",
                timeframe="1day",
                from_date=raw_split_rows[0]["trade_date"],
                to_date=raw_split_rows[-1]["trade_date"],
                provider="synthetic",
                adjustment_mode="split_adjusted",
                fetcher=lambda *args: list(raw_split_rows),
            )
            self.assertEqual(dl["adjustment_mode"], "split_adjusted")
            adj_rows = hist.get_records(
                symbol="SPLITCO",
                exchange="NSE",
                timeframe="1day",
                from_date=raw_split_rows[0]["trade_date"],
                to_date=raw_split_rows[-1]["trade_date"],
                view="full",
                provider="synthetic",
                adjustment_mode="split_adjusted",
            )["rows"]

            # RSI on split-adjusted series matches split-free series!
            rsi_clean = IndicatorToolkit(clean_rows, backend="builtin").rsi(14)[-1]
            rsi_adj = IndicatorToolkit(adj_rows, backend="builtin").rsi(14)[-1]
            self.assertAlmostEqual(rsi_clean, rsi_adj, places=2)

            # Raw mode reports adjustment_mode="raw" honestly (never hardcodes split-adjusted!)
            hist_raw = HistoricalDataManager(root / "hist_raw.db", parquet_dir=root / "parquet_raw")
            hist_raw.record_corporate_action(
                symbol="SPLITCO",
                exchange="NSE",
                ex_date=ex_date,
                action_type="split",
                ratio=5.0,
                source="test_fixture",
            )
            scr = ScreenerEngine(hist_manager=hist_raw, registry=ScreenRegistry())
            scan_raw = scr.scan(
                symbols=["SPLITCO"],
                exchange="NSE",
                timeframe="1day",
                as_of_date=raw_split_rows[-1]["trade_date"],
                screen_id="all_metrics",
                adjustment_mode="raw",
                provider="synthetic",
                backend="builtin",
                fetcher=lambda s, e, tf, c0, c1: [
                    r for r in raw_split_rows if c0.isoformat() <= r["trade_date"] <= c1.isoformat()
                ],
            )
            self.assertEqual(scan_raw["adjustment_mode"], "raw")
            self.assertIn("raw", scan_raw["price_adjustment_note"].lower())

    def test_n17_backend_breakeven_stats_and_compounded_monthly_returns(self) -> None:
        trades = [
            {"entry_date": "2026-01-05", "exit_date": "2026-01-10", "entry_price": 100.0, "qty": 10, "gross_pnl": 100.0, "pnl": 90.0},
            {"entry_date": "2026-01-12", "exit_date": "2026-01-15", "entry_price": 100.0, "qty": 10, "gross_pnl": 10.0, "pnl": 0.0},
            {"entry_date": "2026-01-18", "exit_date": "2026-01-20", "entry_price": 100.0, "qty": 10, "gross_pnl": 50.0, "pnl": 40.0},
            {"entry_date": "2026-02-02", "exit_date": "2026-02-10", "entry_price": 100.0, "qty": 10, "gross_pnl": -40.0, "pnl": -50.0},
        ]
        st = compute_trade_summary_stats(trades, use_gross=False)
        self.assertEqual(st["winning_trades"], 2)
        self.assertEqual(st["losing_trades"], 1)
        self.assertEqual(st["breakeven_trades"], 1)
        self.assertEqual(st["max_winning_streak"], 1)  # breakeven broke the win streak

        curve = [
            {"date": "2026-01-10", "equity": 110000.0},
            {"date": "2026-01-30", "equity": 120000.0},  # +20% in Jan
            {"date": "2026-02-27", "equity": 114000.0},  # -5% in Feb (from 120k, NOT from 100k!)
        ]
        monthly = compute_monthly_returns(curve, trades, initial_capital=100000.0)
        self.assertEqual(len(monthly), 2)
        self.assertAlmostEqual(monthly[0]["return_pct"], 20.0, places=2)
        self.assertAlmostEqual(monthly[1]["return_pct"], -5.0, places=2)


class TestAuditTechnicalsAndOptions(unittest.TestCase):
    """N-18, N-19."""

    def test_n18_technicals_slow_stoch_volatility_excluded_and_pivot_basis(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hist = HistoricalDataManager(root / "hist.db", parquet_dir=root / "parquet")
            analyzer = TechnicalsAnalyzer(hist_manager=hist)
            rows = _make_daily_series(n_bars=260, end_date=date(2026, 6, 30))

            res_1d = analyzer.analyze(
                symbol="TECHCO",
                exchange="NSE",
                timeframe="1day",
                provider="synthetic",
                backend="builtin",
                fetcher=lambda *args: list(rows),
            )
            osc_names = [r["name"] for r in res_1d["oscillators"]["rows"]]
            self.assertIn("Stochastic Slow %K (14, 3, 3)", osc_names)
            self.assertNotIn("ATR % (14)", osc_names)
            self.assertTrue(res_1d["volatility"]["excluded_from_votes"])
            self.assertEqual(res_1d["price_source"], "cached_ohlcv_close")
            self.assertEqual(res_1d["price_label"], "Last Cached Close")
            self.assertEqual(res_1d["pivots_basis"], "Daily Pivots (Previous Day)")
            st_row = next(r for r in res_1d["oscillators"]["rows"] if "Supertrend" in r["name"])
            self.assertEqual(st_row["unit"], "price")
            self.assertIn("Stop", st_row["value_label"])

            # Intraday timeframe labels pivots accurately as previous-bar pivots
            intraday_rows = [
                {
                    "ts_ist": f"2026-06-30T{9 + (15 + i * 15) // 60:02d}:{(15 + i * 15) % 60:02d}:00+05:30",
                    "trade_date": "2026-06-30",
                    "open": 500.0 + i * 0.5,
                    "high": 502.0 + i * 0.5,
                    "low": 498.0 + i * 0.5,
                    "close": 501.0 + i * 0.5,
                    "volume": 50000,
                    "oi": 0,
                }
                for i in range(40)
            ]
            res_15m = analyzer.analyze(
                symbol="TECHCO",
                exchange="NSE",
                timeframe="15minute",
                provider="synthetic",
                backend="builtin",
                fetcher=lambda *args: list(intraday_rows),
            )
            self.assertEqual(res_15m["pivots_basis"], "Previous Bar Pivots (15minute)")

    def test_n19_options_4dec_greeks_and_separate_gross_net_metrics(self) -> None:
        g = black_scholes_greeks(spot=100.0, strike=100.0, days_to_expiry=365.0, iv_pct=20.0, rate_pct=5.0, option_type="CE")
        # Textbook Black-Scholes: call ~10.45, delta ~0.6368, gamma ~0.018762, theta ~-0.0176, vega ~0.3752
        self.assertAlmostEqual(g["price"], 10.45, places=2)
        self.assertAlmostEqual(g["delta"], 0.6368, places=4)
        self.assertAlmostEqual(g["gamma"], 0.018762, places=6)
        self.assertAlmostEqual(g["theta"], -0.0176, places=4)
        self.assertAlmostEqual(g["vega"], 0.3752, places=4)

        # Bull call spread 22,000 / 22,200 (debit 100, width 200, qty 75 -> Gross max profit +7500, max loss -7500, BE 22100)
        res = analyze_options_strategy(
            spot=22000.0,
            dte_days=7.0,
            charges_profile="zerodha",
            legs=[
                {"side": "BUY", "option_type": "CE", "strike": 22000.0, "lots": 1, "lot_size": 75, "premium": 200.0, "iv_pct": 15.0},
                {"side": "SELL", "option_type": "CE", "strike": 22200.0, "lots": 1, "lot_size": 75, "premium": 100.0, "iv_pct": 15.0},
            ],
        )
        self.assertAlmostEqual(res["max_profit_gross"], 7500.0, places=2)
        self.assertAlmostEqual(res["max_loss_gross"], -7500.0, places=2)
        self.assertAlmostEqual(res["breakevens_gross"][0], 22100.0, places=1)
        # Net reflects real charges strictly below gross
        self.assertLess(res["max_profit_net"], res["max_profit_gross"])
        self.assertLess(res["max_loss_net"], res["max_loss_gross"])
        self.assertGreater(res["breakevens_net"][0], res["breakevens_gross"][0])


class TestSection7CustomIndicatorPluginSystem(unittest.TestCase):
    """Section 7: BaseIndicator, load-time contract tests, and single-file authoring."""

    def test_single_file_indicator_screen_strategy_plugin_end_to_end(self) -> None:
        plugin_code = '''
from __future__ import annotations
from typing import Any, Dict, List, Optional, Tuple
from indicators.base import BaseIndicator
from indicators.toolkit import IndicatorToolkit
from screener.base import BaseScreen, ColumnSpec, ParamSpec, ScreenMatch
from backtest.base import BacktestStrategy


class CloseOverSmaIndicator(BaseIndicator):
    id = "close_over_sma_test"
    name = "Close / SMA Ratio"
    description = "Causal ratio of close to SMA(period)."
    params = [ParamSpec(name="period", label="Period", type="int", default=15, min_val=3, max_val=100)]

    def warmup(self, params: Dict[str, Any]) -> int:
        return int(params.get("period", 15))

    def compute(self, candles: List[Dict[str, Any]], params: Dict[str, Any]) -> Dict[str, List[Optional[float]]]:
        p = int(params.get("period", 15))
        sma = IndicatorToolkit(candles, backend="builtin").sma(p)
        return {
            "ratio": [
                None if s is None or s <= 0 else round(float(c["close"]) / float(s), 6)
                for c, s in zip(candles, sma)
            ]
        }


class CloseOverSmaScreen(BaseScreen):
    id = "close_over_sma_screen_test"
    name = "Close / SMA Breakout"
    params = [
        ParamSpec(name="period", label="Period", type="int", default=15, min_val=3, max_val=100),
        ParamSpec(name="min_ratio", label="Min Ratio", type="float", default=1.01, min_val=0.5, max_val=2.0),
    ]

    def lookback_bars(self, params: Dict[str, Any]) -> int:
        return int(params.get("period", 15)) + 5

    def get_columns(self, params: Dict[str, Any]) -> List[ColumnSpec]:
        p = int(params.get("period", 15))
        return [ColumnSpec(key=f"ratio_{p}", label=f"Ratio ({p})", fmt="number", decimals=4)]

    def evaluate(self, candles: List[Dict[str, Any]], params: Dict[str, Any], toolkit: IndicatorToolkit) -> ScreenMatch:
        p = int(params.get("period", 15))
        thr = float(params.get("min_ratio", 1.01))
        series = toolkit.custom("close_over_sma_test", period=p)["ratio"]
        last = series[-1] if series else None
        matched = last is not None and last >= thr
        return ScreenMatch(
            matched=matched,
            signal="BULLISH" if matched else "NEUTRAL",
            score=75 if matched else 15,
            metrics={f"ratio_{p}": last},
        )


class CloseOverSmaStrategy(BacktestStrategy):
    id = "close_over_sma_strategy_test"
    name = "Close / SMA Strategy"
    params = [
        ParamSpec(name="period", label="Period", type="int", default=15, min_val=3, max_val=100),
        ParamSpec(name="entry_ratio", label="Entry Ratio", type="float", default=1.01, min_val=0.5, max_val=2.0),
    ]

    def required_bars(self, params: Optional[Dict[str, Any]] = None) -> int:
        p = int((params or {}).get("period", 15))
        return p + 5

    def prepare(self, candles: List[Dict[str, Any]], params: Dict[str, Any], toolkit: IndicatorToolkit) -> None:
        self._p = int(params.get("period", 15))
        self._thr = float(params.get("entry_ratio", 1.01))
        self._series = toolkit.custom("close_over_sma_test", period=self._p)["ratio"]

    def signal_at(self, index: int, bar: Dict[str, Any]) -> Tuple[bool, bool]:
        v = self._series[index]
        if v is None:
            return False, False
        return v >= self._thr, v < 0.995
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            custom_dir = root / "custom_ind"
            custom_dir.mkdir()
            (custom_dir / "close_over_sma_bundle.py").write_text(plugin_code, encoding="utf-8")

            ind_reg = IndicatorRegistry(indicators_dir=custom_dir)
            scr_reg = ScreenRegistry(screens_dir=custom_dir)
            strat_reg = StrategyRegistry(strategies_dir=custom_dir)

            # Register the custom indicator temporarily in the global singleton so toolkit.custom() resolves it
            from indicators.registry import indicator_registry as global_ind_reg

            ind_obj = ind_reg.get("close_over_sma_test")
            scr_obj = scr_reg.get("close_over_sma_screen_test")
            strat_obj = strat_reg.create("close_over_sma_strategy_test")

            # Load-time contract tests pass for all 3 classes
            self.assertTrue(run_indicator_contracts(ind_obj)["passed"])
            global_ind_reg._indicators["close_over_sma_test"] = ind_obj
            try:
                self.assertTrue(run_screen_contracts(scr_obj)["passed"])
                self.assertTrue(run_strategy_contracts(strat_obj)["passed"])

                # Run ScreenerEngine.scan() and BacktestEngine.run() end-to-end
                hist = HistoricalDataManager(root / "hist.db", parquet_dir=root / "parquet")
                rows = _make_daily_series(n_bars=120, end_date=date(2026, 6, 30), drift=0.6, amp=25.0)
                scr_eng = ScreenerEngine(hist_manager=hist, registry=scr_reg)
                scan = scr_eng.scan(
                    symbols=["CUSTCO"],
                    exchange="NSE",
                    timeframe="1day",
                    as_of_date=rows[-1]["trade_date"],
                    screen_id="close_over_sma_screen_test",
                    params={"period": 15, "min_ratio": 1.0},
                    provider="synthetic",
                    backend="builtin",
                    fetcher=lambda s, e, tf, c0, c1: [
                        r for r in rows if c0.isoformat() <= r["trade_date"] <= c1.isoformat()
                    ],
                )
                self.assertTrue(scan["ok"])
                # Verify exact numerical agreement with independent calculation
                last_15 = [r["close"] for r in rows[-15:]]
                expected_ratio = round(rows[-1]["close"] / (sum(last_15) / 15.0), 6)
                self.assertAlmostEqual(scan["results"][0]["ratio_15"], expected_ratio, places=5)

                bt_eng = BacktestEngine(hist_manager=hist, registry=strat_reg)
                bt = bt_eng.run(
                    symbol="CUSTCO",
                    exchange="NSE",
                    strategy="close_over_sma_strategy_test",
                    params={"period": 15, "entry_ratio": 1.01},
                    timeframe="1day",
                    from_date=rows[0]["trade_date"],
                    to_date=rows[-1]["trade_date"],
                    provider="synthetic",
                    backend="builtin",
                    fetcher=lambda *args: list(rows),
                )
                self.assertTrue(bt["ok"])
                self.assertGreater(bt["total_trades"], 0)
            finally:
                global_ind_reg._indicators.pop("close_over_sma_test", None)

    def test_lookahead_indicator_fails_truncation_contract_and_clamp_warns(self) -> None:
        from screener.base import ParamSpec

        class LookAheadIndicator(BaseIndicator):
            id = "bad_lookahead"
            name = "Bad Look-Ahead Indicator"
            params = [ParamSpec(name="period", label="Period", type="int", default=10, min_val=5, max_val=50)]

            def warmup(self, params: Dict[str, Any]) -> int:
                return int(params.get("period", 10))

            def compute(self, candles: List[Dict[str, Any]], params: Dict[str, Any]) -> Dict[str, List[Optional[float]]]:
                n = len(candles)
                # Deliberately peeks into future close[i+1] -> must fail truncation_invariance!
                return {
                    "value": [
                        None if i < 9 else float(candles[min(n - 1, i + 1)]["close"])
                        for i in range(n)
                    ]
                }

        bad = LookAheadIndicator()
        res = run_indicator_contracts(bad)
        self.assertFalse(res["passed"])
        failed_names = [c["name"] for c in res["checks"] if not c["passed"]]
        self.assertIn("truncation_invariance", failed_names)

        resolved, warnings = bad.resolve_params_with_warnings({"period": 999})
        self.assertEqual(resolved["period"], 50)
        self.assertEqual(len(warnings), 1)
        self.assertIn("clamped", warnings[0].lower())


if __name__ == "__main__":
    unittest.main()
