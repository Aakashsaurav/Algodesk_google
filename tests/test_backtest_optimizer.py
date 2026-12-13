"""
tests/test_backtest_optimizer.py
================================
Unit & integration tests for `backtest.optimizer.BacktestOptimizer`:
- Python & Visual Rule parameter auto-discovery + safe patching
- Portfolio & Individual backtest modes
- Date Split, Symbol Split, Combined Split, and Rolling/Anchored Walk-Forward
- Grid & Random search, Plateau Stability, 2D Heatmap, Guardrails, and Cancellation
"""

from __future__ import annotations

import math
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List

from backtest.optimizer import (
    BacktestOptimizer,
    apply_candidate_to_config,
    expand_param_space,
    extract_tunable_params,
    run_monte_carlo_stress_test,
)
from backtest.portfolio import PortfolioBacktestEngine
from backtest.registry import strategy_registry
from config import IST_TZ
from core.historical import HistoricalDataManager
from core.jobs import JobCancelledError


def _make_synthetic_daily_bars(symbol: str, n_days: int = 160, phase: float = 0.0, base: float = 100.0) -> List[Dict[str, Any]]:
    start = datetime(2025, 1, 1, 9, 15, tzinfo=IST_TZ)
    bars: List[Dict[str, Any]] = []
    cur = base
    d = start
    created = 0
    while created < n_days:
        if d.weekday() < 5:
            # Oscillating upward trend so EMA/RSI/Breakout generate multiple clean trades
            wave = math.sin((created + phase) * 0.24) * 3.5 + 0.12
            o = max(10.0, cur)
            c = max(10.0, cur + wave)
            h = max(o, c) + 1.4
            l = max(5.0, min(o, c) - 1.2)
            vol = int(20000 + (80000 if (created % 17 == 0) else 0))
            bars.append(
                {
                    "ts_ist": d.isoformat(timespec="seconds"),
                    "trade_date": d.strftime("%Y-%m-%d"),
                    "open": round(o, 2),
                    "high": round(h, 2),
                    "low": round(l, 2),
                    "close": round(c, 2),
                    "volume": vol,
                }
            )
            cur = c
            created += 1
        d += timedelta(days=1)
    return bars


SAMPLE_VISUAL_RULE: Dict[str, Any] = {
    "id": "vis-opt-test",
    "kind": "strategy",
    "mode": "visual",
    "name": "Visual EMA Cross Test",
    "timeframe": "1day",
    "side": "BUY",
    "segment": "equity_delivery",
    "stop_loss_pct": 3.0,
    "take_profit_pct": 8.0,
    "trailing_sl_pct": 0.0,
    "entry": {
        "logic": "AND",
        "conditions": [
            {
                "left": {"type": "ema", "period": 5, "offset": 0},
                "operator": "crosses_above",
                "right": {"type": "ema", "period": 15, "offset": 0},
                "enabled": True,
            }
        ],
    },
    "exit": {
        "logic": "OR",
        "conditions": [
            {
                "left": {"type": "ema", "period": 5, "offset": 0},
                "operator": "crosses_below",
                "right": {"type": "ema", "period": 15, "offset": 0},
                "enabled": True,
            }
        ],
    },
}


class TestBacktestOptimizer(unittest.TestCase):
    def test_extract_and_patch_python_and_visual_params_and_reject_invalid_keys(self) -> None:
        py_spec = strategy_registry.create("range_breakout_volume_surge").metadata()
        py_tunable = extract_tunable_params(
            strategy_mode="python",
            strategy_spec=py_spec,
            bt_mode="portfolio",
        )
        py_keys = {p["key"] for p in py_tunable}
        self.assertIn("param:vol_multiplier", py_keys)
        self.assertIn("param:high_range_period", py_keys)
        self.assertIn("risk:stop_loss_pct", py_keys)
        self.assertIn("risk:max_open_positions", py_keys)

        # Individual mode hides portfolio-only max_open_positions
        indiv_tunable = extract_tunable_params(
            strategy_mode="visual",
            rule_def=SAMPLE_VISUAL_RULE,
            bt_mode="individual",
        )
        vis_keys = {p["key"] for p in indiv_tunable}
        self.assertIn("rule:entry.0.left.period", vis_keys)
        self.assertIn("rule:entry.0.right.period", vis_keys)
        self.assertIn("rule:exit.0.left.period", vis_keys)
        self.assertIn("risk:stop_loss_pct", vis_keys)
        self.assertNotIn("risk:max_open_positions", vis_keys)

        # Apply patch without mutating original rule_def
        _, patched_rule, patched_risk = apply_candidate_to_config(
            {"rule:entry.0.left.period": 8, "risk:stop_loss_pct": 4.5},
            base_params={},
            base_rule_def=SAMPLE_VISUAL_RULE,
            base_risk={"stop_loss_pct": 3.0, "take_profit_pct": 8.0, "max_open_positions": 5},
        )
        assert patched_rule is not None
        self.assertEqual(patched_rule["entry"]["conditions"][0]["left"]["period"], 8)
        self.assertEqual(SAMPLE_VISUAL_RULE["entry"]["conditions"][0]["left"]["period"], 5)
        self.assertEqual(patched_risk["stop_loss_pct"], 4.5)

        # Reject malformed/traversal keys
        with self.assertRaises(ValueError):
            expand_param_space([{"key": "rule:__class__.__init__", "min": 1, "max": 2, "step": 1}])

    def test_python_portfolio_date_split_grid_heatmap_and_no_disk_pollution(self) -> None:
        bars_map = {
            "S1": _make_synthetic_daily_bars("S1", n_days=140, phase=0.0, base=120.0),
            "S2": _make_synthetic_daily_bars("S2", n_days=140, phase=4.0, base=240.0),
        }

        def fake_fetcher(sym: str, exch: str, tf: str, fd: str, td: str) -> List[Dict[str, Any]]:
            return bars_map[sym.upper()]

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            hist = HistoricalDataManager(db_path=tmp / "hist.db", parquet_dir=tmp / "parquet")
            runs_file = tmp / "runs.json"
            p_engine = PortfolioBacktestEngine(hist_manager=hist, runs_file=runs_file)
            opt = BacktestOptimizer(engine=p_engine)

            res = opt.run(
                mode="portfolio",
                symbols=["S1", "S2"],
                strategy="ema_crossover",
                timeframe="1day",
                from_date="2025-01-01",
                to_date="2025-09-30",
                initial_capital=200000.0,
                charges_profile="zero",
                param_space=[
                    {"key": "param:fast_period", "label": "Fast EMA", "type": "int", "min": 5, "max": 9, "step": 2},
                    {"key": "param:slow_period", "label": "Slow EMA", "type": "int", "min": 14, "max": 20, "step": 3},
                ],
                search_method="grid",
                validation_mode="date_split",
                train_ratio=0.65,
                objective="calmar",
                min_trades=1,
                top_k_oos=4,
                fetcher=fake_fetcher,
            )

            self.assertTrue(res["ok"])
            self.assertEqual(res["total_grid_size"], 9)
            self.assertEqual(res["evaluated_trials"], 9)
            self.assertEqual(res["oos_validated_count"], 4)
            self.assertIsNotNone(res["heatmap"])
            self.assertEqual(len(res["heatmap"]["cells"]), 9)
            self.assertIsNotNone(res["trials"][0]["oos_metrics"])
            self.assertIsNotNone(res["trials"][0]["stability_score"])
            # Intermediate optimizer trials MUST NOT pollute runs.json!
            self.assertFalse(runs_file.exists())

    def test_visual_strategy_individual_mode_symbol_split_and_walk_forward(self) -> None:
        bars_map = {
            "A1": _make_synthetic_daily_bars("A1", n_days=160, phase=0.0, base=100.0),
            "A2": _make_synthetic_daily_bars("A2", n_days=160, phase=3.0, base=150.0),
            "B1": _make_synthetic_daily_bars("B1", n_days=160, phase=6.0, base=180.0),
            "B2": _make_synthetic_daily_bars("B2", n_days=160, phase=9.0, base=220.0),
        }

        def fake_fetcher(sym: str, exch: str, tf: str, fd: str, td: str) -> List[Dict[str, Any]]:
            return bars_map[sym.upper()]

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            hist = HistoricalDataManager(db_path=tmp / "hist.db", parquet_dir=tmp / "parquet")
            p_engine = PortfolioBacktestEngine(hist_manager=hist, runs_file=tmp / "runs.json")
            opt = BacktestOptimizer(engine=p_engine)

            # 1) Symbol Split in Individual mode on a Visual Strategy
            sym_res = opt.run(
                mode="individual",
                symbols=["A1", "A2"],
                oos_symbols=["A2", "B1", "B2"],  # A2 overlap auto-excluded!
                strategy="visual:inline",
                rule_def=SAMPLE_VISUAL_RULE,
                timeframe="1day",
                from_date="2025-01-01",
                to_date="2025-10-31",
                initial_capital=100000.0,
                charges_profile="zero",
                param_space=[
                    {"key": "rule:entry.0.left.period", "label": "Fast EMA", "type": "int", "min": 4, "max": 8, "step": 2},
                    {"key": "risk:stop_loss_pct", "label": "Stop Loss %", "type": "float", "min": 2.0, "max": 4.0, "step": 1.0},
                ],
                search_method="grid",
                validation_mode="symbol_split",
                objective="profit_factor",
                min_trades=1,
                top_k_oos=3,
                fetcher=fake_fetcher,
            )
            self.assertTrue(sym_res["ok"])
            self.assertEqual(sym_res["mode"], "individual")
            self.assertEqual(sym_res["strategy_mode"], "visual")
            self.assertEqual(sym_res["is_symbols"], ["A1", "A2"])
            self.assertEqual(sym_res["oos_symbols"], ["B1", "B2"])
            self.assertIsNotNone(sym_res["trials"][0]["oos_metrics"])

            # 2) Rolling Walk-Forward Optimization across 3 folds
            wf_res = opt.run(
                mode="portfolio",
                symbols=["A1", "A2"],
                strategy="visual:inline",
                rule_def=SAMPLE_VISUAL_RULE,
                timeframe="1day",
                from_date="2025-01-01",
                to_date="2025-10-31",
                initial_capital=200000.0,
                charges_profile="zero",
                param_space=[
                    {"key": "rule:entry.0.left.period", "label": "Fast EMA", "type": "int", "min": 4, "max": 8, "step": 2},
                    {"key": "risk:stop_loss_pct", "label": "Stop Loss %", "type": "float", "min": 2.0, "max": 4.0, "step": 2.0},
                ],
                search_method="random",
                max_trials=4,
                validation_mode="walk_forward",
                wf_folds=3,
                wf_mode="rolling",
                train_ratio=0.65,
                objective="composite",
                min_trades=1,
                fetcher=fake_fetcher,
            )
            self.assertTrue(wf_res["ok"])
            wf = wf_res.get("walk_forward")
            self.assertIsNotNone(wf)
            assert wf is not None
            self.assertEqual(len(wf["folds"]), 3)
            self.assertGreater(len(wf["stitched_equity_curve"]), 5)
            self.assertIn(wf["verdict"], {"Robust Out-of-Sample", "Borderline — Review Closely", "Likely Overfit"})

    def test_cancellation_stops_optimization_cleanly(self) -> None:
        bars_map = {"S1": _make_synthetic_daily_bars("S1", n_days=80)}
        ev = threading.Event()
        ev.set()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            hist = HistoricalDataManager(db_path=tmp / "hist.db", parquet_dir=tmp / "parquet")
            p_engine = PortfolioBacktestEngine(hist_manager=hist, runs_file=tmp / "runs.json")
            opt = BacktestOptimizer(engine=p_engine)
            with self.assertRaises(JobCancelledError):
                opt.run(
                    mode="portfolio",
                    symbols=["S1"],
                    strategy="ema_crossover",
                    timeframe="1day",
                    from_date="2025-01-01",
                    to_date="2025-06-30",
                    param_space=[{"key": "param:fast_period", "type": "int", "min": 5, "max": 9, "step": 2}],
                    fetcher=lambda *a, **kw: bars_map["S1"],
                    cancel_event=ev,
                )

    def test_bayesian_tpe_date_split_and_walk_forward(self) -> None:
        bars_map = {
            "S1": _make_synthetic_daily_bars("S1", n_days=160, phase=0.0, base=120.0),
            "S2": _make_synthetic_daily_bars("S2", n_days=160, phase=4.5, base=210.0),
        }

        def fake_fetcher(sym: str, exch: str, tf: str, fd: str, td: str) -> List[Dict[str, Any]]:
            return bars_map[sym.upper()]

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            hist = HistoricalDataManager(db_path=tmp / "hist.db", parquet_dir=tmp / "parquet")
            p_engine = PortfolioBacktestEngine(hist_manager=hist, runs_file=tmp / "runs.json")
            opt = BacktestOptimizer(engine=p_engine)

            # 1) Bayesian TPE on 36-combo space capped to 14 adaptive trials
            res = opt.run(
                mode="portfolio",
                symbols=["S1", "S2"],
                strategy="ema_crossover",
                timeframe="1day",
                from_date="2025-01-01",
                to_date="2025-10-31",
                initial_capital=250000.0,
                charges_profile="zero",
                param_space=[
                    {"key": "param:fast_period", "label": "Fast EMA", "type": "int", "min": 4, "max": 14, "step": 2},
                    {"key": "param:slow_period", "label": "Slow EMA", "type": "int", "min": 16, "max": 26, "step": 2},
                ],
                search_method="bayesian",
                max_trials=14,
                seed=7,
                validation_mode="date_split",
                train_ratio=0.65,
                objective="calmar",
                min_trades=1,
                top_k_oos=4,
                fetcher=fake_fetcher,
            )

            self.assertTrue(res["ok"])
            self.assertEqual(res["search_method"], "bayesian")
            self.assertEqual(res["total_grid_size"], 36)
            self.assertEqual(res["evaluated_trials"], 14)
            # Zero duplicate parameter combinations evaluated
            seen_params = {
                (t["params"]["param:fast_period"], t["params"]["param:slow_period"])
                for t in res["trials"]
            }
            self.assertEqual(len(seen_params), 14)
            # Bayesian history records both warmup exploration & TPE adaptive phases
            hist_pts = res["bayesian_history"]
            self.assertEqual(len(hist_pts), 14)
            phases = {p["phase"] for p in hist_pts}
            self.assertIn("explore", phases)
            self.assertIn("tpe", phases)
            # Running best score must be monotonically non-decreasing
            for i in range(1, len(hist_pts)):
                self.assertGreaterEqual(hist_pts[i]["best_score"], hist_pts[i - 1]["best_score"])
            # Auto-attached Monte Carlo stress summary present
            self.assertIsNotNone(res.get("monte_carlo"))
            self.assertTrue(res["monte_carlo"]["ok"])

            # 2) Bayesian TPE in Rolling Walk-Forward mode on Visual strategy
            wf_res = opt.run(
                mode="individual",
                symbols=["S1", "S2"],
                strategy="visual:inline",
                rule_def=SAMPLE_VISUAL_RULE,
                timeframe="1day",
                from_date="2025-01-01",
                to_date="2025-10-31",
                initial_capital=100000.0,
                charges_profile="zero",
                param_space=[
                    {"key": "rule:entry.0.left.period", "label": "Fast EMA", "type": "int", "min": 3, "max": 9, "step": 2},
                    {"key": "risk:stop_loss_pct", "label": "Stop Loss %", "type": "float", "min": 1.5, "max": 4.5, "step": 1.0},
                ],
                search_method="bayesian",
                max_trials=8,
                seed=11,
                validation_mode="walk_forward",
                wf_folds=3,
                wf_mode="rolling",
                train_ratio=0.65,
                objective="composite",
                min_trades=1,
                fetcher=fake_fetcher,
            )
            self.assertTrue(wf_res["ok"])
            self.assertEqual(wf_res["search_method"], "bayesian")
            self.assertEqual(wf_res["mc_source"], "walk_forward_oos")
            self.assertEqual(len(wf_res["walk_forward"]["folds"]), 3)
            self.assertEqual(len(wf_res["bayesian_history"]), 8)
            self.assertTrue(wf_res["monte_carlo"]["ok"])

    def test_monte_carlo_stress_engine_statistics_and_bounds(self) -> None:
        trades = [
            {"pnl": 4200.0 if i % 3 != 0 else -1800.0, "entry_price": 500.0, "exit_price": 510.0, "qty": 100}
            for i in range(30)
        ]

        mc_clean = run_monte_carlo_stress_test(
            trades,
            initial_capital=500000.0,
            simulations=400,
            mode="shuffle",
            skip_trade_pct=0.0,
            extra_slippage_bps=0.0,
            seed=42,
        )
        self.assertTrue(mc_clean["ok"])
        self.assertFalse(mc_clean["insufficient_trades"])
        # Quantile ordering invariant
        for metric in ("final_equity", "return_pct", "max_drawdown_pct"):
            q = mc_clean[metric]
            self.assertLessEqual(q["p5"], q["p25"])
            self.assertLessEqual(q["p25"], q["p50"])
            self.assertLessEqual(q["p50"], q["p75"])
            self.assertLessEqual(q["p75"], q["p95"])
        self.assertGreater(len(mc_clean["fan_curve"]), 5)
        self.assertEqual(sum(b["count"] for b in mc_clean["dd_histogram"]), 400)

        # Extra slippage must strictly lower median return
        mc_slip = run_monte_carlo_stress_test(
            trades,
            initial_capital=500000.0,
            simulations=400,
            mode="shuffle",
            skip_trade_pct=0.0,
            extra_slippage_bps=30.0,
            seed=42,
        )
        self.assertLess(mc_slip["return_pct"]["p50"], mc_clean["return_pct"]["p50"])

        # Resample + dropout + server-side clamping verification
        mc_clamped = run_monte_carlo_stress_test(
            trades,
            initial_capital=500000.0,
            simulations=99999,  # Clamped to 2000
            mode="resample",
            skip_trade_pct=85.0,  # Clamped to 30.0
            extra_slippage_bps=500.0,  # Clamped to 100.0
            seed=99,
        )
        self.assertEqual(mc_clamped["config"]["simulations"], 2000)
        self.assertEqual(mc_clamped["config"]["skip_trade_pct"], 30.0)
        self.assertEqual(mc_clamped["config"]["extra_slippage_bps"], 100.0)
        self.assertLess(mc_clamped["config"]["avg_trades_per_sim"], 25.0)

        # Insufficient trades handled cleanly
        mc_empty = run_monte_carlo_stress_test([], initial_capital=500000.0)
        self.assertTrue(mc_empty["ok"])
        self.assertTrue(mc_empty["insufficient_trades"])
        self.assertEqual(mc_empty["verdict"], "Insufficient Trades")


if __name__ == "__main__":
    unittest.main()
