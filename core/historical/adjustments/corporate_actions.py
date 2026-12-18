"""
core/historical/adjustments/corporate_actions.py
================================================
Corporate-action adjustment math (splits, bonuses, dividends), discontinuity
guardrails, and HistoricalAdjustmentsMixin (SQLite ledger + NSE/Yahoo sync).
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from config import IST_TZ
from core.historical.quality.checks import (
    _YAHOO_SYMBOL_OVERRIDES,
    _is_fno_contract,
    _normalize_symbol,
    _parse_iso_date,
)

logger = logging.getLogger(__name__)

VALID_ADJUSTMENT_MODES = ("raw", "split_adjusted", "total_return")
VALID_CORPORATE_ACTION_TYPES = ("split", "bonus", "dividend", "rights", "demerger", "other")
UNADJUSTED_ACTION_RETURN_THRESHOLD = 0.20  # 20% single-bar move guard (N-03 / C-04)

class UnadjustedCorporateActionError(ValueError):
    """
    Raised when an equity backtest or screener runs in an adjusted mode
    (`split_adjusted` or `total_return`) and detects a single-bar price
    discontinuity (>20% |return| or inverse volume×price discontinuity)
    without a recorded corporate action covering that ex-date.
    """

    def __init__(
        self,
        message: str,
        *,
        symbol: str = "",
        exchange: str = "NSE",
        adjustment_mode: str = "split_adjusted",
        discontinuities: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        super().__init__(message)
        self.symbol = symbol
        self.exchange = exchange
        self.adjustment_mode = adjustment_mode
        self.discontinuities = list(discontinuities or [])

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": False,
            "error_code": "UNADJUSTED_CORPORATE_ACTION",
            "symbol": self.symbol,
            "exchange": self.exchange,
            "adjustment_mode": self.adjustment_mode,
            "discontinuities": list(self.discontinuities),
        }


def _normalize_adjustment_mode(raw: Optional[str]) -> str:
    mode = (raw or "raw").strip().lower()
    if mode in {"split_adjusted", "adjusted", "adj", "split"}:
        return "split_adjusted"
    if mode in {"total_return", "dividend_adjusted", "div_adjusted", "tr"}:
        return "total_return"
    return "raw"


def default_adjustment_mode(
    symbol: str,
    exchange: str = "NSE",
    timeframe: str = "1day",
    instrument_type: Optional[str] = None,
) -> str:
    """
    Return the canonical default price adjustment mode:
      - `split_adjusted` for NSE/BSE cash equities (all timeframes) so splits and
        bonuses never masquerade as crashes in equity backtests or screens.
      - `raw` for F&O derivatives, indices, and non-cash contracts.
    """
    clean_sym = _normalize_symbol(symbol)
    clean_exch = (exchange or "NSE").strip().upper()
    index_symbols = {
        "NIFTY",
        "NIFTY50",
        "NIFTY 50",
        "NIFTYBANK",
        "BANKNIFTY",
        "NIFTY BANK",
        "FINNIFTY",
        "MIDCPNIFTY",
        "INDIAVIX",
        "SENSEX",
    }
    is_cash_equity = (
        bool(clean_sym)
        and clean_exch in {"NSE", "BSE"}
        and not _is_fno_contract(clean_sym, clean_exch, instrument_type)
        and clean_sym not in _YAHOO_SYMBOL_OVERRIDES
        and clean_sym not in index_symbols
        and not clean_sym.startswith("^")
    )
    return "split_adjusted" if is_cash_equity else "raw"


def _action_metadata(act: Dict[str, Any]) -> Dict[str, Any]:
    """Merge top-level action attributes with optional parsed `metadata`/`metadata_json`."""
    meta: Dict[str, Any] = {}
    raw_json = act.get("metadata_json")
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                meta.update(parsed)
        except Exception:
            pass
    raw_meta = act.get("metadata")
    if isinstance(raw_meta, dict):
        meta.update(raw_meta)
    for k in (
        "subscription_price",
        "rights_ratio",
        "entitlement_ratio",
        "new_shares",
        "existing_shares",
        "demerged_value",
        "spin_off_value",
        "retained_pct",
        "post_demerger_market_value_ratio",
        "cost_of_acquisition_pct",
        "explicit_adjustment_factor",
    ):
        if act.get(k) not in (None, ""):
            meta[k] = act.get(k)
    return meta


def _parse_optional_float(val: Any) -> Optional[float]:
    if val in (None, ""):
        return None
    try:
        f = float(val)
        return f if f == f else None  # reject NaN
    except (TypeError, ValueError):
        return None


def _has_verified_explicit_factor(act: Dict[str, Any], meta: Dict[str, Any]) -> Optional[float]:
    """
    Return an explicit adjustment_factor strictly in (0, 1) only when it was
    explicitly supplied rather than blindly derived as `1 / split_ratio`.
    """
    adj_f = _parse_optional_float(act.get("adjustment_factor"))
    if adj_f is None or not (0.0 < adj_f < 1.0):
        return None
    if bool(meta.get("explicit_adjustment_factor")):
        return adj_f
    ratio = _parse_optional_float(act.get("ratio"))
    if ratio is None or abs(ratio - 1.0) < 1e-9:
        return adj_f
    # Reject factors that look like a blind `1 / ratio` split conversion
    if abs(adj_f - (1.0 / ratio)) > 1e-5:
        return adj_f
    return None


def _prev_close_before(ordered: List[Dict[str, Any]], ex_date: str) -> float:
    prev_close = 0.0
    for r in ordered:
        td = str(r.get("trade_date") or r.get("ts_ist") or r.get("date") or "")[:10]
        if td and td < ex_date:
            prev_close = float(r["close"])
    return prev_close


def _action_has_effective_adjustment(act: Dict[str, Any]) -> bool:
    act_type = str(act.get("action_type") or "").strip().lower()
    ratio = _parse_optional_float(act.get("ratio")) or 1.0
    if act_type in {"split", "bonus"}:
        return ratio > 0 and abs(ratio - 1.0) > 1e-6
    meta = _action_metadata(act)
    if act_type == "rights":
        if _parse_optional_float(meta.get("subscription_price")) is not None:
            return True
        return _has_verified_explicit_factor(act, meta) is not None
    if act_type == "demerger":
        if _parse_optional_float(meta.get("retained_pct") or meta.get("post_demerger_market_value_ratio")) is not None:
            return True
        if _parse_optional_float(meta.get("demerged_value") or meta.get("spin_off_value")) is not None:
            return True
        return _has_verified_explicit_factor(act, meta) is not None
    return False


def apply_corporate_actions(
    rows: List[Dict[str, Any]],
    actions: List[Dict[str, Any]],
    adjustment_mode: str = "split_adjusted",
) -> List[Dict[str, Any]]:
    """
    Apply backward-looking corporate action adjustments to chronological OHLCV bars.

    Action-specific formulas (H-01 / H-02):
    - `split` / `bonus`: divide pre-ex OHLC by `ratio`, multiply volume by `ratio`.
    - `rights`: compute Theoretical Ex-Rights Price (TERP) from `subscription_price`
      and entitlement ratio (`rights_ratio` / `entitlement_ratio` or
      `new_shares`/`existing_shares`), or apply an explicitly verified
      `adjustment_factor` in `(0, 1)`. Scales pre-ex OHLC by `factor` and scales
      historical volume by `1 / factor` to preserve pre-ex notional turnover (`price * volume`)
      continuity rather than attempting to restate post-rights issued share counts.
      Rejects underspecified rights records (never applies raw split-ratio scaling).
    - `demerger`: apply market-price adjustment from economic `retained_pct`
      (`post_demerger_market_value_ratio`), `demerged_value` (`spin_off_value`), or an
      explicitly verified `adjustment_factor` in `(0, 1)`. Rejects tax/book-basis-only
      `cost_of_acquisition_pct` (Section 49(2C) cost allocation != market price retention)
      and underspecified demerger records. Scales pre-ex OHLC by `factor` and NEVER scales volume.
    - `dividend`: applied only in `total_return` mode as
      `(prev_close - dividend_amount) / prev_close` without volume scaling.
    - Unsupported action types (e.g. `other` or unknown) raise `ValueError` in
      adjusted modes rather than silently mutating prices.

    Raw input rows are never mutated; callers always receive fresh dicts.
    """
    mode = _normalize_adjustment_mode(adjustment_mode)
    if mode == "raw" or not rows or not actions:
        return [dict(r) for r in rows]

    ordered = [
        dict(r)
        for r in sorted(
            rows,
            key=lambda r: str(r.get("ts_ist") or r.get("trade_date") or r.get("date") or ""),
        )
    ]
    sorted_actions = sorted(
        [a for a in actions if a.get("ex_date")],
        key=lambda a: str(a["ex_date"]),
        reverse=True,
    )

    for act in sorted_actions:
        ex_date = str(act.get("ex_date") or "")[:10]
        if not ex_date:
            continue
        has_pre_ex_bars = any(
            (td := str(r.get("trade_date") or r.get("ts_ist") or r.get("date") or "")[:10])
            and td < ex_date
            for r in ordered
        )
        if not has_pre_ex_bars:
            continue

        act_type = str(act.get("action_type") or "").strip().lower()
        meta = _action_metadata(act)

        if act_type in {"split", "bonus"}:
            ratio = _parse_optional_float(act.get("ratio"))
            if ratio is None or ratio <= 0:
                raise ValueError(
                    f"Corporate action '{act_type}' on {ex_date} requires a positive ratio (got {act.get('ratio')!r})."
                )
            if abs(ratio - 1.0) < 1e-9:
                continue
            price_factor = 1.0 / ratio
            vol_factor = ratio
        elif act_type == "rights":
            sub_px = _parse_optional_float(meta.get("subscription_price"))
            ent_ratio = _parse_optional_float(meta.get("rights_ratio"))
            if ent_ratio is None:
                ent_ratio = _parse_optional_float(meta.get("entitlement_ratio"))
            if ent_ratio is None:
                ns = _parse_optional_float(meta.get("new_shares"))
                es = _parse_optional_float(meta.get("existing_shares"))
                if ns is not None and es is not None and es > 0:
                    ent_ratio = ns / es

            explicit_factor = _has_verified_explicit_factor(act, meta)
            if sub_px is not None and ent_ratio is not None and ent_ratio > 0:
                if sub_px < 0:
                    raise ValueError(
                        f"Rights issue on {ex_date} has negative subscription_price ({sub_px})."
                    )
                prev_close = _prev_close_before(ordered, ex_date)
                if prev_close <= 0:
                    raise ValueError(
                        f"Cannot compute TERP for rights issue on {ex_date}: missing positive pre-ex close."
                    )
                if sub_px >= prev_close:
                    # Out-of-the-money rights issue has zero dilution; no adjustment.
                    continue
                terp = (prev_close + ent_ratio * sub_px) / (1.0 + ent_ratio)
                price_factor = terp / prev_close
                if not (0.0 < price_factor < 1.0):
                    raise ValueError(
                        f"Computed TERP price factor ({price_factor:.6f}) for rights issue on {ex_date} is out of (0, 1)."
                    )
                # Preserve approximate pre-ex notional turnover (adjusted_price * adjusted_volume == raw notional)
                vol_factor = 1.0 / price_factor
            elif explicit_factor is not None:
                price_factor = explicit_factor
                vol_factor = 1.0 / explicit_factor
            else:
                raise ValueError(
                    f"Rights issue on {ex_date} cannot be adjusted using split-ratio math. "
                    "Provide 'subscription_price' + 'rights_ratio' (for TERP calculation) "
                    "or an explicitly verified 'adjustment_factor' in (0, 1)."
                )
        elif act_type == "demerger":
            retained_pct = _parse_optional_float(meta.get("retained_pct"))
            mv_ratio = _parse_optional_float(meta.get("post_demerger_market_value_ratio"))
            tax_coa_pct = _parse_optional_float(meta.get("cost_of_acquisition_pct"))
            demerged_val = _parse_optional_float(
                meta.get("demerged_value") if meta.get("demerged_value") not in (None, "") else meta.get("spin_off_value")
            )
            explicit_factor = _has_verified_explicit_factor(act, meta)

            if retained_pct is not None:
                if not (0.0 < retained_pct < 100.0):
                    raise ValueError(
                        f"Demerger on {ex_date} requires retained_pct in (0, 100), got {retained_pct}."
                    )
                price_factor = retained_pct / 100.0
            elif mv_ratio is not None:
                if not (0.0 < mv_ratio < 1.0):
                    raise ValueError(
                        f"Demerger on {ex_date} requires post_demerger_market_value_ratio in (0, 1), got {mv_ratio}."
                    )
                price_factor = mv_ratio
            elif demerged_val is not None:
                prev_close = _prev_close_before(ordered, ex_date)
                if prev_close <= 0 or not (0.0 < demerged_val < prev_close):
                    raise ValueError(
                        f"Demerger on {ex_date} requires 0 < demerged_value < pre-ex close "
                        f"(got demerged_value={demerged_val}, prev_close={prev_close})."
                    )
                price_factor = (prev_close - demerged_val) / prev_close
            elif explicit_factor is not None:
                price_factor = explicit_factor
            elif tax_coa_pct is not None:
                raise ValueError(
                    f"Demerger on {ex_date} supplied only tax 'cost_of_acquisition_pct' ({tax_coa_pct}%), "
                    "which is statutory cost-basis apportionment and does not equal post-demerger market price "
                    "retention. Provide economic 'retained_pct', 'post_demerger_market_value_ratio', "
                    "'demerged_value', or an explicitly verified 'adjustment_factor' in (0, 1)."
                )
            else:
                raise ValueError(
                    f"Demerger on {ex_date} cannot be adjusted using split-ratio math. "
                    "Provide economic 'demerged_value', 'retained_pct' / 'post_demerger_market_value_ratio', "
                    "or an explicitly verified 'adjustment_factor' in (0, 1)."
                )
            # Parent share count does not multiply in a demerger -> NEVER scale volume.
            vol_factor = 1.0
        elif act_type == "dividend":
            if mode != "total_return":
                continue
            div_amt = float(act.get("dividend_amount") or act.get("cash_amount") or 0.0)
            if div_amt <= 0:
                continue
            prev_close = _prev_close_before(ordered, ex_date)
            if prev_close <= div_amt or prev_close <= 0:
                continue
            price_factor = max(0.01, (prev_close - div_amt) / prev_close)
            vol_factor = 1.0
        elif act_type == "other":
            ratio = _parse_optional_float(act.get("ratio"))
            adj_f = _parse_optional_float(act.get("adjustment_factor"))
            ratio_is_unity = ratio is None or abs(ratio - 1.0) < 1e-9
            factor_is_unity = adj_f is None or abs(adj_f - 1.0) < 1e-9
            if ratio_is_unity and factor_is_unity:
                # Informational non-price corporate event (e.g. AGM, book closure, buyback)
                continue
            raise ValueError(
                f"Unsupported corporate action type 'other' on {ex_date} "
                f"in '{mode}' mode; cannot apply automatic price adjustment."
            )
        else:
            raise ValueError(
                f"Unsupported corporate action type '{act_type or 'unknown'}' on {ex_date} "
                f"in '{mode}' mode; cannot apply automatic price adjustment."
            )

        for r in ordered:
            td = str(r.get("trade_date") or r.get("ts_ist") or r.get("date") or "")[:10]
            if td and td < ex_date:
                r["open"] = round(float(r["open"]) * price_factor, 4)
                r["high"] = round(float(r["high"]) * price_factor, 4)
                r["low"] = round(float(r["low"]) * price_factor, 4)
                r["close"] = round(float(r["close"]) * price_factor, 4)
                if abs(vol_factor - 1.0) > 1e-9:
                    r["volume"] = int(round(float(r.get("volume", 0) or 0) * vol_factor))
    return ordered


def _is_index_symbol(symbol: str, instrument_type: Optional[str] = None) -> bool:
    it = (instrument_type or "").strip().upper()
    if it in {"INDEX", "IND"}:
        return True
    raw = (symbol or "").strip().upper()
    if raw.startswith("^"):
        return True
    norm = _normalize_symbol(raw)
    return norm in {
        "NIFTY",
        "NIFTY 50",
        "NIFTY50",
        "NIFTY 500",
        "NIFTY500",
        "NIFTY NEXT 50",
        "NIFTYNEXT50",
        "BANKNIFTY",
        "NIFTY BANK",
        "NIFTYBANK",
        "NIFTY IT",
        "NIFTYIT",
        "FINNIFTY",
        "NIFTY FIN SERVICE",
        "MIDCPNIFTY",
        "NIFTY MIDCAP 100",
        "NIFTY SMALLCAP 100",
        "SENSEX",
        "BANKEX",
        "INDIAVIX",
    }


def detect_unadjusted_corporate_actions(
    rows: List[Dict[str, Any]],
    actions: Optional[List[Dict[str, Any]]] = None,
    *,
    adjustment_mode: str = "split_adjusted",
    symbol: str = "",
    exchange: str = "NSE",
    timeframe: str = "1day",
    instrument_type: Optional[str] = None,
    return_threshold: float = UNADJUSTED_ACTION_RETURN_THRESHOLD,
) -> Dict[str, Any]:
    """Runtime corporate-action discontinuity guard (N-03 / C-04 / I-21)."""
    ordered = sorted(
        rows or [],
        key=lambda r: str(r.get("ts_ist") or r.get("trade_date") or r.get("date") or ""),
    )
    mode = _normalize_adjustment_mode(adjustment_mode)
    if _is_fno_contract(symbol, exchange, instrument_type) or _is_index_symbol(symbol, instrument_type):
        return {
            "has_unadjusted_discontinuity": False,
            "discontinuities": [],
            "threshold_pct": round(return_threshold * 100.0, 2),
            "checked_bars": len(ordered),
            "adjustment_mode": mode,
            "timeframe": timeframe,
            "skipped_reason": "derivative_or_index",
        }
    recorded_dates: Set[date] = set()
    recorded_actions_by_date: List[Tuple[date, Dict[str, Any]]] = []
    for act in actions or []:
        ex_raw = str(act.get("ex_date") or "")[:10]
        if not ex_raw:
            continue
        if _action_has_effective_adjustment(act):
            try:
                ex_d = date.fromisoformat(ex_raw)
                recorded_dates.add(ex_d)
                recorded_actions_by_date.append((ex_d, act))
            except ValueError:
                pass

    def _matching_recorded_actions(bar_date_iso: str) -> List[Dict[str, Any]]:
        if not recorded_actions_by_date or not bar_date_iso:
            return []
        try:
            bd = date.fromisoformat(bar_date_iso[:10])
        except ValueError:
            return []
        return [act for rd, act in recorded_actions_by_date if abs((bd - rd).days) <= 1]

    def _has_recorded_action(bar_date_iso: str) -> bool:
        return bool(_matching_recorded_actions(bar_date_iso))

    discontinuities: List[Dict[str, Any]] = []
    prev_bar: Optional[Dict[str, Any]] = None
    for bar in ordered:
        c = float(bar.get("close", 0.0) or 0.0)
        v = float(bar.get("volume", 0.0) or 0.0)
        td = str(bar.get("trade_date") or bar.get("ts_ist") or bar.get("date") or "")[:10]
        if prev_bar is not None:
            pc = float(prev_bar.get("close", 0.0) or 0.0)
            pv = float(prev_bar.get("volume", 0.0) or 0.0)
            ptd = str(prev_bar.get("trade_date") or prev_bar.get("ts_ist") or prev_bar.get("date") or "")[:10]
            if pc > 0 and c > 0:
                ret = (c - pc) / pc
                abs_ret = abs(ret)
                price_ratio = c / pc
                vol_price_disc = False
                vol_ratio = (v / pv) if (pv > 0 and v > 0) else 0.0
                if pv > 0 and v > 0 and (price_ratio <= 0.85 or price_ratio >= 1.18):
                    turnover_ratio = price_ratio * vol_ratio
                    inverse_vol = (price_ratio < 1.0 and vol_ratio >= 1.18) or (price_ratio > 1.0 and vol_ratio <= 0.85)
                    if inverse_vol and (0.55 <= turnover_ratio <= 1.85):
                        vol_price_disc = True

                if abs_ret > return_threshold or vol_price_disc:
                    matched_actions = _matching_recorded_actions(td)
                    double_adj_reason: Optional[str] = None
                    if not matched_actions:
                        flag_it = True
                    elif mode in {"split_adjusted", "total_return"}:
                        flag_it = False
                        for m_act in matched_actions:
                            m_type = str(m_act.get("action_type") or "").strip().lower()
                            m_ratio = _parse_optional_float(m_act.get("ratio")) or 1.0
                            if m_type not in {"split", "bonus"} or m_ratio <= 1.05:
                                continue
                            # Double-adjustment: pre-ex was divided by ratio TWICE (or divided when already provider-adjusted)
                            if (
                                price_ratio >= max(1.35, 0.70 * m_ratio)
                                and abs(price_ratio - m_ratio) / m_ratio <= 0.30
                            ):
                                flag_it = True
                                double_adj_reason = (
                                    f"possible double-adjustment on {m_type} ({m_ratio:g}x): "
                                    f"price jumped {price_ratio:.2f}x ({ret * 100.0:+.2f}%)"
                                )
                                break
                            # Still-unadjusted crash despite recorded split/bonus
                            expected_unadj = 1.0 / m_ratio
                            if (
                                price_ratio <= min(0.85, 1.30 * expected_unadj)
                                and abs(price_ratio - expected_unadj) / expected_unadj <= 0.25
                            ):
                                flag_it = True
                                double_adj_reason = (
                                    f"unadjusted {m_type} cliff ({m_ratio:g}x recorded, yet price moved {price_ratio:.2f}x)"
                                )
                                break
                    else:
                        flag_it = False

                    if flag_it:
                        reason = double_adj_reason or (
                            f"single-bar move {ret * 100.0:+.2f}% exceeds ±{return_threshold * 100.0:.0f}% guard"
                            if abs_ret > return_threshold
                            else f"volume×price discontinuity (price {price_ratio:.2f}x, volume {vol_ratio:.2f}x)"
                        )
                        discontinuities.append(
                            {
                                "symbol": symbol,
                                "exchange": exchange,
                                "prev_date": ptd,
                                "date": td,
                                "ts_ist": str(bar.get("ts_ist") or td),
                                "prev_close": round(pc, 4),
                                "close": round(c, 4),
                                "return_pct": round(ret * 100.0, 2),
                                "price_ratio": round(price_ratio, 4),
                                "volume_ratio": round(vol_ratio, 4) if vol_ratio > 0 else None,
                                "volume_price_discontinuity": vol_price_disc,
                                "reason": reason,
                            }
                        )
        if c > 0:
            prev_bar = bar

    return {
        "has_unadjusted_discontinuity": len(discontinuities) > 0,
        "discontinuities": discontinuities,
        "threshold_pct": round(return_threshold * 100.0, 2),
        "checked_bars": len(ordered),
        "adjustment_mode": mode,
        "timeframe": timeframe,
    }


def enforce_corporate_action_guard(
    rows: List[Dict[str, Any]],
    actions: Optional[List[Dict[str, Any]]],
    *,
    adjustment_mode: str,
    symbol: str,
    exchange: str = "NSE",
    timeframe: str = "1day",
    instrument_type: Optional[str] = None,
    return_threshold: float = UNADJUSTED_ACTION_RETURN_THRESHOLD,
) -> Dict[str, Any]:
    """Fail closed when an equity runs in an adjusted mode with an unrecorded split/bonus jump."""
    mode = _normalize_adjustment_mode(adjustment_mode)
    is_equity = not _is_fno_contract(symbol, exchange, instrument_type) and not _is_index_symbol(symbol, instrument_type)
    report = detect_unadjusted_corporate_actions(
        rows,
        actions,
        adjustment_mode=mode,
        symbol=symbol,
        exchange=exchange,
        timeframe=timeframe,
        instrument_type=instrument_type,
        return_threshold=return_threshold,
    )
    if is_equity and mode in {"split_adjusted", "total_return"} and report["has_unadjusted_discontinuity"]:
        first = report["discontinuities"][0]
        extra = f" (+{len(report['discontinuities']) - 1} more)" if len(report["discontinuities"]) > 1 else ""
        raise UnadjustedCorporateActionError(
            f"Unadjusted corporate action detected for {symbol} ({exchange}) in {mode} mode on {first['date']}: "
            f"{first['prev_close']:.2f} → {first['close']:.2f} ({first['return_pct']:+.2f}%; {first['reason']}){extra} "
            "with no recorded corporate action covering this date. "
            "Sync NSE corporate actions (/api/data/corporate-actions/sync) or record the split/bonus/demerger action, "
            "or explicitly run with adjustment_mode='raw'.",
            symbol=symbol,
            exchange=exchange,
            adjustment_mode=mode,
            discontinuities=report["discontinuities"],
        )
    return report


def compute_dataset_adjustment_hash(
    rows: List[Dict[str, Any]],
    actions: Optional[List[Dict[str, Any]]] = None,
    *,
    symbol: str,
    exchange: str = "NSE",
    timeframe: str = "1day",
    provider: str = "unknown",
    adjustment_mode: str = "split_adjusted",
) -> str:
    """Compute a deterministic SHA-256 dataset hash binding OHLCV bars and applied corporate actions."""
    mode = _normalize_adjustment_mode(adjustment_mode)
    h = hashlib.sha256()
    header = {
        "symbol": _normalize_symbol(symbol),
        "exchange": (exchange or "NSE").strip().upper(),
        "timeframe": timeframe,
        "provider": (provider or "unknown").strip().lower(),
        "adjustment_mode": mode,
        "bar_count": len(rows or []),
    }
    h.update(json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    for r in rows or []:
        line = (
            f"|{r.get('ts_ist') or r.get('trade_date') or ''}"
            f",{float(r.get('open', 0.0)):.4f}"
            f",{float(r.get('high', 0.0)):.4f}"
            f",{float(r.get('low', 0.0)):.4f}"
            f",{float(r.get('close', 0.0)):.4f}"
            f",{int(float(r.get('volume', 0) or 0))}"
        )
        h.update(line.encode("utf-8"))
    canonical_actions = sorted(
        [
            {
                "ex_date": str(a.get("ex_date") or "")[:10],
                "action_type": str(a.get("action_type") or "").strip().lower(),
                "ratio": round(float(a.get("ratio") or 1.0), 6),
                "adjustment_factor": round(
                    float(
                        a.get("adjustment_factor")
                        if a.get("adjustment_factor") not in (None, "")
                        else (1.0 / float(a.get("ratio") or 1.0) if float(a.get("ratio") or 1.0) > 0 else 1.0)
                    ),
                    6,
                ),
                "dividend_amount": round(float(a.get("dividend_amount") or 0.0), 4),
                "source": str(a.get("source") or ""),
            }
            for a in (actions or [])
            if a.get("ex_date")
        ],
        key=lambda x: (x["ex_date"], x["action_type"]),
    )
    h.update(b"|CA:")
    h.update(json.dumps(canonical_actions, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    return h.hexdigest()


def build_data_adjustment_summary(
    rows: List[Dict[str, Any]],
    actions: Optional[List[Dict[str, Any]]] = None,
    *,
    symbol: str,
    exchange: str = "NSE",
    timeframe: str = "1day",
    provider: str = "unknown",
    adjustment_mode: str = "split_adjusted",
    sync_meta: Optional[Dict[str, Any]] = None,
    discontinuity_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build standardized data-adjustment status, as-of date, applied actions, and dataset hash."""
    mode = _normalize_adjustment_mode(adjustment_mode)
    from_d = str(rows[0].get("trade_date") or str(rows[0].get("ts_ist", ""))[:10])[:10] if rows else ""
    to_d = str(rows[-1].get("trade_date") or str(rows[-1].get("ts_ist", ""))[:10])[:10] if rows else ""

    actions_list = list(actions or [])
    in_range: List[Dict[str, Any]] = []
    applied: List[Dict[str, Any]] = []
    for a in actions_list:
        ex_d = str(a.get("ex_date") or "")[:10]
        act_type = str(a.get("action_type") or "").strip().lower()
        ratio = float(a.get("ratio") or 1.0)
        adj_f = float(
            a.get("adjustment_factor")
            if a.get("adjustment_factor") not in (None, "")
            else (round(1.0 / ratio, 6) if ratio > 0 else 1.0)
        )
        div_amt = float(a.get("dividend_amount") or 0.0)
        item = {
            "ex_date": ex_d,
            "action_type": act_type,
            "ratio": round(ratio, 6),
            "adjustment_factor": round(adj_f, 6),
            "dividend_amount": round(div_amt, 4),
            "purpose": str(a.get("purpose") or ""),
            "source": str(a.get("source") or "manual"),
        }
        if ex_d and from_d and to_d and (from_d <= ex_d <= to_d):
            in_range.append(item)
        if mode != "raw" and ex_d and from_d and ex_d > from_d:
            if _action_has_effective_adjustment(a):
                applied.append(item)
            elif act_type == "dividend" and mode == "total_return" and div_amt > 0:
                applied.append(item)

    disc = discontinuity_report or detect_unadjusted_corporate_actions(
        rows,
        actions_list,
        adjustment_mode=mode,
        symbol=symbol,
        exchange=exchange,
        timeframe=timeframe,
    )
    has_disc = bool(disc.get("has_unadjusted_discontinuity", False))
    dataset_hash = compute_dataset_adjustment_hash(
        rows,
        applied if mode != "raw" else [],
        symbol=symbol,
        exchange=exchange,
        timeframe=timeframe,
        provider=provider,
        adjustment_mode=mode,
    )

    sync_as_of = str((sync_meta or {}).get("as_of_date") or "")
    latest_action_update = max((str(a.get("updated_at") or "")[:10] for a in actions_list), default="")
    ca_as_of = sync_as_of or latest_action_update or to_d or datetime.now(tz=IST_TZ).date().isoformat()
    sources = sorted({str(a.get("source") or "") for a in actions_list if a.get("source")})
    if sync_meta and sync_meta.get("source") and sync_meta["source"] not in sources:
        sources.insert(0, str(sync_meta["source"]))
    ca_source = ", ".join(sources) if sources else "none"

    disc_list = list(disc.get("discontinuities") or [])
    if mode == "raw":
        status = "RAW_DISCONTINUITY_DETECTED" if has_disc else "RAW_UNADJUSTED"
        mode_lbl = "Raw (unadjusted)"
        status_label = (
            "Raw (Unadjusted — Split/Bonus Jump Detected)"
            if has_disc
            else "Raw (Unadjusted)"
        )
        note = (
            f"Raw (unadjusted) prices as of {to_d or ca_as_of}; "
            f"{len(disc_list)} potential unadjusted split/bonus jump(s) (>20%) detected."
            if has_disc
            else f"Raw (unadjusted) prices as of {to_d or ca_as_of} (no corporate-action adjustments applied)."
        )
    else:
        status = "ADJUSTED_VERIFIED" if applied else "ADJUSTED_NO_ACTIONS_IN_RANGE"
        mode_lbl = "Total-return (splits + dividends)" if mode == "total_return" else "Split/bonus adjusted"
        status_label = (
            f"{mode_lbl} (Verified)"
            if applied
            else f"{mode_lbl} (Verified — 0 CA in range)"
        )
        note = (
            f"{mode_lbl} as of {ca_as_of} ({len(applied)} corporate action(s) applied; source: {ca_source})."
            if applied
            else f"{mode_lbl} as of {ca_as_of} (0 split/bonus actions in window; 20% discontinuity guard passed)."
        )

    return {
        "mode": mode,
        "mode_label": mode_lbl,
        "adjustment_mode": mode,
        "status": status,
        "status_label": status_label,
        "as_of_date": to_d or ca_as_of,
        "corporate_actions_as_of": ca_as_of,
        "corporate_actions_as_of_date": ca_as_of,
        "corporate_actions_source": ca_source,
        "actions_in_range_count": len(in_range),
        "actions_applied_count": len(applied),
        "actions_applied": applied,
        "dataset_hash": dataset_hash,
        "guard_threshold_pct": float(disc.get("threshold_pct", 20.0)),
        "guard_passed": not has_disc,
        "unadjusted_discontinuities_count": len(disc_list),
        "discontinuities": disc_list,
        "note": note,
    }




class HistoricalAdjustmentsMixin:
    """SQLite corporate-action ledger, cache invalidation, and NSE/provider sync."""

    def _invalidate_adjusted_cache(self, symbol: str, exchange: str = "NSE") -> None:
        """
        Invalidate cached `split_adjusted` and `total_return` OHLCV series for
        `(symbol, exchange)` whenever corporate actions are added or updated so
        subsequent reads immediately reflect the new adjustment factors.
        """
        clean_sym = _normalize_symbol(symbol)
        clean_exch = (exchange or "NSE").strip().upper()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM candles_adjusted WHERE symbol = ? AND exchange = ?",
                    (clean_sym, clean_exch),
                )
                conn.execute(
                    "DELETE FROM asset_data_history WHERE symbol = ? AND exchange = ? AND adjustment_mode IN ('split_adjusted', 'total_return')",
                    (clean_sym, clean_exch),
                )
                conn.commit()

            # Remove adjusted Parquet files if present (leaving raw Parquet untouched)
            if self.parquet_dir.exists():
                safe_exch = self._safe_token(clean_exch, "NSE")
                safe_sym = self._safe_token(clean_sym, "SYM")
                for prov_dir in self.parquet_dir.iterdir():
                    if not prov_dir.is_dir():
                        continue
                    for adj in ("split_adjusted", "total_return"):
                        exch_dir = prov_dir / adj / safe_exch
                        if not exch_dir.exists():
                            continue
                        for tf_dir in exch_dir.iterdir():
                            if not tf_dir.is_dir():
                                continue
                            single_f = tf_dir / f"{safe_sym}.parquet"
                            if single_f.exists():
                                try:
                                    single_f.unlink()
                                except OSError:
                                    pass
                            sym_dir = tf_dir / safe_sym
                            if sym_dir.is_dir():
                                for pf in sym_dir.glob("*.parquet"):
                                    try:
                                        pf.unlink()
                                    except OSError:
                                        pass

    def record_corporate_action(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        ex_date: str,
        action_type: str,
        ratio: float = 1.0,
        adjustment_factor: Optional[float] = None,
        dividend_amount: float = 0.0,
        purpose: str = "",
        source: str = "manual",
        subscription_price: Optional[float] = None,
        rights_ratio: Optional[float] = None,
        demerged_value: Optional[float] = None,
        retained_pct: Optional[float] = None,
        metadata: Optional[Dict[str, Any]] = None,
        invalidate_cache: bool = True,
    ) -> Dict[str, Any]:
        clean_sym = _normalize_symbol(symbol)
        clean_exch = (exchange or "NSE").strip().upper()
        ex_iso = _parse_iso_date(ex_date).isoformat()
        act_type = (action_type or "split").strip().lower()
        if act_type not in VALID_CORPORATE_ACTION_TYPES:
            raise ValueError(
                f"Unsupported corporate action type '{action_type}'. "
                f"Use one of: {', '.join(VALID_CORPORATE_ACTION_TYPES)}."
            )
        eff_ratio = float(ratio or 1.0)
        if eff_ratio <= 0:
            raise ValueError(f"Corporate action ratio must be > 0 (got {ratio}).")

        meta: Dict[str, Any] = dict(metadata or {})
        if subscription_price is not None:
            meta["subscription_price"] = float(subscription_price)
        if rights_ratio is not None:
            meta["rights_ratio"] = float(rights_ratio)
        if demerged_value is not None:
            meta["demerged_value"] = float(demerged_value)
        if retained_pct is not None:
            meta["retained_pct"] = float(retained_pct)

        if act_type in {"rights", "demerger"}:
            if adjustment_factor is not None and 0.0 < float(adjustment_factor) < 1.0:
                eff_adj_factor = round(float(adjustment_factor), 6)
                meta["explicit_adjustment_factor"] = True
            else:
                eff_adj_factor = round(float(adjustment_factor), 6) if adjustment_factor is not None else 1.0
        elif adjustment_factor is not None and float(adjustment_factor) > 0:
            eff_adj_factor = round(float(adjustment_factor), 6)
            if abs(eff_ratio - 1.0) < 1e-9 and abs(eff_adj_factor - 1.0) > 1e-9:
                eff_ratio = round(1.0 / eff_adj_factor, 6)
        else:
            eff_adj_factor = round(1.0 / eff_ratio, 6)

        eff_div = max(0.0, float(dividend_amount or 0.0))
        eff_purpose = str(purpose or "").strip()
        meta_json = json.dumps(meta, sort_keys=True, separators=(",", ":"))
        now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO corporate_actions
                (symbol, exchange, ex_date, action_type, ratio, adjustment_factor, dividend_amount, purpose, source, metadata_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_sym,
                    clean_exch,
                    ex_iso,
                    act_type,
                    eff_ratio,
                    eff_adj_factor,
                    eff_div,
                    eff_purpose,
                    source,
                    meta_json,
                    now_ist,
                ),
            )
            conn.commit()
        if invalidate_cache:
            self._invalidate_adjusted_cache(clean_sym, clean_exch)
        out: Dict[str, Any] = {
            "ok": True,
            "symbol": clean_sym,
            "exchange": clean_exch,
            "ex_date": ex_iso,
            "action_type": act_type,
            "ratio": eff_ratio,
            "adjustment_factor": eff_adj_factor,
            "dividend_amount": eff_div,
            "purpose": eff_purpose,
            "source": source,
            "metadata": meta,
            "updated_at": now_ist,
        }
        out.update(meta)
        return out

    def list_corporate_actions(self, symbol: str, exchange: str = "NSE") -> List[Dict[str, Any]]:
        clean_sym = _normalize_symbol(symbol)
        clean_exch = (exchange or "NSE").strip().upper()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT symbol, exchange, ex_date, action_type, ratio, adjustment_factor,
                       dividend_amount, purpose, source, metadata_json, updated_at
                FROM corporate_actions
                WHERE symbol = ? AND exchange = ?
                ORDER BY ex_date ASC, action_type ASC
                """,
                (clean_sym, clean_exch),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            meta = _action_metadata(d)
            d["metadata"] = meta
            for k, v in meta.items():
                if k not in d:
                    d[k] = v
            out.append(d)
        return out

    def get_corporate_action_sync_status(self, symbol: str, exchange: str = "NSE") -> Optional[Dict[str, Any]]:
        clean_sym = _normalize_symbol(symbol)
        clean_exch = (exchange or "NSE").strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT symbol, exchange, as_of_date, synced_from_date, last_synced_at, source, actions_count, status, error
                FROM corporate_action_sync_log
                WHERE symbol = ? AND exchange = ?
                """,
                (clean_sym, clean_exch),
            ).fetchone()
        return dict(row) if row is not None else None

    def _record_corporate_action_sync(
        self,
        *,
        symbol: str,
        exchange: str,
        as_of_date: str,
        source: str,
        actions_count: int,
        status: str = "ok",
        error: str = "",
        synced_from_date: str = "",
    ) -> None:
        now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        clean_sym = _normalize_symbol(symbol)
        clean_exch = (exchange or "NSE").strip().upper()
        clean_from = str(synced_from_date or "")[:10]
        with self._connect() as conn:
            if clean_from:
                prev = conn.execute(
                    "SELECT synced_from_date, status FROM corporate_action_sync_log WHERE symbol = ? AND exchange = ?",
                    (clean_sym, clean_exch),
                ).fetchone()
                if prev and prev["status"] == "ok" and prev["synced_from_date"]:
                    prev_f = str(prev["synced_from_date"])[:10]
                    if prev_f and prev_f < clean_from:
                        clean_from = prev_f
            conn.execute(
                """
                INSERT OR REPLACE INTO corporate_action_sync_log
                (symbol, exchange, as_of_date, synced_from_date, last_synced_at, source, actions_count, status, error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_sym,
                    clean_exch,
                    str(as_of_date)[:10],
                    clean_from,
                    now_ist,
                    source,
                    int(actions_count),
                    status,
                    str(error or "")[:300],
                ),
            )
            conn.commit()


    def _ensure_corporate_actions_synced(
        self,
        symbol: str,
        exchange: str = "NSE",
        *,
        instrument_type: Optional[str] = None,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
    ) -> List[Dict[str, Any]]:
        """Ensure corporate actions for an equity cover at least [from_date, today] and are synced today."""
        clean = _normalize_symbol(symbol)
        clean_exch = (exchange or "NSE").strip().upper()
        actions = self.list_corporate_actions(clean, clean_exch)
        if not clean or _is_fno_contract(clean, clean_exch, instrument_type) or clean in _YAHOO_SYMBOL_OVERRIDES or clean.startswith("^"):
            return actions
        chk_key = (clean, clean_exch)
        today_d = datetime.now(tz=IST_TZ).date()
        ten_yr_start = today_d - timedelta(days=3650)
        eff_from = min(from_date, ten_yr_start) if from_date is not None else ten_yr_start
        eff_from_iso = eff_from.isoformat()

        cached_chk = self._corp_actions_checked.get(chk_key)
        if isinstance(cached_chk, tuple) and len(cached_chk) == 2:
            chk_date, chk_from_iso = cached_chk
            if chk_date == today_d and chk_from_iso <= eff_from_iso:
                return actions
        elif cached_chk == today_d:
            return actions

        sync_log = self.get_corporate_action_sync_status(clean, clean_exch)
        synced_from = str((sync_log or {}).get("synced_from_date") or "")[:10]
        if (
            sync_log
            and sync_log.get("as_of_date") == today_d.isoformat()
            and sync_log.get("status") == "ok"
            and synced_from
            and synced_from <= eff_from_iso
        ):
            self._corp_actions_checked[chk_key] = (today_d, synced_from)
            return actions

        self._corp_actions_checked[chk_key] = (today_d, eff_from_iso)
        return self.sync_corporate_actions(clean, clean_exch, from_date=eff_from, to_date=to_date or today_d)

    def sync_corporate_actions_detailed(
        self,
        symbol: str,
        exchange: str = "NSE",
        *,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        force: bool = False,
        preferred_source: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Ingest NSE corporate actions (splits, bonuses, dividends, rights, demergers)
        from official NSE India Bhavcopy MCP (`https://mcp.nseindia.in/bhavcopy/cm/mcp`)
        with fallback to NSE web API and Yahoo Finance, persisting them into SQLite
        `corporate_actions` and `corporate_action_sync_log`.
        """
        from core.corporate_actions import fetch_corporate_actions_with_fallback

        clean = _normalize_symbol(symbol)
        clean_exch = (exchange or "NSE").strip().upper()
        today_d = datetime.now(tz=IST_TZ).date()
        today_iso = today_d.isoformat()
        eff_from = from_date or (today_d - timedelta(days=3650))
        eff_from_iso = eff_from.isoformat()
        if not clean or _is_fno_contract(clean, clean_exch, None) or clean in _YAHOO_SYMBOL_OVERRIDES or clean.startswith("^"):
            existing = self.list_corporate_actions(clean, clean_exch)
            return {
                "ok": True,
                "symbol": clean,
                "exchange": clean_exch,
                "source": "skipped_non_equity",
                "as_of_date": today_iso,
                "actions_count": len(existing),
                "actions": existing,
                "error": None,
            }

        if not force:
            prev_log = self.get_corporate_action_sync_status(clean, clean_exch)
            prev_from = str((prev_log or {}).get("synced_from_date") or "")[:10]
            if (
                prev_log
                and prev_log.get("as_of_date") == today_iso
                and prev_log.get("status") == "ok"
                and prev_from
                and prev_from <= eff_from_iso
            ):
                existing = self.list_corporate_actions(clean, clean_exch)
                return {
                    "ok": True,
                    "symbol": clean,
                    "exchange": clean_exch,
                    "source": prev_log.get("source") or "nse_mcp",
                    "as_of_date": today_iso,
                    "actions_count": len(existing),
                    "actions": existing,
                    "cached": True,
                    "error": None,
                }

        before_actions = self.list_corporate_actions(clean, clean_exch)
        before_sig = [
            (a["ex_date"], a["action_type"], round(float(a["ratio"]), 6), round(float(a["dividend_amount"]), 4))
            for a in before_actions
        ]

        res = fetch_corporate_actions_with_fallback(
            clean,
            exchange=clean_exch,
            from_date=eff_from,
            to_date=to_date,
            preferred_source=preferred_source,
        )
        if not res.get("ok"):
            self._record_corporate_action_sync(
                symbol=clean,
                exchange=clean_exch,
                as_of_date=today_iso,
                synced_from_date="",
                source=str(res.get("source") or "none"),
                actions_count=len(before_actions),
                status="error",
                error=str(res.get("error") or "Corporate actions sync failed."),
            )
            return {
                "ok": False,
                "symbol": clean,
                "exchange": clean_exch,
                "source": res.get("source") or "none",
                "as_of_date": today_iso,
                "actions_count": len(before_actions),
                "actions": before_actions,
                "error": res.get("error"),
            }

        for item in res.get("actions") or []:
            try:
                self.record_corporate_action(
                    symbol=clean,
                    exchange=clean_exch,
                    ex_date=item["ex_date"],
                    action_type=item["action_type"],
                    ratio=float(item.get("ratio", 1.0)),
                    adjustment_factor=float(item.get("adjustment_factor", 1.0)),
                    dividend_amount=float(item.get("dividend_amount", 0.0)),
                    purpose=str(item.get("purpose", "")),
                    source=str(item.get("source", res.get("source") or "nse_mcp")),
                    invalidate_cache=False,
                )
            except Exception as exc:
                logger.debug("Skipping corporate action record for %s: %s", clean, exc)

        after_actions = self.list_corporate_actions(clean, clean_exch)
        after_sig = [
            (a["ex_date"], a["action_type"], round(float(a["ratio"]), 6), round(float(a["dividend_amount"]), 4))
            for a in after_actions
        ]
        if after_sig != before_sig:
            self._invalidate_adjusted_cache(clean, clean_exch)

        res_from_iso = str(res.get("from_date") or eff_from_iso)[:10]
        self._record_corporate_action_sync(
            symbol=clean,
            exchange=clean_exch,
            as_of_date=str(res.get("as_of_date") or today_iso),
            synced_from_date=min(eff_from_iso, res_from_iso) if res_from_iso else eff_from_iso,
            source=str(res.get("source") or "nse_mcp"),
            actions_count=len(after_actions),
            status="ok",
            error=str(res.get("warning") or ""),
        )
        return {
            "ok": True,
            "symbol": clean,
            "exchange": clean_exch,
            "source": res.get("source") or "nse_mcp",
            "as_of_date": str(res.get("as_of_date") or today_iso),
            "actions_count": len(after_actions),
            "actions": after_actions,
            "warning": res.get("warning"),
            "error": None,
        }

    def sync_corporate_actions(
        self,
        symbol: str,
        exchange: str = "NSE",
        *,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
    ) -> List[Dict[str, Any]]:
        """
        Automatically ingest split, bonus, dividend, rights & demerger corporate
        actions from NSE India (with fallbacks) and persist them into SQLite
        `corporate_actions`. Safe no-op on F&O contracts or offline/network errors.
        """
        res = self.sync_corporate_actions_detailed(
            symbol,
            exchange,
            from_date=from_date,
            to_date=to_date,
        )
        return list(res.get("actions") or [])

