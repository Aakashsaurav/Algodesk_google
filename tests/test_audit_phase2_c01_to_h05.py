"""
tests/test_audit_phase2_c01_to_h05.py
======================================
Comprehensive regression tests verifying Phase-2 independent audit fixes:
  - C-01 + H-03 + H-04: Authoritative vs cached broker read split, live session
    verification (`is_authenticated(verify_live=True)`), strict adapter identity
    matching, and fail-closed `RiskContext` rejection of cached/stale/unverified
    or analytics-only sessions (even if `_connected=True`).
  - C-02: Mandatory execution-grade quote provenance (`authenticated=True`,
    `execution_grade=True`), source-spoof rejection (`source != trusted_source`),
    health/WS/session flags, fail-closed `BrokerRegistry` allowlist (zero
    hardcoded fallback), and `FeedManager` never elevating `yfinance`.
  - C-03: Persistent cross-run final holdout governance (`BLOCKED_ALREADY_REVEALED`
    on repeat reveal by default, explicit `allow_holdout_reuse=True` compromise flag).
  - C-04: Genuine CSCV PBO (`_compute_cscv_pbo`), non-Gaussian Bailey-López de Prado
    DSR (`dsr_method="bailey_lopez_de_prado_non_gaussian"`), and honest naming of
    `oos_rank_degradation` (never misrepresented as true CSCV PBO).
  - H-01: Corporate action demerger semantics separating tax `cost_of_acquisition_pct`
    from economic `retained_pct` / `post_demerger_market_value_ratio`.
  - H-02: Exchange-holiday-aware multi-day OHLCV resampling (`resample_ohlcv_rows`)
    for NSE vs MCX across equity-only holidays.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from backtest.optimizer import (
    BacktestOptimizer,
    _HoldoutGovernanceStore,
    _compute_cscv_pbo,
    _compute_multiple_testing_diagnostics,
)
from backtest.portfolio import PortfolioBacktestEngine
from broker.base import (
    AccountBalance,
    BrokerBase,
    BrokerCapabilities,
    BrokerError,
    BrokerHealthSnapshot,
    BrokerHttpError,
    BrokerOrder,
    BrokerPosition,
    ConnectionState,
    OrderRequest,
    OrderSide,
)
from broker.upstox.broker import UpstoxBroker
from broker.zerodha.broker import ZerodhaBroker
from config import IST_TZ
from core.audit import AuditTrail
from core.feed_manager import HotStandbyFeedManager
from core.historical.adjustments.corporate_actions import (
    _action_has_effective_adjustment,
    apply_corporate_actions,
)
from core.historical.manager import HistoricalDataManager
from core.historical.quality.checks import resample_ohlcv_rows
from deploy.helpers import _evaluate_quote_freshness, _resolve_execution_grade_broker_sources
from deploy.manager import DeploymentManager
from deploy.risk_context import RiskInputUnavailableError
from execution.oms import OrderManagementSystem
from risk.limits import RiskLimitManager, RiskWatchdog


def _daily_bars(start_d: date, n_days: int, base_price: float = 100.0) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    cur = start_d
    idx = 0
    while len(rows) < n_days:
        if cur.weekday() < 5:
            wave = 6.0 * ((idx % 10) - 4.5) / 4.5
            px = round(base_price + idx * 0.3 + wave, 2)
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


class TestAuditPhase2C01ToH05(unittest.TestCase):
    # ── C-01 / H-03 / H-04: Authoritative broker reads & RiskContext hardening ─

    def test_c01_upstox_and_zerodha_authoritative_reads_fail_closed_and_expose_cached_separately(self) -> None:
        from broker.upstox import auth as up_auth
        from broker.zerodha import auth as zd_auth

        up = UpstoxBroker(access_token="tok-up")
        up._balance = AccountBalance(available_cash=250_000.0, cash=250_000.0, equity=250_000.0)
        up._positions = {"NSE:RELIANCE": BrokerPosition(symbol="RELIANCE", exchange="NSE", quantity=5, average_price=2800.0)}
        up._orders = [BrokerOrder(order_id="ORD-1", request=OrderRequest(symbol="RELIANCE", exchange="NSE", side=OrderSide.BUY, quantity=5))]

        with patch.object(up_auth.auth_manager, "get_valid_token", return_value="tok-up"), \
             patch.object(up_auth.auth_manager, "has_analytics_token", return_value=False), \
             patch.object(up_auth.auth_manager, "invalidate_local", return_value=None), \
             patch.object(
                 up,
                 "_rest_request_json",
                 side_effect=BrokerHttpError(401, "HTTP 401: Unauthorized"),
             ):
            with self.assertRaises(BrokerError):
                up.get_funds()
            with self.assertRaises(BrokerError):
                up.get_positions()
            with self.assertRaises(BrokerError):
                up.get_orders()
            with self.assertRaises(BrokerError):
                up.get_balance()

        cached_funds = up.get_cached_funds()
        self.assertTrue(cached_funds["cached"])
        self.assertFalse(cached_funds["fresh"])
        self.assertEqual(cached_funds["available"], 250_000.0)
        cached_pos = up.get_cached_positions()
        self.assertEqual(cached_pos["source"], "upstox_cache")
        self.assertTrue(cached_pos["cached"])
        self.assertFalse(cached_pos["fresh"])
        self.assertEqual(len(cached_pos["positions"]), 1)

        # Live verification rejects expired token on HTTP 403 and invalidates it
        up.access_token = "stale-tok"
        up._session_verified_at_monotonic = 0.0
        with patch.object(up_auth.auth_manager, "get_valid_token", return_value=None), \
             patch.object(up_auth.auth_manager, "has_analytics_token", return_value=False), \
             patch.object(up_auth.auth_manager, "invalidate_local", return_value=None), \
             patch.object(
                 up,
                 "_rest_request_json",
                 side_effect=BrokerHttpError(403, "HTTP 403: Forbidden"),
             ):
            self.assertFalse(up.is_authenticated(verify_live=True))
            self.assertFalse(up.is_authenticated(verify_live=False))

        # Analytics token alone is never trading-authenticated
        up.access_token = None
        with patch.object(up_auth.auth_manager, "get_valid_token", return_value=None), \
             patch.object(up_auth.auth_manager, "has_analytics_token", return_value=True):
            self.assertFalse(up.is_authenticated(verify_live=False))
            self.assertFalse(up.is_authenticated(verify_live=True))

        # Zerodha parity
        zd = ZerodhaBroker(access_token="tok-zd")
        zd._balance = AccountBalance(available_cash=180_000.0, cash=180_000.0, equity=180_000.0)
        with patch.object(zd_auth.zerodha_auth_manager, "get_valid_token", return_value="tok-zd"), \
             patch.object(zd_auth.zerodha_auth_manager, "invalidate_local", return_value=None), \
             patch.object(
                 zd,
                 "_rest_request_json",
                 side_effect=BrokerHttpError(403, "HTTP 403: TokenException"),
             ):
            with self.assertRaises(BrokerError):
                zd.get_funds()
            with self.assertRaises(BrokerError):
                zd.get_positions()
            with self.assertRaises(BrokerError):
                zd.get_orders()
            with patch.object(zd_auth.zerodha_auth_manager, "get_valid_token", return_value=None), \
                 patch.object(zd, "_probe_profile", return_value=(False, 403, {}, "HTTP 403: TokenException")):
                self.assertFalse(zd.is_authenticated(verify_live=True))
                self.assertFalse(zd.is_authenticated(verify_live=False))
        zd_cached = zd.get_cached_funds()
        self.assertTrue(zd_cached["cached"])
        self.assertFalse(zd_cached["fresh"])

    def test_c01_h03_h04_risk_context_rejects_cached_unauth_and_identity_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hist = HistoricalDataManager(db_path=root / "hist.db", parquet_dir=root / "parquet")
            oms = OrderManagementSystem(db_path=root / "oms.db")
            audit = AuditTrail(db_path=root / "audit.db")
            wd = RiskWatchdog()
            risk = RiskLimitManager(limits_file=root / "risk.json", audit=audit)

            class _FakeAdapter(BrokerBase):
                name = "upstox"
                broker_id = "upstox"
                display_name = "Fake Upstox"
                capabilities = BrokerCapabilities(supports_trading=True, execution_grade_feed=True)

                def __init__(self, *, auth_ok: bool = True, cached_funds: bool = False) -> None:
                    self._connected = True
                    self._auth_ok = auth_ok
                    self._cached_funds = cached_funds
                    self._account_id = "ACC-RIGHT"

                def is_authenticated(self, verify_live: bool = True) -> bool:
                    return self._auth_ok

                def health_check(self, timeout: float = 2.0) -> BrokerHealthSnapshot:
                    return BrokerHealthSnapshot(
                        broker_id=self.broker_id,
                        display_name=self.display_name,
                        stage="active",
                        state=ConnectionState.CONNECTED if self._auth_ok else ConnectionState.EXPIRED,
                        capabilities=self.capabilities,
                        client_id=self._account_id,
                        message="OK" if self._auth_ok else "Expired",
                    )

                def connect(self) -> bool:
                    return self._auth_ok

                def place_order(self, order: OrderRequest) -> Optional[BrokerOrder]:
                    return None

                def cancel_order(self, order_id: str) -> bool:
                    return True

                def get_balance(self) -> AccountBalance:
                    return AccountBalance(available_cash=500_000.0, cash=500_000.0, equity=500_000.0)

                def get_positions(self):
                    return []

                def get_orders(self):
                    return []

                def get_funds(self):
                    return {
                        "available": 500_000.0,
                        "used": 0.0,
                        "cached": self._cached_funds,
                        "fresh": not self._cached_funds,
                        "source": "cached_snapshot" if self._cached_funds else "upstox_live",
                    }

            dm = DeploymentManager(
                db_path=root / "dep.db",
                hist_manager=hist,
                oms=oms,
                risk_mgr=risk,
                audit=audit,
                watchdog=wd,
                broker_resolver=lambda _bid: None,
            )
            rt = {
                "id": "dep-c01-check",
                "name": "C01 Check",
                "exec_mode": "live_auto",
                "status": "RUNNING",
                "exchange": "NSE",
                "spec": {"symbols": ["RELIANCE"], "product": "MIS", "trading_broker": "upstox", "account_id": "ACC-RIGHT"},
                "positions": {},
                "instrument_keys": {},
                "trades": [],
                "realized_pnl": 0.0,
                "stop_event": threading.Event(),
            }

            # H-04: _connected=True MUST NOT override is_authenticated(verify_live=True) == False
            with dm._lock:
                with self.assertRaises(RiskInputUnavailableError) as ctx_unauth:
                    dm._account_risk_context_locked(rt, broker_adapter=_FakeAdapter(auth_ok=False))
                self.assertIn("not authenticated", "; ".join(ctx_unauth.exception.failures).lower())

                # C-01: Cached funds payload flagged cached=True / fresh=False MUST fail closed
                with self.assertRaises(RiskInputUnavailableError) as ctx_cached:
                    dm._account_risk_context_locked(rt, broker_adapter=_FakeAdapter(auth_ok=True, cached_funds=True))
                self.assertIn("cached", "; ".join(ctx_cached.exception.failures).lower())

                # H-03: Broker ID mismatch fails closed
                wrong_broker = _FakeAdapter(auth_ok=True)
                wrong_broker.name = "zerodha"
                wrong_broker.broker_id = "zerodha"
                with self.assertRaises(RiskInputUnavailableError) as ctx_id:
                    dm._account_risk_context_locked(rt, broker_adapter=wrong_broker)
                self.assertIn("mismatch", "; ".join(ctx_id.exception.failures).lower())

                # H-03: Account ID mismatch fails closed
                wrong_acc = _FakeAdapter(auth_ok=True)
                wrong_acc._account_id = "ACC-OTHER"
                with self.assertRaises(RiskInputUnavailableError) as ctx_acc:
                    dm._account_risk_context_locked(rt, broker_adapter=wrong_acc)
                self.assertIn("account", "; ".join(ctx_acc.exception.failures).lower())

                # Clean authoritative verified adapter succeeds
                res = dm._account_risk_context_locked(rt, broker_adapter=_FakeAdapter(auth_ok=True, cached_funds=False))
                self.assertAlmostEqual(res[5], 500_000.0, places=2)

            oms.close_connections()

    # ── C-02: Mandatory quote authentication, trusted source & feed health ───

    def test_c02_quote_provenance_and_registry_fail_closed(self) -> None:
        now_ist = datetime(2026, 6, 15, 10, 0, 0, tzinfo=IST_TZ)
        now_iso = now_ist.isoformat(timespec="seconds")

        # Empty/broken registry never falls back to hardcoded {"upstox", "zerodha"}
        with patch("broker.registry.BrokerRegistry.list_available", side_effect=RuntimeError("registry down")):
            self.assertEqual(_resolve_execution_grade_broker_sources(), set())

        # Valid Upstox quote passes ONLY with authenticated=True, execution_grade=True, matching trusted_source
        ok_q = {
            "ltp": 2850.0,
            "source": "upstox",
            "trusted_source": "upstox",
            "authenticated": True,
            "execution_grade": True,
            "feed_healthy": True,
            "ws_connected": True,
            "session_expired": False,
            "source_timestamp_ist": now_iso,
        }
        res_ok = _evaluate_quote_freshness(ok_q, timeframe="5minute", exec_mode="live_auto", now_ist=now_ist)
        self.assertTrue(res_ok["fresh"], res_ok)

        # Missing authenticated flag or False fails closed
        no_auth = dict(ok_q)
        no_auth.pop("authenticated")
        self.assertFalse(_evaluate_quote_freshness(no_auth, timeframe="5minute", exec_mode="live_auto", now_ist=now_ist)["fresh"])
        bad_auth = dict(ok_q, authenticated=False)
        self.assertFalse(_evaluate_quote_freshness(bad_auth, timeframe="5minute", exec_mode="live_auto", now_ist=now_ist)["fresh"])

        # Missing execution_grade fails closed
        no_grade = dict(ok_q)
        no_grade.pop("execution_grade")
        self.assertFalse(_evaluate_quote_freshness(no_grade, timeframe="5minute", exec_mode="live_auto", now_ist=now_ist)["fresh"])

        # Source spoofing: self-reported source != trusted_source fails closed
        spoofed = dict(ok_q, source="upstox", trusted_source="yfinance")
        chk_spoof = _evaluate_quote_freshness(spoofed, timeframe="5minute", exec_mode="live_auto", now_ist=now_ist)
        self.assertFalse(chk_spoof["fresh"])
        self.assertIn("mismatches", chk_spoof["reason"].lower())

        # Unhealthy feed / disconnected WS / expired session all fail closed
        for bad_patch in ({"feed_healthy": False}, {"ws_connected": False}, {"session_expired": True}):
            bad_q = dict(ok_q, **bad_patch)
            self.assertFalse(_evaluate_quote_freshness(bad_q, timeframe="5minute", exec_mode="live_auto", now_ist=now_ist)["fresh"])

        # HotStandbyFeedManager NEVER promotes yfinance standby quote to execution_grade or authenticated
        with tempfile.TemporaryDirectory() as ftd:
            yf_quote = {
                "symbol": "RELIANCE",
                "exchange": "NSE",
                "ltp": 2850.0,
                "source": "yfinance",
                "authenticated": True,  # attempt to spoof
                "execution_grade": True,
                "source_timestamp_ist": now_iso,
            }
            fm = HotStandbyFeedManager(
                primary_id="yfinance",
                fetchers={"yfinance": lambda _syms: {"NSE:RELIANCE": dict(yf_quote)}},
                watchlist_file=Path(ftd) / "wl.json",
            )
            out = fm.fetch_live_quotes_for(["RELIANCE"], exchange="NSE", provider="yfinance")
            q_out = out["quotes"]["RELIANCE"]
            self.assertEqual(q_out["trusted_source"], "yfinance")
            self.assertFalse(q_out["authenticated"])
            self.assertFalse(q_out["execution_grade"])
            self.assertFalse(_evaluate_quote_freshness(q_out, timeframe="1day", exec_mode="live_auto", now_ist=now_ist)["fresh"])

    # ── C-03: Persistent cross-run final holdout governance ──────────────────

    def test_c03_holdout_governance_blocks_repeat_peeking_unless_reuse_explicit(self) -> None:
        bars = _daily_bars(date(2025, 1, 1), 180)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hist = HistoricalDataManager(db_path=root / "hist.db", parquet_dir=root / "parquet")
            p_eng = PortfolioBacktestEngine(hist_manager=hist, runs_file=root / "runs.json")
            opt = BacktestOptimizer(engine=p_eng)
            gov_file = root / "holdout_gov.json"

            common_kwargs = dict(
                mode="portfolio",
                symbols=["RELIANCE"],
                exchange="NSE",
                strategy="ema_crossover",
                timeframe="1day",
                from_date=bars[0]["trade_date"],
                to_date=bars[-1]["trade_date"],
                validation_mode="three_way_split",
                train_ratio=0.70,
                final_test_pct=0.20,
                param_space=[
                    {"key": "param:fast_period", "min": 5, "max": 8, "step": 3, "type": "int"},
                    {"key": "param:slow_period", "min": 15, "max": 20, "step": 5, "type": "int"},
                ],
                search_method="grid",
                max_trials=4,
                min_trades=0,
                holdout_registry_file=gov_file,
                fetcher=lambda *a, **k: list(bars),
            )

            first = opt.run(**common_kwargs)
            self.assertEqual(first["holdout_governance"]["status"], "SEALED_SINGLE_EVAL")
            self.assertEqual(first["holdout_governance"]["reveal_count"], 1)
            self.assertFalse(first["holdout_governance"]["holdout_compromised"])
            self.assertIsNotNone(first.get("final_test_metrics"))

            # Second run targeting identical final holdout window MUST fail closed by default
            second = opt.run(**common_kwargs)
            self.assertEqual(second["holdout_governance"]["status"], "BLOCKED_ALREADY_REVEALED")
            self.assertTrue(second["holdout_governance"]["holdout_compromised"])
            self.assertIsNone(second.get("final_test_metrics"))

            # Explicit opt-in evaluates holdout again while marking it compromised
            third = opt.run(**common_kwargs, allow_holdout_reuse=True)
            self.assertEqual(third["holdout_governance"]["status"], "REUSED_HOLDOUT_NOT_INDEPENDENT")
            self.assertEqual(third["holdout_governance"]["reveal_count"], 2)
            self.assertTrue(third["holdout_governance"]["holdout_compromised"])
            self.assertIsNotNone(third.get("final_test_metrics"))

            # Persisted registry reflects both reveals
            store = _HoldoutGovernanceStore(gov_file)
            saved = json.loads(gov_file.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 1)
            rec = next(iter(saved.values()))
            self.assertEqual(rec["reveal_count"], 2)
            self.assertIsNotNone(store.get_record(rec["holdout_key"]))

    # ── C-04: True CSCV PBO + Non-Gaussian DSR + honest heuristic naming ──────

    def test_c04_cscv_pbo_and_non_gaussian_dsr(self) -> None:
        dates = [(date(2025, 1, 1) + timedelta(days=i)).isoformat() for i in range(64)]

        # Case A: Trial 0 dominates across EVERY sub-period -> CSCV PBO == 0.0
        dominant_maps = []
        for t in range(4):
            rets = {d: (0.015 if t == 0 else (-0.002 if i % 2 == 0 else 0.001)) for i, d in enumerate(dates)}
            dominant_maps.append(rets)
        res_dom = _compute_cscv_pbo(dominant_maps)
        self.assertIsNotNone(res_dom)
        assert res_dom is not None
        self.assertEqual(res_dom["cscv_slices"], 8)
        self.assertEqual(res_dom["cscv_combinations"], 70)
        self.assertEqual(res_dom["cscv_pbo"], 0.0)

        # Case B: Non-Gaussian DSR penalizes negative skewness & high kurtosis vs Gaussian
        neg_skew_rets = [0.004] * 90 + [-0.045] * 10
        fake_trials = [
            {"trial_id": 1, "is_metrics": {"sharpe_ratio": 1.6, "total_trades": 30}, "oos_metrics": {"sharpe_ratio": 1.3, "total_trades": 15, "score": 1.2}},
            {"trial_id": 2, "is_metrics": {"sharpe_ratio": 1.2, "total_trades": 30}, "oos_metrics": {"sharpe_ratio": 1.4, "total_trades": 15, "score": 1.3}},
            {"trial_id": 3, "is_metrics": {"sharpe_ratio": 0.9, "total_trades": 30}, "oos_metrics": {"sharpe_ratio": 1.1, "total_trades": 15, "score": 1.1}},
            {"trial_id": 4, "is_metrics": {"sharpe_ratio": 0.4, "total_trades": 30}, "oos_metrics": {"sharpe_ratio": 0.5, "total_trades": 15, "score": 0.5}},
        ]
        diag = _compute_multiple_testing_diagnostics(
            trials=fake_trials,
            oos_trials=fake_trials,
            best_trial=fake_trials[0],
            sample_days=100,
            trial_returns={i + 1: m for i, m in enumerate(dominant_maps)},
            best_returns=neg_skew_rets,
        )
        self.assertEqual(diag["dsr_method"], "bailey_lopez_de_prado_non_gaussian")
        self.assertIsNotNone(diag["return_skewness"])
        self.assertLess(diag["return_skewness"], -1.0)
        self.assertGreater(diag["return_excess_kurtosis"], 2.0)
        self.assertLess(diag["deflated_sharpe_ratio"], diag["dsr_gaussian_approx"])
        self.assertIn("oos_rank_degradation", diag)
        self.assertNotIn("pbo_estimate", diag)
        self.assertIsNotNone(diag["cscv_pbo"])

    # ── H-01 & H-02: Demerger semantics & holiday-aware multi-day resampling ──

    def test_h01_demerger_rejects_tax_only_cost_basis_and_uses_economic_retention(self) -> None:
        rows = [
            {"ts_ist": "2026-03-02T09:15:00+05:30", "trade_date": "2026-03-02", "open": 1000.0, "high": 1020.0, "low": 990.0, "close": 1000.0, "volume": 50_000},
            {"ts_ist": "2026-03-04T09:15:00+05:30", "trade_date": "2026-03-04", "open": 750.0, "high": 765.0, "low": 740.0, "close": 755.0, "volume": 60_000},
        ]
        tax_only = {
            "ex_date": "2026-03-04",
            "action_type": "demerger",
            "ratio": 1.0,
            "metadata_json": '{"cost_of_acquisition_pct": 80.0}',
        }
        self.assertFalse(_action_has_effective_adjustment(tax_only))
        with self.assertRaises(ValueError) as ctx:
            apply_corporate_actions(rows, [tax_only], adjustment_mode="split_adjusted")
        self.assertIn("retained_pct", str(ctx.exception))

        econ_act = {
            "ex_date": "2026-03-04",
            "action_type": "demerger",
            "ratio": 1.0,
            "metadata_json": '{"post_demerger_market_value_ratio": 0.75, "cost_of_acquisition_pct": 80.0}',
        }
        self.assertTrue(_action_has_effective_adjustment(econ_act))
        adj = apply_corporate_actions(rows, [econ_act], adjustment_mode="split_adjusted")
        self.assertAlmostEqual(adj[0]["close"], 750.0, places=4)
        self.assertEqual(adj[0]["volume"], 50_000)

    def test_h02_multiday_resampling_respects_nse_holidays_vs_mcx_schedule(self) -> None:
        # 2026-03-02 (Mon) .. 2026-03-06 (Fri): 2026-03-03 is NSE holiday, MCX open!
        rows = [
            {"ts_ist": "2026-03-02T09:15:00+05:30", "trade_date": "2026-03-02", "open": 100, "high": 101, "low": 99, "close": 100.5, "volume": 1000},
            {"ts_ist": "2026-03-03T09:15:00+05:30", "trade_date": "2026-03-03", "open": 100.5, "high": 102, "low": 100, "close": 101.0, "volume": 1000},
            {"ts_ist": "2026-03-04T09:15:00+05:30", "trade_date": "2026-03-04", "open": 101, "high": 103, "low": 100.5, "close": 102.0, "volume": 1000},
            {"ts_ist": "2026-03-05T09:15:00+05:30", "trade_date": "2026-03-05", "open": 102, "high": 104, "low": 101, "close": 103.0, "volume": 1000},
            {"ts_ist": "2026-03-06T09:15:00+05:30", "trade_date": "2026-03-06", "open": 103, "high": 105, "low": 102, "close": 104.0, "volume": 1000},
        ]
        # Exclude 2026-03-03 for NSE realistic sessions
        nse_rows = [r for r in rows if r["trade_date"] != "2026-03-03"]
        nse_3d = resample_ohlcv_rows(nse_rows, "3day", exchange="NSE")
        mcx_3d = resample_ohlcv_rows(rows, "3day", exchange="MCX")
        self.assertEqual(sum(r["volume"] for r in nse_3d), 4000)
        self.assertEqual(sum(r["volume"] for r in mcx_3d), 5000)
        # Across longer contiguous NSE window spanning Republic Day 2026-01-26 (Mon holiday) + Jan 27..29 (Tue..Thu):
        # Consecutive trading days around holiday remain contiguous without blank holiday-hole buckets!
        jan_rows = []
        for d_iso in ("2026-01-22", "2026-01-23", "2026-01-27", "2026-01-28", "2026-01-29", "2026-01-30"):
            jan_rows.append(
                {
                    "ts_ist": f"{d_iso}T09:15:00+05:30",
                    "trade_date": d_iso,
                    "open": 100.0,
                    "high": 105.0,
                    "low": 99.0,
                    "close": 102.0,
                    "volume": 1000,
                }
            )
        nse_jan_3d = resample_ohlcv_rows(jan_rows, "3day", exchange="NSE")
        self.assertEqual(sum(r["volume"] for r in nse_jan_3d), 6000)
        # Every 3-session bucket across 6 consecutive NSE sessions holds <= 3 days, and at least one full 3-session bucket (3000) exists
        self.assertEqual(max(r["volume"] for r in nse_jan_3d), 3000)


if __name__ == "__main__":
    unittest.main()
