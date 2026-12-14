"""Corporate-action adjustment logic, discontinuity guards, and ledger sync."""
from core.historical.adjustments.corporate_actions import (
    HistoricalAdjustmentsMixin,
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

__all__ = [
    "HistoricalAdjustmentsMixin",
    "UNADJUSTED_ACTION_RETURN_THRESHOLD",
    "VALID_ADJUSTMENT_MODES",
    "VALID_CORPORATE_ACTION_TYPES",
    "UnadjustedCorporateActionError",
    "_normalize_adjustment_mode",
    "apply_corporate_actions",
    "build_data_adjustment_summary",
    "compute_dataset_adjustment_hash",
    "default_adjustment_mode",
    "detect_unadjusted_corporate_actions",
    "enforce_corporate_action_guard",
]
