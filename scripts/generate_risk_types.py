#!/usr/bin/env python3
"""
scripts/generate_risk_types.py
==============================
Deterministic TypeScript contract generator for the AlgoDesk Risk Policy API.

Reads the canonical schema defined in `risk/schema.py` (using Pydantic v2 JSON
Schema when Pydantic is installed, and the identical `RISK_POLICY_FIELDS` spec
in lightweight stdlib environments) and emits `src/types/riskPolicy.generated.ts`.

Usage:
    python3 scripts/generate_risk_types.py          # write/update TS file
    python3 scripts/generate_risk_types.py --check  # exit 1 if TS file drifted
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from risk.schema import (  # noqa: E402
    PYDANTIC_AVAILABLE,
    RISK_POLICY_FIELDS,
    RiskLimitsPolicy,
    RiskLimitsUpdateRequest,
    WRITABLE_RISK_FIELDS,
)

OUTPUT_PATH = ROOT / "src" / "types" / "riskPolicy.generated.ts"


def _json_ts_literal(val: object) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    return json.dumps(val)


def render_typescript() -> str:
    # When Pydantic is installed, cross-check that the Pydantic model keys match
    # RISK_POLICY_FIELDS 1-to-1 so the generated TS can never drift from FastAPI.
    if PYDANTIC_AVAILABLE and RiskLimitsUpdateRequest is not None and RiskLimitsPolicy is not None:
        upd_schema = RiskLimitsUpdateRequest.model_json_schema()
        pol_schema = RiskLimitsPolicy.model_json_schema()
        upd_props = set(upd_schema.get("properties", {}).keys())
        pol_props = set(pol_schema.get("properties", {}).keys())
        expected_upd = set(WRITABLE_RISK_FIELDS)
        expected_pol = {f.name for f in RISK_POLICY_FIELDS}
        if upd_props != expected_upd:
            raise RuntimeError(
                f"RiskLimitsUpdateRequest fields drifted: {sorted(upd_props)} != {sorted(expected_upd)}"
            )
        if pol_props != expected_pol:
            raise RuntimeError(
                f"RiskLimitsPolicy fields drifted: {sorted(pol_props)} != {sorted(expected_pol)}"
            )
        if upd_schema.get("additionalProperties") is not False:
            raise RuntimeError("RiskLimitsUpdateRequest must enforce extra='forbid' (additionalProperties: false).")

    lines: List[str] = [
        "/*",
        " * AUTO-GENERATED FILE — DO NOT EDIT MANUALLY.",
        " * Source of truth: risk/schema.py (Pydantic RiskLimitsPolicy / RiskLimitsUpdateRequest)",
        " * Regenerate via:  python3 scripts/generate_risk_types.py",
        " */",
        "",
        "/** Effective risk policy returned by GET /api/analytics/risk and POST /api/analytics/risk. */",
        "export interface RiskLimitsPolicy {",
    ]
    for f in RISK_POLICY_FIELDS:
        lines.append(f"  /** {f.description} */")
        lines.append(f"  {f.name}: {f.ts_type};")
    lines.append("}")
    lines.append("")

    lines.append(
        "/** Strict write payload accepted by POST /api/analytics/risk (unknown fields rejected with HTTP 422). */"
    )
    lines.append("export interface RiskLimitsUpdateRequest {")
    for f in RISK_POLICY_FIELDS:
        if not f.writable:
            continue
        lines.append(f"  /** {f.description} */")
        lines.append(f"  {f.name}?: {f.ts_type};")
    lines.append("}")
    lines.append("")

    lines.append("export const WRITABLE_RISK_LIMIT_KEYS = [")
    for f in RISK_POLICY_FIELDS:
        if f.writable:
            lines.append(f"  '{f.name}',")
    lines.append("] as const;")
    lines.append("")

    lines.append("export type WritableRiskLimitKey = (typeof WRITABLE_RISK_LIMIT_KEYS)[number];")
    lines.append("")

    lines.append("export const DEFAULT_RISK_LIMITS_POLICY: RiskLimitsPolicy = {")
    for f in RISK_POLICY_FIELDS:
        lines.append(f"  {f.name}: {_json_ts_literal(f.default)},")
    lines.append("};")
    lines.append("")

    lines.extend(
        [
            "export interface RiskTelemetry {",
            "  capital_base_inr: number;",
            "  available_margin_inr: number;",
            "  used_margin_inr: number;",
            "  open_positions_count: number;",
            "  open_orders_count: number;",
            "  pending_order_exposure_inr: number;",
            "  gross_exposure_inr: number;",
            "  exposure_utilization_pct: number;",
            "  daily_pnl_inr: number;",
            "  daily_loss_inr: number;",
            "  daily_loss_utilization_pct: number;",
            "  max_single_position_pct: number;",
            "}",
            "",
            "export interface RiskBreach {",
            "  rule: string;",
            "  severity: string;",
            "  message: string;",
            "}",
            "",
            "export interface RiskKillSwitchState {",
            "  engaged: boolean;",
            "  reason?: string;",
            "  engaged_at_ist?: string | null;",
            "  updated_at_ist?: string | null;",
            "}",
            "",
            "export interface RiskEvaluationResponse {",
            "  ok: boolean;",
            "  trading_broker: string;",
            "  broker_connected: boolean;",
            "  broker_note: string;",
            "  limits: RiskLimitsPolicy;",
            "  telemetry: RiskTelemetry;",
            "  breaches: RiskBreach[];",
            "  status: 'HEALTHY' | 'STANDBY' | 'BREACHED' | string;",
            "  kill_switch: RiskKillSwitchState;",
            "  kill_switch_auto_triggered?: boolean;",
            "  evaluated_at_ist: string;",
            "}",
            "",
        ]
    )

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate TypeScript Risk Policy contract from risk/schema.py")
    parser.add_argument("--check", action="store_true", help="Verify generated TS file is up-to-date")
    args = parser.parse_args()

    rendered = render_typescript()
    if args.check:
        if not OUTPUT_PATH.exists():
            print(f"Missing generated file: {OUTPUT_PATH}", file=sys.stderr)
            return 1
        current = OUTPUT_PATH.read_text(encoding="utf-8")
        if current != rendered:
            print(
                f"{OUTPUT_PATH} is out of date with risk/schema.py. Run: python3 scripts/generate_risk_types.py",
                file=sys.stderr,
            )
            return 1
        print(f"OK: {OUTPUT_PATH} matches risk/schema.py")
        return 0

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(rendered, encoding="utf-8")
    print(f"Generated {OUTPUT_PATH} ({len(rendered)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
