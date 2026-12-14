"""
tests/test_audit_c16_to_c21.py
==============================
Regression tests verifying audit findings C-16 through C-21:
- C-16: Exchange timestamp parsing (no midnight 00:00:00 IST masking real trade times) & market-closed freshness gating.
- C-17: Scanner alerts calendar guard (including manual Check Now), exit hysteresis, per-bar dedupe, and stale-bar filtering.
- C-18: Strategy Builder preview data tail=True latest-bars slicing, 1day dedupe, and data-source provenance.
- C-19: Live Strategies true total order/trade counts + pagination & Dashboard/Deployments summary parity.
- C-20: Discover catalog curation (no dummy Test Strategy, Illustrative Template badge) & active-broker default chargesProfile.
- C-21: Removal of dead AnalyticsConsole.tsx, shared web/api_dispatch.py, and modular core/deploy splits with preserved exports.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from broker.base import OrderRequest
from config import IST_TZ
from core.broker_ws import parse_exchange_timestamp_ist, pick_best_exchange_timestamp_ist
from core.feed_manager import HotStandbyFeedManager
from core.historical import HistoricalDataManager
from deploy.manager import DeploymentManager
from discover.catalog import list_discover_catalog
from execution.oms import OrderManagementSystem, PaperExecutionAdapter
from rules.engine import VisualRuleStore
from screener.alerts import ScannerAlertsManager


class TestAuditC16LiveTimestampsAndFreshness(unittest.TestCase):
    def test_parse_exchange_timestamps_formats_and_rejects_epoch_zero(self) -> None:
        ts_sec = 1765445400  # 2025-12-11 15:00:00 IST
        iso_s, eod_s = parse_exchange_timestamp_ist(ts_sec)
        iso_ms, eod_ms = parse_exchange_timestamp_ist(ts_sec * 1000)
        iso_us, _ = parse_exchange_timestamp_ist(ts_sec * 1_000_000)
        self.assertIsNotNone(iso_s)
        self.assertEqual(iso_s, iso_ms)
        self.assertEqual(iso_s, iso_us)
        self.assertFalse(eod_s)
        self.assertFalse(eod_ms)

        # Midnight 00:00:00 IST is flagged as EOD
        iso_mid, eod_mid = parse_exchange_timestamp_ist("2025-12-11T00:00:00+05:30")
        self.assertEqual(iso_mid, "2025-12-11T00:00:00+05:30")
        self.assertTrue(eod_mid)

        # Zero / pre-2000 epoch rejected
        self.assertEqual(parse_exchange_timestamp_ist(0), (None, False))
        self.assertEqual(parse_exchange_timestamp_ist("0"), (None, False))
        self.assertEqual(parse_exchange_timestamp_ist(""), (None, False))

    def test_pick_best_exchange_timestamp_prefers_non_midnight_trade_time(self) -> None:
        best_ts, is_eod = pick_best_exchange_timestamp_ist(
            [
                "2025-12-11T00:00:00+05:30",  # Upstox daily OHLC midnight bucket
                "2025-12-11T15:29:45+05:30",  # Genuine last_trade_time
            ]
        )
        self.assertEqual(best_ts, "2025-12-11T15:29:45+05:30")
        self.assertFalse(is_eod)

        eod_only, is_eod2 = pick_best_exchange_timestamp_ist(["2025-12-11T00:00:00+05:30", None])
        self.assertEqual(eod_only, "2025-12-11T00:00:00+05:30")
        self.assertTrue(is_eod2)

    def test_feed_manager_status_reports_market_closed_on_saturday(self) -> None:
        fm = HotStandbyFeedManager()
        sat_night = datetime(2026, 12, 12, 20, 30, 0, tzinfo=IST_TZ)
        with patch("core.feed_manager.datetime") as mock_dt:
            mock_dt.now.return_value = sat_night
            mock_dt.fromisoformat.side_effect = datetime.fromisoformat
            snap = fm.status()
        self.assertFalse(snap["market_open"])
        self.assertEqual(snap["feed_freshness"], "market_closed")
        self.assertIn("Closed", snap["market_session_label"])


class TestAuditC17ScannerAlertsHardening(unittest.TestCase):
    def test_weekend_guard_on_manual_scan_now_and_force_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def fake_scan(**kwargs):
                calls.append(kwargs)
                return {
                    "ok": True,
                    "results": [
                        {
                            "symbol": "RELIANCE",
                            "matched": True,
                            "ltp": 1285.0,
                            "last_ts": "2026-12-11T15:25:00+05:30",
                            "metrics": {"rsi_14": 62.5},
                        }
                    ],
                }

            mgr = ScannerAlertsManager(store_file=Path(tmp) / "alerts.json", scan_runner=fake_scan)
            created = mgr.create_or_update(
                {
                    "name": "Weekend Test Alert",
                    "symbols": ["RELIANCE"],
                    "timeframe": "5minute",
                    "preset": "rsi_oversold",
                }
            )
            sub = created["subscription"]
            sat_dt = datetime(2026, 12, 12, 19, 11, 42, tzinfo=IST_TZ)

            res_guarded = mgr.control(sub["id"], "scan_now", now_dt=sat_dt)
            self.assertTrue(res_guarded["skipped"])
            self.assertEqual(len(calls), 0)
            self.assertIn("closed", res_guarded["skipped_reason"].lower())

            res_forced = mgr.control(sub["id"], "scan_now", force_off_hours=True, now_dt=sat_dt)
            self.assertFalse(res_forced.get("skipped", False))
            self.assertEqual(len(calls), 1)
            self.assertEqual(res_forced["new_events_count"], 1)

    def test_hysteresis_per_bar_dedupe_and_stale_symbol_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_seq = [
                # Scan 1: RELIANCE enters on 12-11 bar; STALECO has prior-day 12-10 bar (must be ignored)
                {
                    "ok": True,
                    "results": [
                        {"symbol": "RELIANCE", "matched": True, "ltp": 1280.0, "last_ts": "2026-12-11T15:15:00+05:30"},
                        {"symbol": "STALECO", "matched": True, "ltp": 500.0, "last_ts": "2026-12-10T15:10:00+05:30"},
                    ],
                },
                # Scan 2 (flicker miss 1): RELIANCE absent once -> hysteresis=2 absorbs it
                {
                    "ok": True,
                    "results": [
                        {"symbol": "RELIANCE", "matched": False, "ltp": 1279.0, "last_ts": "2026-12-11T15:20:00+05:30"},
                    ],
                },
                # Scan 3 (re-matches on SAME bar_ts as Scan 1): already retained & per-bar deduped
                {
                    "ok": True,
                    "results": [
                        {"symbol": "RELIANCE", "matched": True, "ltp": 1281.0, "last_ts": "2026-12-11T15:15:00+05:30"},
                    ],
                },
                # Scan 4 & 5: RELIANCE absent on 2 consecutive scans -> emits EXITED once with real LTP/bar_ts
                {
                    "ok": True,
                    "results": [
                        {"symbol": "RELIANCE", "matched": False, "ltp": 1275.0, "last_ts": "2026-12-11T15:20:00+05:30"},
                    ],
                },
                {
                    "ok": True,
                    "results": [
                        {"symbol": "RELIANCE", "matched": False, "ltp": 1272.5, "last_ts": "2026-12-11T15:25:00+05:30"},
                    ],
                },
            ]
            idx = {"i": 0}

            def seq_runner(**_kwargs):
                res = scan_seq[idx["i"]]
                idx["i"] += 1
                return res

            mgr = ScannerAlertsManager(store_file=Path(tmp) / "alerts.json", scan_runner=seq_runner)
            created = mgr.create_or_update(
                {
                    "name": "Hysteresis Test",
                    "symbols": ["RELIANCE", "STALECO"],
                    "timeframe": "5minute",
                    "preset": "rsi_oversold",
                    "exit_hysteresis_scans": 2,
                }
            )
            sub = created["subscription"]
            fri_dt = datetime(2026, 12, 11, 15, 25, 0, tzinfo=IST_TZ)

            r1 = mgr.control(sub["id"], "scan_now", now_dt=fri_dt)
            self.assertEqual(r1["new_events_count"], 1)
            self.assertEqual(r1["events"][0]["symbol"], "RELIANCE")
            self.assertEqual(r1["events"][0]["transition"], "ENTERED")
            self.assertEqual(r1["stale_symbols_skipped"], ["STALECO"])

            r2 = mgr.control(sub["id"], "scan_now", now_dt=fri_dt)
            self.assertEqual(r2["new_events_count"], 0)

            r3 = mgr.control(sub["id"], "scan_now", now_dt=fri_dt)
            self.assertEqual(r3["new_events_count"], 0)

            r4 = mgr.control(sub["id"], "scan_now", now_dt=fri_dt)
            self.assertEqual(r4["new_events_count"], 0)

            r5 = mgr.control(sub["id"], "scan_now", now_dt=fri_dt)
            self.assertEqual(r5["new_events_count"], 1)
            self.assertEqual(r5["events"][0]["transition"], "EXITED")
            self.assertAlmostEqual(r5["events"][0]["ltp"], 1272.5, places=2)
            self.assertEqual(r5["events"][0]["bar_ts_ist"], "2026-12-11T15:25:00+05:30")


class TestAuditC18StrategyBuilderPreviewData(unittest.TestCase):
    def test_get_records_tail_returns_latest_daily_bars_and_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hdm = HistoricalDataManager(db_path=Path(tmp) / "hist.db", parquet_dir=Path(tmp) / "pq")
            base_day = datetime(2026, 1, 1, 9, 15, tzinfo=IST_TZ)
            candles = []
            for i in range(40):
                d = (base_day + timedelta(days=i)).date()
                ts = f"{d.isoformat()}T00:00:00+05:30"
                candles.append(
                    {
                        "ts_ist": ts,
                        "trade_date": d.isoformat(),
                        "open": 1200.0 + i,
                        "high": 1210.0 + i,
                        "low": 1195.0 + i,
                        "close": 1205.0 + i,
                        "volume": 100000 + i * 100,
                        "oi": 0,
                        "source": "upstox",
                    }
                )
            dup_day = (base_day + timedelta(days=39)).date().isoformat()
            candles.append(
                {
                    "ts_ist": f"{dup_day}T15:30:00+05:30",
                    "trade_date": dup_day,
                    "open": 1240.0,
                    "high": 1255.0,
                    "low": 1235.0,
                    "close": 1250.0,
                    "volume": 150000,
                    "oi": 0,
                    "source": "upstox",
                }
            )
            first_day = candles[0]["trade_date"]
            hdm.download(
                symbol="RELIANCE",
                exchange="NSE",
                timeframe="1day",
                from_date=first_day,
                to_date=dup_day,
                provider="upstox",
                adjustment_mode="raw",
                fetcher=lambda *_args, **_kwargs: list(candles),
            )

            rec_tail = hdm.get_records(
                symbol="RELIANCE",
                exchange="NSE",
                timeframe="1day",
                view="full",
                limit=10,
                tail=True,
                adjustment_mode="raw",
            )
            self.assertEqual(rec_tail["returned_rows"], 10)
            self.assertEqual(rec_tail["total_rows"], 40)
            self.assertTrue(rec_tail["is_truncated"])
            self.assertEqual(rec_tail["rows"][-1]["trade_date"], dup_day)
            self.assertEqual(rec_tail["rows"][-1]["close"], 1250.0)
            self.assertEqual(rec_tail["data_source"], "upstox")
            self.assertFalse(rec_tail["is_synthetic"])
            self.assertEqual(rec_tail["latest_bar_date"], dup_day)


class TestAuditC19PaginationAndSummaryCounts(unittest.TestCase):
    def test_oms_and_deployments_expose_true_totals_and_pagination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            oms = OrderManagementSystem(db_path=Path(tmp) / "oms.db")
            paper = PaperExecutionAdapter()
            for i in range(12):
                req = OrderRequest(
                    symbol="RELIANCE",
                    exchange="NSE",
                    side="BUY",
                    quantity=1,
                    order_type="MARKET",
                    product="MIS",
                    price=1250.0 + i,
                    tag=f"coid-{i:03d}",
                )
                oms.submit_order(
                    req,
                    paper,
                    deployment_id="dep-test-1",
                    exec_mode="paper",
                    reason="TEST_FILL",
                    reference_price=1250.0 + i,
                )

            self.assertEqual(oms.count_orders(), 12)
            page1 = oms.list_orders(limit=5, offset=0)
            page2 = oms.list_orders(limit=5, offset=5)
            self.assertEqual(len(page1), 5)
            self.assertEqual(len(page2), 5)
            self.assertNotEqual(page1[0]["client_order_id"], page2[0]["client_order_id"])

            dm = DeploymentManager(db_path=Path(tmp) / "dep.db", oms=oms)
            payload = dm.list_deployments(orders_limit=5, orders_offset=0, trades_limit=5, trades_offset=0)
            self.assertEqual(payload["total_orders_count"], 12)
            self.assertEqual(len(payload["orders"]), 5)
            self.assertTrue(payload["orders_truncated"])
            self.assertEqual(payload["summary"]["total_orders_count"], 12)


class TestAuditC20DiscoverCurationAndBrokerDefault(unittest.TestCase):
    def test_discover_catalog_filters_dummy_strategies_and_adds_disclaimer(self) -> None:
        import discover.catalog as cat_mod

        injected = list(cat_mod._DISCOVER_ITEMS) + [
            {
                "id": "disc_dummy_test",
                "category": "strategy",
                "mode": "basic",
                "name": "Test Strategy",
                "tagline": "Dummy placeholder",
                "timeframe": "1day",
                "segment": "equity_delivery",
                "tags": [],
                "target_id": "dummy",
            }
        ]
        with patch.object(cat_mod, "_DISCOVER_ITEMS", injected):
            items = list_discover_catalog(category="strategy")
        names = [it["name"] for it in items]
        self.assertTrue(len(items) > 0)
        self.assertNotIn("Test Strategy", names)
        self.assertTrue(all(it.get("illustrative_template") is True for it in items))
        self.assertTrue(all(it.get("template_badge") == "Illustrative Template · Backtest Only" for it in items))
        self.assertTrue(all(it.get("disclaimer") for it in items))

    def test_default_charges_profile_matches_active_trading_broker(self) -> None:
        from web.service import hub_service

        self.assertEqual(hub_service._default_charges_profile({"trading_broker": "upstox"}), "upstox")
        self.assertEqual(hub_service._default_charges_profile({"trading_broker": "zerodha"}), "zerodha")
        self.assertEqual(hub_service._default_charges_profile({}), "zerodha")


class TestAuditC21ArchitectureAndDeduplication(unittest.TestCase):
    def test_dead_analytics_console_deleted_and_splits_preserve_exports(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        self.assertFalse((repo_root / "src" / "components" / "AnalyticsConsole.tsx").exists())
        self.assertTrue((repo_root / "core" / "historical_utils.py").exists())
        self.assertTrue((repo_root / "deploy" / "helpers.py").exists())
        self.assertTrue((repo_root / "deploy" / "reconciliation.py").exists())
        self.assertTrue((repo_root / "web" / "api_dispatch.py").exists())
        self.assertTrue((repo_root / "src" / "types" / "brokerHub.ts").exists())

        import core.historical as hist_mod
        import core.historical_utils as hist_utils
        import deploy.helpers as dep_helpers
        import deploy.manager as dep_mgr

        self.assertIs(hist_mod.resample_ohlcv_rows, hist_utils.resample_ohlcv_rows)
        self.assertIs(hist_mod.apply_corporate_actions, hist_utils.apply_corporate_actions)
        self.assertIs(dep_mgr._evaluate_quote_freshness, dep_helpers._evaluate_quote_freshness)
        self.assertIs(dep_mgr.RiskInputUnavailableError, dep_helpers.RiskInputUnavailableError)

    def test_shared_api_dispatcher_handles_get_post_delete(self) -> None:
        from web.api_dispatch import dispatch_api_delete, dispatch_api_get, dispatch_api_post

        class _StubService:
            def get_streak_meta(self):
                return {"ok": True, "default_charges_profile": "upstox"}

            def list_deployments(self, **kwargs):
                return {"ok": True, **kwargs}

            def control_scanner_alert(self, sub_id, action, force_off_hours=False):
                return {"ok": True, "id": sub_id, "action": action, "force_off_hours": force_off_hours}

            def delete_basket(self, bid):
                return {"ok": True, "deleted": bid}

        svc = _StubService()
        st, body = dispatch_api_get("/api/streak/meta", {}, svc)
        self.assertEqual(st, 200)
        self.assertEqual(body["default_charges_profile"], "upstox")

        st2, body2 = dispatch_api_get(
            "/api/streak/deployments",
            {"orders_limit": ["50"], "orders_offset": ["100"]},
            svc,
        )
        self.assertEqual(st2, 200)
        self.assertEqual(body2["orders_limit"], 50)
        self.assertEqual(body2["orders_offset"], 100)

        st3, body3 = dispatch_api_post(
            "/api/streak/scanners/alerts/sub-1/action",
            {},
            {"action": "scan_now", "force_off_hours": True},
            svc,
        )
        self.assertEqual(st3, 200)
        self.assertTrue(body3["force_off_hours"])

        st4, body4 = dispatch_api_delete("/api/streak/baskets/b-1", svc)
        self.assertEqual(st4, 200)
        self.assertEqual(body4["deleted"], "b-1")


if __name__ == "__main__":
    unittest.main()
