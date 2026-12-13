"""
tests/test_risk_limits_contract.py
==================================
API & schema contract tests for Portfolio Risk Limits (N-01):
  1. Round-trips every writable risk policy field through POST + GET /api/analytics/risk
     and verifies effective_max_order_value_inr is computed & returned.
  2. Rejects unknown, legacy, phantom, and read-only fields with HTTP 422 (extra="forbid")
     without mutating any persisted limits (atomic rejection).
  3. Validates numeric bounds, non-boolean type enforcement, and finite-number guards.
  4. Verifies persisted limits immediately govern pre-trade `check_entry()` enforcement.
  5. Verifies generated TypeScript schema parity (`scripts/generate_risk_types.py --check`),
     single Pydantic model import in `web/app.py`, and zero phantom/legacy keys in UI.
"""

from __future__ import annotations

import ast
import http.client
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Tuple

from core.audit import AuditTrail
from core.preflight import KillSwitchController
from risk.limits import RiskLimitManager, risk_limit_manager
from risk.schema import (
    PYDANTIC_AVAILABLE,
    RISK_POLICY_FIELDS,
    WRITABLE_RISK_FIELDS,
    RiskLimitsValidationError,
    compute_effective_max_order_value,
    validate_risk_limits_update,
)
from web.local_server import _StdlibBrokerHandler
from web.security import security_manager

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestRiskLimitsSchemaAndEnforcement(unittest.TestCase):
    """Direct schema validation & pre-trade enforcement contract tests."""

    def test_validate_accepts_every_writable_field(self) -> None:
        payload = {
            "total_capital_inr": 1250000.0,
            "max_capital_per_trade_pct": 8.5,
            "max_gross_exposure_inr": 900000.0,
            "max_daily_loss_inr": 25000.0,
            "max_open_positions": 7,
            "min_margin_buffer_pct": 18.0,
            "auto_engage_kill_switch": False,
            "flatten_on_kill_switch": True,
        }
        self.assertEqual(set(payload.keys()), set(WRITABLE_RISK_FIELDS))
        cleaned = validate_risk_limits_update(payload)
        self.assertEqual(cleaned, payload)

    def test_validate_rejects_legacy_and_phantom_fields(self) -> None:
        legacy_ui_payload = {
            "capital": 1000000,
            "max_order_value": 100000,
            "max_total_exposure": 500000,
            "max_daily_loss": 20000,
            "max_open_positions": 3,
            "max_symbol_exposure_pct": 25,
            "max_orders_per_minute": 10,
        }
        with self.assertRaises(RiskLimitsValidationError) as ctx:
            validate_risk_limits_update(legacy_ui_payload)
        self.assertEqual(
            set(ctx.exception.unknown_fields),
            {
                "capital",
                "max_order_value",
                "max_total_exposure",
                "max_daily_loss",
                "max_symbol_exposure_pct",
                "max_orders_per_minute",
            },
        )

    def test_validate_rejects_readonly_and_out_of_range_and_bad_types(self) -> None:
        bad_cases = [
            {"effective_max_order_value_inr": 100000},
            {"updated_at_ist": "2026-12-12T10:00:00+05:30"},
            {"total_capital_inr": 0},
            {"total_capital_inr": -50000},
            {"max_capital_per_trade_pct": 0.05},
            {"max_capital_per_trade_pct": 105.0},
            {"max_gross_exposure_inr": -1},
            {"max_daily_loss_inr": 0},
            {"max_open_positions": 0},
            {"max_open_positions": True},
            {"total_capital_inr": True},
            {"min_margin_buffer_pct": -1.0},
            {"min_margin_buffer_pct": 96.0},
            {"auto_engage_kill_switch": "yes"},
            {"total_capital_inr": float("nan")},
            {"total_capital_inr": float("inf")},
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(RiskLimitsValidationError):
                    validate_risk_limits_update(bad)

    def test_pydantic_model_forbids_extra_when_installed(self) -> None:
        if not PYDANTIC_AVAILABLE:
            self.skipTest("pydantic not installed in this Python runtime")
        from pydantic import ValidationError
        from risk.schema import RiskLimitsUpdateRequest

        with self.assertRaises(ValidationError):
            RiskLimitsUpdateRequest.model_validate({"capital": 500000, "max_open_positions": 3})

        model = RiskLimitsUpdateRequest.model_validate(
            {
                "total_capital_inr": 800000,
                "max_capital_per_trade_pct": 12.5,
                "max_gross_exposure_inr": 600000,
                "max_daily_loss_inr": 18000,
                "max_open_positions": 4,
                "min_margin_buffer_pct": 15.0,
                "auto_engage_kill_switch": False,
                "flatten_on_kill_switch": True,
            }
        )
        self.assertEqual(set(model.model_dump(exclude_none=True).keys()), set(WRITABLE_RISK_FIELDS))

    def test_saved_limits_immediately_govern_pretrade_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mgr = RiskLimitManager(
                limits_file=tmp_path / "risk_limits.json",
                audit=AuditTrail(db_path=tmp_path / "audit.db"),
                kill_switch=KillSwitchController(state_file=tmp_path / "kill_switch.json"),
            )

            saved = mgr.save_limits(
                {
                    "total_capital_inr": 200000.0,
                    "max_capital_per_trade_pct": 10.0,  # effective cap = ₹20,000
                    "max_gross_exposure_inr": 50000.0,
                    "max_daily_loss_inr": 4000.0,
                    "max_open_positions": 2,
                    "min_margin_buffer_pct": 20.0,
                    "auto_engage_kill_switch": False,
                },
                actor="contract_test",
            )
            self.assertEqual(saved["effective_max_order_value_inr"], 20000.0)

            # 1) Allowed order within every saved cap (notional ₹15,000)
            ok = mgr.check_entry(
                symbol="SBIN",
                quantity=20,
                price=750.0,
                current_open_positions=1,
                current_gross_exposure_inr=20000.0,
                daily_loss_inr=1000.0,
                available_margin_inr=50000.0,
            )
            self.assertTrue(ok["allowed"], ok["reasons"])

            # 2) Exceeds per-trade notional cap (₹25,000 > ₹20,000)
            over_trade = mgr.check_entry(
                symbol="SBIN",
                quantity=25,
                price=1000.0,
                current_open_positions=0,
                current_gross_exposure_inr=0.0,
                daily_loss_inr=0.0,
                available_margin_inr=100000.0,
            )
            self.assertFalse(over_trade["allowed"])

            # 3) Exceeds max_gross_exposure_inr (₹40,000 + ₹15,000 = ₹55,000 > ₹50,000)
            over_gross = mgr.check_entry(
                symbol="SBIN",
                quantity=20,
                price=750.0,
                current_open_positions=1,
                current_gross_exposure_inr=40000.0,
                daily_loss_inr=0.0,
                available_margin_inr=100000.0,
            )
            self.assertFalse(over_gross["allowed"])

            # 4) Exceeds max_open_positions (2 >= 2)
            over_pos = mgr.check_entry(
                symbol="SBIN",
                quantity=10,
                price=500.0,
                current_open_positions=2,
                current_gross_exposure_inr=10000.0,
                daily_loss_inr=0.0,
                available_margin_inr=100000.0,
            )
            self.assertFalse(over_pos["allowed"])

            # 5) Exceeds max_daily_loss_inr (₹4,500 >= ₹4,000)
            over_loss = mgr.check_entry(
                symbol="SBIN",
                quantity=10,
                price=500.0,
                current_open_positions=0,
                current_gross_exposure_inr=0.0,
                daily_loss_inr=4500.0,
                available_margin_inr=100000.0,
            )
            self.assertFalse(over_loss["allowed"])

            # 6) Breaches min_margin_buffer_pct (20% of ₹20,000 = ₹4,000 reserve => ₹16,000 deployable; ₹18,000 order blocked)
            over_buf = mgr.check_entry(
                symbol="SBIN",
                quantity=18,
                price=1000.0,
                current_open_positions=0,
                current_gross_exposure_inr=0.0,
                daily_loss_inr=0.0,
                available_margin_inr=20000.0,
            )
            self.assertFalse(over_buf["allowed"])


class TestRiskLimitsHttpApiContract(unittest.TestCase):
    """End-to-end HTTP contract tests for GET and POST /api/analytics/risk."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_explicit_path = risk_limit_manager._explicit_path
        risk_limit_manager._explicit_path = Path(self._tmpdir.name) / "risk_limits.json"

        self._orig_auth_enforced = security_manager.is_auth_enforced
        self._orig_verify_bearer = security_manager.verify_bearer
        security_manager.is_auth_enforced = lambda: False  # type: ignore[method-assign]
        security_manager.verify_bearer = lambda _h: True  # type: ignore[method-assign]

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _StdlibBrokerHandler)
        self._port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3.0)
        security_manager.is_auth_enforced = self._orig_auth_enforced  # type: ignore[method-assign]
        security_manager.verify_bearer = self._orig_verify_bearer  # type: ignore[method-assign]
        risk_limit_manager._explicit_path = self._orig_explicit_path
        self._tmpdir.cleanup()

    def _request(self, method: str, path: str, body: Any = None) -> Tuple[int, Dict[str, Any]]:
        conn = http.client.HTTPConnection("127.0.0.1", self._port, timeout=10)
        headers: Dict[str, str] = {}
        raw_body = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(raw_body))
        conn.request(method, path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        payload = json.loads(resp.read().decode("utf-8"))
        status = resp.status
        conn.close()
        return status, payload

    def test_round_trip_every_field_via_post_and_get(self) -> None:
        # Initial GET returns effective policy including derived effective_max_order_value_inr
        status_init, body_init = self._request("GET", "/api/analytics/risk")
        self.assertEqual(status_init, 200)
        self.assertTrue(body_init["ok"])
        init_limits = body_init["limits"]
        for field in RISK_POLICY_FIELDS:
            self.assertIn(field.name, init_limits)
        self.assertEqual(
            init_limits["effective_max_order_value_inr"],
            compute_effective_max_order_value(
                init_limits["total_capital_inr"],
                init_limits["max_capital_per_trade_pct"],
            ),
        )

        # POST every single writable field with non-default values
        update = {
            "total_capital_inr": 1500000.0,
            "max_capital_per_trade_pct": 12.5,
            "max_gross_exposure_inr": 1100000.0,
            "max_daily_loss_inr": 35000.0,
            "max_open_positions": 9,
            "min_margin_buffer_pct": 17.5,
            "auto_engage_kill_switch": False,
            "flatten_on_kill_switch": True,
        }
        status_post, body_post = self._request("POST", "/api/analytics/risk", update)
        self.assertEqual(status_post, 200, body_post)
        for key, expected in update.items():
            self.assertEqual(body_post["limits"][key], expected, f"POST echo mismatch for {key}")
        self.assertEqual(body_post["limits"]["effective_max_order_value_inr"], 187500.0)
        self.assertIsNotNone(body_post["limits"]["updated_at_ist"])

        # Subsequent GET returns exact persisted policy for every single field
        status_get, body_get = self._request("GET", "/api/analytics/risk")
        self.assertEqual(status_get, 200)
        for key, expected in update.items():
            self.assertEqual(body_get["limits"][key], expected, f"GET round-trip mismatch for {key}")
        self.assertEqual(body_get["limits"]["effective_max_order_value_inr"], 187500.0)
        self.assertIn("telemetry", body_get)
        self.assertIn("breaches", body_get)

    def test_post_rejects_unknown_legacy_and_phantom_fields_with_422_atomically(self) -> None:
        # Establish baseline policy
        baseline = {
            "total_capital_inr": 600000.0,
            "max_capital_per_trade_pct": 10.0,
            "max_gross_exposure_inr": 450000.0,
            "max_daily_loss_inr": 12000.0,
            "max_open_positions": 6,
            "min_margin_buffer_pct": 15.0,
            "auto_engage_kill_switch": True,
            "flatten_on_kill_switch": False,
        }
        status_ok, _ = self._request("POST", "/api/analytics/risk", baseline)
        self.assertEqual(status_ok, 200)

        # Send exact legacy broken UI payload (6 unknown/phantom keys + 1 valid key)
        broken_ui_payload = {
            "capital": 1000000,
            "max_order_value": 100000,
            "max_total_exposure": 500000,
            "max_daily_loss": 20000,
            "max_open_positions": 3,
            "max_symbol_exposure_pct": 25,
            "max_orders_per_minute": 10,
        }
        status_err, body_err = self._request("POST", "/api/analytics/risk", broken_ui_payload)
        self.assertEqual(status_err, 422, body_err)
        self.assertIn("unknown_fields", body_err)
        self.assertEqual(
            set(body_err["unknown_fields"]),
            {
                "capital",
                "max_order_value",
                "max_total_exposure",
                "max_daily_loss",
                "max_symbol_exposure_pct",
                "max_orders_per_minute",
            },
        )

        # Verify atomic rejection: even the 1 valid field (`max_open_positions: 3`) was NOT saved!
        status_after, body_after = self._request("GET", "/api/analytics/risk")
        self.assertEqual(status_after, 200)
        for key, expected in baseline.items():
            self.assertEqual(body_after["limits"][key], expected, f"Policy mutated on 422 for {key}")


class TestSchemaAndFrontendParity(unittest.TestCase):
    """Static parity guards preventing UI/API drift or phantom limits from returning."""

    def test_generated_typescript_types_are_up_to_date(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "generate_risk_types.py"), "--check"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_fastapi_uses_canonical_risk_schema_model(self) -> None:
        src = (REPO_ROOT / "web" / "app.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        local_defs = [
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef) and node.name == "RiskLimitsUpdateRequest"
        ]
        self.assertEqual(local_defs, [], "web/app.py must import RiskLimitsUpdateRequest from risk.schema")
        self.assertIn("from risk.schema import", src)
        self.assertIn("RiskLimitsUpdateRequest", src)

    def test_ui_has_zero_phantom_or_legacy_risk_field_names(self) -> None:
        forbidden = (
            "max_symbol_exposure_pct",
            "max_orders_per_minute",
            "max_order_value",
            "max_total_exposure",
        )
        for rel in ("src/components/streak/RiskLimitsView.tsx", "src/components/AnalyticsConsole.tsx"):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for bad in forbidden:
                # Allow effective_max_order_value_inr (the real derived read-only field)
                cleaned = text.replace("effective_max_order_value_inr", "")
                self.assertNotIn(bad, cleaned, f"{rel} still references phantom/legacy field '{bad}'")


if __name__ == "__main__":
    unittest.main()
