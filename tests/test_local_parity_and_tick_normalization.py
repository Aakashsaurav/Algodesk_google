"""
Regression tests for local vs cloud backtest parity & historical data integrity:
1. Upstox paise -> rupee tick_size normalization + one-time versioned migration.
2. Live already-adjusted providers (Upstox / Zerodha / Yahoo) skip double-adjusting
   splits/bonuses and don't fail on unparameterized NSE demerger/rights entries, while
   `total_return` still applies dividends and unadjusted raw fixtures keep strict guards.
3. Corporate action sync log lookback check (`synced_from_date`).
4. Partial mid-session `1day` bar handling (`intraday_partial`) and automatic EOD refresh.
5. `PortfolioBacktestEngine` surfacing per-symbol errors into `errors` & `warnings`.
"""

from __future__ import annotations

import gzip
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from backtest.engine import BacktestEngine
from backtest.portfolio import PortfolioBacktestEngine
from config import IST_TZ
from core.historical import HistoricalDataManager
from core.historical.adjustments.corporate_actions import apply_corporate_actions
from core.instruments import InstrumentIndex, _normalize_upstox_tick_size


class _FakeHTTPResp:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> "_FakeHTTPResp":
        return self

    def __exit__(self, *_args) -> bool:
        return False


class TestUpstoxTickSizeNormalization(unittest.TestCase):
    def test_normalize_upstox_tick_size_values(self) -> None:
        self.assertAlmostEqual(_normalize_upstox_tick_size(5.0), 0.05)
        self.assertAlmostEqual(_normalize_upstox_tick_size(10.0), 0.10)
        self.assertAlmostEqual(_normalize_upstox_tick_size(100.0), 1.00)
        self.assertAlmostEqual(_normalize_upstox_tick_size(0.25), 0.0025)
        # Synthetic rupee fixtures (< 0.25) and invalid values are preserved/defaulted safely
        self.assertAlmostEqual(_normalize_upstox_tick_size(0.05), 0.05)
        self.assertAlmostEqual(_normalize_upstox_tick_size(0.01), 0.01)
        self.assertAlmostEqual(_normalize_upstox_tick_size(0.0), 0.05)
        self.assertAlmostEqual(_normalize_upstox_tick_size(None), 0.05)

    def test_one_time_migration_and_sync_upstox_master(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "instruments.db"
            # Seed a legacy instruments DB before migration v1 existed
            with sqlite3.connect(str(db_path)) as conn:
                conn.execute(
                    """
                    CREATE TABLE instruments (
                        broker_id TEXT NOT NULL,
                        exchange TEXT NOT NULL,
                        segment TEXT NOT NULL,
                        trading_symbol TEXT NOT NULL,
                        asset_symbol TEXT NOT NULL,
                        name TEXT NOT NULL DEFAULT '',
                        instrument_type TEXT NOT NULL,
                        instrument_key TEXT NOT NULL,
                        instrument_token TEXT,
                        expiry TEXT,
                        strike REAL,
                        lot_size INTEGER NOT NULL DEFAULT 1,
                        tick_size REAL NOT NULL DEFAULT 0.05,
                        updated_at TEXT NOT NULL DEFAULT '',
                        PRIMARY KEY (broker_id, instrument_key)
                    )
                    """
                )
                conn.executemany(
                    """
                    INSERT INTO instruments
                    (broker_id, exchange, segment, trading_symbol, asset_symbol, name,
                     instrument_type, instrument_key, tick_size, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '2026-01-01T00:00:00+05:30')
                    """,
                    [
                        ("upstox", "NSE", "NSE_EQ", "HDFCBANK", "HDFCBANK", "HDFC Bank", "EQUITY", "NSE_EQ|INE040A01034", 5.0),
                        ("upstox", "NSE", "NSE_EQ", "RELIANCE", "RELIANCE", "Reliance", "EQUITY", "NSE_EQ|INE002A01018", 10.0),
                        ("upstox", "NSE", "NSE_EQ", "HIGHTICK", "HIGHTICK", "High Tick", "EQUITY", "NSE_EQ|INE999999999", 50.0),
                        ("zerodha", "NSE", "NSE", "RELIANCE", "RELIANCE", "Reliance", "EQUITY", "NSE:RELIANCE", 0.05),
                    ],
                )
                conn.commit()

            idx1 = InstrumentIndex(db_path=db_path)
            hdfc = idx1.find_exact("HDFCBANK", broker_id="upstox", exchange="NSE")
            rel = idx1.find_exact("RELIANCE", broker_id="upstox", exchange="NSE")
            high = idx1.find_exact("HIGHTICK", broker_id="upstox", exchange="NSE")
            z_rel = idx1.find_exact("RELIANCE", broker_id="zerodha", exchange="NSE")
            self.assertAlmostEqual(hdfc["tick_size"], 0.05)
            self.assertAlmostEqual(rel["tick_size"], 0.10)
            self.assertAlmostEqual(high["tick_size"], 0.50)
            self.assertAlmostEqual(z_rel["tick_size"], 0.05)

            # Second open must NOT divide >= 0.25 rupee values (e.g., 0.50) again
            idx2 = InstrumentIndex(db_path=db_path)
            high2 = idx2.find_exact("HIGHTICK", broker_id="upstox", exchange="NSE")
            self.assertAlmostEqual(high2["tick_size"], 0.50)

            # Verify sync_upstox_master normalizes paise JSON payloads
            gz_buf = io.BytesIO()
            with gzip.GzipFile(fileobj=gz_buf, mode="wb") as gz:
                gz.write(
                    json.dumps(
                        [
                            {
                                "segment": "NSE_EQ",
                                "exchange": "NSE",
                                "trading_symbol": "TCS",
                                "asset_symbol": "TCS",
                                "name": "TCS",
                                "instrument_type": "EQ",
                                "instrument_key": "NSE_EQ|INE467B01029",
                                "lot_size": 1,
                                "tick_size": 10.0,
                            },
                            {
                                "segment": "NSE_EQ",
                                "exchange": "NSE",
                                "trading_symbol": "HDFCBANK",
                                "asset_symbol": "HDFCBANK",
                                "name": "HDFC Bank",
                                "instrument_type": "EQ",
                                "instrument_key": "NSE_EQ|INE040A01034",
                                "lot_size": 1,
                                "tick_size": 5.0,
                            },
                        ]
                    ).encode("utf-8")
                )
            with patch("urllib.request.urlopen", return_value=_FakeHTTPResp(gz_buf.getvalue())):
                idx2.sync_upstox_master()
            tcs = idx2.find_exact("TCS", broker_id="upstox", exchange="NSE")
            hdfc2 = idx2.find_exact("HDFCBANK", broker_id="upstox", exchange="NSE")
            self.assertAlmostEqual(tcs["tick_size"], 0.10)
            self.assertAlmostEqual(hdfc2["tick_size"], 0.05)


class TestProviderAdjustedCorporateActionsAndSyncLog(unittest.TestCase):
    def test_upstox_does_not_double_adjust_or_fail_on_demerger_rights(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hist = HistoricalDataManager(db_path=Path(tmp) / "ohlcv.db")
            # Seed Reliance NSE actions including underspecified rights/demerger + bonus 1:1 + dividend
            hist.record_corporate_action(
                symbol="RELIANCE", exchange="NSE", ex_date="2020-05-13",
                action_type="rights", ratio=1.0, purpose="Rights", source="nse_mcp",
            )
            hist.record_corporate_action(
                symbol="RELIANCE", exchange="NSE", ex_date="2023-07-20",
                action_type="demerger", ratio=1.0, purpose="Demerger", source="nse_mcp",
            )
            hist.record_corporate_action(
                symbol="RELIANCE", exchange="NSE", ex_date="2024-10-28",
                action_type="bonus", ratio=2.0, adjustment_factor=0.5, purpose="Bonus 1:1", source="nse_mcp",
            )
            hist.record_corporate_action(
                symbol="RELIANCE", exchange="NSE", ex_date="2025-08-14",
                action_type="dividend", ratio=1.0, dividend_amount=5.5, purpose="Dividend", source="nse_mcp",
            )

            # Direct apply_corporate_actions remains strict on underspecified demerger/rights
            with self.assertRaises(ValueError):
                apply_corporate_actions(
                    [
                        {"trade_date": "2023-07-19", "ts_ist": "2023-07-19T09:15:00+05:30", "open": 1300.0, "high": 1310.0, "low": 1295.0, "close": 1305.0, "volume": 1000},
                        {"trade_date": "2023-07-20", "ts_ist": "2023-07-20T09:15:00+05:30", "open": 1305.0, "high": 1315.0, "low": 1300.0, "close": 1310.0, "volume": 1000},
                    ],
                    [{"ex_date": "2023-07-20", "action_type": "demerger", "ratio": 1.0}],
                    "split_adjusted",
                )

            # Smooth already-adjusted Upstox V3 bars across 2024-10-25..2025-08-14
            upstox_bars = [
                {"trade_date": "2024-10-25", "ts_ist": "2024-10-25T00:00:00+05:30", "open": 1325.0, "high": 1335.0, "low": 1320.0, "close": 1328.0, "volume": 5000000, "oi": 0},
                {"trade_date": "2024-10-28", "ts_ist": "2024-10-28T00:00:00+05:30", "open": 1330.0, "high": 1345.0, "low": 1325.0, "close": 1340.0, "volume": 6000000, "oi": 0},
                {"trade_date": "2025-08-13", "ts_ist": "2025-08-13T00:00:00+05:30", "open": 1400.0, "high": 1410.0, "low": 1395.0, "close": 1405.0, "volume": 4000000, "oi": 0},
                {"trade_date": "2025-08-14", "ts_ist": "2025-08-14T00:00:00+05:30", "open": 1400.0, "high": 1408.0, "low": 1390.0, "close": 1402.0, "volume": 4200000, "oi": 0},
            ]
            with patch.object(hist, "_fetch_upstox_chunk", return_value=upstox_bars), patch.object(
                hist, "sync_corporate_actions_detailed",
                return_value={"ok": True, "source": "nse_mcp", "actions_count": 4, "error": ""},
            ):
                # Download raw first (sets provider_adjusted=1 for Upstox)
                hist.download(
                    symbol="RELIANCE",
                    exchange="NSE",
                    timeframe="1day",
                    from_date="2024-10-25",
                    to_date="2025-08-14",
                    provider="upstox",
                    adjustment_mode="raw",
                )
                raw_meta = hist.get_asset_history("RELIANCE", "NSE", "1day", provider="upstox", adjustment_mode="raw")
                self.assertTrue(raw_meta["provider_adjusted"])

                # Deriving split_adjusted must preserve 1328.0 (NOT halve to 664.0) and NOT raise on demerger/rights
                adj_res = hist.download(
                    symbol="RELIANCE",
                    exchange="NSE",
                    timeframe="1day",
                    from_date="2024-10-25",
                    to_date="2025-08-14",
                    provider="upstox",
                    adjustment_mode="split_adjusted",
                )
                rows_by_d = {r["trade_date"]: r for r in adj_res["snapshot"]["rows"]}
                self.assertAlmostEqual(rows_by_d["2024-10-25"]["close"], 1328.0)

                # total_return must still adjust pre-dividend bars without double-halving bonus
                tr_res = hist.download(
                    symbol="RELIANCE",
                    exchange="NSE",
                    timeframe="1day",
                    from_date="2024-10-25",
                    to_date="2025-08-14",
                    provider="upstox",
                    adjustment_mode="total_return",
                )
                tr_by_d = {r["trade_date"]: r for r in tr_res["snapshot"]["rows"]}
                expected_pre_div = round(1328.0 * (1405.0 - 5.5) / 1405.0, 2)
                self.assertAlmostEqual(tr_by_d["2024-10-25"]["close"], expected_pre_div, places=1)
                self.assertAlmostEqual(tr_by_d["2025-08-14"]["close"], 1402.0)

    def test_yahoo_split_adjusted_does_not_double_divide_quote_bars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hist = HistoricalDataManager(db_path=Path(tmp) / "ohlcv.db")
            ts1 = int(datetime(2024, 10, 25, 9, 15, tzinfo=IST_TZ).timestamp())
            ts2 = int(datetime(2024, 10, 28, 9, 15, tzinfo=IST_TZ).timestamp())
            ev_ts = int(datetime(2024, 10, 28, 0, 0, tzinfo=IST_TZ).timestamp())
            payload = {
                "chart": {
                    "result": [
                        {
                            "timestamp": [ts1, ts2],
                            "indicators": {
                                "quote": [
                                    {
                                        "open": [1325.0, 1330.0],
                                        "high": [1335.0, 1345.0],
                                        "low": [1320.0, 1325.0],
                                        "close": [1328.0, 1340.0],
                                        "volume": [5000000, 6000000],
                                    }
                                ],
                                "adjclose": [{"adjclose": [1310.0, 1340.0]}],
                            },
                            "events": {
                                "splits": {"1730000000": {"date": ev_ts, "numerator": 2, "denominator": 1}}
                            },
                        }
                    ]
                }
            }
            with patch("urllib.request.urlopen", return_value=_FakeHTTPResp(json.dumps(payload).encode("utf-8"))):
                res = hist.download(
                    symbol="RELIANCE",
                    exchange="NSE",
                    timeframe="1day",
                    from_date="2024-10-25",
                    to_date="2024-10-28",
                    provider="yfinance",
                    adjustment_mode="split_adjusted",
                )
            by_d = {r["trade_date"]: r for r in res["snapshot"]["rows"]}
            self.assertAlmostEqual(by_d["2024-10-25"]["close"], 1328.0)

    def test_sync_log_short_window_does_not_skip_long_lookback_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hist = HistoricalDataManager(db_path=Path(tmp) / "ohlcv.db")
            today = date(2026, 12, 17)
            # Shallow 1-month sync must NOT satisfy a 2020 backtest lookback on the same day
            hist._record_corporate_action_sync(
                symbol="HDFCBANK",
                exchange="NSE",
                as_of_date=today.isoformat(),
                synced_from_date="2026-11-01",
                source="nse_mcp",
                actions_count=0,
                status="ok",
            )
            calls = []

            def _fake_sync(*args, **kwargs):
                calls.append((kwargs.get("from_date"), kwargs.get("to_date")))
                return {"ok": True, "source": "nse_mcp", "actions_count": 1, "error": ""}

            with patch.object(hist, "sync_corporate_actions_detailed", side_effect=_fake_sync), patch(
                "core.historical.adjustments.corporate_actions.datetime"
            ) as mock_dt:
                mock_dt.now.return_value = datetime(2026, 12, 17, 16, 0, tzinfo=IST_TZ)
                # Triggers full 10y sync instead of trusting shallow Nov 2026 sync
                hist._ensure_corporate_actions_synced(
                    "HDFCBANK", "NSE", from_date=date(2020, 4, 1), to_date=date(2026, 12, 17),
                )
                self.assertEqual(len(calls), 1)
                self.assertLessEqual(calls[0][0], date(2016, 12, 20))

                # Once synced back to 2016-12-19, subsequent 2020-2026 calls hit cache (0 extra syncs)
                hist._ensure_corporate_actions_synced(
                    "HDFCBANK", "NSE", from_date=date(2020, 4, 1), to_date=date(2026, 12, 17),
                )
                self.assertEqual(len(calls), 1)

                # Even older request (2014) beyond synced_from_date triggers a deeper sync
                hist._ensure_corporate_actions_synced(
                    "HDFCBANK", "NSE", from_date=date(2014, 1, 1), to_date=date(2026, 12, 17),
                )
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[1][0], date(2014, 1, 1))


class TestIntradayPartialDailyBarsAndPortfolioErrors(unittest.TestCase):
    def test_partial_daily_bar_refreshed_after_settlement_and_migrated_on_startup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ohlcv.db"
            # 1) Create DB with legacy mid-day 'data' coverage on 2026-12-16
            h_init = HistoricalDataManager(db_path=db_path)
            with h_init._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO download_coverage
                    (instrument_id, symbol, exchange, provider, timeframe, covered_date, status, updated_at)
                    VALUES ('NSE:INFY', 'INFY', 'NSE', 'upstox', '1day', '2026-12-16', 'data', '2026-12-16T11:30:00+05:30')
                    """
                )
                conn.commit()
            # Fresh instance runs startup SQLite migration -> reclassifies to 'intraday_partial'
            h2 = HistoricalDataManager(db_path=db_path)
            with h2._connect() as conn:
                row = conn.execute(
                    "SELECT status FROM download_coverage WHERE symbol='INFY' AND covered_date='2026-12-16'"
                ).fetchone()
                self.assertEqual(row["status"], "intraday_partial")

            # 2) Intraday vs post-settlement download behavior on 2026-12-17 (Thursday)
            hist = HistoricalDataManager(db_path=Path(tmp) / "ohlcv2.db")
            midday_dt = datetime(2026, 12, 17, 11, 0, tzinfo=IST_TZ)
            eod_dt = datetime(2026, 12, 17, 16, 0, tzinfo=IST_TZ)
            fetch_calls = []

            def _fake_upstox(symbol, exchange, timeframe, c_start, c_end, **_kw):
                fetch_calls.append(c_end.isoformat())
                if len(fetch_calls) == 1:
                    return [{
                        "ts_ist": "2026-12-17T00:00:00+05:30",
                        "trade_date": "2026-12-17",
                        "open": 1500.0, "high": 1510.0, "low": 1495.0, "close": 1502.0, "volume": 100000, "oi": 0,
                    }]
                return [{
                    "ts_ist": "2026-12-17T00:00:00+05:30",
                    "trade_date": "2026-12-17",
                    "open": 1500.0, "high": 1530.0, "low": 1495.0, "close": 1525.0, "volume": 5000000, "oi": 0,
                }]

            with patch("core.historical.datetime") as mock_hist_dt, patch.object(
                hist, "_fetch_upstox_chunk", side_effect=_fake_upstox
            ):
                mock_hist_dt.now.return_value = midday_dt
                r1 = hist.download(
                    symbol="TCS", exchange="NSE", timeframe="1day",
                    from_date="2026-12-17", to_date="2026-12-17",
                    provider="upstox", adjustment_mode="raw", refresh_today_intraday=False,
                )
                self.assertEqual(len(fetch_calls), 1)
                self.assertAlmostEqual(r1["snapshot"]["rows"][0]["close"], 1502.0)

                # While market still open and refresh_today_intraday=False -> cache hit (0 calls)
                mock_hist_dt.now.return_value = datetime(2026, 12, 17, 11, 5, tzinfo=IST_TZ)
                r2 = hist.download(
                    symbol="TCS", exchange="NSE", timeframe="1day",
                    from_date="2026-12-17", to_date="2026-12-17",
                    provider="upstox", adjustment_mode="raw", refresh_today_intraday=False,
                )
                self.assertEqual(len(fetch_calls), 1)
                self.assertTrue(r2["catalog_hit"])

                # Past 15:45 settlement -> MUST automatically re-fetch even when refresh_today_intraday=False
                mock_hist_dt.now.return_value = eod_dt
                r3 = hist.download(
                    symbol="TCS", exchange="NSE", timeframe="1day",
                    from_date="2026-12-17", to_date="2026-12-17",
                    provider="upstox", adjustment_mode="raw", refresh_today_intraday=False,
                )
                self.assertEqual(len(fetch_calls), 2)
                self.assertEqual(len(r3["snapshot"]["rows"]), 1)
                self.assertAlmostEqual(r3["snapshot"]["rows"][0]["close"], 1525.0)
                self.assertEqual(r3["snapshot"]["rows"][0]["volume"], 5000000)

    def test_portfolio_individual_mode_surfaces_symbol_errors_in_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hist = HistoricalDataManager(db_path=Path(tmp) / "ohlcv.db")
            bars = [
                {
                    "trade_date": f"2026-01-{i+1:02d}",
                    "ts_ist": f"2026-01-{i+1:02d}T09:15:00+05:30",
                    "open": 100.0 + i, "high": 102.0 + i, "low": 99.0 + i, "close": 101.0 + i, "volume": 10000,
                }
                for i in range(25)
            ]

            def _fetcher(sym, exch, tf, s_d, e_d):
                if sym == "BROKEN":
                    raise ValueError("Synthetic data error for BROKEN")
                return bars

            single = BacktestEngine(hist_manager=hist)
            port = PortfolioBacktestEngine(single_engine=single, hist_manager=hist)
            with patch("backtest.engine.historical_data_manager", hist), patch(
                "backtest.portfolio.historical_data_manager", hist
            ):
                res = port.run(
                    mode="individual",
                    symbols=["INFY", "BROKEN"],
                    exchange="NSE",
                    strategy="ema_crossover",
                    params={"fast_period": 5, "slow_period": 12},
                    timeframe="1day",
                    from_date="2026-01-01",
                    to_date="2026-01-25",
                    initial_capital=100000.0,
                    enforce_min_warmup=False,
                    fetcher=_fetcher,
                    persist_run=False,
                )
            self.assertEqual(len(res["errors"]), 1)
            self.assertEqual(res["errors"][0]["symbol"], "BROKEN")
            self.assertTrue(any("BROKEN" in w for w in (res.get("warnings") or [])))

    def test_double_adjusted_hdfcbank_detected_and_auto_healed_on_startup(self) -> None:
        from core.historical.adjustments.corporate_actions import (
            UnadjustedCorporateActionError,
            enforce_corporate_action_guard,
        )

        # 1) Guard catches double-adjusted 491 -> 973.4 jump even when 2025-08-26 Bonus 1:1 is recorded
        corrupted_rows = [
            {"trade_date": "2025-08-25", "ts_ist": "2025-08-25T00:00:00+05:30", "open": 490.05, "high": 494.35, "low": 489.25, "close": 491.0, "volume": 35_036_088},
            {"trade_date": "2025-08-26", "ts_ist": "2025-08-26T00:00:00+05:30", "open": 979.5, "high": 985.7, "low": 968.0, "close": 973.4, "volume": 16_917_731},
        ]
        actions = [{"ex_date": "2025-08-26", "action_type": "bonus", "ratio": 2.0, "adjustment_factor": 0.5}]
        with self.assertRaises(UnadjustedCorporateActionError) as ctx:
            enforce_corporate_action_guard(
                corrupted_rows,
                actions,
                adjustment_mode="split_adjusted",
                symbol="HDFCBANK",
                exchange="NSE",
            )
        self.assertIn("double-adjustment", str(ctx.exception).lower())

        # Clean smooth 982 -> 973.4 series passes with no error
        clean_rows = [
            {"trade_date": "2025-08-25", "ts_ist": "2025-08-25T00:00:00+05:30", "open": 980.1, "high": 988.7, "low": 978.5, "close": 982.0, "volume": 17_518_044},
            {"trade_date": "2025-08-26", "ts_ist": "2025-08-26T00:00:00+05:30", "open": 979.5, "high": 985.7, "low": 968.0, "close": 973.4, "volume": 16_917_731},
        ]
        report_clean = enforce_corporate_action_guard(
            clean_rows,
            actions,
            adjustment_mode="split_adjusted",
            symbol="HDFCBANK",
            exchange="NSE",
        )
        self.assertFalse(report_clean["has_unadjusted_discontinuity"])

        # 2) Simulate legacy pre-migration DB having corrupted HDFCBANK & clean TCS caches
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ohlcv.db"
            h_seed = HistoricalDataManager(db_path=db_path)
            with h_seed._connect() as conn:
                # Reset migration marker to simulate upgrading an existing local DB
                conn.execute("DELETE FROM schema_migrations WHERE migration_id = 'heal_double_adjusted_provider_cache_v1'")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO corporate_actions
                    (symbol, exchange, ex_date, action_type, ratio, adjustment_factor, dividend_amount, purpose, source, metadata_json, updated_at)
                    VALUES ('HDFCBANK', 'NSE', '2025-08-26', 'bonus', 2.0, 0.5, 0.0, 'Bonus 1:1', 'nse_mcp', '{}', '2026-12-10T00:00:00+05:30')
                    """
                )
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO candles_adjusted
                    (instrument_id, symbol, exchange, timeframe, provider, adjustment_mode, ts_ist, trade_date, open, high, low, close, volume, oi, source)
                    VALUES (?, ?, 'NSE', '1day', 'upstox', 'split_adjusted', ?, ?, ?, ?, ?, ?, ?, 0, 'upstox')
                    """,
                    [
                        ("NSE:HDFCBANK", "HDFCBANK", "2025-08-25T00:00:00+05:30", "2025-08-25", 490.05, 494.35, 489.25, 491.0, 35_036_088),
                        ("NSE:HDFCBANK", "HDFCBANK", "2025-08-26T00:00:00+05:30", "2025-08-26", 979.5, 985.7, 968.0, 973.4, 16_917_731),
                        ("NSE:TCS", "TCS", "2025-08-25T00:00:00+05:30", "2025-08-25", 3400.0, 3420.0, 3380.0, 3410.0, 2_000_000),
                        ("NSE:TCS", "TCS", "2025-08-26T00:00:00+05:30", "2025-08-26", 3415.0, 3435.0, 3400.0, 3425.0, 2_100_000),
                    ],
                )
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO asset_data_history
                    (instrument_id, symbol, exchange, timeframe, provider, adjustment_mode, provider_adjusted,
                     start_date, end_date, missing_dates_json, verified_holidays_json, parquet_months_json, row_count, storage_backend, last_synced_at)
                    VALUES (?, ?, 'NSE', '1day', 'upstox', 'split_adjusted', 1, '2025-08-25', '2025-08-26', '[]', '[]', '[]', 2, 'sqlite', '2026-12-10T00:00:00+05:30')
                    """,
                    [
                        ("NSE:HDFCBANK", "HDFCBANK"),
                        ("NSE:TCS", "TCS"),
                    ],
                )
                conn.commit()

            # Opening a fresh HistoricalDataManager runs migration & heals HDFCBANK without touching TCS
            h_healed = HistoricalDataManager(db_path=db_path)
            self.assertIsNone(
                h_healed.get_asset_history("HDFCBANK", "NSE", "1day", provider="upstox", adjustment_mode="split_adjusted")
            )
            self.assertIsNotNone(
                h_healed.get_asset_history("TCS", "NSE", "1day", provider="upstox", adjustment_mode="split_adjusted")
            )
            hdfc_after = h_healed.get_records(
                symbol="HDFCBANK", exchange="NSE", timeframe="1day",
                provider="upstox", adjustment_mode="split_adjusted", view="full",
            )
            self.assertEqual(hdfc_after["total_rows"], 0)


if __name__ == "__main__":
    unittest.main()
