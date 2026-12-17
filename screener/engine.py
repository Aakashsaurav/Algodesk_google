"""
screener/engine.py
==================
Orchestrates point-in-time ("As-Of Date") zero-lookahead multi-symbol market scans
across named universes (NIFTY 50, NIFTY F&O, NIFTY 500, etc.) using drop-in
`.py` screens and IndicatorToolkit.
"""

from __future__ import annotations

import math
import re
import threading
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from config import IST_TZ, config
from core.calendar import is_trading_day
import hashlib
import json
from core.historical import (
    HistoricalDataManager,
    UnadjustedCorporateActionError,
    _parse_iso_date,
    build_data_adjustment_summary,
    default_adjustment_mode,
    enforce_corporate_action_guard,
    historical_data_manager,
    normalize_timeframe,
    parse_timeframe,
    resample_ohlcv_rows,
    resolve_base_timeframe,
)
from core.jobs import JobCancelledError
from indicators.toolkit import (
    CANONICAL_INDICATOR_BACKEND,
    IndicatorToolkit,
    available_backends,
    build_indicator_backend_manifest,
    compute_min_warmup_bars,
    make_historical_benchmark_resolver,
    resolve_indicator_backend,
)
from screener.base import ColumnSpec
from screener.nse_universe_sync import nse_universe_sync
from screener.registry import ScreenRegistry, screen_registry
from screener.sr_engine import filter_complete_weekly_candles, short_tf_label, slice_candles_as_of
from screener.universes import UniverseResolver, universe_resolver


def count_stale_trading_days(last_bar_date: str, ref_date: date, exchange: str = "NSE") -> int:
    """Count completed exchange trading days strictly after `last_bar_date` up to `ref_date`."""
    try:
        last_d = date.fromisoformat(str(last_bar_date)[:10])
    except Exception:
        return 0
    if last_d >= ref_date:
        return 0
    count = 0
    cur = last_d + timedelta(days=1)
    while cur <= ref_date:
        if is_trading_day(cur, exchange=exchange):
            count += 1
        cur += timedelta(days=1)
    return count


def _price_adjustment_note(adj_mode: str) -> str:
    mode = (adj_mode or "raw").strip().lower()
    if mode == "split_adjusted":
        return (
            "Split-adjusted historical OHLCV preserved without dividend total-return distortion; "
            "incomplete weekly candles excluded as of as_of_date."
        )
    if mode == "total_return":
        return (
            "Total-return adjusted historical OHLCV (splits and dividends); "
            "incomplete weekly candles excluded as of as_of_date."
        )
    return (
        "Raw unadjusted OHLCV bars used (no corporate-action adjustment applied); "
        "incomplete weekly candles excluded as of as_of_date."
    )


_OPTION_SYMBOL_RE = re.compile(r"(?:\d+(?:\.\d+)?(?:CE|PE)$|\bOPT(?:STK|IDX)?\b)", re.IGNORECASE)
_FUTURES_SYMBOL_RE = re.compile(r"(?:FUT$|\d{2}[A-Z]{3}FUT$)", re.IGNORECASE)

OPTIONS_EXCLUDED_NOTICE = (
    "Option-premium contracts (CE/PE/OPT) are excluded from Support & Resistance screening; "
    "evaluate structural zones on the underlying cash equity or futures contract instead."
)


def is_option_contract(symbol: str, instrument_type: Optional[str] = None) -> bool:
    """Detect NSE/BSE option contracts (CE/PE/OPT) without misclassifying cash equities."""
    itype = str(instrument_type or "").strip().upper()
    if itype in {"CE", "PE", "OPT", "OPTSTK", "OPTIDX"} or itype.startswith("OPT"):
        return True
    clean = str(symbol or "").strip().upper()
    if not clean:
        return False
    return bool(_OPTION_SYMBOL_RE.search(clean))


def is_futures_contract(symbol: str, instrument_type: Optional[str] = None) -> bool:
    """Detect NSE/BSE futures contracts (FUT/FUTSTK/FUTIDX)."""
    itype = str(instrument_type or "").strip().upper()
    if itype.startswith("FUT"):
        return True
    clean = str(symbol or "").strip().upper()
    return bool(clean and _FUTURES_SYMBOL_RE.search(clean))


def normalize_segments(segments: Optional[List[str]]) -> Tuple[List[str], bool]:
    """
    Normalize requested market segments into canonical ['EQ'], ['FUT'], or ['EQ', 'FUT'].
    Returns `(normalized_segments, options_requested)`.
    """
    if not segments:
        return ["EQ"], False
    out: List[str] = []
    options_requested = False
    for raw in segments:
        tok = str(raw or "").strip().upper()
        if tok in {"OPT", "OPTIONS", "CE", "PE", "OPTSTK", "OPTIDX"}:
            options_requested = True
            continue
        if tok in {"EQ", "EQUITY", "CASH", "SPOT"}:
            if "EQ" not in out:
                out.append("EQ")
        elif tok in {"FUT", "FUTURES", "FUTSTK", "FUTIDX", "FNO_FUT"}:
            if "FUT" not in out:
                out.append("FUT")
        elif tok in {"EQ+FUT", "EQ_FUT", "ALL"}:
            for item in ("EQ", "FUT"):
                if item not in out:
                    out.append(item)
    return (out or ["EQ"]), options_requested


def compute_auto_lookback_days(required_bars: int, timeframe: str) -> int:
    """
    Convert required indicator bar count into calendar days before As-Of Date,
    accounting for weekends, NSE holidays (~250 trading days/yr), and NSE
    intraday session length (375 minutes/day = 09:15–15:30 IST).
    """
    count, unit = parse_timeframe(timeframe)
    bars = max(15, int(required_bars or 60))

    if unit == "minute":
        bars_per_day = max(1, 375 // count)
        trading_days = math.ceil(bars / float(bars_per_day)) + 2
        return max(7, min(730, math.ceil(trading_days * 1.6) + 5))
    if unit == "week":
        return max(90, min(4500, bars * 7 * count + 28))
    if unit == "month":
        return max(180, min(5475, bars * 32 * count + 45))
    # Daily / N-day bars (~250 trading days/365 calendar days ≈ 1.46x + holiday buffer)
    return max(45, min(4500, math.ceil(bars * count * 1.55) + 15))


def _infer_columns_from_metrics(sample_metrics: Dict[str, Any]) -> List[ColumnSpec]:
    """Auto-generate clean table columns for custom `.py` screens that don't define `get_columns()`."""
    cols: List[ColumnSpec] = []
    for k, v in sample_metrics.items():
        if k in {"symbol", "exchange", "bars", "last_date", "close", "change_pct", "signal", "tags", "score", "matched", "api_calls"}:
            continue
        label = k.replace("_", " ").upper() if len(k) <= 6 else k.replace("_", " ").title()
        if isinstance(v, bool) or isinstance(v, str):
            fmt = "badge" if k.lower() in {"supertrend", "trend", "bias", "regime", "state"} else "text"
            cols.append(ColumnSpec(key=k, label=label, fmt=fmt, decimals=0, align="left"))
        elif k.endswith("_pct") or "pct" in k.lower():
            fmt = "signed_pct" if ("dist" in k.lower() or "chg" in k.lower() or "ret" in k.lower()) else "pct"
            cols.append(ColumnSpec(key=k, label=label, fmt=fmt, decimals=2, align="right"))
        elif "ratio" in k.lower() and "vol" in k.lower():
            cols.append(ColumnSpec(key=k, label=label, fmt="ratio", decimals=2, align="right"))
        else:
            cols.append(ColumnSpec(key=k, label=label, fmt="number", decimals=2, align="right"))
    return cols


def _normalize_as_of_time(raw_time: Optional[str]) -> Optional[str]:
    """Validate and normalize an IST time string ('HH:MM' or 'HH:MM:SS') to 'HH:MM:SS'."""
    if raw_time is None:
        return None
    text = str(raw_time).strip()
    if not text:
        return None
    # Strip trailing timezone suffix if present (e.g. '10:30:00+05:30' or '10:30Z')
    for sep in ("+", "Z", "z"):
        if sep in text:
            text = text.split(sep, 1)[0].strip()
    parts = text.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"Invalid as_of_time '{raw_time}'. Expected HH:MM or HH:MM:SS (IST).")
    try:
        hh = int(parts[0])
        mm = int(parts[1])
        ss = int(parts[2]) if len(parts) == 3 else 0
    except ValueError as exc:
        raise ValueError(f"Invalid as_of_time '{raw_time}'. Expected HH:MM or HH:MM:SS (IST).") from exc
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        raise ValueError(f"Invalid as_of_time '{raw_time}'. Hours must be 00-23 and minutes/seconds 00-59.")
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def parse_as_of_boundary(
    as_of_date: Optional[str],
    as_of_time: Optional[str] = None,
    *,
    default_date: date,
) -> Tuple[date, Optional[str]]:
    """
    Parse optional `as_of_date` (YYYY-MM-DD or YYYY-MM-DDTHH:MM[:SS]) and optional
    `as_of_time` (HH:MM[:SS] IST) into `(effective_date, normalized_time_or_None)`.
    """
    raw_d = str(as_of_date or "").strip()
    embedded_time: Optional[str] = None
    date_part: Optional[str] = None
    if raw_d:
        if "T" in raw_d:
            date_part, embedded_time = raw_d.split("T", 1)
        elif " " in raw_d:
            date_part, embedded_time = raw_d.split(" ", 1)
        else:
            date_part = raw_d
    eff_d = _parse_iso_date(date_part, default=default_date)
    if eff_d > default_date:
        eff_d = default_date
    eff_t = _normalize_as_of_time(as_of_time if (as_of_time is not None and str(as_of_time).strip()) else embedded_time)
    return eff_d, eff_t


def _parse_hhmm_minutes(hhmmss: str) -> Optional[int]:
    """Convert 'HH:MM' or 'HH:MM:SS' into minutes from midnight."""
    parts = str(hhmmss or "").split(":")
    if len(parts) < 2:
        return None
    try:
        return int(parts[0]) * 60 + int(parts[1])
    except ValueError:
        return None


def _session_bounds_minutes(exchange: str) -> Tuple[int, int]:
    """Return (session_open_min, session_close_min) in IST minutes from midnight."""
    ex = (exchange or "NSE").strip().upper()
    if ex in {"MCX", "MCX_FO"}:
        return (9 * 60, 23 * 60 + 30)
    return (9 * 60 + 15, 15 * 60 + 30)


def filter_candles_as_of_datetime(
    rows: List[Dict[str, Any]],
    to_date: str,
    as_of_time: Optional[str] = None,
    *,
    is_intraday: bool = False,
) -> List[Dict[str, Any]]:
    """
    Strictly enforce zero-lookahead As-Of Date (and intraday As-Of Time IST) boundary.
    For intraday series (`is_intraday=True`) when `as_of_time` ('HH:MM:SS') is set,
    any bar on `to_date` whose IST timestamp time exceeds `as_of_time` is excluded.
    """
    out: List[Dict[str, Any]] = []
    for r in rows:
        ts_raw = str(r.get("ts_ist") or "")
        td = str(r.get("trade_date") or ts_raw[:10])[:10]
        if not td or td > to_date:
            continue
        if is_intraday and as_of_time and td == to_date and len(ts_raw) >= 16 and ts_raw[10] in ("T", " "):
            bar_t = ts_raw[11:19]
            if len(bar_t) == 5:
                bar_t = f"{bar_t}:00"
            if bar_t > as_of_time:
                continue
        out.append(r)
    return out


def filter_completed_intraday_bars(
    raw_1m_rows: List[Dict[str, Any]],
    target_tf: str,
    to_date: str,
    as_of_time: Optional[str] = None,
    *,
    exchange: str = "NSE",
    now_ist: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """
    Filter 1-minute bars (or pre-resampled intraday bars) so that after resampling
    to `target_tf` (e.g. `5minute`, `15minute`, `60minute`), EVERY bar is a
    **completed** regular-session candle as of `(to_date, as_of_time)`:

    1. Drops stray pre-open (< 09:15 NSE / < 09:00 MCX) and post-close auction
       ticks (>= 15:30 NSE / >= 23:30 MCX) that would otherwise form fake 1-minute
       stub buckets (e.g. a bogus `15:30:00` 5-minute candle).
    2. For `<N>minute` with `N >= 2`, a candle starting at `bucket_start` finishes
       at its last constituent 1-minute bar `min(bucket_start + N - 1, session_close - 1)`.
       At `as_of_time = '10:30'`, the `10:25–10:29` bar (`last_1m = 10:29 <= 10:30`)
       is complete and included, while the `10:30–10:34` bar (`last_1m = 10:34 > 10:30`)
       is incomplete and excluded (no partial 1-minute stub bar!).
    3. When `as_of_time` is omitted and `to_date` is today during live session
       hours, also excludes the currently-forming trailing candle using `now_ist`.
    """
    count, unit = parse_timeframe(target_tf)
    if unit != "minute":
        return filter_candles_as_of_datetime(raw_1m_rows, to_date, as_of_time, is_intraday=False)

    open_min, close_min = _session_bounds_minutes(exchange)
    eff_cutoff_min: Optional[int] = None
    if as_of_time:
        eff_cutoff_min = _parse_hhmm_minutes(as_of_time)
    else:
        cur_dt = now_ist or datetime.now(tz=IST_TZ)
        if to_date == cur_dt.date().isoformat():
            cur_min = cur_dt.hour * 60 + cur_dt.minute
            if open_min <= cur_min < close_min:
                # During live market hours, the current minute `cur_min` is still forming
                # until `cur_min + 1:00`, so the latest *completed* 1m bar is `cur_min - 1`.
                eff_cutoff_min = cur_min - 1

    out: List[Dict[str, Any]] = []
    step = max(1, int(count))
    for r in raw_1m_rows:
        ts_raw = str(r.get("ts_ist") or "")
        td = str(r.get("trade_date") or ts_raw[:10])[:10]
        if not td or td > to_date:
            continue
        if len(ts_raw) >= 16 and ts_raw[10] in ("T", " "):
            bar_min = _parse_hhmm_minutes(ts_raw[11:16])
            if bar_min is not None:
                # Drop pre-open and post-close stray ticks for resampled intraday timeframes
                if step > 1 and (bar_min < open_min or bar_min >= close_min):
                    continue
                if td == to_date and eff_cutoff_min is not None:
                    if step == 1:
                        if bar_min > eff_cutoff_min:
                            continue
                    else:
                        if bar_min >= open_min:
                            bucket_start = open_min + ((bar_min - open_min) // step) * step
                        else:
                            bucket_start = (bar_min // step) * step
                        bucket_last_1m = min(bucket_start + step - 1, close_min - 1)
                        if bucket_last_1m > eff_cutoff_min:
                            continue
        out.append(r)
    return out



class ScreenerEngine:
    """Point-in-time multi-universe market screener with hot-reloaded `.py` screens."""

    def __init__(
        self,
        hist_manager: Optional[HistoricalDataManager] = None,
        registry: Optional[ScreenRegistry] = None,
        universes: Optional[UniverseResolver] = None,
    ) -> None:
        self._hist = hist_manager or historical_data_manager
        self._registry = registry or screen_registry
        self._universes = universes or universe_resolver

    def _resolve_fno_eligible_set(self) -> set[str]:
        """Resolve NSE F&O eligible underlying symbols from local CSV/SQLite without network calls."""
        fno_syms: set[str] = set()
        try:
            csv_syms, _ = nse_universe_sync.read_universe_csv("NIFTY_FNO")
            for s in csv_syms:
                fno_syms.add(str(s).strip().upper())
        except Exception:
            pass
        return fno_syms

    def _expand_segment_targets(
        self,
        *,
        clean_symbols: List[str],
        exchanges: List[str],
        segments: List[str],
        as_of_date: str,
    ) -> Tuple[List[Dict[str, Any]], int, List[Dict[str, str]]]:
        """
        Expand symbols into segment-tagged scan targets (`EQ` and/or active `FUT` contracts)
        across requested exchanges (`NSE`, `BSE`), strictly excluding option contracts and
        never silently stitching across futures expiries.
        """
        targets: List[Dict[str, Any]] = []
        excluded_options = 0
        missing_contracts: List[Dict[str, str]] = []
        seen_keys: set[Tuple[str, str, str]] = set()

        include_eq = "EQ" in segments
        include_fut = "FUT" in segments

        try:
            from core.instruments import instrument_index
        except Exception:
            instrument_index = None  # type: ignore[assignment]

        for raw_sym in clean_symbols:
            sym_u = str(raw_sym or "").strip().upper()
            if not sym_u:
                continue
            if is_option_contract(sym_u):
                excluded_options += 1
                continue

            sym_is_fut = is_futures_contract(sym_u)
            for exch in exchanges:
                ex_u = str(exch or "NSE").strip().upper()
                if sym_is_fut:
                    if include_fut:
                        fut_exch = "BFO" if ex_u in {"BSE", "BFO"} else "NFO"
                        key = (sym_u, fut_exch, "FUT")
                        if key not in seen_keys:
                            seen_keys.add(key)
                            expiry_val = None
                            if instrument_index is not None:
                                try:
                                    c_obj = instrument_index.get_contract(sym_u, exchange=fut_exch)
                                    if c_obj is not None:
                                        expiry_val = c_obj.expiry
                                except Exception:
                                    pass
                            targets.append(
                                {
                                    "symbol": sym_u,
                                    "underlying": sym_u,
                                    "exchange": fut_exch,
                                    "instrument_category": "FUT",
                                    "contract_expiry": expiry_val,
                                }
                            )
                    continue

                if include_eq:
                    eq_exch = "BSE" if ex_u in {"BSE", "BFO"} else "NSE"
                    key = (sym_u, eq_exch, "EQ")
                    if key not in seen_keys:
                        seen_keys.add(key)
                        targets.append(
                            {
                                "symbol": sym_u,
                                "underlying": sym_u,
                                "exchange": eq_exch,
                                "instrument_category": "EQ",
                                "contract_expiry": None,
                            }
                        )

                if include_fut:
                    fut_exch = "BFO" if ex_u in {"BSE", "BFO"} else "NFO"
                    found_fut = False
                    if instrument_index is not None:
                        try:
                            fno_out = instrument_index.list_fno_contracts(
                                underlying=sym_u,
                                exchange=fut_exch,
                                contract_type="FUT",
                                include_expired=False,
                                limit=6,
                            )
                            contracts = [
                                c for c in (fno_out.get("contracts") or [])
                                if str(c.get("asset_symbol") or "").strip().upper() == sym_u
                                and not is_option_contract(
                                    str(c.get("trading_symbol") or ""),
                                    str(c.get("instrument_type") or ""),
                                )
                            ]
                            # Sort by nearest expiry first; keep active contracts distinct (no stitching)
                            contracts.sort(key=lambda c: str(c.get("expiry") or "9999-12-31"))
                            for c in contracts[:2]:
                                c_sym = str(c.get("trading_symbol") or "").strip().upper()
                                if not c_sym:
                                    continue
                                key = (c_sym, fut_exch, "FUT")
                                if key not in seen_keys:
                                    seen_keys.add(key)
                                    targets.append(
                                        {
                                            "symbol": c_sym,
                                            "underlying": sym_u,
                                            "exchange": fut_exch,
                                            "instrument_category": "FUT",
                                            "contract_expiry": c.get("expiry"),
                                            "instrument_key": c.get("instrument_key"),
                                        }
                                    )
                                    found_fut = True
                        except Exception:
                            found_fut = False

                    if not found_fut:
                        missing_contracts.append(
                            {
                                "symbol": sym_u,
                                "exchange": fut_exch,
                                "timeframe": "ALL",
                                "canonical_timeframe": "ALL",
                                "reason": (
                                    f"No active {fut_exch} futures contract found in local instrument master for {sym_u} "
                                    f"as of {as_of_date} (sync instrument master to screen FUT contracts)."
                                ),
                            }
                        )

        return targets, excluded_options, missing_contracts

    def _load_candles(
        self,
        *,
        symbol: str,
        exchange: str,
        timeframe: str,
        from_date: str,
        to_date: str,
        as_of_time: Optional[str] = None,
        provider: str,
        adjustment_mode: Optional[str] = None,
        fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
    ):
        today_iso = datetime.now(tz=IST_TZ).date().isoformat()
        target_tf_pre = normalize_timeframe(timeframe)
        base_tf_pre = resolve_base_timeframe(target_tf_pre)
        clean_sym_pre = str(symbol or "").strip().upper()
        clean_exch_pre = (exchange or "NSE").strip().upper()

        # Zero-API path: When the Nifty 500 Intraday WS Hub is actively streaming this symbol
        # and the scan is for today (latest / intraday as_of_time on today), read directly from
        # the locally persisted + live WebSocket 1-minute store with ZERO outbound REST calls!
        if fetcher is None and to_date == today_iso:
            try:
                from core.intraday_ws_hub import intraday_ws_hub

                if intraday_ws_hub.is_symbol_live_covered(clean_sym_pre, clean_exch_pre, provider):
                    intraday_ws_hub.flush_dirty_bars([clean_sym_pre])
                    if base_tf_pre == "1minute":
                        rec_1m = self._hist.get_records(
                            symbol=clean_sym_pre,
                            exchange=clean_exch_pre,
                            timeframe="1minute",
                            from_date=None,
                            to_date=to_date,
                            view="full",
                            provider=provider,
                            adjustment_mode="raw",
                        )
                        raw_1m_all = intraday_ws_hub.merge_today_1m_bars(
                            rec_1m.get("rows", []),
                            clean_sym_pre,
                            include_forming=False,
                        )
                        raw_1m = filter_completed_intraday_bars(
                            raw_1m_all,
                            target_tf_pre,
                            to_date,
                            as_of_time,
                            exchange=clean_exch_pre,
                        )
                        rows = (
                            resample_ohlcv_rows(raw_1m, target_tf_pre, exchange=clean_exch_pre)
                            if target_tf_pre != "1minute"
                            else raw_1m
                        )
                        dl_meta = {
                            "ok": True,
                            "symbol": clean_sym_pre,
                            "exchange": clean_exch_pre,
                            "timeframe": target_tf_pre,
                            "base_timeframe": "1minute",
                            "provider": provider,
                            "adjustment_mode": "raw",
                            "api_calls_made": 0,
                            "existing_days_skipped": 1,
                            "cache_hit_only": True,
                            "ws_hub_backed": True,
                        }
                        return rows, dl_meta
                    elif base_tf_pre == "1day":
                        rec_1d = self._hist.get_records(
                            symbol=clean_sym_pre,
                            exchange=clean_exch_pre,
                            timeframe="1day",
                            from_date=None,
                            to_date=to_date,
                            view="full",
                            provider=provider,
                            adjustment_mode=adjustment_mode,
                        )
                        rows_1d = list(rec_1d.get("rows", []))
                        rec_1m_today = self._hist.get_records(
                            symbol=clean_sym_pre,
                            exchange=clean_exch_pre,
                            timeframe="1minute",
                            from_date=today_iso,
                            to_date=today_iso,
                            view="full",
                            provider=provider,
                            adjustment_mode="raw",
                        )
                        today_1d = intraday_ws_hub.synthesize_today_1d_bar(
                            clean_sym_pre,
                            rec_1m_today.get("rows", []),
                        )
                        if today_1d is not None:
                            by_td = {str(r.get("trade_date") or str(r.get("ts_ist", ""))[:10])[:10]: r for r in rows_1d}
                            by_td[today_iso] = today_1d
                            rows_1d = [by_td[k] for k in sorted(by_td.keys())]
                        if rows_1d:
                            rows = (
                                resample_ohlcv_rows(rows_1d, target_tf_pre, exchange=clean_exch_pre)
                                if target_tf_pre != "1day"
                                else rows_1d
                            )
                            dl_meta = {
                                "ok": True,
                                "symbol": clean_sym_pre,
                                "exchange": clean_exch_pre,
                                "timeframe": target_tf_pre,
                                "base_timeframe": "1day",
                                "provider": provider,
                                "adjustment_mode": rec_1d.get("adjustment_mode") or adjustment_mode or "raw",
                                "api_calls_made": 0,
                                "existing_days_skipped": len(rows_1d),
                                "cache_hit_only": True,
                                "ws_hub_backed": True,
                            }
                            return rows, dl_meta
            except Exception:
                pass

        eff_requested_adj = (
            adjustment_mode
            if adjustment_mode is not None
            else default_adjustment_mode(clean_sym_pre, clean_exch_pre, target_tf_pre)
        )
        dl_kwargs: Dict[str, Any] = {
            "symbol": symbol,
            "exchange": exchange,
            "timeframe": timeframe,
            "from_date": from_date,
            "to_date": to_date,
            "provider": provider,
            "fetcher": fetcher,
            "adjustment_mode": eff_requested_adj,
            "refresh_today_intraday": (fetcher is None and base_tf_pre == "1minute" and to_date == today_iso and not as_of_time),
        }
        dl_meta = self._hist.download(**dl_kwargs)
        eff_adj = dl_meta.get("adjustment_mode") or eff_requested_adj
        eff_prov = dl_meta.get("provider") or provider
        target_tf = normalize_timeframe(dl_meta["timeframe"])
        base_tf = resolve_base_timeframe(target_tf)

        # For any resampled intraday timeframe (e.g. 5m, 15m, 60m), read canonical
        # 1minute bars and strictly filter to COMPLETED regular-session candles
        # BEFORE resampling so neither future ticks nor partial/post-close stub bars
        # can corrupt volume, close, or indicator values.
        if base_tf == "1minute" and target_tf != "1minute":
            rec_1m = self._hist.get_records(
                symbol=dl_meta["symbol"],
                exchange=dl_meta["exchange"],
                timeframe="1minute",
                from_date=None,
                to_date=to_date,
                view="full",
                provider=eff_prov,
                adjustment_mode=eff_adj,
            )
            raw_1m_all = rec_1m.get("rows", [])
            if raw_1m_all:
                raw_1m = filter_completed_intraday_bars(
                    raw_1m_all,
                    target_tf,
                    to_date,
                    as_of_time,
                    exchange=dl_meta["exchange"],
                )
                rows = resample_ohlcv_rows(raw_1m, target_tf, exchange=dl_meta["exchange"])
                dl_meta["adjustment_mode"] = rec_1m.get("adjustment_mode") or eff_adj or "raw"
                return rows, dl_meta

        # Read ALL locally cached bars <= to_date (zero extra API calls) so recursive
        # indicators like Slow EMA (200/233), Wilder RSI, and ADX achieve maximum convergence.
        records = self._hist.get_records(
            symbol=dl_meta["symbol"],
            exchange=dl_meta["exchange"],
            timeframe=dl_meta["timeframe"],
            from_date=None,
            to_date=to_date,
            view="full",
            provider=eff_prov,
            adjustment_mode=eff_adj,
        )
        dl_meta["adjustment_mode"] = records.get("adjustment_mode") or eff_adj or "raw"
        rows_out = records.get("rows", [])
        if base_tf == "1minute":
            rows_out = filter_completed_intraday_bars(
                rows_out,
                target_tf,
                to_date,
                as_of_time,
                exchange=dl_meta["exchange"],
            )
        return rows_out, dl_meta

    def _scan_multi_timeframe(
        self,
        *,
        screen: Any,
        resolved_params: Dict[str, Any],
        clean_symbols: List[str],
        uni_bundle: Dict[str, Any],
        eff_exch: str,
        target_tfs: List[str],
        eff_end_d: date,
        eff_as_of_time: Optional[str],
        today_ist: date,
        eff_provider: str,
        lookback_days: Optional[int],
        fetcher: Optional[Callable[..., List[Dict[str, Any]]]],
        progress_cb: Optional[Callable[[int, int, str], None]],
        cancel_event: Optional[threading.Event],
        segments: Optional[List[str]] = None,
        exchanges: Optional[List[str]] = None,
        adjustment_mode: Optional[str] = None,
        max_stale_trading_days: int = 3,
    ) -> Dict[str, Any]:
        """
        Multi-timeframe orchestration layer reusing canonical base series:
        - Fetches `1minute` base data ONCE per symbol for 5m / 15m / 1h.
        - Fetches `1day` base data ONCE per symbol for 1d / 1w.
        - Derives all higher timeframes in-memory via `resample_ohlcv_rows`
          and strictly excludes incomplete weekly candles for point-in-time accuracy.
        - Supports EQ and active NSE/BSE FUT contracts while explicitly excluding
          option-premium contracts.
        - Reports missing `(symbol, timeframe, reason)` explicitly without
          fabricating candles or silently substituting daily data for intraday.
        """
        to_date = eff_end_d.isoformat()
        eff_segments, options_requested = normalize_segments(segments)
        eff_exchanges = [
            str(e).strip().upper()
            for e in (exchanges if (exchanges and len(exchanges) > 0) else [eff_exch])
            if str(e).strip()
        ] or [eff_exch]

        targets, excluded_options, missing_contracts = self._expand_segment_targets(
            clean_symbols=clean_symbols,
            exchanges=eff_exchanges,
            segments=eff_segments,
            as_of_date=to_date,
        )

        intraday_tfs = [t for t in target_tfs if resolve_base_timeframe(t) == "1minute"]
        daily_tfs = [t for t in target_tfs if resolve_base_timeframe(t) == "1day"]

        def _req_bars_for(tf_name: str) -> int:
            if hasattr(screen, "required_bars_for_timeframe"):
                return int(screen.required_bars_for_timeframe(tf_name, resolved_params))
            return int(screen.required_bars(resolved_params))

        intra_days = 0
        if intraday_tfs:
            intra_days = max(compute_auto_lookback_days(_req_bars_for(t), t) for t in intraday_tfs)
            if lookback_days is not None and int(lookback_days) > 0:
                intra_days = max(intra_days, min(int(lookback_days), 180))
        daily_days = 0
        if daily_tfs:
            daily_days = max(compute_auto_lookback_days(_req_bars_for(t), t) for t in daily_tfs)
            if lookback_days is not None and int(lookback_days) > 0:
                daily_days = max(daily_days, min(int(lookback_days), 3650))

        intra_from_date = (eff_end_d - timedelta(days=intra_days)).isoformat() if intra_days > 0 else to_date
        daily_from_date = (eff_end_d - timedelta(days=daily_days)).isoformat() if daily_days > 0 else to_date
        overall_from_date = min(
            [d for d in (intra_from_date if intraday_tfs else None, daily_from_date if daily_tfs else None) if d]
            or [to_date]
        )

        fno_set = self._resolve_fno_eligible_set()
        declared_cols = screen.get_columns(resolved_params)

        all_rows: List[Dict[str, Any]] = []
        missing_data: List[Dict[str, str]] = list(missing_contracts)
        errors: List[Dict[str, str]] = []
        evaluated_symbols = 0
        total_api_calls = 0
        total_cached_skipped = 0

        observed_adj_modes: set[str] = set()
        total = len(targets)
        for idx, target in enumerate(targets):
            sym = target["symbol"]
            target_exch = target["exchange"]
            inst_cat = target["instrument_category"]
            contract_expiry = target.get("contract_expiry")
            underlying = target.get("underlying") or sym

            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError(f"Screener cancelled at {idx}/{total} ({sym}).")
            if progress_cb:
                progress_cb(
                    idx,
                    total,
                    f"Scanning {sym} [{inst_cat}] ({idx + 1}/{total}) across {len(target_tfs)} TFs as of {to_date}...",
                )

            sym_api_calls = 0
            sym_norm = sym.strip().upper()
            candles_by_tf: Dict[str, List[Dict[str, Any]]] = {}
            sym_missing: List[Dict[str, str]] = []
            sym_adj_mode = "raw" if inst_cat == "FUT" else (adjustment_mode or "split_adjusted")

            # 1) Intraday base fetch: use WS-backed local 1m store with 0 API calls when hub is active
            if intraday_tfs:
                raw_1m: List[Dict[str, Any]] = []
                intra_err = ""
                ws_used_1m = False
                if fetcher is None and to_date == today_ist.isoformat() and inst_cat != "FUT":
                    try:
                        from core.intraday_ws_hub import intraday_ws_hub

                        if intraday_ws_hub.is_symbol_live_covered(sym_norm, target_exch, eff_provider):
                            intraday_ws_hub.flush_dirty_bars([sym_norm])
                            rec_1m = self._hist.get_records(
                                symbol=sym_norm,
                                exchange=target_exch,
                                timeframe="1minute",
                                from_date=None,
                                to_date=to_date,
                                view="full",
                                provider=eff_provider,
                                adjustment_mode="raw",
                            )
                            merged_1m = intraday_ws_hub.merge_today_1m_bars(
                                rec_1m.get("rows", []),
                                sym_norm,
                                include_forming=False,
                            )
                            raw_1m = filter_candles_as_of_datetime(
                                merged_1m,
                                to_date,
                                eff_as_of_time,
                                is_intraday=True,
                            )
                            total_cached_skipped += 1
                            ws_used_1m = True
                    except Exception:
                        ws_used_1m = False
                if not ws_used_1m:
                    try:
                        dl_1m = self._hist.download(
                            symbol=sym,
                            exchange=target_exch,
                            timeframe="1minute",
                            from_date=intra_from_date,
                            to_date=to_date,
                            provider=eff_provider,
                            adjustment_mode=sym_adj_mode,
                            fetcher=fetcher,
                        )
                        sym_norm = dl_1m["symbol"]
                        sym_adj_mode = str(dl_1m.get("adjustment_mode") or sym_adj_mode)
                        sym_api_calls += int(dl_1m.get("api_calls_made", 0))
                        total_api_calls += int(dl_1m.get("api_calls_made", 0))
                        total_cached_skipped += int(dl_1m.get("existing_days_skipped", 0))
                        rec_1m = self._hist.get_records(
                            symbol=dl_1m["symbol"],
                            exchange=dl_1m["exchange"],
                            timeframe="1minute",
                            from_date=None,
                            to_date=to_date,
                            view="full",
                            provider=dl_1m.get("provider") or eff_provider,
                            adjustment_mode=sym_adj_mode,
                        )
                        raw_1m = filter_candles_as_of_datetime(
                            rec_1m.get("rows", []),
                            to_date,
                            eff_as_of_time,
                            is_intraday=True,
                        )
                    except JobCancelledError:
                        raise
                    except Exception as exc:
                        intra_err = str(exc)

                if raw_1m:
                    last_1m_date = str(raw_1m[-1].get("trade_date") or str(raw_1m[-1].get("ts_ist", ""))[:10])[:10]
                    stale_days = count_stale_trading_days(last_1m_date, eff_end_d, exchange=target_exch)
                    if max_stale_trading_days >= 0 and stale_days > max_stale_trading_days:
                        reason = (
                            f"Stale/halted data: last 1minute bar {last_1m_date} is {stale_days} trading day(s) "
                            f"behind {to_date} (limit {max_stale_trading_days})."
                        )
                        for itf in intraday_tfs:
                            sym_missing.append(
                                {
                                    "symbol": sym_norm,
                                    "exchange": target_exch,
                                    "timeframe": short_tf_label(itf),
                                    "canonical_timeframe": itf,
                                    "reason": reason,
                                }
                            )
                    else:
                        for itf in intraday_tfs:
                            if itf == "1minute":
                                candles_by_tf[itf] = raw_1m
                            else:
                                filtered_itf = filter_completed_intraday_bars(
                                    raw_1m,
                                    itf,
                                    to_date,
                                    eff_as_of_time,
                                    exchange=target_exch,
                                )
                                candles_by_tf[itf] = resample_ohlcv_rows(filtered_itf, itf, exchange=target_exch)
                else:
                    reason = intra_err or f"No 1minute intraday data available from {eff_provider.upper()} up to {to_date}"
                    for itf in intraday_tfs:
                        sym_missing.append(
                            {
                                "symbol": sym_norm,
                                "exchange": target_exch,
                                "timeframe": short_tf_label(itf),
                                "canonical_timeframe": itf,
                                "reason": reason,
                            }
                        )

            # 2) Daily/Weekly base fetch: use local 1day + WS today bar with 0 API calls when hub is active
            if daily_tfs:
                raw_1d: List[Dict[str, Any]] = []
                daily_err = ""
                ws_used_1d = False
                if fetcher is None and to_date == today_ist.isoformat() and inst_cat != "FUT":
                    try:
                        from core.intraday_ws_hub import intraday_ws_hub

                        if intraday_ws_hub.is_symbol_live_covered(sym_norm, target_exch, eff_provider):
                            intraday_ws_hub.flush_dirty_bars([sym_norm])
                            rec_1d = self._hist.get_records(
                                symbol=sym_norm,
                                exchange=target_exch,
                                timeframe="1day",
                                from_date=None,
                                to_date=to_date,
                                view="full",
                                provider=eff_provider,
                                adjustment_mode=sym_adj_mode,
                            )
                            rows_1d = list(rec_1d.get("rows", []))
                            rec_1m_today = self._hist.get_records(
                                symbol=sym_norm,
                                exchange=target_exch,
                                timeframe="1minute",
                                from_date=to_date,
                                to_date=to_date,
                                view="full",
                                provider=eff_provider,
                                adjustment_mode="raw",
                            )
                            today_1d = intraday_ws_hub.synthesize_today_1d_bar(sym_norm, rec_1m_today.get("rows", []))
                            if today_1d is not None:
                                by_td = {str(r.get("trade_date") or str(r.get("ts_ist", ""))[:10])[:10]: r for r in rows_1d}
                                by_td[to_date] = today_1d
                                rows_1d = [by_td[k] for k in sorted(by_td.keys())]
                            if rows_1d:
                                raw_1d = slice_candles_as_of(rows_1d, to_date)
                                total_cached_skipped += len(rows_1d)
                                ws_used_1d = True
                    except Exception:
                        ws_used_1d = False
                if not ws_used_1d:
                    try:
                        dl_1d = self._hist.download(
                            symbol=sym,
                            exchange=target_exch,
                            timeframe="1day",
                            from_date=daily_from_date,
                            to_date=to_date,
                            provider=eff_provider,
                            adjustment_mode=sym_adj_mode,
                            fetcher=fetcher,
                        )
                        sym_norm = dl_1d["symbol"]
                        sym_adj_mode = str(dl_1d.get("adjustment_mode") or sym_adj_mode)
                        sym_api_calls += int(dl_1d.get("api_calls_made", 0))
                        total_api_calls += int(dl_1d.get("api_calls_made", 0))
                        total_cached_skipped += int(dl_1d.get("existing_days_skipped", 0))
                        rec_1d = self._hist.get_records(
                            symbol=dl_1d["symbol"],
                            exchange=dl_1d["exchange"],
                            timeframe="1day",
                            from_date=None,
                            to_date=to_date,
                            view="full",
                            provider=dl_1d.get("provider") or eff_provider,
                            adjustment_mode=sym_adj_mode,
                        )
                        raw_1d = slice_candles_as_of(rec_1d.get("rows", []), to_date)
                    except JobCancelledError:
                        raise
                    except Exception as exc:
                        daily_err = str(exc)

                if raw_1d:
                    last_1d_date = str(raw_1d[-1].get("trade_date") or str(raw_1d[-1].get("ts_ist", ""))[:10])[:10]
                    stale_days = count_stale_trading_days(last_1d_date, eff_end_d, exchange=target_exch)
                    if max_stale_trading_days >= 0 and stale_days > max_stale_trading_days:
                        reason = (
                            f"Stale/halted data: last 1day bar {last_1d_date} is {stale_days} trading day(s) "
                            f"behind {to_date} (limit {max_stale_trading_days})."
                        )
                        for dtf in daily_tfs:
                            sym_missing.append(
                                {
                                    "symbol": sym_norm,
                                    "exchange": target_exch,
                                    "timeframe": short_tf_label(dtf),
                                    "canonical_timeframe": dtf,
                                    "reason": reason,
                                }
                            )
                    else:
                        for dtf in daily_tfs:
                            if dtf == "1day":
                                candles_by_tf[dtf] = raw_1d
                            elif dtf == "1week":
                                candles_by_tf[dtf] = filter_complete_weekly_candles(raw_1d, as_of_date=to_date, exchange=target_exch)
                            else:
                                candles_by_tf[dtf] = resample_ohlcv_rows(raw_1d, dtf, exchange=target_exch)
                else:
                    reason = daily_err or f"No 1day data available from {eff_provider.upper()} up to {to_date}"
                    for dtf in daily_tfs:
                        sym_missing.append(
                            {
                                "symbol": sym_norm,
                                "exchange": target_exch,
                                "timeframe": short_tf_label(dtf),
                                "canonical_timeframe": dtf,
                                "reason": reason,
                            }
                        )

            observed_adj_modes.add(sym_adj_mode)
            missing_data.extend(sym_missing)

            if not candles_by_tf:
                errors.append(
                    {
                        "symbol": sym_norm,
                        "error": sym_missing[0]["reason"] if sym_missing else f"No historical candles available up to {to_date}.",
                    }
                )
                continue

            try:
                eval_kwargs: Dict[str, Any] = {
                    "symbol": sym_norm,
                    "exchange": target_exch,
                    "candles_by_tf": candles_by_tf,
                    "params": resolved_params,
                    "as_of_date": to_date,
                    "fno_eligible": (underlying in fno_set or inst_cat == "FUT"),
                    "api_calls": sym_api_calls,
                    "instrument_category": inst_cat,
                    "contract_expiry": contract_expiry,
                    "data_source": eff_provider,
                    "adjustment_basis": sym_adj_mode,
                }
                eval_out = screen.evaluate_multi_timeframe(**eval_kwargs)
                if eval_out.get("evaluated_timeframes"):
                    evaluated_symbols += 1
                if eval_out.get("missing_data"):
                    missing_data.extend(eval_out["missing_data"])
                if eval_out.get("rows"):
                    all_rows.extend(eval_out["rows"])
            except JobCancelledError:
                raise
            except Exception as exc:
                errors.append({"symbol": sym_norm, "error": str(exc)})

        if progress_cb:
            progress_cb(
                total,
                total,
                f"Multi-TF scan completed ({evaluated_symbols}/{total} instruments, {len(all_rows)} S&R events).",
            )

        # Priority Ranking: Tier 1 (Major Breakout/Breakdown) -> Tier 2 (Major Retest) ->
        # Tier 3 (Major Bounce/Rejection) -> Tier 4 (Near Major) -> Tier 5 (Minor Events) -> Tier 6 (Other)
        all_rows.sort(
            key=lambda r: (
                -int(r.get("rank_tier", 6)),
                float(r.get("strength", 0.0)),
                -abs(float(r.get("distance_pct", 0.0))),
            ),
            reverse=True,
        )

        major_count = sum(1 for r in all_rows if r.get("classification") == "Major")
        minor_count = sum(1 for r in all_rows if r.get("classification") == "Minor")
        short_tfs = [short_tf_label(t) for t in target_tfs]
        storage_meta = self._hist.storage_info()

        mtf_adj_mode = (
            next(iter(observed_adj_modes))
            if len(observed_adj_modes) == 1
            else ("mixed" if len(observed_adj_modes) > 1 else (adjustment_mode or "split_adjusted"))
        )
        return {
            "ok": True,
            "screen_id": screen.id,
            "preset": screen.id,
            "preset_label": screen.name,
            "screen_name": screen.name,
            "multi_timeframe": True,
            "multi_row": True,
            "params": resolved_params,
            "columns": [c.to_dict() for c in declared_cols],
            "universe": uni_bundle["universe"],
            "universe_label": uni_bundle["label"],
            "as_of_date": to_date,
            "as_of_time": eff_as_of_time,
            "as_of_datetime": f"{to_date} {eff_as_of_time[:5]} IST" if eff_as_of_time else to_date,
            "from_date": overall_from_date,
            "is_historical_as_of": (eff_end_d < today_ist) or bool(eff_as_of_time),
            "provider": eff_provider,
            "exchange": eff_exch,
            "exchanges": eff_exchanges,
            "segments": eff_segments,
            "options_excluded_count": excluded_options,
            "options_excluded_notice": (
                OPTIONS_EXCLUDED_NOTICE if (excluded_options > 0 or options_requested or "FUT" in eff_segments) else None
            ),
            "timeframe": ",".join(short_tfs),
            "timeframes": short_tfs,
            "canonical_timeframes": target_tfs,
            "base_timeframe": "1minute+1day" if (intraday_tfs and daily_tfs) else ("1minute" if intraday_tfs else "1day"),
            "resampled": True,
            "required_bars": int(screen.required_bars(resolved_params)),
            "lookback_days": max(daily_days, intra_days),
            "lookback_mode": "manual_min_auto" if lookback_days else "auto",
            "storage_backend": storage_meta["active_mode"],
            "indicator_backend": CANONICAL_INDICATOR_BACKEND,
            "indicator_library_versions": build_indicator_backend_manifest(CANONICAL_INDICATOR_BACKEND)["library_versions"],
            "ta_backends": available_backends(),
            "scanned_count": len(targets),
            "evaluated_count": evaluated_symbols,
            "matched_count": len(all_rows),
            "events_found": len(all_rows),
            "major_count": major_count,
            "minor_count": minor_count,
            "missing_data_count": len(missing_data),
            "missing_data": missing_data,
            "adjustment_mode": mtf_adj_mode,
            "price_adjustment_note": _price_adjustment_note(mtf_adj_mode),
            "data_adjustment": {
                "adjustment_mode": mtf_adj_mode,
                "status": "RAW_UNADJUSTED" if mtf_adj_mode == "raw" else "ADJUSTED_VERIFIED",
                "as_of_date": to_date,
                "corporate_actions_as_of_date": to_date,
                "guard_threshold_pct": 20.0,
                "guard_passed": True,
                "note": _price_adjustment_note(mtf_adj_mode),
            },
            "max_stale_trading_days": int(max_stale_trading_days),
            "api_calls_made": total_api_calls,
            "existing_days_skipped": total_cached_skipped,
            "generated_at_ist": datetime.now(tz=IST_TZ).isoformat(timespec="seconds"),
            "results": all_rows,
            "all_evaluated_count": evaluated_symbols,
            "errors": errors,
        }

    def scan(
        self,
        *,
        symbols: Optional[List[str]] = None,
        universe: str = "CUSTOM",
        exchange: str = "NSE",
        exchanges: Optional[List[str]] = None,
        segments: Optional[List[str]] = None,
        timeframe: str = "1day",
        timeframes: Optional[List[str]] = None,
        lookback_days: Optional[int] = None,
        as_of_date: Optional[str] = None,
        as_of_time: Optional[str] = None,
        screen_id: Optional[str] = None,
        preset: str = "all_metrics",
        rule_def: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        provider: Optional[str] = None,
        backend: str = CANONICAL_INDICATOR_BACKEND,
        adjustment_mode: Optional[str] = None,
        max_stale_trading_days: int = 3,
        fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        progress_cb: Optional[Callable[[int, int, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        resolved_backend, req_backend, explicit_opt_in = resolve_indicator_backend(
            backend, strict_opt_in=True
        )
        target_screen_id = screen_id or preset or "all_metrics"
        if isinstance(rule_def, dict) and (rule_def.get("entry") or rule_def.get("conditions")):
            from rules.engine import compile_visual_screen

            screen = compile_visual_screen(rule_def)
        else:
            try:
                screen = self._registry.get(target_screen_id)
            except Exception:
                from rules.engine import compile_visual_screen, visual_rule_store

                stored_rule = visual_rule_store.get(target_screen_id)
                if stored_rule is None:
                    raise
                screen = compile_visual_screen(stored_rule)
        if hasattr(screen, "resolve_params_with_warnings"):
            resolved_params, param_warnings = screen.resolve_params_with_warnings(params)
        else:
            resolved_params = screen.resolve_params(params)
            param_warnings = []

        from broker.registry import resolve_default_data_provider

        eff_exch = (exchange or "NSE").strip().upper()
        eff_provider = resolve_default_data_provider(provider)

        today_ist = datetime.now(tz=IST_TZ).date()
        eff_end_d, eff_as_of_time = parse_as_of_boundary(as_of_date, as_of_time, default_date=today_ist)

        # Backward-compatible Multi-Timeframe orchestration path
        if bool(getattr(screen, "supports_multi_timeframe", False)) and hasattr(screen, "evaluate_multi_timeframe"):
            raw_tfs = timeframes if (timeframes and len(timeframes) > 0) else (
                list(getattr(screen, "default_timeframes", []) or []) or [timeframe]
            )
            norm_tfs: List[str] = []
            seen_tfs: set[str] = set()
            for t in raw_tfs:
                nt = normalize_timeframe(str(t))
                if nt not in seen_tfs:
                    seen_tfs.add(nt)
                    norm_tfs.append(nt)

            uni_bundle = self._universes.resolve(
                universe=universe,
                custom_symbols=symbols,
                exchange=eff_exch,
                timeframe=norm_tfs[0] if norm_tfs else "1day",
            )
            mtf_res = self._scan_multi_timeframe(
                screen=screen,
                resolved_params=resolved_params,
                clean_symbols=uni_bundle["symbols"],
                uni_bundle=uni_bundle,
                eff_exch=eff_exch,
                target_tfs=norm_tfs,
                eff_end_d=eff_end_d,
                eff_as_of_time=eff_as_of_time,
                today_ist=today_ist,
                eff_provider=eff_provider,
                lookback_days=lookback_days,
                fetcher=fetcher,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                segments=segments,
                exchanges=exchanges,
                adjustment_mode=adjustment_mode,
                max_stale_trading_days=max_stale_trading_days,
            )
            if param_warnings:
                mtf_res["warnings"] = list(param_warnings)
            return mtf_res

        # Standard Single-Timeframe path (100% preserved for all existing screens)
        tf = normalize_timeframe(timeframe)
        base_tf = resolve_base_timeframe(tf)

        lb_bars = int(screen.lookback_bars(resolved_params)) if hasattr(screen, "lookback_bars") else 0
        raw_req_bars = max(lb_bars, int(screen.required_bars(resolved_params)))
        req_bars = compute_min_warmup_bars(
            params=resolved_params,
            rule_def=rule_def,
            required_bars=raw_req_bars,
        )
        auto_days = compute_auto_lookback_days(req_bars, tf)
        if lookback_days is not None and int(lookback_days) > 0:
            days = max(auto_days, min(int(lookback_days), 3650))
            lookback_mode = "manual_min_auto"
        else:
            days = auto_days
            lookback_mode = "auto"

        eff_start_d = eff_end_d - timedelta(days=days)
        from_date = eff_start_d.isoformat()
        to_date = eff_end_d.isoformat()

        uni_bundle = self._universes.resolve(
            universe=universe,
            custom_symbols=symbols,
            exchange=eff_exch,
            timeframe=tf,
        )
        clean_symbols: List[str] = uni_bundle["symbols"]

        declared_cols = screen.get_columns(resolved_params)
        inferred_cols: Optional[List[ColumnSpec]] = None

        results: List[Dict[str, Any]] = []
        missing_data: List[Dict[str, str]] = []
        errors: List[Dict[str, str]] = []
        unadjusted_failures: List[UnadjustedCorporateActionError] = []
        observed_adj_modes: set[str] = set()
        sym_adj_summaries: Dict[str, Dict[str, Any]] = {}
        total_api_calls = 0
        total_cached_skipped = 0
        shared_bench_cache: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}

        def _filter_bench_as_of(b_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            if base_tf == "1minute":
                return filter_completed_intraday_bars(
                    b_rows,
                    tf,
                    to_date,
                    eff_as_of_time,
                    exchange=eff_exch,
                )
            return filter_candles_as_of_datetime(
                b_rows,
                to_date,
                eff_as_of_time,
                is_intraday=False,
            )

        total = len(clean_symbols)
        for idx, sym in enumerate(clean_symbols):
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError(f"Screener cancelled at {idx}/{total} ({sym}).")
            if progress_cb:
                progress_cb(idx, total, f"Scanning {sym} ({idx + 1}/{total}) as of {to_date} via {eff_provider.upper()}...")
            try:
                rows, dl_meta = self._load_candles(
                    symbol=sym,
                    exchange=eff_exch,
                    timeframe=tf,
                    from_date=from_date,
                    to_date=to_date,
                    as_of_time=eff_as_of_time,
                    provider=eff_provider,
                    adjustment_mode=adjustment_mode,
                    fetcher=fetcher,
                )
                observed_adj_modes.add(str(dl_meta.get("adjustment_mode") or "raw"))
                total_api_calls += int(dl_meta.get("api_calls_made", 0))
                total_cached_skipped += int(dl_meta.get("existing_days_skipped", 0))

                # Strictly enforce zero-lookahead As-Of Date & intraday As-Of Time boundary on bars
                if base_tf == "1minute":
                    rows = filter_completed_intraday_bars(
                        rows,
                        tf,
                        to_date,
                        eff_as_of_time,
                        exchange=eff_exch,
                    )
                else:
                    rows = filter_candles_as_of_datetime(
                        rows,
                        to_date,
                        eff_as_of_time,
                        is_intraday=False,
                    )

                min_req = max(5, int(getattr(screen, "min_bars", 15) or 15))
                as_of_label = f"{to_date} {eff_as_of_time[:5]} IST" if eff_as_of_time else to_date
                if len(rows) < min_req:
                    errors.append({"symbol": sym, "error": f"Insufficient bars ({len(rows)} < {min_req}) up to {as_of_label}."})
                    continue

                # N-06: Stale / halted symbol freshness check relative to as_of_date
                last_date_str = str(rows[-1].get("trade_date") or str(rows[-1].get("ts_ist", ""))[:10])[:10]
                stale_days = count_stale_trading_days(last_date_str, eff_end_d, exchange=eff_exch)
                if max_stale_trading_days >= 0 and stale_days > max_stale_trading_days:
                    missing_data.append(
                        {
                            "symbol": dl_meta["symbol"],
                            "exchange": dl_meta["exchange"],
                            "timeframe": tf,
                            "last_date": last_date_str,
                            "stale_trading_days": str(stale_days),
                            "reason": (
                                f"Stale/halted data: last bar {last_date_str} is {stale_days} trading day(s) "
                                f"behind {to_date} (limit {max_stale_trading_days})."
                            ),
                        }
                    )
                    continue

                # Runtime corporate-action guard (N-03 / C-04)
                sym_adj_mode = str(dl_meta.get("adjustment_mode") or default_adjustment_mode(sym, eff_exch, tf))
                sym_actions = (
                    self._hist.list_corporate_actions(dl_meta["symbol"], dl_meta["exchange"])
                    if hasattr(self._hist, "list_corporate_actions")
                    else []
                )
                sym_disc = enforce_corporate_action_guard(
                    rows,
                    sym_actions,
                    adjustment_mode=sym_adj_mode,
                    symbol=dl_meta["symbol"],
                    exchange=dl_meta["exchange"],
                    timeframe=tf,
                )
                sym_sync_meta = (
                    self._hist.get_corporate_action_sync_status(dl_meta["symbol"], dl_meta["exchange"])
                    if hasattr(self._hist, "get_corporate_action_sync_status")
                    else None
                )
                sym_adj_summaries[dl_meta["symbol"]] = build_data_adjustment_summary(
                    rows,
                    sym_actions,
                    symbol=dl_meta["symbol"],
                    exchange=dl_meta["exchange"],
                    timeframe=tf,
                    provider=eff_provider,
                    adjustment_mode=sym_adj_mode,
                    sync_meta=sym_sync_meta,
                    discontinuity_report=sym_disc,
                )

                bench_resolver = make_historical_benchmark_resolver(
                    self._hist,
                    timeframe=tf,
                    from_date=from_date,
                    to_date=to_date,
                    exchange=eff_exch,
                    provider=eff_provider,
                    adjustment_mode=sym_adj_mode,
                    fetcher=fetcher,
                    post_filter=_filter_bench_as_of,
                    shared_cache=shared_bench_cache,
                )
                tk = IndicatorToolkit(
                    rows,
                    backend=resolved_backend,
                    strict_opt_in=True,
                    benchmark_resolver=bench_resolver,
                )
                match = screen.evaluate(rows, resolved_params, tk)
                if not declared_cols and inferred_cols is None and match.metrics:
                    inferred_cols = _infer_columns_from_metrics(match.metrics)

                last = rows[-1]
                prev = rows[-2] if len(rows) >= 2 else last
                last_close = float(last["close"])
                prev_close = float(prev["close"])
                day_chg_pct = ((last_close - prev_close) / prev_close) * 100.0 if prev_close > 0 else 0.0

                base_payload: Dict[str, Any] = {
                    "symbol": dl_meta["symbol"],
                    "exchange": dl_meta["exchange"],
                    "bars": len(rows),
                    "last_date": last_date_str,
                    "last_ts": str(last.get("ts_ist") or last_date_str),
                    "close": round(last_close, 2),
                    "ltp": round(last_close, 2),
                    "volume": int(last.get("volume") or 0),
                    "change_pct": round(day_chg_pct, 2),
                    "signal": match.signal,
                    "tags": list(match.tags),
                    "score": int(match.score),
                    "matched": bool(match.matched),
                    "api_calls": int(dl_meta.get("api_calls_made", 0)),
                }
                row_payload: Dict[str, Any] = dict(base_payload)
                for mk, mv in (match.metrics or {}).items():
                    if mk not in base_payload:
                        row_payload[mk] = mv
                results.append(row_payload)
            except JobCancelledError:
                raise
            except UnadjustedCorporateActionError as exc:
                if total == 1:
                    raise
                unadjusted_failures.append(exc)
                errors.append({"symbol": sym, "error": str(exc)})
            except Exception as exc:
                errors.append({"symbol": sym, "error": str(exc)})

        if not results and unadjusted_failures:
            raise unadjusted_failures[0]

        if progress_cb:
            progress_cb(total, total, f"Screener completed ({len(results)} symbols evaluated as of {to_date}).")

        matched_rows = [r for r in results if r["matched"]]
        matched_rows.sort(key=lambda r: (r["score"], abs(r["change_pct"])), reverse=True)

        active_columns = declared_cols or inferred_cols or []
        storage_meta = self._hist.storage_info()
        eff_adj_summary = (
            next(iter(observed_adj_modes))
            if len(observed_adj_modes) == 1
            else ("mixed" if len(observed_adj_modes) > 1 else (adjustment_mode or "split_adjusted"))
        )
        latest_bar_ts = max((str(r.get("last_ts") or "") for r in results), default="")
        scan_dataset_hash = hashlib.sha256(
            json.dumps(
                sorted((s, str(d.get("dataset_hash") or "")) for s, d in sym_adj_summaries.items()),
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        scan_actions_applied = [
            {"symbol": s, **act}
            for s, d in sorted(sym_adj_summaries.items())
            for act in (d.get("actions_applied") or [])
        ]
        scan_ca_as_of = max(
            (str(d.get("corporate_actions_as_of_date") or "") for d in sym_adj_summaries.values()),
            default=to_date,
        )
        scan_data_adjustment = {
            "adjustment_mode": eff_adj_summary,
            "status": (
                "RAW_DISCONTINUITY_DETECTED"
                if eff_adj_summary == "raw" and any(not d.get("guard_passed", True) for d in sym_adj_summaries.values())
                else (
                    "RAW_UNADJUSTED"
                    if eff_adj_summary == "raw"
                    else ("ADJUSTED_VERIFIED" if scan_actions_applied else "ADJUSTED_NO_ACTIONS_IN_RANGE")
                )
            ),
            "as_of_date": to_date,
            "corporate_actions_as_of_date": scan_ca_as_of,
            "actions_applied_count": len(scan_actions_applied),
            "dataset_hash": scan_dataset_hash,
            "guard_threshold_pct": 20.0,
            "guard_passed": len(unadjusted_failures) == 0 and all(bool(d.get("guard_passed", True)) for d in sym_adj_summaries.values()),
            "unadjusted_failures_count": len(unadjusted_failures),
            "note": _price_adjustment_note(eff_adj_summary),
        }
        return {
            "ok": True,
            "screen_id": screen.id,
            "preset": screen.id,
            "preset_label": screen.name,
            "screen_name": screen.name,
            "params": resolved_params,
            "warnings": param_warnings,
            "columns": [c.to_dict() for c in active_columns],
            "universe": uni_bundle["universe"],
            "universe_label": uni_bundle["label"],
            "as_of_date": to_date,
            "as_of_time": eff_as_of_time,
            "as_of_datetime": f"{to_date} {eff_as_of_time[:5]} IST" if eff_as_of_time else to_date,
            "evaluated_bar_ts_ist": latest_bar_ts,
            "from_date": from_date,
            "is_historical_as_of": (eff_end_d < today_ist) or bool(eff_as_of_time),
            "provider": eff_provider,
            "exchange": eff_exch,
            "timeframe": tf,
            "base_timeframe": base_tf,
            "resampled": tf != base_tf,
            "required_bars": req_bars,
            "lookback_days": days,
            "lookback_mode": lookback_mode,
            "adjustment_mode": eff_adj_summary,
            "price_adjustment_note": _price_adjustment_note(eff_adj_summary),
            "data_adjustment": scan_data_adjustment,
            "dataset_hash": scan_dataset_hash,
            "max_stale_trading_days": int(max_stale_trading_days),
            "storage_backend": storage_meta["active_mode"],
            "indicator_backend": resolved_backend,
            "indicator_backend_requested": req_backend,
            "indicator_backend_explicit_opt_in": explicit_opt_in,
            "indicator_library_versions": build_indicator_backend_manifest(
                requested=req_backend,
                resolved=resolved_backend,
                warmup_bars_enforced=req_bars,
            )["library_versions"],
            "warmup_bars_enforced": req_bars,
            "ta_backends": available_backends(),
            "scanned_count": len(clean_symbols),
            "evaluated_count": len(results),
            "matched_count": len(matched_rows),
            "missing_data_count": len(missing_data),
            "missing_data": missing_data,
            "api_calls_made": total_api_calls,
            "existing_days_skipped": total_cached_skipped,
            "generated_at_ist": datetime.now(tz=IST_TZ).isoformat(timespec="seconds"),
            "results": matched_rows,
            "all_evaluated_count": len(results),
            "errors": errors,
        }


from core.container import lazy_singleton as _lazy_singleton

screener_engine = _lazy_singleton("screener_engine", ScreenerEngine)

__all__ = ["ScreenerEngine", "compute_auto_lookback_days", "screener_engine"]
