"""
backtest/base.py
================
Canonical backtest & live-compatible strategy base class with
`IndicatorToolkit` & editable `ParamSpec`.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple

from indicators.toolkit import IndicatorToolkit
from screener.base import ParamSpec


class BacktestStrategy(ABC):
    """
    Base class for drop-in strategies in `backtest/strategies/*.py`.
    Offers O(N) pre-computation in `prepare()` and per-bar `(enter, exit)` signals.
    """

    id: str = "custom_strategy"
    name: str = "Custom Strategy"
    description: str = ""
    params: List[ParamSpec] = []

    def resolve_params(self, overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        resolved, _ = self.resolve_params_with_warnings(overrides)
        return resolved

    def resolve_params_with_warnings(
        self, overrides: Optional[Dict[str, Any]] = None
    ) -> Tuple[Dict[str, Any], List[str]]:
        raw = dict(overrides or {})
        resolved: Dict[str, Any] = {}
        warnings: List[str] = []
        for spec in self.params:
            val = raw.get(spec.name, spec.default)
            if hasattr(spec, "coerce_with_warning"):
                coerced, warn = spec.coerce_with_warning(val)
                resolved[spec.name] = coerced
                if warn:
                    warnings.append(warn)
            else:
                resolved[spec.name] = spec.coerce(val)
        return resolved, warnings

    def required_bars(self, params: Dict[str, Any]) -> int:
        """Minimum number of bars required before signals can be generated."""
        return 0

    def default_strategy_config(self) -> Dict[str, Any]:
        """Optional strategy-specific default execution/risk configuration for UI presets."""
        return {}

    def metadata(self) -> Dict[str, Any]:
        meta: Dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "params": [p.to_dict() for p in self.params],
        }
        defaults = self.default_strategy_config()
        if defaults:
            meta["default_config"] = defaults
        return meta

    @abstractmethod
    def prepare(
        self,
        candles: List[Dict[str, Any]],
        params: Dict[str, Any],
        toolkit: IndicatorToolkit,
    ) -> None:
        """Pre-compute O(N) indicator series once before iterating bars."""

    @abstractmethod
    def signal_at(self, index: int, bar: Dict[str, Any]) -> Tuple[bool, bool]:
        """Return `(enter_long, exit_long)` booleans at bar `index`."""

    def signal_direction_at(self, index: int, bar: Dict[str, Any]) -> Tuple[Optional[str], bool]:
        """
        Return `(entry_direction, exit_signal)` at bar `index`, where
        `entry_direction` is `"BUY"`, `"SELL"`, or `None`.
        Default delegates to `signal_at` for backwards compatibility.
        """
        enter, exit_sig = self.signal_at(index, bar)
        return ("BUY" if enter else None, bool(exit_sig))

    def get_indicator_series(self) -> Dict[str, List[Optional[float]]]:
        """Optional map of indicator name -> per-bar series used by the strategy."""
        return {}


__all__ = ["BacktestStrategy"]
