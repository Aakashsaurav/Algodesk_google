"""
backtest/engine.py
==================
Single-pass O(N) backtester loading hot-reloaded `.py` strategies from
`StrategyRegistry`, powered by Hybrid Parquet/SQLite OHLCV storage and IndicatorToolkit.

Execution realism:
- Signals evaluated at the close of bar `i` execute on the NEXT bar `i + 1` at
  `bar[i + 1]["open"]` (zero look-ahead bias).
- Strategy-signal exits (`STRATEGY_EXIT`) strictly enforce `exit_bar_idx > entry_bar_idx`.
- Protective intrabar SL / TSL / TP / MIS EOD square-off also evaluate on the
  entry bar after the open-price fill using conservative stop-before-target order.
- Supports both LONG (`side="BUY"`) and SHORT (`side="SELL"`), intraday session
  time windows (`start_time` / `end_time`), and `MIS` end-of-day square-off.
- Optionally collects complete-period OHLCV + symbol + strategy indicator values
  for CSV export.
"""

from __future__ import annotations

import math
import threading
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from backtest.base import BacktestStrategy
from backtest.registry import StrategyRegistry, strategy_registry
from backtest.risk_rules import (
    compute_step_trailing_stop,
    format_step_stop_reason,
    initial_stop_price,
    is_at_or_after_squareoff,
    is_intraday_timeframe,
    parse_hhmm,
    resolve_effective_entry_side,
    round_fill_price,
    round_stop_price,
    round_target_price,
)
from charges.calculator import (
    ChargeBreakdown,
    SEGMENT_LABELS,
    charges_engine,
    infer_segment_and_holding,
)
from config import IST_TZ, config
from core.calendar import session_minutes
from core.historical import (
    HistoricalDataManager,
    UnadjustedCorporateActionError,
    build_data_adjustment_summary,
    default_adjustment_mode,
    enforce_corporate_action_guard,
    historical_data_manager,
    normalize_timeframe,
    parse_timeframe,
    resolve_base_timeframe,
)
from core.jobs import JobCancelledError
from execution.simulator import (
    compute_stop_fill_price,
    resolve_execution_settings,
)
from indicators.toolkit import (
    CANONICAL_INDICATOR_BACKEND,
    MIN_RECURSIVE_WARMUP_MULTIPLIER,
    IndicatorToolkit,
    available_backends,
    build_indicator_backend_manifest,
    make_historical_benchmark_resolver,
    resolve_indicator_backend,
)
from backtest.metrics import (
    MIN_CAGR_CALENDAR_DAYS,
    MIN_SHARPE_TRADES,
    MIN_SHARPE_TRADING_DAYS,
    compute_canonical_backtest_metrics,
    compute_daily_weekday_summary,
    compute_drawdown_stats,
    compute_monthly_returns,
    compute_sharpe_metrics,
    compute_trade_summary_stats,
    downsample_curve_preserving_extrema,
)


# Canonical metrics helpers live in `backtest/metrics.py` and are re-exported above.


def format_bar_timestamp(bar: Dict[str, Any], timeframe: str) -> str:
    """Format candle timestamp preserving HH:MM for intraday timeframes."""
    tf = (timeframe or "1day").strip().lower()
    ts_raw = str(bar.get("ts_ist") or "").strip()
    td_raw = str(bar.get("trade_date") or "").strip()
    if tf in {"1day", "1week", "1month"}:
        return (td_raw or ts_raw)[:10]
    if "T" in ts_raw:
        return ts_raw[:16].replace("T", " ")
    if len(ts_raw) >= 16:
        return ts_raw[:16]
    return (td_raw or ts_raw)[:10]


def extract_hhmm(bar: Dict[str, Any]) -> Optional[str]:
    ts_raw = str(bar.get("ts_ist") or "").strip()
    if "T" in ts_raw and len(ts_raw) >= 16:
        return ts_raw[11:16]
    if " " in ts_raw and len(ts_raw) >= 16:
        return ts_raw[11:16]
    return None


def within_time_window(bar: Dict[str, Any], start_time: Optional[str], end_time: Optional[str], timeframe: str) -> bool:
    if (timeframe or "1day").strip().lower() in {"1day", "1week", "1month"}:
        return True
    if not start_time and not end_time:
        return True
    hhmm = extract_hhmm(bar)
    if not hhmm:
        return True
    if start_time and hhmm < start_time:
        return False
    if end_time and hhmm > end_time:
        return False
    return True


DEFAULT_WARMUP_PRELOAD_FLOOR_BARS = 70


def compute_warmup_preload_from_date(
    start_str: str,
    timeframe: str,
    *,
    required_bars: int = 0,
    params: Optional[Dict[str, Any]] = None,
    rule_def: Optional[Dict[str, Any]] = None,
) -> Tuple[str, int]:
    """
    Compute an earlier calendar `from_date` prior to `start_str` so recursive
    indicators (EMA/RSI/ATR/ADX/Supertrend at 5x max period) and rolling/lookback
    windows (RS, SMA, Donchian, pivots) are fully warmed up BEFORE the requested
    backtest window begins.
    """
    clean_start = str(start_str or "").strip()[:10]
    try:
        start_d = date.fromisoformat(clean_start)
    except Exception:
        return clean_start, 0

    from indicators.toolkit import compute_min_warmup_bars
    from screener.engine import compute_auto_lookback_days

    min_warmup = compute_min_warmup_bars(
        params=params,
        rule_def=rule_def,
        required_bars=int(required_bars or 0),
    )
    generic_period_warmup = 0
    if isinstance(params, dict):
        raw_p = params.get("period")
        if isinstance(raw_p, (int, float)) and not isinstance(raw_p, bool) and 1 < int(raw_p) <= 1000:
            generic_period_warmup = int(raw_p) * MIN_RECURSIVE_WARMUP_MULTIPLIER

    target_bars = max(
        int(required_bars or 0),
        int(min_warmup or 0),
        generic_period_warmup,
        DEFAULT_WARMUP_PRELOAD_FLOOR_BARS,
    )
    buffered_bars = max(target_bars + 15, math.ceil(target_bars * 1.25))
    lookback_days = compute_auto_lookback_days(buffered_bars, timeframe)
    preload_d = start_d - timedelta(days=lookback_days)
    return preload_d.isoformat(), target_bars


def find_eval_start_idx(rows: List[Dict[str, Any]], start_str: str) -> int:
    """Return the first bar index whose `trade_date` is >= `start_str`."""
    target = str(start_str or "").strip()[:10]
    if not target or not rows:
        return 0
    for idx, bar in enumerate(rows):
        b_day = str(bar.get("trade_date") or bar.get("ts_ist") or "")[:10]
        if b_day >= target:
            return idx
    return len(rows)


def rebase_sr_zone_spans(
    spans: List[Dict[str, Any]],
    eval_start_idx: int,
    *,
    eval_first_ts: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Shift S&R zone span indices by `-eval_start_idx` so chart overlays align with the evaluation window."""
    if not spans or eval_start_idx <= 0:
        return list(spans or [])
    rebased: List[Dict[str, Any]] = []
    for sp in spans:
        if not isinstance(sp, dict):
            continue
        end_i = int(sp.get("end_bar_index", -1))
        if end_i < eval_start_idx:
            continue
        start_i = int(sp.get("start_bar_index", 0))
        cp = dict(sp)
        cp["start_bar_index"] = max(0, start_i - eval_start_idx)
        cp["end_bar_index"] = max(0, end_i - eval_start_idx)
        if start_i < eval_start_idx and eval_first_ts:
            cp["start_ts"] = eval_first_ts
        rebased.append(cp)
    return rebased


def _indicator_series_equal(
    a: List[Optional[float]],
    b: List[Optional[float]],
    tol: float = 1e-9,
) -> bool:
    """Return True when two same-length indicator series have identical non-None numeric values."""
    if a is b:
        return True
    if len(a) != len(b):
        return False
    has_numeric = False
    for va, vb in zip(a, b):
        if va is None and vb is None:
            continue
        if va is None or vb is None:
            return False
        try:
            fa = float(va)
            fb = float(vb)
        except (TypeError, ValueError):
            return False
        if math.isnan(fa) and math.isnan(fb):
            continue
        if abs(fa - fb) > tol:
            return False
        has_numeric = True
    return has_numeric


def collect_strategy_indicators(
    strat_inst: Any,
    tk: IndicatorToolkit,
    n_bars: int,
) -> Dict[str, List[Optional[float]]]:
    """Merge strategy-declared indicator series with IndicatorToolkit recorded series (deduplicating identical series)."""
    merged: Dict[str, List[Optional[float]]] = {}
    if hasattr(strat_inst, "get_indicator_series"):
        try:
            custom = strat_inst.get_indicator_series() or {}
            for k, v in custom.items():
                if isinstance(v, list) and len(v) == n_bars:
                    if not any(_indicator_series_equal(v, existing) for existing in merged.values()):
                        merged[str(k)] = v
        except Exception:
            pass
    for k, v in tk.get_recorded_series().items():
        if k not in merged and isinstance(v, list) and len(v) == n_bars:
            if not any(_indicator_series_equal(v, existing) for existing in merged.values()):
                merged[str(k)] = v
    return merged


class BacktestEngine:
    """Single-pass O(N) backtester with next-bar open fills, slippage, fees, SL/TP, and equity curve."""

    def __init__(
        self,
        hist_manager: Optional[HistoricalDataManager] = None,
        registry: Optional[StrategyRegistry] = None,
    ) -> None:
        self._hist = hist_manager or historical_data_manager
        self._registry = registry or strategy_registry

    def _load_candles(
        self,
        *,
        symbol: str,
        exchange: str,
        timeframe: str,
        from_date: str,
        to_date: str,
        provider: str,
        fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
        adjustment_mode: Optional[str] = None,
    ):
        eff_adj = (
            adjustment_mode
            if adjustment_mode is not None
            else default_adjustment_mode(symbol, exchange, timeframe, instrument_type=instrument_type)
        )
        dl_kwargs: Dict[str, Any] = {
            "symbol": symbol,
            "exchange": exchange,
            "timeframe": timeframe,
            "from_date": from_date,
            "to_date": to_date,
            "provider": provider,
            "instrument_type": instrument_type,
            "instrument_key": instrument_key,
            "fetcher": fetcher,
            "adjustment_mode": eff_adj,
        }
        dl_meta = self._hist.download(**dl_kwargs)
        resolved_adj = str(dl_meta.get("adjustment_mode") or eff_adj)
        rec_kwargs: Dict[str, Any] = {
            "symbol": dl_meta["symbol"],
            "exchange": dl_meta["exchange"],
            "timeframe": dl_meta["timeframe"],
            "from_date": from_date,
            "to_date": to_date,
            "view": "full",
            "provider": dl_meta.get("provider") or provider,
            "adjustment_mode": resolved_adj,
        }
        records = self._hist.get_records(**rec_kwargs)
        dl_meta["adjustment_mode"] = str(records.get("adjustment_mode") or resolved_adj)
        return records.get("rows", []), dl_meta

    def _load_candles_with_warmup(
        self,
        *,
        symbol: str,
        exchange: str,
        timeframe: str,
        from_date: str,
        to_date: str,
        preload_from_date: Optional[str],
        provider: str,
        fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
        adjustment_mode: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], int, Dict[str, Any], str, Optional[str]]:
        """
        Load candles for `[from_date, to_date]` and, when `preload_from_date < from_date`,
        separately download ONLY the pre-window prefix `[preload_from_date, from_date - 1d]`
        so existing bars in `[from_date, to_date]` are never overwritten or re-fetched,
        then read the unified adjusted series `[preload_from_date, to_date]`.
        """
        eval_rows, dl_meta = self._load_candles(
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            from_date=from_date,
            to_date=to_date,
            provider=provider,
            fetcher=fetcher,
            instrument_type=instrument_type,
            instrument_key=instrument_key,
            adjustment_mode=adjustment_mode,
        )
        if not eval_rows or not preload_from_date or preload_from_date >= from_date:
            return eval_rows, 0, dl_meta, from_date, None

        try:
            prev_day_str = (date.fromisoformat(str(from_date)[:10]) - timedelta(days=1)).isoformat()
        except Exception:
            return eval_rows, 0, dl_meta, from_date, None
        if prev_day_str < preload_from_date:
            return eval_rows, 0, dl_meta, from_date, None

        resolved_adj = str(
            dl_meta.get("adjustment_mode")
            or default_adjustment_mode(symbol, exchange, timeframe, instrument_type=instrument_type)
        )
        try:
            pre_dl_meta = self._hist.download(
                symbol=symbol,
                exchange=exchange,
                timeframe=timeframe,
                from_date=preload_from_date,
                to_date=prev_day_str,
                provider=provider,
                instrument_type=instrument_type,
                instrument_key=instrument_key,
                fetcher=fetcher,
                adjustment_mode=resolved_adj,
            )
            dl_meta = dict(dl_meta)
            dl_meta["api_calls_made"] = int(dl_meta.get("api_calls_made", 0)) + int(
                pre_dl_meta.get("api_calls_made", 0)
            )
            dl_meta["existing_days_skipped"] = int(dl_meta.get("existing_days_skipped", 0)) + int(
                pre_dl_meta.get("existing_days_skipped", 0)
            )
            combined_rec = self._hist.get_records(
                symbol=dl_meta["symbol"],
                exchange=dl_meta["exchange"],
                timeframe=dl_meta["timeframe"],
                from_date=preload_from_date,
                to_date=to_date,
                view="full",
                provider=dl_meta.get("provider") or provider,
                adjustment_mode=resolved_adj,
            )
            all_rows = combined_rec.get("rows", [])
            cand_eval_idx = find_eval_start_idx(all_rows, from_date)
            if len(all_rows) - cand_eval_idx >= max(15, len(eval_rows) // 2):
                eff_from = preload_from_date if cand_eval_idx > 0 else from_date
                return all_rows, cand_eval_idx, dl_meta, eff_from, None
        except JobCancelledError:
            raise
        except Exception as preload_exc:
            note = f"Warm-up pre-load before {from_date} fell back to requested range ({preload_exc})."
            return eval_rows, 0, dl_meta, from_date, note

        return eval_rows, 0, dl_meta, from_date, None

    def _resolve_strategy(
        self,
        strategy: Any,
        rule_def: Optional[Dict[str, Any]] = None,
    ):
        from backtest.base import BacktestStrategy

        if isinstance(strategy, BacktestStrategy):
            return strategy, "python"
        if rule_def is not None:
            from rules.engine import compile_visual_strategy

            return compile_visual_strategy(rule_def), "visual"
        try:
            return self._registry.create(strategy), "python"
        except Exception:
            from rules.engine import compile_visual_strategy, visual_rule_store

            saved = visual_rule_store.get(strategy)
            if saved is None:
                raise
            return compile_visual_strategy(saved), "visual"

    def run(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        strategy: str = "ema_crossover",
        rule_def: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        holding_type: Optional[str] = None,
        side: Optional[str] = None,
        initial_capital: float = 500000.0,
        capital_per_trade: Optional[float] = None,
        max_position_pct: Optional[float] = None,
        slippage_bps: Optional[float] = None,
        spread_bps: Optional[float] = None,
        max_volume_participation_pct: Optional[float] = None,
        execution_profile: Optional[str] = None,
        fee_bps: float = 0.0,
        stop_loss_pct: float = 5.0,
        take_profit_pct: float = 12.0,
        trailing_sl_pct: float = 0.0,
        trail_trigger_pct: float = 0.0,
        trail_step_pct: float = 0.0,
        intraday_square_off_time: Optional[str] = None,
        short_intraday_only: bool = True,
        charges_profile: Optional[str] = "zerodha",
        segment: Optional[str] = None,
        charges_overrides: Optional[Dict[str, Any]] = None,
        adjustment_mode: Optional[str] = None,
        provider: Optional[str] = None,
        backend: str = CANONICAL_INDICATOR_BACKEND,
        enforce_min_warmup: bool = True,
        preload_warmup: Optional[bool] = None,
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
        futures_span_margin_pct: float = 15.0,
        futures_exposure_margin_pct: float = 3.5,
        futures_margin_pct: Optional[float] = None,
        roll_rule: str = "none",
        roll_days_before_expiry: int = 2,
        roll_cost_bps: float = 5.0,
        roll_dates: Optional[List[str]] = None,
        collect_export: bool = False,
        fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        progress_cb: Optional[Callable[[int, int, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        resolved_backend, requested_backend, explicit_opt_in = resolve_indicator_backend(
            backend, strict_opt_in=True
        )
        clean_sym = (symbol or "").strip().upper()
        if not clean_sym:
            raise ValueError("symbol is required for backtesting.")
        clean_exch = (exchange or "NSE").strip().upper()
        tf = normalize_timeframe(timeframe)
        base_tf = resolve_base_timeframe(tf)
        is_intraday_tf = is_intraday_timeframe(tf)

        strat_inst, strat_mode = self._resolve_strategy(strategy, rule_def=rule_def)
        if hasattr(strat_inst, "resolve_params_with_warnings"):
            resolved_params, param_warnings = strat_inst.resolve_params_with_warnings(params)
        else:
            resolved_params = strat_inst.resolve_params(params)
            param_warnings = []

        strat_defaults = strat_inst.default_strategy_config() if hasattr(strat_inst, "default_strategy_config") else {}
        eff_side = (
            side
            or (rule_def.get("side") if isinstance(rule_def, dict) else None)
            or strat_defaults.get("side")
            or "BUY"
        ).strip().upper()
        if eff_side == "LONG":
            eff_side = "BUY"
        elif eff_side == "SHORT":
            eff_side = "SELL"
        has_custom_direction = type(strat_inst).signal_direction_at is not BacktestStrategy.signal_direction_at
        eff_segment, eff_holding = infer_segment_and_holding(
            tf,
            segment=segment,
            holding_type=holding_type,
        )
        sq_hhmm = parse_hhmm(intraday_square_off_time) if is_intraday_tf else None
        sq_reason = f"INTRADAY_{sq_hhmm[0]:02d}{sq_hhmm[1]:02d}_OPEN" if sq_hhmm else ""
        mis_eod_squareoff = is_intraday_tf and (eff_holding == "MIS" or sq_hhmm is not None)

        cap = max(1000.0, float(initial_capital or 500000.0))
        eff_cap_per_trade: Optional[float] = (
            max(1000.0, float(capital_per_trade))
            if capital_per_trade not in (None, "") and float(capital_per_trade) > 0
            else None
        )
        eff_max_pos_pct: Optional[float] = (
            max(1.0, min(100.0, float(max_position_pct)))
            if max_position_pct not in (None, "") and float(max_position_pct) > 0
            else None
        )
        eff_profile = (charges_profile if charges_profile is not None else "zerodha")
        ov = dict(charges_overrides or {})
        eff_slip_arg = (
            float(ov["slippage_bps"])
            if "slippage_bps" in ov and ov["slippage_bps"] is not None
            else slippage_bps
        )
        exec_cfg = resolve_execution_settings(
            execution_profile=execution_profile,
            charges_profile=str(eff_profile),
            slippage_bps=eff_slip_arg,
            spread_bps=spread_bps,
            max_volume_participation_pct=max_volume_participation_pct,
            symbol=clean_sym,
            exchange=clean_exch,
            segment=eff_segment,
        )
        eff_spread_bps = exec_cfg.spread_bps
        half_spread_rate = (eff_spread_bps / 2.0) / 10000.0
        vol_cap_pct = exec_cfg.max_volume_participation_pct
        cost_rate = max(0.0, (exec_cfg.slippage_bps + float(fee_bps or 0.0)) / 10000.0)
        sl_pct = max(0.0, float(stop_loss_pct or 0.0))
        tp_pct = max(0.0, float(take_profit_pct or 0.0))
        tsl_pct = max(0.0, float(trailing_sl_pct or 0.0))
        eff_trail_trigger = max(0.0, float(trail_trigger_pct or 0.0))
        eff_trail_step = max(0.0, float(trail_step_pct or 0.0))
        use_step_trail = eff_trail_trigger > 0.0

        use_real_charges = True
        ov["slippage_bps"] = float(exec_cfg.slippage_bps)
        charges_cfg = charges_engine.resolve_config(
            profile=str(eff_profile),
            segment=eff_segment,
            exchange=clean_exch,
            overrides=ov,
        )
        total_charges_acc = ChargeBreakdown()

        today_ist = datetime.now(tz=IST_TZ).date()
        end_str = (to_date or "").strip() or today_ist.isoformat()
        start_str = (from_date or "").strip() or (today_ist - timedelta(days=365)).isoformat()
        from broker.registry import resolve_default_data_provider

        eff_provider = resolve_default_data_provider(provider)

        req_bars = int(strat_inst.required_bars(resolved_params)) if hasattr(strat_inst, "required_bars") else 0
        eff_preload_warmup = bool(enforce_min_warmup) if preload_warmup is None else bool(preload_warmup)
        preload_from_str = start_str
        if eff_preload_warmup:
            cand_preload, _ = compute_warmup_preload_from_date(
                start_str,
                tf,
                required_bars=req_bars,
                params=resolved_params,
                rule_def=rule_def,
            )
            if cand_preload and cand_preload < start_str:
                preload_from_str = cand_preload

        if progress_cb:
            progress_cb(10, 100, f"Loading OHLCV for {clean_sym} via {eff_provider.upper()}...")

        all_rows, eval_start_idx, dl_meta, effective_preload_from, preload_fallback_note = self._load_candles_with_warmup(
            symbol=clean_sym,
            exchange=clean_exch,
            timeframe=tf,
            from_date=start_str,
            to_date=end_str,
            preload_from_date=preload_from_str if preload_from_str < start_str else None,
            provider=eff_provider,
            fetcher=fetcher,
            instrument_type=instrument_type,
            instrument_key=instrument_key,
            adjustment_mode=adjustment_mode,
        )

        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelledError("Backtest cancelled by operator.")

        rows = all_rows[eval_start_idx:]
        if len(rows) < 15:
            raise ValueError(
                f"Need at least 15 bars to run backtest on {dl_meta['symbol']} (found {len(rows)}). "
                "Expand the date range or verify provider connection."
            )

        # Runtime corporate-action guard (N-03 / C-04): evaluate strictly on the
        # user's requested window `rows` so an earlier pre-window event does not
        # spuriously block a post-event backtest.
        resolved_adj_mode = str(dl_meta.get("adjustment_mode") or "split_adjusted")
        corp_actions = (
            self._hist.list_corporate_actions(dl_meta["symbol"], dl_meta["exchange"])
            if hasattr(self._hist, "list_corporate_actions")
            else []
        )
        disc_report = enforce_corporate_action_guard(
            rows,
            corp_actions,
            adjustment_mode=resolved_adj_mode,
            symbol=dl_meta["symbol"],
            exchange=dl_meta["exchange"],
            timeframe=tf,
            instrument_type=instrument_type,
        )
        sync_meta = (
            self._hist.get_corporate_action_sync_status(dl_meta["symbol"], dl_meta["exchange"])
            if hasattr(self._hist, "get_corporate_action_sync_status")
            else None
        )
        data_adjustment = build_data_adjustment_summary(
            rows,
            corp_actions,
            symbol=dl_meta["symbol"],
            exchange=dl_meta["exchange"],
            timeframe=tf,
            provider=eff_provider,
            adjustment_mode=resolved_adj_mode,
            sync_meta=sync_meta,
            discontinuity_report=disc_report,
        )

        if progress_cb:
            progress_cb(
                45,
                100,
                f"Preparing {strat_inst.name} indicators on {len(all_rows)} bars ({eval_start_idx} warm-up + {len(rows)} eval)...",
            )

        warnings: List[str] = list(param_warnings)
        if preload_fallback_note:
            warnings.append(preload_fallback_note)
        if resolved_adj_mode == "raw" and disc_report.get("has_unadjusted_discontinuity"):
            first_d = disc_report["discontinuities"][0]
            warnings.append(
                f"Raw (unadjusted) prices contain a {first_d['return_pct']:+.2f}% single-bar jump on "
                f"{first_d['date']} ({first_d['prev_close']:.2f} → {first_d['close']:.2f}) without corporate-action adjustment."
            )
        if req_bars > 0 and len(all_rows) < req_bars:
            warnings.append(
                f"Insufficient history for {strat_inst.name}: needs {req_bars} bars, only {len(all_rows)} available."
            )

        bench_resolver = make_historical_benchmark_resolver(
            self._hist,
            timeframe=tf,
            from_date=effective_preload_from,
            to_date=end_str,
            exchange=dl_meta["exchange"],
            provider=eff_provider,
            adjustment_mode=resolved_adj_mode,
            fetcher=fetcher,
        )
        tk = IndicatorToolkit(
            all_rows,
            backend=resolved_backend,
            strict_opt_in=True,
            benchmark_resolver=bench_resolver,
        )
        strat_inst.prepare(all_rows, resolved_params, tk)
        warmup_bars_enforced = tk.min_warmup_bars if enforce_min_warmup else 0
        if warmup_bars_enforced > 0 and len(all_rows) <= warmup_bars_enforced:
            warnings.append(
                f"History length ({len(all_rows)} bars) does not exceed minimum recursive indicator warm-up "
                f"({warmup_bars_enforced} bars = {MIN_RECURSIVE_WARMUP_MULTIPLIER}× period {tk.max_recursive_period}); "
                "signals are suppressed during warm-up to match live execution."
            )
        backend_manifest = build_indicator_backend_manifest(
            requested=requested_backend,
            resolved=resolved_backend,
            warmup_bars_enforced=warmup_bars_enforced,
            max_recursive_period=tk.max_recursive_period,
        )
        indicator_series_full = collect_strategy_indicators(strat_inst, tk, len(all_rows)) if collect_export else {}
        indicator_series = {k: v[eval_start_idx:] for k, v in indicator_series_full.items()}
        sr_zone_spans = rebase_sr_zone_spans(
            tk.get_sr_zone_spans() if hasattr(tk, "get_sr_zone_spans") else [],
            eval_start_idx,
            eval_first_ts=str(rows[0].get("ts_ist") or rows[0].get("trade_date") or ""),
        )

        if progress_cb:
            progress_cb(70, 100, f"Simulating {strat_inst.name} (next-bar open fills)...")

        cash = cap
        shares = 0
        pos_is_short = False
        entry_price = 0.0
        entry_date = ""
        entry_bar_idx = -1
        entry_cost = 0.0
        entry_leg_charges = None
        extreme_since_entry = 0.0  # highest for LONG, lowest for SHORT
        active_stop_lvl: Optional[float] = None
        trail_steps_armed: int = -1
        pending_entry_side: Optional[str] = None
        pending_exit = False
        trades: List[Dict[str, Any]] = []
        raw_curve: List[Dict[str, Any]] = []
        raw_curve_gross: List[Dict[str, Any]] = []
        cum_charges_paid = 0.0

        # Resolve instrument contract lot_size, tick_size, expiry & F&O margin (C-12 fail-closed)
        eff_lot_size = 1
        eff_tick_size = float(config.DEFAULT_TICK_SIZE)
        eff_expiry: Optional[str] = None
        is_derivative_req = (
            eff_segment in {"equity_futures", "equity_options"}
            or clean_exch in {"NFO", "BFO", "MCX", "NSE_FO", "BSE_FO", "MCX_FO"}
            or str(instrument_type or "").strip().upper() in {"FUT", "FUTURES", "CE", "PE", "OPT", "OPTIONS"}
            or dl_meta["symbol"].endswith("FUT")
        )
        is_futures_contract = (
            eff_segment == "equity_futures"
            or str(instrument_type or "").strip().upper() in {"FUT", "FUTURES"}
            or dl_meta["symbol"].endswith("FUT")
        )
        _contract_spec = None
        try:
            from core.instruments import instrument_index

            _contract_spec = instrument_index.get_contract(
                dl_meta["symbol"],
                exchange=clean_exch,
                instrument_type=instrument_type,
            )
        except Exception:
            _contract_spec = None

        if _contract_spec is not None:
            eff_lot_size = max(1, int(_contract_spec.effective_lot_size or 1))
            if float(_contract_spec.tick_size or 0.0) > 0:
                eff_tick_size = float(_contract_spec.tick_size)
            if getattr(_contract_spec, "expiry", None):
                eff_expiry = str(_contract_spec.expiry)[:10]
            if str(getattr(_contract_spec, "segment", "") or "").upper() in {"FUT", "NSE_FO", "NFO"} and eff_lot_size > 1:
                is_derivative_req = True
                if str(getattr(_contract_spec, "instrument_type", "") or "").upper().startswith("FUT"):
                    is_futures_contract = True
        elif is_derivative_req:
            raise ValueError(
                f"C-12 fail-closed: Derivative contract '{clean_exch}:{dl_meta['symbol']}' is missing from the local "
                "Instrument Master (lot size unknown). Sync the broker instrument master before backtesting F&O."
            )

        if is_derivative_req and eff_lot_size <= 1:
            raise ValueError(
                f"C-12 fail-closed: Derivative contract '{clean_exch}:{dl_meta['symbol']}' has invalid lot size "
                f"({eff_lot_size} <= 1). Sync the official NSE/NFO instrument master."
            )

        # SPAN + Exposure margin model for futures (separate from notional)
        span_pct = max(0.0, float(futures_span_margin_pct or 0.0))
        exp_pct = max(0.0, float(futures_exposure_margin_pct or 0.0))
        eff_futures_margin_pct = (
            max(1.0, min(100.0, float(futures_margin_pct)))
            if futures_margin_pct is not None and float(futures_margin_pct) > 0
            else max(1.0, min(100.0, span_pct + exp_pct))
        )
        margin_rate = (eff_futures_margin_pct / 100.0) if is_futures_contract else 1.0
        margin_blocked = 0.0

        # Continuous futures roll schedule (explicit roll dates or days before expiry)
        eff_roll_rule = str(roll_rule or "none").strip().lower()
        eff_roll_days = max(0, int(roll_days_before_expiry or 0))
        eff_roll_cost_bps = max(0.0, float(roll_cost_bps or 0.0))
        roll_dates_set = {str(d)[:10] for d in (roll_dates or []) if str(d).strip()}
        if eff_roll_rule == "days_before_expiry" and eff_expiry and not roll_dates_set:
            try:
                exp_d = date.fromisoformat(eff_expiry)
                roll_dates_set.add((exp_d - timedelta(days=eff_roll_days)).isoformat())
            except ValueError:
                pass
        roll_events: List[Dict[str, Any]] = []
        rolled_days: set[str] = set()

        # Per-bar audit trail for OHLCV + Indicators CSV export
        bar_entry_sigs = [0] * len(rows)
        bar_exit_sigs = [0] * len(rows)
        bar_order_action = [""] * len(rows)
        bar_order_price: List[Optional[float]] = [None] * len(rows)
        bar_exit_reason = [""] * len(rows)

        peak_equity = cap
        max_drawdown_pct = 0.0
        daily_returns: List[float] = []
        prev_equity = cap
        gross_pnl_total = 0.0

        def _mark_equity(close_px: float) -> float:
            if shares <= 0:
                return cash
            if is_futures_contract:
                unreal = (entry_price - close_px) * shares if pos_is_short else (close_px - entry_price) * shares
                return cash + margin_blocked + unreal
            if pos_is_short:
                return cash + (shares * entry_price) + ((entry_price - close_px) * shares)
            return cash + (shares * close_px)

        def _open_trade(fill_px_raw: float, bar_ts: str, bar_i: int, open_side: str, bar_vol: int = 0) -> bool:
            nonlocal cash, shares, pos_is_short, entry_price, entry_date, entry_bar_idx, entry_cost
            nonlocal entry_leg_charges, extreme_since_entry, active_stop_lvl, trail_steps_armed
            nonlocal cum_charges_paid, margin_blocked
            if fill_px_raw <= 0 or cash <= 0:
                return False
            short_trade = open_side == "SELL"
            entry_side = "SELL" if short_trade else "BUY"
            # Apply half-spread adversely and align strictly to instrument tick size against the trader
            fill_px_spread = (
                fill_px_raw * (1.0 - half_spread_rate)
                if short_trade
                else fill_px_raw * (1.0 + half_spread_rate)
            )
            fill_px = round_fill_price(fill_px_spread, entry_side, tick_size=eff_tick_size)
            max_vol_qty = (
                max(1, int(bar_vol * (vol_cap_pct / 100.0)))
                if (vol_cap_pct > 0 and bar_vol > 0)
                else 0
            )
            _lot_size = eff_lot_size
            if _lot_size > 1 and max_vol_qty > 0:
                max_vol_qty = (max_vol_qty // _lot_size) * _lot_size

            # Optional per-trade capital cap (C-05: avoids forcing all-in compounding when configured)
            alloc_budget = cash
            if eff_cap_per_trade is not None:
                alloc_budget = min(alloc_budget, eff_cap_per_trade)
            if eff_max_pos_pct is not None:
                alloc_budget = min(alloc_budget, cash * (eff_max_pos_pct / 100.0))

            if use_real_charges and charges_cfg is not None:
                from charges.calculator import charges_engine

                est_rate = (charges_cfg.slippage_bps / 10000.0) + charges_cfg.stt_buy_pct + charges_cfg.stamp_duty_buy_pct + 0.001
                unit_cash_req = fill_px * (margin_rate + est_rate)
                qty = int(max(0.0, alloc_budget - charges_cfg.brokerage_flat_per_order * 1.2) // max(0.05, unit_cash_req))
                if max_vol_qty > 0:
                    qty = min(qty, max_vol_qty)
                if _lot_size > 1:
                    qty = (qty // _lot_size) * _lot_size
                if qty < _lot_size:
                    return False
                leg = charges_engine.calculate_leg(
                    side=entry_side, price=fill_px, quantity=qty, cfg=charges_cfg, include_slippage=True
                )
                req_margin = (qty * fill_px) * margin_rate
                leg_total_cost = leg.total_cost_including_slippage
                total_outlay = req_margin + leg_total_cost
                if total_outlay > cash and qty > _lot_size:
                    qty = int((cash - leg_total_cost) // max(0.05, fill_px * margin_rate))
                    if max_vol_qty > 0:
                        qty = min(qty, max_vol_qty)
                    if _lot_size > 1:
                        qty = (qty // _lot_size) * _lot_size
                    if qty < _lot_size:
                        return False
                    leg = charges_engine.calculate_leg(
                        side=entry_side, price=fill_px, quantity=qty, cfg=charges_cfg, include_slippage=True
                    )
                    req_margin = (qty * fill_px) * margin_rate
                    leg_total_cost = leg.total_cost_including_slippage
                    total_outlay = req_margin + leg_total_cost
                if qty < _lot_size or total_outlay > cash:
                    return False
                shares = qty
                pos_is_short = short_trade
                entry_price = fill_px
                entry_date = bar_ts
                entry_bar_idx = bar_i
                entry_cost = leg_total_cost
                entry_leg_charges = leg
                extreme_since_entry = fill_px
                active_stop_lvl = initial_stop_price(fill_px, short_trade, sl_pct, tick_size=eff_tick_size)
                trail_steps_armed = -1
                margin_blocked = req_margin
                cash -= total_outlay
                cum_charges_paid += leg_total_cost
            else:
                buy_eff = fill_px * (margin_rate + cost_rate)
                qty = int(alloc_budget // max(0.05, buy_eff))
                if max_vol_qty > 0:
                    qty = min(qty, max_vol_qty)
                if _lot_size > 1:
                    qty = (qty // _lot_size) * _lot_size
                if qty < _lot_size:
                    return False
                shares = qty
                pos_is_short = short_trade
                entry_price = fill_px
                entry_date = bar_ts
                entry_bar_idx = bar_i
                gross = shares * fill_px
                req_margin = gross * margin_rate
                entry_cost = gross * cost_rate
                extreme_since_entry = fill_px
                active_stop_lvl = initial_stop_price(fill_px, short_trade, sl_pct, tick_size=eff_tick_size)
                trail_steps_armed = -1
                margin_blocked = req_margin
                cash -= req_margin + entry_cost
                cum_charges_paid += entry_cost
            bar_order_action[bar_i] = entry_side
            bar_order_price[bar_i] = round(fill_px, 4)
            return True

        def _close_trade(
            exit_px_raw: float,
            exit_date_str: str,
            exit_bar_i: int,
            reason: str,
            *,
            pre_slipped: bool = False,
        ) -> None:
            nonlocal cash, shares, pos_is_short, entry_price, entry_date, entry_bar_idx, entry_cost
            nonlocal entry_leg_charges, extreme_since_entry, active_stop_lvl, trail_steps_armed
            nonlocal gross_pnl_total, cum_charges_paid, margin_blocked
            exit_side = "BUY" if pos_is_short else "SELL"
            if pre_slipped:
                exit_px_eff = round_fill_price(exit_px_raw, exit_side, tick_size=eff_tick_size)
            else:
                # Apply half-spread adversely on exit and align strictly to instrument tick size against the trader
                exit_px_spread = (
                    exit_px_raw * (1.0 + half_spread_rate)
                    if pos_is_short
                    else exit_px_raw * (1.0 - half_spread_rate)
                )
                exit_px_eff = round_fill_price(exit_px_spread, exit_side, tick_size=eff_tick_size)
            gross_trade_pnl = (
                (entry_price - exit_px_eff) * shares if pos_is_short else (exit_px_eff - entry_price) * shares
            )
            gross_pnl_total += gross_trade_pnl
            exit_px_raw = exit_px_eff
            if use_real_charges and charges_cfg is not None:
                from charges.calculator import ChargeBreakdown, charges_engine

                exit_leg = charges_engine.calculate_leg(
                    side=exit_side, price=exit_px_raw, quantity=shares, cfg=charges_cfg, include_slippage=True
                )
                exit_total_cost = exit_leg.total_cost_including_slippage
                cum_charges_paid += exit_total_cost
                trade_chg = ChargeBreakdown()
                if entry_leg_charges is not None:
                    trade_chg.add(entry_leg_charges)
                trade_chg.add(exit_leg)
                if total_charges_acc is not None:
                    total_charges_acc.add(trade_chg)
                net_trade_pnl = gross_trade_pnl - trade_chg.total_cost_including_slippage
                if is_futures_contract:
                    proceeds = margin_blocked + gross_trade_pnl - exit_total_cost
                elif pos_is_short:
                    proceeds = (shares * entry_price) + gross_trade_pnl - exit_total_cost
                else:
                    proceeds = (shares * exit_px_raw) - exit_total_cost
                cash += proceeds
                denom = max(1.0, margin_blocked if is_futures_contract else (shares * entry_price))
                ret_pct = (net_trade_pnl / denom) * 100.0
                from execution.simulator import describe_trade_slippage

                entry_slip_val = float(entry_leg_charges.slippage_cost) if entry_leg_charges is not None else 0.0
                exit_slip_val = float(exit_leg.slippage_cost)
                slip_meta = describe_trade_slippage(
                    exec_cfg,
                    entry_slippage_cost=entry_slip_val,
                    exit_slippage_cost=exit_slip_val,
                    exit_reason=reason,
                    pre_slipped=pre_slipped,
                )
                trades.append(
                    {
                        "symbol": dl_meta["symbol"],
                        "side": "SHORT" if pos_is_short else "LONG",
                        "entry_date": entry_date,
                        "exit_date": exit_date_str,
                        "entry_bar_idx": entry_bar_idx,
                        "exit_bar_idx": exit_bar_i,
                        "qty": shares,
                        "entry_price": round(entry_price, 2),
                        "exit_price": round(exit_px_raw, 2),
                        "notional_value": round(shares * entry_price, 2),
                        "margin_blocked": round(margin_blocked, 2),
                        "gross_pnl": round(gross_trade_pnl, 2),
                        "charges": round(trade_chg.statutory_and_brokerage, 2),
                        "slippage_cost": round(trade_chg.slippage_cost, 2),
                        **slip_meta,
                        "pnl": round(net_trade_pnl, 2),
                        "return_pct": round(ret_pct, 2),
                        "exit_reason": reason,
                    }
                )
            else:
                exit_cost = (shares * exit_px_raw) * cost_rate
                cum_charges_paid += exit_cost
                pnl = gross_trade_pnl - entry_cost - exit_cost
                denom = max(1.0, margin_blocked if is_futures_contract else (shares * entry_price))
                ret_pct = (pnl / denom) * 100.0
                cash += margin_blocked + gross_trade_pnl - exit_cost
                trades.append(
                    {
                        "symbol": dl_meta["symbol"],
                        "side": "SHORT" if pos_is_short else "LONG",
                        "entry_date": entry_date,
                        "exit_date": exit_date_str,
                        "entry_bar_idx": entry_bar_idx,
                        "exit_bar_idx": exit_bar_i,
                        "qty": shares,
                        "entry_price": round(entry_price, 2),
                        "exit_price": round(exit_px_raw, 2),
                        "notional_value": round(shares * entry_price, 2),
                        "margin_blocked": round(margin_blocked, 2),
                        "gross_pnl": round(gross_trade_pnl, 2),
                        "charges": round(entry_cost + exit_cost, 2),
                        "slippage_cost": 0.0,
                        "pnl": round(pnl, 2),
                        "return_pct": round(ret_pct, 2),
                        "exit_reason": reason,
                    }
                )
            bar_order_action[exit_bar_i] = exit_side
            bar_order_price[exit_bar_i] = round(exit_px_raw, 4)
            bar_exit_reason[exit_bar_i] = reason
            shares = 0
            pos_is_short = False
            entry_price = 0.0
            entry_date = ""
            entry_bar_idx = -1
            entry_cost = 0.0
            entry_leg_charges = None
            extreme_since_entry = 0.0
            active_stop_lvl = None
            trail_steps_armed = -1
            margin_blocked = 0.0

        n_rows = len(rows)
        for i, bar in enumerate(rows):
            if cancel_event is not None and (i % 50 == 0) and cancel_event.is_set():
                raise JobCancelledError("Backtest cancelled by operator.")
            bar_open = float(bar["open"])
            bar_close = float(bar["close"])
            bar_high = float(bar["high"])
            bar_low = float(bar["low"])
            bar_ts = format_bar_timestamp(bar, tf)
            cur_day = str(bar.get("trade_date") or bar_ts)[:10]
            next_day = str(rows[i + 1].get("trade_date") or format_bar_timestamp(rows[i + 1], tf))[:10] if i + 1 < n_rows else ""
            is_session_last_bar = mis_eod_squareoff and (i == n_rows - 1 or next_day != cur_day)
            at_or_after_sq = bool(sq_hhmm is not None and is_at_or_after_squareoff(bar, intraday_square_off_time, tf))
            in_window = within_time_window(bar, start_time, end_time, tf)

            # 1) Execute pending STRATEGY_EXIT from previous bar at THIS bar's open (strictly i > entry_bar_idx)
            if shares > 0 and pending_exit and i > entry_bar_idx:
                _close_trade(bar_open, bar_ts, i, "STRATEGY_EXIT")
                pending_exit = False
            else:
                pending_exit = False

            # 1b) Intraday configured open-bar square-off (e.g. 15:10 IST open bar)
            if shares > 0 and at_or_after_sq:
                _close_trade(bar_open, bar_ts, i, sq_reason)

            # 2) Execute pending ENTRY from previous bar at THIS bar's open (never on last bar or EOD/square-off bar)
            entered_this_bar = False
            if (
                shares == 0
                and pending_entry_side is not None
                and i < n_rows - 1
                and in_window
                and not is_session_last_bar
                and not at_or_after_sq
                and not (eff_expiry and cur_day >= eff_expiry)
            ):
                bar_vol = int(float(bar.get("volume") or 0))
                entered_this_bar = _open_trade(bar_open, bar_ts, i, pending_entry_side, bar_vol=bar_vol)
            pending_entry_side = None

            # 3) Intrabar SL / Step-Trailing SL / TSL / TP / MIS EOD square-off
            if shares > 0:
                exit_reason = ""
                exit_px = bar_close
                stop_triggered = False
                if not pos_is_short:
                    tp_lvl = round_target_price(entry_price * (1.0 + tp_pct / 100.0), is_short=False, tick_size=eff_tick_size)
                    if use_step_trail:
                        cur_stop = active_stop_lvl
                        if cur_stop is not None and bar_low <= cur_stop:
                            exit_px = compute_stop_fill_price(
                                cur_stop,
                                "SELL",
                                tick_size=eff_tick_size,
                                slippage_bps=exec_cfg.slippage_bps,
                                spread_bps=eff_spread_bps,
                                stop_slippage_multiplier=exec_cfg.stop_slippage_multiplier,
                                min_stop_slippage_bps=exec_cfg.min_stop_slippage_bps,
                                is_intraday=is_intraday_tf,
                                bar_open=bar_open,
                                bar_low=bar_low,
                                bar_high=bar_high,
                                entered_same_bar=entered_this_bar,
                            )
                            stop_triggered = True
                            exit_reason = format_step_stop_reason(trail_steps_armed, sl_pct, eff_trail_step)
                        elif tp_pct > 0 and bar_high >= tp_lvl:
                            exit_px = max(bar_open, tp_lvl) if (not entered_this_bar and bar_open > tp_lvl) else tp_lvl
                            exit_reason = f"TAKE_PROFIT (+{tp_pct:.1f}%)"
                        elif is_session_last_bar:
                            exit_px = bar_close
                            exit_reason = "MIS_EOD_SQUAREOFF"
                        else:
                            if bar_high > extreme_since_entry:
                                extreme_since_entry = bar_high
                            trail_st = compute_step_trailing_stop(
                                entry_price=entry_price,
                                is_short=False,
                                extreme_price=extreme_since_entry,
                                sl_pct=sl_pct,
                                trail_trigger_pct=eff_trail_trigger,
                                trail_step_pct=eff_trail_step,
                                prev_active_stop=active_stop_lvl,
                                prev_trail_steps=trail_steps_armed,
                                tick_size=eff_tick_size,
                            )
                            active_stop_lvl = trail_st.active_stop
                            trail_steps_armed = trail_st.trail_steps
                    else:
                        # C-08 consistent intrabar ordering: test TSL against previous bar's extreme,
                        # and update `extreme_since_entry` ONLY after bar exit checks pass.
                        stop_lvl = round_stop_price(entry_price * (1.0 - sl_pct / 100.0), is_short=False, tick_size=eff_tick_size)
                        tsl_lvl = round_stop_price(extreme_since_entry * (1.0 - tsl_pct / 100.0), is_short=False, tick_size=eff_tick_size)
                        if sl_pct > 0 and bar_low <= stop_lvl:
                            exit_px = compute_stop_fill_price(
                                stop_lvl,
                                "SELL",
                                tick_size=eff_tick_size,
                                slippage_bps=exec_cfg.slippage_bps,
                                spread_bps=eff_spread_bps,
                                stop_slippage_multiplier=exec_cfg.stop_slippage_multiplier,
                                min_stop_slippage_bps=exec_cfg.min_stop_slippage_bps,
                                is_intraday=is_intraday_tf,
                                bar_open=bar_open,
                                bar_low=bar_low,
                                bar_high=bar_high,
                                entered_same_bar=entered_this_bar,
                            )
                            stop_triggered = True
                            exit_reason = f"STOP_LOSS (-{sl_pct:.1f}%)"
                        elif tsl_pct > 0 and (not entered_this_bar) and extreme_since_entry > entry_price and bar_low <= tsl_lvl:
                            exit_px = compute_stop_fill_price(
                                tsl_lvl,
                                "SELL",
                                tick_size=eff_tick_size,
                                slippage_bps=exec_cfg.slippage_bps,
                                spread_bps=eff_spread_bps,
                                stop_slippage_multiplier=exec_cfg.stop_slippage_multiplier,
                                min_stop_slippage_bps=exec_cfg.min_stop_slippage_bps,
                                is_intraday=is_intraday_tf,
                                bar_open=bar_open,
                                bar_low=bar_low,
                                bar_high=bar_high,
                                entered_same_bar=False,
                            )
                            stop_triggered = True
                            exit_reason = f"TRAILING_SL (-{tsl_pct:.1f}%)"
                        elif tp_pct > 0 and bar_high >= tp_lvl:
                            exit_px = max(bar_open, tp_lvl) if (not entered_this_bar and bar_open > tp_lvl) else tp_lvl
                            exit_reason = f"TAKE_PROFIT (+{tp_pct:.1f}%)"
                        elif is_session_last_bar:
                            exit_px = bar_close
                            exit_reason = "MIS_EOD_SQUAREOFF"
                        elif bar_high > extreme_since_entry:
                            extreme_since_entry = bar_high
                else:
                    tp_lvl = round_target_price(entry_price * (1.0 - tp_pct / 100.0), is_short=True, tick_size=eff_tick_size)
                    if use_step_trail:
                        cur_stop = active_stop_lvl
                        if cur_stop is not None and bar_high >= cur_stop:
                            exit_px = compute_stop_fill_price(
                                cur_stop,
                                "BUY",
                                tick_size=eff_tick_size,
                                slippage_bps=exec_cfg.slippage_bps,
                                spread_bps=eff_spread_bps,
                                stop_slippage_multiplier=exec_cfg.stop_slippage_multiplier,
                                min_stop_slippage_bps=exec_cfg.min_stop_slippage_bps,
                                is_intraday=is_intraday_tf,
                                bar_open=bar_open,
                                bar_low=bar_low,
                                bar_high=bar_high,
                                entered_same_bar=entered_this_bar,
                            )
                            stop_triggered = True
                            exit_reason = format_step_stop_reason(trail_steps_armed, sl_pct, eff_trail_step)
                        elif tp_pct > 0 and bar_low <= tp_lvl:
                            exit_px = min(bar_open, tp_lvl) if (not entered_this_bar and bar_open < tp_lvl) else tp_lvl
                            exit_reason = f"TAKE_PROFIT (+{tp_pct:.1f}%)"
                        elif is_session_last_bar:
                            exit_px = bar_close
                            exit_reason = "MIS_EOD_SQUAREOFF"
                        else:
                            if bar_low < extreme_since_entry:
                                extreme_since_entry = bar_low
                            trail_st = compute_step_trailing_stop(
                                entry_price=entry_price,
                                is_short=True,
                                extreme_price=extreme_since_entry,
                                sl_pct=sl_pct,
                                trail_trigger_pct=eff_trail_trigger,
                                trail_step_pct=eff_trail_step,
                                prev_active_stop=active_stop_lvl,
                                prev_trail_steps=trail_steps_armed,
                                tick_size=eff_tick_size,
                            )
                            active_stop_lvl = trail_st.active_stop
                            trail_steps_armed = trail_st.trail_steps
                    else:
                        # C-08 consistent intrabar ordering: test TSL against previous bar's extreme,
                        # and update `extreme_since_entry` ONLY after bar exit checks pass.
                        stop_lvl = round_stop_price(entry_price * (1.0 + sl_pct / 100.0), is_short=True, tick_size=eff_tick_size)
                        tsl_lvl = round_stop_price(extreme_since_entry * (1.0 + tsl_pct / 100.0), is_short=True, tick_size=eff_tick_size)
                        if sl_pct > 0 and bar_high >= stop_lvl:
                            exit_px = compute_stop_fill_price(
                                stop_lvl,
                                "BUY",
                                tick_size=eff_tick_size,
                                slippage_bps=exec_cfg.slippage_bps,
                                spread_bps=eff_spread_bps,
                                stop_slippage_multiplier=exec_cfg.stop_slippage_multiplier,
                                min_stop_slippage_bps=exec_cfg.min_stop_slippage_bps,
                                is_intraday=is_intraday_tf,
                                bar_open=bar_open,
                                bar_low=bar_low,
                                bar_high=bar_high,
                                entered_same_bar=entered_this_bar,
                            )
                            stop_triggered = True
                            exit_reason = f"STOP_LOSS (-{sl_pct:.1f}%)"
                        elif tsl_pct > 0 and (not entered_this_bar) and extreme_since_entry < entry_price and bar_high >= tsl_lvl:
                            exit_px = compute_stop_fill_price(
                                tsl_lvl,
                                "BUY",
                                tick_size=eff_tick_size,
                                slippage_bps=exec_cfg.slippage_bps,
                                spread_bps=eff_spread_bps,
                                stop_slippage_multiplier=exec_cfg.stop_slippage_multiplier,
                                min_stop_slippage_bps=exec_cfg.min_stop_slippage_bps,
                                is_intraday=is_intraday_tf,
                                bar_open=bar_open,
                                bar_low=bar_low,
                                bar_high=bar_high,
                                entered_same_bar=False,
                            )
                            stop_triggered = True
                            exit_reason = f"TRAILING_SL (-{tsl_pct:.1f}%)"
                        elif tp_pct > 0 and bar_low <= tp_lvl:
                            exit_px = min(bar_open, tp_lvl) if (not entered_this_bar and bar_open < tp_lvl) else tp_lvl
                            exit_reason = f"TAKE_PROFIT (+{tp_pct:.1f}%)"
                        elif is_session_last_bar:
                            exit_px = bar_close
                            exit_reason = "MIS_EOD_SQUAREOFF"
                        elif bar_low < extreme_since_entry:
                            extreme_since_entry = bar_low

                # C-12: Continuous futures roll or contract expiry settlement
                bar_day_str = str(bar.get("trade_date") or bar_ts)[:10]
                if not exit_reason and is_futures_contract and roll_dates_set and bar_day_str in roll_dates_set and bar_day_str not in rolled_days:
                    rolled_days.add(bar_day_str)
                    roll_dir = "SELL" if pos_is_short else "BUY"
                    roll_qty = shares
                    roll_cost_inr = round((roll_qty * bar_close) * (eff_roll_cost_bps / 10000.0), 2)
                    _close_trade(bar_close, bar_ts, i, "CONTINUOUS_ROLL_EXIT")
                    if roll_cost_inr > 0:
                        cash -= roll_cost_inr
                        cum_charges_paid += roll_cost_inr
                        if total_charges_acc is not None:
                            total_charges_acc.slippage_cost += roll_cost_inr
                    reopened = _open_trade(bar_close, bar_ts, i, roll_dir, bar_vol=int(float(bar.get("volume") or 0)))
                    roll_events.append(
                        {
                            "date": bar_day_str,
                            "bar_idx": i,
                            "price": round(bar_close, 2),
                            "qty": roll_qty,
                            "roll_cost_bps": eff_roll_cost_bps,
                            "roll_cost_inr": roll_cost_inr,
                            "reopened": reopened,
                        }
                    )
                elif not exit_reason and eff_expiry and bar_day_str >= eff_expiry:
                    exit_px = bar_close
                    exit_reason = "EXPIRY_SETTLEMENT"

                if exit_reason:
                    _close_trade(exit_px, bar_ts, i, exit_reason, pre_slipped=stop_triggered)

            # 4) Evaluate strategy signals at bar `i` close -> schedule for NEXT bar `i + 1` open!
            # Enforce minimum recursive indicator warm-up (5x max recursive period) against the
            # FULL pre-loaded bar index `full_i = eval_start_idx + i`.
            full_i = eval_start_idx + i
            if warmup_bars_enforced > 0 and full_i < warmup_bars_enforced:
                eff_entry_dir = None
                exit_sig = False
            elif has_custom_direction:
                raw_dir, exit_sig = strat_inst.signal_direction_at(full_i, bar)
                eff_entry_dir = resolve_effective_entry_side(
                    raw_dir,
                    eff_side,
                    tf,
                    short_intraday_only=short_intraday_only,
                )
            else:
                enter_flag, exit_sig = strat_inst.signal_at(full_i, bar)
                if enter_flag:
                    eff_entry_dir = "SELL" if eff_side == "SELL" else "BUY"
                else:
                    eff_entry_dir = None

            bar_entry_sigs[i] = 1 if eff_entry_dir is not None else 0
            bar_exit_sigs[i] = 1 if exit_sig else 0

            if i < n_rows - 1:
                if shares > 0 and exit_sig:
                    pending_exit = True
                elif (
                    shares == 0
                    and eff_entry_dir is not None
                    and in_window
                    and not is_session_last_bar
                    and not at_or_after_sq
                ):
                    pending_entry_side = eff_entry_dir

            equity = _mark_equity(bar_close)
            if equity > peak_equity:
                peak_equity = equity
            dd_pct = ((peak_equity - equity) / peak_equity) * 100.0 if peak_equity > 0 else 0.0
            if dd_pct > max_drawdown_pct:
                max_drawdown_pct = dd_pct
            if prev_equity > 0:
                daily_returns.append((equity - prev_equity) / prev_equity)
            prev_equity = equity
            raw_curve.append({"date": bar_ts, "equity": round(equity, 2), "drawdown_pct": round(dd_pct, 2)})
            raw_curve_gross.append({"date": bar_ts, "equity": round(equity + cum_charges_paid, 2)})

        if shares > 0:
            last_idx = n_rows - 1
            last_close = float(rows[last_idx]["close"])
            last_ts = format_bar_timestamp(rows[last_idx], tf)
            _close_trade(last_close, last_ts, last_idx, "END_OF_WINDOW")
            if raw_curve:
                raw_curve[-1]["equity"] = round(cash, 2)
                raw_curve_gross[-1]["equity"] = round(cash + cum_charges_paid, 2)

        final_equity = cash
        canon = compute_canonical_backtest_metrics(
            initial_capital=cap,
            final_equity=final_equity,
            raw_curve=raw_curve,
            trades=trades,
            timeframe=tf,
            exchange=clean_exch,
            raw_curve_gross=raw_curve_gross,
        )
        net_pnl = canon["net_pnl"]
        total_return_pct = canon["total_return_pct"]
        cagr_pct = canon["cagr_pct"]
        span_days = canon["duration_days"]
        cagr_methodology = canon["cagr_methodology"]
        sample_warning = canon["sample_warning"]
        if sample_warning:
            warnings.append(sample_warning)
        if canon.get("sharpe_warning"):
            warnings.append(str(canon["sharpe_warning"]))

        curve = downsample_curve_preserving_extrema(raw_curve, max_points=160, initial_capital=cap)

        if progress_cb:
            progress_cb(100, 100, f"Backtest finished ({len(trades)} trades, Net PnL ₹{net_pnl:,.2f}).")

        storage_meta = self._hist.storage_info()
        charges_breakdown = total_charges_acc.to_dict()
        statutory_charges_only = round(float(total_charges_acc.statutory_and_brokerage), 2)
        slippage_cost_total = round(float(total_charges_acc.slippage_cost), 2)
        total_cost_incl_slippage = round(float(total_charges_acc.total_cost_including_slippage), 2)
        net_pnl_before_slippage = round(gross_pnl_total - statutory_charges_only, 2)
        pnl_breakdown = {
            "gross_pnl": round(gross_pnl_total, 2),
            "statutory_and_brokerage_charges": statutory_charges_only,
            "net_pnl_before_slippage": net_pnl_before_slippage,
            "slippage_cost": slippage_cost_total,
            "total_charges": statutory_charges_only,
            "total_cost_including_slippage": total_cost_incl_slippage,
            "net_pnl_after_slippage": round(net_pnl, 2),
        }
        cost_model = {
            "profile": charges_cfg.profile,
            "execution_profile": exec_cfg.profile,
            "liquidity_tier": exec_cfg.liquidity_tier,
            "segment": charges_cfg.segment,
            "segment_label": SEGMENT_LABELS.get(charges_cfg.segment, charges_cfg.segment),
            "holding_type": eff_holding,
            "slippage_bps": float(charges_cfg.slippage_bps),
            "spread_bps": eff_spread_bps,
            "max_volume_participation_pct": vol_cap_pct,
        }

        export_payload = None
        if collect_export:
            ind_names = list(indicator_series.keys())
            export_rows: List[Dict[str, Any]] = []
            for i, bar in enumerate(rows):
                rec: Dict[str, Any] = {
                    "symbol": dl_meta["symbol"],
                    "exchange": dl_meta["exchange"],
                    "timestamp": format_bar_timestamp(bar, tf),
                    "open": round(float(bar["open"]), 4),
                    "high": round(float(bar["high"]), 4),
                    "low": round(float(bar["low"]), 4),
                    "close": round(float(bar["close"]), 4),
                    "volume": int(float(bar.get("volume") or 0)),
                }
                for ind_k in ind_names:
                    iv = indicator_series[ind_k][i]
                    rec[ind_k] = round(float(iv), 4) if iv is not None else ""
                rec["entry_signal"] = bar_entry_sigs[i]
                rec["exit_signal"] = bar_exit_sigs[i]
                rec["order_action"] = bar_order_action[i]
                rec["order_price"] = bar_order_price[i] if bar_order_price[i] is not None else ""
                rec["exit_reason"] = bar_exit_reason[i]
                export_rows.append(rec)
            export_payload = {
                "symbol": dl_meta["symbol"],
                "indicator_columns": ind_names,
                "rows": export_rows,
                "sr_zones": sr_zone_spans,
            }

        out: Dict[str, Any] = {
            "ok": True,
            "symbol": dl_meta["symbol"],
            "exchange": dl_meta["exchange"],
            "strategy": strat_inst.id,
            "strategy_label": strat_inst.name,
            "strategy_mode": strat_mode,
            "side": "BOTH" if eff_side == "BOTH" else ("SHORT" if eff_side == "SELL" else "LONG"),
            "holding_type": eff_holding,
            "params": resolved_params,
            "timeframe": tf,
            "base_timeframe": base_tf,
            "resampled": tf != base_tf,
            "provider": eff_provider,
            "adjustment_mode": resolved_adj_mode,
            "data_adjustment": data_adjustment,
            "dataset_hash": data_adjustment["dataset_hash"],
            "reproducibility_manifest": {
                "symbol": dl_meta["symbol"],
                "exchange": dl_meta["exchange"],
                "provider": eff_provider,
                "timeframe": tf,
                "base_timeframe": base_tf,
                "adjustment_mode": resolved_adj_mode,
                "dataset_hash": data_adjustment["dataset_hash"],
                "corporate_actions_as_of_date": data_adjustment["corporate_actions_as_of_date"],
                "adjustment_factors": data_adjustment["actions_applied"],
                "indicator_backend": resolved_backend,
                "indicator_backend_requested": requested_backend,
                "indicator_backend_explicit_opt_in": explicit_opt_in,
                "indicator_library_versions": backend_manifest["library_versions"],
                "max_recursive_period": tk.max_recursive_period,
                "warmup_bars_enforced": warmup_bars_enforced,
                "warmup_preloaded_bars": eval_start_idx,
                "warmup_preload_from_date": effective_preload_from,
                "execution_profile": exec_cfg.profile,
                "liquidity_tier": exec_cfg.liquidity_tier,
            },
            "storage_backend": storage_meta["active_mode"],
            "indicator_backend": resolved_backend,
            "indicator_backend_requested": requested_backend,
            "indicator_backend_explicit_opt_in": explicit_opt_in,
            "indicator_library_versions": backend_manifest["library_versions"],
            "max_recursive_period": tk.max_recursive_period,
            "warmup_bars_enforced": warmup_bars_enforced,
            "warmup_preloaded_bars": eval_start_idx,
            "warmup_preload_from_date": effective_preload_from,
            "ta_backends": backend_manifest["ta_backends"],
            "from_date": str(rows[0]["trade_date"])[:10],
            "to_date": str(rows[-1]["trade_date"])[:10],
            "as_of_date": data_adjustment["as_of_date"],
            "bars_evaluated": len(rows),
            "api_calls_made": int(dl_meta.get("api_calls_made", 0)),
            "existing_days_skipped": int(dl_meta.get("existing_days_skipped", 0)),
            "initial_capital": round(cap, 2),
            "final_equity": round(final_equity, 2),
            "gross_pnl": round(gross_pnl_total, 2),
            "statutory_and_brokerage_charges": statutory_charges_only,
            "slippage_cost": slippage_cost_total,
            "net_pnl_before_slippage": net_pnl_before_slippage,
            "pnl_breakdown": pnl_breakdown,
            "total_charges": statutory_charges_only,
            "total_cost_including_slippage": total_cost_incl_slippage,
            "charges_profile": charges_cfg.profile,
            "execution_profile": exec_cfg.profile,
            "liquidity_tier": exec_cfg.liquidity_tier,
            "segment": charges_cfg.segment,
            "cost_model": cost_model,
            "charges_breakdown": charges_breakdown,
            "warnings": warnings,
            "tick_size": eff_tick_size,
            "lot_size": eff_lot_size,
            "contract_expiry": eff_expiry,
            "is_futures_contract": is_futures_contract,
            "fno_margin_model": {
                "is_derivative": is_derivative_req,
                "is_futures": is_futures_contract,
                "lot_size": eff_lot_size,
                "expiry": eff_expiry,
                "span_margin_pct": span_pct if is_futures_contract else 0.0,
                "exposure_margin_pct": exp_pct if is_futures_contract else 0.0,
                "total_margin_pct": eff_futures_margin_pct if is_futures_contract else 100.0,
                "roll_rule": eff_roll_rule,
                "roll_days_before_expiry": eff_roll_days,
                "roll_cost_bps": eff_roll_cost_bps,
                "roll_events_count": len(roll_events),
            },
            "roll_events": roll_events,
            "survivorship_status": "single_symbol",
            "survivorship_label": f"Single Symbol ({dl_meta['symbol']})",
            "execution_assumptions": {
                "execution_profile": exec_cfg.profile,
                "liquidity_tier": exec_cfg.liquidity_tier,
                "fill_model": "next_bar_open",
                "no_same_bar_strategy_exit": True,
                "entry_bar_stop_checked": True,
                "intrabar_tiebreak": "stop_before_target",
                "trailing_stop_extreme_rule": "previous_bar_extreme_then_update",
                "gap_through_stops": True,
                "stop_slippage_applied": exec_cfg.min_stop_slippage_bps > 0.0 or exec_cfg.slippage_bps > 0.0,
                "stop_slippage_multiplier": exec_cfg.stop_slippage_multiplier,
                "min_stop_slippage_bps": exec_cfg.min_stop_slippage_bps,
                "tick_size": eff_tick_size,
                "lot_size": eff_lot_size,
                "derivative_lot_size_fail_closed": True,
                "tick_aligned_prices": True,
                "slippage_bps": float(charges_cfg.slippage_bps),
                "spread_bps": eff_spread_bps,
                "max_volume_participation_pct": vol_cap_pct,
                "capital_per_trade": eff_cap_per_trade,
                "max_position_pct": eff_max_pos_pct,
                "sharpe_method": canon["sharpe_method"],
                "sharpe_bars_per_year": canon["sharpe_bars_per_year"],
                "risk_free_rate_pct": canon["risk_free_rate_pct"],
                "max_drawdown_method": canon["max_drawdown_method"],
                "indicator_backend": resolved_backend,
                "warmup_multiplier": MIN_RECURSIVE_WARMUP_MULTIPLIER,
                "warmup_bars_enforced": warmup_bars_enforced,
                "warmup_preloaded_bars": eval_start_idx,
            },
            **canon,
            "equity_curve": curve,
            "trades": trades,
            "deploy_spec": {
                "strategy_id": strat_inst.id,
                "strategy_name": strat_inst.name,
                "strategy_mode": strat_mode,
                "rule_def": rule_def,
                "params": resolved_params,
                "symbols": [dl_meta["symbol"]],
                "exchange": dl_meta["exchange"],
                "timeframe": tf,
                "initial_capital": round(cap, 2),
                "stop_loss_pct": sl_pct,
                "take_profit_pct": tp_pct,
                "trailing_sl_pct": tsl_pct,
                "charges_profile": charges_cfg.profile,
                "segment": charges_cfg.segment,
                "charges_overrides": charges_overrides or {},
                "indicator_backend": resolved_backend,
                "backtest_indicator_backend": resolved_backend,
                "indicator_library_versions": backend_manifest["library_versions"],
                "warmup_bars_enforced": warmup_bars_enforced,
            },
            "sr_zones_count": len(sr_zone_spans),
            "generated_at_ist": datetime.now(tz=IST_TZ).isoformat(timespec="seconds"),
        }
        if export_payload is not None:
            out["_export"] = export_payload
        return out


from core.container import lazy_singleton as _lazy_singleton

backtest_engine = _lazy_singleton("backtest_engine", BacktestEngine)

__all__ = [
    "BacktestEngine",
    "DEFAULT_WARMUP_PRELOAD_FLOOR_BARS",
    "MIN_SHARPE_TRADING_DAYS",
    "backtest_engine",
    "collect_strategy_indicators",
    "compute_daily_weekday_summary",
    "compute_monthly_returns",
    "compute_sharpe_metrics",
    "compute_trade_summary_stats",
    "compute_warmup_preload_from_date",
    "extract_hhmm",
    "find_eval_start_idx",
    "format_bar_timestamp",
    "rebase_sr_zone_spans",
    "within_time_window",
]
