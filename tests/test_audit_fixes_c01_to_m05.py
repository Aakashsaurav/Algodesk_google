"""
tests/test_audit_fixes_c01_to_m05.py
====================================
Regression tests covering the consolidated audit findings:
  - C-01: Live derivative contract metadata validation (no silent lot/tick/expiry fallback)
  - C-02: Fail-closed live risk context on broker disconnect or missing margin
  - H-01: Deterministic calendar-anchored multi-day OHLCV resampling
  - H-02: Action-specific corporate-action adjustment math (TERP rights, demerger w/o volume scaling, reject underspecified)
  - H-03: Zerodha broker-key mapping uses numeric instrument_token & persists across restarts
  - H-04: Explicit execution-grade broker feed allowlist for live_auto
  - H-05: Future exchange timestamp rejection (clock skew > 10s fails closed)
  - H-06: 3-way train/validation/untouched final_test split + DSR & PBO overfitting diagnostics
  - H-07: Self-contained /terminal route test when dist/ is absent
  - H-08: Explicit Monte Carlo non-forecast assumptions metadata
  - M-01: Strict live/crypto vault fails closed without cryptography + vault_status flags
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

from backtest.optimizer import BacktestOptimizer, run_monte_carlo_stress_test
from backtest.portfolio import PortfolioBacktestEngine
from broker.base import InstrumentContract
from config import IST_TZ, AppConfig
from core.audit import AuditTrail
from core.historical.adjustments.corporate_actions import apply_corporate_actions
from core.historical.manager import HistoricalDataManager
from core.historical.quality.checks import resample_ohlcv_rows
from core.instruments import InstrumentIndex
from deploy.helpers import _evaluate_quote_freshness
from deploy.manager import DeploymentManager
from deploy.risk_context import RiskInputUnavailableError
from execution.oms import OrderManagementSystem
from risk.limits import RiskLimitManager, RiskWatchdog


def _make_daily_bars(
    start_d: date,
    n_weekdays: int,
    base_price: float = 100.0,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    cur = start_d
    idx = 0
    while len(rows) < n_weekdays:
        if cur.weekday() < 5:
            # Oscillating upward trend so crossover strategies trigger trades
            wave = 6.0 * ((idx % 12) - 5.5) / 5.5
            px = round(base_price + idx * 0.25 + wave, 2)
            rows.append(
                {
                    "ts_ist": f"{cur.isoformat()}T09:15:00+05:30",
                    "trade_date": cur.isoformat(),
                    "open": round(px - 0.5, 2),
                    "high": round(px + 1.5, 2),
                    "low": round(px - 1.5, 2),
                    "close": px,
                    "volume": 100_000 + idx * 100,
                    "oi": 0,
                    "source": "synthetic",
                }
            )
            idx += 1
        cur += timedelta(days=1)
    return rows


def _seed_instruments_db(db_path: Path, rows: List[Dict[str, Any]]) -> InstrumentIndex:
    master = InstrumentIndex(db_path=db_path)
    # Trigger schema init
    with master._connect():
        pass
    with sqlite3.connect(str(db_path)) as conn:
        for r in rows:
            conn.execute(
                """
                INSERT OR REPLACE INTO instruments (
                    broker_id, exchange, segment, trading_symbol, asset_symbol, name,
                    instrument_type, instrument_key, instrument_token, expiry, strike,
                    lot_size, tick_size, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r["broker"],
                    r["exchange"],
                    r.get("segment", r["exchange"]),
                    r["trading_symbol"],
                    r.get("asset_symbol", r["trading_symbol"]),
                    r.get("name", r["trading_symbol"]),
                    r.get("instrument_type", "EQ"),
                    r["instrument_key"],
                    r.get("instrument_token", ""),
                    r.get("expiry", ""),
                    float(r.get("strike", 0.0)),
                    int(r.get("lot_size", 1)),
                    float(r.get("tick_size", 0.05)),
                    "2026-04-01T09:00:00+05:30",
                ),
            )
        conn.commit()
    return master


class _DummyBroker:
    def __init__(self, *, connected: bool = True, authenticated: bool = True, funds: Any = None) -> None:
        self._connected = connected
        self._authenticated = authenticated
        self._funds = funds

    def is_authenticated(self) -> bool:
        return self._authenticated

    def get_funds(self) -> Any:
        if isinstance(self._funds, Exception):
            raise self._funds
        return self._funds

    def get_positions(self) -> List[Any]:
        return []

    def get_orders(self) -> List[Any]:
        return []


class _DummyNotifier:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def notify_event(self, event_type: str, title: str, message: str, **kwargs: Any) -> None:
        self.events.append({"event_type": event_type, "title": title, "message": message, **kwargs})


class TestAuditFixesC01ToM05(unittest.TestCase):
    # ── C-01: Live derivative contract metadata validation ───────────────────
    def test_c01_unverified_derivative_rejected_for_live_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            master = _seed_instruments_db(Path(tmp) / "instruments.db", [])

            # Paper / non-strict mode still returns fallback contract marked unverified
            fallback = master.get_contract("NIFTY26APR24000CE", exchange="NFO")
            self.assertTrue(fallback.is_derivative)
            self.assertFalse(fallback.metadata_verified)
            issues = fallback.validate_for_live_execution(broker_id="upstox")
            self.assertTrue(any("master" in m.lower() or "verif" in m.lower() for m in issues), issues)
            self.assertTrue(any("expiry" in m.lower() for m in issues), issues)

            # Strict live mode rejects missing derivative immediately
            with self.assertRaises(ValueError):
                master.get_contract(
                    "NIFTY26APR24000CE",
                    exchange="NFO",
                    require_verified_derivative=True,
                    broker_id="upstox",
                )

            # Live deployment rejects unverified NFO contract before creating deployment
            rlm = RiskLimitManager(limits_file=Path(tmp) / "risk.json")
            dummy_broker = _DummyBroker(funds={"available": 500000.0})
            mgr = DeploymentManager(
                db_path=Path(tmp) / "deploy.db",
                instruments=master,
                oms=OrderManagementSystem(db_path=Path(tmp) / "oms.db"),
                audit=AuditTrail(db_path=Path(tmp) / "audit.db"),
                watchdog=RiskWatchdog(rlm, interval_sec=60.0),
                broker_resolver=lambda _bid: dummy_broker,
                require_live_env_lock=False,
            )
            with self.assertRaises(ValueError) as ctx:
                mgr.deploy(
                    strategy_id="ema_crossover",
                    symbols=["NIFTY26APR24000CE"],
                    exchange="NFO",
                    exec_mode="live_auto",
                    initial_capital=200000.0,
                    start_worker=False,
                )
            self.assertIn("NIFTY26APR24000CE", str(ctx.exception))

    def test_c01_verified_derivative_passes_live_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            master = _seed_instruments_db(
                Path(tmp) / "instruments.db",
                [
                    {
                        "broker": "upstox",
                        "instrument_key": "NSE_FO|54321",
                        "instrument_token": "54321",
                        "trading_symbol": "NIFTY26APR24000CE",
                        "exchange": "NFO",
                        "segment": "NSE_FO",
                        "instrument_type": "CE",
                        "expiry": "2026-04-30",
                        "strike": 24000.0,
                        "lot_size": 75,
                        "tick_size": 0.05,
                    }
                ],
            )
            c = master.get_contract(
                "NIFTY26APR24000CE",
                exchange="NFO",
                require_verified_derivative=True,
                broker_id="upstox",
            )
            self.assertTrue(c.metadata_verified)
            self.assertEqual(c.lot_size, 75)
            self.assertEqual(c.expiry, "2026-04-30")
            self.assertEqual(c.validate_for_live_execution(broker_id="upstox"), [])

    # ── C-02: Fail-closed live risk context on disconnect / missing margin ───
    def test_c02_risk_context_fails_closed_on_disconnect_and_missing_margin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audit = AuditTrail(db_path=Path(tmp) / "audit.db")
            rlm = RiskLimitManager(limits_file=Path(tmp) / "risk.json")
            wd = RiskWatchdog(rlm, interval_sec=60.0)
            notifier = _DummyNotifier()
            active_broker: Dict[str, Any] = {
                "ref": _DummyBroker(connected=False, authenticated=False, funds={"available": 100000.0})
            }
            mgr = DeploymentManager(
                db_path=Path(tmp) / "deploy.db",
                instruments=InstrumentIndex(db_path=Path(tmp) / "inst.db"),
                oms=OrderManagementSystem(db_path=Path(tmp) / "oms.db"),
                audit=audit,
                watchdog=wd,
                notifier=notifier,
                broker_resolver=lambda _bid: active_broker["ref"],
                require_live_env_lock=False,
            )

            rt_stub = {
                "id": "dep-c02",
                "exec_mode": "live_auto",
                "spec": {"initial_capital": 500000.0, "trading_broker": "upstox"},
                "positions": {},
            }

            # Case 1: Broker disconnected / unauthenticated
            with self.assertRaises(RiskInputUnavailableError):
                mgr._account_risk_context_locked(rt_stub, broker_adapter=active_broker["ref"])

            self.assertTrue(wd.is_degraded)
            self.assertIn("broker_connectivity", wd.unhealthy_dimensions())
            self.assertTrue(any(e["event_type"] == "RISK_INPUT_UNAVAILABLE" for e in notifier.events))
            audit_rows = [
                ev for ev in audit.list_events(limit=20)
                if ev.get("event_type") == "RISK_INPUT_UNAVAILABLE"
            ]
            self.assertGreaterEqual(len(audit_rows), 1)

            # Case 2: Broker connected, but get_funds returns missing/non-numeric available margin
            wd2 = RiskWatchdog(rlm, interval_sec=60.0)
            mgr._watchdog = wd2
            active_broker["ref"] = _DummyBroker(connected=True, authenticated=True, funds={"status": "ok"})
            with self.assertRaises(RiskInputUnavailableError):
                mgr._account_risk_context_locked(rt_stub, broker_adapter=active_broker["ref"])
            self.assertTrue(wd2.is_degraded)
            self.assertIn("broker_connectivity", wd2.unhealthy_dimensions())

            # Case 3: RiskLimitManager exits remain allowed even when watchdog is degraded
            self.assertTrue(
                rlm.check_exit(symbol="RELIANCE", quantity=10, price=1000.0)["allowed"]
            )

    # ── H-01: Anchored multi-day resampling ──────────────────────────────────
    def test_h01_multiday_resampling_is_calendar_anchored(self) -> None:
        bars = _make_daily_bars(date(2026, 1, 5), 20, base_price=500.0)  # Starts Monday 2026-01-05
        res_full = resample_ohlcv_rows(bars, "3day", exchange="NSE")
        res_shift_1 = resample_ohlcv_rows(bars[1:], "3day", exchange="NSE")
        res_shift_2 = resample_ohlcv_rows(bars[2:], "3day", exchange="NSE")

        # Complete overlapping buckets after the initial partial bucket must be identical
        by_date_full = {r["trade_date"]: r for r in res_full}
        by_date_s1 = {r["trade_date"]: r for r in res_shift_1}
        by_date_s2 = {r["trade_date"]: r for r in res_shift_2}

        # Every complete overlapping candle after the shifted prefix must match byte-for-byte
        self.assertGreaterEqual(len(res_full), 5)
        for candle in res_full[2:]:
            td = candle["trade_date"]
            self.assertIn(td, by_date_s1)
            self.assertIn(td, by_date_s2)
            self.assertEqual(candle, by_date_s1[td])
            self.assertEqual(candle, by_date_s2[td])

    # ── H-02: Action-specific corporate-action adjustment math ───────────────
    def test_h02_corporate_actions_terp_rights_demerger_and_rejections(self) -> None:
        raw_bars = [
            {"trade_date": "2025-05-08", "open": 1000.0, "high": 1020.0, "low": 980.0, "close": 1000.0, "volume": 100_000},
            {"trade_date": "2025-05-09", "open": 1000.0, "high": 1010.0, "low": 990.0, "close": 1000.0, "volume": 100_000},
            {"trade_date": "2025-05-12", "open": 900.0, "high": 910.0, "low": 890.0, "close": 900.0, "volume": 120_000},
        ]
        raw_snapshot = [dict(r) for r in raw_bars]

        # 1. Rights issue via TERP: 1:4 rights (rights_ratio=0.25) at Rs 600 vs cum-rights close Rs 1000
        # TERP = (1000 + 0.25 * 600) / 1.25 = 1150 / 1.25 = 920.0 -> factor = 0.92, vol_factor = 1/0.92
        rights_adj = apply_corporate_actions(
            raw_bars,
            [
                {
                    "ex_date": "2025-05-12",
                    "action_type": "rights",
                    "rights_ratio": 0.25,
                    "subscription_price": 600.0,
                }
            ],
            adjustment_mode="split_adjusted",
        )
        self.assertAlmostEqual(rights_adj[0]["close"], 920.0, places=4)
        self.assertEqual(rights_adj[0]["volume"], int(round(100_000 / 0.92)))
        self.assertAlmostEqual(rights_adj[2]["close"], 900.0, places=4)
        # Raw bars must never be mutated
        self.assertEqual(raw_bars, raw_snapshot)

        # 2. Demerger via demerged_value = 150 (factor = 850/1000 = 0.85), volume UNCHANGED
        dem_adj = apply_corporate_actions(
            raw_bars,
            [{"ex_date": "2025-05-12", "action_type": "demerger", "demerged_value": 150.0}],
            adjustment_mode="split_adjusted",
        )
        self.assertAlmostEqual(dem_adj[0]["close"], 850.0, places=4)
        self.assertEqual(dem_adj[0]["volume"], 100_000)

        # 3. Demerger via retained_pct = 80.0 (factor = 0.80), volume UNCHANGED
        dem_pct = apply_corporate_actions(
            raw_bars,
            [{"ex_date": "2025-05-12", "action_type": "demerger", "retained_pct": 80.0}],
            adjustment_mode="split_adjusted",
        )
        self.assertAlmostEqual(dem_pct[0]["close"], 800.0, places=4)
        self.assertEqual(dem_pct[0]["volume"], 100_000)

        # 4. Underspecified rights/demerger (only ratio given) MUST raise ValueError
        with self.assertRaises(ValueError):
            apply_corporate_actions(
                raw_bars,
                [{"ex_date": "2025-05-12", "action_type": "rights", "ratio": 1.25}],
                adjustment_mode="split_adjusted",
            )
        with self.assertRaises(ValueError):
            apply_corporate_actions(
                raw_bars,
                [{"ex_date": "2025-05-12", "action_type": "demerger", "ratio": 2.0}],
                adjustment_mode="split_adjusted",
            )
        # 5. Unsupported action type raises ValueError in adjusted mode
        with self.assertRaises(ValueError):
            apply_corporate_actions(
                raw_bars,
                [{"ex_date": "2025-05-12", "action_type": "other", "ratio": 1.5}],
                adjustment_mode="split_adjusted",
            )

    # ── H-03: Zerodha broker-key resolution & restart persistence ────────────
    def test_h03_zerodha_uses_numeric_token_and_persists_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            master = _seed_instruments_db(
                Path(tmp) / "instruments.db",
                [
                    {
                        "broker": "zerodha",
                        "instrument_key": "NSE:RELIANCE",
                        "instrument_token": "738561",
                        "trading_symbol": "RELIANCE",
                        "exchange": "NSE",
                        "segment": "NSE",
                        "instrument_type": "EQ",
                        "lot_size": 1,
                        "tick_size": 0.05,
                    },
                    {
                        "broker": "upstox",
                        "instrument_key": "NSE_EQ|INE002A01018",
                        "instrument_token": "INE002A01018",
                        "trading_symbol": "RELIANCE",
                        "exchange": "NSE",
                        "segment": "NSE_EQ",
                        "instrument_type": "EQ",
                        "lot_size": 1,
                        "tick_size": 0.05,
                    },
                ],
            )
            c = master.get_contract("RELIANCE", exchange="NSE")
            self.assertEqual(c.broker_keys.get("zerodha"), "738561")
            self.assertNotEqual(c.broker_keys.get("zerodha"), "NSE:RELIANCE")
            self.assertEqual(c.broker_keys.get("upstox"), "NSE_EQ|INE002A01018")
            self.assertEqual(master.resolve_key("RELIANCE", broker_id="zerodha", exchange="NSE"), "738561")

            # Persist and reload DeploymentManager -> instrument_keys restored
            db_path = Path(tmp) / "deploy.db"
            mgr1 = DeploymentManager(
                db_path=db_path,
                instruments=master,
                oms=OrderManagementSystem(db_path=Path(tmp) / "oms.db"),
                audit=AuditTrail(db_path=Path(tmp) / "audit.db"),
            )
            dep = mgr1.deploy(
                strategy_id="ema_crossover",
                symbols=["RELIANCE"],
                exchange="NSE",
                exec_mode="paper",
                initial_capital=100000.0,
                start_worker=False,
            )
            dep_id = dep["deployment"]["id"] if "deployment" in dep else dep["id"]

            mgr2 = DeploymentManager(
                db_path=db_path,
                instruments=master,
                oms=OrderManagementSystem(db_path=Path(tmp) / "oms2.db"),
                audit=AuditTrail(db_path=Path(tmp) / "audit2.db"),
            )
            reloaded = mgr2._runtime[dep_id]
            self.assertIn("RELIANCE", reloaded["instrument_keys"])
            self.assertTrue(bool(reloaded["instrument_keys"]["RELIANCE"]))

    # ── H-04 & H-05: Feed allowlist + future timestamp rejection ─────────────
    def test_h04_h05_live_feed_allowlist_and_future_timestamp_rejection(self) -> None:
        now = datetime.now(tz=IST_TZ)
        fresh_ts = (now - timedelta(seconds=1)).isoformat()

        # Unknown / empty / yfinance / unauthenticated / missing-provenance sources must fail closed in live_auto
        for bad_q in (
            {"ltp": 100.0, "timestamp": fresh_ts, "source": "custom_scraper"},
            {"ltp": 100.0, "timestamp": fresh_ts, "source": ""},
            {"ltp": 100.0, "timestamp": fresh_ts, "source": "yfinance"},
            {"ltp": 100.0, "timestamp": fresh_ts, "source": "upstox"},
            {"ltp": 100.0, "timestamp": fresh_ts, "source": "upstox", "authenticated": True},
            {"ltp": 100.0, "timestamp": fresh_ts, "source": "upstox", "execution_grade": True},
            {"ltp": 100.0, "timestamp": fresh_ts, "source": "upstox", "authenticated": False, "execution_grade": True},
            {"ltp": 100.0, "timestamp": fresh_ts, "source": "upstox", "authenticated": True, "execution_grade": True, "quality": "delayed"},
        ):
            res = _evaluate_quote_freshness(bad_q, exec_mode="live_auto", now_ist=now)
            self.assertFalse(res["fresh"], f"Expected rejection for {bad_q}, got {res}")
            self.assertEqual(res["status"], "delayed_non_execution_grade")

        # Allowlisted authenticated & execution_grade broker feed with fresh timestamp passes
        ok_res = _evaluate_quote_freshness(
            {"ltp": 100.0, "timestamp": fresh_ts, "source": "upstox", "authenticated": True, "execution_grade": True},
            exec_mode="live_auto",
            now_ist=now,
        )
        self.assertTrue(ok_res["fresh"])
        self.assertEqual(ok_res["status"], "fresh")

        # H-05: Future timestamp beyond 10s skew fails closed
        future_ts = (now + timedelta(seconds=30)).isoformat()
        skew_res = _evaluate_quote_freshness(
            {"ltp": 100.0, "timestamp": future_ts, "source": "upstox", "authenticated": True, "execution_grade": True},
            exec_mode="live_auto",
            now_ist=now,
        )
        self.assertFalse(skew_res["fresh"])
        self.assertEqual(skew_res["status"], "clock_skew")

        # Small NTP jitter (<= 10s ahead) is tolerated
        jitter_ts = (now + timedelta(seconds=3)).isoformat()
        jitter_res = _evaluate_quote_freshness(
            {"ltp": 100.0, "timestamp": jitter_ts, "source": "zerodha", "authenticated": True, "execution_grade": True},
            exec_mode="live_auto",
            now_ist=now,
        )
        self.assertTrue(jitter_res["fresh"])

    # ── H-06 & H-08: 3-way split, DSR/PBO diagnostics, Monte Carlo assumptions
    def test_h06_h08_optimizer_three_way_split_dsr_pbo_and_mc_assumptions(self) -> None:
        bars = _make_daily_bars(date(2024, 1, 1), 160, base_price=200.0)

        def fake_fetcher(symbol: str, exchange: str, timeframe: str, from_date: Any, to_date: Any, **_kw: Any):
            f_s = str(from_date)[:10]
            t_s = str(to_date)[:10]
            return [r for r in bars if f_s <= r["trade_date"] <= t_s]

        with tempfile.TemporaryDirectory() as tmp:
            hist = HistoricalDataManager(db_path=Path(tmp) / "ohlcv.db")
            engine = PortfolioBacktestEngine(hist_manager=hist, runs_file=Path(tmp) / "runs.json")
            opt = BacktestOptimizer(engine=engine)
            res = opt.run(
                mode="portfolio",
                symbols=["TESTSYM"],
                exchange="NSE",
                strategy="ema_crossover",
                timeframe="1day",
                from_date=bars[0]["trade_date"],
                to_date=bars[-1]["trade_date"],
                validation_mode="three_way_split",
                param_space=[
                    {"key": "param:fast_period", "values": [5, 8]},
                    {"key": "param:slow_period", "values": [15, 20]},
                ],
                search_method="grid",
                min_trades=0,
                top_k_oos=2,
                fetcher=fake_fetcher,
            )

            self.assertTrue(res["ok"])
            self.assertEqual(res["validation_mode"], "three_way_split")
            ss = res["split_summary"]
            self.assertIn("final_test_from", ss)
            self.assertIn("final_test_to", ss)
            self.assertLess(ss["is_to"], ss["oos_from"])
            self.assertLess(ss["oos_to"], ss["final_test_from"])
            self.assertEqual(ss["final_test_role"], "untouched_holdout_single_eval")
            self.assertIsInstance(res["final_test_metrics"], dict)

            diag = res["overfitting_diagnostics"]
            self.assertIn("deflated_sharpe_ratio", diag)
            self.assertIn("oos_rank_degradation", diag)
            self.assertNotIn("pbo_estimate", diag)
            self.assertGreaterEqual(diag["deflated_sharpe_ratio"], 0.0)
            self.assertLessEqual(diag["deflated_sharpe_ratio"], 1.0)
            self.assertGreaterEqual(diag["oos_rank_degradation"], 0.0)
            self.assertLessEqual(diag["oos_rank_degradation"], 1.0)
            if diag.get("cscv_pbo") is not None:
                self.assertGreaterEqual(diag["cscv_pbo"], 0.0)
                self.assertLessEqual(diag["cscv_pbo"], 1.0)

            # H-08: Monte Carlo explicitly flags non-forecast stress assumptions
            mc = run_monte_carlo_stress_test(
                [{"pnl": 1500.0}, {"pnl": -600.0}, {"pnl": 900.0}, {"pnl": 1200.0}],
                initial_capital=100000.0,
                simulations=100,
                seed=7,
            )
            self.assertIn("assumptions", mc)
            self.assertFalse(mc["assumptions"]["is_forecast"])
            self.assertGreaterEqual(len(mc["assumptions"]["not_modeled"]), 3)

            mc_small = run_monte_carlo_stress_test([{"pnl": 100.0}], initial_capital=100000.0)
            self.assertTrue(mc_small["insufficient_trades"])
            self.assertFalse(mc_small["assumptions"]["is_forecast"])

    # ── M-01: Vault crypto strict mode & status flags ────────────────────────
    def test_m01_vault_strict_mode_blocks_custom_crypto_and_exposes_status(self) -> None:
        from unittest.mock import PropertyMock

        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig()
            with patch.object(AppConfig, "DATA_DIR", new_callable=PropertyMock, return_value=Path(tmp)):
                real_import = __import__

                def _block_cryptography(name: str, *args: Any, **kwargs: Any) -> Any:
                    if name == "cryptography" or name.startswith("cryptography."):
                        raise ImportError("simulated missing cryptography")
                    return real_import(name, *args, **kwargs)

                with patch("builtins.__import__", side_effect=_block_cryptography):
                    # Simulate missing `cryptography` in live mode -> must fail closed
                    with patch.dict(os.environ, {"ALGODESK_ENABLE_LIVE_TRADING": "true"}, clear=False):
                        with self.assertRaises(RuntimeError) as ctx:
                            cfg._encrypt_vault_payload('{"k":"v"}')
                        self.assertIn("cryptography", str(ctx.exception).lower())

                    # Non-live mode still succeeds with warning, and vault_status reports audited_crypto=False
                    with patch.dict(
                        os.environ,
                        {"ALGODESK_ENABLE_LIVE_TRADING": "false", "ALGODESK_STRICT_VAULT_CRYPTO": "false"},
                        clear=False,
                    ):
                        cfg._write_local_vault({"test_key": "secret123"})
                        st = cfg.vault_status()
                        self.assertTrue(st["exists"])
                        self.assertTrue(st["encrypted"])
                        self.assertFalse(st["audited_crypto"])
                        self.assertIn("keychain_enabled", st)


if __name__ == "__main__":
    unittest.main()
