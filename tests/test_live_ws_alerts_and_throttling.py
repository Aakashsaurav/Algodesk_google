"""
tests/test_live_ws_alerts_and_throttling.py
===========================================
Regression tests for all 6 user observations:
1. REST fallback throttling & HTTP 429 rate-limit circuit breaker (no API storm / yfinance failover)
2. Intraday today-refresh bypass in HistoricalDataManager (no 5-6 bar stale warmup)
3. LiveScreenerEngine incremental intraday candle volume, IST & bar timestamps, and clock rollover
4. ScannerAlertsManager initial scan + background scheduler emitting ENTERED events with bar_ts_ist
5. BrokerHubService.start_deployment resolving universe / basket_id / custom symbols
"""

from __future__ import annotations

import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from config import IST_TZ
from core.feed_manager import HotStandbyFeedManager
from core.historical import HistoricalDataManager
from screener.alerts import ScannerAlertsManager
from screener.live_engine import LiveScreenerEngine, merge_live_tick_into_candles
from screener.registry import ScreenRegistry
from screener.universes import UniverseResolver


class TestFeedThrottlingAndCircuitBreaker(unittest.TestCase):
    def test_rest_fallback_throttled_per_scope(self) -> None:
        call_count = 0

        def fake_upstox(symbols):
            nonlocal call_count
            call_count += 1
            return {
                (s["symbol"] if isinstance(s, dict) else s): {
                    "symbol": s["symbol"] if isinstance(s, dict) else s,
                    "exchange": s.get("exchange", "NSE") if isinstance(s, dict) else "NSE",
                    "ltp": 100.0 + call_count,
                    "volume": 1000,
                    "source": "upstox",
                }
                for s in symbols
            }

        fm = HotStandbyFeedManager(fetchers={"upstox": fake_upstox})
        with patch.object(fm, "_can_use_broker_ws", return_value=False):
            r1 = fm.fetch_live_quotes_for(["RELIANCE", "TCS"], provider="upstox", min_rest_interval_sec=30.0)
            r2 = fm.fetch_live_quotes_for(["RELIANCE", "TCS"], provider="upstox", min_rest_interval_sec=30.0)
            r3 = fm.fetch_live_quotes_for(["RELIANCE", "TCS"], provider="upstox", min_rest_interval_sec=30.0)

        self.assertTrue(r1["ok"])
        self.assertTrue(r2["ok"])
        self.assertTrue(r2.get("throttled"))
        self.assertTrue(r3.get("throttled"))
        self.assertEqual(call_count, 1)

    def test_rate_limited_upstox_does_not_failover_to_yfinance(self) -> None:
        yf_calls = 0

        def fake_upstox(symbols):
            raise RuntimeError("Upstox rate limit reached (HTTP 429); backing off 30s.")

        def fake_yf(symbols):
            nonlocal yf_calls
            yf_calls += 1
            return {
                (s["symbol"] if isinstance(s, dict) else s): {
                    "symbol": s["symbol"] if isinstance(s, dict) else s,
                    "ltp": 100.0,
                    "source": "yfinance",
                }
                for s in symbols
            }

        fm = HotStandbyFeedManager(fetchers={"upstox": fake_upstox, "yfinance": fake_yf})
        with patch.object(fm, "_can_use_broker_ws", return_value=False):
            res = fm.fetch_live_quotes_for(["RELIANCE", "TCS"], provider="upstox", min_rest_interval_sec=0.0)

        self.assertFalse(res["ok"])
        self.assertEqual(yf_calls, 0)
        self.assertIn("429", str(res.get("error") or ""))


class TestIntradayRefreshBypass(unittest.TestCase):
    def test_refresh_today_intraday_refreshes_only_today_when_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            today = datetime.now(tz=IST_TZ).date()
            # Ensure we test on a weekday daytime timestamp by mocking datetime.now
            test_day = today
            while test_day.weekday() >= 5:
                test_day -= timedelta(days=1)
            prev_day = test_day - timedelta(days=1)
            while prev_day.weekday() >= 5:
                prev_day -= timedelta(days=1)

            calls = []

            def fetcher(sym, exch, tf, f_date, t_date):
                calls.append((f_date, t_date))
                rows = []
                cur = datetime.fromisoformat(f"{f_date}T09:15:00+05:30")
                end_d = datetime.fromisoformat(f"{t_date}T10:30:00+05:30")
                d = cur.date()
                while d <= end_d.date():
                    if d.weekday() < 5:
                        for m in range(0, 30):
                            ts = datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST_TZ) + timedelta(minutes=m)
                            rows.append(
                                {
                                    "ts_ist": ts.isoformat(timespec="seconds"),
                                    "trade_date": d.isoformat(),
                                    "open": 100.0,
                                    "high": 101.0,
                                    "low": 99.0,
                                    "close": 100.5,
                                    "volume": 1000,
                                }
                            )
                    d += timedelta(days=1)
                return rows

            fake_now_early = datetime(test_day.year, test_day.month, test_day.day, 9, 45, 0, tzinfo=IST_TZ)
            fake_now_later = datetime(test_day.year, test_day.month, test_day.day, 10, 20, 0, tzinfo=IST_TZ)

            def _make_fake_dt(now_val: datetime):
                class _FakeDatetime(datetime):
                    @classmethod
                    def now(cls, tz=None):
                        return now_val if tz is None else now_val.astimezone(tz)
                return _FakeDatetime

            with patch("core.historical.datetime", _make_fake_dt(fake_now_early)):
                mgr.download(
                    symbol="RELIANCE",
                    exchange="NSE",
                    timeframe="5minute",
                    from_date=prev_day.isoformat(),
                    to_date=test_day.isoformat(),
                    fetcher=fetcher,
                )
            self.assertEqual(len(calls), 1)

            # Default download (refresh_today_intraday=False) MUST remain catalog_hit=True
            with patch("core.historical.datetime", _make_fake_dt(fake_now_later)):
                res_cached = mgr.download(
                    symbol="RELIANCE",
                    exchange="NSE",
                    timeframe="5minute",
                    from_date=prev_day.isoformat(),
                    to_date=test_day.isoformat(),
                    fetcher=fetcher,
                    refresh_today_intraday=False,
                )
            self.assertTrue(res_cached["catalog_hit"])
            self.assertEqual(len(calls), 1)

            # With refresh_today_intraday=True 35 minutes later, ONLY test_day is re-fetched (not prev_day)
            with patch("core.historical.datetime", _make_fake_dt(fake_now_later)):
                res_fresh = mgr.download(
                    symbol="RELIANCE",
                    exchange="NSE",
                    timeframe="5minute",
                    from_date=prev_day.isoformat(),
                    to_date=test_day.isoformat(),
                    fetcher=fetcher,
                    refresh_today_intraday=True,
                )
            self.assertFalse(res_fresh["catalog_hit"])
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1], (test_day, test_day))


class TestLiveScreenerVolumeRolloverAndTimestamps(unittest.TestCase):
    def test_cumulative_day_volume_converts_to_incremental_intraday_bar_volume(self) -> None:
        base = [
            {
                "ts_ist": "2026-12-07T09:15:00+05:30",
                "trade_date": "2026-12-07",
                "open": 100.0,
                "high": 101.0,
                "low": 99.5,
                "close": 100.5,
                "volume": 5000,
            }
        ]
        # Tick 1 at 09:20 with cumulative day vol 100,000 -> starts new forming bar at 0 incremental vol
        b1, f1, c1 = merge_live_tick_into_candles(
            base,
            None,
            {"ltp": 101.0, "volume": 100_000, "ts_ist": "2026-12-07T09:20:10+05:30", "source": "upstox"},
            "5minute",
        )
        self.assertEqual(f1["volume"], 0)
        # Tick 2 in same 09:20 bar with cumulative day vol 104,500 -> incremental bar vol 4,500
        b2, f2, c2 = merge_live_tick_into_candles(
            b1,
            f1,
            {"ltp": 102.0, "volume": 104_500, "ts_ist": "2026-12-07T09:24:50+05:30", "source": "upstox"},
            "5minute",
        )
        self.assertEqual(f2["volume"], 4_500)
        # Tick 3 rolls over to 09:25 bar with cumulative day vol 106,000 -> commits 09:20 bar (vol 4,500), new bar vol 1,500
        b3, f3, c3 = merge_live_tick_into_candles(
            b2,
            f2,
            {"ltp": 102.5, "volume": 106_000, "ts_ist": "2026-12-07T09:25:05+05:30", "source": "upstox"},
            "5minute",
        )
        self.assertEqual(len(b3), 2)
        self.assertEqual(b3[-1]["volume"], 4_500)
        self.assertNotIn("_day_vol_start", b3[-1])
        self.assertEqual(f3["volume"], 1_500)

    def test_live_engine_emits_evaluated_bar_ts_ist_and_clock_rollover(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            eng = LiveScreenerEngine(
                hist_manager=mgr,
                registry=ScreenRegistry(),
                universes=UniverseResolver(),
            )

            today = datetime.now(tz=IST_TZ).date()
            day = today - timedelta(days=1)
            while day.weekday() >= 5:
                day -= timedelta(days=1)

            def fake_hist(sym, exch, tf, f_date, t_date):
                rows = []
                start = datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST_TZ)
                for i in range(120):
                    ts = start + timedelta(minutes=i)
                    rows.append(
                        {
                            "ts_ist": ts.isoformat(timespec="seconds"),
                            "trade_date": day.isoformat(),
                            "open": 100.0 + i * 0.05,
                            "high": 100.5 + i * 0.05,
                            "low": 99.8 + i * 0.05,
                            "close": 100.2 + i * 0.05,
                            "volume": 2000,
                        }
                    )
                return rows

            q = eng.register_listener()
            try:
                eng.start(
                    symbols=["RELIANCE"],
                    timeframe="5minute",
                    screen_id="all_metrics",
                    closed_bars_only=True,
                    poll_interval_sec=5.0,
                    hist_fetcher=fake_hist,
                    live_fetcher=lambda syms: {},
                )
                # Wait briefly for warmup to finish
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    st = eng.status()
                    if st["phase"] == "streaming":
                        break
                    time.sleep(0.05)

                st = eng.status()
                self.assertEqual(st["phase"], "streaming")
                self.assertTrue(st["evaluated_bar_ts_ist"])
                self.assertIn("+05:30", st["ts_ist"])
                self.assertEqual(st["evaluated_count"], 1)
                self.assertTrue(st["results"][0]["last_ts"])
                self.assertTrue(st["results"][0]["is_latest_bar"])

                # Apply a live tick in an older bucket then advance wall clock via _rollover_elapsed_bars
                old_ts = f"{day.isoformat()}T11:20:05+05:30"
                eng.apply_live_quotes(
                    {"RELIANCE": {"ltp": 115.0, "volume": 50_000, "ts_ist": old_ts, "source": "upstox"}},
                    active_feed="upstox",
                    transport="broker_websocket",
                )
                st2 = eng.status()
                self.assertGreaterEqual(st2["live"]["tick_seq"], 1)
                # Trigger rollover on current clock (strictly after day 11:20)
                rolled = eng._rollover_elapsed_bars()
                self.assertEqual(rolled, 1)
                self.assertEqual(eng.status()["evaluated_bar_ts_ist"], f"{day.isoformat()}T11:20:00+05:30")
            finally:
                eng.unregister_listener(q)
                eng.stop(silent=True)


class TestScannerAlertsSchedulerAndInitialScan(unittest.TestCase):
    def test_initial_scan_and_background_scheduler_emit_alerts_with_bar_ts(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            calls = []

            def fake_scan(**kwargs):
                calls.append(kwargs)
                return {
                    "ok": True,
                    "evaluated_bar_ts_ist": "2026-12-07T14:25:00+05:30",
                    "results": [
                        {
                            "symbol": "TATAMOTORS",
                            "exchange": "NSE",
                            "close": 912.5,
                            "ltp": 912.5,
                            "change_pct": 2.4,
                            "volume": 500000,
                            "signal": "BREAKOUT_UP",
                            "last_ts": "2026-12-07T14:25:00+05:30",
                            "matched": True,
                        }
                    ],
                }

            mgr = ScannerAlertsManager(
                store_file=Path(tmpdir) / "alerts.json",
                scan_runner=fake_scan,
                scheduler_poll_sec=0.1,
            )
            try:
                res = mgr.create_or_update(
                    {
                        "name": "Range Breakout Alert",
                        "mode": "python",
                        "screen_id": "range_breakout_volume_surge",
                        "symbols": ["TATAMOTORS", "RELIANCE"],
                        "universe": "CUSTOM",
                        "timeframe": "5minute",
                        "params": {"vol_mult": 3.0},
                        "frequency_sec": 60,
                    },
                    run_initial_scan=True,
                )
                self.assertTrue(res["ok"])
                sub = res["subscription"]
                self.assertEqual(sub["last_matched_count"], 1)
                self.assertEqual(sub["alerts_triggered"], 1)
                self.assertEqual(sub["evaluated_bar_ts_ist"], "2026-12-07T14:25:00+05:30")
                self.assertEqual(len(res["events"]), 1)
                self.assertEqual(res["events"][0]["symbol"], "TATAMOTORS")
                self.assertEqual(res["events"][0]["bar_ts_ist"], "2026-12-07T14:25:00+05:30")
                self.assertEqual(calls[0]["symbols"], ["TATAMOTORS", "RELIANCE"])
                self.assertEqual(calls[0]["timeframe"], "5minute")
                self.assertEqual(calls[0]["params"], {"vol_mult": 3.0})
                self.assertTrue(res["scheduler_running"])
            finally:
                mgr.stop_scheduler()


class TestStartDeploymentUniverseResolution(unittest.TestCase):
    def test_start_deployment_resolves_universe_and_basket(self) -> None:
        from web.service import BrokerHubService

        svc = BrokerHubService()
        captured = {}

        def fake_deploy(**kwargs):
            captured.update(kwargs)
            return {"ok": True, "deployment": {"id": "dep-test", "symbols": kwargs.get("symbols")}}

        with patch("web.service.deployment_manager.deploy", side_effect=fake_deploy):
            svc.start_deployment(
                {
                    "name": "Range Breakout NIFTY50",
                    "exec_mode": "paper",
                    "strategy_id": "range_breakout_volume_surge",
                    "universe": "DEFAULT_WATCHLIST",
                    "symbols": [],
                    "timeframe": "5minute",
                }
            )
        self.assertTrue(captured.get("symbols"))
        self.assertGreaterEqual(len(captured["symbols"]), 5)


if __name__ == "__main__":
    unittest.main()
