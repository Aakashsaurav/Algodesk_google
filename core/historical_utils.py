"""
core/historical_utils.py
------------------------
Backwards-compatible re-export shim for pure historical helpers now hosted in
`core.historical.quality`, `core.historical.adjustments`, and `core.historical.storage`.
"""

from __future__ import annotations

from core.historical.adjustments import (
    UNADJUSTED_ACTION_RETURN_THRESHOLD,
    VALID_ADJUSTMENT_MODES,
    VALID_CORPORATE_ACTION_TYPES,
    UnadjustedCorporateActionError,
    _normalize_adjustment_mode,
    apply_corporate_actions,
    build_data_adjustment_summary,
    compute_dataset_adjustment_hash,
    default_adjustment_mode,
    detect_unadjusted_corporate_actions,
    enforce_corporate_action_guard,
)
from core.historical.quality import (
    VALID_TIMEFRAMES,
    _TIMEFRAME_ALIASES,
    _TIMEFRAME_PATTERN,
    _YAHOO_SYMBOL_OVERRIDES,
    _is_fno_contract,
    _normalize_symbol,
    _parse_iso_date,
    _split_chunk,
    compute_data_quality_score,
    compute_missing_date_ranges,
    normalize_timeframe,
    parse_timeframe,
    resample_ohlcv_rows,
    resolve_base_timeframe,
)
from core.historical.storage import _month_keys_in_range

__all__ = [
    "UNADJUSTED_ACTION_RETURN_THRESHOLD",
    "UnadjustedCorporateActionError",
    "VALID_ADJUSTMENT_MODES",
    "VALID_CORPORATE_ACTION_TYPES",
    "VALID_TIMEFRAMES",
    "_TIMEFRAME_ALIASES",
    "_TIMEFRAME_PATTERN",
    "_YAHOO_SYMBOL_OVERRIDES",
    "_is_fno_contract",
    "_month_keys_in_range",
    "_normalize_adjustment_mode",
    "_normalize_symbol",
    "_parse_iso_date",
    "_split_chunk",
    "apply_corporate_actions",
    "build_data_adjustment_summary",
    "compute_data_quality_score",
    "compute_dataset_adjustment_hash",
    "compute_missing_date_ranges",
    "default_adjustment_mode",
    "detect_unadjusted_corporate_actions",
    "enforce_corporate_action_guard",
    "normalize_timeframe",
    "parse_timeframe",
    "resample_ohlcv_rows",
    "resolve_base_timeframe",
]
