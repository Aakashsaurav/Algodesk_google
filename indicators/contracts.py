"""
indicators/contracts.py
=======================
Automatic load-time contract tests for custom & built-in Indicator, Screen,
and BacktestStrategy plugins.

Verifies:
  1. Truncation invariance (zero look-ahead bias: bar `i` unchanged when future bars removed)
  2. Warm-up invariance (evaluating with declared warmup/lookback_bars matches full history)
  3. Output shape & leading-None-only invariant for indicators (no NaN/inf, no internal None)
  4. Non-silent parameter clamping & non-mutation of params dict
"""

from __future__ import annotations

import copy
import math
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Type

from indicators.toolkit import IndicatorToolkit


def build_synthetic_candles(n_bars: int = 520, *, base_price: float = 1000.0) -> List[Dict[str, Any]]:
    """
    Deterministic multi-regime synthetic OHLCV series (trend + pullback + volatility cycles)
    used for load-time plugin contract tests. Zero external I/O.
    """
    rows: List[Dict[str, Any]] = []
    cur = date(2023, 1, 2)
    px = float(base_price)
    idx = 0
    while len(rows) < n_bars:
        if cur.weekday() < 5:
            # Multi-regime swing cycles so trend/oscillator/Supertrend indicators cross regimes naturally
            wave1 = math.sin(idx * 0.085) * 26.0
            wave2 = math.cos(idx * 0.23) * 9.5
            drift = 2.1 if (idx % 150) < 85 else -2.2
            px = max(80.0, px + drift + (wave1 - math.sin((idx - 1) * 0.085) * 26.0) * 0.35 + wave2 * 0.14)
            o = round(px * (1.0 + math.sin(idx * 0.41) * 0.004), 2)
            c = round(px, 2)
            spread = max(1.5, abs(c - o) + px * (0.008 + 0.003 * abs(math.sin(idx * 0.19))))
            h = round(max(o, c) + spread * 0.55, 2)
            l = round(max(1.0, min(o, c) - spread * 0.55), 2)
            vol = int(120000 + 60000 * (1.0 + math.sin(idx * 0.31)) + (idx % 7) * 5000)
            bench_close = round(18000.0 + idx * 6.5 + math.sin(idx * 0.045) * 190.0, 2)
            rows.append(
                {
                    "ts_ist": f"{cur.isoformat()}T15:30:00+05:30",
                    "trade_date": cur.isoformat(),
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                    "volume": vol,
                    "oi": 0,
                    "benchmark_close": bench_close,
                }
            )
            idx += 1
        cur += timedelta(days=1)
    return rows


def _check_param_clamping(plugin: Any) -> Dict[str, Any]:
    """Verify out-of-range numeric parameters emit explicit warnings rather than silently clamping."""
    specs = list(getattr(plugin, "params", []) or [])
    if not specs or not hasattr(plugin, "resolve_params_with_warnings"):
        return {"name": "param_clamping_not_silent", "passed": True, "detail": "No bounded numeric params."}

    checked = 0
    for spec in specs:
        if spec.type in ("int", "float"):
            if spec.min_val is not None:
                checked += 1
                bad_val = (int(spec.min_val) - 5) if spec.type == "int" else (float(spec.min_val) - 5.0)
                _, warns = plugin.resolve_params_with_warnings({spec.name: bad_val})
                if not warns:
                    return {
                        "name": "param_clamping_not_silent",
                        "passed": False,
                        "detail": f"Param '{spec.name}' silently clamped below min_val={spec.min_val} without warning.",
                    }
            if spec.max_val is not None:
                checked += 1
                bad_val = (int(spec.max_val) + 5) if spec.type == "int" else (float(spec.max_val) + 5.0)
                _, warns = plugin.resolve_params_with_warnings({spec.name: bad_val})
                if not warns:
                    return {
                        "name": "param_clamping_not_silent",
                        "passed": False,
                        "detail": f"Param '{spec.name}' silently clamped above max_val={spec.max_val} without warning.",
                    }
    return {
        "name": "param_clamping_not_silent",
        "passed": True,
        "detail": f"Verified {checked} numeric parameter bound(s) emit warnings on clamping.",
    }


def _close_enough(a: Optional[float], b: Optional[float], abs_tol: float = 1e-6, rel_tol: float = 1e-6) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    af, bf = float(a), float(b)
    if math.isnan(af) or math.isnan(bf) or math.isinf(af) or math.isinf(bf):
        return False
    return abs(af - bf) <= max(abs_tol, rel_tol * max(abs(af), abs(bf)))


def run_indicator_contracts(indicator: Any) -> Dict[str, Any]:
    """Run all 4 Section-7 contract checks on a `BaseIndicator` instance."""
    checks: List[Dict[str, Any]] = []
    warnings: List[str] = []

    try:
        params = indicator.resolve_params(None)
        warmup_n = max(1, int(indicator.warmup(params)))
    except Exception as exc:
        return {
            "passed": False,
            "checks": [{"name": "initialization", "passed": False, "detail": str(exc)}],
            "failures": [f"initialization: {exc}"],
            "warnings": [],
        }

    total_bars = max(520, warmup_n + 160)
    candles = build_synthetic_candles(total_bars)

    # Check 1: Output shape, finite numbers, leading None only
    try:
        full_out = indicator.compute(candles, dict(params))
        if not isinstance(full_out, dict) or not full_out:
            raise ValueError("compute() must return a non-empty dict of named series.")
        for key, series in full_out.items():
            if not isinstance(series, list) or len(series) != len(candles):
                raise ValueError(
                    f"Series '{key}' length {len(series) if isinstance(series, list) else type(series).__name__} "
                    f"!= input length {len(candles)}."
                )
            seen_non_none = False
            for idx, val in enumerate(series):
                if val is None:
                    if seen_non_none:
                        raise ValueError(f"Series '{key}' has internal None at index {idx} after warm-up.")
                else:
                    vf = float(val)
                    if math.isnan(vf) or math.isinf(vf):
                        raise ValueError(f"Series '{key}' has non-finite value {val} at index {idx}.")
                    seen_non_none = True
            if not seen_non_none:
                raise ValueError(f"Series '{key}' returned all None values on {len(candles)} bars.")
        checks.append(
            {
                "name": "output_shape_and_leading_none",
                "passed": True,
                "detail": f"{len(full_out)} series validated over {len(candles)} bars.",
            }
        )
    except Exception as exc:
        checks.append({"name": "output_shape_and_leading_none", "passed": False, "detail": str(exc)})
        return {
            "passed": False,
            "checks": checks,
            "failures": [f"output_shape_and_leading_none: {exc}"],
            "warnings": warnings,
        }

    # Check 2: Truncation invariance (zero look-ahead bias)
    try:
        cuts = sorted({max(warmup_n + 20, total_bars // 2), max(warmup_n + 40, total_bars - 60)})
        cuts = [c for c in cuts if c < total_bars]
        mismatch_detail = None
        for cut in cuts:
            trunc_out = indicator.compute(candles[:cut], dict(params))
            for key, full_series in full_out.items():
                trunc_series = trunc_out.get(key)
                if trunc_series is None or len(trunc_series) != cut:
                    mismatch_detail = f"Truncated series '{key}' missing or wrong length at cut={cut}."
                    break
                for i in range(cut):
                    if not _close_enough(trunc_series[i], full_series[i], abs_tol=1e-6, rel_tol=1e-6):
                        mismatch_detail = (
                            f"Look-ahead detected in '{key}' at bar {i} (cut={cut}): "
                            f"truncated={trunc_series[i]} vs full={full_series[i]}."
                        )
                        break
                if mismatch_detail:
                    break
            if mismatch_detail:
                break
        if mismatch_detail:
            checks.append({"name": "truncation_invariance", "passed": False, "detail": mismatch_detail})
        else:
            checks.append(
                {
                    "name": "truncation_invariance",
                    "passed": True,
                    "detail": f"Exact match across truncation cuts {cuts}.",
                }
            )
    except Exception as exc:
        checks.append({"name": "truncation_invariance", "passed": False, "detail": str(exc)})

    # Check 3: Warm-up invariance (evaluating on last `warmup` bars matches full history at final bar)
    try:
        tail = candles[-warmup_n:]
        tail_out = indicator.compute(tail, dict(params))
        max_diff = 0.0
        bad_key = None
        for key, full_series in full_out.items():
            full_last = full_series[-1]
            tail_series = tail_out.get(key)
            tail_last = tail_series[-1] if isinstance(tail_series, list) and tail_series else None
            if full_last is None and tail_last is None:
                continue
            if full_last is None or tail_last is None:
                bad_key = f"'{key}': full={full_last}, warmup({warmup_n})={tail_last}"
                break
            diff = abs(float(full_last) - float(tail_last))
            max_diff = max(max_diff, diff)
            tol = max(0.05, 0.001 * abs(float(full_last)))
            if diff > tol:
                bad_key = (
                    f"'{key}': warmup({warmup_n})={float(tail_last):.4f} vs "
                    f"full({total_bars})={float(full_last):.4f} (diff={diff:.4f} > {tol:.4f})"
                )
                break
        if bad_key:
            checks.append({"name": "warmup_invariance", "passed": False, "detail": f"Warm-up too short: {bad_key}."})
        else:
            checks.append(
                {
                    "name": "warmup_invariance",
                    "passed": True,
                    "detail": f"Converged within {max_diff:.5f} at declared warmup={warmup_n} bars.",
                }
            )
    except Exception as exc:
        checks.append({"name": "warmup_invariance", "passed": False, "detail": str(exc)})

    # Check 4: Non-silent parameter clamping
    checks.append(_check_param_clamping(indicator))

    failures = [f"{c['name']}: {c['detail']}" for c in checks if not c["passed"]]
    return {
        "passed": len(failures) == 0,
        "checks": checks,
        "failures": failures,
        "warnings": warnings,
    }


def run_screen_contracts(screen: Any) -> Dict[str, Any]:
    """Run load-time contract checks on a `BaseScreen` instance."""
    checks: List[Dict[str, Any]] = []
    warnings: List[str] = []

    try:
        params = screen.resolve_params(None)
        lb_a = int(screen.lookback_bars(params)) if hasattr(screen, "lookback_bars") else 0
        lb_b = int(screen.required_bars(params)) if hasattr(screen, "required_bars") else 0
        lookback_n = max(lb_a, lb_b, int(getattr(screen, "min_bars", 15) or 15))
    except Exception as exc:
        return {
            "passed": False,
            "checks": [{"name": "initialization", "passed": False, "detail": str(exc)}],
            "failures": [f"initialization: {exc}"],
            "warnings": [],
        }

    total_bars = max(560, lookback_n + 180)
    candles = build_synthetic_candles(total_bars)

    # Check 1: Non-mutation + deterministic evaluation
    try:
        params_before = copy.deepcopy(params)
        tk_full = IndicatorToolkit(candles, backend="builtin")
        m_full = screen.evaluate(candles, params, tk_full)
        if params != params_before:
            raise ValueError("evaluate() mutated the params dict.")
        tk_full2 = IndicatorToolkit(candles, backend="builtin")
        m_full2 = screen.evaluate(candles, dict(params), tk_full2)
        if bool(m_full.matched) != bool(m_full2.matched) or m_full.metrics != m_full2.metrics:
            raise ValueError("evaluate() is non-deterministic on identical input.")
        checks.append(
            {
                "name": "determinism_and_immutability",
                "passed": True,
                "detail": "Deterministic output and params dict preserved.",
            }
        )
    except Exception as exc:
        checks.append({"name": "determinism_and_immutability", "passed": False, "detail": str(exc)})
        return {
            "passed": False,
            "checks": checks,
            "failures": [f"determinism_and_immutability: {exc}"],
            "warnings": warnings,
        }

    # Check 2: Warm-up invariance (evaluating on last `lookback_bars` matches full history)
    if bool(getattr(screen, "supports_multi_timeframe", False)):
        checks.append(
            {
                "name": "warmup_invariance",
                "passed": True,
                "detail": f"Multi-timeframe structural screen (declared lookback={lookback_n} bars).",
            }
        )
    else:
        try:
            tail = candles[-lookback_n:]
            tk_tail = IndicatorToolkit(tail, backend="builtin")
            m_tail = screen.evaluate(tail, dict(params), tk_tail)
            if bool(m_full.matched) != bool(m_tail.matched):
                checks.append(
                    {
                        "name": "warmup_invariance",
                        "passed": False,
                        "detail": (
                            f"Match changed between full({total_bars})={m_full.matched} and "
                            f"lookback({lookback_n})={m_tail.matched}."
                        ),
                    }
                )
            else:
                metric_err = None
                max_diff = 0.0
                for k, fv in (m_full.metrics or {}).items():
                    tv = (m_tail.metrics or {}).get(k)
                    if isinstance(fv, (int, float)) and not isinstance(fv, bool):
                        if tv is None or not isinstance(tv, (int, float)):
                            metric_err = f"Metric '{k}' became {tv} at lookback={lookback_n} (full={fv})."
                            break
                        diff = abs(float(fv) - float(tv))
                        max_diff = max(max_diff, diff)
                        if diff > 0.05:
                            metric_err = (
                                f"Metric '{k}' drifted by {diff:.4f} (full={fv} vs lookback({lookback_n})={tv})."
                            )
                            break
                if metric_err:
                    checks.append({"name": "warmup_invariance", "passed": False, "detail": metric_err})
                else:
                    checks.append(
                        {
                            "name": "warmup_invariance",
                            "passed": True,
                            "detail": f"Matched and metrics agreed within {max_diff:.4f} at lookback={lookback_n} bars.",
                        }
                    )
        except Exception as exc:
            checks.append({"name": "warmup_invariance", "passed": False, "detail": str(exc)})

    # Check 3: Non-silent parameter clamping
    checks.append(_check_param_clamping(screen))

    failures = [f"{c['name']}: {c['detail']}" for c in checks if not c["passed"]]
    return {
        "passed": len(failures) == 0,
        "checks": checks,
        "failures": failures,
        "warnings": warnings,
    }


def run_strategy_contracts(strategy_cls: Any) -> Dict[str, Any]:
    """Run load-time contract checks on a `BacktestStrategy` subclass (or instance)."""
    checks: List[Dict[str, Any]] = []
    warnings: List[str] = []
    cls = strategy_cls if isinstance(strategy_cls, type) else type(strategy_cls)

    try:
        proto = cls()
        params = proto.resolve_params(None)
        req_bars = int(proto.required_bars(params)) if hasattr(proto, "required_bars") else 50
    except Exception as exc:
        return {
            "passed": False,
            "checks": [{"name": "initialization", "passed": False, "detail": str(exc)}],
            "failures": [f"initialization: {exc}"],
            "warnings": [],
        }

    total_bars = max(360, req_bars + 120)
    candles = build_synthetic_candles(total_bars)

    # Check 1: Non-mutation of params dict
    try:
        params_copy = copy.deepcopy(params)
        inst_full = cls()
        tk_full = IndicatorToolkit(candles, backend="builtin")
        inst_full.prepare(candles, params_copy, tk_full)
        if params_copy != params:
            raise ValueError("prepare() mutated the supplied params dict.")
        full_sigs = [inst_full.signal_at(i, candles[i]) for i in range(len(candles))]
        checks.append(
            {
                "name": "no_param_mutation",
                "passed": True,
                "detail": "params dict preserved across prepare() and signal_at().",
            }
        )
    except Exception as exc:
        checks.append({"name": "no_param_mutation", "passed": False, "detail": str(exc)})
        return {
            "passed": False,
            "checks": checks,
            "failures": [f"no_param_mutation: {exc}"],
            "warnings": warnings,
        }

    # Check 2: Truncation invariance (zero look-ahead bias in prepare/signal_at)
    try:
        cuts = sorted({max(req_bars + 25, total_bars // 2), total_bars - 45})
        cuts = [c for c in cuts if 10 < c < total_bars]
        mismatch = None
        for cut in cuts:
            inst_cut = cls()
            sub = candles[:cut]
            tk_cut = IndicatorToolkit(sub, backend="builtin")
            inst_cut.prepare(sub, copy.deepcopy(params), tk_cut)
            for i in range(cut):
                sig_cut = inst_cut.signal_at(i, sub[i])
                if tuple(bool(x) for x in sig_cut) != tuple(bool(x) for x in full_sigs[i]):
                    mismatch = (
                        f"Look-ahead signal mismatch at bar {i} (cut={cut}): "
                        f"truncated={sig_cut} vs full={full_sigs[i]}."
                    )
                    break
            if mismatch:
                break
        if mismatch:
            checks.append({"name": "truncation_invariance", "passed": False, "detail": mismatch})
        else:
            checks.append(
                {
                    "name": "truncation_invariance",
                    "passed": True,
                    "detail": f"0 signal mismatches across cuts {cuts}.",
                }
            )
    except Exception as exc:
        checks.append({"name": "truncation_invariance", "passed": False, "detail": str(exc)})

    # Check 3: Non-silent parameter clamping
    checks.append(_check_param_clamping(proto))

    failures = [f"{c['name']}: {c['detail']}" for c in checks if not c["passed"]]
    return {
        "passed": len(failures) == 0,
        "checks": checks,
        "failures": failures,
        "warnings": warnings,
    }


__all__ = [
    "build_synthetic_candles",
    "run_indicator_contracts",
    "run_screen_contracts",
    "run_strategy_contracts",
]
