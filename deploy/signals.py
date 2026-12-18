"""
deploy/signals.py
=================
Live strategy construction, contract & quantity sizing, tick-to-candle merging,
candle-close indicator evaluation, and intraday square-off checks (`SignalEngine`).
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from backtest.base import BacktestStrategy
from backtest.risk_rules import (
    compute_step_trailing_stop,
    extract_bar_hhmm_ist,
    format_step_stop_reason,
    is_intraday_timeframe,
    parse_hhmm,
    resolve_effective_entry_side,
)
from broker.base import InstrumentContract
from charges.calculator import ChargesConfig, charges_engine, infer_segment_and_holding
from config import IST_TZ
from core.historical import normalize_timeframe
from deploy.helpers import (
    _deterministic_client_order_id,
    _evaluate_quote_freshness,
    _now_ist,
)
from indicators.toolkit import (
    CANONICAL_INDICATOR_BACKEND,
    IndicatorToolkit,
    make_historical_benchmark_resolver,
)
from rules.engine import compile_visual_strategy, visual_rule_store
from screener.live_engine import merge_live_tick_into_candles

logger = logging.getLogger(__name__)


class SignalEngine:
    """Signal evaluation, candle merging, and tick-processing collaborator."""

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

    def _charges_cfg_for(self, spec: Dict[str, Any], *, symbol: Optional[str] = None) -> ChargesConfig:
        eff_sym = symbol or ((spec.get("symbols") or [None])[0] if isinstance(spec.get("symbols"), list) else None)
        eff_exch = str(spec.get("exchange") or "NSE")
        eff_tf = str(spec.get("timeframe") or "1day")
        contract_seg = None
        contract_it = None
        if eff_sym and hasattr(self, "_instruments"):
            try:
                c_obj = self._instruments.get_contract(str(eff_sym), exchange=eff_exch)
                contract_seg = getattr(c_obj, "segment", None)
                contract_it = getattr(c_obj, "instrument_type", None)
            except Exception:
                pass
        eff_seg, _ = infer_segment_and_holding(
            eff_tf,
            segment=spec.get("segment"),
            holding_type=spec.get("product"),
            symbol=str(eff_sym) if eff_sym else None,
            exchange=eff_exch,
            instrument_type=contract_it,
            contract_segment=contract_seg,
        )
        ov = dict(spec.get("charges_overrides") or {})
        # Paper/live fills already execute at real LTP / broker fill prices; never inflate trading charges with synthetic slippage.
        ov["slippage_bps"] = 0.0
        return charges_engine.resolve_config(
            profile=str(spec.get("charges_profile") or "zerodha"),
            segment=eff_seg,
            exchange=eff_exch,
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
                broker_keys=dict(contract.broker_keys),
                metadata_verified=contract.metadata_verified,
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
                broker_keys=dict(contract.broker_keys),
                metadata_verified=contract.metadata_verified,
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
        trusted_source: Optional[str] = None,
        feed_healthy: Optional[bool] = None,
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
                trusted_source=trusted_source,
                feed_healthy=feed_healthy,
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
            dep_bench_cache: Dict[Tuple[str, str], List[Dict[str, Any]]] = rt.setdefault("bench_cache", {})
            dep_hist = getattr(self, "_hist", None)

            def _make_dep_bench_resolver(bar_series: List[Dict[str, Any]]):
                if not bar_series:
                    return None
                first_d = str(bar_series[0].get("trade_date") or str(bar_series[0].get("ts_ist", ""))[:10])[:10] or None
                last_d = str(bar_series[-1].get("trade_date") or str(bar_series[-1].get("ts_ist", ""))[:10])[:10] or None
                cache_marker = str(bar_series[-1].get("ts_ist") or last_d or "")
                if rt.get("bench_cache_bar_ts") != cache_marker:
                    dep_bench_cache.clear()
                    rt["bench_cache_bar_ts"] = cache_marker
                return make_historical_benchmark_resolver(
                    dep_hist,
                    timeframe=tf,
                    from_date=first_d,
                    to_date=last_d,
                    exchange=str(rt.get("exchange") or spec.get("exchange") or "NSE"),
                    provider=spec.get("provider"),
                    shared_cache=dep_bench_cache,
                )

            if eval_mode == "completed_bar":
                # Evaluate strategy ONLY when a new completed candle closes (matches backtest semantics
                # and caches indicators between candle closes on MacBook Air M2).
                if len(new_base) >= 5:
                    latest_closed_ts = str(new_base[-1].get("ts_ist") or "")
                    if latest_closed_ts and latest_closed_ts != last_eval_bar_ts:
                        try:
                            tk = IndicatorToolkit(
                                new_base,
                                backend=dep_backend,
                                strict_opt_in=True,
                                benchmark_resolver=_make_dep_bench_resolver(new_base),
                            )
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
                        tk = IndicatorToolkit(
                            combined,
                            backend=dep_backend,
                            strict_opt_in=True,
                            benchmark_resolver=_make_dep_bench_resolver(combined),
                        )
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
                    try:
                        self._persist_deployment_locked(rt)
                    except (sqlite3.Error, OSError) as db_exc:
                        has_trade_event = any(isinstance(a, dict) and a.get("kind") == "trade" for a in actions_taken)
                        if has_trade_event:
                            raise
                        rt["last_error"] = str(db_exc)
                        logger.error(
                            "Failed persisting non-trade deployment state for %s: %s",
                            deployment_id,
                            db_exc,
                        )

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

