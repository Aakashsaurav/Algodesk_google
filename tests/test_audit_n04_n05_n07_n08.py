from __future__ import annotations

import json
import math
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

from config import config
from backtest.engine import (
    BacktestEngine,
    compute_daily_weekday_summary,
    compute_monthly_returns,
    compute_sharpe_metrics,
)
from backtest.portfolio import PortfolioBacktestEngine
from backtest.risk_rules import (
    initial_stop_price,
    round_fill_price,
    round_stop_price,
    round_target_price,
    round_to_tick,
)
from broker.upstox.broker import UpstoxBroker
from broker.zerodha.broker import ZerodhaBroker
from core.historical import HistoricalDataManager
from core.instruments import InstrumentIndex
from options.payoff import (
    SEBI_2026_FALLBACK_LOT_SIZES,
    analyze_options_strategy,
    black_scholes_greeks,
    build_template_legs,
    resolve_option_lot_size,
)
from backtest.base import BacktestStrategy
from indicators.toolkit import IndicatorToolkit
from screener.base import ParamSpec


def _is_tick_aligned(price: float, tick: float = 0.05) -> bool:
    p = Decimal(str(round(price, 6)))
    t = Decimal(str(tick))
    return (p % t) == Decimal("0")


def _trading_days(start: date, count: int) -> List[date]:
    days: List[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


class _FixedSignalStrategy(BacktestStrategy):
    """Deterministic BacktestStrategy for testing entries/stops/targets/risk-gates cleanly."""

    id = "fixed_signal_test"
    name = "Fixed Signal Test"
    description = "Deterministic test strategy"
    params = [
        ParamSpec(name="entry_idx", label="Entry Bar Index", type="int", default=1, min_val=0, max_val=10000),
        ParamSpec(name="exit_idx", label="Exit Bar Index", type="int", default=-1, min_val=-1, max_val=10000),
        ParamSpec(name="direction", label="Entry Direction", type="str", default="BUY"),
    ]

    def __init__(self) -> None:
        self._entry_idx = 1
        self._exit_idx = -1
        self._direction = "BUY"

    def prepare(
        self,
        candles: List[Dict[str, Any]],
        params: Dict[str, Any],
        toolkit: IndicatorToolkit,
    ) -> None:
        self._entry_idx = int(params.get("entry_idx", 1))
        self._exit_idx = int(params.get("exit_idx", -1))
        self._direction = str(params.get("direction", "BUY")).upper()

    def signal_at(self, index: int, bar: Dict[str, Any]):
        return (index == self._entry_idx and self._direction == "BUY", index == self._exit_idx)

    def signal_direction_at(self, index: int, bar: Dict[str, Any]):
        entry = self._direction if index == self._entry_idx else None
        return (entry, index == self._exit_idx)


class _RegistryShim:
    def __init__(self, strat: BacktestStrategy) -> None:
        self._strat = strat

    def get(self, name: str):
        return self._strat

    def create(self, name: str):
        return self._strat

    def list_specs(self):
        return []


def _make_fetcher(bars_by_symbol: Dict[str, List[Dict[str, Any]]]):
    def _fetch(symbol, *args, **kwargs):
        return list(bars_by_symbol.get(str(symbol).upper(), []))

    return _fetch


class TestAuditN04TickAlignment(unittest.TestCase):
    """N-04: All backtest fills, stops, and targets are aligned to instrument tick size against the trader."""

    def test_tick_rounding_helpers_against_trader(self) -> None:
        # Audit-reported unaligned levels: 1213.68, 1162.38, 1353.98 on 0.05 tick
        self.assertEqual(round_to_tick(1213.68, 0.05, "floor"), 1213.65)
        self.assertEqual(round_to_tick(1213.68, 0.05, "ceil"), 1213.70)

        # Stops round against trader: LONG floor (worse exit), SHORT ceil (worse exit)
        self.assertEqual(round_stop_price(1213.68, "LONG", 0.05), 1213.65)
        self.assertEqual(round_stop_price(1213.68, "SHORT", 0.05), 1213.70)

        # Targets round to less favourable tick: LONG floor (less profit), SHORT ceil (less profit)
        self.assertEqual(round_target_price(1353.98, "LONG", 0.05), 1353.95)
        self.assertEqual(round_target_price(1162.38, "SHORT", 0.05), 1162.40)

        # Fills round against trader: BUY ceil, SELL floor
        self.assertEqual(round_fill_price(1213.68, "BUY", 0.05), 1213.70)
        self.assertEqual(round_fill_price(1213.68, "SELL", 0.05), 1213.65)

        # initial_stop_price(entry_price, is_short, sl_pct, tick_size=0.05) aligns to 0.05
        sl_long = initial_stop_price(1277.56, False, 5.0, tick_size=0.05)  # raw 1213.682 -> 1213.65
        sl_short = initial_stop_price(1155.88, True, 5.0, tick_size=0.05)  # raw 1213.674 -> 1213.70
        self.assertEqual(sl_long, 1213.65)
        self.assertEqual(sl_short, 1213.70)

    def test_single_and_portfolio_engine_trades_are_tick_aligned(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "hist.db"
            runs_file = Path(td) / "runs.json"
            hist = HistoricalDataManager(db_path=db_path)

            # Construct bars where entry=1277.55, 5% SL=1213.6725 -> must exit at 1213.65 (LONG)
            # and a second symbol hitting 6% TP from 1277.35 -> raw 1353.991 -> must exit at 1353.95
            days = _trading_days(date(2026, 1, 5), 20)
            sl_bars = []
            tp_bars = []
            for idx, d in enumerate(days):
                ts = f"{d.isoformat()}T09:15:00+05:30"
                if idx == 2:
                    # Entry bar open=1277.55
                    sl_bars.append({"ts_ist": ts, "trade_date": d.isoformat(), "open": 1277.55, "high": 1280.0, "low": 1270.0, "close": 1275.0, "volume": 100000})
                    tp_bars.append({"ts_ist": ts, "trade_date": d.isoformat(), "open": 1277.35, "high": 1280.0, "low": 1270.0, "close": 1278.0, "volume": 100000})
                elif idx == 4:
                    # Stop hit on SLSTOCK (low breaches 1213.65); TP hit on TPSTOCK (high breaches 1353.95)
                    sl_bars.append({"ts_ist": ts, "trade_date": d.isoformat(), "open": 1260.0, "high": 1265.0, "low": 1200.0, "close": 1210.0, "volume": 100000})
                    tp_bars.append({"ts_ist": ts, "trade_date": d.isoformat(), "open": 1290.0, "high": 1370.0, "low": 1285.0, "close": 1360.0, "volume": 100000})
                else:
                    sl_bars.append({"ts_ist": ts, "trade_date": d.isoformat(), "open": 1275.0, "high": 1280.0, "low": 1270.0, "close": 1275.0, "volume": 100000})
                    tp_bars.append({"ts_ist": ts, "trade_date": d.isoformat(), "open": 1275.0, "high": 1280.0, "low": 1270.0, "close": 1275.0, "volume": 100000})

            fetcher = _make_fetcher({"SLSTOCK": sl_bars, "TPSTOCK": tp_bars})
            reg = _RegistryShim(_FixedSignalStrategy())
            single = BacktestEngine(hist_manager=hist, registry=reg)
            port = PortfolioBacktestEngine(hist_manager=hist, registry=reg, single_engine=single, runs_file=runs_file)

            # Single engine check
            res_sl = single.run(
                symbol="SLSTOCK",
                exchange="NSE",
                timeframe="1day",
                strategy="fixed_signal_test",
                params={"entry_idx": 1, "direction": "BUY"},
                from_date=days[0].isoformat(),
                to_date=days[-1].isoformat(),
                initial_capital=500000.0,
                stop_loss_pct=5.0,
                take_profit_pct=15.0,
                charges_profile="zero",
                slippage_bps=0.0,
                spread_bps=0.0,
                adjustment_mode="raw",
                fetcher=fetcher,
            )
            self.assertGreaterEqual(len(res_sl["trades"]), 1)
            for tr in res_sl["trades"]:
                self.assertTrue(_is_tick_aligned(tr["entry_price"], 0.05), f"Entry not tick-aligned: {tr['entry_price']}")
                self.assertTrue(_is_tick_aligned(tr["exit_price"], 0.05), f"Exit not tick-aligned: {tr['exit_price']}")
            self.assertEqual(res_sl["trades"][0]["exit_price"], 1213.65)

            # Portfolio engine check (both SL and TP)
            res_port = port.run(
                mode="portfolio",
                symbols=["SLSTOCK", "TPSTOCK"],
                exchange="NSE",
                timeframe="1day",
                strategy="fixed_signal_test",
                params={"entry_idx": 1, "direction": "BUY"},
                from_date=days[0].isoformat(),
                to_date=days[-1].isoformat(),
                initial_capital=500000.0,
                capital_per_trade=200000.0,
                stop_loss_pct=5.0,
                take_profit_pct=6.0,
                charges_profile="zero",
                slippage_bps=0.0,
                spread_bps=0.0,
                adjustment_mode="raw",
                apply_live_risk_limits=False,
                fetcher=fetcher,
            )
            self.assertGreaterEqual(len(res_port["trades"]), 2)
            by_sym = {t["symbol"]: t for t in res_port["trades"]}
            for sym, tr in by_sym.items():
                self.assertTrue(_is_tick_aligned(tr["entry_price"], 0.05), f"{sym} entry unaligned: {tr['entry_price']}")
                self.assertTrue(_is_tick_aligned(tr["exit_price"], 0.05), f"{sym} exit unaligned: {tr['exit_price']}")
            self.assertEqual(by_sym["SLSTOCK"]["exit_price"], 1213.65)
            self.assertEqual(by_sym["TPSTOCK"]["exit_price"], 1353.95)


class TestAuditN05PortfolioEngine(unittest.TestCase):
    """N-05: Live portfolio risk gate, full manifest params_hash, Sharpe guard + 6.5% Rf, futures margin, fail-closed lot size."""

    def test_portfolio_risk_gate_blocks_exposure_and_engages_daily_loss_kill_switch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hist = HistoricalDataManager(db_path=Path(td) / "hist.db")
            days = _trading_days(date(2026, 2, 2), 20)
            bars_map: Dict[str, List[Dict[str, Any]]] = {}
            for sym in ("AAA", "BBB", "CCC"):
                bars = []
                for idx, d in enumerate(days):
                    ts = f"{d.isoformat()}T09:15:00+05:30"
                    # Crash 12% on day 4 to breach daily loss limit
                    px = 100.0 if idx < 4 else 88.0
                    bars.append({
                        "ts_ist": ts,
                        "trade_date": d.isoformat(),
                        "open": px,
                        "high": px * 1.01,
                        "low": px * 0.99,
                        "close": px,
                        "volume": 500000,
                    })
                bars_map[sym] = bars

            fetcher = _make_fetcher(bars_map)
            reg = _RegistryShim(_FixedSignalStrategy())
            single = BacktestEngine(hist_manager=hist, registry=reg)
            port = PortfolioBacktestEngine(hist_manager=hist, registry=reg, single_engine=single, runs_file=Path(td) / "runs.json")

            res = port.run(
                mode="portfolio",
                symbols=["AAA", "BBB", "CCC"],
                exchange="NSE",
                timeframe="1day",
                strategy="fixed_signal_test",
                params={"entry_idx": 1, "direction": "BUY"},
                from_date=days[0].isoformat(),
                to_date=days[-1].isoformat(),
                initial_capital=500000.0,
                capital_per_trade=200000.0,
                max_open_positions=5,
                stop_loss_pct=25.0,
                take_profit_pct=25.0,
                charges_profile="zero",
                slippage_bps=0.0,
                spread_bps=0.0,
                adjustment_mode="raw",
                fetcher=fetcher,
                risk_limits={
                    "max_open_positions": 2,
                    "max_capital_per_trade_pct": 20.0,
                    "max_gross_exposure_inr": 150000.0,
                    "max_daily_loss_inr": 5000.0,
                    "auto_engage_kill_switch": True,
                },
            )
            gate = res["risk_gate"]
            self.assertTrue(gate["enabled"])
            # Gross exposure cap (150k) with 100k per-trade cap (20% of 500k) allows 1 full trade and blocks or caps others
            self.assertGreater(gate["total_rejected"], 0)
            # Day 4 12% drop on ~100k position = ~12k loss > 5k daily limit -> kill switch flattens position
            self.assertTrue(gate["kill_switch_triggered"])
            self.assertTrue(any(t["exit_reason"] == "RISK_DAILY_LOSS_KILL_SWITCH" for t in res["trades"]))

    def test_params_hash_changes_on_stops_charges_slippage_and_risk_limits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hist = HistoricalDataManager(db_path=Path(td) / "hist.db")
            days = _trading_days(date(2026, 3, 2), 20)
            bars = [
                {
                    "ts_ist": f"{d.isoformat()}T09:15:00+05:30",
                    "trade_date": d.isoformat(),
                    "open": 100.0 + i,
                    "high": 102.0 + i,
                    "low": 99.0 + i,
                    "close": 101.0 + i,
                    "volume": 200000,
                }
                for i, d in enumerate(days)
            ]
            fetcher = _make_fetcher({"HASHCO": bars})
            reg = _RegistryShim(_FixedSignalStrategy())
            single = BacktestEngine(hist_manager=hist, registry=reg)
            port = PortfolioBacktestEngine(hist_manager=hist, registry=reg, single_engine=single, runs_file=Path(td) / "runs.json")

            base_kwargs = dict(
                mode="portfolio",
                symbols=["HASHCO"],
                exchange="NSE",
                timeframe="1day",
                strategy="fixed_signal_test",
                params={"entry_idx": 1, "direction": "BUY"},
                from_date=days[0].isoformat(),
                to_date=days[-1].isoformat(),
                initial_capital=500000.0,
                stop_loss_pct=2.0,
                take_profit_pct=4.0,
                charges_profile="zerodha",
                slippage_bps=5.0,
                adjustment_mode="raw",
                apply_live_risk_limits=False,
                fetcher=fetcher,
            )
            r0 = port.run(**base_kwargs)
            r0_repeat = port.run(**base_kwargs)
            self.assertEqual(r0["params_hash"], r0_repeat["params_hash"])

            r_sl = port.run(**{**base_kwargs, "stop_loss_pct": 5.0})
            r_chg = port.run(**{**base_kwargs, "charges_profile": "upstox"})
            r_slip = port.run(**{**base_kwargs, "slippage_bps": 15.0})
            r_risk = port.run(**{**base_kwargs, "risk_limits": {"max_daily_loss_inr": 10000.0}})

            hashes = {r0["params_hash"], r_sl["params_hash"], r_chg["params_hash"], r_slip["params_hash"], r_risk["params_hash"]}
            self.assertEqual(len(hashes), 5, "params_hash must distinguish SL, charges, slippage, and risk_limits")

    def test_sharpe_min_sample_guard_and_canonical_risk_free_rate(self) -> None:
        start = date(2026, 1, 5)
        days_65 = _trading_days(start, 65)
        eq = 500000.0
        curve = []
        pattern = [0.006, -0.002, 0.005, 0.001, -0.003, 0.007, 0.002, -0.001]
        for i, d in enumerate(days_65):
            eq *= 1.0 + pattern[i % len(pattern)]
            curve.append({"date": d.isoformat(), "equity": eq})

        # < 60 days suppressed (C-10)
        short_m = compute_sharpe_metrics(curve[:20], initial_capital=500000.0, timeframe="1day", exchange="NSE")
        self.assertIsNone(short_m["sharpe_ratio"])
        self.assertTrue(short_m["sharpe_suppressed"])
        self.assertIn("60", short_m["sharpe_warning"])

        # >= 60 days computed using canonical 6.5% risk-free rate
        rf65 = compute_sharpe_metrics(curve, initial_capital=500000.0, timeframe="1day", exchange="NSE")
        rf0 = compute_sharpe_metrics(curve, initial_capital=500000.0, timeframe="1day", exchange="NSE", risk_free_rate_pct=0.0)
        self.assertEqual(rf65["risk_free_rate_pct"], config.RISK_FREE_RATE_PCT)
        self.assertFalse(rf65["sharpe_suppressed"])
        self.assertIsNotNone(rf65["sharpe_ratio"])
        self.assertLess(rf65["sharpe_ratio"], rf0["sharpe_ratio"])

    def test_futures_margin_sizing_and_fail_closed_missing_lot_size(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hist = HistoricalDataManager(db_path=Path(td) / "hist.db")
            days = _trading_days(date(2026, 4, 1), 20)
            # NIFTY futures trading near 24,000 -> 1 lot (65) notional = ₹15,60,000 (> ₹5,00,000 capital)
            # With 15% margin, required margin = ₹2,34,000 (fits easily in ₹5,00,000 capital!)
            bars = [
                {
                    "ts_ist": f"{d.isoformat()}T09:15:00+05:30",
                    "trade_date": d.isoformat(),
                    "open": 24000.0 + i * 50.0,
                    "high": 24050.0 + i * 50.0,
                    "low": 23950.0 + i * 50.0,
                    "close": 24020.0 + i * 50.0,
                    "volume": 500000,
                }
                for i, d in enumerate(days)
            ]
            fetcher = _make_fetcher({"NIFTY26APR_FUT": bars})
            reg = _RegistryShim(_FixedSignalStrategy())
            single = BacktestEngine(hist_manager=hist, registry=reg)
            port = PortfolioBacktestEngine(hist_manager=hist, registry=reg, single_engine=single, runs_file=Path(td) / "runs.json")

            # 1) Missing lot_size for NFO derivative must fail closed (never fall back to 1)
            with self.assertRaises(ValueError) as ctx:
                port.run(
                    mode="portfolio",
                    symbols=["NIFTY26APR_FUT"],
                    exchange="NFO",
                    timeframe="1day",
                    strategy="fixed_signal_test",
                    params={"entry_idx": 1, "direction": "BUY"},
                    from_date=days[0].isoformat(),
                    to_date=days[-1].isoformat(),
                    initial_capital=500000.0,
                    segment="equity_futures",
                    charges_profile="zero",
                    adjustment_mode="raw",
                    apply_live_risk_limits=False,
                    fetcher=fetcher,
                )
            self.assertIn("lot_size", str(ctx.exception).lower())

            # 2) With explicit contract spec (lot_size=65), futures margin (15%) allows taking 1 lot on ₹3L per-trade budget
            res = port.run(
                mode="portfolio",
                allocation_mode="fixed_capital",
                symbols=["NIFTY26APR_FUT"],
                exchange="NFO",
                timeframe="1day",
                strategy="fixed_signal_test",
                params={"entry_idx": 1, "direction": "BUY"},
                from_date=days[0].isoformat(),
                to_date=days[-1].isoformat(),
                initial_capital=500000.0,
                capital_per_trade=300000.0,
                segment="equity_futures",
                futures_margin_pct=15.0,
                contracts={"NIFTY26APR_FUT": {"lot_size": 65, "tick_size": 0.05, "instrument_type": "FUT"}},
                charges_profile="zero",
                slippage_bps=0.0,
                spread_bps=0.0,
                stop_loss_pct=10.0,
                take_profit_pct=10.0,
                adjustment_mode="raw",
                apply_live_risk_limits=False,
                fetcher=fetcher,
            )
            self.assertEqual(len(res["trades"]), 1)
            self.assertEqual(res["trades"][0]["qty"], 65)
            self.assertGreater(res["net_pnl"], 0.0)


class TestAuditN07OptionsBuilder(unittest.TestCase):
    """N-07: Live option chain, forward-adjusted BSM (r=6.5%, q), broker SPAN margin, dynamic master lot sizes."""

    def test_forward_adjusted_bsm_uses_canonical_rate_and_dividend_yield(self) -> None:
        g_no_div = black_scholes_greeks(spot=24200.0, strike=24200.0, days_to_expiry=30.0, iv_pct=15.0, option_type="CE", dividend_yield_pct=0.0)
        g_with_div = black_scholes_greeks(spot=24200.0, strike=24200.0, days_to_expiry=30.0, iv_pct=15.0, option_type="CE", dividend_yield_pct=1.2)
        self.assertEqual(g_no_div["risk_free_rate_pct"], config.RISK_FREE_RATE_PCT)
        # Positive dividend yield reduces forward price & ATM call value
        self.assertLess(g_with_div["forward_price"], g_no_div["forward_price"])
        self.assertLess(g_with_div["price"], g_no_div["price"])

        # Explicit futures forward price overrides spot carry
        g_fwd = black_scholes_greeks(spot=24200.0, strike=24200.0, days_to_expiry=30.0, iv_pct=15.0, option_type="CE", forward_price=24400.0)
        self.assertEqual(g_fwd["forward_price"], 24400.0)
        self.assertGreater(g_fwd["price"], g_no_div["price"])

    def test_dynamic_lot_size_from_instrument_master_and_sebi_2026_fallbacks(self) -> None:
        # Fallback lot sizes must never use legacy NIFTY=75
        self.assertEqual(SEBI_2026_FALLBACK_LOT_SIZES["NIFTY"], 65)
        self.assertEqual(SEBI_2026_FALLBACK_LOT_SIZES["BANKNIFTY"], 30)

        with tempfile.TemporaryDirectory() as td:
            idx = InstrumentIndex(db_path=Path(td) / "inst.db")
            with idx._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO instruments (
                        broker_id, exchange, segment, trading_symbol, asset_symbol, name,
                        instrument_type, instrument_key, instrument_token, expiry, strike, lot_size, tick_size, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "upstox",
                        "NFO",
                        "NSE_FO",
                        "NIFTY26APR24200CE",
                        "NIFTY",
                        "NIFTY",
                        "CE",
                        "NSE_FO|99901",
                        "99901",
                        "2026-04-30",
                        24200.0,
                        65,
                        0.05,
                        "2026-04-01T09:15:00+05:30",
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO instruments (
                        broker_id, exchange, segment, trading_symbol, asset_symbol, name,
                        instrument_type, instrument_key, instrument_token, expiry, strike, lot_size, tick_size, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "upstox",
                        "NFO",
                        "NSE_FO",
                        "BANKNIFTY26APR51500PE",
                        "BANKNIFTY",
                        "BANKNIFTY",
                        "PE",
                        "NSE_FO|99902",
                        "99902",
                        "2026-04-30",
                        51500.0,
                        35,
                        0.05,
                        "2026-04-01T09:15:00+05:30",
                    ),
                )
                conn.commit()

            with patch("core.instruments.instrument_index", idx):
                nifty_meta = resolve_option_lot_size("NIFTY", expiry="2026-04-30")
                bnf_meta = resolve_option_lot_size("BANKNIFTY", expiry="2026-04-30")
                finnifty_meta = resolve_option_lot_size("FINNIFTY", expiry="2026-04-30")

            self.assertEqual(nifty_meta["lot_size"], 65)
            self.assertEqual(nifty_meta["lot_size_source"], "instrument_master")
            self.assertEqual(bnf_meta["lot_size"], 35)
            self.assertEqual(bnf_meta["lot_size_source"], "instrument_master")
            self.assertEqual(finnifty_meta["lot_size"], 60)
            self.assertEqual(finnifty_meta["lot_size_source"], "sebi_2026_fallback")

    def test_live_chain_and_broker_span_margin_vs_fallback_labeling(self) -> None:
        live_chain = [
            {"strike": 23700, "option_type": "PE", "ltp": 32.5, "iv_pct": 14.5, "instrument_key": "NSE_FO|1", "trading_symbol": "NIFTY26APR23700PE"},
            {"strike": 24000, "option_type": "PE", "ltp": 98.0, "iv_pct": 13.8, "instrument_key": "NSE_FO|2", "trading_symbol": "NIFTY26APR24000PE"},
            {"strike": 24400, "option_type": "CE", "ltp": 112.0, "iv_pct": 13.5, "instrument_key": "NSE_FO|3", "trading_symbol": "NIFTY26APR24400CE"},
            {"strike": 24700, "option_type": "CE", "ltp": 41.0, "iv_pct": 14.0, "instrument_key": "NSE_FO|4", "trading_symbol": "NIFTY26APR24700CE"},
        ]
        legs_live = build_template_legs(
            "iron_condor",
            spot=24200.0,
            step=100.0,
            lot_size=65,
            dte_days=7.0,
            iv_pct=15.0,
            underlying="NIFTY",
            live_chain=live_chain,
        )
        self.assertTrue(all(lg["pricing_source"] == "live_chain" for lg in legs_live))

        res_live = analyze_options_strategy(
            spot=24200.0,
            legs=legs_live,
            dte_days=7.0,
            underlying="NIFTY",
            broker_margin={
                "broker": "upstox",
                "total_margin": 42150.0,
                "final_margin": 38900.0,
                "span_margin": 29500.0,
                "exposure_margin": 12650.0,
            },
        )
        self.assertEqual(res_live["pricing_source"], "live_chain")
        self.assertIsNone(res_live["pricing_warning"])
        self.assertEqual(res_live["margin_source"], "broker_span_api")
        self.assertIsNone(res_live["margin_warning"])
        self.assertEqual(res_live["estimated_margin_inr"], 42150.0)
        self.assertEqual(res_live["span_margin_inr"], 29500.0)
        self.assertEqual(res_live["exposure_margin_inr"], 12650.0)

        # Fallback without live chain or broker margin must explicitly warn
        legs_fallback = build_template_legs("iron_condor", spot=24200.0, step=100.0, lot_size=65, dte_days=7.0, underlying="NIFTY")
        res_fb = analyze_options_strategy(spot=24200.0, legs=legs_fallback, dte_days=7.0, underlying="NIFTY")
        self.assertEqual(res_fb["pricing_source"], "theoretical_bsm_fallback")
        self.assertIsNotNone(res_fb["pricing_warning"])
        self.assertEqual(res_fb["margin_source"], "estimated_heuristic")
        self.assertIn("heuristic", res_fb["margin_warning"].lower())

    def test_broker_option_chain_and_margin_adapters(self) -> None:
        up = UpstoxBroker(access_token="tok")
        mock_chain_payload = {
            "status": "success",
            "data": [
                {
                    "expiry": "2026-04-30",
                    "strike_price": 24200,
                    "underlying_spot_price": 24215.5,
                    "call_options": {
                        "instrument_key": "NSE_FO|111",
                        "market_data": {"ltp": 145.5, "bid_price": 145.0, "ask_price": 146.0, "oi": 250000, "volume": 12000},
                        "option_greeks": {"iv": 14.2, "delta": 0.52, "gamma": 0.0011, "theta": -14.2, "vega": 8.4},
                    },
                    "put_options": {
                        "instrument_key": "NSE_FO|112",
                        "market_data": {"ltp": 131.0, "bid_price": 130.5, "ask_price": 131.5, "oi": 210000, "volume": 11000},
                        "option_greeks": {"iv": 14.5, "delta": -0.48, "gamma": 0.0011, "theta": -13.9, "vega": 8.3},
                    },
                }
            ],
        }
        with patch.object(up, "_rest_request_json", return_value=mock_chain_payload):
            chain_res = up.get_option_chain("NSE_INDEX|Nifty 50", "2026-04-30")
        self.assertIsInstance(chain_res, list)
        self.assertEqual(len(chain_res), 1)
        self.assertEqual(chain_res[0]["underlying_spot"], 24215.5)
        self.assertEqual(chain_res[0]["CE"]["ltp"], 145.5)
        self.assertEqual(chain_res[0]["PE"]["ltp"], 131.0)

        mock_up_margin = {
            "status": "success",
            "data": {
                "required_margin": 44200.0,
                "final_margin": 40100.0,
                "margins": [{"span_margin": 31000.0, "exposure_margin": 13200.0}],
            },
        }
        with patch.object(up, "_rest_request_json", return_value=mock_up_margin):
            up_m = up.calculate_margin([{"instrument_key": "NSE_FO|111", "quantity": 65, "side": "SELL"}])
        self.assertIsNotNone(up_m)
        self.assertEqual(up_m["source"], "broker_span_api")
        self.assertEqual(up_m["total_margin"], 44200.0)
        self.assertEqual(up_m["span_margin"], 31000.0)
        self.assertEqual(up_m["exposure_margin"], 13200.0)

        zd = ZerodhaBroker(access_token="t")
        mock_zd_margin = {
            "status": "success",
            "data": {
                "initial": {"span": 28000.0, "exposure": 11000.0, "total": 39000.0},
                "final": {"span": 26000.0, "exposure": 10000.0, "total": 36000.0},
            },
        }
        with patch.object(zd, "_rest_request_json", return_value=mock_zd_margin):
            zd_m = zd.calculate_margin([{"exchange": "NFO", "tradingsymbol": "NIFTY26APR24200CE", "side": "SELL", "quantity": 65}])
        self.assertIsNotNone(zd_m)
        self.assertEqual(zd_m["source"], "broker_span_api")
        self.assertEqual(zd_m["total_margin"], 39000.0)
        self.assertEqual(zd_m["final_margin"], 36000.0)
        self.assertEqual(zd_m["span_margin"], 26000.0)


class TestAuditN08ServerSideAnalyticsParity(unittest.TestCase):
    """N-08: Equity-based monthly & IST weekday analytics on server; Discover and Results screens match identically."""

    def test_monthly_and_weekday_returns_use_portfolio_equity_and_preserve_multi_year_keys(self) -> None:
        # 5L portfolio with 1L per trade: -3% trade return on 1L = -3,000 INR = -0.6% portfolio return (NOT -3%!)
        raw_curve = [
            {"date": "2025-10-06T15:15:00+05:30", "equity": 500000.0},  # Mon
            {"date": "2025-10-07T15:15:00+05:30", "equity": 497000.0},  # Tue (-0.6%)
            {"date": "2026-10-05T15:15:00+05:30", "equity": 497000.0},  # Mon (next year same month!)
            {"date": "2026-10-06T15:15:00+05:30", "equity": 506940.0},  # Tue (+2.0%)
        ]
        trades = [
            {"exit_date": "2025-10-07", "pnl": -3000.0, "gross_pnl": -3000.0, "return_pct": -3.0},
            {"exit_date": "2026-10-06", "pnl": 9940.0, "gross_pnl": 9940.0, "return_pct": 9.94},
        ]
        monthly = compute_monthly_returns(raw_curve, initial_capital=500000.0, trades=trades)
        # Years must NOT collapse: 2025-10 and 2026-10 are distinct keys
        keys = [m["month_key"] for m in monthly]
        self.assertEqual(keys, ["2025-10", "2026-10"])
        self.assertAlmostEqual(monthly[0]["return_pct"], -0.6, places=2)
        self.assertAlmostEqual(monthly[1]["return_pct"], 2.0, places=2)

        # IST daily weekday summary uses portfolio equity daily returns, not per-trade return_pct
        wd = {row["day"]: row for row in compute_daily_weekday_summary(raw_curve, initial_capital=500000.0)}
        # Tuesday had -0.6% and +2.0% -> avg = +0.70% (not (-3% + 9.94%)/2 = +3.47%!)
        self.assertEqual(wd["Tuesday"]["count"], 2)
        self.assertAlmostEqual(wd["Tuesday"]["avg"], 0.70, places=2)
        self.assertAlmostEqual(wd["Tuesday"]["max_profit"], 2.0, places=2)
        self.assertAlmostEqual(wd["Tuesday"]["max_loss"], -0.6, places=2)

    def test_frontend_contract_discover_and_results_share_server_presenter(self) -> None:
        root = Path(__file__).resolve().parents[1]
        results_src = (root / "src" / "components" / "streak" / "BacktestResultsView.tsx").read_text(encoding="utf-8")
        discover_src = (root / "src" / "components" / "streak" / "DiscoverStrategiesView.tsx").read_text(encoding="utf-8")

        # Client-side computeTradeAnalytics and UTC weekday math must be completely removed
        self.assertNotIn("computeTradeAnalytics", results_src)
        self.assertNotIn("computeTradeAnalytics", discover_src)
        self.assertNotIn("getUTCDay", results_src)
        self.assertNotIn("getUTCDay", discover_src)

        # Both views must consume the exact same server-metric presenter selectBacktestViewMetrics
        self.assertIn("export function selectBacktestViewMetrics", results_src)
        self.assertIn("selectBacktestViewMetrics", discover_src)
        # Monthly rendering must key by monthKey (YYYY-MM), never collapsing across years
        self.assertIn("m.monthKey", results_src)
        self.assertIn("m.monthKey", discover_src)


if __name__ == "__main__":
    unittest.main()
