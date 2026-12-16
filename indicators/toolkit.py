"""
indicators/toolkit.py
=====================
Unified Technical Analysis Indicator Toolkit supporting:
1. TA-Lib (`talib`) when installed
2. `pandas-ta` (`pandas_ta`) when installed
3. `ta` (`ta` library) when installed
4. Pure O(N) Python fallbacks (zero dependencies, MacBook Air M2 RAM-friendly)

Custom screens in `screener/screens/*.py` and strategies in
`backtest/strategies/*.py` can use high-level methods (`tk.rsi(14)`,
`tk.macd()`, `tk.bbands()`, `tk.supertrend()`, `tk.adx()`, etc.) OR access
`tk.talib`, `tk.pta`, `tk.ta`, `tk.df`, `tk.np` directly when installed.
"""

from __future__ import annotations

import importlib
import math
import platform
import sys
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Tuple

CANONICAL_INDICATOR_BACKEND = "builtin"
EXTERNAL_INDICATOR_BACKENDS = ("talib", "pandas_ta", "ta")
VALID_INDICATOR_BACKENDS = ("builtin", "talib", "pandas_ta", "ta")
BUILTIN_INDICATOR_VERSION = "1.1.0-talib-parity"
MIN_RECURSIVE_WARMUP_MULTIPLIER = 5
RECURSIVE_INDICATOR_TYPES = frozenset(
    {
        "ema",
        "rsi",
        "atr",
        "atr_pct",
        "adx",
        "plus_di",
        "minus_di",
        "macd",
        "macd_signal",
        "macd_hist",
        "supertrend",
        "supertrend_dir",
    }
)


_MODULE_PROBE_CACHE: Dict[str, Tuple[Any, str, str]] = {}


def _probe_module(name: str, *, force: bool = False) -> Tuple[Any, str, str]:
    """
    Safely import an optional indicator/dataframe library and return
    `(module_or_None, version_str, error_str)`.

    Catches *all* exceptions (not just `ImportError`) so ABI mismatches,
    missing shared C libraries, or NumPy 2.x deprecations never crash startup
    and surface clear diagnostics in the UI.
    """
    if not force and name in _MODULE_PROBE_CACHE:
        return _MODULE_PROBE_CACHE[name]

    # Compatibility shim: pandas-ta <= 0.3.14b imports `from numpy import NaN as npNaN`,
    # which was removed in NumPy 2.0. Restore the alias safely before importing pandas_ta.
    if name == "pandas_ta":
        np_mod, _, _ = _probe_module("numpy", force=force)
        if np_mod is not None and not hasattr(np_mod, "NaN"):
            try:
                setattr(np_mod, "NaN", np_mod.nan)
            except Exception:
                pass

    try:
        mod = importlib.import_module(name)
        ver = str(
            getattr(mod, "__version__", "")
            or getattr(mod, "version", "")
            or ""
        ).strip()
        result = (mod, ver, "")
    except Exception as exc:
        result = (None, "", f"{type(exc).__name__}: {exc}")

    _MODULE_PROBE_CACHE[name] = result
    return result


def refresh_backend_cache() -> None:
    """Clear cached import probe results so newly installed packages are re-detected."""
    _MODULE_PROBE_CACHE.clear()


def _try_import(name: str) -> Any:
    mod, _, _ = _probe_module(name)
    return mod


def available_backends() -> Dict[str, bool]:
    """Probe installed optional TA and DataFrame libraries dynamically."""
    has_np = _try_import("numpy") is not None
    has_pd = _try_import("pandas") is not None
    return {
        "talib": (_try_import("talib") is not None) and has_np,
        "pandas_ta": (_try_import("pandas_ta") is not None) and has_pd,
        "ta": (_try_import("ta") is not None) and has_pd,
        "pandas": has_pd,
        "numpy": has_np,
        "builtin": True,
    }


def backend_diagnostics() -> Dict[str, Any]:
    """Return active Python interpreter path plus per-library import status & errors."""
    np_mod, np_ver, np_err = _probe_module("numpy")
    pd_mod, pd_ver, pd_err = _probe_module("pandas")
    tl_mod, tl_ver, tl_err = _probe_module("talib")
    pta_mod, pta_ver, pta_err = _probe_module("pandas_ta")
    ta_mod, ta_ver, ta_err = _probe_module("ta")

    def _entry(mod: Any, ver: str, err: str, dep_ok: bool = True, dep_name: str = "") -> Dict[str, Any]:
        avail = (mod is not None) and dep_ok
        reason = err
        if mod is not None and not dep_ok:
            reason = f"Requires {dep_name} to be installed alongside this library"
        return {"available": avail, "version": ver, "error": reason}

    return {
        "python_executable": sys.executable,
        "python_version": platform.python_version(),
        "backends": {
            "talib": _entry(tl_mod, tl_ver, tl_err, dep_ok=np_mod is not None, dep_name="numpy"),
            "pandas_ta": _entry(pta_mod, pta_ver, pta_err, dep_ok=pd_mod is not None, dep_name="pandas"),
            "ta": _entry(ta_mod, ta_ver, ta_err, dep_ok=pd_mod is not None, dep_name="pandas"),
            "pandas": _entry(pd_mod, pd_ver, pd_err),
            "numpy": _entry(np_mod, np_ver, np_err),
            "builtin": {"available": True, "version": BUILTIN_INDICATOR_VERSION, "error": ""},
        },
        "canonical_default": CANONICAL_INDICATOR_BACKEND,
    }


def indicator_library_versions() -> Dict[str, str]:
    """Return deterministic version map of canonical builtin and optional TA libraries."""
    diag = backend_diagnostics()
    versions: Dict[str, str] = {
        "builtin": BUILTIN_INDICATOR_VERSION,
        "python": str(diag.get("python_version") or platform.python_version()),
    }
    b_map = diag.get("backends") or {}
    for lib in ("talib", "pandas_ta", "ta", "pandas", "numpy"):
        info = b_map.get(lib) or {}
        if info.get("available"):
            versions[lib] = str(info.get("version") or "installed")
        else:
            versions[lib] = "not_installed"
    return versions


def resolve_indicator_backend(
    backend: Optional[str] = None,
    *,
    strict_opt_in: bool = False,
) -> Tuple[str, str, bool]:
    """
    Resolve an indicator backend name into `(resolved_backend, requested_backend, explicit_opt_in)`.

    - `None`, `""`, `"builtin"`, and legacy `"auto"` ALWAYS resolve to canonical `"builtin"`,
      guaranteeing identical TA-Lib-equivalent numbers regardless of installed packages.
    - External libraries (`"talib"`, `"pandas_ta"`, `"ta"`) require explicit opt-in.
    - If `strict_opt_in=True` and an explicitly requested external backend is not installed,
      raises `ValueError` instead of silently changing semantics.
    """
    raw = str(backend or "").strip().lower()
    if raw in {"", "builtin", "auto"}:
        return CANONICAL_INDICATOR_BACKEND, (raw or CANONICAL_INDICATOR_BACKEND), False
    if raw not in EXTERNAL_INDICATOR_BACKENDS:
        raise ValueError(
            f"Unknown indicator backend '{backend}'. "
            f"Valid options: {', '.join(VALID_INDICATOR_BACKENDS)} (canonical default: '{CANONICAL_INDICATOR_BACKEND}')."
        )
    avail = bool(available_backends().get(raw, False))
    if not avail:
        if strict_opt_in:
            raise ValueError(
                f"Explicitly opted-in indicator backend '{raw}' is not installed in this environment. "
                f"Use canonical '{CANONICAL_INDICATOR_BACKEND}' or install '{raw}'."
            )
        return CANONICAL_INDICATOR_BACKEND, raw, False
    return raw, raw, True


def build_indicator_backend_manifest(
    requested: Optional[str] = None,
    resolved: Optional[str] = None,
    *,
    warmup_bars_enforced: int = 0,
    max_recursive_period: int = 0,
    warmup_multiplier: int = MIN_RECURSIVE_WARMUP_MULTIPLIER,
) -> Dict[str, Any]:
    """Build a reproducible manifest entry capturing the exact indicator backend and library versions."""
    res_auto, req_name, opt_in = resolve_indicator_backend(requested, strict_opt_in=False)
    eff_resolved = str(resolved or res_auto).strip().lower() or CANONICAL_INDICATOR_BACKEND
    eff_opt_in = eff_resolved in EXTERNAL_INDICATOR_BACKENDS
    return {
        "indicator_backend": eff_resolved,
        "indicator_backend_requested": req_name,
        "explicit_opt_in": bool(opt_in or eff_opt_in),
        "canonical_default": CANONICAL_INDICATOR_BACKEND,
        "library_versions": indicator_library_versions(),
        "ta_backends": available_backends(),
        "warmup_multiplier": int(warmup_multiplier),
        "max_recursive_period": int(max_recursive_period),
        "warmup_bars_enforced": int(warmup_bars_enforced),
    }


def _extract_recursive_period_from_rule(node: Any) -> int:
    max_p = 0
    if isinstance(node, dict):
        ind_type = str(node.get("indicator") or node.get("type") or "").strip().lower()
        if ind_type in RECURSIVE_INDICATOR_TYPES:
            for k in ("period", "slow", "fast", "signal", "length", "window", "atr_period", "ema_period"):
                v = node.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool) and int(v) > 0:
                    max_p = max(max_p, int(v))
        for val in node.values():
            if isinstance(val, (dict, list)):
                max_p = max(max_p, _extract_recursive_period_from_rule(val))
    elif isinstance(node, list):
        for item in node:
            max_p = max(max_p, _extract_recursive_period_from_rule(item))
    return max_p


def extract_max_recursive_period(
    params: Optional[Dict[str, Any]] = None,
    rule_def: Optional[Dict[str, Any]] = None,
) -> int:
    """
    Estimate the largest recursive indicator period (EMA, RSI, ATR, ADX, MACD, Supertrend)
    from strategy/screen parameters and/or a visual rule definition.
    """
    max_p = _extract_recursive_period_from_rule(rule_def) if isinstance(rule_def, dict) else 0
    if isinstance(params, dict):
        recursive_key_hints = (
            "ema",
            "rsi",
            "atr",
            "adx",
            "macd",
            "supertrend",
            "fast_period",
            "slow_period",
            "signal_period",
            "fast_ema",
            "slow_ema",
            "trend_ema",
            "ema_fast",
            "ema_slow",
            "fast",
            "slow",
        )
        non_recursive_exclusions = (
            "sma",
            "bb_",
            "bollinger",
            "vol_",
            "volume",
            "range_",
            "donchian",
            "stoch",
            "roc",
            "mult",
            "multiplier",
            "std",
            "dev",
            "pct",
            "ratio",
            "threshold",
            "oversold",
            "overbought",
            "entry",
            "exit",
            "min_",
            "max_",
            "stop",
            "target",
            "trail",
        )
        for raw_k, raw_v in params.items():
            k = str(raw_k or "").strip().lower()
            if not isinstance(raw_v, (int, float)) or isinstance(raw_v, bool):
                continue
            iv = int(raw_v)
            if iv <= 1 or iv > 1000:
                continue
            if any(ex in k for ex in non_recursive_exclusions):
                continue
            if any(hint in k for hint in recursive_key_hints):
                max_p = max(max_p, iv)
    return max_p


def compute_min_warmup_bars(
    *,
    params: Optional[Dict[str, Any]] = None,
    rule_def: Optional[Dict[str, Any]] = None,
    max_recursive_period: int = 0,
    required_bars: int = 0,
    multiplier: int = MIN_RECURSIVE_WARMUP_MULTIPLIER,
) -> int:
    """
    Compute the minimum warm-up bars required before emitting trading signals so
    recursive indicators (EMA/RSI/ATR/ADX/MACD/Supertrend) converge cleanly
    between backtest and live execution (default: `5 * max_recursive_period`).
    """
    eff_rec = max(
        int(max_recursive_period or 0),
        extract_max_recursive_period(params=params, rule_def=rule_def),
    )
    eff_mult = max(1, int(multiplier or MIN_RECURSIVE_WARMUP_MULTIPLIER))
    rec_warmup = eff_rec * eff_mult if eff_rec > 0 else 0
    return max(int(required_bars or 0), rec_warmup)


def _to_clean_list(seq: Any, expected_len: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * expected_len
    if seq is None:
        return out
    vals = list(seq)
    for i in range(min(expected_len, len(vals))):
        v = vals[i]
        if v is None:
            continue
        try:
            fv = float(v)
            if not (math.isnan(fv) or math.isinf(fv)):
                out[i] = fv
        except (TypeError, ValueError):
            continue
    return out


def _mask_warmup(series: List[Optional[float]], first_valid_idx: int) -> List[Optional[float]]:
    """Mask indices strictly before `first_valid_idx` to None so all backends share identical warm-up semantics."""
    cutoff = max(0, min(len(series), int(first_valid_idx)))
    if cutoff == 0:
        return series
    return [None if i < cutoff else series[i] for i in range(len(series))]


# ── Pure O(N) Built-In Fallbacks ──────────────────────────────────────────────


def compute_sma_series(values: List[float], period: int) -> List[Optional[float]]:
    n = len(values)
    out: List[Optional[float]] = [None] * n
    if period <= 0 or n < period:
        return out
    window_sum = sum(values[:period])
    out[period - 1] = window_sum / float(period)
    for i in range(period, n):
        window_sum += values[i] - values[i - period]
        out[i] = window_sum / float(period)
    return out


def compute_ema_series(values: List[float], period: int) -> List[Optional[float]]:
    n = len(values)
    out: List[Optional[float]] = [None] * n
    if period <= 0 or n < period:
        return out
    seed = sum(values[:period]) / float(period)
    out[period - 1] = seed
    k = 2.0 / float(period + 1)
    prev = seed
    for i in range(period, n):
        ema = (values[i] - prev) * k + prev
        out[i] = ema
        prev = ema
    return out


def compute_rsi_wilder_series(closes: List[float], period: int = 14) -> List[Optional[float]]:
    n = len(closes)
    out: List[Optional[float]] = [None] * n
    if period <= 0 or n <= period:
        return out
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        delta = closes[i] - closes[i - 1]
        if delta >= 0:
            gains += delta
        else:
            losses -= delta
    avg_gain = gains / float(period)
    avg_loss = losses / float(period)
    out[period] = 100.0 if avg_loss == 0 else (100.0 - (100.0 / (1.0 + avg_gain / avg_loss)))
    for i in range(period + 1, n):
        delta = closes[i] - closes[i - 1]
        gain = delta if delta > 0 else 0.0
        loss = -delta if delta < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / float(period)
        avg_loss = (avg_loss * (period - 1) + loss) / float(period)
        out[i] = 100.0 if avg_loss == 0 else (100.0 - (100.0 / (1.0 + avg_gain / avg_loss)))
    return out


def compute_atr_series(
    candles: List[Dict[str, Any]],
    period: int = 14,
) -> Tuple[List[Optional[float]], List[Optional[float]]]:
    """
    Wilder Average True Range matching exact TA-Lib `ATR(timeperiod=period)` convention:
    - True Range is computed from bar index 1 onward using previous close.
    - Indices `0 .. period - 1` are `None`.
    - First valid ATR value is at index `period`: `mean(TR[1 .. period])`.
    - Subsequent bars use Wilder smoothing: `ATR[i] = (ATR[i-1] * (period - 1) + TR[i]) / period`.
    """
    n = len(candles)
    atr_out: List[Optional[float]] = [None] * n
    atr_pct_out: List[Optional[float]] = [None] * n
    if n == 0 or period <= 0 or n <= period:
        return atr_out, atr_pct_out
    trs: List[float] = [0.0] * n
    for i in range(1, n):
        h = float(candles[i]["high"])
        l = float(candles[i]["low"])
        pc = float(candles[i - 1]["close"])
        trs[i] = max(h - l, abs(h - pc), abs(l - pc))
    atr = sum(trs[1 : period + 1]) / float(period)
    atr_out[period] = atr
    c_seed = float(candles[period]["close"])
    atr_pct_out[period] = (atr / c_seed) * 100.0 if c_seed > 0 else None
    for i in range(period + 1, n):
        atr = ((atr * (period - 1)) + trs[i]) / float(period)
        atr_out[i] = atr
        close_i = float(candles[i]["close"])
        atr_pct_out[i] = (atr / close_i) * 100.0 if close_i > 0 else None
    return atr_out, atr_pct_out


def compute_supertrend_series(
    candles: List[Dict[str, Any]],
    period: int = 10,
    multiplier: float = 3.0,
) -> Tuple[List[int], List[Optional[float]]]:
    n = len(candles)
    dirs: List[int] = [0] * n
    stops: List[Optional[float]] = [None] * n
    if n < period + 1:
        return dirs, stops
    atr_series, _ = compute_atr_series(candles, period=period)
    final_upper: Optional[float] = None
    final_lower: Optional[float] = None
    prev_dir = 1
    for i in range(period - 1, n):
        atr = atr_series[i]
        if atr is None:
            continue
        high = float(candles[i]["high"])
        low = float(candles[i]["low"])
        close = float(candles[i]["close"])
        hl2 = (high + low) * 0.5
        basic_upper = hl2 + multiplier * atr
        basic_lower = hl2 - multiplier * atr
        if final_upper is None or final_lower is None:
            final_upper = basic_upper
            final_lower = basic_lower
            prev_dir = 1 if close >= hl2 else -1
            dirs[i] = prev_dir
            stops[i] = final_lower if prev_dir == 1 else final_upper
            continue
        prev_close = float(candles[i - 1]["close"])
        if basic_upper < final_upper or prev_close > final_upper:
            final_upper = basic_upper
        if basic_lower > final_lower or prev_close < final_lower:
            final_lower = basic_lower
        if prev_dir == 1 and close < final_lower:
            prev_dir = -1
        elif prev_dir == -1 and close > final_upper:
            prev_dir = 1
        dirs[i] = prev_dir
        stops[i] = final_lower if prev_dir == 1 else final_upper
    return dirs, stops


def compute_macd_series(
    closes: List[float],
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> Dict[str, List[Optional[float]]]:
    n = len(closes)
    ema_fast = compute_ema_series(closes, fast)
    ema_slow = compute_ema_series(closes, slow)
    macd_line: List[Optional[float]] = [None] * n
    valid_vals: List[float] = []
    valid_indices: List[int] = []
    for i in range(n):
        if ema_fast[i] is not None and ema_slow[i] is not None:
            val = float(ema_fast[i]) - float(ema_slow[i])
            macd_line[i] = val
            valid_vals.append(val)
            valid_indices.append(i)
    sig_line: List[Optional[float]] = [None] * n
    hist_line: List[Optional[float]] = [None] * n
    if len(valid_vals) >= signal:
        ema_sig = compute_ema_series(valid_vals, signal)
        for j, orig_i in enumerate(valid_indices):
            s_val = ema_sig[j]
            if s_val is not None:
                sig_line[orig_i] = s_val
                m_val = macd_line[orig_i]
                if m_val is not None:
                    hist_line[orig_i] = m_val - s_val
    return {"macd": macd_line, "signal": sig_line, "hist": hist_line}


def compute_bbands_series(
    closes: List[float],
    period: int = 20,
    std_dev: float = 2.0,
) -> Dict[str, List[Optional[float]]]:
    n = len(closes)
    upper: List[Optional[float]] = [None] * n
    middle = compute_sma_series(closes, period)
    lower: List[Optional[float]] = [None] * n
    if period <= 1 or n < period:
        return {"upper": upper, "middle": middle, "lower": lower}
    sum_x = sum(closes[:period])
    sum_x2 = sum(x * x for x in closes[:period])
    for i in range(period - 1, n):
        if i >= period:
            add_x = closes[i]
            rem_x = closes[i - period]
            sum_x += add_x - rem_x
            sum_x2 += (add_x * add_x) - (rem_x * rem_x)
        mean = sum_x / float(period)
        var = max(0.0, (sum_x2 / float(period)) - (mean * mean))
        sd = math.sqrt(var)
        upper[i] = mean + std_dev * sd
        lower[i] = mean - std_dev * sd
    return {"upper": upper, "middle": middle, "lower": lower}


def compute_adx_series(
    candles: List[Dict[str, Any]],
    period: int = 14,
) -> Dict[str, List[Optional[float]]]:
    n = len(candles)
    adx: List[Optional[float]] = [None] * n
    plus_di: List[Optional[float]] = [None] * n
    minus_di: List[Optional[float]] = [None] * n
    if n < period * 2:
        return {"adx": adx, "plus_di": plus_di, "minus_di": minus_di}

    trs = [0.0] * n
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    for i in range(1, n):
        h = float(candles[i]["high"])
        l = float(candles[i]["low"])
        ph = float(candles[i - 1]["high"])
        pl = float(candles[i - 1]["low"])
        pc = float(candles[i - 1]["close"])
        trs[i] = max(h - l, abs(h - pc), abs(l - pc))
        up = h - ph
        down = pl - l
        plus_dm[i] = up if (up > down and up > 0) else 0.0
        minus_dm[i] = down if (down > up and down > 0) else 0.0

    tr_s = sum(trs[1 : period + 1])
    pdm_s = sum(plus_dm[1 : period + 1])
    mdm_s = sum(minus_dm[1 : period + 1])
    dx_vals: List[float] = []

    for i in range(period, n):
        if i > period:
            tr_s = tr_s - (tr_s / float(period)) + trs[i]
            pdm_s = pdm_s - (pdm_s / float(period)) + plus_dm[i]
            mdm_s = mdm_s - (mdm_s / float(period)) + minus_dm[i]
        pdi = (100.0 * pdm_s / tr_s) if tr_s > 0 else 0.0
        mdi = (100.0 * mdm_s / tr_s) if tr_s > 0 else 0.0
        plus_di[i] = pdi
        minus_di[i] = mdi
        dx = (100.0 * abs(pdi - mdi) / (pdi + mdi)) if (pdi + mdi) > 0 else 0.0
        dx_vals.append(dx)
        if len(dx_vals) == period:
            adx[i] = sum(dx_vals) / float(period)
        elif len(dx_vals) > period and adx[i - 1] is not None:
            adx[i] = ((float(adx[i - 1]) * (period - 1)) + dx) / float(period)

    return {"adx": adx, "plus_di": plus_di, "minus_di": minus_di}


def compute_stoch_series(
    candles: List[Dict[str, Any]],
    k_period: int = 14,
    d_period: int = 3,
    smooth_k: int = 3,
) -> Dict[str, List[Optional[float]]]:
    """
    Compute Stochastic Oscillator matching TA-Lib conventions:
    - Default `smooth_k=3` computes **Slow Stochastic** (`STOCH(14, 3, 0, 3, 0)`):
      raw %K smoothed by SMA(`smooth_k`), then %D = SMA(`d_period`) of slow %K.
    - `smooth_k=1` computes **Fast Stochastic** (`STOCHF(14, 3, 0)`).
    - When `highest_high == lowest_low`, raw %K = `0.0` (matching TA-Lib).
    """
    n = len(candles)
    k_out: List[Optional[float]] = [None] * n
    d_out: List[Optional[float]] = [None] * n
    if n < k_period or k_period <= 0:
        return {"k": k_out, "d": d_out}
    eff_smooth = max(1, int(smooth_k))
    eff_d = max(1, int(d_period))

    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    dq_max: deque[int] = deque()
    dq_min: deque[int] = deque()
    raw_k_valid: List[Tuple[int, float]] = []
    for i in range(n):
        while dq_max and highs[dq_max[-1]] <= highs[i]:
            dq_max.pop()
        dq_max.append(i)
        while dq_min and lows[dq_min[-1]] >= lows[i]:
            dq_min.pop()
        dq_min.append(i)
        while dq_max and dq_max[0] <= i - k_period:
            dq_max.popleft()
        while dq_min and dq_min[0] <= i - k_period:
            dq_min.popleft()
        if i >= k_period - 1:
            hh = highs[dq_max[0]]
            ll = lows[dq_min[0]]
            c_i = float(candles[i]["close"])
            kv = ((c_i - ll) / (hh - ll)) * 100.0 if hh > ll else 0.0
            raw_k_valid.append((i, kv))

    # Smooth raw %K with SMA(smooth_k)
    k_valid: List[Tuple[int, float]] = []
    if eff_smooth == 1:
        for idx_i, kv in raw_k_valid:
            k_out[idx_i] = kv
            k_valid.append((idx_i, kv))
    elif len(raw_k_valid) >= eff_smooth:
        win = sum(x[1] for x in raw_k_valid[:eff_smooth])
        idx_first = raw_k_valid[eff_smooth - 1][0]
        val_first = win / float(eff_smooth)
        k_out[idx_first] = val_first
        k_valid.append((idx_first, val_first))
        for j in range(eff_smooth, len(raw_k_valid)):
            win += raw_k_valid[j][1] - raw_k_valid[j - eff_smooth][1]
            idx_j = raw_k_valid[j][0]
            val_j = win / float(eff_smooth)
            k_out[idx_j] = val_j
            k_valid.append((idx_j, val_j))

    # %D = SMA(d_period) of smoothed %K
    if len(k_valid) >= eff_d:
        win_d = sum(x[1] for x in k_valid[:eff_d])
        d_out[k_valid[eff_d - 1][0]] = win_d / float(eff_d)
        for j in range(eff_d, len(k_valid)):
            win_d += k_valid[j][1] - k_valid[j - eff_d][1]
            d_out[k_valid[j][0]] = win_d / float(eff_d)

    return {"k": k_out, "d": d_out}


def compute_roc_series(closes: List[float], period: int = 10) -> List[Optional[float]]:
    n = len(closes)
    out: List[Optional[float]] = [None] * n
    if period <= 0:
        return out
    for i in range(period, n):
        prev = closes[i - period]
        if prev != 0:
            out[i] = ((closes[i] - prev) / prev) * 100.0
    return out


def rolling_extrema(
    values: List[float],
    window: int,
    find_max: bool,
    *,
    include_current: bool = False,
) -> List[Optional[float]]:
    """
    Monotonic deque O(N) rolling high/low.
    - `include_current=False` (default): strictly previous `window` bars `[i - window, i - 1]`
      (causal breakout reference without self-inclusion).
    - `include_current=True`: inclusive window `[i - window + 1, i]` (matches Donchian / pandas `.rolling(window)`).
    """
    n = len(values)
    out: List[Optional[float]] = [None] * n
    if window <= 0 or n == 0:
        return out
    dq: deque[int] = deque()
    if include_current:
        for i in range(n):
            val_add = values[i]
            if find_max:
                while dq and values[dq[-1]] <= val_add:
                    dq.pop()
            else:
                while dq and values[dq[-1]] >= val_add:
                    dq.pop()
            dq.append(i)
            while dq and dq[0] <= i - window:
                dq.popleft()
            if i >= window - 1 and dq:
                out[i] = values[dq[0]]
        return out

    for i in range(n):
        if i >= 1:
            idx_add = i - 1
            val_add = values[idx_add]
            if find_max:
                while dq and values[dq[-1]] <= val_add:
                    dq.pop()
            else:
                while dq and values[dq[-1]] >= val_add:
                    dq.pop()
            dq.append(idx_add)
        while dq and dq[0] < i - window:
            dq.popleft()
        if i >= window and dq:
            out[i] = values[dq[0]]
    return out


def compute_vcp_metrics(candles: List[Dict[str, Any]]) -> Dict[str, Optional[float]]:
    n = len(candles)
    if n < 15:
        return {
            "range_30d_pct": None,
            "range_7d_pct": None,
            "contraction_ratio": None,
            "dist_from_50d_high_pct": None,
        }
    last_close = float(candles[-1]["close"])
    win30 = candles[max(0, n - 30) :]
    win7 = candles[max(0, n - 7) :]
    win50 = candles[max(0, n - 50) :]
    hi30 = max(float(c["high"]) for c in win30)
    lo30 = min(float(c["low"]) for c in win30)
    hi7 = max(float(c["high"]) for c in win7)
    lo7 = min(float(c["low"]) for c in win7)
    hi50 = max(float(c["high"]) for c in win50)
    r30 = ((hi30 - lo30) / hi30) * 100.0 if hi30 > 0 else None
    r7 = ((hi7 - lo7) / hi7) * 100.0 if hi7 > 0 else None
    ratio = (r7 / r30) if (r30 and r30 > 0 and r7 is not None) else None
    dist50 = ((last_close - hi50) / hi50) * 100.0 if hi50 > 0 else None
    return {
        "range_30d_pct": round(r30, 2) if r30 is not None else None,
        "range_7d_pct": round(r7, 2) if r7 is not None else None,
        "contraction_ratio": round(ratio, 3) if ratio is not None else None,
        "dist_from_50d_high_pct": round(dist50, 2) if dist50 is not None else None,
    }


DEFAULT_RS_BENCHMARK = "NIFTY 50"

SUPPORTED_RS_BENCHMARKS: Tuple[str, ...] = (
    "NIFTY 50",
    "NIFTY 500",
    "NIFTY BANK",
    "NIFTY NEXT 50",
    "NIFTY IT",
    "NIFTY FIN SERVICE",
    "NIFTY MIDCAP 100",
    "NIFTY SMALLCAP 100",
    "NIFTY F&O",
    "SENSEX",
)


def normalize_benchmark_symbol(benchmark: Optional[str]) -> str:
    """Normalize a user-supplied benchmark label while allowing any custom asset symbol."""
    raw = str(benchmark or DEFAULT_RS_BENCHMARK).strip().upper()
    if not raw:
        return DEFAULT_RS_BENCHMARK
    aliases = {
        "NIFTY": "NIFTY 50",
        "NIFTY50": "NIFTY 50",
        "^NSEI": "NIFTY 50",
        "NIFTY500": "NIFTY 500",
        "^CRSLDX": "NIFTY 500",
        "BANKNIFTY": "NIFTY BANK",
        "NIFTYBANK": "NIFTY BANK",
        "^NSEBANK": "NIFTY BANK",
        "NIFTYNEXT50": "NIFTY NEXT 50",
        "NIFTYIT": "NIFTY IT",
        "FINNIFTY": "NIFTY FIN SERVICE",
        "NIFTY FNO": "NIFTY F&O",
        "^BSESN": "SENSEX",
    }
    return aliases.get(raw, raw)


def _candle_alignment_key(bar: Dict[str, Any]) -> Tuple[str, str]:
    """Return `(ts_key, date_key)` for strictly causal timestamp alignment."""
    ts_raw = str(bar.get("ts_ist") or "").strip()
    date_raw = str(bar.get("trade_date") or "").strip()
    if not date_raw and len(ts_raw) >= 10:
        date_raw = ts_raw[:10]
    ts_key = ts_raw[:19] if ts_raw else (f"{date_raw}T23:59:59" if date_raw else "")
    return ts_key, date_raw


def compute_relative_strength_series(
    candles: List[Dict[str, Any]],
    benchmark_candles: Optional[List[Dict[str, Any]]] = None,
    period: int = 55,
) -> List[Optional[float]]:
    """
    Compute Relative Strength (RS) over `period` bars against a benchmark:

        RS(N)_t = ((StockClose(t) / StockClose(t - N)) /
                   (BenchClose(t) / BenchClose(t - N)) - 1) * 100

    Strictly causal (zero look-ahead):
    - When `benchmark_candles` is provided, each stock bar at timestamp `ts_t`
      matches the benchmark bar at `ts_t`, or if missing, the latest completed
      benchmark bar with timestamp `<= ts_t` (never looking ahead).
    - When `benchmark_candles` is None, falls back to embedded `benchmark_close`
      fields on `candles` if present.
    """
    n = len(candles)
    p = max(1, int(period))
    out: List[Optional[float]] = [None] * n
    if n <= p:
        return out

    aligned_bench: List[Optional[float]] = [None] * n
    if benchmark_candles is not None:
        bench_entries: List[Tuple[str, str, float]] = []
        for b in benchmark_candles:
            try:
                bc = float(b["close"])
            except (KeyError, TypeError, ValueError):
                continue
            if not math.isfinite(bc) or bc <= 0.0:
                continue
            bts, bdate = _candle_alignment_key(b)
            bench_entries.append((bts, bdate, bc))
        bench_entries.sort(key=lambda item: item[0])

        # Detect whether stock series is daily-or-higher (unique trade_date per bar).
        # Cross-provider daily candles often differ in time-of-day (e.g. Upstox T00:00:00 vs
        # Yahoo Finance T09:15:00), so daily+ bars align strictly by causal trade_date (bdate <= sdate),
        # while intraday bars align strictly by causal timestamp (bts <= sts).
        stock_dates = [_candle_alignment_key(bar)[1] for bar in candles]
        non_empty_dates = [d for d in stock_dates if d]
        is_daily_or_higher = bool(non_empty_dates) and len(non_empty_dates) == len(set(non_empty_dates))

        if is_daily_or_higher:
            # Deduplicate benchmark entries by trade_date keeping the last close for each date
            by_date: Dict[str, float] = {}
            for _bts, bdate, bc in bench_entries:
                if bdate:
                    by_date[bdate] = bc
            sorted_dates = sorted(by_date.items(), key=lambda item: item[0])
            b_idx = 0
            b_len = len(sorted_dates)
            last_bc: Optional[float] = None
            for i, sdate in enumerate(stock_dates):
                if sdate:
                    while b_idx < b_len and sorted_dates[b_idx][0] <= sdate:
                        last_bc = sorted_dates[b_idx][1]
                        b_idx += 1
                    aligned_bench[i] = last_bc
                elif i < b_len:
                    aligned_bench[i] = sorted_dates[i][1]
        else:
            b_idx = 0
            b_len = len(bench_entries)
            last_bc = None
            for i, bar in enumerate(candles):
                sts, _sdate = _candle_alignment_key(bar)
                if sts:
                    while b_idx < b_len and bench_entries[b_idx][0] <= sts:
                        last_bc = bench_entries[b_idx][2]
                        b_idx += 1
                    aligned_bench[i] = last_bc
                elif i < b_len:
                    # Positional alignment when neither series carries timestamps
                    aligned_bench[i] = bench_entries[i][2]
    else:
        for i, bar in enumerate(candles):
            raw_bc = bar.get("benchmark_close")
            if raw_bc is not None:
                try:
                    bc = float(raw_bc)
                    if math.isfinite(bc) and bc > 0.0:
                        aligned_bench[i] = bc
                except (TypeError, ValueError):
                    pass

    for i in range(p, n):
        try:
            sc_now = float(candles[i]["close"])
            sc_prev = float(candles[i - p]["close"])
        except (KeyError, TypeError, ValueError):
            continue
        bc_now = aligned_bench[i]
        bc_prev = aligned_bench[i - p]
        if (
            bc_now is None
            or bc_prev is None
            or sc_now <= 0.0
            or sc_prev <= 0.0
            or bc_now <= 0.0
            or bc_prev <= 0.0
        ):
            continue
        stock_ratio = sc_now / sc_prev
        bench_ratio = bc_now / bc_prev
        if bench_ratio <= 0.0:
            continue
        rs_val = ((stock_ratio / bench_ratio) - 1.0) * 100.0
        if math.isfinite(rs_val):
            out[i] = rs_val
    return out


def make_historical_benchmark_resolver(
    hist_manager: Any,
    *,
    timeframe: str = "1day",
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    exchange: str = "NSE",
    provider: Optional[str] = None,
    adjustment_mode: Optional[str] = None,
    fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
    post_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    shared_cache: Optional[Dict[Tuple[str, str], List[Dict[str, Any]]]] = None,
) -> Callable[[str], List[Dict[str, Any]]]:
    """
    Create a cached benchmark-candle resolver backed by `HistoricalDataManager`.
    Used by backtest, portfolio, screener, and deployment engines so benchmark
    candles (e.g. NIFTY 50, NIFTY 500) are loaded once per run on the exact same timeframe.
    """
    cache: Dict[Tuple[str, str], List[Dict[str, Any]]] = shared_cache if shared_cache is not None else {}

    def _resolve(benchmark_symbol: str) -> List[Dict[str, Any]]:
        norm = normalize_benchmark_symbol(benchmark_symbol)
        tf_str = str(timeframe or "1day")
        cache_key = (norm, tf_str)
        if cache_key in cache:
            return cache[cache_key]
        if hist_manager is None:
            cache[cache_key] = []
            return []
        rows: List[Dict[str, Any]] = []
        base_exch = (exchange or "NSE").strip().upper()
        primary_prov = (provider or "").strip().lower() or None

        def _try_load(prov_arg: Optional[str], adj_arg: Optional[str], *, do_download: bool) -> List[Dict[str, Any]]:
            dl_sym = norm
            dl_exch = base_exch
            dl_tf = tf_str
            dl_provider = prov_arg
            dl_adj = adj_arg
            if do_download and hasattr(hist_manager, "download"):
                try:
                    dl_meta = hist_manager.download(
                        symbol=norm,
                        exchange=dl_exch,
                        timeframe=tf_str,
                        from_date=from_date,
                        to_date=to_date,
                        provider=prov_arg,
                        adjustment_mode=adj_arg,
                        fetcher=fetcher,
                    )
                    if isinstance(dl_meta, dict):
                        dl_sym = str(dl_meta.get("symbol") or dl_sym)
                        dl_exch = str(dl_meta.get("exchange") or dl_exch)
                        dl_tf = str(dl_meta.get("timeframe") or dl_tf)
                        dl_provider = dl_meta.get("provider") or dl_provider
                        dl_adj = dl_meta.get("adjustment_mode") or dl_adj
                except Exception:
                    return []
            if hasattr(hist_manager, "get_records"):
                try:
                    rec_kwargs: Dict[str, Any] = {
                        "symbol": dl_sym,
                        "exchange": dl_exch,
                        "timeframe": dl_tf,
                        "from_date": from_date,
                        "to_date": to_date,
                        "view": "full",
                    }
                    if dl_provider is not None:
                        rec_kwargs["provider"] = dl_provider
                    if dl_adj is not None:
                        rec_kwargs["adjustment_mode"] = dl_adj
                    records = hist_manager.get_records(**rec_kwargs)
                    if isinstance(records, dict):
                        return list(records.get("rows") or [])
                except Exception:
                    return []
            return []

        from datetime import date as _date, timedelta as _timedelta

        try:
            _start_cutoff = (_date.fromisoformat(str(from_date)[:10]) + _timedelta(days=14)).isoformat()
        except Exception:
            _start_cutoff = str(from_date)[:10]

        def _first_day(cand: List[Dict[str, Any]]) -> str:
            if not cand:
                return "9999-12-31"
            return str(cand[0].get("trade_date") or cand[0].get("ts_ist") or "9999-12-31")[:10]

        def _covers_start(cand: List[Dict[str, Any]]) -> bool:
            return bool(cand) and _first_day(cand) <= _start_cutoff

        def _pick_better(cur: List[Dict[str, Any]], cand: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            if not cand:
                return cur
            if not cur:
                return cand
            cur_first, cand_first = _first_day(cur), _first_day(cand)
            if cand_first < cur_first:
                return cand
            if cand_first == cur_first and len(cand) > len(cur):
                return cand
            return cur

        # Benchmarks that are pure price indices (NIFTY 50, NIFTY 500, etc.) do not split; prefer raw table consistency.
        bench_adj = "raw" if norm in SUPPORTED_RS_BENCHMARKS else adjustment_mode

        # 1) Try primary provider download + read
        rows = _try_load(primary_prov, bench_adj, do_download=True)
        if not _covers_start(rows) and bench_adj != adjustment_mode:
            rows = _pick_better(rows, _try_load(primary_prov, adjustment_mode, do_download=True))

        # 2) If primary provider failed or has incomplete pre-window coverage,
        #    check local cached records across any provider first, then fall back to yfinance download.
        if not _covers_start(rows):
            rows = _pick_better(rows, _try_load(None, bench_adj, do_download=False))
        if not _covers_start(rows) and bench_adj not in (None, "raw"):
            rows = _pick_better(rows, _try_load(None, "raw", do_download=False))
        if not _covers_start(rows) and adjustment_mode not in (None, bench_adj):
            rows = _pick_better(rows, _try_load(None, adjustment_mode, do_download=False))
        if not _covers_start(rows) and primary_prov != "yfinance":
            rows = _pick_better(rows, _try_load("yfinance", bench_adj, do_download=True))
        if not _covers_start(rows) and primary_prov != "yfinance" and bench_adj not in (None, "raw"):
            rows = _pick_better(rows, _try_load("yfinance", "raw", do_download=True))

        if post_filter is not None and rows:
            try:
                rows = list(post_filter(rows))
            except Exception:
                pass
        cache[cache_key] = rows
        return rows

    return _resolve


# ── Unified IndicatorToolkit (TA-Lib -> pandas-ta -> ta -> Builtin) ───────────


class IndicatorToolkit:
    """
    Facade over OHLCV bars providing consistent technical indicators backed by:
    TA-Lib -> pandas-ta -> `ta` -> pure-Python O(N) fallbacks.
    Also caches series per indicator call during a screen/backtest run.
    """

    def __init__(
        self,
        candles: List[Dict[str, Any]],
        backend: str = CANONICAL_INDICATOR_BACKEND,
        *,
        strict_opt_in: bool = False,
        benchmark_resolver: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
        benchmark_candles: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    ) -> None:
        self.candles = candles
        self.n = len(candles)
        resolved, requested, explicit_opt_in = resolve_indicator_backend(
            backend, strict_opt_in=strict_opt_in
        )
        self.backend_requested = requested
        self.resolved_backend = resolved
        self.backend = resolved
        self.backend_pref = resolved
        self.explicit_opt_in = explicit_opt_in
        self.opens = [float(c["open"]) for c in candles]
        self.highs = [float(c["high"]) for c in candles]
        self.lows = [float(c["low"]) for c in candles]
        self.closes = [float(c["close"]) for c in candles]
        self.volumes = [float(c.get("volume") or 0) for c in candles]
        self._cache: Dict[Tuple[Any, ...], Any] = {}
        self.recorded_series: Dict[str, List[Optional[float]]] = {}
        self.max_recursive_period: int = 0
        self._recursive_indicators_used: Dict[str, int] = {}
        self._benchmark_resolver = benchmark_resolver
        self._benchmark_candles: Dict[str, List[Dict[str, Any]]] = {
            normalize_benchmark_symbol(k): list(v)
            for k, v in (benchmark_candles or {}).items()
            if isinstance(v, list)
        }

        self._talib = _try_import("talib")
        self._pta = _try_import("pandas_ta")
        self._ta = _try_import("ta")
        self._pd = _try_import("pandas")
        self._np = _try_import("numpy")
        self._df_cached: Any = None

    def _register_recursive_period(self, indicator_name: str, period: int) -> None:
        p = max(0, int(period or 0))
        if p <= 0:
            return
        prev = self._recursive_indicators_used.get(indicator_name, 0)
        if p > prev:
            self._recursive_indicators_used[indicator_name] = p
        if p > self.max_recursive_period:
            self.max_recursive_period = p

    @property
    def min_warmup_bars(self) -> int:
        return self.max_recursive_period * MIN_RECURSIVE_WARMUP_MULTIPLIER if self.max_recursive_period > 0 else 0

    def backend_manifest(self, *, warmup_bars_enforced: Optional[int] = None) -> Dict[str, Any]:
        eff_warmup = self.min_warmup_bars if warmup_bars_enforced is None else int(warmup_bars_enforced)
        return build_indicator_backend_manifest(
            requested=self.backend_requested,
            resolved=self.resolved_backend,
            warmup_bars_enforced=eff_warmup,
            max_recursive_period=self.max_recursive_period,
        )

    @property
    def has_talib(self) -> bool:
        return self._talib is not None and self._np is not None

    @property
    def has_pandas_ta(self) -> bool:
        return self._pta is not None and self._pd is not None

    @property
    def has_ta(self) -> bool:
        return self._ta is not None and self._pd is not None

    @property
    def talib(self) -> Any:
        return self._talib

    @property
    def pta(self) -> Any:
        return self._pta

    @property
    def ta(self) -> Any:
        return self._ta

    @property
    def np(self) -> Any:
        return self._np

    @property
    def df(self) -> Any:
        if self._df_cached is not None:
            return self._df_cached
        if self._pd is None:
            raise RuntimeError("pandas is not installed; install requirements-analytics.txt for DataFrame mode.")
        self._df_cached = self._pd.DataFrame(self.candles)
        return self._df_cached

    def _np_arr(self, data: List[float]) -> Any:
        return self._np.asarray(data, dtype=float)

    def _use(self, lib_name: str) -> bool:
        # Canonical builtin implementation is used by default (and for legacy "auto") so
        # installing/removing external libraries never silently changes indicator numbers.
        # External backends ("talib", "pandas_ta", "ta") require explicit opt-in.
        if self.resolved_backend == CANONICAL_INDICATOR_BACKEND:
            return False
        return self.resolved_backend == lib_name

    def _record_series(self, label: str, values: List[Optional[float]]) -> None:
        if label not in self.recorded_series:
            self.recorded_series[label] = values

    def get_recorded_series(self) -> Dict[str, List[Optional[float]]]:
        return dict(self.recorded_series)

    def sma(self, period: int = 20) -> List[Optional[float]]:
        key = ("sma", period)
        if key in self._cache:
            return self._cache[key]
        out: Optional[List[Optional[float]]] = None
        if self.has_talib and self._use("talib"):
            out = _to_clean_list(self._talib.SMA(self._np_arr(self.closes), timeperiod=period), self.n)
        elif self.has_pandas_ta and self._use("pandas_ta"):
            s = self._pta.sma(self.df["close"].astype(float), length=period)
            if s is not None:
                out = _to_clean_list(s.tolist(), self.n)
        elif self.has_ta and self._use("ta"):
            s = self._ta.trend.SMAIndicator(close=self.df["close"].astype(float), window=period).sma_indicator()
            out = _to_clean_list(s.tolist(), self.n)
        if out is None:
            out = compute_sma_series(self.closes, period)
        out = _mask_warmup(out, period - 1)
        self._cache[key] = out
        self._record_series(f"SMA({period})", out)
        return out

    def ema(self, period: int = 20) -> List[Optional[float]]:
        self._register_recursive_period("ema", period)
        key = ("ema", period)
        if key in self._cache:
            return self._cache[key]
        out: Optional[List[Optional[float]]] = None
        if self.has_talib and self._use("talib"):
            out = _to_clean_list(self._talib.EMA(self._np_arr(self.closes), timeperiod=period), self.n)
        elif self.has_pandas_ta and self._use("pandas_ta"):
            s = self._pta.ema(self.df["close"].astype(float), length=period)
            if s is not None:
                out = _to_clean_list(s.tolist(), self.n)
        elif self.has_ta and self._use("ta"):
            s = self._ta.trend.EMAIndicator(close=self.df["close"].astype(float), window=period).ema_indicator()
            out = _to_clean_list(s.tolist(), self.n)
        if out is None:
            out = compute_ema_series(self.closes, period)
        out = _mask_warmup(out, period - 1)
        self._cache[key] = out
        self._record_series(f"EMA({period})", out)
        return out

    def rsi(self, period: int = 14) -> List[Optional[float]]:
        self._register_recursive_period("rsi", period)
        key = ("rsi", period)
        if key in self._cache:
            return self._cache[key]
        out: Optional[List[Optional[float]]] = None
        if self.has_talib and self._use("talib"):
            out = _to_clean_list(self._talib.RSI(self._np_arr(self.closes), timeperiod=period), self.n)
        elif self.has_pandas_ta and self._use("pandas_ta"):
            s = self._pta.rsi(self.df["close"].astype(float), length=period)
            if s is not None:
                out = _to_clean_list(s.tolist(), self.n)
        elif self.has_ta and self._use("ta"):
            s = self._ta.momentum.RSIIndicator(close=self.df["close"].astype(float), window=period).rsi()
            out = _to_clean_list(s.tolist(), self.n)
        if out is None:
            out = compute_rsi_wilder_series(self.closes, period)
        out = _mask_warmup(out, period)
        self._cache[key] = out
        self._record_series(f"RSI({period})", out)
        return out

    def atr(self, period: int = 14) -> Tuple[List[Optional[float]], List[Optional[float]]]:
        self._register_recursive_period("atr", period)
        key = ("atr", period)
        if key in self._cache:
            return self._cache[key]
        atr_vals: Optional[List[Optional[float]]] = None
        if self.has_talib and self._use("talib"):
            arr = self._talib.ATR(
                self._np_arr(self.highs),
                self._np_arr(self.lows),
                self._np_arr(self.closes),
                timeperiod=period,
            )
            atr_vals = _to_clean_list(arr, self.n)
        elif self.has_pandas_ta and self._use("pandas_ta"):
            s = self._pta.atr(
                self.df["high"].astype(float),
                self.df["low"].astype(float),
                self.df["close"].astype(float),
                length=period,
            )
            if s is not None:
                atr_vals = _to_clean_list(s.tolist(), self.n)
        elif self.has_ta and self._use("ta") and self.n >= period:
            s = self._ta.volatility.AverageTrueRange(
                high=self.df["high"].astype(float),
                low=self.df["low"].astype(float),
                close=self.df["close"].astype(float),
                window=period,
            ).average_true_range()
            atr_vals = _to_clean_list(s.tolist(), self.n)
        if atr_vals is None:
            atr_vals, _ = compute_atr_series(self.candles, period)
        atr_vals = _mask_warmup(atr_vals, period)
        atr_pct = [
            ((atr_vals[i] / self.closes[i]) * 100.0 if (atr_vals[i] is not None and self.closes[i] > 0) else None)
            for i in range(self.n)
        ]
        res = (atr_vals, atr_pct)
        self._cache[key] = res
        self._record_series(f"ATR({period})", atr_vals)
        self._record_series(f"ATR_Pct({period})", atr_pct)
        return res

    def macd(self, fast: int = 12, slow: int = 26, signal: int = 9) -> Dict[str, List[Optional[float]]]:
        self._register_recursive_period("macd", max(fast, slow, signal))
        key = ("macd", fast, slow, signal)
        if key in self._cache:
            return self._cache[key]
        out: Optional[Dict[str, List[Optional[float]]]] = None
        if self.has_talib and self._use("talib"):
            m, s, h = self._talib.MACD(
                self._np_arr(self.closes),
                fastperiod=fast,
                slowperiod=slow,
                signalperiod=signal,
            )
            out = {
                "macd": _to_clean_list(m, self.n),
                "signal": _to_clean_list(s, self.n),
                "hist": _to_clean_list(h, self.n),
            }
        elif self.has_pandas_ta and self._use("pandas_ta"):
            mdf = self._pta.macd(self.df["close"].astype(float), fast=fast, slow=slow, signal=signal)
            if mdf is not None and len(mdf.columns) >= 3:
                out = {
                    "macd": _to_clean_list(mdf.iloc[:, 0].tolist(), self.n),
                    "hist": _to_clean_list(mdf.iloc[:, 1].tolist(), self.n),
                    "signal": _to_clean_list(mdf.iloc[:, 2].tolist(), self.n),
                }
        elif self.has_ta and self._use("ta"):
            mi = self._ta.trend.MACD(
                close=self.df["close"].astype(float),
                window_slow=slow,
                window_fast=fast,
                window_sign=signal,
            )
            out = {
                "macd": _to_clean_list(mi.macd().tolist(), self.n),
                "signal": _to_clean_list(mi.macd_signal().tolist(), self.n),
                "hist": _to_clean_list(mi.macd_diff().tolist(), self.n),
            }
        if out is None:
            out = compute_macd_series(self.closes, fast=fast, slow=slow, signal=signal)
        sig_warmup = max(0, (slow - 1) + (signal - 1))
        out = {
            "macd": _mask_warmup(out["macd"], slow - 1),
            "signal": _mask_warmup(out["signal"], sig_warmup),
            "hist": _mask_warmup(out["hist"], sig_warmup),
        }
        self._cache[key] = out
        self._record_series(f"MACD({fast},{slow},{signal})", out["macd"])
        self._record_series(f"MACD_Signal({fast},{slow},{signal})", out["signal"])
        self._record_series(f"MACD_Hist({fast},{slow},{signal})", out["hist"])
        return out

    def bbands(self, period: int = 20, std_dev: float = 2.0) -> Dict[str, List[Optional[float]]]:
        key = ("bbands", period, std_dev)
        if key in self._cache:
            return self._cache[key]
        out: Optional[Dict[str, List[Optional[float]]]] = None
        if self.has_talib and self._use("talib"):
            u, m, l = self._talib.BBANDS(
                self._np_arr(self.closes),
                timeperiod=period,
                nbdevup=std_dev,
                nbdevdn=std_dev,
            )
            out = {
                "upper": _to_clean_list(u, self.n),
                "middle": _to_clean_list(m, self.n),
                "lower": _to_clean_list(l, self.n),
            }
        elif self.has_pandas_ta and self._use("pandas_ta"):
            bdf = self._pta.bbands(self.df["close"].astype(float), length=period, std=std_dev)
            if bdf is not None and len(bdf.columns) >= 3:
                out = {
                    "lower": _to_clean_list(bdf.iloc[:, 0].tolist(), self.n),
                    "middle": _to_clean_list(bdf.iloc[:, 1].tolist(), self.n),
                    "upper": _to_clean_list(bdf.iloc[:, 2].tolist(), self.n),
                }
        elif self.has_ta and self._use("ta"):
            bb = self._ta.volatility.BollingerBands(
                close=self.df["close"].astype(float),
                window=period,
                window_dev=std_dev,
            )
            out = {
                "upper": _to_clean_list(bb.bollinger_hband().tolist(), self.n),
                "middle": _to_clean_list(bb.bollinger_mavg().tolist(), self.n),
                "lower": _to_clean_list(bb.bollinger_lband().tolist(), self.n),
            }
        if out is None:
            out = compute_bbands_series(self.closes, period=period, std_dev=std_dev)
        out = {
            "upper": _mask_warmup(out["upper"], period - 1),
            "middle": _mask_warmup(out["middle"], period - 1),
            "lower": _mask_warmup(out["lower"], period - 1),
        }
        self._cache[key] = out
        self._record_series(f"BB_Upper({period},{std_dev:g})", out["upper"])
        self._record_series(f"BB_Middle({period},{std_dev:g})", out["middle"])
        self._record_series(f"BB_Lower({period},{std_dev:g})", out["lower"])
        return out

    def supertrend(self, period: int = 10, multiplier: float = 3.0) -> Tuple[List[int], List[Optional[float]]]:
        self._register_recursive_period("supertrend", period)
        key = ("supertrend", period, multiplier)
        if key in self._cache:
            return self._cache[key]
        res = compute_supertrend_series(self.candles, period=period, multiplier=multiplier)
        self._cache[key] = res
        self._record_series(f"Supertrend_Dir({period},{multiplier:g})", [float(d) if d != 0 else None for d in res[0]])
        self._record_series(f"Supertrend({period},{multiplier:g})", res[1])
        return res

    def adx(self, period: int = 14) -> Dict[str, List[Optional[float]]]:
        self._register_recursive_period("adx", period)
        key = ("adx", period)
        if key in self._cache:
            return self._cache[key]
        out: Optional[Dict[str, List[Optional[float]]]] = None
        if self.has_talib and self._use("talib"):
            adx_v = self._talib.ADX(self._np_arr(self.highs), self._np_arr(self.lows), self._np_arr(self.closes), timeperiod=period)
            pdi_v = self._talib.PLUS_DI(self._np_arr(self.highs), self._np_arr(self.lows), self._np_arr(self.closes), timeperiod=period)
            mdi_v = self._talib.MINUS_DI(self._np_arr(self.highs), self._np_arr(self.lows), self._np_arr(self.closes), timeperiod=period)
            out = {
                "adx": _to_clean_list(adx_v, self.n),
                "plus_di": _to_clean_list(pdi_v, self.n),
                "minus_di": _to_clean_list(mdi_v, self.n),
            }
        elif self.has_ta and self._use("ta") and self.n >= period * 2:
            ai = self._ta.trend.ADXIndicator(
                high=self.df["high"].astype(float),
                low=self.df["low"].astype(float),
                close=self.df["close"].astype(float),
                window=period,
            )
            out = {
                "adx": _to_clean_list(ai.adx().tolist(), self.n),
                "plus_di": _to_clean_list(ai.adx_pos().tolist(), self.n),
                "minus_di": _to_clean_list(ai.adx_neg().tolist(), self.n),
            }
        if out is None:
            out = compute_adx_series(self.candles, period=period)
        out = {
            "adx": _mask_warmup(out["adx"], max(0, 2 * period - 1)),
            "plus_di": _mask_warmup(out["plus_di"], period),
            "minus_di": _mask_warmup(out["minus_di"], period),
        }
        self._cache[key] = out
        self._record_series(f"ADX({period})", out["adx"])
        self._record_series(f"Plus_DI({period})", out["plus_di"])
        self._record_series(f"Minus_DI({period})", out["minus_di"])
        return out

    def stoch(
        self,
        k_period: int = 14,
        d_period: int = 3,
        smooth_k: int = 3,
    ) -> Dict[str, List[Optional[float]]]:
        """
        Compute Stochastic Oscillator.
        Defaults to **Slow Stochastic** (`k_period=14, smooth_k=3, d_period=3`), matching
        TA-Lib `STOCH(14, 3, 0, 3, 0)`. Pass `smooth_k=1` for Fast Stochastic (`STOCHF`).
        """
        eff_smooth = max(1, int(smooth_k))
        key = ("stoch", k_period, d_period, eff_smooth)
        if key in self._cache:
            return self._cache[key]
        out: Optional[Dict[str, List[Optional[float]]]] = None
        if self.has_talib and self._use("talib"):
            if eff_smooth == 1:
                fk, fd = self._talib.STOCHF(
                    self._np_arr(self.highs),
                    self._np_arr(self.lows),
                    self._np_arr(self.closes),
                    fastk_period=k_period,
                    fastd_period=d_period,
                    fastd_matype=0,
                )
                out = {"k": _to_clean_list(fk, self.n), "d": _to_clean_list(fd, self.n)}
            else:
                sk, sd = self._talib.STOCH(
                    self._np_arr(self.highs),
                    self._np_arr(self.lows),
                    self._np_arr(self.closes),
                    fastk_period=k_period,
                    slowk_period=eff_smooth,
                    slowk_matype=0,
                    slowd_period=d_period,
                    slowd_matype=0,
                )
                out = {"k": _to_clean_list(sk, self.n), "d": _to_clean_list(sd, self.n)}
        if out is None:
            out = compute_stoch_series(
                self.candles,
                k_period=k_period,
                d_period=d_period,
                smooth_k=eff_smooth,
            )
        k_warm = max(0, (k_period - 1) + (eff_smooth - 1))
        d_warm = max(0, k_warm + (d_period - 1))
        out = {
            "k": _mask_warmup(out["k"], k_warm),
            "d": _mask_warmup(out["d"], d_warm),
        }
        self._cache[key] = out
        self._record_series(f"Stoch_K({k_period},{eff_smooth},{d_period})", out["k"])
        self._record_series(f"Stoch_D({k_period},{eff_smooth},{d_period})", out["d"])
        return out

    def roc(self, period: int = 10) -> List[Optional[float]]:
        key = ("roc", period)
        if key in self._cache:
            return self._cache[key]
        out: Optional[List[Optional[float]]] = None
        if self.has_talib and self._use("talib"):
            out = _to_clean_list(self._talib.ROC(self._np_arr(self.closes), timeperiod=period), self.n)
        elif self.has_ta and self._use("ta"):
            s = self._ta.momentum.ROCIndicator(close=self.df["close"].astype(float), window=period).roc()
            out = _to_clean_list(s.tolist(), self.n)
        if out is None:
            out = compute_roc_series(self.closes, period=period)
        out = _mask_warmup(out, period)
        self._cache[key] = out
        self._record_series(f"ROC({period})", out)
        return out

    def get_benchmark_candles(self, benchmark: str = DEFAULT_RS_BENCHMARK) -> Optional[List[Dict[str, Any]]]:
        """Resolve and cache benchmark candles for `benchmark` on the same timeframe."""
        norm = normalize_benchmark_symbol(benchmark)
        if norm in self._benchmark_candles:
            return self._benchmark_candles[norm]
        if self._benchmark_resolver is not None:
            resolved = self._benchmark_resolver(norm)
            if isinstance(resolved, list) and resolved:
                self._benchmark_candles[norm] = resolved
                return resolved
        return None

    def rs(
        self,
        period: int = 55,
        benchmark: str = DEFAULT_RS_BENCHMARK,
        benchmark_candles: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Optional[float]]:
        """
        Relative Strength (RS) over `period` bars vs `benchmark` (default NIFTY 50):
            RS(N) = ((StockClose(t)/StockClose(t-N)) / (BenchClose(t)/BenchClose(t-N)) - 1) * 100
        """
        p = max(1, int(period))
        norm_bench = normalize_benchmark_symbol(benchmark)
        explicit_b = benchmark_candles is not None
        key = ("rs", p, norm_bench, id(benchmark_candles) if explicit_b else None)
        if key in self._cache:
            return self._cache[key]
        b_rows = benchmark_candles if explicit_b else self.get_benchmark_candles(norm_bench)
        out = compute_relative_strength_series(self.candles, benchmark_candles=b_rows, period=p)
        self._cache[key] = out
        self._record_series(f"RS({p},{norm_bench})", out)
        return out

    def relative_strength(
        self,
        period: int = 55,
        benchmark: str = DEFAULT_RS_BENCHMARK,
        benchmark_candles: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Optional[float]]:
        """Alias for `rs(period, benchmark, benchmark_candles)`."""
        return self.rs(period=period, benchmark=benchmark, benchmark_candles=benchmark_candles)

    def rolling_high(self, window: int, include_current: bool = False) -> List[Optional[float]]:
        """
        Rolling highest high over `window` bars.
        - `include_current=False` (default): strictly prior `window` bars `[i - window, i - 1]` (breakout reference).
        - `include_current=True`: inclusive window `[i - window + 1, i]` (matches Donchian / pandas `.rolling().max()`).
        """
        key = ("rolling_high", window, bool(include_current))
        if key not in self._cache:
            self._cache[key] = rolling_extrema(
                self.highs, window, find_max=True, include_current=bool(include_current)
            )
            suffix = ",inc" if include_current else ""
            self._record_series(f"RollingHigh({window}{suffix})", self._cache[key])
        return self._cache[key]

    def rolling_low(self, window: int, include_current: bool = False) -> List[Optional[float]]:
        """
        Rolling lowest low over `window` bars.
        - `include_current=False` (default): strictly prior `window` bars `[i - window, i - 1]` (breakdown reference).
        - `include_current=True`: inclusive window `[i - window + 1, i]` (matches Donchian / pandas `.rolling().min()`).
        """
        key = ("rolling_low", window, bool(include_current))
        if key not in self._cache:
            self._cache[key] = rolling_extrema(
                self.lows, window, find_max=False, include_current=bool(include_current)
            )
            suffix = ",inc" if include_current else ""
            self._record_series(f"RollingLow({window}{suffix})", self._cache[key])
        return self._cache[key]

    def custom(self, indicator_id: str, **params: Any) -> Dict[str, List[Optional[float]]]:
        """
        Invoke a registered custom `BaseIndicator` plugin by ID and cache/record its output series.
        """
        from indicators.registry import indicator_registry

        ind = indicator_registry.get(indicator_id)
        resolved = ind.resolve_params(params)
        key = ("custom", ind.id, tuple(sorted(resolved.items())))
        if key not in self._cache:
            res = ind.compute(self.candles, resolved)
            if not isinstance(res, dict):
                raise ValueError(f"Custom indicator '{ind.id}' must return a dict of series.")
            self._cache[key] = res
            for s_name, s_vals in res.items():
                if isinstance(s_vals, list) and len(s_vals) == self.n:
                    self._record_series(f"{ind.id}.{s_name}", s_vals)
        return self._cache[key]

    def vcp(self) -> Dict[str, Optional[float]]:
        if "vcp" not in self._cache:
            self._cache["vcp"] = compute_vcp_metrics(self.candles)
        return self._cache["vcp"]

    def support_resistance(
        self,
        *,
        left_bars: int = 5,
        right_bars: int = 5,
        atr_period: int = 14,
        cluster_atr_multiplier: float = 0.50,
        cluster_min_pct: float = 0.25,
        min_strength: float = 40.0,
        major_strength: float = 70.0,
        htf_confluence: bool = False,
        timeframe: Optional[str] = None,
        extra_params: Optional[Dict[str, Any]] = None,
        record_overlays: bool = True,
    ) -> Dict[str, Any]:
        """
        Compute & cache strictly-causal bar-by-bar Support & Resistance series
        plus active zone spans for chart overlays.
        """
        from screener.sr_engine import compute_causal_sr_series

        extra_key = tuple(sorted((extra_params or {}).items()))
        key = (
            "support_resistance",
            int(left_bars),
            int(right_bars),
            int(atr_period),
            round(float(cluster_atr_multiplier), 4),
            round(float(cluster_min_pct), 4),
            round(float(min_strength), 2),
            round(float(major_strength), 2),
            bool(htf_confluence),
            str(timeframe or ""),
            extra_key,
        )
        if key not in self._cache:
            merged_params: Dict[str, Any] = {
                "left_bars": int(left_bars),
                "right_bars": int(right_bars),
                "atr_period": int(atr_period),
                "cluster_atr_multiplier": float(cluster_atr_multiplier),
                "cluster_min_pct": float(cluster_min_pct),
                "minor_strength": float(min_strength),
                "major_strength": float(major_strength),
                "htf_confluence": bool(htf_confluence),
                **(extra_params or {}),
            }
            res = compute_causal_sr_series(
                self.candles,
                timeframe=timeframe,
                params=merged_params,
                htf_confluence=bool(htf_confluence),
                min_strength=float(min_strength),
                collect_events=True,
                collect_spans=True,
            )
            self._cache[key] = res
            spans = res.get("zone_spans") or []
            if spans:
                self._cache["_last_sr_zone_spans"] = spans
            if record_overlays:
                suffix = f"({left_bars},{right_bars})"
                self._record_series(f"SR_Support{suffix}", res["sr_nearest_support"])
                self._record_series(f"SR_Resistance{suffix}", res["sr_nearest_resistance"])
                self._record_series(f"SR_Support_Strength{suffix}", res["sr_support_strength"])
                self._record_series(f"SR_Resistance_Strength{suffix}", res["sr_resistance_strength"])
        return self._cache[key]

    def get_sr_zone_spans(self) -> List[Dict[str, Any]]:
        """Return active S&R horizontal zone spans collected during indicator evaluation."""
        spans = self._cache.get("_last_sr_zone_spans")
        return list(spans) if isinstance(spans, list) else []


__all__ = [
    "BUILTIN_INDICATOR_VERSION",
    "CANONICAL_INDICATOR_BACKEND",
    "DEFAULT_RS_BENCHMARK",
    "EXTERNAL_INDICATOR_BACKENDS",
    "IndicatorToolkit",
    "MIN_RECURSIVE_WARMUP_MULTIPLIER",
    "RECURSIVE_INDICATOR_TYPES",
    "SUPPORTED_RS_BENCHMARKS",
    "VALID_INDICATOR_BACKENDS",
    "available_backends",
    "backend_diagnostics",
    "build_indicator_backend_manifest",
    "compute_adx_series",
    "compute_atr_series",
    "compute_bbands_series",
    "compute_ema_series",
    "compute_macd_series",
    "compute_min_warmup_bars",
    "compute_relative_strength_series",
    "compute_roc_series",
    "compute_rsi_wilder_series",
    "compute_sma_series",
    "compute_stoch_series",
    "compute_supertrend_series",
    "compute_vcp_metrics",
    "extract_max_recursive_period",
    "indicator_library_versions",
    "make_historical_benchmark_resolver",
    "normalize_benchmark_symbol",
    "refresh_backend_cache",
    "resolve_indicator_backend",
    "rolling_extrema",
]
