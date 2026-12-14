"""
web/service.py
==============
Application service facade (`BrokerHubService`) composing domain mixins:
- `web.services.connections` (ConnectionsServiceMixin)
- `web.services.market_data` (MarketDataServiceMixin)
- `web.services.analytics` (AnalyticsServiceMixin)
- `web.services.trading` (TradingServiceMixin)
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any, Dict, Optional

from backtest.engine import backtest_engine
from broker.base import BrokerHealthSnapshot
from broker.registry import SelectionStore, resolve_default_data_provider
from broker.upstox.auth import auth_manager as upstox_auth_manager
from broker.zerodha.auth import zerodha_auth_manager
from core.api_usage import install_outbound_api_hooks
from core.container import lazy_singleton as _lazy_singleton
from core.historical import historical_data_manager
from deploy.manager import deployment_manager
from risk.limits import risk_watchdog
from screener.alerts import scanner_alerts_manager
from web.security import security_manager
from web.services import (
    AnalyticsServiceMixin,
    ConnectionsServiceMixin,
    MarketDataServiceMixin,
    TradingServiceMixin,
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


class BrokerHubService(
    ConnectionsServiceMixin,
    MarketDataServiceMixin,
    AnalyticsServiceMixin,
    TradingServiceMixin,
):
    """Thread-safe orchestration service composing connections, market data, analytics, and trading."""

    def __init__(self, selection_store: Optional[SelectionStore] = None) -> None:
        self._store = selection_store or SelectionStore()
        self._lock = threading.RLock()
        self._cached_snapshots: Dict[str, BrokerHealthSnapshot] = {}
        self._capture_sessions: Dict[str, _AutoCaptureSession] = {}
        self._boot_ws_timer: Optional[threading.Timer] = None
        self._operator_services_started: bool = False
        try:
            scanner_alerts_manager.set_provider_fn(
                lambda: resolve_default_data_provider(None, selection_store=self._store)
            )
        except Exception:
            pass


hub_service = _lazy_singleton("hub_service", BrokerHubService)

__all__ = [
    "BrokerHubService",
    "_AUTH_MANAGERS",
    "_AutoCaptureSession",
    "_mask_key",
    "backtest_engine",
    "deployment_manager",
    "historical_data_manager",
    "hub_service",
    "risk_watchdog",
    "scanner_alerts_manager",
    "security_manager",
]
