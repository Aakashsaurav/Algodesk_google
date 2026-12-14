"""
web/services/market_data.py
===========================
Instrument master search/F&O/sync, historical OHLCV download/records/catalog/export,
live quote feeds/depth/WS subscriptions, corporate actions, universe snapshots,
and SQLite backup/restore operations.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from broker.registry import BrokerRegistry, resolve_default_data_provider
from config import config
from core.api_usage import api_usage_tracker
from core.audit import audit_trail
from core.corporate_actions import corporate_action_scheduler
from core.feed_manager import feed_manager
from core.instruments import instrument_index
from core.preflight import kill_switch_controller
from screener.universes import universe_resolver

logger = logging.getLogger(__name__)


def _ws():
    import web.service as _mod

    return _mod



class MarketDataServiceMixin:
    """Market data, instrument master, live feeds, depth, quality, and backups."""

    def instrument_stats(self) -> Dict[str, Any]:
        return instrument_index.stats()

    def search_instruments(
        self,
        query: str = "",
        broker_id: Optional[str] = None,
        exchange: Optional[str] = None,
        instrument_type: Optional[str] = None,
        expiry: Optional[str] = None,
        strike: Optional[float] = None,
        limit: int = 25,
    ) -> Dict[str, Any]:
        results = instrument_index.search(
            query=query,
            broker_id=broker_id,
            exchange=exchange,
            instrument_type=instrument_type,
            expiry=expiry,
            strike=strike,
            limit=limit,
        )
        return {"ok": True, "count": len(results), "results": results, "stats": instrument_index.stats()}

    def list_fno_contracts(
        self,
        underlying: str = "",
        exchange: str = "NFO",
        contract_type: str = "FO",
        expiry: Optional[str] = None,
        strike: Optional[float] = None,
        broker_id: Optional[str] = None,
        limit: int = 40,
    ) -> Dict[str, Any]:
        res = instrument_index.list_fno_contracts(
            underlying=underlying,
            exchange=exchange,
            contract_type=contract_type,
            expiry=expiry,
            strike=strike,
            broker_id=broker_id,
            limit=limit,
        )
        res["stats"] = instrument_index.stats()
        return res

    def sync_instruments(self, broker_id: str) -> Dict[str, Any]:
        bid = (broker_id or "upstox").strip().lower()
        if bid == "upstox":
            res = instrument_index.sync_upstox_master()
        elif bid == "zerodha":
            res = instrument_index.sync_zerodha_master()
        else:
            raise ValueError(f"Instrument master sync is supported for 'upstox' or 'zerodha', not '{broker_id}'.")
        res["stats"] = instrument_index.stats()
        return res

    def download_historical(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        provider: Optional[str] = None,
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        selected_provider = resolve_default_data_provider(provider, selection_store=self._store)
        return _ws().historical_data_manager.download(
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            from_date=from_date,
            to_date=to_date,
            provider=selected_provider,
            instrument_type=instrument_type,
            instrument_key=instrument_key,
        )

    def get_historical_records(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        view: str = "snapshot",
        limit: Optional[int] = None,
        offset: int = 0,
        tail: bool = False,
    ) -> Dict[str, Any]:
        return _ws().historical_data_manager.get_records(
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            from_date=from_date,
            to_date=to_date,
            view=view,
            limit=limit,
            offset=offset,
            tail=tail,
        )

    def list_historical_catalog(self) -> Dict[str, Any]:
        return {"ok": True, "datasets": _ws().historical_data_manager.list_catalog()}

    def export_historical_csv(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
    ) -> str:
        return _ws().historical_data_manager.export_csv(
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            from_date=from_date,
            to_date=to_date,
        )

    # ── Phase 4: Hot-Standby Feed Failover, Preflight & SEBI Kill Switch ─

    def get_live_status(self, audit_limit: int = 20) -> Dict[str, Any]:
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        return {
            "ok": True,
            "selections": sel,
            "feeds": feed_manager.status(),
            "kill_switch": kill_switch_controller.status(),
            "audit_verify": audit_trail.verify_chain(),
            "audit_events": audit_trail.list_events(limit=audit_limit),
        }

    def poll_live_feeds(self, symbols: Optional[List[str]] = None) -> Dict[str, Any]:
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        res = feed_manager.poll_ticks(symbols=symbols)
        return {
            **res,
            "audit_verify": audit_trail.verify_chain(),
            "audit_events": audit_trail.list_events(limit=20),
        }

    def trigger_feed_failover(self, reason: Optional[str] = None) -> Dict[str, Any]:
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        clean_reason = (reason or "").strip() or "Operator failover drill / primary drop"
        res = feed_manager.trigger_failover(reason=clean_reason)
        return {
            **res,
            "audit_verify": audit_trail.verify_chain(),
            "audit_events": audit_trail.list_events(limit=20),
        }

    def recover_primary_feed(self) -> Dict[str, Any]:
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        res = feed_manager.recover_primary()
        return {
            **res,
            "audit_verify": audit_trail.verify_chain(),
            "audit_events": audit_trail.list_events(limit=20),
        }

    def get_subscriptions(self) -> Dict[str, Any]:
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        status = feed_manager.status()
        return {
            "ok": True,
            "subscriptions": status["subscriptions"],
            "feeds": status,
        }

    def subscribe_asset(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        return feed_manager.subscribe(
            symbol=symbol,
            exchange=exchange,
            instrument_type=instrument_type or "",
            instrument_key=instrument_key or "",
        )

    def unsubscribe_asset(self, *, symbol: str, exchange: Optional[str] = None) -> Dict[str, Any]:
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        return feed_manager.unsubscribe(symbol=symbol, exchange=exchange)

    def register_live_listener(self):
        sel = self._store.load()
        feed_manager.sync_primary(sel.get("data_connection", "upstox"))
        return feed_manager.register_listener()

    def unregister_live_listener(self, listener_queue) -> None:
        feed_manager.unregister_listener(listener_queue)


    def get_outbound_api_usage(self) -> Dict[str, Any]:
        return api_usage_tracker.get_snapshot()

    def get_asset_data_history(
        self,
        *,
        symbol: Optional[str] = None,
        exchange: Optional[str] = None,
        timeframe: Optional[str] = None,
    ) -> Dict[str, Any]:
        return {
            "ok": True,
            "storage": _ws().historical_data_manager.storage_info(),
            "history": _ws().historical_data_manager.list_asset_history(
                symbol=symbol,
                exchange=exchange,
                timeframe=timeframe,
            ),
        }


    def get_market_depth(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        levels: int = 5,
        broker_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_sym = (symbol or "").strip().upper()
        if not clean_sym:
            raise ValueError("symbol is required.")
        sel = self._store.load()
        eff_broker = (broker_id or sel.get("data_connection") or sel.get("trading_broker") or "upstox").strip().lower()
        return feed_manager.get_market_depth(
            clean_sym,
            exchange=exchange,
            levels=int(levels or 5),
            broker_id=eff_broker,
        )

    def set_market_depth_mode(
        self,
        *,
        levels: int = 5,
        broker_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        sel = self._store.load()
        eff_broker = (broker_id or sel.get("data_connection") or "upstox").strip().lower()
        return feed_manager.set_depth_levels(int(levels or 5), broker_id=eff_broker)

    def get_data_quality(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        provider: Optional[str] = None,
        adjustment_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        return _ws().historical_data_manager.get_data_quality(
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            from_date=from_date,
            to_date=to_date,
            provider=provider,
            adjustment_mode=adjustment_mode,
        )

    def get_corporate_actions(
        self,
        *,
        symbol: Optional[str] = None,
        exchange: str = "NSE",
    ) -> Dict[str, Any]:
        clean_exch = (exchange or "NSE").strip().upper()
        if symbol and symbol.strip():
            clean_sym = symbol.strip().upper()
            actions = _ws().historical_data_manager.list_corporate_actions(clean_sym, clean_exch)
            sync_status = _ws().historical_data_manager.get_corporate_action_sync_status(clean_sym, clean_exch)
            return {
                "ok": True,
                "symbol": clean_sym,
                "exchange": clean_exch,
                "actions": actions,
                "count": len(actions),
                "sync_status": sync_status,
                "scheduler": corporate_action_scheduler.status(),
            }
        return {
            "ok": True,
            "exchange": clean_exch,
            "cached_symbols": _ws().historical_data_manager.list_cached_symbols(exchange=clean_exch),
            "scheduler": corporate_action_scheduler.status(),
        }

    def sync_corporate_actions(
        self,
        *,
        symbol: Optional[str] = None,
        symbols: Optional[List[str]] = None,
        exchange: str = "NSE",
        force: bool = True,
    ) -> Dict[str, Any]:
        clean_exch = (exchange or "NSE").strip().upper()
        if symbol and symbol.strip() and not symbols:
            res = _ws().historical_data_manager.sync_corporate_actions_detailed(
                symbol.strip().upper(),
                clean_exch,
                force=bool(force),
            )
            return {
                **res,
                "actions": _ws().historical_data_manager.list_corporate_actions(symbol.strip().upper(), clean_exch),
                "scheduler": corporate_action_scheduler.status(),
            }
        return {
            **corporate_action_scheduler.sync_now(
                hist_manager=_ws().historical_data_manager,
                symbols=symbols,
                exchange=clean_exch,
                force=bool(force),
            ),
            "scheduler": corporate_action_scheduler.status(),
        }

    def record_corporate_action(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        ex_date: str,
        action_type: str,
        ratio: Optional[float] = None,
        adjustment_factor: Optional[float] = None,
        dividend_amount: float = 0.0,
        purpose: str = "",
        source: str = "manual",
    ) -> Dict[str, Any]:
        eff_ratio = float(ratio) if ratio is not None else 1.0
        if ratio is None and adjustment_factor is not None:
            af = float(adjustment_factor)
            if af <= 0:
                raise ValueError("adjustment_factor must be > 0.")
            eff_ratio = round(1.0 / af, 6)
        res = _ws().historical_data_manager.record_corporate_action(
            symbol=symbol,
            exchange=exchange,
            ex_date=ex_date,
            action_type=action_type,
            ratio=eff_ratio,
            adjustment_factor=adjustment_factor,
            dividend_amount=float(dividend_amount or 0.0),
            purpose=purpose or "",
            source=source or "manual",
            invalidate_cache=True,
        )
        return {
            **res,
            "actions": _ws().historical_data_manager.list_corporate_actions(symbol, exchange),
        }

    def list_universe_snapshots(self, universe_id: Optional[str] = None) -> Dict[str, Any]:
        return {
            "ok": True,
            "snapshots": universe_resolver.list_universe_snapshots(universe_id=universe_id),
        }

    def save_universe_snapshot(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        syms = payload.get("symbols") or []
        if isinstance(syms, str):
            syms = [s.strip() for s in syms.replace("\n", ",").split(",") if s.strip()]
        delisted = payload.get("delisted_symbols") or []
        if isinstance(delisted, str):
            delisted = [s.strip() for s in delisted.replace("\n", ",").split(",") if s.strip()]
        return universe_resolver.save_universe_snapshot(
            universe_id=str(payload.get("universe_id") or ""),
            effective_date=str(payload.get("effective_date") or ""),
            symbols=list(syms),
            delisted_symbols=list(delisted),
            source=str(payload.get("source") or "manual"),
            notes=str(payload.get("notes") or ""),
        )

    def sync_universe_history(self, indices: Optional[List[str]] = None) -> Dict[str, Any]:
        return universe_resolver.sync_historical_snapshots_from_niftyhistory(indices=indices)

    def create_db_backup(self, *, label: str = "", include: Optional[List[str]] = None) -> Dict[str, Any]:
        from core.backup import backup_manager

        return backup_manager.create_backup(label=label, include=include)

    def list_db_backups(self) -> Dict[str, Any]:
        from core.backup import backup_manager

        return {"ok": True, "backups": backup_manager.list_backups()}

    def restore_db_backup(self, *, snapshot_id: str, targets: Optional[List[str]] = None) -> Dict[str, Any]:
        from core.backup import backup_manager

        return backup_manager.restore_backup(snapshot_id=snapshot_id, targets=targets)


