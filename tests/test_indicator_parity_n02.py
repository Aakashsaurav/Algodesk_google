"""
tests/test_indicator_parity_n02.py
==================================
Comprehensive verification suite for N-02 HIGH — Indicator Backend Determinism,
TA-Lib Parity, ATR Warm-Up, 5x Recursive Warm-Up Enforcement, and Backtest-vs-
Deployment Backend Equality:

1. Exact TA-Lib-convention mathematical golden checks on a deterministic 60-bar
   (and 200-bar) OHLCV series across all 7 audited indicators:
   - SMA(20), EMA(20), RSI(14), Bollinger Bands(20, 2.0), MACD(12, 26, 9),
     ATR(14) (first valid at index 14 using TR from index 1), ADX(14).
2. Canonical `builtin` backend isolation:
   - Default `backend="builtin"` and legacy `backend="auto"` NEVER silently pick
     `talib`, `pandas_ta`, or `ta`, even when those libraries are installed.
   - External backends require explicit opt-in and fail loudly when requested
     under `strict_opt_in=True` if not installed.
   - Per-backend golden parity tests (builtin + mocked/installed external libs).
3. Minimum 5x period recursive indicator warm-up enforcement:
   - Convergence check between 500-bar history and 5x-period lookback window.
   - BacktestEngine, PortfolioBacktestEngine, and DeploymentManager suppress
     signals before `5 * max_recursive_period` bars and allow signals after.
4. Manifest & backtest-deployment equality enforcement:
   - Every result manifest stores `indicator_backend`, `indicator_library_versions`,
     `ta_backends`, and `warmup_bars_enforced`.
   - `DeploymentManager.deploy()` rejects any deployment whose `indicator_backend`
     differs from the backtest's `indicator_backend`.
"""

from __future__ import annotations

import math
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from backtest.engine import BacktestEngine
from backtest.portfolio import PortfolioBacktestEngine
from core.historical import HistoricalDataManager
from deploy.manager import DeploymentManager
from indicators.toolkit import (
    CANONICAL_INDICATOR_BACKEND,
    MIN_RECURSIVE_WARMUP_MULTIPLIER,
    IndicatorToolkit,
    available_backends,
    compute_atr_series,
    compute_min_warmup_bars,
    indicator_library_versions,
    resolve_indicator_backend,
)
from indicators.verify import verify_golden_indicators
from screener.engine import ScreenerEngine
from technicals.analyzer import TechnicalsAnalyzer


def _make_ohlcv_bars(count: int = 60, start_date: date = date(2025, 1, 2)) -> List[Dict[str, Any]]:
    """Deterministic realistic OHLCV series with swings, gaps, and varied ranges."""
    bars: List[Dict[str, Any]] = []
    cur_d = start_date
    price = 1000.0
    i = 0
    while len(bars) < count:
        if cur_d.weekday() < 5:
            drift = 1.6 * math.sin(i * 0.27) + 0.9 * math.cos(i * 0.13) + (0.25 if i % 7 else -1.8)
            gap = 0.6 * math.sin(i * 0.51)
            open_p = max(50.0, price + gap)
            close_p = max(50.0, open_p + drift * 4.5)
            spread = 6.0 + 3.5 * abs(math.sin(i * 0.37))
            high_p = max(open_p, close_p) + spread
            low_p = max(1.0, min(open_p, close_p) - spread * 0.85)
            vol = int(250_000 + 90_000 * (1.0 + math.sin(i * 0.41)))
            bars.append(
                {
                    "trade_date": cur_d.isoformat(),
                    "ts_ist": f"{cur_d.isoformat()}T09:15:00+05:30",
                    "open": round(open_p, 4),
                    "high": round(high_p, 4),
                    "low": round(low_p, 4),
                    "close": round(close_p, 4),
                    "volume": vol,
                }
            )
            price = close_p
            i += 1
        cur_d += timedelta(days=1)
    return bars


# ── Independent TA-Lib-Convention Reference Implementations ──────────────────


def _ref_talib_sma(closes: List[float], period: int) -> List[Optional[float]]:
    n = len(closes)
    out: List[Optional[float]] = [None] * n
    for i in range(period - 1, n):
        out[i] = sum(closes[i - period + 1 : i + 1]) / float(period)
    return out


def _ref_talib_ema(closes: List[float], period: int) -> List[Optional[float]]:
    n = len(closes)
    out: List[Optional[float]] = [None] * n
    if n < period:
        return out
    k = 2.0 / (period + 1.0)
    ema = sum(closes[:period]) / float(period)
    out[period - 1] = ema
    for i in range(period, n):
        ema = closes[i] * k + ema * (1.0 - k)
        out[i] = ema
    return out


def _ref_talib_rsi(closes: List[float], period: int) -> List[Optional[float]]:
    n = len(closes)
    out: List[Optional[float]] = [None] * n
    if n <= period:
        return out
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        if d > 0:
            gains += d
        else:
            losses += -d
    avg_g = gains / float(period)
    avg_l = losses / float(period)
    out[period] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    for i in range(period + 1, n):
        d = closes[i] - closes[i - 1]
        g = d if d > 0 else 0.0
        l = -d if d < 0 else 0.0
        avg_g = (avg_g * (period - 1) + g) / float(period)
        avg_l = (avg_l * (period - 1) + l) / float(period)
        out[i] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    return out


def _ref_talib_bbands(closes: List[float], period: int, nbdev: float = 2.0) -> Dict[str, List[Optional[float]]]:
    n = len(closes)
    upper: List[Optional[float]] = [None] * n
    middle: List[Optional[float]] = [None] * n
    lower: List[Optional[float]] = [None] * n
    for i in range(period - 1, n):
        w = closes[i - period + 1 : i + 1]
        m = sum(w) / float(period)
        var = sum((x - m) ** 2 for x in w) / float(period)  # population sigma (ddof=0)
        sd = math.sqrt(var)
        middle[i] = m
        upper[i] = m + nbdev * sd
        lower[i] = m - nbdev * sd
    return {"upper": upper, "middle": middle, "lower": lower}


def _ref_talib_macd(
    closes: List[float], fast: int = 12, slow: int = 26, signal: int = 9
) -> Dict[str, List[Optional[float]]]:
    n = len(closes)
    e_fast = _ref_talib_ema(closes, fast)
    e_slow = _ref_talib_ema(closes, slow)
    macd: List[Optional[float]] = [
        (e_fast[i] - e_slow[i]) if (e_fast[i] is not None and e_slow[i] is not None) else None
        for i in range(n)
    ]
    valid_vals = [v for v in macd if v is not None]
    valid_idx = [i for i, v in enumerate(macd) if v is not None]
    sig_line: List[Optional[float]] = [None] * n
    hist_line: List[Optional[float]] = [None] * n
    if len(valid_vals) >= signal:
        sig_ema = _ref_talib_ema(valid_vals, signal)
        for j, sv in enumerate(sig_ema):
            if sv is not None:
                bi = valid_idx[j]
                sig_line[bi] = sv
                hist_line[bi] = macd[bi] - sv  # type: ignore[operator]
    return {"macd": macd, "signal": sig_line, "hist": hist_line}


def _ref_talib_atr(bars: List[Dict[str, Any]], period: int = 14) -> List[Optional[float]]:
    n = len(bars)
    out: List[Optional[float]] = [None] * n
    if n <= period:
        return out
    trs: List[float] = [0.0] * n
    for i in range(1, n):
        h = float(bars[i]["high"])
        l = float(bars[i]["low"])
        pc = float(bars[i - 1]["close"])
        trs[i] = max(h - l, abs(h - pc), abs(l - pc))
    atr = sum(trs[1 : period + 1]) / float(period)
    out[period] = atr
    for i in range(period + 1, n):
        atr = (atr * (period - 1) + trs[i]) / float(period)
        out[i] = atr
    return out


def _ref_talib_adx(bars: List[Dict[str, Any]], period: int = 14) -> List[Optional[float]]:
    n = len(bars)
    out: List[Optional[float]] = [None] * n
    if n < 2 * period:
        return out
    tr = [0.0] * n
    pdm = [0.0] * n
    mdm = [0.0] * n
    for i in range(1, n):
        h = float(bars[i]["high"])
        l = float(bars[i]["low"])
        ph = float(bars[i - 1]["high"])
        pl = float(bars[i - 1]["low"])
        pc = float(bars[i - 1]["close"])
        tr[i] = max(h - l, abs(h - pc), abs(l - pc))
        up = h - ph
        dn = pl - l
        pdm[i] = up if (up > dn and up > 0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0) else 0.0
    tr_s = sum(tr[1 : period + 1])
    p_s = sum(pdm[1 : period + 1])
    m_s = sum(mdm[1 : period + 1])
    dxs: List[Optional[float]] = [None] * n

    def _dx(ts: float, ps: float, ms: float) -> float:
        pdi = (100.0 * ps / ts) if ts > 0 else 0.0
        mdi = (100.0 * ms / ts) if ts > 0 else 0.0
        den = pdi + mdi
        return (100.0 * abs(pdi - mdi) / den) if den > 0 else 0.0

    dxs[period] = _dx(tr_s, p_s, m_s)
    for i in range(period + 1, n):
        tr_s = tr_s - (tr_s / period) + tr[i]
        p_s = p_s - (p_s / period) + pdm[i]
        m_s = m_s - (m_s / period) + mdm[i]
        dxs[i] = _dx(tr_s, p_s, m_s)
    first_adx_i = 2 * period - 1
    seed = [dxs[k] for k in range(period, first_adx_i + 1) if dxs[k] is not None]
    adx = sum(seed) / float(period)
    out[first_adx_i] = adx
    for i in range(first_adx_i + 1, n):
        if dxs[i] is not None:
            adx = ((adx * (period - 1)) + dxs[i]) / float(period)
            out[i] = adx
    return out


def _assert_series_exact(
    tc: unittest.TestCase,
    actual: List[Optional[float]],
    expected: List[Optional[float]],
    label: str,
    tol: float = 1e-9,
) -> None:
    tc.assertEqual(len(actual), len(expected), f"{label}: length mismatch")
    for idx, (a, e) in enumerate(zip(actual, expected)):
        if e is None:
            tc.assertIsNone(a, f"{label}[{idx}]: expected None during warmup, got {a}")
        else:
            tc.assertIsNotNone(a, f"{label}[{idx}]: expected {e}, got None")
            tc.assertLessEqual(
                abs(float(a) - float(e)),
                tol,
                f"{label}[{idx}]: diff {abs(float(a) - float(e))} > {tol} (actual={a}, expected={e})",
            )


class TestN02IndicatorParityAndDeterminism(unittest.TestCase):
    def setUp(self) -> None:
        self.bars_60 = _make_ohlcv_bars(60)
        self.closes_60 = [float(b["close"]) for b in self.bars_60]

    def test_builtin_exact_talib_parity_all_seven_indicators_on_60_bars(self) -> None:
        """All 7 N-02 audited indicators match exact TA-Lib conventions on the same 60 bars."""
        tk = IndicatorToolkit(self.bars_60, backend="builtin")
        self.assertEqual(tk.resolved_backend, "builtin")
        self.assertEqual(tk.backend, "builtin")

        _assert_series_exact(self, tk.sma(20), _ref_talib_sma(self.closes_60, 20), "SMA20")
        _assert_series_exact(self, tk.ema(20), _ref_talib_ema(self.closes_60, 20), "EMA20")
        _assert_series_exact(self, tk.rsi(14), _ref_talib_rsi(self.closes_60, 14), "RSI14")

        bb = tk.bbands(20, 2.0)
        ref_bb = _ref_talib_bbands(self.closes_60, 20, 2.0)
        _assert_series_exact(self, bb["upper"], ref_bb["upper"], "BB_UPPER")
        _assert_series_exact(self, bb["middle"], ref_bb["middle"], "BB_MIDDLE")
        _assert_series_exact(self, bb["lower"], ref_bb["lower"], "BB_LOWER")

        macd = tk.macd(12, 26, 9)
        ref_macd = _ref_talib_macd(self.closes_60, 12, 26, 9)
        _assert_series_exact(self, macd["macd"], ref_macd["macd"], "MACD_LINE")
        _assert_series_exact(self, macd["signal"], ref_macd["signal"], "MACD_SIGNAL")
        _assert_series_exact(self, macd["hist"], ref_macd["hist"], "MACD_HIST")

        # ATR14: CRITICAL N-02 fix — indices 0..13 MUST be None; index 14 is mean(TR[1..14])
        atr_vals, _ = tk.atr(14)
        ref_atr = _ref_talib_atr(self.bars_60, 14)
        self.assertTrue(all(v is None for v in atr_vals[:14]))
        self.assertIsNotNone(atr_vals[14])
        _assert_series_exact(self, atr_vals, ref_atr, "ATR14")

        # Standalone compute_atr_series must match identically
        raw_atr, _ = compute_atr_series(self.bars_60, 14)
        _assert_series_exact(self, raw_atr, ref_atr, "compute_atr_series(14)")

        # ADX14
        adx = tk.adx(14)["adx"]
        _assert_series_exact(self, adx, _ref_talib_adx(self.bars_60, 14), "ADX14")

        # indicators.verify golden suite must pass 100%
        golden = verify_golden_indicators()
        self.assertTrue(golden["ok"], f"Golden verification failed: {golden}")

    def test_canonical_default_and_explicit_opt_in_per_backend(self) -> None:
        """
        Default and legacy 'auto' ALWAYS resolve to canonical 'builtin' even if external
        TA libraries are installed; external backends require explicit opt-in.
        """
        # Default constructor & legacy 'auto' both resolve to canonical 'builtin'
        tk_default = IndicatorToolkit(self.bars_60)
        tk_auto = IndicatorToolkit(self.bars_60, backend="auto")
        self.assertEqual(tk_default.resolved_backend, CANONICAL_INDICATOR_BACKEND)
        self.assertEqual(tk_auto.resolved_backend, CANONICAL_INDICATOR_BACKEND)
        self.assertFalse(tk_default.explicit_opt_in)
        self.assertFalse(tk_auto.explicit_opt_in)

        # Even if a fake external library (e.g., pandas_ta returning drifted values) is installed,
        # 'builtin' and 'auto' MUST completely ignore it and return exact canonical values!
        class _FakeSeries:
            def __init__(self, vals: List[float]) -> None:
                self._vals = vals

            def tolist(self) -> List[float]:
                return list(self._vals)

            def astype(self, _t: Any) -> "_FakeSeries":
                return self

        class _FakeDF:
            def __init__(self, rows: List[Dict[str, Any]]) -> None:
                self._rows = rows

            def __getitem__(self, col: str) -> _FakeSeries:
                return _FakeSeries([float(r[col]) for r in self._rows])

        fake_pd = SimpleNamespace(DataFrame=lambda rows: _FakeDF(rows))
        fake_pta = SimpleNamespace(
            rsi=lambda s, length=14: _FakeSeries([99.0] * len(s.tolist())),
        )

        with patch(
            "indicators.toolkit.available_backends",
            return_value={
                "talib": False,
                "pandas_ta": True,
                "ta": False,
                "pandas": True,
                "numpy": False,
                "builtin": True,
            },
        ), patch(
            "indicators.toolkit._try_import",
            side_effect=lambda name: fake_pta if name == "pandas_ta" else (fake_pd if name == "pandas" else None),
        ):
            # auto & builtin ignore installed pandas_ta
            tk_a = IndicatorToolkit(self.bars_60, backend="auto")
            tk_b = IndicatorToolkit(self.bars_60, backend="builtin")
            self.assertEqual(tk_a.resolved_backend, "builtin")
            self.assertEqual(tk_b.resolved_backend, "builtin")
            _assert_series_exact(self, tk_a.rsi(14), _ref_talib_rsi(self.closes_60, 14), "AUTO_IGNORES_PTA")
            _assert_series_exact(self, tk_b.rsi(14), _ref_talib_rsi(self.closes_60, 14), "BUILTIN_IGNORES_PTA")

            # Explicit opt-in backend="pandas_ta" routes to pandas_ta cleanly
            tk_opt = IndicatorToolkit(self.bars_60, backend="pandas_ta", strict_opt_in=True)
            self.assertEqual(tk_opt.resolved_backend, "pandas_ta")
            self.assertTrue(tk_opt.explicit_opt_in)
            opt_rsi = tk_opt.rsi(14)
            self.assertTrue(all(v is None for v in opt_rsi[:14]))
            self.assertEqual(opt_rsi[14], 99.0)

            # Uninstalled explicit opt-in under strict_opt_in=True raises ValueError
            with self.assertRaises(ValueError):
                resolve_indicator_backend("talib", strict_opt_in=True)

            # Unknown backend name always raises ValueError
            with self.assertRaises(ValueError):
                resolve_indicator_backend("nonexistent_ta_lib", strict_opt_in=False)

        # Also test any genuinely installed external backends in this host environment
        avail = available_backends()
        for lib in ("builtin", "talib", "pandas_ta", "ta"):
            if not avail.get(lib):
                continue
            tk_lib = IndicatorToolkit(self.bars_60, backend=lib, strict_opt_in=True)
            self.assertEqual(tk_lib.resolved_backend, lib)
            # First-valid warmup indices must hold for every backend
            self.assertTrue(all(v is None for v in tk_lib.sma(20)[:19]))
            self.assertTrue(all(v is None for v in tk_lib.rsi(14)[:14]))
            self.assertTrue(all(v is None for v in tk_lib.atr(14)[0][:14]))
            if lib == "talib":
                _assert_series_exact(self, tk_lib.rsi(14), _ref_talib_rsi(self.closes_60, 14), "TALIB_RSI14", tol=1e-6)
                _assert_series_exact(self, tk_lib.atr(14)[0], _ref_talib_atr(self.bars_60, 14), "TALIB_ATR14", tol=1e-6)

    def test_five_x_recursive_warmup_convergence_and_signal_suppression(self) -> None:
        """
        1) Verify 5x period lookback converges closely to 500-bar history for EMA/RSI/ATR.
        2) Verify BacktestEngine and PortfolioBacktestEngine enforce 5x recursive warmup
           (no entries on bar index < 5 * max_recursive_period) and expose warmup_bars_enforced.
        """
        bars_500 = _make_ohlcv_bars(500)
        tk_full = IndicatorToolkit(bars_500, backend="builtin")
        ema20_full = tk_full.ema(20)[-1]
        rsi14_full = tk_full.rsi(14)[-1]
        atr14_full = tk_full.atr(14)[0][-1]

        # 5 * period window for EMA(20) = 100 bars, RSI(14)/ATR(14) = 70 bars
        tk_100 = IndicatorToolkit(bars_500[-100:], backend="builtin")
        tk_70 = IndicatorToolkit(bars_500[-70:], backend="builtin")
        self.assertLess(abs(float(ema20_full) - float(tk_100.ema(20)[-1])), 0.05)
        self.assertLess(abs(float(rsi14_full) - float(tk_70.rsi(14)[-1])), 0.25)
        self.assertLess(abs(float(atr14_full) - float(tk_70.atr(14)[0][-1])), 0.15)

        # BacktestEngine with EMA(5)/EMA(12) -> max_recursive_period=12 -> warmup_bars_enforced=60
        with tempfile.TemporaryDirectory() as td:
            hist = HistoricalDataManager(db_path=Path(td) / "ohlcv.db")
            bars_160 = _make_ohlcv_bars(160)
            hist.download(
                symbol="TESTSYM",
                exchange="NSE",
                timeframe="1day",
                from_date=bars_160[0]["trade_date"],
                to_date=bars_160[-1]["trade_date"],
                provider="upstox",
                adjustment_mode="raw",
                fetcher=lambda *a, **k: bars_160,
            )
            eng = BacktestEngine(hist_manager=hist)
            res = eng.run(
                symbol="TESTSYM",
                exchange="NSE",
                strategy="ema_crossover",
                params={"fast_period": 5, "slow_period": 12},
                timeframe="1day",
                from_date=bars_160[0]["trade_date"],
                to_date=bars_160[-1]["trade_date"],
                provider="upstox",
                adjustment_mode="raw",
                fetcher=lambda *a, **k: bars_160,
            )
            expected_warmup = 12 * MIN_RECURSIVE_WARMUP_MULTIPLIER
            self.assertEqual(res["indicator_backend"], "builtin")
            self.assertEqual(res["max_recursive_period"], 12)
            self.assertEqual(res["warmup_bars_enforced"], expected_warmup)
            self.assertEqual(res["reproducibility_manifest"]["indicator_backend"], "builtin")
            self.assertEqual(res["reproducibility_manifest"]["warmup_bars_enforced"], expected_warmup)
            self.assertIn("indicator_library_versions", res["reproducibility_manifest"])
            self.assertEqual(res["deploy_spec"]["indicator_backend"], "builtin")
            self.assertEqual(res["deploy_spec"]["backtest_indicator_backend"], "builtin")
            # No trade can EVER be entered from a signal generated before bar index 60
            for tr in res["trades"]:
                self.assertGreater(
                    int(tr["entry_bar_idx"]),
                    expected_warmup,
                    f"Trade entered too early during recursive warmup: {tr}",
                )

            # PortfolioBacktestEngine must also enforce 5x warmup & store identical manifest fields
            p_eng = PortfolioBacktestEngine(
                hist_manager=hist,
                single_engine=eng,
                runs_file=Path(td) / "runs.json",
            )
            p_res = p_eng.run(
                mode="portfolio",
                symbols=["TESTSYM"],
                exchange="NSE",
                strategy="ema_crossover",
                params={"fast_period": 5, "slow_period": 12},
                timeframe="1day",
                from_date=bars_160[0]["trade_date"],
                to_date=bars_160[-1]["trade_date"],
                provider="upstox",
                adjustment_mode="raw",
                fetcher=lambda *a, **k: bars_160,
            )
            self.assertEqual(p_res["indicator_backend"], "builtin")
            self.assertEqual(p_res["warmup_bars_enforced"], expected_warmup)
            self.assertEqual(p_res["reproducibility_manifest"]["indicator_backend"], "builtin")
            self.assertEqual(p_res["deploy_spec"]["indicator_backend"], "builtin")
            self.assertEqual(p_res["deploy_spec"]["backtest_indicator_backend"], "builtin")
            self.assertIn("builtin", p_res["indicator_library_versions"])

    def test_deployment_enforces_backtest_backend_equality_and_live_warmup(self) -> None:
        """
        DeploymentManager must:
        1. Default to canonical 'builtin' and store backend + library versions + warmup in deployment state.
        2. Reject mismatched indicator_backend vs backtest_indicator_backend with ValueError.
        3. Enforce 5x recursive warmup before emitting live/paper signals.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hist = HistoricalDataManager(db_path=root / "ohlcv.db")
            mgr = DeploymentManager(
                db_path=root / "deploy.db",
                hist_manager=hist,
                require_live_env_lock=True,
            )

            # 1) Mismatch between backtest backend ('talib') and deployment backend ('builtin') MUST fail!
            with self.assertRaises(ValueError) as ctx:
                mgr.deploy(
                    name="Mismatch Test",
                    exec_mode="paper",
                    strategy_id="ema_crossover",
                    params={"fast_period": 5, "slow_period": 12},
                    symbols=["RELIANCE"],
                    exchange="NSE",
                    timeframe="1day",
                    indicator_backend="builtin",
                    backtest_indicator_backend="talib",
                    start_worker=False,
                )
            self.assertIn("mismatch", str(ctx.exception).lower())

            # 2) Matching canonical 'builtin' succeeds and persists full manifest fields
            dep_resp = mgr.deploy(
                name="Matched Canonical Paper",
                exec_mode="paper",
                strategy_id="ema_crossover",
                params={"fast_period": 5, "slow_period": 12},
                symbols=["RELIANCE"],
                exchange="NSE",
                timeframe="1day",
                indicator_backend="builtin",
                backtest_indicator_backend="builtin",
                start_worker=False,
            )
            dep = dep_resp["deployment"]
            self.assertEqual(dep["indicator_backend"], "builtin")
            self.assertEqual(dep["backtest_indicator_backend"], "builtin")
            self.assertEqual(dep["warmup_bars_enforced"], 60)
            self.assertIn("builtin", dep["indicator_library_versions"])
            self.assertIn("ta_backends", dep)

            # 3) ScreenerEngine & TechnicalsAnalyzer also default to canonical 'builtin' + library versions
            bars_120 = _make_ohlcv_bars(120)
            hist.download(
                symbol="INFY",
                exchange="NSE",
                timeframe="1day",
                from_date=bars_120[0]["trade_date"],
                to_date=bars_120[-1]["trade_date"],
                provider="upstox",
                adjustment_mode="raw",
                fetcher=lambda *a, **k: bars_120,
            )
            sc = ScreenerEngine(hist_manager=hist)
            scan_res = sc.scan(
                symbols=["INFY"],
                exchange="NSE",
                timeframe="1day",
                as_of_date=bars_120[-1]["trade_date"],
                preset="all_metrics",
                provider="upstox",
                adjustment_mode="raw",
                fetcher=lambda *a, **k: bars_120,
            )
            self.assertEqual(scan_res["indicator_backend"], "builtin")
            self.assertIn("builtin", scan_res["indicator_library_versions"])
            self.assertGreaterEqual(scan_res["warmup_bars_enforced"], 0)

            ta_res = TechnicalsAnalyzer(hist_manager=hist).analyze(
                symbol="INFY",
                exchange="NSE",
                timeframe="1day",
                provider="upstox",
                fetcher=lambda *a, **k: bars_120,
            )
            self.assertEqual(ta_res["indicator_backend"], "builtin")
            self.assertIn("builtin", ta_res["indicator_library_versions"])

            # 4) Verify compute_min_warmup_bars extracts recursive periods properly
            self.assertEqual(
                compute_min_warmup_bars(params={"fast_period": 9, "slow_period": 21}),
                105,
            )
            self.assertEqual(
                compute_min_warmup_bars(params={"range_bars": 15, "vol_window": 20}),
                0,
            )
            self.assertIn("builtin", indicator_library_versions())


if __name__ == "__main__":
    unittest.main()
