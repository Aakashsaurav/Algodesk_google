"""
tests/test_gate_a_ca_charges_repro_metrics.py
=============================================
Gate A.4 — Corporate-Action Parity Tests (split / bonus / multi-event mid-window)
Gate A.5 — Charges vs Independent Broker Calculator (25 sample trades x 4 segments x 2 brokers = 200 trades)
Gate A.6 — Reproducibility (byte-identical canonical JSON excluding wall-clock fields)
Gate A.7 — Independent Metrics Verification (every single UI metric cross-checked independently)
"""

from __future__ import annotations

import json
import math
import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backtest.engine import BacktestEngine
from backtest.metrics import (
    compute_canonical_backtest_metrics,
    compute_daily_weekday_summary,
    compute_drawdown_stats,
    compute_monthly_returns,
    compute_sharpe_metrics,
    compute_trade_summary_stats,
    downsample_curve_preserving_extrema,
)
from backtest.portfolio import PortfolioBacktestEngine
from charges.calculator import ChargesEngine, PRESET_SCHEDULES, VALID_SEGMENTS
from core.historical import HistoricalDataManager
from screener.engine import ScreenerEngine


def _weekdays(start: date, count: int) -> List[date]:
    out: List[date] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def _build_pre_adjusted_trend_bars(n: int = 120, start: date = date(2025, 4, 1)) -> List[Dict[str, Any]]:
    """Build a clean pre-adjusted daily series with clear EMA crossover entries and rallies."""
    days = _weekdays(start, n)
    closes: List[float] = []
    px = 500.0
    for i in range(n):
        if i < 40:
            px = 500.0 + 4.0 * math.sin(i * 0.25)
        elif i < 65:
            # Pullback so fast EMA < slow EMA
            px -= 2.4
        elif i < 95:
            # Sustained breakout rally spanning the mid-window corporate-action ex-date!
            px += 4.6
        else:
            px += 1.2 * math.sin(i * 0.35)
        closes.append(round(px, 2))

    bars: List[Dict[str, Any]] = []
    for i, (d, c) in enumerate(zip(days, closes)):
        o = round(closes[i - 1] * 1.001 if i > 0 else c * 0.998, 2)
        h = round(max(o, c) * 1.007, 2)
        l = round(min(o, c) * 0.993, 2)
        bars.append(
            {
                "trade_date": d.isoformat(),
                "ts_ist": f"{d.isoformat()}T09:15:00+05:30",
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": 2_000_000 + (i % 7) * 150_000,
            }
        )
    return bars


def _unadjust_bars_for_events(
    pre_adjusted: List[Dict[str, Any]],
    events: List[Tuple[str, float]],
) -> List[Dict[str, Any]]:
    """
    Invert corporate actions (`[(ex_date, ratio), ...]`) onto a pre-adjusted series to produce
    the raw unadjusted exchange bhavcopy series:
      - Pre-ex prices are multiplied by `ratio`
      - Pre-ex volumes are divided by `ratio`
    """
    raw: List[Dict[str, Any]] = []
    for b in pre_adjusted:
        d = b["trade_date"]
        mult = 1.0
        for ex_date, ratio in events:
            if d < ex_date:
                mult *= float(ratio)
        raw.append(
            {
                "trade_date": d,
                "ts_ist": b["ts_ist"],
                "open": round(float(b["open"]) * mult, 4),
                "high": round(float(b["high"]) * mult, 4),
                "low": round(float(b["low"]) * mult, 4),
                "close": round(float(b["close"]) * mult, 4),
                "volume": int(round(int(b["volume"]) / mult)),
            }
        )
    return raw


# ── Gate A.4: Corporate-Action Parity Tests ──────────────────────────────────


class TestGateACorporateActionsParity(unittest.TestCase):
    """Split/bonus mid-window on raw series + recorded CA must match pre-adjusted series identically."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.pre_adj = _build_pre_adjusted_trend_bars(n=120)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _assert_ca_parity(
        self,
        case_name: str,
        symbol: str,
        events: List[Tuple[str, str, float]],  # (ex_date, action_type, ratio)
    ) -> None:
        # 1. Run directly on pre-adjusted series (reference)
        hist_ref = HistoricalDataManager(db_path=self.tmp_path / f"{case_name}_ref.db")
        hist_ref.download(
            symbol=symbol, exchange="NSE", timeframe="1day",
            from_date=self.pre_adj[0]["trade_date"], to_date=self.pre_adj[-1]["trade_date"],
            provider="upstox", adjustment_mode="raw",
            fetcher=lambda *a, **k: self.pre_adj,
        )
        eng_ref = BacktestEngine(hist_manager=hist_ref)
        res_ref = eng_ref.run(
            symbol=symbol, exchange="NSE", strategy="ema_crossover",
            params={"fast": 5, "slow": 12},
            timeframe="1day",
            from_date=self.pre_adj[0]["trade_date"], to_date=self.pre_adj[-1]["trade_date"],
            initial_capital=500_000.0, capital_per_trade=100_000.0,
            stop_loss_pct=5.0, take_profit_pct=15.0,
            charges_profile="zero", execution_profile="zero",
            adjustment_mode="raw", provider="upstox",
            enforce_min_warmup=False,
        )
        self.assertGreaterEqual(len(res_ref["trades"]), 1, f"{case_name}: reference must generate >=1 trade")

        # 2. Seed raw unadjusted bars + record corporate actions -> run split_adjusted
        raw_bars = _unadjust_bars_for_events(self.pre_adj, [(e[0], e[2]) for e in events])
        hist_ca = HistoricalDataManager(db_path=self.tmp_path / f"{case_name}_ca.db")
        hist_ca.download(
            symbol=symbol, exchange="NSE", timeframe="1day",
            from_date=raw_bars[0]["trade_date"], to_date=raw_bars[-1]["trade_date"],
            provider="upstox", adjustment_mode="raw",
            fetcher=lambda *a, **k: raw_bars,
        )
        for ex_d, action_type, ratio in events:
            hist_ca.record_corporate_action(
                symbol=symbol,
                exchange="NSE",
                ex_date=ex_d,
                action_type=action_type,
                ratio=ratio,
                source="nse_official_test",
            )

        eng_ca = BacktestEngine(hist_manager=hist_ca)
        res_ca = eng_ca.run(
            symbol=symbol, exchange="NSE", strategy="ema_crossover",
            params={"fast": 5, "slow": 12},
            timeframe="1day",
            from_date=raw_bars[0]["trade_date"], to_date=raw_bars[-1]["trade_date"],
            initial_capital=500_000.0, capital_per_trade=100_000.0,
            stop_loss_pct=5.0, take_profit_pct=15.0,
            charges_profile="zero", execution_profile="zero",
            adjustment_mode="split_adjusted", provider="upstox",
            enforce_min_warmup=False,
        )

        # Identical trade count, entry/exit dates, sides, prices, exit reasons, and return %
        self.assertEqual(len(res_ca["trades"]), len(res_ref["trades"]), f"{case_name}: trade count mismatch")
        for tr_ca, tr_ref in zip(res_ca["trades"], res_ref["trades"]):
            self.assertEqual(tr_ca["entry_date"], tr_ref["entry_date"])
            self.assertEqual(tr_ca["exit_date"], tr_ref["exit_date"])
            self.assertEqual(tr_ca["side"], tr_ref["side"])
            self.assertEqual(tr_ca["exit_reason"], tr_ref["exit_reason"])
            self.assertAlmostEqual(float(tr_ca["entry_price"]), float(tr_ref["entry_price"]), delta=0.05)
            self.assertAlmostEqual(float(tr_ca["exit_price"]), float(tr_ref["exit_price"]), delta=0.05)
            self.assertAlmostEqual(float(tr_ca["return_pct"]), float(tr_ref["return_pct"]), delta=0.02)
        self.assertAlmostEqual(float(res_ca["total_return_pct"]), float(res_ref["total_return_pct"]), delta=0.05)

    def test_1_to_1_bonus_mid_window_matches_pre_adjusted(self) -> None:
        ex_date = self.pre_adj[75]["trade_date"]
        self._assert_ca_parity("bonus_1_1", "RELIANCE", [(ex_date, "BONUS", 2.0)])

    def test_5_to_1_split_mid_window_matches_pre_adjusted(self) -> None:
        ex_date = self.pre_adj[78]["trade_date"]
        self._assert_ca_parity("split_5_1", "TATAMOTORS", [(ex_date, "SPLIT", 5.0)])

    def test_multi_event_split_plus_bonus_matches_pre_adjusted(self) -> None:
        ex1 = self.pre_adj[52]["trade_date"]
        ex2 = self.pre_adj[82]["trade_date"]
        self._assert_ca_parity("multi_ca", "INFY", [(ex1, "SPLIT", 2.0), (ex2, "BONUS", 2.0)])


# ── Gate A.5: Charges vs Independent Broker Calculator (200 sample trades) ───


def _independent_broker_leg_charges(
    *,
    side: str,
    price: float,
    quantity: int,
    broker: str,
    segment: str,
    exchange: str = "NSE",
    slippage_bps: float = 0.0,
) -> Dict[str, float]:
    """Independent reference implementation of Indian NSE/BSE Zerodha & Upstox contract-note math."""
    turnover = float(price) * int(quantity)
    is_buy = side.upper() == "BUY"
    exch = exchange.upper()

    # Independent statutory & brokerage schedule table
    if broker == "zerodha":
        if segment == "equity_delivery":
            brok = 0.0
            stt_r = 0.001
            stamp_r = 0.00015
            dp = 15.34
        elif segment == "equity_intraday":
            brok = min(20.0, turnover * 0.0003)
            stt_r = 0.0 if is_buy else 0.00025
            stamp_r = 0.00003
            dp = 0.0
        elif segment == "equity_futures":
            brok = min(20.0, turnover * 0.0003)
            stt_r = 0.0 if is_buy else 0.0005
            stamp_r = 0.00002
            dp = 0.0
        elif segment == "equity_options":
            brok = 20.0
            stt_r = 0.0 if is_buy else 0.0015
            stamp_r = 0.00003
            dp = 0.0
        else:
            raise ValueError(segment)
    elif broker == "upstox":
        if segment == "equity_delivery":
            brok = min(20.0, turnover * 0.025)
            stt_r = 0.001
            stamp_r = 0.00015
            dp = 23.60
        elif segment == "equity_intraday":
            brok = min(20.0, turnover * 0.001)
            stt_r = 0.0 if is_buy else 0.00025
            stamp_r = 0.00003
            dp = 0.0
        elif segment == "equity_futures":
            brok = min(20.0, turnover * 0.0005)
            stt_r = 0.0 if is_buy else 0.0005
            stamp_r = 0.00002
            dp = 0.0
        elif segment == "equity_options":
            brok = 20.0
            stt_r = 0.0 if is_buy else 0.0015
            stamp_r = 0.00003
            dp = 0.0
        else:
            raise ValueError(segment)
    else:
        raise ValueError(broker)

    exch_rates = {
        "NSE": {"equity_delivery": 0.0000297, "equity_intraday": 0.0000297, "equity_futures": 0.0000173, "equity_options": 0.0003503},
        "BSE": {"equity_delivery": 0.0000375, "equity_intraday": 0.0000375, "equity_futures": 0.0, "equity_options": 0.000325},
    }
    ipft_rates = {
        "NSE": {"equity_delivery": 0.000001, "equity_intraday": 0.000001, "equity_futures": 0.000001, "equity_options": 0.000005},
        "BSE": {"equity_delivery": 0.0, "equity_intraday": 0.0, "equity_futures": 0.0, "equity_options": 0.0},
    }

    stt = turnover * stt_r
    exch_txn = turnover * exch_rates[exch][segment]
    ipft = turnover * ipft_rates[exch][segment]
    sebi = turnover * 0.000001
    gst = 0.18 * (brok + exch_txn + ipft + sebi)
    stamp = turnover * stamp_r if is_buy else 0.0
    dp_fee = dp if (not is_buy and dp > 0) else 0.0
    slip = turnover * (slippage_bps / 10000.0) if slippage_bps > 0 else 0.0
    stat_brok = brok + stt + exch_txn + ipft + sebi + gst + stamp + dp_fee
    return {
        "turnover": turnover,
        "brokerage": brok,
        "stt": stt,
        "exchange_txn": exch_txn,
        "ipft": ipft,
        "sebi_fee": sebi,
        "gst": gst,
        "stamp_duty": stamp,
        "dp_charges": dp_fee,
        "slippage_cost": slip,
        "statutory_and_brokerage": stat_brok,
        "total_charges": stat_brok,
        "total_cost_including_slippage": stat_brok + slip,
    }


class TestGateAChargesVsBrokerCalculator(unittest.TestCase):
    """Gate A.5 — 25 sample trades per segment x 4 segments x 2 brokers = 200 trades verified to 0.01."""

    def test_25_sample_trades_per_segment_across_zerodha_and_upstox(self) -> None:
        engine = ChargesEngine()
        # 25 diverse (entry_px, exit_px, qty, direction, exchange, slippage_bps) trade cases per segment
        base_cases: List[Tuple[float, float, int, str, str, float]] = [
            (48.50, 51.20, 10, "LONG", "NSE", 0.0),
            (125.00, 121.40, 25, "LONG", "NSE", 3.0),
            (280.75, 295.10, 50, "LONG", "NSE", 5.0),
            (412.20, 404.85, 75, "SHORT", "NSE", 0.0),
            (590.00, 622.50, 100, "LONG", "NSE", 8.0),
            (745.30, 718.90, 120, "SHORT", "NSE", 2.0),
            (890.15, 935.40, 150, "LONG", "NSE", 0.0),
            (1025.00, 1080.00, 200, "LONG", "NSE", 4.0),
            (1285.50, 1242.10, 250, "SHORT", "NSE", 0.0),
            (1540.00, 1612.80, 300, "LONG", "NSE", 10.0),
            (1890.40, 1945.00, 400, "LONG", "NSE", 0.0),
            (2410.00, 2320.50, 500, "SHORT", "NSE", 3.0),
            (2950.25, 3110.75, 15, "LONG", "NSE", 0.0),
            (3840.00, 3960.00, 40, "LONG", "NSE", 6.0),
            (4520.50, 4410.00, 60, "SHORT", "NSE", 0.0),
            (6150.00, 6420.00, 80, "LONG", "NSE", 5.0),
            (9800.00, 10150.00, 20, "LONG", "NSE", 0.0),
            (14500.00, 14100.00, 12, "SHORT", "NSE", 4.0),
            (24200.00, 24580.00, 75, "LONG", "NSE", 3.0),   # NIFTY Futures-scale notional
            (51800.00, 51120.00, 30, "SHORT", "NSE", 5.0),  # BANKNIFTY Futures-scale notional
            (12.50, 19.80, 750, "LONG", "NSE", 15.0),       # OTM Option premium
            (142.30, 188.60, 150, "LONG", "NSE", 8.0),      # ATM Option premium
            (315.00, 245.50, 300, "SHORT", "NSE", 10.0),    # ITM Option short
            (640.00, 675.25, 180, "LONG", "BSE", 0.0),      # BSE Cash/F&O (zero IPFT)
            (1320.00, 1295.00, 90, "SHORT", "BSE", 5.0),    # BSE Cash/F&O with slippage
        ]
        self.assertGreaterEqual(len(base_cases), 25)

        verified_count = 0
        for broker in ("zerodha", "upstox"):
            for seg in VALID_SEGMENTS:
                for entry_px, exit_px, qty, direction, exch, slip_bps in base_cases:
                    cfg = engine.resolve_config(
                        profile=broker,
                        segment=seg,
                        exchange=exch,
                        overrides={"slippage_bps": slip_bps} if slip_bps > 0 else None,
                    )
                    res = engine.calculate_round_trip(
                        entry_price=entry_px,
                        exit_price=exit_px,
                        quantity=qty,
                        cfg=cfg,
                        direction=direction,
                        include_slippage=True,
                    )
                    chg = res["charges"]

                    buy_px = entry_px if direction == "LONG" else exit_px
                    sell_px = exit_px if direction == "LONG" else entry_px
                    ref_buy = _independent_broker_leg_charges(
                        side="BUY", price=buy_px, quantity=qty, broker=broker, segment=seg, exchange=exch, slippage_bps=slip_bps
                    )
                    ref_sell = _independent_broker_leg_charges(
                        side="SELL", price=sell_px, quantity=qty, broker=broker, segment=seg, exchange=exch, slippage_bps=slip_bps
                    )
                    for field in (
                        "turnover",
                        "brokerage",
                        "stt",
                        "exchange_txn",
                        "ipft",
                        "sebi_fee",
                        "gst",
                        "stamp_duty",
                        "dp_charges",
                        "slippage_cost",
                        "statutory_and_brokerage",
                        "total_charges",
                        "total_cost_including_slippage",
                    ):
                        expected = round(ref_buy[field] + ref_sell[field], 2)
                        self.assertAlmostEqual(
                            float(chg[field]),
                            expected,
                            delta=0.01,
                            msg=f"Mismatch {broker}/{seg}/{exch} field={field} ({entry_px}->{exit_px} x{qty})",
                        )
                    # C-09 guarantee: total_charges MUST NOT include slippage_cost
                    self.assertAlmostEqual(
                        float(chg["total_charges"]),
                        float(chg["statutory_and_brokerage"]),
                        delta=0.01,
                    )
                    self.assertAlmostEqual(
                        float(chg["total_cost_including_slippage"]),
                        round(float(chg["statutory_and_brokerage"]) + float(chg["slippage_cost"]), 2),
                        delta=0.02,
                    )
                    verified_count += 1

        self.assertEqual(verified_count, 200)


# ── Gate A.6: Byte-Identical Reproducibility Tests ───────────────────────────


def _strip_volatile_fields(obj: Any) -> Any:
    """Strip only documented wall-clock / transport-only fields (`generated_at_ist`, `run_id`, `backtest_id`, cache telemetry)."""
    VOLATILE_KEYS = {
        "generated_at_ist",
        "scanned_at_ist",
        "run_id",
        "backtest_id",
        "backtest_run_id",
        "api_calls_made",
        "api_calls",
        "cache_hits",
        "existing_days_skipped",
        "elapsed_ms",
        "duration_ms",
        "timestamp",
    }
    if isinstance(obj, dict):
        return {k: _strip_volatile_fields(v) for k, v in obj.items() if k not in VOLATILE_KEYS}
    if isinstance(obj, list):
        return [_strip_volatile_fields(v) for v in obj]
    return obj


class TestGateAReproducibility(unittest.TestCase):
    """Gate A.6 — Same inputs produce byte-identical canonical JSON across single, portfolio, and screener."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.hist = HistoricalDataManager(db_path=self.tmp_path / "repro.db")
        self.bars_a = _build_pre_adjusted_trend_bars(n=120, start=date(2025, 3, 3))
        self.bars_b = [
            {
                **b,
                "open": round(b["open"] * 2.1, 2),
                "high": round(b["high"] * 2.1, 2),
                "low": round(b["low"] * 2.1, 2),
                "close": round(b["close"] * 2.1, 2),
            }
            for b in self.bars_a
        ]
        for sym, bars in (("RELIANCE", self.bars_a), ("TCS", self.bars_b)):
            self.hist.download(
                symbol=sym, exchange="NSE", timeframe="1day",
                from_date=bars[0]["trade_date"], to_date=bars[-1]["trade_date"],
                provider="upstox", adjustment_mode="raw",
                fetcher=lambda *a, _b=bars, **k: _b,
            )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_single_backtest_byte_identical_canonical_json(self) -> None:
        eng = BacktestEngine(hist_manager=self.hist)
        kwargs = dict(
            symbol="RELIANCE", exchange="NSE", strategy="ema_crossover",
            params={"fast": 5, "slow": 12}, timeframe="1day",
            from_date=self.bars_a[0]["trade_date"], to_date=self.bars_a[-1]["trade_date"],
            initial_capital=500_000.0, stop_loss_pct=4.0, take_profit_pct=10.0,
            charges_profile="zerodha", execution_profile="realistic_nse",
            adjustment_mode="raw", provider="upstox", enforce_min_warmup=False,
        )
        r1 = eng.run(**kwargs)
        time.sleep(0.02)
        r2 = eng.run(**kwargs)

        b1 = json.dumps(_strip_volatile_fields(r1), sort_keys=True, separators=(",", ":")).encode("utf-8")
        b2 = json.dumps(_strip_volatile_fields(r2), sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(b1, b2, "Single BacktestEngine output must be byte-identical after stripping wall-clock fields")

    def test_portfolio_backtest_byte_identical_canonical_json_and_params_hash(self) -> None:
        single = BacktestEngine(hist_manager=self.hist)
        port = PortfolioBacktestEngine(single_engine=single, hist_manager=self.hist)
        kwargs = dict(
            mode="portfolio", symbols=["RELIANCE", "TCS"], exchange="NSE",
            strategy="ema_crossover", params={"fast": 5, "slow": 12}, timeframe="1day",
            from_date=self.bars_a[0]["trade_date"], to_date=self.bars_a[-1]["trade_date"],
            initial_capital=500_000.0, max_open_positions=2,
            stop_loss_pct=4.0, take_profit_pct=10.0,
            charges_profile="zerodha", execution_profile="realistic_nse",
            adjustment_mode="raw", provider="upstox", enforce_min_warmup=False,
            persist_run=False,
        )
        p1 = port.run(**kwargs)
        time.sleep(0.02)
        p2 = port.run(**kwargs)

        self.assertEqual(p1.get("params_hash"), p2.get("params_hash"))
        b1 = json.dumps(_strip_volatile_fields(p1), sort_keys=True, separators=(",", ":")).encode("utf-8")
        b2 = json.dumps(_strip_volatile_fields(p2), sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(b1, b2, "PortfolioBacktestEngine output must be byte-identical after stripping wall-clock fields")

    def test_screener_byte_identical_canonical_json(self) -> None:
        scr = ScreenerEngine(hist_manager=self.hist)
        kwargs = dict(
            symbols=["RELIANCE", "TCS"], exchange="NSE", timeframe="1day",
            as_of_date=self.bars_a[-1]["trade_date"], screen_id="all_metrics",
            adjustment_mode="raw", provider="upstox",
        )
        s1 = scr.scan(**kwargs)
        time.sleep(0.02)
        s2 = scr.scan(**kwargs)

        b1 = json.dumps(_strip_volatile_fields(s1), sort_keys=True, separators=(",", ":")).encode("utf-8")
        b2 = json.dumps(_strip_volatile_fields(s2), sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(b1, b2, "ScreenerEngine output must be byte-identical after stripping wall-clock fields")


# ── Gate A.7: Independent Metrics Verification (All UI KPIs) ─────────────────


class TestGateAMetricsIndependentVerification(unittest.TestCase):
    """Gate A.7 — Verify every UI-displayed metric against an independent reference (and optional pandas)."""

    def _build_synthetic_curve_and_trades(self) -> Tuple[float, List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Build a 130-trading-day multi-month curve (crossing a year boundary) with 36 trades + 1 Saturday Muhurat bar."""
        cap = 500_000.0
        days = _weekdays(date(2025, 10, 1), 129)
        # Insert a special Saturday Muhurat Trading session on 2025-11-01
        days.append(date(2025, 11, 1))
        days = sorted(set(days))

        curve: List[Dict[str, Any]] = []
        eq = cap
        for i, d in enumerate(days):
            # Deterministic daily swings creating meaningful drawdown and positive overall return
            step = 1800.0 * math.sin(i * 0.27) + 420.0 - (3500.0 if 40 <= i <= 52 else 0.0)
            eq = round(max(100_000.0, eq + step), 2)
            curve.append({"date": d.isoformat(), "equity": eq})

        # 36 trades (exceeds MIN_SHARPE_TRADES=30) with wins, losses, and a breakeven
        pnls = [
            4200.0, -1800.0, 5100.0, 3200.0, -2400.0, -1900.0, 6400.0, 0.0,
            2900.0, -1100.0, 3800.0, 4500.0, -3100.0, 2100.0, 5300.0, -2200.0,
            1750.0, 4900.0, -1400.0, -2600.0, -1500.0, 7200.0, 3300.0, -1200.0,
            2800.0, 4100.0, -1950.0, 3600.0, 2400.0, -1350.0, 5800.0, -2100.0,
            3900.0, 2650.0, -1600.0, 4400.0,
        ]
        trades: List[Dict[str, Any]] = []
        for idx, p in enumerate(pnls):
            d_ent = days[min(len(days) - 2, idx * 3)]
            d_ext = days[min(len(days) - 1, idx * 3 + 2)]
            trades.append(
                {
                    "entry_date": d_ent.isoformat(),
                    "exit_date": d_ext.isoformat(),
                    "pnl": p,
                    "gross_pnl": round(p + 85.0, 2),
                }
            )
        return cap, curve, trades

    def test_every_ui_metric_matches_independent_reference(self) -> None:
        cap, curve, trades = self._build_synthetic_curve_and_trades()
        final_eq = float(curve[-1]["equity"])
        rf_pct = 6.5

        m = compute_canonical_backtest_metrics(
            initial_capital=cap,
            final_equity=final_eq,
            raw_curve=curve,
            trades=trades,
            timeframe="1day",
            exchange="NSE",
            risk_free_rate_pct=rf_pct,
        )

        # 1. Net P&L, Return %, CAGR
        ref_net_pnl = round(final_eq - cap, 2)
        ref_ret_pct = round(((final_eq - cap) / cap) * 100.0, 2)
        span_days = (date.fromisoformat(curve[-1]["date"]) - date.fromisoformat(curve[0]["date"])).days
        ref_cagr = round(((final_eq / cap) ** (365.25 / span_days) - 1.0) * 100.0, 2)
        self.assertEqual(m["net_pnl"], ref_net_pnl)
        self.assertEqual(m["total_return_pct"], ref_ret_pct)
        self.assertEqual(m["duration_days"], span_days)
        self.assertEqual(m["cagr_pct"], ref_cagr)

        # 2. MTM Drawdown (peak-to-trough)
        peak = cap
        max_dd_pct = 0.0
        max_dd_inr = 0.0
        for pt in curve:
            eq = pt["equity"]
            if eq > peak:
                peak = eq
            dd_inr = peak - eq
            dd_pct = (dd_inr / peak) * 100.0
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct
                max_dd_inr = dd_inr
        self.assertAlmostEqual(m["max_drawdown_pct"], round(max_dd_pct, 2), delta=0.01)
        self.assertAlmostEqual(m["max_drawdown_inr"], round(max_dd_inr, 2), delta=0.01)

        # 3. Sharpe & Sortino (daily resampled, excess over 6.5% p.a., sqrt(252))
        daily_rets: List[float] = []
        prev = cap
        for pt in curve:
            daily_rets.append((pt["equity"] - prev) / prev)
            prev = pt["equity"]
        rf_d = (rf_pct / 100.0) / 252.0
        ex_d = [r - rf_d for r in daily_rets]
        mean_d = sum(ex_d) / len(ex_d)
        std_d = math.sqrt(sum((r - mean_d) ** 2 for r in ex_d) / (len(ex_d) - 1))
        down_dev = math.sqrt(sum(min(0.0, r) ** 2 for r in ex_d) / len(ex_d))
        ref_sharpe = round((mean_d / std_d) * math.sqrt(252.0), 2)
        ref_sortino = round((mean_d / down_dev) * math.sqrt(252.0), 2)
        self.assertFalse(m["sharpe_suppressed"])
        self.assertAlmostEqual(m["sharpe_ratio"], ref_sharpe, delta=0.01)
        self.assertAlmostEqual(m["daily_sharpe_ratio"], ref_sharpe, delta=0.01)
        self.assertAlmostEqual(m["sortino_ratio"], ref_sortino, delta=0.01)

        # 4. Trade summary statistics (win rate, profit factor, streaks, avg win/loss, realized DD)
        vals = [t["pnl"] for t in trades]
        wins = [v for v in vals if v > 0]
        losses = [v for v in vals if v < 0]
        self.assertEqual(m["total_trades"], len(trades))
        self.assertEqual(m["winning_trades"], len(wins))
        self.assertEqual(m["losing_trades"], len(losses))
        self.assertEqual(m["breakeven_trades"], 1)
        self.assertAlmostEqual(m["win_rate_pct"], round(len(wins) / len(trades) * 100.0, 1), delta=0.05)
        self.assertAlmostEqual(m["profit_factor"], round(sum(wins) / abs(sum(losses)), 2), delta=0.01)
        self.assertFalse(m["profit_factor_infinite"])
        self.assertAlmostEqual(m["avg_win"], round(sum(wins) / len(wins), 2), delta=0.01)
        self.assertAlmostEqual(m["avg_loss"], round(sum(losses) / len(losses), 2), delta=0.01)
        self.assertAlmostEqual(m["avg_trade_pnl"], round(sum(vals) / len(vals), 2), delta=0.01)
        self.assertEqual(m["max_gain"], round(max(wins), 2))
        self.assertEqual(m["max_loss"], round(min(losses), 2))
        self.assertEqual(m["max_losing_streak"], 3)  # -1400, -2600, -1500

        # 5. Monthly returns — equity-based compounding, keyed by YYYY-MM (never collapses years!)
        monthly = m["monthly_returns"]
        years_seen = {row["year"] for row in monthly}
        self.assertEqual(years_seen, {2025, 2026})
        compounded = 1.0
        for row in monthly:
            compounded *= 1.0 + (float(row["return_pct"]) / 100.0)
        # Product of monthly equity returns reconciles with total portfolio return!
        self.assertAlmostEqual((compounded - 1.0) * 100.0, ref_ret_pct, delta=0.15)

        # 6. Weekday summary includes Mon-Fri + Saturday (Muhurat session present in curve)
        wk = {row["day"]: row for row in m["weekday_summary"]}
        for d_name in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"):
            self.assertIn(d_name, wk)
        self.assertEqual(wk["Saturday"]["days"], 1)
        self.assertNotIn("Sunday", wk)

        # 7. Downsampling preserves exact global peak & max-drawdown trough
        ds = downsample_curve_preserving_extrema(curve, max_points=30, initial_capital=cap)
        ds_dd = compute_drawdown_stats(ds, cap)
        self.assertAlmostEqual(ds_dd["max_drawdown_pct"], m["max_drawdown_pct"], delta=0.01)

        # 8. Optional pandas independent cross-check when pandas is installed
        try:
            import pandas as pd  # type: ignore

            df = pd.DataFrame(curve)
            df["date"] = pd.to_datetime(df["date"])
            s_eq = pd.Series([cap] + df["equity"].tolist())
            pd_rets = s_eq.pct_change().dropna()
            pd_ex = pd_rets - rf_d
            pd_sharpe = round(float(pd_ex.mean() / pd_ex.std(ddof=1) * math.sqrt(252.0)), 2)
            self.assertAlmostEqual(m["sharpe_ratio"], pd_sharpe, delta=0.01)
        except ImportError:
            pass

    def test_short_sample_suppression_and_infinite_profit_factor_edge_cases(self) -> None:
        # 18-day sample -> CAGR, Sharpe, and Sortino MUST be suppressed (None), never noisy numbers
        short_days = _weekdays(date(2026, 5, 1), 18)
        short_curve = [{"date": d.isoformat(), "equity": 500_000.0 + i * 500.0} for i, d in enumerate(short_days)]
        all_wins = [{"entry_date": short_days[0].isoformat(), "exit_date": short_days[5].isoformat(), "pnl": 4000.0, "gross_pnl": 4050.0}]
        m = compute_canonical_backtest_metrics(
            initial_capital=500_000.0,
            final_equity=short_curve[-1]["equity"],
            raw_curve=short_curve,
            trades=all_wins,
            timeframe="1day",
        )
        self.assertIsNone(m["cagr_pct"])
        self.assertTrue(m["sharpe_suppressed"])
        self.assertIsNone(m["sharpe_ratio"])
        self.assertIsNone(m["bar_sharpe_ratio"])
        self.assertIsNone(m["sortino_ratio"])
        # All-wins -> profit_factor is None + infinite flag + "∞" display (never sentinel 99.0!)
        self.assertIsNone(m["profit_factor"])
        self.assertTrue(m["profit_factor_infinite"])
        self.assertEqual(m["profit_factor_display"], "∞")


if __name__ == "__main__":
    unittest.main()
