"""
tests/test_audit_phase3_i01_to_i14.py
======================================
Regression tests covering Phase-3 audit remediations I-01 through I-14.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

from backtest.engine import BacktestEngine, build_continuous_futures_series
from backtest.optimizer import _compute_multiple_testing_diagnostics
from backtest.risk_rules import evaluate_bar_position_exit
from broker.base import AmbiguousSubmissionError, OrderRequest
from broker.registry import resolve_default_data_provider
from broker.upstox.broker import UpstoxBroker
from broker.zerodha.broker import ZerodhaBroker
from config import IST_TZ
from core.calendar import (
    get_special_sessions,
    is_exchange_holiday,
    is_trading_day,
    save_custom_holidays,
    save_special_sessions,
)
from core.historical.manager import HistoricalDataManager
from core.historical.quality.checks import resample_ohlcv_rows
from core.instruments import InstrumentIndex
from core.jobs import AsyncJobRunner
from deploy.manager import DeploymentManager
from execution.oms import OrderManagementSystem
from risk.limits import RiskLimitManager
from screener.registry import ScreenRegistry
from web.security import (
    is_python_plugin_execution_allowed,
    validate_python_plugin_ast,
    verify_python_plugin_subprocess,
)
from web.service import hub_service


def _make_daily_bars(start: str, n: int, base_price: float = 100.0, slope: float = 0.4) -> list[dict]:
    start_d = date.fromisoformat(start)
    rows = []
    cur = start_d
    idx = 0
    while len(rows) < n:
        if cur.weekday() < 5:
            close = round(base_price + idx * slope, 2)
            rows.append(
                {
                    "ts_ist": f"{cur.isoformat()}T09:15:00+05:30",
                    "trade_date": cur.isoformat(),
                    "open": round(close - 0.5, 2),
                    "high": round(close + 1.2, 2),
                    "low": round(close - 1.2, 2),
                    "close": close,
                    "volume": 500_000,
                }
            )
            idx += 1
        cur += timedelta(days=1)
    return rows


class TestPhase3AuditI01ToI14(unittest.TestCase):
    # ── I-01: Lock-free broker I/O & SDK timeouts & kill-switch cancel path ──

    def test_i01_hung_submit_does_not_block_emergency_cancel_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            oms = OrderManagementSystem(db_path=Path(tmp) / "oms.db")
            enter_broker = threading.Event()
            release_broker = threading.Event()

            from broker.base import BrokerOrder, OrderStatus

            broker = mock.MagicMock()
            broker.name = "zerodha"
            broker.is_authenticated.return_value = True
            dummy_req = OrderRequest(symbol="INFY", side="BUY", quantity=1, exchange="NSE", product="CNC")
            broker.get_orders.return_value = [
                BrokerOrder(order_id="BRK-OPEN-1", request=dummy_req, status=OrderStatus.OPEN)
            ]
            broker.cancel_order.return_value = True

            def _slow_place_order(req: OrderRequest):
                enter_broker.set()
                release_broker.wait(timeout=3.0)
                return BrokerOrder(order_id="BRK-SLOW-1", request=req, status=OrderStatus.OPEN)

            broker.place_order.side_effect = _slow_place_order

            submit_res: dict = {}

            def _worker() -> None:
                submit_res["out"] = oms.submit_order(
                    OrderRequest(
                        symbol="RELIANCE",
                        side="BUY",
                        quantity=1,
                        exchange="NSE",
                        product="CNC",
                    ),
                    broker,
                )

            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            self.assertTrue(enter_broker.wait(timeout=2.0))

            # Emergency kill-switch cancel MUST complete immediately without waiting for slow place_order
            t0 = time.monotonic()
            cancel_res = oms.emergency_cancel_all(broker, reason="I-01 test")
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5)
            self.assertTrue(cancel_res.get("emergency_fast_path"))
            self.assertGreaterEqual(len(cancel_res.get("untracked_cancelled") or []), 1)

            release_broker.set()
            t.join(timeout=2.0)

    def test_i01_upstox_and_zerodha_set_explicit_sdk_timeouts(self) -> None:
        # Upstox SDK call forwards _request_timeout=(3.0, 6.0)
        upstox = UpstoxBroker()
        upstox._connected = True
        upstox.access_token = "tok_test"
        upstox._sdk = mock.MagicMock()

        class _FakeOrderApi:
            def __init__(self) -> None:
                self.captured_kwargs = None

            def place_order(self, payload, _request_timeout=None):
                self.captured_kwargs = _request_timeout
                return {"status": "success", "data": {"order_id": "UPX-1"}}

        fake_order_api = _FakeOrderApi()
        upstox._order_api = fake_order_api
        bo = upstox.place_order(
            OrderRequest(
                symbol="TCS",
                side="BUY",
                quantity=1,
                exchange="NSE",
                product="CNC",
            )
        )
        self.assertIsNotNone(bo)
        self.assertEqual(bo.order_id, "UPX-1")
        self.assertEqual(fake_order_api.captured_kwargs, (3.0, 6.0))

        # Zerodha KiteConnect client initializes with explicit timeout=6
        mock_kite_cls = mock.MagicMock()
        mock_kc = mock.MagicMock(KiteConnect=mock_kite_cls)
        z = ZerodhaBroker()
        z.access_token = "z_tok"
        z.health_check = mock.MagicMock(return_value=mock.MagicMock(is_connected=True))
        with mock.patch("broker.zerodha.broker.zerodha_auth_manager") as mock_auth, mock.patch.dict(
            "sys.modules", {"kiteconnect": mock_kc}
        ):
            mock_auth.api_key = "k_test"
            self.assertTrue(z.connect())
        mock_kite_cls.assert_called_with(api_key="k_test", timeout=6)

    # ── I-02: Post-2xx parse failures become AmbiguousSubmissionError / uncertain ──

    def test_i02_malformed_http_200_is_ambiguous_not_rejected(self) -> None:
        upstox = UpstoxBroker()
        upstox._connected = True
        upstox.access_token = "tok_test"

        fake_resp = mock.MagicMock()
        fake_resp.read.return_value = b"not json {{{"
        fake_cm = mock.MagicMock()
        fake_cm.__enter__.return_value = fake_resp
        fake_cm.__exit__.return_value = False

        with mock.patch("urllib.request.urlopen", return_value=fake_cm):
            with self.assertRaises(AmbiguousSubmissionError):
                upstox._rest_request_json("https://api-hft.upstox.com/v3/order/place", method="POST", payload={"symbol": "INFY"})

        # OMS must classify JSONDecodeError/AmbiguousSubmissionError as uncertain/SUBMITTED
        with tempfile.TemporaryDirectory() as tmp:
            oms = OrderManagementSystem(db_path=Path(tmp) / "oms.db")
            broker = mock.MagicMock()
            broker.name = "upstox"
            broker.place_order.side_effect = json.JSONDecodeError("bad", "{", 0)
            rec, _dq, _px = oms.submit_order(
                OrderRequest(
                    symbol="INFY",
                    side="BUY",
                    quantity=2,
                    exchange="NSE",
                    product="CNC",
                ),
                broker,
            )
            self.assertEqual(rec["status"], "SUBMITTED")
            meta = json.loads(rec.get("metadata_json") or "{}")
            self.assertTrue(meta.get("uncertain"))

    # ── I-03: Pre-trade fat-finger, circuit, qty/value, rate, concentration & ban list ──

    def test_i03_pretrade_guards_block_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = RiskLimitManager(limits_file=Path(tmp) / "risk_limits.json")
            mgr.save_limits(
                {
                    "total_capital_inr": 1_000_000.0,
                    "max_capital_per_trade_pct": 50.0,
                    "max_daily_loss_inr": 50_000.0,
                    "max_open_positions": 10,
                    "max_gross_exposure_inr": 900_000.0,
                    "min_margin_buffer_pct": 5.0,
                    "auto_engage_kill_switch": True,
                    "flatten_on_kill_switch": False,
                }
            )
            mgr.save_pretrade_guards(
                {
                    "max_price_deviation_pct": 5.0,
                    "max_order_qty": 50,
                    "max_order_value_inr": 100_000.0,
                    "max_orders_per_minute": 2,
                    "max_symbol_exposure_pct": 25.0,
                    "max_strategy_exposure_inr": 400_000.0,
                    "restricted_symbols": ["BANNEDEQ"],
                }
            )

            # Ban list
            out_ban = mgr.check_entry(
                symbol="BANNEDEQ",
                quantity=5,
                price=100.0,
                available_margin_inr=500_000.0,
                enforce_order_rate_limit=False,
            )
            self.assertFalse(out_ban["allowed"])
            self.assertTrue(any("ban" in r.lower() or "restricted" in r.lower() for r in out_ban["reasons"]))

            # Fat-finger limit vs LTP (>5%) & upper circuit breach
            out_ff = mgr.check_entry(
                symbol="INFY",
                quantity=5,
                price=100.0,
                limit_price=112.0,
                ltp=100.0,
                upper_circuit=110.0,
                available_margin_inr=500_000.0,
                enforce_order_rate_limit=False,
            )
            self.assertFalse(out_ff["allowed"])
            self.assertTrue(any("deviat" in r.lower() for r in out_ff["reasons"]))
            self.assertTrue(any("upper circuit" in r.lower() for r in out_ff["reasons"]))

            # Max qty & concentration caps
            out_qty = mgr.check_entry(
                symbol="INFY",
                quantity=60,
                price=100.0,
                symbol_exposure_inr=250_000.0,
                strategy_id="strat_1",
                strategy_exposure_inr=410_000.0,
                available_margin_inr=500_000.0,
                enforce_order_rate_limit=False,
            )
            self.assertFalse(out_qty["allowed"])
            self.assertTrue(any("max_order_qty" in r for r in out_qty["reasons"]))
            self.assertTrue(any("concentration" in r.lower() for r in out_qty["reasons"]))

            # Per-minute order rate limit (allow 2, block 3rd)
            r1 = mgr.check_entry(symbol="TCS", quantity=1, price=100.0, available_margin_inr=500_000.0)
            r2 = mgr.check_entry(symbol="TCS", quantity=1, price=100.0, available_margin_inr=500_000.0)
            r3 = mgr.check_entry(symbol="TCS", quantity=1, price=100.0, available_margin_inr=500_000.0)
            self.assertTrue(r1["allowed"])
            self.assertTrue(r2["allowed"])
            self.assertFalse(r3["allowed"])
            self.assertTrue(any("rate limit" in r.lower() or "throttle" in r.lower() for r in r3["reasons"]))

    # ── I-04: Incomplete bar tagging + default drop in live warmup ──

    def test_i04_resample_flags_and_drops_incomplete_trailing_bars(self) -> None:
        # 5 one-minute bars inside the 09:15-09:29 15m bucket (expected_bars=15)
        rows = []
        for m in range(5):
            ts = f"2026-01-15T09:{15 + m:02d}:00+05:30"
            rows.append(
                {
                    "ts_ist": ts,
                    "trade_date": "2026-01-15",
                    "open": 100.0,
                    "high": 102.0,
                    "low": 99.0,
                    "close": 101.0,
                    "volume": 1000,
                }
            )
        default_bars = resample_ohlcv_rows(rows, "15minute")
        self.assertEqual(len(default_bars), 1)
        self.assertEqual(default_bars[0]["bar_count"], 5)
        self.assertEqual(default_bars[0]["expected_bars"], 15)
        self.assertFalse(default_bars[0]["is_complete"])

        # With drop_incomplete=True mid-bucket (09:20 IST), the forming 5/15 bar is excluded
        dropped = resample_ohlcv_rows(
            rows,
            "15minute",
            drop_incomplete=True,
            as_of_ist=datetime(2026, 1, 15, 9, 20, tzinfo=IST_TZ),
        )
        self.assertEqual(dropped, [])

    # ── I-05: Canonical instrument_id + provider composite PK & legacy migration ──

    def test_i05_multi_provider_isolation_and_legacy_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "hist.db"
            # Seed a legacy pre-I-05 DB with old (symbol, exchange, timeframe, ts_ist) PK
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE candles (
                    symbol TEXT NOT NULL,
                    exchange TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    ts_ist TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume INTEGER NOT NULL DEFAULT 0,
                    oi INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL,
                    PRIMARY KEY (symbol, exchange, timeframe, ts_ist)
                );
                """
            )
            conn.execute(
                "INSERT INTO candles VALUES ('INFY','NSE','1day','2025-01-02T09:15:00+05:30','2025-01-02',1500,1520,1495,1510,10000,0,'upstox')"
            )
            conn.commit()
            conn.close()

            inst_idx = InstrumentIndex(db_path=Path(tmp) / "inst.db")
            mgr = HistoricalDataManager(db_path=db_path, parquet_dir=Path(tmp) / "parquet")
            mgr._instrument_index = inst_idx

            # Download same symbol & timestamp from zerodha with distinct close — must NOT overwrite upstox row
            mgr.download(
                symbol="INFY",
                exchange="NSE",
                timeframe="1day",
                from_date="2025-01-01",
                to_date="2025-01-05",
                provider="zerodha",
                adjustment_mode="raw",
                fetcher=lambda *a, **k: [
                    {
                        "ts_ist": "2025-01-02T09:15:00+05:30",
                        "trade_date": "2025-01-02",
                        "open": 1500.0,
                        "high": 1525.0,
                        "low": 1495.0,
                        "close": 1518.5,
                        "volume": 12000,
                        "oi": 0,
                    }
                ],
            )
            up_rows = mgr.get_records(symbol="INFY", exchange="NSE", timeframe="1day", provider="upstox", adjustment_mode="raw")["rows"]
            zd_rows = mgr.get_records(symbol="INFY", exchange="NSE", timeframe="1day", provider="zerodha", adjustment_mode="raw")["rows"]
            self.assertEqual(len(up_rows), 1)
            self.assertEqual(len(zd_rows), 1)
            self.assertAlmostEqual(float(up_rows[0]["close"]), 1510.0)
            self.assertAlmostEqual(float(zd_rows[0]["close"]), 1518.5)

    # ── I-06: Strict plugin AST allowlist, ctypes/pd.eval block, subprocess & cloud block ──

    def test_i06_ast_allowlist_subprocess_and_cloud_mode(self) -> None:
        self.assertTrue(validate_python_plugin_ast("import numpy as np\nx = np.ctypeslib.ctypes.CDLL(None)\n"))
        self.assertTrue(validate_python_plugin_ast("import pandas as pd\ndf.eval('__import__(\"os\")')\n"))
        self.assertTrue(validate_python_plugin_ast("import urllib.request\n"))
        self.assertEqual(verify_python_plugin_subprocess("import math\nx = math.sqrt(9)\n"), [])

        with mock.patch.dict(os.environ, {"ALGODESK_CLOUD_MODE": "true"}, clear=False):
            # Custom plugins blocked in cloud mode
            self.assertFalse(is_python_plugin_execution_allowed(Path("/tmp/custom_user_plugin.py")))
            # First-party built-ins remain available
            self.assertTrue(is_python_plugin_execution_allowed(Path("backtest/strategies/ema_crossover.py").resolve()))
            with self.assertRaises(PermissionError):
                hub_service.save_python_plugin(
                    kind="screen",
                    filename="user_custom_screen.py",
                    code="x = 1\n",
                )

    # ── I-07: Dated contract_history lookup & continuous futures back-adjustment ──

    def test_i07_dated_contract_history_and_continuous_futures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            idx = InstrumentIndex(db_path=Path(tmp) / "inst.db")
            idx.record_contract_snapshot(
                trading_symbol="NIFTYFUT",
                exchange="NFO",
                asset_symbol="NIFTY",
                instrument_type="FUT",
                lot_size=50,
                tick_size=0.05,
                expiry="2023-06-29",
                valid_from="2023-04-01",
                valid_to="2023-06-29",
            )
            idx.record_contract_snapshot(
                trading_symbol="NIFTYFUT",
                exchange="NFO",
                asset_symbol="NIFTY",
                instrument_type="FUT",
                lot_size=25,
                tick_size=0.05,
                expiry="2024-06-27",
                valid_from="2024-04-26",
                valid_to="2024-06-27",
            )
            old_c = idx.get_contract("NIFTYFUT", "NFO", as_of_date="2023-06-15")
            new_c = idx.get_contract("NIFTYFUT", "NFO", as_of_date="2024-06-15")
            self.assertEqual(old_c.lot_size, 50)
            self.assertEqual(old_c.expiry, "2023-06-29")
            self.assertEqual(new_c.lot_size, 25)
            self.assertEqual(new_c.expiry, "2024-06-27")

            seg1 = _make_daily_bars("2025-01-01", 4, base_price=100.0, slope=1.0)
            seg2 = _make_daily_bars("2025-01-07", 4, base_price=110.0, slope=1.0)
            cont = build_continuous_futures_series(
                [("2025-01-06", seg1), ("2025-02-06", seg2)],
                adjustment_method="panama",
                roll_days_before_expiry=0,
            )
            self.assertEqual(cont["adjustment_method"], "panama")
            self.assertGreaterEqual(len(cont["roll_schedule"]), 1)
            self.assertEqual(len(cont["rows"]), len(seg1) + len(seg2))
            # Panama back-adjusts earlier segment up so there is no artificial gap jump at roll boundary
            self.assertAlmostEqual(float(cont["rows"][3]["close"]), 110.0, delta=2.5)

    # ── I-09 & I-10: Unified adjustment_mode in warmup & realtime default provider ──

    def test_i09_i10_realtime_provider_selection_and_unified_warmup_adjustment(self) -> None:
        prov_live = resolve_default_data_provider(None, require_realtime=True)
        self.assertEqual(prov_live, "upstox")

        # Verify deployment spec carries explicit adjustment_mode used in warmup
        with tempfile.TemporaryDirectory() as tmp:
            mgr = DeploymentManager(db_path=Path(tmp) / "dep.db")
            dep = mgr.deploy(
                name="I-09 Test",
                strategy_id="ema_crossover",
                symbols=["INFY"],
                timeframe="1day",
                adjustment_mode="raw",
                start_worker=False,
            )
            self.assertEqual(mgr._runtime[dep["deployment"]["id"]]["spec"]["adjustment_mode"], "raw")

    # ── I-11: Shared stop/target/trailing-SL exit rule parity ──

    def test_i11_shared_exit_rule_helper_handles_long_and_short_parity(self) -> None:
        # Classic trailing stop checks trigger using prior favorable extreme (no same-bar hindsight)
        res_long = evaluate_bar_position_exit(
            entry_price=100.0,
            is_short=False,
            bar_open=105.0,
            bar_high=106.0,
            bar_low=104.0,
            bar_close=105.0,
            extreme_since_entry=110.0,
            entered_same_bar=False,
            is_session_last_bar=False,
            sl_pct=5.0,
            tp_pct=20.0,
            tsl_pct=4.0,
            active_stop=95.0,
        )
        # peak = 110, 4% TSL -> stop = 105.6 -> bar_low 104 <= 105.6 -> TRAILING_SL hit
        self.assertTrue(res_long.exit_reason.startswith("TRAILING_SL"))
        self.assertGreater(res_long.exit_price, 100.0)

        res_short = evaluate_bar_position_exit(
            entry_price=100.0,
            is_short=True,
            bar_open=95.0,
            bar_high=96.0,
            bar_low=94.0,
            bar_close=95.0,
            extreme_since_entry=90.0,
            entered_same_bar=False,
            is_session_last_bar=False,
            sl_pct=5.0,
            tp_pct=20.0,
            tsl_pct=4.0,
            active_stop=105.0,
        )
        # trough = 90, 4% TSL -> stop = 93.6 -> bar_high 96 >= 93.6 -> TRAILING_SL hit
        self.assertTrue(res_short.exit_reason.startswith("TRAILING_SL"))
        self.assertLess(res_short.exit_price, 100.0)

    # ── I-12: Multiple testing Bonferroni diagnostics alongside DSR & CSCV PBO ──

    def test_i12_multiple_testing_diagnostics_includes_bonferroni_and_dsr(self) -> None:
        trials = [
            {
                "trial_index": i,
                "score": 1.0 + i * 0.1,
                "sharpe": 0.5 + i * 0.15,
                "sortino": 0.7 + i * 0.15,
                "total_return_pct": 10.0 + i,
                "max_drawdown_pct": 8.0,
            }
            for i in range(6)
        ]
        oos_trials = [
            {
                "trial_index": i,
                "score": 0.8 + i * 0.08,
                "sharpe": 0.4 + i * 0.12,
                "total_return_pct": 8.0 + i,
            }
            for i in range(6)
        ]
        diag = _compute_multiple_testing_diagnostics(
            trials=trials,
            oos_trials=oos_trials,
            best_trial=trials[-1],
            sample_days=252,
            best_returns=[0.002 if k % 3 != 0 else -0.001 for k in range(120)],
        )
        self.assertIn("bonferroni_alpha", diag)
        self.assertIn("raw_p_value", diag)
        self.assertIn("passes_bonferroni", diag)
        self.assertAlmostEqual(float(diag["bonferroni_alpha"]), round(0.05 / 6, 6))
        self.assertIn("deflated_sharpe_ratio", diag)

    # ── I-13: Sizing mode cap vs compounding disclosure ──

    def test_i13_sizing_mode_cap_and_execution_assumptions_disclosure(self) -> None:
        rows = _make_daily_bars("2025-01-01", 80, base_price=100.0, slope=0.5)
        rule_def = {
            "id": "always_long_test",
            "name": "Always Long Test",
            "entry": {"lhs": "close", "op": ">", "rhs": 0},
            "exit": {"lhs": "close", "op": "<", "rhs": 0},
        }
        eng = BacktestEngine()
        res_comp = eng.run(
            symbol="INFY",
            strategy="visual_rule",
            rule_def=rule_def,
            timeframe="1day",
            from_date="2025-01-01",
            to_date="2025-04-30",
            initial_capital=100_000.0,
            sizing_mode="compounding_cash",
            fetcher=lambda *a, **k: rows,
            enforce_min_warmup=False,
        )
        res_cap = eng.run(
            symbol="INFY",
            strategy="visual_rule",
            rule_def=rule_def,
            timeframe="1day",
            from_date="2025-01-01",
            to_date="2025-04-30",
            initial_capital=100_000.0,
            sizing_mode="initial_capital_cap",
            fetcher=lambda *a, **k: rows,
            enforce_min_warmup=False,
        )
        self.assertEqual(res_comp["execution_assumptions"]["sizing_mode"], "compounding_cash")
        self.assertTrue(res_comp["execution_assumptions"]["all_in_compounding"])
        self.assertEqual(res_cap["execution_assumptions"]["sizing_mode"], "initial_capital_cap")
        self.assertFalse(res_cap["execution_assumptions"]["all_in_compounding"])

    # ── I-14: Dynamic holidays, weekend special sessions, and persistent async jobs ──

    def test_i14_calendar_overrides_and_async_job_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cal_file = Path(tmp) / "exchange_holidays.json"
            with mock.patch("core.calendar.config") as mock_cfg:
                mock_cfg.DATA_DIR = Path(tmp)
                save_custom_holidays({"NSE": ["2026-07-15"]}, custom_file=cal_file)
                self.assertTrue(is_exchange_holiday("2026-07-15", "NSE", custom_file=cal_file))
                self.assertFalse(is_trading_day(date(2026, 7, 15), "NSE"))

                # Muhurat Sunday session override
                save_special_sessions(
                    {
                        "2026-11-08": {
                            "label": "Muhurat Trading",
                            "open_time": "18:15",
                            "close_time": "19:15",
                        }
                    },
                    exchange="NSE",
                    custom_file=cal_file,
                )
                self.assertTrue(is_trading_day(date(2026, 11, 8), "NSE"))
                self.assertIn("2026-11-08", get_special_sessions("NSE", custom_file=cal_file))

            job_db = Path(tmp) / "jobs.db"
            # Seed an interrupted inflight job as if prior process crashed
            runner1 = AsyncJobRunner(max_workers=1, db_path=job_db)
            conn = sqlite3.connect(str(job_db))
            conn.execute(
                """
                INSERT INTO async_jobs
                (job_id, job_type, status, progress_pct, progress_message,
                 created_at_ist, finished_at_ist, meta_json, result_json, error, updated_at_ist)
                VALUES ('job-crash-1', 'backtest', 'RUNNING', 40, 'Working',
                        '2026-01-01T10:00:00+05:30', NULL, '{}', NULL, NULL, '2026-01-01T10:00:01+05:30')
                """
            )
            conn.commit()
            conn.close()

            runner2 = AsyncJobRunner(max_workers=1, db_path=job_db)
            recovered = runner2.get_job("job-crash-1")
            self.assertIsNotNone(recovered)
            self.assertEqual(recovered["status"], "INTERRUPTED")
            self.assertTrue(bool(recovered.get("error")))

    def test_audit_ledger_isolated_for_custom_paths(self) -> None:
        from core.audit import audit_trail
        from core.preflight import KillSwitchController

        before_total = audit_trail.verify_chain()["total_events"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            oms = OrderManagementSystem(db_path=root / "oms.db")
            dep = DeploymentManager(db_path=root / "dep.db")
            risk = RiskLimitManager(limits_file=root / "risk_limits.json")
            ks = KillSwitchController(state_file=root / "ks.json")
            for mgr in (oms, dep, risk, ks):
                self.assertIsNot(mgr._audit, audit_trail)
                self.assertEqual(mgr._audit.db_path.resolve(), (root / "audit_chain.db").resolve())

            risk.save_limits({"total_capital_inr": 250000.0})
            dep.deploy(name="Isolated Test", strategy_id="ema_crossover", symbols=["INFY"], start_worker=False)

        after_total = audit_trail.verify_chain()["total_events"]
        self.assertEqual(before_total, after_total)


if __name__ == "__main__":
    unittest.main()
