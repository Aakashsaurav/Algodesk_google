"""
indicators/custom/relative_strength.py
======================================
Drop-in Relative Strength (RS) indicator plugin comparing an asset's N-bar
return against a configurable benchmark (default: NIFTY 50):

    RS(N)_t = ((StockClose(t) / StockClose(t - N)) /
               (BenchClose(t) / BenchClose(t - N)) - 1) * 100
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from indicators.base import BaseIndicator, ParamSpec
from indicators.toolkit import (
    DEFAULT_RS_BENCHMARK,
    SUPPORTED_RS_BENCHMARKS,
    compute_relative_strength_series,
    normalize_benchmark_symbol,
)


class RelativeStrengthIndicator(BaseIndicator):
    id = "rs"
    name = "Relative Strength (RS vs Benchmark)"
    description = (
        "Measures N-bar relative outperformance (%) vs a benchmark asset "
        "(default NIFTY 50; replaceable with NIFTY 500, NIFTY BANK, or any symbol): "
        "((StockClose(t)/StockClose(t-N)) / (BenchClose(t)/BenchClose(t-N)) - 1) * 100."
    )
    category = "momentum"
    params = [
        ParamSpec("period", "RS Period (N)", "int", 55, min_val=2, max_val=252, step=1),
        ParamSpec(
            "benchmark",
            "Benchmark Symbol",
            "str",
            DEFAULT_RS_BENCHMARK,
            description="Benchmark index or asset symbol (e.g. NIFTY 50, NIFTY 500, NIFTY BANK, NIFTY F&O, or any ticker).",
        ),
    ]

    def warmup(self, params: Dict[str, Any]) -> int:
        return max(2, int(params.get("period", 55))) + 1

    def compute(
        self,
        candles: List[Dict[str, Any]],
        params: Dict[str, Any],
    ) -> Dict[str, List[Optional[float]]]:
        period = max(2, int(params.get("period", 55)))
        bench_candles = params.get("benchmark_candles")
        if bench_candles is None and candles and candles[0].get("benchmark_close") is None:
            # Optional read-only local cache lookup when invoked outside IndicatorToolkit
            try:
                from core.historical import historical_data_manager

                norm_bench = normalize_benchmark_symbol(params.get("benchmark"))
                first_date = str(candles[0].get("trade_date") or str(candles[0].get("ts_ist") or "")[:10]) or None
                last_date = str(candles[-1].get("trade_date") or str(candles[-1].get("ts_ist") or "")[:10]) or None
                tf = str(params.get("timeframe") or "1day")
                records = historical_data_manager.get_records(
                    symbol=norm_bench,
                    exchange=str(params.get("exchange") or "NSE"),
                    timeframe=tf,
                    from_date=first_date,
                    to_date=last_date,
                    view="full",
                )
                bench_candles = list(records.get("rows") or []) if isinstance(records, dict) else None
                if not bench_candles:
                    bench_candles = None
            except Exception:
                bench_candles = None

        series = compute_relative_strength_series(
            candles,
            benchmark_candles=bench_candles,
            period=period,
        )
        return {"rs": series}


__all__ = ["RelativeStrengthIndicator"]
