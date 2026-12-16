"""
tests/test_corporate_actions_n03.py
===================================
End-to-end verification tests for N-03 / C-04 Corporate Actions:
1. Exact RELIANCE 1:1 bonus simulation (ex-date 2026-10-27):
   - raw mode reproduces the fake -49.6% stop-loss and flags RAW_DISCONTINUITY_DETECTED.
   - split_adjusted (and default None) without recorded CA FAILS loudly with
     UnadjustedCorporateActionError across BacktestEngine, PortfolioBacktestEngine
     (individual & portfolio), and ScreenerEngine.
   - Recording the 1:1 bonus (ratio=2.0) invalidates stale adjusted cache and makes
     split_adjusted succeed with entry ~1186.10, TAKE_PROFIT exit ~1328.43, positive P&L,
     ADJUSTED_VERIFIED status, and deterministic dataset_hash in reproducibility_manifest.
2. NSE MCP & web normalization (ratio = 1 / adjustmentFactor, dividend parser,
   OTHER disambiguation for demerger/rights, total_return adjustment).
3. Volume x Price discontinuity detection below the 20% price threshold.
4. Scheduled ingestion (CorporateActionScheduler) and HTTP API contract tests
   (/api/data/corporate-actions, /api/data/corporate-actions/sync, and 422 guard).
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

from backtest.engine import BacktestEngine
from backtest.portfolio import PortfolioBacktestEngine
from core.corporate_actions import (
    CorporateActionScheduler,
    normalize_nse_action_record,
    parse_dividend_amount_from_purpose,
)
from core.historical import (
    HistoricalDataManager,
    UnadjustedCorporateActionError,
    apply_corporate_actions,
    compute_dataset_adjustment_hash,
    default_adjustment_mode,
    detect_unadjusted_corporate_actions,
)
from screener.engine import ScreenerEngine
from web.local_server import _StdlibBrokerHandler
from web.security import security_manager


def _build_reliance_n03_bars() -> List[Dict[str, Any]]:
    """
    Build a realistic RELIANCE daily series with a synthetic 1:1 bonus on ex-date
    2026-10-27, where pre-ex prices are doubled (raw bhavcopy) and post-ex prices
    rally +12.8% after the bonus so a trend strategy enters on 2026-10-26 at ~2372.20
    (unadjusted) / ~1186.10 (adjusted) and hits +12% TAKE_PROFIT post-ex.
    """
    # Generate 81 trading days ending on 2026-11-18, including 2026-10-26 & 2026-10-27
    # (65 pre-ex bars satisfy the canonical 5x EMA(12)=60 bar recursive warm-up before entry)
    # Build business days backward from 2026-10-26 (Monday) and forward from 2026-10-27 (Tuesday)
    pre_dates: List[date] = []
    cur = date(2026, 10, 26)
    while len(pre_dates) < 65:
        if cur.weekday() < 5:
            pre_dates.append(cur)
        cur -= timedelta(days=1)
    pre_dates.reverse()

    post_dates: List[date] = []
    cur = date(2026, 10, 27)
    while len(post_dates) < 16:
        if cur.weekday() < 5:
            post_dates.append(cur)
        cur += timedelta(days=1)

    rows: List[Dict[str, Any]] = []
    # Pre-ex: 35 warm-up bars + 25 mild downtrend bars then clean golden EMA(5)/EMA(12) crossover right before 2026-10-26
    # Unadjusted pre-ex prices are 2x adjusted (~2240..2372.20)
    pre_closes: List[float] = [2360.0] * 35
    for i in range(25):
        # Mild dip from 2360 down to 2240 so fast EMA < slow EMA
        pre_closes.append(round(2360.0 - i * 4.8, 2))
    # Last 5 pre-ex days rally cleanly so EMA(5) crosses above EMA(12) on 2026-10-23 -> next-bar entry 2026-10-26!
    pre_closes.extend([2265.0, 2295.0, 2330.0, 2370.0, 2372.20])
    assert len(pre_closes) == len(pre_dates)

    for idx, (d, c) in enumerate(zip(pre_dates, pre_closes)):
        # Make 2026-10-26 open exactly at 2372.20 so next-bar open fill is 2372.20 raw / 1186.10 adjusted
        o = 2372.20 if d == date(2026, 10, 26) else round(c * 0.998, 2)
        h = round(max(o, c) * 1.005, 2)
        l = round(min(o, c) * 0.995, 2)
        rows.append(
            {
                "trade_date": d.isoformat(),
                "ts_ist": f"{d.isoformat()}T09:15:00+05:30",
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": 5_000_000,
            }
        )

    # Post-ex (starting 2026-10-27): raw prices halved (~1195) and volume doubled (10_000_000)
    # Then steady climb past 1328.43 (+12% above adjusted entry 1186.10)
    post_closes = [
        1195.00,  # 2026-10-27 ex-date
        1208.00,
        1222.00,
        1236.00,
        1252.00,
        1268.00,
        1285.00,
        1302.00,
        1320.00,
        1342.00,  # crosses +12% take profit (1328.43)
        1348.00,
        1355.00,
        1360.00,
        1365.00,
        1370.00,
        1375.00,
    ]
    for d, c in zip(post_dates, post_closes):
        o = 1195.00 if d == date(2026, 10, 27) else round(c * 0.997, 2)
        h = round(max(o, c) * 1.006, 2)
        l = round(min(o, c) * 0.996, 2)
        rows.append(
            {
                "trade_date": d.isoformat(),
                "ts_ist": f"{d.isoformat()}T09:15:00+05:30",
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": 10_000_000,
            }
        )
    return rows


class TestN03CorporateActions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "ohlcv_test.db"
        self.hist = HistoricalDataManager(db_path=self.db_path)
        self.bars = _build_reliance_n03_bars()
        self.from_date = self.bars[0]["trade_date"]
        self.to_date = self.bars[-1]["trade_date"]
        # Seed raw bars directly via download() (mimicking raw unadjusted bhavcopy/broker download)
        self.hist.download(
            symbol="RELIANCE",
            exchange="NSE",
            timeframe="1day",
            from_date=self.from_date,
            to_date=self.to_date,
            provider="upstox",
            adjustment_mode="raw",
            fetcher=lambda *a, **k: self.bars,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_default_adjustment_mode_is_split_adjusted_for_equities(self) -> None:
        self.assertEqual(default_adjustment_mode("RELIANCE", "NSE", timeframe="1day"), "split_adjusted")
        self.assertEqual(default_adjustment_mode("RELIANCE", "NSE", timeframe="5minute"), "split_adjusted")
        self.assertEqual(default_adjustment_mode("SBIN", "BSE", timeframe="1day"), "split_adjusted")
        self.assertEqual(default_adjustment_mode("NIFTY50", "NSE", timeframe="1day"), "raw")
        self.assertEqual(default_adjustment_mode("RELIANCE26NOVFUT", "NFO", timeframe="1day"), "raw")

    def test_n03_reliance_bonus_simulation_end_to_end(self) -> None:
        """Exact N-03 verification: raw -> fake -50% SL; split_adjusted w/o CA -> FAILS; after CA -> TP profit."""
        single_engine = BacktestEngine(hist_manager=self.hist)
        portfolio_engine = PortfolioBacktestEngine(single_engine=single_engine, hist_manager=self.hist)
        screener = ScreenerEngine(hist_manager=self.hist)

        # Prevent live network calls during unit test by patching sync_corporate_actions_detailed and Upstox fetcher
        with patch.object(
            self.hist,
            "sync_corporate_actions_detailed",
            return_value={"ok": False, "source": "none", "actions_count": 0, "error": "offline_test"},
        ), patch.object(
            self.hist,
            "_fetch_chunk_from_provider",
            return_value=[],
        ), patch("backtest.engine.historical_data_manager", self.hist), patch(
            "backtest.portfolio.historical_data_manager", self.hist
        ), patch("screener.engine.historical_data_manager", self.hist):
            # 1) adjustment_mode="raw": reproduces fake ~-50% STOP_LOSS exit at 1195.00
            raw_res = single_engine.run(
                symbol="RELIANCE",
                exchange="NSE",
                strategy="ema_crossover",
                params={"fast_period": 5, "slow_period": 12},
                timeframe="1day",
                from_date=self.from_date,
                to_date=self.to_date,
                initial_capital=500000.0,
                stop_loss_pct=5.0,
                take_profit_pct=12.0,
                provider="upstox",
                adjustment_mode="raw",
            )
            self.assertEqual(raw_res["adjustment_mode"], "raw")
            self.assertEqual(raw_res["data_adjustment"]["status"], "RAW_DISCONTINUITY_DETECTED")
            self.assertGreaterEqual(raw_res["data_adjustment"]["unadjusted_discontinuities_count"], 1)
            self.assertTrue(any("2026-10-27" in w for w in raw_res.get("warnings") or []))
            # Verify the phantom ~-50% crash trade actually occurred in raw mode
            self.assertGreaterEqual(len(raw_res["trades"]), 1)
            first_raw_trade = raw_res["trades"][0]
            self.assertLess(first_raw_trade["return_pct"], -40.0)
            self.assertIn("STOP_LOSS", first_raw_trade["exit_reason"])

            # 2) adjustment_mode="split_adjusted" (and default None) with NO corporate action recorded -> MUST FAIL!
            with self.assertRaises(UnadjustedCorporateActionError) as ctx_adj:
                single_engine.run(
                    symbol="RELIANCE",
                    exchange="NSE",
                    strategy="ema_crossover",
                    params={"fast_period": 5, "slow_period": 12},
                    timeframe="1day",
                    from_date=self.from_date,
                    to_date=self.to_date,
                    initial_capital=500000.0,
                    stop_loss_pct=5.0,
                    take_profit_pct=12.0,
                    provider="upstox",
                    adjustment_mode="split_adjusted",
                )
            self.assertEqual(ctx_adj.exception.symbol, "RELIANCE")
            self.assertTrue(any(d["date"] == "2026-10-27" for d in ctx_adj.exception.discontinuities))

            # Default adjustment_mode=None for NSE equity also enforces split_adjusted and fails!
            with self.assertRaises(UnadjustedCorporateActionError):
                single_engine.run(
                    symbol="RELIANCE",
                    exchange="NSE",
                    strategy="ema_crossover",
                    params={"fast_period": 5, "slow_period": 12},
                    timeframe="1day",
                    from_date=self.from_date,
                    to_date=self.to_date,
                    initial_capital=500000.0,
                    stop_loss_pct=5.0,
                    take_profit_pct=12.0,
                    provider="upstox",
                )

            # PortfolioBacktestEngine (both portfolio and individual) must ALSO fail loudly (not swallow!)
            for pmode in ("portfolio", "individual"):
                with self.assertRaises(UnadjustedCorporateActionError):
                    portfolio_engine.run(
                        mode=pmode,
                        symbols=["RELIANCE"],
                        exchange="NSE",
                        strategy="ema_crossover",
                        params={"fast_period": 5, "slow_period": 12},
                        timeframe="1day",
                        from_date=self.from_date,
                        to_date=self.to_date,
                        initial_capital=500000.0,
                        stop_loss_pct=5.0,
                        take_profit_pct=12.0,
                        provider="upstox",
                        persist_run=False,
                    )

            # ScreenerEngine single-symbol scan must ALSO fail loudly
            with self.assertRaises(UnadjustedCorporateActionError):
                screener.scan(
                    symbols=["RELIANCE"],
                    exchange="NSE",
                    timeframe="1day",
                    as_of_date=self.to_date,
                    screen_id="all_metrics",
                    provider="upstox",
                )

            # 3) Record the 1:1 bonus (ratio=2.0, NSE adjustmentFactor=0.5) on the SAME HistoricalDataManager!
            rec_info = self.hist.record_corporate_action(
                symbol="RELIANCE",
                exchange="NSE",
                ex_date="2026-10-27",
                action_type="bonus",
                ratio=2.0,
                adjustment_factor=0.5,
                purpose="Bonus 1:1",
                source="nse_mcp",
            )
            self.assertTrue(rec_info["ok"])
            self.assertEqual(rec_info["ratio"], 2.0)

            # 4) Re-run single backtest in default (split_adjusted) mode -> MUST SUCCEED with TP profit!
            adj_res = single_engine.run(
                symbol="RELIANCE",
                exchange="NSE",
                strategy="ema_crossover",
                params={"fast_period": 5, "slow_period": 12},
                timeframe="1day",
                from_date=self.from_date,
                to_date=self.to_date,
                initial_capital=500000.0,
                stop_loss_pct=5.0,
                take_profit_pct=12.0,
                provider="upstox",
            )
            self.assertEqual(adj_res["adjustment_mode"], "split_adjusted")
            self.assertEqual(adj_res["data_adjustment"]["status"], "ADJUSTED_VERIFIED")
            self.assertEqual(adj_res["data_adjustment"]["actions_applied_count"], 1)
            self.assertEqual(adj_res["as_of_date"], self.to_date)
            self.assertTrue(adj_res["dataset_hash"])
            self.assertEqual(
                adj_res["reproducibility_manifest"]["dataset_hash"],
                adj_res["dataset_hash"],
            )
            self.assertEqual(len(adj_res["reproducibility_manifest"]["adjustment_factors"]), 1)
            self.assertGreaterEqual(len(adj_res["trades"]), 1)
            adj_trade = adj_res["trades"][0]
            self.assertAlmostEqual(adj_trade["entry_price"], 1186.10, delta=15.0)
            self.assertIn("TAKE_PROFIT", adj_trade["exit_reason"])
            self.assertGreater(adj_trade["pnl"], 40000.0)
            self.assertGreater(adj_res["total_return_pct"], 8.0)

            # 5) Re-run PortfolioBacktestEngine -> succeeds & exposes data_adjustment + dataset_hash
            port_res = portfolio_engine.run(
                mode="portfolio",
                symbols=["RELIANCE"],
                exchange="NSE",
                strategy="ema_crossover",
                params={"fast_period": 5, "slow_period": 12},
                timeframe="1day",
                from_date=self.from_date,
                to_date=self.to_date,
                initial_capital=500000.0,
                stop_loss_pct=5.0,
                take_profit_pct=12.0,
                provider="upstox",
                persist_run=False,
            )
            self.assertEqual(port_res["adjustment_mode"], "split_adjusted")
            self.assertEqual(port_res["data_adjustment"]["status"], "ADJUSTED_VERIFIED")
            self.assertEqual(port_res["data_adjustment"]["actions_applied_count"], 1)
            self.assertTrue(port_res["dataset_hash"])
            self.assertEqual(port_res["reproducibility_manifest"]["dataset_hash"], port_res["dataset_hash"])
            self.assertGreater(port_res["net_pnl"], 0.0)

            # 6) Re-run ScreenerEngine -> succeeds & attaches data_adjustment + dataset_hash
            scan_res = screener.scan(
                symbols=["RELIANCE"],
                exchange="NSE",
                timeframe="1day",
                as_of_date=self.to_date,
                screen_id="all_metrics",
                provider="upstox",
            )
            self.assertEqual(scan_res["adjustment_mode"], "split_adjusted")
            self.assertEqual(scan_res["data_adjustment"]["status"], "ADJUSTED_VERIFIED")
            self.assertEqual(scan_res["data_adjustment"]["actions_applied_count"], 1)
            self.assertTrue(scan_res["dataset_hash"])
            self.assertEqual(scan_res["evaluated_count"], 1)

            # 7) Determinism check: changing adjustment ratio changes dataset_hash
            hash_ratio_2 = adj_res["dataset_hash"]
            self.hist.record_corporate_action(
                symbol="RELIANCE",
                exchange="NSE",
                ex_date="2026-10-27",
                action_type="bonus",
                ratio=1.5,
                purpose="Changed test ratio",
                source="manual",
            )
            rows_after = self.hist.get_records(
                symbol="RELIANCE",
                exchange="NSE",
                timeframe="1day",
                from_date=self.from_date,
                to_date=self.to_date,
                view="full",
                provider="upstox",
                adjustment_mode="split_adjusted",
            )["rows"]
            actions_after = self.hist.list_corporate_actions("RELIANCE", "NSE")
            hash_ratio_15 = compute_dataset_adjustment_hash(
                rows_after,
                actions_after,
                symbol="RELIANCE",
                exchange="NSE",
                adjustment_mode="split_adjusted",
            )
            self.assertNotEqual(hash_ratio_2, hash_ratio_15)

    def test_nse_mcp_normalization_and_dividend_parser(self) -> None:
        # Bonus 1:1 with adjustmentFactor=0.5 -> ratio = 2.0
        bonus = normalize_nse_action_record(
            {
                "exDate": "2024-10-28",
                "actionType": "BONUS",
                "purpose": "Bonus 1:1",
                "adjustmentFactor": 0.5,
            },
            symbol="RELIANCE",
            exchange="NSE",
            source="nse_mcp",
        )
        self.assertIsNotNone(bonus)
        assert bonus is not None
        self.assertEqual(bonus["action_type"], "bonus")
        self.assertEqual(bonus["ex_date"], "2024-10-28")
        self.assertAlmostEqual(bonus["ratio"], 2.0, places=6)
        self.assertAlmostEqual(bonus["adjustment_factor"], 0.5, places=6)
        self.assertEqual(bonus["dividend_amount"], 0.0)

        # Split 10->1 with adjustmentFactor=0.1 -> ratio = 10.0 (and ignores Rs 10/Rs 1 face value!)
        split = normalize_nse_action_record(
            {
                "exDate": "2022-07-28",
                "actionType": "SPLIT",
                "purpose": "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Re 1/- Per Share",
                "adjustmentFactor": 0.1,
            },
            symbol="TATASTEEL",
            exchange="NSE",
            source="nse_mcp",
        )
        assert split is not None
        self.assertEqual(split["action_type"], "split")
        self.assertAlmostEqual(split["ratio"], 10.0, places=6)
        self.assertEqual(split["dividend_amount"], 0.0)

        # Dividend with double spaces and AGM prefix
        div = normalize_nse_action_record(
            {
                "exDate": "2022-06-15",
                "actionType": "DIVIDEND",
                "purpose": "Annual General Meeting/Dividend - Rs  51 Per Share",
                "adjustmentFactor": 1.0,
            },
            symbol="TATASTEEL",
            exchange="NSE",
            source="nse_mcp",
        )
        assert div is not None
        self.assertEqual(div["action_type"], "dividend")
        self.assertAlmostEqual(div["ratio"], 1.0, places=6)
        self.assertAlmostEqual(div["dividend_amount"], 51.0, places=4)

        # Dividend parser edge cases
        self.assertAlmostEqual(parse_dividend_amount_from_purpose("Dividend - Rs 8 Per Share"), 8.0)
        self.assertAlmostEqual(parse_dividend_amount_from_purpose("Interim Dividend - Rs 10.50/- Per Share"), 10.5)
        self.assertAlmostEqual(
            parse_dividend_amount_from_purpose("Final Dividend - Rs 12 Per Share / Special Dividend - Rs 5.5 Per Share"),
            17.5,
        )
        self.assertEqual(parse_dividend_amount_from_purpose("Rights 1:15 @ Premium Rs 1247"), 0.0)

        # OTHER disambiguation
        demerger = normalize_nse_action_record(
            {"exDate": "2023-07-20", "actionType": "OTHER", "purpose": "Demerger", "adjustmentFactor": 1.0},
            symbol="RELIANCE",
        )
        rights = normalize_nse_action_record(
            {
                "exDate": "2020-05-13",
                "actionType": "OTHER",
                "purpose": "Rights 1:15 @ Premium Rs 1247",
                "adjustmentFactor": 1.0,
            },
            symbol="RELIANCE",
        )
        assert demerger is not None and rights is not None
        self.assertEqual(demerger["action_type"], "demerger")
        self.assertEqual(rights["action_type"], "rights")

        # total_return mode adjusts pre-ex dividend prices by (1 - div / prev_close)
        div_rows = [
            {"trade_date": "2024-08-16", "open": 100.0, "high": 102.0, "low": 99.0, "close": 100.0, "volume": 1000},
            {"trade_date": "2024-08-19", "open": 95.0, "high": 97.0, "low": 94.0, "close": 95.0, "volume": 1000},
        ]
        tr_rows = apply_corporate_actions(
            div_rows,
            [{"ex_date": "2024-08-19", "action_type": "dividend", "ratio": 1.0, "dividend_amount": 5.0}],
            adjustment_mode="total_return",
        )
        self.assertAlmostEqual(tr_rows[0]["close"], 95.0, places=4)
        self.assertAlmostEqual(tr_rows[1]["close"], 95.0, places=4)

    def test_volume_price_discontinuity_detected_below_20pct(self) -> None:
        """A 1:5 bonus (~-16.7% price drop + ~+20% volume jump -> 1.2x inverse scaling) is caught."""
        rows = [
            {"trade_date": "2026-08-10", "open": 600.0, "high": 605.0, "low": 595.0, "close": 600.0, "volume": 1_000_000},
            {"trade_date": "2026-08-11", "open": 500.0, "high": 505.0, "low": 495.0, "close": 500.0, "volume": 1_200_000},
        ]
        report = detect_unadjusted_corporate_actions(rows, [], adjustment_mode="split_adjusted", symbol="TEST")
        self.assertTrue(report["has_unadjusted_discontinuity"])
        self.assertEqual(len(report["discontinuities"]), 1)
        self.assertEqual(report["discontinuities"][0]["date"], "2026-08-11")
        self.assertTrue(report["discontinuities"][0]["volume_price_discontinuity"])

        # Once recorded as 1:5 bonus (ratio = 1.2), no discontinuity remains
        recorded = [{"ex_date": "2026-08-11", "action_type": "bonus", "ratio": 1.2}]
        adj_rows = apply_corporate_actions(rows, recorded, adjustment_mode="split_adjusted")
        report_after = detect_unadjusted_corporate_actions(
            adj_rows, recorded, adjustment_mode="split_adjusted", symbol="TEST"
        )
        self.assertFalse(report_after["has_unadjusted_discontinuity"])
        self.assertEqual(report_after["discontinuities"], [])

    def test_scheduler_sync_ingests_mocked_nse_actions(self) -> None:
        mock_actions = [
            {
                "symbol": "RELIANCE",
                "exchange": "NSE",
                "ex_date": "2026-10-27",
                "action_type": "bonus",
                "ratio": 2.0,
                "adjustment_factor": 0.5,
                "dividend_amount": 0.0,
                "purpose": "Bonus 1:1",
                "source": "nse_mcp",
            }
        ]
        sched = CorporateActionScheduler(per_symbol_delay_sec=0.0)
        with patch(
            "core.corporate_actions.fetch_corporate_actions_with_fallback",
            return_value={
                "ok": True,
                "source": "nse_mcp",
                "actions": mock_actions,
                "as_of_date": "2026-12-12",
                "error": None,
            },
        ):
            summary = sched.sync_now(hist_manager=self.hist, symbols=["RELIANCE"], exchange="NSE", force=True)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["synced"], 1)
        self.assertEqual(summary["total_actions"], 1)
        stored = self.hist.list_corporate_actions("RELIANCE", "NSE")
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["ex_date"], "2026-10-27")
        self.assertAlmostEqual(stored[0]["ratio"], 2.0)
        sync_meta = self.hist.get_corporate_action_sync_status("RELIANCE", "NSE")
        self.assertIsNotNone(sync_meta)
        assert sync_meta is not None
        self.assertEqual(sync_meta["source"], "nse_mcp")
        self.assertEqual(sync_meta["status"], "ok")

    def test_http_api_corporate_actions_and_422_guard(self) -> None:
        """Verify HTTP endpoints /api/data/corporate-actions* and HTTP 422 on unadjusted backtest."""
        server = ThreadingHTTPServer(("127.0.0.1", 0), _StdlibBrokerHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"

        def _req(method: str, path: str, body: Dict[str, Any] | None = None):
            data = json.dumps(body).encode("utf-8") if body is not None else None
            req = urllib.request.Request(
                f"{base}{path}",
                data=data,
                method=method,
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        try:
            test_bt_engine = BacktestEngine(hist_manager=self.hist)
            with patch.object(security_manager, "is_protected_request", return_value=False), patch(
                "web.service.historical_data_manager", self.hist
            ), patch("web.service.backtest_engine", test_bt_engine), patch.object(
                self.hist,
                "sync_corporate_actions_detailed",
                return_value={"ok": False, "source": "none", "actions_count": 0, "error": "offline_test"},
            ):
                # 1) Backtest without CA -> HTTP 422 UNADJUSTED_CORPORATE_ACTION
                st_fail, body_fail = _req(
                    "POST",
                    "/api/analytics/backtest",
                    {
                        "symbol": "RELIANCE",
                        "exchange": "NSE",
                        "strategy": "ema_crossover",
                        "params": {"fast_period": 5, "slow_period": 12},
                        "timeframe": "1day",
                        "from_date": self.from_date,
                        "to_date": self.to_date,
                        "provider": "upstox",
                        "adjustment_mode": "split_adjusted",
                    },
                )
                self.assertEqual(st_fail, 422)
                self.assertEqual(body_fail.get("error_code"), "UNADJUSTED_CORPORATE_ACTION")

                # 2) POST /api/data/corporate-actions with adjustment_factor=0.5 (inverts to ratio=2.0!)
                st_rec, body_rec = _req(
                    "POST",
                    "/api/data/corporate-actions",
                    {
                        "symbol": "RELIANCE",
                        "exchange": "NSE",
                        "ex_date": "2026-10-27",
                        "action_type": "bonus",
                        "adjustment_factor": 0.5,
                        "purpose": "Bonus 1:1",
                    },
                )
                self.assertEqual(st_rec, 200)
                self.assertTrue(body_rec["ok"])
                self.assertAlmostEqual(body_rec["ratio"], 2.0, places=4)

                # 3) GET /api/data/corporate-actions?symbol=RELIANCE&exchange=NSE
                st_get, body_get = _req("GET", "/api/data/corporate-actions?symbol=RELIANCE&exchange=NSE")
                self.assertEqual(st_get, 200)
                self.assertEqual(body_get["count"], 1)
                self.assertEqual(body_get["actions"][0]["ex_date"], "2026-10-27")

                # 4) Re-run backtest -> HTTP 200 with ADJUSTED_VERIFIED
                st_ok, body_ok = _req(
                    "POST",
                    "/api/analytics/backtest",
                    {
                        "symbol": "RELIANCE",
                        "exchange": "NSE",
                        "strategy": "ema_crossover",
                        "params": {"fast_period": 5, "slow_period": 12},
                        "timeframe": "1day",
                        "from_date": self.from_date,
                        "to_date": self.to_date,
                        "provider": "upstox",
                        "adjustment_mode": "split_adjusted",
                    },
                )
                self.assertEqual(st_ok, 200)
                self.assertEqual(body_ok["data_adjustment"]["status"], "ADJUSTED_VERIFIED")
                self.assertTrue(body_ok["dataset_hash"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
