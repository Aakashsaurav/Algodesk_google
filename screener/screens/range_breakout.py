"""
screener/screens/range_breakout.py
==================================
Drop-in Screen: Bidirectional Volume-Confirmed Range Breakout.

Default formula (all periods, volume multiple, direction, and timeframe configurable):
  Volume > vol_multiplier * SMA(Volume, vol_sma_period)
  AND (
      Close > Max(prior high_range_period Highs, excluding current bar)
      OR
      Close < Min(prior low_range_period Lows, excluding current bar)
  )
"""

from __future__ import annotations

from typing import Any, Dict, List

from indicators.toolkit import IndicatorToolkit, compute_sma_series
from screener.base import BaseScreen, ColumnSpec, ParamSpec, ScreenMatch


class RangeBreakoutScreen(BaseScreen):
    id = "range_breakout"
    name = "Range Breakout (Volume Surge)"
    description = (
        "Detects volume-backed range breakouts where Volume > Multiple × SMA(Volume, N) "
        "and Close breaks above prior N-bar High or below prior N-bar Low (timeframe & multiples variable)."
    )
    category = "breakout"
    min_bars = 20
    default_timeframes = ["5minute"]

    params = [
        ParamSpec(
            "vol_multiplier",
            "Volume Multiple (x Vol SMA)",
            "float",
            3.0,
            min_val=0.5,
            max_val=20.0,
            step=0.25,
            description="Require current bar volume > vol_multiplier × SMA(Volume, vol_sma_period).",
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
            description="Number of prior completed bars for Max(High[-1..N]) breakout level.",
        ),
        ParamSpec(
            "low_range_period",
            "Prior Low Range Bars",
            "int",
            15,
            min_val=2,
            max_val=250,
            step=1,
            description="Number of prior completed bars for Min(Low[-1..N]) breakdown level.",
        ),
        ParamSpec(
            "direction",
            "Breakout Direction",
            "str",
            "both",
            description="Match upward breakouts ('bullish'), downward breakdowns ('bearish'), or either ('both').",
            options=["both", "bullish", "bearish"],
        ),
    ]

    def lookback_bars(self, params: Dict[str, Any]) -> int:
        v_p = int(params.get("vol_sma_period", 15))
        hi_p = int(params.get("high_range_period", 15))
        lo_p = int(params.get("low_range_period", 15))
        return max(self.min_bars, v_p, hi_p, lo_p) + 5

    @staticmethod
    def _metric_keys(params: Dict[str, Any]) -> tuple[str, str, str, str]:
        v_p = int(params.get("vol_sma_period", 15))
        hi_p = int(params.get("high_range_period", 15))
        lo_p = int(params.get("low_range_period", 15))
        return (
            f"vol_sma_{v_p}",
            f"vol_ratio_{v_p}",
            f"range_high_{hi_p}",
            f"range_low_{lo_p}",
        )

    def get_columns(self, params: Dict[str, Any]) -> List[ColumnSpec]:
        v_p = int(params.get("vol_sma_period", 15))
        hi_p = int(params.get("high_range_period", 15))
        lo_p = int(params.get("low_range_period", 15))
        vol_sma_k, vol_ratio_k, hi_k, lo_k = self._metric_keys(params)
        return [
            ColumnSpec("breakout_dir", "Breakout", "badge", 0, "left"),
            ColumnSpec(vol_ratio_k, f"Vol / SMA({v_p})", "ratio", 2),
            ColumnSpec(vol_sma_k, f"Vol SMA ({v_p})", "number", 0),
            ColumnSpec(hi_k, f"Range High ({hi_p})", "price", 2),
            ColumnSpec(lo_k, f"Range Low ({lo_p})", "price", 2),
            ColumnSpec("breakout_pct", "Breakout %", "signed_pct", 2),
        ]

    def evaluate(
        self,
        candles: List[Dict[str, Any]],
        params: Dict[str, Any],
        toolkit: IndicatorToolkit,
    ) -> ScreenMatch:
        vol_mult = float(params["vol_multiplier"])
        v_p = int(params["vol_sma_period"])
        hi_p = int(params["high_range_period"])
        lo_p = int(params["low_range_period"])
        direction = str(params.get("direction") or "both").strip().lower()
        if direction not in {"both", "bullish", "bearish"}:
            direction = "both"

        vol_sma_k, vol_ratio_k, hi_k, lo_k = self._metric_keys(params)

        volumes = toolkit.volumes
        closes = toolkit.closes
        last_close = float(closes[-1])
        last_vol = float(volumes[-1])

        vol_sma_series = compute_sma_series(volumes, v_p)
        vol_sma = vol_sma_series[-1] if vol_sma_series else None
        vol_ratio = (last_vol / vol_sma) if (vol_sma is not None and vol_sma > 0.0) else None

        # Strictly prior N bars excluding the current candle (High[-1..N] / Low[-1..N])
        range_high = toolkit.rolling_high(hi_p, include_current=False)[-1]
        range_low = toolkit.rolling_low(lo_p, include_current=False)[-1]

        vol_ok = bool(vol_sma is not None and vol_sma > 0.0 and last_vol > vol_mult * vol_sma)
        bull_break = bool(range_high is not None and last_close > range_high)
        bear_break = bool(range_low is not None and last_close < range_low)

        if direction == "bullish":
            price_ok = bull_break
        elif direction == "bearish":
            price_ok = bear_break
        else:
            price_ok = bull_break or bear_break

        matched = bool(vol_ok and price_ok)

        breakout_pct: float | None = None
        if bull_break and range_high and range_high > 0:
            breakout_pct = ((last_close - range_high) / range_high) * 100.0
        elif bear_break and range_low and range_low > 0:
            breakout_pct = ((last_close - range_low) / range_low) * 100.0
        elif range_high is not None and range_low is not None and range_high > 0 and range_low > 0:
            dist_hi = ((last_close - range_high) / range_high) * 100.0
            dist_lo = ((last_close - range_low) / range_low) * 100.0
            breakout_pct = dist_hi if abs(dist_hi) <= abs(dist_lo) else dist_lo

        if bull_break:
            breakout_dir = "BULL"
        elif bear_break:
            breakout_dir = "BEAR"
        else:
            breakout_dir = "INSIDE"

        tags: List[str] = []
        score = 0
        if matched:
            if bull_break:
                tags.append("RANGE_BREAKOUT_UP")
            else:
                tags.append("RANGE_BREAKDOWN_DOWN")
            tags.append("VOL_SURGE")
            ratio_bonus = min(35, int(round((vol_ratio or vol_mult) * 6.0)))
            mag_bonus = min(25, int(round(abs(breakout_pct or 0.0) * 10.0)))
            score = min(100, 40 + ratio_bonus + mag_bonus)
        else:
            tags.append("NEUTRAL")

        return ScreenMatch(
            matched=matched,
            signal=tags[0],
            tags=tags,
            score=score,
            metrics={
                "breakout_dir": breakout_dir,
                vol_ratio_k: round(vol_ratio, 2) if vol_ratio is not None else None,
                vol_sma_k: round(vol_sma, 0) if vol_sma is not None else None,
                hi_k: round(range_high, 2) if range_high is not None else None,
                lo_k: round(range_low, 2) if range_low is not None else None,
                "breakout_pct": round(breakout_pct, 2) if breakout_pct is not None else None,
                "vol_threshold_mult": round(vol_mult, 2),
            },
        )
