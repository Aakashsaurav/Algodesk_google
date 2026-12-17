"""
backtest/risk_rules.py
======================
Shared deterministic risk, directionality, step-trailing stop-loss, and intraday
square-off rules used identically by:
- `backtest/engine.py` (Single-Symbol / Individual Backtester)
- `backtest/portfolio.py` (Portfolio Backtester)
- `deploy/manager.py` (Live Paper / Alert / Auto Deployment Runner)

Keeping this pure-function module as the single source of truth guarantees
100% backtest-to-live parity for:
- Initial Stop Loss & Take Profit
- Breakeven trigger + discrete step-trailing Stop Loss (e.g., +0.3% -> entry,
  then +0.1% ratchet per +0.1% favorable move)
- Directionality rules (e.g., LONG on all timeframes, SHORT intraday-only)
- Intraday open-bar square-off (e.g., 15:10 IST open bar)
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from typing import Any, Optional, Tuple

from config import IST_TZ, config
from core.historical import normalize_timeframe

NON_INTRADAY_TIMEFRAMES = frozenset({"1day", "1week", "1month"})
_EPS = 1e-9


def round_to_tick(
    price: float,
    tick_size: Optional[float] = None,
    mode: str = "nearest",
) -> float:
    """
    Round a price to an exact multiple of `tick_size` (default ₹0.05 NSE equity tick).
    Uses Decimal arithmetic to eliminate floating-point drift (e.g. 1213.6499999999999).
    - `mode="floor"`: largest valid tick <= price
    - `mode="ceil"`: smallest valid tick >= price
    - `mode="nearest"`: nearest valid tick (half-up)
    """
    px = float(price)
    if not math.isfinite(px) or px <= 0.0:
        return round(px, 2) if math.isfinite(px) else 0.0
    tick = float(tick_size if tick_size is not None else config.DEFAULT_TICK_SIZE)
    if tick <= 0.0 or not math.isfinite(tick):
        return round(px, 2)
    t = Decimal(str(tick))
    p = Decimal(str(round(px, 8)))
    ticks = p / t
    nearest_int = ticks.to_integral_value(rounding=ROUND_HALF_UP)
    if abs(ticks - nearest_int) <= Decimal("1e-6"):
        snapped = nearest_int * t
    elif mode == "floor":
        snapped = ticks.to_integral_value(rounding=ROUND_FLOOR) * t
    elif mode == "ceil":
        snapped = ticks.to_integral_value(rounding=ROUND_CEILING) * t
    else:
        snapped = nearest_int * t
    if snapped <= Decimal("0"):
        snapped = t
    return float(snapped)


def _coerce_is_short(is_short: Any) -> bool:
    if isinstance(is_short, bool):
        return is_short
    if isinstance(is_short, str):
        return is_short.strip().upper() in {"SHORT", "SELL", "S", "TRUE", "1"}
    return bool(is_short)


def round_stop_price(
    price: float,
    is_short: Any,
    tick_size: Optional[float] = None,
) -> float:
    """
    Round a stop-loss level against the trader to the next valid exchange tick:
    - LONG exit (SELL): floor to lower tick (worse exit / larger realized loss).
    - SHORT exit (BUY): ceil to higher tick (worse exit / larger realized loss).
    """
    return round_to_tick(price, tick_size=tick_size, mode="ceil" if _coerce_is_short(is_short) else "floor")


def round_target_price(
    price: float,
    is_short: Any,
    tick_size: Optional[float] = None,
) -> float:
    """
    Round a take-profit target to the less favourable valid exchange tick:
    - LONG exit (SELL): floor to lower tick (less profit).
    - SHORT exit (BUY): ceil to higher tick (less profit).
    """
    return round_to_tick(price, tick_size=tick_size, mode="ceil" if _coerce_is_short(is_short) else "floor")


def round_fill_price(
    price: float,
    side: str,
    tick_size: Optional[float] = None,
) -> float:
    """
    Round an execution fill price conservatively against the trader to a valid exchange tick:
    - BUY fill: ceil to higher tick (higher cost).
    - SELL fill: floor to lower tick (lower proceeds).
    """
    s = str(side or "BUY").strip().upper()
    return round_to_tick(price, tick_size=tick_size, mode="ceil" if s == "BUY" else "floor")


def is_intraday_timeframe(timeframe: Optional[str]) -> bool:
    tf = normalize_timeframe(timeframe or "1day")
    return tf not in NON_INTRADAY_TIMEFRAMES


def parse_hhmm(time_str: Optional[str]) -> Optional[Tuple[int, int]]:
    """Parse 'HH:MM' into `(hour, minute)` or return None if empty/invalid."""
    raw = str(time_str or "").strip()
    if not raw or ":" not in raw:
        return None
    parts = raw.split(":")
    if len(parts) < 2:
        return None
    try:
        hh = int(parts[0])
        mm = int(parts[1])
    except (TypeError, ValueError):
        return None
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return (hh, mm)
    return None


def extract_bar_hhmm_ist(bar_or_ts: Any) -> Optional[Tuple[int, int]]:
    """Extract IST `(hour, minute)` from a candle dict or ISO timestamp string."""
    if isinstance(bar_or_ts, datetime):
        dt = bar_or_ts.astimezone(IST_TZ) if bar_or_ts.tzinfo else bar_or_ts.replace(tzinfo=IST_TZ)
        return (dt.hour, dt.minute)
    raw = ""
    if isinstance(bar_or_ts, dict):
        raw = str(bar_or_ts.get("ts_ist") or bar_or_ts.get("timestamp") or "")
    else:
        raw = str(bar_or_ts or "")
    text = raw.strip()
    if not text or ("T" not in text and " " not in text):
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(IST_TZ)
        return (dt.hour, dt.minute)
    except Exception:
        pass
    sep = "T" if "T" in text else " "
    time_part = text.split(sep, 1)[1][:5]
    return parse_hhmm(time_part)


def is_at_or_after_squareoff(
    bar_or_ts: Any,
    square_off_time: Optional[str],
    timeframe: Optional[str],
) -> bool:
    """Return True when intraday bar/timestamp is at or after the configured IST square-off HH:MM."""
    if not is_intraday_timeframe(timeframe):
        return False
    target = parse_hhmm(square_off_time)
    if target is None:
        return False
    cur = extract_bar_hhmm_ist(bar_or_ts)
    if cur is None:
        return False
    return cur >= target


def resolve_effective_entry_side(
    raw_signal_side: Optional[str],
    strategy_side: str,
    timeframe: Optional[str],
    *,
    short_intraday_only: bool = True,
) -> Optional[str]:
    """
    Resolve an effective entry direction (`"BUY"` or `"SELL"` or `None`) given:
    - `raw_signal_side`: directional signal from the strategy (`"BUY"`, `"SELL"`, or `None`)
    - `strategy_side`: configured side mode (`"BUY"`, `"SELL"`, or `"BOTH"`)
    - `timeframe`: bar timeframe
    - `short_intraday_only`: when True and `strategy_side == "BOTH"`, SHORT entries
      are permitted strictly on intraday timeframes (`< 1day`) while LONG entries
      are permitted on all timeframes.
    """
    sig = str(raw_signal_side or "").strip().upper()
    if sig == "LONG":
        sig = "BUY"
    elif sig == "SHORT":
        sig = "SELL"
    if sig not in {"BUY", "SELL"}:
        return None

    mode = str(strategy_side or "BUY").strip().upper()
    if mode in {"LONG", "BUY"}:
        return "BUY" if sig == "BUY" else None
    if mode in {"SHORT", "SELL"}:
        return "SELL" if sig == "SELL" else None
    if mode == "BOTH":
        if sig == "SELL" and short_intraday_only and not is_intraday_timeframe(timeframe):
            return None
        return sig
    return "BUY" if sig == "BUY" else None


@dataclass(frozen=True)
class StepTrailState:
    active_stop: Optional[float]
    trail_steps: int  # -1 = initial SL only, 0 = breakeven, >= 1 = stepped trailing SL
    trail_armed: bool
    locked_offset_pct: float
    fav_move_pct: float


def initial_stop_price(
    entry_price: float,
    is_short: bool,
    sl_pct: float,
    tick_size: Optional[float] = None,
) -> Optional[float]:
    if entry_price <= 0 or sl_pct <= 0:
        return None
    raw = entry_price * (1.0 + sl_pct / 100.0) if is_short else entry_price * (1.0 - sl_pct / 100.0)
    if tick_size is not None and tick_size > 0:
        return round_stop_price(raw, is_short=is_short, tick_size=tick_size)
    return raw


def compute_step_trailing_stop(
    *,
    entry_price: float,
    is_short: bool,
    extreme_price: float,
    sl_pct: float,
    trail_trigger_pct: float,
    trail_step_pct: float,
    prev_active_stop: Optional[float] = None,
    prev_trail_steps: int = -1,
    tick_size: Optional[float] = None,
) -> StepTrailState:
    """
    Compute the monotonic active stop-loss price using breakeven + discrete step trailing.

    Example (LONG, entry=100, sl_pct=0.5, trail_trigger_pct=0.3, trail_step_pct=0.1):
    - Peak < 100.30  -> initial SL = 99.50 (trail_steps = -1)
    - Peak = 100.30  -> breakeven SL = 100.00 (trail_steps = 0, locked = +0.0%)
    - Peak = 100.40  -> stepped SL = 100.10 (trail_steps = 1, locked = +0.1%)
    - Peak = 100.50  -> stepped SL = 100.20 (trail_steps = 2, locked = +0.2%)

    Mirrored symmetrically for SHORT trades.
    """
    if entry_price <= 0:
        return StepTrailState(
            active_stop=prev_active_stop,
            trail_steps=prev_trail_steps,
            trail_armed=prev_trail_steps >= 0,
            locked_offset_pct=0.0,
            fav_move_pct=0.0,
        )

    base_stop = initial_stop_price(
        entry_price, is_short, max(0.0, float(sl_pct or 0.0)), tick_size=tick_size
    )
    active_stop = prev_active_stop if prev_active_stop is not None else base_stop
    if active_stop is not None and base_stop is not None:
        active_stop = min(active_stop, base_stop) if is_short else max(active_stop, base_stop)

    trail_steps = int(prev_trail_steps)
    trigger = max(0.0, float(trail_trigger_pct or 0.0))
    step = max(0.0, float(trail_step_pct or 0.0))

    if is_short:
        fav_pct = ((entry_price - extreme_price) / entry_price) * 100.0
    else:
        fav_pct = ((extreme_price - entry_price) / entry_price) * 100.0

    if trigger > 0.0 and (fav_pct + _EPS) >= trigger:
        if step > 0.0:
            steps = max(0, int(math.floor((fav_pct - trigger + _EPS) / step)))
            locked_pct = steps * step
        else:
            steps = 0
            locked_pct = 0.0

        candidate_stop = (
            entry_price * (1.0 - locked_pct / 100.0)
            if is_short
            else entry_price * (1.0 + locked_pct / 100.0)
        )
        if tick_size is not None and tick_size > 0:
            candidate_stop = round_stop_price(candidate_stop, is_short=is_short, tick_size=tick_size)
        if active_stop is None:
            active_stop = candidate_stop
            trail_steps = max(trail_steps, steps)
        elif is_short:
            if candidate_stop < active_stop - _EPS or (steps >= 0 and trail_steps < 0 and candidate_stop <= active_stop + _EPS):
                active_stop = candidate_stop
                trail_steps = max(trail_steps, steps)
        else:
            if candidate_stop > active_stop + _EPS or (steps >= 0 and trail_steps < 0 and candidate_stop >= active_stop - _EPS):
                active_stop = candidate_stop
                trail_steps = max(trail_steps, steps)

    locked_offset = (
        round(trail_steps * step, 4)
        if trail_steps >= 0
        else -round(max(0.0, float(sl_pct or 0.0)), 4)
    )
    return StepTrailState(
        active_stop=active_stop,
        trail_steps=trail_steps,
        trail_armed=trail_steps >= 0,
        locked_offset_pct=locked_offset,
        fav_move_pct=fav_pct,
    )


def format_step_stop_reason(trail_steps: int, sl_pct: float, trail_step_pct: float) -> str:
    if trail_steps < 0:
        return f"STOP_LOSS (-{sl_pct:.2f}%)" if (sl_pct * 10) % 1 != 0 else f"STOP_LOSS (-{sl_pct:.1f}%)"
    if trail_steps == 0:
        return "BREAKEVEN_SL (0.0%)"
    locked = trail_steps * max(0.0, float(trail_step_pct or 0.0))
    return f"STEP_TRAILING_SL (+{locked:.1f}%)"


@dataclass(frozen=True)
class BarPositionExitResult:
    exit_reason: str
    exit_price: float
    stop_triggered: bool
    extreme_since_entry: float
    active_stop: Optional[float]
    trail_steps: int


def evaluate_bar_position_exit(
    *,
    entry_price: float,
    is_short: bool,
    bar_open: float,
    bar_high: float,
    bar_low: float,
    bar_close: float,
    extreme_since_entry: float,
    entered_same_bar: bool,
    is_session_last_bar: bool,
    sl_pct: float = 0.0,
    tp_pct: float = 0.0,
    tsl_pct: float = 0.0,
    trail_trigger_pct: float = 0.0,
    trail_step_pct: float = 0.0,
    active_stop: Optional[float] = None,
    trail_steps: int = -1,
    tick_size: Optional[float] = None,
    slippage_bps: float = 0.0,
    spread_bps: float = 0.0,
    stop_slippage_multiplier: float = 1.5,
    min_stop_slippage_bps: float = 0.0,
    is_intraday: bool = False,
) -> BarPositionExitResult:
    """
    Shared deterministic intrabar SL / Step-Trailing SL / Trailing SL / TP / MIS EOD
    exit evaluator used by both `backtest/engine.py` and `backtest/portfolio.py` (I-11).
    """
    from execution.simulator import compute_stop_fill_price

    exit_reason = ""
    exit_px = bar_close
    stop_triggered = False
    new_extreme = extreme_since_entry
    new_active_stop = active_stop
    new_trail_steps = int(trail_steps)
    use_step_trail = float(trail_trigger_pct or 0.0) > 0.0
    stop_side = "BUY" if is_short else "SELL"

    tp_lvl = (
        round_target_price(entry_price * (1.0 - tp_pct / 100.0), is_short=True, tick_size=tick_size)
        if is_short
        else round_target_price(entry_price * (1.0 + tp_pct / 100.0), is_short=False, tick_size=tick_size)
    )

    if use_step_trail:
        stop_hit = (
            (active_stop is not None and bar_high >= active_stop)
            if is_short
            else (active_stop is not None and bar_low <= active_stop)
        )
        tp_hit = (
            (tp_pct > 0 and bar_low <= tp_lvl)
            if is_short
            else (tp_pct > 0 and bar_high >= tp_lvl)
        )
        if stop_hit and active_stop is not None:
            exit_px = compute_stop_fill_price(
                active_stop,
                stop_side,
                tick_size=tick_size,
                slippage_bps=slippage_bps,
                spread_bps=spread_bps,
                stop_slippage_multiplier=stop_slippage_multiplier,
                min_stop_slippage_bps=min_stop_slippage_bps,
                is_intraday=is_intraday,
                bar_open=bar_open,
                bar_low=bar_low,
                bar_high=bar_high,
                entered_same_bar=entered_same_bar,
            )
            stop_triggered = True
            exit_reason = format_step_stop_reason(new_trail_steps, sl_pct, trail_step_pct)
        elif tp_hit:
            if is_short:
                exit_px = min(bar_open, tp_lvl) if (not entered_same_bar and bar_open < tp_lvl) else tp_lvl
            else:
                exit_px = max(bar_open, tp_lvl) if (not entered_same_bar and bar_open > tp_lvl) else tp_lvl
            exit_reason = f"TAKE_PROFIT (+{tp_pct:.1f}%)"
        elif is_session_last_bar:
            exit_px = bar_close
            exit_reason = "MIS_EOD_SQUAREOFF"
        else:
            if is_short and bar_low < new_extreme:
                new_extreme = bar_low
            elif (not is_short) and bar_high > new_extreme:
                new_extreme = bar_high
            trail_st = compute_step_trailing_stop(
                entry_price=entry_price,
                is_short=is_short,
                extreme_price=new_extreme,
                sl_pct=sl_pct,
                trail_trigger_pct=trail_trigger_pct,
                trail_step_pct=trail_step_pct,
                prev_active_stop=active_stop,
                prev_trail_steps=new_trail_steps,
                tick_size=tick_size,
            )
            new_active_stop = trail_st.active_stop
            new_trail_steps = trail_st.trail_steps
    else:
        stop_lvl = (
            round_stop_price(entry_price * (1.0 + sl_pct / 100.0), is_short=True, tick_size=tick_size)
            if is_short
            else round_stop_price(entry_price * (1.0 - sl_pct / 100.0), is_short=False, tick_size=tick_size)
        )
        tsl_lvl = (
            round_stop_price(extreme_since_entry * (1.0 + tsl_pct / 100.0), is_short=True, tick_size=tick_size)
            if is_short
            else round_stop_price(extreme_since_entry * (1.0 - tsl_pct / 100.0), is_short=False, tick_size=tick_size)
        )
        sl_hit = (sl_pct > 0 and bar_high >= stop_lvl) if is_short else (sl_pct > 0 and bar_low <= stop_lvl)
        tsl_armed = (extreme_since_entry < entry_price) if is_short else (extreme_since_entry > entry_price)
        tsl_hit = (
            tsl_pct > 0
            and (not entered_same_bar)
            and tsl_armed
            and (bar_high >= tsl_lvl if is_short else bar_low <= tsl_lvl)
        )
        tp_hit = (
            (tp_pct > 0 and bar_low <= tp_lvl)
            if is_short
            else (tp_pct > 0 and bar_high >= tp_lvl)
        )
        if sl_hit:
            exit_px = compute_stop_fill_price(
                stop_lvl,
                stop_side,
                tick_size=tick_size,
                slippage_bps=slippage_bps,
                spread_bps=spread_bps,
                stop_slippage_multiplier=stop_slippage_multiplier,
                min_stop_slippage_bps=min_stop_slippage_bps,
                is_intraday=is_intraday,
                bar_open=bar_open,
                bar_low=bar_low,
                bar_high=bar_high,
                entered_same_bar=entered_same_bar,
            )
            stop_triggered = True
            exit_reason = f"STOP_LOSS (-{sl_pct:.1f}%)"
        elif tsl_hit:
            exit_px = compute_stop_fill_price(
                tsl_lvl,
                stop_side,
                tick_size=tick_size,
                slippage_bps=slippage_bps,
                spread_bps=spread_bps,
                stop_slippage_multiplier=stop_slippage_multiplier,
                min_stop_slippage_bps=min_stop_slippage_bps,
                is_intraday=is_intraday,
                bar_open=bar_open,
                bar_low=bar_low,
                bar_high=bar_high,
                entered_same_bar=False,
            )
            stop_triggered = True
            exit_reason = f"TRAILING_SL (-{tsl_pct:.1f}%)"
        elif tp_hit:
            if is_short:
                exit_px = min(bar_open, tp_lvl) if (not entered_same_bar and bar_open < tp_lvl) else tp_lvl
            else:
                exit_px = max(bar_open, tp_lvl) if (not entered_same_bar and bar_open > tp_lvl) else tp_lvl
            exit_reason = f"TAKE_PROFIT (+{tp_pct:.1f}%)"
        elif is_session_last_bar:
            exit_px = bar_close
            exit_reason = "MIS_EOD_SQUAREOFF"
        elif is_short and bar_low < new_extreme:
            new_extreme = bar_low
        elif (not is_short) and bar_high > new_extreme:
            new_extreme = bar_high

    return BarPositionExitResult(
        exit_reason=exit_reason,
        exit_price=exit_px,
        stop_triggered=stop_triggered,
        extreme_since_entry=new_extreme,
        active_stop=new_active_stop,
        trail_steps=new_trail_steps,
    )


__all__ = [
    "BarPositionExitResult",
    "NON_INTRADAY_TIMEFRAMES",
    "StepTrailState",
    "compute_step_trailing_stop",
    "evaluate_bar_position_exit",
    "extract_bar_hhmm_ist",
    "format_step_stop_reason",
    "initial_stop_price",
    "is_at_or_after_squareoff",
    "is_intraday_timeframe",
    "parse_hhmm",
    "resolve_effective_entry_side",
    "round_fill_price",
    "round_stop_price",
    "round_target_price",
    "round_to_tick",
]
