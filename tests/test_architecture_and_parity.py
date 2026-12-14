"""
tests/test_architecture_and_parity.py
=====================================
Regression tests covering the 8 architectural & execution-safety hardening findings:
1. Paper trading parity (marketable LIMIT, realistic fills, risk gate, resting SL, unknown-ts quote block)
2. Live broker-side stops & workstation hosting advisory (Darwin/Windows vs supervised server)
3. Broker-neutral contracts (InstrumentContract.broker_keys), BrokerRegistry metadata, no vendor leaks
4. Elimination of god objects (deploy/manager.py, core/historical/, web/service.py, src/App.tsx)
5. Single canonical API dispatch (web/app.py & web/local_server.py -> web/api_dispatch.py)
6. Removal of duplicate legacy HTML templates (web/templates/index.html & terminal.html)
7. Per-tenant DI container (AppContainer / TenantRegistry / tenant_scope) & LazyServiceProxy singletons
8. Explicit class & package decompositions (DeploymentManager 5 collaborators, core/historical/ 5 subpackages)
"""

from __future__ import annotations

import dataclasses
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestArchitectureAndParity(unittest.TestCase):
    # ── 1. Paper Trading Parity ──────────────────────────────────────────

    def test_01_paper_uses_marketable_limit_risk_gate_and_resting_protective_stop(self) -> None:
        from core.audit import AuditTrail
        from deploy.manager import DeploymentManager
        from execution.oms import OrderManagementSystem
        from risk.limits import RiskLimitManager

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            audit = AuditTrail(p / "audit.db")
            oms = OrderManagementSystem(db_path=p / "oms.db", audit=audit)
            risk_mgr = RiskLimitManager(limits_file=p / "risk.json", audit=audit)
            dm = DeploymentManager(db_path=p / "deployments.db", audit=audit, oms=oms, risk_mgr=risk_mgr)
            dep = dm.deploy(
                name="Paper Parity Strategy",
                exec_mode="paper",
                strategy_id="ema_crossover",
                symbols=["RELIANCE"],
                exchange="NSE",
                timeframe="5minute",
                initial_capital=250000.0,
                stop_loss_pct=2.0,
                take_profit_pct=4.0,
                start_worker=False,
            )
            dep_id = dep["deployment"]["id"]
            try:
                # Paper entry signal -> marketable LIMIT order + resting SL protective order
                dm.trigger_manual_signal(dep_id, symbol="RELIANCE", side="BUY", price=2500.0, qty=10, reason="ENTRY")
                snap = dm.list_deployments()
                orders = snap["orders"]
                entry_orders = [o for o in orders if o["side"] == "BUY"]
                stop_orders = [o for o in orders if o.get("order_type") in {"SL", "SL-M"}]
                self.assertEqual(len(entry_orders), 1)
                self.assertEqual(entry_orders[0]["order_type"], "LIMIT")
                self.assertGreater(float(entry_orders[0]["limit_price"]), 2500.0)
                self.assertEqual(len(stop_orders), 1)
                self.assertEqual(stop_orders[0]["status"], "OPEN")
                self.assertLess(float(stop_orders[0]["limit_price"]), 2500.0)
                open_pos = snap["deployments"][0]["positions"][0]
                self.assertLess(float(open_pos["broker_stop_trigger_price"]), 2500.0)

                # Unknown-timestamp quote must be rejected fail-closed in paper mode too
                dm.process_ticks(
                    dep_id,
                    {"RELIANCE": {"symbol": "RELIANCE", "exchange": "NSE", "ltp": 2510.0, "ts_ist": ""}},
                )
                dep_after_stale = dm.list_deployments()["deployments"][0]
                self.assertIn("timestamp", str(dep_after_stale.get("last_note", "")).lower())

                # Exit cancels resting protective stop and records non-zero realistic charges
                dm.trigger_manual_signal(dep_id, symbol="RELIANCE", side="SELL", price=2550.0, qty=10, reason="EXIT")
                snap2 = dm.list_deployments()
                self.assertEqual(len(snap2["trades"]), 1)
                self.assertGreater(float(snap2["trades"][0]["charges"]), 0.0)
                cancelled_stops = [
                    o
                    for o in snap2["orders"]
                    if o.get("order_type") in {"SL", "SL-M"} and o.get("status") in {"CANCEL_PENDING", "CANCELLED"}
                ]
                self.assertEqual(len(cancelled_stops), 1)
            finally:
                dm.control(dep_id, "stop")
                oms.close_connections()

    # ── 2. Workstation Hosting Advisory ──────────────────────────────────

    def test_02_host_environment_detects_workstation_vs_supervised_server(self) -> None:
        from core.preflight import get_host_environment_status

        with patch("platform.system", return_value="Darwin"), patch(
            "platform.machine", return_value="arm64"
        ), patch.dict(os.environ, {}, clear=True):
            st = get_host_environment_status()
            self.assertTrue(st["is_workstation"])
            self.assertFalse(st["is_supervised_server"])
            self.assertEqual(st["risk_level"], "HIGH")
            self.assertIn("always-on", st["advisory"].lower())

        with patch("platform.system", return_value="Linux"), patch(
            "platform.machine", return_value="x86_64"
        ), patch.dict(os.environ, {"ALGODESK_SUPERVISED_SERVER": "1"}, clear=True):
            st_srv = get_host_environment_status()
            self.assertFalse(st_srv["is_workstation"])
            self.assertTrue(st_srv["is_supervised_server"])
            self.assertEqual(st_srv["risk_level"], "OK")

    # ── 3. Broker-Neutral Contracts & Registry ───────────────────────────

    def test_03_vendor_neutral_contracts_registry_and_frontend(self) -> None:
        from broker.base import InstrumentContract
        from broker.registry import BrokerRegistry, SelectionStore, resolve_default_data_provider

        field_names = {f.name for f in dataclasses.fields(InstrumentContract)}
        self.assertIn("broker_keys", field_names)
        self.assertNotIn("upstox_key", field_names)
        self.assertNotIn("zerodha_token", field_names)

        c = InstrumentContract(
            symbol="RELIANCE",
            exchange="NSE",
            broker_keys={"upstox": "NSE_EQ|INE002A01018", "zerodha": "738561"},
        )
        self.assertEqual(c.broker_key("upstox"), "NSE_EQ|INE002A01018")
        self.assertEqual(c.broker_key("zerodha"), "738561")
        self.assertEqual(c.primary_broker_key, "NSE_EQ|INE002A01018")

        sync_brokers = BrokerRegistry.list_master_sync_brokers()
        self.assertTrue(len(sync_brokers) >= 2)
        self.assertTrue(all("broker_id" in b and "display_name" in b for b in sync_brokers))
        descriptors = BrokerRegistry.describe_all()
        self.assertTrue(len(descriptors) >= 2)

        with tempfile.TemporaryDirectory() as tmp:
            sel = SelectionStore(Path(tmp) / "selections.json")
            sel.save(trading_broker="zerodha", data_connection="zerodha")
            self.assertEqual(resolve_default_data_provider(None, selection_store=sel), "zerodha")
            self.assertEqual(resolve_default_data_provider("upstox", selection_store=sel), "upstox")

        # Verify no hardcoded Sync Upstox / Sync Zerodha Master buttons remain in src/
        for tsx in (REPO_ROOT / "src").rglob("*.tsx"):
            txt = tsx.read_text(encoding="utf-8")
            self.assertNotIn("Sync Upstox Master", txt, f"Vendor leak in {tsx}")
            self.assertNotIn("Sync Zerodha Master", txt, f"Vendor leak in {tsx}")

    # ── 4 & 8. God-Object Splits & Subpackages ───────────────────────────

    def test_04_god_objects_decomposed_into_focused_modules(self) -> None:
        import core.historical as hist_pkg
        from deploy import (
            DeploymentManager,
            DeploymentStore,
            OrderRouter,
            PositionBook,
            RiskContext,
            SignalEngine,
        )

        # DeploymentManager composed from 5 explicit collaborator classes
        for base in (DeploymentStore, SignalEngine, PositionBook, RiskContext, OrderRouter):
            self.assertTrue(issubclass(DeploymentManager, base))

        # core/historical/ is a package with 4 focused subpackages + manager
        self.assertTrue((REPO_ROOT / "core" / "historical" / "__init__.py").is_file())
        self.assertFalse((REPO_ROOT / "core" / "historical.py").exists())
        for sub in (
            "core/historical/providers/fetchers.py",
            "core/historical/storage/sqlite_parquet.py",
            "core/historical/adjustments/corporate_actions.py",
            "core/historical/quality/checks.py",
            "core/historical/manager.py",
        ):
            self.assertTrue((REPO_ROOT / sub).is_file(), f"Missing {sub}")
        self.assertTrue(hasattr(hist_pkg, "HistoricalDataManager"))

        # web/service.py decomposed into web/services/* domain mixins
        for sub in (
            "web/services/connections.py",
            "web/services/market_data.py",
            "web/services/analytics.py",
            "web/services/trading.py",
        ):
            self.assertTrue((REPO_ROOT / sub).is_file(), f"Missing {sub}")

        # Line-count discipline on previously monolithic entry files
        self.assertLess(len((REPO_ROOT / "deploy" / "manager.py").read_text().splitlines()), 1300)
        self.assertLess(len((REPO_ROOT / "web" / "service.py").read_text().splitlines()), 200)
        self.assertLess(len((REPO_ROOT / "src" / "App.tsx").read_text().splitlines()), 850)
        self.assertFalse((REPO_ROOT / "src" / "components" / "AnalyticsConsole.tsx").exists())

    # ── 5 & 6. Unified API Dispatch & Deleted Legacy HTML Templates ──────

    def test_05_unified_api_dispatch_and_no_legacy_html_templates(self) -> None:
        from core.container import DEFAULT_INITIAL_CAPITAL_INR

        app_src = (REPO_ROOT / "web" / "app.py").read_text(encoding="utf-8")
        local_src = (REPO_ROOT / "web" / "local_server.py").read_text(encoding="utf-8")
        dispatch_src = (REPO_ROOT / "web" / "api_dispatch.py").read_text(encoding="utf-8")

        self.assertIn("dispatch_api_get", app_src)
        self.assertIn("dispatch_api_post", app_src)
        self.assertIn("dispatch_api_delete", app_src)
        self.assertIn("dispatch_api_get", local_src)
        self.assertIn("DEFAULT_INITIAL_CAPITAL_INR", dispatch_src)
        self.assertEqual(DEFAULT_INITIAL_CAPITAL_INR, 500_000.0)
        self.assertLess(len(app_src.splitlines()), 600)

        # Legacy duplicate HTML frontends deleted
        self.assertFalse((REPO_ROOT / "web" / "templates" / "index.html").exists())
        self.assertFalse((REPO_ROOT / "web" / "templates" / "terminal.html").exists())
        spa_src = (REPO_ROOT / "web" / "spa.py").read_text(encoding="utf-8")
        self.assertNotIn("LEGACY_INDEX_PATH", spa_src)

    # ── 7. Per-Tenant DI Container & Lazy Proxies ────────────────────────

    def test_06_per_tenant_container_isolation_and_lazy_proxies(self) -> None:
        from core.audit import audit_trail
        from core.container import (
            AppContainer,
            LazyServiceProxy,
            TenantConfig,
            TenantRegistry,
            get_current_container,
            lazy_singleton,
            tenant_scope,
        )
        from core.historical import historical_data_manager
        from deploy.manager import deployment_manager
        from execution.oms import oms_manager
        from web.service import hub_service

        # Verify key service singletons are LazyServiceProxy instances
        for proxy in (audit_trail, oms_manager, historical_data_manager, deployment_manager, hub_service):
            self.assertIsInstance(proxy, LazyServiceProxy)

        # Verify lazy_singleton does not invoke factory until accessed
        from types import SimpleNamespace

        created = []
        p = lazy_singleton("test_lazy_probe", lambda: created.append(1) or SimpleNamespace(ok=True))
        self.assertEqual(created, [])
        self.assertTrue(p.ok)
        self.assertEqual(len(created), 1)

        # Verify TenantRegistry + tenant_scope isolates storage paths per tenant
        with tempfile.TemporaryDirectory() as tmp:
            reg = TenantRegistry()
            c_a = reg.get_or_create("desk_alpha", data_dir=Path(tmp) / "alpha")
            c_b = reg.get_or_create("desk_beta", data_dir=Path(tmp) / "beta")
            self.assertIsInstance(c_a, AppContainer)
            self.assertNotEqual(c_a.tenant_config.data_dir, c_b.tenant_config.data_dir)
            self.assertEqual(c_a.tenant_id, "desk_alpha")

            scoped_vals = []
            with tenant_scope(c_a):
                scoped_vals.append(get_current_container().tenant_id)
                with tenant_scope(c_b):
                    scoped_vals.append(get_current_container().tenant_id)
                scoped_vals.append(get_current_container().tenant_id)
            self.assertEqual(scoped_vals, ["desk_alpha", "desk_beta", "desk_alpha"])


if __name__ == "__main__":
    unittest.main()
