"""
backtest/strategies/range_breakout_volume_surge.py
==================================================
Drop-in Bidirectional Strategy: Range Breakout (Volume Surge).

Shares the exact breakout formula as `RangeBreakoutScreen`:
  Volume > vol_multiplier * SMA(Volume, vol_sma_period)
  AND (
      Close > Max(prior high_range_period Highs, excluding current bar)  -> BUY (LONG)
      OR
      Close < Min(prior low_range_period Lows, excluding current bar)    -> SELL (SHORT)
  )

Execution & Risk Defaults (all configurable via UI / API):
- Directionality: LONG on all timeframes; SHORT on intraday timeframes (< 1 day).
- Entry fill: Next bar open after breakout candle closes.
- Position lock: Strictly 1 open position per stock; opposite breakouts ignored
  while a position is open (exits only via SL, Step-Trailing SL, TP, or 3:10 PM open bar).
- Risk management: SL 0.5%, TP 5.0%, Breakeven SL at +0.3% followed by +0.1% step trailing.
- Intraday exit: Square off at 15:10 IST open bar when timeframe < 1 day.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from backtest.base import BacktestStrategy
from indicators.toolkit import IndicatorToolkit, compute_sma_series
from screener.base import ParamSpec


class RangeBreakoutVolumeSurgeStrategy(BacktestStrategy):
    id = "range_breakout_volume_surge"
    name = "Range Breakout (Volume Surge)"
    description = (
        "Bidirectional volume-confirmed range breakout strategy: enters LONG on upside breakouts "
        "(all timeframes) and SHORT on downside breakdowns (intraday only) with 0.5% SL, 5% TP, "
        "+0.3% breakeven + 0.1% step-trailing SL, and 3:10 PM open-bar intraday square-off."
    )
    params = [
        ParamSpec(
            "vol_multiplier",
            "Volume Multiple (x Vol SMA)",
            "float",
            3.0,
            min_val=0.5,
            max_val=20.0,
            step=0.25,
            description="Require Volume > vol_multiplier × SMA(Volume, vol_sma_period).",
        ),
        ParamSpec(
            "vol_sma_period",
            "Volume SMA Period",
            "int",
            15,
            min_val=2,
            max_val=200,
            step=1,
            description="Lookback bars for Volume SMA baseline.",
        ),
        ParamSpec(
            "high_range_period",
            "Prior High Range Bars",
            "int",
            15,
            min_val=2,
            max_val=250,
            step=1,
            description="Number of prior completed bars for Max(High[-1..N]) long breakout level.",
        ),
        ParamSpec(
            "low_range_period",
            "Prior Low Range Bars",
            "int",
            15,
            min_val=2,
            max_val=250,
            step=1,
            description="Number of prior completed bars for Min(Low[-1..N]) short breakdown level.",
        ),
        ParamSpec(
            "direction",
            "Breakout Direction",
            "str",
            "both",
            description="Trade 'both' (LONG all timeframes, SHORT intraday), 'bullish' (LONG only), or 'bearish' (SHORT only).",
            options=["both", "bullish", "bearish"],
        ),
    ]

    def __init__(self) -> None:
        self._closes: List[float] = []
        self._volumes: List[float] = []
        self._vol_sma: List[Optional[float]] = []
        self._range_high: List[Optional[float]] = []
        self._range_low: List[Optional[float]] = []
        self._vol_mult: float = 3.0
        self._v_p: int = 15
        self._hi_p: int = 15
        self._lo_p: int = 15
        self._direction: str = "both"

    def default_strategy_config(self) -> Dict[str, Any]:
        return {
            "timeframe": "5minute",
            "side": "BOTH",
            "short_intraday_only": True,
            "allocation_mode": "fixed_capital",
            "capital_per_trade": 100000.0,
            "max_open_positions": 5,
            "stop_loss_pct": 0.5,
            "take_profit_pct": 5.0,
            "trailing_sl_pct": 0.0,
            "trail_trigger_pct": 0.3,
            "trail_step_pct": 0.1,
            "intraday_square_off_time": "15:10",
            "segment": "equity_intraday",
            "holding_type": "MIS",
            "evaluation_mode": "completed_bar",
        }

    def required_bars(self, params: Dict[str, Any]) -> int:
        v_p = int(params.get("vol_sma_period", 15))
        hi_p = int(params.get("high_range_period", 15))
        lo_p = int(params.get("low_range_period", 15))
        return max(20, v_p, hi_p, lo_p) + 2

    def prepare(
        self,
        candles: List[Dict[str, Any]],
        params: Dict[str, Any],
        toolkit: IndicatorToolkit,
    ) -> None:
        self._vol_mult = float(params.get("vol_multiplier", 3.0))
        self._v_p = max(2, int(params.get("vol_sma_period", 15)))
        self._hi_p = max(2, int(params.get("high_range_period", 15)))
        self._lo_p = max(2, int(params.get("low_range_period", 15)))
        raw_dir = str(params.get("direction") or "both").strip().lower()
        self._direction = raw_dir if raw_dir in {"both", "bullish", "bearish"} else "both"

        self._closes = [float(c) for c in toolkit.closes]
        self._volumes = [float(v) for v in toolkit.volumes]
        self._vol_sma = compute_sma_series(self._volumes, self._v_p)
        # Strictly prior N bars excluding current bar (High[-1..N] / Low[-1..N])
        self._range_high = toolkit.rolling_high(self._hi_p, include_current=False)
        self._range_low = toolkit.rolling_low(self._lo_p, include_current=False)

    def signal_direction_at(self, index: int, bar: Dict[str, Any]) -> Tuple[Optional[str], bool]:
        if index < 1 or index >= len(self._closes):
            return (None, False)
        vol_sma = self._vol_sma[index] if index < len(self._vol_sma) else None
        if vol_sma is None or vol_sma <= 0.0:
            return (None, False)
        cur_vol = self._volumes[index]
        if cur_vol <= self._vol_mult * vol_sma:
            return (None, False)

        close = self._closes[index]
        rh = self._range_high[index] if index < len(self._range_high) else None
        rl = self._range_low[index] if index < len(self._range_low) else None

        bull_break = rh is not None and close > rh
        bear_break = rl is not None and close < rl

        if bull_break and self._direction in {"both", "bullish"}:
            return ("BUY", False)
        if bear_break and self._direction in {"both", "bearish"}:
            return ("SELL", False)
        return (None, False)

    def signal_at(self, index: int, bar: Dict[str, Any]) -> Tuple[bool, bool]:
        sig_dir, exit_sig = self.signal_direction_at(index, bar)
        return (sig_dir is not None, exit_sig)

    def get_indicator_series(self) -> Dict[str, List[Optional[float]]]:
        # IndicatorToolkit.rolling_high/rolling_low already record RollingHigh(N) and RollingLow(N);
        # returning only VolSMA avoids duplicating identical breakout channel lines on the chart.
        return {
            f"VolSMA_{self._v_p}": self._vol_sma,
        }


__all__ = ["RangeBreakoutVolumeSurgeStrategy"]
