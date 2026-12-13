"""
tests/test_range_breakout_strategy_and_paper.py
===============================================
End-to-end verification for the Range Breakout (Volume Surge) strategy across:
1. Shared step-trailing SL math (LONG & SHORT, breakeven at +0.3%, 0.1% steps, monotonic)
2. Intraday bidirectional backtesting (next-bar open entry, hold through opposite breakout,
   strictly 1 open position per symbol, 15:10 IST open-bar square-off & entry cutoff)
3. Daily+ timeframe behavior (LONG allowed & held multi-day with no 15:10 square-off,
   SHORT suppressed on >= 1day)
4. Portfolio `fixed_capital` allocation mode with `capital_per_trade` & `max_open_positions` cap
5. Live Paper Trading (`DeploymentManager`) lifecycle, step-trailing SL ratcheting,
   SQLite persistence of `active_stop`/`trail_steps`, and 15:10 IST square-off
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List

from backtest.engine import BacktestEngine
from backtest.portfolio import PortfolioBacktestEngine
from backtest.registry import strategy_registry
from backtest.risk_rules import (
    compute_step_trailing_stop,
    format_step_stop_reason,
    resolve_effective_entry_side,
)
from config import IST_TZ
from core.historical import HistoricalDataManager
from deploy.manager import DeploymentManager


def _make_intraday_bar(
    ts: datetime,
    o: float,
    h: float,
    l: float,
    c: float,
    v: int,
) -> Dict[str, Any]:
    return {
        "ts_ist": ts.isoformat(timespec="seconds"),
        "trade_date": ts.strftime("%Y-%m-%d"),
        "open": round(o, 4),
        "high": round(h, 4),
        "low": round(l, 4),
        "close": round(c, 4),
        "volume": int(v),
    }


def _make_daily_bar(
    day_iso: str,
    o: float,
    h: float,
    l: float,
    c: float,
    v: int,
) -> Dict[str, Any]:
    return {
        "ts_ist": f"{day_iso}T00:00:00+05:30",
        "trade_date": day_iso,
        "open": round(o, 4),
        "high": round(h, 4),
        "low": round(l, 4),
        "close": round(c, 4),
        "volume": int(v),
    }


class TestRangeBreakoutStrategyAndPaper(unittest.TestCase):
    def test_strategy_registered_with_expected_defaults(self) -> None:
        strategy_registry.refresh_if_changed(force=True)
        strat = strategy_registry.create("range_breakout_volume_surge")
        meta = strat.metadata()
        self.assertEqual(meta["id"], "range_breakout_volume_surge")
        cfg = meta["default_config"]
        self.assertEqual(cfg["timeframe"], "5minute")
        self.assertEqual(cfg["side"], "BOTH")
        self.assertTrue(cfg["short_intraday_only"])
        self.assertEqual(cfg["allocation_mode"], "fixed_capital")
        self.assertEqual(cfg["capital_per_trade"], 100000.0)
        self.assertEqual(cfg["max_open_positions"], 5)
        self.assertEqual(cfg["stop_loss_pct"], 0.5)
        self.assertEqual(cfg["take_profit_pct"], 5.0)
        self.assertEqual(cfg["trail_trigger_pct"], 0.3)
        self.assertEqual(cfg["trail_step_pct"], 0.1)
        self.assertEqual(cfg["intraday_square_off_time"], "15:10")

    def test_step_trailing_stop_long_and_short_math(self) -> None:
        # LONG: entry=100, SL=0.5% (99.50), trigger=0.3% (100.30 -> 100.00), step=0.1%
        s0 = compute_step_trailing_stop(
            entry_price=100.0,
            is_short=False,
            extreme_price=100.29,
            sl_pct=0.5,
            trail_trigger_pct=0.3,
            trail_step_pct=0.1,
        )
        self.assertAlmostEqual(s0.active_stop or 0.0, 99.5, places=4)
        self.assertEqual(s0.trail_steps, -1)
        self.assertFalse(s0.trail_armed)
        self.assertEqual(format_step_stop_reason(s0.trail_steps, 0.5, 0.1), "STOP_LOSS (-0.5%)")

        # Hit +0.3% -> breakeven
        s1 = compute_step_trailing_stop(
            entry_price=100.0,
            is_short=False,
            extreme_price=100.30,
            sl_pct=0.5,
            trail_trigger_pct=0.3,
            trail_step_pct=0.1,
            prev_active_stop=s0.active_stop,
            prev_trail_steps=s0.trail_steps,
        )
        self.assertAlmostEqual(s1.active_stop or 0.0, 100.0, places=4)
        self.assertEqual(s1.trail_steps, 0)
        self.assertTrue(s1.trail_armed)
        self.assertEqual(format_step_stop_reason(s1.trail_steps, 0.5, 0.1), "BREAKEVEN_SL (0.0%)")

        # Hit +0.4% -> SL moves to +0.1% (100.10)
        s2 = compute_step_trailing_stop(
            entry_price=100.0,
            is_short=False,
            extreme_price=100.40,
            sl_pct=0.5,
            trail_trigger_pct=0.3,
            trail_step_pct=0.1,
            prev_active_stop=s1.active_stop,
            prev_trail_steps=s1.trail_steps,
        )
        self.assertAlmostEqual(s2.active_stop or 0.0, 100.10, places=4)
        self.assertEqual(s2.trail_steps, 1)
        self.assertEqual(format_step_stop_reason(s2.trail_steps, 0.5, 0.1), "STEP_TRAILING_SL (+0.1%)")

        # Hit +0.55% -> SL moves to +0.2% (100.20), and pullback never widens SL
        s3 = compute_step_trailing_stop(
            entry_price=100.0,
            is_short=False,
            extreme_price=100.55,
            sl_pct=0.5,
            trail_trigger_pct=0.3,
            trail_step_pct=0.1,
            prev_active_stop=s2.active_stop,
            prev_trail_steps=s2.trail_steps,
        )
        self.assertAlmostEqual(s3.active_stop or 0.0, 100.20, places=4)
        self.assertEqual(s3.trail_steps, 2)

        s4 = compute_step_trailing_stop(
            entry_price=100.0,
            is_short=False,
            extreme_price=100.22,
            sl_pct=0.5,
            trail_trigger_pct=0.3,
            trail_step_pct=0.1,
            prev_active_stop=s3.active_stop,
            prev_trail_steps=s3.trail_steps,
        )
        self.assertAlmostEqual(s4.active_stop or 0.0, 100.20, places=4)
        self.assertEqual(s4.trail_steps, 2)

        # SHORT symmetric mirror: entry=100, SL=100.50, low=99.70 -> 100.00, low=99.50 -> 99.80
        sh0 = compute_step_trailing_stop(
            entry_price=100.0,
            is_short=True,
            extreme_price=99.71,
            sl_pct=0.5,
            trail_trigger_pct=0.3,
            trail_step_pct=0.1,
        )
        self.assertAlmostEqual(sh0.active_stop or 0.0, 100.50, places=4)
        self.assertEqual(sh0.trail_steps, -1)

        sh1 = compute_step_trailing_stop(
            entry_price=100.0,
            is_short=True,
            extreme_price=99.70,
            sl_pct=0.5,
            trail_trigger_pct=0.3,
            trail_step_pct=0.1,
            prev_active_stop=sh0.active_stop,
            prev_trail_steps=sh0.trail_steps,
        )
        self.assertAlmostEqual(sh1.active_stop or 0.0, 100.00, places=4)
        self.assertEqual(sh1.trail_steps, 0)

        sh2 = compute_step_trailing_stop(
            entry_price=100.0,
            is_short=True,
            extreme_price=99.50,
            sl_pct=0.5,
            trail_trigger_pct=0.3,
            trail_step_pct=0.1,
            prev_active_stop=sh1.active_stop,
            prev_trail_steps=sh1.trail_steps,
        )
        self.assertAlmostEqual(sh2.active_stop or 0.0, 99.80, places=4)
        self.assertEqual(sh2.trail_steps, 2)

        # Directionality rule: LONG all TFs, SHORT intraday only
        self.assertEqual(resolve_effective_entry_side("BUY", "BOTH", "1day", short_intraday_only=True), "BUY")
        self.assertIsNone(resolve_effective_entry_side("SELL", "BOTH", "1day", short_intraday_only=True))
        self.assertEqual(resolve_effective_entry_side("SELL", "BOTH", "5minute", short_intraday_only=True), "SELL")

    def test_intraday_backtest_long_step_trail_short_hold_and_1510_squareoff(self) -> None:
        # Build 5-minute intraday session on 2026-04-15 from 09:15 to 15:20 IST
        t0 = datetime(2026, 4, 15, 9, 15, tzinfo=IST_TZ)
        bars: List[Dict[str, Any]] = []

        # 16 calm base bars in range [99.5, 100.5], vol=1000
        for i in range(16):
            bars.append(_make_intraday_bar(t0 + timedelta(minutes=5 * i), 100.0, 100.5, 99.5, 100.0, 1000))

        # Bar 16 (10:35): Bullish Range Breakout with Volume Surge (vol=5000 > 3x SMA(15), close=101.0 > 100.5)
        bars.append(_make_intraday_bar(t0 + timedelta(minutes=5 * 16), 100.1, 101.1, 100.0, 101.0, 5000))

        # Bar 17 (10:40): Next bar opens at 101.0 -> LONG enters at 101.0. High reaches 101.42 (+0.4158% -> SL ratchets to +0.1% = 101.101)
        bars.append(_make_intraday_bar(t0 + timedelta(minutes=5 * 17), 101.0, 101.42, 100.95, 101.30, 1000))

        # Bar 18 (10:45): Dips below stepped SL 101.101 -> exits via STEP_TRAILING_SL (+0.1%)
        bars.append(_make_intraday_bar(t0 + timedelta(minutes=5 * 18), 101.25, 101.30, 101.00, 101.05, 1000))

        # Calm bars until 14:40 so 15-bar volume SMA resets to 1000 and range is [100.8, 101.4]
        cur_t = t0 + timedelta(minutes=5 * 19)
        while (cur_t.hour, cur_t.minute) < (14, 45):
            bars.append(_make_intraday_bar(cur_t, 101.0, 101.4, 100.8, 101.0, 1000))
            cur_t += timedelta(minutes=5)

        # 14:45: Bearish breakdown with Volume Surge (vol=5000, close=100.0 < 100.8)
        bars.append(_make_intraday_bar(datetime(2026, 4, 15, 14, 45, tzinfo=IST_TZ), 101.0, 101.1, 99.9, 100.0, 5000))

        # 14:50: SHORT enters at next bar Open = 100.0; stays within [99.85, 100.20] (neither SL 100.50 nor trigger 99.70 hit)
        bars.append(_make_intraday_bar(datetime(2026, 4, 15, 14, 50, tzinfo=IST_TZ), 100.0, 100.2, 99.85, 99.95, 1000))

        # 14:55: Opposite bullish breakout bar while SHORT is still open (vol=8000, close=100.40) — actually keep high < 100.50 so SL isn't hit;
        # even if close breaks above recent range, SHORT must HOLD (no reversal!)
        bars.append(_make_intraday_bar(datetime(2026, 4, 15, 14, 55, tzinfo=IST_TZ), 100.0, 100.40, 99.95, 100.35, 8000))

        # 15:00 & 15:05: Hold SHORT quietly
        bars.append(_make_intraday_bar(datetime(2026, 4, 15, 15, 0, tzinfo=IST_TZ), 100.2, 100.3, 99.8, 99.9, 1000))
        bars.append(_make_intraday_bar(datetime(2026, 4, 15, 15, 5, tzinfo=IST_TZ), 99.9, 100.1, 99.8, 99.9, 1000))

        # 15:10: Intraday open-bar square-off MUST execute at open=99.85!
        bars.append(_make_intraday_bar(datetime(2026, 4, 15, 15, 10, tzinfo=IST_TZ), 99.85, 100.9, 99.7, 100.8, 1000))

        # 15:15: Post-square-off volume breakout MUST NOT open a new trade!
        bars.append(_make_intraday_bar(datetime(2026, 4, 15, 15, 15, tzinfo=IST_TZ), 101.0, 103.0, 100.9, 102.5, 15000))
        bars.append(_make_intraday_bar(datetime(2026, 4, 15, 15, 20, tzinfo=IST_TZ), 102.6, 103.5, 102.4, 103.0, 1000))

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            hist = HistoricalDataManager(db_path=tmp / "hist.db", parquet_dir=tmp / "parquet")
            engine = BacktestEngine(hist_manager=hist)
            res = engine.run(
                symbol="ALPHA",
                exchange="NSE",
                timeframe="5minute",
                strategy="range_breakout_volume_surge",
                from_date="2026-04-15",
                to_date="2026-04-15",
                initial_capital=100000.0,
                stop_loss_pct=0.5,
                take_profit_pct=5.0,
                trail_trigger_pct=0.3,
                trail_step_pct=0.1,
                intraday_square_off_time="15:10",
                side="BOTH",
                short_intraday_only=True,
                charges_profile="zero",
                slippage_bps=0.0,
                fetcher=lambda *a, **kw: bars,
            )

        trades = res["trades"]
        self.assertEqual(len(trades), 2, f"Expected 2 trades (LONG step-trail + SHORT 15:10 sq-off), got: {trades}")

        t1, t2 = trades[0], trades[1]
        self.assertEqual(t1["side"], "LONG")
        self.assertAlmostEqual(t1["entry_price"], 101.0, places=2)
        self.assertIn("STEP_TRAILING_SL (+0.1%)", t1["exit_reason"])
        self.assertAlmostEqual(t1["exit_price"], 101.0 * 1.001, places=2)

        self.assertEqual(t2["side"], "SHORT")
        self.assertAlmostEqual(t2["entry_price"], 100.0, places=2)
        self.assertEqual(t2["exit_reason"], "INTRADAY_1510_OPEN")
        self.assertAlmostEqual(t2["exit_price"], 99.85, places=2)
        self.assertIn("15:10", t2["exit_date"])

    def test_daily_timeframe_long_only_and_holds_across_days(self) -> None:
        base_day = datetime(2026, 1, 1, tzinfo=IST_TZ)
        bars: List[Dict[str, Any]] = []
        # 16 calm daily bars [99, 101], vol=1000
        for i in range(16):
            d = (base_day + timedelta(days=i)).strftime("%Y-%m-%d")
            bars.append(_make_daily_bar(d, 100.0, 101.0, 99.0, 100.0, 1000))

        # Day 16: Bearish breakdown with huge volume -> MUST BE IGNORED on 1day!
        bars.append(_make_daily_bar((base_day + timedelta(days=16)).strftime("%Y-%m-%d"), 99.5, 100.0, 96.0, 97.0, 6000))
        # Day 17: Calm recovery
        bars.append(_make_daily_bar((base_day + timedelta(days=17)).strftime("%Y-%m-%d"), 97.5, 100.0, 97.0, 99.5, 1000))

        # 15 calm bars so vol SMA settles
        for i in range(18, 33):
            d = (base_day + timedelta(days=i)).strftime("%Y-%m-%d")
            bars.append(_make_daily_bar(d, 100.0, 101.0, 99.0, 100.0, 1000))

        # Day 33: Bullish breakout with volume surge -> enters LONG next day at Open=102.0
        bars.append(_make_daily_bar((base_day + timedelta(days=33)).strftime("%Y-%m-%d"), 100.2, 102.2, 100.0, 102.0, 6000))
        # Day 34: Enters LONG at 102.0, closes at 102.1 (holds across day!)
        bars.append(_make_daily_bar((base_day + timedelta(days=34)).strftime("%Y-%m-%d"), 102.0, 102.2, 101.8, 102.1, 1000))
        # Day 35: Rallies to TP (+5% = 107.10)
        bars.append(_make_daily_bar((base_day + timedelta(days=35)).strftime("%Y-%m-%d"), 102.2, 108.0, 102.0, 107.5, 1200))

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            hist = HistoricalDataManager(db_path=tmp / "hist.db", parquet_dir=tmp / "parquet")
            engine = BacktestEngine(hist_manager=hist)
            res = engine.run(
                symbol="SWING",
                exchange="NSE",
                timeframe="1day",
                strategy="range_breakout_volume_surge",
                from_date="2026-01-01",
                to_date="2026-02-15",
                initial_capital=100000.0,
                stop_loss_pct=0.5,
                take_profit_pct=5.0,
                trail_trigger_pct=0.3,
                trail_step_pct=0.1,
                intraday_square_off_time="15:10",
                side="BOTH",
                short_intraday_only=True,
                charges_profile="zero",
                slippage_bps=0.0,
                fetcher=lambda *a, **kw: bars,
            )

        trades = res["trades"]
        self.assertEqual(len(trades), 1, f"Expected strictly 1 LONG trade on 1day, got: {trades}")
        self.assertEqual(trades[0]["side"], "LONG")
        self.assertIn("TAKE_PROFIT", trades[0]["exit_reason"])
        self.assertAlmostEqual(trades[0]["entry_price"], 102.0, places=2)
        self.assertAlmostEqual(trades[0]["exit_price"], 102.0 * 1.05, places=2)

    def test_portfolio_fixed_capital_and_max_concurrent_cap(self) -> None:
        t0 = datetime(2026, 4, 16, 9, 15, tzinfo=IST_TZ)

        def _series_for(sym: str, offset: float) -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []
            for i in range(16):
                out.append(_make_intraday_bar(t0 + timedelta(minutes=5 * i), 100.0 + offset, 100.5 + offset, 99.5 + offset, 100.0 + offset, 1000))
            # Bar 16: simultaneous bullish breakout across all 3 stocks
            out.append(_make_intraday_bar(t0 + timedelta(minutes=5 * 16), 100.1 + offset, 101.2 + offset, 100.0 + offset, 101.0 + offset, 6000))
            # Bar 17: entry at open=101+offset
            out.append(_make_intraday_bar(t0 + timedelta(minutes=5 * 17), 101.0 + offset, 101.2 + offset, 100.8 + offset, 101.1 + offset, 1000))
            # Bar 18 (15:10): square-off all open positions
            out.append(_make_intraday_bar(datetime(2026, 4, 16, 15, 10, tzinfo=IST_TZ), 101.2 + offset, 101.3 + offset, 101.0 + offset, 101.2 + offset, 1000))
            return out

        series_map = {
            "S1": _series_for("S1", 0.0),
            "S2": _series_for("S2", 10.0),
            "S3": _series_for("S3", 20.0),
        }

        def fake_fetcher(symbol: str, exchange: str, timeframe: str, from_date: str, to_date: str) -> List[Dict[str, Any]]:
            return series_map[symbol.upper()]

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            hist = HistoricalDataManager(db_path=tmp / "hist.db", parquet_dir=tmp / "parquet")
            p_engine = PortfolioBacktestEngine(hist_manager=hist, runs_file=tmp / "runs.json")
            res = p_engine.run(
                mode="portfolio",
                symbols=["S1", "S2", "S3"],
                exchange="NSE",
                strategy="range_breakout_volume_surge",
                timeframe="5minute",
                from_date="2026-04-16",
                to_date="2026-04-16",
                side="BOTH",
                short_intraday_only=True,
                initial_capital=500000.0,
                allocation_mode="fixed_capital",
                capital_per_trade=100000.0,
                max_open_positions=2,
                stop_loss_pct=0.5,
                take_profit_pct=5.0,
                trail_trigger_pct=0.3,
                trail_step_pct=0.1,
                intraday_square_off_time="15:10",
                charges_profile="zero",
                slippage_bps=0.0,
                fetcher=fake_fetcher,
            )

        trades = res["trades"]
        # Max concurrent positions cap = 2, so strictly 2 of the 3 simultaneous breakouts open
        self.assertEqual(len(trades), 2, f"Expected strictly 2 trades due to max_open_positions=2 cap, got: {trades}")
        for tr in trades:
            notional = tr["qty"] * tr["entry_price"]
            self.assertLessEqual(notional, 100000.0 + 1e-6)
            self.assertGreater(notional, 95000.0)
            self.assertEqual(tr["exit_reason"], "INTRADAY_1510_OPEN")
        self.assertEqual(res["deploy_spec"]["allocation_mode"], "fixed_capital")
        self.assertEqual(res["deploy_spec"]["capital_per_trade"], 100000.0)
        self.assertEqual(res["deploy_spec"]["trail_trigger_pct"], 0.3)
        self.assertEqual(res["deploy_spec"]["trail_step_pct"], 0.1)
        self.assertEqual(res["deploy_spec"]["intraday_square_off_time"], "15:10")

    def test_live_paper_deployment_step_trail_persistence_and_1510_squareoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_path = tmp / "deployments.db"
            from execution.oms import PaperExecutionAdapter
            from risk.limits import RiskLimitManager

            risk_mgr = RiskLimitManager(limits_file=tmp / "risk.json")
            risk_mgr.save_limits(
                {
                    "total_capital_inr": 500000.0,
                    "max_capital_per_trade_pct": 25.0,
                    "max_daily_loss_inr": 25000.0,
                    "max_open_positions": 5,
                    "max_gross_exposure_inr": 400000.0,
                    "auto_engage_kill_switch": False,
                }
            )
            mgr = DeploymentManager(
                db_path=db_path,
                risk_mgr=risk_mgr,
                require_live_env_lock=True,
            )
            mgr._paper_adapter = PaperExecutionAdapter(profile="instant")

            dep = mgr.deploy(
                name="Range Breakout Paper Test",
                exec_mode="paper",
                strategy_id="range_breakout_volume_surge",
                symbols=["RELIANCE", "TCS"],
                exchange="NSE",
                timeframe="5minute",
                initial_capital=500000.0,
                allocation_mode="fixed_capital",
                capital_per_trade=100000.0,
                max_open_positions=5,
                stop_loss_pct=0.5,
                take_profit_pct=5.0,
                trail_trigger_pct=0.3,
                trail_step_pct=0.1,
                intraday_square_off_time="15:10",
                side="BOTH",
                short_intraday_only=True,
                charges_profile="zero",
                start_worker=False,
            )["deployment"]
            did = dep["id"]

            # Seed 16 calm historical bars + 1 forming breakout bar on RELIANCE
            t0 = datetime(2026, 4, 15, 9, 15, tzinfo=IST_TZ)
            base_bars = [
                _make_intraday_bar(t0 + timedelta(minutes=5 * i), 100.0, 100.5, 99.5, 100.0, 1000)
                for i in range(16)
            ]
            breakout_bar = _make_intraday_bar(t0 + timedelta(minutes=5 * 16), 100.1, 101.2, 100.0, 101.0, 5000)
            with mgr._lock:
                mgr._runtime[did]["sym_state"]["RELIANCE"] = {
                    "base_bars": list(base_bars),
                    "forming_bar": dict(breakout_bar),
                    "last_ltp": 101.0,
                    "last_sig_key": "",
                    "last_eval_bar_ts": "",
                    "indicator_eval_count": 0,
                }

            # First tick of next candle (10:40 IST) closes the 10:35 breakout bar -> paper BUY entry @ 101.0!
            t_entry = datetime(2026, 4, 15, 10, 40, 2, tzinfo=IST_TZ)
            res1 = mgr.process_ticks(
                did,
                {
                    "RELIANCE": {
                        "symbol": "RELIANCE",
                        "ltp": 101.0,
                        "volume": 200,
                        "ts_ist": t_entry.isoformat(timespec="seconds"),
                    }
                },
                now_ist=t_entry,
            )
            self.assertEqual(len(res1["actions"]), 1)
            self.assertEqual(res1["actions"][0]["side"], "BUY")
            # Fixed capital 100,000 -> qty approx floor(100000 / (101 * 1.005)) = 985
            pos = mgr.get_deployment(did)["deployment"]["positions"][0]
            self.assertEqual(pos["side"], "LONG")
            self.assertAlmostEqual(pos["active_stop"], 101.0 * 0.995, places=2)
            self.assertEqual(pos["trail_steps"], -1)
            self.assertLessEqual(pos["qty"] * pos["entry_price"], 100000.0)

            # Live tick reaches +0.42% (101.425) -> SL ratchets to +0.1% (101.101), trail_steps = 1
            t_up = datetime(2026, 4, 15, 10, 42, 0, tzinfo=IST_TZ)
            mgr.process_ticks(
                did,
                {
                    "RELIANCE": {
                        "symbol": "RELIANCE",
                        "ltp": 101.425,
                        "volume": 500,
                        "ts_ist": t_up.isoformat(timespec="seconds"),
                    }
                },
                now_ist=t_up,
            )
            pos_up = mgr.get_deployment(did)["deployment"]["positions"][0]
            self.assertEqual(pos_up["trail_steps"], 1)
            self.assertTrue(pos_up["trail_armed"])
            self.assertAlmostEqual(pos_up["active_stop"], round(101.0 * 1.001, 2), places=2)

            # Verify SQLite persistence of active_stop & trail_steps across cold reload!
            mgr_reloaded = DeploymentManager(db_path=db_path, require_live_env_lock=True)
            reloaded_pos = mgr_reloaded.get_deployment(did)["deployment"]["positions"][0]
            self.assertEqual(reloaded_pos["trail_steps"], 1)
            self.assertAlmostEqual(reloaded_pos["active_stop"], round(101.0 * 1.001, 2), places=2)

            # Pullback hits stepped SL (101.09 <= 101.101) -> closes with STEP_TRAILING_SL (+0.1%)
            t_hit = datetime(2026, 4, 15, 10, 44, 0, tzinfo=IST_TZ)
            res_exit = mgr.process_ticks(
                did,
                {
                    "RELIANCE": {
                        "symbol": "RELIANCE",
                        "ltp": 101.09,
                        "volume": 600,
                        "ts_ist": t_hit.isoformat(timespec="seconds"),
                    }
                },
                now_ist=t_hit,
            )
            self.assertEqual(len(res_exit["actions"]), 1)
            self.assertEqual(res_exit["actions"][0]["kind"], "trade")
            self.assertIn("STEP_TRAILING_SL (+0.1%)", res_exit["actions"][0]["trade"]["reason"])

            # Now test SHORT breakdown on TCS + 15:10 IST square-off
            tcs_base = [
                _make_intraday_bar(t0 + timedelta(minutes=5 * i), 200.0, 200.5, 199.5, 200.0, 1000)
                for i in range(16)
            ]
            tcs_breakdown = _make_intraday_bar(t0 + timedelta(minutes=5 * 16), 199.9, 200.0, 198.8, 199.0, 5000)
            with mgr._lock:
                mgr._runtime[did]["sym_state"]["TCS"] = {
                    "base_bars": list(tcs_base),
                    "forming_bar": dict(tcs_breakdown),
                    "last_ltp": 199.0,
                    "last_sig_key": "",
                    "last_eval_bar_ts": "",
                    "indicator_eval_count": 0,
                }

            t_short = datetime(2026, 4, 15, 10, 40, 5, tzinfo=IST_TZ)
            res_sh = mgr.process_ticks(
                did,
                {"TCS": {"symbol": "TCS", "ltp": 199.0, "volume": 100, "ts_ist": t_short.isoformat(timespec="seconds")}},
                now_ist=t_short,
            )
            self.assertEqual(res_sh["actions"][0]["side"], "SHORT")
            dep_mid = mgr.get_deployment(did)["deployment"]
            self.assertEqual(len(dep_mid["positions"]), 1)
            self.assertEqual(dep_mid["positions"][0]["side"], "SHORT")

            # At 15:10 IST -> automatic square-off with INTRADAY_1510_OPEN
            t_sq = datetime(2026, 4, 15, 15, 10, 0, tzinfo=IST_TZ)
            res_sq = mgr.process_ticks(
                did,
                {"TCS": {"symbol": "TCS", "ltp": 198.7, "volume": 100, "ts_ist": t_sq.isoformat(timespec="seconds")}},
                now_ist=t_sq,
            )
            self.assertEqual(len(res_sq["actions"]), 1)
            self.assertEqual(res_sq["actions"][0]["kind"], "trade")
            self.assertEqual(res_sq["actions"][0]["trade"]["side"], "COVER")
            self.assertEqual(res_sq["actions"][0]["trade"]["reason"], "INTRADAY_1510_OPEN")
            self.assertEqual(mgr.get_deployment(did)["deployment"]["open_positions_count"], 0)

    def test_chart_series_deduplicates_range_indicators_and_returns_order_markers(self) -> None:
        t0 = datetime(2026, 4, 16, 9, 15, tzinfo=IST_TZ)
        bars: List[Dict[str, Any]] = []
        for i in range(16):
            bars.append(_make_intraday_bar(t0 + timedelta(minutes=5 * i), 100.0, 100.5, 99.5, 100.0, 1000))
        # Bar 16: bullish breakout with 6x volume -> entry on Bar 17 open
        bars.append(_make_intraday_bar(t0 + timedelta(minutes=5 * 16), 100.1, 101.2, 100.0, 101.0, 6000))
        bars.append(_make_intraday_bar(t0 + timedelta(minutes=5 * 17), 101.0, 101.2, 100.8, 101.1, 1000))
        bars.append(_make_intraday_bar(datetime(2026, 4, 16, 15, 10, tzinfo=IST_TZ), 101.2, 101.3, 101.0, 101.2, 1000))

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            hist = HistoricalDataManager(db_path=tmp / "hist.db", parquet_dir=tmp / "parquet")
            p_engine = PortfolioBacktestEngine(
                hist_manager=hist,
                runs_file=tmp / "runs.json",
            )
            res = p_engine.run(
                mode="portfolio",
                symbols=["SBIN"],
                exchange="NSE",
                strategy="range_breakout_volume_surge",
                timeframe="5minute",
                from_date="2026-04-16",
                to_date="2026-04-16",
                side="BOTH",
                short_intraday_only=True,
                initial_capital=100000.0,
                max_open_positions=1,
                stop_loss_pct=0.5,
                take_profit_pct=5.0,
                trail_trigger_pct=0.3,
                trail_step_pct=0.1,
                intraday_square_off_time="15:10",
                charges_profile="zero",
                slippage_bps=0.0,
                fetcher=lambda *a, **kw: bars,
            )
            chart = p_engine.get_chart_series(res["run_id"], "SBIN")
            self.assertIsNotNone(chart)
            assert chart is not None
            ind_names = {s["label"] for s in chart["indicators"]}
            self.assertIn("RollingHigh(15)", ind_names)
            self.assertIn("RollingLow(15)", ind_names)
            self.assertIn("VolSMA_15", ind_names)
            self.assertNotIn("RangeHigh_15", ind_names)
            self.assertNotIn("RangeLow_15", ind_names)

            markers = chart.get("order_markers") or []
            actions = [m["action"] for m in markers]
            self.assertIn("BUY", actions)
            self.assertIn("SELL", actions)


if __name__ == "__main__":
    unittest.main()

