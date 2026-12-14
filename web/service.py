"""
web/service.py
==============
Core application service powering AlgoDesk's Broker & Data Connectivity Hub.

Features:
- Auto-detects UPSTOX_API_KEY, UPSTOX_API_SECRET, and UPSTOX_REDIRECT_URI from
  .env (live reload on file changes) or OS Keychain without exposing secrets.
- Supports automatic background OAuth callback capture for BOTH same-origin
  (/auth/upstox/callback) and separate local loopback ports (e.g.
  https://127.0.0.1:5000/ used in existing Upstox Developer App configs),
  while preserving manual URL/code exchange fallback.
"""

from __future__ import annotations

import logging
import platform
import re
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from backtest.engine import backtest_engine
from backtest.optimizer import backtest_optimizer, extract_tunable_params, run_monte_carlo_stress_test
from backtest.portfolio import VALID_ALLOCATION_MODES, VALID_SIGNAL_RANKINGS, portfolio_backtest_engine
from backtest.registry import strategy_registry
from baskets.store import basket_store
from broker.base import BrokerHealthSnapshot, ConnectionState, OrderRequest, OrderStatus
from broker.registry import BrokerRegistry, SelectionStore
from broker.upstox.auth import auth_manager as upstox_auth_manager
from broker.zerodha.auth import zerodha_auth_manager
from charges.calculator import charges_engine, list_charge_presets
from config import IST_TZ, config
from core.api_usage import api_usage_tracker, install_outbound_api_hooks
from core.audit import audit_trail
from core.corporate_actions import corporate_action_scheduler
from core.feed_manager import feed_manager
from core.historical import historical_data_manager
from core.instruments import instrument_index
from core.jobs import analytics_job_runner
from core.preflight import PreflightChecker, kill_switch_controller
from deploy.manager import deployment_manager
from discover.catalog import list_discover_catalog
from execution.oms import oms_manager
from indicators.registry import indicator_registry
from indicators.toolkit import available_backends, backend_diagnostics, refresh_backend_cache
from notifications.telegram import telegram_notifier
from options.payoff import (
    OPTIONS_TEMPLATES,
    UNDERLYING_UPSTOX_INDEX_KEY,
    analyze_options_strategy,
    build_template_legs,
    list_options_templates,
    resolve_option_lot_size,
)
from risk.limits import risk_limit_manager, risk_watchdog
from rules.engine import (
    SUPPORTED_OPERANDS,
    SUPPORTED_OPERATORS,
    export_rule_to_python,
    visual_rule_store,
)
from screener.alerts import scanner_alerts_manager
from screener.engine import screener_engine
from screener.live_engine import live_screener_engine
from screener.nse_universe_sync import nse_universe_sync
from screener.registry import screen_registry
from screener.universes import DEFAULT_WATCHLIST, universe_resolver
from technicals.analyzer import technicals_analyzer
from web.security import (
    PLUGIN_TRUST_NOTICE,
    is_live_trading_enabled,
    security_manager,
    validate_python_plugin_ast,
)

logger = logging.getLogger(__name__)

# Activate automatic outbound third-party API call counter globally
install_outbound_api_hooks()

_AUTH_MANAGERS = {
    "upstox": upstox_auth_manager,
    "zerodha": zerodha_auth_manager,
}


def _mask_key(key: str) -> str:
    clean = (key or "").strip()
    if not clean:
        return ""
    if len(clean) <= 6:
        return "••••"
    return f"{clean[:4]}{'•' * 4}{clean[-3:]}"


@dataclass
class _AutoCaptureSession:
    broker_id: str
    status: str  # "listening" | "exchanging" | "connected" | "error" | "timeout" | "cancelled"
    capture_mode: str  # "loopback_listener" | "web_callback" | "manual_only"
    redirect_uri: str
    message: str = ""
    server: Any = None
    stop_event: Optional[threading.Event] = None
    broker_snapshot: Optional[Dict[str, Any]] = None


class BrokerHubService:
    """Thread-safe orchestration service for broker probing, OAuth auto-capture, and routing."""

    def __init__(self, selection_store: Optional[SelectionStore] = None) -> None:
        self._store = selection_store or SelectionStore()
        self._lock = threading.RLock()
        self._cached_snapshots: Dict[str, BrokerHealthSnapshot] = {}
        self._capture_sessions: Dict[str, _AutoCaptureSession] = {}
        self._boot_ws_timer: Optional[threading.Timer] = None
        self._operator_services_started: bool = False
        try:
            scanner_alerts_manager.set_provider_fn(
                lambda: str((self._store.load() or {}).get("data_connection") or config.ACTIVE_DATA_CONNECTION or "yfinance").strip().lower()
            )
        except Exception:
            pass

    def _trigger_intraday_ws_hub_login(self, broker_id: str) -> None:
        bid = (broker_id or "").strip().lower()
        if bid not in {"upstox", "zerodha"}:
            return
        try:
            from core.intraday_ws_hub import _is_test_runtime, intraday_ws_hub

            if _is_test_runtime():
                return
            intraday_ws_hub.on_broker_login(bid, blocking=False)
        except Exception as exc:
            logger.debug("intraday_ws_hub login trigger skipped (%s): %s", bid, exc)

    def _trigger_intraday_ws_hub_logout(self, broker_id: str) -> None:
        bid = (broker_id or "").strip().lower()
        if bid not in {"upstox", "zerodha"}:
            return
        try:
            from core.intraday_ws_hub import intraday_ws_hub

            intraday_ws_hub.on_broker_logout(bid)
        except Exception as exc:
            logger.debug("intraday_ws_hub logout trigger skipped (%s): %s", bid, exc)

    def _maybe_boot_intraday_ws_hub(self) -> None:
        """
        On server boot, if a supported broker (Upstox or Zerodha) already has a valid
        session token, automatically kick off Nifty 500 1m gap backfill + WS subscription.
        """
        try:
            from core.intraday_ws_hub import _is_test_runtime

            if _is_test_runtime():
                return
            sel = self._store.load() or {}
            pref = str(sel.get("data_connection") or config.ACTIVE_DATA_CONNECTION or "").strip().lower()
            order = [pref] + [b for b in ("upstox", "zerodha") if b != pref]
            for bid in order:
                if bid == "upstox" and upstox_auth_manager.has_data_token():
                    self._trigger_intraday_ws_hub_login("upstox")
                    return
                if bid == "zerodha":
                    try:
                        if zerodha_auth_manager.get_valid_token():
                            self._trigger_intraday_ws_hub_login("zerodha")
                            return
                    except Exception:
                        pass
        except Exception as exc:
            logger.debug("_maybe_boot_intraday_ws_hub skipped: %s", exc)

    def get_intraday_ws_hub_status(self) -> Dict[str, Any]:
        from core.intraday_ws_hub import intraday_ws_hub

        st = intraday_ws_hub.status()
        bid = st.get("broker_id") or ""
        return {
            "ok": True,
            **st,
            "broker_ws": feed_manager._broker_ws.status(bid) if bid else feed_manager._broker_ws.status(),
        }

    @staticmethod
    def _auth_for(broker_id: str):
        bid = broker_id.strip().lower()
        if bid not in _AUTH_MANAGERS:
            raise ValueError(f"Credential & OAuth management is not supported for '{broker_id}'.")
        return _AUTH_MANAGERS[bid]

    def _broker_cred_entry(self, broker_id: str) -> Dict[str, Any]:
        prefix = broker_id.upper()
        acct_prefix = broker_id.lower()
        auth = self._auth_for(broker_id)
        key = auth.api_key
        secret = auth.api_secret
        redirect = auth.redirect_uri
        entry: Dict[str, Any] = {
            "has_api_key": bool(key),
            "has_api_secret": bool(secret),
            "api_key_preview": _mask_key(key),
            "redirect_uri": redirect,
            "key_source": config.credential_source(f"{prefix}_API_KEY", f"{acct_prefix}_api_key"),
            "secret_source": config.credential_source(f"{prefix}_API_SECRET", f"{acct_prefix}_api_secret"),
            "redirect_source": config.credential_source(f"{prefix}_REDIRECT_URI", f"{acct_prefix}_redirect_uri"),
        }
        if acct_prefix == "upstox":
            analytics_tok = auth.analytics_token
            entry["has_analytics_token"] = bool(analytics_tok)
            entry["analytics_token_preview"] = _mask_key(analytics_tok)
            entry["analytics_token_source"] = config.credential_source(
                "UPSTOX_ANALYTICS_TOKEN",
                "upstox_analytics_token",
            )
            entry["data_token_mode"] = auth.get_data_token_mode()
        return entry

    def _credential_summary(self) -> Dict[str, Any]:
        config.reload_if_changed()
        return {
            "upstox": self._broker_cred_entry("upstox"),
            "zerodha": self._broker_cred_entry("zerodha"),
        }

    def _probe_single(self, broker_id: str, timeout: float = 3.5) -> BrokerHealthSnapshot:
        config.reload_if_changed()
        adapter = BrokerRegistry.get(broker_id)
        snap = adapter.health_check(timeout=timeout)
        with self._lock:
            self._cached_snapshots[broker_id] = snap
        return snap

    def probe_all(self, timeout: float = 3.5) -> List[Dict[str, Any]]:
        """Probe every registered broker/data adapter concurrently."""
        config.reload_if_changed()
        broker_ids = BrokerRegistry.list_available()
        results: Dict[str, BrokerHealthSnapshot] = {}

        with ThreadPoolExecutor(max_workers=min(4, max(1, len(broker_ids)))) as pool:
            future_map = {
                pool.submit(self._probe_single, bid, timeout): bid
                for bid in broker_ids
            }
            for fut in as_completed(future_map):
                bid = future_map[fut]
                try:
                    results[bid] = fut.result()
                except Exception as exc:
                    adapter = BrokerRegistry.get(bid)
                    results[bid] = BrokerHealthSnapshot(
                        broker_id=bid,
                        display_name=adapter.display_name,
                        stage=adapter.stage,
                        state=ConnectionState.ERROR,
                        capabilities=adapter.capabilities,
                        message=f"Probe failed: {exc}",
                        can_reconnect=adapter.capabilities.requires_oauth,
                    )

        return [results[bid].to_dict() for bid in broker_ids]

    def probe_one(self, broker_id: str, timeout: float = 3.5) -> Dict[str, Any]:
        snap = self._probe_single(broker_id, timeout=timeout)
        return snap.to_dict()

    def get_overview(self, refresh: bool = True) -> Dict[str, Any]:
        config.reload_if_changed()
        if refresh or not self._cached_snapshots:
            brokers = self.probe_all()
        else:
            broker_ids = BrokerRegistry.list_available()
            brokers = [self._cached_snapshots[bid].to_dict() for bid in broker_ids if bid in self._cached_snapshots]

        selections = self._store.load()
        return {
            "brokers": brokers,
            "selections": selections,
            "credentials": self._credential_summary(),
            "security": security_manager.status(),
            "live_trading_enabled": is_live_trading_enabled(),
            "telegram": telegram_notifier.get_status(),
            "watchdog": risk_watchdog.status(),
            "runtime": {
                "python_version": platform.python_version(),
                "machine": platform.machine(),
                "system": platform.system(),
                "ist_time": datetime.now(tz=IST_TZ).strftime("%d %b %Y, %H:%M:%S IST"),
                "eager_instruments_loaded": False,
                "executable": sys.executable,
            },
        }

    def save_selection(self, trading_broker: str, data_connection: str) -> Dict[str, Any]:
        t_id = trading_broker.strip().lower()
        d_id = data_connection.strip().lower()

        t_adapter = BrokerRegistry.get(t_id)
        d_adapter = BrokerRegistry.get(d_id)

        if t_adapter.stage == "planned":
            raise ValueError(f"{t_adapter.display_name} is planned for Phase 2 and cannot be activated for trading yet.")
        if not t_adapter.capabilities.supports_trading:
            raise ValueError(f"{t_adapter.display_name} does not support order execution.")

        if d_adapter.stage == "planned":
            raise ValueError(f"{d_adapter.display_name} is planned for Phase 2 and cannot be activated for market data yet.")
        if not d_adapter.capabilities.supports_market_data:
            raise ValueError(f"{d_adapter.display_name} does not support market data.")

        saved = self._store.save(trading_broker=t_id, data_connection=d_id)
        feed_manager.sync_primary(d_id)
        if d_id == "upstox" and upstox_auth_manager.has_data_token():
            self._trigger_intraday_ws_hub_login("upstox")
        elif d_id == "zerodha":
            try:
                if zerodha_auth_manager.get_valid_token():
                    self._trigger_intraday_ws_hub_login("zerodha")
            except Exception:
                pass
        return {"ok": True, "selections": saved}

    def save_credentials(
        self,
        broker_id: str,
        api_key: str,
        api_secret: str,
        redirect_uri: Optional[str] = None,
        analytics_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        bid = broker_id.strip().lower()
        auth = self._auth_for(bid)
        auth.save_credentials(api_key=api_key, api_secret=api_secret, redirect_uri=redirect_uri)
        if bid == "upstox" and analytics_token is not None and analytics_token.strip():
            auth.save_analytics_token(analytics_token)
        snap = self.probe_one(bid)
        return {
            "ok": True,
            "broker": snap,
            "credentials": self._credential_summary(),
        }

    def save_analytics_token(self, broker_id: str, analytics_token: str) -> Dict[str, Any]:
        bid = broker_id.strip().lower()
        if bid != "upstox":
            raise ValueError(f"1-Year Analytics Token is only supported for Upstox (got '{broker_id}').")
        upstox_auth_manager.save_analytics_token(analytics_token)
        snap = self.probe_one("upstox")
        if str(snap.get("state") or "").upper() == "CONNECTED":
            self._trigger_intraday_ws_hub_login("upstox")
        return {
            "ok": True,
            "broker": snap,
            "credentials": self._credential_summary(),
        }

    def clear_analytics_token(self, broker_id: str) -> Dict[str, Any]:
        bid = broker_id.strip().lower()
        if bid != "upstox":
            raise ValueError(f"1-Year Analytics Token is only supported for Upstox (got '{broker_id}').")
        upstox_auth_manager.clear_analytics_token()
        if not upstox_auth_manager.has_data_token():
            self._trigger_intraday_ws_hub_logout("upstox")
        snap = self.probe_one("upstox")
        return {
            "ok": True,
            "broker": snap,
            "credentials": self._credential_summary(),
        }

    def _stop_capture_session_locked(self, broker_id: str) -> None:
        session = self._capture_sessions.get(broker_id)
        if not session:
            return
        if session.stop_event is not None:
            session.stop_event.set()
        if session.server is not None:
            try:
                session.server.shutdown()
            except Exception:
                pass
            try:
                session.server.server_close()
            except Exception:
                pass
            session.server = None

    @staticmethod
    def _needs_separate_loopback_listener(redirect_uri: str, server_port: Optional[int]) -> bool:
        parsed = urlparse(redirect_uri)
        host = (parsed.hostname or "").lower()
        if host not in {"127.0.0.1", "localhost"}:
            return False
        target_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if server_port is not None and target_port == server_port and "/auth/" in (parsed.path or ""):
            return False
        return True

    def start_reconnect(
        self,
        broker_id: str,
        redirect_uri: Optional[str] = None,
        server_port: Optional[int] = None,
    ) -> Dict[str, Any]:
        config.reload_if_changed()
        bid = broker_id.strip().lower()
        adapter = BrokerRegistry.get(bid)
        if adapter.stage == "planned":
            raise ValueError(f"{adapter.display_name} is planned for future rollout.")

        if not adapter.capabilities.requires_oauth:
            snap = self.probe_one(bid)
            return {"mode": "probe", "broker": snap}

        auth = self._auth_for(bid)
        effective_redirect = (redirect_uri or auth.redirect_uri).strip()

        if not auth.has_credentials():
            return {
                "mode": "needs_credentials",
                "broker_id": bid,
                "redirect_uri": effective_redirect,
                "credentials": self._credential_summary().get(bid),
                "message": f"No {adapter.display_name} API Key/Secret found in .env or local vault. Configure them to continue.",
            }

        login_url = adapter.get_login_url(redirect_uri=effective_redirect)

        with self._lock:
            self._stop_capture_session_locked(bid)

        capture_mode = "web_callback"
        capture_msg = f"Listening on {effective_redirect} for automatic OAuth callback..."

        if self._needs_separate_loopback_listener(effective_redirect, server_port):
            try:
                server, event, captured = auth.build_redirect_listener(redirect_uri=effective_redirect)
                stop_event = threading.Event()
                session = _AutoCaptureSession(
                    broker_id=bid,
                    status="listening",
                    capture_mode="loopback_listener",
                    redirect_uri=effective_redirect,
                    message=f"Listening locally on {effective_redirect} for automatic browser redirect...",
                    server=server,
                    stop_event=stop_event,
                )
                with self._lock:
                    self._capture_sessions[bid] = session

                def _loopback_worker() -> None:
                    serve_thread = threading.Thread(target=server.serve_forever, daemon=True)
                    serve_thread.start()
                    try:
                        # Poll stop_event and callback event every 0.25s up to 180s
                        deadline = 180.0
                        elapsed = 0.0
                        while elapsed < deadline and not stop_event.is_set():
                            if event.wait(timeout=0.25):
                                break
                            elapsed += 0.25

                        if stop_event.is_set():
                            return

                        if not event.is_set() or not captured.get("url"):
                            with self._lock:
                                if bid in self._capture_sessions and self._capture_sessions[bid] is session:
                                    session.status = "timeout"
                                    session.message = "Timed out waiting for browser redirect. You can retry or paste the URL manually."
                            return

                        with self._lock:
                            session.status = "exchanging"
                            session.message = "Authorization token captured automatically. Exchanging for session..."

                        res = self.complete_reconnect(
                            broker_id=bid,
                            code_or_url=str(captured["url"]),
                            redirect_uri=effective_redirect,
                        )
                        with self._lock:
                            if res.get("ok"):
                                session.status = "connected"
                                session.message = f"Connected automatically and verified with {adapter.display_name}."
                                session.broker_snapshot = res.get("broker")
                            else:
                                session.status = "error"
                                session.message = res.get("broker", {}).get("message") or "Token verification failed."
                                session.broker_snapshot = res.get("broker")
                    except Exception as exc:
                        with self._lock:
                            session.status = "error"
                            session.message = f"Auto-capture token exchange failed: {exc}"
                    finally:
                        try:
                            server.shutdown()
                        except Exception:
                            pass
                        try:
                            server.server_close()
                        except Exception:
                            pass
                        session.server = None

                threading.Thread(target=_loopback_worker, name=f"{bid.title()}AutoCapture", daemon=True).start()
                capture_mode = "loopback_listener"
                capture_msg = session.message
            except Exception as exc:
                logger.warning("Could not bind loopback listener for %s: %s", effective_redirect, exc)
                capture_mode = "manual_only"
                capture_msg = f"Could not auto-bind {effective_redirect} ({exc}). Complete login and paste redirect URL below."
                with self._lock:
                    self._capture_sessions[bid] = _AutoCaptureSession(
                        broker_id=bid,
                        status="listening",
                        capture_mode=capture_mode,
                        redirect_uri=effective_redirect,
                        message=capture_msg,
                    )
        else:
            with self._lock:
                self._capture_sessions[bid] = _AutoCaptureSession(
                    broker_id=bid,
                    status="listening",
                    capture_mode="web_callback",
                    redirect_uri=effective_redirect,
                    message=capture_msg,
                )

        return {
            "mode": "oauth",
            "broker_id": bid,
            "login_url": login_url,
            "redirect_uri": effective_redirect,
            "capture_mode": capture_mode,
            "capture_status": "listening",
            "message": capture_msg,
            "credentials": self._credential_summary().get(bid),
        }

    def get_reconnect_status(self, broker_id: str) -> Dict[str, Any]:
        bid = broker_id.strip().lower()
        with self._lock:
            session = self._capture_sessions.get(bid)
            if not session:
                return {
                    "broker_id": bid,
                    "status": "idle",
                    "capture_mode": "none",
                    "message": "",
                }
            return {
                "broker_id": bid,
                "status": session.status,
                "capture_mode": session.capture_mode,
                "redirect_uri": session.redirect_uri,
                "message": session.message,
                "broker": session.broker_snapshot,
            }

    def cancel_reconnect(self, broker_id: str) -> Dict[str, Any]:
        bid = broker_id.strip().lower()
        with self._lock:
            session = self._capture_sessions.get(bid)
            self._stop_capture_session_locked(bid)
            if session and session.status == "listening":
                session.status = "cancelled"
                session.message = "Auto-capture cancelled."
        return {"ok": True}

    def complete_reconnect(
        self,
        broker_id: str,
        code_or_url: str,
        redirect_uri: Optional[str] = None,
    ) -> Dict[str, Any]:
        config.reload_if_changed()
        bid = broker_id.strip().lower()
        adapter = BrokerRegistry.get(bid)
        snap = adapter.complete_auth(code_or_url=code_or_url, redirect_uri=redirect_uri)
        snap_dict = snap.to_dict()
        with self._lock:
            self._cached_snapshots[bid] = snap
            session = self._capture_sessions.get(bid)
            if session:
                session.status = "connected" if snap.is_connected else "error"
                session.message = snap.message
                session.broker_snapshot = snap_dict
                self._stop_capture_session_locked(bid)
        if snap.is_connected:
            feed_manager.clear_primary_error(bid)
            self._trigger_intraday_ws_hub_login(bid)
        return {"ok": snap.is_connected, "broker": snap_dict}

    def disconnect_broker(self, broker_id: str) -> Dict[str, Any]:
        bid = broker_id.strip().lower()
        with self._lock:
            self._stop_capture_session_locked(bid)
        self._trigger_intraday_ws_hub_logout(bid)
        adapter = BrokerRegistry.get(bid)
        adapter.disconnect()
        snap = self.probe_one(bid)
        return {"ok": True, "broker": snap}

    # ── Phase 3: SQLite Instrument Index & Gap-Only Historical Data ───────

    def instrument_stats(self) -> Dict[str, Any]:
        return instrument_index.stats()

    def search_instruments(
        self,
        query: str = "",
        broker_id: Optional[str] = None,
        exchange: Optional[str] = None,
        instrument_type: Optional[str] = None,
        expiry: Optional[str] = None,
        strike: Optional[float] = None,
        limit: int = 25,
    ) -> Dict[str, Any]:
        results = instrument_index.search(
            query=query,
            broker_id=broker_id,
            exchange=exchange,
            instrument_type=instrument_type,
            expiry=expiry,
            strike=strike,
            limit=limit,
        )
        return {"ok": True, "count": len(results), "results": results, "stats": instrument_index.stats()}

    def list_fno_contracts(
        self,
        underlying: str = "",
        exchange: str = "NFO",
        contract_type: str = "FO",
        expiry: Optional[str] = None,
        strike: Optional[float] = None,
        broker_id: Optional[str] = None,
        limit: int = 40,
    ) -> Dict[str, Any]:
        res = instrument_index.list_fno_contracts(
            underlying=underlying,
            exchange=exchange,
            contract_type=contract_type,
            expiry=expiry,
            strike=strike,
            broker_id=broker_id,
            limit=limit,
        )
        res["stats"] = instrument_index.stats()
        return res

    def sync_instruments(self, broker_id: str) -> Dict[str, Any]:
        bid = (broker_id or "upstox").strip().lower()
        if bid == "upstox":
            res = instrument_index.sync_upstox_master()
        elif bid == "zerodha":
            res = instrument_index.sync_zerodha_master()
        else:
            raise ValueError(f"Instrument master sync is supported for 'upstox' or 'zerodha', not '{broker_id}'.")
        res["stats"] = instrument_index.stats()
        return res

    def download_historical(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        provider: Optional[str] = None,
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        selected_provider = (provider or self._store.load().get("data_connection") or "yfinance").strip().lower()
        return historical_data_manager.download(
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            from_date=from_date,
            to_date=to_date,
            provider=selected_provider,
            instrument_type=instrument_type,
            instrument_key=instrument_key,
        )

    def get_historical_records(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        view: str = "snapshot",
        limit: Optional[int] = None,
        offset: int = 0,
        tail: bool = False,
    ) -> Dict[str, Any]:
        return historical_data_manager.get_records(
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            from_date=from_date,
            to_date=to_date,
            view=view,
            limit=limit,
            offset=offset,
            tail=tail,
        )

    def list_historical_catalog(self) -> Dict[str, Any]:
        return {"ok": True, "datasets": historical_data_manager.list_catalog()}

    def export_historical_csv(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
    ) -> str:
        return historical_data_manager.export_csv(
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            from_date=from_date,
            to_date=to_date,
        )

    # ── Phase 4: Hot-Standby Feed Failover, Preflight & SEBI Kill Switch ─

    def get_live_status(self, audit_limit: int = 20) -> Dict[str, Any]:
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        return {
            "ok": True,
            "selections": sel,
            "feeds": feed_manager.status(),
            "kill_switch": kill_switch_controller.status(),
            "audit_verify": audit_trail.verify_chain(),
            "audit_events": audit_trail.list_events(limit=audit_limit),
        }

    def poll_live_feeds(self, symbols: Optional[List[str]] = None) -> Dict[str, Any]:
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        res = feed_manager.poll_ticks(symbols=symbols)
        return {
            **res,
            "audit_verify": audit_trail.verify_chain(),
            "audit_events": audit_trail.list_events(limit=20),
        }

    def trigger_feed_failover(self, reason: Optional[str] = None) -> Dict[str, Any]:
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        clean_reason = (reason or "").strip() or "Operator failover drill / primary drop"
        res = feed_manager.trigger_failover(reason=clean_reason)
        return {
            **res,
            "audit_verify": audit_trail.verify_chain(),
            "audit_events": audit_trail.list_events(limit=20),
        }

    def recover_primary_feed(self) -> Dict[str, Any]:
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        res = feed_manager.recover_primary()
        return {
            **res,
            "audit_verify": audit_trail.verify_chain(),
            "audit_events": audit_trail.list_events(limit=20),
        }

    def get_subscriptions(self) -> Dict[str, Any]:
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        status = feed_manager.status()
        return {
            "ok": True,
            "subscriptions": status["subscriptions"],
            "feeds": status,
        }

    def subscribe_asset(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        return feed_manager.subscribe(
            symbol=symbol,
            exchange=exchange,
            instrument_type=instrument_type or "",
            instrument_key=instrument_key or "",
        )

    def unsubscribe_asset(self, *, symbol: str, exchange: Optional[str] = None) -> Dict[str, Any]:
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        return feed_manager.unsubscribe(symbol=symbol, exchange=exchange)

    def register_live_listener(self):
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        return feed_manager.register_listener()

    def unregister_live_listener(self, listener_queue) -> None:
        feed_manager.unregister_listener(listener_queue)

    def run_preflight(
        self,
        symbols: Optional[List[str]] = None,
        exchange: str = "NSE",
    ) -> Dict[str, Any]:
        sel = self._store.load()
        res = PreflightChecker.run_all(
            trading_broker=sel.get("trading_broker", "upstox"),
            data_connection=sel.get("data_connection", "upstox"),
            symbols=symbols,
            exchange=exchange,
        )
        return {
            **res,
            "kill_switch": kill_switch_controller.status(),
            "live_trading_enabled": is_live_trading_enabled(),
            "audit_verify": audit_trail.verify_chain(),
            "audit_events": audit_trail.list_events(limit=20),
        }

    def set_kill_switch(
        self,
        engaged: bool,
        reason: str = "",
        *,
        cancel_open_orders: bool = True,
        flatten_positions: Optional[bool] = None,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        t_broker = sel.get("trading_broker", "upstox")
        if engaged:
            eff_flatten = (
                bool(risk_limit_manager.load_limits().get("flatten_on_kill_switch", False))
                if flatten_positions is None
                else bool(flatten_positions)
            )
            broker_adapter = None
            try:
                broker_adapter = BrokerRegistry.get(t_broker)
            except Exception:
                pass
            event = kill_switch_controller.engage(
                reason=reason.strip() or "Manual emergency stop triggered from dashboard",
                actor="operator",
                trading_broker=t_broker,
                broker_adapter=broker_adapter,
                cancel_open_orders=bool(cancel_open_orders),
                flatten_positions=eff_flatten,
                oms=oms_manager,
                deployment_manager=deployment_manager,
            )
        else:
            event = kill_switch_controller.reset(
                reason=reason.strip() or "Operator cleared emergency kill switch from dashboard",
                actor="operator",
                trading_broker=t_broker,
            )
        return {
            **self.get_live_status(audit_limit=20),
            "event": event,
        }

    def verify_audit_chain(self, limit: int = 25) -> Dict[str, Any]:
        return {
            "ok": True,
            "verification": audit_trail.verify_chain(),
            "events": audit_trail.list_events(limit=limit),
        }

    # ── Phase 5: Screener, O(N) Backtester, Risk Console & Async Jobs ────

    def get_analytics_metadata(self) -> Dict[str, Any]:
        from core.historical import VALID_TIMEFRAMES

        sel = self._store.load()
        custom_indicators = indicator_registry.list_indicators()
        screens = screen_registry.list_screens()
        strat_specs = strategy_registry.list_strategies()
        timeframes = [
            {"id": k, "label": str(v["label"]), "base": str(v["base"]), "resampled": k != v["base"]}
            for k, v in VALID_TIMEFRAMES.items()
        ]
        return {
            "ok": True,
            "selections": sel,
            "presets": {s["id"]: s["name"] for s in screens},
            "screens": screens,
            "strategies": {s["id"]: s["name"] for s in strat_specs},
            "strategy_specs": strat_specs,
            "custom_indicators": custom_indicators,
            "universes": universe_resolver.list_universes(),
            "timeframes": timeframes,
            "indicator_backends": available_backends(),
            "indicator_backend_diagnostics": backend_diagnostics(),
            "storage": historical_data_manager.storage_info(),
            "file_errors": {
                "indicators": indicator_registry.get_errors(),
                "screens": screen_registry.get_errors(),
                "strategies": strategy_registry.get_errors(),
            },
            "indicators_dir": str(indicator_registry.indicators_dir),
            "screens_dir": str(screen_registry.screens_dir),
            "strategies_dir": str(strategy_registry.strategies_dir),
            "universes_dir": str(nse_universe_sync.universes_dir),
            "default_watchlist": DEFAULT_WATCHLIST,
        }

    def list_nse_universes(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "universes_dir": str(nse_universe_sync.universes_dir),
            "universes": universe_resolver.list_universes(),
        }

    def sync_nse_universes(self, universe_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        summary = nse_universe_sync.sync_all(universe_ids=universe_ids)
        return {
            **summary,
            "universes": universe_resolver.list_universes(),
        }

    def start_live_screener(
        self,
        *,
        symbols: Optional[List[str]] = None,
        basket_id: Optional[str] = None,
        universe: str = "CUSTOM",
        exchange: str = "NSE",
        timeframe: str = "1day",
        screen_id: Optional[str] = None,
        preset: str = "all_metrics",
        rule_def: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        provider: Optional[str] = None,
        backend: str = "builtin",
        poll_interval_sec: float = 2.0,
        closed_bars_only: bool = True,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = (provider or sel.get("data_connection") or "yfinance").strip().lower()
        eff_symbols = symbols
        eff_universe = (universe or "CUSTOM").strip().upper()
        if basket_id:
            b = basket_store.get(basket_id)
            if b and b.get("symbols"):
                eff_symbols = list(b["symbols"])
                eff_universe = "CUSTOM"
        return live_screener_engine.start(
            symbols=eff_symbols,
            universe=eff_universe,
            exchange=exchange,
            timeframe=timeframe,
            screen_id=screen_id or preset or "all_metrics",
            rule_def=rule_def,
            params=params,
            provider=eff_provider,
            backend=backend,
            poll_interval_sec=poll_interval_sec,
            closed_bars_only=closed_bars_only,
        )

    def stop_live_screener(self) -> Dict[str, Any]:
        return live_screener_engine.stop()

    def get_live_screener_status(self) -> Dict[str, Any]:
        return live_screener_engine.status()

    def register_live_screener_listener(self):
        return live_screener_engine.register_listener()

    def unregister_live_screener_listener(self, q) -> None:
        live_screener_engine.unregister_listener(q)

    def verify_indicators(
        self,
        *,
        symbol: Optional[str] = None,
        exchange: str = "NSE",
        timeframe: str = "1day",
    ) -> Dict[str, Any]:
        from indicators.verify import cross_check_backends, verify_golden_indicators

        candles = None
        if symbol and symbol.strip():
            rec = historical_data_manager.get_records(
                symbol=symbol.strip(),
                exchange=exchange,
                timeframe=timeframe,
                view="full",
            )
            candles = rec.get("rows", [])
        golden = verify_golden_indicators()
        parity = cross_check_backends(candles)
        return {
            "ok": bool(golden["ok"]),
            "golden_reference": golden,
            "backend_parity": parity,
        }

    def reload_analytics_plugins(self) -> Dict[str, Any]:
        refresh_backend_cache()
        indicator_registry.refresh_if_changed(force=True)
        screen_registry.refresh_if_changed(force=True)
        strategy_registry.refresh_if_changed(force=True)
        return self.get_analytics_metadata()

    def run_screener(
        self,
        *,
        symbols: Optional[List[str]] = None,
        basket_id: Optional[str] = None,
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
        backend: str = "builtin",
        adjustment_mode: Optional[str] = None,
        max_stale_trading_days: int = 3,
        async_job: bool = False,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = (provider or sel.get("data_connection") or "yfinance").strip().lower()
        target_screen = screen_id or preset or "all_metrics"
        eff_symbols = symbols
        eff_universe = (universe or "CUSTOM").strip().upper()
        if basket_id:
            b = basket_store.get(basket_id)
            if b and b.get("symbols"):
                eff_symbols = list(b["symbols"])
                eff_universe = "CUSTOM"
        meta = {
            "screen_id": target_screen,
            "preset": target_screen,
            "universe": eff_universe,
            "as_of_date": as_of_date or "LATEST",
            "as_of_time": as_of_time,
            "provider": eff_provider,
            "exchange": exchange,
            "exchanges": exchanges,
            "segments": segments,
            "timeframe": ",".join(timeframes) if timeframes else timeframe,
        }

        def _task(progress_cb, cancel_ev):
            return screener_engine.scan(
                symbols=eff_symbols,
                universe=eff_universe,
                exchange=exchange,
                exchanges=exchanges,
                segments=segments,
                timeframe=timeframe,
                timeframes=timeframes,
                lookback_days=lookback_days,
                as_of_date=as_of_date,
                as_of_time=as_of_time,
                screen_id=target_screen,
                rule_def=rule_def,
                params=params,
                provider=eff_provider,
                backend=backend,
                adjustment_mode=adjustment_mode,
                max_stale_trading_days=max_stale_trading_days,
                progress_cb=progress_cb,
                cancel_event=cancel_ev,
            )

        if async_job:
            job = analytics_job_runner.submit("screener", meta, _task)
            return {"ok": True, "async": True, "job": job}

        job = analytics_job_runner.run_sync("screener", meta, _task)
        return {"ok": True, "async": False, "job": job, **(job["result"] or {})}

    def run_sr_validation(
        self,
        *,
        symbols: Optional[List[str]] = None,
        basket_id: Optional[str] = None,
        universe: str = "CUSTOM",
        exchange: str = "NSE",
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        horizons: Optional[List[int]] = None,
        primary_horizon: int = 10,
        htf_confluence: bool = False,
        params: Optional[Dict[str, Any]] = None,
        provider: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run statistical S&R event validation (bounce, rejection, breakout, retest, MFE/MAE & 4 baselines)."""
        from datetime import timedelta

        from core.historical import normalize_timeframe
        from screener.sr_engine import slice_candles_as_of
        from screener.sr_validation import evaluate_sr_validation
        from screener.universes import universe_resolver

        sel = self._store.load()
        eff_provider = (provider or sel.get("data_connection") or "yfinance").strip().lower()
        eff_exch = (exchange or "NSE").strip().upper()
        tf = normalize_timeframe(timeframe or "1day")

        today_ist = datetime.now(tz=IST_TZ).date()
        end_str = (to_date or "").strip() or today_ist.isoformat()
        start_str = (from_date or "").strip() or (today_ist - timedelta(days=540)).isoformat()

        eff_symbols = symbols
        eff_universe = (universe or "CUSTOM").strip().upper()
        if basket_id:
            b = basket_store.get(basket_id)
            if b and b.get("symbols"):
                eff_symbols = list(b["symbols"])
                eff_universe = "CUSTOM"

        if eff_symbols and len(eff_symbols) > 0:
            clean_syms = [str(s).strip().upper() for s in eff_symbols if str(s or "").strip()]
            uni_label = "Custom Symbols"
        elif eff_universe and eff_universe != "CUSTOM":
            bundle = universe_resolver.resolve(
                universe=eff_universe,
                custom_symbols=None,
                exchange=eff_exch,
                timeframe=tf,
            )
            clean_syms = list(bundle.get("symbols") or [])
            uni_label = str(bundle.get("label") or eff_universe)
        else:
            clean_syms = ["RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK"]
            uni_label = "Default Watchlist"

        if not clean_syms:
            raise ValueError("At least one symbol is required for S&R statistical validation.")

        candles_by_symbol: Dict[str, List[Dict[str, Any]]] = {}
        missing_symbols: List[Dict[str, str]] = []
        total_api_calls = 0

        for sym in clean_syms:
            try:
                dl_meta = historical_data_manager.download(
                    symbol=sym,
                    exchange=eff_exch,
                    timeframe=tf,
                    from_date=start_str,
                    to_date=end_str,
                    provider=eff_provider,
                )
                total_api_calls += int(dl_meta.get("api_calls_made", 0))
                rec = historical_data_manager.get_records(
                    symbol=dl_meta["symbol"],
                    exchange=dl_meta["exchange"],
                    timeframe=dl_meta["timeframe"],
                    from_date=start_str,
                    to_date=end_str,
                    view="full",
                )
                rows = slice_candles_as_of(rec.get("rows", []), end_str)
                if len(rows) < 40:
                    missing_symbols.append(
                        {
                            "symbol": dl_meta["symbol"],
                            "reason": f"Insufficient bars ({len(rows)} < 40) between {start_str} and {end_str}.",
                        }
                    )
                    continue
                candles_by_symbol[dl_meta["symbol"]] = rows
            except Exception as exc:
                missing_symbols.append({"symbol": sym, "reason": str(exc)})

        if not candles_by_symbol:
            detail = missing_symbols[0]["reason"] if missing_symbols else "No historical OHLCV bars available."
            raise ValueError(f"S&R validation could not load candles: {detail}")

        eff_horizons = [int(h) for h in (horizons or [5, 10, 20]) if int(h) >= 1][:5]
        if not eff_horizons:
            eff_horizons = [5, 10, 20]

        report = evaluate_sr_validation(
            candles_by_symbol=candles_by_symbol,
            timeframe=tf,
            exchange=eff_exch,
            params=params or {},
            horizons=eff_horizons,
            primary_horizon=int(primary_horizon or eff_horizons[len(eff_horizons) // 2]),
            htf_confluence=bool(htf_confluence),
        )
        report["universe"] = eff_universe
        report["universe_label"] = uni_label
        report["exchange"] = eff_exch
        report["from_date"] = start_str
        report["to_date"] = end_str
        report["provider"] = eff_provider
        report["api_calls_made"] = total_api_calls
        report["missing_symbols"] = missing_symbols
        report["generated_at_ist"] = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        return report

    def run_backtest(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        strategy: str = "ema_crossover",
        params: Optional[Dict[str, Any]] = None,
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        initial_capital: float = 500000.0,
        slippage_bps: Optional[float] = None,
        spread_bps: Optional[float] = None,
        max_volume_participation_pct: Optional[float] = None,
        execution_profile: str = "realistic_nse",
        capital_per_trade: Optional[float] = None,
        max_position_pct: Optional[float] = None,
        fee_bps: float = 0.0,
        stop_loss_pct: float = 5.0,
        take_profit_pct: float = 12.0,
        provider: Optional[str] = None,
        backend: str = "builtin",
        adjustment_mode: Optional[str] = None,
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
        async_job: bool = False,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = (provider or sel.get("data_connection") or "yfinance").strip().lower()
        meta = {
            "symbol": (symbol or "").strip().upper(),
            "exchange": exchange,
            "strategy": strategy,
            "timeframe": timeframe,
            "provider": eff_provider,
            "adjustment_mode": adjustment_mode,
            "execution_profile": execution_profile,
        }

        def _task(progress_cb, cancel_ev):
            return backtest_engine.run(
                symbol=symbol,
                exchange=exchange,
                strategy=strategy,
                params=params,
                timeframe=timeframe,
                from_date=from_date,
                to_date=to_date,
                initial_capital=initial_capital,
                capital_per_trade=capital_per_trade,
                max_position_pct=max_position_pct,
                slippage_bps=slippage_bps,
                spread_bps=spread_bps,
                max_volume_participation_pct=max_volume_participation_pct,
                execution_profile=execution_profile,
                fee_bps=fee_bps,
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                provider=eff_provider,
                backend=backend,
                adjustment_mode=adjustment_mode,
                instrument_type=instrument_type,
                instrument_key=instrument_key,
                progress_cb=progress_cb,
                cancel_event=cancel_ev,
            )

        if async_job:
            job = analytics_job_runner.submit("backtest", meta, _task)
            return {"ok": True, "async": True, "job": job}

        job = analytics_job_runner.run_sync("backtest", meta, _task)
        return {"ok": True, "async": False, "job": job, **(job["result"] or {})}

    def get_analytics_job(self, job_id: str) -> Dict[str, Any]:
        job = analytics_job_runner.get_job(job_id)
        if not job:
            raise ValueError(f"Job '{job_id}' not found.")
        return {"ok": True, "job": job}

    def cancel_analytics_job(self, job_id: str) -> Dict[str, Any]:
        job = analytics_job_runner.cancel_job(job_id)
        return {"ok": True, "job": job}

    def list_analytics_jobs(self, limit: int = 15) -> Dict[str, Any]:
        return {"ok": True, "jobs": analytics_job_runner.list_jobs(limit=limit)}

    def get_risk_status(self) -> Dict[str, Any]:
        sel = self._store.load()
        res = risk_limit_manager.evaluate(trading_broker=sel.get("trading_broker", "upstox"))
        return {
            **res,
            "watchdog": risk_watchdog.status(),
            "live_trading_enabled": is_live_trading_enabled(),
            "telegram": telegram_notifier.get_status(),
        }

    def update_risk_limits(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        risk_limit_manager.save_limits(updates, actor="operator")
        return self.get_risk_status()

    # ── Security, Telegram, OMS Reconciliation & Data History Catalog ─────

    def get_security_status(self) -> Dict[str, Any]:
        return {"ok": True, **security_manager.status(), "vault": config.vault_status()}

    def claim_admin_passcode(
        self,
        passcode: str,
        *,
        bootstrap_code: Optional[str] = None,
        client_key: str = "local",
    ) -> Dict[str, Any]:
        res = security_manager.claim_passcode(
            passcode,
            bootstrap_code=bootstrap_code,
            client_key=client_key,
        )
        self.on_operator_authenticated()
        return res

    def login_admin(self, passcode: str, *, client_key: str = "local") -> Dict[str, Any]:
        res = security_manager.login(passcode, client_key=client_key)
        self.on_operator_authenticated()
        return res

    def on_operator_authenticated(self) -> None:
        """Start deferred broker market-data services once an operator session is authenticated."""
        if self._operator_services_started:
            return
        self._start_operator_market_services(delay_ws_sec=1.0)

    def _start_operator_market_services(self, *, delay_ws_sec: float = 3.0) -> None:
        """Start persisted scanner alert scheduler and intraday WS hub (idempotent)."""
        with self._lock:
            if self._operator_services_started:
                return
            self._operator_services_started = True

        try:
            scanner_alerts_manager._maybe_start_scheduler_if_active()
        except Exception as exc:
            logger.debug("Scanner alert scheduler startup note: %s", exc)

        try:
            corporate_action_scheduler.start()
        except Exception as exc:
            logger.debug("Corporate action scheduler startup note: %s", exc)

        # Defer heavy Nifty 500 instrument/backfill boot slightly so initial page requests
        # complete without CPU or SQLite I/O contention.
        try:
            with self._lock:
                if self._boot_ws_timer is not None:
                    self._boot_ws_timer.cancel()
                timer = threading.Timer(max(0.0, float(delay_ws_sec)), self._maybe_boot_intraday_ws_hub)
                timer.name = "algodesk-intraday-ws-boot"
                timer.daemon = True
                self._boot_ws_timer = timer
            timer.start()
        except Exception as exc:
            logger.debug("Deferred intraday WS hub boot skipped: %s", exc)

    def get_telegram_settings(self) -> Dict[str, Any]:
        return {"ok": True, **telegram_notifier.get_status()}

    def update_telegram_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        telegram_notifier.save_settings(updates)
        return {"ok": True, **telegram_notifier.get_status()}

    def send_telegram_test(self) -> Dict[str, Any]:
        return telegram_notifier.send_test()

    def get_outbound_api_usage(self) -> Dict[str, Any]:
        return api_usage_tracker.get_snapshot()

    def get_asset_data_history(
        self,
        *,
        symbol: Optional[str] = None,
        exchange: Optional[str] = None,
        timeframe: Optional[str] = None,
    ) -> Dict[str, Any]:
        return {
            "ok": True,
            "storage": historical_data_manager.storage_info(),
            "history": historical_data_manager.list_asset_history(
                symbol=symbol,
                exchange=exchange,
                timeframe=timeframe,
            ),
        }

    def start_background_services(self) -> None:
        """Initialize one-time bootstrap secret, startup reconciliation, and headless risk watchdog."""
        try:
            if security_manager.is_auth_enforced():
                security_manager.ensure_bootstrap_code()
        except Exception as exc:
            logger.warning("Bootstrap code initialization note: %s", exc)

        def _periodic_reconcile() -> Dict[str, Any]:
            oms_error: Optional[str] = None
            pos_error: Optional[str] = None
            order_recovery_error: Optional[str] = None
            oms_checked = 0
            try:
                oms_res = deployment_manager.reconcile_orders() or {}
                oms_checked = int(oms_res.get("checked") or 0)
                if oms_res.get("ok") is False or oms_res.get("error"):
                    oms_error = str(oms_res.get("error") or "OMS reconciliation failed")
                manual_req = oms_res.get("manual_intervention_required") or []
                if manual_req:
                    order_recovery_error = (
                        f"{len(manual_req)} ambiguous order(s) require manual operator verification."
                    )
            except Exception as exc:
                logger.warning("Periodic OMS order reconciliation note: %s", exc)
                oms_error = f"OMS reconciliation error: {exc}"
            try:
                pos_res = deployment_manager.reconcile_positions() or {}
                mismatches = pos_res.get("mismatches") or []
                if pos_res.get("ok") is False or pos_res.get("error"):
                    pos_error = str(pos_res.get("error") or "Position reconciliation failed")
                elif mismatches:
                    pos_error = (
                        f"{len(mismatches)} position mismatch(es) detected during periodic reconciliation."
                    )
            except Exception as exc:
                logger.warning("Periodic position reconciliation note: %s", exc)
                pos_error = f"Position reconciliation error: {exc}"

            return {
                "ok": not (oms_error or pos_error or order_recovery_error),
                "checked": oms_checked,
                "oms_error": oms_error,
                "position_error": pos_error,
                "order_recovery_error": order_recovery_error,
            }

        def _resolve_trading_broker() -> tuple[str, Any]:
            bid = str(self._store.load().get("trading_broker") or "upstox").strip().lower()
            return bid, BrokerRegistry.get(bid)

        def _is_watchdog_active() -> bool:
            # Stay in zero-API idle standby unless live trading is explicitly enabled
            # AND there is at least one active live deployment, open live position, or live OMS order.
            return bool(is_live_trading_enabled() and deployment_manager.has_live_trading_activity())

        try:
            risk_watchdog.set_broker_provider(_resolve_trading_broker)
            risk_watchdog.set_active_callback(_is_watchdog_active)
            risk_watchdog.set_reconcile_callback(_periodic_reconcile)
            risk_watchdog.start()
        except Exception as exc:
            logger.warning("RiskWatchdog startup skipped: %s", exc)

        # Best-effort startup reconciliation for any live deployments persisted before restart
        try:
            deployment_manager.reconcile_startup()
        except Exception as exc:
            logger.warning("Startup reconciliation note: %s", exc)

        # Do NOT open broker WebSockets or start scanner alert feeds before an operator logs in
        # whenever authentication is enforced (prevents premature broker handshakes on boot).
        auth_enforced = False
        has_active_session = False
        try:
            auth_enforced = bool(security_manager.is_auth_enforced())
            if auth_enforced:
                has_active_session = int(security_manager.status().get("active_sessions") or 0) > 0
        except Exception as exc:
            logger.debug("Auth status check during background boot note: %s", exc)

        if (not auth_enforced) or has_active_session:
            self._start_operator_market_services(delay_ws_sec=3.0)
        else:
            logger.debug(
                "Broker market-data feeds & scanner alerts deferred until operator signs in."
            )

    def stop_background_services(self) -> None:
        """Cleanly stop headless background threads and broker feeds on server shutdown."""
        with self._lock:
            self._operator_services_started = False
            timer = self._boot_ws_timer
            self._boot_ws_timer = None
        try:
            if timer is not None:
                timer.cancel()
        except Exception:
            pass
        try:
            scanner_alerts_manager.stop_scheduler()
        except Exception:
            pass
        try:
            corporate_action_scheduler.stop()
        except Exception:
            pass
        try:
            from core.intraday_ws_hub import intraday_ws_hub

            intraday_ws_hub.stop()
        except Exception:
            pass
        try:
            feed_manager._broker_ws.stop_all()
        except Exception:
            pass
        try:
            risk_watchdog.stop()
        except Exception:
            pass

    # ── Phase 6: Full Streak Platform (Visual + Python, Portfolio Backtest,
    #    Real Charges, Options Payoff, Technicals, Baskets, Discover, Deploy) ─

    def _default_charges_profile(self, selections: Optional[Dict[str, Any]] = None) -> str:
        sel = selections if isinstance(selections, dict) else self._store.load()
        trading_broker = str(sel.get("trading_broker") or sel.get("trading_connection") or "").strip().lower()
        if trading_broker in {"upstox", "zerodha"}:
            return trading_broker
        return "zerodha"

    def get_streak_meta(self) -> Dict[str, Any]:
        analytics = self.get_analytics_metadata()
        default_charges_profile = self._default_charges_profile(analytics.get("selections"))
        return {
            "ok": True,
            "selections": analytics["selections"],
            "default_charges_profile": default_charges_profile,
            "screens": analytics["screens"],
            "strategy_specs": analytics["strategy_specs"],
            "custom_indicators": analytics["custom_indicators"],
            "universes": analytics["universes"],
            "timeframes": analytics["timeframes"],
            "indicator_backends": analytics["indicator_backends"],
            "charge_presets": list_charge_presets(),
            "allocation_modes": [
                {"id": "fixed_capital", "label": "Fixed Capital / Trade (Max Positions Cap)"},
                {"id": "shared_pool", "label": "Shared Pool + Max Positions + Signal Ranking"},
                {"id": "equal_split", "label": "Equal Capital Split Across Slots"},
                {"id": "risk_based", "label": "Risk-Based Sizing (% Risk / Stop-Loss)"},
            ],
            "signal_rankings": [
                {"id": "momentum", "label": "Momentum (10-Bar ROC)"},
                {"id": "score", "label": "Signal Strength / Score"},
                {"id": "alphabetical", "label": "Alphabetical (Deterministic)"},
            ],
            "visual_operands": SUPPORTED_OPERANDS,
            "visual_operators": SUPPORTED_OPERATORS,
            "visual_rules": visual_rule_store.list_rules(),
            "baskets": basket_store.list_baskets(),
            "discover": list_discover_catalog(),
            "options_templates": list_options_templates(),
            "recent_backtests": portfolio_backtest_engine.list_runs(limit=15),
            "deployments_summary": deployment_manager.list_deployments()["summary"],
        }

    def list_discover(self, category: Optional[str] = None, mode: Optional[str] = None) -> Dict[str, Any]:
        return {"ok": True, "items": list_discover_catalog(category=category, mode=mode)}

    def list_visual_rules(self, kind: Optional[str] = None) -> Dict[str, Any]:
        return {"ok": True, "rules": visual_rule_store.list_rules(kind=kind)}

    def save_visual_rule(self, rule_def: Dict[str, Any]) -> Dict[str, Any]:
        saved = visual_rule_store.save(rule_def)
        return {"ok": True, "rule": saved, "rules": visual_rule_store.list_rules()}

    def delete_visual_rule(self, rule_id: str) -> Dict[str, Any]:
        res = visual_rule_store.delete(rule_id)
        return {**res, "rules": visual_rule_store.list_rules()}

    def export_visual_rule_to_python(self, rule_def: Dict[str, Any], save_to_disk: bool = False) -> Dict[str, Any]:
        import tempfile

        kind = str(rule_def.get("kind") or "strategy").strip().lower()
        if save_to_disk:
            target_dir = screen_registry.screens_dir if kind == "screen" else strategy_registry.strategies_dir
            exported = export_rule_to_python(rule_def, kind=kind, target_dir=target_dir)
            if kind == "screen":
                screen_registry.refresh_if_changed(force=True)
            else:
                strategy_registry.refresh_if_changed(force=True)
            return {"ok": True, "code": exported["code"], "saved_path": exported["path"], "filename": exported["filename"]}

        with tempfile.TemporaryDirectory() as tmp_dir:
            exported = export_rule_to_python(rule_def, kind=kind, target_dir=Path(tmp_dir))
            return {"ok": True, "code": exported["code"], "saved_path": "", "filename": exported["filename"]}

    def list_baskets(self) -> Dict[str, Any]:
        return {"ok": True, "baskets": basket_store.list_baskets()}

    def save_basket(self, basket_def: Dict[str, Any]) -> Dict[str, Any]:
        raw_syms = basket_def.get("symbols") or []
        if isinstance(raw_syms, str):
            raw_syms = [s.strip() for s in raw_syms.replace("\n", ",").split(",") if s.strip()]
        saved = basket_store.save(
            name=str(basket_def.get("name") or ""),
            symbols=list(raw_syms),
            exchange=str(basket_def.get("exchange") or "NSE"),
            description=str(basket_def.get("description") or ""),
            basket_id=basket_def.get("id") or basket_def.get("basket_id"),
        )
        return {"ok": True, "basket": saved, "baskets": basket_store.list_baskets()}

    def delete_basket(self, basket_id: str) -> Dict[str, Any]:
        res = basket_store.delete(basket_id)
        return {**res, "baskets": basket_store.list_baskets()}

    def run_streak_backtest(
        self,
        *,
        mode: str = "portfolio",
        symbols: Optional[List[str]] = None,
        basket_id: Optional[str] = None,
        universe: Optional[str] = None,
        exchange: str = "NSE",
        strategy: str = "ema_crossover",
        rule_def: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        holding_type: Optional[str] = None,
        strategy_cycle: Optional[int] = None,
        side: Optional[str] = None,
        short_intraday_only: bool = True,
        initial_capital: float = 500000.0,
        allocation_mode: str = "shared_pool",
        capital_per_trade: Optional[float] = None,
        max_open_positions: int = 5,
        risk_per_trade_pct: float = 1.5,
        signal_ranking: str = "momentum",
        stop_loss_pct: float = 3.0,
        take_profit_pct: float = 7.0,
        trailing_sl_pct: float = 0.0,
        trail_trigger_pct: float = 0.0,
        trail_step_pct: float = 0.0,
        intraday_square_off_time: Optional[str] = None,
        charges_profile: str = "zerodha",
        segment: Optional[str] = None,
        charges_overrides: Optional[Dict[str, Any]] = None,
        slippage_bps: Optional[float] = None,
        spread_bps: Optional[float] = None,
        max_volume_participation_pct: Optional[float] = None,
        execution_profile: str = "realistic_nse",
        provider: Optional[str] = None,
        backend: str = "builtin",
        adjustment_mode: Optional[str] = None,
        risk_limits: Optional[Dict[str, Any]] = None,
        apply_live_risk_limits: bool = False,
        futures_margin_pct: float = 15.0,
        async_job: bool = False,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = (provider or sel.get("data_connection") or "yfinance").strip().lower()
        meta = {
            "mode": mode,
            "strategy": strategy,
            "allocation_mode": allocation_mode,
            "timeframe": timeframe,
            "provider": eff_provider,
            "charges_profile": charges_profile,
            "execution_profile": execution_profile,
            "adjustment_mode": adjustment_mode,
        }

        def _task(progress_cb, cancel_ev):
            return portfolio_backtest_engine.run(
                mode=mode,
                symbols=symbols,
                basket_id=basket_id,
                universe=universe,
                exchange=exchange,
                strategy=strategy,
                rule_def=rule_def,
                params=params,
                timeframe=timeframe,
                from_date=from_date,
                to_date=to_date,
                start_time=start_time,
                end_time=end_time,
                holding_type=holding_type,
                strategy_cycle=strategy_cycle,
                side=side,
                short_intraday_only=short_intraday_only,
                initial_capital=initial_capital,
                allocation_mode=allocation_mode,
                capital_per_trade=capital_per_trade,
                max_open_positions=max_open_positions,
                risk_per_trade_pct=risk_per_trade_pct,
                signal_ranking=signal_ranking,
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                trailing_sl_pct=trailing_sl_pct,
                trail_trigger_pct=trail_trigger_pct,
                trail_step_pct=trail_step_pct,
                intraday_square_off_time=intraday_square_off_time,
                charges_profile=charges_profile,
                segment=segment,
                charges_overrides=charges_overrides,
                slippage_bps=slippage_bps,
                spread_bps=spread_bps,
                max_volume_participation_pct=max_volume_participation_pct,
                execution_profile=execution_profile,
                risk_limits=risk_limits,
                apply_live_risk_limits=apply_live_risk_limits,
                futures_margin_pct=futures_margin_pct,
                provider=eff_provider,
                backend=backend,
                adjustment_mode=adjustment_mode,
                progress_cb=progress_cb,
                cancel_event=cancel_ev,
            )

        if async_job:
            job = analytics_job_runner.submit("portfolio_backtest", meta, _task)
            return {"ok": True, "async": True, "job": job}

        job = analytics_job_runner.run_sync("portfolio_backtest", meta, _task)
        return {"ok": True, "async": False, "job": job, **(job["result"] or {})}

    def get_optimizable_params(
        self,
        *,
        strategy_mode: str = "python",
        strategy: str = "ema_crossover",
        params: Optional[Dict[str, Any]] = None,
        rule_def: Optional[Dict[str, Any]] = None,
        risk_defaults: Optional[Dict[str, Any]] = None,
        bt_mode: str = "portfolio",
    ) -> Dict[str, Any]:
        spec_dict: Optional[Dict[str, Any]] = None
        if (strategy_mode or "python").lower() == "python":
            try:
                strat_obj = strategy_registry.create(strategy)
                spec_dict = strat_obj.metadata()
            except ValueError:
                spec_dict = None
        tunable = extract_tunable_params(
            strategy_mode=(strategy_mode or "python").lower(),
            strategy_spec=spec_dict,
            current_params=params,
            rule_def=rule_def,
            risk_defaults=risk_defaults,
            bt_mode=bt_mode,
        )
        return {"ok": True, "params": tunable}

    def run_streak_backtest_optimize(
        self,
        *,
        mode: str = "portfolio",
        symbols: Optional[List[str]] = None,
        basket_id: Optional[str] = None,
        universe: Optional[str] = None,
        oos_symbols: Optional[List[str]] = None,
        oos_basket_id: Optional[str] = None,
        oos_universe: Optional[str] = None,
        exchange: str = "NSE",
        strategy: str = "ema_crossover",
        rule_def: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        holding_type: Optional[str] = None,
        strategy_cycle: Optional[int] = None,
        side: Optional[str] = None,
        short_intraday_only: bool = True,
        initial_capital: float = 500000.0,
        allocation_mode: str = "shared_pool",
        capital_per_trade: Optional[float] = None,
        max_open_positions: int = 5,
        risk_per_trade_pct: float = 1.5,
        signal_ranking: str = "momentum",
        stop_loss_pct: float = 3.0,
        take_profit_pct: float = 7.0,
        trailing_sl_pct: float = 0.0,
        trail_trigger_pct: float = 0.0,
        trail_step_pct: float = 0.0,
        intraday_square_off_time: Optional[str] = None,
        charges_profile: str = "zerodha",
        segment: Optional[str] = None,
        charges_overrides: Optional[Dict[str, Any]] = None,
        slippage_bps: Optional[float] = None,
        spread_bps: Optional[float] = None,
        max_volume_participation_pct: Optional[float] = None,
        execution_profile: str = "realistic_nse",
        provider: Optional[str] = None,
        backend: str = "builtin",
        adjustment_mode: Optional[str] = None,
        param_space: Optional[List[Dict[str, Any]]] = None,
        search_method: str = "grid",
        max_trials: int = 120,
        seed: int = 42,
        validation_mode: str = "date_split",
        train_ratio: float = 0.70,
        wf_folds: int = 4,
        wf_mode: str = "rolling",
        objective: str = "calmar",
        min_trades: int = 5,
        max_drawdown_cap: Optional[float] = None,
        top_k_oos: int = 8,
        async_job: bool = True,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = (provider or sel.get("data_connection") or "yfinance").strip().lower()
        meta = {
            "mode": mode,
            "strategy": strategy,
            "timeframe": timeframe,
            "validation_mode": validation_mode,
            "search_method": search_method,
            "objective": objective,
            "provider": eff_provider,
            "execution_profile": execution_profile,
        }

        def _task(progress_cb, cancel_ev):
            return backtest_optimizer.run(
                mode=mode,
                symbols=symbols,
                basket_id=basket_id,
                universe=universe,
                oos_symbols=oos_symbols,
                oos_basket_id=oos_basket_id,
                oos_universe=oos_universe,
                exchange=exchange,
                strategy=strategy,
                rule_def=rule_def,
                params=params,
                timeframe=timeframe,
                from_date=from_date,
                to_date=to_date,
                start_time=start_time,
                end_time=end_time,
                holding_type=holding_type,
                strategy_cycle=strategy_cycle,
                side=side,
                short_intraday_only=short_intraday_only,
                initial_capital=initial_capital,
                allocation_mode=allocation_mode,
                capital_per_trade=capital_per_trade,
                max_open_positions=max_open_positions,
                risk_per_trade_pct=risk_per_trade_pct,
                signal_ranking=signal_ranking,
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                trailing_sl_pct=trailing_sl_pct,
                trail_trigger_pct=trail_trigger_pct,
                trail_step_pct=trail_step_pct,
                intraday_square_off_time=intraday_square_off_time,
                charges_profile=charges_profile,
                segment=segment,
                charges_overrides=charges_overrides,
                slippage_bps=slippage_bps,
                spread_bps=spread_bps,
                max_volume_participation_pct=max_volume_participation_pct,
                execution_profile=execution_profile,
                provider=eff_provider,
                backend=backend,
                adjustment_mode=adjustment_mode,
                param_space=param_space or [],
                search_method=search_method,
                max_trials=max_trials,
                seed=seed,
                validation_mode=validation_mode,
                train_ratio=train_ratio,
                wf_folds=wf_folds,
                wf_mode=wf_mode,
                objective=objective,
                min_trades=min_trades,
                max_drawdown_cap=max_drawdown_cap,
                top_k_oos=top_k_oos,
                progress_cb=progress_cb,
                cancel_event=cancel_ev,
            )

        if async_job:
            job = analytics_job_runner.submit("backtest_optimize", meta, _task)
            return {"ok": True, "async": True, "job": job}

        job = analytics_job_runner.run_sync("backtest_optimize", meta, _task)
        return {"ok": True, "async": False, "job": job, **(job["result"] or {})}

    def run_monte_carlo_stress(
        self,
        *,
        trades: List[Dict[str, Any]],
        initial_capital: float = 500000.0,
        simulations: int = 500,
        mode: str = "shuffle",
        skip_trade_pct: float = 5.0,
        extra_slippage_bps: float = 2.0,
        seed: int = 42,
    ) -> Dict[str, Any]:
        return run_monte_carlo_stress_test(
            trades=trades,
            initial_capital=initial_capital,
            simulations=simulations,
            mode=mode,
            skip_trade_pct=skip_trade_pct,
            extra_slippage_bps=extra_slippage_bps,
            seed=seed,
        )

    def list_backtest_runs(self, limit: int = 20) -> Dict[str, Any]:
        return {"ok": True, "runs": portfolio_backtest_engine.list_runs(limit=limit)}

    def export_backtest_ohlcv_csv(self, run_id: str, symbol: Optional[str] = None) -> tuple[str, str]:
        return portfolio_backtest_engine.export_ohlcv_csv(run_id=run_id, symbol=symbol)

    def get_backtest_chart_series(
        self,
        run_id: str,
        symbol: Optional[str] = None,
        max_bars: int = 3000,
    ) -> Dict[str, Any]:
        return portfolio_backtest_engine.get_chart_series(
            run_id=run_id,
            symbol=symbol,
            max_bars=max_bars,
        )

    def validate_formula_expr(self, expression: str, *, expect_boolean: bool = False) -> Dict[str, Any]:
        from rules.formula import validate_formula

        return validate_formula(expression, expect_boolean=expect_boolean)

    def analyze_technicals(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        provider: Optional[str] = None,
        backend: str = "builtin",
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = (provider or sel.get("data_connection") or "yfinance").strip().lower()
        return technicals_analyzer.analyze(
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            provider=eff_provider,
            backend=backend,
        )

    def get_options_chain(
        self,
        *,
        underlying: str = "NIFTY",
        expiry: Optional[str] = None,
        broker_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Fetch live option chain from active connected broker (Upstox `/v2/option/chain` or
        Zerodha Kite NFO/BFO quotes + instrument master). Falls back cleanly to instrument-master
        metadata + `theoretical_bsm_fallback` label when no live broker is authenticated.
        """
        u = (underlying or "NIFTY").strip().upper()
        exch = "BFO" if u in {"SENSEX", "BANKEX"} else "NFO"
        expiries = instrument_index.get_option_expiries(u, exchange=exch)
        target_exp = str(expiry)[:10] if expiry else (expiries[0] if expiries else None)
        lot_meta = resolve_option_lot_size(u, expiry=target_exp, exchange=exch)

        sel = self._store.load()
        preferred = (broker_id or sel.get("broker_connection") or sel.get("data_connection") or "").strip().lower()
        candidates = [b for b in [preferred, "upstox", "zerodha"] if b in {"upstox", "zerodha"}]
        seen: set[str] = set()
        ordered_brokers = [b for b in candidates if not (b in seen or seen.add(b))]

        for bid in ordered_brokers:
            if not BrokerRegistry.has(bid):
                continue
            adapter = BrokerRegistry.get(bid)
            if bid == "upstox" and hasattr(adapter, "get_option_chain") and target_exp:
                ikey = UNDERLYING_UPSTOX_INDEX_KEY.get(u)
                if ikey:
                    rows = adapter.get_option_chain(ikey, target_exp)
                    if rows:
                        spot_val = next((r["underlying_spot"] for r in rows if float(r.get("underlying_spot") or 0) > 0), None)
                        for r in rows:
                            for opt_k in ("CE", "PE"):
                                if isinstance(r.get(opt_k), dict):
                                    r[opt_k]["lot_size"] = lot_meta["lot_size"]
                        return {
                            "ok": True,
                            "underlying": u,
                            "exchange": exch,
                            "expiry": target_exp,
                            "expiries": expiries or [target_exp],
                            "spot": round(float(spot_val), 2) if spot_val else None,
                            "lot_size": lot_meta["lot_size"],
                            "lot_size_source": lot_meta["lot_size_source"],
                            "strike_step": lot_meta["strike_step"],
                            "pricing_source": "live_chain",
                            "broker": "upstox",
                            "chain": rows,
                        }
            elif bid == "zerodha" and hasattr(adapter, "fetch_option_quotes") and target_exp:
                contracts = instrument_index.get_option_chain_contracts(u, expiry=target_exp, exchange=exch, broker_id="zerodha")
                if contracts:
                    syms = [c["trading_symbol"] for c in contracts if c.get("trading_symbol")]
                    quotes = adapter.fetch_option_quotes(syms, exchange=exch)
                    if quotes:
                        by_strike: Dict[float, Dict[str, Any]] = {}
                        for c in contracts:
                            st = float(c.get("strike") or 0.0)
                            opt_t = str(c.get("instrument_type") or "").upper()
                            tsym = str(c.get("trading_symbol") or "").upper()
                            q = quotes.get(tsym)
                            if st <= 0 or opt_t not in {"CE", "PE"} or not q:
                                continue
                            entry = by_strike.setdefault(st, {"strike": st, "expiry": target_exp, "CE": None, "PE": None})
                            entry[opt_t] = {
                                "instrument_key": str(c.get("instrument_key") or ""),
                                "trading_symbol": tsym,
                                "lot_size": int(c.get("lot_size") or lot_meta["lot_size"]),
                                "ltp": q["ltp"],
                                "bid": q["bid"],
                                "ask": q["ask"],
                                "oi": q["oi"],
                                "volume": q["volume"],
                                "iv_pct": None,
                            }
                        rows = [by_strike[k] for k in sorted(by_strike.keys())]
                        if rows:
                            return {
                                "ok": True,
                                "underlying": u,
                                "exchange": exch,
                                "expiry": target_exp,
                                "expiries": expiries or [target_exp],
                                "spot": None,
                                "lot_size": lot_meta["lot_size"],
                                "lot_size_source": lot_meta["lot_size_source"],
                                "strike_step": lot_meta["strike_step"],
                                "pricing_source": "live_chain",
                                "broker": "zerodha",
                                "chain": rows,
                            }

        return {
            "ok": True,
            "underlying": u,
            "exchange": exch,
            "expiry": target_exp,
            "expiries": expiries,
            "spot": None,
            "lot_size": lot_meta["lot_size"],
            "lot_size_source": lot_meta["lot_size_source"],
            "strike_step": lot_meta["strike_step"],
            "pricing_source": "theoretical_bsm_fallback",
            "broker": None,
            "chain": [],
            "message": "No authenticated broker option-chain feed available; using forward-adjusted BSM fallback.",
        }

    def calculate_options_margin(
        self,
        *,
        legs: List[Dict[str, Any]],
        underlying: str = "NIFTY",
        expiry: Optional[str] = None,
        product: str = "NRML",
        broker_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Compute live SPAN + Exposure margin via connected broker API (Upstox / Zerodha)."""
        u = (underlying or "NIFTY").strip().upper()
        exch = "BFO" if u in {"SENSEX", "BANKEX"} else "NFO"
        lot_meta = resolve_option_lot_size(u, expiry=expiry, exchange=exch)
        sel = self._store.load()
        preferred = (broker_id or sel.get("broker_connection") or "").strip().lower()
        candidates = [b for b in [preferred, "upstox", "zerodha"] if b in {"upstox", "zerodha"}]
        seen: set[str] = set()
        ordered_brokers = [b for b in candidates if not (b in seen or seen.add(b))]

        contracts = (
            instrument_index.get_option_chain_contracts(u, expiry=expiry, exchange=exch)
            if expiry
            else []
        )
        by_key = {
            (round(float(c.get("strike") or 0.0), 2), str(c.get("instrument_type") or "").upper(), str(c.get("broker_id") or "").lower()): c
            for c in contracts
        }

        for bid in ordered_brokers:
            if not BrokerRegistry.has(bid):
                continue
            adapter = BrokerRegistry.get(bid)
            if not hasattr(adapter, "calculate_margin"):
                continue
            orders: List[Dict[str, Any]] = []
            for lg in legs or []:
                qty = max(1, int(lg.get("lots") or 1)) * max(1, int(lg.get("lot_size") or lot_meta["lot_size"]))
                side = str(lg.get("side") or "BUY").strip().upper()
                strike = round(float(lg.get("strike") or 0.0), 2)
                opt_t = str(lg.get("option_type") or "CE").strip().upper()
                c_match = by_key.get((strike, opt_t, bid))
                if bid == "upstox":
                    ikey = str(lg.get("instrument_key") or (c_match.get("instrument_key") if c_match else "") or "").strip()
                    if ikey:
                        orders.append(
                            {
                                "instrument_key": ikey,
                                "quantity": qty,
                                "transaction_type": side,
                                "product": "I" if str(product).upper() == "MIS" else "D",
                            }
                        )
                elif bid == "zerodha":
                    tsym = str(lg.get("trading_symbol") or (c_match.get("trading_symbol") if c_match else "") or "").strip().upper()
                    if tsym:
                        orders.append(
                            {
                                "exchange": exch,
                                "tradingsymbol": tsym,
                                "transaction_type": side,
                                "variety": "regular",
                                "product": product or "NRML",
                                "order_type": "MARKET",
                                "quantity": qty,
                                "price": float(lg.get("premium") or 0.0),
                            }
                        )
            if len(orders) == len(legs) and orders:
                res = adapter.calculate_margin(orders)
                if isinstance(res, dict) and float(res.get("total_margin") or 0.0) > 0:
                    return {"ok": True, "margin_source": "broker_span_api", **res}

        return {
            "ok": True,
            "margin_source": "estimated_heuristic",
            "broker": None,
            "total_margin": None,
            "span_margin": None,
            "exposure_margin": None,
            "warning": "No authenticated broker SPAN/Exposure margin API available for these legs; using heuristic estimate.",
        }

    def build_options_template(
        self,
        *,
        template_id: str,
        spot: float,
        step: Optional[float] = None,
        lot_size: Optional[int] = None,
        dte_days: float = 7.0,
        iv_pct: float = 16.0,
        underlying: str = "NIFTY",
        expiry: Optional[str] = None,
        use_live_chain: bool = False,
        live_chain: Optional[List[Dict[str, Any]]] = None,
        dividend_yield_pct: Optional[float] = None,
        forward_price: Optional[float] = None,
        charges_profile: str = "zerodha",
    ) -> Dict[str, Any]:
        eff_chain = live_chain
        eff_spot = float(spot)
        chain_meta: Optional[Dict[str, Any]] = None
        if use_live_chain and eff_chain is None:
            chain_meta = self.get_options_chain(underlying=underlying, expiry=expiry)
            if chain_meta.get("chain"):
                eff_chain = chain_meta["chain"]
                if chain_meta.get("spot"):
                    eff_spot = float(chain_meta["spot"])
            if not expiry and chain_meta.get("expiry"):
                expiry = chain_meta["expiry"]

        legs = build_template_legs(
            template_id=template_id,
            spot=eff_spot,
            step=step,
            lot_size=lot_size,
            dte_days=dte_days,
            iv_pct=iv_pct,
            underlying=underlying,
            expiry=expiry,
            live_chain=eff_chain,
            dividend_yield_pct=dividend_yield_pct,
            forward_price=forward_price,
        )
        margin_res = self.calculate_options_margin(legs=legs, underlying=underlying, expiry=expiry)
        broker_margin = margin_res if margin_res.get("margin_source") == "broker_span_api" else None
        analysis = analyze_options_strategy(
            spot=eff_spot,
            legs=legs,
            dte_days=dte_days,
            underlying=underlying,
            expiry=expiry,
            dividend_yield_pct=dividend_yield_pct,
            forward_price=forward_price,
            broker_margin=broker_margin,
            charges_profile=charges_profile,
        )
        return {
            "ok": True,
            "template_id": template_id,
            "underlying": underlying.upper(),
            "expiry": expiry,
            "spot": eff_spot,
            "legs": legs,
            "analysis": analysis,
            "chain_meta": chain_meta,
        }

    def analyze_options(
        self,
        *,
        spot: float,
        legs: List[Dict[str, Any]],
        dte_days: float = 7.0,
        underlying: str = "NIFTY",
        expiry: Optional[str] = None,
        risk_free_rate: Optional[float] = None,
        dividend_yield_pct: Optional[float] = None,
        forward_price: Optional[float] = None,
        use_broker_margin: bool = True,
        charges_profile: str = "zerodha",
        charges_overrides: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        eff_rf = config.RISK_FREE_RATE if risk_free_rate is None else float(risk_free_rate)
        broker_margin = None
        if use_broker_margin:
            margin_res = self.calculate_options_margin(legs=legs, underlying=underlying, expiry=expiry)
            if margin_res.get("margin_source") == "broker_span_api":
                broker_margin = margin_res
        return analyze_options_strategy(
            spot=spot,
            legs=legs,
            dte_days=dte_days,
            underlying=underlying,
            expiry=expiry,
            risk_free_rate=eff_rf,
            dividend_yield_pct=dividend_yield_pct,
            forward_price=forward_price,
            broker_margin=broker_margin,
            charges_profile=charges_profile,
            charges_overrides=charges_overrides,
        )

    def preview_charges(
        self,
        *,
        entry_price: float,
        exit_price: float,
        quantity: int,
        profile: str = "zerodha",
        segment: str = "equity_intraday",
        exchange: str = "NSE",
        direction: str = "LONG",
        overrides: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        cfg = charges_engine.resolve_config(
            profile=profile,
            segment=segment,
            exchange=exchange,
            overrides=overrides,
        )
        return {
            "ok": True,
            "config": cfg.to_dict(),
            **charges_engine.calculate_round_trip(
                entry_price=entry_price,
                exit_price=exit_price,
                quantity=quantity,
                cfg=cfg,
                direction=direction,
            ),
        }

    def list_deployments(
        self,
        *,
        orders_limit: int = 200,
        orders_offset: int = 0,
        trades_limit: int = 200,
        trades_offset: int = 0,
    ) -> Dict[str, Any]:
        data = deployment_manager.list_deployments(
            orders_limit=orders_limit,
            orders_offset=orders_offset,
            trades_limit=trades_limit,
            trades_offset=trades_offset,
        )
        return {
            **data,
            "live_trading_enabled": is_live_trading_enabled(),
            "oms_orders": data.get("orders") if isinstance(data.get("orders"), list) else oms_manager.list_orders(limit=orders_limit, offset=orders_offset),
        }

    def start_deployment(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = (payload.get("provider") or sel.get("data_connection") or "yfinance").strip().lower()
        eff_exchange = str(payload.get("exchange") or "NSE").strip().upper()
        eff_tf = str(payload.get("timeframe") or "1day").strip().lower()

        raw_symbols = payload.get("symbols") if isinstance(payload.get("symbols"), list) else []
        clean_symbols = [str(s).strip().upper() for s in raw_symbols if str(s).strip()]
        basket_id = str(payload.get("basket_id") or "").strip()
        universe_id = str(payload.get("universe") or "").strip().upper()

        if basket_id and not clean_symbols:
            b = basket_store.get(basket_id)
            if not b or not b.get("symbols"):
                raise ValueError(f"Basket '{basket_id}' not found or has no symbols.")
            clean_symbols = [str(s).strip().upper() for s in b["symbols"] if str(s).strip()]
        elif universe_id and universe_id != "CUSTOM" and not clean_symbols:
            bundle = universe_resolver.resolve(
                universe=universe_id,
                custom_symbols=None,
                exchange=eff_exchange,
                timeframe=eff_tf,
            )
            clean_symbols = list(bundle.get("symbols") or [])
            if not clean_symbols:
                raise ValueError(f"No symbols resolved for universe '{universe_id}'.")

        raw_cpt = payload.get("capital_per_trade")
        eff_cpt = None if raw_cpt in (None, "") else float(raw_cpt)
        raw_sq = payload.get("intraday_square_off_time")
        eff_sq = str(raw_sq).strip() if raw_sq not in (None, "") else None
        return deployment_manager.deploy(
            name=payload.get("name"),
            exec_mode=str(payload.get("exec_mode") or "paper"),
            strategy_id=str(payload.get("strategy_id") or payload.get("strategy") or "ema_crossover"),
            rule_def=payload.get("rule_def") if isinstance(payload.get("rule_def"), dict) else None,
            params=payload.get("params") if isinstance(payload.get("params"), dict) else None,
            symbols=clean_symbols if clean_symbols else None,
            exchange=eff_exchange,
            timeframe=eff_tf,
            initial_capital=float(payload.get("initial_capital") or 500000.0),
            allocation_mode=str(payload.get("allocation_mode") or "shared_pool"),
            capital_per_trade=eff_cpt,
            max_open_positions=int(payload.get("max_open_positions") or 5),
            risk_per_trade_pct=float(payload.get("risk_per_trade_pct") or 1.5),
            stop_loss_pct=3.0 if payload.get("stop_loss_pct") in (None, "") else float(payload.get("stop_loss_pct")),
            take_profit_pct=7.0 if payload.get("take_profit_pct") in (None, "") else float(payload.get("take_profit_pct")),
            trailing_sl_pct=0.0 if payload.get("trailing_sl_pct") in (None, "") else float(payload.get("trailing_sl_pct")),
            trail_trigger_pct=0.0 if payload.get("trail_trigger_pct") in (None, "") else float(payload.get("trail_trigger_pct")),
            trail_step_pct=0.0 if payload.get("trail_step_pct") in (None, "") else float(payload.get("trail_step_pct")),
            intraday_square_off_time=eff_sq,
            short_intraday_only=True if payload.get("short_intraday_only") is None else bool(payload.get("short_intraday_only")),
            charges_profile=str(payload.get("charges_profile") or "zerodha"),
            segment=str(payload.get("segment") or "equity_intraday"),
            charges_overrides=payload.get("charges_overrides") if isinstance(payload.get("charges_overrides"), dict) else None,
            product=str(payload.get("product") or "MIS"),
            side=str(payload.get("side") or "BUY"),
            evaluation_mode=str(payload.get("evaluation_mode") or "completed_bar"),
            provider=eff_provider,
            poll_interval_sec=float(payload.get("poll_interval_sec") or 2.0),
            backtest_run_id=payload.get("backtest_run_id"),
            indicator_backend=payload.get("indicator_backend") or payload.get("backend"),
            backtest_indicator_backend=payload.get("backtest_indicator_backend"),
            enforce_min_warmup=True if payload.get("enforce_min_warmup") is None else bool(payload.get("enforce_min_warmup")),
        )

    def reconcile_deployments(self, deployment_id: Optional[str] = None) -> Dict[str, Any]:
        return deployment_manager.reconcile_orders(deployment_id=deployment_id)

    def reconcile_protective_stops(
        self,
        *,
        deployment_id: Optional[str] = None,
        auto_place_missing_stops: bool = True,
        auto_square_off_unprotected: bool = False,
    ) -> Dict[str, Any]:
        return deployment_manager.reconcile_protective_stops_on_startup(
            deployment_id=deployment_id,
            auto_place_missing_stop=auto_place_missing_stops,
            auto_squareoff_unprotected=auto_square_off_unprotected,
        )

    def get_paper_drift_report(
        self,
        *,
        deployment_id: Optional[str] = None,
        date_ist: Optional[str] = None,
    ) -> Dict[str, Any]:
        return deployment_manager.generate_paper_drift_report(
            deployment_id=deployment_id,
            date_ist=date_ist,
        )

    def list_oms_orders(
        self,
        deployment_id: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        eff_limit = max(1, min(1000, int(limit)))
        eff_offset = max(0, int(offset))
        total_count = oms_manager.count_orders(deployment_id=deployment_id)
        orders = oms_manager.list_orders(deployment_id=deployment_id, limit=eff_limit, offset=eff_offset)
        return {
            "ok": True,
            "orders": orders,
            "total_count": total_count,
            "limit": eff_limit,
            "offset": eff_offset,
            "truncated": (eff_offset + len(orders)) < total_count,
        }

    def list_oms_events(
        self,
        client_order_id: Optional[str] = None,
        limit: int = 200,
    ) -> Dict[str, Any]:
        return {
            "ok": True,
            "events": oms_manager.list_order_events(client_order_id=client_order_id, limit=limit),
        }

    def resolve_manual_oms_order(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        cid = str(payload.get("client_order_id") or "").strip()
        final_status = str(payload.get("final_status") or "").strip().upper()
        if not cid or not final_status:
            raise ValueError("client_order_id and final_status are required.")
        rec = oms_manager.resolve_manual_order(
            cid,
            final_status=final_status,
            filled_qty=int(payload["filled_qty"]) if payload.get("filled_qty") is not None else None,
            average_price=float(payload["average_price"]) if payload.get("average_price") is not None else None,
            broker_order_id=str(payload.get("broker_order_id") or "").strip() or None,
            note=str(payload.get("note") or ""),
            actor="operator",
        )
        return {"ok": True, "order": rec}

    def cancel_oms_order(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        cid = str(payload.get("client_order_id") or "").strip() or None
        bid = str(payload.get("broker_order_id") or "").strip() or None
        reason = str(payload.get("reason") or "operator_cancel").strip() or "operator_cancel"
        if not cid and not bid:
            raise ValueError("client_order_id or broker_order_id is required.")
        return deployment_manager.cancel_order(
            client_order_id=cid,
            broker_order_id=bid,
            reason=reason,
            actor="operator",
        )

    def cancel_all_oms_orders(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        body = payload if isinstance(payload, dict) else {}
        return deployment_manager.cancel_all_orders(
            deployment_id=str(body.get("deployment_id") or "").strip() or None,
            tenant_id=str(body.get("tenant_id") or "").strip() or None,
            broker_id=str(body.get("broker_id") or body.get("broker") or "").strip() or None,
            symbol=str(body.get("symbol") or "").strip() or None,
            side=str(body.get("side") or "").strip() or None,
            reason=str(body.get("reason") or "operator_cancel_all").strip() or "operator_cancel_all",
            actor="operator",
            include_untracked_broker_orders=bool(body.get("include_untracked_broker_orders", True)),
        )

    # ── Market Depth (L5 / L30), Data Quality, Universe Snapshots, Backups ─

    def get_market_depth(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        levels: int = 5,
        broker_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_sym = (symbol or "").strip().upper()
        if not clean_sym:
            raise ValueError("symbol is required.")
        sel = self._store.load()
        eff_broker = (broker_id or sel.get("data_connection") or sel.get("trading_broker") or "upstox").strip().lower()
        return feed_manager.get_market_depth(
            clean_sym,
            exchange=exchange,
            levels=int(levels or 5),
            broker_id=eff_broker,
        )

    def set_market_depth_mode(
        self,
        *,
        levels: int = 5,
        broker_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_broker = (broker_id or sel.get("data_connection") or "upstox").strip().lower()
        return feed_manager.set_depth_levels(int(levels or 5), broker_id=eff_broker)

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
        return historical_data_manager.get_data_quality(
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            from_date=from_date,
            to_date=to_date,
            provider=provider,
            adjustment_mode=adjustment_mode,
        )

    def get_corporate_actions(
        self,
        *,
        symbol: Optional[str] = None,
        exchange: str = "NSE",
    ) -> Dict[str, Any]:
        clean_exch = (exchange or "NSE").strip().upper()
        if symbol and symbol.strip():
            clean_sym = symbol.strip().upper()
            actions = historical_data_manager.list_corporate_actions(clean_sym, clean_exch)
            sync_status = historical_data_manager.get_corporate_action_sync_status(clean_sym, clean_exch)
            return {
                "ok": True,
                "symbol": clean_sym,
                "exchange": clean_exch,
                "actions": actions,
                "count": len(actions),
                "sync_status": sync_status,
                "scheduler": corporate_action_scheduler.status(),
            }
        return {
            "ok": True,
            "exchange": clean_exch,
            "cached_symbols": historical_data_manager.list_cached_symbols(exchange=clean_exch),
            "scheduler": corporate_action_scheduler.status(),
        }

    def sync_corporate_actions(
        self,
        *,
        symbol: Optional[str] = None,
        symbols: Optional[List[str]] = None,
        exchange: str = "NSE",
        force: bool = True,
    ) -> Dict[str, Any]:
        clean_exch = (exchange or "NSE").strip().upper()
        if symbol and symbol.strip() and not symbols:
            res = historical_data_manager.sync_corporate_actions_detailed(
                symbol.strip().upper(),
                clean_exch,
                force=bool(force),
            )
            return {
                **res,
                "actions": historical_data_manager.list_corporate_actions(symbol.strip().upper(), clean_exch),
                "scheduler": corporate_action_scheduler.status(),
            }
        return {
            **corporate_action_scheduler.sync_now(
                hist_manager=historical_data_manager,
                symbols=symbols,
                exchange=clean_exch,
                force=bool(force),
            ),
            "scheduler": corporate_action_scheduler.status(),
        }

    def record_corporate_action(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        ex_date: str,
        action_type: str,
        ratio: Optional[float] = None,
        adjustment_factor: Optional[float] = None,
        dividend_amount: float = 0.0,
        purpose: str = "",
        source: str = "manual",
    ) -> Dict[str, Any]:
        eff_ratio = float(ratio) if ratio is not None else 1.0
        if ratio is None and adjustment_factor is not None:
            af = float(adjustment_factor)
            if af <= 0:
                raise ValueError("adjustment_factor must be > 0.")
            eff_ratio = round(1.0 / af, 6)
        res = historical_data_manager.record_corporate_action(
            symbol=symbol,
            exchange=exchange,
            ex_date=ex_date,
            action_type=action_type,
            ratio=eff_ratio,
            adjustment_factor=adjustment_factor,
            dividend_amount=float(dividend_amount or 0.0),
            purpose=purpose or "",
            source=source or "manual",
            invalidate_cache=True,
        )
        return {
            **res,
            "actions": historical_data_manager.list_corporate_actions(symbol, exchange),
        }

    def list_universe_snapshots(self, universe_id: Optional[str] = None) -> Dict[str, Any]:
        return {
            "ok": True,
            "snapshots": universe_resolver.list_universe_snapshots(universe_id=universe_id),
        }

    def save_universe_snapshot(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        syms = payload.get("symbols") or []
        if isinstance(syms, str):
            syms = [s.strip() for s in syms.replace("\n", ",").split(",") if s.strip()]
        delisted = payload.get("delisted_symbols") or []
        if isinstance(delisted, str):
            delisted = [s.strip() for s in delisted.replace("\n", ",").split(",") if s.strip()]
        return universe_resolver.save_universe_snapshot(
            universe_id=str(payload.get("universe_id") or ""),
            effective_date=str(payload.get("effective_date") or ""),
            symbols=list(syms),
            delisted_symbols=list(delisted),
            source=str(payload.get("source") or "manual"),
            notes=str(payload.get("notes") or ""),
        )

    def sync_universe_history(self, indices: Optional[List[str]] = None) -> Dict[str, Any]:
        return universe_resolver.sync_historical_snapshots_from_niftyhistory(indices=indices)

    def create_db_backup(self, *, label: str = "", include: Optional[List[str]] = None) -> Dict[str, Any]:
        from core.backup import backup_manager

        return backup_manager.create_backup(label=label, include=include)

    def list_db_backups(self) -> Dict[str, Any]:
        from core.backup import backup_manager

        return {"ok": True, "backups": backup_manager.list_backups()}

    def restore_db_backup(self, *, snapshot_id: str, targets: Optional[List[str]] = None) -> Dict[str, Any]:
        from core.backup import backup_manager

        return backup_manager.restore_backup(snapshot_id=snapshot_id, targets=targets)

    def control_deployment(
        self,
        deployment_id: str,
        action: str,
        *,
        pause_mode: Optional[str] = None,
        flatten_on_pause: bool = False,
        transfer_to_broker_stops: bool = False,
    ) -> Dict[str, Any]:
        return deployment_manager.control(
            deployment_id,
            action,
            pause_mode=pause_mode,
            flatten_on_pause=bool(flatten_on_pause),
            transfer_to_broker_stops=bool(transfer_to_broker_stops),
        )

    def resolve_deployment_alert(self, alert_id: str, action: str) -> Dict[str, Any]:
        return deployment_manager.resolve_alert(alert_id, action)

    def register_deployments_listener(self):
        return deployment_manager.register_listener()

    def unregister_deployments_listener(self, q) -> None:
        deployment_manager.unregister_listener(q)

    # ── Python Plugin Source Viewer / Safe Writer ────────────────────────

    def get_python_plugin_source(self, kind: str, plugin_id: str) -> Dict[str, Any]:
        clean_kind = (kind or "screen").strip().lower()
        if clean_kind not in {"screen", "strategy", "indicator"}:
            raise ValueError("kind must be 'screen', 'strategy', or 'indicator'.")
        allowed_dirs = {
            screen_registry.screens_dir.resolve(),
            strategy_registry.strategies_dir.resolve(),
            indicator_registry.indicators_dir.resolve(),
        }
        if clean_kind == "indicator":
            indicator_registry.refresh_if_changed(force=False)
            try:
                plugin_obj = indicator_registry.get(plugin_id)
            except (KeyError, ValueError):
                plugin_obj = None
            src_path = indicator_registry.get_source_path(plugin_id)
            contract_status = indicator_registry.get_contract_status(plugin_id)
        elif clean_kind == "screen":
            screen_registry.refresh_if_changed(force=False)
            try:
                plugin_obj = screen_registry.get(plugin_id)
            except (KeyError, ValueError):
                plugin_obj = None
            src_path = screen_registry.get_source_path(plugin_id)
            contract_status = screen_registry.get_contract_status(plugin_id)
        else:
            strategy_registry.refresh_if_changed(force=False)
            try:
                plugin_obj = strategy_registry.create(plugin_id)
            except (KeyError, ValueError):
                plugin_obj = None
            src_path = strategy_registry.get_source_path(plugin_id)
            contract_status = strategy_registry.get_contract_status(plugin_id)

        if plugin_obj is None or src_path is None:
            raise ValueError(f"Python {clean_kind} plugin '{plugin_id}' not found.")

        candidate = Path(src_path).resolve()
        if not any(candidate.parent == d or str(candidate).startswith(str(d) + "/") for d in allowed_dirs):
            raise ValueError("Invalid plugin path.")
        if not candidate.exists():
            raise ValueError(f"Source file '{candidate.name}' does not exist.")
        return {
            "ok": True,
            "kind": clean_kind,
            "id": getattr(plugin_obj, "id", plugin_id),
            "name": getattr(plugin_obj, "name", plugin_id),
            "filename": candidate.name,
            "code": candidate.read_text(encoding="utf-8"),
            "contract_status": contract_status,
        }

    def save_python_plugin(
        self,
        *,
        kind: str,
        filename: str,
        code: str,
    ) -> Dict[str, Any]:
        clean_kind = (kind or "screen").strip().lower()
        if clean_kind not in {"screen", "strategy", "indicator"}:
            raise ValueError("kind must be 'screen', 'strategy', or 'indicator'.")
        raw_filename = str(filename or "").strip()
        if not raw_filename or "/" in raw_filename or "\\" in raw_filename or ".." in raw_filename:
            raise ValueError("Invalid filename: path separators and '..' are not allowed.")
        raw_code = str(code or "")
        if not raw_code.strip():
            raise ValueError("Python source code cannot be empty.")
        if len(raw_code) > 200_000:
            raise ValueError("Python file exceeds 200 KB safety limit.")

        stem = re.sub(r"[^a-z0-9_]+", "_", Path(raw_filename).stem.strip().lower()).strip("_")
        if not stem or stem.startswith("_"):
            raise ValueError("Filename must start with a letter or digit (e.g. my_custom_screen.py).")

        # Validate Python syntax AND static AST safety policy BEFORE writing to disk
        ast_violations = validate_python_plugin_ast(raw_code, f"{stem}.py")
        if ast_violations:
            raise ValueError("Plugin rejected by safety policy: " + "; ".join(ast_violations[:3]))

        if clean_kind == "indicator":
            base_dir = indicator_registry.indicators_dir.resolve()
        elif clean_kind == "screen":
            base_dir = screen_registry.screens_dir.resolve()
        else:
            base_dir = strategy_registry.strategies_dir.resolve()
        base_dir.mkdir(parents=True, exist_ok=True)
        out_path = (base_dir / f"{stem}.py").resolve()
        if out_path.parent != base_dir:
            raise ValueError("Target filename escapes plugin directory.")

        out_path.write_text(raw_code, encoding="utf-8")
        # Refresh all three registries (indicators first so screens/strategies can call toolkit.custom())
        indicator_registry.refresh_if_changed(force=True)
        screen_registry.refresh_if_changed(force=True)
        strategy_registry.refresh_if_changed(force=True)

        ind_specs = indicator_registry.list_indicators()
        scr_specs = screen_registry.list_screens()
        strat_specs = strategy_registry.list_strategies()

        if clean_kind == "indicator":
            specs = ind_specs
        elif clean_kind == "screen":
            specs = scr_specs
        else:
            specs = strat_specs

        return {
            "ok": True,
            "kind": clean_kind,
            "filename": out_path.name,
            "specs": specs,
            "custom_indicators": ind_specs,
            "screens": scr_specs,
            "strategy_specs": strat_specs,
            "file_errors": {
                "indicators": indicator_registry.get_errors(),
                "screens": screen_registry.get_errors(),
                "strategies": strategy_registry.get_errors(),
            },
            "plugin_trust_notice": PLUGIN_TRUST_NOTICE,
        }

    # ── Streak-style Scanner Alerts ──────────────────────────────────────

    def list_scanner_alerts(self, subscription_id: Optional[str] = None) -> Dict[str, Any]:
        return scanner_alerts_manager.list_alerts(subscription_id=subscription_id)

    def save_scanner_alert(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = (sel.get("data_connection") or "yfinance").strip().lower()
        run_init = bool(payload.get("run_initial_scan", True))
        return scanner_alerts_manager.create_or_update(
            payload,
            run_initial_scan=run_init,
            async_initial_scan=True,
            provider=eff_provider,
        )

    def control_scanner_alert(
        self,
        alert_id: str,
        action: str,
        *,
        force_off_hours: bool = False,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_provider = (sel.get("data_connection") or "yfinance").strip().lower()
        return scanner_alerts_manager.control(
            alert_id,
            action,
            provider=eff_provider,
            force_off_hours=bool(force_off_hours),
        )

    def delete_scanner_alert(self, alert_id: str) -> Dict[str, Any]:
        return scanner_alerts_manager.delete(alert_id)

    # ── Quick Order Execution (Scanner/Strategy B/S Modal) ───────────────

    def place_quick_order(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        symbol = str(payload.get("symbol") or "").strip().upper()
        if not symbol:
            raise ValueError("Trading symbol is required.")
        exchange = str(payload.get("exchange") or "").strip().upper()
        if not exchange:
            raise ValueError("Exchange (e.g. NSE, BSE, NFO, MCX) is required for live orders.")
        side = str(payload.get("side") or "BUY").strip().upper()
        if side not in {"BUY", "SELL", "SHORT", "COVER"}:
            raise ValueError("Order side must be BUY, SELL, SHORT, or COVER.")
        qty = int(payload.get("quantity") or 0)
        if qty < 1 or qty > 100_000:
            raise ValueError("Quantity must be between 1 and 100,000.")
        order_type = str(payload.get("order_type") or "MARKET").strip().upper()
        if order_type not in {"MARKET", "LIMIT"}:
            raise ValueError("Order type must be MARKET or LIMIT.")
        price = float(payload.get("price") or 0.0)
        if order_type == "LIMIT" and price <= 0:
            raise ValueError("Limit price must be greater than 0.")
        product = str(payload.get("product") or "MIS").strip().upper()
        if product not in {"MIS", "CNC", "NRML"}:
            product = "MIS"

        # 0) Master live-trading opt-in lock
        if not is_live_trading_enabled():
            raise ValueError(
                "Live order routing is disabled by default (ALGODESK_ENABLE_LIVE_TRADING=false). "
                "Set ALGODESK_ENABLE_LIVE_TRADING=true in .env and restart to enable real broker orders."
            )

        # 1) Hard Kill Switch check
        ks = kill_switch_controller.status()
        if ks.get("engaged"):
            raise ValueError(f"Order blocked: Emergency Kill Switch is engaged ({ks.get('reason') or 'operator stop'}).")

        sel = self._store.load()
        trading_broker = str(sel.get("trading_broker") or "upstox").strip().lower()

        # 2) Portfolio Risk Limits check (entry + notional guard)
        risk_eval = risk_limit_manager.evaluate(trading_broker=trading_broker)
        if risk_eval.get("status") == "BREACHED":
            first_breach = (risk_eval.get("breaches") or [{}])[0].get("message", "Portfolio risk limit breached.")
            raise ValueError(f"Order blocked by Risk Limits: {first_breach}")

        # 3) Multi-exchange 6-Gate Preflight verification
        preflight = self.run_preflight(symbols=[symbol], exchange=exchange)
        if not preflight.get("overall_ready"):
            failed = [c["message"] for c in (preflight.get("checks") or []) if not c.get("passed") and c.get("severity") == "ERROR"]
            reason_txt = failed[0] if failed else "Preflight safety gates did not pass."
            raise ValueError(f"Order blocked by Preflight ({trading_broker.upper()}): {reason_txt}")

        # 4) Route order through OMS to active Trading Broker
        instrument_key = ""
        try:
            hits = instrument_index.search(q=symbol, broker_id=trading_broker, limit=5)
            exact = next(
                (h for h in hits if str(h.get("trading_symbol", "")).upper() == symbol and str(h.get("exchange", "")).upper() == exchange),
                hits[0] if hits else None,
            )
            if exact:
                instrument_key = str(exact.get("instrument_key") or "")
        except Exception:
            pass

        adapter = BrokerRegistry.get(trading_broker)
        cid = str(payload.get("client_order_id") or f"quick-{uuid.uuid4().hex[:12]}")
        req = OrderRequest(
            symbol=symbol,
            exchange=exchange,
            side=side,
            quantity=qty,
            instrument_key=instrument_key,
            order_type=order_type,
            price=price if order_type == "LIMIT" else None,
            product=product,
            tag=f"algodesk:quick:{cid[-6:]}",
            algo_tag="ALGODESK-QUICK",
            client_order_id=cid,
        )
        contract = None
        try:
            contract = instrument_index.get_contract(symbol, exchange=exchange)
        except Exception:
            contract = None
        oms_rec, _delta_qty, _fill_px = oms_manager.submit_order(
            req,
            adapter,
            deployment_id="quick_order",
            exec_mode="live_auto",
            reason="quick_order",
            reference_price=price,
            contract=contract,
        )
        oms_status = str(oms_rec.get("status") or "")
        if oms_status == OrderStatus.REJECTED.value:
            err_msg = str(oms_rec.get("rejection_reason") or "Order rejected by broker.")
            audit_trail.log(
                event_type="QUICK_ORDER_REJECTED",
                actor="operator",
                broker_id=trading_broker,
                details={
                    "client_order_id": oms_rec.get("client_order_id"),
                    "broker_order_id": oms_rec.get("broker_order_id"),
                    "symbol": symbol,
                    "exchange": exchange,
                    "side": side,
                    "quantity": qty,
                    "product": product,
                    "reason": err_msg,
                },
            )
            raise ValueError(f"Broker rejected quick order: {err_msg}")

        order_id = str(oms_rec.get("broker_order_id") or oms_rec.get("client_order_id") or "")
        audit_trail.log(
            event_type="QUICK_ORDER_PLACED",
            actor="operator",
            broker_id=trading_broker,
            details={
                "client_order_id": oms_rec.get("client_order_id"),
                "order_id": order_id,
                "status": oms_status,
                "symbol": symbol,
                "exchange": exchange,
                "side": side,
                "quantity": qty,
                "order_type": order_type,
                "price": price,
                "product": product,
            },
        )
        return {
            "ok": True,
            "broker": trading_broker,
            "order_id": order_id,
            "client_order_id": oms_rec.get("client_order_id"),
            "status": oms_status,
            "symbol": symbol,
            "exchange": exchange,
            "side": side,
            "quantity": qty,
            "order_type": order_type,
            "product": product,
            "message": f"{side} {qty} {exchange}:{symbol} ({product}) submitted to {trading_broker.upper()} ({oms_status}, ID: {order_id}).",
        }


hub_service = BrokerHubService()

__all__ = ["BrokerHubService", "hub_service"]
