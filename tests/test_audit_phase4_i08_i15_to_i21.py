"""
tests/test_audit_phase4_i08_i15_to_i21.py
=========================================
Phase 4 remediation tests covering:
- I-08: Dated statutory charge regimes (pre-Oct 2024 vs Oct 2024-Mar 2026 vs Apr 2026+) & exact sizing buffer
- I-15: Workspace hygiene (unused SDK removal, leftover paper CSV cleanup, doc path fix)
- I-16: Strict contract-type segment binding (FUT/OPT vs EQ) across Backtest, Portfolio, & Deploy
- I-17: Broker reconciliation fail-closed on disconnect, CNC demat holdings isolation, & PAUSED_PROTECTING
- I-18: Real intraday data-quality scoring (missing bars, holes, incomplete sessions, out-of-session bars)
- I-19: Segment session schedule table, pre/post session clipping during resample, & 60m NSE 15:15 expected_bars=15
- I-20: Derivative zero-volume bar blocking (entries & non-expiry exits) with allow override
- I-21: CA jump exemption for derivatives/indices & index zero-volume dataset warning
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from backtest.engine import BacktestEngine
from backtest.portfolio import PortfolioBacktestEngine
from broker.base import (
    AccountBalance,
    BrokerBase,
    BrokerCapabilities,
    BrokerHealthSnapshot,
    BrokerOrder,
    BrokerPosition,
    ConnectionState,
    InstrumentContract,
    OrderRequest,
)
from broker.upstox.broker import UpstoxBroker
from broker.zerodha.broker import ZerodhaBroker
from charges.calculator import (
    ChargesEngine,
    estimate_leg_variable_rate,
    fixed_order_fee_buffer,
    get_statutory_regime,
    infer_segment_and_holding,
)
from config import IST_TZ
from core.audit import AuditTrail
from core.calendar import classify_bar_session, get_session_schedule, session_bounds_minutes
from core.historical.adjustments.corporate_actions import detect_unadjusted_corporate_actions
from core.historical.quality.checks import compute_data_quality_score, resample_ohlcv_rows
from core.intraday_ws_hub import Nifty500IntradayWSHub, _latest_completed_1m_bar_start
from deploy.manager import DeploymentManager
from execution.oms import OrderManagementSystem
from core.preflight import KillSwitchController
from risk.limits import RiskLimitManager


def _make_daily_bars(
    start_str: str,
    closes: List[float],
    *,
    volumes: Optional[List[int]] = None,
) -> List[Dict[str, Any]]:
    start_d = datetime.fromisoformat(start_str).date()
    rows: List[Dict[str, Any]] = []
    cur = start_d
    idx = 0
    while idx < len(closes):
        if cur.weekday() < 5:
            px = float(closes[idx])
            vol = int(volumes[idx]) if volumes is not None else 100_000
            rows.append(
                {
                    "trade_date": cur.isoformat(),
                    "ts_ist": f"{cur.isoformat()}T09:15:00+05:30",
                    "open": px * 0.995,
                    "high": px * 1.01,
                    "low": px * 0.99,
                    "close": px,
                    "volume": vol,
                }
            )
            idx += 1
        cur += timedelta(days=1)
    return rows


def _make_1m_session_bars(day_str: str, *, include_pre_post: bool = False, missing_minutes: int = 0) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if include_pre_post:
        rows.append(
            {
                "trade_date": day_str,
                "ts_ist": f"{day_str}T09:07:00+05:30",
                "open": 100.0,
                "high": 100.5,
                "low": 99.5,
                "close": 100.2,
                "volume": 500,
            }
        )
    base_dt = datetime.fromisoformat(f"{day_str}T09:15:00+05:30")
    total_mins = 375 - max(0, missing_minutes)
    for i in range(total_mins):
        dt = base_dt + timedelta(minutes=i)
        px = 100.0 + (i * 0.01)
        rows.append(
            {
                "trade_date": day_str,
                "ts_ist": dt.isoformat(timespec="seconds"),
                "open": px,
                "high": px + 0.2,
                "low": px - 0.2,
                "close": px + 0.1,
                "volume": 1000,
            }
        )
    if include_pre_post:
        rows.append(
            {
                "trade_date": day_str,
                "ts_ist": f"{day_str}T15:30:00+05:30",
                "open": 104.0,
                "high": 104.2,
                "low": 103.8,
                "close": 104.0,
                "volume": 300,
            }
        )
    return rows


class _ReconStubBroker(BrokerBase):
    name = "upstox"
    display_name = "Upstox Stub"
    capabilities = BrokerCapabilities(supports_trading=True, supports_market_data=True)

    def __init__(self, *, connected: bool = True, positions=None, holdings=None) -> None:
        self._connected = connected
        self._positions = list(positions or [])
        self._holdings = list(holdings or [])

    def connect(self) -> bool:
        return self._connected

    def health_check(self, timeout: float = 3.5) -> BrokerHealthSnapshot:
        return BrokerHealthSnapshot(
            broker_id=self.name,
            display_name=self.display_name,
            stage="active",
            state=ConnectionState.CONNECTED if self._connected else ConnectionState.DISCONNECTED,
            capabilities=self.capabilities,
        )

    def place_order(self, order: OrderRequest) -> Optional[BrokerOrder]:
        return BrokerOrder(order_id="ord-1", request=order)

    def cancel_order(self, order_id: str) -> bool:
        return True

    def get_positions(self) -> List[BrokerPosition]:
        return list(self._positions)

    def get_holdings(self) -> List[BrokerPosition]:
        return list(self._holdings)

    def get_balance(self) -> AccountBalance:
        return AccountBalance(cash=500000.0, available_cash=500000.0)

    def get_orders(self) -> List[BrokerOrder]:
        return []


class Phase4AuditTests(unittest.TestCase):
    # ── I-08: Dated statutory tax regimes & exact sizing buffer ─────────────
    def test_01_i08_statutory_rate_regimes_by_trade_date(self) -> None:
        eng = ChargesEngine()
        # Futures sell STT across regimes:
        # pre-Oct 2024: 0.0125% -> Oct 2024-Mar 2026: 0.02% -> Apr 2026+: 0.05%
        cfg_pre = eng.resolve_config(profile="zerodha", segment="equity_futures", exchange="NFO", as_of_date="2024-06-15")
        cfg_mid = eng.resolve_config(profile="zerodha", segment="equity_futures", exchange="NFO", as_of_date="2025-05-10")
        cfg_2026 = eng.resolve_config(profile="zerodha", segment="equity_futures", exchange="NFO", as_of_date="2026-06-10")
        self.assertAlmostEqual(cfg_pre.stt_sell_pct, 0.000125, places=8)
        self.assertAlmostEqual(cfg_mid.stt_sell_pct, 0.0002, places=8)
        self.assertAlmostEqual(cfg_2026.stt_sell_pct, 0.0005, places=8)
        self.assertAlmostEqual(cfg_pre.exchange_txn_pct, 0.0000188, places=8)
        self.assertAlmostEqual(cfg_mid.exchange_txn_pct, 0.0000173, places=8)

        # Options sell STT: 0.0625% -> 0.10% -> 0.15%
        opt_pre = eng.resolve_config(profile="zerodha", segment="equity_options", exchange="NFO", as_of_date="2024-01-10")
        opt_mid = eng.resolve_config(profile="zerodha", segment="equity_options", exchange="NFO", as_of_date="2025-01-10")
        opt_new = eng.resolve_config(profile="zerodha", segment="equity_options", exchange="NFO", as_of_date="2026-05-01")
        self.assertAlmostEqual(opt_pre.stt_sell_pct, 0.000625, places=8)
        self.assertAlmostEqual(opt_mid.stt_sell_pct, 0.001, places=8)
        self.assertAlmostEqual(opt_new.stt_sell_pct, 0.0015, places=8)
        self.assertEqual(get_statutory_regime("2025-01-10")["id"], "2024_10_to_2026_03")

        # Variable rate & fixed order buffer replace magic +0.001 / *1.2 constants
        buy_rate = estimate_leg_variable_rate("BUY", opt_new)
        self.assertGreater(buy_rate, 0.0)
        self.assertLess(buy_rate, 0.002)
        self.assertAlmostEqual(fixed_order_fee_buffer("BUY", opt_new), 20.0 * 1.18, places=4)

    def test_02_i08_backtest_uses_historical_stt_for_2024_trades(self) -> None:
        bt = BacktestEngine()
        closes = [100.0] * 12 + [120.0] * 8 + [105.0] * 6
        rows = _make_daily_bars("2024-05-01", closes)
        contract_stub = InstrumentContract(
            symbol="NIFTY24MAY22500FUT",
            exchange="NFO",
            segment="FUT",
            lot_size=50,
            tick_size=0.05,
        )
        with patch("core.instruments.instrument_index.get_contract", return_value=contract_stub):
            res = bt.run(
                symbol="NIFTY24MAY22500FUT",
                exchange="NFO",
                strategy="ema_crossover",
                params={"fast_period": 3, "slow_period": 7},
                timeframe="1day",
                from_date="2024-05-01",
                to_date="2024-06-30",
                segment="auto",
                charges_profile="zerodha",
                preload_warmup=False,
                enforce_min_warmup=False,
                fetcher=lambda *_args, **_kwargs: rows,
            )
        self.assertGreaterEqual(res["total_trades"], 1)
        # Verify per-trade dated STT uses pre-Oct 2024 rate (0.0125% = 0.000125) on sell leg, NOT April 2026 (0.05%)
        first_trade = res["trades"][0]
        sell_turnover = float(first_trade["exit_price"]) * int(first_trade["qty"])
        expected_pre_oct2024_stt = sell_turnover * 0.000125
        self.assertAlmostEqual(float(res["charges_breakdown"]["stt"]), expected_pre_oct2024_stt, delta=max(2.0, expected_pre_oct2024_stt * 0.25))

    # ── I-16: Strict Contract-Segment Binding ───────────────────────────────
    def test_03_i16_infer_segment_binds_derivatives_and_rejects_mismatches(self) -> None:
        # Auto-derives derivative segment & NRML/MIS from symbol/exchange
        self.assertEqual(
            infer_segment_and_holding("1day", segment="auto", symbol="NIFTY26JUNFUT", exchange="NFO"),
            ("equity_futures", "NRML"),
        )
        self.assertEqual(
            infer_segment_and_holding("15minute", segment="auto", symbol="NIFTY26JUN24000CE", exchange="NFO"),
            ("equity_options", "MIS"),
        )
        # Rejects cash equity segment on derivative contracts
        with self.assertRaises(ValueError):
            infer_segment_and_holding("1day", segment="equity_delivery", symbol="NIFTY26JUNFUT", exchange="NFO")
        with self.assertRaises(ValueError):
            infer_segment_and_holding("15minute", segment="equity_intraday", symbol="BANKNIFTY26JUN50000PE", exchange="NFO")
        # Rejects FUT/OPT cross-mismatch & EQ with derivative segment
        with self.assertRaises(ValueError):
            infer_segment_and_holding("1day", segment="equity_options", symbol="NIFTY26JUNFUT", exchange="NFO")
        with self.assertRaises(ValueError):
            infer_segment_and_holding("1day", segment="equity_futures", symbol="RELIANCE", exchange="NSE", instrument_type="EQ")

        # BacktestEngine rejects equity segment override on F&O symbol
        bt = BacktestEngine()
        rows = _make_daily_bars("2026-06-01", [100.0 + i for i in range(15)])
        with self.assertRaises(ValueError):
            bt.run(
                symbol="NIFTY26JUNFUT",
                exchange="NFO",
                strategy="ema_crossover",
                params={"fast_period": 3, "slow_period": 5},
                timeframe="1day",
                segment="equity_delivery",
                preload_warmup=False,
                enforce_min_warmup=False,
                fetcher=lambda *_args, **_kwargs: rows,
            )

    # ── I-19: Segment Sessions & Clipping Out-of-Session Ticks ──────────────
    def test_04_i19_session_table_clipping_and_60m_last_bar(self) -> None:
        sched_nse = get_session_schedule("NSE", as_of_date="2026-06-15")
        self.assertEqual((sched_nse.open_time.hour, sched_nse.open_time.minute), (9, 15))
        self.assertEqual((sched_nse.close_time.hour, sched_nse.close_time.minute), (15, 30))
        self.assertEqual(sched_nse.session_minutes, 375)
        self.assertEqual(classify_bar_session("2026-06-15T09:08:00+05:30", "NSE"), "pre_open")
        self.assertEqual(classify_bar_session("2026-06-15T15:29:00+05:30", "NSE"), "regular")
        self.assertEqual(classify_bar_session("2026-06-15T15:30:00+05:30", "NSE"), "post_close")

        raw_1m = _make_1m_session_bars("2026-06-15", include_pre_post=True)
        bars_15m = resample_ohlcv_rows(raw_1m, "15minute", exchange="NSE", clip_to_session=True)
        self.assertEqual(len(bars_15m), 25)
        self.assertEqual(bars_15m[-1]["ts_ist"], "2026-06-15T15:15:00+05:30")
        self.assertTrue(all(b["is_complete"] for b in bars_15m))
        self.assertTrue(all(b["session_tag"] == "regular" for b in bars_15m))

        # NSE 60m final session bar (15:15..15:29) only has 15 minutes in regular session -> complete!
        bars_60m = resample_ohlcv_rows(raw_1m, "60minute", exchange="NSE", drop_incomplete=True, clip_to_session=True)
        self.assertEqual(len(bars_60m), 7)
        self.assertEqual(bars_60m[-1]["ts_ist"], "2026-06-15T15:15:00+05:30")
        self.assertEqual(bars_60m[-1]["expected_bars"], 15)
        self.assertEqual(bars_60m[-1]["bar_count"], 15)
        self.assertTrue(bars_60m[-1]["is_complete"])

        # Intraday WebSocket hub drops pre-open / post-close ticks
        hub = Nifty500IntradayWSHub()
        hub._active = True
        hub._active_date = "2026-06-15"
        with patch(
            "core.intraday_ws_hub._now_ist",
            return_value=datetime.fromisoformat("2026-06-15T10:15:30+05:30"),
        ):
            hub.ingest_ticks(
                "upstox",
                {
                    "RELIANCE": {
                        "ltp": 2500.0,
                        "exchange": "NSE",
                        "source_timestamp_ist": "2026-06-15T09:07:00+05:30",
                    },
                    "TCS": {
                        "ltp": 4000.0,
                        "exchange": "NSE",
                        "source_timestamp_ist": "2026-06-15T10:15:00+05:30",
                    },
                    "INFY": {
                        "ltp": 1500.0,
                        "exchange": "NSE",
                        "source_timestamp_ist": "2026-06-15T15:30:00+05:30",
                    },
                },
            )
        self.assertEqual(hub._ws_ticks_ingested, 1)
        self.assertIn("TCS", hub._forming)
        self.assertNotIn("RELIANCE", hub._forming)
        self.assertNotIn("INFY", hub._forming)
        self.assertIsNotNone(
            _latest_completed_1m_bar_start(datetime.fromisoformat("2026-06-15T15:30:00+05:30"), "NSE")
        )

    # ── I-18: Real Intraday Quality Diagnostics ─────────────────────────────
    def test_05_i18_intraday_quality_detects_gaps_and_out_of_session_bars(self) -> None:
        # Remove 30 minutes at end + include pre/post bars
        bars = _make_1m_session_bars("2026-06-15", include_pre_post=True, missing_minutes=30)
        q = compute_data_quality_score(bars, timeframe="1minute", exchange="NSE", symbol="INFY")
        self.assertEqual(q["pre_session_bars"], 1)
        self.assertEqual(q["post_session_bars"], 1)
        self.assertEqual(q["in_session_bars"], 345)
        self.assertEqual(q["expected_bars_in_sessions"], 375)
        self.assertEqual(q["missing_intraday_bars"], 30)
        self.assertEqual(q["incomplete_sessions"], 1)
        self.assertLess(q["completeness_pct"], 100.0)
        self.assertGreaterEqual(len(q["intraday_gaps"]), 1)
        self.assertLess(q["quality_score"], 95.0)

    # ── I-20 & I-21: Derivative Zero-Vol Block & CA Exemption ───────────────
    def test_06_i20_i21_derivative_zero_vol_block_and_ca_exemptions(self) -> None:
        # I-21: Options & indices bypass >20% equity corporate-action jump flags
        opt_rows = _make_daily_bars("2026-06-01", [100.0, 220.0, 50.0, 140.0])
        opt_alerts = detect_unadjusted_corporate_actions(
            opt_rows,
            [],
            symbol="NIFTY26JUN24000CE",
            exchange="NFO",
            instrument_type="OPTIDX",
        )
        self.assertFalse(opt_alerts["has_unadjusted_discontinuity"])
        self.assertEqual(opt_alerts.get("skipped_reason"), "derivative_or_index")
        idx_alerts = detect_unadjusted_corporate_actions(
            opt_rows,
            [],
            symbol="NIFTY 50",
            exchange="NSE",
        )
        self.assertFalse(idx_alerts["has_unadjusted_discontinuity"])
        self.assertEqual(idx_alerts.get("skipped_reason"), "derivative_or_index")

        # Quality check skips CA jump penalty on options/indices
        q_opt = compute_data_quality_score(opt_rows, timeframe="1day", exchange="NFO", symbol="NIFTY26JUN24000CE")
        self.assertEqual(q_opt["extreme_jump_bars"], 0)

        # I-20: Derivative backtest blocks synthetic zero-volume entry bars by default
        bt = BacktestEngine()
        closes = [100.0] * 8 + [105.0, 110.0, 115.0, 120.0, 118.0, 115.0, 110.0, 108.0, 105.0, 103.0, 101.0, 100.0]
        zero_vols = [0] * len(closes)
        deriv_zero_rows = _make_daily_bars("2026-06-01", closes, volumes=zero_vols)
        contract_stub = InstrumentContract(
            symbol="NIFTY26JUNFUT",
            exchange="NFO",
            segment="FUT",
            lot_size=65,
            tick_size=0.05,
        )
        with patch("core.instruments.instrument_index.get_contract", return_value=contract_stub):
            res_blocked = bt.run(
                symbol="NIFTY26JUNFUT",
                exchange="NFO",
                strategy="ema_crossover",
                params={"fast_period": 2, "slow_period": 4},
                timeframe="1day",
                from_date="2026-06-01",
                to_date="2026-06-30",
                segment="auto",
                preload_warmup=False,
                enforce_min_warmup=False,
                fetcher=lambda *_args, **_kwargs: deriv_zero_rows,
            )
            self.assertEqual(res_blocked["total_trades"], 0)
            self.assertGreater(res_blocked["zero_volume_guards"]["blocked_entries"], 0)

            # Allow override re-enables fills
            res_allowed = bt.run(
                symbol="NIFTY26JUNFUT",
                exchange="NFO",
                strategy="ema_crossover",
                params={"fast_period": 2, "slow_period": 4},
                timeframe="1day",
                from_date="2026-06-01",
                to_date="2026-06-30",
                segment="auto",
                allow_zero_volume_derivative_fills=True,
                preload_warmup=False,
                enforce_min_warmup=False,
                fetcher=lambda *_args, **_kwargs: deriv_zero_rows,
            )
            self.assertGreaterEqual(res_allowed["total_trades"], 1)

            # Portfolio engine also blocks zero-volume derivative fills by default
            pbt = PortfolioBacktestEngine(single_engine=bt)
            p_res = pbt.run(
                symbols=["NIFTY26JUNFUT"],
                exchange="NFO",
                strategy="ema_crossover",
                params={"fast_period": 2, "slow_period": 4},
                timeframe="1day",
                from_date="2026-06-01",
                to_date="2026-06-30",
                mode="portfolio",
                segment="auto",
                contracts={"NIFTY26JUNFUT": {"lot_size": 65, "tick_size": 0.05, "instrument_type": "FUT"}},
                preload_warmup=False,
                enforce_min_warmup=False,
                fetcher=lambda *_args, **_kwargs: deriv_zero_rows,
            )
            self.assertEqual(p_res["total_trades"], 0)

    # ── I-17: Reconciliation Hardening, CNC Holdings & PAUSED_PROTECTING ────
    def test_07_i17_disconnected_fail_closed_cnc_holdings_and_protect_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            audit = AuditTrail(tmp / "audit.db")
            ks = KillSwitchController(state_file=tmp / "ks.json", audit=audit)
            risk = RiskLimitManager(limits_file=tmp / "risk.json", audit=audit, kill_switch=ks)
            oms = OrderManagementSystem(db_path=tmp / "oms.db", audit=audit)

            # Live MIS deployment holding 10 INFY locally, while broker has 25 INFY MIS (mismatch)
            # AND 50 RELIANCE CNC in demat holdings (unrelated demat holding must NOT trigger halt).
            broker = _ReconStubBroker(
                connected=True,
                positions=[BrokerPosition(symbol="INFY", quantity=25, average_price=1500.0, product="MIS")],
                holdings=[BrokerPosition(symbol="RELIANCE", quantity=50, average_price=2800.0, product="CNC")],
            )
            mgr = DeploymentManager(
                db_path=tmp / "deploy.db",
                oms=oms,
                kill_switch=ks,
                risk_mgr=risk,
                audit=audit,
                broker_resolver=lambda _bid: broker,
                require_live_env_lock=False,
            )
            with patch.object(mgr, "_refresh_deploy_ws_scope", return_value=None):
                dep = mgr.deploy(
                    name="MIS Guard Test",
                    exec_mode="live_auto",
                    strategy_id="ema_crossover",
                    symbols=["INFY"],
                    exchange="NSE",
                    timeframe="1day",
                    product="MIS",
                    initial_capital=100000.0,
                    start_worker=False,
                )
            did = dep["deployment"]["id"]
            with mgr._lock:
                mgr._runtime[did]["status"] = "RUNNING"
                mgr._runtime[did]["positions"]["INFY"] = {
                    "qty": 10,
                    "entry_price": 1500.0,
                    "last_price": 1500.0,
                    "highest_price": 1500.0,
                }

            rec = mgr.reconcile_positions(broker_adapter=broker)
            self.assertTrue(rec["ok"])
            self.assertEqual(len(rec["mismatches"]), 1)
            self.assertEqual(rec["mismatches"][0]["symbol"], "INFY")
            self.assertEqual(len(rec["external_holdings"]), 1)
            self.assertEqual(rec["external_holdings"][0]["symbol"], "RELIANCE")
            self.assertEqual(mgr.get_deployment(did)["deployment"]["status"], "PAUSED_PROTECTING")
            self.assertFalse(mgr._runtime[did]["stop_event"].is_set())

            # Disconnected broker check when broker_adapter=None fails closed (ok=False)
            disc_broker = _ReconStubBroker(connected=False)
            mgr._broker_resolver = lambda _bid: disc_broker
            rec_disc = mgr.reconcile_positions()
            self.assertFalse(rec_disc["ok"])
            self.assertTrue(rec_disc["skipped"])

            # Verify UpstoxBroker & ZerodhaBroker implement get_holdings parsing
            u = UpstoxBroker(access_token="tok")
            with patch.object(u, "_resolve_session_token", return_value="tok"), patch.object(
                u,
                "_rest_request_json",
                return_value={"data": [{"tradingsymbol": "TCS", "quantity": 12, "t1_quantity": 3, "average_price": 3900.0, "exchange": "NSE"}]},
            ):
                uh = u.get_holdings()
                self.assertEqual(len(uh), 1)
                self.assertEqual(uh[0].symbol, "TCS")
                self.assertEqual(uh[0].quantity, 15)
                self.assertEqual(uh[0].product, "CNC")

            z = ZerodhaBroker(access_token="tok")
            with patch.object(z, "_resolve_session_token", return_value="tok"), patch.object(
                z,
                "_rest_request_json",
                return_value={"data": [{"tradingsymbol": "SBIN", "quantity": 20, "t1_quantity": 0, "average_price": 800.0, "exchange": "NSE"}]},
            ):
                zh = z.get_holdings()
                self.assertEqual(len(zh), 1)
                self.assertEqual(zh[0].symbol, "SBIN")
                self.assertEqual(zh[0].quantity, 20)
                self.assertEqual(zh[0].product, "CNC")

    # ── I-15: Workspace Hygiene Verification ────────────────────────────────
    def test_08_i15_workspace_hygiene(self) -> None:
        root = Path(__file__).resolve().parent.parent
        pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(pkg["name"], "algodesk")
        self.assertNotIn("@google/genai", pkg.get("dependencies", {}))
        self.assertFalse((root / "public/assets/aistudio/order_book_all_2026-12-09_154758_43918f1a.csv").exists())
        self.assertFalse((root / "public/assets/aistudio/trade_list_all_2026-12-09_154803_da887462.csv").exists())
        arch = (root / "ARCHITECTURE.md").read_text(encoding="utf-8")
        self.assertNotIn("yfinance_adapter.py", arch)


if __name__ == "__main__":
    unittest.main()
