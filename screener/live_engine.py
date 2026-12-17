"""
screener/live_engine.py
=======================
Real-Time Live Screener Engine.

Lifecycle when started by the operator:
1. Warmup Phase (First Time — Historical Data):
   - Resolves selected assets via `UniverseResolver` (reading NSE CSVs from
     `data/universes/` or custom symbols).
   - Downloads missing canonical (`1minute` / `1day`) candles gap-only via
     `HistoricalDataManager` and loads ALL local historical candles up to today
     (resampled to the user's chosen timeframe) so recursive indicators (Slow
     EMA, Wilder RSI, ATR, ADX, Supertrend) are accurately warmed up once.
   - Evaluates the selected `.py` screen plugin on each symbol's historical
     series and broadcasts warmup progress + baseline rows over `/ws/live-screener`.

2. Live Inspection Phase (Real-Time WebSocket Stream):
   - Continuously inspects selected assets using live quotes from the active
     market feed (`HotStandbyFeedManager`, plus listening to incoming main WS
     feed ticks).
   - Merges each live tick into the symbol's in-memory forming candle bucket
     (updating today's daily bar or rolling IST 09:15-anchored N-minute intraday
     candles cleanly without re-fetching historical data).
   - Re-evaluates the screen plugin on every price update, detects live signal
     transitions (`ENTERED` / `EXITED`), and pushes structured WebSocket frames
     to all connected `/ws/live-screener` clients.
"""

from __future__ import annotations

import logging
import queue
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from config import IST_TZ, config
from core.feed_manager import HotStandbyFeedManager, feed_manager
from core.historical import (
    HistoricalDataManager,
    historical_data_manager,
    normalize_timeframe,
    parse_timeframe,
    resample_ohlcv_rows,
    resolve_base_timeframe,
)
from indicators.toolkit import (
    CANONICAL_INDICATOR_BACKEND,
    IndicatorToolkit,
    available_backends,
    build_indicator_backend_manifest,
    compute_min_warmup_bars,
    make_historical_benchmark_resolver,
    resolve_indicator_backend,
)
from screener.base import BaseScreen, ColumnSpec
from screener.engine import (
    _infer_columns_from_metrics,
    compute_auto_lookback_days,
    filter_completed_intraday_bars,
)
from screener.registry import ScreenRegistry, screen_registry
from screener.universes import UniverseResolver, universe_resolver

logger = logging.getLogger(__name__)


def _ist_bucket_for_tick(ts_ist: Optional[str], timeframe: str) -> Tuple[str, str]:
    """
    Compute the canonical `(bucket_ts_ist, trade_date)` for a live tick under
    `timeframe` (`1day`, `Nday`, or `Nminute`), matching `core.historical`
    IST 09:15 session alignment.
    """
    now_dt = datetime.now(tz=IST_TZ)
    dt = now_dt
    if ts_ist:
        try:
            parsed = datetime.fromisoformat(str(ts_ist).replace("Z", "+00:00"))
            dt = parsed.astimezone(IST_TZ) if parsed.tzinfo else parsed.replace(tzinfo=IST_TZ)
        except ValueError:
            dt = now_dt

    count, unit = parse_timeframe(timeframe)
    tdate = dt.date().isoformat()
    if unit == "minute":
        # Anchor to 09:15 IST NSE session open (matching core.historical._resample_minute_bars)
        session_open_min = 9 * 60 + 15
        cur_min = dt.hour * 60 + dt.minute
        if cur_min >= session_open_min:
            bucket_min = session_open_min + ((cur_min - session_open_min) // count) * count
        else:
            bucket_min = (cur_min // count) * count
        bh, bm = divmod(min(bucket_min, 23 * 60 + 59), 60)
        bdt = dt.replace(hour=bh, minute=bm, second=0, microsecond=0)
        return bdt.isoformat(timespec="seconds"), tdate

    # Daily / N-day candle bucket
    return f"{tdate}T15:30:00+05:30", tdate


def merge_live_tick_into_candles(
    base_bars: List[Dict[str, Any]],
    forming_bar: Optional[Dict[str, Any]],
    tick: Dict[str, Any],
    timeframe: str,
) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Merge a live market tick `{ltp, open, high, low, volume, oi, ts_ist}` into
    `(base_bars, forming_bar)` without mutating historical candles prior to the
    live forming bucket.

    Returns `(updated_base_bars, updated_forming_bar, combined_candles_for_eval)`.
    """
    raw_ltp = tick.get("ltp")
    if raw_ltp is None:
        combined = list(base_bars) + ([forming_bar] if forming_bar else [])
        return base_bars, forming_bar, combined

    ltp = float(raw_ltp)
    if ltp <= 0:
        combined = list(base_bars) + ([forming_bar] if forming_bar else [])
        return base_bars, forming_bar, combined

    count, unit = parse_timeframe(timeframe)
    bucket_ts, tdate = _ist_bucket_for_tick(tick.get("ts_ist"), timeframe)

    tick_open = float(tick["open"]) if tick.get("open") not in (None, 0) else ltp
    tick_high = max(ltp, float(tick["high"]) if tick.get("high") not in (None, 0) else ltp)
    tick_low = min(ltp, float(tick["low"]) if tick.get("low") not in (None, 0) else ltp)
    tick_vol = int(tick.get("volume") or 0)
    tick_oi = int(tick.get("oi") or 0)

    if unit == "minute":
        # Intraday forming candle management
        # Broker/Yahoo live quote feeds report cumulative day volume rather than per-candle volume.
        # Convert cumulative day volume into incremental bar volume so intraday volume breakouts
        # compare true single-candle volume against historical N-minute candle volume.
        is_cumulative = bool(tick.get("volume_is_cumulative")) or (
            str(tick.get("source") or "").strip().lower() in {"upstox", "zerodha", "yfinance"}
        )

        def _clean_bar(bar: Dict[str, Any]) -> Dict[str, Any]:
            return {k: v for k, v in bar.items() if not str(k).startswith("_")}

        last_base_ts = str(base_bars[-1].get("ts_ist") or "") if base_bars else ""
        if forming_bar is not None:
            fb_ts = str(forming_bar.get("ts_ist") or "")
            if fb_ts == bucket_ts:
                if is_cumulative:
                    start_v = int(forming_bar.get("_day_vol_start", tick_vol))
                    base_off = int(forming_bar.get("_base_vol_offset", 0))
                    prev_last = int(forming_bar.get("_day_vol_last", start_v))
                    delta_v = max(0, tick_vol - start_v) if tick_vol >= start_v else max(0, int(forming_bar.get("volume") or 0) - base_off)
                    new_bar_vol = base_off + delta_v
                    extra_vol_meta = {
                        "_day_vol_start": start_v,
                        "_day_vol_last": max(prev_last, tick_vol),
                        "_base_vol_offset": base_off,
                    }
                else:
                    new_bar_vol = max(int(forming_bar.get("volume") or 0), tick_vol)
                    extra_vol_meta = {}
                new_fb = {
                    **forming_bar,
                    "high": max(float(forming_bar["high"]), ltp),
                    "low": min(float(forming_bar["low"]), ltp),
                    "close": ltp,
                    "volume": new_bar_vol,
                    "oi": tick_oi if tick_oi > 0 else int(forming_bar.get("oi") or 0),
                    **extra_vol_meta,
                }
                return base_bars, new_fb, list(base_bars) + [_clean_bar(new_fb)]
            if bucket_ts > fb_ts:
                # Previous live intraday candle closed -> commit clean bar to base_bars!
                prev_day_vol = int(forming_bar.get("_day_vol_last", tick_vol))
                base_bars = list(base_bars) + [_clean_bar(forming_bar)]
                if is_cumulative:
                    start_v = prev_day_vol if tick_vol >= prev_day_vol else tick_vol
                    new_bar_vol = max(0, tick_vol - start_v)
                    extra_vol_meta = {
                        "_day_vol_start": start_v,
                        "_day_vol_last": tick_vol,
                        "_base_vol_offset": 0,
                    }
                else:
                    new_bar_vol = tick_vol
                    extra_vol_meta = {}
                new_fb = {
                    "ts_ist": bucket_ts,
                    "trade_date": tdate,
                    "open": ltp,
                    "high": ltp,
                    "low": ltp,
                    "close": ltp,
                    "volume": new_bar_vol,
                    "oi": tick_oi,
                    **extra_vol_meta,
                }
                return base_bars, new_fb, list(base_bars) + [_clean_bar(new_fb)]
            # Older/out-of-order tick: keep current forming bar
            return base_bars, forming_bar, list(base_bars) + [_clean_bar(forming_bar)]

        # No forming bar yet: check if bucket matches the last historical bar
        if base_bars and last_base_ts == bucket_ts:
            prev = base_bars[-1]
            trimmed_base = list(base_bars[:-1])
            prev_vol = int(prev.get("volume") or 0)
            if is_cumulative:
                new_bar_vol = prev_vol
                extra_vol_meta = {
                    "_day_vol_start": tick_vol,
                    "_day_vol_last": tick_vol,
                    "_base_vol_offset": prev_vol,
                }
            else:
                new_bar_vol = max(prev_vol, tick_vol)
                extra_vol_meta = {}
            new_fb = {
                **prev,
                "high": max(float(prev["high"]), ltp),
                "low": min(float(prev["low"]), ltp),
                "close": ltp,
                "volume": new_bar_vol,
                "oi": tick_oi if tick_oi > 0 else int(prev.get("oi") or 0),
                **extra_vol_meta,
            }
            return trimmed_base, new_fb, trimmed_base + [_clean_bar(new_fb)]

        if is_cumulative:
            new_bar_vol = 0
            extra_vol_meta = {
                "_day_vol_start": tick_vol,
                "_day_vol_last": tick_vol,
                "_base_vol_offset": 0,
            }
        else:
            new_bar_vol = tick_vol
            extra_vol_meta = {}
        new_fb = {
            "ts_ist": bucket_ts,
            "trade_date": tdate,
            "open": ltp,
            "high": ltp,
            "low": ltp,
            "close": ltp,
            "volume": new_bar_vol,
            "oi": tick_oi,
            **extra_vol_meta,
        }
        return base_bars, new_fb, list(base_bars) + [_clean_bar(new_fb)]

    # Daily / N-day forming candle management
    if base_bars:
        last_td = str(base_bars[-1].get("trade_date") or str(base_bars[-1].get("ts_ist", ""))[:10])[:10]
        if last_td == tdate:
            prev = base_bars[-1]
            trimmed_base = list(base_bars[:-1])
            new_fb = {
                **prev,
                "open": float(prev["open"]) if float(prev.get("open") or 0) > 0 else tick_open,
                "high": max(float(prev["high"]), tick_high, ltp),
                "low": min(float(prev["low"]), tick_low, ltp),
                "close": ltp,
                "volume": max(int(prev.get("volume") or 0), tick_vol),
                "oi": tick_oi if tick_oi > 0 else int(prev.get("oi") or 0),
            }
            return trimmed_base, new_fb, trimmed_base + [new_fb]

    if forming_bar is not None and str(forming_bar.get("trade_date") or "") == tdate:
        new_fb = {
            **forming_bar,
            "open": float(forming_bar["open"]) if float(forming_bar.get("open") or 0) > 0 else tick_open,
            "high": max(float(forming_bar["high"]), tick_high, ltp),
            "low": min(float(forming_bar["low"]), tick_low, ltp),
            "close": ltp,
            "volume": max(int(forming_bar.get("volume") or 0), tick_vol),
            "oi": tick_oi if tick_oi > 0 else int(forming_bar.get("oi") or 0),
        }
        return base_bars, new_fb, list(base_bars) + [new_fb]

    if forming_bar is not None and str(forming_bar.get("trade_date") or "") < tdate:
        base_bars = list(base_bars) + [forming_bar]

    new_fb = {
        "ts_ist": bucket_ts,
        "trade_date": tdate,
        "open": tick_open,
        "high": tick_high,
        "low": tick_low,
        "close": ltp,
        "volume": tick_vol,
        "oi": tick_oi,
    }
    return base_bars, new_fb, list(base_bars) + [new_fb]


class LiveScreenerEngine:
    """
    Server-authoritative real-time live screener backed by historical warmup +
    live WebSocket quote inspection.
    """

    def __init__(
        self,
        hist_manager: Optional[HistoricalDataManager] = None,
        registry: Optional[ScreenRegistry] = None,
        universes: Optional[UniverseResolver] = None,
        feed_mgr: Optional[HotStandbyFeedManager] = None,
    ) -> None:
        self._hist = hist_manager or historical_data_manager
        self._registry = registry or screen_registry
        self._universes = universes or universe_resolver
        self._feed = feed_mgr or feed_manager

        self._lock = threading.RLock()
        self._listeners: Set[queue.Queue] = set()
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None

        # Active session state
        self._session_id: str = ""
        self._running: bool = False
        self._phase: str = "idle"  # idle | warming_up | streaming | stopped | error
        self._error_message: str = ""

        self._screen: Optional[BaseScreen] = None
        self._screen_id: str = "all_metrics"
        self._screen_name: str = ""
        self._resolved_params: Dict[str, Any] = {}
        self._universe_id: str = "CUSTOM"
        self._universe_label: str = ""
        self._exchange: str = "NSE"
        self._timeframe: str = "1day"
        self._base_timeframe: str = "1day"
        self._provider: str = "upstox"
        self._backend: str = CANONICAL_INDICATOR_BACKEND
        self._required_bars: int = 0
        self._lookback_days: int = 0
        self._poll_interval_sec: float = 2.0
        self._closed_bars_only: bool = True
        self._param_warnings: List[str] = []
        self._columns: List[Dict[str, Any]] = []
        self._started_at_ist: Optional[str] = None

        # Warmup progress & per-symbol state
        self._symbols: List[str] = []
        self._warmup_completed: int = 0
        self._warmup_total: int = 0
        self._warmup_message: str = "Idle"
        self._warmup_errors: List[Dict[str, str]] = []

        # Per-symbol runtime cache: {sym: {"base_bars": [...], "forming_bar": dict|None, "row": dict, "last_ltp": float|None, "matched": bool}}
        self._sym_state: Dict[str, Dict[str, Any]] = {}
        self._bench_cache: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self._bench_cache_session_id: str = ""
        self._alerts: List[Dict[str, Any]] = []

        # Live feed telemetry
        self._active_feed: str = ""
        self._transport: str = ""
        self._tick_seq: int = 0
        self._ticks_processed: int = 0
        self._latency_ms: Optional[float] = None
        self._last_tick_ist: Optional[str] = None

    # ── WebSocket Pub/Sub Listeners ──────────────────────────────────────

    def register_listener(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=32)
        with self._lock:
            self._listeners.add(q)
        return q

    def unregister_listener(self, q: queue.Queue) -> None:
        with self._lock:
            self._listeners.discard(q)

    def _broadcast(self, event_type: str, payload: Dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._listeners)
        msg = {"type": event_type, **payload}
        for q in listeners:
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                q.put_nowait(msg)
            except Exception:
                pass

    # ── Core Evaluation Helper ───────────────────────────────────────────

    def _evaluate_symbol(
        self,
        sym: str,
        candles: List[Dict[str, Any]],
        *,
        live_quote: Optional[Dict[str, Any]] = None,
        prev_ltp: Optional[float] = None,
        prev_matched: Optional[bool] = None,
        active_feed: str = "",
    ) -> Optional[Dict[str, Any]]:
        screen = self._screen
        if screen is None or not candles:
            return None
        min_req = max(5, int(getattr(screen, "min_bars", 15) or 15))
        if len(candles) < min_req:
            return None

        if self._bench_cache_session_id != self._session_id:
            self._bench_cache.clear()
            self._bench_cache_session_id = self._session_id
        first_d = str(candles[0].get("trade_date") or str(candles[0].get("ts_ist", ""))[:10])[:10] or None
        last_d = str(candles[-1].get("trade_date") or str(candles[-1].get("ts_ist", ""))[:10])[:10] or None
        bench_resolver = make_historical_benchmark_resolver(
            self._hist,
            timeframe=self._timeframe,
            from_date=first_d,
            to_date=last_d,
            exchange=self._exchange,
            provider=self._provider,
            shared_cache=self._bench_cache,
        )
        tk = IndicatorToolkit(candles, backend=self._backend, benchmark_resolver=bench_resolver)
        match = screen.evaluate(candles, self._resolved_params, tk)

        last_close = float(candles[-1]["close"])
        prev_close_bar = float(candles[-2]["close"]) if len(candles) >= 2 else last_close
        prev_close = (
            float(live_quote["prev_close"])
            if (live_quote and live_quote.get("prev_close") not in (None, 0))
            else prev_close_bar
        )
        day_chg_pct = ((last_close - prev_close) / prev_close) * 100.0 if prev_close > 0 else 0.0

        tick_dir = "flat"
        if live_quote and live_quote.get("ltp") is not None and prev_ltp is not None:
            new_p = float(live_quote["ltp"])
            if new_p > prev_ltp:
                tick_dir = "up"
            elif new_p < prev_ltp:
                tick_dir = "down"

        # Auto-infer columns if a custom .py screen doesn't declare get_columns()
        if not self._columns and match.metrics:
            inferred = _infer_columns_from_metrics(match.metrics)
            self._columns = [c.to_dict() for c in inferred]

        now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        bar_ts_ist = str(candles[-1].get("ts_ist") or "")
        row: Dict[str, Any] = {
            "symbol": sym,
            "exchange": self._exchange,
            "bars": len(candles),
            "last_date": str(candles[-1].get("trade_date") or bar_ts_ist[:10]),
            "last_ts": bar_ts_ist,
            "last_ts_ist": bar_ts_ist,
            "close": round(last_close, 2),
            "ltp": round(float(live_quote["ltp"]), 2) if (live_quote and live_quote.get("ltp") is not None) else round(last_close, 2),
            "prev_close": round(prev_close, 2),
            "change_pct": round(day_chg_pct, 2),
            "volume": int((live_quote or {}).get("volume") or candles[-1].get("volume") or 0),
            "tick_direction": tick_dir,
            "live_source": (live_quote or {}).get("source") or active_feed or "historical_warmup",
            "live_updated_ist": (live_quote or {}).get("ts_ist") or now_ist,
            "is_live": bool(live_quote and live_quote.get("ltp") is not None),
            "signal": match.signal,
            "tags": list(match.tags),
            "score": int(match.score),
            "matched": bool(match.matched),
            **match.metrics,
        }

        # Detect live signal transitions once streaming
        if prev_matched is not None and bool(match.matched) != bool(prev_matched):
            transition = "ENTERED" if match.matched else "EXITED"
            alert = {
                "id": f"al-{uuid.uuid4().hex[:8]}",
                "ts_ist": now_ist,
                "symbol": sym,
                "transition": transition,
                "signal": match.signal,
                "ltp": row["ltp"],
                "change_pct": row["change_pct"],
                "score": row["score"],
                "tags": list(match.tags),
            }
            with self._lock:
                self._alerts.insert(0, alert)
                if len(self._alerts) > 50:
                    del self._alerts[50:]

        return row

    def _rollover_elapsed_bars(self, now_ist: Optional[str] = None) -> int:
        """
        Commit any intraday `forming_bar` whose candle bucket has elapsed on the
        wall clock (IST) and re-evaluate that symbol on its newly completed bar
        so stale prior-bar matches clear immediately at candle close even if no
        tick has arrived in the new bar yet.
        """
        _, unit = parse_timeframe(self._timeframe)
        if unit != "minute":
            return 0
        eff_now = now_ist or datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        cur_bucket_ts, _ = _ist_bucket_for_tick(eff_now, self._timeframe)
        rolled = 0

        with self._lock:
            if not self._running or self._screen is None:
                return 0
            symbols_snapshot = list(self._sym_state.keys())

        for sym in symbols_snapshot:
            with self._lock:
                st = self._sym_state.get(sym)
                if not st:
                    continue
                fb = st.get("forming_bar")
                if not fb:
                    continue
                fb_ts = str(fb.get("ts_ist") or "")
                if not fb_ts or fb_ts >= cur_bucket_ts:
                    continue
                clean_fb = {k: v for k, v in fb.items() if not str(k).startswith("_")}
                new_base = list(st["base_bars"]) + [clean_fb]
                prev_ltp = st.get("last_ltp")
                prev_matched = st.get("matched")
                active_feed = self._active_feed

            row = self._evaluate_symbol(
                sym,
                new_base,
                live_quote=None,
                prev_ltp=prev_ltp,
                prev_matched=prev_matched,
                active_feed=active_feed,
            )
            with self._lock:
                if sym in self._sym_state:
                    self._sym_state[sym]["base_bars"] = new_base
                    self._sym_state[sym]["forming_bar"] = None
                    if row is not None:
                        row["evaluation_mode"] = "closed_bars_only" if self._closed_bars_only else "forming_bar_live"
                        self._sym_state[sym]["row"] = row
                        self._sym_state[sym]["matched"] = bool(row["matched"])
            rolled += 1

        return rolled

    def apply_live_quotes(
        self,
        quotes: Dict[str, Dict[str, Any]],
        *,
        active_feed: str = "",
        transport: str = "",
        latency_ms: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Apply a batch of live quotes `{SYMBOL: quote_dict}` to the currently
        warmed-up symbols, recompute indicators on merged historical+live bars,
        and broadcast a `live_screen:tick` delta update.
        """
        now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        rolled_count = self._rollover_elapsed_bars(now_ist=now_ist)
        if not quotes and rolled_count == 0:
            return {"updated": 0, "rows": []}

        updated_rows: List[Dict[str, Any]] = []

        with self._lock:
            if not self._running or self._screen is None:
                return {"updated": 0, "rows": []}
            symbols_snapshot = list(self._sym_state.keys())
            tf = self._timeframe
            if active_feed:
                self._active_feed = active_feed
            if transport:
                self._transport = transport
            if latency_ms is not None:
                self._latency_ms = latency_ms

        for sym in symbols_snapshot:
            q = quotes.get(sym) if quotes else None
            if not q or q.get("ltp") is None:
                continue
            with self._lock:
                st = self._sym_state.get(sym)
                if not st:
                    continue
                base_bars = st["base_bars"]
                forming_bar = st["forming_bar"]
                prev_ltp = st.get("last_ltp")
                prev_matched = st.get("matched")
                prev_vol = st.get("last_vol")

            new_ltp = float(q["ltp"])
            new_vol = int(q.get("volume") or 0)
            # Always evaluate on first live tick for this symbol; afterwards skip only if completely unchanged
            if prev_ltp is not None and new_ltp == prev_ltp and new_vol == prev_vol and st.get("has_live_tick"):
                continue

            new_base, new_forming, combined = merge_live_tick_into_candles(base_bars, forming_bar, q, tf)
            bar_closed = len(new_base) > len(base_bars)

            if self._closed_bars_only and not bar_closed and st.get("row") is not None:
                # N-11: Do NOT re-evaluate indicators/alerts on an unclosed forming bar.
                # Keep closed-bar signal/metrics intact and refresh only live LTP/volume display fields.
                existing_row = dict(st["row"])
                prev_close = float(existing_row.get("prev_close") or existing_row.get("close") or new_ltp)
                day_chg_pct = ((new_ltp - prev_close) / prev_close) * 100.0 if prev_close > 0 else 0.0
                tick_dir = "flat"
                if prev_ltp is not None:
                    if new_ltp > prev_ltp:
                        tick_dir = "up"
                    elif new_ltp < prev_ltp:
                        tick_dir = "down"
                existing_row["ltp"] = round(new_ltp, 2)
                existing_row["change_pct"] = round(day_chg_pct, 2)
                existing_row["volume"] = new_vol if new_vol > 0 else int(existing_row.get("volume") or 0)
                existing_row["tick_direction"] = tick_dir
                existing_row["live_source"] = q.get("source") or active_feed or self._active_feed or "live"
                existing_row["live_updated_ist"] = q.get("ts_ist") or now_ist
                existing_row["is_live"] = True
                existing_row["evaluation_mode"] = "closed_bars_only"
                row = existing_row
            else:
                eval_candles = new_base if self._closed_bars_only else combined
                row = self._evaluate_symbol(
                    sym,
                    eval_candles,
                    live_quote=q,
                    prev_ltp=prev_ltp,
                    prev_matched=prev_matched,
                    active_feed=active_feed or self._active_feed,
                )
                if row is None:
                    continue
                row["evaluation_mode"] = "closed_bars_only" if self._closed_bars_only else "forming_bar_live"

            with self._lock:
                if sym in self._sym_state:
                    self._sym_state[sym]["base_bars"] = new_base
                    self._sym_state[sym]["forming_bar"] = new_forming
                    self._sym_state[sym]["row"] = row
                    self._sym_state[sym]["last_ltp"] = new_ltp
                    self._sym_state[sym]["last_vol"] = new_vol
                    self._sym_state[sym]["matched"] = bool(row["matched"])
                    self._sym_state[sym]["has_live_tick"] = True
            updated_rows.append(row)

        with self._lock:
            self._tick_seq += 1
            self._ticks_processed += len(updated_rows)
            self._last_tick_ist = now_ist
            snapshot = self._build_sorted_results_locked()
            latest_bar_ts = self._latest_completed_bar_ts_locked()
            matched_rows = [r for r in snapshot if r.get("matched")]
            payload = {
                "session_id": self._session_id,
                "phase": self._phase,
                "running": self._running,
                "closed_bars_only": self._closed_bars_only,
                "tick_seq": self._tick_seq,
                "ticks_processed": self._ticks_processed,
                "updated_count": len(updated_rows) + rolled_count,
                "active_feed": self._active_feed,
                "transport": self._transport,
                "latency_ms": self._latency_ms,
                "ts_ist": self._last_tick_ist,
                "last_tick_ist": self._last_tick_ist,
                "evaluated_bar_ts_ist": latest_bar_ts,
                "columns": list(self._columns),
                "matched_count": len(matched_rows),
                "evaluated_count": len(snapshot),
                "results": snapshot,
                "matched_results": matched_rows,
                "alerts": list(self._alerts[:20]),
            }

        self._broadcast("live_screen:tick", payload)
        return {"updated": len(updated_rows) + rolled_count, "rows": updated_rows}

    # ── Start / Stop Lifecycle ───────────────────────────────────────────

    def start(
        self,
        *,
        symbols: Optional[List[str]] = None,
        universe: str = "CUSTOM",
        exchange: str = "NSE",
        timeframe: str = "1day",
        screen_id: Optional[str] = None,
        preset: str = "all_metrics",
        rule_def: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        provider: Optional[str] = None,
        backend: str = CANONICAL_INDICATOR_BACKEND,
        poll_interval_sec: float = 2.0,
        closed_bars_only: bool = True,
        hist_fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        live_fetcher: Optional[Callable[[List[str]], Dict[str, Dict[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        """Start (or restart) the Live Screener: historical warmup once -> continuous WS inspection."""
        resolved_backend, _, _ = resolve_indicator_backend(backend, strict_opt_in=True)
        # Stop any prior session cleanly before re-initializing
        self.stop(silent=True)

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

        tf = normalize_timeframe(timeframe)
        base_tf = resolve_base_timeframe(tf)
        eff_exch = (exchange or "NSE").strip().upper()
        eff_provider = (provider or config.ACTIVE_DATA_CONNECTION or "yfinance").strip().lower()
        lb_bars = int(screen.lookback_bars(resolved_params)) if hasattr(screen, "lookback_bars") else 0
        raw_req_bars = max(lb_bars, int(screen.required_bars(resolved_params)))
        req_bars = compute_min_warmup_bars(
            params=resolved_params,
            rule_def=rule_def,
            required_bars=raw_req_bars,
        )
        auto_days = compute_auto_lookback_days(req_bars, tf)

        uni_bundle = self._universes.resolve(
            universe=universe,
            custom_symbols=symbols,
            exchange=eff_exch,
            timeframe=tf,
        )
        clean_symbols: List[str] = uni_bundle["symbols"]
        if not clean_symbols:
            raise ValueError("No symbols resolved for Live Screen. Choose a synced NSE universe or enter custom symbols.")

        declared_cols = [c.to_dict() for c in screen.get_columns(resolved_params)]
        session_id = f"lsc-{uuid.uuid4().hex[:8]}"
        interval = max(1.0, min(30.0, float(poll_interval_sec or 2.0)))

        with self._lock:
            self._stop_event = threading.Event()
            self._session_id = session_id
            self._running = True
            self._phase = "warming_up"
            self._error_message = ""
            self._screen = screen
            self._screen_id = screen.id
            self._screen_name = screen.name
            self._resolved_params = resolved_params
            self._param_warnings = list(param_warnings)
            self._universe_id = uni_bundle["universe"]
            self._universe_label = uni_bundle["label"]
            self._exchange = eff_exch
            self._timeframe = tf
            self._base_timeframe = base_tf
            self._provider = eff_provider
            self._backend = resolved_backend
            self._required_bars = req_bars
            self._lookback_days = auto_days
            self._poll_interval_sec = interval
            self._closed_bars_only = bool(closed_bars_only)
            self._columns = declared_cols
            self._started_at_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")

            self._symbols = list(clean_symbols)
            self._warmup_completed = 0
            self._warmup_total = len(clean_symbols)
            self._warmup_message = f"Starting historical warmup for {len(clean_symbols)} symbols ({auto_days}d / {req_bars} bars)..."
            self._warmup_errors = []
            self._sym_state = {}
            self._alerts = []
            self._active_feed = eff_provider
            self._tick_seq = 0
            self._ticks_processed = 0
            self._latency_ms = None
            self._last_tick_ist = None

            stop_ev = self._stop_event
            self._worker_thread = threading.Thread(
                target=self._run_session_loop,
                args=(session_id, stop_ev, hist_fetcher, live_fetcher),
                name=f"algodesk-live-screen-{session_id}",
                daemon=True,
            )
            self._worker_thread.start()

        st = self.status()
        self._broadcast("live_screen:state", st)
        return st

    def stop(self, *, silent: bool = False) -> Dict[str, Any]:
        with self._lock:
            self._stop_event.set()
            worker = self._worker_thread
            was_running = self._running
            self._running = False
            if was_running:
                self._phase = "stopped"
                self._warmup_message = "Live screen stopped by operator."
        if worker and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=3.0)
        try:
            self._feed.release_live_screen_ws()
        except Exception:
            pass
        st = self.status()
        if not silent:
            self._broadcast("live_screen:stopped", st)
        return st

    def _run_session_loop(
        self,
        session_id: str,
        stop_ev: threading.Event,
        hist_fetcher: Optional[Callable[..., List[Dict[str, Any]]]],
        live_fetcher: Optional[Callable[[List[str]], Dict[str, Dict[str, Any]]]],
    ) -> None:
        today_ist = datetime.now(tz=IST_TZ).date()
        to_date = today_ist.isoformat()
        from_date = (today_ist - timedelta(days=self._lookback_days)).isoformat()

        # ── Phase 1: Historical Warmup (0 REST API calls when Nifty 500 WS hub covers symbol) ──
        for idx, sym in enumerate(list(self._symbols)):
            if stop_ev.is_set():
                return
            try:
                ws_covered = False
                if hist_fetcher is None:
                    try:
                        from core.intraday_ws_hub import intraday_ws_hub

                        if intraday_ws_hub.is_symbol_live_covered(sym, self._exchange, self._provider):
                            ws_covered = True
                            intraday_ws_hub.flush_dirty_bars([sym])
                            if self._base_timeframe == "1minute":
                                records = self._hist.get_records(
                                    symbol=sym,
                                    exchange=self._exchange,
                                    timeframe="1minute",
                                    from_date=None,
                                    to_date=to_date,
                                    view="full",
                                    provider=self._provider,
                                    adjustment_mode="raw",
                                )
                                raw_1m = intraday_ws_hub.merge_today_1m_bars(
                                    records.get("rows", []),
                                    sym,
                                    include_forming=False,
                                )
                                if self._closed_bars_only:
                                    raw_1m = filter_completed_intraday_bars(
                                        raw_1m,
                                        self._timeframe,
                                        to_date,
                                        None,
                                        exchange=self._exchange,
                                    )
                                bars = (
                                    resample_ohlcv_rows(raw_1m, self._timeframe)
                                    if self._timeframe != "1minute"
                                    else raw_1m
                                )
                            else:
                                records = self._hist.get_records(
                                    symbol=sym,
                                    exchange=self._exchange,
                                    timeframe="1day",
                                    from_date=None,
                                    to_date=to_date,
                                    view="full",
                                    provider=self._provider,
                                )
                                rows_1d = list(records.get("rows", []))
                                rec_1m_today = self._hist.get_records(
                                    symbol=sym,
                                    exchange=self._exchange,
                                    timeframe="1minute",
                                    from_date=to_date,
                                    to_date=to_date,
                                    view="full",
                                    provider=self._provider,
                                    adjustment_mode="raw",
                                )
                                today_1d = intraday_ws_hub.synthesize_today_1d_bar(
                                    sym,
                                    rec_1m_today.get("rows", []),
                                )
                                if today_1d is not None:
                                    by_td = {str(r.get("trade_date") or str(r.get("ts_ist", ""))[:10])[:10]: r for r in rows_1d}
                                    by_td[to_date] = today_1d
                                    rows_1d = [by_td[k] for k in sorted(by_td.keys())]
                                bars = (
                                    resample_ohlcv_rows(
                                        rows_1d,
                                        self._timeframe,
                                        exchange=self._exchange,
                                        drop_incomplete=True,
                                        as_of_ist=datetime.now(tz=IST_TZ),
                                    )
                                    if self._timeframe != "1day"
                                    else rows_1d
                                )
                    except Exception:
                        ws_covered = False

                if not ws_covered:
                    dl_meta = self._hist.download(
                        symbol=sym,
                        exchange=self._exchange,
                        timeframe=self._timeframe,
                        from_date=from_date,
                        to_date=to_date,
                        provider=self._provider,
                        fetcher=hist_fetcher,
                        refresh_today_intraday=(hist_fetcher is None and self._base_timeframe == "1minute"),
                    )
                    if self._base_timeframe == "1minute":
                        records = self._hist.get_records(
                            symbol=dl_meta["symbol"],
                            exchange=dl_meta["exchange"],
                            timeframe="1minute",
                            from_date=None,
                            to_date=to_date,
                            view="full",
                        )
                        raw_1m = records.get("rows", [])
                        if self._closed_bars_only:
                            raw_1m = filter_completed_intraday_bars(
                                raw_1m,
                                self._timeframe,
                                to_date,
                                None,
                                exchange=self._exchange,
                            )
                        bars = (
                            resample_ohlcv_rows(
                                raw_1m,
                                self._timeframe,
                                exchange=self._exchange,
                                drop_incomplete=True,
                                as_of_ist=datetime.now(tz=IST_TZ),
                            )
                            if self._timeframe != "1minute"
                            else raw_1m
                        )
                    else:
                        records = self._hist.get_records(
                            symbol=dl_meta["symbol"],
                            exchange=dl_meta["exchange"],
                            timeframe=dl_meta["timeframe"],
                            from_date=None,
                            to_date=to_date,
                            view="full",
                        )
                        bars = records.get("rows", [])
                row = self._evaluate_symbol(sym, bars, live_quote=None, prev_ltp=None, prev_matched=None)
                if row is not None:
                    row["evaluation_mode"] = "closed_bars_only" if self._closed_bars_only else "forming_bar_live"
                    with self._lock:
                        self._sym_state[sym] = {
                            "base_bars": list(bars),
                            "forming_bar": None,
                            "row": row,
                            "last_ltp": float(bars[-1]["close"]),
                            "last_vol": int(bars[-1].get("volume") or 0),
                            "matched": bool(row["matched"]),
                            "has_live_tick": False,
                        }
                else:
                    with self._lock:
                        self._warmup_errors.append(
                            {
                                "symbol": sym,
                                "error": f"Insufficient historical bars ({len(bars)}) for indicator warmup.",
                            }
                        )
            except Exception as exc:
                with self._lock:
                    self._warmup_errors.append({"symbol": sym, "error": str(exc)})

            with self._lock:
                self._warmup_completed = idx + 1
                self._warmup_message = f"Warming up indicators: {sym} ({idx + 1}/{self._warmup_total})"
                warmup_rows = self._build_sorted_results_locked()
                warmup_latest_bar = self._latest_completed_bar_ts_locked()
                warmup_now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
                warmup_payload = {
                    "session_id": session_id,
                    "phase": "warming_up",
                    "running": True,
                    "ts_ist": warmup_now_ist,
                    "last_tick_ist": self._last_tick_ist or warmup_now_ist,
                    "evaluated_bar_ts_ist": warmup_latest_bar,
                    "warmup": {
                        "completed": self._warmup_completed,
                        "total": self._warmup_total,
                        "pct": int(round((self._warmup_completed / max(1, self._warmup_total)) * 100)),
                        "symbol": sym,
                        "message": self._warmup_message,
                        "error_count": len(self._warmup_errors),
                    },
                    "columns": list(self._columns),
                    "matched_count": sum(1 for r in warmup_rows if r.get("matched")),
                    "evaluated_count": len(warmup_rows),
                    "results": warmup_rows,
                    "matched_results": [r for r in warmup_rows if r.get("matched")],
                }
            # Broadcast warmup progress smoothly (every symbol for small lists, every 3 for large universes)
            if self._warmup_total <= 30 or (idx + 1) % 3 == 0 or (idx + 1) == self._warmup_total:
                self._broadcast("live_screen:warmup", warmup_payload)

        if stop_ev.is_set():
            return

        with self._lock:
            self._phase = "streaming"
            self._last_tick_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
            self._warmup_message = (
                f"Historical warmup complete ({len(self._sym_state)}/{self._warmup_total} symbols ready). "
                f"Inspecting live ticks via {self._provider.upper()}."
            )
            ready_state = self.status()
        self._broadcast("live_screen:state", ready_state)

        # ── Phase 2: Live WebSocket Tick Inspection Loop ─────────────────
        # Note: Do NOT call `self._feed.register_listener()` here; doing so spins up the
        # Live Terminal watchlist poller concurrently and doubles outbound quote API calls.
        try:
            while not stop_ev.is_set():
                with self._lock:
                    active_syms = list(self._sym_state.keys())
                if active_syms:
                    try:
                        if live_fetcher is not None:
                            raw_q = live_fetcher(active_syms) or {}
                            self.apply_live_quotes(raw_q, active_feed=self._provider, transport="custom", latency_ms=1.0)
                        else:
                            res = self._feed.fetch_live_quotes_for(
                                active_syms,
                                exchange=self._exchange,
                                provider=self._provider,
                            )
                            if res.get("ok") and res.get("quotes"):
                                self.apply_live_quotes(
                                    res["quotes"],
                                    active_feed=str(res.get("active_feed") or self._provider),
                                    transport=str(res.get("transport") or ""),
                                    latency_ms=res.get("latency_ms"),
                                )
                            else:
                                # Still check wall-clock candle rollover even if quotes were throttled/empty
                                self.apply_live_quotes(
                                    {},
                                    active_feed=str(res.get("active_feed") or self._provider),
                                    transport=str(res.get("transport") or ""),
                                    latency_ms=res.get("latency_ms"),
                                )
                                if res.get("error"):
                                    with self._lock:
                                        self._error_message = str(res["error"])
                    except Exception as exc:
                        logger.debug("Live screen tick fetch error: %s", exc)

                stop_ev.wait(self._poll_interval_sec)
        finally:
            try:
                self._feed.release_live_screen_ws()
            except Exception:
                pass

    def _latest_completed_bar_ts_locked(self) -> Optional[str]:
        latest: Optional[str] = None
        for st in self._sym_state.values():
            row = st.get("row")
            if not isinstance(row, dict):
                continue
            ts = str(row.get("last_ts") or row.get("last_ts_ist") or "").strip()
            if ts and (latest is None or ts > latest):
                latest = ts
        return latest

    def _build_sorted_results_locked(self) -> List[Dict[str, Any]]:
        latest_ts = self._latest_completed_bar_ts_locked()
        rows: List[Dict[str, Any]] = []
        for st in self._sym_state.values():
            raw = st.get("row")
            if not raw:
                continue
            row = dict(raw)
            row_ts = str(row.get("last_ts") or row.get("last_ts_ist") or "").strip()
            row["is_latest_bar"] = (not latest_ts) or (not row_ts) or (row_ts == latest_ts)
            rows.append(row)
        # Stable sort: latest-bar matched first, then matched, then score desc, then alphabetical symbol A->Z
        rows.sort(
            key=lambda r: (
                0 if (r.get("matched") and r.get("is_latest_bar", True)) else (1 if r.get("matched") else 2),
                -int(r.get("score") or 0),
                str(r.get("symbol") or ""),
            )
        )
        return rows

    def status(self) -> Dict[str, Any]:
        with self._lock:
            rows = self._build_sorted_results_locked()
            latest_bar_ts = self._latest_completed_bar_ts_locked()
            matched_rows = [r for r in rows if r.get("matched")]
            now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
            return {
                "ok": True,
                "session_id": self._session_id,
                "running": self._running,
                "phase": self._phase,
                "error": self._error_message,
                "started_at_ist": self._started_at_ist,
                "ts_ist": self._last_tick_ist or self._started_at_ist or now_ist,
                "last_tick_ist": self._last_tick_ist or self._started_at_ist,
                "evaluated_bar_ts_ist": latest_bar_ts,
                "screen_id": self._screen_id,
                "screen_name": self._screen_name,
                "params": dict(self._resolved_params),
                "warnings": list(self._param_warnings),
                "universe": self._universe_id,
                "universe_label": self._universe_label,
                "exchange": self._exchange,
                "timeframe": self._timeframe,
                "base_timeframe": self._base_timeframe,
                "provider": self._provider,
                "backend": self._backend,
                "indicator_backend": self._backend,
                "indicator_library_versions": build_indicator_backend_manifest(
                    self._backend,
                    warmup_bars_enforced=self._required_bars,
                )["library_versions"],
                "warmup_bars_enforced": self._required_bars,
                "required_bars": self._required_bars,
                "lookback_days": self._lookback_days,
                "poll_interval_sec": self._poll_interval_sec,
                "closed_bars_only": self._closed_bars_only,
                "columns": list(self._columns),
                "warmup": {
                    "completed": self._warmup_completed,
                    "total": self._warmup_total,
                    "pct": int(round((self._warmup_completed / max(1, self._warmup_total)) * 100)) if self._warmup_total else 0,
                    "message": self._warmup_message,
                    "error_count": len(self._warmup_errors),
                    "errors": list(self._warmup_errors[:25]),
                },
                "live": {
                    "active_feed": self._active_feed,
                    "transport": self._transport,
                    "tick_seq": self._tick_seq,
                    "ticks_processed": self._ticks_processed,
                    "latency_ms": self._latency_ms,
                    "last_tick_ist": self._last_tick_ist or self._started_at_ist,
                    "symbols_ready": len(self._sym_state),
                    "symbols_live": sum(1 for st in self._sym_state.values() if st.get("has_live_tick")),
                },
                "matched_count": len(matched_rows),
                "evaluated_count": len(rows),
                "results": rows,
                "matched_results": matched_rows,
                "alerts": list(self._alerts[:20]),
                "available_backends": available_backends(),
                "ta_backends": available_backends(),
            }


from core.container import lazy_singleton as _lazy_singleton

live_screener_engine = _lazy_singleton("live_screener_engine", LiveScreenerEngine)

__all__ = ["LiveScreenerEngine", "live_screener_engine", "merge_live_tick_into_candles"]
