"""
deploy/store.py
===============
SQLite persistence, schema migrations, runtime hydration, trade/alert logging,
and paginated serialization for strategy deployments (`DeploymentStore`).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from config import is_live_trading_enabled
from deploy.helpers import _now_ist
from indicators.toolkit import (
    CANONICAL_INDICATOR_BACKEND,
    available_backends,
    build_indicator_backend_manifest,
)

logger = logging.getLogger(__name__)


class DeploymentStore:
    """SQLite persistence & serialization collaborator for `DeploymentManager`."""

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS deployments (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    exec_mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    strategy_id TEXT NOT NULL,
                    strategy_mode TEXT NOT NULL,
                    exchange TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    initial_capital REAL NOT NULL,
                    cash REAL NOT NULL,
                    realized_pnl REAL NOT NULL DEFAULT 0,
                    unrealized_pnl REAL NOT NULL DEFAULT 0,
                    total_charges REAL NOT NULL DEFAULT 0,
                    spec_json TEXT NOT NULL,
                    created_at_ist TEXT NOT NULL,
                    updated_at_ist TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS deployment_positions (
                    deployment_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    qty INTEGER NOT NULL,
                    entry_price REAL NOT NULL,
                    last_price REAL NOT NULL,
                    highest_price REAL NOT NULL,
                    entry_charges REAL NOT NULL DEFAULT 0,
                    entry_at_ist TEXT NOT NULL,
                    active_stop REAL,
                    trail_steps INTEGER NOT NULL DEFAULT -1,
                    broker_stop_order_id TEXT DEFAULT '',
                    broker_stop_coid TEXT DEFAULT '',
                    broker_stop_trigger_price REAL,
                    broker_stop_limit_price REAL,
                    broker_stop_order_type TEXT DEFAULT '',
                    PRIMARY KEY (deployment_id, symbol)
                );
                CREATE TABLE IF NOT EXISTS deployment_trades (
                    id TEXT PRIMARY KEY,
                    deployment_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    qty INTEGER NOT NULL,
                    entry_price REAL NOT NULL,
                    exit_price REAL NOT NULL,
                    gross_pnl REAL NOT NULL,
                    charges REAL NOT NULL,
                    net_pnl REAL NOT NULL,
                    reason TEXT NOT NULL,
                    broker_order_id TEXT DEFAULT '',
                    executed_at_ist TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS actionable_alerts (
                    id TEXT PRIMARY KEY,
                    deployment_id TEXT NOT NULL,
                    deployment_name TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    exchange TEXT NOT NULL,
                    instrument_key TEXT DEFAULT '',
                    side TEXT NOT NULL,
                    qty INTEGER NOT NULL,
                    signal_price REAL NOT NULL,
                    reason TEXT NOT NULL,
                    product TEXT NOT NULL DEFAULT 'MIS',
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    broker_order_id TEXT DEFAULT '',
                    note TEXT DEFAULT '',
                    created_at_ist TEXT NOT NULL,
                    resolved_at_ist TEXT DEFAULT ''
                );
                """
            )
            # Non-destructive column migration for pre-existing deployments.db files
            pos_cols = {
                str(row["name"]).lower()
                for row in conn.execute("PRAGMA table_info(deployment_positions)").fetchall()
            }
            if "active_stop" not in pos_cols:
                conn.execute("ALTER TABLE deployment_positions ADD COLUMN active_stop REAL")
            if "trail_steps" not in pos_cols:
                conn.execute("ALTER TABLE deployment_positions ADD COLUMN trail_steps INTEGER NOT NULL DEFAULT -1")
            if "broker_stop_order_id" not in pos_cols:
                conn.execute("ALTER TABLE deployment_positions ADD COLUMN broker_stop_order_id TEXT DEFAULT ''")
            if "broker_stop_coid" not in pos_cols:
                conn.execute("ALTER TABLE deployment_positions ADD COLUMN broker_stop_coid TEXT DEFAULT ''")
            if "broker_stop_trigger_price" not in pos_cols:
                conn.execute("ALTER TABLE deployment_positions ADD COLUMN broker_stop_trigger_price REAL")
            if "broker_stop_limit_price" not in pos_cols:
                conn.execute("ALTER TABLE deployment_positions ADD COLUMN broker_stop_limit_price REAL")
            if "broker_stop_order_type" not in pos_cols:
                conn.execute("ALTER TABLE deployment_positions ADD COLUMN broker_stop_order_type TEXT DEFAULT ''")

    def _load_persisted_into_memory(self) -> None:
        """Load saved deployments as PAUSED on cold boot (never auto-fire live orders on reboot)."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM deployments ORDER BY created_at_ist DESC").fetchall()
            for r in rows:
                did = str(r["id"])
                status = str(r["status"])
                if status in {"RUNNING", "WARMING_UP"}:
                    status = "PAUSED"
                    conn.execute("UPDATE deployments SET status=?, updated_at_ist=? WHERE id=?", (status, _now_ist(), did))
                pos_rows = conn.execute(
                    "SELECT * FROM deployment_positions WHERE deployment_id=?",
                    (did,),
                ).fetchall()
                positions: Dict[str, Dict[str, Any]] = {}
                for pr in pos_rows:
                    pr_keys = set(pr.keys())
                    raw_stop = pr["active_stop"] if "active_stop" in pr_keys else None
                    raw_steps = pr["trail_steps"] if "trail_steps" in pr_keys else -1
                    raw_btrig = pr["broker_stop_trigger_price"] if "broker_stop_trigger_price" in pr_keys else None
                    raw_blim = pr["broker_stop_limit_price"] if "broker_stop_limit_price" in pr_keys else None
                    positions[str(pr["symbol"])] = {
                        "symbol": str(pr["symbol"]),
                        "qty": int(pr["qty"]),
                        "entry_price": float(pr["entry_price"]),
                        "last_price": float(pr["last_price"]),
                        "highest_price": float(pr["highest_price"]),
                        "entry_charges": float(pr["entry_charges"]),
                        "entry_at_ist": str(pr["entry_at_ist"]),
                        "active_stop": float(raw_stop) if raw_stop is not None else None,
                        "trail_steps": int(raw_steps) if raw_steps is not None else -1,
                        "broker_stop_order_id": str(pr["broker_stop_order_id"] or "") if "broker_stop_order_id" in pr_keys else "",
                        "broker_stop_coid": str(pr["broker_stop_coid"] or "") if "broker_stop_coid" in pr_keys else "",
                        "broker_stop_trigger_price": float(raw_btrig) if raw_btrig is not None else None,
                        "broker_stop_limit_price": float(raw_blim) if raw_blim is not None else None,
                        "broker_stop_order_type": str(pr["broker_stop_order_type"] or "") if "broker_stop_order_type" in pr_keys else "",
                    }
                spec = json.loads(str(r["spec_json"]))
                restored_keys: Dict[str, str] = dict(spec.get("resolved_instrument_keys") or {})
                try:
                    trading_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
                    syms_to_resolve = list(
                        dict.fromkeys(
                            [str(s).strip().upper() for s in (spec.get("symbols") or []) if s]
                            + [str(s).strip().upper() for s in positions.keys() if s]
                        )
                    )
                    missing_syms = [s for s in syms_to_resolve if not restored_keys.get(s)]
                    if missing_syms and hasattr(self, "_preresolve_keys"):
                        restored_keys.update(self._preresolve_keys(missing_syms, str(r["exchange"]), trading_broker))
                except Exception:
                    pass
                self._runtime[did] = {
                    "id": did,
                    "name": str(r["name"]),
                    "exec_mode": str(r["exec_mode"]),
                    "status": status,
                    "strategy_id": str(r["strategy_id"]),
                    "strategy_mode": str(r["strategy_mode"]),
                    "exchange": str(r["exchange"]),
                    "timeframe": str(r["timeframe"]),
                    "initial_capital": float(r["initial_capital"]),
                    "cash": float(r["cash"]),
                    "realized_pnl": float(r["realized_pnl"]),
                    "unrealized_pnl": float(r["unrealized_pnl"]),
                    "total_charges": float(r["total_charges"]),
                    "spec": spec,
                    "positions": positions,
                    "sym_state": {},
                    "instrument_keys": restored_keys,
                    "last_note": "Restored from disk (paused on startup for safety)." if status == "PAUSED" else "",
                    "error_count": 0,
                    "last_error": "",
                    "stale_alerted_syms": set(),
                    "created_at_ist": str(r["created_at_ist"]),
                    "updated_at_ist": str(r["updated_at_ist"]),
                    "stop_event": threading.Event(),
                    "thread": None,
                }

    def _persist_deployment_locked(self, rt: Dict[str, Any]) -> None:
        now = _now_ist()
        rt["updated_at_ist"] = now
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO deployments (
                    id, name, exec_mode, status, strategy_id, strategy_mode,
                    exchange, timeframe, initial_capital, cash, realized_pnl,
                    unrealized_pnl, total_charges, spec_json, created_at_ist, updated_at_ist
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status,
                    cash=excluded.cash,
                    realized_pnl=excluded.realized_pnl,
                    unrealized_pnl=excluded.unrealized_pnl,
                    total_charges=excluded.total_charges,
                    updated_at_ist=excluded.updated_at_ist
                """,
                (
                    rt["id"],
                    rt["name"],
                    rt["exec_mode"],
                    rt["status"],
                    rt["strategy_id"],
                    rt["strategy_mode"],
                    rt["exchange"],
                    rt["timeframe"],
                    rt["initial_capital"],
                    rt["cash"],
                    rt["realized_pnl"],
                    rt["unrealized_pnl"],
                    rt["total_charges"],
                    json.dumps(rt["spec"]),
                    rt["created_at_ist"],
                    now,
                ),
            )
            conn.execute("DELETE FROM deployment_positions WHERE deployment_id=?", (rt["id"],))
            for sym, pos in rt["positions"].items():
                conn.execute(
                    """
                    INSERT INTO deployment_positions (
                        deployment_id, symbol, qty, entry_price, last_price,
                        highest_price, entry_charges, entry_at_ist, active_stop, trail_steps,
                        broker_stop_order_id, broker_stop_coid, broker_stop_trigger_price,
                        broker_stop_limit_price, broker_stop_order_type
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rt["id"],
                        sym,
                        int(pos["qty"]),
                        float(pos["entry_price"]),
                        float(pos["last_price"]),
                        float(pos["highest_price"]),
                        float(pos.get("entry_charges", 0.0)),
                        str(pos.get("entry_at_ist") or now),
                        float(pos["active_stop"]) if pos.get("active_stop") is not None else None,
                        int(pos.get("trail_steps", -1)),
                        str(pos.get("broker_stop_order_id") or ""),
                        str(pos.get("broker_stop_coid") or ""),
                        float(pos["broker_stop_trigger_price"]) if pos.get("broker_stop_trigger_price") is not None else None,
                        float(pos["broker_stop_limit_price"]) if pos.get("broker_stop_limit_price") is not None else None,
                        str(pos.get("broker_stop_order_type") or ""),
                    ),
                )

    def _record_trade_db(
        self,
        *,
        deployment_id: str,
        symbol: str,
        side: str,
        qty: int,
        entry_price: float,
        exit_price: float,
        gross_pnl: float,
        charges: float,
        net_pnl: float,
        reason: str,
        broker_order_id: str = "",
    ) -> Dict[str, Any]:
        tid = f"tr-{uuid.uuid4().hex[:10]}"
        ts = _now_ist()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO deployment_trades (
                    id, deployment_id, symbol, side, qty, entry_price, exit_price,
                    gross_pnl, charges, net_pnl, reason, broker_order_id, executed_at_ist
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (tid, deployment_id, symbol, side, qty, entry_price, exit_price, gross_pnl, charges, net_pnl, reason, broker_order_id, ts),
            )
        return {
            "id": tid,
            "deployment_id": deployment_id,
            "symbol": symbol,
            "side": side,
            "qty": qty,
            "entry_price": round(entry_price, 2),
            "exit_price": round(exit_price, 2),
            "gross_pnl": round(gross_pnl, 2),
            "charges": round(charges, 2),
            "net_pnl": round(net_pnl, 2),
            "reason": reason,
            "broker_order_id": broker_order_id,
            "executed_at_ist": ts,
        }

    def _create_alert_db(
        self,
        *,
        deployment_id: str,
        deployment_name: str,
        symbol: str,
        exchange: str,
        instrument_key: str,
        side: str,
        qty: int,
        signal_price: float,
        reason: str,
        product: str,
    ) -> Dict[str, Any]:
        aid = f"alrt-{uuid.uuid4().hex[:10]}"
        ts = _now_ist()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO actionable_alerts (
                    id, deployment_id, deployment_name, symbol, exchange, instrument_key,
                    side, qty, signal_price, reason, product, status, created_at_ist
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (aid, deployment_id, deployment_name, symbol, exchange, instrument_key, side, qty, signal_price, reason, product, ts),
            )
        return {
            "id": aid,
            "deployment_id": deployment_id,
            "deployment_name": deployment_name,
            "symbol": symbol,
            "exchange": exchange,
            "instrument_key": instrument_key,
            "side": side,
            "qty": qty,
            "signal_price": round(signal_price, 2),
            "reason": reason,
            "product": product,
            "status": "PENDING",
            "broker_order_id": "",
            "note": "",
            "created_at_ist": ts,
            "resolved_at_ist": "",
        }

    # ── WebSocket Pub/Sub Listeners ──────────────────────────────────────


    def _serialize_deployment_locked(
        self,
        rt: Dict[str, Any],
        trades: List[Dict[str, Any]],
        orders: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        raw_positions = list(rt["positions"].values())
        positions: List[Dict[str, Any]] = []
        for p in raw_positions:
            q_val = int(p["qty"])
            t_steps = int(p.get("trail_steps", -1))
            a_stop = p.get("active_stop")
            positions.append(
                {
                    **p,
                    "side": "SHORT" if q_val < 0 else "LONG",
                    "active_stop": round(float(a_stop), 2) if a_stop is not None else None,
                    "trail_steps": t_steps,
                    "trail_armed": t_steps >= 0,
                }
            )
        equity = float(rt["cash"]) + sum(
            (abs(int(p["qty"])) * float(p["entry_price"]))
            + ((float(p["last_price"]) - float(p["entry_price"])) * int(p["qty"]))
            for p in raw_positions
        )
        net_pnl = float(rt["realized_pnl"]) + float(rt["unrealized_pnl"])
        ret_pct = (net_pnl / max(1.0, float(rt["initial_capital"]))) * 100.0
        dep_orders = orders if orders is not None else self._oms.list_orders(deployment_id=rt["id"], limit=40)
        return {
            "id": rt["id"],
            "name": rt["name"],
            "exec_mode": rt["exec_mode"],
            "status": rt["status"],
            "protection_mode": rt.get(
                "protection_mode",
                "tick_sl_tp" if rt["status"] == "PAUSED_PROTECTING" else ("running" if rt["status"] == "RUNNING" else "flat"),
            ),
            "entries_blocked": rt["status"] in {"PAUSED_PROTECTING", "PAUSED", "STOPPED"},
            "strategy_id": rt["strategy_id"],
            "strategy_name": rt["spec"].get("strategy_name") or rt["strategy_id"],
            "strategy_mode": rt["strategy_mode"],
            "symbols": list(rt["spec"].get("symbols") or []),
            "exchange": rt["exchange"],
            "product": rt["spec"].get("product", "MIS"),
            "evaluation_mode": rt["spec"].get("evaluation_mode", "completed_bar"),
            "timeframe": rt["timeframe"],
            "side": rt["spec"].get("side", "BUY"),
            "short_intraday_only": bool(rt["spec"].get("short_intraday_only", True)),
            "allocation_mode": rt["spec"].get("allocation_mode", "shared_pool"),
            "capital_per_trade": rt["spec"].get("capital_per_trade"),
            "max_open_positions": int(rt["spec"].get("max_open_positions") or 5),
            "charges_profile": rt["spec"].get("charges_profile", "zerodha"),
            "segment": rt["spec"].get("segment", "equity_intraday"),
            "indicator_backend": rt["spec"].get("indicator_backend", CANONICAL_INDICATOR_BACKEND),
            "backtest_indicator_backend": rt["spec"].get(
                "backtest_indicator_backend",
                rt["spec"].get("indicator_backend", CANONICAL_INDICATOR_BACKEND),
            ),
            "indicator_library_versions": rt["spec"].get("indicator_library_versions")
            or build_indicator_backend_manifest(
                rt["spec"].get("indicator_backend", CANONICAL_INDICATOR_BACKEND)
            )["library_versions"],
            "ta_backends": rt["spec"].get("ta_backends") or available_backends(),
            "warmup_bars_enforced": int(rt["spec"].get("warmup_bars_enforced") or 0),
            "stop_loss_pct": rt["spec"].get("stop_loss_pct", 0.0),
            "take_profit_pct": rt["spec"].get("take_profit_pct", 0.0),
            "trailing_sl_pct": rt["spec"].get("trailing_sl_pct", 0.0),
            "trail_trigger_pct": rt["spec"].get("trail_trigger_pct", 0.0),
            "trail_step_pct": rt["spec"].get("trail_step_pct", 0.0),
            "intraday_square_off_time": rt["spec"].get("intraday_square_off_time"),
            "initial_capital": round(float(rt["initial_capital"]), 2),
            "cash": round(float(rt["cash"]), 2),
            "equity": round(equity, 2),
            "realized_pnl": round(float(rt["realized_pnl"]), 2),
            "unrealized_pnl": round(float(rt["unrealized_pnl"]), 2),
            "net_pnl": round(net_pnl, 2),
            "return_pct": round(ret_pct, 2),
            "total_charges": round(float(rt["total_charges"]), 2),
            "open_positions_count": len(positions),
            "positions": positions,
            "orders_count": len(dep_orders),
            "orders": dep_orders[:200],
            "trades_count": len(trades),
            "trades": trades[:200],
            "last_note": rt.get("last_note", ""),
            "error_count": int(rt.get("error_count") or 0),
            "last_error": str(rt.get("last_error") or ""),
            "created_at_ist": rt["created_at_ist"],
            "updated_at_ist": rt["updated_at_ist"],
        }

    def get_deployment(self, deployment_id: str) -> Dict[str, Any]:
        with self._connect() as conn:
            trade_rows = conn.execute(
                "SELECT * FROM deployment_trades WHERE deployment_id=? ORDER BY executed_at_ist DESC LIMIT 200",
                (deployment_id,),
            ).fetchall()
            trades = [dict(r) for r in trade_rows]
        dep_orders = self._oms.list_orders(deployment_id=deployment_id, limit=200)
        with self._lock:
            rt = self._runtime.get(deployment_id)
            if not rt:
                raise ValueError(f"Deployment '{deployment_id}' not found.")
            return {"ok": True, "deployment": self._serialize_deployment_locked(rt, trades, dep_orders)}

    def list_deployments(
        self,
        *,
        orders_limit: int = 200,
        orders_offset: int = 0,
        trades_limit: int = 200,
        trades_offset: int = 0,
    ) -> Dict[str, Any]:
        eff_orders_limit = max(1, min(1000, int(orders_limit)))
        eff_orders_offset = max(0, int(orders_offset))
        eff_trades_limit = max(1, min(1000, int(trades_limit)))
        eff_trades_offset = max(0, int(trades_offset))

        with self._connect() as conn:
            total_trades_row = conn.execute("SELECT COUNT(*) AS cnt FROM deployment_trades").fetchone()
            total_trades_count = int(total_trades_row["cnt"] if total_trades_row else 0)
            dep_trade_counts = {
                str(r["deployment_id"]): int(r["cnt"])
                for r in conn.execute(
                    "SELECT deployment_id, COUNT(*) AS cnt FROM deployment_trades GROUP BY deployment_id"
                ).fetchall()
            }
            all_trades = conn.execute(
                "SELECT * FROM deployment_trades ORDER BY executed_at_ist DESC LIMIT ? OFFSET ?",
                (eff_trades_limit, eff_trades_offset),
            ).fetchall()
            alert_rows = conn.execute(
                "SELECT * FROM actionable_alerts ORDER BY created_at_ist DESC LIMIT 60"
            ).fetchall()

        with self._lock:
            dep_meta: Dict[str, Dict[str, str]] = {
                rt_id: {
                    "name": str(rt.get("name") or rt_id),
                    "exec_mode": str(rt.get("exec_mode") or "paper"),
                }
                for rt_id, rt in self._runtime.items()
            }

        total_orders_count = self._oms.count_orders()
        active_oms_orders_count = self._oms.count_orders(active_only=True)
        raw_orders = self._oms.list_orders(limit=eff_orders_limit, offset=eff_orders_offset)
        all_orders: List[Dict[str, Any]] = []
        orders_by_dep: Dict[str, List[Dict[str, Any]]] = {}
        for o in raw_orders:
            dep_id = str(o.get("deployment_id") or "")
            meta = dep_meta.get(dep_id)
            enriched_o = {
                **o,
                "deployment_name": meta["name"] if meta else ("Quick Order" if dep_id == "quick_order" else dep_id),
            }
            all_orders.append(enriched_o)
            orders_by_dep.setdefault(dep_id, []).append(enriched_o)

        all_trades_list: List[Dict[str, Any]] = []
        trades_by_dep: Dict[str, List[Dict[str, Any]]] = {}
        for tr in all_trades:
            d = dict(tr)
            dep_id = str(d["deployment_id"])
            meta = dep_meta.get(dep_id)
            d["deployment_name"] = meta["name"] if meta else dep_id
            d["exec_mode"] = meta["exec_mode"] if meta else "paper"
            all_trades_list.append(d)
            trades_by_dep.setdefault(dep_id, []).append(d)

        alerts = [dict(r) for r in alert_rows]
        pending_alerts = [a for a in alerts if a["status"] == "PENDING"]

        deployments: List[Dict[str, Any]] = []
        with self._lock:
            for rt in sorted(self._runtime.values(), key=lambda x: str(x["created_at_ist"]), reverse=True):
                serialized = self._serialize_deployment_locked(
                    rt,
                    trades_by_dep.get(rt["id"], []),
                    orders_by_dep.get(rt["id"], []),
                )
                dep_id = rt["id"]
                if dep_id in dep_trade_counts:
                    serialized["trades_count"] = max(int(serialized.get("trades_count") or 0), dep_trade_counts[dep_id])
                deployments.append(serialized)

        paper_deps = [d for d in deployments if d["exec_mode"] == "paper"]
        live_deps = [d for d in deployments if d["exec_mode"] != "paper"]

        return {
            "ok": True,
            "summary": {
                "total_deployments": len(deployments),
                "running_count": sum(1 for d in deployments if d["status"] == "RUNNING"),
                "paper_count": len(paper_deps),
                "live_count": len(live_deps),
                "paper_net_pnl": round(sum(d["net_pnl"] for d in paper_deps), 2),
                "live_net_pnl": round(sum(d["net_pnl"] for d in live_deps), 2),
                "total_charges": round(sum(d["total_charges"] for d in deployments), 2),
                "pending_alerts_count": len(pending_alerts),
                "active_oms_orders_count": active_oms_orders_count,
                "total_orders_count": total_orders_count,
                "total_trades_count": total_trades_count,
            },
            "deployments": deployments,
            "trades": all_trades_list,
            "total_trades_count": total_trades_count,
            "trades_limit": eff_trades_limit,
            "trades_offset": eff_trades_offset,
            "trades_truncated": (eff_trades_offset + len(all_trades_list)) < total_trades_count,
            "orders": all_orders,
            "total_orders_count": total_orders_count,
            "orders_limit": eff_orders_limit,
            "orders_offset": eff_orders_offset,
            "orders_truncated": (eff_orders_offset + len(all_orders)) < total_orders_count,
            "alerts": alerts,
            "pending_alerts": pending_alerts,
            "kill_switch": self._kill_switch.status(),
            "live_trading_enabled": is_live_trading_enabled(),
            "generated_at_ist": _now_ist(),
        }

