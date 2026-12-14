"""
web/services/connections.py
===========================
Broker connectivity, OAuth auto-capture, credentials, runtime/host environment
overview, operator security, Telegram settings, and background service lifecycle.
"""

from __future__ import annotations

import logging
import platform
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from broker.base import BrokerHealthSnapshot, ConnectionState
from broker.registry import BrokerRegistry, resolve_default_data_provider
from broker.upstox.auth import auth_manager as upstox_auth_manager
from broker.zerodha.auth import zerodha_auth_manager
from config import IST_TZ, config
from core.corporate_actions import corporate_action_scheduler
from core.feed_manager import feed_manager
from core.preflight import get_host_environment_status
from notifications.telegram import telegram_notifier
from web.security import is_live_trading_enabled

logger = logging.getLogger(__name__)


def _ws():
    import web.service as _mod

    return _mod



class ConnectionsServiceMixin:
    """Broker connections, auth, overview, security, and background lifecycle."""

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
        if bid not in _ws()._AUTH_MANAGERS:
            raise ValueError(f"Credential & OAuth management is not supported for '{broker_id}'.")
        return _ws()._AUTH_MANAGERS[bid]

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
            "api_key_preview": _ws()._mask_key(key),
            "redirect_uri": redirect,
            "key_source": config.credential_source(f"{prefix}_API_KEY", f"{acct_prefix}_api_key"),
            "secret_source": config.credential_source(f"{prefix}_API_SECRET", f"{acct_prefix}_api_secret"),
            "redirect_source": config.credential_source(f"{prefix}_REDIRECT_URI", f"{acct_prefix}_redirect_uri"),
        }
        if acct_prefix == "upstox":
            analytics_tok = auth.analytics_token
            entry["has_analytics_token"] = bool(analytics_tok)
            entry["analytics_token_preview"] = _ws()._mask_key(analytics_tok)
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
            "security": _ws().security_manager.status(),
            "live_trading_enabled": is_live_trading_enabled(),
            "telegram": telegram_notifier.get_status(),
            "watchdog": _ws().risk_watchdog.status(),
            "master_sync_brokers": BrokerRegistry.list_master_sync_brokers(),
            "broker_descriptors": BrokerRegistry.describe_all(),
            "host_environment": get_host_environment_status(),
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
                session = _ws()._AutoCaptureSession(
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
                    self._capture_sessions[bid] = _ws()._AutoCaptureSession(
                        broker_id=bid,
                        status="listening",
                        capture_mode=capture_mode,
                        redirect_uri=effective_redirect,
                        message=capture_msg,
                    )
        else:
            with self._lock:
                self._capture_sessions[bid] = _ws()._AutoCaptureSession(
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


    def get_security_status(self) -> Dict[str, Any]:
        return {"ok": True, **_ws().security_manager.status(), "vault": config.vault_status()}

    def claim_admin_passcode(
        self,
        passcode: str,
        *,
        bootstrap_code: Optional[str] = None,
        client_key: str = "local",
    ) -> Dict[str, Any]:
        res = _ws().security_manager.claim_passcode(
            passcode,
            bootstrap_code=bootstrap_code,
            client_key=client_key,
        )
        self.on_operator_authenticated()
        return res

    def login_admin(self, passcode: str, *, client_key: str = "local") -> Dict[str, Any]:
        res = _ws().security_manager.login(passcode, client_key=client_key)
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
            _ws().scanner_alerts_manager._maybe_start_scheduler_if_active()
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


    def start_background_services(self) -> None:
        """Initialize one-time bootstrap secret, startup reconciliation, and headless risk watchdog."""
        try:
            if _ws().security_manager.is_auth_enforced():
                _ws().security_manager.ensure_bootstrap_code()
        except Exception as exc:
            logger.warning("Bootstrap code initialization note: %s", exc)

        def _periodic_reconcile() -> Dict[str, Any]:
            oms_error: Optional[str] = None
            pos_error: Optional[str] = None
            order_recovery_error: Optional[str] = None
            oms_checked = 0
            try:
                oms_res = _ws().deployment_manager.reconcile_orders() or {}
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
                pos_res = _ws().deployment_manager.reconcile_positions() or {}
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
            return bool(is_live_trading_enabled() and _ws().deployment_manager.has_live_trading_activity())

        try:
            _ws().risk_watchdog.set_broker_provider(_resolve_trading_broker)
            _ws().risk_watchdog.set_active_callback(_is_watchdog_active)
            _ws().risk_watchdog.set_reconcile_callback(_periodic_reconcile)
            _ws().risk_watchdog.start()
        except Exception as exc:
            logger.warning("RiskWatchdog startup skipped: %s", exc)

        # Best-effort startup reconciliation for any live deployments persisted before restart
        try:
            _ws().deployment_manager.reconcile_startup()
        except Exception as exc:
            logger.warning("Startup reconciliation note: %s", exc)

        # Do NOT open broker WebSockets or start scanner alert feeds before an operator logs in
        # whenever authentication is enforced (prevents premature broker handshakes on boot).
        auth_enforced = False
        has_active_session = False
        try:
            auth_enforced = bool(_ws().security_manager.is_auth_enforced())
            if auth_enforced:
                has_active_session = int(_ws().security_manager.status().get("active_sessions") or 0) > 0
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
            _ws().scanner_alerts_manager.stop_scheduler()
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
            _ws().risk_watchdog.stop()
        except Exception:
            pass

    # ── Phase 6: Full Streak Platform (Visual + Python, Portfolio Backtest,
    #    Real Charges, Options Payoff, Technicals, Baskets, Discover, Deploy) ─


