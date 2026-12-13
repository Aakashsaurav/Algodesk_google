"""
deploy/manager.py
=================
Unified Strategy Deployment Engine: Backtest -> Paper Trade -> Live Trade.

Latency & Safety Architecture:
- Warmup Once: Downloads missing canonical (`1minute` / `1day`) bars once via
  `HistoricalDataManager` when deployed.
- Shared Broker WebSocket: Subscribes deployed symbols onto `feed_manager` under
  the isolated `"deploy"` scope so zero extra WebSocket connections are opened
  and zero REST polling happens while the Broker WS is live.
- Pre-Resolution at Deploy Time: Resolves every symbol's `instrument_key` once
  at deployment start so order triggers never touch SQLite during signal dispatch.
- Isolated Worker Thread: Evaluates strategies on a dedicated worker thread —
  never inside `core/broker_ws.py`'s binary decode receive loop.
- Three Deployment Execution Modes:
    1. `paper`: Virtual fills at live LTP with authentic 2026 Indian charges
       (`charges.calculator`), real-time MTM P&L, SL / TP / TSL enforcement.
    2. `live_alert` (Streak 1-Click Actionable Alerts): Generates a `PENDING`
       actionable order alert pushed immediately over `/ws/deployments`; operator
       clicks **Execute Order** (`approve_alert`) or **Dismiss** (`dismiss_alert`).
    3. `live_auto` (Gated Auto-Execute): Automatically validates every signal
       against `kill_switch_controller` and `risk_limit_manager.validate_order()`
       before routing to the active trading broker adapter (`upstox` / `zerodha`)
       and recording an immutable SEBI SHA-256 audit entry.
- SQLite Persistence (`data/deployments.db`): Persists deployments, positions,
  filled trades, and actionable alerts cleanly across restarts.
"""

from __future__ import annotations

import hashlib
import json
import logging
import queue
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from backtest.base import BacktestStrategy
from backtest.registry import StrategyRegistry, strategy_registry
from backtest.risk_rules import (
    compute_step_trailing_stop,
    extract_bar_hhmm_ist,
    format_step_stop_reason,
    initial_stop_price,
    is_intraday_timeframe,
    parse_hhmm,
    resolve_effective_entry_side,
)
from broker.base import (
    BrokerBase,
    InstrumentContract,
    OrderRequest,
    OrderStatus,
    build_position_identity,
    make_broker_tag,
)
from broker.registry import BrokerRegistry, SelectionStore
from charges.calculator import ChargeBreakdown, ChargesConfig, charges_engine
from config import IST_TZ, config, is_live_trading_enabled
from core.audit import AuditTrail, audit_trail
from core.feed_manager import HotStandbyFeedManager, feed_manager
from core.historical import (
    HistoricalDataManager,
    historical_data_manager,
    normalize_timeframe,
    resample_ohlcv_rows,
    resolve_base_timeframe,
)
from core.instruments import InstrumentIndex, instrument_index
from core.preflight import KillSwitchController, kill_switch_controller
from execution.oms import OrderManagementSystem, PaperExecutionAdapter, oms_manager
from execution.simulator import (
    DEFAULT_DERIVATIVE_MARKET_PROTECTION_PCT,
    DEFAULT_EQUITY_MARKET_PROTECTION_PCT,
    EMERGENCY_FLATTEN_PROTECTION_PCT,
    compute_marketable_limit_price,
    simulate_order_fill,
)
from indicators.toolkit import (
    CANONICAL_INDICATOR_BACKEND,
    IndicatorToolkit,
    available_backends,
    build_indicator_backend_manifest,
    compute_min_warmup_bars,
    resolve_indicator_backend,
)
from notifications.telegram import TelegramNotifier, telegram_notifier


class RiskInputUnavailableError(RuntimeError):
    """Raised when an authoritative risk input (DB P&L, broker positions/funds/orders) fails to load (C-07)."""

    def __init__(self, message: str, *, failures: Optional[List[str]] = None) -> None:
        super().__init__(message)
        self.failures: List[str] = list(failures or [message])
from risk.limits import RiskLimitManager, RiskWatchdog, risk_limit_manager, risk_watchdog
from rules.engine import compile_visual_strategy, visual_rule_store
from screener.engine import compute_auto_lookback_days
from screener.live_engine import merge_live_tick_into_candles

logger = logging.getLogger(__name__)


def _now_ist() -> str:
    return datetime.now(tz=IST_TZ).isoformat(timespec="seconds")


def _deterministic_client_order_id(
    deployment_id: str,
    symbol: str,
    side: str,
    purpose: str,
    intent_key: str,
) -> str:
    """
    Build a deterministic, unique 20-char client_order_id per trading intent so
    repeated ticks or retries collapse cleanly in OMS & fit Zerodha's 20-char tag.
    """
    raw = f"{deployment_id}:{symbol.upper()}:{side.upper()}:{purpose.upper()}:{intent_key}"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return f"adk-{digest}"


_TIMEFRAME_MAX_LATENCY_SEC: Dict[str, float] = {
    "1minute": 15.0,
    "3minute": 30.0,
    "5minute": 30.0,
    "15minute": 60.0,
    "30minute": 90.0,
    "1hour": 120.0,
    "1day": 180.0,
}


def _quote_age_seconds(quote: Dict[str, Any], now_ist: Optional[datetime] = None) -> Optional[float]:
    """
    Return age in seconds of a live quote using its authentic exchange/provider
    source timestamp (`source_timestamp_ist`, `exchange_timestamp`, `ts_ist`,
    `timestamp`, `epoch_ms`, `ltt_ms`). Returns None when no valid source
    timestamp is present (callers MUST treat None as unknown/fail-closed).
    """
    now = now_ist or datetime.now(tz=IST_TZ)
    for key in ("source_timestamp_ist", "exchange_timestamp", "ts_ist", "timestamp", "quote_ts", "updated_at_ist"):
        raw = quote.get(key)
        if not raw:
            continue
        if isinstance(raw, (int, float)):
            val = float(raw)
            if val > 1e12:
                val /= 1000.0
            dt = datetime.fromtimestamp(val, tz=timezone.utc).astimezone(IST_TZ)
            return max(0.0, (now - dt).total_seconds())
        text = str(raw).strip()
        if not text:
            continue
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST_TZ)
            return max(0.0, (now - dt.astimezone(IST_TZ)).total_seconds())
        except Exception:
            continue
    for key in ("epoch_ms", "ltt_ms"):
        raw_ms = quote.get(key)
        if raw_ms is not None:
            try:
                val = float(raw_ms)
                if val > 1e12:
                    val /= 1000.0
                dt = datetime.fromtimestamp(val, tz=timezone.utc).astimezone(IST_TZ)
                return max(0.0, (now - dt).total_seconds())
            except Exception:
                continue
    return None


def _evaluate_quote_freshness(
    quote: Dict[str, Any],
    *,
    timeframe: str = "5minute",
    exec_mode: str = "paper",
    max_quote_age_sec: Optional[float] = None,
    now_ist: Optional[datetime] = None,
    ws_feed_age_sec: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Fail-closed market-data freshness & execution-grade gate (C-03 / Finding 4).
    - Rejects Yahoo/delayed daily quotes (`execution_grade is False` or `source == 'yfinance'`)
      for `live_auto` entries.
    - Never treats missing/unparseable timestamps (`age is None`) as fresh for live entries.
    - Enforces timeframe-aware maximum permissible feed latency.
    - On an actively streaming Broker WebSocket (`transport == 'broker_websocket'` with
      `ws_feed_age_sec <= limit_sec`), a quieter NSE stock whose last exchange trade (`ltt`)
      was >30s ago is still at the exact live market price (not a stale/lagging feed), as
      long as the quote timestamp is from the active session (<= 900s).
    """
    tf_key = normalize_timeframe(timeframe or "5minute")
    default_limit = _TIMEFRAME_MAX_LATENCY_SEC.get(tf_key, 30.0)
    limit_sec = float(max_quote_age_sec) if max_quote_age_sec is not None else default_limit
    src = str(quote.get("source") or "").strip().lower()
    quality = str(quote.get("feed_quality") or "").strip().lower()
    transport = str(quote.get("transport") or "").strip().lower()
    exec_grade = quote.get("execution_grade")
    if exec_grade is None:
        exec_grade = src not in {"yfinance", "yahoo"} and quality not in {"delayed_daily", "unsupported"}
    else:
        exec_grade = bool(exec_grade)

    is_live_auto = str(exec_mode or "").strip().lower() == "live_auto"
    if is_live_auto and (not exec_grade or src in {"yfinance", "yahoo"}):
        return {
            "fresh": False,
            "status": "delayed_non_execution_grade",
            "age_sec": _quote_age_seconds(quote, now_ist=now_ist),
            "max_age_sec": limit_sec,
            "reason": (
                f"Feed source '{src or 'unknown'}' ({quality or 'non-execution'}) is not execution-grade; "
                f"live automated entries require an authenticated broker real-time feed."
            ),
        }

    age = _quote_age_seconds(quote, now_ist=now_ist)
    if age is None:
        # C-06 / C-07: Fail closed for BOTH live_auto and paper when quote timestamp is missing/unparseable
        return {
            "fresh": False,
            "status": "unknown",
            "age_sec": None,
            "max_age_sec": limit_sec,
            "reason": (
                "Quote is missing a verifiable exchange/source timestamp; "
                f"blocking new {exec_mode} entry (fail-closed)."
            ),
        }

    if age > limit_sec:
        # On a live, actively streaming Broker WebSocket, mid/small-cap stocks can go 30-120s
        # between individual exchange trades while the WS feed itself is receiving frames <1s ago.
        ws_live_healthy = (
            transport == "broker_websocket"
            and ws_feed_age_sec is not None
            and float(ws_feed_age_sec) <= max(limit_sec, 30.0)
            and age <= 900.0
        )
        if ws_live_healthy:
            return {
                "fresh": True,
                "status": "fresh_ws_quiet",
                "age_sec": round(float(ws_feed_age_sec), 2),
                "max_age_sec": limit_sec,
                "reason": "",
            }
        return {
            "fresh": False,
            "status": "stale",
            "age_sec": round(age, 2),
            "max_age_sec": limit_sec,
            "reason": f"Stale quote ({int(age)}s > {int(limit_sec)}s max latency for {tf_key}); blocking new entries.",
        }
    return {
        "fresh": True,
        "status": "fresh",
        "age_sec": round(age, 2),
        "max_age_sec": limit_sec,
        "reason": "",
    }


class DeploymentManager:
    """Manages concurrent Paper Trade & Live Trade strategy deployments."""

    def __init__(
        self,
        *,
        db_path: Optional[Path] = None,
        hist_manager: Optional[HistoricalDataManager] = None,
        registry: Optional[StrategyRegistry] = None,
        feed_mgr: Optional[HotStandbyFeedManager] = None,
        instruments: Optional[InstrumentIndex] = None,
        risk_mgr: Optional[RiskLimitManager] = None,
        kill_switch: Optional[KillSwitchController] = None,
        audit: Optional[AuditTrail] = None,
        selection_store: Optional[SelectionStore] = None,
        oms: Optional[OrderManagementSystem] = None,
        broker_resolver: Optional[Callable[[str], BrokerBase]] = None,
        watchdog: Optional[RiskWatchdog] = None,
        notifier: Optional[TelegramNotifier] = None,
        require_live_env_lock: bool = True,
    ) -> None:
        self._db_path = db_path or (config.DATA_DIR / "deployments.db")
        self._hist = hist_manager or historical_data_manager
        self._registry = registry or strategy_registry
        self._feed = feed_mgr or feed_manager
        self._instruments = instruments or instrument_index
        self._risk = risk_mgr or risk_limit_manager
        self._kill_switch = kill_switch or kill_switch_controller
        self._audit = audit or audit_trail
        self._selections = selection_store or SelectionStore()
        self._oms = oms or (
            OrderManagementSystem(db_path=self._db_path.parent / "oms.db", audit=self._audit)
            if db_path is not None
            else oms_manager
        )
        self._broker_resolver = broker_resolver or BrokerRegistry.get
        self._watchdog = watchdog or risk_watchdog
        self._notifier = notifier or telegram_notifier
        self._require_live_env_lock = require_live_env_lock
        self._paper_adapter = PaperExecutionAdapter(profile="realistic_spread")

        self._lock = threading.RLock()
        self._listeners: Set[queue.Queue] = set()
        self._runtime: Dict[str, Dict[str, Any]] = {}  # deployment_id -> live state & threads
        self._init_db()
        self._load_persisted_into_memory()
        try:
            self._kill_switch.register_engage_handler(self.on_kill_switch_engaged)
        except Exception as exc:
            logger.debug("Kill-switch engage handler registration skipped: %s", exc)

    # ── SQLite Persistence ───────────────────────────────────────────────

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
                    "instrument_keys": {},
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

    def register_listener(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=32)
        with self._lock:
            self._listeners.add(q)
        return q

    def unregister_listener(self, q: queue.Queue) -> None:
        with self._lock:
            self._listeners.discard(q)

    def _broadcast(self, event_type: str, extra: Optional[Dict[str, Any]] = None) -> None:
        snapshot = self.list_deployments()
        msg = {"type": event_type, **snapshot, **(extra or {})}
        with self._lock:
            listeners = list(self._listeners)
        for q in listeners:
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                q.put_nowait(msg)
            except Exception:
                pass

    # ── Strategy & Instrument Helpers ────────────────────────────────────

    def _build_strategy(self, spec: Dict[str, Any]):
        rule_def = spec.get("rule_def")
        if rule_def is not None:
            return compile_visual_strategy(rule_def), "visual"
        sid = str(spec.get("strategy_id") or spec.get("strategy") or "ema_crossover")
        try:
            return self._registry.create(sid), "python"
        except Exception:
            saved = visual_rule_store.get(sid)
            if saved is not None:
                return compile_visual_strategy(saved), "visual"
            raise

    def _charges_cfg_for(self, spec: Dict[str, Any]) -> ChargesConfig:
        raw_seg = str(spec.get("segment") or "equity_intraday").strip().lower()
        raw_prod = str(spec.get("product") or "").strip().upper()
        if raw_seg in {"equity_intraday", "equity_delivery"} and raw_prod in {"MIS", "CNC"}:
            raw_seg = "equity_intraday" if raw_prod == "MIS" else "equity_delivery"
        ov = dict(spec.get("charges_overrides") or {})
        # Paper/live fills already execute at real LTP / broker fill prices; never inflate trading charges with synthetic slippage.
        ov["slippage_bps"] = 0.0
        return charges_engine.resolve_config(
            profile=str(spec.get("charges_profile") or "zerodha"),
            segment=raw_seg,
            exchange=str(spec.get("exchange") or "NSE"),
            overrides=ov,
        )

    def _preresolve_keys(self, symbols: List[str], exchange: str, broker_id: str) -> Dict[str, str]:
        resolved: Dict[str, str] = {}
        for sym in symbols:
            try:
                key = self._instruments.resolve_key(sym, broker_id=broker_id, exchange=exchange)
                if key:
                    resolved[sym] = key
            except Exception:
                pass
        return resolved

    def _refresh_deploy_ws_scope(self) -> None:
        """Keep the shared broker WebSocket subscribed to all RUNNING / PAUSED_PROTECTING deployments."""
        subs: List[Dict[str, str]] = []
        seen: set[str] = set()
        with self._lock:
            for rt in self._runtime.values():
                if rt["status"] not in {"RUNNING", "WARMING_UP", "PAUSED_PROTECTING"}:
                    continue
                exch = rt["exchange"]
                ikeys = rt.get("instrument_keys") or {}
                for sym in rt["spec"].get("symbols") or []:
                    sk = f"{exch}:{sym}"
                    if sk in seen:
                        continue
                    seen.add(sk)
                    subs.append(
                        {
                            "symbol": sym,
                            "exchange": exch,
                            "instrument_type": "EQUITY",
                            "instrument_key": ikeys.get(sym, ""),
                        }
                    )
        try:
            if subs:
                provider = str(self._selections.load().get("data_connection") or config.ACTIVE_DATA_CONNECTION or "upstox")
                self._feed.ensure_deploy_ws(provider, subs)
            else:
                self._feed.release_deploy_ws()
        except Exception:
            pass

    # ── Deployment Lifecycle ─────────────────────────────────────────────

    def deploy(
        self,
        *,
        name: Optional[str] = None,
        exec_mode: str = "paper",
        strategy_id: str = "ema_crossover",
        rule_def: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        symbols: Optional[List[str]] = None,
        exchange: str = "NSE",
        timeframe: str = "1day",
        initial_capital: float = 500000.0,
        allocation_mode: str = "shared_pool",
        capital_per_trade: Optional[float] = None,
        max_open_positions: int = 5,
        risk_per_trade_pct: float = 1.5,
        stop_loss_pct: float = 3.0,
        take_profit_pct: float = 7.0,
        trailing_sl_pct: float = 0.0,
        trail_trigger_pct: float = 0.0,
        trail_step_pct: float = 0.0,
        intraday_square_off_time: Optional[str] = None,
        short_intraday_only: bool = True,
        charges_profile: str = "zerodha",
        segment: str = "equity_intraday",
        charges_overrides: Optional[Dict[str, Any]] = None,
        product: str = "MIS",
        evaluation_mode: str = "completed_bar",
        side: str = "BUY",
        provider: Optional[str] = None,
        poll_interval_sec: float = 2.0,
        max_quote_age_sec: float = 30.0,
        backtest_run_id: Optional[str] = None,
        indicator_backend: Optional[str] = None,
        backtest_indicator_backend: Optional[str] = None,
        enforce_min_warmup: bool = True,
        start_worker: bool = True,
        hist_fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        live_fetcher: Optional[Callable[[List[str]], Dict[str, Dict[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        mode = (exec_mode or "paper").strip().lower()
        if mode not in {"paper", "live_alert", "live_auto"}:
            raise ValueError("exec_mode must be 'paper', 'live_alert', or 'live_auto'.")
        if mode == "live_auto" and self._require_live_env_lock and not is_live_trading_enabled():
            raise PermissionError(
                "Live trading is locked by default (ALGODESK_ENABLE_LIVE_TRADING=false). "
                "Use 'paper' or 'live_alert' mode, or set ALGODESK_ENABLE_LIVE_TRADING=true in server .env."
            )

        eval_mode = (evaluation_mode or "completed_bar").strip().lower()
        if eval_mode not in {"completed_bar", "intrabar"}:
            eval_mode = "completed_bar"

        clean_syms: List[str] = []
        seen: set[str] = set()
        for raw in symbols or ["RELIANCE"]:
            s = str(raw or "").strip().upper()
            if s and s not in seen:
                seen.add(s)
                clean_syms.append(s)
        if not clean_syms:
            raise ValueError("At least one symbol is required to deploy.")

        clean_exch = (exchange or "NSE").strip().upper()
        tf = normalize_timeframe(timeframe)
        cap = max(5000.0, float(initial_capital or 500000.0))
        eff_max_slots = max(1, min(len(clean_syms), int(max_open_positions or 5)))
        eff_cpt = (
            max(1000.0, float(capital_per_trade))
            if capital_per_trade is not None and float(capital_per_trade) > 0
            else None
        )
        clean_sq_time = str(intraday_square_off_time or "").strip()
        if clean_sq_time and parse_hhmm(clean_sq_time) is None:
            clean_sq_time = ""

        # Resolve & enforce strict backtest-vs-deployment indicator backend equality (N-02)
        inferred_bt_backend = str(backtest_indicator_backend or "").strip().lower()
        if not inferred_bt_backend and backtest_run_id:
            try:
                from backtest.portfolio import portfolio_backtest_engine

                bt_run = portfolio_backtest_engine.get_run(str(backtest_run_id))
                if isinstance(bt_run, dict):
                    bt_manifest = bt_run.get("reproducibility_manifest") or {}
                    inferred_bt_backend = str(
                        bt_run.get("indicator_backend")
                        or bt_manifest.get("indicator_backend")
                        or (bt_run.get("deploy_spec") or {}).get("indicator_backend")
                        or ""
                    ).strip().lower()
            except Exception:
                inferred_bt_backend = ""

        bt_backend_resolved: Optional[str] = None
        if inferred_bt_backend:
            bt_backend_resolved, _, _ = resolve_indicator_backend(
                inferred_bt_backend, strict_opt_in=False
            )
            # Preserve explicit external backend name even if uninstalled so mismatch check catches it
            if inferred_bt_backend in {"talib", "pandas_ta", "ta"}:
                bt_backend_resolved = inferred_bt_backend

        requested_dep_backend = (
            indicator_backend
            if (indicator_backend is not None and str(indicator_backend).strip() != "")
            else (bt_backend_resolved or CANONICAL_INDICATOR_BACKEND)
        )
        resolved_dep_backend, req_dep_backend, _ = resolve_indicator_backend(
            requested_dep_backend, strict_opt_in=True
        )
        if bt_backend_resolved and resolved_dep_backend != bt_backend_resolved:
            raise ValueError(
                f"Indicator backend mismatch: backtest used '{bt_backend_resolved}' but deployment requested "
                f"'{resolved_dep_backend}'. Backtest and deployment must use the exact same indicator backend."
            )

        spec = {
            "backtest_run_id": backtest_run_id or "",
            "strategy_id": strategy_id,
            "rule_def": rule_def,
            "params": dict(params or {}),
            "symbols": clean_syms,
            "exchange": clean_exch,
            "timeframe": tf,
            "allocation_mode": allocation_mode or "shared_pool",
            "capital_per_trade": eff_cpt,
            "max_open_positions": eff_max_slots,
            "risk_per_trade_pct": max(0.1, float(risk_per_trade_pct or 1.5)),
            "stop_loss_pct": max(0.0, float(stop_loss_pct or 0.0)),
            "take_profit_pct": max(0.0, float(take_profit_pct or 0.0)),
            "trailing_sl_pct": max(0.0, float(trailing_sl_pct or 0.0)),
            "trail_trigger_pct": max(0.0, float(trail_trigger_pct or 0.0)),
            "trail_step_pct": max(0.0, float(trail_step_pct or 0.0)),
            "intraday_square_off_time": clean_sq_time or None,
            "short_intraday_only": bool(short_intraday_only),
            "charges_profile": charges_profile or "zerodha",
            "segment": (
                "equity_intraday"
                if (segment or "equity_intraday") in {"equity_intraday", "equity_delivery"}
                and (product or "").strip().upper() == "MIS"
                else (
                    "equity_delivery"
                    if (segment or "equity_intraday") in {"equity_intraday", "equity_delivery"}
                    and (product or "").strip().upper() == "CNC"
                    else (segment or "equity_intraday")
                )
            ),
            "charges_overrides": dict(charges_overrides or {}),
            "product": (product or ("CNC" if segment == "equity_delivery" else "MIS")).strip().upper(),
            "evaluation_mode": eval_mode,
            "side": (side or "BUY").strip().upper(),
            "provider": (provider or self._selections.load().get("data_connection") or config.ACTIVE_DATA_CONNECTION or "yfinance").strip().lower(),
            "poll_interval_sec": max(1.0, min(30.0, float(poll_interval_sec or 2.0))),
            "max_quote_age_sec": max(1.0, float(max_quote_age_sec or 30.0)),
            "indicator_backend": resolved_dep_backend,
            "indicator_backend_requested": req_dep_backend,
            "backtest_indicator_backend": bt_backend_resolved or resolved_dep_backend,
            "enforce_min_warmup": bool(enforce_min_warmup),
        }

        strat_inst, strat_mode = self._build_strategy(spec)
        spec["params"] = strat_inst.resolve_params(spec["params"])
        spec["strategy_id"] = strat_inst.id
        spec["strategy_name"] = strat_inst.name
        req_bars = int(strat_inst.required_bars(spec["params"])) if hasattr(strat_inst, "required_bars") else 0
        min_warmup_bars = (
            compute_min_warmup_bars(
                params=spec["params"],
                rule_def=spec.get("rule_def"),
                required_bars=req_bars,
            )
            if enforce_min_warmup
            else 0
        )
        dep_backend_manifest = build_indicator_backend_manifest(
            requested=req_dep_backend,
            resolved=resolved_dep_backend,
            warmup_bars_enforced=min_warmup_bars,
        )
        spec["warmup_bars_enforced"] = min_warmup_bars
        spec["indicator_library_versions"] = dep_backend_manifest["library_versions"]
        spec["ta_backends"] = dep_backend_manifest["ta_backends"]

        did = f"dep-{uuid.uuid4().hex[:8]}"
        disp_name = (name or "").strip() or f"{strat_inst.name} ({mode.replace('_', ' ').upper()})"
        now = _now_ist()

        trading_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
        pre_keys = self._preresolve_keys(spec["symbols"], clean_exch, trading_broker)

        rt: Dict[str, Any] = {
            "id": did,
            "name": disp_name,
            "exec_mode": mode,
            "status": "WARMING_UP" if start_worker else "RUNNING",
            "strategy_id": strat_inst.id,
            "strategy_mode": strat_mode,
            "exchange": clean_exch,
            "timeframe": tf,
            "initial_capital": round(cap, 2),
            "cash": round(cap, 2),
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "total_charges": 0.0,
            "spec": spec,
            "positions": {},
            "sym_state": {},
            "instrument_keys": pre_keys,
            "last_note": f"Deployed ({len(spec['symbols'])} symbols). Warming up historical indicators...",
            "error_count": 0,
            "last_error": "",
            "stale_alerted_syms": set(),
            "created_at_ist": now,
            "updated_at_ist": now,
            "stop_event": threading.Event(),
            "thread": None,
        }

        with self._lock:
            self._runtime[did] = rt
            self._persist_deployment_locked(rt)

        self._audit.log(
            event_type="STRATEGY_DEPLOYED",
            actor="operator",
            payload={
                "deployment_id": did,
                "name": disp_name,
                "exec_mode": mode,
                "strategy_id": strat_inst.id,
                "strategy_mode": strat_mode,
                "symbols": spec["symbols"],
                "capital": round(cap, 2),
            },
        )

        if start_worker:
            self._start_worker(did, hist_fetcher=hist_fetcher, live_fetcher=live_fetcher)

        self._broadcast("deployments:update")
        return self.get_deployment(did)

    def _start_worker(
        self,
        did: str,
        *,
        hist_fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        live_fetcher: Optional[Callable[[List[str]], Dict[str, Dict[str, Any]]]] = None,
    ) -> None:
        with self._lock:
            rt = self._runtime.get(did)
            if not rt:
                return
            rt["stop_event"] = threading.Event()
            stop_ev = rt["stop_event"]
            th = threading.Thread(
                target=self._worker_loop,
                args=(did, stop_ev, hist_fetcher, live_fetcher),
                name=f"algodesk-deploy-{did}",
                daemon=True,
            )
            rt["thread"] = th
            th.start()

    def _worker_loop(
        self,
        did: str,
        stop_ev: threading.Event,
        hist_fetcher: Optional[Callable[..., List[Dict[str, Any]]]],
        live_fetcher: Optional[Callable[[List[str]], Dict[str, Dict[str, Any]]]],
    ) -> None:
        with self._lock:
            rt = self._runtime.get(did)
            if not rt:
                return
            spec = dict(rt["spec"])
            syms = list(spec["symbols"])
            tf = rt["timeframe"]
            exch = rt["exchange"]
            provider = str(spec.get("provider") or "yfinance")
            interval = float(spec.get("poll_interval_sec") or 2.0)

        # 1) Historical Warmup (0 REST API calls when Nifty 500 WS hub covers symbol)
        today_ist = datetime.now(tz=IST_TZ).date()
        to_date = today_ist.isoformat()
        target_warmup_bars = max(220, int(spec.get("warmup_bars_enforced") or 0) + 40)
        lookback_days = compute_auto_lookback_days(target_warmup_bars, tf)
        from_date = (today_ist - timedelta(days=lookback_days)).isoformat()
        base_tf = resolve_base_timeframe(tf)

        warmed = 0
        warmup_errors: List[str] = []
        for sym in syms:
            if stop_ev.is_set():
                return
            try:
                bars: List[Dict[str, Any]] = []
                ws_covered = False
                if hist_fetcher is None:
                    try:
                        from core.intraday_ws_hub import intraday_ws_hub

                        if intraday_ws_hub.is_symbol_live_covered(sym, exch, provider):
                            ws_covered = True
                            intraday_ws_hub.flush_dirty_bars([sym])
                            if base_tf == "1minute":
                                rec_1m = self._hist.get_records(
                                    symbol=sym,
                                    exchange=exch,
                                    timeframe="1minute",
                                    from_date=None,
                                    to_date=to_date,
                                    view="full",
                                    provider=provider,
                                    adjustment_mode="raw",
                                )
                                raw_1m = intraday_ws_hub.merge_today_1m_bars(
                                    rec_1m.get("rows", []),
                                    sym,
                                    include_forming=False,
                                )
                                bars = resample_ohlcv_rows(raw_1m, tf) if tf != "1minute" else raw_1m
                            else:
                                rec_1d = self._hist.get_records(
                                    symbol=sym,
                                    exchange=exch,
                                    timeframe="1day",
                                    from_date=None,
                                    to_date=to_date,
                                    view="full",
                                    provider=provider,
                                )
                                rows_1d = list(rec_1d.get("rows", []))
                                rec_1m_today = self._hist.get_records(
                                    symbol=sym,
                                    exchange=exch,
                                    timeframe="1minute",
                                    from_date=to_date,
                                    to_date=to_date,
                                    view="full",
                                    provider=provider,
                                    adjustment_mode="raw",
                                )
                                today_1d = intraday_ws_hub.synthesize_today_1d_bar(sym, rec_1m_today.get("rows", []))
                                if today_1d is not None:
                                    by_td = {str(r.get("trade_date") or str(r.get("ts_ist", ""))[:10])[:10]: r for r in rows_1d}
                                    by_td[to_date] = today_1d
                                    rows_1d = [by_td[k] for k in sorted(by_td.keys())]
                                bars = resample_ohlcv_rows(rows_1d, tf) if tf != "1day" else rows_1d
                    except Exception:
                        ws_covered = False

                if not ws_covered:
                    dl_meta = self._hist.download(
                        symbol=sym,
                        exchange=exch,
                        timeframe=tf,
                        from_date=from_date,
                        to_date=to_date,
                        provider=provider,
                        fetcher=hist_fetcher,
                        refresh_today_intraday=(hist_fetcher is None),
                    )
                    rec = self._hist.get_records(
                        symbol=dl_meta["symbol"],
                        exchange=dl_meta["exchange"],
                        timeframe=dl_meta["timeframe"],
                        from_date=None,
                        to_date=to_date,
                        view="full",
                    )
                    bars = rec.get("rows", [])
                if bars:
                    with self._lock:
                        rt["sym_state"][sym] = {
                            "base_bars": list(bars),
                            "forming_bar": None,
                            "last_ltp": float(bars[-1]["close"]),
                            "last_sig_key": "",
                        }
                    warmed += 1
                else:
                    warmup_errors.append(f"{sym}: empty historical series")
            except Exception as exc:
                err_txt = f"{sym}: {exc.__class__.__name__}: {exc}"
                warmup_errors.append(err_txt)
                logger.error("Deployment %s warmup failed for %s: %s", did, sym, exc)

        if stop_ev.is_set():
            return

        if warmed == 0:
            err_summary = "; ".join(warmup_errors[:3]) or "No historical bars available."
            with self._lock:
                rt["status"] = "ERROR"
                rt["error_count"] = int(rt.get("error_count") or 0) + max(1, len(warmup_errors))
                rt["last_error"] = f"Warmup failed: {err_summary}"
                rt["last_note"] = f"Warmup FAILED (0/{len(syms)} symbols): {err_summary}"
                self._persist_deployment_locked(rt)
            self._audit.log(
                event_type="DEPLOYMENT_WARMUP_FAILED",
                actor="deploy_engine",
                payload={"deployment_id": did, "symbols": syms, "errors": warmup_errors[:5]},
            )
            try:
                self._notifier.notify_event(
                    "DEPLOYMENT_ERROR",
                    f"Deployment {rt['name']} Warmup FAILED — Refused to Start",
                    [f"Symbols: {', '.join(syms[:5])}", f"Error: {err_summary}"],
                )
            except Exception:
                pass
            self._broadcast("deployments:update")
            return

        with self._lock:
            rt["status"] = "RUNNING"
            if warmup_errors:
                rt["error_count"] = int(rt.get("error_count") or 0) + len(warmup_errors)
                rt["last_error"] = warmup_errors[-1]
            rt["last_note"] = f"Live ({warmed}/{len(syms)} symbols warmed). Streaming via {provider.upper()}."
            self._persist_deployment_locked(rt)
        self._refresh_deploy_ws_scope()
        self._broadcast("deployments:update")

        # 2) Live Inspection Loop (reads from shared Broker WS cache first, zero REST polling when live)
        while not stop_ev.is_set():
            with self._lock:
                cur_status = rt["status"]
            if cur_status not in {"RUNNING", "PAUSED_PROTECTING"}:
                break
            try:
                ws_feed_age_sec: Optional[float] = None
                if live_fetcher is not None:
                    quotes = live_fetcher(syms) or {}
                else:
                    res = self._feed.fetch_live_quotes_for(
                        syms,
                        exchange=exch,
                        provider=provider,
                        ws_scope="deploy",
                    )
                    quotes = res.get("quotes") or {} if res.get("ok") else {}
                    if res.get("ok") and res.get("transport") == "broker_websocket" and res.get("ws_connected"):
                        raw_ws_age = res.get("ws_last_tick_age_sec")
                        if raw_ws_age is not None:
                            ws_feed_age_sec = float(raw_ws_age)
                if quotes:
                    self.process_ticks(did, quotes, ws_feed_age_sec=ws_feed_age_sec)
                else:
                    self._check_intraday_squareoff(did)
            except Exception as exc:
                logger.error("Deployment %s tick loop error: %s", did, exc)
                with self._lock:
                    rt["error_count"] = int(rt.get("error_count") or 0) + 1
                    rt["last_error"] = f"Tick loop error: {exc.__class__.__name__}: {exc}"
            stop_ev.wait(interval)

    # ── Signal & Execution Evaluation ────────────────────────────────────

    def _resolve_contract_locked(self, rt: Dict[str, Any], symbol: str) -> InstrumentContract:
        sym_u = (symbol or "").strip().upper()
        cache: Dict[str, InstrumentContract] = rt.setdefault("contracts", {})
        if sym_u in cache:
            return cache[sym_u]
        spec = rt.get("spec") or {}
        explicit_lots = spec.get("lot_sizes") or {}
        contract = self._instruments.get_contract(sym_u, exchange=rt.get("exchange") or "NSE")
        if sym_u in explicit_lots and int(explicit_lots[sym_u] or 0) > 0:
            contract = InstrumentContract(
                symbol=contract.symbol,
                exchange=contract.exchange,
                segment=contract.segment,
                lot_size=int(explicit_lots[sym_u]),
                tick_size=contract.tick_size,
                multiplier=contract.multiplier,
                expiry=contract.expiry,
                strike=contract.strike,
                option_type=contract.option_type,
                upstox_key=contract.upstox_key,
                zerodha_token=contract.zerodha_token,
            )
        elif spec.get("lot_size") and int(spec.get("lot_size") or 0) > 1 and contract.effective_lot_size == 1:
            contract = InstrumentContract(
                symbol=contract.symbol,
                exchange=contract.exchange,
                segment=contract.segment,
                lot_size=int(spec["lot_size"]),
                tick_size=contract.tick_size,
                multiplier=contract.multiplier,
                expiry=contract.expiry,
                strike=contract.strike,
                option_type=contract.option_type,
                upstox_key=contract.upstox_key,
                zerodha_token=contract.zerodha_token,
            )
        cache[sym_u] = contract
        return contract

    def _compute_order_qty(
        self,
        rt: Dict[str, Any],
        price: float,
        *,
        symbol: Optional[str] = None,
        contract: Optional[InstrumentContract] = None,
    ) -> int:
        if price <= 0:
            return 0
        spec = rt["spec"]
        alloc = str(spec.get("allocation_mode") or "shared_pool").lower()
        max_slots = max(1, int(spec.get("max_open_positions") or 5))
        open_count = len(rt["positions"])
        free_slots = max(1, max_slots - open_count)
        cash = float(rt["cash"])
        equity = cash + sum(abs(int(p["qty"])) * float(p["last_price"]) for p in rt["positions"].values())

        if alloc == "fixed_capital":
            cpt = float(spec.get("capital_per_trade") or 0.0)
            if cpt <= 0.0:
                cpt = float(rt["initial_capital"]) / float(max_slots)
            budget = min(cash, cpt)
            raw_qty = int(budget // (price * 1.005))
        elif alloc == "equal_split":
            budget = min(cash, float(rt["initial_capital"]) / float(max_slots))
            raw_qty = int(budget // (price * 1.005))
        elif alloc == "risk_based":
            sl = float(spec.get("stop_loss_pct") or 2.0)
            sl = sl if sl > 0 else 2.0
            risk_pct = float(spec.get("risk_per_trade_pct") or 1.5)
            risk_amt = equity * (risk_pct / 100.0)
            qty_risk = int(risk_amt // max(0.05, price * (sl / 100.0)))
            qty_cash = int(min(cash, equity * 0.50) // (price * 1.005))
            raw_qty = min(qty_risk, qty_cash)
        else:
            budget = cash / float(free_slots)
            raw_qty = int(budget // (price * 1.005))

        eff_contract = contract
        if eff_contract is None and symbol:
            eff_contract = self._resolve_contract_locked(rt, symbol)
        if eff_contract is not None:
            return eff_contract.normalize_quantity(raw_qty)
        return max(0, raw_qty)

    def _resolve_quote_hhmm_ist(self, quote: Optional[Dict[str, Any]], now_ist: datetime) -> Tuple[int, int]:
        if isinstance(quote, dict):
            for key in ("source_timestamp_ist", "exchange_timestamp", "ts_ist", "timestamp"):
                raw = quote.get(key)
                if raw:
                    hhmm = extract_bar_hhmm_ist(raw)
                    if hhmm is not None:
                        return hhmm
        return (now_ist.hour, now_ist.minute)

    def _check_intraday_squareoff(
        self,
        deployment_id: str,
        *,
        now_ist: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """Close all open positions once IST clock reaches configured intraday square-off time."""
        actions: List[Dict[str, Any]] = []
        ref_now = now_ist or datetime.now(tz=IST_TZ)
        cur_hhmm = (ref_now.hour, ref_now.minute)
        today_key = ref_now.strftime("%Y-%m-%d")

        with self._lock:
            rt = self._runtime.get(deployment_id)
            if not rt or rt["status"] not in {"RUNNING", "PAUSED_PROTECTING"}:
                return actions
            spec = rt["spec"]
            tf = rt["timeframe"]
            sq_time = spec.get("intraday_square_off_time")
            sq_hhmm = parse_hhmm(sq_time)
            if not sq_hhmm or not is_intraday_timeframe(tf) or cur_hhmm < sq_hhmm:
                return actions
            if not rt["positions"]:
                return actions

            reason_txt = f"INTRADAY_{sq_hhmm[0]:02d}{sq_hhmm[1]:02d}_OPEN"
            dirty = False
            for psym in list(rt["positions"].keys()):
                pos = rt["positions"].get(psym)
                if not pos:
                    continue
                signed_q = int(pos["qty"])
                abs_q = abs(signed_q)
                if abs_q <= 0:
                    continue
                if self._oms.has_active_order(rt["id"], psym):
                    continue
                exit_side = "COVER" if signed_q < 0 else "SELL"
                px = float(pos.get("last_price") or pos.get("entry_price") or 0.0)
                if px <= 0:
                    continue
                sq_coid = _deterministic_client_order_id(
                    rt["id"],
                    psym,
                    exit_side,
                    "INTRADAY_SQOFF",
                    f"{today_key}:{pos.get('entry_at_ist', '')}",
                )
                ev = self._handle_signal_locked(
                    rt, psym, exit_side, abs_q, px, reason_txt, client_order_id=sq_coid
                )
                if ev:
                    actions.append(ev)
                    dirty = True

            if dirty:
                unreal = sum(
                    (float(p["last_price"]) - float(p["entry_price"])) * int(p["qty"])
                    for p in rt["positions"].values()
                )
                rt["unrealized_pnl"] = round(unreal, 2)
                self._persist_deployment_locked(rt)

        if actions:
            self._broadcast("deployments:tick", {"actions": actions})
        return actions

    def process_ticks(
        self,
        deployment_id: str,
        quotes: Dict[str, Dict[str, Any]],
        *,
        now_ist: Optional[datetime] = None,
        ws_feed_age_sec: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Evaluate live quotes for a deployment (default: completed_bar close parity with backtest)."""
        actions_taken: List[Dict[str, Any]] = []
        with self._lock:
            rt = self._runtime.get(deployment_id)
            if not rt or rt["status"] not in {"RUNNING", "PAUSED_PROTECTING"}:
                return {"ok": False, "actions": []}
            is_protect_only = rt["status"] == "PAUSED_PROTECTING"
            spec = rt["spec"]
            tf = rt["timeframe"]
            exec_mode = str(rt.get("exec_mode") or "paper")
            eval_mode = str(spec.get("evaluation_mode") or "completed_bar").strip().lower()
            spec_side = str(spec.get("side") or "BUY").strip().upper()
            is_short_strat = spec_side in {"SELL", "SHORT"}
            short_intraday_only = bool(spec.get("short_intraday_only", True))
            sl_pct = float(spec.get("stop_loss_pct") or 0.0)
            tp_pct = float(spec.get("take_profit_pct") or 0.0)
            tsl_pct = float(spec.get("trailing_sl_pct") or 0.0)
            trail_trigger_pct = max(0.0, float(spec.get("trail_trigger_pct") or 0.0))
            trail_step_pct = max(0.0, float(spec.get("trail_step_pct") or 0.0))
            use_step_trail = trail_trigger_pct > 0.0
            sq_time = spec.get("intraday_square_off_time")
            sq_hhmm = parse_hhmm(sq_time) if is_intraday_timeframe(tf) else None
            max_slots = max(1, int(spec.get("max_open_positions") or 5))
            max_quote_age_sec = (
                max(1.0, float(spec["max_quote_age_sec"]))
                if spec.get("max_quote_age_sec") is not None
                else None
            )

        strat_inst, _ = self._build_strategy(spec)
        uses_directional = type(strat_inst).signal_direction_at is not BacktestStrategy.signal_direction_at
        ref_now = now_ist or datetime.now(tz=IST_TZ)
        today_key = ref_now.strftime("%Y-%m-%d")

        for sym, q in quotes.items():
            sym_u = str(q.get("symbol") or sym).strip().upper()
            raw_ltp = q.get("ltp")
            if raw_ltp is None or float(raw_ltp) <= 0:
                continue
            ltp = float(raw_ltp)
            tick_hhmm = self._resolve_quote_hhmm_ist(q, ref_now)
            is_sq_time_now = sq_hhmm is not None and tick_hhmm >= sq_hhmm

            # C-06: Re-evaluate resting paper LIMIT / SL / PARTIALLY_FILLED orders on every tick!
            if exec_mode == "paper":
                paper_fills = self._paper_adapter.evaluate_working_orders(
                    sym_u,
                    ltp,
                    high=q.get("high"),
                    low=q.get("low"),
                    volume=int(q.get("volume") or 0),
                    exchange=rt["exchange"],
                    is_intraday=is_intraday_timeframe(tf),
                )
                if paper_fills:
                    def _apply_paper_working_fill(order_rec: Dict[str, Any], dq: int, fpx: float) -> None:
                        with self._lock:
                            rt_inner = self._runtime.get(deployment_id)
                            if not rt_inner:
                                return
                            cfg_inner = self._charges_cfg_for(rt_inner["spec"])
                            ev_inner = self._apply_verified_fill_locked(
                                rt_inner,
                                str(order_rec["symbol"]),
                                str(order_rec["side"]),
                                int(dq),
                                float(fpx or ltp),
                                str(order_rec.get("reason") or "PAPER_WORKING_ORDER_FILL"),
                                cfg_inner,
                                broker_order_id=str(order_rec.get("broker_order_id") or ""),
                            )
                            ev_inner["order"] = order_rec
                            actions_taken.append(ev_inner)
                            self._persist_deployment_locked(rt_inner)

                    self._oms.reconcile_orders(
                        self._paper_adapter,
                        deployment_id=deployment_id,
                        on_fill=_apply_paper_working_fill,
                    )

            freshness = _evaluate_quote_freshness(
                q,
                timeframe=tf,
                exec_mode=exec_mode,
                max_quote_age_sec=max_quote_age_sec,
                now_ist=ref_now,
                ws_feed_age_sec=ws_feed_age_sec,
            )
            quote_age = freshness["age_sec"]
            is_stale_quote = not bool(freshness["fresh"])
            freshness_reason = str(freshness.get("reason") or "")
            if exec_mode == "live_auto" and self._watchdog is not None:
                try:
                    self._watchdog.report_dimension(
                        "market_data_freshness",
                        healthy=not is_stale_quote,
                        error=freshness_reason,
                        immediate_degrade=is_stale_quote,
                    )
                except Exception:
                    pass

            with self._lock:
                st = rt["sym_state"].get(sym_u)
                if st is None:
                    st = {
                        "base_bars": [],
                        "forming_bar": None,
                        "last_ltp": ltp,
                        "last_sig_key": "",
                        "last_eval_bar_ts": "",
                        "indicator_eval_count": 0,
                    }
                    rt["sym_state"][sym_u] = st
                base_bars = st["base_bars"]
                forming_bar = st["forming_bar"]
                last_eval_bar_ts = str(st.get("last_eval_bar_ts") or "")

            new_base, new_forming, combined = merge_live_tick_into_candles(base_bars, forming_bar, q, tf)
            raw_entry_dir: Optional[str] = None
            exit_sig = False
            eval_bar_ts = ""
            eval_error: Optional[str] = None

            dep_backend = str(spec.get("indicator_backend") or CANONICAL_INDICATOR_BACKEND)
            enforce_warmup = bool(spec.get("enforce_min_warmup", True))
            if eval_mode == "completed_bar":
                # Evaluate strategy ONLY when a new completed candle closes (matches backtest semantics
                # and caches indicators between candle closes on MacBook Air M2).
                if len(new_base) >= 5:
                    latest_closed_ts = str(new_base[-1].get("ts_ist") or "")
                    if latest_closed_ts and latest_closed_ts != last_eval_bar_ts:
                        try:
                            tk = IndicatorToolkit(new_base, backend=dep_backend, strict_opt_in=True)
                            strat_inst.prepare(new_base, spec["params"], tk)
                            eff_warmup = tk.min_warmup_bars if enforce_warmup else 0
                            if eff_warmup > 0 and len(new_base) <= eff_warmup:
                                raw_entry_dir, exit_sig = None, False
                            elif uses_directional:
                                raw_entry_dir, exit_sig = strat_inst.signal_direction_at(len(new_base) - 1, new_base[-1])
                            else:
                                ent, exit_sig = strat_inst.signal_at(len(new_base) - 1, new_base[-1])
                                raw_entry_dir = ("SELL" if is_short_strat else "BUY") if ent else None
                            eval_bar_ts = latest_closed_ts
                            st["indicator_eval_count"] = int(st.get("indicator_eval_count") or 0) + 1
                        except Exception as exc:
                            eval_error = f"{sym_u}: {exc.__class__.__name__}: {exc}"
                            logger.error("Deployment %s strategy eval error (%s): %s", deployment_id, sym_u, exc)
                            raw_entry_dir, exit_sig = None, False
            else:
                if len(combined) >= 5:
                    try:
                        tk = IndicatorToolkit(combined, backend=dep_backend, strict_opt_in=True)
                        strat_inst.prepare(combined, spec["params"], tk)
                        eff_warmup = tk.min_warmup_bars if enforce_warmup else 0
                        if eff_warmup > 0 and len(combined) <= eff_warmup:
                            raw_entry_dir, exit_sig = None, False
                        elif uses_directional:
                            raw_entry_dir, exit_sig = strat_inst.signal_direction_at(len(combined) - 1, combined[-1])
                        else:
                            ent, exit_sig = strat_inst.signal_at(len(combined) - 1, combined[-1])
                            raw_entry_dir = ("SELL" if is_short_strat else "BUY") if ent else None
                        eval_bar_ts = str(combined[-1].get("ts_ist") or "")
                        st["indicator_eval_count"] = int(st.get("indicator_eval_count") or 0) + 1
                    except Exception as exc:
                        eval_error = f"{sym_u}: {exc.__class__.__name__}: {exc}"
                        logger.error("Deployment %s strategy eval error (%s): %s", deployment_id, sym_u, exc)
                        raw_entry_dir, exit_sig = None, False

            eff_entry_dir: Optional[str] = None
            if raw_entry_dir and not is_protect_only:
                if uses_directional:
                    eff_entry_dir = resolve_effective_entry_side(
                        raw_entry_dir,
                        spec_side,
                        tf,
                        short_intraday_only=short_intraday_only,
                    )
                else:
                    eff_entry_dir = raw_entry_dir

            stale_alert_msg: Optional[str] = None
            eval_alert_msg: Optional[str] = None

            with self._lock:
                dirty = False
                st["base_bars"] = new_base
                st["forming_bar"] = new_forming
                st["last_ltp"] = ltp
                if eval_bar_ts:
                    st["last_eval_bar_ts"] = eval_bar_ts
                bar_key = eval_bar_ts or (str(combined[-1].get("ts_ist") or _now_ist()) if combined else _now_ist())

                if eval_error:
                    prev_err_count = int(rt.get("error_count") or 0)
                    rt["error_count"] = prev_err_count + 1
                    rt["last_error"] = eval_error
                    rt["last_note"] = f"Strategy evaluation error ({eval_error})."
                    dirty = True
                    if prev_err_count == 0 or prev_err_count % 10 == 0:
                        eval_alert_msg = eval_error

                stale_set: Set[str] = rt.setdefault("stale_alerted_syms", set())
                if is_stale_quote:
                    if sym_u not in stale_set:
                        stale_set.add(sym_u)
                        stale_alert_msg = freshness_reason or f"Quote for {sym_u} is stale ({int(quote_age or 0)}s); blocking new entries."
                        now_ts = ref_now.timestamp()
                        last_stale_log_ts = float(rt.get("_last_stale_log_ts") or 0.0)
                        if (now_ts - last_stale_log_ts) >= 60.0:
                            rt["_last_stale_log_ts"] = now_ts
                            logger.warning(
                                "Deployment %s (%s; %d stale symbol(s)): %s",
                                deployment_id,
                                sym_u,
                                len(stale_set),
                                stale_alert_msg,
                            )
                            rt["last_note"] = f"{sym_u}: {stale_alert_msg}"
                            dirty = True
                elif sym_u in stale_set:
                    stale_set.discard(sym_u)

                pos = rt["positions"].get(sym_u)
                if pos is not None:
                    signed_qty = int(pos["qty"])
                    abs_qty = abs(signed_qty)
                    is_short_pos = signed_qty < 0
                    pos["last_price"] = ltp
                    if not is_short_pos:
                        if ltp > pos["highest_price"]:
                            pos["highest_price"] = ltp
                    else:
                        if ltp < pos["highest_price"]:
                            pos["highest_price"] = ltp

                    exit_reason = ""
                    if is_sq_time_now and sq_hhmm is not None:
                        exit_reason = f"INTRADAY_{sq_hhmm[0]:02d}{sq_hhmm[1]:02d}_OPEN"
                    elif use_step_trail:
                        prev_stop = pos.get("active_stop")
                        prev_steps = int(pos.get("trail_steps", -1))
                        # Ratchet active stop from favorable tick extreme before checking hit
                        trail_state = compute_step_trailing_stop(
                            entry_price=float(pos["entry_price"]),
                            is_short=is_short_pos,
                            extreme_price=float(pos["highest_price"]),
                            sl_pct=sl_pct,
                            trail_trigger_pct=trail_trigger_pct,
                            trail_step_pct=trail_step_pct,
                            prev_active_stop=float(prev_stop) if prev_stop is not None else None,
                            prev_trail_steps=prev_steps,
                        )
                        if (
                            trail_state.active_stop != prev_stop
                            or trail_state.trail_steps != prev_steps
                        ):
                            pos["active_stop"] = trail_state.active_stop
                            pos["trail_steps"] = trail_state.trail_steps
                            dirty = True
                            if exec_mode == "live_auto" and trail_state.active_stop is not None:
                                self._place_or_update_protective_stop_locked(
                                    rt, sym_u, pos, reason="TRAILING_STOP_RATCHET"
                                )

                        if not is_short_pos:
                            if trail_state.active_stop is not None and ltp <= trail_state.active_stop:
                                exit_reason = format_step_stop_reason(trail_state.trail_steps, sl_pct, trail_step_pct)
                            elif tp_pct > 0 and ltp >= pos["entry_price"] * (1.0 + tp_pct / 100.0):
                                exit_reason = f"TAKE_PROFIT (+{tp_pct:.1f}%)"
                            elif exit_sig:
                                exit_reason = "STRATEGY_EXIT"
                        else:
                            if trail_state.active_stop is not None and ltp >= trail_state.active_stop:
                                exit_reason = format_step_stop_reason(trail_state.trail_steps, sl_pct, trail_step_pct)
                            elif tp_pct > 0 and ltp <= pos["entry_price"] * (1.0 - tp_pct / 100.0):
                                exit_reason = f"TAKE_PROFIT (+{tp_pct:.1f}%)"
                            elif exit_sig:
                                exit_reason = "STRATEGY_EXIT"
                    else:
                        if not is_short_pos:
                            if tsl_pct > 0 and pos["highest_price"] > pos["entry_price"]:
                                cand_tsl = round(pos["highest_price"] * (1.0 - tsl_pct / 100.0), 4)
                                cur_active = pos.get("active_stop")
                                if cur_active is None or cand_tsl > float(cur_active):
                                    pos["active_stop"] = cand_tsl
                                    dirty = True
                                    if exec_mode == "live_auto":
                                        self._place_or_update_protective_stop_locked(
                                            rt, sym_u, pos, reason="TRAILING_STOP_RATCHET"
                                        )
                            if sl_pct > 0 and ltp <= pos["entry_price"] * (1.0 - sl_pct / 100.0):
                                exit_reason = f"STOP_LOSS (-{sl_pct:.1f}%)"
                            elif tsl_pct > 0 and pos["highest_price"] > pos["entry_price"] and ltp <= pos["highest_price"] * (1.0 - tsl_pct / 100.0):
                                exit_reason = f"TRAILING_SL (-{tsl_pct:.1f}%)"
                            elif tp_pct > 0 and ltp >= pos["entry_price"] * (1.0 + tp_pct / 100.0):
                                exit_reason = f"TAKE_PROFIT (+{tp_pct:.1f}%)"
                            elif exit_sig:
                                exit_reason = "STRATEGY_EXIT"
                        else:
                            if tsl_pct > 0 and pos["highest_price"] < pos["entry_price"]:
                                cand_tsl = round(pos["highest_price"] * (1.0 + tsl_pct / 100.0), 4)
                                cur_active = pos.get("active_stop")
                                if cur_active is None or cand_tsl < float(cur_active):
                                    pos["active_stop"] = cand_tsl
                                    dirty = True
                                    if exec_mode == "live_auto":
                                        self._place_or_update_protective_stop_locked(
                                            rt, sym_u, pos, reason="TRAILING_STOP_RATCHET"
                                        )
                            if sl_pct > 0 and ltp >= pos["entry_price"] * (1.0 + sl_pct / 100.0):
                                exit_reason = f"STOP_LOSS (-{sl_pct:.1f}%)"
                            elif tsl_pct > 0 and pos["highest_price"] < pos["entry_price"] and ltp >= pos["highest_price"] * (1.0 + tsl_pct / 100.0):
                                exit_reason = f"TRAILING_SL (-{tsl_pct:.1f}%)"
                            elif tp_pct > 0 and ltp <= pos["entry_price"] * (1.0 - tp_pct / 100.0):
                                exit_reason = f"TAKE_PROFIT (+{tp_pct:.1f}%)"
                            elif exit_sig:
                                exit_reason = "STRATEGY_EXIT"

                    if exit_reason and abs_qty > 0:
                        exit_side = "COVER" if is_short_pos else "SELL"
                        # C-01 / C-03 GUARD: Never submit duplicate exit while a non-protective OMS order is working!
                        if self._oms.has_active_order(rt["id"], sym_u, exclude_protective_stops=True):
                            rt["last_note"] = f"Working order already active for {sym_u}; suppressing duplicate {exit_side}."
                        else:
                            exit_purpose = exit_reason.split()[0]
                            intent_key = (
                                f"{today_key}:{pos.get('entry_at_ist') or bar_key}"
                                if exit_purpose.startswith("INTRADAY_")
                                else str(pos.get("entry_at_ist") or bar_key)
                            )
                            exit_coid = _deterministic_client_order_id(
                                rt["id"], sym_u, exit_side, exit_purpose, intent_key
                            )
                            ev = self._handle_signal_locked(
                                rt,
                                sym_u,
                                exit_side,
                                abs_qty,
                                ltp,
                                exit_reason,
                                client_order_id=exit_coid,
                            )
                            if ev:
                                actions_taken.append(ev)
                                dirty = True
                elif eff_entry_dir and (not is_sq_time_now) and len(rt["positions"]) < max_slots:
                    entry_side = "SHORT" if eff_entry_dir == "SELL" else "BUY"
                    if is_stale_quote:
                        actions_taken.append(
                            {
                                "kind": "blocked",
                                "symbol": sym_u,
                                "side": entry_side,
                                "reasons": [
                                    freshness_reason
                                    or f"Stale/unverified quote ({freshness.get('status', 'stale')}); new entries blocked."
                                ],
                            }
                        )
                    elif self._oms.has_active_order(rt["id"], sym_u, exclude_protective_stops=True):
                        rt["last_note"] = f"Working order already active for {sym_u}; suppressing duplicate entry."
                    else:
                        sig_marker = f"{entry_side}:{bar_key}"
                        if st.get("last_sig_key") != sig_marker:
                            contract = self._resolve_contract_locked(rt, sym_u)
                            qty = self._compute_order_qty(rt, ltp, symbol=sym_u, contract=contract)
                            if qty >= 1:
                                st["last_sig_key"] = sig_marker
                                entry_coid = _deterministic_client_order_id(
                                    rt["id"], sym_u, entry_side, "ENTRY", bar_key
                                )
                                ev = self._handle_signal_locked(
                                    rt,
                                    sym_u,
                                    entry_side,
                                    qty,
                                    ltp,
                                    "STRATEGY_ENTRY",
                                    client_order_id=entry_coid,
                                )
                                if ev:
                                    actions_taken.append(ev)
                                    dirty = True

                # Recompute live MTM unrealized P&L (supports both signed long >0 and short <0)
                prev_unreal = float(rt.get("unrealized_pnl") or 0.0)
                unreal = 0.0
                for p in rt["positions"].values():
                    unreal += (float(p["last_price"]) - float(p["entry_price"])) * int(p["qty"])
                rt["unrealized_pnl"] = round(unreal, 2)
                if abs(rt["unrealized_pnl"] - prev_unreal) >= 0.01:
                    dirty = True
                # Once all protected positions close during PAUSED_PROTECTING, stop worker cleanly
                if rt["status"] == "PAUSED_PROTECTING" and not rt["positions"]:
                    rt["status"] = "PAUSED"
                    rt["protection_mode"] = "flat"
                    rt["stop_event"].set()
                    rt["last_note"] = "Paused: all open positions exited via protection rules; monitoring stopped cleanly."
                    dirty = True
                if dirty:
                    self._persist_deployment_locked(rt)

            if stale_alert_msg and rt["exec_mode"] != "paper":
                try:
                    self._notifier.notify_event(
                        "STALE_QUOTE",
                        f"Stale Market Data on {rt['name']} ({sym_u})",
                        [stale_alert_msg],
                    )
                except Exception:
                    pass
            if eval_alert_msg:
                try:
                    self._notifier.notify_event(
                        "STRATEGY_ERROR",
                        f"Strategy Error in {rt['name']}",
                        [eval_alert_msg],
                    )
                except Exception:
                    pass

        if actions_taken:
            self._broadcast("deployments:tick", {"actions": actions_taken})
        return {"ok": True, "actions": actions_taken}

    def trigger_manual_signal(
        self,
        deployment_id: str,
        *,
        symbol: str,
        side: str,
        price: float,
        qty: Optional[int] = None,
        reason: str = "SIGNAL_TRIGGER",
        client_order_id: str = "",
    ) -> Dict[str, Any]:
        """Deterministic signal trigger (useful for testing & manual simulation)."""
        sym_u = symbol.strip().upper()
        side_u = side.strip().upper()
        with self._lock:
            rt = self._runtime.get(deployment_id)
            if not rt:
                raise ValueError(f"Deployment '{deployment_id}' not found.")
            if rt["status"] != "RUNNING":
                raise ValueError(f"Deployment '{deployment_id}' is {rt['status']}, not RUNNING.")
            eff_qty = int(qty) if (qty and int(qty) > 0) else (
                abs(int(rt["positions"][sym_u]["qty"]))
                if (side_u in {"SELL", "COVER"} and sym_u in rt["positions"])
                else max(1, self._compute_order_qty(rt, price))
            )
            ev = self._handle_signal_locked(
                rt, sym_u, side_u, eff_qty, float(price), reason, client_order_id=client_order_id
            )
            unreal = sum((float(p["last_price"]) - float(p["entry_price"])) * int(p["qty"]) for p in rt["positions"].values())
            rt["unrealized_pnl"] = round(unreal, 2)
            self._persist_deployment_locked(rt)
        self._broadcast("deployments:update")
        return ev or {"ok": False}

    def _handle_signal_locked(
        self,
        rt: Dict[str, Any],
        symbol: str,
        side: str,
        qty: int,
        price: float,
        reason: str,
        *,
        client_order_id: str = "",
    ) -> Optional[Dict[str, Any]]:
        mode = rt["exec_mode"]
        cfg = self._charges_cfg_for(rt["spec"])
        side_u = side.strip().upper()

        if mode == "paper":
            # C-06: Paper trading runs through the EXACT SAME RiskLimitManager gate,
            # canonical OrderRequest, shared execution simulator, and OMS pipeline as live!
            contract = self._resolve_contract_locked(rt, symbol)
            if side_u in {"SELL", "COVER"}:
                pos_obj = rt["positions"].get(symbol)
                open_abs = abs(int(pos_obj["qty"])) if pos_obj is not None else None
                check = self._risk.check_exit(
                    symbol=symbol,
                    quantity=qty,
                    price=price,
                    transaction_type=side_u,
                    open_position_qty=open_abs,
                )
            else:
                try:
                    p_open, p_gross, p_pend, p_loss = self._paper_risk_context_locked(rt)
                except RiskInputUnavailableError as exc:
                    block_reasons = list(exc.failures)
                    rt["last_note"] = f"Paper entry BLOCKED (risk input failure): {'; '.join(block_reasons)}"
                    self._audit.log(
                        event_type="RISK_INPUT_FAILURE",
                        actor="deploy_engine",
                        payload={"deployment_id": rt["id"], "exec_mode": "paper", "symbol": symbol, "side": side_u, "errors": block_reasons},
                    )
                    return {"kind": "blocked", "symbol": symbol, "side": side_u, "reasons": block_reasons}
                check = self._risk.check_entry(
                    symbol=symbol,
                    quantity=qty,
                    price=price,
                    transaction_type=side_u,
                    current_open_positions=p_open,
                    current_gross_exposure_inr=p_gross,
                    pending_exposure_inr=p_pend,
                    daily_loss_inr=p_loss,
                    watchdog_degraded=False,
                    exchange=rt["exchange"],
                    instrument_key=rt["instrument_keys"].get(symbol, ""),
                    contract=contract,
                )
            if not check["allowed"]:
                block_reason = "; ".join(check["reasons"])
                rt["last_note"] = f"Paper order BLOCKED by risk gate ({block_reason})."
                return {"kind": "blocked", "symbol": symbol, "side": side_u, "reasons": check["reasons"]}

            # Cancel any active protective stop before manual/strategy exit in paper mode too
            if side_u in {"SELL", "COVER"}:
                pos_obj = rt["positions"].get(symbol)
                if pos_obj is not None and (pos_obj.get("broker_stop_coid") or pos_obj.get("broker_stop_order_id")):
                    cancel_res = self._cancel_protective_stop_locked(
                        rt, symbol, pos_obj, reason=f"SUPERSEDED_BY_{reason[:24]}", broker_adapter=self._paper_adapter
                    )
                    if cancel_res.get("already_filled"):
                        return {"kind": "already_closed_by_stop", "symbol": symbol, "side": side_u}

            req = OrderRequest(
                symbol=symbol,
                side=side_u,
                quantity=qty,
                exchange=rt["exchange"],
                instrument_key=rt["instrument_keys"].get(symbol, ""),
                order_type="MARKET",
                product=str(rt["spec"].get("product") or "MIS"),
                client_order_id=client_order_id,
                tag=f"paper:{rt['id']}",
                metadata={
                    "reference_price": price,
                    "exchange": rt["exchange"],
                    "lot_size": contract.effective_lot_size,
                    "tick_size": contract.effective_tick_size,
                    "segment": contract.segment,
                    "is_intraday": is_intraday_timeframe(rt["timeframe"]),
                },
            )
            order_rec, delta_qty, fill_px = self._oms.submit_order(
                req,
                self._paper_adapter,
                deployment_id=rt["id"],
                exec_mode="paper",
                reason=reason,
                reference_price=price,
                contract=contract,
            )
            if delta_qty > 0:
                res = self._apply_verified_fill_locked(
                    rt,
                    symbol,
                    side_u,
                    delta_qty,
                    fill_px or price,
                    reason,
                    cfg,
                    broker_order_id=order_rec["broker_order_id"],
                )
                res["order"] = order_rec
                return res
            if str(order_rec.get("status") or "") in {OrderStatus.OPEN.value, OrderStatus.SUBMITTED.value, OrderStatus.PENDING.value}:
                return {"kind": "submitted", "symbol": symbol, "side": side_u, "status": order_rec["status"], "order": order_rec}
            return {"kind": "rejected", "order": order_rec, "error": order_rec.get("rejection_reason", "")}

        if mode == "live_alert":
            alert = self._create_alert_db(
                deployment_id=rt["id"],
                deployment_name=rt["name"],
                symbol=symbol,
                exchange=rt["exchange"],
                instrument_key=rt["instrument_keys"].get(symbol, ""),
                side=side_u,
                qty=qty,
                signal_price=price,
                reason=reason,
                product=str(rt["spec"].get("product") or "MIS"),
            )
            rt["last_note"] = f"1-Click Alert queued: {side_u} {qty} {symbol} @ ₹{price:.2f} ({reason})."
            self._audit.log(
                event_type="ACTIONABLE_ALERT_CREATED",
                actor="deploy_engine",
                payload={"deployment_id": rt["id"], "alert_id": alert["id"], "symbol": symbol, "side": side_u, "qty": qty, "price": price},
            )
            return {"kind": "alert", "alert": alert}

        # mode == "live_auto": Strictly split check_exit (always allowed) vs check_entry (account-wide, FAIL CLOSED on C-07!)
        contract = self._resolve_contract_locked(rt, symbol)
        if side_u in {"SELL", "COVER"}:
            pos_obj = rt["positions"].get(symbol)
            open_abs = abs(int(pos_obj["qty"])) if pos_obj is not None else None
            check = self._risk.check_exit(
                symbol=symbol,
                quantity=qty,
                price=price,
                transaction_type=side_u,
                open_position_qty=open_abs,
            )
        else:
            try:
                acct_open, acct_gross, pending_exp, daily_loss, wd_degraded, avail_margin = self._account_risk_context_locked(rt)
            except RiskInputUnavailableError as exc:
                block_reasons = list(exc.failures)
                msg = "; ".join(block_reasons)
                rt["last_note"] = f"Live entry BLOCKED — risk input unavailable ({msg})."
                logger.error(
                    "C-07 FAIL-CLOSED: Blocking live entry %s %s %s on deployment %s due to risk input failure: %s",
                    side_u, qty, symbol, rt["id"], msg,
                )
                self._audit.log(
                    event_type="RISK_INPUT_FAILURE",
                    actor="deploy_engine",
                    payload={
                        "deployment_id": rt["id"],
                        "symbol": symbol,
                        "side": side_u,
                        "qty": qty,
                        "errors": block_reasons,
                    },
                )
                try:
                    self._notifier.notify_event(
                        "RISK_INPUT_FAILURE",
                        f"Live Entry Blocked (Risk Input Error) — {rt['name']} ({symbol})",
                        block_reasons,
                    )
                except Exception:
                    pass
                return {"kind": "blocked", "symbol": symbol, "side": side_u, "reasons": block_reasons, "risk_input_failure": True}

            check = self._risk.check_entry(
                symbol=symbol,
                quantity=qty,
                price=price,
                transaction_type=side_u,
                current_open_positions=acct_open,
                current_gross_exposure_inr=acct_gross,
                pending_exposure_inr=pending_exp,
                daily_loss_inr=daily_loss,
                watchdog_degraded=wd_degraded,
                available_margin_inr=avail_margin,
                exchange=rt["exchange"],
                instrument_key=rt["instrument_keys"].get(symbol, ""),
                contract=contract,
            )
        if not check["allowed"]:
            block_reason = "; ".join(check["reasons"])
            rt["last_note"] = f"Auto-order BLOCKED by safety gate ({block_reason})."
            return {"kind": "blocked", "symbol": symbol, "side": side_u, "reasons": check["reasons"]}

        # C-03: Before dispatching a live exit, cancel the position's resting broker-side protective stop!
        if side_u in {"SELL", "COVER"}:
            pos_obj = rt["positions"].get(symbol)
            if pos_obj is not None and (pos_obj.get("broker_stop_coid") or pos_obj.get("broker_stop_order_id")):
                cancel_res = self._cancel_protective_stop_locked(
                    rt, symbol, pos_obj, reason=f"SUPERSEDED_BY_{reason[:24]}"
                )
                if cancel_res.get("already_filled"):
                    rt["last_note"] = f"Broker-side protective stop already closed {symbol}; skipped duplicate exit."
                    return {"kind": "already_closed_by_stop", "symbol": symbol, "side": side_u}

        return self._dispatch_live_broker_order_locked(
            rt, symbol, side_u, qty, price, reason, cfg, client_order_id=client_order_id
        )

    def _today_realized_pnl_locked(self, *, exec_mode_scope: str = "live") -> float:
        """
        Compute today's IST trading-day realized NET P&L (after charges) from SQLite (C-02 / C-07).
        Strictly fails closed: raises RiskInputUnavailableError on ANY DB error rather than returning 0.0.
        """
        today_prefix = datetime.now(tz=IST_TZ).strftime("%Y-%m-%d")
        scope = (exec_mode_scope or "live").strip().lower()
        mode_clause = "d.exec_mode = 'paper'" if scope == "paper" else "d.exec_mode != 'paper'"
        try:
            with self._connect() as conn:
                row = conn.execute(
                    f"""
                    SELECT COALESCE(SUM(t.net_pnl), 0.0) AS day_pnl
                    FROM deployment_trades t
                    JOIN deployments d ON d.id = t.deployment_id
                    WHERE {mode_clause} AND t.executed_at_ist LIKE ?
                    """,
                    (f"{today_prefix}%",),
                ).fetchone()
            return float(row["day_pnl"] or 0.0) if row else 0.0
        except Exception as exc:
            msg = f"Authoritative today IST realized P&L query failed ({exc.__class__.__name__}: {exc})"
            logger.error("C-07 FAIL-CLOSED: %s", msg, exc_info=True)
            raise RiskInputUnavailableError(msg, failures=[msg]) from exc

    def _paper_risk_context_locked(
        self,
        rt: Dict[str, Any],
    ) -> Tuple[int, float, float, float]:
        """Build paper-scoped portfolio risk snapshot so Paper enforces RiskLimitManager identically to live (C-06)."""
        identities: Dict[str, Dict[str, Any]] = {}
        unrealized = 0.0
        for dep in self._runtime.values():
            if dep["exec_mode"] != "paper":
                continue
            dep_exch = str(dep.get("exchange") or "NSE").strip().upper()
            dep_prod = str((dep.get("spec") or {}).get("product") or "MIS").strip().upper()
            for sym, p in dep["positions"].items():
                q_abs = abs(int(p.get("qty") or 0))
                if q_abs <= 0:
                    continue
                px = float(p.get("last_price") or p.get("entry_price") or 0.0)
                c = self._resolve_contract_locked(dep, sym)
                ident = build_position_identity(
                    symbol=sym,
                    exchange=dep_exch,
                    segment=c.segment,
                    instrument_key=str(dep.get("instrument_keys", {}).get(sym) or c.upstox_key or ""),
                    product=dep_prod,
                    expiry=c.expiry,
                    strike=c.strike,
                    option_type=c.option_type,
                )
                entry = identities.get(ident)
                if entry is None:
                    identities[ident] = {"symbol": sym.upper(), "qty": q_abs, "notional": q_abs * px}
                else:
                    entry["qty"] += q_abs
                    entry["notional"] += q_abs * px
            unrealized += float(dep.get("unrealized_pnl") or 0.0)

        today_realized = self._today_realized_pnl_locked(exec_mode_scope="paper")
        total_day_pnl = today_realized + unrealized
        open_positions = len(identities)
        gross_exposure = sum(v["notional"] for v in identities.values())
        pending_exposure = self._oms.get_pending_exposure_inr(broker_id="paper", exclude_paper=False)
        daily_loss = max(0.0, -total_day_pnl)
        return open_positions, round(gross_exposure, 2), round(pending_exposure, 2), round(daily_loss, 2)

    def _account_risk_context_locked(
        self,
        rt: Dict[str, Any],
        *,
        broker_adapter: Optional[BrokerBase] = None,
    ) -> Tuple[int, float, float, float, bool, Optional[float]]:
        """
        Build an authoritative account-wide risk snapshot (C-02 / C-07 FAIL-CLOSED):
        1. Internal AlgoDesk live deployments (attribution layer).
        2. Authoritative IST today realized NET P&L from SQLite `deployment_trades.net_pnl`
           (NO test-only in-memory fallback; fails closed on DB error).
        3. Authoritative broker positions (`broker.get_positions()`), funds (`broker.get_funds()`),
           and open working orders (`broker.get_orders()`).
        4. ANY exception while loading DB P&L or broker positions/funds/orders raises
           `RiskInputUnavailableError` so live entries are BLOCKED (fail closed) while
           exits remain permitted.
        """
        failures: List[str] = []
        internal_identities: Dict[str, Dict[str, Any]] = {}
        internal_unrealized = 0.0
        for dep in self._runtime.values():
            if dep["exec_mode"] == "paper":
                continue
            dep_exch = str(dep.get("exchange") or "NSE").strip().upper()
            dep_prod = str((dep.get("spec") or {}).get("product") or "MIS").strip().upper()
            for sym, p in dep["positions"].items():
                q_abs = abs(int(p.get("qty") or 0))
                if q_abs <= 0:
                    continue
                px = float(p.get("last_price") or p.get("entry_price") or 0.0)
                c = self._resolve_contract_locked(dep, sym)
                ident = build_position_identity(
                    symbol=sym,
                    exchange=dep_exch,
                    segment=c.segment,
                    instrument_key=str(dep.get("instrument_keys", {}).get(sym) or c.upstox_key or ""),
                    product=dep_prod,
                    expiry=c.expiry,
                    strike=c.strike,
                    option_type=c.option_type,
                )
                entry = internal_identities.get(ident)
                if entry is None:
                    internal_identities[ident] = {"symbol": sym.upper(), "qty": q_abs, "notional": q_abs * px}
                else:
                    entry["qty"] += q_abs
                    entry["notional"] += q_abs * px
            internal_unrealized += float(dep.get("unrealized_pnl") or 0.0)

        # Authoritative trading-day bounded realized NET P&L from SQLite (NO in-memory test fallback!)
        today_realized = self._today_realized_pnl_locked(exec_mode_scope="live")
        total_day_pnl = today_realized + internal_unrealized

        open_positions = len(internal_identities)
        gross_exposure = sum(v["notional"] for v in internal_identities.values())
        pending_exposure = self._oms.get_pending_exposure_inr(exclude_paper=True)
        avail_margin: Optional[float] = None

        # Resolve authoritative trading broker adapter
        adapter = broker_adapter
        if adapter is None:
            try:
                trading_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
                cand = self._broker_resolver(trading_broker)
                if getattr(cand, "_connected", False) or (hasattr(cand, "is_authenticated") and cand.is_authenticated()):
                    adapter = cand
            except Exception as exc:
                failures.append(f"Broker adapter lookup failed: {exc.__class__.__name__}: {exc}")

        if adapter is not None:
            try:
                broker_positions = list(adapter.get_positions() or [])
                internal_syms = {v["symbol"] for v in internal_identities.values()}
                external_pnl = 0.0
                for bp in broker_positions:
                    q_abs = abs(int(getattr(bp, "quantity", 0) or 0))
                    if q_abs <= 0:
                        continue
                    bp_ident = getattr(bp, "identity_key", "") or build_position_identity(
                        symbol=str(getattr(bp, "symbol", "")),
                        exchange=str(getattr(bp, "exchange", "NSE")),
                        instrument_key=str(getattr(bp, "instrument_key", "")),
                        product=str(getattr(bp, "product", "MIS")),
                    )
                    bp_sym = str(getattr(bp, "symbol", "") or "").strip().upper()
                    bp_notional = float(getattr(bp, "market_value", 0.0) or 0.0)
                    if bp_ident in internal_identities:
                        diff = bp_notional - internal_identities[bp_ident]["notional"]
                        if diff > 0:
                            gross_exposure += diff
                    elif bp_sym in internal_syms:
                        open_positions += 1
                        gross_exposure += bp_notional
                        external_pnl += float(getattr(bp, "realized_pnl", 0.0) or 0.0) + float(
                            getattr(bp, "unrealized_pnl", 0.0) or 0.0
                        )
                    else:
                        open_positions += 1
                        gross_exposure += bp_notional
                        external_pnl += float(getattr(bp, "realized_pnl", 0.0) or 0.0) + float(
                            getattr(bp, "unrealized_pnl", 0.0) or 0.0
                        )
                total_day_pnl += external_pnl
            except Exception as exc:
                msg = f"Broker get_positions() failed ({exc.__class__.__name__}: {exc})"
                logger.error("C-07 FAIL-CLOSED: %s", msg)
                failures.append(msg)

            try:
                funds = adapter.get_funds()
                if isinstance(funds, dict) and funds.get("available") is not None:
                    avail_margin = float(funds["available"])
            except Exception as exc:
                msg = f"Broker get_funds() failed ({exc.__class__.__name__}: {exc})"
                logger.error("C-07 FAIL-CLOSED: %s", msg)
                failures.append(msg)

            try:
                broker_orders = list(adapter.get_orders() or [])
                broker_pending = 0.0
                for bo in broker_orders:
                    st = getattr(bo, "status", None)
                    if st is not None and getattr(st, "is_active", False):
                        req = getattr(bo, "request", None)
                        rem = int(getattr(bo, "remaining_quantity", 0) or 0)
                        px = float(getattr(req, "price", 0.0) or getattr(bo, "average_fill_price", 0.0) or 0.0)
                        if rem > 0 and px > 0 and str(getattr(req, "side", "")).upper() in {"BUY", "SHORT"}:
                            broker_pending += rem * px
                pending_exposure = max(pending_exposure, round(broker_pending, 2))
            except Exception as exc:
                msg = f"Broker get_orders() failed ({exc.__class__.__name__}: {exc})"
                logger.error("C-07 FAIL-CLOSED: %s", msg)
                failures.append(msg)

        if failures:
            raise RiskInputUnavailableError(
                f"Risk inputs unavailable (fail-closed): {'; '.join(failures)}",
                failures=failures,
            )

        daily_loss = max(0.0, -total_day_pnl)
        wd_degraded = bool(self._watchdog.is_degraded) if self._watchdog is not None else False
        if avail_margin is None and self._watchdog is not None:
            try:
                wd_st = self._watchdog.status()
                last_eval = wd_st.get("last_evaluation") if isinstance(wd_st, dict) else None
                if isinstance(last_eval, dict) and last_eval.get("broker_connected"):
                    tel = last_eval.get("telemetry") or {}
                    if "available_margin_inr" in tel and tel["available_margin_inr"] is not None:
                        avail_margin = float(tel["available_margin_inr"])
            except Exception:
                avail_margin = None
        return open_positions, round(gross_exposure, 2), round(pending_exposure, 2), round(daily_loss, 2), wd_degraded, avail_margin

    def _apply_verified_fill_locked(
        self,
        rt: Dict[str, Any],
        symbol: str,
        side: str,
        qty: int,
        price: float,
        reason: str,
        cfg: ChargesConfig,
        broker_order_id: str = "",
    ) -> Dict[str, Any]:
        """
        Update deployment cash, signed position (+qty long, -qty short), charges,
        and realized P&L STRICTLY from a verified fill delta (`qty > 0`).
        Supports both full and partial fills cleanly.
        """
        clean_side = side.strip().upper()
        txn = "BUY" if clean_side in {"BUY", "COVER"} else "SELL"
        leg = charges_engine.calculate_leg(side=txn, price=price, quantity=qty, cfg=cfg, include_slippage=False)
        leg_charges = leg.statutory_and_brokerage
        rt["total_charges"] = round(rt["total_charges"] + leg_charges, 2)

        pos = rt["positions"].get(symbol)
        sl_pct = float((rt.get("spec") or {}).get("stop_loss_pct") or 0.0)
        if clean_side == "BUY":
            outlay = (qty * price) + leg_charges
            rt["cash"] = round(rt["cash"] - outlay, 2)
            if pos is not None and int(pos["qty"]) > 0:
                old_qty = int(pos["qty"])
                new_qty = old_qty + qty
                avg_px = ((old_qty * float(pos["entry_price"])) + (qty * price)) / float(new_qty)
                pos["qty"] = new_qty
                pos["entry_price"] = round(avg_px, 4)
                pos["last_price"] = price
                pos["highest_price"] = max(float(pos["highest_price"]), price)
                pos["entry_charges"] = float(pos.get("entry_charges", 0.0)) + leg_charges
                if int(pos.get("trail_steps", -1)) < 0:
                    pos["active_stop"] = initial_stop_price(pos["entry_price"], False, sl_pct)
            else:
                rt["positions"][symbol] = {
                    "symbol": symbol,
                    "qty": qty,
                    "entry_price": price,
                    "last_price": price,
                    "highest_price": price,
                    "entry_charges": leg_charges,
                    "entry_at_ist": _now_ist(),
                    "active_stop": initial_stop_price(price, False, sl_pct),
                    "trail_steps": -1,
                    "broker_stop_order_id": "",
                    "broker_stop_coid": "",
                    "broker_stop_trigger_price": None,
                    "broker_stop_limit_price": None,
                    "broker_stop_order_type": "",
                }
            pos_now = rt["positions"][symbol]
            stop_info: Optional[Dict[str, Any]] = None
            if rt["exec_mode"] == "live_auto" and pos_now.get("active_stop") is not None:
                stop_info = self._place_or_update_protective_stop_locked(
                    rt, symbol, pos_now, reason="AUTO_PROTECTIVE_STOP_ON_ENTRY"
                )
            rt["last_note"] = f"BUY {qty} {symbol} @ ₹{price:.2f} (Charges ₹{leg_charges:.2f})."
            out_ev: Dict[str, Any] = {"kind": "fill", "side": "BUY", "symbol": symbol, "qty": qty, "price": price, "charges": round(leg_charges, 2), "broker_order_id": broker_order_id}
            if stop_info:
                out_ev["protective_stop"] = stop_info
            return out_ev

        if clean_side == "SHORT":
            outlay = (qty * price) + leg_charges
            rt["cash"] = round(rt["cash"] - outlay, 2)
            if pos is not None and int(pos["qty"]) < 0:
                old_abs = abs(int(pos["qty"]))
                new_abs = old_abs + qty
                avg_px = ((old_abs * float(pos["entry_price"])) + (qty * price)) / float(new_abs)
                pos["qty"] = -new_abs
                pos["entry_price"] = round(avg_px, 4)
                pos["last_price"] = price
                pos["highest_price"] = min(float(pos["highest_price"]), price)
                pos["entry_charges"] = float(pos.get("entry_charges", 0.0)) + leg_charges
                if int(pos.get("trail_steps", -1)) < 0:
                    pos["active_stop"] = initial_stop_price(pos["entry_price"], True, sl_pct)
            else:
                rt["positions"][symbol] = {
                    "symbol": symbol,
                    "qty": -qty,
                    "entry_price": price,
                    "last_price": price,
                    "highest_price": price,
                    "entry_charges": leg_charges,
                    "entry_at_ist": _now_ist(),
                    "active_stop": initial_stop_price(price, True, sl_pct),
                    "trail_steps": -1,
                    "broker_stop_order_id": "",
                    "broker_stop_coid": "",
                    "broker_stop_trigger_price": None,
                    "broker_stop_limit_price": None,
                    "broker_stop_order_type": "",
                }
            pos_now = rt["positions"][symbol]
            stop_info = None
            if rt["exec_mode"] == "live_auto" and pos_now.get("active_stop") is not None:
                stop_info = self._place_or_update_protective_stop_locked(
                    rt, symbol, pos_now, reason="AUTO_PROTECTIVE_STOP_ON_ENTRY"
                )
            rt["last_note"] = f"SHORT {qty} {symbol} @ ₹{price:.2f} (Charges ₹{leg_charges:.2f})."
            out_ev = {"kind": "fill", "side": "SHORT", "symbol": symbol, "qty": qty, "price": price, "charges": round(leg_charges, 2), "broker_order_id": broker_order_id}
            if stop_info:
                out_ev["protective_stop"] = stop_info
            return out_ev

        # Closing legs: SELL closes long (+qty), COVER closes short (-qty)
        if clean_side == "COVER" or (pos is not None and int(pos["qty"]) < 0):
            old_abs = abs(int(pos["qty"])) if pos else qty
            close_qty = min(qty, old_abs) if pos else qty
            entry_px = float(pos["entry_price"]) if pos else price
            prop_entry_chg = (float(pos.get("entry_charges", 0.0)) * (close_qty / float(old_abs))) if (pos and old_abs > 0) else 0.0
            gross_pnl = (entry_px - price) * close_qty
            total_rt_chg = prop_entry_chg + leg_charges
            net_pnl = gross_pnl - total_rt_chg
            rt["cash"] = round(rt["cash"] + (close_qty * entry_px) + gross_pnl - leg_charges, 2)
            rt["realized_pnl"] = round(rt["realized_pnl"] + net_pnl, 2)
            if pos is not None:
                rem_abs = old_abs - close_qty
                if rem_abs <= 0:
                    rt["positions"].pop(symbol, None)
                else:
                    pos["qty"] = -rem_abs
                    pos["entry_charges"] = max(0.0, float(pos.get("entry_charges", 0.0)) - prop_entry_chg)
            rt["last_note"] = f"COVER {close_qty} {symbol} @ ₹{price:.2f} | Net ₹{net_pnl:+,.2f} ({reason})."
            trade = self._record_trade_db(
                deployment_id=rt["id"],
                symbol=symbol,
                side="COVER",
                qty=close_qty,
                entry_price=entry_px,
                exit_price=price,
                gross_pnl=gross_pnl,
                charges=total_rt_chg,
                net_pnl=net_pnl,
                reason=reason,
                broker_order_id=broker_order_id,
            )
            return {"kind": "trade", "trade": trade, "broker_order_id": broker_order_id}

        # SELL closing LONG position (supports partial exit)
        old_qty = int(pos["qty"]) if pos else qty
        close_qty = min(qty, old_qty) if pos else qty
        entry_px = float(pos["entry_price"]) if pos else price
        prop_entry_chg = (float(pos.get("entry_charges", 0.0)) * (close_qty / float(old_qty))) if (pos and old_qty > 0) else 0.0
        gross_pnl = (price - entry_px) * close_qty
        total_rt_chg = prop_entry_chg + leg_charges
        net_pnl = gross_pnl - total_rt_chg
        rt["cash"] = round(rt["cash"] + (close_qty * price) - leg_charges, 2)
        rt["realized_pnl"] = round(rt["realized_pnl"] + net_pnl, 2)
        if pos is not None:
            rem_qty = old_qty - close_qty
            if rem_qty <= 0:
                rt["positions"].pop(symbol, None)
            else:
                pos["qty"] = rem_qty
                pos["entry_charges"] = max(0.0, float(pos.get("entry_charges", 0.0)) - prop_entry_chg)
        rt["last_note"] = f"SELL {close_qty} {symbol} @ ₹{price:.2f} | Net ₹{net_pnl:+,.2f} ({reason})."
        trade = self._record_trade_db(
            deployment_id=rt["id"],
            symbol=symbol,
            side="SELL",
            qty=close_qty,
            entry_price=entry_px,
            exit_price=price,
            gross_pnl=gross_pnl,
            charges=total_rt_chg,
            net_pnl=net_pnl,
            reason=reason,
            broker_order_id=broker_order_id,
        )
        return {"kind": "trade", "trade": trade, "broker_order_id": broker_order_id}

    def _execute_paper_fill_locked(
        self,
        rt: Dict[str, Any],
        symbol: str,
        side: str,
        qty: int,
        price: float,
        reason: str,
        cfg: ChargesConfig,
        broker_order_id: str = "",
    ) -> Dict[str, Any]:
        """Backwards-compatible alias delegating to `_apply_verified_fill_locked`."""
        return self._apply_verified_fill_locked(
            rt, symbol, side, qty, price, reason, cfg, broker_order_id=broker_order_id
        )

    def _build_protected_order_spec_locked(
        self,
        rt: Dict[str, Any],
        side: str,
        ref_price: float,
        contract: InstrumentContract,
        *,
        is_emergency: bool = False,
    ) -> Tuple[str, Optional[float], float]:
        """
        C-03: Build protected marketable LIMIT parameters instead of raw naked MARKET orders.
        Returns `(order_type, limit_price, market_protection_pct)`.
        """
        spec = rt.get("spec") or {}
        default_band = (
            DEFAULT_DERIVATIVE_MARKET_PROTECTION_PCT
            if contract.is_derivative
            else DEFAULT_EQUITY_MARKET_PROTECTION_PCT
        )
        raw_band = spec.get("market_protection_pct")
        band_pct = float(raw_band) if raw_band is not None and float(raw_band) > 0 else default_band
        if is_emergency:
            band_pct = max(EMERGENCY_FLATTEN_PROTECTION_PCT, band_pct)

        exec_style = str(spec.get("live_order_type") or "MARKETABLE_LIMIT").strip().upper()
        if exec_style == "MARKET" or float(ref_price or 0.0) <= 0:
            return "MARKET", None, round(band_pct, 2)

        lim_px = compute_marketable_limit_price(
            side,
            float(ref_price),
            protection_pct=band_pct,
            tick_size=contract.effective_tick_size,
        )
        return "LIMIT", lim_px, round(band_pct, 2)

    def _place_or_update_protective_stop_locked(
        self,
        rt: Dict[str, Any],
        symbol: str,
        pos: Dict[str, Any],
        *,
        broker_adapter: Optional[BrokerBase] = None,
        reason: str = "AUTO_PROTECTIVE_STOP",
    ) -> Optional[Dict[str, Any]]:
        """
        C-03: Place or modify a broker-side protective SL / SL-M order for an open position.
        - Placed immediately upon verified live entry fill.
        - Modified in place on trailing stop ratchets or partial fill additions (with
          cancel-and-replace fallback if broker modify fails).
        """
        signed_q = int(pos.get("qty") or 0)
        abs_q = abs(signed_q)
        if abs_q <= 0:
            return None
        is_short = signed_q < 0
        spec = rt.get("spec") or {}
        sl_pct = float(spec.get("stop_loss_pct") or 0.0)
        active_stop = pos.get("active_stop")
        if active_stop is None or float(active_stop) <= 0:
            if sl_pct > 0 and float(pos.get("entry_price") or 0.0) > 0:
                active_stop = initial_stop_price(float(pos["entry_price"]), is_short, sl_pct)
                pos["active_stop"] = active_stop
            else:
                return None

        contract = self._resolve_contract_locked(rt, symbol)
        stop_px = contract.normalize_price(float(active_stop))
        if stop_px <= 0:
            return None

        close_side = "COVER" if is_short else "SELL"
        stop_type = str(spec.get("protective_stop_order_type") or "SL").strip().upper()
        if stop_type not in {"SL", "SL-M"}:
            stop_type = "SL"
        default_band = (
            DEFAULT_DERIVATIVE_MARKET_PROTECTION_PCT
            if contract.is_derivative
            else DEFAULT_EQUITY_MARKET_PROTECTION_PCT
        )
        band_pct = float(spec.get("market_protection_pct") or default_band)
        stop_limit_px: Optional[float] = (
            compute_marketable_limit_price(
                close_side, stop_px, protection_pct=band_pct, tick_size=contract.effective_tick_size
            )
            if stop_type == "SL"
            else None
        )

        adapter = self._adapter_for_mode(rt["exec_mode"], broker_adapter=broker_adapter)
        existing_coid = str(pos.get("broker_stop_coid") or "").strip()
        existing_oid = str(pos.get("broker_stop_order_id") or "").strip()
        existing_ident = existing_coid or existing_oid

        # If a protective stop is already active on this position, modify it in place!
        if existing_ident:
            prev_trig = pos.get("broker_stop_trigger_price")
            if prev_trig is not None and abs(float(prev_trig) - stop_px) < (contract.effective_tick_size / 2.0):
                rec_existing = self._oms.get_order_by_client_id(existing_coid) if existing_coid else self._oms.get_order_by_broker_id(existing_oid)
                if rec_existing and int(rec_existing.get("quantity") or 0) == abs_q and str(rec_existing.get("status") or "") in {"OPEN", "SUBMITTED", "PENDING"}:
                    return {
                        "action": "unchanged",
                        "broker_order_id": existing_oid,
                        "client_order_id": existing_coid,
                        "trigger_price": stop_px,
                        "limit_price": stop_limit_px,
                        "order_type": stop_type,
                    }
            mod = self._oms.modify_order(
                existing_ident,
                adapter,
                quantity=abs_q,
                trigger_price=stop_px,
                price=stop_limit_px,
                order_type=stop_type,
                reason=reason,
            )
            if mod.get("ok"):
                pos["broker_stop_trigger_price"] = stop_px
                pos["broker_stop_limit_price"] = stop_limit_px
                pos["broker_stop_order_type"] = stop_type
                self._audit.log(
                    event_type="PROTECTIVE_STOP_MODIFIED",
                    actor="deploy_engine",
                    payload={
                        "deployment_id": rt["id"],
                        "symbol": symbol,
                        "broker_order_id": existing_oid,
                        "trigger_price": stop_px,
                        "limit_price": stop_limit_px,
                        "qty": abs_q,
                        "reason": reason,
                    },
                )
                return {
                    "action": "modified",
                    "broker_order_id": existing_oid,
                    "client_order_id": existing_coid,
                    "trigger_price": stop_px,
                    "limit_price": stop_limit_px,
                    "order_type": stop_type,
                }
            # Modify failed (or broker requires cancel-replace) -> cancel old stop before placing fresh one
            try:
                self._oms.cancel_order(existing_ident, adapter, reason=f"REPLACE_STOP:{reason}", actor="deploy_engine")
            except Exception as exc:
                logger.warning("Failed cancelling old protective stop %s during replace: %s", existing_ident, exc)

        stop_coid = _deterministic_client_order_id(
            rt["id"], symbol, close_side, "PROT_SL", f"{pos.get('entry_at_ist') or _now_ist()}:{stop_px:.2f}:{abs_q}"
        )
        req = OrderRequest(
            symbol=symbol,
            side=close_side,
            quantity=abs_q,
            exchange=rt["exchange"],
            instrument_key=rt["instrument_keys"].get(symbol, ""),
            order_type=stop_type,
            product=str(spec.get("product") or "MIS"),
            price=stop_limit_px,
            trigger_price=stop_px,
            client_order_id=stop_coid,
            tag=make_broker_tag(stop_coid, max_len=20),
            market_protection=round(band_pct, 2),
            metadata={
                "reference_price": float(pos.get("last_price") or pos.get("entry_price") or stop_px),
                "exchange": rt["exchange"],
                "lot_size": contract.effective_lot_size,
                "tick_size": contract.effective_tick_size,
                "broker_side_stop": True,
                "protective_stop": True,
                "market_protection": round(band_pct, 2),
            },
        )
        try:
            order_rec, _dq, _px = self._oms.submit_order(
                req,
                adapter,
                deployment_id=rt["id"],
                exec_mode=rt["exec_mode"],
                reason=reason,
                reference_price=stop_px,
                contract=contract,
            )
            if str(order_rec.get("status") or "") == OrderStatus.REJECTED.value:
                err_msg = str(order_rec.get("rejection_reason") or "protective stop rejected")
                logger.error("C-03 PROTECTIVE STOP REJECTED for %s:%s: %s", rt["id"], symbol, err_msg)
                self._audit.log(
                    event_type="PROTECTIVE_STOP_REJECTED",
                    actor="deploy_engine",
                    payload={"deployment_id": rt["id"], "symbol": symbol, "trigger_price": stop_px, "error": err_msg},
                )
                return {"action": "rejected", "error": err_msg, "trigger_price": stop_px}
            oid = str(order_rec.get("broker_order_id") or order_rec.get("client_order_id") or "")
            pos["broker_stop_order_id"] = oid
            pos["broker_stop_coid"] = str(order_rec.get("client_order_id") or stop_coid)
            pos["broker_stop_trigger_price"] = stop_px
            pos["broker_stop_limit_price"] = stop_limit_px
            pos["broker_stop_order_type"] = stop_type
            self._audit.log(
                event_type="PROTECTIVE_STOP_PLACED",
                actor="deploy_engine",
                payload={
                    "deployment_id": rt["id"],
                    "symbol": symbol,
                    "broker_order_id": oid,
                    "client_order_id": pos["broker_stop_coid"],
                    "order_type": stop_type,
                    "trigger_price": stop_px,
                    "limit_price": stop_limit_px,
                    "qty": abs_q,
                    "reason": reason,
                },
            )
            return {
                "action": "placed",
                "broker_order_id": oid,
                "client_order_id": pos["broker_stop_coid"],
                "order_type": stop_type,
                "trigger_price": stop_px,
                "limit_price": stop_limit_px,
                "status": order_rec.get("status"),
            }
        except Exception as exc:
            logger.error("C-03 protective stop submission error for %s:%s: %s", rt["id"], symbol, exc, exc_info=True)
            return {"action": "error", "error": str(exc), "trigger_price": stop_px}

    def _cancel_protective_stop_locked(
        self,
        rt: Dict[str, Any],
        symbol: str,
        pos: Dict[str, Any],
        *,
        reason: str = "EXIT_SUPERSEDED",
        broker_adapter: Optional[BrokerBase] = None,
    ) -> Dict[str, Any]:
        """C-03: Cancel active broker-side protective stop before submitting an opposing exit order."""
        ident = str(pos.get("broker_stop_coid") or pos.get("broker_stop_order_id") or "").strip()
        if not ident:
            return {"ok": True, "skipped": True}
        adapter = self._adapter_for_mode(rt["exec_mode"], broker_adapter=broker_adapter)
        rec = self._oms.get_order_by_client_id(ident) or self._oms.get_order_by_broker_id(ident)
        if rec and str(rec.get("status") or "") == OrderStatus.FILLED.value:
            return {"ok": False, "already_filled": True, "order": rec}
        try:
            res = self._oms.cancel_order(ident, adapter, reason=reason, actor="deploy_engine")
            pos["broker_stop_order_id"] = ""
            pos["broker_stop_coid"] = ""
            pos["broker_stop_trigger_price"] = None
            pos["broker_stop_limit_price"] = None
            pos["broker_stop_order_type"] = ""
            return res
        except Exception as exc:
            logger.warning("Failed cancelling protective stop %s for %s:%s: %s", ident, rt["id"], symbol, exc)
            return {"ok": False, "error": str(exc)}

    def _dispatch_live_broker_order_locked(
        self,
        rt: Dict[str, Any],
        symbol: str,
        side: str,
        qty: int,
        price: float,
        reason: str,
        cfg: ChargesConfig,
        *,
        client_order_id: str = "",
    ) -> Dict[str, Any]:
        if self._require_live_env_lock and not is_live_trading_enabled():
            msg = "Live trading master lock is ON (set ALGODESK_ENABLE_LIVE_TRADING=true to enable real broker orders)."
            rt["last_note"] = f"Live order blocked: {msg}"
            self._audit.log(
                event_type="LIVE_ORDER_BLOCKED_MASTER_LOCK",
                actor="deploy_engine",
                payload={"deployment_id": rt["id"], "symbol": symbol, "side": side, "qty": qty},
            )
            return {"kind": "blocked", "symbol": symbol, "side": side, "reasons": [msg]}

        trading_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
        adapter = self._broker_resolver(trading_broker)
        eff_coid = (client_order_id or "").strip() or f"adk-{uuid.uuid4().hex[:14]}"
        broker_tag = make_broker_tag(eff_coid, max_len=20)
        contract = self._resolve_contract_locked(rt, symbol)
        # C-03: Use marketable LIMIT with configured protection band (never raw naked MARKET by default!)
        ord_type, lim_px, mp_pct = self._build_protected_order_spec_locked(
            rt, side, price, contract, is_emergency=reason.startswith("KILL_SWITCH")
        )
        req = OrderRequest(
            symbol=symbol,
            side=side,
            quantity=qty,
            exchange=rt["exchange"],
            instrument_key=rt["instrument_keys"].get(symbol, ""),
            order_type=ord_type,
            price=lim_px,
            product=str(rt["spec"].get("product") or "MIS"),
            client_order_id=eff_coid,
            tag=broker_tag,
            algo_tag=f"ALGODESK-{rt['strategy_id'][:12].upper()}",
            market_protection=mp_pct,
            metadata={
                "exchange": rt["exchange"],
                "deployment_id": rt["id"],
                "reason": reason,
                "lot_size": contract.effective_lot_size,
                "tick_size": contract.effective_tick_size,
                "reference_price": price,
                "market_protection": mp_pct,
                "marketable_limit_price": lim_px,
            },
        )
        order_rec, delta_qty, fill_px = self._oms.submit_order(
            req,
            adapter,
            deployment_id=rt["id"],
            exec_mode=rt["exec_mode"],
            reason=reason,
            reference_price=price,
            contract=contract,
        )
        oid = str(order_rec.get("broker_order_id") or order_rec.get("client_order_id") or "")
        status = str(order_rec.get("status") or "")

        if status == OrderStatus.REJECTED.value:
            err_msg = str(order_rec.get("rejection_reason") or "Order rejected by broker")
            rt["last_note"] = f"Live order REJECTED on {trading_broker.upper()}: {err_msg}"
            return {
                "kind": "rejected",
                "symbol": symbol,
                "side": side,
                "broker_order_id": oid,
                "order": order_rec,
                "error": err_msg,
            }

        self._audit.log(
            event_type="LIVE_ORDER_SUBMITTED",
            actor="deploy_engine",
            payload={
                "deployment_id": rt["id"],
                "broker": trading_broker,
                "client_order_id": order_rec["client_order_id"],
                "broker_order_id": oid,
                "symbol": symbol,
                "exchange": rt["exchange"],
                "product": req.product,
                "side": side,
                "qty": qty,
                "status": status,
                "filled_qty": int(order_rec.get("filled_quantity") or 0),
                "reason": reason,
            },
        )

        # CRITICAL P0 INVARIANT: ONLY update positions/cash when broker explicitly reports a verified fill delta!
        if delta_qty > 0:
            res = self._apply_verified_fill_locked(
                rt,
                symbol,
                side,
                delta_qty,
                fill_px or price,
                reason,
                cfg,
                broker_order_id=oid,
            )
            res["order"] = order_rec
            return res

        rt["last_note"] = (
            f"Live order {status} on {trading_broker.upper()}: {side} {qty} {rt['exchange']}:{symbol} "
            f"(Order {oid}, awaiting broker fill confirmation)."
        )
        return {
            "kind": "submitted",
            "symbol": symbol,
            "side": side,
            "status": status,
            "broker_order_id": oid,
            "order": order_rec,
        }

    def has_live_trading_activity(self) -> bool:
        """
        Return True only when at least one non-paper (live) deployment is RUNNING,
        holds an open live position, or has an active non-terminal live OMS order.
        Used by RiskWatchdog to stay in zero-API idle standby when no live trading is active.
        """
        with self._lock:
            for rt in self._runtime.values():
                if rt.get("exec_mode") != "paper" and (
                    rt.get("status") in {"RUNNING", "PAUSED_PROTECTING"} or bool(rt.get("positions"))
                ):
                    return True
        try:
            active_orders = self._oms.list_orders(active_only=True, limit=None)
            if any(str(o.get("exec_mode") or "").lower() != "paper" for o in active_orders):
                return True
        except Exception:
            pass
        return False

    def reconcile_orders(
        self,
        *,
        deployment_id: Optional[str] = None,
        broker_adapter: Optional[BrokerBase] = None,
        check_protective_stops: bool = False,
        auto_place_missing_stop: bool = True,
        auto_squareoff_unprotected: bool = False,
    ) -> Dict[str, Any]:
        """Reconcile active OMS orders against the authoritative broker order book and apply verified fill deltas."""
        trading_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
        adapter = broker_adapter or self._broker_resolver(trading_broker)

        def _on_fill(order_rec: Dict[str, Any], delta_qty: int, fill_px: float) -> None:
            did = str(order_rec.get("deployment_id") or "")
            if not did:
                return
            with self._lock:
                rt = self._runtime.get(did)
                if not rt:
                    return
                cfg = self._charges_cfg_for(rt["spec"])
                self._apply_verified_fill_locked(
                    rt,
                    str(order_rec["symbol"]),
                    str(order_rec["side"]),
                    int(delta_qty),
                    float(fill_px or order_rec.get("limit_price") or 0.0),
                    str(order_rec.get("reason") or "BROKER_RECONCILED_FILL"),
                    cfg,
                    broker_order_id=str(order_rec.get("broker_order_id") or ""),
                )
                unreal = sum(
                    (float(p["last_price"]) - float(p["entry_price"])) * int(p["qty"])
                    for p in rt["positions"].values()
                )
                rt["unrealized_pnl"] = round(unreal, 2)
                self._persist_deployment_locked(rt)

        result = self._oms.reconcile_orders(adapter, deployment_id=deployment_id, on_fill=_on_fill)
        if check_protective_stops:
            result["protective_stops_reconcile"] = self.reconcile_protective_stops_on_startup(
                broker_adapter=adapter,
                auto_place_missing_stop=auto_place_missing_stop,
                auto_squareoff_unprotected=auto_squareoff_unprotected,
            )
        if result.get("fills_applied"):
            self._broadcast("deployments:update")
        return result

    def reconcile_protective_stops_on_startup(
        self,
        *,
        deployment_id: Optional[str] = None,
        broker_adapter: Optional[BrokerBase] = None,
        auto_place_missing_stop: bool = True,
        auto_squareoff_unprotected: bool = False,
        squareoff_on_stop_failure: bool = False,
    ) -> Dict[str, Any]:
        """
        C-03 Startup Reconciliation:
        Inspects every open `live_auto` position against active OMS & broker working stop orders.
        Any open position without an active broker-side SL / SL-M / STOP order:
          1. Raises an urgent `UNPROTECTED_LIVE_POSITION` audit event + Telegram alert.
          2. If `auto_squareoff_unprotected=True`, immediately submits a protected square-off exit.
          3. Else if `auto_place_missing_stop=True`, immediately places a broker-side protective stop
             (and optionally squares off if stop placement fails and `squareoff_on_stop_failure=True`).
        """
        trading_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
        adapter = broker_adapter
        if adapter is None:
            try:
                adapter = self._broker_resolver(trading_broker)
            except Exception:
                adapter = None

        active_broker_stops: Dict[str, List[Dict[str, Any]]] = {}
        broker_order_error = ""
        if adapter is not None:
            try:
                for bo in list(adapter.get_orders() or []):
                    st = getattr(bo, "status", None)
                    if st is None or not getattr(st, "is_active", False):
                        continue
                    req = getattr(bo, "request", None)
                    if req is None:
                        continue
                    ot = str(getattr(req, "order_type", "") or "").upper()
                    trig = float(getattr(req, "trigger_price", 0.0) or 0.0)
                    if ot in {"SL", "SL-M", "STOP", "STOP_LIMIT"} or trig > 0:
                        sym_k = str(getattr(req, "symbol", "") or "").strip().upper()
                        active_broker_stops.setdefault(sym_k, []).append(
                            {
                                "order_id": str(getattr(bo, "order_id", "")),
                                "side": str(getattr(req, "side", "")).upper(),
                                "qty": int(getattr(req, "quantity", 0) or 0),
                                "order_type": ot,
                                "trigger_price": trig,
                            }
                        )
            except Exception as exc:
                broker_order_error = f"{exc.__class__.__name__}: {exc}"
                logger.error("Startup protective-stop reconcile failed reading broker orders: %s", exc)

        checked = 0
        protected: List[Dict[str, Any]] = []
        unprotected: List[Dict[str, Any]] = []
        stops_placed: List[Dict[str, Any]] = []
        squared_off: List[Dict[str, Any]] = []
        errors: List[str] = []
        if broker_order_error:
            errors.append(f"broker.get_orders(): {broker_order_error}")

        with self._lock:
            for did, rt in list(self._runtime.items()):
                if deployment_id and did != deployment_id:
                    continue
                if rt.get("exec_mode") != "live_auto" or not rt.get("positions"):
                    continue
                for sym, pos in list(rt["positions"].items()):
                    signed_q = int(pos.get("qty") or 0)
                    abs_q = abs(signed_q)
                    if abs_q <= 0:
                        continue
                    checked += 1
                    expected_close_side = "COVER" if signed_q < 0 else "SELL"
                    expected_txn = "BUY" if signed_q < 0 else "SELL"
                    broker_stops_for_sym = [
                        s
                        for s in active_broker_stops.get(sym.upper(), [])
                        if s["side"] in {expected_close_side, expected_txn} and s["qty"] >= abs_q
                    ]
                    if broker_stops_for_sym:
                        best = broker_stops_for_sym[0]
                        pos["broker_stop_order_id"] = best["order_id"]
                        pos["broker_stop_trigger_price"] = best["trigger_price"]
                        pos["broker_stop_order_type"] = best["order_type"]
                        protected.append({"deployment_id": did, "symbol": sym, "qty": abs_q, "stop_order": best})
                        continue

                    # UNPROTECTED POSITION DETECTED!
                    item = {
                        "deployment_id": did,
                        "deployment_name": rt["name"],
                        "symbol": sym,
                        "qty": signed_q,
                        "entry_price": float(pos.get("entry_price") or 0.0),
                        "active_stop": pos.get("active_stop"),
                    }
                    unprotected.append(item)
                    alert_msg = (
                        f"UNPROTECTED LIVE POSITION: {rt['name']} holds {signed_q} {sym} "
                        f"with NO live broker-side protective stop order!"
                    )
                    logger.critical("C-03 %s", alert_msg)
                    self._audit.log(
                        event_type="UNPROTECTED_LIVE_POSITION",
                        actor="startup_reconcile",
                        payload=item,
                    )
                    try:
                        self._notifier.notify_event(
                            "UNPROTECTED_LIVE_POSITION",
                            f"Unprotected Live Position — {sym}",
                            [alert_msg],
                        )
                    except Exception:
                        pass

                    if auto_squareoff_unprotected and adapter is not None:
                        sq_cnt, sq_errs = self._flatten_deployment_positions_locked(
                            rt,
                            reason="STARTUP_UNPROTECTED_SQUAREOFF",
                            broker_adapter=adapter,
                        )
                        if sq_cnt > 0:
                            squared_off.append({"deployment_id": did, "symbol": sym, "qty": abs_q})
                        errors.extend(sq_errs)
                        self._persist_deployment_locked(rt)
                    elif auto_place_missing_stop and adapter is not None:
                        # Clear stale local stop reference before placing fresh broker stop
                        pos["broker_stop_order_id"] = ""
                        pos["broker_stop_coid"] = ""
                        placed = self._place_or_update_protective_stop_locked(
                            rt,
                            sym,
                            pos,
                            broker_adapter=adapter,
                            reason="STARTUP_RECONCILE_STOP",
                        )
                        if placed and placed.get("action") in {"placed", "modified"}:
                            stops_placed.append({"deployment_id": did, "symbol": sym, **placed})
                        else:
                            err_txt = f"{did}:{sym}: failed to place missing protective stop ({placed})"
                            errors.append(err_txt)
                            if squareoff_on_stop_failure:
                                sq_cnt, sq_errs = self._flatten_deployment_positions_locked(
                                    rt,
                                    reason="STARTUP_STOP_FAILED_SQUAREOFF",
                                    broker_adapter=adapter,
                                )
                                if sq_cnt > 0:
                                    squared_off.append({"deployment_id": did, "symbol": sym, "qty": abs_q})
                                errors.extend(sq_errs)
                        self._persist_deployment_locked(rt)

        return {
            "ok": len(errors) == 0 and (len(unprotected) == 0 or len(stops_placed) + len(squared_off) >= len(unprotected)),
            "checked_positions": checked,
            "protected_positions": protected,
            "unprotected_positions": unprotected,
            "stops_placed": stops_placed,
            "positions_squared_off": squared_off,
            "alerts_raised": len(unprotected),
            "errors": errors,
            "checked_at_ist": _now_ist(),
        }

    def generate_paper_drift_report(
        self,
        *,
        deployment_id: Optional[str] = None,
        date_ist: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        C-06 Daily Paper-vs-Backtest Fill Drift Report:
        Compares executed paper OMS fills against the canonical `execution.simulator`
        backtest fill model on the exact same symbol, side, quantity, and reference price.
        """
        target_day = (date_ist or datetime.now(tz=IST_TZ).strftime("%Y-%m-%d")).strip()[:10]
        orders = self._oms.list_orders(
            deployment_id=deployment_id,
            broker_id="paper",
            limit=500,
        )
        rows: List[Dict[str, Any]] = []
        abs_drifts: List[float] = []
        signed_drifts: List[float] = []
        paper_slippages: List[float] = []
        bt_slippages: List[float] = []

        for rec in orders:
            created = str(rec.get("created_at_ist") or "")
            if target_day and not created.startswith(target_day):
                continue
            filled_qty = int(rec.get("filled_quantity") or 0)
            paper_px = float(rec.get("average_fill_price") or 0.0)
            if filled_qty <= 0 or paper_px <= 0:
                continue
            meta_raw = rec.get("metadata_json") or "{}"
            try:
                meta = json.loads(meta_raw) if isinstance(meta_raw, str) else dict(meta_raw)
            except Exception:
                meta = {}
            ref_px = float(meta.get("reference_price") or rec.get("limit_price") or paper_px)
            if ref_px <= 0:
                continue
            sym = str(rec.get("symbol") or "").upper()
            side = str(rec.get("side") or "BUY").upper()
            exch = str(rec.get("exchange") or "NSE").upper()
            is_buy = side in {"BUY", "COVER"}

            bt_sim = simulate_order_fill(
                side,
                ref_px,
                filled_qty,
                symbol=sym,
                exchange=exch,
                segment=str(meta.get("segment") or "EQUITY"),
                tick_size=float(meta.get("tick_size") or config.DEFAULT_TICK_SIZE),
                lot_size=max(1, int(meta.get("lot_size") or 1)),
            )
            bt_px = bt_sim.fill_price
            drift_bps = ((paper_px - bt_px) / bt_px) * 10000.0 if bt_px > 0 else 0.0
            paper_slip_bps = (
                ((paper_px - ref_px) / ref_px) * 10000.0
                if is_buy
                else ((ref_px - paper_px) / ref_px) * 10000.0
            )
            abs_drifts.append(abs(drift_bps))
            signed_drifts.append(drift_bps)
            paper_slippages.append(paper_slip_bps)
            bt_slippages.append(bt_sim.total_adverse_bps)
            rows.append(
                {
                    "client_order_id": rec.get("client_order_id"),
                    "deployment_id": rec.get("deployment_id"),
                    "symbol": sym,
                    "side": side,
                    "qty": filled_qty,
                    "reference_price": round(ref_px, 4),
                    "paper_fill_price": round(paper_px, 4),
                    "backtest_modeled_price": round(bt_px, 4),
                    "drift_bps": round(drift_bps, 2),
                    "paper_slippage_bps": round(paper_slip_bps, 2),
                    "backtest_slippage_bps": round(bt_sim.total_adverse_bps, 2),
                    "liquidity_tier": bt_sim.liquidity_tier,
                    "executed_at_ist": created,
                }
            )

        n = len(rows)
        return {
            "ok": True,
            "date_ist": target_day,
            "deployment_id": deployment_id,
            "paper_simulator_profile": getattr(self._paper_adapter, "profile", "realistic_spread"),
            "fills_compared": n,
            "mean_abs_drift_bps": round(sum(abs_drifts) / n, 2) if n else 0.0,
            "max_abs_drift_bps": round(max(abs_drifts), 2) if n else 0.0,
            "mean_signed_drift_bps": round(sum(signed_drifts) / n, 2) if n else 0.0,
            "avg_paper_slippage_bps": round(sum(paper_slippages) / n, 2) if n else 0.0,
            "avg_backtest_slippage_bps": round(sum(bt_slippages) / n, 2) if n else 0.0,
            "within_parity_band": (max(abs_drifts) <= 5.0) if n else True,
            "rows": rows,
            "generated_at_ist": _now_ist(),
        }

    def reconcile_positions(
        self,
        *,
        deployment_id: Optional[str] = None,
        broker_adapter: Optional[BrokerBase] = None,
        notifier: Optional[Any] = None,
        isolate_external_positions: bool = False,
    ) -> Dict[str, Any]:
        """
        Compare expected live deployment positions against authoritative broker
        `get_positions()` using FULL composite instrument identity (H-02 / H-06):
        `exchange|segment|instrument_key|symbol|product|expiry|strike|option_type`.

        Also distinguishes externally/manually placed broker positions (§6.4)
        from strategy-owned mismatches. On any mismatch, immediately PAUSE
        affected live deployments, record a SEBI audit entry, notify Telegram,
        and report into RiskWatchdog's `position_reconciliation` dimension.
        """
        with self._lock:
            target_deps = [
                rt
                for rt in self._runtime.values()
                if rt["exec_mode"] != "paper"
                and (deployment_id is None or rt["id"] == deployment_id)
                and (rt["status"] in {"RUNNING", "PAUSED_PROTECTING"} or bool(rt["positions"]))
            ]
            if not target_deps:
                return {
                    "ok": True,
                    "checked_deployments": 0,
                    "mismatches": [],
                    "external_positions": [],
                    "halted_deployments": [],
                }

            expected_by_ident: Dict[str, int] = {}
            ident_meta: Dict[str, Dict[str, Any]] = {}
            deps_by_ident: Dict[str, List[str]] = {}
            managed_syms: Set[str] = set()
            for rt in target_deps:
                dep_exch = str(rt.get("exchange") or "NSE").strip().upper()
                dep_prod = str((rt.get("spec") or {}).get("product") or "MIS").strip().upper()
                for sym, pos in rt["positions"].items():
                    sym_u = sym.strip().upper()
                    managed_syms.add(sym_u)
                    contract = self._resolve_contract_locked(rt, sym_u)
                    ident = build_position_identity(
                        symbol=sym_u,
                        exchange=dep_exch,
                        segment=contract.segment,
                        instrument_key=str(rt.get("instrument_keys", {}).get(sym_u) or ""),
                        product=dep_prod,
                        expiry=contract.expiry,
                        strike=contract.strike,
                        option_type=contract.option_type,
                    )
                    q_signed = int(pos.get("qty") or 0)
                    expected_by_ident[ident] = expected_by_ident.get(ident, 0) + q_signed
                    ident_meta[ident] = {
                        "identity_key": ident,
                        "symbol": sym_u,
                        "exchange": dep_exch,
                        "product": dep_prod,
                        "expiry": contract.expiry,
                        "strike": contract.strike,
                        "option_type": contract.option_type,
                    }
                    deps_by_ident.setdefault(ident, []).append(rt["id"])
                for sym in rt["spec"].get("symbols") or []:
                    sym_u = str(sym).strip().upper()
                    managed_syms.add(sym_u)
                    contract = self._resolve_contract_locked(rt, sym_u)
                    ident = build_position_identity(
                        symbol=sym_u,
                        exchange=dep_exch,
                        segment=contract.segment,
                        instrument_key=str(rt.get("instrument_keys", {}).get(sym_u) or ""),
                        product=dep_prod,
                        expiry=contract.expiry,
                        strike=contract.strike,
                        option_type=contract.option_type,
                    )
                    deps_by_ident.setdefault(ident, []).append(rt["id"])

        trading_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
        adapter = broker_adapter or self._broker_resolver(trading_broker)

        # If broker_adapter wasn't explicitly injected, skip silently when broker is offline
        if broker_adapter is None:
            try:
                if not adapter.health_check(timeout=2.5).is_connected:
                    return {
                        "ok": True,
                        "skipped": True,
                        "reason": f"{adapter.display_name} disconnected",
                        "checked_deployments": len(target_deps),
                        "mismatches": [],
                        "external_positions": [],
                        "halted_deployments": [],
                    }
            except Exception as exc:
                if self._watchdog is not None:
                    self._watchdog.report_dimension("position_reconciliation", healthy=False, error=str(exc))
                return {
                    "ok": False,
                    "skipped": True,
                    "position_error": str(exc),
                    "reason": str(exc),
                    "checked_deployments": len(target_deps),
                    "mismatches": [],
                    "external_positions": [],
                    "halted_deployments": [],
                }

        broker_positions = list(adapter.get_positions() or [])
        broker_by_ident: Dict[str, int] = {}
        for bp in broker_positions:
            sym_u = str(getattr(bp, "symbol", "") or "").strip().upper()
            if not sym_u:
                continue
            bp_meta = getattr(bp, "metadata", None) or {}
            bp_exch = str(getattr(bp, "exchange", "NSE") or "NSE").strip().upper()
            bp_prod = str(getattr(bp, "product", "MIS") or "MIS").strip().upper()
            bp_ikey = str(getattr(bp, "instrument_key", "") or "")
            bp_ident = build_position_identity(
                symbol=sym_u,
                exchange=bp_exch,
                segment=str(bp_meta.get("segment") or ""),
                instrument_key=bp_ikey,
                product=bp_prod,
                expiry=bp_meta.get("expiry"),
                strike=bp_meta.get("strike"),
                option_type=bp_meta.get("option_type"),
            )
            # If local position had blank instrument_key while broker returned one, normalize match
            # on (exchange, segment, symbol, product, expiry, strike, option_type) when unique
            matched_ident = bp_ident
            if bp_ident not in expected_by_ident and bp_ident not in deps_by_ident:
                bp_no_key = build_position_identity(
                    symbol=sym_u,
                    exchange=bp_exch,
                    segment=str(bp_meta.get("segment") or ""),
                    instrument_key="",
                    product=bp_prod,
                    expiry=bp_meta.get("expiry"),
                    strike=bp_meta.get("strike"),
                    option_type=bp_meta.get("option_type"),
                )
                if bp_no_key in expected_by_ident or bp_no_key in deps_by_ident:
                    matched_ident = bp_no_key
            signed_q = int(getattr(bp, "signed_quantity", getattr(bp, "quantity", 0)))
            broker_by_ident[matched_ident] = broker_by_ident.get(matched_ident, 0) + signed_q
            ident_meta.setdefault(
                matched_ident,
                {
                    "identity_key": matched_ident,
                    "symbol": sym_u,
                    "exchange": bp_exch,
                    "product": bp_prod,
                    "expiry": bp_meta.get("expiry"),
                    "strike": bp_meta.get("strike"),
                    "option_type": bp_meta.get("option_type"),
                },
            )

        all_idents = sorted(set(expected_by_ident.keys()) | set(broker_by_ident.keys()))
        mismatches: List[Dict[str, Any]] = []
        external_positions: List[Dict[str, Any]] = []
        affected_ids: Set[str] = set()
        for ident in all_idents:
            local_q = expected_by_ident.get(ident, 0)
            broker_q = broker_by_ident.get(ident, 0)
            meta_row = ident_meta.get(ident) or {"identity_key": ident, "symbol": ident}
            sym_u = str(meta_row.get("symbol") or ident)
            if local_q == broker_q:
                continue
            is_unowned_external = local_q == 0 and sym_u not in managed_syms
            if is_unowned_external:
                external_positions.append(
                    {
                        **meta_row,
                        "broker_qty": broker_q,
                        "externally_managed": True,
                        "policy": "tracked_in_account_risk_no_auto_modify",
                    }
                )
                if isolate_external_positions:
                    continue
            mismatches.append(
                {
                    **meta_row,
                    "local_qty": local_q,
                    "broker_qty": broker_q,
                    "delta": broker_q - local_q,
                    "externally_managed": is_unowned_external,
                }
            )
            for did in deps_by_ident.get(ident, []):
                affected_ids.add(did)
            if not deps_by_ident.get(ident):
                for rt in target_deps:
                    affected_ids.add(rt["id"])

        halted_deployments: List[str] = []
        if mismatches:
            summary_lines = [
                f"{m['exchange']}:{m['symbol']}({m['product']}): local={m['local_qty']} vs broker={m['broker_qty']}"
                for m in mismatches[:5]
            ]
            summary_txt = "; ".join(summary_lines)
            with self._lock:
                for did in sorted(affected_ids):
                    rt = self._runtime.get(did)
                    if not rt:
                        continue
                    rt["stop_event"].set()
                    rt["status"] = "PAUSED"
                    rt["last_error"] = f"Broker position mismatch: {summary_txt}"
                    rt["last_note"] = f"HALTED: Broker position mismatch detected ({summary_txt}). Reconcile manually before resuming."
                    self._persist_deployment_locked(rt)
                    halted_deployments.append(did)

            if self._watchdog is not None:
                self._watchdog.report_dimension(
                    "position_reconciliation",
                    healthy=False,
                    error=f"Position mismatch: {summary_txt}",
                    immediate_degrade=True,
                )

            self._audit.log(
                event_type="POSITION_MISMATCH_HALT",
                actor="reconciler",
                payload={
                    "broker": adapter.name,
                    "mismatches": mismatches,
                    "external_positions": external_positions,
                    "halted_deployments": halted_deployments,
                },
            )
            eff_notifier = notifier or self._notifier
            try:
                eff_notifier.notify_event(
                    "POSITION_MISMATCH",
                    f"Position Mismatch on {adapter.name.upper()} — Live Deployments Halted",
                    [
                        *summary_lines,
                        f"Halted deployments: {', '.join(halted_deployments)}",
                    ],
                )
            except Exception:
                pass
            self._refresh_deploy_ws_scope()
            self._broadcast("deployments:update")

        elif self._watchdog is not None:
            self._watchdog.report_dimension("position_reconciliation", healthy=True)

        return {
            "ok": True,
            "broker": adapter.name,
            "checked_deployments": len(target_deps),
            "mismatches": mismatches,
            "external_positions": external_positions,
            "halted_deployments": halted_deployments,
            "reconciled_at_ist": _now_ist(),
        }

    def reconcile_startup(self, *, broker_adapter: Optional[BrokerBase] = None) -> Dict[str, Any]:
        """Run startup order + position reconciliation for any persisted live deployments."""
        has_live = any(rt["exec_mode"] != "paper" for rt in self._runtime.values())
        active_live_orders = [
            o for o in self._oms.list_orders(active_only=True, limit=50) if o.get("exec_mode") != "paper"
        ]
        if not has_live and not active_live_orders:
            return {"ok": True, "skipped": True, "reason": "No persisted live deployments or active live orders."}
        orders_res = self.reconcile_orders(broker_adapter=broker_adapter)
        pos_res = self.reconcile_positions(broker_adapter=broker_adapter)
        return {"ok": True, "orders": orders_res, "positions": pos_res}

    # ── OMS Order Cancellation & Kill-Switch Emergency Handler ───────────

    def _adapter_for_mode(
        self,
        exec_mode: str,
        *,
        broker_adapter: Optional[BrokerBase] = None,
    ) -> BrokerBase:
        if str(exec_mode or "").strip().lower() == "paper":
            return self._paper_adapter
        if broker_adapter is not None:
            return broker_adapter
        trading_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
        return self._broker_resolver(trading_broker)

    def cancel_order(
        self,
        order_identifier: str,
        *,
        reason: str = "Operator cancel",
        actor: str = "operator",
        broker_adapter: Optional[BrokerBase] = None,
        confirm_from_broker: bool = False,
    ) -> Dict[str, Any]:
        """Cancel a single OMS order (including all child slices) using the matching broker or paper adapter."""
        rec = self._oms.get_order_by_client_id(order_identifier) or self._oms.get_order_by_broker_id(order_identifier)
        if rec is None:
            raise ValueError(f"OMS order '{order_identifier}' not found.")
        adapter = self._adapter_for_mode(str(rec.get("exec_mode") or "live_auto"), broker_adapter=broker_adapter)
        res = self._oms.cancel_order(
            rec["client_order_id"],
            adapter,
            reason=reason,
            actor=actor,
            confirm_from_broker=confirm_from_broker,
        )
        self._broadcast("deployments:update")
        return res

    def cancel_all_orders(
        self,
        *,
        deployment_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        symbol: Optional[str] = None,
        side: Optional[str] = None,
        reason: str = "Cancel all active orders",
        actor: str = "operator",
        broker_adapter: Optional[BrokerBase] = None,
        include_paper: bool = True,
        include_untracked_broker_orders: bool = False,
        confirm_from_broker: bool = False,
    ) -> Dict[str, Any]:
        """Cancel all working OMS orders for a deployment, tenant, or globally across live & paper adapters."""
        summaries: List[Dict[str, Any]] = []
        total_cancelled_orders = 0
        total_cancelled_slices = 0
        all_failed: List[Any] = []

        # Live broker adapter
        live_adapter: Optional[BrokerBase] = broker_adapter
        if live_adapter is None:
            try:
                trading_broker = str(self._selections.load().get("trading_broker") or "upstox").strip().lower()
                live_adapter = self._broker_resolver(trading_broker)
            except Exception as exc:
                logger.warning("cancel_all_orders live broker lookup skipped: %s", exc)

        if live_adapter is not None and getattr(live_adapter, "name", "") != "paper":
            live_res = self._oms.cancel_all(
                live_adapter,
                deployment_id=deployment_id,
                tenant_id=tenant_id,
                symbol=symbol,
                side=side,
                reason=reason,
                actor=actor,
                include_untracked_broker_orders=include_untracked_broker_orders,
                confirm_from_broker=confirm_from_broker,
            )
            summaries.append(live_res)
            total_cancelled_orders += int(live_res.get("cancelled_orders") or 0)
            total_cancelled_slices += int(live_res.get("cancelled_slices") or 0)
            all_failed.extend(live_res.get("failed") or [])
            all_failed.extend(live_res.get("untracked_failed") or [])

        if include_paper:
            paper_res = self._oms.cancel_all(
                self._paper_adapter,
                deployment_id=deployment_id,
                tenant_id=tenant_id,
                broker_id="paper",
                symbol=symbol,
                side=side,
                reason=reason,
                actor=actor,
                include_untracked_broker_orders=False,
                confirm_from_broker=confirm_from_broker,
            )
            summaries.append(paper_res)
            total_cancelled_orders += int(paper_res.get("cancelled_orders") or 0)
            total_cancelled_slices += int(paper_res.get("cancelled_slices") or 0)
            all_failed.extend(paper_res.get("failed") or [])

        self._broadcast("deployments:update")
        return {
            "ok": len(all_failed) == 0,
            "deployment_id": deployment_id,
            "tenant_id": tenant_id,
            "cancelled_orders": total_cancelled_orders,
            "cancelled_slices": total_cancelled_slices,
            "failed": all_failed,
            "summaries": summaries,
            "cancelled_at_ist": _now_ist(),
        }

    def _flatten_deployment_positions_locked(
        self,
        rt: Dict[str, Any],
        *,
        reason: str = "OPERATOR_SQUARE_OFF",
        broker_adapter: Optional[BrokerBase] = None,
    ) -> Tuple[int, List[str]]:
        """Close all open positions on a deployment via opposing MARKET exit orders."""
        cfg = self._charges_cfg_for(rt["spec"])
        flattened = 0
        errors: List[str] = []
        for psym in list(rt["positions"].keys()):
            pos = rt["positions"].get(psym)
            if not pos:
                continue
            signed_q = int(pos["qty"])
            abs_q = abs(signed_q)
            if abs_q <= 0:
                continue
            close_side = "COVER" if signed_q < 0 else "SELL"
            px = float(pos.get("last_price") or pos.get("entry_price") or 0.0)
            sq_coid = _deterministic_client_order_id(
                rt["id"], psym, close_side, reason[:24], f"{pos.get('entry_at_ist') or _now_ist()}:{_now_ist()}"
            )
            try:
                if rt["exec_mode"] == "live_auto":
                    if pos.get("broker_stop_coid") or pos.get("broker_stop_order_id"):
                        self._cancel_protective_stop_locked(
                            rt, psym, pos, reason=f"FLATTEN:{reason[:20]}", broker_adapter=broker_adapter
                        )
                    contract = self._resolve_contract_locked(rt, psym)
                    adapter = self._adapter_for_mode("live_auto", broker_adapter=broker_adapter)
                    ord_type, lim_px, mp_pct = self._build_protected_order_spec_locked(
                        rt, close_side, px, contract, is_emergency=True
                    )
                    req = OrderRequest(
                        symbol=psym,
                        side=close_side,
                        quantity=abs_q,
                        exchange=rt["exchange"],
                        instrument_key=rt["instrument_keys"].get(psym, ""),
                        order_type=ord_type,
                        price=lim_px,
                        product=str(rt["spec"].get("product") or "MIS"),
                        client_order_id=sq_coid,
                        tag=f"adk:{rt['id'][:8]}",
                        market_protection=mp_pct,
                        metadata={
                            "reference_price": px,
                            "exchange": rt["exchange"],
                            "lot_size": contract.effective_lot_size,
                            "market_protection": mp_pct,
                            "emergency_flatten": reason.startswith("KILL_SWITCH"),
                        },
                    )
                    order_rec, delta_qty, fill_px = self._oms.submit_order(
                        req,
                        adapter,
                        deployment_id=rt["id"],
                        exec_mode="live_auto",
                        reason=reason,
                        reference_price=px,
                        contract=contract,
                    )
                    if str(order_rec.get("status") or "") == OrderStatus.REJECTED.value:
                        errors.append(f"{rt['id']}:{psym}: {order_rec.get('rejection_reason') or 'rejected'}")
                    else:
                        flattened += 1
                        if delta_qty > 0:
                            self._apply_verified_fill_locked(
                                rt,
                                psym,
                                close_side,
                                delta_qty,
                                fill_px or px,
                                reason,
                                cfg,
                                broker_order_id=str(order_rec.get("broker_order_id") or ""),
                            )
                elif rt["exec_mode"] == "live_alert":
                    self._create_alert_db(
                        deployment_id=rt["id"],
                        deployment_name=rt["name"],
                        symbol=psym,
                        exchange=rt["exchange"],
                        instrument_key=rt["instrument_keys"].get(psym, ""),
                        side=close_side,
                        qty=abs_q,
                        signal_price=px,
                        reason=reason,
                        product=str(rt["spec"].get("product") or "MIS"),
                    )
                    flattened += 1
                else:
                    self._execute_paper_fill_locked(rt, psym, close_side, abs_q, px, reason, cfg)
                    flattened += 1
            except Exception as exc:
                logger.error("Flatten failed for deployment=%s symbol=%s: %s", rt["id"], psym, exc, exc_info=True)
                errors.append(f"{rt['id']}:{psym}: {exc}")

        unreal = sum(
            (float(p["last_price"]) - float(p["entry_price"])) * int(p["qty"])
            for p in rt["positions"].values()
        )
        rt["unrealized_pnl"] = round(unreal, 2)
        return flattened, errors

    def _transfer_positions_to_broker_stops_locked(
        self,
        rt: Dict[str, Any],
        *,
        broker_adapter: Optional[BrokerBase] = None,
    ) -> Tuple[bool, List[Dict[str, Any]], List[str]]:
        """
        Transfer open deployment positions to resting broker-side SL-M stop orders before
        halting tick-driven SL/TP monitoring. Refuses to succeed if any position lacks a
        valid stop level or if the broker rejects the stop order.
        """
        sl_pct = float(rt["spec"].get("stop_loss_pct") or 0.0)
        adapter = self._adapter_for_mode(rt["exec_mode"], broker_adapter=broker_adapter)
        placed: List[Dict[str, Any]] = []
        errors: List[str] = []

        for psym, pos in list(rt["positions"].items()):
            signed_q = int(pos["qty"])
            abs_q = abs(signed_q)
            if abs_q <= 0:
                continue
            is_short = signed_q < 0
            entry_px = float(pos.get("entry_price") or 0.0)
            active_stop = pos.get("active_stop")
            if active_stop is not None and float(active_stop) > 0:
                stop_px = float(active_stop)
            elif sl_pct > 0 and entry_px > 0:
                stop_px = entry_px * (1.0 + sl_pct / 100.0) if is_short else entry_px * (1.0 - sl_pct / 100.0)
            else:
                errors.append(f"{psym}: no stop_loss_pct or active_stop configured")
                continue

            contract = self._resolve_contract_locked(rt, psym)
            stop_px = contract.normalize_price(stop_px)
            if stop_px <= 0:
                errors.append(f"{psym}: computed stop price <= 0")
                continue

            close_side = "COVER" if is_short else "SELL"
            stop_coid = _deterministic_client_order_id(
                rt["id"], psym, close_side, "BROKER_STOP", f"{pos.get('entry_at_ist') or _now_ist()}:{stop_px:.2f}"
            )
            req = OrderRequest(
                symbol=psym,
                side=close_side,
                quantity=abs_q,
                exchange=rt["exchange"],
                instrument_key=rt["instrument_keys"].get(psym, ""),
                order_type="SL-M",
                product=str(rt["spec"].get("product") or "MIS"),
                trigger_price=stop_px,
                client_order_id=stop_coid,
                tag=f"sl:{rt['id'][:8]}",
                metadata={
                    "reference_price": float(pos.get("last_price") or entry_px),
                    "exchange": rt["exchange"],
                    "lot_size": contract.effective_lot_size,
                    "broker_side_stop": True,
                },
            )
            try:
                order_rec, _dq, _px = self._oms.submit_order(
                    req,
                    adapter,
                    deployment_id=rt["id"],
                    exec_mode=rt["exec_mode"],
                    reason="PAUSE_TRANSFER_BROKER_STOP",
                    reference_price=stop_px,
                    contract=contract,
                )
                if str(order_rec.get("status") or "") == OrderStatus.REJECTED.value:
                    errors.append(f"{psym}: {order_rec.get('rejection_reason') or 'broker stop rejected'}")
                    continue
                pos["broker_stop_order_id"] = str(order_rec.get("broker_order_id") or order_rec.get("client_order_id") or "")
                pos["broker_stop_trigger_price"] = stop_px
                placed.append(
                    {
                        "symbol": psym,
                        "side": close_side,
                        "qty": abs_q,
                        "trigger_price": stop_px,
                        "broker_order_id": pos["broker_stop_order_id"],
                        "client_order_id": order_rec["client_order_id"],
                        "status": order_rec["status"],
                    }
                )
            except Exception as exc:
                logger.error("Broker stop transfer failed for %s:%s: %s", rt["id"], psym, exc, exc_info=True)
                errors.append(f"{psym}: {exc}")

        return (len(errors) == 0 and len(placed) == len(rt["positions"])), placed, errors

    def on_kill_switch_engaged(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        """
        Emergency handler invoked automatically by KillSwitchController.engage():
        1. Cancels all active working orders via OMS (live + paper + untracked broker orders).
        2. Configurably flattens all open positions (if `flatten_positions=True`).
        3. Pauses deployments cleanly — keeping `PAUSED_PROTECTING` active for any remaining
           open positions when `flatten_positions=False` so positions are never left unmonitored.
        """
        reason = str(ctx.get("reason") or "Emergency kill switch engaged")
        actor = str(ctx.get("actor") or "operator")
        cancel_open = bool(ctx.get("cancel_open_orders", True))
        flatten = bool(ctx.get("flatten_positions", False))
        tenant_id = ctx.get("tenant_id")
        broker_adapter = ctx.get("broker_adapter")
        already_cancelled_broker = bool(ctx.get("already_cancelled_broker", False))

        orders_cancelled = 0
        cancel_errors: List[str] = []
        positions_flattened = 0
        flatten_errors: List[str] = []
        deployments_affected: List[str] = []
        handled_broker_cancel = already_cancelled_broker
        handled_broker_flatten = False

        live_adapter: Optional[BrokerBase] = broker_adapter
        if live_adapter is None:
            try:
                trading_broker = str(ctx.get("trading_broker") or self._selections.load().get("trading_broker") or "upstox").strip().lower()
                live_adapter = self._broker_resolver(trading_broker)
            except Exception as exc:
                logger.warning("Kill-switch deployment handler live broker lookup skipped: %s", exc)

        # 1) Cancel ALL working OMS orders (live + paper)
        if cancel_open:
            if not already_cancelled_broker and live_adapter is not None and getattr(live_adapter, "name", "") != "paper":
                try:
                    if getattr(getattr(live_adapter, "capabilities", None), "supports_trading", True):
                        c_live = self._oms.cancel_all(
                            live_adapter,
                            tenant_id=tenant_id,
                            reason=f"KILL_SWITCH: {reason}",
                            actor=actor,
                            include_untracked_broker_orders=True,
                        )
                        orders_cancelled += int(c_live.get("cancelled_slices") or 0)
                        for item in c_live.get("failed") or []:
                            cancel_errors.append(f"{item.get('client_order_id')}: {item.get('detail') or item.get('failed_slices')}")
                        for item in c_live.get("untracked_failed") or []:
                            cancel_errors.append(f"{item.get('order_id')}: {item.get('error')}")
                        handled_broker_cancel = True
                except Exception as exc:
                    logger.error("Kill-switch live OMS cancel_all failed: %s", exc, exc_info=True)
                    cancel_errors.append(f"live cancel_all: {exc}")

            try:
                c_paper = self._oms.cancel_all(
                    self._paper_adapter,
                    tenant_id=tenant_id,
                    broker_id="paper",
                    reason=f"KILL_SWITCH: {reason}",
                    actor=actor,
                )
                orders_cancelled += int(c_paper.get("cancelled_slices") or 0)
                for item in c_paper.get("failed") or []:
                    cancel_errors.append(f"paper:{item.get('client_order_id')}: {item.get('detail') or item.get('failed_slices')}")
            except Exception as exc:
                logger.error("Kill-switch paper OMS cancel_all failed: %s", exc, exc_info=True)
                cancel_errors.append(f"paper cancel_all: {exc}")

        # 2) Flatten (if configured) or switch running deployments into PAUSED_PROTECTING / PAUSED
        flattened_live_syms: Set[str] = set()
        with self._lock:
            for did, rt in list(self._runtime.items()):
                if rt["status"] == "STOPPED":
                    continue
                deployments_affected.append(did)
                if flatten and rt["positions"]:
                    if rt["exec_mode"] == "live_auto":
                        flattened_live_syms.update(rt["positions"].keys())
                    fl_cnt, fl_errs = self._flatten_deployment_positions_locked(
                        rt,
                        reason=f"KILL_SWITCH_FLATTEN: {reason}",
                        broker_adapter=live_adapter,
                    )
                    positions_flattened += fl_cnt
                    flatten_errors.extend(fl_errs)
                    if not rt["positions"]:
                        rt["stop_event"].set()
                        rt["status"] = "PAUSED"
                        rt["protection_mode"] = "flattened"
                        rt["last_note"] = f"Kill switch engaged: working orders cancelled and {fl_cnt} position(s) flattened."
                    else:
                        # Live market exit orders submitted awaiting broker fill confirmation -> keep protecting until flat
                        rt["status"] = "PAUSED_PROTECTING"
                        rt["protection_mode"] = "flattening"
                        rt["last_note"] = f"Kill switch engaged: flatten order(s) submitted for {len(rt['positions'])} position(s)."
                elif rt["positions"]:
                    # Keep tick-driven SL/TP protection active; block all new entries!
                    rt["status"] = "PAUSED_PROTECTING"
                    rt["protection_mode"] = "tick_sl_tp"
                    rt["last_note"] = (
                        f"Kill switch engaged (entries halted): tick-driven SL/TP protection active for "
                        f"{len(rt['positions'])} open position(s)."
                    )
                else:
                    rt["stop_event"].set()
                    rt["status"] = "PAUSED"
                    rt["protection_mode"] = "flat"
                    rt["last_note"] = f"Kill switch engaged: paused cleanly ({reason})."
                self._persist_deployment_locked(rt)

        # 3) If flatten_positions=True, also flatten any remaining open positions directly on live broker
        if flatten and live_adapter is not None and getattr(live_adapter, "name", "") != "paper":
            try:
                if getattr(getattr(live_adapter, "capabilities", None), "supports_trading", True):
                    handled_broker_flatten = True
                    for pos in list(live_adapter.get_positions() or []):
                        sym = str(getattr(pos, "symbol", "") or "").strip().upper()
                        if not sym or sym in flattened_live_syms:
                            continue
                        signed_q = int(getattr(pos, "signed_quantity", 0) or 0)
                        abs_q = abs(signed_q)
                        if abs_q <= 0:
                            continue
                        close_side = "COVER" if signed_q < 0 else "SELL"
                        exch = str(getattr(pos, "exchange", "NSE") or "NSE").strip().upper()
                        prod = str(getattr(pos, "product", "MIS") or "MIS").strip().upper()
                        ikey = str(getattr(pos, "instrument_key", "") or "")
                        ref_px = float(getattr(pos, "last_price", 0.0) or getattr(pos, "average_price", 0.0) or 0.0)
                        lim_px = (
                            compute_marketable_limit_price(close_side, ref_px, protection_pct=EMERGENCY_FLATTEN_PROTECTION_PCT)
                            if ref_px > 0
                            else None
                        )
                        req = OrderRequest(
                            symbol=sym,
                            side=close_side,
                            quantity=abs_q,
                            exchange=exch,
                            instrument_key=ikey,
                            order_type="LIMIT" if lim_px else "MARKET",
                            price=lim_px,
                            product=prod,
                            tag="KS_FLATTEN",
                            market_protection=EMERGENCY_FLATTEN_PROTECTION_PCT,
                            metadata={
                                "reference_price": ref_px,
                                "exchange": exch,
                                "market_protection": EMERGENCY_FLATTEN_PROTECTION_PCT,
                                "kill_switch_flatten": True,
                            },
                        )
                        rec, _dq, _px = self._oms.submit_order(
                            req,
                            live_adapter,
                            tenant_id=str(tenant_id or ""),
                            exec_mode="live_auto",
                            reason=f"KILL_SWITCH_FLATTEN: {reason}",
                            reference_price=ref_px,
                        )
                        if str(rec.get("status") or "") != OrderStatus.REJECTED.value:
                            positions_flattened += 1
                        else:
                            flatten_errors.append(f"broker:{sym}: {rec.get('rejection_reason') or 'rejected'}")
            except Exception as exc:
                logger.error("Kill-switch broker position flatten failed: %s", exc, exc_info=True)
                flatten_errors.append(f"broker flatten: {exc}")

        self._refresh_deploy_ws_scope()
        self._broadcast("deployments:update")
        return {
            "ok": len(cancel_errors) == 0 and len(flatten_errors) == 0,
            "orders_cancelled": orders_cancelled,
            "cancel_errors": cancel_errors,
            "positions_flattened": positions_flattened,
            "flatten_errors": flatten_errors,
            "deployments_affected": deployments_affected,
            "handled_broker_cancel": handled_broker_cancel,
            "handled_broker_flatten": handled_broker_flatten,
        }

    # ── Operator Controls (Pause / Resume / Square-Off / Stop / Alerts) ──

    def control(
        self,
        deployment_id: str,
        action: str,
        *,
        pause_mode: Optional[str] = None,
        flatten_on_pause: bool = False,
        transfer_to_broker_stops: bool = False,
        broker_adapter: Optional[BrokerBase] = None,
    ) -> Dict[str, Any]:
        act = (action or "").strip().lower()
        with self._lock:
            rt = self._runtime.get(deployment_id)
            if not rt:
                raise ValueError(f"Deployment '{deployment_id}' not found.")

            if act == "pause":
                # 1) Always cancel open entry working orders (BUY / SHORT) via OMS
                try:
                    adapter = self._adapter_for_mode(rt["exec_mode"], broker_adapter=broker_adapter)
                    for entry_side in ("BUY", "SHORT"):
                        self._oms.cancel_all(
                            adapter,
                            deployment_id=deployment_id,
                            side=entry_side,
                            reason="Deployment paused by operator",
                            actor="operator",
                        )
                except Exception as exc:
                    logger.warning("Pause entry-order cancel note for %s: %s", deployment_id, exc)

                eff_pause_mode = (pause_mode or "").strip().lower()
                if flatten_on_pause or eff_pause_mode == "flatten":
                    eff_pause_mode = "flatten"
                elif transfer_to_broker_stops or eff_pause_mode in {"broker_stops", "transfer_stops"}:
                    eff_pause_mode = "broker_stops"
                else:
                    eff_pause_mode = "protect_only"

                if not rt["positions"]:
                    rt["stop_event"].set()
                    rt["status"] = "PAUSED"
                    rt["protection_mode"] = "flat"
                    rt["last_note"] = "Paused by operator (no open positions; working entry orders cancelled)."
                elif eff_pause_mode == "flatten":
                    fl_cnt, fl_errs = self._flatten_deployment_positions_locked(
                        rt,
                        reason="OPERATOR_PAUSE_FLATTEN",
                        broker_adapter=broker_adapter,
                    )
                    if not rt["positions"] and not fl_errs:
                        rt["stop_event"].set()
                        rt["status"] = "PAUSED"
                        rt["protection_mode"] = "flattened"
                        rt["last_note"] = f"Paused & flattened by operator ({fl_cnt} position(s) closed)."
                    else:
                        # Keep protection active until pending live flatten orders confirm flat
                        rt["status"] = "PAUSED_PROTECTING"
                        rt["protection_mode"] = "flattening"
                        rt["last_note"] = (
                            f"Pause flatten submitted ({fl_cnt} order(s)); keeping protection active until flat"
                            + (f" (errors: {'; '.join(fl_errs)})" if fl_errs else ".")
                        )
                elif eff_pause_mode == "broker_stops":
                    ok_stops, placed_stops, stop_errs = self._transfer_positions_to_broker_stops_locked(
                        rt,
                        broker_adapter=broker_adapter,
                    )
                    if ok_stops:
                        rt["stop_event"].set()
                        rt["status"] = "PAUSED"
                        rt["protection_mode"] = "broker_stops"
                        rt["last_note"] = (
                            f"Paused by operator; {len(placed_stops)} open position(s) transferred to broker-side SL-M stops."
                        )
                    else:
                        # Refuse to stop tick monitoring without confirmed broker-side stops!
                        rt["status"] = "PAUSED_PROTECTING"
                        rt["protection_mode"] = "tick_sl_tp"
                        rt["last_note"] = (
                            f"Broker-side stop transfer failed ({'; '.join(stop_errs)}); keeping tick-driven SL/TP active."
                        )
                        self._persist_deployment_locked(rt)
                        self._refresh_deploy_ws_scope()
                        self._broadcast("deployments:update")
                        raise ValueError(
                            f"Failed to transfer all positions to broker-side stops ({'; '.join(stop_errs)}). "
                            "Keeping deployment in PAUSED_PROTECTING so positions remain monitored."
                        )
                else:
                    # DEFAULT SAFE PAUSE: DO NOT set stop_event while positions are open!
                    # Block all new entries, keep tick-driven SL/TP/TSL/square-off active.
                    rt["status"] = "PAUSED_PROTECTING"
                    rt["protection_mode"] = "tick_sl_tp"
                    rt["last_note"] = (
                        f"Paused (Protect-Only): new entries blocked; tick-driven SL/TP/TSL monitoring "
                        f"remains active for {len(rt['positions'])} open position(s)."
                    )
                self._persist_deployment_locked(rt)
            elif act == "resume":
                if rt["status"] == "STOPPED":
                    raise ValueError("Stopped deployments cannot be resumed; deploy a fresh instance.")
                worker_alive = bool(rt.get("thread") is not None and rt["thread"].is_alive() and not rt["stop_event"].is_set())
                if rt["status"] == "PAUSED_PROTECTING" and worker_alive:
                    rt["status"] = "RUNNING"
                    rt["protection_mode"] = "running"
                    rt["last_note"] = "Resumed from protect-only pause; new entries re-enabled."
                    self._persist_deployment_locked(rt)
                else:
                    rt["status"] = "WARMING_UP"
                    rt["protection_mode"] = "running"
                    rt["last_note"] = "Resuming strategy stream..."
                    self._persist_deployment_locked(rt)
                    self._start_worker(deployment_id)
            elif act == "square_off":
                self._flatten_deployment_positions_locked(
                    rt,
                    reason="OPERATOR_SQUARE_OFF",
                    broker_adapter=broker_adapter,
                )
                if rt["status"] == "PAUSED_PROTECTING" and not rt["positions"]:
                    rt["status"] = "PAUSED"
                    rt["protection_mode"] = "flat"
                    rt["stop_event"].set()
                rt["last_note"] = "Square-off processed."
                self._persist_deployment_locked(rt)
            elif act == "cancel_orders":
                adapter = self._adapter_for_mode(rt["exec_mode"], broker_adapter=broker_adapter)
                c_res = self._oms.cancel_all(
                    adapter,
                    deployment_id=deployment_id,
                    reason="Operator cancelled deployment working orders",
                    actor="operator",
                )
                rt["last_note"] = (
                    f"Cancelled {c_res.get('cancelled_orders', 0)} working order(s) "
                    f"({c_res.get('cancelled_slices', 0)} slice(s))."
                )
                self._persist_deployment_locked(rt)
            elif act == "stop":
                try:
                    adapter = self._adapter_for_mode(rt["exec_mode"], broker_adapter=broker_adapter)
                    self._oms.cancel_all(
                        adapter,
                        deployment_id=deployment_id,
                        reason="Deployment stopped by operator",
                        actor="operator",
                    )
                except Exception as exc:
                    logger.warning("Stop order cancel note for %s: %s", deployment_id, exc)
                if flatten_on_pause or (pause_mode or "").strip().lower() == "flatten":
                    self._flatten_deployment_positions_locked(
                        rt,
                        reason="OPERATOR_STOP_FLATTEN",
                        broker_adapter=broker_adapter,
                    )
                rt["stop_event"].set()
                rt["status"] = "STOPPED"
                rt["protection_mode"] = "stopped"
                rt["last_note"] = "Stopped by operator (working orders cancelled)."
                self._persist_deployment_locked(rt)
            elif act == "delete":
                try:
                    adapter = self._adapter_for_mode(rt["exec_mode"], broker_adapter=broker_adapter)
                    self._oms.cancel_all(
                        adapter,
                        deployment_id=deployment_id,
                        reason="Deployment deleted by operator",
                        actor="operator",
                    )
                except Exception:
                    pass
                rt["stop_event"].set()
                self._runtime.pop(deployment_id, None)
                with self._connect() as conn:
                    conn.execute("DELETE FROM deployment_positions WHERE deployment_id=?", (deployment_id,))
                    conn.execute("DELETE FROM deployment_trades WHERE deployment_id=?", (deployment_id,))
                    conn.execute("DELETE FROM actionable_alerts WHERE deployment_id=?", (deployment_id,))
                    conn.execute("DELETE FROM deployments WHERE id=?", (deployment_id,))
                self._refresh_deploy_ws_scope()
                self._broadcast("deployments:update")
                return {"ok": True, "deleted": deployment_id}
            else:
                raise ValueError(f"Unsupported deployment action '{action}'.")

        self._refresh_deploy_ws_scope()
        self._broadcast("deployments:update")
        return self.get_deployment(deployment_id)

    def resolve_alert(self, alert_id: str, action: str) -> Dict[str, Any]:
        act = (action or "").strip().lower()
        if act not in {"execute", "dismiss"}:
            raise ValueError("Alert action must be 'execute' or 'dismiss'.")

        with self._connect() as conn:
            row = conn.execute("SELECT * FROM actionable_alerts WHERE id=?", (alert_id,)).fetchone()
            if not row:
                raise ValueError(f"Alert '{alert_id}' not found.")
            if str(row["status"]) != "PENDING":
                raise ValueError(f"Alert '{alert_id}' is already {row['status']}.")
            alert = dict(row)

        now = _now_ist()
        if act == "dismiss":
            with self._connect() as conn:
                conn.execute(
                    "UPDATE actionable_alerts SET status='DISMISSED', note='Dismissed by operator', resolved_at_ist=? WHERE id=?",
                    (now, alert_id),
                )
            self._broadcast("deployments:update")
            return {"ok": True, "alert_id": alert_id, "status": "DISMISSED"}

        # Execute 1-Click Actionable Order (still strictly gated by Kill Switch & Risk Limits!)
        did = str(alert["deployment_id"])
        with self._lock:
            rt = self._runtime.get(did)
            if not rt:
                raise ValueError(f"Parent deployment '{did}' not found.")
            alert_side = str(alert["side"]).strip().upper()
            alert_sym = str(alert["symbol"]).strip().upper()
            if alert_side in {"SELL", "COVER"}:
                pos_obj = rt["positions"].get(alert_sym)
                open_abs = abs(int(pos_obj["qty"])) if pos_obj is not None else None
                check = self._risk.check_exit(
                    symbol=alert_sym,
                    quantity=int(alert["qty"]),
                    price=float(alert["signal_price"]),
                    transaction_type=alert_side,
                    open_position_qty=open_abs,
                )
            else:
                acct_open, acct_gross, pending_exp, daily_loss, wd_degraded, avail_margin = self._account_risk_context_locked(rt)
                check = self._risk.check_entry(
                    symbol=alert_sym,
                    quantity=int(alert["qty"]),
                    price=float(alert["signal_price"]),
                    transaction_type=alert_side,
                    current_open_positions=acct_open,
                    current_gross_exposure_inr=acct_gross,
                    pending_exposure_inr=pending_exp,
                    daily_loss_inr=daily_loss,
                    watchdog_degraded=wd_degraded,
                    available_margin_inr=avail_margin,
                )
            if not check["allowed"]:
                reason_txt = "; ".join(check["reasons"])
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE actionable_alerts SET status='BLOCKED', note=?, resolved_at_ist=? WHERE id=?",
                        (reason_txt, now, alert_id),
                    )
                self._broadcast("deployments:update")
                return {"ok": False, "alert_id": alert_id, "status": "BLOCKED", "reasons": check["reasons"]}

            cfg = self._charges_cfg_for(rt["spec"])
            exec_res = self._dispatch_live_broker_order_locked(
                rt,
                alert_sym,
                alert_side,
                int(alert["qty"]),
                float(alert["signal_price"]),
                f"1CLICK_APPROVED:{alert['reason']}",
                cfg,
                client_order_id=_deterministic_client_order_id(rt["id"], alert_sym, alert_side, "ALERT", alert_id),
            )
            self._persist_deployment_locked(rt)

        if exec_res.get("kind") in {"error", "rejected", "blocked"}:
            err_txt = str(
                exec_res.get("error")
                or ("; ".join(exec_res.get("reasons") or []))
                or "Broker order failed"
            )
            st_val = "BLOCKED" if exec_res.get("kind") == "blocked" else "FAILED"
            with self._connect() as conn:
                conn.execute(
                    "UPDATE actionable_alerts SET status=?, note=?, resolved_at_ist=? WHERE id=?",
                    (st_val, err_txt, now, alert_id),
                )
            self._broadcast("deployments:update")
            return {"ok": False, "alert_id": alert_id, "status": st_val, "error": err_txt}

        oid = str(exec_res.get("broker_order_id") or "")
        with self._connect() as conn:
            conn.execute(
                "UPDATE actionable_alerts SET status='EXECUTED', broker_order_id=?, note='Submitted via 1-Click Live Order', resolved_at_ist=? WHERE id=?",
                (oid, now, alert_id),
            )
        self._broadcast("deployments:update")
        return {"ok": True, "alert_id": alert_id, "status": "EXECUTED", "broker_order_id": oid, "order": exec_res.get("order")}

    # ── Read Views ───────────────────────────────────────────────────────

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

    def list_deployments(self) -> Dict[str, Any]:
        with self._connect() as conn:
            all_trades = conn.execute(
                "SELECT * FROM deployment_trades ORDER BY executed_at_ist DESC LIMIT 200"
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

        raw_orders = self._oms.list_orders(limit=200)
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
                deployments.append(
                    self._serialize_deployment_locked(
                        rt,
                        trades_by_dep.get(rt["id"], []),
                        orders_by_dep.get(rt["id"], []),
                    )
                )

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
                "active_oms_orders_count": sum(
                    1 for o in all_orders if str(o.get("status") or "") not in {"FILLED", "CANCELLED", "REJECTED", "EXPIRED"}
                ),
            },
            "deployments": deployments,
            "trades": all_trades_list[:200],
            "orders": all_orders[:200],
            "alerts": alerts,
            "pending_alerts": pending_alerts,
            "kill_switch": self._kill_switch.status(),
            "live_trading_enabled": is_live_trading_enabled(),
            "generated_at_ist": _now_ist(),
        }


deployment_manager = DeploymentManager()

__all__ = ["DeploymentManager", "deployment_manager"]
