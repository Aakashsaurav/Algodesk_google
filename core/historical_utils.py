"""
core/historical_utils.py
------------------------
Pure timeframe parsing/resampling, gap calculation, corporate-action adjustment
& discontinuity guard, and OHLCV data-quality diagnostics extracted from
`core/historical.py` for modularity (C-21).

All symbols are re-exported from `core/historical.py` for full backwards compatibility.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from config import IST_TZ
from core.calendar import is_exchange_holiday

VALID_TIMEFRAMES: Dict[str, Dict[str, Any]] = {
    "1minute": {
        "label": "1 Min",
        "base": "1minute",
        "minutes": 1,
        "upstox": "1minute",
        "upstox_unit": "minutes",
        "upstox_interval": "1",
        "zerodha": "minute",
        "yahoo": "1m",
        "max_chunk_days": 7,
    },
    "3minute": {"label": "3 Min", "base": "1minute", "minutes": 3},
    "5minute": {"label": "5 Min", "base": "1minute", "minutes": 5},
    "10minute": {"label": "10 Min", "base": "1minute", "minutes": 10},
    "15minute": {"label": "15 Min", "base": "1minute", "minutes": 15},
    "30minute": {"label": "30 Min", "base": "1minute", "minutes": 30},
    "60minute": {"label": "60 Min (1H)", "base": "1minute", "minutes": 60},
    "75minute": {"label": "75 Min", "base": "1minute", "minutes": 75},
    "120minute": {"label": "2 Hour", "base": "1minute", "minutes": 120},
    "1day": {
        "label": "1 Day",
        "base": "1day",
        "minutes": None,
        "upstox": "day",
        "upstox_unit": "days",
        "upstox_interval": "1",
        "zerodha": "day",
        "yahoo": "1d",
        "max_chunk_days": 365,
    },
    "1week": {"label": "1 Week", "base": "1day", "minutes": None},
    "1month": {"label": "1 Month", "base": "1day", "minutes": None},
}

_TIMEFRAME_ALIASES: Dict[str, str] = {
    "1m": "1minute",
    "1min": "1minute",
    "minute": "1minute",
    "3m": "3minute",
    "3min": "3minute",
    "5m": "5minute",
    "5min": "5minute",
    "10m": "10minute",
    "10min": "10minute",
    "15m": "15minute",
    "15min": "15minute",
    "30m": "30minute",
    "30min": "30minute",
    "60m": "60minute",
    "60min": "60minute",
    "1h": "60minute",
    "1hr": "60minute",
    "1hour": "60minute",
    "75m": "75minute",
    "75min": "75minute",
    "120m": "120minute",
    "2h": "120minute",
    "2hour": "120minute",
    "1d": "1day",
    "d": "1day",
    "day": "1day",
    "daily": "1day",
    "1w": "1week",
    "w": "1week",
    "week": "1week",
    "weekly": "1week",
    "1mo": "1month",
    "mo": "1month",
    "month": "1month",
    "monthly": "1month",
}

_TIMEFRAME_PATTERN = re.compile(
    r"^\s*(\d+)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|wk|week|weeks|mo|mon|month|months)\s*$"
)

_YAHOO_SYMBOL_OVERRIDES = {
    "NIFTY": "^NSEI",
    "NIFTY 50": "^NSEI",
    "BANKNIFTY": "^NSEBANK",
    "NIFTY BANK": "^NSEBANK",
    "SENSEX": "^BSESN",
    "INDIAVIX": "^INDIAVIX",
}


def parse_timeframe(raw_timeframe: Optional[str]) -> Tuple[int, str]:
    """
    Parse any user timeframe into `(count, canonical_unit)` where `canonical_unit`
    is one of `'minute'`, `'day'`, `'week'`, `'month'`.
    Supports arbitrary positive integers like `1minute`, `2minute`, `7minute`,
    `75minute`, `1day`, `2day`, `5day`, `30day`, as well as shorthand (`5m`, `2d`, `1h`).
    """
    raw = (raw_timeframe or "1day").strip().lower()
    raw = _TIMEFRAME_ALIASES.get(raw, raw)
    m = _TIMEFRAME_PATTERN.match(raw)
    if not m:
        raise ValueError(
            f"Invalid timeframe '{raw_timeframe}'. Use a positive integer with 'minute' or 'day' (e.g. 1minute, 5minute, 1day, 3day)."
        )
    count = int(m.group(1))
    unit_tok = m.group(2)
    if count < 1:
        raise ValueError(f"Timeframe interval must be >= 1, got '{raw_timeframe}'.")

    if unit_tok in {"m", "min", "mins", "minute", "minutes"}:
        if count > 1440:
            raise ValueError(f"Minute timeframe cannot exceed 1440 minutes (got {count}).")
        return count, "minute"
    if unit_tok in {"h", "hr", "hrs", "hour", "hours"}:
        mins = count * 60
        if mins > 1440:
            raise ValueError(f"Hour timeframe cannot exceed 24 hours (got {count}h).")
        return mins, "minute"
    if unit_tok in {"d", "day", "days"}:
        if count > 365:
            raise ValueError(f"Day timeframe cannot exceed 365 days (got {count}).")
        return count, "day"
    if unit_tok in {"w", "wk", "week", "weeks"}:
        if count == 1:
            return 1, "week"
        return count * 7, "day"
    if unit_tok in {"mo", "mon", "month", "months"}:
        if count == 1:
            return 1, "month"
        return count * 30, "day"
    raise ValueError(f"Unsupported timeframe unit in '{raw_timeframe}'.")


def normalize_timeframe(raw_timeframe: Optional[str]) -> str:
    count, unit = parse_timeframe(raw_timeframe)
    return f"{count}{unit}"


def resolve_base_timeframe(raw_timeframe: Optional[str]) -> str:
    """
    Canonical download/storage policy:
    - Any sub-day timeframe (unit == 'minute') maps to '1minute'
    - '1day' and any multi-day timeframe (unit in {'day', 'week', 'month'}) maps to '1day'
    External broker/Yahoo APIs are ONLY ever called for '1minute' or '1day'.
    """
    _count, unit = parse_timeframe(raw_timeframe)
    return "1minute" if unit == "minute" else "1day"


def resample_ohlcv_rows(
    rows: List[Dict[str, Any]],
    timeframe: str,
    *,
    exchange: str = "NSE",
) -> List[Dict[str, Any]]:
    """
    Resample canonical '1minute' or '1day' OHLCV+OI rows into any derived timeframe.

    Rules:
    - Intraday (`<N>minute` for any N >= 2): Anchored to Indian market open
      (09:15 IST for NSE/BSE/NFO/BFO; 09:00 IST for MCX).
    - Multi-day (`<N>day` for any N >= 2): Grouped into consecutive N-trading-day candles.
    - Calendar (`1week`, `1month`): Grouped by ISO week (Mon-Fri) or calendar month.
    - Aggregation: open=first, high=max, low=min, close=last, volume=sum, oi=last.
    """
    count, unit = parse_timeframe(timeframe)
    tf = f"{count}{unit}"
    base_tf = "1minute" if unit == "minute" else "1day"
    if tf == base_tf or not rows:
        return list(rows)

    clean_exch = (exchange or "NSE").strip().upper()
    anchor_minute_of_day = 9 * 60 if clean_exch in {"MCX", "MCX_FO"} else (9 * 60 + 15)

    ordered = sorted(rows, key=lambda r: str(r.get("ts_ist") or ""))
    buckets: Dict[Any, Dict[str, Any]] = {}
    bucket_order: List[Any] = []

    for row_idx, row in enumerate(ordered):
        ts_raw = str(row.get("ts_ist") or "")
        if not ts_raw:
            continue
        dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST_TZ)
        else:
            dt = dt.astimezone(IST_TZ)

        if unit == "minute":
            step = count
            mod = dt.hour * 60 + dt.minute
            if mod >= anchor_minute_of_day:
                offset = ((mod - anchor_minute_of_day) // step) * step
                bucket_mod = anchor_minute_of_day + offset
            else:
                bucket_mod = (mod // step) * step
            b_hr, b_min = divmod(min(bucket_mod, 23 * 60 + 59), 60)
            b_dt = datetime(dt.year, dt.month, dt.day, b_hr, b_min, 0, tzinfo=IST_TZ)
            b_key: Any = b_dt.isoformat(timespec="seconds")
            b_ts_ist = str(b_key)
            b_trade_date = dt.date().isoformat()
        elif unit == "day":
            b_key = row_idx // count
            b_ts_ist = ts_raw
            b_trade_date = dt.date().isoformat()
        elif tf == "1week":
            iso_yr, iso_wk, _ = dt.isocalendar()
            b_key = (iso_yr, iso_wk)
            b_ts_ist = ts_raw
            b_trade_date = dt.date().isoformat()
        elif tf == "1month":
            b_key = (dt.year, dt.month)
            b_ts_ist = ts_raw
            b_trade_date = dt.date().isoformat()
        else:
            b_key = ts_raw
            b_ts_ist = ts_raw
            b_trade_date = dt.date().isoformat()

        o_v = float(row["open"])
        h_v = float(row["high"])
        l_v = float(row["low"])
        c_v = float(row["close"])
        vol_v = int(row.get("volume", 0) or 0)
        oi_v = int(row.get("oi", 0) or 0)
        src_v = str(row.get("source") or "")

        existing = buckets.get(b_key)
        if existing is None:
            buckets[b_key] = {
                "ts_ist": b_ts_ist,
                "trade_date": b_trade_date,
                "open": o_v,
                "high": h_v,
                "low": l_v,
                "close": c_v,
                "volume": vol_v,
                "oi": oi_v,
                "source": src_v,
            }
            bucket_order.append(b_key)
        else:
            if h_v > existing["high"]:
                existing["high"] = h_v
            if l_v < existing["low"]:
                existing["low"] = l_v
            existing["close"] = c_v
            existing["volume"] += vol_v
            existing["oi"] = oi_v
            if unit in {"day", "week", "month"}:
                existing["trade_date"] = b_trade_date
                existing["ts_ist"] = b_ts_ist
            if src_v:
                existing["source"] = src_v

    return [buckets[k] for k in bucket_order]


def _parse_iso_date(raw: Optional[str], default: Optional[date] = None) -> date:
    if not raw or not str(raw).strip():
        if default is not None:
            return default
        raise ValueError("Date is required in YYYY-MM-DD format.")
    return datetime.strptime(str(raw).strip()[:10], "%Y-%m-%d").date()


def _normalize_symbol(raw_symbol: str) -> str:
    sym = (raw_symbol or "").strip().upper()
    for prefix in (
        "NSE:",
        "BSE:",
        "NFO:",
        "BFO:",
        "MCX:",
        "NSE_EQ|",
        "BSE_EQ|",
        "NSE_FO|",
        "BSE_FO|",
        "MCX_FO|",
        "NSE_INDEX|",
        "BSE_INDEX|",
    ):
        if sym.startswith(prefix):
            sym = sym[len(prefix):].strip()
    if sym.endswith(".NS") or sym.endswith(".BO"):
        sym = sym[:-3].strip()
    return sym


def _is_fno_contract(symbol: str, exchange: str, instrument_type: Optional[str] = None) -> bool:
    ex = (exchange or "").strip().upper()
    if ex in {"NFO", "BFO", "MCX", "NSE_FO", "BSE_FO", "MCX_FO", "NCD", "BCD"}:
        return True
    it = (instrument_type or "").strip().upper()
    if it and (it.startswith("FUT") or it.startswith("OPT") or it in {"CE", "PE", "FO", "FNO", "F&O"}):
        return True
    sym = (symbol or "").strip().upper()
    if len(sym) > 5 and any(ch.isdigit() for ch in sym) and (sym.endswith("FUT") or sym.endswith("CE") or sym.endswith("PE")):
        return True
    return False


def compute_missing_date_ranges(
    start_date: date,
    end_date: date,
    covered_dates: Set[date],
    *,
    exchange: Optional[str] = None,
) -> List[Tuple[date, date]]:
    """
    Compute minimal contiguous [gap_start, gap_end] date intervals covering ONLY
    absent trading weekdays (Mon–Fri, excluding verified exchange holidays when
    `exchange` is supplied) not yet in `covered_dates`.
    """
    if start_date > end_date:
        return []

    gaps: List[Tuple[date, date]] = []
    gap_start: Optional[date] = None
    last_missing_weekday: Optional[date] = None

    cursor = start_date
    while cursor <= end_date:
        is_weekday = cursor.weekday() < 5
        is_holiday = bool(exchange and is_exchange_holiday(cursor, exchange))
        if is_weekday and not is_holiday:
            if cursor not in covered_dates:
                if gap_start is None:
                    gap_start = cursor
                last_missing_weekday = cursor
            else:
                if gap_start is not None and last_missing_weekday is not None:
                    gaps.append((gap_start, last_missing_weekday))
                    gap_start = None
                    last_missing_weekday = None
        cursor += timedelta(days=1)

    if gap_start is not None and last_missing_weekday is not None:
        gaps.append((gap_start, last_missing_weekday))

    return gaps


def _split_chunk(start_d: date, end_d: date, max_days: int) -> List[Tuple[date, date]]:
    chunks: List[Tuple[date, date]] = []
    cur = start_d
    step = max(1, max_days - 1)
    while cur <= end_d:
        nxt = min(end_d, cur + timedelta(days=step))
        chunks.append((cur, nxt))
        cur = nxt + timedelta(days=1)
    return chunks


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


def apply_corporate_actions(
    rows: List[Dict[str, Any]],
    actions: List[Dict[str, Any]],
    adjustment_mode: str = "split_adjusted",
) -> List[Dict[str, Any]]:
    """Apply backward-looking corporate action adjustments to chronological OHLCV bars."""
    mode = _normalize_adjustment_mode(adjustment_mode)
    if mode == "raw" or not rows or not actions:
        return [dict(r) for r in rows]

    ordered = [dict(r) for r in sorted(rows, key=lambda r: str(r.get("ts_ist") or r.get("trade_date") or r.get("date") or ""))]
    sorted_actions = sorted(
        [a for a in actions if a.get("ex_date")],
        key=lambda a: str(a["ex_date"]),
        reverse=True,
    )

    for act in sorted_actions:
        ex_date = str(act.get("ex_date") or "")[:10]
        if not ex_date:
            continue
        act_type = str(act.get("action_type") or "").strip().lower()
        if act_type in {"split", "bonus", "rights", "demerger"}:
            ratio = float(act.get("ratio") or 1.0)
            if ratio <= 0 or abs(ratio - 1.0) < 1e-9:
                continue
            scale_vol = act_type in {"split", "bonus", "rights"}
            for r in ordered:
                td = str(r.get("trade_date") or r.get("ts_ist") or r.get("date") or "")[:10]
                if td and td < ex_date:
                    r["open"] = round(float(r["open"]) / ratio, 4)
                    r["high"] = round(float(r["high"]) / ratio, 4)
                    r["low"] = round(float(r["low"]) / ratio, 4)
                    r["close"] = round(float(r["close"]) / ratio, 4)
                    if scale_vol:
                        r["volume"] = int(round(float(r.get("volume", 0) or 0) * ratio))
        elif act_type == "dividend" and mode == "total_return":
            div_amt = float(act.get("dividend_amount") or act.get("cash_amount") or 0.0)
            if div_amt <= 0:
                continue
            prev_close = 0.0
            for r in ordered:
                td = str(r.get("trade_date") or r.get("ts_ist") or r.get("date") or "")[:10]
                if td and td < ex_date:
                    prev_close = float(r["close"])
            if prev_close <= div_amt or prev_close <= 0:
                continue
            factor = max(0.01, (prev_close - div_amt) / prev_close)
            for r in ordered:
                td = str(r.get("trade_date") or r.get("ts_ist") or r.get("date") or "")[:10]
                if td and td < ex_date:
                    r["open"] = round(float(r["open"]) * factor, 4)
                    r["high"] = round(float(r["high"]) * factor, 4)
                    r["low"] = round(float(r["low"]) * factor, 4)
                    r["close"] = round(float(r["close"]) * factor, 4)
    return ordered


def detect_unadjusted_corporate_actions(
    rows: List[Dict[str, Any]],
    actions: Optional[List[Dict[str, Any]]] = None,
    *,
    adjustment_mode: str = "split_adjusted",
    symbol: str = "",
    exchange: str = "NSE",
    timeframe: str = "1day",
    return_threshold: float = UNADJUSTED_ACTION_RETURN_THRESHOLD,
) -> Dict[str, Any]:
    """Runtime corporate-action discontinuity guard (N-03 / C-04)."""
    ordered = sorted(
        rows or [],
        key=lambda r: str(r.get("ts_ist") or r.get("trade_date") or r.get("date") or ""),
    )
    recorded_dates: Set[date] = set()
    for act in actions or []:
        act_type = str(act.get("action_type") or "").strip().lower()
        ex_raw = str(act.get("ex_date") or "")[:10]
        if not ex_raw:
            continue
        ratio = float(act.get("ratio") or 1.0)
        if act_type in {"split", "bonus", "rights", "demerger"} and abs(ratio - 1.0) > 1e-6:
            try:
                recorded_dates.add(date.fromisoformat(ex_raw))
            except ValueError:
                pass

    def _has_recorded_action(bar_date_iso: str) -> bool:
        if not recorded_dates or not bar_date_iso:
            return False
        try:
            bd = date.fromisoformat(bar_date_iso[:10])
        except ValueError:
            return False
        return any(abs((bd - rd).days) <= 1 for rd in recorded_dates)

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
                    if not _has_recorded_action(td):
                        reason = (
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
        "adjustment_mode": _normalize_adjustment_mode(adjustment_mode),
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
    is_equity = not _is_fno_contract(symbol, exchange, instrument_type) and not (symbol or "").startswith("^")
    report = detect_unadjusted_corporate_actions(
        rows,
        actions,
        adjustment_mode=mode,
        symbol=symbol,
        exchange=exchange,
        timeframe=timeframe,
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
            if act_type in {"split", "bonus", "rights", "demerger"} and abs(ratio - 1.0) > 1e-9:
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


def compute_data_quality_score(
    rows: List[Dict[str, Any]],
    timeframe: str = "1day",
    *,
    exchange: str = "NSE",
    missing_dates: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Compute deterministic OHLCV dataset quality diagnostics and a 0-100 score."""
    total = len(rows)
    if total == 0:
        return {
            "total_bars": 0,
            "duplicate_timestamps": 0,
            "non_positive_prices": 0,
            "invalid_ohlc_bars": 0,
            "zero_volume_bars": 0,
            "extreme_jump_bars": 0,
            "missing_trading_days": len(missing_dates or []),
            "quality_score": 0.0,
            "warnings": ["Dataset contains zero bars."],
        }

    seen_ts: Set[str] = set()
    dup_ts = 0
    non_pos = 0
    invalid_ohlc = 0
    zero_vol = 0
    extreme_jumps = 0
    prev_close: Optional[float] = None

    for r in rows:
        ts = str(r.get("ts_ist") or r.get("trade_date") or "")
        if ts in seen_ts:
            dup_ts += 1
        else:
            seen_ts.add(ts)

        o = float(r.get("open", 0.0) or 0.0)
        h = float(r.get("high", 0.0) or 0.0)
        l = float(r.get("low", 0.0) or 0.0)
        c = float(r.get("close", 0.0) or 0.0)
        v = int(float(r.get("volume", 0) or 0))

        if o <= 0 or h <= 0 or l <= 0 or c <= 0:
            non_pos += 1
        if h < l or h < max(o, c) - 1e-6 or l > min(o, c) + 1e-6:
            invalid_ohlc += 1
        if v <= 0:
            zero_vol += 1
        if prev_close is not None and prev_close > 0 and c > 0:
            pct_chg = abs(c - prev_close) / prev_close
            if pct_chg > UNADJUSTED_ACTION_RETURN_THRESHOLD:
                extreme_jumps += 1
        if c > 0:
            prev_close = c

    miss_cnt = len(missing_dates or [])
    penalties = (
        min(35.0, (non_pos / total) * 200.0)
        + min(25.0, (invalid_ohlc / total) * 150.0)
        + min(15.0, (dup_ts / total) * 150.0)
        + min(15.0, extreme_jumps * 5.0)
        + min(10.0, (miss_cnt / max(1, total)) * 60.0)
    )
    score = round(max(0.0, 100.0 - penalties), 2)
    warnings: List[str] = []
    if non_pos > 0:
        warnings.append(f"{non_pos} bar(s) contain non-positive OHLC prices.")
    if invalid_ohlc > 0:
        warnings.append(f"{invalid_ohlc} bar(s) violate High >= max(O,C) >= min(O,C) >= Low.")
    if dup_ts > 0:
        warnings.append(f"{dup_ts} duplicate timestamp(s) detected.")
    if extreme_jumps > 0:
        warnings.append(
            f"{extreme_jumps} bar(s) have >20% single-bar moves (verify stock split / bonus / demerger adjustment)."
        )
    if miss_cnt > 0:
        warnings.append(f"{miss_cnt} missing trading weekday(s) inside dataset span.")

    return {
        "total_bars": total,
        "timeframe": timeframe,
        "exchange": exchange,
        "duplicate_timestamps": dup_ts,
        "non_positive_prices": non_pos,
        "invalid_ohlc_bars": invalid_ohlc,
        "zero_volume_bars": zero_vol,
        "extreme_jump_bars": extreme_jumps,
        "missing_trading_days": miss_cnt,
        "quality_score": score,
        "warnings": warnings,
    }


def _month_keys_in_range(start_iso: Optional[str], end_iso: Optional[str]) -> Optional[List[str]]:
    if not start_iso or not end_iso:
        return None
    s_d = date.fromisoformat(start_iso[:10])
    e_d = date.fromisoformat(end_iso[:10])
    keys: List[str] = []
    y, m = s_d.year, s_d.month
    while (y, m) <= (e_d.year, e_d.month):
        keys.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1
    return keys
