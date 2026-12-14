"""
screener/alerts.py
==================
Persistent Streak-style Scanner Alerts Manager (`data/scanner_alerts.json`).

Manages user-subscribed scanner alerts ("Set Alerts" from Discover Scanners or
Create Scanner), supports both Visual (Basic/Advance) and Python (`.py`) screens,
and records chronological `ENTERED` / `EXITED` alert history per scanner without
creating any additional broker WebSocket connections.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from baskets.store import basket_store
from config import IST_TZ, config
from core.calendar import is_exchange_holiday
from screener.engine import ScreenerEngine, screener_engine

logger = logging.getLogger(__name__)


def _now_ist() -> str:
    return datetime.now(tz=IST_TZ).isoformat(timespec="seconds")


def _is_nse_trading_day(now_dt: Optional[datetime] = None) -> bool:
    dt = now_dt or datetime.now(tz=IST_TZ)
    d = dt.date()
    return d.weekday() < 5 and not is_exchange_holiday(d, "NSE")


def _is_nse_market_hours_ist(now_dt: Optional[datetime] = None) -> bool:
    dt = now_dt or datetime.now(tz=IST_TZ)
    if not _is_nse_trading_day(dt):
        return False
    mins = dt.hour * 60 + dt.minute
    return (9 * 60 + 15) <= mins <= (15 * 60 + 35)


def _is_nse_ws_window_ist(now_dt: Optional[datetime] = None) -> bool:
    """True only during NSE pre-open + live market hours (08:00..15:35 IST on trading weekdays)."""
    dt = now_dt or datetime.now(tz=IST_TZ)
    if not _is_nse_trading_day(dt):
        return False
    mins = dt.hour * 60 + dt.minute
    return (8 * 60) <= mins <= (15 * 60 + 35)


class ScannerAlertsManager:
    """Thread-safe JSON persistence, background scheduler & evaluation for Scanner Alerts."""

    def __init__(
        self,
        store_file: Optional[Path] = None,
        engine: Optional[ScreenerEngine] = None,
        scan_runner: Optional[Callable[..., Dict[str, Any]]] = None,
        scheduler_poll_sec: float = 15.0,
    ) -> None:
        self._file = store_file or (config.DATA_DIR / "scanner_alerts.json")
        self._engine = engine or screener_engine
        self._scan_runner = scan_runner
        self._lock = threading.RLock()
        self._scheduler_poll_sec = max(0.05, float(scheduler_poll_sec))
        self._provider_fn: Optional[Callable[[], str]] = None
        self._sched_stop = threading.Event()
        self._sched_thread: Optional[threading.Thread] = None
        self._in_flight: Set[str] = set()
        self._ws_window_active: Optional[bool] = None
        self._ensure_file()

    def set_provider_fn(self, fn: Optional[Callable[[], str]]) -> None:
        with self._lock:
            self._provider_fn = fn

    def _resolve_provider(self, explicit: Optional[str] = None) -> str:
        if explicit and str(explicit).strip():
            return str(explicit).strip().lower()
        fn = self._provider_fn
        if fn is not None:
            try:
                val = fn()
                if val and str(val).strip():
                    return str(val).strip().lower()
            except Exception:
                pass
        return (config.ACTIVE_DATA_CONNECTION or "yfinance").strip().lower()

    def _refresh_alerts_ws_scope(self, provider: Optional[str] = None) -> None:
        """Keep the shared Broker WebSocket subscribed to ALL symbols of all ACTIVE scanner alerts."""
        if self._scan_runner is not None:
            return
        eff_provider = self._resolve_provider(provider)
        if eff_provider not in {"upstox", "zerodha"}:
            return

        def _sync() -> None:
            try:
                from core.feed_manager import feed_manager

                # Never open a live broker WebSocket on weekends, NSE holidays, or outside 08:00-15:35 IST
                if not _is_nse_ws_window_ist():
                    feed_manager.release_alerts_ws()
                    return

                with self._lock:
                    data = self._read_locked()
                    active_subs = [s for s in data["subscriptions"] if s.get("status") == "ACTIVE"]

                if not active_subs:
                    feed_manager.release_alerts_ws()
                    return

                from screener.universes import universe_resolver

                ws_subs: List[Dict[str, str]] = []
                seen: Set[str] = set()
                for sub in active_subs:
                    exch = str(sub.get("exchange") or "NSE").strip().upper()
                    tf = str(sub.get("timeframe") or "1day").strip().lower()
                    syms: List[str] = list(sub.get("symbols") or [])
                    if not syms and sub.get("basket_id"):
                        b = basket_store.get(str(sub["basket_id"]))
                        if b and b.get("symbols"):
                            syms = list(b["symbols"])
                    if not syms:
                        uid = str(sub.get("universe") or "NIFTY_50").strip().upper()
                        if uid and uid != "CUSTOM":
                            bundle = universe_resolver.resolve(
                                universe=uid,
                                custom_symbols=None,
                                exchange=exch,
                                timeframe=tf,
                            )
                            syms = list(bundle.get("symbols") or [])
                    for raw in syms:
                        sym = str(raw or "").strip().upper()
                        if not sym:
                            continue
                        key = f"{exch}:{sym}"
                        if key in seen:
                            continue
                        seen.add(key)
                        ws_subs.append({"symbol": sym, "exchange": exch, "instrument_type": "EQUITY"})

                if ws_subs:
                    feed_manager.ensure_alerts_ws(eff_provider, ws_subs)
                else:
                    feed_manager.release_alerts_ws()
            except Exception as exc:
                logger.debug("ScannerAlertsManager WS scope refresh skipped: %s", exc)

        threading.Thread(target=_sync, name="algodesk-alerts-ws-sync", daemon=True).start()

    def start_scheduler(self, provider_fn: Optional[Callable[[], str]] = None) -> None:
        with self._lock:
            if provider_fn is not None:
                self._provider_fn = provider_fn
            if self._sched_thread is not None and self._sched_thread.is_alive():
                return
            self._sched_stop = threading.Event()
            stop_ev = self._sched_stop
            self._sched_thread = threading.Thread(
                target=self._scheduler_loop,
                args=(stop_ev,),
                name="algodesk-scanner-alerts-scheduler",
                daemon=True,
            )
            self._sched_thread.start()
        self._refresh_alerts_ws_scope()

    def stop_scheduler(self) -> None:
        with self._lock:
            self._sched_stop.set()
            t = self._sched_thread
            self._sched_thread = None
            self._ws_window_active = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        if self._scan_runner is None:
            try:
                from core.feed_manager import feed_manager

                feed_manager.release_alerts_ws()
            except Exception:
                pass

    def _maybe_start_scheduler_if_active(self) -> None:
        with self._lock:
            data = self._read_locked()
            has_active = any(s.get("status") == "ACTIVE" for s in data["subscriptions"])
        if has_active:
            self.start_scheduler()

    def _is_sub_due(self, sub: Dict[str, Any], now_dt: datetime) -> bool:
        if sub.get("status") != "ACTIVE":
            return False

        # Outside unit tests (when real market data is queried), never schedule polls on
        # weekends or NSE exchange holidays — even for newly created subscriptions.
        if self._scan_runner is None and not _is_nse_trading_day(now_dt):
            return False

        freq = max(30, min(3600, int(sub.get("frequency_sec") or 60)))
        last_raw = sub.get("last_checked_ist")
        if not last_raw:
            return True
        try:
            last_dt = datetime.fromisoformat(str(last_raw).replace("Z", "+00:00"))
            last_dt = last_dt.astimezone(IST_TZ) if last_dt.tzinfo else last_dt.replace(tzinfo=IST_TZ)
        except ValueError:
            return True

        elapsed = (now_dt - last_dt).total_seconds()
        if elapsed < freq:
            return False

        # Avoid polling repeatedly overnight on trading weekdays once post-close check has run.
        if self._scan_runner is None and not _is_nse_market_hours_ist(now_dt):
            if last_dt.date() == now_dt.date() and (last_dt.hour > 15 or (last_dt.hour == 15 and last_dt.minute >= 35)):
                return False
            if elapsed < 900:
                return False
        return True

    def _scheduler_loop(self, stop_ev: threading.Event) -> None:
        while not stop_ev.is_set():
            try:
                now_dt = datetime.now(tz=IST_TZ)
                in_ws_window = _is_nse_ws_window_ist(now_dt)
                if self._ws_window_active is not None and in_ws_window != self._ws_window_active:
                    self._refresh_alerts_ws_scope()
                self._ws_window_active = in_ws_window

                with self._lock:
                    data = self._read_locked()
                    subs = list(data["subscriptions"])
                active_subs = [s for s in subs if s.get("status") == "ACTIVE"]
                if not active_subs:
                    stop_ev.wait(self._scheduler_poll_sec)
                    continue

                for sub in active_subs:
                    if stop_ev.is_set():
                        break
                    sub_id = str(sub.get("id") or "")
                    if not sub_id or not self._is_sub_due(sub, now_dt):
                        continue
                    try:
                        self.control(sub_id, "scan_now", provider=self._resolve_provider())
                    except Exception as exc:
                        logger.debug("Background scanner alert '%s' check error: %s", sub_id, exc)
            except Exception as exc:
                logger.debug("Scanner alert scheduler loop error: %s", exc)
            stop_ev.wait(self._scheduler_poll_sec)

    def _ensure_file(self) -> None:
        with self._lock:
            if self._file.exists():
                return
            self._file.parent.mkdir(parents=True, exist_ok=True)
            self._file.write_text(
                json.dumps({"subscriptions": [], "events": []}, indent=2),
                encoding="utf-8",
            )

    def _read_locked(self) -> Dict[str, Any]:
        self._ensure_file()
        try:
            raw = json.loads(self._file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {
                    "subscriptions": list(raw.get("subscriptions") or []),
                    "events": list(raw.get("events") or []),
                }
        except Exception:
            pass
        return {"subscriptions": [], "events": []}

    def _write_locked(self, data: Dict[str, Any]) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        self._file.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def list_alerts(self, subscription_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            data = self._read_locked()
        subs = list(data["subscriptions"])
        events = list(data["events"])
        if subscription_id:
            events = [e for e in events if e.get("subscription_id") == subscription_id]
        sliced = events[:200]
        now_dt = datetime.now(tz=IST_TZ)
        return {
            "ok": True,
            "subscriptions": subs,
            "events": sliced,
            "history": sliced,
            "active_count": sum(1 for s in subs if s.get("status") == "ACTIVE"),
            "scheduler_running": bool(self._sched_thread is not None and self._sched_thread.is_alive()),
            "is_trading_day": _is_nse_trading_day(now_dt),
            "is_market_hours": _is_nse_market_hours_ist(now_dt),
            "generated_at_ist": _now_ist(),
        }

    def create_or_update(
        self,
        payload: Dict[str, Any],
        *,
        run_initial_scan: bool = False,
        async_initial_scan: bool = False,
        provider: Optional[str] = None,
        fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        name = str(payload.get("name") or payload.get("screen_name") or "").strip()
        if not name:
            raise ValueError("Scanner name is required to set alerts.")

        mode = str(payload.get("mode") or "basic").strip().lower()
        if mode not in {"basic", "advance", "python", "visual"}:
            mode = "basic"

        now = _now_ist()
        sub_id = str(payload.get("id") or "").strip() or f"sa-{uuid.uuid4().hex[:8]}"
        default_hysteresis = 2 if self._scan_runner is None else 1
        raw_hyst = payload.get("exit_hysteresis_scans")
        exit_hysteresis_scans = max(1, min(10, int(raw_hyst))) if raw_hyst is not None else default_hysteresis

        record: Dict[str, Any] = {
            "id": sub_id,
            "name": name,
            "description": str(payload.get("description") or "").strip(),
            "mode": mode,
            "screen_id": str(payload.get("screen_id") or "").strip(),
            "rule_def": payload.get("rule_def") if isinstance(payload.get("rule_def"), dict) else None,
            "params": payload.get("params") if isinstance(payload.get("params"), dict) else {},
            "universe": str(payload.get("universe") or "NIFTY_50").strip().upper(),
            "basket_id": str(payload.get("basket_id") or "").strip() or None,
            "symbols": [str(s).strip().upper() for s in (payload.get("symbols") or []) if str(s).strip()],
            "exchange": str(payload.get("exchange") or "NSE").strip().upper(),
            "timeframe": str(payload.get("timeframe") or "1day").strip().lower(),
            "chart_type": str(payload.get("chart_type") or "candlestick").strip().lower(),
            "frequency_sec": max(30, min(3600, int(payload.get("frequency_sec") or 60))),
            "exit_hysteresis_scans": exit_hysteresis_scans,
            "status": "ACTIVE",
            "last_checked_ist": None,
            "evaluated_bar_ts_ist": None,
            "last_error": None,
            "last_matched_symbols": [],
            "last_matched_count": 0,
            "exit_miss_counts": {},
            "seen_bar_alert_keys": [],
            "stale_symbols_skipped": [],
            "alerts_triggered": 0,
            "created_at_ist": now,
            "updated_at_ist": now,
        }

        with self._lock:
            data = self._read_locked()
            existing = next((s for s in data["subscriptions"] if s.get("id") == sub_id), None)
            if existing:
                record["created_at_ist"] = existing.get("created_at_ist") or now
                record["last_matched_symbols"] = list(existing.get("last_matched_symbols") or [])
                record["exit_miss_counts"] = dict(existing.get("exit_miss_counts") or {})
                record["seen_bar_alert_keys"] = list(existing.get("seen_bar_alert_keys") or [])[-2000:]
                record["alerts_triggered"] = int(existing.get("alerts_triggered") or 0)
            data["subscriptions"] = [record] + [s for s in data["subscriptions"] if s.get("id") != sub_id]
            self._write_locked(data)

        eff_provider = self._resolve_provider(provider)
        self._refresh_alerts_ws_scope(eff_provider)
        if run_initial_scan:
            if async_initial_scan:
                def _bg_initial() -> None:
                    try:
                        self.control(sub_id, "scan_now", provider=eff_provider, fetcher=fetcher)
                    except Exception as exc:
                        logger.debug("Initial background alert scan for '%s' failed: %s", sub_id, exc)

                t = threading.Thread(
                    target=_bg_initial,
                    name=f"algodesk-alert-init-{sub_id}",
                    daemon=True,
                )
                t.start()
                # Wait briefly so cached universes populate immediately before HTTP response returns
                t.join(timeout=1.5)
                self.start_scheduler()
            else:
                try:
                    self.control(sub_id, "scan_now", provider=eff_provider, fetcher=fetcher)
                except Exception as exc:
                    logger.debug("Initial alert scan for '%s' failed: %s", sub_id, exc)
                self.start_scheduler()

        listed = self.list_alerts()
        latest_sub = next((s for s in listed["subscriptions"] if s.get("id") == sub_id), record)
        return {"ok": True, "subscription": latest_sub, **listed}

    def control(
        self,
        subscription_id: str,
        action: str,
        *,
        provider: Optional[str] = None,
        fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        force_off_hours: bool = False,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        act = (action or "").strip().lower()
        with self._lock:
            data = self._read_locked()
            sub = next((s for s in data["subscriptions"] if s.get("id") == subscription_id), None)
            if sub is None:
                raise ValueError(f"Scanner alert '{subscription_id}' not found.")

            if act == "pause":
                sub["status"] = "PAUSED"
                sub["updated_at_ist"] = _now_ist()
                self._write_locked(data)
                self._refresh_alerts_ws_scope(provider)
                return {"ok": True, "subscription": sub, **self.list_alerts()}

            if act == "resume":
                sub["status"] = "ACTIVE"
                sub["updated_at_ist"] = _now_ist()
                self._write_locked(data)
                self.start_scheduler()
                self._refresh_alerts_ws_scope(provider)
                return {"ok": True, "subscription": sub, **self.list_alerts()}

            if act == "clear_history":
                data["events"] = [e for e in data["events"] if e.get("subscription_id") != subscription_id]
                sub["alerts_triggered"] = 0
                sub["seen_bar_alert_keys"] = []
                sub["exit_miss_counts"] = {}
                sub["updated_at_ist"] = _now_ist()
                self._write_locked(data)
                return {"ok": True, "subscription": sub, **self.list_alerts()}

            if act != "scan_now":
                raise ValueError(f"Unsupported scanner alert action '{action}'.")

            # C-17: Enforce non-trading-day calendar guard on BOTH scheduled and manual Check Now paths.
            # Bypassed only when caller explicitly passes force_off_hours=True (or offline unit-test hooks
            # without an explicit now_dt).
            check_calendar = (self._scan_runner is None and fetcher is None) or (now_dt is not None)
            eff_now_dt = now_dt or datetime.now(tz=IST_TZ)
            if check_calendar and not force_off_hours and not _is_nse_trading_day(eff_now_dt):
                day_label = (
                    "weekend"
                    if eff_now_dt.weekday() >= 5
                    else "NSE exchange holiday"
                )
                reason = (
                    f"NSE market is closed ({day_label}, {eff_now_dt.strftime('%a %Y-%m-%d')}). "
                    "Live scanner alert checks are paused on non-trading days to prevent stale alerts."
                )
                return {
                    "ok": True,
                    "skipped": True,
                    "market_closed": True,
                    "skipped_reason": reason,
                    "subscription": sub,
                    **self.list_alerts(),
                }

            if subscription_id in self._in_flight:
                return {"ok": True, "skipped": True, "subscription": sub, **self.list_alerts()}
            self._in_flight.add(subscription_id)
            sub_copy = dict(sub)

        try:
            # Perform scan outside the lock so UI/WS remain non-blocking
            custom_syms = list(sub_copy.get("symbols") or [])
            eff_universe = str(sub_copy.get("universe") or "NIFTY_50")
            if sub_copy.get("basket_id"):
                b = basket_store.get(str(sub_copy["basket_id"]))
                if b and b.get("symbols"):
                    custom_syms = list(b["symbols"])
                    eff_universe = "CUSTOM"

            eff_provider = self._resolve_provider(provider)
            try:
                if self._scan_runner is not None:
                    scan_res = self._scan_runner(
                        symbols=custom_syms if custom_syms else None,
                        universe=eff_universe,
                        exchange=str(sub_copy.get("exchange") or "NSE"),
                        timeframe=str(sub_copy.get("timeframe") or "1day"),
                        screen_id=sub_copy.get("screen_id") or None,
                        rule_def=sub_copy.get("rule_def"),
                        params=sub_copy.get("params") or None,
                        provider=eff_provider,
                    )
                else:
                    scan_res = self._engine.scan(
                        symbols=custom_syms if custom_syms else None,
                        universe=eff_universe,
                        exchange=str(sub_copy.get("exchange") or "NSE"),
                        timeframe=str(sub_copy.get("timeframe") or "1day"),
                        screen_id=sub_copy.get("screen_id") or None,
                        rule_def=sub_copy.get("rule_def"),
                        params=sub_copy.get("params") or None,
                        provider=eff_provider,
                        fetcher=fetcher,
                    )
            except Exception as exc:
                now_err = _now_ist()
                with self._lock:
                    data = self._read_locked()
                    sub = next((s for s in data["subscriptions"] if s.get("id") == subscription_id), None)
                    if sub is not None:
                        sub["last_checked_ist"] = now_err
                        sub["last_error"] = str(exc)
                        sub["updated_at_ist"] = now_err
                        self._write_locked(data)
                raise

            raw_rows = scan_res.get("results") if scan_res.get("results") is not None else (scan_res.get("rows") or [])
            all_rows_by_sym = {
                str(r.get("symbol", "")).upper(): r
                for r in raw_rows
                if isinstance(r, dict) and r.get("symbol")
            }
            evaluated_bar_ts = str(scan_res.get("evaluated_bar_ts_ist") or "").strip() or None
            if not evaluated_bar_ts:
                for r in raw_rows:
                    cand_ts = str(r.get("last_ts") or r.get("last_ts_ist") or "").strip()
                    if cand_ts and (not evaluated_bar_ts or cand_ts > evaluated_bar_ts):
                        evaluated_bar_ts = cand_ts

            eval_date = evaluated_bar_ts[:10] if evaluated_bar_ts and len(evaluated_bar_ts) >= 10 else ""
            matched_by_sym: Dict[str, Dict[str, Any]] = {}
            stale_symbols_skipped: List[str] = []
            for r in raw_rows:
                if not isinstance(r, dict) or not r.get("symbol") or not r.get("matched", True):
                    continue
                sym = str(r.get("symbol", "")).upper()
                row_bar_ts = str(r.get("last_ts") or r.get("last_ts_ist") or "").strip()
                # C-17: Do not fire alerts on symbols whose latest bar is stale from an earlier trading session
                if eval_date and len(row_bar_ts) >= 10 and row_bar_ts[:10] < eval_date:
                    stale_symbols_skipped.append(sym)
                    continue
                matched_by_sym[sym] = r

            now = _now_ist()
            new_events: List[Dict[str, Any]] = []
            deduped_count = 0

            with self._lock:
                data = self._read_locked()
                sub = next((s for s in data["subscriptions"] if s.get("id") == subscription_id), None)
                if sub is None:
                    raise ValueError(f"Scanner alert '{subscription_id}' was deleted.")

                prev_syms = set(str(s).upper() for s in (sub.get("last_matched_symbols") or []))
                cur_syms = set(matched_by_sym.keys())

                default_hyst = 2 if self._scan_runner is None else 1
                exit_hysteresis = max(1, int(sub.get("exit_hysteresis_scans") or default_hyst))
                miss_counts: Dict[str, int] = {
                    str(k).upper(): int(v)
                    for k, v in (sub.get("exit_miss_counts") or {}).items()
                    if int(v or 0) > 0
                }
                seen_keys_list: List[str] = list(sub.get("seen_bar_alert_keys") or [])
                seen_keys_set: Set[str] = set(seen_keys_list)

                def _record_bar_key(key: str) -> None:
                    if key not in seen_keys_set:
                        seen_keys_set.add(key)
                        seen_keys_list.append(key)

                # Reset miss count for any symbol currently matching
                for sym in cur_syms:
                    miss_counts.pop(sym, None)

                entered_candidates = sorted(cur_syms - prev_syms)
                missing_prev = sorted(prev_syms - cur_syms)

                # Apply exit hysteresis: a symbol must miss `exit_hysteresis` consecutive checks before exiting
                retained_by_hysteresis: Set[str] = set()
                confirmed_exited: List[str] = []
                for sym in missing_prev:
                    misses = miss_counts.get(sym, 0) + 1
                    if misses < exit_hysteresis:
                        miss_counts[sym] = misses
                        retained_by_hysteresis.add(sym)
                    else:
                        miss_counts.pop(sym, None)
                        confirmed_exited.append(sym)

                effective_matched = set(cur_syms) | retained_by_hysteresis

                for sym in entered_candidates:
                    row = matched_by_sym[sym]
                    row_bar_ts = str(row.get("last_ts") or row.get("last_ts_ist") or evaluated_bar_ts or "").strip()
                    # C-17: One alert per (symbol, bar_ts) prevents flapping/duplicates on the same bar
                    if row_bar_ts:
                        bar_sym_key = f"{sym}|{row_bar_ts}"
                        if bar_sym_key in seen_keys_set:
                            deduped_count += 1
                            continue
                        _record_bar_key(bar_sym_key)
                    new_events.append(
                        {
                            "id": f"sae-{uuid.uuid4().hex[:8]}",
                            "subscription_id": subscription_id,
                            "scanner_name": sub["name"],
                            "symbol": sym,
                            "exchange": str(row.get("exchange") or sub.get("exchange") or "NSE"),
                            "transition": "ENTERED",
                            "ltp": float(row.get("ltp") or row.get("close") or 0.0),
                            "change_pct": float(row.get("change_pct") or 0.0),
                            "volume": int(row.get("volume") or 0),
                            "signal": str(row.get("signal") or "MATCH"),
                            "timeframe": str(sub.get("timeframe") or "1day"),
                            "bar_ts_ist": row_bar_ts or None,
                            "evaluated_bar_ts_ist": evaluated_bar_ts,
                            "off_hours_manual": bool(force_off_hours),
                            "ts_ist": now,
                        }
                    )

                for sym in confirmed_exited:
                    exit_row = all_rows_by_sym.get(sym) or {}
                    exit_bar_ts = str(
                        exit_row.get("last_ts")
                        or exit_row.get("last_ts_ist")
                        or evaluated_bar_ts
                        or ""
                    ).strip()
                    if exit_bar_ts:
                        bar_sym_key = f"{sym}|{exit_bar_ts}"
                        if bar_sym_key in seen_keys_set:
                            # Same bar already emitted an alert for this symbol -> suppress intrabar flap
                            deduped_count += 1
                            effective_matched.add(sym)
                            continue
                        _record_bar_key(bar_sym_key)
                    new_events.append(
                        {
                            "id": f"sae-{uuid.uuid4().hex[:8]}",
                            "subscription_id": subscription_id,
                            "scanner_name": sub["name"],
                            "symbol": sym,
                            "exchange": str(exit_row.get("exchange") or sub.get("exchange") or "NSE"),
                            "transition": "EXITED",
                            "ltp": float(exit_row.get("ltp") or exit_row.get("close") or 0.0),
                            "change_pct": float(exit_row.get("change_pct") or 0.0),
                            "volume": int(exit_row.get("volume") or 0),
                            "signal": "EXIT",
                            "timeframe": str(sub.get("timeframe") or "1day"),
                            "bar_ts_ist": exit_bar_ts or None,
                            "evaluated_bar_ts_ist": evaluated_bar_ts,
                            "off_hours_manual": bool(force_off_hours),
                            "ts_ist": now,
                        }
                    )

                sub["last_checked_ist"] = now
                sub["evaluated_bar_ts_ist"] = evaluated_bar_ts
                sub["last_error"] = None
                sub["last_matched_symbols"] = sorted(effective_matched)
                sub["last_matched_count"] = len(effective_matched)
                sub["exit_hysteresis_scans"] = exit_hysteresis
                sub["exit_miss_counts"] = miss_counts
                sub["seen_bar_alert_keys"] = seen_keys_list[-2000:]
                sub["stale_symbols_skipped"] = sorted(set(stale_symbols_skipped))[:50]
                sub["alerts_triggered"] = int(sub.get("alerts_triggered") or 0) + len(new_events)
                sub["updated_at_ist"] = now

                data["events"] = (new_events + data["events"])[:300]
                self._write_locked(data)

            return {
                "ok": True,
                "new_events_count": len(new_events),
                "deduped_count": deduped_count,
                "stale_symbols_skipped": sorted(set(stale_symbols_skipped)),
                "matched_count": len(effective_matched),
                "evaluated_bar_ts_ist": evaluated_bar_ts,
                "subscription": sub,
                **self.list_alerts(),
            }
        finally:
            with self._lock:
                self._in_flight.discard(subscription_id)

    def delete(self, subscription_id: str) -> Dict[str, Any]:
        with self._lock:
            data = self._read_locked()
            before = len(data["subscriptions"])
            data["subscriptions"] = [s for s in data["subscriptions"] if s.get("id") != subscription_id]
            data["events"] = [e for e in data["events"] if e.get("subscription_id") != subscription_id]
            removed = before - len(data["subscriptions"])
            self._write_locked(data)
        self._refresh_alerts_ws_scope()
        return {"ok": True, "removed": removed, "id": subscription_id, **self.list_alerts()}


from core.container import lazy_singleton as _lazy_singleton

scanner_alerts_manager = _lazy_singleton("scanner_alerts_manager", ScannerAlertsManager)

__all__ = ["ScannerAlertsManager", "scanner_alerts_manager"]
