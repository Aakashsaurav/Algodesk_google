"""
indicators/base.py
==================
Base contract for drop-in custom indicator plugins in `indicators/custom/*.py`
(or co-authored in a single file alongside a `BaseScreen` and `BacktestStrategy`).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

from screener.base import ParamSpec


class BaseIndicator(ABC):
    """
    Base class for custom indicator plugins.

    A custom indicator declares:
      - `id`: unique snake_case identifier used via `toolkit.custom(id, **params)`
      - `name`, `description`, `category`: UI display metadata
      - `params`: list of `ParamSpec` definitions
      - `warmup(self, params) -> int`: minimum bars required to converge cleanly
      - `compute(self, candles, params) -> Dict[str, List[Optional[float]]]`:
          returns one or more named output series, each with exact length
          `len(candles)` and `None` only during leading warm-up bars.
    """

    id: str = "custom_indicator"
    name: str = "Custom Indicator"
    description: str = ""
    category: str = "custom"
    params: List[ParamSpec] = []

    def resolve_params_with_warnings(
        self, overrides: Optional[Dict[str, Any]] = None
    ) -> tuple[Dict[str, Any], List[str]]:
        raw = dict(overrides or {})
        resolved: Dict[str, Any] = {}
        warnings: List[str] = []
        for spec in self.params:
            val, warn = spec.coerce_with_warning(raw.get(spec.name, spec.default))
            resolved[spec.name] = val
            if warn:
                warnings.append(warn)
        return resolved, warnings

    def resolve_params(self, overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        resolved, _ = self.resolve_params_with_warnings(overrides)
        return resolved

    @abstractmethod
    def warmup(self, params: Dict[str, Any]) -> int:
        """Return the minimum number of historical bars needed for output convergence."""

    @abstractmethod
    def compute(
        self,
        candles: List[Dict[str, Any]],
        params: Dict[str, Any],
    ) -> Dict[str, List[Optional[float]]]:
        """Compute named indicator series matching `len(candles)`."""

    def metadata(self) -> Dict[str, Any]:
        default_params = self.resolve_params(None)
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "category": self.category,
            "warmup": int(self.warmup(default_params)),
            "params": [p.to_dict() for p in self.params],
        }


__all__ = ["BaseIndicator", "ParamSpec"]
