"""
core/historical/quality/checks.py
=================================
Timeframe parsing & resampling, missing-date gap planning, OHLCV data-quality
scoring, and HistoricalQualityMixin for HistoricalDataManager.
"""

from __future__ import annotations

from bisect import bisect_right
import math
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from config import IST_TZ
from core.calendar import (
    classify_bar_session,
    get_exchange_holidays,
    is_exchange_holiday,
    session_bounds_minutes,
)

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
    "NIFTY50": "^NSEI",
    "NIFTY 500": "^CRSLDX",
    "NIFTY500": "^CRSLDX",
    "NIFTY NEXT 50": "^NSMIDCP",
    "NIFTYNEXT50": "^NSMIDCP",
    "BANKNIFTY": "^NSEBANK",
    "NIFTY BANK": "^NSEBANK",
    "NIFTYBANK": "^NSEBANK",
    "NIFTY IT": "^CNXIT",
    "NIFTYIT": "^CNXIT",
    "NIFTY FIN SERVICE": "NIFTY_FIN_SERVICE.NS",
    "FINNIFTY": "NIFTY_FIN_SERVICE.NS",
    "NIFTY MIDCAP 100": "^CNXMID",
    "NIFTY SMALLCAP 100": "^CNXSC",
    "NIFTY F&O": "^NSEI",
    "NIFTY FNO": "^NSEI",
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


_MULTIDAY_ANCHOR_MONDAY = date(2000, 1, 3)


def _weekday_holiday_dates(exchange: str = "NSE") -> List[date]:
    """
    Sorted weekday exchange holidays strictly after `_MULTIDAY_ANCHOR_MONDAY`.
    Covers built-in NSE/BSE/MCX holiday schedules (2024-2027) plus any user-supplied
    `exchange_holidays.json` overrides; years outside the calendar range fall back
    deterministically to weekday counting.
    """
    out: List[date] = []
    for raw in get_exchange_holidays(exchange):
        try:
            hd = date.fromisoformat(str(raw)[:10])
        except ValueError:
            continue
        if hd > _MULTIDAY_ANCHOR_MONDAY and hd.weekday() < 5:
            out.append(hd)
    out.sort()
    return out


def _trading_session_index(
    d: date,
    *,
    exchange: str = "NSE",
    weekday_holidays: Optional[Sequence[date]] = None,
) -> int:
    """
    Exchange-holiday-aware trading-session index anchored to Monday `2000-01-03`.
    Advances by +1 per non-holiday weekday for the target exchange and clamps
    weekends/holidays to the most recent active session so multi-day `<N>day` buckets
    stay aligned across exchange holidays (2024-2027 built-in + custom overrides).
    """
    weeks, dow = divmod((d - _MULTIDAY_ANCHOR_MONDAY).days, 7)
    raw_weekdays = weeks * 5 + min(dow, 4)
    hols = _weekday_holiday_dates(exchange) if weekday_holidays is None else weekday_holidays
    if not hols or d < hols[0]:
        return raw_weekdays
    return raw_weekdays - bisect_right(hols, d)


def _trading_weekday_index(d: date) -> int:
    """Backward-compatible pure weekday index (prefer `_trading_session_index`)."""
    weeks, dow = divmod((d - _MULTIDAY_ANCHOR_MONDAY).days, 7)
    return weeks * 5 + min(dow, 4)


def _count_session_weekdays(start_d: date, end_d: date, exchange: str) -> int:
    cnt = 0
    cur = start_d
    while cur <= end_d:
        if cur.weekday() < 5 and not is_exchange_holiday(cur, exchange):
            cnt += 1
        cur += timedelta(days=1)
    return max(1, cnt)


def resample_ohlcv_rows(
    rows: List[Dict[str, Any]],
    timeframe: str,
    *,
    exchange: str = "NSE",
    drop_incomplete: bool = False,
    as_of_ist: Optional[datetime] = None,
    clip_to_session: bool = True,
    segment: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Resample canonical '1minute' or '1day' OHLCV+OI rows into any derived timeframe.

    Rules:
    - Intraday (`<N>minute` for any N >= 2): Anchored to the effective dated
      segment/exchange open (e.g. 09:15 IST NSE/BSE/NFO/BFO, 09:00 IST MCX, or
      special Muhurat session open). When `clip_to_session=True` (default),
      pre-open and post-close bars outside `[open, close)` are clipped so
      out-of-session ticks cannot bleed into adjacent buckets or emit post-close bars.
    - Multi-day (`<N>day` for any N >= 2): Deterministically anchored to the
      fixed Monday epoch (`2000-01-03`) minus exchange weekday holidays
      (`core.calendar` 2024-2027 + custom overrides) so trading-session buckets
      stay contiguous across exchange holidays regardless of `from_date`.
    - Calendar (`1week`, `1month`): Grouped by ISO week (Mon-Fri) or calendar month.
    - Completeness (`I-04`/`I-19`): Each emitted bucket records `bar_count`,
      `expected_bars` (session-clipped for end-of-session partial buckets such as
      NSE 60m at 15:15 expecting 15 bars), `is_complete`, and `session_tag`.
      When `drop_incomplete=True`, partial/still-forming buckets are excluded.
    - Aggregation: open=first, high=max, low=min, close=last, volume=sum, oi=last.
    """
    count, unit = parse_timeframe(timeframe)
    tf = f"{count}{unit}"
    base_tf = "1minute" if unit == "minute" else "1day"
    if tf == base_tf or not rows:
        return list(rows)

    clean_exch = (exchange or "NSE").strip().upper()
    weekday_hols = _weekday_holiday_dates(clean_exch) if unit == "day" else []
    as_of_ref = (
        as_of_ist.astimezone(IST_TZ) if as_of_ist.tzinfo else as_of_ist.replace(tzinfo=IST_TZ)
    ) if as_of_ist is not None else None

    bounds_cache: Dict[date, Tuple[int, int]] = {}

    def _bounds_for_day(day_d: date) -> Tuple[int, int]:
        cached = bounds_cache.get(day_d)
        if cached is None:
            cached = session_bounds_minutes(clean_exch, segment=segment, as_of_date=day_d)
            bounds_cache[day_d] = cached
        return cached

    ordered = sorted(rows, key=lambda r: str(r.get("ts_ist") or ""))
    buckets: Dict[Any, Dict[str, Any]] = {}
    bucket_meta: Dict[Any, Dict[str, Any]] = {}
    bucket_order: List[Any] = []

    for row in ordered:
        ts_raw = str(row.get("ts_ist") or "")
        if not ts_raw:
            continue
        dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST_TZ)
        else:
            dt = dt.astimezone(IST_TZ)

        b_end_dt: Optional[datetime] = None
        session_tag = "regular"
        if unit == "minute":
            step = count
            open_m, close_m = _bounds_for_day(dt.date())
            mod = dt.hour * 60 + dt.minute
            if mod < open_m:
                session_tag = "pre_open"
            elif mod >= close_m:
                session_tag = "post_close"
            if clip_to_session and session_tag != "regular":
                continue

            if mod >= open_m:
                offset = ((mod - open_m) // step) * step
                bucket_mod = open_m + offset
                end_mod = min(bucket_mod + step, close_m) if mod < close_m else (bucket_mod + step)
                exp_bars = max(1, min(step, end_mod - bucket_mod))
            else:
                bucket_mod = (mod // step) * step
                end_mod = min(bucket_mod + step, open_m)
                exp_bars = max(1, min(step, end_mod - bucket_mod))
            b_hr, b_min = divmod(min(bucket_mod, 23 * 60 + 59), 60)
            b_dt = datetime(dt.year, dt.month, dt.day, b_hr, b_min, 0, tzinfo=IST_TZ)
            end_hr, end_min = divmod(min(end_mod, 24 * 60), 60)
            if end_hr >= 24:
                b_end_dt = datetime(dt.year, dt.month, dt.day, 0, 0, 0, tzinfo=IST_TZ) + timedelta(days=1)
            else:
                b_end_dt = datetime(dt.year, dt.month, dt.day, end_hr, end_min, 0, tzinfo=IST_TZ)
            b_key: Any = b_dt.isoformat(timespec="seconds")
            b_ts_ist = str(b_key)
            b_trade_date = dt.date().isoformat()
        elif unit == "day":
            b_key = _trading_session_index(dt.date(), exchange=clean_exch, weekday_holidays=weekday_hols) // count
            b_ts_ist = ts_raw
            b_trade_date = dt.date().isoformat()
            exp_bars = count
        elif tf == "1week":
            iso_yr, iso_wk, _ = dt.isocalendar()
            b_key = (iso_yr, iso_wk)
            b_ts_ist = ts_raw
            b_trade_date = dt.date().isoformat()
            mon_d = date.fromisocalendar(iso_yr, iso_wk, 1)
            fri_d = date.fromisocalendar(iso_yr, iso_wk, 5)
            exp_bars = _count_session_weekdays(mon_d, fri_d, clean_exch)
        elif tf == "1month":
            b_key = (dt.year, dt.month)
            b_ts_ist = ts_raw
            b_trade_date = dt.date().isoformat()
            first_m = date(dt.year, dt.month, 1)
            next_m = date(dt.year + (1 if dt.month == 12 else 0), (1 if dt.month == 12 else dt.month + 1), 1)
            last_m = next_m - timedelta(days=1)
            exp_bars = _count_session_weekdays(first_m, last_m, clean_exch)
        else:
            b_key = ts_raw
            b_ts_ist = ts_raw
            b_trade_date = dt.date().isoformat()
            exp_bars = 1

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
                "bar_count": 1,
                "expected_bars": exp_bars,
                "is_complete": True,
                "session_tag": session_tag,
            }
            bucket_meta[b_key] = {"end_dt": b_end_dt, "last_date": dt.date()}
            bucket_order.append(b_key)
        else:
            if h_v > existing["high"]:
                existing["high"] = h_v
            if l_v < existing["low"]:
                existing["low"] = l_v
            existing["close"] = c_v
            existing["volume"] += vol_v
            existing["oi"] = oi_v
            existing["bar_count"] = int(existing["bar_count"]) + 1
            bucket_meta[b_key]["last_date"] = max(bucket_meta[b_key]["last_date"], dt.date())
            if unit in {"day", "week", "month"}:
                existing["trade_date"] = b_trade_date
                existing["ts_ist"] = b_ts_ist
            if src_v:
                existing["source"] = src_v

    out: List[Dict[str, Any]] = []
    for k in bucket_order:
        b = buckets[k]
        meta = bucket_meta[k]
        complete = int(b["bar_count"]) >= int(b["expected_bars"])
        if as_of_ref is not None:
            if meta["end_dt"] is not None and meta["end_dt"] > as_of_ref:
                complete = False
            elif unit in {"day", "week", "month"} and meta["last_date"] > as_of_ref.date():
                complete = False
        b["is_complete"] = bool(complete)
        if drop_incomplete and not complete:
            continue
        out.append(b)
    return out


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


def compute_data_quality_score(
    rows: List[Dict[str, Any]],
    timeframe: str = "1day",
    *,
    exchange: str = "NSE",
    missing_dates: Optional[List[str]] = None,
    symbol: Optional[str] = None,
    instrument_type: Optional[str] = None,
    segment: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute deterministic OHLCV dataset quality diagnostics and a 0-100 score (I-18)."""
    from core.historical.adjustments.corporate_actions import UNADJUSTED_ACTION_RETURN_THRESHOLD

    count, unit = parse_timeframe(timeframe)
    is_intraday = unit == "minute"
    skip_ca_jump_check = _is_fno_contract(symbol or "", exchange, instrument_type) or _is_index_symbol(
        symbol or "", instrument_type
    )

    total = len(rows)
    if total == 0:
        return {
            "total_bars": 0,
            "timeframe": timeframe,
            "exchange": exchange,
            "duplicate_timestamps": 0,
            "non_positive_prices": 0,
            "invalid_ohlc_bars": 0,
            "zero_volume_bars": 0,
            "extreme_jump_bars": 0,
            "missing_trading_days": len(missing_dates or []),
            "missing_intraday_bars": 0,
            "incomplete_sessions": 0,
            "pre_session_bars": 0,
            "post_session_bars": 0,
            "in_session_bars": 0,
            "expected_bars_in_sessions": 0,
            "completeness_pct": 0.0,
            "intraday_gaps": [],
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
    pre_session_bars = 0
    post_session_bars = 0
    in_session_bars = 0

    bounds_cache: Dict[date, Tuple[int, int]] = {}
    session_buckets: Dict[date, Set[int]] = {}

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
        if not skip_ca_jump_check and prev_close is not None and prev_close > 0 and c > 0:
            pct_chg = abs(c - prev_close) / prev_close
            if pct_chg > UNADJUSTED_ACTION_RETURN_THRESHOLD:
                extreme_jumps += 1
        if c > 0:
            prev_close = c

        if is_intraday and ts:
            try:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                dt = dt.astimezone(IST_TZ) if dt.tzinfo else dt.replace(tzinfo=IST_TZ)
                day_d = dt.date()
                bounds = bounds_cache.get(day_d)
                if bounds is None:
                    bounds = session_bounds_minutes(exchange, segment=segment, as_of_date=day_d)
                    bounds_cache[day_d] = bounds
                open_m, close_m = bounds
                bar_m = dt.hour * 60 + dt.minute
                tag = classify_bar_session(dt, exchange=exchange, segment=segment)
                if tag == "pre_open":
                    pre_session_bars += 1
                elif tag == "post_close":
                    post_session_bars += 1
                else:
                    in_session_bars += 1
                    bucket_start = open_m + ((bar_m - open_m) // count) * count
                    session_buckets.setdefault(day_d, set()).add(bucket_start)
            except ValueError:
                pass
        else:
            in_session_bars += 1

    missing_intraday_bars = 0
    incomplete_sessions = 0
    expected_bars_in_sessions = 0
    intraday_gaps: List[Dict[str, Any]] = []

    if is_intraday:
        for day_d in sorted(session_buckets.keys()):
            open_m, close_m = bounds_cache[day_d]
            expected_starts = list(range(open_m, close_m, count))
            expected_bars_in_sessions += len(expected_starts)
            present = session_buckets[day_d]
            missing_mins = [m for m in expected_starts if m not in present]
            if missing_mins:
                incomplete_sessions += 1
                missing_intraday_bars += len(missing_mins)
                # Compress missing bucket start minutes into contiguous ranges
                run_start = missing_mins[0]
                run_prev = missing_mins[0]
                for m in missing_mins[1:]:
                    if m == run_prev + count:
                        run_prev = m
                    else:
                        if len(intraday_gaps) < 50:
                            sh, sm = divmod(run_start, 60)
                            eh, em = divmod(run_prev, 60)
                            intraday_gaps.append(
                                {
                                    "trade_date": day_d.isoformat(),
                                    "from_ts": f"{day_d.isoformat()}T{sh:02d}:{sm:02d}:00+05:30",
                                    "to_ts": f"{day_d.isoformat()}T{eh:02d}:{em:02d}:00+05:30",
                                    "missing_bars": ((run_prev - run_start) // count) + 1,
                                }
                            )
                        run_start = m
                        run_prev = m
                if len(intraday_gaps) < 50:
                    sh, sm = divmod(run_start, 60)
                    eh, em = divmod(run_prev, 60)
                    intraday_gaps.append(
                        {
                            "trade_date": day_d.isoformat(),
                            "from_ts": f"{day_d.isoformat()}T{sh:02d}:{sm:02d}:00+05:30",
                            "to_ts": f"{day_d.isoformat()}T{eh:02d}:{em:02d}:00+05:30",
                            "missing_bars": ((run_prev - run_start) // count) + 1,
                        }
                    )

    miss_cnt = len(missing_dates or [])
    if is_intraday:
        default_open_m, default_close_m = session_bounds_minutes(exchange, segment=segment)
        default_per_day = max(1, math.ceil((default_close_m - default_open_m) / count))
        total_expected = max(1, expected_bars_in_sessions + miss_cnt * default_per_day)
        completeness_pct = round(min(100.0, (in_session_bars / total_expected) * 100.0), 2)
    else:
        total_expected = max(1, total + miss_cnt)
        completeness_pct = round(min(100.0, (total / total_expected) * 100.0), 2)

    penalties = (
        min(35.0, (non_pos / total) * 200.0)
        + min(25.0, (invalid_ohlc / total) * 150.0)
        + min(15.0, (dup_ts / total) * 150.0)
        + (min(15.0, extreme_jumps * 5.0) if not skip_ca_jump_check else 0.0)
        + min(10.0, (miss_cnt / max(1, total)) * 60.0)
        + (
            min(25.0, (missing_intraday_bars / max(1, expected_bars_in_sessions)) * 100.0)
            if (is_intraday and missing_intraday_bars > 0)
            else 0.0
        )
        + (
            min(10.0, ((pre_session_bars + post_session_bars) / total) * 100.0)
            if (is_intraday and (pre_session_bars + post_session_bars) > 0)
            else 0.0
        )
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
    if is_intraday and missing_intraday_bars > 0:
        warnings.append(
            f"{missing_intraday_bars} missing intraday {timeframe} bar(s) across {incomplete_sessions} session(s) (completeness {completeness_pct}%)."
        )
    if is_intraday and (pre_session_bars > 0 or post_session_bars > 0):
        warnings.append(
            f"Detected {pre_session_bars} pre-open and {post_session_bars} post-close out-of-session bar(s)."
        )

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
        "missing_intraday_bars": missing_intraday_bars,
        "incomplete_sessions": incomplete_sessions,
        "pre_session_bars": pre_session_bars,
        "post_session_bars": post_session_bars,
        "in_session_bars": in_session_bars,
        "expected_bars_in_sessions": expected_bars_in_sessions,
        "completeness_pct": completeness_pct,
        "intraday_gaps": intraday_gaps,
        "quality_score": score,
        "warnings": warnings,
    }



class HistoricalQualityMixin:
    """Data-quality diagnostics and corporate-action adjustment consistency checks."""

    def get_data_quality(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        provider: Optional[str] = None,
        adjustment_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Inspect local OHLCV data quality, provenance, and corporate action lineage."""
        from core.historical.adjustments.corporate_actions import (
            _normalize_adjustment_mode,
            build_data_adjustment_summary,
            default_adjustment_mode,
            detect_unadjusted_corporate_actions,
        )

        clean_sym = _normalize_symbol(symbol)
        clean_exch = (exchange or "NSE").strip().upper()
        tf = normalize_timeframe(timeframe)
        base_tf = resolve_base_timeframe(tf)
        eff_mode = _normalize_adjustment_mode(
            adjustment_mode or default_adjustment_mode(clean_sym, clean_exch, timeframe=tf)
        )
        recs = self.get_records(
            symbol=clean_sym,
            exchange=clean_exch,
            timeframe=tf,
            from_date=from_date,
            to_date=to_date,
            view="full",
            provider=provider,
            adjustment_mode=eff_mode,
        )
        hist = self.get_asset_history(
            clean_sym,
            clean_exch,
            base_tf,
            provider=provider,
            adjustment_mode=eff_mode,
        )
        rows = recs.get("rows") or []
        missing_dates = list(hist.get("missing_dates") or []) if hist else []
        quality = compute_data_quality_score(
            rows,
            timeframe=tf,
            exchange=clean_exch,
            missing_dates=missing_dates,
            symbol=clean_sym,
        )
        actions = self.list_corporate_actions(clean_sym, clean_exch)
        sync_status = self.get_corporate_action_sync_status(clean_sym, clean_exch)
        eff_prov = (hist or {}).get("provider") or provider or "unknown"
        disc_report = detect_unadjusted_corporate_actions(
            rows,
            actions,
            adjustment_mode=eff_mode,
            symbol=clean_sym,
            exchange=clean_exch,
            timeframe=tf,
        )
        data_adj = build_data_adjustment_summary(
            rows,
            actions,
            symbol=clean_sym,
            exchange=clean_exch,
            timeframe=tf,
            provider=eff_prov,
            adjustment_mode=eff_mode,
            sync_meta=sync_status,
            discontinuity_report=disc_report,
        )
        return {
            "ok": True,
            "symbol": clean_sym,
            "exchange": clean_exch,
            "timeframe": tf,
            "provider": eff_prov,
            "adjustment_mode": eff_mode,
            "storage_backend": recs.get("storage_backend", "sqlite"),
            "corporate_actions_count": len(actions),
            "corporate_actions": actions,
            "corporate_actions_sync": sync_status,
            "data_adjustment": data_adj,
            **quality,
        }

    def check_adjustment_consistency(
        self,
        symbols: List[str],
        exchange: str = "NSE",
        timeframe: str = "1day",
    ) -> Dict[str, Any]:
        """
        Verify whether a set of symbols share a consistent adjustment_mode and provider
        in local history so portfolio backtests never silently mix raw and adjusted series.
        """
        clean_exch = (exchange or "NSE").strip().upper()
        base_tf = resolve_base_timeframe(timeframe)
        modes_by_symbol: Dict[str, str] = {}
        providers_by_symbol: Dict[str, str] = {}
        for sym in symbols:
            clean_sym = _normalize_symbol(sym)
            hist = self.get_asset_history(clean_sym, clean_exch, base_tf)
            if hist:
                modes_by_symbol[clean_sym] = str(hist.get("adjustment_mode") or "raw")
                providers_by_symbol[clean_sym] = str(hist.get("provider") or "unknown")
        distinct_modes = sorted(set(modes_by_symbol.values()))
        distinct_providers = sorted(set(providers_by_symbol.values()))
        mixed_modes = len(distinct_modes) > 1
        warning = (
            f"Mixed adjustment modes detected across symbols ({', '.join(distinct_modes)}). "
            "Re-download symbols under a single consistent adjustment_mode for apples-to-apples backtesting."
            if mixed_modes
            else None
        )
        return {
            "consistent": not mixed_modes,
            "distinct_adjustment_modes": distinct_modes,
            "distinct_providers": distinct_providers,
            "modes_by_symbol": modes_by_symbol,
            "providers_by_symbol": providers_by_symbol,
            "warning": warning,
        }
