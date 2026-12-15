"""
Regression tests for FastAPI / stdlib transport parity and auth middleware contracts.

Because FastAPI is optional in bare-Python environments, these tests statically
validate every `security_manager.*`, `hub_service.*`, and `dispatch_api_*` call
in `web/app.py` and `web/local_server.py` against live class attributes and
function signatures so FastAPI-only `AttributeError` / `TypeError` regressions
are caught immediately by unittest.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
import tempfile
import unittest

from web import api_dispatch
from web.security import SecurityManager
from web.service import BrokerHubService

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestFastAPIAuthAndDispatchContract(unittest.TestCase):
    def test_security_manager_public_vs_protected_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sm = SecurityManager(
                auth_file=Path(tmp) / ".admin_auth.json",
                bootstrap_file=Path(tmp) / ".bootstrap_code",
            )
            # Explicit public allowlist (method + path)
            for method, path in (
                ("GET", "/api/health"),
                ("GET", "/api/security/status"),
                ("POST", "/api/security/login"),
                ("POST", "/api/security/claim"),
                ("OPTIONS", "/api/overview"),
                ("GET", "/"),
                ("GET", "/assets/index.js"),
            ):
                self.assertFalse(sm.is_protected_request(method, path), f"Expected public: {method} {path}")
                self.assertTrue(sm.is_public_path(path, method), f"Expected is_public_path True: {method} {path}")

            # Deny-by-default: wrong method on public path or any other /api/* route must be protected
            for method, path in (
                ("POST", "/api/security/status"),
                ("GET", "/api/security/login"),
                ("GET", "/api/security/claim"),
                ("GET", "/api/overview"),
                ("GET", "/api/streak/meta"),
                ("GET", "/api/streak/deployments"),
                ("GET", "/api/live/status"),
                ("POST", "/api/streak/deployments/start"),
                ("DELETE", "/api/streak/deployments/dep_123"),
            ):
                self.assertTrue(sm.is_protected_request(method, path), f"Expected protected: {method} {path}")
                self.assertFalse(sm.is_public_path(path, method), f"Expected is_public_path False: {method} {path}")

    def test_web_transports_only_reference_existing_service_and_security_methods(self) -> None:
        for rel_path in ("web/app.py", "web/local_server.py", "web/api_dispatch.py"):
            src = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel_path)
            missing: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                    if node.value.id == "security_manager":
                        if not hasattr(SecurityManager, node.attr):
                            missing.append(f"{rel_path}:{node.lineno} security_manager.{node.attr}")
                    elif node.value.id in ("hub_service", "service"):
                        if not hasattr(BrokerHubService, node.attr):
                            missing.append(f"{rel_path}:{node.lineno} {node.value.id}.{node.attr}")
            self.assertEqual(missing, [], f"Missing attributes referenced: {missing}")

    def test_web_transports_match_api_dispatch_signatures(self) -> None:
        dispatch_fns = {
            "dispatch_api_get": inspect.signature(api_dispatch.dispatch_api_get),
            "dispatch_api_post": inspect.signature(api_dispatch.dispatch_api_post),
            "dispatch_api_delete": inspect.signature(api_dispatch.dispatch_api_delete),
        }
        for rel_path in ("web/app.py", "web/local_server.py"):
            src = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel_path)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    fn_name = node.func.id
                    if fn_name in dispatch_fns:
                        sig = dispatch_fns[fn_name]
                        valid_params = set(sig.parameters.keys())
                        for kw in node.keywords:
                            if kw.arg is not None:
                                self.assertIn(
                                    kw.arg,
                                    valid_params,
                                    f"{rel_path}:{node.lineno} passed unknown kwarg '{kw.arg}' to {fn_name}{sig}",
                                )

    def test_fastapi_middleware_uses_method_aware_protection(self) -> None:
        src = (REPO_ROOT / "web/app.py").read_text(encoding="utf-8")
        self.assertIn("security_manager.is_protected_request(request.method, path)", src)
        self.assertNotIn("security_manager.is_public_path(", src)

    def test_frontend_auth_bootstrap_fails_closed(self) -> None:
        app_tsx = (REPO_ROOT / "src/App.tsx").read_text(encoding="utf-8")
        auth_modal_tsx = (REPO_ROOT / "src/components/streak/AdminAuthModal.tsx").read_text(encoding="utf-8")
        self.assertIn("securityStatus !== null", app_tsx)
        self.assertIn("if (!canQueryProtectedApi)", app_tsx)
        self.assertIn("OperatorAuthGate", app_tsx)
        self.assertIn("required", auth_modal_tsx)

    def test_all_container_factories_instantiate_cleanly(self) -> None:
        from core.container import AppContainer, TenantConfig

        default_container = AppContainer()
        for name in sorted(default_container._factories.keys()):
            self.assertIsNotNone(default_container.get(name), f"Default factory failed: {name}")

        with tempfile.TemporaryDirectory() as tmp:
            tenant_container = AppContainer(TenantConfig(tenant_id="tenant_test", data_dir=Path(tmp)))
            for name in sorted(tenant_container._factories.keys()):
                self.assertIsNotNone(tenant_container.get(name), f"Tenant factory failed: {name}")

    def test_streak_meta_endpoint_returns_catalog(self) -> None:
        from web.service import hub_service

        dispatched = api_dispatch.dispatch_api_get("/api/streak/meta", {}, hub_service)
        self.assertIsNotNone(dispatched)
        status, body = dispatched
        self.assertEqual(status, 200)
        for key in ("visual_rules", "strategy_specs", "discover", "recent_backtests"):
            self.assertIn(key, body)


if __name__ == "__main__":
    unittest.main()
