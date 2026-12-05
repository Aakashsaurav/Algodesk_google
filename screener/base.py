"""
screener/base.py
================
Base contracts and editable parameter specifications for drop-in `.py` screens.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

from indicators.toolkit import IndicatorToolkit


@dataclass(frozen=True)
class ParamSpec:
    """Declarative parameter schema rendered dynamically in the web UI."""

    name: str
    label: str
    type: str = "float"  # "int" | "float" | "bool" | "str"
    default: Any = 0
    min_val: Optional[float] = None
    max_val: Optional[float] = None
    step: Optional[float] = None
    description: str = ""
    options: Optional[List[str]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def coerce_with_warning(self, raw: Any) -> tuple[Any, Optional[str]]:
        if raw is None or raw == "":
            return self.default, None
        if self.type == "bool":
            if isinstance(raw, bool):
                return raw, None
            text = str(raw).strip().lower()
            return text in {"1", "true", "yes", "on"}, None
        if self.type == "int":
            orig = int(round(float(raw)))
            val = orig
            if self.min_val is not None:
                val = max(int(self.min_val), val)
            if self.max_val is not None:
                val = min(int(self.max_val), val)
            warn = None
            if val != orig:
                warn = (
                    f"Parameter '{self.name}' clamped from {orig} to {val} "
                    f"(allowed range: [{self.min_val}, {self.max_val}])."
                )
            return val, warn
        if self.type == "float":
            orig_f = float(raw)
            val_f = orig_f
            if self.min_val is not None:
                val_f = max(float(self.min_val), val_f)
            if self.max_val is not None:
                val_f = min(float(self.max_val), val_f)
            warn = None
            if val_f != orig_f:
                warn = (
                    f"Parameter '{self.name}' clamped from {orig_f} to {val_f} "
                    f"(allowed range: [{self.min_val}, {self.max_val}])."
                )
            return val_f, warn
        sval = str(raw).strip()
        if self.options:
            lower_map = {str(opt).strip().lower(): str(opt) for opt in self.options}
            matched_opt = lower_map.get(sval.lower())
            if matched_opt is not None:
                return matched_opt, None
            return (
                self.default,
                f"Parameter '{self.name}' value '{sval}' is not in allowed options {list(self.options)}; "
                f"using default '{self.default}'.",
            )
        return sval, None

    def coerce(self, raw: Any) -> Any:
        val, _ = self.coerce_with_warning(raw)
        return val


@dataclass(frozen=True)
class ColumnSpec:
    """Declarative result table column rendered dynamically per selected screen."""

    key: str
    label: str
    fmt: str = "number"  # "price" | "number" | "pct" | "signed_pct" | "ratio" | "badge" | "text"
    decimals: int = 2
    align: str = "right"  # "left" | "right"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ScreenMatch:
    """Structured evaluation result returned by a `BaseScreen` implementation."""

    matched: bool
    signal: str = "NEUTRAL"
    tags: List[str] = field(default_factory=list)
    score: int = 0
    metrics: Dict[str, Any] = field(default_factory=dict)


class BaseScreen(ABC):
    """
    Base class for all drop-in market screens in `screener/screens/*.py`.
    Any subclass placed in `screener/screens/` is automatically discovered and
    hot-reloaded on save without restarting the server.

    Custom screens should override `lookback_bars(self, params)` to declare the
    exact minimum number of historical bars required for all indicators used in
    `evaluate()` to stabilize (within 0.01 of full-history values).
    """

    id: str = "custom_screen"
    name: str = "Custom Screen"
    description: str = ""
    category: str = "technical"
    min_bars: int = 15
    supports_multi_timeframe: bool = False
    default_timeframes: List[str] = []
    multi_row: bool = False
    params: List[ParamSpec] = []
    columns: List[ColumnSpec] = []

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

    def lookback_bars(self, params: Dict[str, Any]) -> int:
        """
        Explicit warm-up bar count required for every indicator used by this
        screen to converge cleanly. Subclasses should override this method
        explicitly instead of relying on parameter-name heuristics.
        """
        max_period = int(self.min_bars or 15)
        for spec in self.params:
            if spec.type == "int":
                name_l = spec.name.lower()
                if any(
                    tok in name_l
                    for tok in (
                        "period",
                        "ema",
                        "sma",
                        "rsi",
                        "atr",
                        "adx",
                        "window",
                        "len",
                        "high",
                        "low",
                        "lookback",
                        "span",
                        "fast",
                        "slow",
                        "bars",
                    )
                ) or name_l == "n":
                    val = int(params.get(spec.name, spec.default) or 0)
                    if val > max_period:
                        max_period = val
        # Recursive indicators (EMA, Wilder RSI/ATR/ADX) converge tightly after ~6x period warmup
        return max(int(self.min_bars or 15) + 30, max_period * 6 + 30)

    def required_bars(self, params: Dict[str, Any]) -> int:
        """
        Backward-compatible alias delegating to explicit `lookback_bars(params)`.
        """
        return self.lookback_bars(params)

    def get_columns(self, params: Dict[str, Any]) -> List[ColumnSpec]:
        """
        Return screen-specific indicator columns for the results table.
        If empty, ScreenerEngine auto-derives columns from `ScreenMatch.metrics`.
        """
        return list(self.columns)

    def metadata(self) -> Dict[str, Any]:
        default_params = self.resolve_params(None)
        lb = max(int(self.lookback_bars(default_params)), int(self.required_bars(default_params)))
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "category": self.category,
            "min_bars": self.min_bars,
            "lookback_bars": lb,
            "required_bars": lb,
            "supports_multi_timeframe": bool(self.supports_multi_timeframe),
            "default_timeframes": list(self.default_timeframes),
            "multi_row": bool(self.multi_row),
            "params": [p.to_dict() for p in self.params],
            "columns": [c.to_dict() for c in self.get_columns(default_params)],
        }

    @abstractmethod
    def evaluate(
        self,
        candles: List[Dict[str, Any]],
        params: Dict[str, Any],
        toolkit: IndicatorToolkit,
    ) -> ScreenMatch:
        """Evaluate OHLCV bars (already sliced <= as_of_date) and return ScreenMatch."""


__all__ = ["BaseScreen", "ColumnSpec", "ParamSpec", "ScreenMatch"]
