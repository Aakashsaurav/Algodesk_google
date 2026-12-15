"""
tests/test_gate_a_indicators_and_lookahead.py
=============================================
Gate A — Indicator Golden Tests & Causal Look-Ahead Truncation Contracts.

1. Golden indicator tests:
   - EMA, SMA, RSI (Wilder), MACD, ATR, ADX (+DI/-DI/ADX), Supertrend, Bollinger Bands
   - Verified against an independent textbook / TA-Lib-exact reference implementation
     (and optionally against `talib` itself when installed in the environment)
   - Across 4 distinct realistic NSE symbol regimes (RELIANCE trending, TCS mean-reverting,
     HDFCBANK volatile/gappy, INFY low-vol consolidation)
   - Explicitly asserts seed/initialization indices, warm-up None boundaries, and post-warmup
     numerical tolerance (<= 1e-6).

2. Look-ahead truncation contracts:
   - Truncating future bars beyond cut point `t` (and radically perturbing future bars
     after `t`) must produce identical values/signals/trades up to `t` for:
     (a) All 8 core indicators in IndicatorToolkit
     (b) All 8 built-in screens in ScreenerEngine
     (c) All 6 built-in strategies in BacktestEngine
"""

from __future__ import annotations

import math
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backtest.engine import BacktestEngine, strategy_registry
from core.historical import HistoricalDataManager
from indicators.toolkit import IndicatorToolkit, available_backends
from screener.engine import ScreenerEngine, screen_registry


# ── Deterministic Realistic NSE Multi-Symbol OHLCV Generator ──────────────────


def _trading_dates(start: date, count: int) -> List[date]:
    out: List[date] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def _snap_nse_tick(px: float, tick: float = 0.05) -> float:
    return round(round(max(tick, px) / tick) * tick, 2)


def generate_nse_symbol_bars(
    symbol: str,
    n_bars: int = 260,
    start: date = date(2025, 1, 2),
) -> List[Dict[str, Any]]:
    """
    Generate deterministic, realistic NSE daily OHLCV series across 4 distinct market regimes:
      - RELIANCE: sustained uptrend with pullbacks & breakouts (~1200 -> ~1580)
      - TCS: oscillating mean-reverting swings with RSI extremes (~3400 <-> ~4100)
      - HDFCBANK: high-volatility regime with overnight gaps & trend flips (~1450 <-> ~1850)
      - INFY: low-volatility base contraction followed by volume-surge breakout (~1400 -> ~1680)
    """
    dates = _trading_dates(start, n_bars)
    bars: List[Dict[str, Any]] = []

    sym = symbol.upper()
    if sym == "RELIANCE":
        base = 1220.0
    elif sym == "TCS":
        base = 3750.0
    elif sym == "HDFCBANK":
        base = 1620.0
    else:  # INFY or fallback
        base = 1480.0

    prev_close = base
    for i, d in enumerate(dates):
        if sym == "RELIANCE":
            drift = 0.0012 + 0.009 * math.sin(i * 0.11) + 0.004 * math.cos(i * 0.27)
            gap = 0.002 * math.sin(i * 0.43)
            intraday_rng = 0.014 + 0.006 * abs(math.sin(i * 0.19))
            vol = int(6_500_000 * (1.0 + 0.65 * abs(math.sin(i * 0.23)) + (1.4 if i % 29 == 0 else 0.0)))
        elif sym == "TCS":
            # Deep cyclical swings for RSI oversold/overbought + crossovers
            drift = 0.016 * math.sin(i * 0.18) - 0.006 * math.cos(i * 0.07)
            gap = 0.0015 * math.cos(i * 0.37)
            intraday_rng = 0.012 + 0.005 * abs(math.cos(i * 0.13))
            vol = int(2_400_000 * (1.0 + 0.5 * abs(math.cos(i * 0.31)) + (1.2 if i % 23 == 0 else 0.0)))
        elif sym == "HDFCBANK":
            # Gappy / regime-flipping series for ATR, ADX, Supertrend, BBands
            regime = 1.0 if (i // 35) % 2 == 0 else -1.0
            drift = regime * 0.0045 + 0.012 * math.sin(i * 0.29)
            gap = (0.018 if i % 17 == 0 else -0.015 if i % 21 == 0 else 0.003 * math.sin(i * 0.51))
            intraday_rng = 0.018 + 0.010 * abs(math.sin(i * 0.33))
            vol = int(11_000_000 * (1.0 + 0.8 * abs(math.sin(i * 0.17)) + (1.6 if i % 17 == 0 else 0.0)))
        else:  # INFY: VCP contraction + breakout waves
            cycle = i % 50
            if cycle < 28:
                # Tightening volatility contraction
                scale = max(0.25, 1.0 - cycle / 32.0)
                drift = 0.002 * math.sin(cycle * 0.45) * scale
                intraday_rng = 0.018 * scale
                vol = int(4_000_000 * (0.55 + 0.35 * scale))
            elif cycle < 36:
                # Volume-surge breakout
                drift = 0.013 + 0.004 * math.sin(cycle * 0.8)
                intraday_rng = 0.016
                vol = int(4_000_000 * 2.6)
            else:
                # Pullback into support
                drift = -0.007 + 0.003 * math.cos(cycle * 0.6)
                intraday_rng = 0.013
                vol = int(4_000_000 * 1.1)
            gap = 0.001 * math.sin(i * 0.21)

        o = _snap_nse_tick(prev_close * (1.0 + gap))
        c = _snap_nse_tick(o * (1.0 + drift))
        hi_raw = max(o, c) * (1.0 + intraday_rng * (0.55 + 0.35 * abs(math.sin(i * 0.71))))
        lo_raw = min(o, c) * (1.0 - intraday_rng * (0.55 + 0.35 * abs(math.cos(i * 0.63))))
        h = _snap_nse_tick(max(hi_raw, o, c))
        l = _snap_nse_tick(min(lo_raw, o, c))
        bars.append(
            {
                "trade_date": d.isoformat(),
                "ts_ist": f"{d.isoformat()}T09:15:00+05:30",
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": vol,
            }
        )
        prev_close = c
    return bars


# ── Independent Textbook / TA-Lib Reference Formulas ──────────────────────────


def _ref_sma(closes: List[float], period: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(closes)
    for i in range(period - 1, len(closes)):
        out[i] = sum(closes[i - period + 1 : i + 1]) / float(period)
    return out


def _ref_ema_talib(closes: List[float], period: int) -> List[Optional[float]]:
    """TA-Lib EMA: SMA seed at index period-1, then k = 2/(period+1)."""
    out: List[Optional[float]] = [None] * len(closes)
    if len(closes) < period:
        return out
    k = 2.0 / (period + 1.0)
    prev = sum(closes[:period]) / float(period)
    out[period - 1] = prev
    for i in range(period, len(closes)):
        prev = closes[i] * k + prev * (1.0 - k)
        out[i] = prev
    return out


def _ref_rsi_wilder_talib(closes: List[float], period: int = 14) -> List[Optional[float]]:
    """TA-Lib RSI: first valid at index `period` using mean gain/loss of diffs 1..period, then Wilder RMA."""
    out: List[Optional[float]] = [None] * len(closes)
    if len(closes) <= period:
        return out
    diffs = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    avg_g = sum(max(0.0, d) for d in diffs[:period]) / float(period)
    avg_l = sum(max(0.0, -d) for d in diffs[:period]) / float(period)
    out[period] = 100.0 if avg_l == 0.0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    for idx in range(period, len(diffs)):
        d = diffs[idx]
        g = max(0.0, d)
        l = max(0.0, -d)
        avg_g = (avg_g * (period - 1) + g) / float(period)
        avg_l = (avg_l * (period - 1) + l) / float(period)
        out[idx + 1] = 100.0 if avg_l == 0.0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    return out


def _ref_macd_talib(
    closes: List[float], fast: int = 12, slow: int = 26, signal: int = 9
) -> Tuple[List[Optional[float]], List[Optional[float]], List[Optional[float]]]:
    ef = _ref_ema_talib(closes, fast)
    es = _ref_ema_talib(closes, slow)
    n = len(closes)
    macd = [None if (ef[i] is None or es[i] is None) else ef[i] - es[i] for i in range(n)]
    valid_idx = [i for i in range(n) if macd[i] is not None]
    valid_vals = [float(macd[i]) for i in valid_idx]
    sig_compact = _ref_ema_talib(valid_vals, signal)
    sig: List[Optional[float]] = [None] * n
    hist: List[Optional[float]] = [None] * n
    for j, orig_i in enumerate(valid_idx):
        if sig_compact[j] is not None:
            sig[orig_i] = sig_compact[j]
            hist[orig_i] = float(macd[orig_i]) - float(sig_compact[j])
    return macd, sig, hist


def _ref_atr_wilder_talib(bars: List[Dict[str, Any]], period: int = 14) -> List[Optional[float]]:
    """TA-Lib ATR: TR from bar 1, first ATR at index `period` = mean(TR[1..period]), Wilder smoothing thereafter."""
    n = len(bars)
    out: List[Optional[float]] = [None] * n
    if n <= period:
        return out
    tr = [0.0] * n
    for i in range(1, n):
        h = float(bars[i]["high"])
        l = float(bars[i]["low"])
        pc = float(bars[i - 1]["close"])
        tr[i] = max(h - l, abs(h - pc), abs(l - pc))
    atr = sum(tr[1 : period + 1]) / float(period)
    out[period] = atr
    for i in range(period + 1, n):
        atr = (atr * (period - 1) + tr[i]) / float(period)
        out[i] = atr
    return out


def _ref_adx_wilder_talib(
    bars: List[Dict[str, Any]], period: int = 14
) -> Tuple[List[Optional[float]], List[Optional[float]], List[Optional[float]]]:
    """TA-Lib Wilder ADX/+DI/-DI."""
    n = len(bars)
    adx: List[Optional[float]] = [None] * n
    pdi: List[Optional[float]] = [None] * n
    mdi: List[Optional[float]] = [None] * n
    if n < 2 * period:
        return adx, pdi, mdi
    tr = [0.0] * n
    pdm = [0.0] * n
    mdm = [0.0] * n
    for i in range(1, n):
        h, l = float(bars[i]["high"]), float(bars[i]["low"])
        ph, pl, pc = float(bars[i - 1]["high"]), float(bars[i - 1]["low"]), float(bars[i - 1]["close"])
        tr[i] = max(h - l, abs(h - pc), abs(l - pc))
        up = h - ph
        dn = pl - l
        pdm[i] = up if (up > dn and up > 0.0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0.0) else 0.0

    tr_s = sum(tr[1 : period + 1])
    pdm_s = sum(pdm[1 : period + 1])
    mdm_s = sum(mdm[1 : period + 1])
    dxs: List[float] = []
    for i in range(period, n):
        if i > period:
            tr_s = tr_s - tr_s / period + tr[i]
            pdm_s = pdm_s - pdm_s / period + pdm[i]
            mdm_s = mdm_s - mdm_s / period + mdm[i]
        p = 100.0 * pdm_s / tr_s if tr_s > 0 else 0.0
        m = 100.0 * mdm_s / tr_s if tr_s > 0 else 0.0
        pdi[i] = p
        mdi[i] = m
        dx = 100.0 * abs(p - m) / (p + m) if (p + m) > 0 else 0.0
        dxs.append(dx)
        if len(dxs) == period:
            adx[i] = sum(dxs) / float(period)
        elif len(dxs) > period:
            adx[i] = (float(adx[i - 1]) * (period - 1) + dx) / float(period)
    return adx, pdi, mdi


def _ref_bbands_talib(
    closes: List[float], period: int = 20, nbdev: float = 2.0
) -> Tuple[List[Optional[float]], List[Optional[float]], List[Optional[float]]]:
    """TA-Lib BBANDS: SMA middle band + population std dev (ddof=0)."""
    n = len(closes)
    upper: List[Optional[float]] = [None] * n
    mid: List[Optional[float]] = [None] * n
    lower: List[Optional[float]] = [None] * n
    for i in range(period - 1, n):
        win = closes[i - period + 1 : i + 1]
        mu = sum(win) / float(period)
        var = sum((x - mu) ** 2 for x in win) / float(period)
        sd = math.sqrt(max(0.0, var))
        mid[i] = mu
        upper[i] = mu + nbdev * sd
        lower[i] = mu - nbdev * sd
    return upper, mid, lower


def _ref_supertrend(
    bars: List[Dict[str, Any]], period: int = 10, mult: float = 3.0
) -> Tuple[List[int], List[Optional[float]]]:
    n = len(bars)
    dirs = [0] * n
    stops: List[Optional[float]] = [None] * n
    atr = _ref_atr_wilder_talib(bars, period)
    fu: Optional[float] = None
    fl: Optional[float] = None
    cur_dir = 1
    for i in range(n):
        if atr[i] is None:
            continue
        hl2 = 0.5 * (float(bars[i]["high"]) + float(bars[i]["low"]))
        c = float(bars[i]["close"])
        bu = hl2 + mult * float(atr[i])
        bl = hl2 - mult * float(atr[i])
        if fu is None or fl is None:
            fu, fl = bu, bl
            cur_dir = 1 if c >= hl2 else -1
        else:
            pc = float(bars[i - 1]["close"])
            if bu < fu or pc > fu:
                fu = bu
            if bl > fl or pc < fl:
                fl = bl
            if cur_dir == 1 and c < fl:
                cur_dir = -1
            elif cur_dir == -1 and c > fu:
                cur_dir = 1
        dirs[i] = cur_dir
        stops[i] = fl if cur_dir == 1 else fu
    return dirs, stops


class TestGateAGoldenIndicators(unittest.TestCase):
    """Gate A.1 — Golden indicator parity & seed convention tests across 4 NSE symbols."""

    SYMBOLS = ("RELIANCE", "TCS", "HDFCBANK", "INFY")

    def setUp(self) -> None:
        self.datasets = {sym: generate_nse_symbol_bars(sym, n_bars=260) for sym in self.SYMBOLS}

    def _assert_series_close(
        self,
        actual: List[Optional[float]],
        expected: List[Optional[float]],
        *,
        label: str,
        first_valid_idx: int,
        tol: float = 1e-6,
    ) -> None:
        self.assertEqual(len(actual), len(expected), f"{label}: length mismatch")
        # Verify exact warm-up boundary (None before seed index, finite at/after seed index)
        for i in range(first_valid_idx):
            self.assertIsNone(actual[i], f"{label}: expected None during warmup at idx {i}")
            self.assertIsNone(expected[i], f"{label}: reference expected None at idx {i}")
        for i in range(first_valid_idx, len(expected)):
            self.assertIsNotNone(actual[i], f"{label}: unexpected None at idx {i}")
            self.assertIsNotNone(expected[i], f"{label}: reference None at idx {i}")
            diff = abs(float(actual[i]) - float(expected[i]))
            self.assertLessEqual(
                diff,
                tol,
                f"{label} idx={i}: actual={actual[i]} vs ref={expected[i]} (diff={diff})",
            )

    def test_all_8_golden_indicators_across_four_nse_symbols(self) -> None:
        """SMA, EMA, RSI (Wilder), MACD, ATR, ADX, Supertrend, Bollinger match TA-Lib conventions on >=3 symbols."""
        for sym, bars in self.datasets.items():
            tk = IndicatorToolkit(bars, backend="builtin")
            closes = [float(b["close"]) for b in bars]

            # 1. SMA(20) — first valid at index 19
            self._assert_series_close(
                tk.sma(20), _ref_sma(closes, 20), label=f"{sym}:SMA(20)", first_valid_idx=19, tol=1e-9
            )

            # 2. EMA(20) — SMA seed at index 19, k = 2/(20+1)
            ema_act = tk.ema(20)
            ema_ref = _ref_ema_talib(closes, 20)
            self.assertAlmostEqual(
                float(ema_act[19]),
                sum(closes[:20]) / 20.0,
                places=9,
                msg=f"{sym}: EMA(20) seed at idx=19 must equal SMA(20)",
            )
            self._assert_series_close(ema_act, ema_ref, label=f"{sym}:EMA(20)", first_valid_idx=19, tol=1e-9)

            # 3. RSI(14) Wilder — first valid at index 14 (mean of first 14 diffs)
            self._assert_series_close(
                tk.rsi(14), _ref_rsi_wilder_talib(closes, 14), label=f"{sym}:RSI(14)", first_valid_idx=14, tol=1e-9
            )

            # 4. MACD(12, 26, 9) — macd valid at 25, signal/hist valid at 25 + 8 = 33
            macd_act = tk.macd(12, 26, 9)
            m_ref, s_ref, h_ref = _ref_macd_talib(closes, 12, 26, 9)
            self._assert_series_close(macd_act["macd"], m_ref, label=f"{sym}:MACD", first_valid_idx=25, tol=1e-9)
            self._assert_series_close(macd_act["signal"], s_ref, label=f"{sym}:MACD_SIG", first_valid_idx=33, tol=1e-9)
            self._assert_series_close(macd_act["hist"], h_ref, label=f"{sym}:MACD_HIST", first_valid_idx=33, tol=1e-9)

            # 5. ATR(14) Wilder — first valid at index 14 = mean(TR[1..14])
            atr_act, atr_pct_act = tk.atr(14)
            atr_ref = _ref_atr_wilder_talib(bars, 14)
            self._assert_series_close(atr_act, atr_ref, label=f"{sym}:ATR(14)", first_valid_idx=14, tol=1e-9)
            self.assertAlmostEqual(
                float(atr_pct_act[14]),
                (float(atr_ref[14]) / closes[14]) * 100.0,
                places=9,
            )

            # 6. ADX(14) Wilder — +DI/-DI valid at 14, ADX valid at 2*14 - 1 = 27
            adx_act = tk.adx(14)
            adx_ref, pdi_ref, mdi_ref = _ref_adx_wilder_talib(bars, 14)
            self._assert_series_close(adx_act["plus_di"], pdi_ref, label=f"{sym}:+DI(14)", first_valid_idx=14, tol=1e-9)
            self._assert_series_close(adx_act["minus_di"], mdi_ref, label=f"{sym}:-DI(14)", first_valid_idx=14, tol=1e-9)
            self._assert_series_close(adx_act["adx"], adx_ref, label=f"{sym}:ADX(14)", first_valid_idx=27, tol=1e-9)

            # 7. Supertrend(10, 3.0) — first valid at index 10 (ATR(10) seed)
            st_dirs_act, st_stops_act = tk.supertrend(10, 3.0)
            st_dirs_ref, st_stops_ref = _ref_supertrend(bars, 10, 3.0)
            self.assertEqual(st_dirs_act, st_dirs_ref, f"{sym}: Supertrend directions mismatch")
            self._assert_series_close(st_stops_act, st_stops_ref, label=f"{sym}:Supertrend(10,3)", first_valid_idx=10, tol=1e-9)

            # 8. Bollinger Bands(20, 2.0) — population std (ddof=0), first valid at index 19
            bb_act = tk.bbands(20, 2.0)
            u_ref, mid_ref, l_ref = _ref_bbands_talib(closes, 20, 2.0)
            self._assert_series_close(bb_act["upper"], u_ref, label=f"{sym}:BB_UP", first_valid_idx=19, tol=1e-6)
            self._assert_series_close(bb_act["middle"], mid_ref, label=f"{sym}:BB_MID", first_valid_idx=19, tol=1e-9)
            self._assert_series_close(bb_act["lower"], l_ref, label=f"{sym}:BB_LO", first_valid_idx=19, tol=1e-6)

    def test_optional_talib_live_crosscheck_if_installed(self) -> None:
        """If C TA-Lib is installed in CI, cross-check builtin directly against real `talib`."""
        if not available_backends().get("talib"):
            return
        for sym, bars in self.datasets.items():
            tk_b = IndicatorToolkit(bars, backend="builtin")
            tk_t = IndicatorToolkit(bars, backend="talib")
            # After 5x warmup, recursive indicators must match real TA-Lib tightly
            for idx in range(150, len(bars)):
                self.assertAlmostEqual(float(tk_b.sma(20)[idx]), float(tk_t.sma(20)[idx]), delta=1e-6)
                self.assertAlmostEqual(float(tk_b.ema(20)[idx]), float(tk_t.ema(20)[idx]), delta=1e-4)
                self.assertAlmostEqual(float(tk_b.rsi(14)[idx]), float(tk_t.rsi(14)[idx]), delta=1e-4)
                self.assertAlmostEqual(float(tk_b.atr(14)[0][idx]), float(tk_t.atr(14)[0][idx]), delta=1e-4)
                self.assertAlmostEqual(float(tk_b.adx(14)["adx"][idx]), float(tk_t.adx(14)["adx"][idx]), delta=1e-3)
                self.assertAlmostEqual(float(tk_b.bbands(20, 2.0)["upper"][idx]), float(tk_t.bbands(20, 2.0)["upper"][idx]), delta=1e-4)


class TestGateALookAheadTruncationContracts(unittest.TestCase):
    """Gate A.3 — Causal truncation contracts across ALL indicators, ALL 8 screens, and ALL 6 strategies."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.bars_by_sym = {
            "RELIANCE": generate_nse_symbol_bars("RELIANCE", n_bars=260),
            "TCS": generate_nse_symbol_bars("TCS", n_bars=260),
            "HDFCBANK": generate_nse_symbol_bars("HDFCBANK", n_bars=260),
            "INFY": generate_nse_symbol_bars("INFY", n_bars=260),
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_perturbed_future(self, bars: List[Dict[str, Any]], cut: int) -> List[Dict[str, Any]]:
        """Keep bars[:cut] identical and radically distort bars[cut:] (5x spike / crash)."""
        out = [dict(b) for b in bars]
        for j in range(cut, len(out)):
            mult = 4.5 if (j - cut) % 2 == 0 else 0.25
            out[j]["open"] = _snap_nse_tick(float(out[j]["open"]) * mult)
            out[j]["high"] = _snap_nse_tick(float(out[j]["high"]) * mult * 1.1)
            out[j]["low"] = _snap_nse_tick(float(out[j]["low"]) * mult * 0.9)
            out[j]["close"] = _snap_nse_tick(float(out[j]["close"]) * mult)
            out[j]["volume"] = int(out[j]["volume"]) * 10
        return out

    def test_all_indicators_strictly_causal_under_future_truncation_and_perturbation(self) -> None:
        """All 8 indicators at index t-1 must be bit-identical under truncation AND radical future perturbation."""
        bars = self.bars_by_sym["HDFCBANK"]
        full_tk = IndicatorToolkit(bars, backend="builtin")
        full_vals = {
            "sma": full_tk.sma(20),
            "ema": full_tk.ema(20),
            "rsi": full_tk.rsi(14),
            "macd": full_tk.macd(12, 26, 9)["macd"],
            "macd_sig": full_tk.macd(12, 26, 9)["signal"],
            "atr": full_tk.atr(14)[0],
            "adx": full_tk.adx(14)["adx"],
            "st_dir": full_tk.supertrend(10, 3.0)[0],
            "st_stop": full_tk.supertrend(10, 3.0)[1],
            "bb_u": full_tk.bbands(20, 2.0)["upper"],
            "bb_l": full_tk.bbands(20, 2.0)["lower"],
        }

        for cut in (90, 150, 210):
            trunc_tk = IndicatorToolkit(bars[:cut], backend="builtin")
            pert_tk = IndicatorToolkit(self._make_perturbed_future(bars, cut), backend="builtin")
            trunc_vals = {
                "sma": trunc_tk.sma(20),
                "ema": trunc_tk.ema(20),
                "rsi": trunc_tk.rsi(14),
                "macd": trunc_tk.macd(12, 26, 9)["macd"],
                "macd_sig": trunc_tk.macd(12, 26, 9)["signal"],
                "atr": trunc_tk.atr(14)[0],
                "adx": trunc_tk.adx(14)["adx"],
                "st_dir": trunc_tk.supertrend(10, 3.0)[0],
                "st_stop": trunc_tk.supertrend(10, 3.0)[1],
                "bb_u": trunc_tk.bbands(20, 2.0)["upper"],
                "bb_l": trunc_tk.bbands(20, 2.0)["lower"],
            }
            pert_vals = {
                "sma": pert_tk.sma(20),
                "ema": pert_tk.ema(20),
                "rsi": pert_tk.rsi(14),
                "macd": pert_tk.macd(12, 26, 9)["macd"],
                "macd_sig": pert_tk.macd(12, 26, 9)["signal"],
                "atr": pert_tk.atr(14)[0],
                "adx": pert_tk.adx(14)["adx"],
                "st_dir": pert_tk.supertrend(10, 3.0)[0],
                "st_stop": pert_tk.supertrend(10, 3.0)[1],
                "bb_u": pert_tk.bbands(20, 2.0)["upper"],
                "bb_l": pert_tk.bbands(20, 2.0)["lower"],
            }
            for name in full_vals:
                self.assertEqual(
                    trunc_vals[name][cut - 1],
                    full_vals[name][cut - 1],
                    f"Indicator {name} look-ahead leak at cut={cut} (truncated vs full)",
                )
                self.assertEqual(
                    pert_vals[name][cut - 1],
                    full_vals[name][cut - 1],
                    f"Indicator {name} look-ahead leak at cut={cut} (perturbed future vs full)",
                )

    def test_all_builtin_screens_strictly_causal_under_as_of_date_truncation(self) -> None:
        """Every built-in screen (all 8) must yield identical hits & metrics at cut date t when future bars exist."""
        screen_ids = [s["id"] if isinstance(s, dict) else s for s in screen_registry.list_screens()]
        self.assertGreaterEqual(len(screen_ids), 8, f"Expected >= 8 built-in screens, found {screen_ids}")

        cut = 210
        as_of_day = self.bars_by_sym["RELIANCE"][cut - 1]["trade_date"]
        symbols = list(self.bars_by_sym.keys())

        # DB 1: contains ONLY bars[:cut]
        hist_trunc = HistoricalDataManager(db_path=self.tmp_path / "scr_trunc.db")
        # DB 2: contains full bars + radically perturbed future bars[cut:]
        hist_pert = HistoricalDataManager(db_path=self.tmp_path / "scr_pert.db")
        for sym, bars in self.bars_by_sym.items():
            hist_trunc.download(
                symbol=sym, exchange="NSE", timeframe="1day",
                from_date=bars[0]["trade_date"], to_date=bars[cut - 1]["trade_date"],
                provider="upstox", adjustment_mode="raw",
                fetcher=lambda *a, _b=bars[:cut], **k: _b,
            )
            pert = self._make_perturbed_future(bars, cut)
            hist_pert.download(
                symbol=sym, exchange="NSE", timeframe="1day",
                from_date=pert[0]["trade_date"], to_date=pert[-1]["trade_date"],
                provider="upstox", adjustment_mode="raw",
                fetcher=lambda *a, _b=pert, **k: _b,
            )

        scr_trunc = ScreenerEngine(hist_manager=hist_trunc)
        scr_pert = ScreenerEngine(hist_manager=hist_pert)

        for screen_id in screen_ids:
            r_trunc = scr_trunc.scan(
                symbols=symbols,
                exchange="NSE",
                timeframe="1day",
                as_of_date=as_of_day,
                screen_id=screen_id,
                adjustment_mode="raw",
                provider="upstox",
            )
            r_pert = scr_pert.scan(
                symbols=symbols,
                exchange="NSE",
                timeframe="1day",
                as_of_date=as_of_day,
                screen_id=screen_id,
                adjustment_mode="raw",
                provider="upstox",
            )
            rows_t = sorted(
                [(r.get("symbol"), r.get("matched"), r.get("close"), r.get("signal"), r.get("score")) for r in (r_trunc.get("results") or r_trunc.get("rows") or [])]
            )
            rows_p = sorted(
                [(r.get("symbol"), r.get("matched"), r.get("close"), r.get("signal"), r.get("score")) for r in (r_pert.get("results") or r_pert.get("rows") or [])]
            )
            self.assertEqual(
                rows_t,
                rows_p,
                f"Screen '{screen_id}' leaked future bars beyond as_of_date={as_of_day}",
            )

    def test_all_builtin_strategies_strictly_causal_under_future_truncation(self) -> None:
        """
        Every built-in strategy (all 6) must produce identical entry signals and trade fills
        for all trades entered & exited before cut date `t`, whether future bars are truncated
        or radically perturbed after `t`.
        """
        strategy_ids = [s["id"] if isinstance(s, dict) else s for s in strategy_registry.list_strategies()]
        self.assertGreaterEqual(len(strategy_ids), 6, f"Expected >= 6 built-in strategies, found {strategy_ids}")

        cut = 215
        bars = self.bars_by_sym["HDFCBANK"]
        cut_date = bars[cut - 1]["trade_date"]
        pert_bars = self._make_perturbed_future(bars, cut)

        hist_trunc = HistoricalDataManager(db_path=self.tmp_path / "bt_trunc.db")
        hist_pert = HistoricalDataManager(db_path=self.tmp_path / "bt_pert.db")
        hist_trunc.download(
            symbol="HDFCBANK", exchange="NSE", timeframe="1day",
            from_date=bars[0]["trade_date"], to_date=cut_date,
            provider="upstox", adjustment_mode="raw",
            fetcher=lambda *a, **k: bars[:cut],
        )
        hist_pert.download(
            symbol="HDFCBANK", exchange="NSE", timeframe="1day",
            from_date=pert_bars[0]["trade_date"], to_date=pert_bars[-1]["trade_date"],
            provider="upstox", adjustment_mode="raw",
            fetcher=lambda *a, **k: pert_bars,
        )

        eng_trunc = BacktestEngine(hist_manager=hist_trunc)
        eng_pert = BacktestEngine(hist_manager=hist_pert)

        for strat_id in strategy_ids:
            res_t = eng_trunc.run(
                symbol="HDFCBANK",
                exchange="NSE",
                strategy=strat_id,
                timeframe="1day",
                from_date=bars[0]["trade_date"],
                to_date=cut_date,
                adjustment_mode="raw",
                provider="upstox",
                charges_profile="zero",
                execution_profile="zero",
                enforce_min_warmup=False,
            )
            res_p = eng_pert.run(
                symbol="HDFCBANK",
                exchange="NSE",
                strategy=strat_id,
                timeframe="1day",
                from_date=pert_bars[0]["trade_date"],
                to_date=pert_bars[-1]["trade_date"],
                adjustment_mode="raw",
                provider="upstox",
                charges_profile="zero",
                execution_profile="zero",
                enforce_min_warmup=False,
            )

            # Filter trades that opened AND closed strictly before cut_date (not forced EOD exit on last bar)
            def _closed_before_cut(trades: List[Dict[str, Any]]) -> List[Tuple[Any, ...]]:
                out = []
                for tr in trades:
                    ed = str(tr.get("entry_date") or "")[:10]
                    xd = str(tr.get("exit_date") or "")[:10]
                    reason = str(tr.get("exit_reason") or "")
                    if ed < cut_date and xd < cut_date and reason != "END_OF_BACKTEST":
                        out.append((
                            ed,
                            xd,
                            tr.get("side"),
                            int(tr.get("quantity") or 0),
                            round(float(tr.get("entry_price") or 0.0), 2),
                            round(float(tr.get("exit_price") or 0.0), 2),
                            reason,
                        ))
                return out

            self.assertEqual(
                _closed_before_cut(res_t.get("trades") or []),
                _closed_before_cut(res_p.get("trades") or []),
                f"Strategy '{strat_id}' changed historical trades when future bars after {cut_date} were perturbed!",
            )

            # Also verify raw strategy signal series directly via strategy_registry.create()
            strat_obj = strategy_registry.create(strat_id)
            if hasattr(strat_obj, "generate_signals"):
                sig_trunc = strat_obj.generate_signals(bars[:cut], {}, backend="builtin")
                sig_pert = strat_obj.generate_signals(pert_bars, {}, backend="builtin")
                if isinstance(sig_trunc, dict) and isinstance(sig_pert, dict):
                    for key in ("entries", "exits", "short_entries", "short_exits"):
                        if key in sig_trunc and key in sig_pert:
                            self.assertEqual(
                                list(sig_trunc[key])[:cut],
                                list(sig_pert[key])[:cut],
                                f"Strategy '{strat_id}' signal '{key}' leaked future bars at cut={cut}",
                            )


if __name__ == "__main__":
    unittest.main()
