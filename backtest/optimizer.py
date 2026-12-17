"""
backtest/optimizer.py
=====================
Systematic Parameter Optimizer & Out-of-Sample / Walk-Forward Validator for
AlgoDesk — supports BOTH Python (.py) and Visual Rule Builder strategies, and
BOTH Portfolio and Individual backtest modes.

Key Quant Features:
- Search engines: Exhaustive Grid Search, Seeded Random Search, and Bayesian
  Optimization (Tree-Structured Parzen Estimator — TPE).
- Validation modes:
    1. date_split     : Chronological In-Sample (IS) -> Out-of-Sample (OOS) dates.
    2. symbol_split   : Optimize on IS sample symbols -> validate on OOS symbols.
    3. combined_split : Optimize on IS symbols & IS dates -> validate on OOS symbols & OOS dates.
    4. walk_forward   : Rolling or Anchored Walk-Forward Optimization across N folds
                        with stitched OOS equity curve & Walk-Forward Efficiency (WFE %).
- Risk-adjusted objectives: Calmar (Return/DD), Profit Factor, Sharpe, Net Return, Composite.
- Guardrails: Minimum trade count & Max Drawdown constraints.
- Overfitting defenses: Parameter Plateau / Neighbor Stability score, 2D Heatmap payload,
  and Monte Carlo Stress Testing (trade shuffle, bootstrap resampling, missed-fill dropout,
  extra slippage sensitivity, confidence bands, and drawdown distribution).
- Performance: Preloads all symbols ONCE in memory and executes trials with persist_run=False.
"""

from __future__ import annotations

import copy
import hashlib
import itertools
import json
import math
import os
import random
import re
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from backtest.portfolio import PortfolioBacktestEngine, portfolio_backtest_engine
from config import IST_TZ, config
from core.historical import (
    UnadjustedCorporateActionError,
    default_adjustment_mode,
    normalize_timeframe,
)
from core.jobs import JobCancelledError


VALID_SEARCH_METHODS = ("grid", "random", "bayesian")
VALID_VALIDATION_MODES = ("date_split", "three_way_split", "symbol_split", "combined_split", "walk_forward")
VALID_OBJECTIVES = ("calmar", "profit_factor", "sharpe", "net_return", "composite")
VALID_WF_MODES = ("rolling", "anchored")
VALID_MC_MODES = ("shuffle", "resample")

ALLOWED_RISK_KEYS = {
    "stop_loss_pct": ("Stop Loss (%)", "float", 0.0, 50.0, 0.25),
    "take_profit_pct": ("Take Profit (%)", "float", 0.0, 200.0, 0.5),
    "trailing_sl_pct": ("Trailing SL (%)", "float", 0.0, 50.0, 0.25),
    "trail_trigger_pct": ("Breakeven / Trail Trigger (%)", "float", 0.0, 50.0, 0.1),
    "trail_step_pct": ("Trail Step (%)", "float", 0.0, 25.0, 0.1),
    "max_open_positions": ("Max Open Positions", "int", 1, 50, 1),
}

VISUAL_TUNABLE_OPERAND_FIELDS = (
    ("period", "Period", "int", 2, 250, 1),
    ("value", "Constant", "float", -10000.0, 1000000.0, 1.0),
    ("multiplier", "Multiplier", "float", 0.1, 20.0, 0.25),
    ("param2", "Param 2", "float", 1.0, 200.0, 1.0),
    ("left_bars", "Left Pivot Bars", "int", 1, 30, 1),
    ("right_bars", "Right Pivot Bars", "int", 1, 30, 1),
    ("min_strength", "Min S&R Strength", "int", 0, 100, 5),
)

_MAX_HARD_TRIALS = 400
_PARAM_KEY_RE = re.compile(r"^(param:[A-Za-z0-9_]+|risk:[A-Za-z0-9_]+|rule:(?:entry|exit)(?:\.[A-Za-z0-9_]+)+)$")


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _format_num(val: Any, kind: str = "float") -> Any:
    if isinstance(val, bool):
        return val
    if kind == "int":
        return int(round(_safe_float(val, 0.0)))
    if kind == "str":
        return str(val)
    return round(_safe_float(val, 0.0), 4)


def _suggest_range(default_val: float, kind: str, min_bound: Optional[float], max_bound: Optional[float], step: Optional[float]) -> Tuple[float, float, float]:
    """Generate sensible default [min, max, step] around a parameter's current value."""
    if kind == "int":
        d = int(round(default_val))
        s = max(1, int(round(step or (max(1, round(abs(d) * 0.25)) if d >= 8 else 1))))
        lo = max(int(min_bound) if min_bound is not None else 1, d - s * 2)
        hi = min(int(max_bound) if max_bound is not None else max(d + s * 2, lo + s), d + s * 2)
        if hi <= lo:
            hi = lo + s
        return float(lo), float(hi), float(s)

    d = float(default_val)
    if step and step > 0:
        s = float(step)
    elif abs(d) < 1.0:
        s = 0.1
    elif abs(d) < 10.0:
        s = 0.5
    else:
        s = round(max(1.0, abs(d) * 0.2), 2)
    lo = d - s * 2
    hi = d + s * 2
    if min_bound is not None:
        lo = max(float(min_bound), lo)
    if max_bound is not None:
        hi = min(float(max_bound), hi)
    if hi <= lo:
        hi = lo + s
    return round(lo, 4), round(hi, 4), round(s, 4)


def extract_tunable_params(
    *,
    strategy_mode: str = "python",
    strategy_spec: Optional[Dict[str, Any]] = None,
    current_params: Optional[Dict[str, Any]] = None,
    rule_def: Optional[Dict[str, Any]] = None,
    risk_defaults: Optional[Dict[str, Any]] = None,
    bt_mode: str = "portfolio",
) -> List[Dict[str, Any]]:
    """
    Auto-discover all tunable numeric/categorical parameters for either a Python
    strategy or a Visual Rule Builder strategy, plus universal Risk Exits.
    """
    out: List[Dict[str, Any]] = []
    cur_p = dict(current_params or {})

    if strategy_mode == "python" and strategy_spec:
        for p in strategy_spec.get("params") or []:
            pname = str(p.get("name") or "").strip()
            if not pname:
                continue
            ptype = str(p.get("type") or p.get("kind") or "float").lower()
            raw_def = cur_p.get(pname, p.get("default"))
            options = p.get("options")
            if ptype in {"int", "float"}:
                d_val = _safe_float(raw_def, 1.0)
                min_b = p.get("min_val") if p.get("min_val") is not None else p.get("min")
                max_b = p.get("max_val") if p.get("max_val") is not None else p.get("max")
                step_b = p.get("step")
                lo, hi, st = _suggest_range(d_val, ptype, min_b, max_b, step_b)
                out.append(
                    {
                        "key": f"param:{pname}",
                        "label": str(p.get("label") or pname),
                        "group": "strategy",
                        "type": ptype,
                        "default": _format_num(d_val, ptype),
                        "min": lo,
                        "max": hi,
                        "step": st,
                        "min_bound": min_b,
                        "max_bound": max_b,
                    }
                )
            elif isinstance(options, list) and len(options) > 1:
                out.append(
                    {
                        "key": f"param:{pname}",
                        "label": str(p.get("label") or pname),
                        "group": "strategy",
                        "type": "str",
                        "default": str(raw_def if raw_def is not None else options[0]),
                        "options": [str(x) for x in options],
                    }
                )
    elif strategy_mode == "visual" and isinstance(rule_def, dict):
        def _walk_group(group: Any, section: str, path_prefix: str, cond_counter: List[int]) -> None:
            if not isinstance(group, dict):
                return
            conds = group.get("conditions")
            if not isinstance(conds, list):
                return
            for idx, item in enumerate(conds):
                if not isinstance(item, dict):
                    continue
                if item.get("enabled") is False:
                    continue
                if "conditions" in item and isinstance(item.get("conditions"), list):
                    _walk_group(item, section, f"{path_prefix}.{idx}.conditions", cond_counter)
                    continue
                cond_counter[0] += 1
                c_num = cond_counter[0]
                sec_title = "Entry" if section == "entry" else "Exit"
                for side_key, side_tag in (("left", "L"), ("right", "R")):
                    op = item.get(side_key)
                    if not isinstance(op, dict):
                        continue
                    op_type = str(op.get("type") or "").strip().lower()
                    if not op_type:
                        continue
                    op_pretty = op_type.upper() if len(op_type) <= 4 else op_type.replace("_", " ").title()
                    for field_name, field_label, ftype, fmin, fmax, fstep in VISUAL_TUNABLE_OPERAND_FIELDS:
                        if field_name not in op or op[field_name] is None:
                            continue
                        if field_name == "multiplier" and op_type not in {
                            "supertrend_stop",
                            "supertrend_dir",
                            "bb_upper",
                            "bb_lower",
                            "vol_sma",
                            "atr",
                        } and _safe_float(op[field_name], 1.0) == 1.0:
                            continue
                        if field_name == "value" and op_type != "number":
                            continue
                        d_val = _safe_float(op[field_name], 0.0)
                        lo, hi, st = _suggest_range(d_val, ftype, fmin, fmax, fstep)
                        out.append(
                            {
                                "key": f"rule:{path_prefix}.{idx}.{side_key}.{field_name}",
                                "label": f"{sec_title} #{c_num} · {op_pretty} {field_label} ({side_tag})",
                                "group": "visual_rule",
                                "type": ftype,
                                "default": _format_num(d_val, ftype),
                                "min": lo,
                                "max": hi,
                                "step": st,
                                "min_bound": fmin,
                                "max_bound": fmax,
                            }
                        )
                if item.get("pct") is not None:
                    d_val = _safe_float(item.get("pct"), 1.0)
                    lo, hi, st = _suggest_range(d_val, "float", 0.1, 50.0, 0.25)
                    out.append(
                        {
                            "key": f"rule:{path_prefix}.{idx}.pct",
                            "label": f"{sec_title} #{c_num} · Operator % Threshold",
                            "group": "visual_rule",
                            "type": "float",
                            "default": _format_num(d_val, "float"),
                            "min": lo,
                            "max": hi,
                            "step": st,
                            "min_bound": 0.1,
                            "max_bound": 50.0,
                        }
                    )

        _walk_group(rule_def.get("entry"), "entry", "entry", [0])
        if isinstance(rule_def.get("exit"), dict):
            _walk_group(rule_def.get("exit"), "exit", "exit", [0])

    # Universal risk & execution controls
    rdef = dict(risk_defaults or {})
    for rkey, (rlabel, rtype, rmin, rmax, rstep) in ALLOWED_RISK_KEYS.items():
        if rkey == "max_open_positions" and (bt_mode or "portfolio").lower() != "portfolio":
            continue
        cur_val = rdef.get(rkey)
        if cur_val is None:
            cur_val = 2.0 if rkey == "stop_loss_pct" else (5.0 if rkey == "take_profit_pct" else (5 if rkey == "max_open_positions" else 0.0))
        d_val = _safe_float(cur_val, 0.0)
        lo, hi, st = _suggest_range(d_val if d_val > 0 else (0.5 if rtype == "float" else 2.0), rtype, rmin, rmax, rstep)
        out.append(
            {
                "key": f"risk:{rkey}",
                "label": rlabel,
                "group": "risk",
                "type": rtype,
                "default": _format_num(d_val, rtype),
                "min": lo,
                "max": hi,
                "step": st,
                "min_bound": rmin,
                "max_bound": rmax,
            }
        )
    return out


def expand_param_space(param_specs: Sequence[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Validate and expand user parameter range specs into discrete value lists.
    Returns `(normalized_axes, raw_error_notes)`.
    Each axis has: `key`, `label`, `type`, `values` (deduplicated sorted list).
    """
    axes: List[Dict[str, Any]] = []
    seen_keys: set[str] = set()
    for raw in param_specs:
        if not isinstance(raw, dict):
            continue
        if raw.get("enabled") is False:
            continue
        key = str(raw.get("key") or "").strip()
        if not key or not _PARAM_KEY_RE.match(key):
            raise ValueError(f"Invalid parameter key '{key}'.")
        if key in seen_keys:
            continue
        seen_keys.add(key)
        ptype = str(raw.get("type") or "float").lower()
        label = str(raw.get("label") or key)

        explicit_vals = raw.get("values")
        values: List[Any] = []
        if isinstance(explicit_vals, list) and len(explicit_vals) > 0:
            for v in explicit_vals[:60]:
                if ptype == "str":
                    sv = str(v).strip()
                    if sv and sv not in values:
                        values.append(sv)
                else:
                    nv = _format_num(v, ptype)
                    if nv not in values:
                        values.append(nv)
        else:
            lo = _safe_float(raw.get("min"), 0.0)
            hi = _safe_float(raw.get("max"), lo)
            step = _safe_float(raw.get("step"), 1.0)
            if step <= 0:
                step = 1.0 if ptype == "int" else 0.5
            if hi < lo:
                lo, hi = hi, lo
            # Safety cap: at most 40 discrete points per single axis
            count = int(math.floor((hi - lo) / step + 1e-9)) + 1
            if count > 40:
                step = (hi - lo) / 39.0
                count = 40
            for idx in range(count):
                val = lo + idx * step
                if val > hi + 1e-9:
                    break
                nv = _format_num(val, ptype)
                if nv not in values:
                    values.append(nv)
            hi_nv = _format_num(hi, ptype)
            if values and hi_nv not in values and abs(_safe_float(hi_nv) - _safe_float(values[-1])) > 1e-6 and len(values) < 40:
                # Only append upper endpoint if close to exact step grid or single-point
                if count <= 2:
                    values.append(hi_nv)

        if not values:
            raise ValueError(f"Parameter '{label}' produced no candidate values.")
        axes.append({"key": key, "label": label, "type": ptype, "values": values})

    if not axes:
        raise ValueError("Select at least one parameter to optimize.")
    return axes, []


def generate_candidates(
    axes: List[Dict[str, Any]],
    *,
    search_method: str = "grid",
    max_trials: int = 120,
    seed: int = 42,
) -> Tuple[List[Dict[str, Any]], int, str]:
    """
    Build the candidate parameter list up to `max_trials`.
    Returns `(candidates, total_grid_size, effective_method)`.
    """
    eff_max = max(2, min(_MAX_HARD_TRIALS, int(max_trials or 120)))
    total_grid = 1
    for ax in axes:
        total_grid *= len(ax["values"])

    keys = [ax["key"] for ax in axes]
    value_lists = [ax["values"] for ax in axes]
    eff_method = (search_method or "grid").strip().lower()
    if eff_method not in VALID_SEARCH_METHODS:
        eff_method = "grid"

    if eff_method == "grid" and total_grid <= eff_max:
        candidates = [
            {k: v for k, v in zip(keys, combo)}
            for combo in itertools.product(*value_lists)
        ]
        return candidates, total_grid, "grid"

    # Stratified / seeded random sampling without duplicates
    rng = random.Random(int(seed))
    if total_grid <= 20000:
        all_combos = list(itertools.product(*value_lists))
        rng.shuffle(all_combos)
        sampled = all_combos[:eff_max]
        candidates = [{k: v for k, v in zip(keys, combo)} for combo in sampled]
        return candidates, total_grid, "random" if eff_method == "random" else "grid_sampled"

    seen: set[Tuple[Any, ...]] = set()
    candidates = []
    attempts = 0
    while len(candidates) < eff_max and attempts < eff_max * 10:
        attempts += 1
        combo = tuple(rng.choice(vl) for vl in value_lists)
        if combo in seen:
            continue
        seen.add(combo)
        candidates.append({k: v for k, v in zip(keys, combo)})
    return candidates, total_grid, "random" if eff_method == "random" else "grid_sampled"


class _TPESampler:
    """
    Pure-Python deterministic Tree-Structured Parzen Estimator (Bayesian
    Optimization) over discrete/ordinal parameter axes.

    - Warmup phase: stratified random exploration (~30% of budget, min 4 / max 14).
    - Adaptive phase: partitions observed trials into top-gamma `l(x)` and rest
      `g(x)`, fits Parzen Gaussian KDEs (ordinal axes) or Laplace-smoothed
      categorical densities (string axes), and picks the unseen candidate
      maximizing log(l(x) / g(x)) (Expected Improvement proxy).
    """

    def __init__(
        self,
        axes: List[Dict[str, Any]],
        *,
        budget: int,
        seed: int = 42,
        gamma: float = 0.25,
    ) -> None:
        self.axes = axes
        self.keys = [ax["key"] for ax in axes]
        self.value_lists = [ax["values"] for ax in axes]
        self.axis_types = [str(ax.get("type") or "float").lower() for ax in axes]
        self.total_grid = 1
        for vl in self.value_lists:
            self.total_grid *= len(vl)
        self.budget = max(1, min(int(budget), self.total_grid, _MAX_HARD_TRIALS))
        self.n_startup = max(4, min(14, int(round(self.budget * 0.30))))
        if self.budget <= 6:
            self.n_startup = max(2, self.budget // 2)
        self.gamma = max(0.15, min(0.40, float(gamma)))
        self.rng = random.Random(int(seed))

        self._seen_idx: set[Tuple[int, ...]] = set()
        self._observed: List[Tuple[Tuple[int, ...], float, bool]] = []
        self._unseen_pool: Optional[List[Tuple[int, ...]]] = None
        if self.total_grid <= 4000:
            self._unseen_pool = list(
                itertools.product(*(range(len(vl)) for vl in self.value_lists))
            )
            self.rng.shuffle(self._unseen_pool)

    def _idx_to_cand(self, idx_tuple: Tuple[int, ...]) -> Dict[str, Any]:
        return {k: vl[i] for k, vl, i in zip(self.keys, self.value_lists, idx_tuple)}

    def _sample_random_unseen(self) -> Optional[Tuple[int, ...]]:
        if self._unseen_pool is not None:
            while self._unseen_pool:
                cand_idx = self._unseen_pool.pop()
                if cand_idx not in self._seen_idx:
                    return cand_idx
            return None
        for _ in range(300):
            cand_idx = tuple(self.rng.randrange(len(vl)) for vl in self.value_lists)
            if cand_idx not in self._seen_idx:
                return cand_idx
        return None

    def _norm_pos(self, axis_i: int, idx_val: int) -> float:
        m = len(self.value_lists[axis_i])
        if m <= 1:
            return 0.5
        return float(idx_val) / float(m - 1)

    def _kde_bandwidth(self, coords: List[float]) -> float:
        n = len(coords)
        if n <= 1:
            return 0.25
        mean_c = sum(coords) / float(n)
        var = sum((c - mean_c) ** 2 for c in coords) / float(n)
        std = math.sqrt(max(var, 1e-6))
        bw = 1.06 * std * (n ** -0.2)
        return max(0.08, min(0.35, bw))

    def _axis_log_ratio(
        self,
        axis_i: int,
        cand_idx_val: int,
        good_vals: List[int],
        bad_vals: List[int],
    ) -> float:
        m = len(self.value_lists[axis_i])
        if m <= 1:
            return 0.0
        atype = self.axis_types[axis_i]
        if atype == "str" or m <= 2:
            alpha = 0.5
            p_l = (sum(1 for v in good_vals if v == cand_idx_val) + alpha) / (len(good_vals) + alpha * m)
            p_g = (sum(1 for v in bad_vals if v == cand_idx_val) + alpha) / (len(bad_vals) + alpha * m)
            return math.log(max(p_l, 1e-9) / max(p_g, 1e-9))

        u = self._norm_pos(axis_i, cand_idx_val)
        good_u = [self._norm_pos(axis_i, v) for v in good_vals]
        bad_u = [self._norm_pos(axis_i, v) for v in bad_vals]
        bw_l = self._kde_bandwidth(good_u)
        bw_g = self._kde_bandwidth(bad_u)
        inv_2bw_l = 1.0 / (2.0 * bw_l * bw_l)
        inv_2bw_g = 1.0 / (2.0 * bw_g * bw_g)

        l_dens = 0.05 + (
            sum(math.exp(-((u - g) ** 2) * inv_2bw_l) for g in good_u) / float(max(1, len(good_u)))
        )
        g_dens = 0.05 + (
            sum(math.exp(-((u - b) ** 2) * inv_2bw_g) for b in bad_u) / float(max(1, len(bad_u)))
        )
        return math.log(max(l_dens, 1e-9) / max(g_dens, 1e-9))

    def suggest(self) -> Optional[Tuple[Dict[str, Any], Tuple[int, ...], str]]:
        if len(self._seen_idx) >= self.budget or len(self._seen_idx) >= self.total_grid:
            return None

        # Warmup exploration phase
        if len(self._observed) < self.n_startup or len(self._observed) < 4:
            idx_t = self._sample_random_unseen()
            if idx_t is None:
                return None
            self._seen_idx.add(idx_t)
            return self._idx_to_cand(idx_t), idx_t, "explore"

        # Split observed into good (L) and rest (G)
        ranked = sorted(
            self._observed,
            key=lambda item: (1 if item[2] else 0, item[1]),
            reverse=True,
        )
        n_good = max(2, min(len(ranked) - 1, int(math.ceil(self.gamma * len(ranked)))))
        good_obs = ranked[:n_good]
        bad_obs = ranked[n_good:]
        if not bad_obs:
            bad_obs = ranked[-1:]

        # Build candidate pool: mix of local perturbations around good points + global draws
        pool: List[Tuple[int, ...]] = []
        pool_seen: set[Tuple[int, ...]] = set()
        n_axes = len(self.axes)

        # 1) Local perturbations around good observations (strong plateau exploitation)
        for _ in range(32):
            base_idx = self.rng.choice(good_obs)[0]
            mutated = list(base_idx)
            # Perturb 1 or 2 axes near the good observation
            k_mut = 1 if n_axes == 1 else self.rng.randint(1, min(2, n_axes))
            for ax_i in self.rng.sample(range(n_axes), k_mut):
                m = len(self.value_lists[ax_i])
                if m <= 1:
                    continue
                if self.axis_types[ax_i] == "str":
                    mutated[ax_i] = self.rng.randrange(m)
                else:
                    sigma_steps = max(1.0, m * 0.18)
                    delta = int(round(self.rng.gauss(0.0, sigma_steps)))
                    if delta == 0:
                        delta = self.rng.choice((-1, 1))
                    mutated[ax_i] = max(0, min(m - 1, mutated[ax_i] + delta))
            t_mut = tuple(mutated)
            if t_mut not in self._seen_idx and t_mut not in pool_seen:
                pool_seen.add(t_mut)
                pool.append(t_mut)

        # 2) Global unseen candidates
        if self._unseen_pool is not None:
            # Sample up to 36 unseen entries without removing them yet
            sample_n = min(36, len(self._unseen_pool))
            if sample_n > 0:
                for t_cand in self.rng.sample(self._unseen_pool, sample_n):
                    if t_cand not in self._seen_idx and t_cand not in pool_seen:
                        pool_seen.add(t_cand)
                        pool.append(t_cand)
        else:
            for _ in range(48):
                t_cand = tuple(self.rng.randrange(len(vl)) for vl in self.value_lists)
                if t_cand not in self._seen_idx and t_cand not in pool_seen:
                    pool_seen.add(t_cand)
                    pool.append(t_cand)

        if not pool:
            idx_t = self._sample_random_unseen()
            if idx_t is None:
                return None
            self._seen_idx.add(idx_t)
            return self._idx_to_cand(idx_t), idx_t, "tpe"

        # Score each candidate in pool by sum_j log(l_j(x_j) / g_j(x_j))
        good_by_axis = [[obs[0][j] for obs in good_obs] for j in range(n_axes)]
        bad_by_axis = [[obs[0][j] for obs in bad_obs] for j in range(n_axes)]

        best_idx = pool[0]
        best_ei = -1e18
        for t_cand in pool:
            ei = 0.0
            for j in range(n_axes):
                ei += self._axis_log_ratio(j, t_cand[j], good_by_axis[j], bad_by_axis[j])
            # Tiny jitter for tie-breaking
            ei += self.rng.uniform(-1e-6, 1e-6)
            if ei > best_ei:
                best_ei = ei
                best_idx = t_cand

        self._seen_idx.add(best_idx)
        return self._idx_to_cand(best_idx), best_idx, "tpe"

    def observe(self, idx_tuple: Tuple[int, ...], score: float, feasible: bool) -> None:
        self._observed.append((idx_tuple, _safe_float(score, -999.0), bool(feasible)))


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile (q in [0, 100]) on a pre-sorted list."""
    if not sorted_vals:
        return 0.0
    n = len(sorted_vals)
    if n == 1:
        return float(sorted_vals[0])
    pos = (max(0.0, min(100.0, float(q))) / 100.0) * (n - 1)
    lo = int(math.floor(pos))
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


def _extract_mc_trades(
    trades: Optional[Sequence[Dict[str, Any]]],
    *,
    scale: float = 1.0,
    max_items: int = 500,
) -> List[Dict[str, Any]]:
    """Convert raw backtest trade dicts into compact Monte Carlo trade records."""
    out: List[Dict[str, Any]] = []
    if not trades:
        return out
    eff_scale = max(1e-6, _safe_float(scale, 1.0))
    for tr in list(trades)[-max_items:]:
        if not isinstance(tr, dict):
            continue
        raw_pnl = tr.get("pnl")
        if raw_pnl is None:
            raw_pnl = tr.get("net_pnl")
        pnl = _safe_float(raw_pnl, 0.0) * eff_scale
        ep = _safe_float(tr.get("entry_price"), 0.0)
        xp = _safe_float(tr.get("exit_price"), ep)
        qty = abs(_safe_float(tr.get("qty"), 0.0)) * eff_scale
        out.append(
            {
                "pnl": round(pnl, 2),
                "entry_price": round(ep, 2),
                "exit_price": round(xp, 2),
                "qty": round(qty, 4),
            }
        )
    return out


def _monte_carlo_assumptions(mode: str, skip_pct: float, slip_bps: float) -> Dict[str, Any]:
    """Explicit methodology metadata and unmodeled assumptions for Monte Carlo output (H-08)."""
    return {
        "is_forecast": False,
        "methodology": "iid_trade_sequence_stress",
        "sampling_mode": mode,
        "summary": (
            "Trade-sequence stress analysis only — NOT a probability forecast of future account performance. "
            "Permutes or resamples realized trade PnLs independently and does not model portfolio-level constraints."
        ),
        "modeled_stresses": [
            f"Trade-order randomization ({'bootstrap with replacement' if mode == 'resample' else 'permutation shuffle'})",
            f"Random missed-fill dropout ({round(skip_pct, 2):.2f}%)",
            f"Additional round-trip slippage friction ({round(slip_bps, 2):.2f} bps/leg)",
        ],
        "not_modeled": [
            "Correlated or concurrent multi-symbol positions and simultaneous drawdown clustering",
            "Dynamic capital utilization, leverage, margin constraints, and compounding size shifts",
            "Market regime shifts, serial autocorrelation, and volatility clustering",
            "Order-book liquidity constraints, circuit limits, and gap-through execution risk",
        ],
    }


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam's rational approximation to the inverse standard normal CDF (stdlib-only)."""
    p = max(1e-12, min(1.0 - 1e-12, float(p)))
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q) + 1.0
        )
    if p <= phigh:
        q = p - 0.5
        r = q * q
        return (
            (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q
        ) / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
        ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q) + 1.0
    )


def _split_dates_three_way(
    sorted_dates: List[str],
    train_ratio: float = 0.60,
    final_test_pct: float = 0.20,
) -> Tuple[str, str, str, str, str, str]:
    """
    Chronological 3-way split:
      1. train      (parameter search)
      2. validation (candidate selection among Top-K)
      3. final_test (untouched one-time holdout for the single chosen winner)
    """
    n = len(sorted_dates)
    if n < 12:
        raise ValueError(
            f"At least 12 trading dates are required for a 3-way train/validation/final_test split (got {n})."
        )
    ft_pct = max(0.10, min(0.35, float(final_test_pct or 0.20)))
    tr_pct = max(0.35, min(0.80 - ft_pct, float(train_ratio or 0.60)))
    if 1.0 - tr_pct - ft_pct < 0.10:
        tr_pct = max(0.35, 1.0 - ft_pct - 0.15)

    train_end = max(4, min(n - 6, int(round(n * tr_pct))))
    val_end = max(train_end + 3, min(n - 3, int(round(n * (1.0 - ft_pct)))))
    return (
        sorted_dates[0],
        sorted_dates[train_end - 1],
        sorted_dates[train_end],
        sorted_dates[val_end - 1],
        sorted_dates[val_end],
        sorted_dates[-1],
    )


class _HoldoutGovernanceStore:
    """
    C-03: Persistent file-backed registry tracking untouched final holdout evaluations.
    Prevents silent repeat-peeking/overfitting against the same final holdout window
    across optimization runs unless the caller explicitly opts in with
    `allow_holdout_reuse=True` (which flags the holdout as compromised).
    """

    def __init__(self, registry_path: Optional[Path] = None) -> None:
        self._path = Path(registry_path) if registry_path is not None else (config.DATA_DIR / "optimizer_holdout_registry.json")
        self._lock = threading.RLock()

    @staticmethod
    def build_key(
        *,
        strategy_id: str,
        exchange: str,
        timeframe: str,
        oos_symbols: Sequence[str],
        final_test_from: str,
        final_test_to: str,
    ) -> str:
        payload = {
            "strategy": str(strategy_id or "").strip().lower(),
            "exchange": str(exchange or "NSE").strip().upper(),
            "timeframe": str(timeframe or "1day").strip().lower(),
            "oos_symbols": sorted({str(s).strip().upper() for s in oos_symbols if str(s).strip()}),
            "final_test_from": str(final_test_from or "")[:10],
            "final_test_to": str(final_test_to or "")[:10],
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    def _load_locked(self) -> Dict[str, Any]:
        if not self._path.exists():
            return {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_locked(self, data: Dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        tmp_path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp_path, self._path)

    def get_record(self, holdout_key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            data = self._load_locked()
            rec = data.get(holdout_key)
            return dict(rec) if isinstance(rec, dict) else None

    def record_reveal(
        self,
        holdout_key: str,
        *,
        opt_id: str,
        strategy_id: str,
        exchange: str,
        timeframe: str,
        oos_symbols: Sequence[str],
        final_test_from: str,
        final_test_to: str,
        selected_trial_id: Optional[int],
    ) -> Dict[str, Any]:
        now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        with self._lock:
            data = self._load_locked()
            existing = data.get(holdout_key)
            prev_count = int(existing.get("reveal_count", 0)) if isinstance(existing, dict) else 0
            first_at = str(existing.get("first_revealed_at_ist") or now_ist) if isinstance(existing, dict) else now_ist
            first_opt = str(existing.get("first_opt_id") or opt_id) if isinstance(existing, dict) else opt_id
            rec = {
                "holdout_key": holdout_key,
                "strategy": str(strategy_id or ""),
                "exchange": str(exchange or "NSE"),
                "timeframe": str(timeframe or "1day"),
                "oos_symbols": sorted({str(s).strip().upper() for s in oos_symbols if str(s).strip()}),
                "final_test_from": str(final_test_from or "")[:10],
                "final_test_to": str(final_test_to or "")[:10],
                "reveal_count": prev_count + 1,
                "first_opt_id": first_opt,
                "last_opt_id": opt_id,
                "first_revealed_at_ist": first_at,
                "last_revealed_at_ist": now_ist,
                "last_selected_trial_id": selected_trial_id,
            }
            data[holdout_key] = rec
            self._save_locked(data)
            return dict(rec)


def _extract_daily_returns(equity_curve: Any) -> Dict[str, float]:
    """
    Convert a trial `equity_curve` into chronological `{YYYY-MM-DD: simple_return}`
    using end-of-day equity values so returns align cleanly across trials for CSCV & DSR.
    """
    if not isinstance(equity_curve, list) or len(equity_curve) < 2:
        return {}
    by_date: Dict[str, float] = {}
    for pt in equity_curve:
        if not isinstance(pt, dict):
            continue
        dt_str = str(pt.get("date") or pt.get("ts_ist") or "").strip()[:10]
        eq = _safe_float(pt.get("equity"), 0.0)
        if len(dt_str) == 10 and eq > 0.0:
            by_date[dt_str] = eq
    if len(by_date) < 3:
        return {}
    sorted_days = sorted(by_date.keys())
    rets: Dict[str, float] = {}
    for i in range(1, len(sorted_days)):
        prev_eq = by_date[sorted_days[i - 1]]
        cur_eq = by_date[sorted_days[i]]
        if prev_eq > 0.0:
            rets[sorted_days[i]] = (cur_eq - prev_eq) / prev_eq
    return rets


def _compute_return_moments(returns: Sequence[float]) -> Optional[Tuple[int, float, float]]:
    """
    Compute `(n, skewness_gamma3, pearson_kurtosis_gamma4)` for a return series.
    Returns None when variance is near zero or sample count < 10.
    """
    vals = [float(r) for r in returns if math.isfinite(float(r))]
    n = len(vals)
    if n < 10:
        return None
    mean = sum(vals) / float(n)
    diffs = [v - mean for v in vals]
    m2 = sum(d * d for d in diffs) / float(n)
    if m2 <= 1e-18:
        return (n, 0.0, 3.0)
    sd = math.sqrt(m2)
    m3 = sum(d * d * d for d in diffs) / float(n)
    m4 = sum(d * d * d * d for d in diffs) / float(n)
    skew = m3 / (sd ** 3)
    kurt = max(1.0 + skew * skew, m4 / (m2 * m2))
    return (n, skew, kurt)


def _compute_cscv_pbo(
    trial_returns: Sequence[Dict[str, float]],
    *,
    max_slices: int = 8,
) -> Optional[Dict[str, Any]]:
    """
    C-04: Combinatorially Symmetric Cross-Validation (CSCV) Probability of Backtest Overfitting
    per Bailey, Borwein, López de Prado & Zhu (2015).

    Requires >= 4 trials sharing >= 24 aligned return dates. Partitions the aligned T dates
    into an even number S of contiguous sub-periods (S in {8, 6, 4}), enumerates every C(S, S/2)
    symmetric IS/OOS split, identifies the IS Sharpe-maximizing trial n*, and measures how
    often n* ranks at or below the OOS median (logit <= 0).
    """
    valid_maps = [m for m in trial_returns if isinstance(m, dict) and len(m) >= 24]
    if len(valid_maps) < 4:
        return None
    common_dates = sorted(set.intersection(*(set(m.keys()) for m in valid_maps)))
    t_len = len(common_dates)
    if t_len < 24:
        return None

    s_count = 8 if t_len >= 64 else (6 if t_len >= 36 else 4)
    if max_slices in {4, 6, 8}:
        s_count = min(s_count, int(max_slices))
    if s_count < 4 or s_count % 2 != 0:
        s_count = 4

    n_trials = len(valid_maps)
    aligned_rows: List[List[float]] = [
        [float(m[d]) for d in common_dates]
        for m in valid_maps
    ]

    # Partition common_dates cleanly into s_count equal-length (off by at most 1) contiguous slices
    base_len, rem = divmod(t_len, s_count)
    slice_bounds: List[Tuple[int, int]] = []
    pos = 0
    for s_idx in range(s_count):
        step = base_len + (1 if s_idx < rem else 0)
        slice_bounds.append((pos, pos + step))
        pos += step

    # Precompute sufficient statistics (sum, sum_sq, count) per (slice, trial) -> O(1) Sharpe per split
    slice_sum: List[List[float]] = []
    slice_sq: List[List[float]] = []
    slice_cnt: List[int] = []
    for lo, hi in slice_bounds:
        cnt = hi - lo
        sums = [sum(row[lo:hi]) for row in aligned_rows]
        sqs = [sum(x * x for x in row[lo:hi]) for row in aligned_rows]
        slice_sum.append(sums)
        slice_sq.append(sqs)
        slice_cnt.append(cnt)

    def _split_sharpes(slice_indices: Sequence[int]) -> List[float]:
        cnt = sum(slice_cnt[si] for si in slice_indices)
        if cnt < 2:
            return [0.0] * n_trials
        inv_cnt = 1.0 / float(cnt)
        srs: List[float] = []
        for tr_i in range(n_trials):
            s_val = sum(slice_sum[si][tr_i] for si in slice_indices)
            sq_val = sum(slice_sq[si][tr_i] for si in slice_indices)
            mean = s_val * inv_cnt
            var = max(0.0, sq_val * inv_cnt - mean * mean)
            # Sample std correction
            var_sample = var * (float(cnt) / float(cnt - 1))
            if var_sample <= 1e-18:
                srs.append(0.0 if abs(mean) <= 1e-12 else (10.0 if mean > 0 else -10.0))
            else:
                srs.append((mean / math.sqrt(var_sample)) * math.sqrt(252.0))
        return srs

    all_slice_ids = set(range(s_count))
    logits: List[float] = []
    underperform_count = 0
    for is_combo in itertools.combinations(range(s_count), s_count // 2):
        oos_combo = tuple(sorted(all_slice_ids - set(is_combo)))
        is_srs = _split_sharpes(is_combo)
        oos_srs = _split_sharpes(oos_combo)
        best_idx = max(range(n_trials), key=lambda i: is_srs[i])
        target_oos = oos_srs[best_idx]
        # Mid-rank in OOS performance (1 = worst, N = best)
        less = sum(1 for v in oos_srs if v < target_oos - 1e-12)
        equal = sum(1 for v in oos_srs if abs(v - target_oos) <= 1e-12)
        rank = less + 0.5 * (equal + 1.0)
        omega = max(1e-4, min(1.0 - 1e-4, rank / float(n_trials + 1)))
        logit = math.log(omega / (1.0 - omega))
        logits.append(logit)
        if logit <= 0.0:
            underperform_count += 1

    if not logits:
        return None
    sorted_logits = sorted(logits)
    mid = len(sorted_logits) // 2
    median_logit = (
        sorted_logits[mid]
        if len(sorted_logits) % 2 == 1
        else 0.5 * (sorted_logits[mid - 1] + sorted_logits[mid])
    )
    return {
        "cscv_pbo": round(underperform_count / float(len(logits)), 4),
        "cscv_slices": s_count,
        "cscv_combinations": len(logits),
        "cscv_aligned_bars": t_len,
        "cscv_median_logit": round(median_logit, 4),
    }


def _compute_multiple_testing_diagnostics(
    *,
    trials: Sequence[Dict[str, Any]],
    oos_trials: Sequence[Dict[str, Any]],
    best_trial: Optional[Dict[str, Any]],
    sample_days: int,
    wf_folds: Optional[Sequence[Dict[str, Any]]] = None,
    trial_returns: Optional[Dict[int, Dict[str, float]]] = None,
    best_returns: Optional[Sequence[float]] = None,
) -> Dict[str, Any]:
    """
    Compute Deflated Sharpe Ratio (DSR) and Overfitting Diagnostics (C-04 / H-06):
    - Bailey & López de Prado (2014) DSR using empirical skewness (gamma_3) &
      Pearson kurtosis (gamma_4) when return series are available (with Gaussian fallback).
    - True Combinatorially Symmetric Cross-Validation (CSCV) `cscv_pbo` over aligned
      trial return streams when >= 4 trials share >= 24 bars.
    - Honestly named rank/fold degradation heuristic (`oos_rank_degradation`) alongside
      or in fallback for CSCV.
    """
    n_trials = max(1, len(trials))
    sharpes = [_safe_float((t.get("is_metrics") or {}).get("sharpe_ratio"), 0.0) for t in trials]
    mean_sr = sum(sharpes) / float(len(sharpes)) if sharpes else 0.0
    if len(sharpes) > 1:
        var_sr = sum((s - mean_sr) ** 2 for s in sharpes) / float(len(sharpes) - 1)
        sr_std = math.sqrt(max(0.0, var_sr))
    else:
        sr_std = 0.0

    # Expected maximum Sharpe under the null across N independent trials (Bailey & López de Prado 2014)
    euler_gamma = 0.5772156649015329
    if n_trials <= 1:
        expected_max_sr_null = 0.0
    else:
        eff_std = max(sr_std, 0.25)
        z1 = _norm_ppf(1.0 - 1.0 / float(n_trials))
        z2 = _norm_ppf(1.0 - 1.0 / (float(n_trials) * math.e))
        expected_max_sr_null = max(0.0, eff_std * ((1.0 - euler_gamma) * z1 + euler_gamma * z2))

    # Observed Sharpe: prefer out-of-sample / validation Sharpe if available, else IS Sharpe
    obs_sr = 0.0
    if best_trial is not None:
        oos_m = best_trial.get("oos_metrics") or {}
        is_m = best_trial.get("is_metrics") or {}
        if oos_m and oos_m.get("total_trades", 0) > 0:
            obs_sr = _safe_float(oos_m.get("sharpe_ratio"), 0.0)
        else:
            obs_sr = _safe_float(is_m.get("sharpe_ratio"), 0.0)
    elif wf_folds:
        oos_srs = [_safe_float((f.get("oos_metrics") or {}).get("sharpe_ratio"), 0.0) for f in wf_folds]
        obs_sr = sum(oos_srs) / float(len(oos_srs)) if oos_srs else 0.0

    # Annualized Sharpe -> single-period Sharpe conversion so sqrt(T - 1) and moments match Bailey-López de Prado (2014)
    ann_factor = 252.0
    moments = _compute_return_moments(best_returns) if best_returns else None
    obs_n = max(2, int(moments[0] if moments is not None else (sample_days or 2)))
    sr_per_bar = obs_sr / math.sqrt(ann_factor)
    sr0_per_bar = expected_max_sr_null / math.sqrt(ann_factor)

    # Gaussian DSR baseline (gamma_3 = 0, gamma_4 = 3)
    gauss_denom = math.sqrt(max(1e-6, 1.0 + 0.5 * sr_per_bar * sr_per_bar))
    z_dsr_gauss = ((sr_per_bar - sr0_per_bar) * math.sqrt(float(obs_n - 1))) / gauss_denom
    dsr_gauss = round(max(0.0, min(1.0, _norm_cdf(z_dsr_gauss))), 4)

    if moments is not None:
        _, skew_val, kurt_val = moments
        var_term = 1.0 - skew_val * sr_per_bar + ((kurt_val - 1.0) / 4.0) * (sr_per_bar * sr_per_bar)
        ng_denom = math.sqrt(max(1e-6, var_term))
        z_dsr = ((sr_per_bar - sr0_per_bar) * math.sqrt(float(obs_n - 1))) / ng_denom
        dsr = round(max(0.0, min(1.0, _norm_cdf(z_dsr))), 4)
        dsr_method = "bailey_lopez_de_prado_non_gaussian"
        excess_kurt = round(kurt_val - 3.0, 4)
        skew_out: Optional[float] = round(skew_val, 4)
    else:
        dsr = dsr_gauss
        dsr_method = "gaussian_approx_no_return_series"
        excess_kurt = None
        skew_out = None

    # Honestly named IS->OOS rank/fold degradation heuristic (never misrepresented as true CSCV PBO)
    if wf_folds:
        degraded = sum(
            1
            for f in wf_folds
            if _safe_float((f.get("oos_metrics") or {}).get("total_return_pct"), 0.0) <= 0.0
            or _safe_float(f.get("fold_wfe_pct"), 0.0) < 25.0
        )
        oos_rank_degradation = round(degraded / float(max(1, len(wf_folds))), 4)
        heuristic_method = "walk_forward_fold_degradation_heuristic"
    else:
        valid_oos = [t for t in oos_trials if isinstance(t.get("oos_metrics"), dict)]
        if len(valid_oos) >= 2:
            oos_scores = sorted(
                _safe_float(t["oos_metrics"].get("score"), -999.0) for t in valid_oos
            )
            median_oos = oos_scores[len(oos_scores) // 2]
            top_half_n = max(1, len(valid_oos) // 2)
            top_half = valid_oos[:top_half_n]
            underperforming = sum(
                1
                for t in top_half
                if _safe_float(t["oos_metrics"].get("score"), -999.0) < median_oos
                or (
                    _safe_float((t.get("is_metrics") or {}).get("total_return_pct"), 0.0) > 0
                    and _safe_float(t["oos_metrics"].get("total_return_pct"), 0.0) <= 0
                )
            )
            oos_rank_degradation = round(underperforming / float(top_half_n), 4)
        elif len(valid_oos) == 1:
            t0 = valid_oos[0]
            oos_ret = _safe_float(t0["oos_metrics"].get("total_return_pct"), 0.0)
            oos_rank_degradation = 0.0 if oos_ret > 0 else 1.0
        else:
            oos_rank_degradation = 1.0 if n_trials > 1 else 0.5
        heuristic_method = "oos_rank_degradation_heuristic"

    # True Combinatorially Symmetric Cross-Validation (CSCV) PBO when aligned return streams exist
    cscv_info: Optional[Dict[str, Any]] = None
    if not wf_folds and trial_returns:
        ret_list = [trial_returns[t["trial_id"]] for t in trials if t.get("trial_id") in trial_returns]
        cscv_info = _compute_cscv_pbo(ret_list)

    cscv_pbo: Optional[float] = cscv_info["cscv_pbo"] if cscv_info else None
    eff_pbo = cscv_pbo if cscv_pbo is not None else oos_rank_degradation
    pbo_method = "cscv_combinatorial_pbo" if cscv_pbo is not None else heuristic_method

    if dsr < 0.50 or eff_pbo >= 0.50 or (n_trials >= 50 and dsr < 0.70):
        risk_level = "high"
    elif dsr < 0.75 or eff_pbo >= 0.30 or n_trials >= 25:
        risk_level = "moderate"
    else:
        risk_level = "low"

    warning: Optional[str] = None
    pbo_label = f"CSCV PBO={cscv_pbo:.2f}" if cscv_pbo is not None else f"OOS rank-degradation={oos_rank_degradation:.2f}"
    if risk_level == "high":
        warning = (
            f"High multiple-testing / overfitting risk across {n_trials} trials "
            f"(DSR={dsr:.2f}, {pbo_label}, null max Sharpe={expected_max_sr_null:.2f}). "
            "Validate on an untouched final holdout before trusting this parameter set."
        )
    elif risk_level == "moderate":
        warning = (
            f"Moderate selection-bias risk across {n_trials} trials "
            f"(DSR={dsr:.2f}, {pbo_label}). Prefer broader parameter plateaus and untouched holdout checks."
        )

    bonferroni_alpha = round(0.05 / float(max(1, n_trials)), 6)
    z_stat = max(0.0, float(obs_sr)) * math.sqrt(max(2, obs_n) / 252.0)
    raw_p_value = round(math.erfc(z_stat / math.sqrt(2.0)) if z_stat > 0 else 1.0, 6)
    passes_bonferroni = bool(obs_sr > 0 and raw_p_value <= bonferroni_alpha)

    return {
        "evaluated_trials": n_trials,
        "observed_sharpe": round(obs_sr, 4),
        "trial_sharpe_std": round(sr_std, 4),
        "expected_max_sharpe_null": round(expected_max_sr_null, 4),
        "deflated_sharpe_ratio": dsr,
        "dsr_method": dsr_method,
        "dsr_gaussian_approx": dsr_gauss,
        "bonferroni_alpha": bonferroni_alpha,
        "raw_p_value": raw_p_value,
        "passes_bonferroni": passes_bonferroni,
        "return_skewness": skew_out,
        "return_excess_kurtosis": excess_kurt,
        "sample_observations": obs_n,
        "cscv_pbo": cscv_pbo,
        "cscv_slices": cscv_info["cscv_slices"] if cscv_info else None,
        "cscv_combinations": cscv_info["cscv_combinations"] if cscv_info else None,
        "cscv_median_logit": cscv_info["cscv_median_logit"] if cscv_info else None,
        "oos_rank_degradation": oos_rank_degradation,
        "pbo_method": pbo_method,
        "multiple_testing_risk": risk_level,
        "warning": warning,
    }


def run_monte_carlo_stress_test(
    trades: Sequence[Dict[str, Any]],
    *,
    initial_capital: float = 500000.0,
    simulations: int = 500,
    mode: str = "shuffle",
    skip_trade_pct: float = 5.0,
    extra_slippage_bps: float = 2.0,
    seed: int = 42,
) -> Dict[str, Any]:
    """
    Monte Carlo robustness & tail-risk stress test on realized backtest trades.

    Simulates randomized trade ordering (`shuffle`) or bootstrap resampling
    (`resample`), plus real-world execution stress:
    - `skip_trade_pct` (0-30%): random missed entries / order-routing dropouts.
    - `extra_slippage_bps` (0-100 bps/leg): extra round-trip execution friction.
    """
    init_cap = max(1000.0, _safe_float(initial_capital, 500000.0))
    eff_sims = max(50, min(2000, int(simulations or 500)))
    eff_mode = (mode or "shuffle").strip().lower()
    if eff_mode not in VALID_MC_MODES:
        eff_mode = "shuffle"
    eff_skip = max(0.0, min(30.0, _safe_float(skip_trade_pct, 0.0)))
    eff_slip_bps = max(0.0, min(100.0, _safe_float(extra_slippage_bps, 0.0)))
    eff_seed = int(seed if seed is not None else 42)

    clean_trades = list(trades or [])[:2000]
    raw_pnls: List[float] = []
    stressed_pnls: List[float] = []
    for tr in clean_trades:
        if not isinstance(tr, dict):
            continue
        p_raw = tr.get("pnl")
        if p_raw is None:
            p_raw = tr.get("net_pnl")
        pnl = _safe_float(p_raw, 0.0)
        ep = max(0.0, _safe_float(tr.get("entry_price"), 0.0))
        xp = max(0.0, _safe_float(tr.get("exit_price"), ep))
        qty = abs(_safe_float(tr.get("qty"), 0.0))
        avg_px = (ep + xp) * 0.5 if (ep > 0 and xp > 0) else max(ep, xp)
        if eff_slip_bps > 0.0:
            if qty > 0.0 and avg_px > 0.0:
                extra_cost = 2.0 * qty * avg_px * (eff_slip_bps / 10000.0)
            else:
                # Fallback if compact trade has only PnL
                extra_cost = max(0.0, abs(pnl) * (eff_slip_bps / 100.0) * 0.08)
        else:
            extra_cost = 0.0
        raw_pnls.append(pnl)
        stressed_pnls.append(pnl - extra_cost)

    n_trades = len(raw_pnls)

    # Compute actual sequence baseline
    base_eq = init_cap
    base_peak = init_cap
    base_max_dd = 0.0
    actual_path: List[float] = [init_cap]
    for p in raw_pnls:
        base_eq += p
        if base_eq > base_peak:
            base_peak = base_eq
        dd = ((base_peak - base_eq) / base_peak) * 100.0 if base_peak > 0 else 0.0
        if dd > base_max_dd:
            base_max_dd = dd
        actual_path.append(base_eq)
    base_net_pnl = base_eq - init_cap
    base_ret_pct = (base_net_pnl / init_cap) * 100.0

    baseline_summary = {
        "final_equity": round(base_eq, 2),
        "net_pnl": round(base_net_pnl, 2),
        "return_pct": round(base_ret_pct, 2),
        "max_drawdown_pct": round(base_max_dd, 2),
        "total_trades": n_trades,
    }

    if n_trades < 2:
        return {
            "ok": True,
            "insufficient_trades": True,
            "config": {
                "simulations": eff_sims,
                "mode": eff_mode,
                "skip_trade_pct": round(eff_skip, 2),
                "extra_slippage_bps": round(eff_slip_bps, 2),
                "seed": eff_seed,
                "trade_count": n_trades,
                "initial_capital": round(init_cap, 2),
            },
            "baseline": baseline_summary,
            "final_equity": {"p5": round(base_eq, 2), "p25": round(base_eq, 2), "p50": round(base_eq, 2), "p75": round(base_eq, 2), "p95": round(base_eq, 2), "mean": round(base_eq, 2)},
            "return_pct": {"p5": round(base_ret_pct, 2), "p25": round(base_ret_pct, 2), "p50": round(base_ret_pct, 2), "p75": round(base_ret_pct, 2), "p95": round(base_ret_pct, 2), "mean": round(base_ret_pct, 2)},
            "max_drawdown_pct": {"p5": round(base_max_dd, 2), "p25": round(base_max_dd, 2), "p50": round(base_max_dd, 2), "p75": round(base_max_dd, 2), "p95": round(base_max_dd, 2), "p99": round(base_max_dd, 2), "mean": round(base_max_dd, 2)},
            "probabilities": {
                "profit_pct": 100.0 if base_ret_pct > 0 else 0.0,
                "beat_baseline_pct": 0.0,
                "dd_over_10_pct": 100.0 if base_max_dd >= 10.0 else 0.0,
                "dd_over_20_pct": 100.0 if base_max_dd >= 20.0 else 0.0,
                "ruin_pct": 100.0 if base_max_dd >= 50.0 else 0.0,
            },
            "fan_curve": [],
            "dd_histogram": [],
            "verdict": "Insufficient Trades",
            "assumptions": _monte_carlo_assumptions(eff_mode, eff_skip, eff_slip_bps),
        }

    # Checkpoints for percentile fan chart (up to 36 evenly spaced points from 0..100% progress)
    n_steps = min(36, max(10, n_trades))
    step_columns: List[List[float]] = [[] for _ in range(n_steps + 1)]

    rng = random.Random(eff_seed)
    keep_prob = 1.0 - (eff_skip / 100.0)
    ruin_floor = init_cap * 0.50

    final_equities: List[float] = []
    final_returns: List[float] = []
    max_dds: List[float] = []
    avg_retained_sum = 0
    profit_count = 0
    beat_base_count = 0
    dd10_count = 0
    dd20_count = 0
    ruin_count = 0

    for _ in range(eff_sims):
        if eff_mode == "resample":
            seq = rng.choices(stressed_pnls, k=n_trades)
        else:
            seq = list(stressed_pnls)
            rng.shuffle(seq)

        if eff_skip > 0.0:
            filtered = [p for p in seq if rng.random() < keep_prob]
            if not filtered:
                filtered = [seq[0]]
            seq = filtered

        m = len(seq)
        avg_retained_sum += m

        eq = init_cap
        peak = init_cap
        sim_max_dd = 0.0
        sim_ruined = False
        path = [init_cap]
        for p in seq:
            eq += p
            if eq <= ruin_floor:
                sim_ruined = True
            if eq > peak:
                peak = eq
            dd = ((peak - eq) / peak) * 100.0 if peak > 0 else 0.0
            if dd > sim_max_dd:
                sim_max_dd = dd
            path.append(eq)

        ret_pct = ((eq - init_cap) / init_cap) * 100.0
        final_equities.append(eq)
        final_returns.append(ret_pct)
        max_dds.append(sim_max_dd)

        if eq > init_cap:
            profit_count += 1
        if eq >= base_eq:
            beat_base_count += 1
        if sim_max_dd >= 10.0:
            dd10_count += 1
        if sim_max_dd >= 20.0:
            dd20_count += 1
        if sim_ruined or sim_max_dd >= 50.0:
            ruin_count += 1

        # Sample normalized checkpoints along this path for fan chart
        for s_i in range(n_steps + 1):
            frac = s_i / float(n_steps)
            p_idx = min(m, int(round(frac * m)))
            step_columns[s_i].append(path[p_idx])

    final_equities.sort()
    final_returns.sort()
    max_dds.sort()

    fan_curve: List[Dict[str, Any]] = []
    for s_i in range(n_steps + 1):
        col = sorted(step_columns[s_i])
        frac = s_i / float(n_steps)
        act_idx = min(n_trades, int(round(frac * n_trades)))
        fan_curve.append(
            {
                "step": s_i,
                "trade_idx": act_idx,
                "actual": round(actual_path[act_idx], 2),
                "p5": round(_percentile(col, 5), 2),
                "p25": round(_percentile(col, 25), 2),
                "p50": round(_percentile(col, 50), 2),
                "p75": round(_percentile(col, 75), 2),
                "p95": round(_percentile(col, 95), 2),
            }
        )

    # Max Drawdown Distribution Histogram (10 bins)
    dd_min = max_dds[0]
    dd_max = max_dds[-1]
    n_bins = 10
    dd_histogram: List[Dict[str, Any]] = []
    if dd_max - dd_min < 1e-6:
        dd_histogram.append(
            {
                "bin_from": round(dd_min, 2),
                "bin_to": round(dd_max + 0.1, 2),
                "label": f"{dd_min:.1f}%",
                "count": eff_sims,
                "pct": 100.0,
            }
        )
    else:
        width = (dd_max - dd_min) / float(n_bins)
        counts = [0] * n_bins
        for d_val in max_dds:
            b = int((d_val - dd_min) / width)
            if b >= n_bins:
                b = n_bins - 1
            counts[b] += 1
        for b_i, cnt in enumerate(counts):
            b_lo = dd_min + b_i * width
            b_hi = dd_min + (b_i + 1) * width
            dd_histogram.append(
                {
                    "bin_from": round(b_lo, 2),
                    "bin_to": round(b_hi, 2),
                    "label": f"{b_lo:.1f}-{b_hi:.1f}%",
                    "count": cnt,
                    "pct": round((cnt / float(eff_sims)) * 100.0, 1),
                }
            )

    p5_ret = round(_percentile(final_returns, 5), 2)
    p50_ret = round(_percentile(final_returns, 50), 2)
    p95_dd = round(_percentile(max_dds, 95), 2)
    prob_profit = round((profit_count / float(eff_sims)) * 100.0, 1)
    ruin_pct = round((ruin_count / float(eff_sims)) * 100.0, 1)

    if prob_profit >= 75.0 and p50_ret > 0.0 and p5_ret > -10.0 and p95_dd <= 25.0 and ruin_pct < 1.0:
        verdict = "Resilient Edge"
    elif prob_profit >= 55.0 and p50_ret > 0.0 and p95_dd <= 40.0 and ruin_pct < 5.0:
        verdict = "Moderate Tail Risk"
    else:
        verdict = "High Tail Risk / Fragile"

    return {
        "ok": True,
        "insufficient_trades": False,
        "config": {
            "simulations": eff_sims,
            "mode": eff_mode,
            "skip_trade_pct": round(eff_skip, 2),
            "extra_slippage_bps": round(eff_slip_bps, 2),
            "seed": eff_seed,
            "trade_count": n_trades,
            "avg_trades_per_sim": round(avg_retained_sum / float(eff_sims), 1),
            "initial_capital": round(init_cap, 2),
        },
        "baseline": baseline_summary,
        "final_equity": {
            "p5": round(_percentile(final_equities, 5), 2),
            "p25": round(_percentile(final_equities, 25), 2),
            "p50": round(_percentile(final_equities, 50), 2),
            "p75": round(_percentile(final_equities, 75), 2),
            "p95": round(_percentile(final_equities, 95), 2),
            "mean": round(sum(final_equities) / float(eff_sims), 2),
        },
        "return_pct": {
            "p5": p5_ret,
            "p25": round(_percentile(final_returns, 25), 2),
            "p50": p50_ret,
            "p75": round(_percentile(final_returns, 75), 2),
            "p95": round(_percentile(final_returns, 95), 2),
            "mean": round(sum(final_returns) / float(eff_sims), 2),
        },
        "max_drawdown_pct": {
            "p5": round(_percentile(max_dds, 5), 2),
            "p25": round(_percentile(max_dds, 25), 2),
            "p50": round(_percentile(max_dds, 50), 2),
            "p75": round(_percentile(max_dds, 75), 2),
            "p95": p95_dd,
            "p99": round(_percentile(max_dds, 99), 2),
            "mean": round(sum(max_dds) / float(eff_sims), 2),
        },
        "probabilities": {
            "profit_pct": prob_profit,
            "beat_baseline_pct": round((beat_base_count / float(eff_sims)) * 100.0, 1),
            "dd_over_10_pct": round((dd10_count / float(eff_sims)) * 100.0, 1),
            "dd_over_20_pct": round((dd20_count / float(eff_sims)) * 100.0, 1),
            "ruin_pct": ruin_pct,
        },
        "fan_curve": fan_curve,
        "dd_histogram": dd_histogram,
        "verdict": verdict,
        "assumptions": _monte_carlo_assumptions(eff_mode, eff_skip, eff_slip_bps),
    }


def apply_candidate_to_config(
    candidate: Dict[str, Any],
    *,
    base_params: Optional[Dict[str, Any]],
    base_rule_def: Optional[Dict[str, Any]],
    base_risk: Dict[str, Any],
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], Dict[str, Any]]:
    """
    Safely apply a candidate dict (`param:*`, `rule:*`, `risk:*`) onto deep copies
    of strategy params, visual rule_def, and risk overrides.
    """
    params_out = copy.deepcopy(base_params or {})
    rule_out = copy.deepcopy(base_rule_def) if isinstance(base_rule_def, dict) else None
    risk_out = dict(base_risk)

    for key, val in candidate.items():
        if key.startswith("param:"):
            pname = key[6:]
            params_out[pname] = val
        elif key.startswith("risk:"):
            rname = key[5:]
            if rname in ALLOWED_RISK_KEYS:
                rtype = ALLOWED_RISK_KEYS[rname][1]
                rmin = ALLOWED_RISK_KEYS[rname][2]
                rmax = ALLOWED_RISK_KEYS[rname][3]
                coerced = _format_num(val, rtype)
                coerced = max(rmin, min(rmax, coerced))
                risk_out[rname] = int(coerced) if rtype == "int" else float(coerced)
        elif key.startswith("rule:") and isinstance(rule_out, dict):
            path = key[5:].split(".")
            if not path or path[0] not in {"entry", "exit"}:
                continue
            section = path[0]
            group_obj = rule_out.get(section)
            if not isinstance(group_obj, dict):
                continue
            cur: Any = group_obj.get("conditions")
            ok = True
            for seg in path[1:-1]:
                if isinstance(cur, list) and seg.isdigit():
                    idx = int(seg)
                    if 0 <= idx < len(cur):
                        cur = cur[idx]
                    else:
                        ok = False
                        break
                elif isinstance(cur, dict) and seg in {"conditions", "left", "right"}:
                    cur = cur.get(seg)
                else:
                    ok = False
                    break
            leaf = path[-1]
            allowed_leaves = {f[0] for f in VISUAL_TUNABLE_OPERAND_FIELDS} | {"pct"}
            if ok and isinstance(cur, dict) and leaf in allowed_leaves:
                cur[leaf] = val

    # Keep visual rule_def's embedded SL/TP/TSL synced with risk overrides
    if isinstance(rule_out, dict):
        if "stop_loss_pct" in risk_out:
            rule_out["stop_loss_pct"] = risk_out["stop_loss_pct"]
        if "take_profit_pct" in risk_out:
            rule_out["take_profit_pct"] = risk_out["take_profit_pct"]
        if "trailing_sl_pct" in risk_out:
            rule_out["trailing_sl_pct"] = risk_out["trailing_sl_pct"]
        if "trail_trigger_pct" in risk_out:
            rule_out["trail_trigger_pct"] = risk_out["trail_trigger_pct"]
        if "trail_step_pct" in risk_out:
            rule_out["trail_step_pct"] = risk_out["trail_step_pct"]

    return params_out, rule_out, risk_out


def score_backtest_result(
    res: Dict[str, Any],
    *,
    objective: str = "calmar",
    min_trades: int = 5,
    max_drawdown_cap: Optional[float] = None,
) -> Dict[str, Any]:
    """Extract normalized metrics, check guardrails, and compute objective score."""
    net_pnl = _safe_float(res.get("net_pnl"), 0.0)
    gross_pnl = _safe_float(res.get("gross_pnl"), 0.0)
    total_charges = _safe_float(res.get("total_charges"), 0.0)
    ret_pct = _safe_float(res.get("total_return_pct"), 0.0)
    max_dd = abs(_safe_float(res.get("max_drawdown_pct"), 0.0))
    sharpe = _safe_float(res.get("sharpe_ratio"), 0.0)
    pf_infinite = bool(res.get("profit_factor_infinite", False))
    raw_pf_val = res.get("profit_factor")
    if pf_infinite:
        pf_capped = 10.0
        pf_out: Optional[float] = None
        pf_display = "∞"
    elif raw_pf_val is None:
        pf_capped = 0.0
        pf_out = None
        pf_display = "0.00"
    else:
        raw_pf = _safe_float(raw_pf_val, 0.0)
        pf_capped = min(10.0, max(0.0, raw_pf))
        pf_out = round(raw_pf, 2)
        pf_display = f"{pf_out:.2f}"
    win_rate = _safe_float(res.get("win_rate_pct"), 0.0)
    trades = int(res.get("total_trades") or 0)
    initial_cap = _safe_float(res.get("initial_capital"), 100000.0)
    final_eq = _safe_float(res.get("final_equity"), initial_cap + net_pnl)

    calmar = ret_pct / max(max_dd, 0.5)
    sample_factor = min(1.0, trades / float(max(min_trades, 10))) if trades > 0 else 0.0

    obj = (objective or "calmar").strip().lower()
    if obj == "profit_factor":
        score = pf_capped if trades > 0 else -10.0
    elif obj == "sharpe":
        score = sharpe if trades > 0 else -10.0
    elif obj == "net_return":
        score = ret_pct
    elif obj == "composite":
        # Risk-adjusted composite: Return/DD + (PF - 1)*2 + Sharpe*0.5, scaled by trade confidence
        score = (calmar * 0.5 + (pf_capped - 1.0) * 2.0 + sharpe * 0.5) * sample_factor
        if trades == 0:
            score = -10.0
    else:
        # Default: calmar (Return / MaxDD)
        score = calmar if trades > 0 else -10.0

    reasons: List[str] = []
    if trades < max(0, int(min_trades)):
        reasons.append(f"Trades {trades} < min {int(min_trades)}")
    if max_drawdown_cap is not None and max_drawdown_cap > 0 and max_dd > max_drawdown_cap:
        reasons.append(f"Max DD {max_dd:.2f}% > cap {max_drawdown_cap:.1f}%")

    return {
        "score": round(score, 4),
        "net_pnl": round(net_pnl, 2),
        "gross_pnl": round(gross_pnl, 2),
        "total_charges": round(total_charges, 2),
        "total_return_pct": round(ret_pct, 2),
        "max_drawdown_pct": round(max_dd, 2),
        "sharpe_ratio": round(sharpe, 2),
        "profit_factor": pf_out,
        "profit_factor_infinite": pf_infinite,
        "profit_factor_display": pf_display,
        "calmar": round(calmar, 2),
        "win_rate_pct": round(win_rate, 2),
        "total_trades": trades,
        "initial_capital": round(initial_cap, 2),
        "final_equity": round(final_eq, 2),
        "feasible": len(reasons) == 0,
        "constraint_reason": "; ".join(reasons),
    }


def _compute_plateau_stability(
    trials: List[Dict[str, Any]],
    axes: List[Dict[str, Any]],
) -> None:
    """
    Annotate each trial in-place with `stability_score` (0..100) and `stability_label`
    based on immediate neighbor performance (Manhattan distance 1 along grid axes).
    """
    if not trials:
        return
    axis_val_to_idx = {
        ax["key"]: {v: i for i, v in enumerate(ax["values"])}
        for ax in axes
    }
    keys = [ax["key"] for ax in axes]
    coord_map: Dict[Tuple[int, ...], Dict[str, Any]] = {}
    for tr in trials:
        c = tr["params"]
        coords: List[int] = []
        valid = True
        for k in keys:
            idx = axis_val_to_idx.get(k, {}).get(c.get(k))
            if idx is None:
                valid = False
                break
            coords.append(idx)
        if valid:
            coord_map[tuple(coords)] = tr

    scores = [tr["is_metrics"]["score"] for tr in trials if tr.get("is_metrics")]
    s_min = min(scores) if scores else 0.0
    s_max = max(scores) if scores else 1.0
    s_span = max(1e-6, s_max - s_min)

    for tr in trials:
        c = tr["params"]
        coords_list = [axis_val_to_idx.get(k, {}).get(c.get(k)) for k in keys]
        if any(x is None for x in coords_list):
            tr["stability_score"] = None
            tr["stability_label"] = "Sampled"
            continue
        coords = tuple(int(x) for x in coords_list)  # type: ignore[arg-type]
        own_score = tr["is_metrics"]["score"]
        own_ret = tr["is_metrics"]["total_return_pct"]
        neighbors: List[Dict[str, Any]] = []
        for dim in range(len(coords)):
            for delta in (-1, 1):
                nc = list(coords)
                nc[dim] += delta
                nb = coord_map.get(tuple(nc))
                if nb is not None:
                    neighbors.append(nb)

        if not neighbors:
            tr["stability_score"] = 50.0
            tr["stability_label"] = "Single Point"
            continue

        nb_scores = [n["is_metrics"]["score"] for n in neighbors]
        avg_nb = sum(nb_scores) / float(len(nb_scores))
        # Retention: how close neighbors are to this point + % of profitable neighbors
        drop_ratio = max(0.0, (own_score - avg_nb) / s_span)
        prof_nb_ratio = sum(1 for n in neighbors if n["is_metrics"]["total_return_pct"] > 0) / float(len(neighbors))
        raw_stab = max(0.0, min(100.0, (1.0 - drop_ratio) * 65.0 + prof_nb_ratio * 35.0))
        if own_ret <= 0:
            raw_stab = min(raw_stab, 45.0)
        stab = round(raw_stab, 1)
        tr["stability_score"] = stab
        if stab >= 70.0:
            tr["stability_label"] = "Robust Plateau"
        elif stab >= 45.0:
            tr["stability_label"] = "Moderate"
        else:
            tr["stability_label"] = "Fragile Peak"


def _build_heatmap(
    trials: List[Dict[str, Any]],
    axes: List[Dict[str, Any]],
    best_params: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Build a 2D heatmap grid for the first two multi-value axes (fixing 3rd+ axes at best_params)."""
    multi_axes = [ax for ax in axes if len(ax["values"]) >= 2]
    if len(multi_axes) < 2:
        return None
    x_ax, y_ax = multi_axes[0], multi_axes[1]
    other_keys = [ax["key"] for ax in axes if ax["key"] not in {x_ax["key"], y_ax["key"]}]

    cells: List[Dict[str, Any]] = []
    for tr in trials:
        p = tr["params"]
        if any(p.get(ok) != best_params.get(ok) for ok in other_keys):
            continue
        m = tr["is_metrics"]
        cells.append(
            {
                "trial_id": tr["trial_id"],
                "x": p.get(x_ax["key"]),
                "y": p.get(y_ax["key"]),
                "score": m["score"],
                "total_return_pct": m["total_return_pct"],
                "profit_factor": m["profit_factor"],
                "max_drawdown_pct": m["max_drawdown_pct"],
                "total_trades": m["total_trades"],
                "feasible": m["feasible"],
            }
        )
    return {
        "x_key": x_ax["key"],
        "x_label": x_ax["label"],
        "x_values": x_ax["values"],
        "y_key": y_ax["key"],
        "y_label": y_ax["label"],
        "y_values": y_ax["values"],
        "fixed_params": {ok: best_params.get(ok) for ok in other_keys},
        "cells": cells,
    }


def _split_dates_chronological(sorted_dates: List[str], train_ratio: float) -> Tuple[str, str, str, str]:
    """Split a sorted list of unique YYYY-MM-DD trading dates into (is_from, is_to, oos_from, oos_to)."""
    n = len(sorted_dates)
    if n < 6:
        raise ValueError(f"Need at least 6 distinct trading dates for chronological IS/OOS split (found {n}).")
    ratio = max(0.35, min(0.88, float(train_ratio or 0.70)))
    split_idx = max(3, min(n - 3, int(round(n * ratio))))
    return sorted_dates[0], sorted_dates[split_idx - 1], sorted_dates[split_idx], sorted_dates[-1]


def _build_walk_forward_windows(
    sorted_dates: List[str],
    *,
    folds: int = 4,
    train_ratio: float = 0.70,
    wf_mode: str = "rolling",
) -> List[Dict[str, Any]]:
    """
    Partition `sorted_dates` into `folds` chronological (IS, OOS) windows.
    - Rolling: fixed-width IS window slides forward by OOS step each fold.
    - Anchored: IS always starts at sorted_dates[0] and expands into each fold.
    """
    n = len(sorted_dates)
    k = max(2, min(8, int(folds or 4)))
    if n < k * 4:
        raise ValueError(
            f"Need at least {k * 4} distinct trading dates for {k}-fold Walk-Forward optimization (found {n}). "
            "Expand the date range or reduce Walk-Forward folds."
        )

    eff_ratio = max(0.45, min(0.85, float(train_ratio or 0.70)))
    # Total timeline = initial_is_len + k * oos_len, where initial_is_len / (initial_is_len + oos_len) ~= eff_ratio
    oos_len = max(2, int(round(n * (1.0 - eff_ratio) / max(1.0, (1.0 - eff_ratio) * k + eff_ratio))))
    # Make sure initial IS gets enough bars
    init_is_len = n - k * oos_len
    if init_is_len < max(4, oos_len):
        oos_len = max(2, n // (k + 2))
        init_is_len = n - k * oos_len

    windows: List[Dict[str, Any]] = []
    mode = (wf_mode or "rolling").strip().lower()
    for fold_idx in range(k):
        oos_start_i = init_is_len + fold_idx * oos_len
        oos_end_i = n - 1 if fold_idx == k - 1 else min(n - 1, oos_start_i + oos_len - 1)
        is_end_i = oos_start_i - 1
        is_start_i = 0 if mode == "anchored" else max(0, is_end_i - init_is_len + 1)
        if is_end_i <= is_start_i or oos_end_i < oos_start_i:
            continue
        windows.append(
            {
                "fold": fold_idx + 1,
                "is_from": sorted_dates[is_start_i],
                "is_to": sorted_dates[is_end_i],
                "is_days": is_end_i - is_start_i + 1,
                "oos_from": sorted_dates[oos_start_i],
                "oos_to": sorted_dates[oos_end_i],
                "oos_days": oos_end_i - oos_start_i + 1,
            }
        )
    if len(windows) < 2:
        raise ValueError("Date span is too short to form at least 2 Walk-Forward windows.")
    return windows


class BacktestOptimizer:
    """Orchestrates fast in-memory parameter optimization with IS/OOS & Walk-Forward validation."""

    def __init__(
        self,
        engine: Optional[PortfolioBacktestEngine] = None,
        holdout_registry_file: Optional[Path] = None,
    ) -> None:
        self._engine = engine or portfolio_backtest_engine
        if holdout_registry_file is not None:
            self._holdout_registry_file = Path(holdout_registry_file)
        elif engine is not None and getattr(engine, "_runs_file", None) is not None:
            self._holdout_registry_file = Path(engine._runs_file).parent / "optimizer_holdout_registry.json"
        else:
            self._holdout_registry_file = config.DATA_DIR / "optimizer_holdout_registry.json"

    def _preload_bars(
        self,
        *,
        symbols: List[str],
        exchange: str,
        timeframe: str,
        from_date: str,
        to_date: str,
        provider: str,
        adjustment_mode: Optional[str] = None,
        fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        progress_cb: Optional[Callable[[int, int, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[Dict[str, List[Dict[str, Any]]], List[str], List[Dict[str, str]]]:
        """Load OHLCV bars ONCE per unique symbol across [from_date, to_date]."""
        cache: Dict[str, List[Dict[str, Any]]] = {}
        all_dates: set[str] = set()
        load_errors: List[Dict[str, str]] = []
        unique_syms = list(dict.fromkeys([s.strip().upper() for s in symbols if s and s.strip()]))

        for idx, sym in enumerate(unique_syms):
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError("Optimization cancelled while loading historical bars.")
            if progress_cb:
                progress_cb(idx, max(1, len(unique_syms) * 5), f"Preloading bars for {sym} ({idx + 1}/{len(unique_syms)})...")
            try:
                eff_adj = adjustment_mode or default_adjustment_mode(sym, exchange, timeframe=timeframe)
                rows, _ = self._engine._single._load_candles(
                    symbol=sym,
                    exchange=exchange,
                    timeframe=timeframe,
                    from_date=from_date,
                    to_date=to_date,
                    provider=provider,
                    adjustment_mode=eff_adj,
                    fetcher=fetcher,
                )
                if rows:
                    cache[sym] = rows
                    for r in rows:
                        d_str = str(r.get("trade_date") or r.get("ts_ist") or "")[:10]
                        if len(d_str) == 10:
                            all_dates.add(d_str)
                else:
                    load_errors.append({"symbol": sym, "error": "No bars returned."})
            except (JobCancelledError, UnadjustedCorporateActionError):
                raise
            except Exception as exc:
                load_errors.append({"symbol": sym, "error": str(exc)})

        return cache, sorted(all_dates), load_errors

    @staticmethod
    def _make_memory_fetcher(bar_cache: Dict[str, List[Dict[str, Any]]]) -> Callable[..., List[Dict[str, Any]]]:
        """Fast in-memory slice fetcher passed to PortfolioBacktestEngine.run()."""
        def _fetch(symbol: str, exchange: str, timeframe: str, from_date: str, to_date: str) -> List[Dict[str, Any]]:
            rows = bar_cache.get(symbol.strip().upper()) or []
            if not rows:
                return []
            lo = (from_date or "")[:10]
            hi = (to_date or "9999-12-31")[:10]
            return [
                r for r in rows
                if lo <= str(r.get("trade_date") or r.get("ts_ist") or "")[:10] <= hi
            ]
        return _fetch

    def _eval_once(
        self,
        *,
        candidate: Dict[str, Any],
        symbols: List[str],
        from_date: str,
        to_date: str,
        base_cfg: Dict[str, Any],
        mem_fetcher: Callable[..., List[Dict[str, Any]]],
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        params_eff, rule_eff, risk_eff = apply_candidate_to_config(
            candidate,
            base_params=base_cfg.get("params"),
            base_rule_def=base_cfg.get("rule_def"),
            base_risk=base_cfg["risk"],
        )
        return self._engine.run(
            mode=base_cfg["mode"],
            symbols=symbols,
            exchange=base_cfg["exchange"],
            strategy=base_cfg["strategy"],
            rule_def=rule_eff,
            params=params_eff,
            timeframe=base_cfg["timeframe"],
            from_date=from_date,
            to_date=to_date,
            start_time=base_cfg.get("start_time"),
            end_time=base_cfg.get("end_time"),
            holding_type=base_cfg.get("holding_type"),
            strategy_cycle=base_cfg.get("strategy_cycle"),
            side=base_cfg.get("side"),
            short_intraday_only=bool(base_cfg.get("short_intraday_only", True)),
            initial_capital=float(base_cfg["initial_capital"]),
            allocation_mode=str(base_cfg["allocation_mode"]),
            capital_per_trade=base_cfg.get("capital_per_trade"),
            max_open_positions=int(risk_eff.get("max_open_positions", base_cfg["risk"]["max_open_positions"])),
            risk_per_trade_pct=float(base_cfg.get("risk_per_trade_pct", 1.5)),
            signal_ranking=str(base_cfg.get("signal_ranking", "momentum")),
            stop_loss_pct=float(risk_eff.get("stop_loss_pct", 0.0)),
            take_profit_pct=float(risk_eff.get("take_profit_pct", 0.0)),
            trailing_sl_pct=float(risk_eff.get("trailing_sl_pct", 0.0)),
            trail_trigger_pct=float(risk_eff.get("trail_trigger_pct", 0.0)),
            trail_step_pct=float(risk_eff.get("trail_step_pct", 0.0)),
            intraday_square_off_time=base_cfg.get("intraday_square_off_time"),
            charges_profile=str(base_cfg.get("charges_profile", "zerodha")),
            segment=base_cfg.get("segment"),
            charges_overrides=base_cfg.get("charges_overrides"),
            slippage_bps=base_cfg.get("slippage_bps"),
            spread_bps=base_cfg.get("spread_bps"),
            max_volume_participation_pct=base_cfg.get("max_volume_participation_pct"),
            execution_profile=str(base_cfg.get("execution_profile", "realistic_nse")),
            provider=base_cfg.get("provider"),
            backend=str(base_cfg.get("backend", "builtin")),
            adjustment_mode=base_cfg.get("adjustment_mode"),
            fetcher=mem_fetcher,
            cancel_event=cancel_event,
            persist_run=False,
        )

    def run(
        self,
        *,
        # Core backtest parameters
        mode: str = "portfolio",
        symbols: Optional[List[str]] = None,
        basket_id: Optional[str] = None,
        universe: Optional[str] = None,
        oos_symbols: Optional[List[str]] = None,
        oos_basket_id: Optional[str] = None,
        oos_universe: Optional[str] = None,
        exchange: str = "NSE",
        strategy: str = "ema_crossover",
        rule_def: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        holding_type: Optional[str] = None,
        strategy_cycle: Optional[int] = None,
        side: Optional[str] = None,
        short_intraday_only: bool = True,
        initial_capital: float = 500000.0,
        allocation_mode: str = "shared_pool",
        capital_per_trade: Optional[float] = None,
        max_open_positions: int = 5,
        risk_per_trade_pct: float = 1.5,
        signal_ranking: str = "momentum",
        stop_loss_pct: float = 3.0,
        take_profit_pct: float = 7.0,
        trailing_sl_pct: float = 0.0,
        trail_trigger_pct: float = 0.0,
        trail_step_pct: float = 0.0,
        intraday_square_off_time: Optional[str] = None,
        charges_profile: str = "zerodha",
        segment: Optional[str] = None,
        charges_overrides: Optional[Dict[str, Any]] = None,
        slippage_bps: Optional[float] = None,
        spread_bps: Optional[float] = None,
        max_volume_participation_pct: Optional[float] = None,
        execution_profile: str = "realistic_nse",
        provider: Optional[str] = None,
        backend: str = "builtin",
        adjustment_mode: Optional[str] = None,
        # Optimizer controls
        param_space: List[Dict[str, Any]] = None,  # type: ignore[assignment]
        search_method: str = "grid",
        max_trials: int = 120,
        seed: int = 42,
        validation_mode: str = "date_split",
        train_ratio: float = 0.70,
        final_test_pct: float = 0.0,
        allow_holdout_reuse: bool = False,
        holdout_registry_file: Optional[Path] = None,
        wf_folds: int = 4,
        wf_mode: str = "rolling",
        objective: str = "calmar",
        min_trades: int = 5,
        max_drawdown_cap: Optional[float] = None,
        top_k_oos: int = 8,
        fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        progress_cb: Optional[Callable[[int, int, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        t_start = time.monotonic()
        opt_id = f"opt-{uuid.uuid4().hex[:10]}"

        eff_mode = (mode or "portfolio").strip().lower()
        if eff_mode not in {"individual", "portfolio"}:
            eff_mode = "portfolio"
        eff_val_mode = (validation_mode or "date_split").strip().lower()
        if eff_val_mode not in VALID_VALIDATION_MODES:
            eff_val_mode = "date_split"
        eff_obj = (objective or "calmar").strip().lower()
        if eff_obj not in VALID_OBJECTIVES:
            eff_obj = "calmar"
        eff_wf_mode = (wf_mode or "rolling").strip().lower()
        if eff_wf_mode not in VALID_WF_MODES:
            eff_wf_mode = "rolling"

        from broker.registry import resolve_default_data_provider

        clean_exch = (exchange or "NSE").strip().upper()
        tf = normalize_timeframe(timeframe)
        today_ist = datetime.now(tz=IST_TZ).date()
        end_str = (to_date or "").strip() or today_ist.isoformat()
        start_str = (from_date or "").strip() or (today_ist - timedelta(days=365)).isoformat()
        eff_provider = resolve_default_data_provider(provider)

        probe_strat, strat_mode = self._engine._resolve_strategy(strategy, rule_def=rule_def)

        # Resolve In-Sample symbols
        is_syms, is_sym_source, _ = self._engine._resolve_symbols(
            symbols=symbols,
            basket_id=basket_id,
            universe=universe,
            exchange=clean_exch,
            timeframe=tf,
        )
        if not is_syms:
            raise ValueError("At least one In-Sample symbol is required to optimize.")

        # Resolve Out-of-Sample symbols when symbol_split or combined_split is chosen
        oos_syms: List[str] = []
        oos_sym_source = ""
        if eff_val_mode in {"symbol_split", "combined_split"}:
            oos_syms, oos_sym_source, _ = self._engine._resolve_symbols(
                symbols=oos_symbols,
                basket_id=oos_basket_id,
                universe=oos_universe,
                exchange=clean_exch,
                timeframe=tf,
            )
            # Exclude exact duplicates from IS if user picked a broad OOS universe like NIFTY50
            is_set = set(is_syms)
            dedup_oos = [s for s in oos_syms if s not in is_set]
            if dedup_oos:
                oos_syms = dedup_oos
            if not oos_syms:
                raise ValueError(
                    "Out-of-Sample validation symbols are required for Symbol Split / Combined Split mode. "
                    "Add separate OOS symbols, a basket, or a universe."
                )
        else:
            oos_syms = list(is_syms)
            oos_sym_source = is_sym_source

        # Validate & expand parameter grid
        axes, _ = expand_param_space(param_space or [])
        req_search_method = (search_method or "grid").strip().lower()
        if req_search_method not in VALID_SEARCH_METHODS:
            req_search_method = "grid"
        eff_max_trials = max(2, min(_MAX_HARD_TRIALS, int(max_trials or 120)))

        if req_search_method == "bayesian":
            total_grid_size = 1
            for ax in axes:
                total_grid_size *= len(ax["values"])
            eff_trial_budget = min(total_grid_size, eff_max_trials)
            candidates = []
            effective_method = "bayesian"
        else:
            candidates, total_grid_size, effective_method = generate_candidates(
                axes,
                search_method=req_search_method,
                max_trials=eff_max_trials,
                seed=seed,
            )
            eff_trial_budget = len(candidates)

        eff_top_k = max(1, min(15, int(top_k_oos or 8), eff_trial_budget))
        eff_min_trades = max(0, int(min_trades or 0))
        eff_max_dd_cap = float(max_drawdown_cap) if (max_drawdown_cap not in (None, "", 0, 0.0)) else None

        # Preload ALL unique symbols (IS + OOS) ONCE into memory
        all_unique_syms = list(dict.fromkeys(is_syms + oos_syms))
        bar_cache, sorted_dates, load_errors = self._preload_bars(
            symbols=all_unique_syms,
            exchange=clean_exch,
            timeframe=tf,
            from_date=start_str,
            to_date=end_str,
            provider=eff_provider,
            adjustment_mode=adjustment_mode,
            fetcher=fetcher,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )

        active_is_syms = [s for s in is_syms if s in bar_cache]
        active_oos_syms = [s for s in oos_syms if s in bar_cache]
        if not active_is_syms:
            err_hint = load_errors[0]["error"] if load_errors else "No historical data available."
            raise ValueError(f"Could not load bars for any In-Sample symbol: {err_hint}")
        if eff_val_mode in {"symbol_split", "combined_split"} and not active_oos_syms:
            raise ValueError("Could not load bars for any Out-of-Sample symbol.")
        if not sorted_dates:
            raise ValueError("Loaded bars contained no valid trading dates.")

        mem_fetcher = self._make_memory_fetcher(bar_cache)
        base_cfg: Dict[str, Any] = {
            "mode": eff_mode,
            "exchange": clean_exch,
            "strategy": strategy,
            "rule_def": rule_def,
            "params": params or {},
            "timeframe": tf,
            "start_time": start_time,
            "end_time": end_time,
            "holding_type": holding_type,
            "strategy_cycle": strategy_cycle,
            "side": side,
            "short_intraday_only": bool(short_intraday_only),
            "initial_capital": float(initial_capital or 500000.0),
            "allocation_mode": allocation_mode,
            "capital_per_trade": capital_per_trade,
            "risk_per_trade_pct": float(risk_per_trade_pct or 1.5),
            "signal_ranking": signal_ranking,
            "intraday_square_off_time": intraday_square_off_time,
            "charges_profile": charges_profile,
            "segment": segment,
            "charges_overrides": charges_overrides,
            "slippage_bps": None if slippage_bps is None else float(slippage_bps),
            "spread_bps": None if spread_bps is None else float(spread_bps),
            "max_volume_participation_pct": None if max_volume_participation_pct is None else float(max_volume_participation_pct),
            "execution_profile": str(execution_profile or "realistic_nse"),
            "provider": eff_provider,
            "backend": backend,
            "adjustment_mode": adjustment_mode,
            "risk": {
                "stop_loss_pct": float(stop_loss_pct or 0.0),
                "take_profit_pct": float(take_profit_pct or 0.0),
                "trailing_sl_pct": float(trailing_sl_pct or 0.0),
                "trail_trigger_pct": float(trail_trigger_pct or 0.0),
                "trail_step_pct": float(trail_step_pct or 0.0),
                "max_open_positions": int(max_open_positions or 5),
            },
        }

        def _rank_key(tr: Dict[str, Any]) -> Tuple[int, float, float]:
            m = tr["is_metrics"]
            return (1 if m["feasible"] else 0, m["score"], m["total_return_pct"])

        # ── BRANCH A: Walk-Forward Rolling / Anchored Optimization ───────────
        if eff_val_mode == "walk_forward":
            windows = _build_walk_forward_windows(
                sorted_dates,
                folds=wf_folds,
                train_ratio=train_ratio,
                wf_mode=eff_wf_mode,
            )
            is_bayes = effective_method == "bayesian"
            wf_trial_count = eff_trial_budget if is_bayes else len(candidates)
            total_steps = len(windows) * (wf_trial_count + 1)
            done_steps = 0

            wf_fold_results: List[Dict[str, Any]] = []
            stitched_curve: List[Dict[str, Any]] = []
            stitched_oos_trades: List[Dict[str, Any]] = []
            stitched_cap = float(base_cfg["initial_capital"])
            if eff_mode == "individual":
                stitched_cap = float(base_cfg["initial_capital"]) * len(active_is_syms)
            running_equity = stitched_cap
            running_peak = stitched_cap
            stitched_max_dd = 0.0
            total_oos_trades = 0
            total_oos_wins = 0
            total_oos_gross_win = 0.0
            total_oos_gross_loss = 0.0
            total_oos_charges = 0.0
            ann_is_rates: List[float] = []
            ann_oos_rates: List[float] = []

            # Track aggregate candidate stability across all folds keyed by canonical param signature
            cand_map: Dict[Tuple[Tuple[str, Any], ...], Dict[str, Any]] = {}
            cand_fold_scores: Dict[Tuple[Tuple[str, Any], ...], List[float]] = {}
            cand_last_metrics: Dict[Tuple[Tuple[str, Any], ...], Dict[str, Any]] = {}
            cand_win_counts: Dict[Tuple[Tuple[str, Any], ...], int] = {}
            last_fold_bayes_history: List[Dict[str, Any]] = []

            def _cand_sig(c: Dict[str, Any]) -> Tuple[Tuple[str, Any], ...]:
                return tuple((ax["key"], c.get(ax["key"])) for ax in axes)

            for w in windows:
                fold_num = w["fold"]
                fold_trials: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
                fold_bayes_hist: List[Dict[str, Any]] = []

                if is_bayes:
                    sampler = _TPESampler(
                        axes,
                        budget=wf_trial_count,
                        seed=int(seed) + fold_num * 97,
                    )
                    best_fold_score = -1e18
                    for t_i in range(wf_trial_count):
                        if cancel_event is not None and cancel_event.is_set():
                            raise JobCancelledError("Walk-Forward optimization cancelled by operator.")
                        suggestion = sampler.suggest()
                        if suggestion is None:
                            break
                        cand, idx_t, phase = suggestion
                        done_steps += 1
                        if progress_cb and (done_steps == 1 or done_steps % 3 == 0 or done_steps == total_steps):
                            progress_cb(
                                done_steps,
                                total_steps,
                                f"Walk-Forward Fold {fold_num}/{len(windows)} · TPE Trial {t_i + 1}/{wf_trial_count} ({phase})...",
                            )
                        try:
                            res = self._eval_once(
                                candidate=cand,
                                symbols=active_is_syms,
                                from_date=w["is_from"],
                                to_date=w["is_to"],
                                base_cfg=base_cfg,
                                mem_fetcher=mem_fetcher,
                                cancel_event=cancel_event,
                            )
                            scored = score_backtest_result(
                                res,
                                objective=eff_obj,
                                min_trades=eff_min_trades,
                                max_drawdown_cap=eff_max_dd_cap,
                            )
                        except JobCancelledError:
                            raise
                        except Exception as exc:
                            scored = {
                                "score": -999.0,
                                "net_pnl": 0.0,
                                "gross_pnl": 0.0,
                                "total_charges": 0.0,
                                "total_return_pct": 0.0,
                                "max_drawdown_pct": 0.0,
                                "sharpe_ratio": 0.0,
                                "profit_factor": 0.0,
                                "calmar": 0.0,
                                "win_rate_pct": 0.0,
                                "total_trades": 0,
                                "initial_capital": stitched_cap,
                                "final_equity": stitched_cap,
                                "feasible": False,
                                "constraint_reason": str(exc)[:120],
                            }
                        sampler.observe(idx_t, scored["score"], scored["feasible"])
                        if scored["score"] > best_fold_score:
                            best_fold_score = scored["score"]
                        fold_bayes_hist.append(
                            {
                                "trial": t_i + 1,
                                "score": round(scored["score"], 4),
                                "best_score": round(best_fold_score, 4),
                                "phase": phase,
                                "feasible": bool(scored["feasible"]),
                            }
                        )
                        sig = _cand_sig(cand)
                        cand_map[sig] = cand
                        cand_fold_scores.setdefault(sig, []).append(scored["score"])
                        cand_last_metrics[sig] = scored
                        cand_win_counts.setdefault(sig, 0)
                        fold_trials.append((cand, scored))
                    last_fold_bayes_history = fold_bayes_hist
                else:
                    for c_idx, cand in enumerate(candidates):
                        if cancel_event is not None and cancel_event.is_set():
                            raise JobCancelledError("Walk-Forward optimization cancelled by operator.")
                        done_steps += 1
                        if progress_cb and (done_steps == 1 or done_steps % 3 == 0 or done_steps == total_steps):
                            progress_cb(
                                done_steps,
                                total_steps,
                                f"Walk-Forward Fold {fold_num}/{len(windows)} · IS Trial {c_idx + 1}/{len(candidates)}...",
                            )
                        try:
                            res = self._eval_once(
                                candidate=cand,
                                symbols=active_is_syms,
                                from_date=w["is_from"],
                                to_date=w["is_to"],
                                base_cfg=base_cfg,
                                mem_fetcher=mem_fetcher,
                                cancel_event=cancel_event,
                            )
                            scored = score_backtest_result(
                                res,
                                objective=eff_obj,
                                min_trades=eff_min_trades,
                                max_drawdown_cap=eff_max_dd_cap,
                            )
                        except JobCancelledError:
                            raise
                        except Exception as exc:
                            scored = {
                                "score": -999.0,
                                "net_pnl": 0.0,
                                "gross_pnl": 0.0,
                                "total_charges": 0.0,
                                "total_return_pct": 0.0,
                                "max_drawdown_pct": 0.0,
                                "sharpe_ratio": 0.0,
                                "profit_factor": 0.0,
                                "calmar": 0.0,
                                "win_rate_pct": 0.0,
                                "total_trades": 0,
                                "initial_capital": stitched_cap,
                                "final_equity": stitched_cap,
                                "feasible": False,
                                "constraint_reason": str(exc)[:120],
                            }
                        sig = _cand_sig(cand)
                        cand_map[sig] = cand
                        cand_fold_scores.setdefault(sig, []).append(scored["score"])
                        cand_last_metrics[sig] = scored
                        cand_win_counts.setdefault(sig, 0)
                        fold_trials.append((cand, scored))

                # Pick best feasible IS candidate for this fold
                fold_trials.sort(
                    key=lambda item: (1 if item[1]["feasible"] else 0, item[1]["score"], item[1]["total_return_pct"]),
                    reverse=True,
                )
                best_cand, best_is = fold_trials[0]
                cand_win_counts[_cand_sig(best_cand)] = cand_win_counts.get(_cand_sig(best_cand), 0) + 1

                # Evaluate locked winner untouched on this fold's OOS window
                done_steps += 1
                if progress_cb:
                    progress_cb(
                        done_steps,
                        total_steps,
                        f"Walk-Forward Fold {fold_num}/{len(windows)} · Validating OOS ({w['oos_from']} → {w['oos_to']})...",
                    )
                try:
                    oos_res = self._eval_once(
                        candidate=best_cand,
                        symbols=active_oos_syms,
                        from_date=w["oos_from"],
                        to_date=w["oos_to"],
                        base_cfg=base_cfg,
                        mem_fetcher=mem_fetcher,
                        cancel_event=cancel_event,
                    )
                    oos_scored = score_backtest_result(
                        oos_res,
                        objective=eff_obj,
                        min_trades=0,
                        max_drawdown_cap=None,
                    )
                    # Stitch OOS equity curve proportionally onto running_equity
                    oos_init = max(1.0, float(oos_res.get("initial_capital") or stitched_cap))
                    scale = running_equity / oos_init
                    fold_curve = oos_res.get("equity_curve") or []
                    if fold_curve:
                        for pt in fold_curve:
                            eq = float(pt["equity"]) * scale
                            if eq > running_peak:
                                running_peak = eq
                            dd = ((running_peak - eq) / running_peak) * 100.0 if running_peak > 0 else 0.0
                            if dd > stitched_max_dd:
                                stitched_max_dd = dd
                            stitched_curve.append(
                                {
                                    "date": str(pt["date"]),
                                    "equity": round(eq, 2),
                                    "drawdown_pct": round(dd, 2),
                                    "fold": fold_num,
                                }
                            )
                        running_equity = float(fold_curve[-1]["equity"]) * scale
                    else:
                        running_equity = running_equity * (1.0 + oos_scored["total_return_pct"] / 100.0)
                        if running_equity > running_peak:
                            running_peak = running_equity
                        dd = ((running_peak - running_equity) / running_peak) * 100.0 if running_peak > 0 else 0.0
                        stitched_max_dd = max(stitched_max_dd, dd)
                        stitched_curve.append(
                            {"date": w["oos_to"], "equity": round(running_equity, 2), "drawdown_pct": round(dd, 2), "fold": fold_num}
                        )

                    fold_oos_trades = oos_res.get("trades") or []
                    stitched_oos_trades.extend(_extract_mc_trades(fold_oos_trades, scale=scale, max_items=500))
                    for tr_item in fold_oos_trades:
                        pnl_v = _safe_float(tr_item.get("pnl"), 0.0)
                        total_oos_trades += 1
                        if pnl_v > 0:
                            total_oos_wins += 1
                            total_oos_gross_win += pnl_v
                        elif pnl_v < 0:
                            total_oos_gross_loss += abs(pnl_v)
                    total_oos_charges += oos_scored["total_charges"]
                except JobCancelledError:
                    raise
                except Exception as exc:
                    oos_scored = {
                        "score": -999.0,
                        "net_pnl": 0.0,
                        "gross_pnl": 0.0,
                        "total_charges": 0.0,
                        "total_return_pct": 0.0,
                        "max_drawdown_pct": 0.0,
                        "sharpe_ratio": 0.0,
                        "profit_factor": 0.0,
                        "calmar": 0.0,
                        "win_rate_pct": 0.0,
                        "total_trades": 0,
                        "initial_capital": stitched_cap,
                        "final_equity": stitched_cap,
                        "feasible": False,
                        "constraint_reason": str(exc)[:120],
                    }

                # Daily-normalized return comparison for WFE
                is_daily = best_is["total_return_pct"] / float(max(1, w["is_days"]))
                oos_daily = oos_scored["total_return_pct"] / float(max(1, w["oos_days"]))
                ann_is_rates.append(is_daily * 252.0)
                ann_oos_rates.append(oos_daily * 252.0)
                fold_wfe = round((oos_daily / is_daily) * 100.0, 1) if is_daily > 1e-6 else (100.0 if oos_daily > 0 else 0.0)

                wf_fold_results.append(
                    {
                        "fold": fold_num,
                        "is_from": w["is_from"],
                        "is_to": w["is_to"],
                        "is_days": w["is_days"],
                        "oos_from": w["oos_from"],
                        "oos_to": w["oos_to"],
                        "oos_days": w["oos_days"],
                        "best_params": best_cand,
                        "is_metrics": best_is,
                        "oos_metrics": oos_scored,
                        "fold_wfe_pct": max(-200.0, min(300.0, fold_wfe)),
                    }
                )

            # Build aggregate ranked candidate list across all WF folds + heatmap from avg fold score
            agg_trials: List[Dict[str, Any]] = []
            for t_idx, (sig, cand) in enumerate(cand_map.items()):
                f_scores = cand_fold_scores[sig]
                avg_s = sum(f_scores) / float(max(1, len(f_scores)))
                last_m = dict(cand_last_metrics[sig])
                last_m["score"] = round(avg_s, 4)
                agg_trials.append(
                    {
                        "trial_id": t_idx + 1,
                        "params": cand,
                        "is_metrics": last_m,
                        "oos_metrics": None,
                        "wf_wins": cand_win_counts.get(sig, 0),
                        "oos_efficiency_pct": None,
                    }
                )
            _compute_plateau_stability(agg_trials, axes)
            agg_trials.sort(key=lambda t: (t["wf_wins"], t["is_metrics"]["score"]), reverse=True)
            for r_i, tr in enumerate(agg_trials):
                tr["rank"] = r_i + 1

            stitched_ret_pct = round(((running_equity - stitched_cap) / max(1.0, stitched_cap)) * 100.0, 2)
            stitched_net_pnl = round(running_equity - stitched_cap, 2)
            avg_ann_is = sum(ann_is_rates) / float(max(1, len(ann_is_rates)))
            avg_ann_oos = sum(ann_oos_rates) / float(max(1, len(ann_oos_rates)))
            overall_wfe = round((avg_ann_oos / avg_ann_is) * 100.0, 1) if avg_ann_is > 1e-6 else (100.0 if avg_ann_oos > 0 else 0.0)
            overall_wfe = max(-200.0, min(300.0, overall_wfe))
            stitched_pf_infinite = total_oos_gross_loss == 0 and total_oos_gross_win > 0
            stitched_pf: Optional[float] = (
                round(total_oos_gross_win / total_oos_gross_loss, 2)
                if total_oos_gross_loss > 0
                else (None if stitched_pf_infinite else 0.0)
            )
            stitched_pf_display = "∞" if stitched_pf_infinite else f"{(stitched_pf or 0.0):.2f}"
            stitched_wr = round((total_oos_wins / float(total_oos_trades)) * 100.0, 2) if total_oos_trades > 0 else 0.0

            recommended_params = wf_fold_results[-1]["best_params"] if wf_fold_results else agg_trials[0]["params"]
            heatmap = _build_heatmap(agg_trials, axes, recommended_params)
            compact_wf_mc_trades = stitched_oos_trades[-500:]
            mc_summary = run_monte_carlo_stress_test(
                compact_wf_mc_trades,
                initial_capital=stitched_cap,
                simulations=500,
                mode="shuffle",
                skip_trade_pct=5.0,
                extra_slippage_bps=2.0,
                seed=seed,
            )
            elapsed_ms = int(round((time.monotonic() - t_start) * 1000.0))

            if progress_cb:
                progress_cb(total_steps, total_steps, f"Walk-Forward complete ({len(wf_fold_results)} folds, WFE {overall_wfe}%).")

            wf_overfit_diag = _compute_multiple_testing_diagnostics(
                trials=agg_trials,
                oos_trials=[],
                best_trial=agg_trials[0] if agg_trials else None,
                sample_days=len(sorted_dates),
                wf_folds=wf_fold_results,
            )

            return {
                "ok": True,
                "optimization_id": opt_id,
                "mode": eff_mode,
                "strategy": probe_strat.id,
                "strategy_label": probe_strat.name,
                "strategy_mode": strat_mode,
                "timeframe": tf,
                "from_date": sorted_dates[0],
                "to_date": sorted_dates[-1],
                "validation_mode": eff_val_mode,
                "wf_mode": eff_wf_mode,
                "search_method": effective_method,
                "objective": eff_obj,
                "min_trades": eff_min_trades,
                "max_drawdown_cap": eff_max_dd_cap,
                "total_grid_size": total_grid_size,
                "evaluated_trials": wf_trial_count,
                "is_symbols": active_is_syms,
                "oos_symbols": active_oos_syms,
                "axes": axes,
                "recommended_params": recommended_params,
                "overfitting_diagnostics": wf_overfit_diag,
                "walk_forward": {
                    "folds": wf_fold_results,
                    "wf_mode": eff_wf_mode,
                    "overall_wfe_pct": overall_wfe,
                    "stitched_initial_capital": round(stitched_cap, 2),
                    "stitched_final_equity": round(running_equity, 2),
                    "stitched_net_pnl": stitched_net_pnl,
                    "stitched_return_pct": stitched_ret_pct,
                    "stitched_max_drawdown_pct": round(stitched_max_dd, 2),
                    "stitched_profit_factor": stitched_pf,
                    "stitched_profit_factor_infinite": stitched_pf_infinite,
                    "stitched_profit_factor_display": stitched_pf_display,
                    "stitched_win_rate_pct": stitched_wr,
                    "stitched_total_trades": total_oos_trades,
                    "stitched_total_charges": round(total_oos_charges, 2),
                    "stitched_equity_curve": stitched_curve[-400:],
                    "verdict": (
                        "Robust Out-of-Sample" if overall_wfe >= 50.0 and stitched_ret_pct > 0
                        else ("Borderline — Review Closely" if overall_wfe >= 25.0 and stitched_ret_pct > 0 else "Likely Overfit")
                    ),
                },
                "monte_carlo": mc_summary,
                "mc_trades": compact_wf_mc_trades,
                "mc_initial_capital": round(stitched_cap, 2),
                "mc_source": "walk_forward_oos",
                "bayesian_history": last_fold_bayes_history if is_bayes else [],
                "trials": agg_trials[:100],
                "heatmap": heatmap,
                "load_errors": load_errors,
                "elapsed_ms": elapsed_ms,
                "generated_at_ist": datetime.now(tz=IST_TZ).isoformat(timespec="seconds"),
            }

        # ── BRANCH B: Date Split / 3-Way Split / Symbol Split / Combined Split ──
        eff_final_test_pct = float(final_test_pct or 0.0)
        if eff_val_mode == "three_way_split" and eff_final_test_pct <= 0.0:
            eff_final_test_pct = 0.20

        final_test_from: Optional[str] = None
        final_test_to: Optional[str] = None
        final_test_days = 0

        if eff_val_mode == "three_way_split" or (
            eff_val_mode in {"date_split", "combined_split"} and eff_final_test_pct > 0.0
        ):
            is_from, is_to, oos_from, oos_to, final_test_from, final_test_to = _split_dates_three_way(
                sorted_dates,
                train_ratio=0.60 if (eff_val_mode == "three_way_split" and abs(train_ratio - 0.70) < 1e-6) else train_ratio,
                final_test_pct=eff_final_test_pct,
            )
            final_test_days = sum(1 for d in sorted_dates if final_test_from <= d <= final_test_to)
        elif eff_val_mode in {"date_split", "combined_split"}:
            is_from, is_to, oos_from, oos_to = _split_dates_chronological(sorted_dates, train_ratio)
        else:
            # symbol_split: same full date range, different symbol baskets
            is_from, is_to = sorted_dates[0], sorted_dates[-1]
            oos_from, oos_to = sorted_dates[0], sorted_dates[-1]

        is_days = sum(1 for d in sorted_dates if is_from <= d <= is_to)
        oos_days = sum(1 for d in sorted_dates if oos_from <= d <= oos_to)

        is_bayes = effective_method == "bayesian"
        n_is_trials = eff_trial_budget if is_bayes else len(candidates)
        total_steps = n_is_trials + eff_top_k + (1 if final_test_from else 0)
        trials: List[Dict[str, Any]] = []
        is_trades_by_trial_id: Dict[int, List[Dict[str, Any]]] = {}
        is_returns_by_trial_id: Dict[int, Dict[str, float]] = {}
        oos_returns_by_trial_id: Dict[int, Dict[str, float]] = {}
        bayesian_history: List[Dict[str, Any]] = []

        if is_bayes:
            sampler = _TPESampler(axes, budget=n_is_trials, seed=int(seed))
            running_best_score = -1e18
            for idx in range(n_is_trials):
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("Optimization cancelled by operator.")
                suggestion = sampler.suggest()
                if suggestion is None:
                    break
                cand, idx_t, phase = suggestion
                if progress_cb and (idx == 0 or (idx + 1) % 2 == 0 or idx + 1 == n_is_trials):
                    progress_cb(
                        idx + 1,
                        total_steps,
                        f"Bayesian TPE trial {idx + 1}/{n_is_trials} ({phase})...",
                    )
                res_trades: List[Dict[str, Any]] = []
                res_daily_rets: Dict[str, float] = {}
                try:
                    res = self._eval_once(
                        candidate=cand,
                        symbols=active_is_syms,
                        from_date=is_from,
                        to_date=is_to,
                        base_cfg=base_cfg,
                        mem_fetcher=mem_fetcher,
                        cancel_event=cancel_event,
                    )
                    res_trades = _extract_mc_trades(res.get("trades"), max_items=500)
                    res_daily_rets = _extract_daily_returns(res.get("equity_curve"))
                    scored = score_backtest_result(
                        res,
                        objective=eff_obj,
                        min_trades=eff_min_trades,
                        max_drawdown_cap=eff_max_dd_cap,
                    )
                except JobCancelledError:
                    raise
                except Exception as exc:
                    scored = {
                        "score": -999.0,
                        "net_pnl": 0.0,
                        "gross_pnl": 0.0,
                        "total_charges": 0.0,
                        "total_return_pct": 0.0,
                        "max_drawdown_pct": 0.0,
                        "sharpe_ratio": 0.0,
                        "profit_factor": 0.0,
                        "calmar": 0.0,
                        "win_rate_pct": 0.0,
                        "total_trades": 0,
                        "initial_capital": float(base_cfg["initial_capital"]),
                        "final_equity": float(base_cfg["initial_capital"]),
                        "feasible": False,
                        "constraint_reason": str(exc)[:120],
                    }
                sampler.observe(idx_t, scored["score"], scored["feasible"])
                if scored["score"] > running_best_score:
                    running_best_score = scored["score"]
                bayesian_history.append(
                    {
                        "trial": idx + 1,
                        "score": round(scored["score"], 4),
                        "best_score": round(running_best_score, 4),
                        "phase": phase,
                        "feasible": bool(scored["feasible"]),
                    }
                )
                tid = idx + 1
                is_trades_by_trial_id[tid] = res_trades
                if res_daily_rets:
                    is_returns_by_trial_id[tid] = res_daily_rets
                trials.append(
                    {
                        "trial_id": tid,
                        "params": cand,
                        "is_metrics": scored,
                        "oos_metrics": None,
                        "oos_efficiency_pct": None,
                    }
                )
        else:
            for idx, cand in enumerate(candidates):
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("Optimization cancelled by operator.")
                if progress_cb and (idx == 0 or (idx + 1) % 2 == 0 or idx + 1 == len(candidates)):
                    progress_cb(idx + 1, total_steps, f"Evaluating IS trial {idx + 1}/{len(candidates)}...")
                res_trades = []
                res_daily_rets = {}
                try:
                    res = self._eval_once(
                        candidate=cand,
                        symbols=active_is_syms,
                        from_date=is_from,
                        to_date=is_to,
                        base_cfg=base_cfg,
                        mem_fetcher=mem_fetcher,
                        cancel_event=cancel_event,
                    )
                    res_trades = _extract_mc_trades(res.get("trades"), max_items=500)
                    res_daily_rets = _extract_daily_returns(res.get("equity_curve"))
                    scored = score_backtest_result(
                        res,
                        objective=eff_obj,
                        min_trades=eff_min_trades,
                        max_drawdown_cap=eff_max_dd_cap,
                    )
                except JobCancelledError:
                    raise
                except Exception as exc:
                    scored = {
                        "score": -999.0,
                        "net_pnl": 0.0,
                        "gross_pnl": 0.0,
                        "total_charges": 0.0,
                        "total_return_pct": 0.0,
                        "max_drawdown_pct": 0.0,
                        "sharpe_ratio": 0.0,
                        "profit_factor": 0.0,
                        "calmar": 0.0,
                        "win_rate_pct": 0.0,
                        "total_trades": 0,
                        "initial_capital": float(base_cfg["initial_capital"]),
                        "final_equity": float(base_cfg["initial_capital"]),
                        "feasible": False,
                        "constraint_reason": str(exc)[:120],
                    }
                tid = idx + 1
                is_trades_by_trial_id[tid] = res_trades
                if res_daily_rets:
                    is_returns_by_trial_id[tid] = res_daily_rets
                trials.append(
                    {
                        "trial_id": tid,
                        "params": cand,
                        "is_metrics": scored,
                        "oos_metrics": None,
                        "oos_efficiency_pct": None,
                    }
                )

        _compute_plateau_stability(trials, axes)
        trials.sort(key=_rank_key, reverse=True)
        for r_i, tr in enumerate(trials):
            tr["rank"] = r_i + 1

        # Automatically validate Top-K IS winners untouched on the Out-of-Sample set!
        top_slice = trials[:eff_top_k]
        for k_i, tr in enumerate(top_slice):
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError("Optimization cancelled during Out-of-Sample validation.")
            if progress_cb:
                progress_cb(
                    len(trials) + k_i + 1,
                    total_steps,
                    f"Validating Top #{k_i + 1}/{len(top_slice)} on Out-of-Sample data...",
                )
            oos_mc_trades: List[Dict[str, Any]] = []
            try:
                oos_res = self._eval_once(
                    candidate=tr["params"],
                    symbols=active_oos_syms,
                    from_date=oos_from,
                    to_date=oos_to,
                    base_cfg=base_cfg,
                    mem_fetcher=mem_fetcher,
                    cancel_event=cancel_event,
                )
                oos_mc_trades = _extract_mc_trades(oos_res.get("trades"), max_items=500)
                oos_daily_rets = _extract_daily_returns(oos_res.get("equity_curve"))
                if oos_daily_rets:
                    oos_returns_by_trial_id[int(tr["trial_id"])] = oos_daily_rets
                oos_scored = score_backtest_result(
                    oos_res,
                    objective=eff_obj,
                    min_trades=0,
                    max_drawdown_cap=None,
                )
            except JobCancelledError:
                raise
            except Exception as exc:
                oos_scored = {
                    "score": -999.0,
                    "net_pnl": 0.0,
                    "gross_pnl": 0.0,
                    "total_charges": 0.0,
                    "total_return_pct": 0.0,
                    "max_drawdown_pct": 0.0,
                    "sharpe_ratio": 0.0,
                    "profit_factor": 0.0,
                    "calmar": 0.0,
                    "win_rate_pct": 0.0,
                    "total_trades": 0,
                    "initial_capital": float(base_cfg["initial_capital"]),
                    "final_equity": float(base_cfg["initial_capital"]),
                    "feasible": False,
                    "constraint_reason": str(exc)[:120],
                }
            tr["oos_metrics"] = oos_scored
            is_daily = tr["is_metrics"]["total_return_pct"] / float(max(1, is_days))
            oos_daily = oos_scored["total_return_pct"] / float(max(1, oos_days))
            if is_daily > 1e-6:
                eff_pct = round(max(-200.0, min(300.0, (oos_daily / is_daily) * 100.0)), 1)
            else:
                eff_pct = 100.0 if oos_daily > 0 else 0.0
            tr["oos_efficiency_pct"] = eff_pct

            # Attach compact trade list to Top-K trials for instant Monte Carlo stress switching
            is_tr_list = is_trades_by_trial_id.get(tr["trial_id"], [])
            if len(oos_mc_trades) >= 3:
                tr["mc_trades"] = oos_mc_trades
                tr["mc_source"] = "oos"
                tr["mc_initial_capital"] = float(oos_scored.get("initial_capital") or base_cfg["initial_capital"])
            else:
                tr["mc_trades"] = is_tr_list
                tr["mc_source"] = "is"
                tr["mc_initial_capital"] = float(tr["is_metrics"].get("initial_capital") or base_cfg["initial_capital"])

        # C-03 & H-06: Enforce persistent holdout governance on 3-way final_test windows.
        # Select single validation winner, verify holdout window has not been previously
        # revealed unless caller explicitly sets `allow_holdout_reuse=True` (marking
        # `holdout_compromised=True`), and never leak holdout evaluations on blocked runs.
        final_test_metrics: Optional[Dict[str, Any]] = None
        final_test_selected_trial_id: Optional[int] = None
        final_test_role = "untouched_holdout_single_eval"
        holdout_governance: Optional[Dict[str, Any]] = None
        if final_test_from and final_test_to and top_slice:
            best_trial = max(
                top_slice,
                key=lambda t: (
                    1 if (t.get("oos_metrics") or {}).get("feasible") else 0,
                    _safe_float((t.get("oos_metrics") or {}).get("score"), -999.0),
                    _safe_float((t.get("oos_metrics") or {}).get("total_return_pct"), -999.0),
                ),
            )
            final_test_selected_trial_id = int(best_trial["trial_id"])
            reg_path = Path(holdout_registry_file) if holdout_registry_file is not None else self._holdout_registry_file
            gov_store = _HoldoutGovernanceStore(reg_path)
            holdout_key = _HoldoutGovernanceStore.build_key(
                strategy_id=probe_strat.id,
                exchange=clean_exch,
                timeframe=tf,
                oos_symbols=active_oos_syms,
                final_test_from=final_test_from,
                final_test_to=final_test_to,
            )
            prev_rec = gov_store.get_record(holdout_key)
            if prev_rec is not None and not allow_holdout_reuse:
                prev_cnt = int(prev_rec.get("reveal_count", 1) or 1)
                final_test_role = "holdout_blocked_already_revealed"
                final_test_metrics = None
                holdout_governance = {
                    "holdout_key": holdout_key,
                    "status": "BLOCKED_ALREADY_REVEALED",
                    "holdout_compromised": True,
                    "blocked": True,
                    "allow_holdout_reuse": False,
                    "reveal_count": prev_cnt,
                    "first_opt_id": prev_rec.get("first_opt_id"),
                    "last_opt_id": prev_rec.get("last_opt_id"),
                    "first_revealed_at_ist": prev_rec.get("first_revealed_at_ist"),
                    "last_revealed_at_ist": prev_rec.get("last_revealed_at_ist"),
                    "message": (
                        f"Final holdout [{final_test_from}..{final_test_to}] was already revealed {prev_cnt} time(s) "
                        f"(first run {prev_rec.get('first_opt_id')}). Re-evaluation blocked fail-closed to preserve "
                        "holdout independence; pass allow_holdout_reuse=True only for explicit compromised-holdout inspection."
                    ),
                }
            else:
                if progress_cb:
                    progress_cb(
                        total_steps,
                        total_steps,
                        "Evaluating single selected winner on final holdout...",
                    )
                try:
                    ft_res = self._eval_once(
                        candidate=best_trial["params"],
                        symbols=active_oos_syms,
                        from_date=final_test_from,
                        to_date=final_test_to,
                        base_cfg=base_cfg,
                        mem_fetcher=mem_fetcher,
                        cancel_event=cancel_event,
                    )
                    final_test_metrics = score_backtest_result(
                        ft_res,
                        objective=eff_obj,
                        min_trades=0,
                        max_drawdown_cap=None,
                    )
                    ft_mc_trades = _extract_mc_trades(ft_res.get("trades"), max_items=500)
                    if len(ft_mc_trades) >= 3:
                        best_trial["mc_trades"] = ft_mc_trades
                        best_trial["mc_source"] = "final_test"
                        best_trial["mc_initial_capital"] = float(
                            final_test_metrics.get("initial_capital") or base_cfg["initial_capital"]
                        )
                except JobCancelledError:
                    raise
                except Exception as exc:
                    final_test_metrics = {
                        "score": -999.0,
                        "net_pnl": 0.0,
                        "gross_pnl": 0.0,
                        "total_charges": 0.0,
                        "total_return_pct": 0.0,
                        "max_drawdown_pct": 0.0,
                        "sharpe_ratio": 0.0,
                        "profit_factor": 0.0,
                        "calmar": 0.0,
                        "win_rate_pct": 0.0,
                        "total_trades": 0,
                        "initial_capital": float(base_cfg["initial_capital"]),
                        "final_equity": float(base_cfg["initial_capital"]),
                        "feasible": False,
                        "constraint_reason": str(exc)[:120],
                    }

                updated_rec = gov_store.record_reveal(
                    holdout_key,
                    opt_id=opt_id,
                    strategy_id=probe_strat.id,
                    exchange=clean_exch,
                    timeframe=tf,
                    oos_symbols=active_oos_syms,
                    final_test_from=final_test_from,
                    final_test_to=final_test_to,
                    selected_trial_id=final_test_selected_trial_id,
                )
                rev_cnt = int(updated_rec.get("reveal_count", 1) or 1)
                is_reused = rev_cnt > 1
                final_test_role = "reused_holdout_not_independent" if is_reused else "untouched_holdout_single_eval"
                holdout_governance = {
                    "holdout_key": holdout_key,
                    "status": "REUSED_HOLDOUT_NOT_INDEPENDENT" if is_reused else "SEALED_SINGLE_EVAL",
                    "holdout_compromised": is_reused,
                    "blocked": False,
                    "allow_holdout_reuse": bool(allow_holdout_reuse),
                    "reveal_count": rev_cnt,
                    "first_opt_id": updated_rec.get("first_opt_id"),
                    "last_opt_id": updated_rec.get("last_opt_id"),
                    "first_revealed_at_ist": updated_rec.get("first_revealed_at_ist"),
                    "last_revealed_at_ist": updated_rec.get("last_revealed_at_ist"),
                    "message": (
                        f"Warning: Final holdout [{final_test_from}..{final_test_to}] has been revealed {rev_cnt} times; "
                        "results are compromised and no longer independent."
                        if is_reused
                        else f"Final holdout [{final_test_from}..{final_test_to}] evaluated once (untouched holdout)."
                    ),
                }
        else:
            best_trial = trials[0]

        best_mc_trades = best_trial.get("mc_trades") or is_trades_by_trial_id.get(best_trial["trial_id"], [])
        best_mc_cap = float(best_trial.get("mc_initial_capital") or best_trial["is_metrics"].get("initial_capital") or base_cfg["initial_capital"])
        best_mc_source = str(best_trial.get("mc_source") or "is")

        mc_summary = run_monte_carlo_stress_test(
            best_mc_trades,
            initial_capital=best_mc_cap,
            simulations=500,
            mode="shuffle",
            skip_trade_pct=5.0,
            extra_slippage_bps=2.0,
            seed=seed,
        )

        best_tid = int(best_trial["trial_id"])
        best_oos_ret_map = oos_returns_by_trial_id.get(best_tid) or {}
        best_is_ret_map = is_returns_by_trial_id.get(best_tid) or {}
        if len(best_oos_ret_map) >= 10:
            best_ret_series = [best_oos_ret_map[d] for d in sorted(best_oos_ret_map.keys())]
        elif len(best_is_ret_map) >= 10:
            best_ret_series = [best_is_ret_map[d] for d in sorted(best_is_ret_map.keys())]
        else:
            best_ret_series = []

        overfitting_diag = _compute_multiple_testing_diagnostics(
            trials=trials,
            oos_trials=top_slice,
            best_trial=best_trial,
            sample_days=oos_days if oos_days > 1 else is_days,
            trial_returns=is_returns_by_trial_id,
            best_returns=best_ret_series,
        )

        heatmap = _build_heatmap(trials, axes, best_trial["params"])
        elapsed_ms = int(round((time.monotonic() - t_start) * 1000.0))

        if progress_cb:
            progress_cb(total_steps, total_steps, f"Optimization complete ({len(trials)} IS trials + {len(top_slice)} OOS checks).")

        split_summary: Dict[str, Any] = {
            "is_from": is_from,
            "is_to": is_to,
            "is_days": is_days,
            "is_symbols": active_is_syms,
            "is_symbol_source": is_sym_source,
            "oos_from": oos_from,
            "oos_to": oos_to,
            "oos_days": oos_days,
            "oos_symbols": active_oos_syms,
            "oos_symbol_source": oos_sym_source,
        }
        if final_test_from and final_test_to:
            split_summary.update(
                {
                    "validation_role": "candidate_selection",
                    "final_test_from": final_test_from,
                    "final_test_to": final_test_to,
                    "final_test_days": final_test_days,
                    "final_test_role": final_test_role,
                }
            )

        return {
            "ok": True,
            "optimization_id": opt_id,
            "mode": eff_mode,
            "strategy": probe_strat.id,
            "strategy_label": probe_strat.name,
            "strategy_mode": strat_mode,
            "timeframe": tf,
            "from_date": sorted_dates[0],
            "to_date": sorted_dates[-1],
            "validation_mode": eff_val_mode,
            "split_summary": split_summary,
            "holdout_governance": holdout_governance,
            "search_method": effective_method,
            "objective": eff_obj,
            "min_trades": eff_min_trades,
            "max_drawdown_cap": eff_max_dd_cap,
            "total_grid_size": total_grid_size,
            "evaluated_trials": len(trials),
            "oos_validated_count": len(top_slice),
            "is_symbols": active_is_syms,
            "oos_symbols": active_oos_syms,
            "axes": axes,
            "recommended_params": best_trial["params"],
            "final_test_metrics": final_test_metrics,
            "final_test_selected_trial_id": final_test_selected_trial_id,
            "overfitting_diagnostics": overfitting_diag,
            "monte_carlo": mc_summary,
            "mc_trades": best_mc_trades,
            "mc_initial_capital": round(best_mc_cap, 2),
            "mc_source": best_mc_source,
            "bayesian_history": bayesian_history,
            "trials": trials[:120],
            "heatmap": heatmap,
            "load_errors": load_errors,
            "elapsed_ms": elapsed_ms,
            "generated_at_ist": datetime.now(tz=IST_TZ).isoformat(timespec="seconds"),
        }


from core.container import lazy_singleton as _lazy_singleton

backtest_optimizer = _lazy_singleton("backtest_optimizer", BacktestOptimizer)

__all__ = [
    "BacktestOptimizer",
    "backtest_optimizer",
    "extract_tunable_params",
    "expand_param_space",
    "generate_candidates",
    "apply_candidate_to_config",
    "score_backtest_result",
    "run_monte_carlo_stress_test",
]
