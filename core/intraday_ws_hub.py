"""
core/intraday_ws_hub.py
=======================
Unified Nifty 500 Intraday 1-Minute Backfill & Persistent WebSocket Bar Hub.

Implements strict zero-API-storm intraday market data architecture:
1. On first broker login of the day (if after 09:15 IST on a trading weekday):
   - Downloads 1-minute OHLCV bars from 09:15 IST to login time (max 1 intraday
     API call per stock) for all Nifty 500 stocks and saves them to the canonical
     HistoricalDataManager store.
   - Immediately subscribes ALL Nifty 500 stocks onto the persistent Broker
     WebSocket (`scope="nifty500_core"`).
   - If login happens BEFORE 09:15 IST, makes 0 REST API calls and subscribes
     Nifty 500 on WebSocket right away so bars build live from the opening bell.
2. If the user logs out and logs back in later the same day:
   - Inspects locally stored 1-minute bars for each Nifty 500 stock and computes
     the exact unavailable minute range(s) between 09:15 IST and latest completed
     minute.
   - Backfills ONLY the unavailable 1-minute bars (0 API calls for symbols that
     already have all completed bars up to the current minute).
   - Re-subscribes all Nifty 500 stocks onto the persistent Broker WebSocket.
3. All downstream engines — Screener, Live WS Screener, Scanner Alerts, Paper
   Trading, and Live Trading — consume the persisted + live WebSocket 1-minute
   bars and cached WebSocket quotes with ZERO additional REST API calls.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from config import IST_TZ
from core.calendar import is_exchange_holiday, is_trading_day, session_bounds_minutes

logger = logging.getLogger(__name__)

_MARKET_OPEN_MIN = 9 * 60 + 15   # Default NSE 09:15 IST
_MARKET_CLOSE_MIN = 15 * 60 + 30  # Default NSE 15:30 IST (last 1m bar starts at 15:29)
_LAST_1M_BAR_MIN = 15 * 60 + 29
_WS_PREOPEN_MIN = 8 * 60          # 08:00 IST (subscribe live WS ready for 09:15 open)
_WS_POSTCLOSE_MIN = 15 * 60 + 35  # 15:35 IST (flush & release live WS after NSE close)


def _is_trading_day(d: date) -> bool:
    return is_trading_day(d, "NSE")


def _should_subscribe_live_ws(now_ist: datetime) -> bool:
    """
    True only during the NSE live/pre-open WebSocket window (08:00..15:35 IST on
    non-holiday weekdays). Avoids opening idle broker WebSockets on weekends,
    exchange holidays, or overnight after market close.
    """
    if not _is_trading_day(now_ist.date()):
        return False
    open_m, close_m = session_bounds_minutes("NSE", as_of_date=now_ist.date())
    cur_min = now_ist.hour * 60 + now_ist.minute
    return min(_WS_PREOPEN_MIN, open_m - 60) <= cur_min <= max(_WS_POSTCLOSE_MIN, close_m + 5)


def _now_ist() -> datetime:
    return datetime.now(tz=IST_TZ)


def _floor_minute_ist(dt: datetime) -> datetime:
    dt_ist = dt.astimezone(IST_TZ) if dt.tzinfo else dt.replace(tzinfo=IST_TZ)
    return dt_ist.replace(second=0, microsecond=0)


def _parse_ts_ist(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(IST_TZ) if dt.tzinfo else dt.replace(tzinfo=IST_TZ)
    except ValueError:
        return None


def _latest_completed_1m_bar_start(now_ist: datetime, exchange: str = "NSE") -> Optional[datetime]:
    """
    Return the start timestamp (HH:MM:00 IST) of the latest COMPLETED 1-minute
    regular-session bar on `now_ist.date()`, or None if market has not yet
    completed the opening 1m bar or today is a weekend/holiday.
    """
    d = now_ist.date()
    if not is_trading_day(d, exchange):
        return None
    open_m, close_m = session_bounds_minutes(exchange, as_of_date=d)
    cur_min = now_ist.hour * 60 + now_ist.minute
    if cur_min < (open_m + 1):
        # Opening 1m bar has not completed yet
        return None
    last_bar_min = min(cur_min - 1, close_m - 1)
    hh, mm = divmod(last_bar_min, 60)
    return datetime(d.year, d.month, d.day, hh, mm, 0, tzinfo=IST_TZ)


def compute_missing_1m_ranges(
    existing_ts_ist: Iterable[str],
    trade_day: date,
    target_last_bar: datetime,
) -> List[Tuple[datetime, datetime]]:
    """
    Given existing 1-minute bar `ts_ist` strings for `trade_day`, return contiguous
    `(start_dt, end_dt)` ranges of missing 1-minute bar start timestamps between
    `09:15:00 IST` and `target_last_bar` (inclusive).
    """
    open_dt = datetime(trade_day.year, trade_day.month, trade_day.day, 9, 15, 0, tzinfo=IST_TZ)
    end_dt = _floor_minute_ist(target_last_bar)
    if end_dt < open_dt:
        return []

    present_mins: Set[int] = set()
    day_prefix = trade_day.isoformat()
    for ts in existing_ts_ist:
        s = str(ts or "")
        if not s.startswith(day_prefix):
            continue
        parsed = _parse_ts_ist(s)
        if parsed is None or parsed.date() != trade_day:
            continue
        m = parsed.hour * 60 + parsed.minute
        if _MARKET_OPEN_MIN <= m <= _LAST_1M_BAR_MIN:
            present_mins.add(m)

    end_min = min(end_dt.hour * 60 + end_dt.minute, _LAST_1M_BAR_MIN)
    ranges: List[Tuple[datetime, datetime]] = []
    gap_start: Optional[int] = None
    for m in range(_MARKET_OPEN_MIN, end_min + 1):
        if m not in present_mins:
            if gap_start is None:
                gap_start = m
        else:
            if gap_start is not None:
                sh, sm = divmod(gap_start, 60)
                eh, em = divmod(m - 1, 60)
                ranges.append(
                    (
                        datetime(trade_day.year, trade_day.month, trade_day.day, sh, sm, 0, tzinfo=IST_TZ),
                        datetime(trade_day.year, trade_day.month, trade_day.day, eh, em, 0, tzinfo=IST_TZ),
                    )
                )
                gap_start = None
    if gap_start is not None:
        sh, sm = divmod(gap_start, 60)
        eh, em = divmod(end_min, 60)
        ranges.append(
            (
                datetime(trade_day.year, trade_day.month, trade_day.day, sh, sm, 0, tzinfo=IST_TZ),
                datetime(trade_day.year, trade_day.month, trade_day.day, eh, em, 0, tzinfo=IST_TZ),
            )
        )
    return ranges


class Nifty500IntradayWSHub:
    """
    Coordinates daily Nifty 500 intraday 1-minute gap backfill on broker login,
    automatic persistent Broker WebSocket subscription for all Nifty 500 stocks,
    real-time 1-minute bar aggregation from ticks, and batched local persistence.
    """

    def __init__(
        self,
        *,
        hist_manager: Any = None,
        feed_manager: Any = None,
        universe_resolver: Any = None,
        flush_interval_sec: float = 3.0,
        backfill_workers: int = 4,
    ) -> None:
        self._hist_override = hist_manager
        self._feed_override = feed_manager
        self._univ_override = universe_resolver
        self._flush_interval_sec = max(0.2, float(flush_interval_sec))
        self._backfill_workers = max(1, min(8, int(backfill_workers)))

        self._lock = threading.RLock()
        self._active = False
        self._ws_subscribed = False
        self._broker_id: str = ""
        self._active_date: str = ""
        self._universe_symbols: List[str] = []
        self._universe_set: Set[str] = set()

        # Per-symbol real-time 1m bar construction state for today
        # sym -> {"bar": {...}, "prev_cum_vol": int}
        self._forming: Dict[str, Dict[str, Any]] = {}
        # sym -> {ts_ist: bar_dict} completed today in-memory (also flushed to disk)
        self._completed_today: Dict[str, Dict[str, Dict[str, Any]]] = {}
        # sym -> {ts_ist: bar_dict} pending flush to HistoricalDataManager
        self._dirty_bars: Dict[str, Dict[str, Dict[str, Any]]] = {}
        # Symbols that have completed login backfill (or didn't need backfill) today
        self._synced_symbols: Set[str] = set()

        # Sync / backfill telemetry
        self._backfill_running = False
        self._backfill_total = 0
        self._backfill_done = 0
        self._backfill_api_calls = 0
        self._backfill_bars_saved = 0
        self._backfill_errors = 0
        self._last_login_ist: str = ""
        self._last_logout_ist: str = ""
        self._last_backfill_started_ist: str = ""
        self._last_backfill_finished_ist: str = ""
        self._last_error: str = ""
        self._ws_bars_finalized = 0
        self._ws_bars_flushed = 0
        self._ws_ticks_ingested = 0

        # Background threads
        self._stop_ev = threading.Event()
        self._bg_thread: Optional[threading.Thread] = None
        self._backfill_thread: Optional[threading.Thread] = None
        self._backfill_cancel = threading.Event()

    # ── Lazy singleton accessors ──────────────────────────────────────────

    @property
    def _hist(self):
        if self._hist_override is not None:
            return self._hist_override
        from core.historical import historical_data_manager

        return historical_data_manager

    @property
    def _feed(self):
        if self._feed_override is not None:
            return self._feed_override
        from core.feed_manager import feed_manager

        return feed_manager

    @property
    def _universes(self):
        if self._univ_override is not None:
            return self._univ_override
        from screener.universes import universe_resolver

        return universe_resolver

    # ── Universe Resolution ───────────────────────────────────────────────

    def resolve_nifty500_symbols(self) -> List[str]:
        """Resolve Nifty 500 constituents (falls back cleanly to Nifty 50 / Default Watchlist if offline)."""
        for uid in ("NIFTY_500", "NIFTY_200", "NIFTY_50", "DEFAULT_WATCHLIST"):
            try:
                bundle = self._universes.resolve(uid, exchange="NSE")
                syms = [str(s).strip().upper() for s in (bundle.get("symbols") or []) if str(s).strip()]
                if syms:
                    return syms
            except Exception as exc:
                logger.debug("Nifty500IntradayWSHub universe fallback (%s): %s", uid, exc)
        return []

    # ── Broker Login / Logout Lifecycle ───────────────────────────────────

    def on_broker_login(
        self,
        broker_id: str,
        *,
        symbols: Optional[List[str]] = None,
        now_ist: Optional[datetime] = None,
        blocking: bool = False,
        intraday_fetcher: Optional[Callable[[str, str, datetime, datetime], List[Dict[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        """
        Called whenever a broker session is established (OAuth login, analytics token,
        or server startup when already authenticated):
        - Step 1: On first login after 09:15 IST, downloads 09:15 -> login time 1m bars
          for all Nifty 500 stocks and immediately subscribes Nifty 500 on Broker WS.
        - Step 2: On re-login after logout, computes unavailable 1m bars per stock and
          backfills ONLY the missing bars, then re-subscribes Nifty 500 on Broker WS.
        """
        bid = (broker_id or "").strip().lower()
        if bid not in {"upstox", "zerodha"}:
            return {"ok": False, "skipped": True, "reason": f"Broker '{bid}' does not use intraday WS hub."}

        now_dt = now_ist or _now_ist()
        today_iso = now_dt.date().isoformat()

        resolved_syms = (
            [str(s).strip().upper() for s in symbols if str(s).strip()]
            if symbols is not None
            else self.resolve_nifty500_symbols()
        )
        if not resolved_syms:
            return {"ok": False, "reason": "Could not resolve Nifty 500 constituent list."}

        with self._lock:
            # Reset daily in-memory buffers on a new IST date
            if self._active_date != today_iso:
                self._forming.clear()
                self._completed_today.clear()
                self._dirty_bars.clear()
                self._synced_symbols.clear()
                self._ws_bars_finalized = 0
                self._ws_bars_flushed = 0
                self._backfill_api_calls = 0
                self._backfill_bars_saved = 0
                self._backfill_errors = 0
                self._active_date = today_iso

            self._broker_id = bid
            self._universe_symbols = list(resolved_syms)
            self._universe_set = set(resolved_syms)
            self._active = True
            self._last_login_ist = now_dt.isoformat(timespec="seconds")
            self._last_error = ""
            # Cancel any previous backfill pass before starting a fresh gap check
            self._backfill_cancel.set()

        # Subscribe ALL Nifty 500 stocks onto the persistent Broker WebSocket ONLY during
        # the NSE live/pre-open trading window (08:00-15:35 IST on trading weekdays).
        # On weekends, exchange holidays, or after market close, do NOT open an idle WS.
        subs = [
            {"symbol": s, "exchange": "NSE", "instrument_type": "EQUITY"}
            for s in resolved_syms
        ]
        should_ws = _should_subscribe_live_ws(now_dt)
        if should_ws:
            try:
                subscribed = bool(self._feed.ensure_nifty500_ws(bid, subs))
                with self._lock:
                    self._ws_subscribed = subscribed
            except Exception as exc:
                with self._lock:
                    self._ws_subscribed = False
                logger.warning("Failed to subscribe Nifty 500 on %s WebSocket: %s", bid, exc)
        else:
            with self._lock:
                was_sub = self._ws_subscribed
                self._ws_subscribed = False
            if was_sub:
                try:
                    self._feed.release_nifty500_ws(broker_id=bid)
                except Exception as exc:
                    logger.debug("release_nifty500_ws off-hours error: %s", exc)

        # Ensure background minute-rollover + disk-flusher thread is running
        self._start_background_loop()

        # Run Step 1 / Step 2 gap backfill for unavailable 1m bars if after 09:15 IST
        new_cancel = threading.Event()
        with self._lock:
            self._backfill_cancel = new_cancel

        if blocking:
            self._run_backfill_pass(
                bid=bid,
                symbols=resolved_syms,
                now_dt=now_dt,
                cancel_ev=new_cancel,
                intraday_fetcher=intraday_fetcher,
            )
        else:
            t = threading.Thread(
                target=self._run_backfill_pass,
                kwargs={
                    "bid": bid,
                    "symbols": resolved_syms,
                    "now_dt": now_dt,
                    "cancel_ev": new_cancel,
                    "intraday_fetcher": intraday_fetcher,
                },
                name=f"algodesk-nifty500-backfill-{bid}",
                daemon=True,
            )
            with self._lock:
                self._backfill_thread = t
            t.start()

        return {"ok": True, **self.status()}

    def on_broker_logout(self, broker_id: Optional[str] = None, *, now_ist: Optional[datetime] = None) -> Dict[str, Any]:
        """
        Called when the user logs out / disconnects a broker:
        - Cancels any in-progress backfill.
        - Flushes all completed 1-minute bars built from WS ticks to disk.
        - Releases the Nifty 500 persistent WebSocket scope so no ticks/bars accrue
          while logged out; when the user logs back in, Step 2 backfills the exact gap.
        """
        now_dt = now_ist or _now_ist()
        bid_req = (broker_id or "").strip().lower()
        with self._lock:
            if bid_req and self._broker_id and bid_req != self._broker_id:
                return {"ok": True, "skipped": True}
            self._backfill_cancel.set()
            self._active = False
            self._ws_subscribed = False
            self._last_logout_ist = now_dt.isoformat(timespec="seconds")
            # Finalize any elapsed forming bars before flushing, and clear partial forming bar
            # (on re-login, Step 2 will cleanly backfill the interrupted minute & gap!)
            self._rollover_elapsed_bars_locked(now_dt)
            self._forming.clear()
            # Clear synced flag so re-login MUST re-verify missing 1m bars for every symbol
            self._synced_symbols.clear()

        self.flush_dirty_bars()

        try:
            self._feed.release_nifty500_ws(broker_id=bid_req or None)
        except Exception as exc:
            logger.debug("release_nifty500_ws error: %s", exc)

        return {"ok": True, **self.status()}

    def stop(self) -> None:
        with self._lock:
            bid = self._broker_id
            was_sub = self._ws_subscribed
            self._ws_subscribed = False
            self._active = False
        self._stop_ev.set()
        self._backfill_cancel.set()
        self.flush_dirty_bars()
        if was_sub:
            try:
                self._feed.release_nifty500_ws(broker_id=bid or None)
            except Exception:
                pass

    # ── Step 1 & Step 2 Gap Backfill Worker ───────────────────────────────

    def _default_fetch_intraday_1m(
        self,
        broker_id: str,
        symbol: str,
        gap_start: datetime,
        gap_end: datetime,
    ) -> List[Dict[str, Any]]:
        """
        Fetch today's 1-minute bars for `symbol` using AT MOST ONE API call:
        - Upstox: `/v3/historical-candle/intraday/{key}/minutes/1` (1 HTTP call!)
        - Zerodha: `/instruments/historical/{token}/minute?from=gap_start&to=gap_end` (1 HTTP call!)
        """
        trade_day = gap_start.date()
        if broker_id == "upstox":
            rows = self._hist._fetch_upstox_chunk(
                symbol=symbol,
                exchange="NSE",
                timeframe="1minute",
                chunk_start=trade_day,
                chunk_end=trade_day,
            )
        elif broker_id == "zerodha":
            rows = self._hist._fetch_zerodha_intraday_range(
                symbol=symbol,
                exchange="NSE",
                start_dt=gap_start,
                end_dt=gap_end,
            )
        else:
            return []
        return rows or []

    def _run_backfill_pass(
        self,
        *,
        bid: str,
        symbols: List[str],
        now_dt: datetime,
        cancel_ev: threading.Event,
        intraday_fetcher: Optional[Callable[[str, str, datetime, datetime], List[Dict[str, Any]]]] = None,
    ) -> None:
        today_d = now_dt.date()
        today_iso = today_d.isoformat()
        target_last_bar = _latest_completed_1m_bar_start(now_dt)

        with self._lock:
            self._backfill_running = True
            self._backfill_total = len(symbols)
            self._backfill_done = 0
            self._last_backfill_started_ist = _now_ist().isoformat(timespec="seconds")

        # Before 09:16 IST or weekend/holiday -> 0 API calls needed; mark all synced immediately!
        if target_last_bar is None:
            with self._lock:
                self._synced_symbols.update(symbols)
                self._backfill_done = len(symbols)
                self._backfill_running = False
                self._last_backfill_finished_ist = _now_ist().isoformat(timespec="seconds")
                ws_sub = self._ws_subscribed
            if not _is_trading_day(today_d):
                logger.info(
                    "Nifty500IntradayWSHub (%s): non-trading day (%s) — 0 backfill API calls; live WS subscription skipped.",
                    bid.upper(),
                    today_iso,
                )
            elif ws_sub:
                logger.info(
                    "Nifty500IntradayWSHub (%s): pre-open login before 09:16 IST — 0 backfill API calls; %d symbols subscribed via WS.",
                    bid.upper(),
                    len(symbols),
                )
            else:
                logger.info(
                    "Nifty500IntradayWSHub (%s): off-hours login before 08:00 IST — 0 backfill API calls; live WS subscription deferred until pre-open.",
                    bid.upper(),
                )
            return

        # Ensure broker instrument master is loaded once before parallel workers start
        master_loaded = False
        if intraday_fetcher is None:
            try:
                from core.instruments import instrument_index

                sync_meta = instrument_index.stats().get("sync_meta", {})
                if bid == "upstox" and "upstox" not in sync_meta:
                    instrument_index.sync_upstox_master()
                    sync_meta = instrument_index.stats().get("sync_meta", {})
                elif bid == "zerodha" and "zerodha" not in sync_meta:
                    instrument_index.sync_zerodha_master()
                    sync_meta = instrument_index.stats().get("sync_meta", {})
                master_loaded = bid in sync_meta
            except Exception as exc:
                logger.debug("Instrument master pre-sync skipped (%s): %s", bid, exc)

        # Phase A: Check local storage for every Nifty 500 stock to find ONLY symbols with missing 1m bars
        missing_work: List[Tuple[str, List[Tuple[datetime, datetime]]]] = []
        already_complete = 0
        for sym in symbols:
            if cancel_ev.is_set():
                break
            try:
                rec = self._hist.get_records(
                    symbol=sym,
                    exchange="NSE",
                    timeframe="1minute",
                    from_date=today_iso,
                    to_date=today_iso,
                    view="full",
                    provider=bid,
                    adjustment_mode="raw",
                )
                existing_rows = rec.get("rows", []) if isinstance(rec, dict) else []
            except Exception:
                existing_rows = []

            existing_ts = [str(r.get("ts_ist") or "") for r in existing_rows]
            with self._lock:
                in_mem = self._completed_today.get(sym)
                if in_mem:
                    existing_ts.extend(in_mem.keys())

            gaps = compute_missing_1m_ranges(existing_ts, today_d, target_last_bar)
            if not gaps:
                already_complete += 1
                with self._lock:
                    self._synced_symbols.add(sym)
                    self._backfill_done += 1
            else:
                missing_work.append((sym, gaps))

        if cancel_ev.is_set():
            with self._lock:
                self._backfill_running = False
            return

        if not missing_work:
            with self._lock:
                self._backfill_running = False
                self._last_backfill_finished_ist = _now_ist().isoformat(timespec="seconds")
            logger.info(
                "Nifty500IntradayWSHub (%s): all %d symbols already have complete 1m bars up to %s — 0 API calls made.",
                bid.upper(),
                already_complete,
                target_last_bar.strftime("%H:%M IST"),
            )
            return

        # Pre-filter any delisted/unresolvable symbols against the loaded broker instrument master
        # so we never fire doomed REST calls for non-existent instrument keys.
        if intraday_fetcher is None and master_loaded:
            try:
                from core.instruments import instrument_index

                subs_to_check = [
                    {"symbol": sym, "exchange": "NSE", "instrument_type": "EQUITY"}
                    for sym, _ in missing_work
                ]
                resolved_map = instrument_index.resolve_keys_batch(subs_to_check, broker_id=bid)
                resolvable_syms = {
                    str(meta.get("symbol") or "").strip().upper()
                    for meta in resolved_map.values()
                    if isinstance(meta, dict)
                }
                filtered_work: List[Tuple[str, List[Tuple[datetime, datetime]]]] = []
                skipped_syms: List[str] = []
                for sym, gaps in missing_work:
                    if sym in resolvable_syms:
                        filtered_work.append((sym, gaps))
                    else:
                        skipped_syms.append(sym)
                if skipped_syms:
                    sample = ", ".join(skipped_syms[:5])
                    logger.warning(
                        "Nifty500IntradayWSHub (%s): skipping %d unresolvable symbol(s) not in broker master (e.g. %s).",
                        bid.upper(),
                        len(skipped_syms),
                        sample,
                    )
                    with self._lock:
                        self._backfill_done += len(skipped_syms)
                missing_work = filtered_work
            except Exception as exc:
                logger.debug("Instrument master pre-filter skipped (%s): %s", bid, exc)

        if not missing_work:
            with self._lock:
                self._backfill_running = False
                self._last_backfill_finished_ist = _now_ist().isoformat(timespec="seconds")
            logger.info(
                "Nifty500IntradayWSHub (%s): backfill complete — 0 API calls, 0 1m bars saved.",
                bid.upper(),
            )
            return

        logger.info(
            "Nifty500IntradayWSHub (%s): backfilling unavailable 1m bars up to %s for %d/%d stocks (%d already complete).",
            bid.upper(),
            target_last_bar.strftime("%H:%M IST"),
            len(missing_work),
            len(symbols),
            already_complete,
        )

        # Rate-limit pacing lock shared across workers
        pace_lock = threading.Lock()
        next_allowed_mono = [0.0]
        # Upstox allows ~25 req/sec; ~12 req/sec (80ms spacing) keeps us far below HTTP 429
        min_spacing_sec = 0.0 if intraday_fetcher is not None else 0.08

        def _process_one(sym: str, gaps: List[Tuple[datetime, datetime]]) -> Tuple[str, int, int, Optional[str]]:
            if cancel_ev.is_set():
                return sym, 0, 0, None
            gap_start = gaps[0][0]
            gap_end = gaps[-1][1]
            # Build exact set of missing minute ISO timestamps so we ONLY store unavailable bars
            missing_ts_set: Set[str] = set()
            for gs, ge in gaps:
                cur = gs
                while cur <= ge:
                    missing_ts_set.add(cur.isoformat(timespec="seconds"))
                    cur += timedelta(minutes=1)

            api_calls = 0
            fetched_rows: List[Dict[str, Any]] = []
            last_err: Optional[str] = None
            for attempt in range(2):
                if cancel_ev.is_set():
                    return sym, api_calls, 0, None
                if min_spacing_sec > 0.0:
                    with pace_lock:
                        now_m = time.monotonic()
                        wait = next_allowed_mono[0] - now_m
                        if wait > 0:
                            time.sleep(wait)
                        next_allowed_mono[0] = time.monotonic() + min_spacing_sec
                try:
                    api_calls += 1
                    if intraday_fetcher is not None:
                        fetched_rows = intraday_fetcher(sym, "NSE", gap_start, gap_end) or []
                    else:
                        fetched_rows = self._default_fetch_intraday_1m(bid, sym, gap_start, gap_end) or []
                    last_err = None
                    break
                except Exception as exc:
                    last_err = str(exc)
                    if "429" in last_err and attempt == 0:
                        # Respect rate-limit backoff once
                        if cancel_ev.wait(2.5):
                            return sym, api_calls, 0, last_err
                        continue
                    break

            if last_err is not None:
                return sym, api_calls, 0, last_err

            # Filter strictly to unavailable bars within [gap_start, target_last_bar] on today_d
            filtered_bars: List[Dict[str, Any]] = []
            for row in fetched_rows:
                parsed = _parse_ts_ist(row.get("ts_ist"))
                if parsed is None or parsed.date() != today_d:
                    continue
                bar_dt = _floor_minute_ist(parsed)
                bar_ts = bar_dt.isoformat(timespec="seconds")
                if bar_ts not in missing_ts_set:
                    continue
                filtered_bars.append(
                    {
                        "ts_ist": bar_ts,
                        "trade_date": today_iso,
                        "open": float(row["open"]),
                        "high": float(row["high"]),
                        "low": float(row["low"]),
                        "close": float(row["close"]),
                        "volume": int(row.get("volume", 0) or 0),
                        "oi": int(row.get("oi", 0) or 0),
                    }
                )

            if filtered_bars:
                try:
                    self._hist.upsert_live_1m_bars(
                        symbol=sym,
                        exchange="NSE",
                        bars=filtered_bars,
                        provider=bid,
                        mark_date_covered=True,
                    )
                except Exception as exc:
                    return sym, api_calls, 0, f"persist failed: {exc}"
                with self._lock:
                    bucket = self._completed_today.setdefault(sym, {})
                    for b in filtered_bars:
                        bucket[b["ts_ist"]] = dict(b)
            return sym, api_calls, len(filtered_bars), None

        workers = 1 if intraday_fetcher is not None else self._backfill_workers
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_process_one, sym, gaps) for sym, gaps in missing_work]
            for fut in as_completed(futs):
                if cancel_ev.is_set():
                    break
                try:
                    sym, calls, saved, err = fut.result()
                except Exception as exc:
                    with self._lock:
                        self._backfill_errors += 1
                        self._backfill_done += 1
                        self._last_error = str(exc)
                    continue
                with self._lock:
                    self._backfill_api_calls += calls
                    self._backfill_bars_saved += saved
                    self._backfill_done += 1
                    if err:
                        self._backfill_errors += 1
                        self._last_error = f"{sym}: {err}"
                    else:
                        self._synced_symbols.add(sym)

        with self._lock:
            self._backfill_running = False
            self._last_backfill_finished_ist = _now_ist().isoformat(timespec="seconds")
            err_count = self._backfill_errors
            last_err = self._last_error
        if err_count > 0 and last_err:
            logger.warning(
                "Nifty500IntradayWSHub (%s): backfill finished — %d API calls, %d 1m bars saved, %d errors (last: %s).",
                bid.upper(),
                self._backfill_api_calls,
                self._backfill_bars_saved,
                err_count,
                last_err,
            )
        else:
            logger.info(
                "Nifty500IntradayWSHub (%s): backfill complete — %d API calls, %d 1m bars saved.",
                bid.upper(),
                self._backfill_api_calls,
                self._backfill_bars_saved,
            )

    # ── Real-Time WebSocket Tick -> 1-Minute OHLCV Bar Builder ────────────

    def ingest_ticks(self, broker_id: str, quotes: Dict[str, Dict[str, Any]]) -> int:
        """
        Ingest real-time ticks pushed from the persistent Broker WebSocket and
        aggregate them into 1-minute OHLCV candles for every symbol.
        Returns the number of newly completed 1-minute bars finalized on this batch.
        """
        if not quotes:
            return 0
        bid = (broker_id or "").strip().lower()
        finalized = 0
        now_dt = _now_ist()
        today_d = now_dt.date()
        today_iso = today_d.isoformat()

        with self._lock:
            if not self._active:
                return 0
            if self._active_date != today_iso:
                self._forming.clear()
                self._completed_today.clear()
                self._dirty_bars.clear()
                self._synced_symbols.clear()
                self._active_date = today_iso
            if bid and not self._broker_id:
                self._broker_id = bid

            for sym_key, q in quotes.items():
                if not isinstance(q, dict):
                    continue
                sym = str(q.get("symbol") or sym_key).strip().upper()
                if not sym:
                    continue
                ltp_raw = q.get("ltp")
                if ltp_raw is None:
                    continue
                try:
                    ltp = float(ltp_raw)
                except (TypeError, ValueError):
                    continue
                if ltp <= 0:
                    continue

                tick_dt = (
                    _parse_ts_ist(q.get("source_timestamp_ist"))
                    or _parse_ts_ist(q.get("ts_ist"))
                    or now_dt
                )
                # Ignore out-of-session ticks (pre-open < open_m or post-close >= close_m)
                if tick_dt.date() != today_d:
                    continue
                open_m, close_m = session_bounds_minutes("NSE", as_of_date=today_d)
                t_min = tick_dt.hour * 60 + tick_dt.minute
                if t_min < open_m or t_min >= close_m:
                    continue

                self._ws_ticks_ingested += 1
                bar_dt = _floor_minute_ist(tick_dt)
                bar_ts = bar_dt.isoformat(timespec="seconds")

                cum_vol = int(q.get("volume") or 0)
                oi_val = int(q.get("oi") or 0)

                entry = self._forming.get(sym)
                if entry is None:
                    self._forming[sym] = {
                        "bar": {
                            "ts_ist": bar_ts,
                            "trade_date": today_iso,
                            "open": ltp,
                            "high": ltp,
                            "low": ltp,
                            "close": ltp,
                            "volume": 0,
                            "oi": oi_val,
                            "session_tag": "regular",
                        },
                        "prev_cum_vol": cum_vol,
                    }
                    continue

                cur_bar = entry["bar"]
                prev_cum = int(entry.get("prev_cum_vol", cum_vol))
                vol_delta = max(0, cum_vol - prev_cum) if cum_vol >= prev_cum else 0
                entry["prev_cum_vol"] = max(prev_cum, cum_vol)

                if cur_bar["ts_ist"] == bar_ts:
                    cur_bar["high"] = max(float(cur_bar["high"]), ltp)
                    cur_bar["low"] = min(float(cur_bar["low"]), ltp)
                    cur_bar["close"] = ltp
                    cur_bar["volume"] = int(cur_bar["volume"]) + vol_delta
                    if oi_val:
                        cur_bar["oi"] = oi_val
                elif bar_ts > cur_bar["ts_ist"]:
                    # Previous 1-minute bar just closed — commit it!
                    self._commit_completed_bar_locked(sym, dict(cur_bar))
                    finalized += 1
                    self._forming[sym] = {
                        "bar": {
                            "ts_ist": bar_ts,
                            "trade_date": today_iso,
                            "open": ltp,
                            "high": ltp,
                            "low": ltp,
                            "close": ltp,
                            "volume": vol_delta,
                            "oi": oi_val,
                            "session_tag": "regular",
                        },
                        "prev_cum_vol": max(prev_cum, cum_vol),
                    }

        return finalized

    def _commit_completed_bar_locked(self, sym: str, bar: Dict[str, Any]) -> None:
        ts_key = str(bar["ts_ist"])
        self._completed_today.setdefault(sym, {})[ts_key] = bar
        self._dirty_bars.setdefault(sym, {})[ts_key] = bar
        self._ws_bars_finalized += 1

    def _rollover_elapsed_bars_locked(self, now_dt: datetime) -> int:
        """
        Finalize any forming 1-minute bars whose minute has already elapsed on
        the wall clock (e.g. quiet stock with no tick yet in the new minute).
        """
        cur_min_iso = _floor_minute_ist(now_dt).isoformat(timespec="seconds")
        rolled = 0
        to_remove: List[str] = []
        for sym, entry in self._forming.items():
            bar = entry.get("bar")
            if not bar:
                continue
            bar_ts = str(bar["ts_ist"])
            if bar_ts < cur_min_iso:
                self._commit_completed_bar_locked(sym, dict(bar))
                to_remove.append(sym)
                rolled += 1
        for sym in to_remove:
            self._forming.pop(sym, None)
        return rolled

    def flush_dirty_bars(self, symbols: Optional[Iterable[str]] = None) -> int:
        """
        Persist completed WebSocket 1-minute bars to HistoricalDataManager in batch.
        """
        with self._lock:
            bid = self._broker_id or "upstox"
            if symbols is not None:
                wanted = {str(s).strip().upper() for s in symbols if str(s).strip()}
                to_flush = {
                    s: list(self._dirty_bars.pop(s).values())
                    for s in list(self._dirty_bars.keys())
                    if s in wanted
                }
            else:
                to_flush = {s: list(v.values()) for s, v in self._dirty_bars.items()}
                self._dirty_bars.clear()

        if not to_flush:
            return 0

        flushed_total = 0
        for sym, bars in to_flush.items():
            if not bars:
                continue
            bars.sort(key=lambda r: r["ts_ist"])
            try:
                self._hist.upsert_live_1m_bars(
                    symbol=sym,
                    exchange="NSE",
                    bars=bars,
                    provider=bid,
                    mark_date_covered=True,
                )
                flushed_total += len(bars)
            except Exception as exc:
                logger.debug("Nifty500IntradayWSHub flush failed for %s: %s", sym, exc)
                # Put back so next cycle retries
                with self._lock:
                    bucket = self._dirty_bars.setdefault(sym, {})
                    for b in bars:
                        bucket[b["ts_ist"]] = b

        if flushed_total > 0:
            with self._lock:
                self._ws_bars_flushed += flushed_total
        return flushed_total

    def _start_background_loop(self) -> None:
        with self._lock:
            if self._bg_thread and self._bg_thread.is_alive():
                return
            self._stop_ev.clear()
            self._bg_thread = threading.Thread(
                target=self._background_loop,
                name="algodesk-nifty500-ws-flusher",
                daemon=True,
            )
            self._bg_thread.start()

    def _background_loop(self) -> None:
        while not self._stop_ev.wait(self._flush_interval_sec):
            try:
                now_dt = _now_ist()
                should_ws = _should_subscribe_live_ws(now_dt)
                action: Optional[Tuple[str, str, List[Dict[str, str]]]] = None
                with self._lock:
                    if not self._active:
                        continue
                    self._rollover_elapsed_bars_locked(now_dt)
                    bid = self._broker_id
                    if bid and self._universe_symbols:
                        if should_ws and not self._ws_subscribed:
                            subs = [
                                {"symbol": s, "exchange": "NSE", "instrument_type": "EQUITY"}
                                for s in self._universe_symbols
                            ]
                            action = ("subscribe", bid, subs)
                        elif not should_ws and self._ws_subscribed:
                            action = ("release", bid, [])
                self.flush_dirty_bars()
                if action is not None:
                    kind, bid, subs = action
                    if kind == "subscribe":
                        try:
                            ok = bool(self._feed.ensure_nifty500_ws(bid, subs))
                            with self._lock:
                                self._ws_subscribed = ok
                        except Exception as exc:
                            logger.debug("Nifty500IntradayWSHub auto-subscribe skipped (%s): %s", bid, exc)
                    elif kind == "release":
                        with self._lock:
                            self._ws_subscribed = False
                        try:
                            self._feed.release_nifty500_ws(broker_id=bid)
                        except Exception as exc:
                            logger.debug("Nifty500IntradayWSHub post-close release note (%s): %s", bid, exc)
            except Exception as exc:
                logger.debug("Nifty500IntradayWSHub background loop error: %s", exc)

    # ── Zero-API-Call Query API for Screener / Live WS / Alerts / Deploy ──

    def is_active(self, broker_id: Optional[str] = None) -> bool:
        with self._lock:
            if not self._active:
                return False
            if broker_id and self._broker_id and broker_id.strip().lower() != self._broker_id:
                return False
            return True

    def is_symbol_live_covered(
        self,
        symbol: str,
        exchange: str = "NSE",
        provider: Optional[str] = None,
    ) -> bool:
        """
        True when this symbol is covered by the active Nifty 500 WebSocket hub
        (meaning today's 1-minute bars are already backfilled / being built live
        via WebSocket and consumers MUST NOT issue extra REST API calls!).
        """
        if (exchange or "NSE").strip().upper() != "NSE":
            return False
        sym = (symbol or "").strip().upper()
        prov = (provider or "").strip().lower()
        with self._lock:
            if not self._active:
                return False
            if prov and self._broker_id and prov != self._broker_id:
                return False
            return sym in self._universe_set

    def get_today_1m_bars(
        self,
        symbol: str,
        *,
        include_forming: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Return today's in-memory 1-minute bars built by the WS hub (completed bars,
        plus optionally the current forming 1-minute candle). Zero API calls.
        """
        sym = (symbol or "").strip().upper()
        with self._lock:
            self._rollover_elapsed_bars_locked(_now_ist())
            by_ts: Dict[str, Dict[str, Any]] = dict(self._completed_today.get(sym, {}))
            if include_forming and sym in self._forming:
                fbar = dict(self._forming[sym]["bar"])
                by_ts[fbar["ts_ist"]] = fbar
        return [by_ts[k] for k in sorted(by_ts.keys())]

    def merge_today_1m_bars(
        self,
        local_rows: List[Dict[str, Any]],
        symbol: str,
        *,
        include_forming: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Merge local persisted 1-minute rows with any freshly completed in-memory
        WebSocket 1-minute bars for `symbol`. Zero API calls.
        """
        ws_bars = self.get_today_1m_bars(symbol, include_forming=include_forming)
        if not ws_bars:
            return list(local_rows)
        merged: Dict[str, Dict[str, Any]] = {str(r["ts_ist"]): r for r in local_rows if r.get("ts_ist")}
        for b in ws_bars:
            merged[str(b["ts_ist"])] = dict(b)
        return [merged[k] for k in sorted(merged.keys())]

    def synthesize_today_1d_bar(
        self,
        symbol: str,
        local_1m_today: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Build today's live daily OHLCV bar by aggregating today's 1-minute bars
        (local persisted + live WS bars) so daily screens need ZERO extra API calls.
        """
        today_iso = _now_ist().date().isoformat()
        bars_1m = self.merge_today_1m_bars(
            [r for r in (local_1m_today or []) if str(r.get("trade_date") or str(r.get("ts_ist", ""))[:10]) == today_iso],
            symbol,
            include_forming=True,
        )
        bars_1m = [r for r in bars_1m if str(r.get("trade_date") or str(r.get("ts_ist", ""))[:10]) == today_iso]
        if not bars_1m:
            return None
        return {
            "ts_ist": f"{today_iso}T09:15:00+05:30",
            "trade_date": today_iso,
            "open": float(bars_1m[0]["open"]),
            "high": max(float(r["high"]) for r in bars_1m),
            "low": min(float(r["low"]) for r in bars_1m),
            "close": float(bars_1m[-1]["close"]),
            "volume": sum(int(r.get("volume") or 0) for r in bars_1m),
            "oi": int(bars_1m[-1].get("oi") or 0),
        }

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "active": self._active,
                "ws_subscribed": self._ws_subscribed,
                "broker_id": self._broker_id,
                "active_date": self._active_date,
                "universe_count": len(self._universe_symbols),
                "synced_count": len(self._synced_symbols),
                "backfill_running": self._backfill_running,
                "backfill_done": self._backfill_done,
                "backfill_total": self._backfill_total,
                "backfill_api_calls": self._backfill_api_calls,
                "backfill_bars_saved": self._backfill_bars_saved,
                "backfill_errors": self._backfill_errors,
                "ws_ticks_ingested": self._ws_ticks_ingested,
                "ws_bars_finalized": self._ws_bars_finalized,
                "ws_bars_flushed": self._ws_bars_flushed,
                "forming_symbols": len(self._forming),
                "last_login_ist": self._last_login_ist,
                "last_logout_ist": self._last_logout_ist,
                "last_backfill_started_ist": self._last_backfill_started_ist,
                "last_backfill_finished_ist": self._last_backfill_finished_ist,
                "last_error": self._last_error,
            }


def _is_test_runtime() -> bool:
    """True when running inside unittest / pytest so boot hooks don't fire real network calls."""
    import sys

    return (
        "unittest" in sys.modules
        or "pytest" in sys.modules
        or os.getenv("ALGODESK_DISABLE_BOOT_WS_HUB", "").strip().lower() in {"1", "true", "yes"}
    )


# Global singleton used across FeedManager, HistoricalDataManager, Screener, Alerts, and Deployments
intraday_ws_hub = Nifty500IntradayWSHub()


__all__ = [
    "Nifty500IntradayWSHub",
    "compute_missing_1m_ranges",
    "intraday_ws_hub",
]
