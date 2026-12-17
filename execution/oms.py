"""
execution/oms.py
================
SQLite-persisted Order Management State Machine & Fill Reconciliation Engine.

Production Execution Guarantees:
1. Never treats broker order acceptance (`SUBMITTED`/`OPEN`/`PENDING`) or
   `REJECTED` responses as fills.
2. Enforces strict idempotency via unique `client_order_id` and active-order
   guards (`has_active_order`) so retries or repeated ticks never duplicate orders.
3. Strict state-transition machine: terminal states (`FILLED`, `REJECTED`,
   `CANCELLED`, `EXPIRED`) can NEVER be reopened by stale broker snapshots;
   `filled_quantity` is strictly monotonic.
4. Accurate per-fill pricing: matches `broker.get_trades()` fills by
   `broker_order_id` (falling back to marginal average-price math when trade
   book records aren't yet present).
5. Ambiguous failure recovery: catches `AmbiguousSubmissionError`, persists
   order as `SUBMITTED` (uncertain), recovers `broker_order_id` via
   `broker.find_order_by_tag()`, and flags/alerts stale unmatched orders.
6. Thread-local SQLite connections with WAL + `busy_timeout` to avoid per-call
   connection leaks under concurrent reconciliation.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from broker.base import (
    AccountBalance,
    AmbiguousSubmissionError,
    BrokerBase,
    BrokerCapabilities,
    BrokerHealthSnapshot,
    BrokerHttpError,
    BrokerOrder,
    BrokerPosition,
    ConnectionState,
    ExecutionFill,
    InstrumentContract,
    MarketDepth,
    OrderRejectedError,
    OrderRequest,
    OrderStatus,
    TransientBrokerError,
    build_position_identity,
    make_broker_tag,
)
from config import IST_TZ, config
from core.audit import AuditTrail, audit_trail
from execution.simulator import (
    DEFAULT_REALISTIC_SLIPPAGE_BPS,
    DEFAULT_REALISTIC_SPREAD_BPS,
    DEFAULT_REALISTIC_VOLUME_CAP_PCT,
    compute_stop_fill_price,
    simulate_order_fill,
)
from notifications.telegram import TelegramNotifier, telegram_notifier

logger = logging.getLogger(__name__)

_ACTIVE_STATUSES: Tuple[str, ...] = (
    OrderStatus.CREATED.value,
    OrderStatus.VALIDATED.value,
    OrderStatus.SUBMITTED.value,
    OrderStatus.OPEN.value,
    OrderStatus.PENDING.value,
    OrderStatus.PARTIALLY_FILLED.value,
    OrderStatus.CANCEL_PENDING.value,
)

_TERMINAL_STATUSES: Set[OrderStatus] = {
    OrderStatus.FILLED,
    OrderStatus.CANCELLED,
    OrderStatus.REJECTED,
    OrderStatus.EXPIRED,
}

# Strict allowed transitions: terminal states have NO outgoing transitions for stale
# snapshots (late fills with strictly higher filled_quantity are handled explicitly
# with audit alerts so an exchange fill racing a cancel is never dropped).
_ALLOWED_TRANSITIONS: Dict[OrderStatus, Set[OrderStatus]] = {
    OrderStatus.CREATED: {
        OrderStatus.VALIDATED,
        OrderStatus.SUBMITTED,
        OrderStatus.OPEN,
        OrderStatus.PENDING,
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.CANCEL_PENDING,
        OrderStatus.FILLED,
        OrderStatus.CANCELLED,
        OrderStatus.REJECTED,
        OrderStatus.EXPIRED,
    },
    OrderStatus.VALIDATED: {
        OrderStatus.SUBMITTED,
        OrderStatus.OPEN,
        OrderStatus.PENDING,
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.CANCEL_PENDING,
        OrderStatus.FILLED,
        OrderStatus.CANCELLED,
        OrderStatus.REJECTED,
        OrderStatus.EXPIRED,
    },
    OrderStatus.SUBMITTED: {
        OrderStatus.SUBMITTED,
        OrderStatus.OPEN,
        OrderStatus.PENDING,
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.CANCEL_PENDING,
        OrderStatus.FILLED,
        OrderStatus.CANCELLED,
        OrderStatus.REJECTED,
        OrderStatus.EXPIRED,
    },
    OrderStatus.OPEN: {
        OrderStatus.OPEN,
        OrderStatus.PENDING,
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.CANCEL_PENDING,
        OrderStatus.FILLED,
        OrderStatus.CANCELLED,
        OrderStatus.REJECTED,
        OrderStatus.EXPIRED,
    },
    OrderStatus.PENDING: {
        OrderStatus.PENDING,
        OrderStatus.OPEN,
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.CANCEL_PENDING,
        OrderStatus.FILLED,
        OrderStatus.CANCELLED,
        OrderStatus.REJECTED,
        OrderStatus.EXPIRED,
    },
    OrderStatus.PARTIALLY_FILLED: {
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.CANCEL_PENDING,
        OrderStatus.FILLED,
        OrderStatus.CANCELLED,
        OrderStatus.EXPIRED,
    },
    OrderStatus.CANCEL_PENDING: {
        OrderStatus.CANCEL_PENDING,
        OrderStatus.OPEN,
        OrderStatus.PENDING,
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.FILLED,
        OrderStatus.CANCELLED,
        OrderStatus.REJECTED,
        OrderStatus.EXPIRED,
    },
    OrderStatus.FILLED: set(),
    OrderStatus.CANCELLED: set(),
    OrderStatus.REJECTED: set(),
    OrderStatus.EXPIRED: set(),
}


def _now_ist() -> str:
    return datetime.now(tz=IST_TZ).isoformat(timespec="seconds")


def _parse_iso_ist(ts: str) -> Optional[datetime]:
    raw = (ts or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST_TZ)
        return dt.astimezone(IST_TZ)
    except Exception:
        return None


def _parse_meta(rec: Dict[str, Any]) -> Dict[str, Any]:
    raw = rec.get("metadata_json")
    if isinstance(raw, dict):
        return dict(raw)
    try:
        parsed = json.loads(str(raw or "{}"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


class PaperExecutionAdapter(BrokerBase):
    """
    Simulated execution adapter sharing the canonical BrokerBase, OMS, and
    `execution.simulator` contract (C-06):
    - `realistic_spread` (DEFAULT): uses the exact same liquidity-tier slippage,
      half-spread, exchange tick-rounding, volume participation cap, and adverse
      stop-market slippage as backtests.
    - `depth_aware`: walks live L5/L30 `MarketDepth` order book when available.
    - `instant`: deterministic zero-slippage immediate fill (explicit opt-in).
    Maintains real simulated positions (`get_positions()`) and re-evaluates resting
    LIMIT, SL/SL-M, and PARTIALLY_FILLED orders on every tick via `evaluate_working_orders`.
    """

    name = "paper"
    display_name = "Paper Simulator"
    stage = "active"
    capabilities = BrokerCapabilities(
        supports_trading=True,
        supports_market_data=False,
        supports_websocket=False,
        requires_oauth=False,
        supports_historical=False,
        supports_instrument_master=False,
        max_depth_levels=30,
        execution_grade_feed=False,
    )

    def __init__(
        self,
        initial_balance: float = 500000.0,
        *,
        profile: str = "realistic_spread",
        slippage_bps: Optional[float] = None,
        spread_bps: Optional[float] = None,
        max_volume_participation_pct: float = DEFAULT_REALISTIC_VOLUME_CAP_PCT,
        partial_fill_ratio: float = 1.0,
        use_liquidity_tiers: bool = True,
        depth_provider: Optional[Callable[[str, str], Optional[MarketDepth]]] = None,
    ) -> None:
        self._connected = True
        self._balance = AccountBalance(cash=float(initial_balance))
        self._orders: List[BrokerOrder] = []
        self._trades: List[ExecutionFill] = []
        self._positions: Dict[str, BrokerPosition] = {}
        self.profile = str(profile or "realistic_spread").strip().lower()
        self.slippage_bps = (
            max(0.0, float(slippage_bps))
            if slippage_bps is not None
            else (0.0 if self.profile == "instant" else None)
        )
        self.spread_bps = (
            max(0.0, float(spread_bps))
            if spread_bps is not None
            else (0.0 if self.profile == "instant" else DEFAULT_REALISTIC_SPREAD_BPS)
        )
        self.max_volume_participation_pct = max(0.0, min(100.0, float(max_volume_participation_pct or 0.0)))
        self.partial_fill_ratio = max(0.05, min(1.0, float(partial_fill_ratio or 1.0)))
        self.use_liquidity_tiers = bool(use_liquidity_tiers)
        self._depth_provider = depth_provider

    def connect(self) -> bool:
        self._connected = True
        return True

    def health_check(self, timeout: float = 1.0) -> BrokerHealthSnapshot:
        return BrokerHealthSnapshot(
            broker_id=self.name,
            display_name=self.display_name,
            stage=self.stage,
            state=ConnectionState.CONNECTED,
            capabilities=self.capabilities,
            message=f"Paper simulator ready (profile={self.profile}).",
        )

    def _effective_sim_slippage_bps(self, order: OrderRequest) -> Optional[float]:
        if self.profile == "instant":
            return 0.0
        if self.slippage_bps is not None:
            return self.slippage_bps
        if not self.use_liquidity_tiers:
            return DEFAULT_REALISTIC_SLIPPAGE_BPS
        return None  # Let simulator resolve per-symbol liquidity tier

    def _effective_sim_spread_bps(self) -> float:
        if self.profile == "instant":
            return 0.0
        return float(self.spread_bps or 0.0)

    def _apply_position_fill(self, order: OrderRequest, exch: str, fill_qty: int, fill_px: float) -> None:
        """Maintain real simulated paper positions & cash balance on every fill (C-06)."""
        if fill_qty <= 0 or fill_px <= 0:
            return
        side_u = str(order.side or "BUY").strip().upper()
        signed_delta = int(fill_qty) if side_u in {"BUY", "COVER"} else -int(fill_qty)
        ident = build_position_identity(
            symbol=order.symbol,
            exchange=exch,
            instrument_key=order.instrument_key,
            product=order.product,
        )
        pos = self._positions.get(ident)
        if pos is None:
            self._positions[ident] = BrokerPosition(
                symbol=order.symbol,
                exchange=exch,
                quantity=abs(signed_delta),
                average_price=round(fill_px, 4),
                direction=1 if signed_delta > 0 else -1,
                market_price=round(fill_px, 4),
                product=order.product,
                instrument_key=order.instrument_key,
                realized_pnl=0.0,
                unrealized_pnl=0.0,
            )
            self._balance.cash = round(self._balance.cash - abs(signed_delta) * fill_px, 2)
            return

        cur_signed = int(pos.signed_quantity)
        new_signed = cur_signed + signed_delta
        if cur_signed == 0 or (cur_signed > 0 and signed_delta > 0) or (cur_signed < 0 and signed_delta < 0):
            # Adding to same direction
            old_abs = abs(cur_signed)
            new_abs = abs(new_signed)
            avg_px = ((old_abs * float(pos.average_price)) + (abs(signed_delta) * fill_px)) / float(max(1, new_abs))
            pos.quantity = new_abs
            pos.average_price = round(avg_px, 4)
            pos.market_price = round(fill_px, 4)
            pos.direction = 1 if new_signed > 0 else -1
            self._balance.cash = round(self._balance.cash - abs(signed_delta) * fill_px, 2)
        else:
            # Reducing / closing / flipping
            close_qty = min(abs(cur_signed), abs(signed_delta))
            realized_delta = (
                (fill_px - float(pos.average_price)) * close_qty
                if cur_signed > 0
                else (float(pos.average_price) - fill_px) * close_qty
            )
            pos.realized_pnl = round(float(pos.realized_pnl) + realized_delta, 2)
            self._balance.cash = round(self._balance.cash + (close_qty * float(pos.average_price)) + realized_delta, 2)
            if new_signed == 0:
                self._positions.pop(ident, None)
            elif (cur_signed > 0 and new_signed > 0) or (cur_signed < 0 and new_signed < 0):
                pos.quantity = abs(new_signed)
                pos.market_price = round(fill_px, 4)
                pos.unrealized_pnl = round(
                    (fill_px - float(pos.average_price)) * new_signed, 2
                )
            else:
                # Flipped to opposite direction
                rem = abs(new_signed)
                pos.quantity = rem
                pos.average_price = round(fill_px, 4)
                pos.market_price = round(fill_px, 4)
                pos.direction = 1 if new_signed > 0 else -1
                pos.unrealized_pnl = 0.0
                self._balance.cash = round(self._balance.cash - rem * fill_px, 2)

    def place_order(self, order: OrderRequest) -> Optional[BrokerOrder]:
        exch = order.require_exchange()
        meta = order.metadata or {}
        ref_px = float(meta.get("reference_price") or order.price or order.trigger_price or 0.0)
        if ref_px <= 0:
            return BrokerOrder(
                order_id=order.client_order_id,
                request=order,
                status=OrderStatus.REJECTED,
                rejection_reason="Paper simulator requires a positive reference or limit price.",
            )

        req_qty = int(order.quantity)
        tick_sz = float(meta.get("tick_size") or config.DEFAULT_TICK_SIZE)
        lot_sz = max(1, int(meta.get("lot_size") or 1))
        bar_vol = int(meta.get("bar_volume") or 0)
        segment = str(meta.get("segment") or ("FUT" if exch in {"NFO", "BFO", "MCX"} else "EQUITY"))
        is_intraday = bool(meta.get("is_intraday", False))

        # Resting stop-loss / trigger orders remain OPEN until triggered by market ticks
        if order.order_type in {"SL", "SL-M", "STOP", "STOP_LIMIT"} and order.trigger_price is not None and float(order.trigger_price) > 0:
            oid = f"PAPER-{uuid.uuid4().hex[:10]}"
            bo = BrokerOrder(
                order_id=oid,
                request=order,
                status=OrderStatus.OPEN,
                filled_quantity=0,
                average_fill_price=None,
                raw={
                    "simulated": True,
                    "profile": self.profile,
                    "exchange": exch,
                    "tag": order.tag,
                    "trigger_price": float(order.trigger_price),
                    "limit_price": float(order.price) if order.price is not None else None,
                    "resting_stop": True,
                },
            )
            self._orders.append(bo)
            return bo

        depth_obj = None
        if self.profile == "depth_aware" and callable(self._depth_provider):
            try:
                depth_obj = self._depth_provider(order.symbol, exch)
            except Exception:
                depth_obj = None

        sim = simulate_order_fill(
            order.side,
            ref_px,
            req_qty,
            symbol=order.symbol,
            exchange=exch,
            segment=segment,
            tick_size=tick_sz,
            lot_size=lot_sz,
            slippage_bps=self._effective_sim_slippage_bps(order),
            spread_bps=self._effective_sim_spread_bps(),
            max_volume_participation_pct=0.0 if self.profile == "instant" else self.max_volume_participation_pct,
            bar_volume=bar_vol,
            is_stop_trigger=False,
            is_intraday=is_intraday,
            partial_fill_ratio=1.0 if self.profile == "instant" else self.partial_fill_ratio,
            depth=depth_obj,
        )
        fill_qty = sim.filled_qty
        fill_px = sim.fill_price
        slip_bps = sim.total_adverse_bps

        # Respect limit price if specified: non-crossing LIMIT rests OPEN until tick crosses
        if order.order_type == "LIMIT" and order.price is not None and float(order.price) > 0:
            lim = float(order.price)
            if (order.side in {"BUY", "COVER"} and fill_px > lim) or (
                order.side in {"SELL", "SHORT"} and fill_px < lim
            ):
                oid = f"PAPER-{uuid.uuid4().hex[:10]}"
                bo = BrokerOrder(
                    order_id=oid,
                    request=order,
                    status=OrderStatus.OPEN,
                    filled_quantity=0,
                    average_fill_price=None,
                    raw={
                        "simulated": True,
                        "profile": self.profile,
                        "exchange": exch,
                        "tag": order.tag,
                        "limit_price": lim,
                        "resting_limit": True,
                    },
                )
                self._orders.append(bo)
                return bo

        oid = f"PAPER-{uuid.uuid4().hex[:10]}"
        status = OrderStatus.FILLED if fill_qty >= req_qty else OrderStatus.PARTIALLY_FILLED
        bo = BrokerOrder(
            order_id=oid,
            request=order,
            status=status,
            filled_quantity=fill_qty,
            average_fill_price=fill_px,
            raw={
                "simulated": True,
                "profile": self.profile,
                "slippage_bps": round(slip_bps, 2),
                "liquidity_tier": sim.liquidity_tier,
                "reference_price": ref_px,
                "exchange": exch,
                "tag": order.tag,
            },
        )
        self._orders.append(bo)
        self._trades.append(
            ExecutionFill(
                fill_id=f"PF-{uuid.uuid4().hex[:10]}",
                order_id=oid,
                client_order_id=order.client_order_id,
                symbol=order.symbol,
                exchange=exch,
                side=order.side,
                quantity=fill_qty,
                price=fill_px,
                product=order.product,
            )
        )
        self._apply_position_fill(order, exch, fill_qty, fill_px)
        return bo

    def evaluate_working_orders(
        self,
        symbol: str,
        ltp: float,
        *,
        high: Optional[float] = None,
        low: Optional[float] = None,
        volume: int = 0,
        exchange: str = "NSE",
        is_intraday: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Re-evaluate ALL active resting paper orders (LIMIT, SL/SL-M, PARTIALLY_FILLED)
        against an incoming tick/bar and execute fills through the shared simulator (C-06).
        Also updates simulated position mark-to-market prices.
        """
        sym_u = (symbol or "").strip().upper()
        exch_u = (exchange or "NSE").strip().upper()
        px_ltp = float(ltp or 0.0)
        if not sym_u or px_ltp <= 0:
            return []
        px_high = max(px_ltp, float(high)) if high is not None and float(high) > 0 else px_ltp
        px_low = min(px_ltp, float(low)) if low is not None and float(low) > 0 else px_ltp

        # Update MTM on open simulated positions
        for pos in self._positions.values():
            if pos.symbol == sym_u and (not exch_u or pos.exchange == exch_u):
                pos.market_price = round(px_ltp, 4)
                pos.unrealized_pnl = round((px_ltp - float(pos.average_price)) * int(pos.signed_quantity), 2)

        events: List[Dict[str, Any]] = []
        for bo in self._orders:
            if not bo.status.is_active:
                continue
            req = bo.request
            if req.symbol != sym_u:
                continue
            ord_exch = req.exchange or exch_u
            rem_qty = max(0, int(req.quantity) - int(bo.filled_quantity))
            if rem_qty <= 0:
                bo.status = OrderStatus.FILLED
                continue

            meta = req.metadata or {}
            tick_sz = float(meta.get("tick_size") or config.DEFAULT_TICK_SIZE)
            lot_sz = max(1, int(meta.get("lot_size") or 1))
            segment = str(meta.get("segment") or ("FUT" if ord_exch in {"NFO", "BFO", "MCX"} else "EQUITY"))
            side_u = str(req.side or "BUY").strip().upper()
            is_buy = side_u in {"BUY", "COVER"}

            delta_qty = 0
            exec_px = 0.0
            fill_reason = ""

            # 1) Resting SL / SL-M / STOP / STOP_LIMIT orders
            if req.order_type in {"SL", "SL-M", "STOP", "STOP_LIMIT"} and req.trigger_price is not None and float(req.trigger_price) > 0:
                trig = float(req.trigger_price)
                triggered = (px_high >= trig) if is_buy else (px_low <= trig)
                if not triggered:
                    continue
                stop_px = compute_stop_fill_price(
                    trig,
                    side_u,
                    tick_size=tick_sz,
                    slippage_bps=float(self._effective_sim_slippage_bps(req) or DEFAULT_REALISTIC_SLIPPAGE_BPS) if self.profile != "instant" else 0.0,
                    spread_bps=self._effective_sim_spread_bps(),
                    is_intraday=is_intraday,
                    bar_low=px_low,
                    bar_high=px_high,
                )
                # For SL / STOP_LIMIT, honor limit price band
                if req.order_type in {"SL", "STOP_LIMIT"} and req.price is not None and float(req.price) > 0:
                    lim = float(req.price)
                    if (is_buy and stop_px > lim) or ((not is_buy) and stop_px < lim):
                        # Triggered, check if market price traded within limit
                        if (is_buy and px_low <= lim) or ((not is_buy) and px_high >= lim):
                            stop_px = lim
                        else:
                            continue
                delta_qty = rem_qty
                exec_px = stop_px
                fill_reason = "PAPER_STOP_TRIGGERED"

            # 2) Resting LIMIT orders (or PARTIALLY_FILLED limit orders)
            elif req.order_type == "LIMIT" and req.price is not None and float(req.price) > 0:
                lim = float(req.price)
                crossed = (px_low <= lim) if is_buy else (px_high >= lim)
                if not crossed:
                    continue
                sim = simulate_order_fill(
                    side_u,
                    lim,
                    rem_qty,
                    symbol=req.symbol,
                    exchange=ord_exch,
                    segment=segment,
                    tick_size=tick_sz,
                    lot_size=lot_sz,
                    slippage_bps=0.0,
                    spread_bps=0.0,
                    max_volume_participation_pct=0.0 if self.profile == "instant" else self.max_volume_participation_pct,
                    bar_volume=volume,
                    partial_fill_ratio=1.0 if self.profile == "instant" else self.partial_fill_ratio,
                )
                delta_qty = sim.filled_qty
                # Limit fills at limit price or better (never worse than limit)
                exec_px = min(lim, px_ltp) if (is_buy and px_ltp <= lim) else (max(lim, px_ltp) if ((not is_buy) and px_ltp >= lim) else lim)
                fill_reason = "PAPER_LIMIT_CROSSED"

            # 3) PARTIALLY_FILLED MARKET orders completing on subsequent ticks
            elif bo.status == OrderStatus.PARTIALLY_FILLED:
                sim = simulate_order_fill(
                    side_u,
                    px_ltp,
                    rem_qty,
                    symbol=req.symbol,
                    exchange=ord_exch,
                    segment=segment,
                    tick_size=tick_sz,
                    lot_size=lot_sz,
                    slippage_bps=self._effective_sim_slippage_bps(req),
                    spread_bps=self._effective_sim_spread_bps(),
                    max_volume_participation_pct=0.0 if self.profile == "instant" else self.max_volume_participation_pct,
                    bar_volume=volume,
                    is_intraday=is_intraday,
                    partial_fill_ratio=1.0 if self.profile == "instant" else self.partial_fill_ratio,
                )
                delta_qty = sim.filled_qty
                exec_px = sim.fill_price
                fill_reason = "PAPER_PARTIAL_CONTINUATION"

            if delta_qty <= 0 or exec_px <= 0:
                continue

            prev_qty = int(bo.filled_quantity)
            prev_avg = float(bo.average_fill_price or 0.0)
            new_filled = min(int(req.quantity), prev_qty + delta_qty)
            actual_delta = new_filled - prev_qty
            if actual_delta <= 0:
                continue
            new_avg = ((prev_qty * prev_avg) + (actual_delta * exec_px)) / float(new_filled)
            bo.filled_quantity = new_filled
            bo.average_fill_price = round(new_avg, 4)
            bo.status = OrderStatus.FILLED if new_filled >= int(req.quantity) else OrderStatus.PARTIALLY_FILLED
            bo.updated_at = datetime.now(tz=IST_TZ)

            self._trades.append(
                ExecutionFill(
                    fill_id=f"PF-{uuid.uuid4().hex[:10]}",
                    order_id=bo.order_id,
                    client_order_id=req.client_order_id,
                    symbol=req.symbol,
                    exchange=ord_exch,
                    side=side_u,
                    quantity=actual_delta,
                    price=round(exec_px, 4),
                    product=req.product,
                )
            )
            self._apply_position_fill(req, ord_exch, actual_delta, exec_px)
            events.append(
                {
                    "order_id": bo.order_id,
                    "client_order_id": req.client_order_id,
                    "symbol": req.symbol,
                    "side": side_u,
                    "delta_qty": actual_delta,
                    "fill_price": round(exec_px, 4),
                    "status": bo.status.value,
                    "reason": fill_reason,
                }
            )
        return events

    def modify_order(
        self,
        order_id: str,
        *,
        quantity: Optional[int] = None,
        price: Optional[float] = None,
        trigger_price: Optional[float] = None,
        order_type: Optional[str] = None,
        validity: Optional[str] = None,
    ) -> bool:
        for o in self._orders:
            if o.order_id == order_id and o.status.is_active:
                if quantity is not None and int(quantity) > 0:
                    o.request.quantity = int(quantity)
                if price is not None:
                    o.request.price = float(price)
                if trigger_price is not None:
                    o.request.trigger_price = float(trigger_price)
                if order_type is not None:
                    o.request.order_type = str(order_type).strip().upper()
                if validity is not None:
                    o.request.validity = str(validity).strip().upper()
                o.updated_at = datetime.now(tz=IST_TZ)
                return True
        return False

    def cancel_order(self, order_id: str) -> bool:
        for o in self._orders:
            if o.order_id == order_id and o.status.is_active:
                o.status = OrderStatus.CANCELLED
                return True
        return False

    def get_positions(self) -> Sequence[BrokerPosition]:
        return list(self._positions.values())

    def get_balance(self) -> AccountBalance:
        return self._balance

    def get_orders(self) -> Sequence[BrokerOrder]:
        return list(self._orders)

    def get_trades(self) -> Sequence[ExecutionFill]:
        return list(self._trades)


class OrderManagementSystem:
    """Thread-safe SQLite OMS managing canonical order lifecycle & verified fill deltas."""

    def __init__(
        self,
        db_path: Optional[Path] = None,
        audit: Optional[AuditTrail] = None,
        notifier: Optional[TelegramNotifier] = None,
        stale_unmatched_sec: float = 120.0,
        manual_intervention_sec: float = 300.0,
    ) -> None:
        self._explicit_db_path = db_path
        self._audit = audit or (
            AuditTrail(db_path=Path(db_path).parent / "audit_chain.db")
            if db_path is not None
            else audit_trail
        )
        self._notifier = notifier or telegram_notifier
        self._stale_unmatched_sec = max(1.0, float(stale_unmatched_sec))
        self._manual_intervention_sec = max(self._stale_unmatched_sec, float(manual_intervention_sec))
        self._lock = threading.RLock()
        self._local = threading.local()
        self._all_conns: List[sqlite3.Connection] = []
        self._initialized: Set[Path] = set()

    @property
    def db_path(self) -> Path:
        return self._explicit_db_path or config.OMS_DB_PATH

    def _connect(self) -> sqlite3.Connection:
        path = self.db_path.resolve()
        conn_map: Dict[Path, sqlite3.Connection] = getattr(self._local, "conns", None)
        if conn_map is None:
            conn_map = {}
            self._local.conns = conn_map

        conn = conn_map.get(path)
        if conn is not None:
            try:
                conn.execute("SELECT 1")
                return conn
            except sqlite3.Error:
                conn_map.pop(path, None)

        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn_map[path] = conn
        with self._lock:
            self._all_conns.append(conn)
            if path not in self._initialized:
                self._init_schema(conn)
                self._initialized.add(path)
        return conn

    def close_connections(self) -> None:
        """Close thread-local SQLite connections cleanly (useful in tests & shutdown)."""
        with self._lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        conn_map = getattr(self._local, "conns", None)
        if isinstance(conn_map, dict):
            conn_map.clear()

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS oms_orders (
                client_order_id TEXT PRIMARY KEY,
                broker_order_id TEXT DEFAULT '',
                deployment_id TEXT DEFAULT '',
                tenant_id TEXT DEFAULT '',
                broker_id TEXT NOT NULL,
                exec_mode TEXT NOT NULL,
                symbol TEXT NOT NULL,
                exchange TEXT NOT NULL,
                side TEXT NOT NULL,
                transaction_type TEXT NOT NULL,
                product TEXT NOT NULL,
                order_type TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                filled_quantity INTEGER NOT NULL DEFAULT 0,
                pending_quantity INTEGER NOT NULL,
                average_fill_price REAL DEFAULT 0.0,
                limit_price REAL DEFAULT 0.0,
                status TEXT NOT NULL,
                reason TEXT DEFAULT '',
                rejection_reason TEXT DEFAULT '',
                metadata_json TEXT DEFAULT '{}',
                created_at_ist TEXT NOT NULL,
                updated_at_ist TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_oms_orders_dep ON oms_orders (deployment_id, status);
            CREATE INDEX IF NOT EXISTS idx_oms_orders_broker_oid ON oms_orders (broker_order_id);

            CREATE TABLE IF NOT EXISTS oms_fills (
                fill_id TEXT PRIMARY KEY,
                client_order_id TEXT NOT NULL,
                broker_order_id TEXT DEFAULT '',
                deployment_id TEXT DEFAULT '',
                symbol TEXT NOT NULL,
                exchange TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                price REAL NOT NULL,
                recorded_at_ist TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_oms_fills_order ON oms_fills (client_order_id);

            CREATE TABLE IF NOT EXISTS oms_order_events (
                event_id TEXT PRIMARY KEY,
                client_order_id TEXT NOT NULL,
                broker_order_id TEXT DEFAULT '',
                from_status TEXT DEFAULT '',
                to_status TEXT NOT NULL,
                event_type TEXT NOT NULL,
                detail TEXT DEFAULT '',
                recorded_at_ist TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_oms_events_order ON oms_order_events (client_order_id, recorded_at_ist);
            """
        )
        # Idempotent migration for pre-existing databases lacking tenant_id
        cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(oms_orders)").fetchall()}
        if "tenant_id" not in cols:
            conn.execute("ALTER TABLE oms_orders ADD COLUMN tenant_id TEXT DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_oms_orders_tenant ON oms_orders (tenant_id, status)")
        conn.commit()

    def _record_order_event(
        self,
        *,
        client_order_id: str,
        broker_order_id: str = "",
        from_status: str = "",
        to_status: str = "",
        event_type: str = "STATE_TRANSITION",
        detail: str = "",
    ) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO oms_order_events (
                        event_id, client_order_id, broker_order_id, from_status,
                        to_status, event_type, detail, recorded_at_ist
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"oe-{uuid.uuid4().hex[:14]}",
                        client_order_id,
                        broker_order_id or "",
                        from_status or "",
                        to_status or "",
                        event_type,
                        str(detail or "")[:1000],
                        _now_ist(),
                    ),
                )
        except Exception as exc:
            logger.debug("OMS order event write skipped: %s", exc)

    def list_order_events(
        self,
        client_order_id: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            if client_order_id:
                rows = conn.execute(
                    "SELECT * FROM oms_order_events WHERE client_order_id = ? ORDER BY recorded_at_ist ASC LIMIT ?",
                    (client_order_id, max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM oms_order_events ORDER BY recorded_at_ist DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
        return [dict(r) for r in rows]

    def resolve_manual_order(
        self,
        client_order_id: str,
        resolution_status: str,
        *,
        actor: str = "operator",
        note: str = "",
        broker_order_id: str = "",
        filled_quantity: Optional[int] = None,
        average_fill_price: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Explicit operator resolution for orders escalated to manual intervention."""
        target = OrderStatus(str(resolution_status or "").strip().upper())
        if target not in _TERMINAL_STATUSES:
            raise ValueError(f"Manual resolution requires a terminal status, got {target.value}")
        with self._lock:
            rec = self.get_order_by_client_id(client_order_id)
            if rec is None:
                raise ValueError(f"OMS order '{client_order_id}' not found.")
            prev_status = str(rec["status"])
            meta = _parse_meta(rec)
            meta["needs_manual_intervention"] = False
            meta["uncertain"] = False
            meta["manual_resolution"] = {
                "actor": actor,
                "note": note,
                "resolved_at_ist": _now_ist(),
                "to_status": target.value,
            }
            if broker_order_id:
                rec["broker_order_id"] = broker_order_id
            if filled_quantity is not None:
                rec["filled_quantity"] = max(int(rec.get("filled_quantity") or 0), min(int(rec["quantity"]), int(filled_quantity)))
            if average_fill_price is not None and float(average_fill_price) > 0:
                rec["average_fill_price"] = round(float(average_fill_price), 4)
            rec["pending_quantity"] = 0
            rec["status"] = target.value
            rec["rejection_reason"] = note or rec.get("rejection_reason") or ""
            rec["metadata_json"] = json.dumps(meta)
            rec["updated_at_ist"] = _now_ist()
            self._update_order_db(rec)
            self._record_order_event(
                client_order_id=client_order_id,
                broker_order_id=rec["broker_order_id"],
                from_status=prev_status,
                to_status=target.value,
                event_type="MANUAL_RESOLUTION",
                detail=f"Resolved by {actor}: {note}",
            )
            self._audit.log(
                event_type="OMS_MANUAL_ORDER_RESOLVED",
                actor=actor,
                payload={
                    "client_order_id": client_order_id,
                    "from_status": prev_status,
                    "to_status": target.value,
                    "note": note,
                },
            )
            return rec

    def get_order_by_client_id(self, client_order_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT * FROM oms_orders WHERE client_order_id = ?",
                (client_order_id,),
            ).fetchone()
        return dict(row) if row else None

    def has_active_order(
        self,
        deployment_id: str,
        symbol: str,
        side: Optional[str] = None,
        *,
        exclude_protective_stops: bool = False,
    ) -> bool:
        """Return True if any non-terminal OMS order is working for (deployment_id, symbol[, side])."""
        sym_u = (symbol or "").strip().upper()
        dep = (deployment_id or "").strip()
        placeholders = ",".join("?" for _ in _ACTIVE_STATUSES)
        sql = f"SELECT order_type, reason, metadata_json FROM oms_orders WHERE deployment_id = ? AND symbol = ? AND status IN ({placeholders})"
        params: List[Any] = [dep, sym_u, *_ACTIVE_STATUSES]
        if side:
            sql += " AND side = ?"
            params.append(side.strip().upper())
        with self._lock:
            conn = self._connect()
            rows = conn.execute(sql, params).fetchall()
        if not rows:
            return False
        if not exclude_protective_stops:
            return True
        for r in rows:
            meta = _parse_meta(dict(r))
            reason_u = str(r["reason"] or "").upper()
            is_prot = bool(
                meta.get("protective_stop")
                or meta.get("broker_side_stop")
                or reason_u.startswith("AUTO_PROTECTIVE_STOP")
                or reason_u.startswith("PAUSE_TRANSFER_BROKER_STOP")
                or reason_u.startswith("STARTUP_RECONCILE_STOP")
            )
            if not is_prot:
                return True
        return False

    def get_pending_exposure_inr(
        self,
        *,
        broker_id: Optional[str] = None,
        exclude_paper: bool = True,
    ) -> float:
        """Sum notional value of all pending non-terminal BUY/SHORT OMS orders for account-wide risk gates."""
        placeholders = ",".join("?" for _ in _ACTIVE_STATUSES)
        clauses = [f"status IN ({placeholders})", "side IN ('BUY', 'SHORT')"]
        params: List[Any] = list(_ACTIVE_STATUSES)
        if exclude_paper:
            clauses.append("exec_mode != 'paper'")
        if broker_id:
            clauses.append("broker_id = ?")
            params.append(broker_id.strip().lower())
        sql = f"SELECT pending_quantity, limit_price FROM oms_orders WHERE {' AND '.join(clauses)}"
        with self._lock:
            conn = self._connect()
            rows = conn.execute(sql, params).fetchall()
        total = 0.0
        for r in rows:
            qty = max(0, int(r["pending_quantity"] or 0))
            px = max(0.0, float(r["limit_price"] or 0.0))
            total += qty * px
        return round(total, 2)

    def get_order_by_broker_id(self, broker_order_id: str) -> Optional[Dict[str, Any]]:
        oid = str(broker_order_id or "").strip()
        if not oid:
            return None
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT * FROM oms_orders WHERE broker_order_id = ? ORDER BY created_at_ist DESC LIMIT 1",
                (oid,),
            ).fetchone()
            if row:
                return dict(row)
            # Check child slice IDs persisted in metadata_json
            cand_rows = conn.execute(
                "SELECT * FROM oms_orders WHERE metadata_json LIKE ? ORDER BY created_at_ist DESC LIMIT 20",
                (f"%{oid}%",),
            ).fetchall()
            for r in cand_rows:
                rec = dict(r)
                meta = _parse_meta(rec)
                if oid in [str(x) for x in (meta.get("slice_order_ids") or [])]:
                    return rec
        return None

    def _build_order_filter_sql(
        self,
        *,
        deployment_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        broker_id: Optional[str] = None,
        symbol: Optional[str] = None,
        side: Optional[str] = None,
        active_only: bool = False,
    ) -> Tuple[str, List[Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if deployment_id:
            clauses.append("deployment_id = ?")
            params.append(deployment_id)
        if tenant_id is not None and str(tenant_id).strip() != "":
            clauses.append("tenant_id = ?")
            params.append(str(tenant_id).strip())
        if broker_id:
            clauses.append("broker_id = ?")
            params.append(str(broker_id).strip().lower())
        if symbol:
            clauses.append("symbol = ?")
            params.append(str(symbol).strip().upper())
        if side:
            clauses.append("side = ?")
            params.append(str(side).strip().upper())
        if active_only:
            placeholders = ",".join("?" for _ in _ACTIVE_STATUSES)
            clauses.append(f"status IN ({placeholders})")
            params.extend(_ACTIVE_STATUSES)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where_sql, params

    def count_orders(
        self,
        *,
        deployment_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        broker_id: Optional[str] = None,
        symbol: Optional[str] = None,
        side: Optional[str] = None,
        active_only: bool = False,
    ) -> int:
        where_sql, params = self._build_order_filter_sql(
            deployment_id=deployment_id,
            tenant_id=tenant_id,
            broker_id=broker_id,
            symbol=symbol,
            side=side,
            active_only=active_only,
        )
        sql = f"SELECT COUNT(*) AS cnt FROM oms_orders {where_sql}"
        with self._lock:
            conn = self._connect()
            row = conn.execute(sql, params).fetchone()
        return int(row["cnt"] if row else 0)

    def list_orders(
        self,
        *,
        deployment_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        broker_id: Optional[str] = None,
        symbol: Optional[str] = None,
        side: Optional[str] = None,
        active_only: bool = False,
        limit: Optional[int] = 100,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        where_sql, params = self._build_order_filter_sql(
            deployment_id=deployment_id,
            tenant_id=tenant_id,
            broker_id=broker_id,
            symbol=symbol,
            side=side,
            active_only=active_only,
        )
        sql = f"SELECT * FROM oms_orders {where_sql} ORDER BY created_at_ist DESC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.append(max(1, int(limit)))
            params.append(max(0, int(offset)))
        with self._lock:
            conn = self._connect()
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def _list_recent_unfilled_terminal_orders(
        self,
        *,
        deployment_id: Optional[str] = None,
        broker_id: Optional[str] = None,
        watch_window_sec: float = 900.0,
    ) -> List[Dict[str, Any]]:
        """
        Return recently terminal orders whose filled_quantity < quantity (CANCELLED /
        REJECTED / EXPIRED) so reconcile_orders catches late exchange fills even if
        an order was prematurely marked terminal before broker confirmation.
        """
        clauses = [
            "status IN (?, ?, ?)",
            "filled_quantity < quantity",
        ]
        params: List[Any] = [
            OrderStatus.CANCELLED.value,
            OrderStatus.REJECTED.value,
            OrderStatus.EXPIRED.value,
        ]
        if deployment_id:
            clauses.append("deployment_id = ?")
            params.append(deployment_id)
        if broker_id and broker_id != "paper":
            clauses.append("broker_id = ?")
            params.append(broker_id)
        sql = f"SELECT * FROM oms_orders WHERE {' AND '.join(clauses)} ORDER BY updated_at_ist DESC"
        with self._lock:
            conn = self._connect()
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        if watch_window_sec <= 0:
            return rows
        now_dt = datetime.now(tz=IST_TZ)
        out: List[Dict[str, Any]] = []
        for rec in rows:
            meta = _parse_meta(rec)
            has_broker_touch = bool(str(rec.get("broker_order_id") or "").strip()) or bool(
                meta.get("cancel_requested_at_ist") or meta.get("uncertain")
            )
            if not has_broker_touch:
                continue
            upd_dt = _parse_iso_ist(str(rec.get("updated_at_ist") or rec.get("created_at_ist") or ""))
            if upd_dt is None or (now_dt - upd_dt).total_seconds() <= watch_window_sec:
                out.append(rec)
        return out

    def list_fills(self, deployment_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            if deployment_id:
                rows = conn.execute(
                    "SELECT * FROM oms_fills WHERE deployment_id = ? ORDER BY recorded_at_ist DESC LIMIT ?",
                    (deployment_id, max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM oms_fills ORDER BY recorded_at_ist DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
        return [dict(r) for r in rows]

    def _recorded_fill_ids(self, client_order_id: str) -> Set[str]:
        conn = self._connect()
        rows = conn.execute(
            "SELECT fill_id FROM oms_fills WHERE client_order_id = ?",
            (client_order_id,),
        ).fetchall()
        return {str(r["fill_id"]) for r in rows}

    @staticmethod
    def _classify_submission_error(exc: Exception) -> str:
        """
        Separate definite broker rejection, ambiguous network/5xx/parse submission,
        and local programming/validation errors (Finding 8 / I-02).
        """
        if isinstance(exc, AmbiguousSubmissionError):
            return "ambiguous"
        # I-02: json.JSONDecodeError is a subclass of ValueError — MUST check BEFORE ValueError!
        if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
            return "ambiguous"
        if isinstance(exc, (OrderRejectedError, ValueError)):
            return "definite_rejection"
        if isinstance(exc, BrokerHttpError):
            if exc.status_code == 429 or exc.status_code >= 500:
                return "ambiguous"
            if 400 <= exc.status_code < 500:
                return "definite_rejection"
        if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
            return "ambiguous"
        if isinstance(exc, TransientBrokerError):
            return "ambiguous"
        # Check optional requests exceptions without requiring requests installed
        cls_name = exc.__class__.__name__.lower()
        mod_name = (exc.__class__.__module__ or "").lower()
        if "requests" in mod_name or "urllib" in mod_name or "http" in mod_name or "socket" in mod_name:
            if any(tok in cls_name for tok in ("timeout", "connection", "urlerror", "chunked", "jsondecode")):
                return "ambiguous"
        return "local_error"

    def submit_order(
        self,
        req: OrderRequest,
        broker: BrokerBase,
        *,
        deployment_id: str = "",
        tenant_id: str = "",
        exec_mode: str = "live_auto",
        reason: str = "",
        reference_price: float = 0.0,
        contract: Optional[InstrumentContract] = None,
    ) -> Tuple[Dict[str, Any], int, float]:
        """
        Persist order intent idempotently (with atomic SQLite cross-process guard),
        independently validate contract lot-size/tick-size/expiry (C-04),
        and submit to broker with clean error classification (Finding 8).

        Returns `(order_record, verified_fill_delta_qty, verified_fill_price)`.
        """
        now = _now_ist()
        exchange = req.require_exchange()
        broker_tag = make_broker_tag(req.client_order_id, max_len=20)
        if broker_tag and not req.tag:
            req.tag = broker_tag
        meta = dict(req.metadata or {})
        eff_tenant = str(tenant_id or meta.get("tenant_id") or "").strip()
        meta["broker_tag"] = broker_tag
        if eff_tenant:
            meta["tenant_id"] = eff_tenant
        meta["uncertain"] = False
        meta["needs_manual_intervention"] = False

        # Independent OMS contract validation (C-04 / Finding 1)
        contract_err: Optional[str] = None
        if contract is not None:
            meta["lot_size"] = contract.effective_lot_size
            meta["tick_size"] = contract.effective_tick_size
            if contract.expiry:
                meta["expiry"] = contract.expiry
                today_ist = datetime.now(tz=IST_TZ).strftime("%Y-%m-%d")
                if str(contract.expiry).strip() < today_ist:
                    contract_err = f"Contract {contract.exchange}:{contract.symbol} expired on {contract.expiry}."
            if contract_err is None:
                contract_err = contract.validate_quantity(int(req.quantity))
            if contract_err is None and req.order_type in {"LIMIT", "STOP_LIMIT", "SL"} and req.price is not None:
                contract_err = contract.validate_price(req.price, allow_none=False)
        elif meta.get("lot_size"):
            lot_sz = max(1, int(meta.get("lot_size") or 1))
            if lot_sz > 1 and (int(req.quantity) % lot_sz) != 0:
                contract_err = (
                    f"Order quantity {req.quantity} for {exchange}:{req.symbol} "
                    f"is not an exact multiple of lot_size={lot_sz}."
                )

        order_rec: Dict[str, Any] = {
            "client_order_id": req.client_order_id,
            "broker_order_id": "",
            "deployment_id": deployment_id,
            "tenant_id": eff_tenant,
            "broker_id": broker.name,
            "exec_mode": exec_mode,
            "symbol": req.symbol,
            "exchange": exchange,
            "side": req.side,
            "transaction_type": req.transaction_type,
            "product": req.product,
            "order_type": req.order_type,
            "quantity": int(req.quantity),
            "filled_quantity": 0,
            "pending_quantity": 0 if contract_err else int(req.quantity),
            "average_fill_price": 0.0,
            "limit_price": float(req.price or reference_price or 0.0),
            "status": OrderStatus.REJECTED.value if contract_err else OrderStatus.VALIDATED.value,
            "reason": reason,
            "rejection_reason": contract_err or "",
            "metadata_json": json.dumps(meta),
            "created_at_ist": now,
            "updated_at_ist": now,
        }

        # Phase 1 (SHORT LOCK): Persist intent idempotently, then RELEASE lock before broker I/O (I-01)!
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO oms_orders (
                        client_order_id, broker_order_id, deployment_id, tenant_id, broker_id, exec_mode,
                        symbol, exchange, side, transaction_type, product, order_type,
                        quantity, filled_quantity, pending_quantity, average_fill_price,
                        limit_price, status, reason, rejection_reason, metadata_json,
                        created_at_ist, updated_at_ist
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order_rec["client_order_id"],
                        order_rec["broker_order_id"],
                        order_rec["deployment_id"],
                        order_rec["tenant_id"],
                        order_rec["broker_id"],
                        order_rec["exec_mode"],
                        order_rec["symbol"],
                        order_rec["exchange"],
                        order_rec["side"],
                        order_rec["transaction_type"],
                        order_rec["product"],
                        order_rec["order_type"],
                        order_rec["quantity"],
                        order_rec["filled_quantity"],
                        order_rec["pending_quantity"],
                        order_rec["average_fill_price"],
                        order_rec["limit_price"],
                        order_rec["status"],
                        order_rec["reason"],
                        order_rec["rejection_reason"],
                        order_rec["metadata_json"],
                        order_rec["created_at_ist"],
                        order_rec["updated_at_ist"],
                    ),
                )
                inserted = cur.rowcount == 1
                conn.commit()
            except Exception:
                conn.rollback()
                raise

            if not inserted:
                existing = self.get_order_by_client_id(req.client_order_id) or order_rec
                logger.info(
                    "Idempotency guard: client_order_id=%s already exists (status=%s); skipping duplicate broker submission.",
                    req.client_order_id,
                    existing["status"],
                )
                return existing, 0, float(existing.get("average_fill_price") or 0.0)

            self._record_order_event(
                client_order_id=req.client_order_id,
                from_status=OrderStatus.CREATED.value,
                to_status=order_rec["status"],
                event_type="CONTRACT_REJECTED" if contract_err else "INTENT_PERSISTED",
                detail=contract_err or f"Persisted {req.side} {req.quantity} {exchange}:{req.symbol}",
            )

            if contract_err:
                self._audit.log(
                    event_type="OMS_CONTRACT_VALIDATION_REJECTED",
                    actor="oms",
                    payload={
                        "client_order_id": req.client_order_id,
                        "deployment_id": deployment_id,
                        "symbol": req.symbol,
                        "exchange": exchange,
                        "quantity": int(req.quantity),
                        "reason": contract_err,
                    },
                )
                return order_rec, 0, 0.0

        # Phase 2 (UNLOCKED BROKER DISPATCH): Never hold self._lock across external network I/O (I-01)!
        broker_order: Optional[BrokerOrder] = None
        dispatch_exc: Optional[Exception] = None
        try:
            broker_order = broker.place_order(req)
        except Exception as exc:
            dispatch_exc = exc

        # Phase 3 (SHORT LOCK): Re-read latest state & apply result cleanly.
        cancel_after_submit_ids: List[str] = []
        with self._lock:
            latest_rec = self.get_order_by_client_id(req.client_order_id)
            if latest_rec is not None:
                order_rec = latest_rec
                meta = _parse_meta(order_rec)
            raced_cancel_pending = str(order_rec.get("status") or "").upper() == OrderStatus.CANCEL_PENDING.value

            if dispatch_exc is not None:
                err_msg = str(dispatch_exc)
                err_class = self._classify_submission_error(dispatch_exc)
                if err_class in {"definite_rejection", "local_error"} and not raced_cancel_pending:
                    meta["uncertain"] = False
                    meta["failure_class"] = err_class
                    order_rec["metadata_json"] = json.dumps(meta)
                    order_rec["status"] = OrderStatus.REJECTED.value
                    order_rec["pending_quantity"] = 0
                    order_rec["rejection_reason"] = (
                        f"Local dispatch error (not sent): {err_msg}"
                        if err_class == "local_error"
                        else f"Broker rejected order: {err_msg}"
                    )
                    order_rec["updated_at_ist"] = _now_ist()
                    self._update_order_db(order_rec)
                    self._record_order_event(
                        client_order_id=req.client_order_id,
                        from_status=OrderStatus.VALIDATED.value,
                        to_status=OrderStatus.REJECTED.value,
                        event_type="LOCAL_DISPATCH_ERROR" if err_class == "local_error" else "DEFINITE_REJECTION",
                        detail=err_msg,
                    )
                    self._audit.log(
                        event_type="OMS_ORDER_REJECTED",
                        actor="oms",
                        payload={
                            "client_order_id": req.client_order_id,
                            "deployment_id": deployment_id,
                            "broker": broker.name,
                            "symbol": req.symbol,
                            "exchange": exchange,
                            "side": req.side,
                            "failure_class": err_class,
                            "error": err_msg,
                        },
                    )
                    return order_rec, 0, 0.0

                # Network timeout / 5xx / 429 / post-2xx JSON parse failure / AmbiguousSubmissionError:
                # keep SUBMITTED (uncertain) — or preserve CANCEL_PENDING if cancelled mid-flight — so reconciliation resolves it!
                meta["uncertain"] = True
                meta["failure_class"] = "ambiguous"
                meta["uncertain_error"] = err_msg
                order_rec["metadata_json"] = json.dumps(meta)
                if not raced_cancel_pending:
                    order_rec["status"] = OrderStatus.SUBMITTED.value
                order_rec["rejection_reason"] = f"Submission uncertain (reconcile required): {err_msg}"
                order_rec["updated_at_ist"] = _now_ist()
                self._update_order_db(order_rec)
                self._record_order_event(
                    client_order_id=req.client_order_id,
                    from_status=OrderStatus.VALIDATED.value,
                    to_status=order_rec["status"],
                    event_type="AMBIGUOUS_SUBMISSION",
                    detail=err_msg,
                )
                self._audit.log(
                    event_type="OMS_ORDER_SUBMISSION_UNCERTAIN",
                    actor="oms",
                    payload={
                        "client_order_id": req.client_order_id,
                        "broker_tag": broker_tag,
                        "deployment_id": deployment_id,
                        "broker": broker.name,
                        "symbol": req.symbol,
                        "exchange": exchange,
                        "side": req.side,
                        "error": err_msg,
                    },
                )
                if exec_mode != "paper":
                    try:
                        self._notifier.notify_event(
                            "ORDER_UNCERTAIN",
                            f"{req.side} {req.quantity} {exchange}:{req.symbol} SUBMISSION UNCERTAIN",
                            [
                                f"Broker: {broker.name.upper()} | Tag: {broker_tag}",
                                f"Error: {err_msg}",
                                "Pending automatic tag-based broker reconciliation.",
                            ],
                        )
                    except Exception:
                        pass
                return order_rec, 0, 0.0

            if broker_order is None:
                if not raced_cancel_pending:
                    order_rec["status"] = OrderStatus.REJECTED.value
                    order_rec["pending_quantity"] = 0
                order_rec["rejection_reason"] = "Broker returned empty order response"
                order_rec["updated_at_ist"] = _now_ist()
                self._update_order_db(order_rec)
                self._record_order_event(
                    client_order_id=req.client_order_id,
                    from_status=OrderStatus.VALIDATED.value,
                    to_status=order_rec["status"],
                    event_type="EMPTY_BROKER_RESPONSE",
                    detail="Broker returned None",
                )
                return order_rec, 0, 0.0

            delta_qty, fill_px = self._apply_broker_snapshot_locked(order_rec, broker_order)
            # If cancel_all raced while place_order was in-flight and broker returned active order(s), cancel them now!
            if raced_cancel_pending and not broker_order.status.is_terminal:
                order_rec["status"] = OrderStatus.CANCEL_PENDING.value
                order_rec["updated_at_ist"] = _now_ist()
                self._update_order_db(order_rec)
                cancel_after_submit_ids = self._slice_ids_for_record(order_rec, broker_order)

        for sid in cancel_after_submit_ids:
            try:
                broker.cancel_order(sid)
            except Exception as cancel_exc:
                logger.warning("Post-submit cancel for mid-flight order %s failed: %s", sid, cancel_exc)
        return order_rec, delta_qty, fill_px

    def _update_order_db(self, rec: Dict[str, Any]) -> None:
        conn = self._connect()
        with conn:
            conn.execute(
                """
                UPDATE oms_orders SET
                    broker_order_id = ?,
                    filled_quantity = ?,
                    pending_quantity = ?,
                    average_fill_price = ?,
                    status = ?,
                    rejection_reason = ?,
                    metadata_json = ?,
                    updated_at_ist = ?
                WHERE client_order_id = ?
                """,
                (
                    rec["broker_order_id"],
                    int(rec["filled_quantity"]),
                    int(rec["pending_quantity"]),
                    float(rec["average_fill_price"] or 0.0),
                    rec["status"],
                    rec["rejection_reason"],
                    rec.get("metadata_json", "{}"),
                    rec["updated_at_ist"],
                    rec["client_order_id"],
                ),
            )

    def _record_fill_db(
        self,
        rec: Dict[str, Any],
        delta_qty: int,
        fill_price: float,
        fill_id: Optional[str] = None,
    ) -> None:
        fid = fill_id or f"fill-{uuid.uuid4().hex[:12]}"
        conn = self._connect()
        with conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO oms_fills (
                    fill_id, client_order_id, broker_order_id, deployment_id,
                    symbol, exchange, side, quantity, price, recorded_at_ist
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fid,
                    rec["client_order_id"],
                    rec["broker_order_id"],
                    rec["deployment_id"],
                    rec["symbol"],
                    rec["exchange"],
                    rec["side"],
                    int(delta_qty),
                    float(fill_price),
                    _now_ist(),
                ),
            )

    @staticmethod
    def _slice_ids_for_record(rec: Dict[str, Any], bo: Optional[BrokerOrder] = None) -> List[str]:
        """Return deduplicated list of all broker order IDs belonging to an OMS order (including auto-slices)."""
        meta = _parse_meta(rec)
        seen: Set[str] = set()
        out: List[str] = []
        candidates: List[Any] = [rec.get("broker_order_id"), *(meta.get("slice_order_ids") or [])]
        if bo is not None:
            candidates.extend(getattr(bo, "all_order_ids", None) or [getattr(bo, "order_id", "")])
        for item in candidates:
            s = str(item or "").strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
        return out

    @staticmethod
    def _aggregate_slice_snapshots(
        rec: Dict[str, Any],
        slices: Sequence[BrokerOrder],
    ) -> Tuple[BrokerOrder, List[Dict[str, Any]]]:
        """
        Aggregate multiple broker child orders (e.g., Upstox auto-sliced orders sharing
        a client tag or returned in `order_ids`) into one canonical BrokerOrder snapshot.
        Sums filled quantities, computes weighted average fill price, and derives combined status.
        """
        ordered = list(slices)
        primary = ordered[0]
        total_qty = int(rec.get("quantity") or 0) or sum(int(getattr(s.request, "quantity", 0) or 0) for s in ordered)
        all_ids: List[str] = []
        seen_ids: Set[str] = set()
        total_filled = 0
        weighted_val = 0.0
        weighted_qty = 0
        statuses: List[OrderStatus] = []
        rejection_reasons: List[str] = []
        slice_summaries: List[Dict[str, Any]] = []

        for s in ordered:
            for sid in (getattr(s, "all_order_ids", None) or [s.order_id]):
                sid_s = str(sid or "").strip()
                if sid_s and sid_s not in seen_ids:
                    seen_ids.add(sid_s)
                    all_ids.append(sid_s)
            st = s.status if isinstance(s.status, OrderStatus) else OrderStatus(str(s.status).upper())
            statuses.append(st)
            s_qty = int(getattr(s.request, "quantity", 0) or 0)
            s_filled = max(0, int(s.filled_quantity or 0))
            if st == OrderStatus.FILLED and s_filled == 0 and s_qty > 0:
                s_filled = s_qty
            total_filled += s_filled
            s_avg = float(s.average_fill_price or 0.0)
            if s_filled > 0 and s_avg > 0:
                weighted_val += s_filled * s_avg
                weighted_qty += s_filled
            if s.rejection_reason:
                rejection_reasons.append(str(s.rejection_reason))
            slice_summaries.append(
                {
                    "order_id": str(s.order_id or ""),
                    "quantity": s_qty,
                    "filled_quantity": s_filled,
                    "average_fill_price": round(s_avg, 4) if s_avg > 0 else 0.0,
                    "status": st.value,
                    "rejection_reason": str(s.rejection_reason or ""),
                }
            )

        total_filled = min(total_qty, total_filled) if total_qty > 0 else total_filled
        avg_px = (weighted_val / float(weighted_qty)) if weighted_qty > 0 else None

        if total_qty > 0 and total_filled >= total_qty:
            agg_status = OrderStatus.FILLED
        elif any(st.is_active for st in statuses):
            if total_filled > 0:
                agg_status = OrderStatus.PARTIALLY_FILLED
            elif any(st == OrderStatus.CANCEL_PENDING for st in statuses):
                agg_status = OrderStatus.CANCEL_PENDING
            elif any(st == OrderStatus.OPEN for st in statuses):
                agg_status = OrderStatus.OPEN
            else:
                agg_status = OrderStatus.PENDING
        else:
            # All slices are terminal and total_filled < total_qty
            if all(st == OrderStatus.REJECTED for st in statuses) and total_filled == 0:
                agg_status = OrderStatus.REJECTED
            elif any(st == OrderStatus.CANCELLED for st in statuses):
                agg_status = OrderStatus.CANCELLED
            elif any(st == OrderStatus.EXPIRED for st in statuses):
                agg_status = OrderStatus.EXPIRED
            elif total_filled > 0:
                agg_status = OrderStatus.CANCELLED
            else:
                agg_status = statuses[0] if statuses else OrderStatus.CANCELLED

        composite = BrokerOrder(
            order_id=all_ids[0] if all_ids else str(primary.order_id),
            request=primary.request,
            status=agg_status,
            filled_quantity=total_filled,
            average_fill_price=round(avg_px, 4) if avg_px is not None else None,
            rejection_reason="; ".join(rejection_reasons[:3]),
            raw={"aggregated_slices": slice_summaries, "order_ids": all_ids, "is_sliced": len(all_ids) > 1},
            order_ids=all_ids,
        )
        return composite, slice_summaries

    def cancel_order(
        self,
        order_identifier: str,
        broker: BrokerBase,
        *,
        reason: str = "Operator cancel",
        actor: str = "operator",
        confirm_from_broker: bool = False,
        on_fill: Optional[Callable[[Dict[str, Any], int, float], None]] = None,
    ) -> Dict[str, Any]:
        """
        Cancel a working OMS order (including ALL child slices for auto-sliced orders).

        Transitions the order to `CANCEL_PENDING` (non-terminal) rather than `CANCELLED`
        so a concurrent exchange fill racing the cancel is still tracked and applied on
        the next reconciliation snapshot.
        """
        ident = str(order_identifier or "").strip()
        if not ident:
            raise ValueError("order_identifier is required to cancel an order.")

        with self._lock:
            rec = self.get_order_by_client_id(ident) or self.get_order_by_broker_id(ident)
            if rec is None:
                raise ValueError(f"OMS order '{ident}' not found.")

            current_status = OrderStatus(str(rec.get("status") or OrderStatus.VALIDATED.value).upper())
            if current_status in _TERMINAL_STATUSES:
                return {
                    "ok": False,
                    "already_terminal": True,
                    "client_order_id": rec["client_order_id"],
                    "broker_order_id": rec.get("broker_order_id") or "",
                    "status": current_status.value,
                    "detail": f"Order is already terminal ({current_status.value}).",
                }

            meta = _parse_meta(rec)
            slice_ids = self._slice_ids_for_record(rec)
            broker_tag = str(meta.get("broker_tag") or make_broker_tag(rec["client_order_id"], max_len=20))
            target_coid = str(rec["client_order_id"])

        # Perform broker slice discovery and cancellations OUTSIDE self._lock (I-01)
        try:
            for bo in list(broker.get_orders() or []):
                bo_cid = str(getattr(bo.request, "client_order_id", "") or "").strip()
                bo_tag = str(getattr(bo.request, "tag", "") or "").strip()
                bo_raw_tag = str((getattr(bo, "raw", None) or {}).get("tag") or "").strip()
                if bo_cid == target_coid or (broker_tag and (bo_tag == broker_tag or bo_raw_tag == broker_tag)):
                    for sid in (getattr(bo, "all_order_ids", None) or [bo.order_id]):
                        sid_s = str(sid or "").strip()
                        if sid_s and sid_s not in slice_ids:
                            slice_ids.append(sid_s)
        except Exception as exc:
            logger.warning("OMS cancel_order slice discovery note for %s: %s", target_coid, exc)

        if not slice_ids:
            with self._lock:
                rec = self.get_order_by_client_id(target_coid) or rec
                cur_st = OrderStatus(str(rec.get("status") or OrderStatus.VALIDATED.value).upper())
                if cur_st in _TERMINAL_STATUSES:
                    return {
                        "ok": False,
                        "already_terminal": True,
                        "client_order_id": rec["client_order_id"],
                        "broker_order_id": rec.get("broker_order_id") or "",
                        "status": cur_st.value,
                        "detail": f"Order became terminal ({cur_st.value}).",
                    }
                meta = _parse_meta(rec)
                prev_status = rec["status"]
                meta["cancel_requested_at_ist"] = _now_ist()
                meta["cancel_reason"] = reason
                meta["cancel_actor"] = actor
                rec["metadata_json"] = json.dumps(meta)
                rec["status"] = OrderStatus.CANCEL_PENDING.value
                rec["updated_at_ist"] = _now_ist()
                self._update_order_db(rec)
                self._record_order_event(
                    client_order_id=rec["client_order_id"],
                    broker_order_id="",
                    from_status=prev_status,
                    to_status=OrderStatus.CANCEL_PENDING.value,
                    event_type="CANCEL_REQUESTED_NO_BROKER_ID",
                    detail=f"Cancel requested by {actor} ({reason}); awaiting tag reconciliation.",
                )
            return {
                "ok": False,
                "cancel_requested": True,
                "client_order_id": rec["client_order_id"],
                "broker_order_id": "",
                "slice_ids": [],
                "cancelled_slices": [],
                "failed_slices": [],
                "status": rec["status"],
                "detail": "No broker_order_id recorded yet; marked CANCEL_PENDING pending tag reconciliation.",
            }

        cancelled_slices: List[str] = []
        failed_slices: List[Dict[str, str]] = []
        for sid in slice_ids:
            try:
                ok_slice = bool(broker.cancel_order(sid))
                if ok_slice:
                    cancelled_slices.append(sid)
                else:
                    failed_slices.append({"order_id": sid, "error": "Broker returned False"})
            except Exception as exc:
                logger.error(
                    "OMS cancel_order broker error for client_order_id=%s slice=%s: %s",
                    target_coid,
                    sid,
                    exc,
                    exc_info=True,
                )
                failed_slices.append({"order_id": sid, "error": str(exc)})

        with self._lock:
            rec = self.get_order_by_client_id(target_coid) or rec
            cur_st = OrderStatus(str(rec.get("status") or OrderStatus.VALIDATED.value).upper())
            if cur_st in _TERMINAL_STATUSES:
                return {
                    "ok": False,
                    "already_terminal": True,
                    "client_order_id": rec["client_order_id"],
                    "broker_order_id": rec.get("broker_order_id") or "",
                    "status": cur_st.value,
                    "detail": f"Order is already terminal ({cur_st.value}).",
                }
            meta = _parse_meta(rec)
            prev_status = rec["status"]
            meta["slice_order_ids"] = slice_ids
            meta["is_sliced"] = len(slice_ids) > 1
            meta["cancel_requested_at_ist"] = _now_ist()
            meta["cancel_reason"] = reason
            meta["cancel_actor"] = actor
            meta["cancel_ack_slices"] = cancelled_slices
            if failed_slices:
                meta["cancel_failed_slices"] = failed_slices
            rec["metadata_json"] = json.dumps(meta)
            # Stay NON-TERMINAL (CANCEL_PENDING) until broker confirms CANCELLED (or late FILLED!)
            rec["status"] = OrderStatus.CANCEL_PENDING.value
            rec["updated_at_ist"] = _now_ist()
            self._update_order_db(rec)
            self._record_order_event(
                client_order_id=rec["client_order_id"],
                broker_order_id=rec.get("broker_order_id") or "",
                from_status=prev_status,
                to_status=OrderStatus.CANCEL_PENDING.value,
                event_type="CANCEL_REQUESTED",
                detail=(
                    f"Cancel sent by {actor} ({reason}): ack={len(cancelled_slices)}/{len(slice_ids)} slice(s)"
                    + (f"; failed={failed_slices}" if failed_slices else "")
                ),
            )
            self._audit.log(
                event_type="OMS_ORDER_CANCEL_REQUESTED",
                actor=actor,
                payload={
                    "client_order_id": rec["client_order_id"],
                    "broker_order_id": rec.get("broker_order_id") or "",
                    "deployment_id": rec.get("deployment_id") or "",
                    "tenant_id": rec.get("tenant_id") or "",
                    "broker": broker.name,
                    "symbol": rec["symbol"],
                    "side": rec["side"],
                    "reason": reason,
                    "slice_ids": slice_ids,
                    "cancelled_slices": cancelled_slices,
                    "failed_slices": failed_slices,
                    "status": rec["status"],
                },
            )

        reconcile_summary: Optional[Dict[str, Any]] = None
        if confirm_from_broker:
            reconcile_summary = self.reconcile_orders(
                broker,
                deployment_id=rec.get("deployment_id") or None,
                on_fill=on_fill,
            )
            refreshed = self.get_order_by_client_id(rec["client_order_id"])
            if refreshed:
                rec = refreshed

        return {
            "ok": len(cancelled_slices) > 0 and len(failed_slices) == 0,
            "cancel_requested": True,
            "client_order_id": rec["client_order_id"],
            "broker_order_id": rec.get("broker_order_id") or "",
            "slice_ids": slice_ids,
            "cancelled_slices": cancelled_slices,
            "failed_slices": failed_slices,
            "status": rec["status"],
            "reconcile": reconcile_summary,
        }

    def modify_order(
        self,
        order_identifier: str,
        broker: BrokerBase,
        *,
        quantity: Optional[int] = None,
        price: Optional[float] = None,
        trigger_price: Optional[float] = None,
        order_type: Optional[str] = None,
        reason: str = "Trailing stop ratchet",
        actor: str = "deploy_engine",
    ) -> Dict[str, Any]:
        """Modify an active OMS order on the broker (broker I/O runs outside self._lock)."""
        ident = str(order_identifier or "").strip()
        if not ident:
            return {"ok": False, "detail": "order_identifier is required."}
        with self._lock:
            rec = self.get_order_by_client_id(ident) or self.get_order_by_broker_id(ident)
            if rec is None:
                return {"ok": False, "detail": f"OMS order '{ident}' not found."}
            cur_st = OrderStatus(str(rec.get("status") or OrderStatus.VALIDATED.value).upper())
            if cur_st in _TERMINAL_STATUSES:
                return {
                    "ok": False,
                    "already_terminal": True,
                    "status": cur_st.value,
                    "detail": f"Cannot modify terminal order ({cur_st.value}).",
                }
            oid = str(rec.get("broker_order_id") or "").strip()
            if not oid:
                return {"ok": False, "detail": "Order has no broker_order_id yet."}
            target_coid = str(rec["client_order_id"])

        ok = False
        err_detail = ""
        try:
            ok = bool(
                broker.modify_order(
                    oid,
                    quantity=quantity,
                    price=price,
                    trigger_price=trigger_price,
                    order_type=order_type,
                )
            )
            if not ok:
                err_detail = "Broker modify_order returned False"
        except Exception as exc:
            logger.error("OMS modify_order failed for %s (broker_id=%s): %s", target_coid, oid, exc, exc_info=True)
            err_detail = str(exc)

        with self._lock:
            rec = self.get_order_by_client_id(target_coid) or rec
            if ok:
                meta = _parse_meta(rec)
                if quantity is not None and int(quantity) > 0:
                    rec["quantity"] = int(quantity)
                    rec["pending_quantity"] = max(0, int(quantity) - int(rec.get("filled_quantity") or 0))
                if price is not None:
                    rec["limit_price"] = float(price)
                    meta["limit_price"] = float(price)
                if trigger_price is not None:
                    meta["trigger_price"] = float(trigger_price)
                if order_type is not None:
                    rec["order_type"] = str(order_type).strip().upper()
                meta["last_modified_at_ist"] = _now_ist()
                meta["last_modify_reason"] = reason
                rec["metadata_json"] = json.dumps(meta)
                rec["updated_at_ist"] = _now_ist()
                self._update_order_db(rec)
                self._record_order_event(
                    client_order_id=rec["client_order_id"],
                    broker_order_id=oid,
                    from_status=rec["status"],
                    to_status=rec["status"],
                    event_type="ORDER_MODIFIED",
                    detail=f"Modified by {actor} ({reason}): qty={quantity}, price={price}, trigger={trigger_price}",
                )
            return {
                "ok": ok,
                "client_order_id": rec["client_order_id"],
                "broker_order_id": oid,
                "status": rec["status"],
                "trigger_price": trigger_price,
                "price": price,
                "detail": err_detail or "Modified",
            }

    def cancel_all(
        self,
        broker: BrokerBase,
        *,
        deployment_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        broker_id: Optional[str] = None,
        symbol: Optional[str] = None,
        side: Optional[str] = None,
        reason: str = "Cancel all working orders",
        actor: str = "operator",
        include_untracked_broker_orders: bool = False,
        confirm_from_broker: bool = False,
        on_fill: Optional[Callable[[Dict[str, Any], int, float], None]] = None,
    ) -> Dict[str, Any]:
        """
        Cancel ALL active OMS orders matching the requested scope (deployment, tenant,
        broker, symbol, or global) WITHOUT holding self._lock across broker calls (I-01).
        """
        with self._lock:
            eff_broker_filter = broker_id or (None if broker.name == "paper" else broker.name)
            active_orders = self.list_orders(
                deployment_id=deployment_id,
                tenant_id=tenant_id,
                broker_id=eff_broker_filter,
                symbol=symbol,
                side=side,
                active_only=True,
                limit=None,
            )
            matching = [
                rec
                for rec in active_orders
                if rec["broker_id"] == broker.name or broker.name == "paper"
            ]

        results: List[Dict[str, Any]] = []
        attempted_broker_oids: Set[str] = set()
        cancelled_orders = 0
        cancelled_slices_total = 0
        failed: List[Dict[str, Any]] = []

        for rec in matching:
            res = self.cancel_order(
                rec["client_order_id"],
                broker,
                reason=reason,
                actor=actor,
                confirm_from_broker=False,
            )
            results.append(res)
            for sid in res.get("slice_ids") or []:
                attempted_broker_oids.add(str(sid))
            if rec.get("broker_order_id"):
                attempted_broker_oids.add(str(rec["broker_order_id"]))
            cancelled_slices_total += len(res.get("cancelled_slices") or [])
            if res.get("ok"):
                cancelled_orders += 1
            elif res.get("failed_slices") or not res.get("already_terminal"):
                failed.append(
                    {
                        "client_order_id": rec["client_order_id"],
                        "broker_order_id": rec.get("broker_order_id") or "",
                        "failed_slices": res.get("failed_slices") or [],
                        "detail": res.get("detail") or "",
                    }
                )

        # For global emergency cancel (Kill Switch), also cancel any untracked active orders on broker
        untracked_cancelled: List[str] = []
        untracked_failed: List[Dict[str, str]] = []
        if include_untracked_broker_orders and not any([deployment_id, tenant_id, symbol, side]):
            try:
                for bo in list(broker.get_orders() or []):
                    st = bo.status if isinstance(bo.status, OrderStatus) else OrderStatus(str(bo.status).upper())
                    if st.is_terminal:
                        continue
                    for sid in (getattr(bo, "all_order_ids", None) or [bo.order_id]):
                        sid_s = str(sid or "").strip()
                        if not sid_s or sid_s in attempted_broker_oids:
                            continue
                        attempted_broker_oids.add(sid_s)
                        try:
                            if broker.cancel_order(sid_s):
                                untracked_cancelled.append(sid_s)
                                cancelled_slices_total += 1
                            else:
                                untracked_failed.append({"order_id": sid_s, "error": "Broker returned False"})
                        except Exception as exc:
                            logger.error(
                                "OMS cancel_all untracked broker cancel failed for order_id=%s: %s",
                                sid_s,
                                exc,
                                exc_info=True,
                            )
                            untracked_failed.append({"order_id": sid_s, "error": str(exc)})
            except Exception as exc:
                logger.warning("OMS cancel_all untracked broker order scan failed: %s", exc)

        reconcile_res: Optional[Dict[str, Any]] = None
        if confirm_from_broker and (matching or untracked_cancelled):
            reconcile_res = self.reconcile_orders(
                broker,
                deployment_id=deployment_id,
                on_fill=on_fill,
            )

        scope = {
            "deployment_id": deployment_id,
            "tenant_id": tenant_id,
            "broker_id": broker.name,
            "symbol": symbol,
            "side": side,
        }
        summary = {
            "ok": len(failed) == 0 and len(untracked_failed) == 0,
            "scope": scope,
            "attempted": len(matching),
            "cancel_requested": len(results),
            "cancelled_orders": cancelled_orders,
            "cancelled_slices": cancelled_slices_total,
            "untracked_cancelled": untracked_cancelled,
            "failed": failed,
            "untracked_failed": untracked_failed,
            "orders": results,
            "reconcile": reconcile_res,
            "cancelled_at_ist": _now_ist(),
        }
        self._audit.log(
            event_type="OMS_CANCEL_ALL",
            actor=actor,
            payload={
                "scope": scope,
                "reason": reason,
                "attempted": len(matching),
                "cancelled_orders": cancelled_orders,
                "cancelled_slices": cancelled_slices_total,
                "untracked_cancelled_count": len(untracked_cancelled),
                "failed_count": len(failed) + len(untracked_failed),
            },
        )
        return summary

    def emergency_cancel_all(
        self,
        broker: BrokerBase,
        *,
        tenant_id: Optional[str] = None,
        reason: str = "Emergency kill switch",
        actor: str = "kill_switch",
        include_untracked_broker_orders: bool = True,
    ) -> Dict[str, Any]:
        """
        Dedicated lock-free Kill-Switch cancellation path (I-01):
        Reads active orders directly from the caller thread's WAL SQLite connection
        (never waiting on self._lock) and cancels both OMS-tracked and untracked
        live broker working orders immediately.
        """
        eff_broker_filter = None if broker.name == "paper" else broker.name
        conn = self._connect()
        active_statuses = tuple(sorted(_ACTIVE_STATUSES))
        placeholders = ",".join("?" for _ in active_statuses)
        clauses = [f"status IN ({placeholders})"]
        params: List[Any] = list(active_statuses)
        if tenant_id:
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        if eff_broker_filter:
            clauses.append("broker_id = ?")
            params.append(eff_broker_filter)
        where_sql = " WHERE " + " AND ".join(clauses)
        rows = conn.execute(
            f"SELECT * FROM oms_orders{where_sql} ORDER BY created_at_ist DESC",
            params,
        ).fetchall()
        matching = [dict(r) for r in rows if r["broker_id"] == broker.name or broker.name == "paper"]

        attempted_broker_oids: Set[str] = set()
        cancelled_slices_total = 0
        cancelled_orders = 0
        failed: List[Dict[str, Any]] = []
        untracked_cancelled: List[str] = []
        untracked_failed: List[Dict[str, str]] = []
        now_ist = _now_ist()

        for rec in matching:
            slice_ids = self._slice_ids_for_record(rec)
            ok_any = False
            ord_failed: List[Dict[str, str]] = []
            for sid in slice_ids:
                attempted_broker_oids.add(sid)
                try:
                    if broker.cancel_order(sid):
                        ok_any = True
                        cancelled_slices_total += 1
                    else:
                        ord_failed.append({"order_id": sid, "error": "Broker returned False"})
                except Exception as exc:
                    ord_failed.append({"order_id": sid, "error": str(exc)})
            if ok_any and not ord_failed:
                cancelled_orders += 1
            elif ord_failed:
                failed.append(
                    {
                        "client_order_id": rec["client_order_id"],
                        "broker_order_id": rec.get("broker_order_id") or "",
                        "failed_slices": ord_failed,
                    }
                )
            try:
                meta = _parse_meta(rec)
                meta["cancel_requested_at_ist"] = now_ist
                meta["cancel_reason"] = reason
                meta["cancel_actor"] = actor
                with conn:
                    conn.execute(
                        "UPDATE oms_orders SET status = ?, metadata_json = ?, updated_at_ist = ? WHERE client_order_id = ? AND status IN ("
                        + placeholders
                        + ")",
                        (
                            OrderStatus.CANCEL_PENDING.value,
                            json.dumps(meta),
                            now_ist,
                            rec["client_order_id"],
                            *active_statuses,
                        ),
                    )
            except Exception as exc:
                logger.warning("emergency_cancel_all DB mark failed for %s: %s", rec["client_order_id"], exc)

        if include_untracked_broker_orders and not tenant_id:
            try:
                for bo in list(broker.get_orders() or []):
                    st = bo.status if isinstance(bo.status, OrderStatus) else OrderStatus(str(bo.status).upper())
                    if st.is_terminal:
                        continue
                    for sid in (getattr(bo, "all_order_ids", None) or [bo.order_id]):
                        sid_s = str(sid or "").strip()
                        if not sid_s or sid_s in attempted_broker_oids:
                            continue
                        attempted_broker_oids.add(sid_s)
                        try:
                            if broker.cancel_order(sid_s):
                                untracked_cancelled.append(sid_s)
                                cancelled_slices_total += 1
                            else:
                                untracked_failed.append({"order_id": sid_s, "error": "Broker returned False"})
                        except Exception as exc:
                            untracked_failed.append({"order_id": sid_s, "error": str(exc)})
            except Exception as exc:
                logger.warning("OMS emergency_cancel_all broker scan failed: %s", exc)

        summary = {
            "ok": len(failed) == 0 and len(untracked_failed) == 0,
            "emergency_fast_path": True,
            "broker_id": broker.name,
            "attempted": len(matching),
            "cancelled_orders": cancelled_orders,
            "cancelled_slices": cancelled_slices_total,
            "untracked_cancelled": untracked_cancelled,
            "failed": failed,
            "untracked_failed": untracked_failed,
            "cancelled_at_ist": now_ist,
        }
        try:
            self._audit.log(
                event_type="OMS_EMERGENCY_CANCEL_ALL",
                actor=actor,
                payload={
                    "broker_id": broker.name,
                    "reason": reason,
                    "attempted": len(matching),
                    "cancelled_orders": cancelled_orders,
                    "cancelled_slices": cancelled_slices_total,
                    "untracked_cancelled_count": len(untracked_cancelled),
                    "failed_count": len(failed) + len(untracked_failed),
                },
            )
        except Exception:
            pass
        return summary

    def _apply_broker_snapshot_locked(
        self,
        rec: Dict[str, Any],
        bo: BrokerOrder,
        *,
        order_trades: Optional[Sequence[ExecutionFill]] = None,
        slice_summaries: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[int, float]:
        current_status = OrderStatus(str(rec.get("status") or OrderStatus.VALIDATED.value).upper())
        prev_filled = int(rec.get("filled_quantity") or 0)
        prev_avg_px = float(rec.get("average_fill_price") or 0.0)
        total_qty = int(rec["quantity"])
        new_status = bo.status if isinstance(bo.status, OrderStatus) else OrderStatus(str(bo.status).upper())

        # Compute broker-reported filled quantity BEFORE checking terminal status so a
        # late fill (or cancel-raced-fill) on a prematurely terminal order is NEVER dropped!
        new_trade_fills: List[ExecutionFill] = []
        if order_trades:
            recorded_ids = self._recorded_fill_ids(rec["client_order_id"])
            for tr in order_trades:
                if tr.fill_id and tr.fill_id not in recorded_ids and int(tr.quantity) > 0 and float(tr.price) > 0:
                    new_trade_fills.append(tr)

        reported_filled = max(0, min(total_qty, int(bo.filled_quantity or 0)))
        if new_status == OrderStatus.FILLED and reported_filled == 0:
            reported_filled = total_qty
        # Monotonic filled_quantity: never shrink due to stale broker snapshots!
        effective_filled = max(prev_filled, reported_filled)
        if new_trade_fills:
            trades_qty_sum = sum(int(t.quantity) for t in new_trade_fills)
            effective_filled = min(total_qty, max(effective_filled, trades_qty_sum))

        delta_qty = max(0, effective_filled - prev_filled)
        is_late_fill_after_terminal = current_status in _TERMINAL_STATUSES and delta_qty > 0

        # STRICT STATE TRANSITION INVARIANT: stale snapshots with NO new fill delta can
        # NEVER reopen a terminal order; ONLY a verified higher filled_quantity (late fill)
        # is processed so an exchange fill is never lost as an untracked position.
        if current_status in _TERMINAL_STATUSES and not is_late_fill_after_terminal:
            logger.debug(
                "Ignoring stale broker snapshot for terminal order %s (current=%s, incoming=%s, filled=%s/%s).",
                rec["client_order_id"],
                current_status.value,
                new_status.value,
                reported_filled,
                prev_filled,
            )
            return 0, 0.0

        # Persist primary broker_order_id plus ALL slice_order_ids
        all_slice_ids = self._slice_ids_for_record(rec, bo)
        if bo.order_id and not rec.get("broker_order_id"):
            rec["broker_order_id"] = str(bo.order_id)
        elif bo.order_id and (not all_slice_ids or str(bo.order_id) == all_slice_ids[0]):
            rec["broker_order_id"] = str(bo.order_id)
        elif all_slice_ids and not rec.get("broker_order_id"):
            rec["broker_order_id"] = all_slice_ids[0]

        meta = _parse_meta(rec)
        meta_dirty = False
        if all_slice_ids and meta.get("slice_order_ids") != all_slice_ids:
            meta["slice_order_ids"] = all_slice_ids
            meta["is_sliced"] = len(all_slice_ids) > 1
            meta_dirty = True
        if slice_summaries is not None:
            meta["slices"] = slice_summaries
            meta_dirty = True

        # Clear uncertain marker once matched to a real broker snapshot
        if meta.get("uncertain"):
            meta["uncertain"] = False
            meta["recovered_at_ist"] = _now_ist()
            meta_dirty = True
            if str(rec.get("rejection_reason") or "").startswith("Submission uncertain"):
                rec["rejection_reason"] = ""

        is_cancel_race_fill = current_status == OrderStatus.CANCEL_PENDING and delta_qty > 0
        if is_late_fill_after_terminal:
            meta["late_fill_detected"] = True
            meta["late_fill_from_status"] = current_status.value
            meta["late_fill_at_ist"] = _now_ist()
            meta["late_fill_delta_qty"] = int(meta.get("late_fill_delta_qty") or 0) + delta_qty
            meta_dirty = True
        if is_cancel_race_fill:
            meta["cancel_raced_fill"] = True
            meta["cancel_raced_fill_at_ist"] = _now_ist()
            meta_dirty = True

        if meta_dirty:
            rec["metadata_json"] = json.dumps(meta)

        # Rejections cannot override an order that already received partial fills
        if new_status == OrderStatus.REJECTED and prev_filled == 0 and delta_qty == 0:
            if new_status not in _ALLOWED_TRANSITIONS.get(current_status, set()):
                return 0, 0.0
            rec["status"] = OrderStatus.REJECTED.value
            rec["rejection_reason"] = str(bo.rejection_reason or "Rejected by broker")
            rec["pending_quantity"] = 0
            rec["updated_at_ist"] = _now_ist()
            self._update_order_db(rec)
            self._record_order_event(
                client_order_id=rec["client_order_id"],
                broker_order_id=rec["broker_order_id"],
                from_status=current_status.value,
                to_status=OrderStatus.REJECTED.value,
                event_type="BROKER_REJECTED",
                detail=rec["rejection_reason"],
            )
            self._audit.log(
                event_type="OMS_ORDER_REJECTED",
                actor="oms",
                payload={
                    "client_order_id": rec["client_order_id"],
                    "broker_order_id": rec["broker_order_id"],
                    "deployment_id": rec["deployment_id"],
                    "symbol": rec["symbol"],
                    "exchange": rec["exchange"],
                    "side": rec["side"],
                    "reason": rec["rejection_reason"],
                },
            )
            if rec["exec_mode"] != "paper":
                self._notifier.notify_event(
                    "ORDER_REJECTED",
                    f"{rec['side']} {rec['quantity']} {rec['exchange']}:{rec['symbol']} REJECTED",
                    [f"Broker: {rec['broker_id'].upper()}", f"Reason: {rec['rejection_reason']}"],
                )
            return 0, 0.0

        reported_avg_px = float(bo.average_fill_price or 0.0)

        # Isolate only the incremental trade fills corresponding to delta_qty
        # (prevents double-counting early partial fills booked before trade IDs appeared)
        incremental_trade_slices: List[Tuple[ExecutionFill, int]] = []
        if delta_qty > 0 and new_trade_fills:
            tr_qty_total = sum(int(t.quantity) for t in new_trade_fills)
            skip_qty = max(0, tr_qty_total - delta_qty)
            remaining_need = delta_qty
            for tr in new_trade_fills:
                q_tr = int(tr.quantity)
                if skip_qty >= q_tr:
                    skip_qty -= q_tr
                    continue
                usable = q_tr - skip_qty
                skip_qty = 0
                take = min(usable, remaining_need)
                if take > 0:
                    incremental_trade_slices.append((tr, take))
                    remaining_need -= take
                if remaining_need <= 0:
                    break

        # Compute exact incremental fill price (prefer individual trade fills; fallback to marginal average math)
        fill_px = 0.0
        if delta_qty > 0 and incremental_trade_slices:
            tr_qty = sum(q for _, q in incremental_trade_slices)
            tr_val = sum(q * float(t.price) for t, q in incremental_trade_slices)
            fill_px = (tr_val / float(tr_qty)) if tr_qty > 0 else reported_avg_px
        elif delta_qty > 0 and reported_avg_px > 0:
            if prev_filled > 0 and prev_avg_px > 0 and effective_filled > prev_filled:
                marginal = ((effective_filled * reported_avg_px) - (prev_filled * prev_avg_px)) / float(delta_qty)
                fill_px = marginal if marginal > 0 else reported_avg_px
            else:
                fill_px = reported_avg_px
        else:
            fill_px = float(reported_avg_px or prev_avg_px or rec.get("limit_price") or 0.0)

        if effective_filled >= total_qty and total_qty > 0:
            final_status = OrderStatus.FILLED
        elif effective_filled > 0 and new_status not in {OrderStatus.CANCELLED, OrderStatus.EXPIRED}:
            final_status = OrderStatus.PARTIALLY_FILLED
        elif current_status == OrderStatus.CANCEL_PENDING and new_status in {OrderStatus.OPEN, OrderStatus.PENDING, OrderStatus.SUBMITTED}:
            # Keep CANCEL_PENDING while broker still shows order open after cancel request
            final_status = OrderStatus.CANCEL_PENDING
        else:
            final_status = new_status

        # Validate state transition legality (late fills after terminal are explicitly allowed for safety)
        if (
            not is_late_fill_after_terminal
            and final_status != current_status
            and final_status not in _ALLOWED_TRANSITIONS.get(current_status, set())
        ):
            logger.debug(
                "Blocked illegal OMS state transition %s -> %s for %s",
                current_status.value,
                final_status.value,
                rec["client_order_id"],
            )
            return 0, 0.0

        rec["filled_quantity"] = effective_filled
        rec["pending_quantity"] = 0 if final_status.is_terminal else max(0, total_qty - effective_filled)
        if effective_filled > 0:
            if reported_avg_px > 0:
                rec["average_fill_price"] = round(reported_avg_px, 4)
            elif delta_qty > 0 and fill_px > 0:
                cum_val = (prev_filled * prev_avg_px) + (delta_qty * fill_px)
                rec["average_fill_price"] = round(cum_val / float(effective_filled), 4)
        rec["status"] = final_status.value
        if bo.rejection_reason:
            rec["rejection_reason"] = str(bo.rejection_reason)
        rec["updated_at_ist"] = _now_ist()
        self._update_order_db(rec)
        if final_status != current_status or delta_qty > 0:
            ev_type = (
                "LATE_FILL_AFTER_TERMINAL"
                if is_late_fill_after_terminal
                else (
                    "CANCEL_RACE_FILL"
                    if is_cancel_race_fill
                    else ("FILL_DELTA" if delta_qty > 0 else "BROKER_STATUS_UPDATE")
                )
            )
            self._record_order_event(
                client_order_id=rec["client_order_id"],
                broker_order_id=rec["broker_order_id"],
                from_status=current_status.value,
                to_status=final_status.value,
                event_type=ev_type,
                detail=(
                    f"filled +{delta_qty} ({effective_filled}/{total_qty}) @ {fill_px:.4f}"
                    if delta_qty > 0
                    else (bo.rejection_reason or f"status={final_status.value}")
                ),
            )

        if delta_qty > 0:
            if incremental_trade_slices:
                for tr, take_qty in incremental_trade_slices:
                    self._record_fill_db(rec, int(take_qty), float(tr.price), fill_id=tr.fill_id)
            else:
                self._record_fill_db(rec, delta_qty, fill_px)
            self._audit.log(
                event_type=(
                    "OMS_LATE_FILL_DETECTED"
                    if is_late_fill_after_terminal
                    else ("OMS_CANCEL_RACE_FILL" if is_cancel_race_fill else "OMS_ORDER_FILL_DELTA")
                ),
                actor="oms",
                payload={
                    "client_order_id": rec["client_order_id"],
                    "broker_order_id": rec["broker_order_id"],
                    "slice_order_ids": all_slice_ids,
                    "deployment_id": rec["deployment_id"],
                    "symbol": rec["symbol"],
                    "exchange": rec["exchange"],
                    "side": rec["side"],
                    "delta_qty": delta_qty,
                    "filled_total": effective_filled,
                    "order_qty": total_qty,
                    "fill_price": round(fill_px, 4),
                    "from_status": current_status.value,
                    "status": final_status.value,
                    "late_fill_after_terminal": is_late_fill_after_terminal,
                    "cancel_raced_fill": is_cancel_race_fill,
                },
            )
            if is_late_fill_after_terminal:
                logger.warning(
                    "CRITICAL LATE FILL RECOVERED: order=%s was %s locally but broker reported +%d filled (%d/%d @ %.4f); position updated.",
                    rec["client_order_id"],
                    current_status.value,
                    delta_qty,
                    effective_filled,
                    total_qty,
                    fill_px,
                )
            if rec["exec_mode"] != "paper":
                title_prefix = (
                    "LATE FILL RECOVERED"
                    if is_late_fill_after_terminal
                    else ("CANCEL RACED FILL" if is_cancel_race_fill else "FILL")
                )
                self._notifier.notify_event(
                    "FILL",
                    f"{title_prefix}: {rec['side']} {delta_qty}/{total_qty} {rec['exchange']}:{rec['symbol']} @ ₹{fill_px:,.2f}",
                    [f"Status: {final_status.value}", f"Order ID: {rec['broker_order_id']}"],
                )
        return delta_qty, fill_px

    def reconcile_orders(
        self,
        broker: BrokerBase,
        *,
        deployment_id: Optional[str] = None,
        on_fill: Optional[Callable[[Dict[str, Any], int, float], None]] = None,
        late_fill_watch_sec: float = 900.0,
    ) -> Dict[str, Any]:
        """
        Reconcile ALL non-terminal OMS orders (no 250-order cap) plus recently terminal
        non-fully-filled orders (to catch late exchange fills racing cancel/reject) for
        `broker` against the authoritative `broker.get_orders()` & `broker.get_trades()`.

        Slice-aware: groups all broker orders sharing a client tag / `slice_order_ids`
        and sums fills across every child slice rather than last-wins overwrites.
        """
        with self._lock:
            # Query ALL active orders (limit=None removes the silent 250-order truncation)
            active_orders = self.list_orders(deployment_id=deployment_id, active_only=True, limit=None)
            matching_active = [
                rec
                for rec in active_orders
                if rec["broker_id"] == broker.name or broker.name == "paper"
            ]
            # Also watch recently cancelled/rejected/expired orders with unfilled qty for late fills
            recent_terminal_watch = self._list_recent_unfilled_terminal_orders(
                deployment_id=deployment_id,
                broker_id=broker.name,
                watch_window_sec=late_fill_watch_sec,
            )
        if not matching_active and not recent_terminal_watch:
            return {
                "ok": True,
                "checked": 0,
                "active_checked": 0,
                "terminal_watched": 0,
                "reconciled": 0,
                "reconciled_count": 0,
                "recovered": 0,
                "recovered_count": 0,
                "fills_applied": [],
                "late_fills_recovered": [],
                "stale_unmatched": [],
                "manual_intervention_required": [],
                "skipped_idle": True,
            }

        # Fetch broker orders/trades OUTSIDE self._lock (I-01)
        broker_orders = list(broker.get_orders() or [])
        try:
            broker_trades = list(broker.get_trades() or [])
        except Exception:
            broker_trades = []

        with self._lock:

            trades_by_oid: Dict[str, List[ExecutionFill]] = {}
            for tr in broker_trades:
                if tr.order_id:
                    trades_by_oid.setdefault(str(tr.order_id), []).append(tr)

            by_oid: Dict[str, BrokerOrder] = {}
            # Slice-aware grouping: keep ALL broker orders per client_order_id / tag (NOT last-wins!)
            by_client: Dict[str, List[BrokerOrder]] = {}
            for o in broker_orders:
                for sid in (getattr(o, "all_order_ids", None) or [o.order_id]):
                    sid_s = str(sid or "").strip()
                    if sid_s:
                        by_oid[sid_s] = o
                cid = str(getattr(o.request, "client_order_id", "") or "").strip()
                tag = str(getattr(o.request, "tag", "") or "").strip()
                raw_tag = str((getattr(o, "raw", None) or {}).get("tag") or "").strip()
                for key in {k for k in (cid, tag, raw_tag) if k}:
                    by_client.setdefault(key, []).append(o)

            now_dt = datetime.now(tz=IST_TZ)
            reconciled_count = 0
            recovered_count = 0
            fills_applied: List[Dict[str, Any]] = []
            late_fills_recovered: List[Dict[str, Any]] = []
            stale_unmatched: List[Dict[str, Any]] = []
            manual_intervention_required: List[Dict[str, Any]] = []

            active_cids = {str(r["client_order_id"]) for r in matching_active}
            combined_records: List[Dict[str, Any]] = list(matching_active) + [
                r for r in recent_terminal_watch if str(r["client_order_id"]) not in active_cids
            ]

            for rec in combined_records:
                if rec["broker_id"] != broker.name and broker.name != "paper":
                    continue
                is_active_rec = str(rec["client_order_id"]) in active_cids
                meta = _parse_meta(rec)
                broker_tag = str(meta.get("broker_tag") or make_broker_tag(rec["client_order_id"], max_len=20))
                was_uncertain = bool(meta.get("uncertain")) or not str(rec.get("broker_order_id") or "").strip()

                # Collect ALL matching broker slices (by every known slice ID + client ID + broker tag)
                matched_slices: List[BrokerOrder] = []
                seen_slice_keys: Set[str] = set()

                def _add_slice(cand: Optional[BrokerOrder]) -> None:
                    if cand is None:
                        return
                    k = str(cand.order_id or id(cand))
                    if k not in seen_slice_keys:
                        seen_slice_keys.add(k)
                        matched_slices.append(cand)

                for known_oid in self._slice_ids_for_record(rec):
                    _add_slice(by_oid.get(known_oid))
                for cand in by_client.get(rec["client_order_id"], []):
                    _add_slice(cand)
                if broker_tag:
                    for cand in by_client.get(broker_tag, []):
                        _add_slice(cand)

                if not matched_slices and is_active_rec and was_uncertain and broker_tag:
                    try:
                        found = broker.find_order_by_tag(broker_tag)
                        _add_slice(found)
                    except Exception:
                        pass

                if not matched_slices:
                    if not is_active_rec:
                        continue
                    # Detect stale unmatched SUBMITTED orders & escalate past manual_intervention_sec
                    created_dt = _parse_iso_ist(str(rec.get("created_at_ist") or ""))
                    age_sec = (now_dt - created_dt).total_seconds() if created_dt is not None else 0.0
                    if age_sec >= self._stale_unmatched_sec:
                        needs_manual = age_sec >= self._manual_intervention_sec
                        stale_info = {
                            "client_order_id": rec["client_order_id"],
                            "broker_tag": broker_tag,
                            "symbol": rec["symbol"],
                            "side": rec["side"],
                            "status": rec["status"],
                            "age_sec": round(age_sec, 1),
                            "needs_manual_intervention": needs_manual,
                        }
                        stale_unmatched.append(stale_info)
                        if needs_manual:
                            manual_intervention_required.append(stale_info)
                        meta_dirty = False
                        if not meta.get("stale_alerted"):
                            meta["stale_alerted"] = True
                            meta_dirty = True
                            self._audit.log(
                                event_type="OMS_ORDER_STALE_UNMATCHED",
                                actor="oms",
                                payload=stale_info,
                            )
                            self._record_order_event(
                                client_order_id=rec["client_order_id"],
                                from_status=rec["status"],
                                to_status=rec["status"],
                                event_type="STALE_UNMATCHED",
                                detail=f"Unmatched for {int(age_sec)}s (tag={broker_tag})",
                            )
                        if needs_manual and not meta.get("needs_manual_intervention"):
                            meta["needs_manual_intervention"] = True
                            meta["escalated_at_ist"] = _now_ist()
                            meta_dirty = True
                            self._audit.log(
                                event_type="OMS_MANUAL_INTERVENTION_REQUIRED",
                                actor="oms",
                                payload=stale_info,
                            )
                            self._record_order_event(
                                client_order_id=rec["client_order_id"],
                                from_status=rec["status"],
                                to_status=rec["status"],
                                event_type="MANUAL_INTERVENTION_REQUIRED",
                                detail=f"Exceeded reconciliation deadline ({int(self._manual_intervention_sec)}s); operator resolution required.",
                            )
                            if rec["exec_mode"] != "paper":
                                try:
                                    self._notifier.notify_event(
                                        "MANUAL_INTERVENTION",
                                        f"ACTION REQUIRED: Unresolved {rec['side']} {rec['symbol']} order ({int(age_sec)}s)",
                                        [
                                            f"Client ID: {rec['client_order_id']} | Tag: {broker_tag}",
                                            "Exceeded OMS reconciliation deadline; verify broker terminal & resolve manually.",
                                        ],
                                    )
                                except Exception:
                                    pass
                        if meta_dirty:
                            rec["metadata_json"] = json.dumps(meta)
                            rec["updated_at_ist"] = _now_ist()
                            self._update_order_db(rec)
                    continue

                if len(matched_slices) == 1:
                    matched_snapshot = matched_slices[0]
                    slice_summaries = None
                else:
                    matched_snapshot, slice_summaries = self._aggregate_slice_snapshots(rec, matched_slices)

                reconciled_count += 1
                if is_active_rec and was_uncertain and matched_snapshot.order_id:
                    recovered_count += 1

                # Collect trades across EVERY slice ID belonging to this order
                all_oid_keys = self._slice_ids_for_record(rec, matched_snapshot)
                combined_trades: List[ExecutionFill] = []
                seen_fill_ids: Set[str] = set()
                for oid_k in all_oid_keys:
                    for tr in trades_by_oid.get(oid_k, []):
                        fid = str(tr.fill_id or id(tr))
                        if fid not in seen_fill_ids:
                            seen_fill_ids.add(fid)
                            combined_trades.append(tr)

                prev_status_before = str(rec.get("status") or "")
                delta_qty, fill_px = self._apply_broker_snapshot_locked(
                    rec,
                    matched_snapshot,
                    order_trades=combined_trades or None,
                    slice_summaries=slice_summaries,
                )
                if delta_qty > 0:
                    fill_info = {
                        "client_order_id": rec["client_order_id"],
                        "broker_order_id": rec["broker_order_id"],
                        "slice_order_ids": all_oid_keys,
                        "deployment_id": rec["deployment_id"],
                        "symbol": rec["symbol"],
                        "side": rec["side"],
                        "delta_qty": delta_qty,
                        "fill_price": fill_px,
                        "status": rec["status"],
                        "late_fill_recovered": not is_active_rec,
                        "from_status": prev_status_before,
                    }
                    fills_applied.append(fill_info)
                    if not is_active_rec:
                        late_fills_recovered.append(fill_info)
                    if on_fill is not None:
                        on_fill(rec, delta_qty, fill_px)

            return {
                "ok": len(manual_intervention_required) == 0,
                "order_recovery_error": (
                    f"{len(manual_intervention_required)} order(s) require manual intervention."
                    if manual_intervention_required
                    else ""
                ),
                "broker": broker.name,
                "checked": len(matching_active) + len(recent_terminal_watch),
                "active_checked": len(matching_active),
                "terminal_watched": len(recent_terminal_watch),
                "reconciled": reconciled_count,
                "reconciled_count": reconciled_count,
                "recovered": recovered_count,
                "recovered_count": recovered_count,
                "fills_applied": fills_applied,
                "late_fills_recovered": late_fills_recovered,
                "stale_unmatched": stale_unmatched,
                "manual_intervention_required": manual_intervention_required,
                "reconciled_at_ist": _now_ist(),
            }


from core.container import lazy_singleton as _lazy_singleton

oms_manager = _lazy_singleton("oms_manager", OrderManagementSystem)

__all__ = ["OrderManagementSystem", "PaperExecutionAdapter", "oms_manager"]
