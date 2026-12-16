"""
tests/test_rs_indicator_and_strategy.py
=======================================
Comprehensive unit & integration tests for:
1. Relative Strength (RS) indicator formula, causal alignment, custom benchmarks, and plugin contracts.
2. Confirmed 10/3 swing-high horizontal resistance (strict zero look-ahead).
3. RS_Supertrend_RSI_Horizontal_Breakout strategy (freeze/unfreeze/re-freeze, breakout entry,
   2-of-3 filter exit, load-time contracts, and end-to-end BacktestEngine next-bar-open fills).
4. Visual Rule Builder & Safe Formula Engine RS integration (including Heikin-Ashi forwarding).
"""

from __future__ import annotations

import math
import unittest
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from backtest.engine import BacktestEngine
from backtest.registry import StrategyRegistry
from backtest.strategies.rs_supertrend_rsi_horizontal_breakout import (
    RSSupertrendRSIHorizontalBreakoutStrategy,
    compute_confirmed_swing_high_resistance,
)
from indicators.contracts import build_synthetic_candles, run_indicator_contracts, run_strategy_contracts
from indicators.custom.relative_strength import RelativeStrengthIndicator
from indicators.registry import IndicatorRegistry
from indicators.toolkit import (
    IndicatorToolkit,
    compute_relative_strength_series,
    make_historical_benchmark_resolver,
    normalize_benchmark_symbol,
)
from rules.engine import CompiledVisualScreen, CompiledVisualStrategy
from rules.formula import evaluate_formula_condition, evaluate_formula_series, validate_formula


def _make_business_dates(n: int, start: date = date(2024, 1, 1)) -> List[str]:
    out: List[str] = []
    cur = start
    while len(out) < n:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _make_bars_from_closes(
    closes: List[float],
    *,
    highs: Optional[List[float]] = None,
    lows: Optional[List[float]] = None,
    opens: Optional[List[float]] = None,
    dates: Optional[List[str]] = None,
    volume: int = 500_000,
) -> List[Dict[str, Any]]:
    n = len(closes)
    ds = dates if dates is not None else _make_business_dates(n)
    bars: List[Dict[str, Any]] = []
    for i in range(n):
        c = float(closes[i])
        o = float(opens[i]) if opens is not None else (float(closes[i - 1]) if i > 0 else c)
        h = float(highs[i]) if highs is not None else max(o, c) * 1.005
        l = float(lows[i]) if lows is not None else min(o, c) * 0.995
        h = max(h, o, c)
        l = min(l, o, c)
        bars.append(
            {
                "trade_date": ds[i],
                "ts_ist": f"{ds[i]}T15:30:00+05:30",
                "open": round(o, 4),
                "high": round(h, 4),
                "low": round(l, 4),
                "close": round(c, 4),
                "volume": volume,
                "oi": 0,
            }
        )
    return bars


class _FakeHistManager:
    """In-memory HistoricalDataManager stub serving stock and benchmark candles cleanly."""

    def __init__(self, store: Dict[str, List[Dict[str, Any]]]) -> None:
        self._store = {k.upper(): list(v) for k, v in store.items()}
        self.downloaded_symbols: List[str] = []

    def download(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        provider: Optional[str] = None,
        adjustment_mode: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        sym_u = symbol.strip().upper()
        self.downloaded_symbols.append(sym_u)
        return {
            "symbol": sym_u,
            "exchange": exchange.strip().upper(),
            "timeframe": timeframe,
            "provider": provider or "yfinance",
            "adjustment_mode": adjustment_mode or "raw",
            "api_calls_made": 0,
            "existing_days_skipped": 0,
        }

    def get_records(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        view: str = "full",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        sym_u = symbol.strip().upper()
        rows = list(self._store.get(sym_u, []))
        if from_date:
            rows = [r for r in rows if str(r.get("trade_date", "")) >= from_date]
        if to_date:
            rows = [r for r in rows if str(r.get("trade_date", "")) <= to_date]
        return {"rows": rows, "adjustment_mode": kwargs.get("adjustment_mode") or "raw"}

    def list_corporate_actions(self, symbol: str, exchange: str) -> List[Dict[str, Any]]:
        return []

    def get_corporate_action_sync_status(self, symbol: str, exchange: str) -> Optional[Dict[str, Any]]:
        return None

    def storage_info(self) -> Dict[str, Any]:
        return {"active_mode": "memory", "backend": "memory", "db_path": ":memory:"}


class TestRelativeStrengthIndicator(unittest.TestCase):
    def test_exact_rs_formula_precision(self) -> None:
        n = 80
        dates = _make_business_dates(n)
        stock_closes = [100.0 * (1.003 ** i) * (1.0 + 0.02 * math.sin(i * 0.25)) for i in range(n)]
        bench_closes = [20000.0 * (1.001 ** i) * (1.0 + 0.01 * math.cos(i * 0.2)) for i in range(n)]
        stock_bars = _make_bars_from_closes(stock_closes, dates=dates)
        bench_bars = _make_bars_from_closes(bench_closes, dates=dates)

        for period in (14, 55):
            rs = compute_relative_strength_series(stock_bars, bench_bars, period=period)
            self.assertEqual(len(rs), n)
            for i in range(period):
                self.assertIsNone(rs[i], f"Expected None during warmup bar {i} for period={period}")
            for i in range(period, n):
                expected = (
                    (stock_bars[i]["close"] / stock_bars[i - period]["close"])
                    / (bench_bars[i]["close"] / bench_bars[i - period]["close"])
                    - 1.0
                ) * 100.0
                self.assertIsNotNone(rs[i])
                self.assertAlmostEqual(float(rs[i]), expected, places=9)

    def test_strictly_causal_timestamp_alignment_and_zero_lookahead(self) -> None:
        dates = _make_business_dates(30)
        stock_closes = [100.0 + i * 2.0 for i in range(30)]
        bench_closes = [1000.0 + i * 5.0 for i in range(30)]
        stock_bars = _make_bars_from_closes(stock_closes, dates=dates)
        # Drop benchmark bar at index 15 to verify causal backward as-of carry-forward
        bench_bars = [b for idx, b in enumerate(_make_bars_from_closes(bench_closes, dates=dates)) if idx != 15]

        rs_orig = compute_relative_strength_series(stock_bars, bench_bars, period=5)
        # At bar 15, benchmark should use bar 14's close (never bar 16's future close!)
        expected_15 = (
            (stock_bars[15]["close"] / stock_bars[10]["close"])
            / (bench_closes[14] / bench_closes[10])
            - 1.0
        ) * 100.0
        self.assertAlmostEqual(float(rs_orig[15]), expected_15, places=9)

        # Mutate all benchmark bars AFTER index 15 dramatically; RS[0..15] must be bit-identical
        bench_mutated = [dict(b) for b in bench_bars]
        for b in bench_mutated:
            if b["trade_date"] > dates[15]:
                b["close"] = float(b["close"]) * 3.5
        rs_mut = compute_relative_strength_series(stock_bars, bench_mutated, period=5)
        for i in range(16):
            self.assertEqual(rs_orig[i], rs_mut[i], f"Look-ahead leak at index {i}")

    def test_toolkit_custom_benchmark_switching_and_caching(self) -> None:
        dates = _make_business_dates(70)
        stock_bars = _make_bars_from_closes([100.0 * (1.004 ** i) for i in range(70)], dates=dates)
        nifty50_bars = _make_bars_from_closes([20000.0 * (1.001 ** i) for i in range(70)], dates=dates)
        nifty500_bars = _make_bars_from_closes([18000.0 * (1.006 ** i) for i in range(70)], dates=dates)
        custom_asset_bars = _make_bars_from_closes([500.0 * (1.002 ** i) for i in range(70)], dates=dates)

        calls: List[str] = []

        def resolver(sym: str) -> List[Dict[str, Any]]:
            norm = normalize_benchmark_symbol(sym)
            calls.append(norm)
            return {
                "NIFTY 50": nifty50_bars,
                "NIFTY 500": nifty500_bars,
                "RELIANCE": custom_asset_bars,
            }.get(norm, [])

        tk = IndicatorToolkit(stock_bars, benchmark_resolver=resolver)
        rs_n50 = tk.rs(55, benchmark="NIFTY 50")
        rs_n50_alias = tk.rs(55, benchmark="^NSEI")
        rs_n500 = tk.rs(55, benchmark="NIFTY 500")
        rs_custom = tk.rs(55, benchmark="RELIANCE")

        # Outperforms NIFTY 50 (+0.4%/bar vs +0.1%/bar) -> positive RS
        self.assertGreater(float(rs_n50[-1]), 0.0)
        # Alias hits cache (no second resolver call for NIFTY 50)
        self.assertEqual(rs_n50, rs_n50_alias)
        # Underperforms NIFTY 500 (+0.4%/bar vs +0.6%/bar) -> negative RS
        self.assertLess(float(rs_n500[-1]), 0.0)
        # Outperforms custom asset RELIANCE -> positive RS
        self.assertGreater(float(rs_custom[-1]), 0.0)
        self.assertEqual(calls, ["NIFTY 50", "NIFTY 500", "RELIANCE"])

    def test_plugin_registry_and_indicator_contracts(self) -> None:
        reg = IndicatorRegistry()
        reg.refresh_if_changed(force=True)
        ind_ids = [item["id"] for item in reg.list_indicators()]
        self.assertIn("rs", ind_ids)
        ind = reg.get("rs")
        self.assertEqual(ind.__class__.__name__, "RelativeStrengthIndicator")

        report = run_indicator_contracts(RelativeStrengthIndicator())
        self.assertTrue(report.get("passed"), f"RS indicator contract failures: {report}")


class TestConfirmedSwingHighResistance(unittest.TestCase):
    def test_10_3_pivot_confirmation_delay_and_zero_lookahead(self) -> None:
        # 40 bars with a single unambiguous swing high at index 15 (high = 150)
        n = 40
        highs = [100.0 + (i % 4) for i in range(n)]
        highs[15] = 150.0
        # Ensure bars 16, 17, 18 are strictly below 150
        highs[16] = 140.0
        highs[17] = 135.0
        highs[18] = 132.0
        # Add a breakout bar at index 22 closing above 150
        highs[22] = 158.0
        closes = [h - 1.0 for h in highs]
        closes[22] = 155.0
        bars = _make_bars_from_closes(closes, highs=highs)

        res = compute_confirmed_swing_high_resistance(bars, left_bars=10, right_bars=3)
        # Pivot at p=15 MUST NOT be visible at indices 15, 16, 17
        for idx in range(18):
            self.assertIsNone(res[idx], f"Resistance leaked early at bar {idx}: {res[idx]}")
        # Pivot at p=15 becomes confirmed at index 15 + 3 = 18
        self.assertEqual(res[18], 150.0)
        # At breakout bar 22, resistance is still 150.0 (excludes bar 22 itself)
        self.assertEqual(res[22], 150.0)

        # Truncation invariance: truncating after bar 20 must give identical prefix
        res_trunc = compute_confirmed_swing_high_resistance(bars[:21], left_bars=10, right_bars=3)
        self.assertEqual(res[:21], res_trunc)


class TestRSSupertrendRSIHorizontalBreakoutStrategy(unittest.TestCase):
    def test_registry_discovery_and_strategy_contracts(self) -> None:
        reg = StrategyRegistry()
        reg.refresh_if_changed(force=True)
        strat_ids = [item["id"] for item in reg.list_strategies()]
        self.assertIn("rs_supertrend_rsi_horizontal_breakout", strat_ids)
        strat = reg.create("rs_supertrend_rsi_horizontal_breakout")
        self.assertEqual(strat.name, "RS_Supertrend_RSI_Horizontal_Breakout")
        self.assertEqual(strat.__class__.__name__, "RSSupertrendRSIHorizontalBreakoutStrategy")

        report = run_strategy_contracts(RSSupertrendRSIHorizontalBreakoutStrategy)
        self.assertTrue(report.get("passed"), f"Strategy contract failures: {report}")

    def _build_breakout_and_exit_scenario(self) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Construct a deterministic 160-bar daily series that exercises:
        - Warm-up phase with an established 10/3 swing-high resistance
        - Alignment of all 3 filters (RS(55) > 0, RSI(14) > 50, Supertrend(10, HL2, 3) bullish)
          -> freezing the confirmed 10/3 swing-high resistance
        - Pullback where a filter fails -> unfreezing resistance, followed by re-alignment & re-freezing
        - Breakout candle closing strictly above frozen resistance -> entry signal
        - Single-filter dip (only 1 filter fails) -> NO exit
        - Sharp reversal where >= 2 of 3 filters fail -> exit signal
        """
        n = 160
        dates = _make_business_dates(n)
        # Benchmark grows very gently (+0.05%/bar)
        bench_closes = [20000.0 * (1.0005 ** i) for i in range(n)]

        # Construct stock path carefully:
        stock_closes: List[float] = []
        stock_highs: List[float] = []
        stock_lows: List[float] = []
        for i in range(n):
            if i < 65:
                # Base accumulation: drift gently around 100..112 with a clean peak at bar 50
                base = 100.0 + i * 0.15
                if i == 50:
                    c, h, l = 114.0, 118.0, 111.0
                elif 40 <= i < 50:
                    c, h, l = base, base + 1.0, base - 1.0
                elif 51 <= i <= 54:
                    c, h, l = 111.0 - (i - 50) * 0.5, 113.0, 108.0
                else:
                    c, h, l = base, base + 1.0, base - 1.0
            elif i < 82:
                # Rising trend below 118 resistance so all 3 filters align -> freezes 118.0
                step = i - 65
                c = 110.0 + step * 0.42  # climbs to ~116.7 (below 118)
                h = min(117.4, c + 0.6)
                l = c - 0.8
            elif i < 94:
                # Sharp temporary dip to force RSI(14) <= 50 and/or Supertrend bearish (unfreeze test!)
                step = i - 82
                c = 116.5 - step * 1.4
                h = c + 0.6
                l = c - 0.8
            elif i < 116:
                # Strong recovery forming a fresh 10/3 swing high at bar 104 (high = 124.0)
                if i < 104:
                    step = i - 94
                    c = 102.0 + step * 2.0
                    h = c + 0.8
                    l = c - 0.8
                elif i == 104:
                    c, h, l = 122.5, 124.0, 120.5
                elif i <= 108:
                    # 4 right bars strictly below 124.0 -> confirms 10/3 pivot at bar 107
                    c = 121.0 + (i - 104) * 0.2
                    h = 122.8
                    l = 119.8
                else:
                    # Stay right below 124.0 while all 3 filters are valid (frozen resistance = 124.0)
                    c = 122.2 + (i - 108) * 0.18
                    h = min(123.6, c + 0.4)
                    l = c - 0.5
            elif i == 116:
                # Clean breakout candle closing strictly above 124.0
                c, h, l = 127.5, 128.5, 123.5
            elif i < 132:
                # Follow-through rally after breakout
                step = i - 116
                c = 127.5 + step * 1.2
                h = c + 1.0
                l = c - 0.8
            else:
                # Sustained downtrend causing RSI(14) <= 50, Supertrend bearish, and RS(55) <= 0
                step = i - 132
                c = max(70.0, 145.5 - step * 2.6)
                h = c + 0.8
                l = c - 1.2
            stock_closes.append(c)
            stock_highs.append(max(h, c))
            stock_lows.append(min(l, c))

        stock_bars = _make_bars_from_closes(stock_closes, highs=stock_highs, lows=stock_lows, dates=dates)
        bench_bars = _make_bars_from_closes(bench_closes, dates=dates)
        return stock_bars, bench_bars

    def test_freeze_unfreeze_breakout_and_two_of_three_exit_rules(self) -> None:
        stock_bars, bench_bars = self._build_breakout_and_exit_scenario()
        tk = IndicatorToolkit(
            stock_bars,
            benchmark_candles={"NIFTY 50": bench_bars},
        )
        strat = RSSupertrendRSIHorizontalBreakoutStrategy()
        params = strat.resolve_params({})
        strat.prepare(stock_bars, params, tk)

        ind = strat.get_indicator_series()
        rs_s = ind["RS(55,NIFTY 50)"]
        rsi_s = ind["RSI(14)"]
        st_dir = ind["Supertrend_Dir(10,3)"]
        frozen = ind["FrozenResistance"]
        active_cnt = ind["ActiveFiltersPassed"]

        entries = [i for i in range(len(stock_bars)) if strat.signal_at(i, stock_bars[i])[0]]
        exits = [i for i in range(len(stock_bars)) if strat.signal_at(i, stock_bars[i])[1]]

        # 1. Verify freeze happened in the first 3-filter window, then unfroze on the pullback
        had_first_freeze = any(frozen[i] is not None for i in range(70, 82))
        unfroze_on_pullback = any(frozen[i] is None for i in range(83, 95))
        self.assertTrue(had_first_freeze, "Expected resistance to freeze when all 3 filters aligned before pullback")
        self.assertTrue(unfroze_on_pullback, "Expected frozen resistance to reset (None) when filter failed before breakout")

        # 2. Verify re-freeze locked onto the most recent confirmed 10/3 swing high when all 3 filters re-aligned
        #    and did NOT drift to a newer pivot while all 3 filters remained valid (strict Rule 3A freeze!)
        first_realign = next(
            i for i in range(95, 117)
            if active_cnt[i] == 3.0 and ind["PivotResistance(10/3)"][i] is not None
        )
        expected_refrozen = ind["PivotResistance(10/3)"][first_realign]
        self.assertIsNotNone(expected_refrozen)
        self.assertEqual(
            frozen[first_realign],
            expected_refrozen,
            f"Expected freeze on first re-alignment bar {first_realign} to lock {expected_refrozen}",
        )
        # Ensure frozen resistance stays locked on subsequent bars while all 3 filters stay valid
        for j in range(first_realign, 117):
            if active_cnt[j] == 3.0:
                self.assertEqual(frozen[j], expected_refrozen)
            else:
                break
        self.assertTrue(any(100 <= idx <= 118 for idx in entries), f"Expected breakout entry in rally; entries={entries}")

        # 3. Verify every entry satisfies ALL 3 filters AND close > frozen resistance
        for idx in entries:
            self.assertGreater(float(rs_s[idx]), 0.0)
            self.assertGreater(float(rsi_s[idx]), 50.0)
            self.assertEqual(int(st_dir[idx]), 1)
            self.assertIsNotNone(frozen[idx])
            self.assertGreater(float(stock_bars[idx]["close"]), float(frozen[idx]))

        # 4. Verify exit rule: exit is True IFF >= 2 of 3 filters fail (i.e. active_cnt <= 1)
        self.assertTrue(any(idx > 116 for idx in exits), "Expected exit signal after post-breakout reversal")
        for idx in range(len(stock_bars)):
            _, ex = strat.signal_at(idx, stock_bars[idx])
            cnt = active_cnt[idx]
            if cnt is None:
                self.assertFalse(ex)
            elif cnt >= 2:
                # 0 or 1 filter failing must NEVER trigger exit
                self.assertFalse(ex, f"Unexpected exit at bar {idx} when {cnt}/3 filters still valid")
            else:
                # >= 2 filters failing MUST trigger exit
                self.assertTrue(ex, f"Expected exit at bar {idx} when only {cnt}/3 filters valid")

    def test_end_to_end_backtest_engine_with_custom_benchmark_and_next_bar_open(self) -> None:
        stock_bars, bench_bars = self._build_breakout_and_exit_scenario()
        fake_hist = _FakeHistManager({"TESTRS": stock_bars, "NIFTY 500": bench_bars})
        engine = BacktestEngine(hist_manager=fake_hist)

        res = engine.run(
            symbol="TESTRS",
            exchange="NSE",
            strategy="rs_supertrend_rsi_horizontal_breakout",
            params={"benchmark_symbol": "NIFTY 500"},
            timeframe="1day",
            from_date=stock_bars[0]["trade_date"],
            to_date=stock_bars[-1]["trade_date"],
            initial_capital=500000.0,
            stop_loss_pct=0.0,
            take_profit_pct=0.0,
            trailing_sl_pct=0.0,
            slippage_bps=0.0,
            spread_bps=0.0,
            enforce_min_warmup=False,
        )

        self.assertIn("NIFTY 500", fake_hist.downloaded_symbols)
        trades = res.get("trades") or []
        self.assertGreaterEqual(len(trades), 1, "Expected at least one round-trip trade from breakout scenario")

        # Verify single-position non-overlapping trades and exact next-bar-open execution
        date_to_bar = {b["trade_date"]: b for b in stock_bars}
        prev_exit_date = ""
        for tr in trades:
            self.assertEqual(tr["side"], "LONG")
            ent_d = str(tr["entry_date"])[:10]
            ex_d = str(tr["exit_date"])[:10]
            self.assertGreater(ex_d, ent_d, "Exit must occur strictly after entry bar")
            if prev_exit_date:
                self.assertGreaterEqual(ent_d, prev_exit_date, "Single-position invariant violated")
            self.assertAlmostEqual(float(tr["entry_price"]), float(date_to_bar[ent_d]["open"]), places=2)
            self.assertAlmostEqual(float(tr["exit_price"]), float(date_to_bar[ex_d]["open"]), places=2)
            prev_exit_date = ex_d


class TestVisualRulesAndFormulaRSIntegration(unittest.TestCase):
    def test_visual_rule_and_heikin_ashi_rs_evaluation(self) -> None:
        dates = _make_business_dates(70)
        stock_bars = _make_bars_from_closes([100.0 * (1.005 ** i) for i in range(70)], dates=dates)
        bench_bars = _make_bars_from_closes([20000.0 * (1.001 ** i) for i in range(70)], dates=dates)
        fake_hist = _FakeHistManager({"NIFTY 500": bench_bars})
        resolver = make_historical_benchmark_resolver(
            fake_hist,
            timeframe="1day",
            from_date=dates[0],
            to_date=dates[-1],
        )

        rule_def = {
            "id": "vis_rs_test",
            "name": "RS Visual Test",
            "chart_type": "heikin_ashi",
            "entry": {
                "logic": "AND",
                "conditions": [
                    {
                        "left": {"type": "rs", "period": 55, "benchmark": "NIFTY 500", "offset": 0},
                        "operator": ">",
                        "right": {"type": "number", "value": 0},
                        "enabled": True,
                    }
                ],
            },
            "exit": {
                "logic": "OR",
                "conditions": [
                    {
                        "left": {"type": "rs", "period": 55, "benchmark": "NIFTY 500", "offset": 0},
                        "operator": "<",
                        "right": {"type": "number", "value": 0},
                        "enabled": True,
                    }
                ],
            },
        }

        tk = IndicatorToolkit(stock_bars, benchmark_resolver=resolver)
        screen = CompiledVisualScreen(rule_def)
        match = screen.evaluate(stock_bars, {}, tk)
        self.assertTrue(match.matched)
        self.assertIn("rs_55_nifty_500", match.metrics)
        self.assertGreater(float(match.metrics["rs_55_nifty_500"]), 0.0)

        strat = CompiledVisualStrategy(rule_def)
        strat.prepare(stock_bars, {}, tk)
        ent, ex = strat.signal_at(len(stock_bars) - 1, stock_bars[-1])
        self.assertTrue(ent)
        self.assertFalse(ex)

    def test_formula_rs_validation_and_evaluation(self) -> None:
        v1 = validate_formula("RS(55) > 0 and RSI(14) > 50", expect_boolean=True)
        self.assertTrue(v1["valid"], f"Formula validation failed: {v1}")
        v2 = validate_formula('RS(14, "NIFTY 500") > 0', expect_boolean=True)
        self.assertTrue(v2["valid"], f"Custom benchmark formula validation failed: {v2}")

        syn = build_synthetic_candles(80)
        tk = IndicatorToolkit(syn)
        series, watched = evaluate_formula_series("RS(55)", syn, tk)
        expected = tk.rs(55, "NIFTY 50")
        self.assertEqual(len(series), len(expected))
        for a, b in zip(series, expected):
            if a is None or b is None:
                self.assertEqual(a, b)
            else:
                self.assertAlmostEqual(a, b, places=9)
        self.assertIn("RS(55)", watched)

        flags, _ = evaluate_formula_condition("RS(55) > -999", syn, tk)
        self.assertTrue(flags[-1])


if __name__ == "__main__":
    unittest.main()
