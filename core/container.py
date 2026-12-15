"""
core/container.py
=================
Per-tenant dependency-injection container (`AppContainer`), `TenantConfig`,
`TenantRegistry`, `tenant_scope` context manager, and `LazyServiceProxy`.

Replaces eager import-time module singletons with lazy, tenant-scoped service
resolution so:
1. Importing any module never triggers eager DB connections, file I/O, or
   background threads.
2. Multi-tenant requests or tests running inside `with tenant_scope(container):`
   receive fully isolated storage paths, risk limits, OMS, kill switches,
   backtest engines, and deployment managers.
3. Existing callers importing canonical names (`backtest_engine`, `charges_engine`,
   `oms_manager`, `deployment_manager`, `hub_service`, etc.) continue to work
   seamlessly with full `unittest.mock.patch.object` compatibility.
"""

from __future__ import annotations

import contextlib
import contextvars
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional

from config import config

DEFAULT_INITIAL_CAPITAL_INR: float = 500_000.0


@dataclass(frozen=True)
class TenantConfig:
    """Isolated runtime configuration for a single tenant or workspace."""

    tenant_id: str = "default"
    data_dir: Path = config.DATA_DIR
    default_capital_inr: float = DEFAULT_INITIAL_CAPITAL_INR
    default_broker: str = ""
    default_data_provider: str = ""

    @property
    def parquet_dir(self) -> Path:
        return self.data_dir / "parquet"

    def db_path(self, filename: str) -> Path:
        return self.data_dir / filename

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.parquet_dir.mkdir(parents=True, exist_ok=True)


_ACTIVE_CONTAINER: contextvars.ContextVar[Optional["AppContainer"]] = contextvars.ContextVar(
    "algodesk_active_container",
    default=None,
)


class AppContainer:
    """
    Lazy, thread-safe dependency container scoped to a `TenantConfig`.

    Services are constructed on first access and cached per container instance.
    """

    def __init__(
        self,
        tenant_config: Optional[TenantConfig] = None,
        *,
        overrides: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.tenant_config: TenantConfig = tenant_config or TenantConfig()
        self._lock = threading.RLock()
        self._instances: Dict[str, Any] = dict(overrides or {})
        self._factories: Dict[str, Callable[[], Any]] = {}
        self._register_default_factories()

    @property
    def tenant_id(self) -> str:
        return self.tenant_config.tenant_id

    @property
    def is_default_tenant(self) -> bool:
        return self.tenant_config.tenant_id == "default" and self.tenant_config.data_dir == config.DATA_DIR

    def _register_default_factories(self) -> None:
        tc = self.tenant_config

        def _make_charges():
            from charges.calculator import ChargesEngine
            return ChargesEngine()

        def _make_audit():
            from core.audit import AuditTrail
            if self.is_default_tenant:
                return AuditTrail()
            tc.ensure_dirs()
            return AuditTrail(db_path=tc.db_path("audit_trail.db"))

        def _make_kill_switch():
            from core.preflight import KillSwitchController
            if self.is_default_tenant:
                return KillSwitchController()
            tc.ensure_dirs()
            return KillSwitchController(state_file=tc.db_path("kill_switch.json"))

        def _make_instruments():
            from core.instruments import InstrumentIndex
            if self.is_default_tenant:
                return InstrumentIndex()
            tc.ensure_dirs()
            return InstrumentIndex(db_path=tc.db_path("instruments.db"))

        def _make_historical():
            from core.historical import HistoricalDataManager
            if self.is_default_tenant:
                return HistoricalDataManager()
            tc.ensure_dirs()
            return HistoricalDataManager(
                db_path=tc.db_path("historical_ohlcv.db"),
                parquet_dir=tc.parquet_dir,
            )

        def _make_feed():
            from core.feed_manager import HotStandbyFeedManager
            return HotStandbyFeedManager()

        def _make_oms():
            from execution.oms import OrderManagementSystem
            if self.is_default_tenant:
                return OrderManagementSystem()
            tc.ensure_dirs()
            return OrderManagementSystem(
                db_path=tc.db_path("oms_orders.db"),
                audit=self.get("audit_trail"),
            )

        def _make_risk_limits():
            from risk.limits import RiskLimitManager
            if self.is_default_tenant:
                return RiskLimitManager()
            tc.ensure_dirs()
            return RiskLimitManager(
                limits_file=tc.db_path("risk_limits.json"),
                kill_switch=self.get("kill_switch_controller"),
                audit=self.get("audit_trail"),
            )

        def _make_risk_watchdog():
            from risk.limits import RiskWatchdog
            return RiskWatchdog(self.get("risk_limit_manager"), interval_sec=15.0)

        def _make_rules():
            from rules.engine import VisualRuleStore
            if self.is_default_tenant:
                return VisualRuleStore()
            tc.ensure_dirs()
            return VisualRuleStore(store_file=tc.db_path("visual_rules.json"))

        def _make_strategy_registry():
            from backtest.registry import StrategyRegistry
            return StrategyRegistry()

        def _make_backtest():
            from backtest.engine import BacktestEngine
            return BacktestEngine(
                hist_manager=self.get("historical_data_manager"),
                registry=self.get("strategy_registry"),
            )

        def _make_portfolio_backtest():
            from backtest.portfolio import PortfolioBacktestEngine
            kwargs = {
                "hist_manager": self.get("historical_data_manager"),
                "registry": self.get("strategy_registry"),
                "single_engine": self.get("backtest_engine"),
            }
            if not self.is_default_tenant:
                tc.ensure_dirs()
                kwargs["runs_file"] = tc.db_path("portfolio_backtests.json")
            return PortfolioBacktestEngine(**kwargs)

        def _make_optimizer():
            from backtest.optimizer import BacktestOptimizer
            return BacktestOptimizer(engine=self.get("backtest_engine"))

        def _make_screen_registry():
            from screener.registry import ScreenRegistry
            return ScreenRegistry()

        def _make_universe_resolver():
            from screener.universes import UniverseResolver
            return UniverseResolver()

        def _make_screener():
            from screener.engine import ScreenerEngine
            return ScreenerEngine(
                hist_manager=self.get("historical_data_manager"),
                registry=self.get("screen_registry"),
                universes=self.get("universe_resolver"),
            )

        def _make_scanner_alerts():
            from screener.alerts import ScannerAlertsManager
            if self.is_default_tenant:
                return ScannerAlertsManager()
            tc.ensure_dirs()
            return ScannerAlertsManager(
                store_file=tc.db_path("scanner_alerts.json"),
                engine=self.get("screener_engine"),
            )

        def _make_live_screener():
            from screener.live_engine import LiveScreenerEngine
            return LiveScreenerEngine(
                hist_manager=self.get("historical_data_manager"),
                registry=self.get("screen_registry"),
                universes=self.get("universe_resolver"),
            )

        def _make_deployments():
            from deploy.manager import DeploymentManager
            if self.is_default_tenant:
                return DeploymentManager()
            tc.ensure_dirs()
            return DeploymentManager(
                db_path=tc.db_path("deployments.db"),
                hist_manager=self.get("historical_data_manager"),
                oms=self.get("oms_manager"),
                risk_mgr=self.get("risk_limit_manager"),
                kill_switch=self.get("kill_switch_controller"),
                audit=self.get("audit_trail"),
            )

        def _make_security():
            from web.security import SecurityManager
            if self.is_default_tenant:
                return SecurityManager()
            tc.ensure_dirs()
            return SecurityManager(
                auth_file=tc.db_path(".admin_auth.json"),
                bootstrap_file=tc.db_path(".bootstrap_code"),
            )

        def _make_hub_service():
            from web.service import BrokerHubService
            return BrokerHubService()

        self._factories = {
            "charges_engine": _make_charges,
            "audit_trail": _make_audit,
            "kill_switch_controller": _make_kill_switch,
            "instrument_index": _make_instruments,
            "historical_data_manager": _make_historical,
            "feed_manager": _make_feed,
            "oms_manager": _make_oms,
            "risk_limit_manager": _make_risk_limits,
            "risk_watchdog": _make_risk_watchdog,
            "visual_rule_store": _make_rules,
            "strategy_registry": _make_strategy_registry,
            "backtest_engine": _make_backtest,
            "portfolio_backtest_engine": _make_portfolio_backtest,
            "backtest_optimizer": _make_optimizer,
            "screen_registry": _make_screen_registry,
            "universe_resolver": _make_universe_resolver,
            "screener_engine": _make_screener,
            "scanner_alerts_manager": _make_scanner_alerts,
            "live_screener_engine": _make_live_screener,
            "deployment_manager": _make_deployments,
            "security_manager": _make_security,
            "hub_service": _make_hub_service,
        }

    def register_factory(self, name: str, factory: Callable[[], Any]) -> None:
        with self._lock:
            self._factories[name] = factory

    def override(self, name: str, instance: Any) -> None:
        with self._lock:
            self._instances[name] = instance

    def has_instance(self, name: str) -> bool:
        with self._lock:
            return name in self._instances

    def reset(self, name: Optional[str] = None) -> None:
        with self._lock:
            if name is None:
                self._instances.clear()
            else:
                self._instances.pop(name, None)

    def get(self, name: str, fallback_factory: Optional[Callable[[], Any]] = None) -> Any:
        with self._lock:
            if name in self._instances:
                return self._instances[name]
            factory = self._factories.get(name) or fallback_factory
            if factory is None:
                raise KeyError(f"Service '{name}' is not registered in AppContainer '{self.tenant_id}'.")
            inst = factory()
            self._instances[name] = inst
            return inst

    def instantiated_services(self) -> list[str]:
        with self._lock:
            return sorted(self._instances.keys())


class TenantRegistry:
    """Manages isolated per-tenant `AppContainer` instances."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._containers: Dict[str, AppContainer] = {}

    def get_default(self) -> AppContainer:
        with self._lock:
            c = self._containers.get("default")
            if c is None:
                c = AppContainer(TenantConfig(tenant_id="default", data_dir=config.DATA_DIR))
                self._containers["default"] = c
            return c

    def get_or_create(
        self,
        tenant_id: str,
        *,
        data_dir: Optional[Path] = None,
        default_capital_inr: float = DEFAULT_INITIAL_CAPITAL_INR,
        default_broker: str = "",
        default_data_provider: str = "",
    ) -> AppContainer:
        tid = (tenant_id or "default").strip().lower()
        if tid == "default" and data_dir is None:
            return self.get_default()
        with self._lock:
            existing = self._containers.get(tid)
            if existing is not None:
                return existing
            t_dir = Path(data_dir) if data_dir is not None else (config.DATA_DIR / "tenants" / tid)
            tc = TenantConfig(
                tenant_id=tid,
                data_dir=t_dir,
                default_capital_inr=default_capital_inr,
                default_broker=default_broker,
                default_data_provider=default_data_provider,
            )
            container = AppContainer(tc)
            self._containers[tid] = container
            return container

    def remove(self, tenant_id: str) -> bool:
        tid = (tenant_id or "").strip().lower()
        with self._lock:
            return self._containers.pop(tid, None) is not None

    def list_tenants(self) -> list[str]:
        with self._lock:
            return sorted(self._containers.keys())


tenant_registry = TenantRegistry()


def get_current_container() -> AppContainer:
    """Return the active tenant's `AppContainer`, or the default container."""
    active = _ACTIVE_CONTAINER.get()
    return active if active is not None else tenant_registry.get_default()


@contextlib.contextmanager
def tenant_scope(container: AppContainer) -> Iterator[AppContainer]:
    """Bind `container` as the active tenant container for the current execution context."""
    token = _ACTIVE_CONTAINER.set(container)
    try:
        yield container
    finally:
        _ACTIVE_CONTAINER.reset(token)


class LazyServiceProxy:
    """
    Lazy, tenant-context-aware proxy replacing eager import-time singletons.

    - Zero work is performed when the module is imported.
    - Inside `with tenant_scope(container):`, resolves from that tenant's container.
    - Outside `tenant_scope`, resolves lazily from the default `AppContainer`
      using the supplied `factory`.
    - Supports `unittest.mock.patch.object(proxy, "method", ...)` transparently.
    """

    __slots__ = ("_service_name", "_factory")

    def __init__(self, service_name: str, factory: Callable[[], Any]) -> None:
        object.__setattr__(self, "_service_name", service_name)
        object.__setattr__(self, "_factory", factory)

    def _resolve(self) -> Any:
        name = object.__getattribute__(self, "_service_name")
        factory = object.__getattribute__(self, "_factory")
        return get_current_container().get(name, fallback_factory=factory)

    def _unwrap(self) -> Any:
        return self._resolve()

    def _is_instantiated(self) -> bool:
        name = object.__getattribute__(self, "_service_name")
        return get_current_container().has_instance(name)

    def __getattr__(self, item: str) -> Any:
        return getattr(self._resolve(), item)

    def __setattr__(self, key: str, value: Any) -> None:
        if key in ("_service_name", "_factory"):
            object.__setattr__(self, key, value)
            return
        setattr(self._resolve(), key, value)

    def __delattr__(self, item: str) -> None:
        delattr(self._resolve(), item)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._resolve()(*args, **kwargs)

    def __repr__(self) -> str:
        name = object.__getattribute__(self, "_service_name")
        container = get_current_container()
        state = "active" if container.has_instance(name) else "lazy"
        return f"<LazyServiceProxy:{name} tenant={container.tenant_id} ({state})>"


def lazy_singleton(service_name: str, factory: Callable[[], Any]) -> Any:
    """Create a lazy, tenant-aware proxy for a platform service."""
    return LazyServiceProxy(service_name, factory)


__all__ = [
    "AppContainer",
    "DEFAULT_INITIAL_CAPITAL_INR",
    "LazyServiceProxy",
    "TenantConfig",
    "TenantRegistry",
    "get_current_container",
    "lazy_singleton",
    "tenant_registry",
    "tenant_scope",
]
