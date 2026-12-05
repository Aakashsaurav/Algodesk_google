"""
screener/screens/golden_cross.py
================================
Screen: SMA 50 > SMA 200 (Golden Cross indicator).
"""

from __future__ import annotations

from typing import Any, Dict, List

from indicators.toolkit import IndicatorToolkit
from screener.base import BaseScreen, ColumnSpec, ParamSpec, ScreenMatch


class GoldenCrossScreen(BaseScreen):
    id = "golden_cross"
    name = "Golden Cross (SMA Crossover)"
    description = (
        "Detects a bullish Golden Cross where Fast SMA crosses above Slow SMA within the last "
        "cross_within_bars candles (set cross_within_bars=0 to check bullish state Fast SMA > Slow SMA)."
    )
    category = "trend"
    min_bars = 210

    params = [
        ParamSpec("sma_fast", "Fast SMA Period", "int", 50, min_val=5, max_val=200, step=1),
        ParamSpec("sma_slow", "Slow SMA Period", "int", 200, min_val=20, max_val=500, step=1),
        ParamSpec(
            "cross_within_bars",
            "Cross Within Bars (0 = State)",
            "int",
            5,
            min_val=0,
            max_val=60,
            step=1,
            description="Require Fast SMA to cross above Slow SMA within the last N bars (0 = state Fast > Slow).",
        ),
    ]

    def lookback_bars(self, params: Dict[str, Any]) -> int:
        sma_f = int(params.get("sma_fast", 50))
        sma_s = int(params.get("sma_slow", 200))
        cwb = int(params.get("cross_within_bars", 5))
        return max(sma_f, sma_s) + max(65, cwb) + 10

    @staticmethod
    def _metric_keys(params: Dict[str, Any]) -> tuple[str, str]:
        sf = int(params.get("sma_fast", 50))
        ss = int(params.get("sma_slow", 200))
        fast_k = f"sma_{sf}"
        slow_k = f"sma_{ss}" if ss != sf else f"sma_slow_{ss}"
        return fast_k, slow_k

    def get_columns(self, params: Dict[str, Any]) -> List[ColumnSpec]:
        fast_k, slow_k = self._metric_keys(params)
        return [
            ColumnSpec(fast_k, f"SMA {int(params.get('sma_fast', 50))}", "price", 2),
            ColumnSpec(slow_k, f"SMA {int(params.get('sma_slow', 200))}", "price", 2),
            ColumnSpec("crossed_bars_ago", "Crossed Bars Ago", "number", 0),
        ]

    def evaluate(
        self,
        candles: List[Dict[str, Any]],
        params: Dict[str, Any],
        toolkit: IndicatorToolkit,
    ) -> ScreenMatch:
        sma_f_p = int(params["sma_fast"])
        sma_s_p = int(params["sma_slow"])
        cwb = int(params.get("cross_within_bars", 5))
        fast_k, slow_k = self._metric_keys(params)

        sma_f_s = toolkit.sma(sma_f_p)
        sma_s_s = toolkit.sma(sma_s_p)

        sma_f = sma_f_s[-1] if sma_f_s else None
        sma_s = sma_s_s[-1] if sma_s_s else None

        n = len(sma_f_s)
        crossed_bars_ago: int | None = None
        if n >= 2 and sma_f is not None and sma_s is not None and sma_f > sma_s:
            search_limit = min(n - 1, max(65, cwb))
            start_j = max(1, n - search_limit)
            for j in range(n - 1, start_j - 1, -1):
                pf, ps = sma_f_s[j - 1], sma_s_s[j - 1]
                cf, cs = sma_f_s[j], sma_s_s[j]
                if pf is not None and ps is not None and cf is not None and cs is not None:
                    if pf <= ps and cf > cs:
                        crossed_bars_ago = (n - 1) - j
                        break

        if cwb > 0:
            matched = bool(
                sma_f is not None
                and sma_s is not None
                and sma_f > sma_s
                and crossed_bars_ago is not None
                and crossed_bars_ago < cwb
            )
        else:
            matched = bool(sma_f is not None and sma_s is not None and sma_f > sma_s)

        tags = ["GOLDEN_CROSS"] if matched else ["NEUTRAL"]
        score = 50 if matched else 0

        return ScreenMatch(
            matched=matched,
            signal=tags[0],
            tags=tags,
            score=score,
            metrics={
                fast_k: round(sma_f, 2) if sma_f is not None else None,
                slow_k: round(sma_s, 2) if sma_s is not None else None,
                "crossed_bars_ago": crossed_bars_ago,
            },
        )
