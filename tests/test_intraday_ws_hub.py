"""
tests/test_intraday_ws_hub.py
=============================
Comprehensive tests for the Nifty 500 Intraday 1-Minute Sync & Live WebSocket Bar Hub:
1. Upstox today-only 1m fetch makes strictly 1 API call (/intraday only), not 2.
2. Rule 1: First login before 09:15 IST makes 0 API calls and subscribes Nifty 500 on WS.
3. Rule 1: First login after 09:15 IST downloads 09:15 -> login_time 1m bars (1 call/stock),
   saves them locally, and subscribes all symbols on WS.
4. Real-time WS ticks build 1-minute OHLCV bars (incremental volume) and persist them.
5. Rule 2: Logout + later re-login backfills ONLY unavailable 1-minute bars (and 0 calls if none missing).
6. Downstream consumers (Screener, Live WS, Scanner Alerts, Deployment, Feed quotes) make
   ZERO outbound REST API calls once Nifty 500 WS Hub is active.
"""

from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from config import IST_TZ
from core.feed_manager import HotStandbyFeedManager
from core.historical import HistoricalDataManager
from core.intraday_ws_hub import Nifty500IntradayWSHub, compute_missing_1m_ranges
from screener.alerts import ScannerAlertsManager
from screener.engine import ScreenerEngine
from screener.live_engine import LiveScreenerEngine
from screener.registry import ScreenRegistry
from screener.universes import UniverseResolver


def _make_1m_bars(trade_day: date, start_hhmm: str, count: int, base_price: float = 100.0):
    hh, mm = [int(x) for x in start_hhmm.split(":")]
    cur = datetime(trade_day.year, trade_day.month, trade_day.day, hh, mm, 0, tzinfo=IST_TZ)
    rows = []
    for i in range(count):
        ts = cur + timedelta(minutes=i)
        p = base_price + i * 0.1
        rows.append(
            {
                "ts_ist": ts.isoformat(timespec="seconds"),
                "trade_date": trade_day.isoformat(),
                "open": round(p, 2),
                "high": round(p + 0.5, 2),
                "low": round(p - 0.3, 2),
                "close": round(p + 0.2, 2),
                "volume": 1500 + i * 10,
                "oi": 0,
            }
        )
    return rows


def _latest_weekday() -> date:
    d = datetime.now(tz=IST_TZ).date()
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


class _FakeFeedForHub:
    def __init__(self) -> None:
        self.subscribed_broker: str = ""
        self.subscribed_symbols: list[str] = []
        self.released_count: int = 0

    def ensure_nifty500_ws(self, broker_id: str, subs):
        self.subscribed_broker = broker_id
        self.subscribed_symbols = [s["symbol"] for s in subs]
        return True

    def release_nifty500_ws(self, broker_id=None):
        self.released_count += 1
        self.subscribed_symbols = []


class TestUpstoxSingleCallTodayIntraday(unittest.TestCase):
    def test_upstox_today_only_intraday_makes_exactly_one_http_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            today_d = datetime.now(tz=IST_TZ).date()
            urls: list[str] = []

            class _Resp(io.BytesIO):
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            def fake_urlopen(req, timeout=12):
                urls.append(req.full_url)
                payload = {
                    "status": "success",
                    "data": {
                        "candles": [
                            [f"{today_d.isoformat()}T09:15:00+05:30", 100.0, 102.0, 99.5, 101.0, 5000, 0],
                            [f"{today_d.isoformat()}T09:16:00+05:30", 101.0, 103.0, 100.5, 102.5, 6200, 0],
                        ]
                    },
                }
                return _Resp(json.dumps(payload).encode("utf-8"))

            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                rows = mgr._fetch_upstox_chunk(
                    symbol="RELIANCE",
                    exchange="NSE",
                    timeframe="1minute",
                    chunk_start=today_d,
                    chunk_end=today_d,
                    instrument_key="NSE_EQ|INE002A01018",
                )

            self.assertEqual(len(urls), 1)
            self.assertIn("/v3/historical-candle/intraday/", urls[0])
            self.assertEqual(len(rows), 2)


class TestNifty500IntradayWSHubLifecycle(unittest.TestCase):
    def test_first_login_before_open_zero_api_calls_and_subscribes_ws(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hist = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            feed = _FakeFeedForHub()
            hub = Nifty500IntradayWSHub(hist_manager=hist, feed_manager=feed, flush_interval_sec=60.0)
            trade_day = _latest_weekday()
            pre_open = datetime(trade_day.year, trade_day.month, trade_day.day, 8, 50, 0, tzinfo=IST_TZ)

            api_calls = []

            def fetcher(sym, exch, g_start, g_end):
                api_calls.append((sym, g_start, g_end))
                return []

            try:
                res = hub.on_broker_login(
                    "upstox",
                    symbols=["RELIANCE", "TCS", "INFY"],
                    now_ist=pre_open,
                    blocking=True,
                    intraday_fetcher=fetcher,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(len(api_calls), 0)
                self.assertEqual(feed.subscribed_broker, "upstox")
                self.assertEqual(feed.subscribed_symbols, ["RELIANCE", "TCS", "INFY"])
                self.assertTrue(hub.is_symbol_live_covered("RELIANCE", "NSE", "upstox"))
            finally:
                hub.stop()

    def test_first_login_after_open_then_ws_bars_then_logout_and_relogin_gap_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hist = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            feed = _FakeFeedForHub()
            hub = Nifty500IntradayWSHub(hist_manager=hist, feed_manager=feed, flush_interval_sec=60.0)
            trade_day = _latest_weekday()
            full_day_bars = _make_1m_bars(trade_day, "09:15", 120, base_price=250.0)  # 09:15 .. 11:14

            fetch_log: list[tuple[str, str, str]] = []

            def fetcher(sym, exch, g_start, g_end):
                fetch_log.append((sym, g_start.strftime("%H:%M"), g_end.strftime("%H:%M")))
                return list(full_day_bars)

            try:
                # ── Step 1: First login at 09:45 IST -> downloads 09:15..09:44 (30 bars), 1 call per stock ──
                t_login1 = datetime(trade_day.year, trade_day.month, trade_day.day, 9, 45, 10, tzinfo=IST_TZ)
                hub.on_broker_login(
                    "upstox",
                    symbols=["RELIANCE", "TCS"],
                    now_ist=t_login1,
                    blocking=True,
                    intraday_fetcher=fetcher,
                )
                self.assertEqual(len(fetch_log), 2)
                self.assertEqual(fetch_log[0][1:], ("09:15", "09:44"))
                self.assertEqual(feed.subscribed_symbols, ["RELIANCE", "TCS"])

                stored_1 = hist.get_records(
                    symbol="RELIANCE",
                    exchange="NSE",
                    timeframe="1minute",
                    from_date=trade_day.isoformat(),
                    to_date=trade_day.isoformat(),
                    view="full",
                    provider="upstox",
                    adjustment_mode="raw",
                )["rows"]
                self.assertEqual(len(stored_1), 30)
                self.assertEqual(stored_1[0]["ts_ist"], f"{trade_day.isoformat()}T09:15:00+05:30")
                self.assertEqual(stored_1[-1]["ts_ist"], f"{trade_day.isoformat()}T09:44:00+05:30")

                # ── Live WS ticks build 09:45 and 09:46 completed 1m bars ──
                with patch("core.intraday_ws_hub._now_ist", return_value=datetime(trade_day.year, trade_day.month, trade_day.day, 9, 47, 5, tzinfo=IST_TZ)):
                    hub.ingest_ticks(
                        "upstox",
                        {
                            "RELIANCE": {
                                "symbol": "RELIANCE",
                                "ltp": 260.0,
                                "volume": 100_000,
                                "ts_ist": f"{trade_day.isoformat()}T09:45:10+05:30",
                            },
                            "TCS": {
                                "symbol": "TCS",
                                "ltp": 3500.0,
                                "volume": 50_000,
                                "ts_ist": f"{trade_day.isoformat()}T09:45:10+05:30",
                            },
                        },
                    )
                    hub.ingest_ticks(
                        "upstox",
                        {
                            "RELIANCE": {
                                "symbol": "RELIANCE",
                                "ltp": 262.0,
                                "volume": 104_000,
                                "ts_ist": f"{trade_day.isoformat()}T09:45:50+05:30",
                            },
                        },
                    )
                    finalized = hub.ingest_ticks(
                        "upstox",
                        {
                            "RELIANCE": {
                                "symbol": "RELIANCE",
                                "ltp": 261.5,
                                "volume": 105_500,
                                "ts_ist": f"{trade_day.isoformat()}T09:46:12+05:30",
                            },
                            "TCS": {
                                "symbol": "TCS",
                                "ltp": 3510.0,
                                "volume": 52_000,
                                "ts_ist": f"{trade_day.isoformat()}T09:46:12+05:30",
                            },
                        },
                    )
                    self.assertEqual(finalized, 2)

                # ── User logs out at 09:47 IST -> flushes 09:45 & 09:46 bars and releases WS ──
                t_logout = datetime(trade_day.year, trade_day.month, trade_day.day, 9, 47, 15, tzinfo=IST_TZ)
                hub.on_broker_logout("upstox", now_ist=t_logout)
                self.assertFalse(hub.is_active("upstox"))
                self.assertEqual(feed.released_count, 1)

                stored_after_logout = hist.get_records(
                    symbol="RELIANCE",
                    exchange="NSE",
                    timeframe="1minute",
                    from_date=trade_day.isoformat(),
                    to_date=trade_day.isoformat(),
                    view="full",
                    provider="upstox",
                    adjustment_mode="raw",
                )["rows"]
                # 30 backfilled (09:15..09:44) + 2 live WS bars (09:45, 09:46) = 32 bars!
                self.assertEqual(len(stored_after_logout), 32)
                bar_0945 = next(r for r in stored_after_logout if r["ts_ist"].endswith("09:45:00+05:30"))
                self.assertEqual(bar_0945["volume"], 4000)
                self.assertEqual(bar_0945["high"], 262.0)

                # ── Step 2: Re-login at 10:10 IST -> backfills ONLY unavailable bars (09:47..10:09) ──
                fetch_log.clear()
                t_login2 = datetime(trade_day.year, trade_day.month, trade_day.day, 10, 10, 5, tzinfo=IST_TZ)
                hub.on_broker_login(
                    "upstox",
                    symbols=["RELIANCE", "TCS"],
                    now_ist=t_login2,
                    blocking=True,
                    intraday_fetcher=fetcher,
                )
                self.assertEqual(len(fetch_log), 2)
                self.assertEqual(fetch_log[0][1:], ("09:47", "10:09"))
                self.assertEqual(feed.subscribed_symbols, ["RELIANCE", "TCS"])

                stored_after_relogin = hist.get_records(
                    symbol="RELIANCE",
                    exchange="NSE",
                    timeframe="1minute",
                    from_date=trade_day.isoformat(),
                    to_date=trade_day.isoformat(),
                    view="full",
                    provider="upstox",
                    adjustment_mode="raw",
                )["rows"]
                # 09:15..10:09 = 55 contiguous 1m bars, with our live WS 09:45 bar preserved!
                self.assertEqual(len(stored_after_relogin), 55)
                bar_0945_after = next(r for r in stored_after_relogin if r["ts_ist"].endswith("09:45:00+05:30"))
                self.assertEqual(bar_0945_after["volume"], 4000)

                # ── Immediate logout + re-login within the same minute -> 0 API calls! ──
                fetch_log.clear()
                hub.on_broker_logout("upstox", now_ist=t_login2)
                hub.on_broker_login(
                    "upstox",
                    symbols=["RELIANCE", "TCS"],
                    now_ist=t_login2,
                    blocking=True,
                    intraday_fetcher=fetcher,
                )
                self.assertEqual(len(fetch_log), 0)
            finally:
                hub.stop()


class TestZeroApiCallConsumersWithActiveWSHub(unittest.TestCase):
    def test_screener_alerts_and_live_ws_make_zero_api_calls_when_hub_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hist = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            feed = _FakeFeedForHub()
            hub = Nifty500IntradayWSHub(hist_manager=hist, feed_manager=feed, flush_interval_sec=60.0)
            today_d = date(2026, 4, 15)  # Deterministic NSE trading weekday (Wednesday, non-holiday)
            # Seed 100 1-minute bars (20 x 5-minute bars) for today in local store via hub upsert
            bars_1m = _make_1m_bars(today_d, "09:15", 100, base_price=150.0)
            hist.upsert_live_1m_bars(symbol="RELIANCE", exchange="NSE", bars=bars_1m, provider="upstox")
            hist.upsert_live_1m_bars(symbol="TCS", exchange="NSE", bars=bars_1m, provider="upstox")

            # Mark hub active covering RELIANCE & TCS (no API calls since pre-open time mock)
            pre_open = datetime(today_d.year, today_d.month, today_d.day, 8, 55, 0, tzinfo=IST_TZ)
            hub.on_broker_login(
                "upstox",
                symbols=["RELIANCE", "TCS"],
                now_ist=pre_open,
                blocking=True,
                intraday_fetcher=lambda *a: [],
            )

            try:
                # Patch global intraday_ws_hub and assert hist.download is NEVER invoked!
                fake_midday = datetime(today_d.year, today_d.month, today_d.day, 12, 0, 0, tzinfo=IST_TZ)

                class _FakeMiddayDt(datetime):
                    @classmethod
                    def now(cls, tz=None):
                        return fake_midday if tz is None else fake_midday.astimezone(tz)

                with (
                    patch("core.intraday_ws_hub.intraday_ws_hub", hub),
                    patch("core.intraday_ws_hub.datetime", _FakeMiddayDt),
                    patch("screener.engine.datetime", _FakeMiddayDt),
                    patch("screener.alerts.datetime", _FakeMiddayDt),
                    patch("screener.live_engine.datetime", _FakeMiddayDt),
                    patch.object(hist, "download", side_effect=AssertionError("REST download must NOT be called!")),
                ):
                    # 1) ScreenerEngine.scan (5minute) -> 0 API calls
                    screener = ScreenerEngine(hist_manager=hist, registry=ScreenRegistry(), universes=UniverseResolver())
                    scan_res = screener.scan(
                        screen_id="all_metrics",
                        universe="CUSTOM",
                        symbols=["RELIANCE", "TCS"],
                        exchange="NSE",
                        timeframe="5minute",
                        provider="upstox",
                    )
                    self.assertTrue(scan_res["ok"])
                    self.assertEqual(scan_res["api_calls_made"], 0)
                    self.assertGreaterEqual(len(scan_res["results"]), 1)

                    # 2) ScannerAlertsManager -> uses ScreenerEngine -> 0 API calls
                    alerts = ScannerAlertsManager(
                        store_file=Path(tmpdir) / "alerts.json",
                        scan_runner=lambda **kw: screener.scan(**kw),
                    )
                    try:
                        sub_res = alerts.create_or_update(
                            {
                                "name": "Zero-API WS Alert",
                                "mode": "python",
                                "screen_id": "all_metrics",
                                "symbols": ["RELIANCE", "TCS"],
                                "timeframe": "5minute",
                                "frequency_sec": 60,
                            },
                            provider="upstox",
                            run_initial_scan=True,
                        )
                        self.assertTrue(sub_res["ok"])
                        self.assertGreaterEqual(sub_res["subscription"]["last_matched_count"], 1)
                    finally:
                        alerts.stop_scheduler()

                    # 3) LiveScreenerEngine warmup -> 0 API calls
                    live_eng = LiveScreenerEngine(
                        hist_manager=hist,
                        registry=ScreenRegistry(),
                        universes=UniverseResolver(),
                    )
                    try:
                        live_eng.start(
                            symbols=["RELIANCE", "TCS"],
                            timeframe="5minute",
                            screen_id="all_metrics",
                            provider="upstox",
                            closed_bars_only=True,
                            poll_interval_sec=5.0,
                            live_fetcher=lambda syms: {},
                        )
                        deadline = time.time() + 5.0
                        while time.time() < deadline:
                            st = live_eng.status()
                            if st["phase"] == "streaming":
                                break
                            time.sleep(0.05)
                        st = live_eng.status()
                        self.assertEqual(st["phase"], "streaming")
                        self.assertEqual(st["evaluated_count"], 2)
                    finally:
                        live_eng.stop(silent=True)

                    # 4) HotStandbyFeedManager.fetch_live_quotes_for -> 0 REST calls when WS connected
                    rest_calls = []

                    def fail_rest(syms):
                        rest_calls.append(syms)
                        raise AssertionError("REST quote fallback must NOT be called when WS hub is connected!")

                    fake_ws = MagicMock()
                    fake_ws.supports.return_value = True
                    fake_ws.is_connected.return_value = True
                    fake_ws.get_cached_quotes.return_value = (
                        {"RELIANCE": {"symbol": "RELIANCE", "ltp": 160.0, "source": "upstox"}},
                        12.0,
                    )
                    fake_ws.status.return_value = {"connected": True, "last_tick_age_sec": 1.0}
                    fm = HotStandbyFeedManager(fetchers={"upstox": fail_rest}, broker_ws=fake_ws)
                    q_res = fm.fetch_live_quotes_for(["RELIANCE", "TCS"], provider="upstox")
                    self.assertTrue(q_res["ok"])
                    self.assertEqual(q_res["transport"], "broker_websocket")
                    self.assertEqual(q_res["batch_count"], 0)
                    self.assertEqual(len(rest_calls), 0)
            finally:
                hub.stop()


class TestMissing1mRangeHelper(unittest.TestCase):
    def test_compute_missing_1m_ranges_detects_middle_and_trailing_gaps(self) -> None:
        d = date(2026, 12, 7)
        existing = [
            "2026-12-07T09:15:00+05:30",
            "2026-12-07T09:16:00+05:30",
            "2026-12-07T09:20:00+05:30",
        ]
        target = datetime(2026, 12, 7, 9, 22, 0, tzinfo=IST_TZ)
        ranges = compute_missing_1m_ranges(existing, d, target)
        self.assertEqual(
            [(s.strftime("%H:%M"), e.strftime("%H:%M")) for s, e in ranges],
            [("09:17", "09:19"), ("09:21", "09:22")],
        )


class TestBrokerWSPerformanceAndLivePush(unittest.TestCase):
    def test_batch_resolve_keys_and_cache(self) -> None:
        from core.instruments import InstrumentIndex, InstrumentRecord

        with tempfile.TemporaryDirectory() as tmp:
            idx = InstrumentIndex(Path(tmp) / "instruments.db")
            idx.upsert_records(
                "upstox",
                [
                    InstrumentRecord(
                        broker_id="upstox",
                        exchange="NSE",
                        segment="NSE_EQ",
                        trading_symbol="RELIANCE",
                        asset_symbol="RELIANCE",
                        name="Reliance Industries",
                        instrument_type="EQUITY",
                        instrument_key="NSE_EQ|INE002A01018",
                    ),
                    InstrumentRecord(
                        broker_id="upstox",
                        exchange="NSE",
                        segment="NSE_EQ",
                        trading_symbol="TCS",
                        asset_symbol="TCS",
                        name="Tata Consultancy Services",
                        instrument_type="EQUITY",
                        instrument_key="NSE_EQ|INE467B01029",
                    ),
                ],
            )
            subs = [
                {"symbol": "RELIANCE", "exchange": "NSE", "instrument_type": "EQUITY"},
                {"symbol": "TCS", "exchange": "NSE", "instrument_type": "EQUITY"},
                {"symbol": "UNKNOWN_XYZ", "exchange": "NSE", "instrument_type": "EQUITY"},
            ]
            resolved = idx.resolve_keys_batch(subs, broker_id="upstox")
            self.assertEqual(resolved["NSE_EQ|INE002A01018"]["symbol"], "RELIANCE")
            self.assertEqual(resolved["NSE_EQ|INE467B01029"]["symbol"], "TCS")
            self.assertEqual(len(resolved), 2)
            # Second call hits in-memory cache cleanly
            resolved2 = idx.resolve_keys_batch(subs, broker_id="upstox")
            self.assertEqual(resolved2, resolved)

    def test_ws_set_scope_subscriptions_is_idempotent(self) -> None:
        from core.broker_ws import UpstoxWSFeedClient
        from core.instruments import InstrumentIndex

        with tempfile.TemporaryDirectory() as tmp:
            client = UpstoxWSFeedClient(instruments=InstrumentIndex(Path(tmp) / "inst.db"))
            subs = [{"symbol": "RELIANCE", "exchange": "NSE", "instrument_type": "EQUITY", "instrument_key": ""}]
            with patch.object(client, "start"):
                client.set_scope_subscriptions("watchlist", subs)
                self.assertTrue(client._sub_dirty.is_set())
                client._sub_dirty.clear()
                # Calling again with identical subscriptions must NOT mark dirty
                client.set_scope_subscriptions("watchlist", subs)
                self.assertFalse(client._sub_dirty.is_set())
                # Adding a new symbol DOES mark dirty
                client.set_scope_subscriptions(
                    "watchlist",
                    subs + [{"symbol": "TCS", "exchange": "NSE", "instrument_type": "EQUITY", "instrument_key": ""}],
                )
                self.assertTrue(client._sub_dirty.is_set())

    def test_live_terminal_pushes_ws_ticks_with_zero_rest_polling(self) -> None:
        from core.audit import AuditTrail
        from core.instruments import InstrumentIndex

        rest_calls = 0

        def _counting_rest(_syms):
            nonlocal rest_calls
            rest_calls += 1
            return {}

        fake_ws = MagicMock()
        fake_ws.supports.return_value = True
        fake_ws.is_connected.return_value = True
        fake_ws.status.return_value = {
            "upstox": {
                "broker_id": "upstox",
                "connected": True,
                "subscribed_count": 496,
                "ticks_received": 1200,
                "last_error": "",
            }
        }

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            fm = HotStandbyFeedManager(
                primary_id="upstox",
                audit=AuditTrail(p / "audit.db"),
                fetchers={"upstox": _counting_rest},
                watchlist_file=p / "watchlist.json",
                instruments=InstrumentIndex(p / "inst.db"),
                broker_ws=fake_ws,
            )
            fm._stream_interval_sec = 0.05
            q = fm.register_listener()
            try:
                # Push a real-time Broker WS tick for a default watchlist symbol
                fm._on_broker_ws_ticks(
                    "upstox",
                    {
                        "RELIANCE": {
                            "symbol": "RELIANCE",
                            "exchange": "NSE",
                            "ltp": 2955.5,
                            "prev_close": 2900.0,
                            "volume": 100000,
                            "source": "upstox",
                            "ts_ist": "2026-12-07T10:15:00+05:30",
                        }
                    },
                    8.5,
                )
                ev = q.get(timeout=1.0)
                self.assertEqual(ev["type"], "tick_snapshot")
                self.assertEqual(ev["active_transport"], "broker_websocket")
                self.assertTrue(ev["broker_ws_connected"])
                self.assertEqual(ev["broker_ws_subscribed_count"], 496)
                # Let _stream_loop run several cycles — must make ZERO REST polls!
                time.sleep(0.25)
                self.assertEqual(rest_calls, 0)
            finally:
                fm.unregister_listener(q)

    def test_paper_deployment_exposes_order_book_and_trade_list(self) -> None:
        from core.audit import AuditTrail
        from deploy.manager import DeploymentManager
        from execution.oms import OrderManagementSystem

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            audit = AuditTrail(p / "audit.db")
            oms = OrderManagementSystem(db_path=p / "oms.db", audit=audit)
            dm = DeploymentManager(db_path=p / "deployments.db", audit=audit, oms=oms)
            dep = dm.deploy(
                name="Paper Breakout Test",
                exec_mode="paper",
                strategy_id="ema_crossover",
                symbols=["RELIANCE"],
                exchange="NSE",
                timeframe="5minute",
                initial_capital=100000.0,
                start_worker=False,
            )
            dep_id = dep["deployment"]["id"]
            try:
                # Entry BUY -> appears in Order Book (filled entry + resting protective SL) + Open Positions
                dm.trigger_manual_signal(dep_id, symbol="RELIANCE", side="BUY", price=2500.0, qty=10, reason="BREAKOUT_ENTRY")
                snap1 = dm.list_deployments()
                entry_orders = [o for o in snap1["orders"] if o["side"] == "BUY"]
                stop_orders = [o for o in snap1["orders"] if o.get("order_type") in {"SL", "SL-M"}]
                self.assertEqual(len(entry_orders), 1)
                self.assertEqual(len(stop_orders), 1)
                self.assertEqual(entry_orders[0]["symbol"], "RELIANCE")
                self.assertEqual(entry_orders[0]["deployment_name"], "Paper Breakout Test")
                self.assertEqual(entry_orders[0]["exec_mode"], "paper")
                self.assertEqual(stop_orders[0]["status"], "OPEN")

                # Exit SELL -> cancels protective SL and appears in Order Book + Trade List (1 closed trade)
                dm.trigger_manual_signal(dep_id, symbol="RELIANCE", side="SELL", price=2550.0, qty=10, reason="TAKE_PROFIT")
                snap2 = dm.list_deployments()
                filled_orders = [o for o in snap2["orders"] if o.get("status") == "FILLED"]
                self.assertEqual(len(filled_orders), 2)
                self.assertEqual(len(snap2["trades"]), 1)
                self.assertEqual(snap2["trades"][0]["symbol"], "RELIANCE")
                self.assertEqual(snap2["trades"][0]["deployment_name"], "Paper Breakout Test")
                self.assertEqual(snap2["trades"][0]["exec_mode"], "paper")
                self.assertGreater(snap2["trades"][0]["net_pnl"], 0.0)
            finally:
                dm.control(dep_id, "stop")
                oms.close_connections()


class TestNseUniverseHtmlRejectionAndBackfillGuard(unittest.TestCase):
    def test_parse_symbols_rejects_html_404_page_with_js_lines(self) -> None:
        from screener.nse_universe_sync import parse_symbols_from_csv_text

        html_404 = """<!DOCTYPE html>
<html lang="en">
<head><title>Error 404</title>
<script>
gtag('js', new Date());
$('#sfsearchSubWrap').on('click', function() {
//getNifty50Data();
padding:8px;
});
</script>
</head>
<body><h1>Not Found</h1></body>
</html>"""
        self.assertEqual(parse_symbols_from_csv_text(html_404, kind="index"), [])

        # Also verify malformed non-HTML lines (CSS/JS fragments) are rejected by strict NSE regex
        garbage_lines = "gtag('js'\npadding:8px;\n});\n{\nRELIANCE\nM&M\n360ONE\nBAJAJ-AUTO\n"
        self.assertEqual(
            parse_symbols_from_csv_text(garbage_lines, kind="index"),
            ["RELIANCE", "M&M", "360ONE", "BAJAJ-AUTO"],
        )

    def test_sync_universe_skips_html_from_first_url_and_uses_fallback_csv(self) -> None:
        from screener.nse_universe_sync import NseUniverseSync

        html_404 = "<!DOCTYPE html><html><head><title>Error 404</title></head><body>gtag('js',1);</body></html>"
        valid_csv = (
            "Company Name,Industry,Symbol,Series,ISIN Code\n"
            "Reliance Industries,Oil,RELIANCE,EQ,INE002A01018\n"
            "TCS,IT,TCS,EQ,INE467B01029\n"
            "Infosys,IT,INFY,EQ,INE009A01021\n"
            "HDFC Bank,Banking,HDFCBANK,EQ,INE040A01034\n"
            "Mahindra & Mahindra,Auto,M&M,EQ,INE101A01026\n"
            "360 ONE WAM,Finance,360ONE,EQ,INE466L01038\n"
        )
        calls: list[str] = []

        def fake_http_get(url: str, timeout: float) -> str:
            calls.append(url)
            if len(calls) == 1:
                return html_404
            return valid_csv

        with tempfile.TemporaryDirectory() as tmp:
            syncer = NseUniverseSync(universes_dir=Path(tmp), http_getter=fake_http_get)
            res = syncer.sync_universe("NIFTY_500")
            self.assertTrue(res["ok"])
            self.assertEqual(res["symbol_count"], 6)
            self.assertEqual(len(calls), 2)
            syms, _ = syncer.read_universe_csv("NIFTY_500")
            self.assertEqual(syms, ["RELIANCE", "TCS", "INFY", "HDFCBANK", "M&M", "360ONE"])

    def test_uncapped_symbols_for_deploy_backtest_and_alerts(self) -> None:
        from backtest.portfolio import PortfolioBacktestEngine
        from core.audit import AuditTrail
        from deploy.manager import DeploymentManager
        from execution.oms import OrderManagementSystem

        many_syms = [f"SYM{i:03d}" for i in range(1, 151)]  # 150 symbols (> legacy 50 and 100 caps)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            # 1) DeploymentManager preserves all 150 symbols
            audit = AuditTrail(p / "audit.db")
            oms = OrderManagementSystem(db_path=p / "oms.db", audit=audit)
            dm = DeploymentManager(db_path=p / "deployments.db", audit=audit, oms=oms)
            dep = dm.deploy(
                name="Uncapped Deploy Test",
                exec_mode="paper",
                strategy_id="ema_crossover",
                symbols=many_syms,
                exchange="NSE",
                timeframe="5minute",
                initial_capital=500000.0,
                start_worker=False,
            )
            dep_id = dep["deployment"]["id"]
            try:
                self.assertEqual(len(dep["deployment"]["symbols"]), 150)
            finally:
                dm.control(dep_id, "stop")
                oms.close_connections()

            # 2) PortfolioBacktestEngine preserves all 150 symbols (no [:50] truncation)
            from backtest.engine import BacktestEngine

            hist = HistoricalDataManager(db_path=p / "hist.db")
            pbt = PortfolioBacktestEngine(
                hist_manager=hist,
                single_engine=BacktestEngine(hist_manager=hist),
                runs_file=p / "runs.json",
            )
            seen_syms: list[str] = []

            def fake_fetcher(sym, exch, tf, f_d, t_d, **kw):
                seen_syms.append(sym)
                return []

            try:
                pbt.run(
                    strategy="ema_crossover",
                    symbols=many_syms,
                    exchange="NSE",
                    timeframe="1day",
                    from_date="2026-01-01",
                    to_date="2026-02-01",
                    provider="yfinance",
                    fetcher=fake_fetcher,
                )
            except ValueError:
                # Expected because fake rows are empty, after iterating all 150 symbols
                pass
            self.assertEqual(len(seen_syms), 150)

            # 3) ScannerAlertsManager preserves all 150 symbols
            scanned_counts: list[int] = []

            def fake_scan(**kw):
                syms = kw.get("symbols") or []
                scanned_counts.append(len(syms))
                return {"ok": True, "results": [], "matched_count": 0}

            alerts = ScannerAlertsManager(
                store_file=p / "alerts.json",
                scan_runner=fake_scan,
            )
            try:
                res = alerts.create_or_update(
                    {
                        "name": "Uncapped Alert Test",
                        "mode": "python",
                        "screen_id": "all_metrics",
                        "symbols": many_syms,
                        "timeframe": "5minute",
                    },
                    provider="yfinance",
                    run_initial_scan=True,
                    async_initial_scan=False,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(len(res["subscription"]["symbols"]), 150)
                self.assertEqual(scanned_counts, [150])
            finally:
                alerts.stop_scheduler()

    def test_live_ws_quiet_stock_not_falsely_flagged_stale(self) -> None:
        from deploy.manager import _evaluate_quote_freshness

        now_dt = datetime(2026, 12, 8, 13, 38, 0, tzinfo=IST_TZ)
        quiet_ltt = (now_dt - timedelta(seconds=45)).isoformat(timespec="seconds")
        quote_ws = {
            "symbol": "360ONE",
            "ltp": 1120.5,
            "source": "upstox",
            "transport": "broker_websocket",
            "authenticated": True,
            "execution_grade": True,
            "source_timestamp_ist": quiet_ltt,
            "ts_ist": quiet_ltt,
        }
        # On a healthy live Broker WS (frames arriving 0.3s ago), a quiet stock with ltt=45s ago is fresh
        ok_ws = _evaluate_quote_freshness(
            quote_ws,
            timeframe="1minute",
            exec_mode="paper",
            max_quote_age_sec=30.0,
            now_ist=now_dt,
            ws_feed_age_sec=0.3,
        )
        self.assertTrue(ok_ws["fresh"])
        self.assertEqual(ok_ws["status"], "fresh_ws_quiet")

        # If the WS feed itself has gone silent (>30s), it MUST still fail closed as stale!
        stale_ws = _evaluate_quote_freshness(
            quote_ws,
            timeframe="1minute",
            exec_mode="live_auto",
            max_quote_age_sec=30.0,
            now_ist=now_dt,
            ws_feed_age_sec=45.0,
        )
        self.assertFalse(stale_ws["fresh"])
        self.assertEqual(stale_ws["status"], "stale")

        # Without a live WS heartbeat (REST fallback), 45s > 30s MUST still fail closed as stale!
        stale_rest = _evaluate_quote_freshness(
            {**quote_ws, "transport": "rest"},
            timeframe="1minute",
            exec_mode="paper",
            max_quote_age_sec=30.0,
            now_ist=now_dt,
            ws_feed_age_sec=None,
        )
        self.assertFalse(stale_rest["fresh"])
        self.assertEqual(stale_rest["status"], "stale")


class TestBootAuthAndOffHoursWSHardening(unittest.TestCase):
    def test_non_trading_day_weekend_skips_live_ws_and_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hist = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            feed = _FakeFeedForHub()
            hub = Nifty500IntradayWSHub(hist_manager=hist, feed_manager=feed, flush_interval_sec=60.0)
            sat_evening = datetime(2026, 12, 12, 19, 12, 15, tzinfo=IST_TZ)  # Saturday
            sun_morning = datetime(2026, 12, 13, 10, 30, 0, tzinfo=IST_TZ)   # Sunday
            api_calls = []

            def fetcher(sym, exch, g_start, g_end):
                api_calls.append((sym, g_start, g_end))
                return []

            try:
                res_sat = hub.on_broker_login(
                    "upstox",
                    symbols=["RELIANCE", "TCS"],
                    now_ist=sat_evening,
                    blocking=True,
                    intraday_fetcher=fetcher,
                )
                self.assertTrue(res_sat["ok"])
                self.assertFalse(res_sat["ws_subscribed"])
                self.assertEqual(feed.subscribed_symbols, [])
                self.assertEqual(len(api_calls), 0)

                res_sun = hub.on_broker_login(
                    "upstox",
                    symbols=["RELIANCE", "TCS"],
                    now_ist=sun_morning,
                    blocking=True,
                    intraday_fetcher=fetcher,
                )
                self.assertTrue(res_sun["ok"])
                self.assertFalse(res_sun["ws_subscribed"])
                self.assertEqual(feed.subscribed_symbols, [])
                self.assertEqual(len(api_calls), 0)
            finally:
                hub.stop()

    def test_weekday_off_hours_skips_live_ws_subscription(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hist = HistoricalDataManager(db_path=Path(tmpdir) / "hist.db")
            feed = _FakeFeedForHub()
            hub = Nifty500IntradayWSHub(hist_manager=hist, feed_manager=feed, flush_interval_sec=60.0)
            fri_early = datetime(2026, 12, 11, 6, 30, 0, tzinfo=IST_TZ)   # Friday before 08:00
            fri_night = datetime(2026, 12, 11, 19, 12, 0, tzinfo=IST_TZ)  # Friday after 15:35
            api_calls = []

            def fetcher(sym, exch, g_start, g_end):
                api_calls.append((sym, g_start.strftime("%H:%M"), g_end.strftime("%H:%M")))
                return []

            try:
                res_early = hub.on_broker_login(
                    "upstox",
                    symbols=["RELIANCE"],
                    now_ist=fri_early,
                    blocking=True,
                    intraday_fetcher=fetcher,
                )
                self.assertFalse(res_early["ws_subscribed"])
                self.assertEqual(feed.subscribed_symbols, [])
                self.assertEqual(len(api_calls), 0)

                res_night = hub.on_broker_login(
                    "upstox",
                    symbols=["RELIANCE"],
                    now_ist=fri_night,
                    blocking=True,
                    intraday_fetcher=fetcher,
                )
                self.assertFalse(res_night["ws_subscribed"])
                self.assertEqual(feed.subscribed_symbols, [])
                # Post-close weekday still allows session backfill of 09:15..15:29 without opening idle live WS
                self.assertEqual(len(api_calls), 1)
                self.assertEqual(api_calls[0][1:], ("09:15", "15:29"))
            finally:
                hub.stop()

    def test_scanner_alerts_off_hours_and_weekend_skip_broker_ws_and_polling(self) -> None:
        import screener.alerts as alerts_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            store = Path(tmpdir) / "alerts.json"
            mgr = ScannerAlertsManager(store_file=store)
            sat_evening = datetime(2026, 12, 12, 19, 12, 13, tzinfo=IST_TZ)

            # _is_sub_due must NOT re-poll on a weekend once checked previously
            sub = {
                "id": "sa-test1",
                "status": "ACTIVE",
                "frequency_sec": 60,
                "last_checked_ist": "2026-12-11T15:36:00+05:30",
            }
            self.assertFalse(mgr._is_sub_due(sub, sat_evening))

            # _refresh_alerts_ws_scope must release (never subscribe) outside NSE WS window
            fake_fm = MagicMock()
            with (
                patch("screener.alerts._is_nse_ws_window_ist", return_value=False),
                patch("core.feed_manager.feed_manager", fake_fm),
            ):
                mgr._refresh_alerts_ws_scope(provider="upstox")
                # Wait briefly for the daemon sync thread
                deadline = time.time() + 2.0
                while time.time() < deadline and not fake_fm.release_alerts_ws.called:
                    time.sleep(0.02)
                fake_fm.ensure_alerts_ws.assert_not_called()
                fake_fm.release_alerts_ws.assert_called()

            self.assertFalse(alerts_mod._is_nse_ws_window_ist(sat_evening))
            self.assertTrue(alerts_mod._is_nse_ws_window_ist(datetime(2026, 12, 11, 8, 30, 0, tzinfo=IST_TZ)))
            self.assertFalse(alerts_mod._is_nse_ws_window_ist(datetime(2026, 12, 11, 19, 12, 0, tzinfo=IST_TZ)))

    def test_boot_defers_broker_ws_and_alerts_until_operator_login(self) -> None:
        from web.service import BrokerHubService

        svc = BrokerHubService()
        try:
            with (
                patch("web.service.security_manager.is_auth_enforced", return_value=True),
                patch("web.service.security_manager.ensure_bootstrap_code"),
                patch("web.service.security_manager.status", return_value={"active_sessions": 0}),
                patch("web.service.risk_watchdog.start"),
                patch("web.service.deployment_manager.reconcile_startup"),
                patch("web.service.scanner_alerts_manager._maybe_start_scheduler_if_active") as mock_alerts_start,
                patch.object(svc, "_maybe_boot_intraday_ws_hub") as mock_boot_ws,
            ):
                svc.start_background_services()
                self.assertFalse(svc._operator_services_started)
                self.assertIsNone(svc._boot_ws_timer)
                mock_alerts_start.assert_not_called()
                mock_boot_ws.assert_not_called()

                # Once the operator authenticates, deferred market services activate immediately
                svc.on_operator_authenticated()
                self.assertTrue(svc._operator_services_started)
                mock_alerts_start.assert_called_once()
                self.assertIsNotNone(svc._boot_ws_timer)
        finally:
            svc.stop_background_services()


if __name__ == "__main__":
    unittest.main()
