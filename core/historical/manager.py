"""
core/historical/manager.py
==========================
Orchestrator class `HistoricalDataManager` composing:
- `core.historical.storage` (SQLite + monthly Parquet persistence & queries)
- `core.historical.providers` (multi-provider historical chunk fetchers)
- `core.historical.adjustments` (corporate-action math, ledger, and sync)
- `core.historical.quality` (gap planning, resampling, and data-quality checks)
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from broker.registry import resolve_default_data_provider
from config import IST_TZ, config
from core.calendar import is_exchange_holiday
from core.container import lazy_singleton as _lazy_singleton
from core.historical.adjustments.corporate_actions import (
    HistoricalAdjustmentsMixin,
    _normalize_adjustment_mode,
    apply_corporate_actions,
    default_adjustment_mode,
)
from core.historical.providers.fetchers import HistoricalProvidersMixin
from core.historical.quality.checks import (
    VALID_TIMEFRAMES,
    HistoricalQualityMixin,
    _is_fno_contract,
    _normalize_symbol,
    _parse_iso_date,
    _split_chunk,
    compute_missing_date_ranges,
    normalize_timeframe,
    parse_timeframe,
    resolve_base_timeframe,
)
from core.historical.storage.sqlite_parquet import HistoricalStorageMixin

logger = logging.getLogger(__name__)


def _hist_now_ist() -> datetime:
    """Resolve current IST datetime through `core.historical.datetime` so tests patching it work."""
    import core.historical as _pkg

    return _pkg.datetime.now(tz=IST_TZ)


class HistoricalDataManager(
    HistoricalStorageMixin,
    HistoricalProvidersMixin,
    HistoricalAdjustmentsMixin,
    HistoricalQualityMixin,
):
    """
    Thread-safe Hybrid SQLite/Parquet OHLCV store and gap-only multi-provider downloader.
    Composed from focused storage, providers, adjustments, and quality modules.
    """

    def download(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        provider: Optional[str] = None,
        adjustment_mode: Optional[str] = None,
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
        fetcher: Optional[Callable[[str, str, str, date, date], List[Dict[str, Any]]]] = None,
        refresh_today_intraday: bool = False,
    ) -> Dict[str, Any]:
        """
        Download ONLY absent trading weekdays for (symbol, exchange, timeframe)
        in [from_date, to_date].

        Query-First Contract:
        1. Queries SQLite `asset_data_history` FIRST before making any outbound API call.
        2. If `[from_date, to_date]` is inside `[history.start_date, history.end_date]`
           with no overlapping `missing_dates`, immediately serves from local storage
           with 0 API calls (`catalog_hit=True`).
        3. Skips weekends and verified exchange holidays (`core.calendar.is_exchange_holiday`);
           non-holiday empty weekdays are recorded in `missing_dates` (retryable) rather than
           permanently frozen as holidays.
        4. For `1minute` base data with Parquet enabled, writes ONE Parquet file per
           calendar month (`YYYY-MM.parquet`) and NEVER rewrites prior untouched months.
        """
        clean_sym = _normalize_symbol(symbol)
        if not clean_sym:
            raise ValueError("Trading symbol is required.")
        clean_exch = (exchange or "NSE").strip().upper()
        tf = normalize_timeframe(timeframe)
        base_tf = resolve_base_timeframe(tf)
        if adjustment_mode is not None:
            adj_mode = _normalize_adjustment_mode(adjustment_mode)
        else:
            adj_mode = default_adjustment_mode(clean_sym, clean_exch, base_tf, instrument_type=instrument_type)

        today_ist = _hist_now_ist().date()
        end_d = _parse_iso_date(to_date, default=today_ist)
        if end_d > today_ist:
            end_d = today_ist
        start_d = _parse_iso_date(from_date, default=(end_d - timedelta(days=30)))
        if start_d > end_d:
            raise ValueError(f"from_date ({start_d}) must be on or before to_date ({end_d}).")

        eff_provider = resolve_default_data_provider(provider)
        inst_id = self._resolve_instrument_id(
            clean_sym,
            clean_exch,
            instrument_type=instrument_type,
            instrument_key=instrument_key,
        )

        # ── Step 1: Query SQLite `asset_data_history` FIRST ──────────────────
        history_entry = self.get_asset_history(
            clean_sym,
            clean_exch,
            base_tf,
            provider=eff_provider,
            adjustment_mode=adj_mode,
        )
        # Count trading weekdays (excluding verified exchange holidays) in requested span
        total_weekdays = 0
        cursor = start_d
        while cursor <= end_d:
            if cursor.weekday() < 5 and not is_exchange_holiday(cursor, clean_exch):
                total_weekdays += 1
            cursor += timedelta(days=1)

        # If the Nifty 500 WebSocket hub is actively maintaining live 1-minute bars for this
        # symbol, flush any newly closed WS bars into storage and NEVER fire extra REST calls!
        ws_live_covered = False
        if (
            fetcher is None
            and base_tf == "1minute"
            and end_d == today_ist
            and today_ist.weekday() < 5
        ):
            try:
                from core.intraday_ws_hub import intraday_ws_hub

                if intraday_ws_hub.is_symbol_live_covered(clean_sym, clean_exch, eff_provider):
                    ws_live_covered = True
                    intraday_ws_hub.flush_dirty_bars([clean_sym])
                    history_entry = self.get_asset_history(
                        clean_sym,
                        clean_exch,
                        base_tf,
                        provider=eff_provider,
                        adjustment_mode=adj_mode,
                    )
            except Exception:
                ws_live_covered = False

        # When `refresh_today_intraday=True` on an intraday series whose window reaches today,
        # re-fetch ONLY today if NOT covered by the live WS hub and the last download was
        # before the latest completed bar (with a 30s guard so rapid back-to-back calls never double-fetch).
        force_refresh_today = False
        if (
            refresh_today_intraday
            and (not ws_live_covered)
            and base_tf == "1minute"
            and end_d == today_ist
            and today_ist.weekday() < 5
            and not is_exchange_holiday(today_ist, clean_exch)
        ):
            now_ist_dt = _hist_now_ist()
            cur_min = now_ist_dt.hour * 60 + now_ist_dt.minute
            if cur_min >= (9 * 60 + 16):
                tf_count, tf_unit = parse_timeframe(tf)
                step_m = max(1, tf_count if tf_unit == "minute" else 1)
                eff_min = min(cur_min, 15 * 60 + 30)
                completed_bars = max(0, (eff_min - (9 * 60 + 15)) // step_m)
                target_close_min = (9 * 60 + 15) + completed_bars * step_m
                th, tm = divmod(min(target_close_min, 23 * 60 + 59), 60)
                target_close_dt = now_ist_dt.replace(hour=th, minute=tm, second=0, microsecond=0)
                hist_updated_raw = str((history_entry or {}).get("updated_at_ist") or "")
                hist_updated_dt: Optional[datetime] = None
                if hist_updated_raw:
                    try:
                        parsed_u = datetime.fromisoformat(hist_updated_raw.replace("Z", "+00:00"))
                        hist_updated_dt = parsed_u.astimezone(IST_TZ) if parsed_u.tzinfo else parsed_u.replace(tzinfo=IST_TZ)
                    except ValueError:
                        hist_updated_dt = None
                if hist_updated_dt is None:
                    force_refresh_today = True
                else:
                    age_sec = (now_ist_dt - hist_updated_dt).total_seconds()
                    if age_sec >= 30.0 and hist_updated_dt < target_close_dt:
                        force_refresh_today = True

        # If WS hub covers today and all earlier dates up to yesterday are covered, serve locally (0 API calls)
        ws_covers_entire_window = False
        if ws_live_covered:
            if start_d == today_ist and end_d == today_ist:
                ws_covers_entire_window = True
            elif start_d < today_ist:
                ws_covers_entire_window = self._check_history_catalog_covers_range(
                    history_entry,
                    start_d,
                    today_ist - timedelta(days=1),
                    clean_exch,
                )

        if ws_covers_entire_window or (
            (not force_refresh_today)
            and self._check_history_catalog_covers_range(history_entry, start_d, end_d, clean_exch)
        ):
            snapshot = self.get_records(
                symbol=clean_sym,
                exchange=clean_exch,
                timeframe=tf,
                from_date=start_d.isoformat(),
                to_date=end_d.isoformat(),
                view="snapshot",
                provider=eff_provider,
                adjustment_mode=adj_mode,
            )
            resampled_note = f" (resampled from canonical {base_tf})" if tf != base_tf else ""
            return {
                "ok": True,
                "symbol": clean_sym,
                "exchange": clean_exch,
                "timeframe": tf,
                "base_timeframe": base_tf,
                "resampled": tf != base_tf,
                "provider": eff_provider,
                "adjustment_mode": adj_mode,
                "requested_range": {"from": start_d.isoformat(), "to": end_d.isoformat()},
                "total_weekdays_in_range": total_weekdays,
                "existing_days_skipped": total_weekdays,
                "missing_days_count": 0,
                "missing_ranges_fetched": [],
                "api_calls_made": 0,
                "rows_inserted": 0,
                "cache_hit_only": True,
                "catalog_hit": True,
                "asset_history": history_entry,
                "message": (
                    f"SQLite asset_data_history satisfied all {total_weekdays} trading days locally in {base_tf} — 0 API calls made{resampled_note}."
                ),
                "snapshot": snapshot,
            }

        # ── Step 2: Compute exact uncovered trading-day gaps ─────────────────
        if adj_mode == "raw":
            covered = self._get_covered_dates(
                clean_sym,
                clean_exch,
                base_tf,
                start_d,
                end_d,
                provider=eff_provider,
                instrument_id=inst_id,
            )
        elif history_entry is not None:
            # Only treat dates as covered for adjusted modes when rows actually exist
            # in candles_adjusted for this exact (provider, adjustment_mode)!
            covered = self._get_covered_dates(
                clean_sym,
                clean_exch,
                base_tf,
                start_d,
                end_d,
                provider=eff_provider,
                adjustment_mode=adj_mode,
                instrument_id=inst_id,
            )
        else:
            covered = set()
        if ws_live_covered:
            # Today's 1-minute bars are maintained live by the Nifty 500 WebSocket hub;
            # never trigger REST fetches for today when fetching older historical gaps!
            covered.add(today_ist)
        elif force_refresh_today:
            covered.discard(today_ist)
        skipped_existing_days = 0
        cursor = start_d
        while cursor <= end_d:
            if cursor.weekday() < 5 and not is_exchange_holiday(cursor, clean_exch):
                if cursor in covered:
                    skipped_existing_days += 1
            cursor += timedelta(days=1)

        missing_gaps = compute_missing_date_ranges(start_d, end_d, covered, exchange=clean_exch)
        max_chunk = int(VALID_TIMEFRAMES[base_tf]["max_chunk_days"])

        api_calls_made = 0
        rows_inserted = 0
        fetched_ranges: List[Dict[str, str]] = []
        updated_history = history_entry

        if missing_gaps:
            if fetcher is None and eff_provider == "yfinance" and _is_fno_contract(clean_sym, clean_exch, instrument_type):
                raise ValueError(
                    "Yahoo Finance does not support Indian Futures & Options contracts. "
                    "Switch Source to Upstox or Zerodha Kite to download F&O data."
                )
            now_ist_str = _hist_now_ist().isoformat(timespec="seconds")
            all_candles: List[Dict[str, Any]] = []
            dates_with_data: Set[str] = set()
            checked_weekdays: List[date] = []

            for g_start, g_end in missing_gaps:
                for c_start, c_end in _split_chunk(g_start, g_end, max_chunk):
                    if fetcher is not None:
                        api_calls_made += 1
                        fetched_ranges.append({"from": c_start.isoformat(), "to": c_end.isoformat()})
                        chunk_rows = fetcher(clean_sym, clean_exch, base_tf, c_start, c_end)
                        if adj_mode != "raw":
                            actions = self.list_corporate_actions(clean_sym, clean_exch)
                            if actions:
                                chunk_rows = apply_corporate_actions(chunk_rows, actions, adj_mode)
                    else:
                        # If caller wants split_adjusted/total_return and local raw bars already
                        # cover this chunk (e.g. after recording/syncing a new corporate action
                        # invalidated adjusted cache), re-adjust locally with 0 extra API calls.
                        derived_from_raw = False
                        chunk_rows = []
                        if adj_mode != "raw":
                            raw_hist_entry = self.get_asset_history(
                                clean_sym,
                                clean_exch,
                                base_tf,
                                provider=eff_provider,
                                adjustment_mode="raw",
                            )
                            if self._check_history_catalog_covers_range(
                                raw_hist_entry,
                                c_start,
                                c_end,
                                clean_exch,
                            ):
                                raw_rows, _ = self._read_raw_base_rows(
                                    clean_sym=clean_sym,
                                    clean_exch=clean_exch,
                                    base_tf=base_tf,
                                    from_iso=c_start.isoformat(),
                                    to_iso=c_end.isoformat(),
                                    provider=eff_provider,
                                    adjustment_mode="raw",
                                )
                                if raw_rows:
                                    self._ensure_corporate_actions_synced(clean_sym, clean_exch)
                                    actions = self.list_corporate_actions(clean_sym, clean_exch)
                                    chunk_rows = (
                                        apply_corporate_actions(raw_rows, actions, adj_mode)
                                        if actions
                                        else list(raw_rows)
                                    )
                                    derived_from_raw = True

                        if not derived_from_raw:
                            api_calls_made += 1
                            fetched_ranges.append({"from": c_start.isoformat(), "to": c_end.isoformat()})
                            chunk_rows = self._fetch_chunk_from_provider(
                                eff_provider,
                                clean_sym,
                                clean_exch,
                                base_tf,
                                c_start,
                                c_end,
                                instrument_type=instrument_type,
                                instrument_key=instrument_key,
                                adjustment_mode=adj_mode,
                            )

                    for item in chunk_rows:
                        dates_with_data.add(item["trade_date"])
                        all_candles.append(item)

                    d_cur = c_start
                    while d_cur <= c_end:
                        if d_cur.weekday() < 5 and d_cur not in covered:
                            checked_weekdays.append(d_cur)
                        d_cur += timedelta(days=1)

            use_parquet = self._parquet_available()
            storage_backend = "parquet" if use_parquet else "sqlite"
            parquet_meta: Optional[Tuple[int, str, str]] = None
            touched_months: List[str] = []

            with self._connect() as conn:
                if all_candles:
                    if use_parquet:
                        normalized_new = [
                            {
                                "ts_ist": str(c["ts_ist"]),
                                "trade_date": str(c["trade_date"]),
                                "open": float(c["open"]),
                                "high": float(c["high"]),
                                "low": float(c["low"]),
                                "close": float(c["close"]),
                                "volume": int(c.get("volume", 0)),
                                "oi": int(c.get("oi", 0)),
                                "source": eff_provider,
                            }
                            for c in all_candles
                        ]
                        if base_tf == "1minute":
                            # Partition strictly by calendar month YYYY-MM — NEVER rewrite untouched prior months!
                            by_month: Dict[str, List[Dict[str, Any]]] = {}
                            for rec in normalized_new:
                                mk = rec["trade_date"][:7]
                                by_month.setdefault(mk, []).append(rec)
                            for mk, m_rows in sorted(by_month.items()):
                                p_file = self._parquet_file(
                                    clean_sym,
                                    clean_exch,
                                    base_tf,
                                    provider=eff_provider,
                                    adjustment_mode=adj_mode,
                                    month_key=mk,
                                )
                                existing_m = self._parquet_io.read_rows(p_file) if p_file.exists() else []
                                merged_by_ts: Dict[str, Dict[str, Any]] = {str(r["ts_ist"]): r for r in existing_m}
                                for r in m_rows:
                                    merged_by_ts[str(r["ts_ist"])] = r
                                ordered_m = [merged_by_ts[k] for k in sorted(merged_by_ts.keys())]
                                self._parquet_io.write_rows(p_file, ordered_m)
                                touched_months.append(mk)

                            # Compute aggregate metadata across all monthly files for this asset
                            m_dir = self._parquet_monthly_dir(
                                clean_sym,
                                clean_exch,
                                provider=eff_provider,
                                adjustment_mode=adj_mode,
                            )
                            month_files = sorted(m_dir.glob("*.parquet")) if m_dir.exists() else []
                            all_months = [mf.stem for mf in month_files]
                            touched_months = all_months
                            total_cnt = 0
                            first_td: Optional[str] = None
                            last_td: Optional[str] = None
                            for mf in month_files:
                                m_read = self._parquet_io.read_rows(mf)
                                total_cnt += len(m_read)
                                if m_read:
                                    d0 = str(m_read[0]["trade_date"])
                                    d1 = str(m_read[-1]["trade_date"])
                                    if first_td is None or d0 < first_td:
                                        first_td = d0
                                    if last_td is None or d1 > last_td:
                                        last_td = d1
                            if total_cnt > 0 and first_td and last_td:
                                parquet_meta = (total_cnt, first_td, last_td)
                        else:
                            p_file = self._parquet_file(
                                clean_sym,
                                clean_exch,
                                base_tf,
                                provider=eff_provider,
                                adjustment_mode=adj_mode,
                            )
                            existing_rows: List[Dict[str, Any]] = []
                            if p_file.exists():
                                existing_rows = self._parquet_io.read_rows(p_file)
                            else:
                                legacy_p = self._legacy_parquet_file(clean_sym, clean_exch, base_tf)
                                if legacy_p.exists():
                                    existing_rows = self._parquet_io.read_rows(legacy_p)
                                else:
                                    legacy_sql = conn.execute(
                                        "SELECT ts_ist, trade_date, open, high, low, close, volume, oi, source "
                                        "FROM candles WHERE instrument_id = ? AND provider = ? AND timeframe = ?",
                                        (inst_id, eff_provider, base_tf),
                                    ).fetchall()
                                    if legacy_sql:
                                        existing_rows = [dict(r) for r in legacy_sql]
                            merged_by_ts = {str(r["ts_ist"]): r for r in existing_rows}
                            for r in normalized_new:
                                merged_by_ts[str(r["ts_ist"])] = r
                            ordered_all = [merged_by_ts[k] for k in sorted(merged_by_ts.keys())]
                            self._parquet_io.write_rows(p_file, ordered_all)
                            if ordered_all:
                                parquet_meta = (
                                    len(ordered_all),
                                    str(ordered_all[0]["trade_date"]),
                                    str(ordered_all[-1]["trade_date"]),
                                )
                        rows_inserted = len(all_candles)
                    else:
                        if adj_mode == "raw":
                            conn.executemany(
                                """
                                INSERT OR REPLACE INTO candles
                                (instrument_id, symbol, exchange, provider, timeframe, ts_ist, trade_date,
                                 open, high, low, close, volume, oi, source)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                [
                                    (
                                        inst_id,
                                        clean_sym,
                                        clean_exch,
                                        eff_provider,
                                        base_tf,
                                        c["ts_ist"],
                                        c["trade_date"],
                                        float(c["open"]),
                                        float(c["high"]),
                                        float(c["low"]),
                                        float(c["close"]),
                                        int(c.get("volume", 0)),
                                        int(c.get("oi", 0)),
                                        eff_provider,
                                    )
                                    for c in all_candles
                                ],
                            )
                            rows_inserted = len(all_candles)
                            agg_cat = conn.execute(
                                "SELECT COUNT(*) AS cnt, MIN(trade_date) AS s_d, MAX(trade_date) AS e_d "
                                "FROM candles WHERE instrument_id = ? AND provider = ? AND timeframe = ?",
                                (inst_id, eff_provider, base_tf),
                            ).fetchone()
                        else:
                            conn.executemany(
                                """
                                INSERT OR REPLACE INTO candles_adjusted
                                (instrument_id, symbol, exchange, timeframe, provider, adjustment_mode,
                                 ts_ist, trade_date, open, high, low, close, volume, oi, source)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                [
                                    (
                                        inst_id,
                                        clean_sym,
                                        clean_exch,
                                        base_tf,
                                        eff_provider,
                                        adj_mode,
                                        c["ts_ist"],
                                        c["trade_date"],
                                        float(c["open"]),
                                        float(c["high"]),
                                        float(c["low"]),
                                        float(c["close"]),
                                        int(c.get("volume", 0)),
                                        int(c.get("oi", 0)),
                                        eff_provider,
                                    )
                                    for c in all_candles
                                ],
                            )
                            rows_inserted = len(all_candles)
                            agg_cat = conn.execute(
                                "SELECT COUNT(*) AS cnt, MIN(trade_date) AS s_d, MAX(trade_date) AS e_d "
                                "FROM candles_adjusted "
                                "WHERE symbol = ? AND exchange = ? AND timeframe = ? AND provider = ? AND adjustment_mode = ?",
                                (clean_sym, clean_exch, base_tf, eff_provider, adj_mode),
                            ).fetchone()
                        if agg_cat and int(agg_cat["cnt"] or 0) > 0:
                            parquet_meta = (int(agg_cat["cnt"]), str(agg_cat["s_d"]), str(agg_cat["e_d"]))

                    if parquet_meta is not None:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO dataset_catalog
                            (instrument_id, symbol, exchange, timeframe, row_count, start_date, end_date, provider, storage_backend, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                inst_id,
                                clean_sym,
                                clean_exch,
                                base_tf,
                                parquet_meta[0],
                                parquet_meta[1],
                                parquet_meta[2],
                                eff_provider,
                                storage_backend,
                                now_ist_str,
                            ),
                        )

                known_min_data_iso: Optional[str] = min(dates_with_data) if dates_with_data else None
                if history_entry and history_entry.get("start_date"):
                    h_min = str(history_entry["start_date"])
                    if known_min_data_iso is None or h_min < known_min_data_iso:
                        known_min_data_iso = h_min

                coverage_rows = []
                for d_item in checked_weekdays:
                    d_iso = d_item.isoformat()
                    if d_iso in dates_with_data:
                        coverage_rows.append((inst_id, clean_sym, clean_exch, eff_provider, base_tf, d_iso, "data", now_ist_str))
                    elif is_exchange_holiday(d_item, clean_exch):
                        coverage_rows.append((inst_id, clean_sym, clean_exch, eff_provider, base_tf, d_iso, "exchange_holiday", now_ist_str))
                    elif known_min_data_iso is not None and d_iso < known_min_data_iso and d_item < (today_ist - timedelta(days=1)):
                        coverage_rows.append((inst_id, clean_sym, clean_exch, eff_provider, base_tf, d_iso, "no_history", now_ist_str))
                    else:
                        coverage_rows.append((inst_id, clean_sym, clean_exch, eff_provider, base_tf, d_iso, "provider_missing", now_ist_str))

                if coverage_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO download_coverage
                        (instrument_id, symbol, exchange, provider, timeframe, covered_date, status, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        coverage_rows,
                    )

                updated_history = self._upsert_asset_history(
                    conn,
                    instrument_id=inst_id,
                    symbol=clean_sym,
                    exchange=clean_exch,
                    base_tf=base_tf,
                    provider=eff_provider,
                    adjustment_mode=adj_mode,
                    storage_backend=storage_backend,
                    now_ist_str=now_ist_str,
                    observed_dates=dates_with_data,
                    checked_start=start_d,
                    checked_end=end_d,
                    parquet_months=touched_months,
                    row_count_override=parquet_meta[0] if parquet_meta is not None else None,
                )
                conn.commit()
        elif history_entry is None:
            now_ist_str = _hist_now_ist().isoformat(timespec="seconds")
            with self._connect() as conn:
                updated_history = self._upsert_asset_history(
                    conn,
                    instrument_id=inst_id,
                    symbol=clean_sym,
                    exchange=clean_exch,
                    base_tf=base_tf,
                    provider=eff_provider,
                    adjustment_mode=adj_mode,
                    storage_backend="parquet" if self._parquet_available() else "sqlite",
                    now_ist_str=now_ist_str,
                    observed_dates={d.isoformat() for d in covered},
                    checked_start=start_d,
                    checked_end=end_d,
                )
                conn.commit()

        snapshot = self.get_records(
            symbol=clean_sym,
            exchange=clean_exch,
            timeframe=tf,
            from_date=start_d.isoformat(),
            to_date=end_d.isoformat(),
            view="snapshot",
            provider=eff_provider,
            adjustment_mode=adj_mode,
        )

        resampled_note = f" (resampled from canonical {base_tf})" if tf != base_tf else ""
        return {
            "ok": True,
            "symbol": clean_sym,
            "exchange": clean_exch,
            "timeframe": tf,
            "base_timeframe": base_tf,
            "resampled": tf != base_tf,
            "provider": eff_provider,
            "adjustment_mode": adj_mode,
            "requested_range": {"from": start_d.isoformat(), "to": end_d.isoformat()},
            "total_weekdays_in_range": total_weekdays,
            "existing_days_skipped": skipped_existing_days,
            "missing_days_count": max(0, total_weekdays - skipped_existing_days),
            "missing_ranges_fetched": fetched_ranges,
            "api_calls_made": api_calls_made,
            "rows_inserted": rows_inserted,
            "cache_hit_only": api_calls_made == 0,
            "catalog_hit": False,
            "asset_history": updated_history,
            "message": (
                f"All {skipped_existing_days} trading days already cached locally in {base_tf} — 0 API calls made{resampled_note}."
                if api_calls_made == 0
                else f"Fetched {len(fetched_ranges)} missing {base_tf} gap(s) via {api_calls_made} API call(s); skipped {skipped_existing_days} existing day(s){resampled_note}."
            ),
            "snapshot": snapshot,
        }




historical_data_manager = _lazy_singleton("historical_data_manager", HistoricalDataManager)

__all__ = ["HistoricalDataManager", "historical_data_manager"]
