"""
tests/test_range_breakout_screen.py
===================================
Offline unit & parity tests for the Range Breakout (Volume Surge) screen plugin
(`screener/screens/range_breakout.py`) and seeded visual scanner (`vis_scan_range_breakout`).
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List

from config import IST_TZ
from core.historical import HistoricalDataManager
from indicators.contracts import run_screen_contracts
from indicators.toolkit import IndicatorToolkit
from rules.engine import VisualRuleStore, compile_visual_screen
from screener.engine import ScreenerEngine
from screener.registry import ScreenRegistry


def _make_intraday_5m_bars(
    n_bars: int = 40,
    *,
    base_close: float = 100.0,
    range_hi: float = 102.0,
    range_lo: float = 98.0,
    base_vol: int = 1000,
    last_close: float = 100.0,
    last_high: float | None = None,
    last_low: float | None = None,
    last_vol: int = 1000,
) -> List[Dict[str, Any]]:
    start = datetime(2026, 6, 30, 9, 15, tzinfo=IST_TZ)
    rows: List[Dict[str, Any]] = []
    for i in range(n_bars):
        dt = start + timedelta(minutes=5 * i)
        if i < n_bars - 1:
            # Oscillate strictly within [range_lo, range_hi]
            hi = range_hi if i % 3 == 0 else range_hi - 0.5
            lo = range_lo if i % 4 == 0 else range_lo + 0.5
            c = base_close + (0.4 if i % 2 == 0 else -0.4)
            o = base_close
            vol = base_vol
        else:
            c = last_close
            o = base_close
            hi = last_high if last_high is not None else max(o, c) + 0.2
            lo = last_low if last_low is not None else min(o, c) - 0.2
            vol = last_vol
        rows.append(
            {
                "ts_ist": dt.isoformat(timespec="seconds"),
                "trade_date": dt.date().isoformat(),
                "open": round(o, 2),
                "high": round(hi, 2),
                "low": round(lo, 2),
                "close": round(c, 2),
                "volume": int(vol),
                "oi": 0,
            }
        )
    return rows


class TestRangeBreakoutScreen(unittest.TestCase):
    def test_discovered_and_passes_load_time_contracts(self) -> None:
        reg = ScreenRegistry()
        screen = reg.get("range_breakout")
        self.assertEqual(screen.id, "range_breakout")
        self.assertEqual(screen.default_timeframes, ["5minute"])
        contract = run_screen_contracts(screen)
        self.assertTrue(contract["passed"], f"Contract failed: {contract['failures']}")

    def test_bullish_and_bearish_breakout_with_3x_vol_sma_15(self) -> None:
        reg = ScreenRegistry()
        screen = reg.get("range_breakout")
        params = screen.resolve_params({})

        # For 14 prior bars of vol=1000 and last bar vol=4500:
        # SMA(15) = (14000 + 4500) / 15 = 1233.33 -> 3 * SMA(15) = 3700 < 4500 (ratio 3.65 > 3.0)
        bull_bars = _make_intraday_5m_bars(
            n_bars=40, range_hi=102.0, range_lo=98.0, base_vol=1000, last_close=103.5, last_vol=4500
        )
        m_bull = screen.evaluate(bull_bars, params, IndicatorToolkit(bull_bars, backend="builtin"))
        self.assertTrue(m_bull.matched)
        self.assertEqual(m_bull.signal, "RANGE_BREAKOUT_UP")
        self.assertEqual(m_bull.metrics["breakout_dir"], "BULL")
        self.assertEqual(m_bull.metrics["range_high_15"], 102.0)
        self.assertEqual(m_bull.metrics["range_low_15"], 98.0)
        self.assertGreater(m_bull.metrics["vol_ratio_15"], 3.0)

        bear_bars = _make_intraday_5m_bars(
            n_bars=40, range_hi=102.0, range_lo=98.0, base_vol=1000, last_close=96.8, last_vol=4500
        )
        m_bear = screen.evaluate(bear_bars, params, IndicatorToolkit(bear_bars, backend="builtin"))
        self.assertTrue(m_bear.matched)
        self.assertEqual(m_bear.signal, "RANGE_BREAKDOWN_DOWN")
        self.assertEqual(m_bear.metrics["breakout_dir"], "BEAR")
        self.assertLess(m_bear.metrics["breakout_pct"], 0.0)

    def test_volume_gate_and_inside_range_rejection(self) -> None:
        reg = ScreenRegistry()
        screen = reg.get("range_breakout")
        params = screen.resolve_params({})

        # Price breaks out above 102, but vol=2500 -> SMA(15)=1100 -> ratio=2.27 <= 3.0 -> must NOT match
        low_vol_bars = _make_intraday_5m_bars(
            n_bars=40, range_hi=102.0, range_lo=98.0, base_vol=1000, last_close=104.0, last_vol=2500
        )
        m_low_vol = screen.evaluate(low_vol_bars, params, IndicatorToolkit(low_vol_bars, backend="builtin"))
        self.assertFalse(m_low_vol.matched)

        # Massive volume (vol=6000), but close=101.0 stays inside [98.0, 102.0] -> must NOT match
        inside_bars = _make_intraday_5m_bars(
            n_bars=40, range_hi=102.0, range_lo=98.0, base_vol=1000, last_close=101.0, last_vol=6000
        )
        m_inside = screen.evaluate(inside_bars, params, IndicatorToolkit(inside_bars, backend="builtin"))
        self.assertFalse(m_inside.matched)
        self.assertEqual(m_inside.metrics["breakout_dir"], "INSIDE")

    def test_variable_multiples_periods_direction_and_timeframes(self) -> None:
        reg = ScreenRegistry()
        screen = reg.get("range_breakout")

        # Direction filtering: bullish only rejects bearish breakdown, accepts bullish breakout
        bear_bars = _make_intraday_5m_bars(
            n_bars=40, range_hi=102.0, range_lo=98.0, base_vol=1000, last_close=96.5, last_vol=4500
        )
        p_bull = screen.resolve_params({"direction": "bullish"})
        p_bear = screen.resolve_params({"direction": "bearish"})
        self.assertFalse(screen.evaluate(bear_bars, p_bull, IndicatorToolkit(bear_bars, backend="builtin")).matched)
        self.assertTrue(screen.evaluate(bear_bars, p_bear, IndicatorToolkit(bear_bars, backend="builtin")).matched)

        # Custom multiples & periods emit parameter-consistent column & metric keys
        custom_p = screen.resolve_params(
            {"vol_multiplier": 2.0, "vol_sma_period": 10, "high_range_period": 20, "low_range_period": 12}
        )
        col_keys = [c.key for c in screen.get_columns(custom_p)]
        self.assertIn("vol_sma_10", col_keys)
        self.assertIn("vol_ratio_10", col_keys)
        self.assertIn("range_high_20", col_keys)
        self.assertIn("range_low_12", col_keys)

        # Variable timeframes via ScreenerEngine (15minute & 1day)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hist = HistoricalDataManager(root / "hist.db", parquet_dir=root / "parquet")
            engine = ScreenerEngine(hist_manager=hist, registry=reg)

            daily_bars: List[Dict[str, Any]] = []
            cur = date(2026, 4, 1)
            while len(daily_bars) < 40:
                if cur.weekday() < 5:
                    idx = len(daily_bars)
                    is_last = idx == 39
                    daily_bars.append(
                        {
                            "ts_ist": f"{cur.isoformat()}T15:30:00+05:30",
                            "trade_date": cur.isoformat(),
                            "open": 100.0,
                            "high": 106.0 if is_last else 102.0,
                            "low": 99.5 if is_last else 98.0,
                            "close": 105.5 if is_last else 100.0,
                            "volume": 5000 if is_last else 1000,
                            "oi": 0,
                        }
                    )
                cur += timedelta(days=1)

            scan_1d = engine.scan(
                symbols=["BRKCO"],
                exchange="NSE",
                timeframe="1day",
                as_of_date=daily_bars[-1]["trade_date"],
                screen_id="range_breakout",
                params={"vol_multiplier": 3.0, "vol_sma_period": 15, "high_range_period": 15, "low_range_period": 15},
                provider="synthetic",
                backend="builtin",
                fetcher=lambda s, e, tf, c0, c1: [
                    r for r in daily_bars if c0.isoformat() <= r["trade_date"] <= c1.isoformat()
                ],
            )
            self.assertTrue(scan_1d["ok"])
            self.assertEqual(scan_1d["timeframe"], "1day")
            self.assertEqual(len(scan_1d["results"]), 1)
            self.assertTrue(scan_1d["results"][0]["matched"])
            self.assertEqual(scan_1d["results"][0]["signal"], "RANGE_BREAKOUT_UP")

    def test_seeded_visual_scanner_parity_with_python_screen(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = VisualRuleStore(Path(td) / "visual_rules.json")
            vis_def = next((r for r in store.list_rules(kind="screen") if r.get("id") == "vis_scan_range_breakout"), None)
            self.assertIsNotNone(vis_def)
            self.assertEqual(vis_def["timeframe"], "5minute")

            vis_screen = compile_visual_screen(vis_def)
            py_screen = ScreenRegistry().get("range_breakout")
            py_params = py_screen.resolve_params({})

            for last_c, last_v in [(104.0, 4500), (96.0, 4500), (104.0, 2000), (100.5, 5000)]:
                bars = _make_intraday_5m_bars(
                    n_bars=40, range_hi=102.0, range_lo=98.0, base_vol=1000, last_close=last_c, last_vol=last_v
                )
                tk = IndicatorToolkit(bars, backend="builtin")
                m_py = py_screen.evaluate(bars, py_params, tk)
                m_vis = vis_screen.evaluate(bars, {}, tk)
                self.assertEqual(
                    m_py.matched,
                    m_vis.matched,
                    f"Parity mismatch for close={last_c}, vol={last_v}: py={m_py.matched}, vis={m_vis.matched}",
                )

    def test_intraday_as_of_date_and_time_zero_lookahead_for_all_screens(self) -> None:
        # Build 1-minute bars from 09:15 to 11:30 IST (135 1-min bars = 27 five-minute bars).
        # 09:15..10:54: calm range [98, 102], vol=200/min (1000 per 5-min bar).
        # 10:55..10:59: breakout bar closing at 105.0 with vol=1000/min (5000 in 5-min bar -> >3x SMA15).
        # 11:00..11:29: pullback back inside [100, 101] with normal vol=200/min.
        start = datetime(2026, 6, 30, 9, 15, tzinfo=IST_TZ)
        bars_1m: List[Dict[str, Any]] = []
        for i in range(135):
            dt = start + timedelta(minutes=i)
            hhmm = dt.strftime("%H:%M")
            if "10:55" <= hhmm <= "10:59":
                o, h, l, c, v = 102.0, 105.4, 101.8, 105.0, 1000
            elif hhmm >= "11:00":
                o, h, l, c, v = 101.0, 101.4, 100.2, 100.5, 200
            else:
                o, h, l, c, v = 100.0, 102.0 if i % 5 == 0 else 101.0, 98.0 if i % 5 == 1 else 99.0, 100.0, 200
            bars_1m.append(
                {
                    "ts_ist": dt.isoformat(timespec="seconds"),
                    "trade_date": dt.date().isoformat(),
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                    "volume": v,
                    "oi": 0,
                }
            )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hist = HistoricalDataManager(root / "hist.db", parquet_dir=root / "parquet")
            reg = ScreenRegistry()
            engine = ScreenerEngine(hist_manager=hist, registry=reg)

            def fake_fetch(_s, _e, _tf, _c0, _c1):
                return list(bars_1m)

            # 1) As of 10:54 IST (before breakout bar) -> must NOT match (zero look-ahead)
            res_before = engine.scan(
                symbols=["INTRA"],
                exchange="NSE",
                timeframe="5minute",
                as_of_date="2026-06-30",
                as_of_time="10:54",
                screen_id="range_breakout",
                provider="synthetic",
                backend="builtin",
                fetcher=fake_fetch,
            )
            self.assertTrue(res_before["ok"])
            self.assertEqual(res_before["as_of_date"], "2026-06-30")
            self.assertEqual(res_before["as_of_time"], "10:54:00")
            self.assertTrue(res_before["is_historical_as_of"])
            self.assertEqual(res_before["matched_count"], 0)

            # 2) As of 10:59 IST (right at breakout bar) -> MUST match RANGE_BREAKOUT_UP!
            res_at = engine.scan(
                symbols=["INTRA"],
                exchange="NSE",
                timeframe="5minute",
                as_of_date="2026-06-30",
                as_of_time="10:59",
                screen_id="range_breakout",
                provider="synthetic",
                backend="builtin",
                fetcher=fake_fetch,
            )
            self.assertTrue(res_at["ok"])
            self.assertEqual(res_at["matched_count"], 1)
            self.assertEqual(res_at["results"][0]["signal"], "RANGE_BREAKOUT_UP")
            self.assertTrue(res_at["results"][0]["last_ts"].startswith("2026-06-30T10:55"))

            # 3) Combined ISO datetime in as_of_date works identically & works for ANY screen (e.g. all_metrics)
            res_any = engine.scan(
                symbols=["INTRA"],
                exchange="NSE",
                timeframe="5minute",
                as_of_date="2026-06-30T10:59",
                screen_id="all_metrics",
                provider="synthetic",
                backend="builtin",
                fetcher=fake_fetch,
            )
            self.assertTrue(res_any["ok"])
            self.assertEqual(res_any["as_of_time"], "10:59:00")
            self.assertEqual(res_any["results"][0]["close"], 105.0)

            # 4) As of 11:25 IST (after pullback) -> no longer matches breakout
            res_after = engine.scan(
                symbols=["INTRA"],
                exchange="NSE",
                timeframe="5minute",
                as_of_date="2026-06-30",
                as_of_time="11:25",
                screen_id="range_breakout",
                provider="synthetic",
                backend="builtin",
                fetcher=fake_fetch,
            )
            self.assertTrue(res_after["ok"])
            self.assertEqual(res_after["matched_count"], 0)

            # 5) As of 11:00 IST (exact 5-min bar close) and 11:02 IST (mid-bar) ->
            # MUST evaluate the completed 10:55-10:59 bar without creating a partial 11:00 stub bar!
            for boundary_t in ("11:00", "11:02"):
                res_boundary = engine.scan(
                    symbols=["INTRA"],
                    exchange="NSE",
                    timeframe="5minute",
                    as_of_date="2026-06-30",
                    as_of_time=boundary_t,
                    screen_id="range_breakout",
                    provider="synthetic",
                    backend="builtin",
                    fetcher=fake_fetch,
                )
                self.assertTrue(res_boundary["ok"])
                self.assertEqual(
                    res_boundary["matched_count"],
                    1,
                    f"as_of_time={boundary_t} should evaluate completed 10:55 bar, not partial 11:00 stub",
                )
                self.assertTrue(res_boundary["results"][0]["last_ts"].startswith("2026-06-30T10:55"))
                self.assertEqual(res_boundary["results"][0]["volume"], 5000)

            # 6) Invalid time string rejected with ValueError
            with self.assertRaises(ValueError):
                engine.scan(
                    symbols=["INTRA"],
                    exchange="NSE",
                    timeframe="5minute",
                    as_of_date="2026-06-30",
                    as_of_time="25:99",
                    screen_id="range_breakout",
                    provider="synthetic",
                    backend="builtin",
                    fetcher=fake_fetch,
                )

    def test_post_close_1530_stray_tick_excluded_from_5m_eod_scan(self) -> None:
        # Full NSE session 09:15..15:29 (375 bars) + stray post-close 15:30:00 closing auction tick.
        # Put breakout on the final regular 5m bar (15:25..15:29).
        start = datetime(2026, 6, 30, 9, 15, tzinfo=IST_TZ)
        bars_1m: List[Dict[str, Any]] = []
        for i in range(376):  # includes 15:30:00 at i=375
            dt = start + timedelta(minutes=i)
            hhmm = dt.strftime("%H:%M")
            if "15:25" <= hhmm <= "15:29":
                o, h, l, c, v = 102.0, 106.0, 101.8, 105.5, 1000
            elif hhmm == "15:30":
                # Stray post-close auction tick with tiny volume that must NOT form a fake 5m bar
                o, h, l, c, v = 105.5, 105.5, 105.5, 105.5, 50
            else:
                o, h, l, c, v = 100.0, 102.0 if i % 5 == 0 else 101.0, 98.0 if i % 5 == 1 else 99.0, 100.0, 200
            bars_1m.append(
                {
                    "ts_ist": dt.isoformat(timespec="seconds"),
                    "trade_date": dt.date().isoformat(),
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                    "volume": v,
                    "oi": 0,
                }
            )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hist = HistoricalDataManager(root / "hist.db", parquet_dir=root / "parquet")
            engine = ScreenerEngine(hist_manager=hist, registry=ScreenRegistry())
            res = engine.scan(
                symbols=["EODBRK"],
                exchange="NSE",
                timeframe="5minute",
                as_of_date="2026-06-30",
                screen_id="range_breakout",
                provider="synthetic",
                backend="builtin",
                fetcher=lambda _s, _e, _tf, _c0, _c1: list(bars_1m),
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["matched_count"], 1)
            self.assertTrue(res["results"][0]["last_ts"].startswith("2026-06-30T15:25"))
            self.assertEqual(res["results"][0]["volume"], 5000)

    def test_visual_screen_columns_dedupe_volume_and_respect_offsets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = VisualRuleStore(Path(td) / "visual_rules.json")
            vis_def = next((r for r in store.list_rules(kind="screen") if r.get("id") == "vis_scan_range_breakout"), None)
            self.assertIsNotNone(vis_def)
            vis_screen = compile_visual_screen(vis_def)
            cols = vis_screen.get_columns({})
            col_map = {c.key: c for c in cols}
            self.assertNotIn("volume", col_map)
            self.assertIn("3_vol_sma_15", col_map)
            self.assertEqual(col_map["3_vol_sma_15"].fmt, "volume")
            self.assertEqual(col_map["rolling_high_15"].fmt, "price")
            self.assertEqual(col_map["rolling_low_15"].fmt, "price")

        # Offset watched metrics must evaluate at idx + offset, not idx
        offset_rule = {
            "id": "vis_offset_test",
            "name": "Offset Test",
            "entry": {
                "logic": "AND",
                "conditions": [
                    {"left": {"type": "high", "offset": 0}, "operator": ">", "right": {"type": "high", "offset": -1}, "enabled": True},
                ],
            },
        }
        bars = _make_intraday_5m_bars(n_bars=25, range_hi=102.0, range_lo=98.0, last_close=105.0, last_high=110.0)
        bars[-2]["high"] = 104.25
        vscr = compile_visual_screen(offset_rule)
        match = vscr.evaluate(bars, {}, IndicatorToolkit(bars, backend="builtin"))
        self.assertTrue(match.matched)
        self.assertEqual(match.metrics.get("high_1"), 104.25)

    def test_live_final_minute_excludes_forming_5m_and_1m_bar(self) -> None:
        from core.historical import resample_ohlcv_rows
        from screener.engine import filter_completed_intraday_bars

        day = "2026-12-09"
        base = datetime(2026, 12, 9, 14, 15, tzinfo=IST_TZ)
        # 1-minute bars 14:15 .. 14:25
        rows_1m = [
            {
                "ts_ist": (base + timedelta(minutes=i)).isoformat(timespec="seconds"),
                "trade_date": day,
                "open": 100.0 + i,
                "high": 101.0 + i,
                "low": 99.0 + i,
                "close": 100.5 + i,
                "volume": 1000,
                "oi": 0,
            }
            for i in range(11)
        ]

        # At 14:24:30 IST, the 14:24 1m bar is still forming, so the 14:20-14:24 5m bar has NOT closed yet.
        now_final_min = datetime(2026, 12, 9, 14, 24, 30, tzinfo=IST_TZ)
        kept_5m_before = filter_completed_intraday_bars(rows_1m, "5minute", day, now_ist=now_final_min)
        bars_5m_before = resample_ohlcv_rows(kept_5m_before, "5minute", exchange="NSE")
        self.assertEqual([b["ts_ist"][11:16] for b in bars_5m_before], ["14:15"])
        self.assertEqual(bars_5m_before[-1]["volume"], 5000)

        kept_1m_before = filter_completed_intraday_bars(rows_1m, "1minute", day, now_ist=now_final_min)
        self.assertEqual(kept_1m_before[-1]["ts_ist"][11:16], "14:23")

        # At 14:25:01 IST, the 14:20-14:24 5m bar HAS closed, while 14:25 is still forming.
        now_after_close = datetime(2026, 12, 9, 14, 25, 1, tzinfo=IST_TZ)
        kept_5m_after = filter_completed_intraday_bars(rows_1m, "5minute", day, now_ist=now_after_close)
        bars_5m_after = resample_ohlcv_rows(kept_5m_after, "5minute", exchange="NSE")
        self.assertEqual([b["ts_ist"][11:16] for b in bars_5m_after], ["14:15", "14:20"])
        self.assertEqual(bars_5m_after[-1]["volume"], 5000)

        kept_1m_after = filter_completed_intraday_bars(rows_1m, "1minute", day, now_ist=now_after_close)
        self.assertEqual(kept_1m_after[-1]["ts_ist"][11:16], "14:24")


if __name__ == "__main__":
    unittest.main()


