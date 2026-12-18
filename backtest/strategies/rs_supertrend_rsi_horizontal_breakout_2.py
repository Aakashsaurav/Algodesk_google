"""
backtest/strategies/rs_supertrend_rsi_horizontal_breakout_2.py
==============================================================
Drop-in Strategy: RS_Supertrend_RSI_Horizontal_Breakout_2

Long-only, single-position, next-bar-open strategy combining:
  1. Relative Strength filter: RS(55) > 0 vs configurable benchmark (default NIFTY 50, same timeframe)
  2. Momentum filter: Wilder RSI(14) > 50
  3. Trend filter: Supertrend(10, HL2, 3) bullish (+1)
  4. Horizontal resistance breakout (level-based):
     - Confirmed 10/3 swing-high pivot (10 left candles, 3 right candles;
       available strictly after the 3 right-side candles close, zero look-ahead)
     - Freeze the most recent confirmed 10/3 swing high when all 3 filters first become valid
     - Unfreeze & reset if any filter turns false before breakout occurs
     - Enter when a completed candle closes strictly above frozen resistance
       while all 3 filters remain valid (including when price is already above
       frozen resistance on filter alignment); execute entry at next candle open
  5. Exit:
     - Monitor the 3 filters (RS(55) > 0, RSI(14) > 50, Supertrend bullish)
     - Exit when any 2 of the 3 filters become false; execute at next candle open
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from backtest.base import BacktestStrategy
from indicators.toolkit import (
    DEFAULT_RS_BENCHMARK,
    SUPPORTED_RS_BENCHMARKS,
    IndicatorToolkit,
    normalize_benchmark_symbol,
)
from screener.base import ParamSpec


def compute_confirmed_swing_high_resistance(
    candles: List[Dict[str, Any]],
    *,
    left_bars: int = 10,
    right_bars: int = 3,
) -> List[Optional[float]]:
    """
    Strictly causal (zero-lookahead) horizontal resistance from confirmed swing highs.

    A candle at index `p` is a confirmed swing high when:
        high[p] > high[j]  for all j in [p - left_bars, p - 1]
        high[p] > high[j]  for all j in [p + 1, p + right_bars]

    The pivot becomes available only at index `t = p + right_bars` after all
    `right_bars` candles to the right have closed. Because `high[p] > high[t]`
    on the confirmation bar itself, any breakout (`close[t] > resistance`) can
    only occur on a subsequent bar strictly excluding the breakout candle from
    the resistance calculation.
    """
    n = len(candles)
    lb = max(1, int(left_bars))
    rb = max(1, int(right_bars))
    out: List[Optional[float]] = [None] * n
    if n <= lb + rb:
        return out

    highs = [float(c["high"]) for c in candles]
    latest_confirmed: Optional[float] = None

    for t in range(n):
        p = t - rb
        if p >= lb and p < t:
            ph = highs[p]
            is_pivot = True
            for j in range(p - lb, p):
                if highs[j] >= ph:
                    is_pivot = False
                    break
            if is_pivot:
                for j in range(p + 1, p + rb + 1):
                    if highs[j] >= ph:
                        is_pivot = False
                        break
            if is_pivot:
                latest_confirmed = ph
        out[t] = latest_confirmed
    return out


class RSSupertrendRSIHorizontalBreakout2Strategy(BacktestStrategy):
    id = "rs_supertrend_rsi_horizontal_breakout_2"
    name = "RS_Supertrend_RSI_Horizontal_Breakout_2"
    description = (
        "Long-only, single-position next-bar-open breakout strategy: requires RS(55) > 0 vs benchmark "
        "(default NIFTY 50), Wilder RSI(14) > 50, and bullish Supertrend(10, HL2, 3). Freezes the most "
        "recent confirmed 10/3 swing-high resistance when all 3 filters first become valid (unfreezing if "
        "any filter fails before breakout), enters whenever a candle closes above frozen resistance "
        "(including bars already above frozen resistance), and exits when any 2 of the 3 filters fail."
    )
    params = [
        ParamSpec("rs_period", "RS Period (N)", "int", 55, min_val=5, max_val=252, step=1),
        ParamSpec(
            "benchmark_symbol",
            "Benchmark Asset",
            "str",
            DEFAULT_RS_BENCHMARK,
            description="Benchmark index or asset symbol (default NIFTY 50; e.g. NIFTY 500, NIFTY BANK, NIFTY F&O, or any custom symbol).",
        ),
        ParamSpec("rs_threshold", "RS Minimum (>)", "float", 0.0, min_val=-50.0, max_val=100.0, step=0.5),
        ParamSpec("rsi_period", "RSI Period", "int", 14, min_val=2, max_val=100, step=1),
        ParamSpec("rsi_threshold", "RSI Minimum (>)", "float", 50.0, min_val=10.0, max_val=90.0, step=1.0),
        ParamSpec("supertrend_period", "Supertrend ATR Period", "int", 10, min_val=3, max_val=50, step=1),
        ParamSpec("supertrend_multiplier", "Supertrend Multiplier", "float", 3.0, min_val=1.0, max_val=8.0, step=0.5),
        ParamSpec("pivot_left", "Swing High Left Bars", "int", 10, min_val=2, max_val=50, step=1),
        ParamSpec("pivot_right", "Swing High Right Bars", "int", 3, min_val=1, max_val=20, step=1),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._entries: List[bool] = []
        self._exits: List[bool] = []
        self._indicator_series: Dict[str, List[Optional[float]]] = {}

    def required_bars(self, params: Dict[str, Any]) -> int:
        rs_p = max(5, int(params.get("rs_period", 55)))
        rsi_p = max(2, int(params.get("rsi_period", 14)))
        st_p = max(3, int(params.get("supertrend_period", 10)))
        piv_l = max(2, int(params.get("pivot_left", 10)))
        piv_r = max(1, int(params.get("pivot_right", 3)))
        return max(rs_p + 1, rsi_p * 5, st_p * 5, piv_l + piv_r + 1)

    def default_strategy_config(self) -> Dict[str, Any]:
        return {
            "side": "BUY",
            "timeframe": "1day",
            "segment": "equity_delivery",
            "max_open_positions": 1,
            "stop_loss_pct": 0.0,
            "take_profit_pct": 0.0,
            "trailing_sl_pct": 0.0,
        }

    def prepare(
        self,
        candles: List[Dict[str, Any]],
        params: Dict[str, Any],
        toolkit: IndicatorToolkit,
    ) -> None:
        n = len(candles)
        rs_period = max(2, int(params.get("rs_period", 55)))
        bench = normalize_benchmark_symbol(params.get("benchmark_symbol", DEFAULT_RS_BENCHMARK))
        rs_thresh = float(params.get("rs_threshold", 0.0))
        rsi_period = max(2, int(params.get("rsi_period", 14)))
        rsi_thresh = float(params.get("rsi_threshold", 50.0))
        st_period = max(2, int(params.get("supertrend_period", 10)))
        st_mult = float(params.get("supertrend_multiplier", 3.0))
        piv_left = max(1, int(params.get("pivot_left", 10)))
        piv_right = max(1, int(params.get("pivot_right", 3)))

        rs_vals = toolkit.rs(period=rs_period, benchmark=bench)
        rsi_vals = toolkit.rsi(period=rsi_period)
        st_dirs, st_stops = toolkit.supertrend(period=st_period, multiplier=st_mult)
        confirmed_pivots = compute_confirmed_swing_high_resistance(
            candles,
            left_bars=piv_left,
            right_bars=piv_right,
        )

        entries: List[bool] = [False] * n
        exits: List[bool] = [False] * n
        frozen_series: List[Optional[float]] = [None] * n
        filter_pass_count: List[Optional[float]] = [None] * n

        frozen_resistance: Optional[float] = None
        closes = toolkit.closes

        for i in range(n):
            rs_v = rs_vals[i]
            rsi_v = rsi_vals[i]
            st_d = st_dirs[i]

            if rs_v is None or rsi_v is None or st_d == 0:
                frozen_resistance = None
                continue

            f_rs = float(rs_v) > rs_thresh
            f_rsi = float(rsi_v) > rsi_thresh
            f_st = int(st_d) == 1

            passed = (1 if f_rs else 0) + (1 if f_rsi else 0) + (1 if f_st else 0)
            failed = 3 - passed
            filter_pass_count[i] = float(passed)
            all_valid = passed == 3

            if not all_valid:
                # Rule 3A: Unfreeze resistance immediately when any filter fails
                frozen_resistance = None
            else:
                # Freeze the most recent confirmed 10/3 swing high when all 3 filters first become valid
                if frozen_resistance is None and confirmed_pivots[i] is not None:
                    frozen_resistance = confirmed_pivots[i]

            frozen_series[i] = frozen_resistance

            # Entry: completed candle closes strictly above frozen resistance while all 3 filters stay valid
            # (triggers both on a fresh crossover and when already above frozen resistance)
            if (
                all_valid
                and frozen_resistance is not None
                and closes[i] > frozen_resistance
            ):
                entries[i] = True

            # Exit: any 2 of the 3 filters become false
            if failed >= 2:
                exits[i] = True

        self._entries = entries
        self._exits = exits
        self._indicator_series = {
            f"RS({rs_period},{bench})": rs_vals,
            f"RSI({rsi_period})": rsi_vals,
            f"Supertrend({st_period},{st_mult:g})": st_stops,
            f"Supertrend_Dir({st_period},{st_mult:g})": [float(d) if d != 0 else None for d in st_dirs],
            f"PivotResistance({piv_left}/{piv_right})": confirmed_pivots,
            "FrozenResistance": frozen_series,
            "ActiveFiltersPassed": filter_pass_count,
        }

    def signal_at(self, index: int, bar: Dict[str, Any]) -> Tuple[bool, bool]:
        if index < 0 or index >= len(self._entries):
            return False, False
        return self._entries[index], self._exits[index]

    def get_indicator_series(self) -> Dict[str, List[Optional[float]]]:
        return self._indicator_series


__all__ = [
    "RSSupertrendRSIHorizontalBreakout2Strategy",
    "compute_confirmed_swing_high_resistance",
]
