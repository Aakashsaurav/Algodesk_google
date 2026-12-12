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
    historical_data_manager,
    normalize_timeframe,
    parse_timeframe,
    resolve_base_timeframe,
)
from core.jobs import JobCancelledError
from indicators.toolkit import IndicatorToolkit, available_backends


def compute_trade_summary_stats(
    trades: List[Dict[str, Any]],
    *,
    use_gross: bool = False,
) -> Dict[str, Any]:
    """Authoritative backend trade statistics (wins strictly pnl > 0, losses strictly pnl < 0)."""
    def _val(t: Dict[str, Any]) -> float:
        if use_gross:
            return float(t.get("gross_pnl", t.get("pnl", 0.0)))
        return float(t.get("pnl", 0.0))

    vals = [_val(t) for t in trades]
    wins = [v for v in vals if v > 0.0]
    losses = [v for v in vals if v < 0.0]
    breakevens = [v for v in vals if v == 0.0]
    n_trades = len(trades)
    win_rate = (len(wins) / float(n_trades)) * 100.0 if n_trades > 0 else 0.0
    total_pnl = sum(vals)
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)

    max_win_streak = 0
    max_loss_streak = 0
    cur_win = 0
    cur_loss = 0
    max_gain = 0.0
    max_loss = 0.0
    day_buckets: Dict[int, List[float]] = {0: [], 1: [], 2: [], 3: [], 4: []}

    for t, pnl in zip(trades, vals):
        if pnl > 0.0:
            if pnl > max_gain:
                max_gain = pnl
            cur_win += 1
            cur_loss = 0
            if cur_win > max_win_streak:
                max_win_streak = cur_win
        elif pnl < 0.0:
            if pnl < max_loss:
                max_loss = pnl
            cur_loss += 1
            cur_win = 0
            if cur_loss > max_loss_streak:
                max_loss_streak = cur_loss
        else:
            cur_win = 0
            cur_loss = 0

        dt_str = str(t.get("exit_date") or t.get("entry_date") or "")[:10]
        if len(dt_str) == 10:
            try:
                dow = date.fromisoformat(dt_str).weekday()
                if dow in day_buckets:
                    notional = max(1.0, float(t.get("entry_price") or 0.0) * max(1, int(t.get("qty") or 1)))
                    day_buckets[dow].append((pnl / notional) * 100.0)
            except ValueError:
                pass

    weekday_names = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
    weekday_summary: List[Dict[str, Any]] = []
    for idx, name in enumerate(weekday_names):
        arr = day_buckets[idx]
        if not arr:
            weekday_summary.append({"day": name, "avg": 0.0, "max_profit": 0.0, "max_loss": 0.0, "count": 0})
        else:
            weekday_summary.append(
                {
                    "day": name,
                    "avg": round(sum(arr) / float(len(arr)), 2),
                    "max_profit": round(max(0.0, max(arr)), 2),
                    "max_loss": round(min(0.0, min(arr)), 2),
                    "count": len(arr),
                }
            )

    avg_win = (gross_win / float(len(wins))) if wins else 0.0
    avg_loss = (-gross_loss / float(len(losses))) if losses else 0.0
    avg_trade = (total_pnl / float(n_trades)) if n_trades > 0 else 0.0
    return {
        "total_pnl": round(total_pnl, 2),
        "total_trades": n_trades,
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "breakeven_trades": len(breakevens),
        "win_rate_pct": round(win_rate, 1),
        "profit_factor": round(profit_factor, 2),
        "max_winning_streak": max_win_streak,
        "max_losing_streak": max_loss_streak,
        "max_gain": round(max_gain, 2),
        "max_loss": round(max_loss, 2),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "avg_trade_pnl": round(avg_trade, 2),
        "weekday_summary": weekday_summary,
    }


def compute_monthly_returns(
    raw_curve: List[Dict[str, Any]],
    trades: List[Dict[str, Any]],
    initial_capital: float,
) -> List[Dict[str, Any]]:
    """
    Compute true compounded equity-based monthly returns from the mark-to-market equity curve.
    Each month's return is `(month_end_equity - month_start_equity) / month_start_equity * 100`.
    """
    cap = max(1.0, float(initial_capital))
    month_end_equity: Dict[str, float] = {}
    for pt in raw_curve:
        d = str(pt.get("date") or "")[:7]
        if len(d) == 7 and d[4] == "-":
            month_end_equity[d] = float(pt.get("equity", cap))

    trades_by_month: Dict[str, int] = {}
    for t in trades:
        ed = str(t.get("exit_date") or t.get("entry_date") or "")[:7]
        if len(ed) == 7 and ed[4] == "-":
            trades_by_month[ed] = trades_by_month.get(ed, 0) + 1

    out: List[Dict[str, Any]] = []
    prev_eq = cap
    for ym in sorted(month_end_equity.keys()):
        end_eq = month_end_equity[ym]
        pnl = end_eq - prev_eq
        ret_pct = ((end_eq - prev_eq) / prev_eq) * 100.0 if prev_eq > 0 else 0.0
        parts = ym.split("-")
        out.append(
            {
                "month_key": ym,
                "year": int(parts[0]),
                "month": int(parts[1]),
                "start_equity": round(prev_eq, 2),
                "end_equity": round(end_eq, 2),
                "pnl": round(pnl, 2),
                "return_pct": round(ret_pct, 2),
                "trades": trades_by_month.get(ym, 0),
            }
        )
        prev_eq = end_eq
    return out


def compute_sharpe_metrics(
    raw_curve: List[Dict[str, Any]],
    initial_capital: float,
    timeframe: str,
    exchange: str = "NSE",
) -> Dict[str, Any]:
    """
    Compute statistically sound Sharpe ratios across all timeframes:
    - `daily_sharpe_ratio`: Headline Sharpe computed from end-of-day resampled
      equity returns annualized by `sqrt(252)` (comparable across 1m, 5m, 15m, 1d).
    - `bar_sharpe_ratio`: Bar-frequency Sharpe annualized by the exact number of
      bars per trading year for `(timeframe, exchange)`.
    """
    count, unit = parse_timeframe(timeframe)
    if unit == "minute":
        sess_mins = float(session_minutes(exchange))
        bars_per_year = 252.0 * max(1.0, sess_mins / float(max(1, count)))
    elif unit == "day":
        bars_per_year = 252.0 / float(max(1, count))
    elif unit == "week":
        bars_per_year = 52.0
    elif unit == "month":
        bars_per_year = 12.0
    else:
        bars_per_year = 252.0

    # Bar-level returns
    bar_rets: List[float] = []
    prev_eq = max(1.0, float(initial_capital))
    eod_equity: Dict[str, float] = {}
    for pt in raw_curve:
        eq = float(pt.get("equity", prev_eq))
        if prev_eq > 0:
            bar_rets.append((eq - prev_eq) / prev_eq)
        prev_eq = eq
        day_key = str(pt.get("date") or "")[:10]
        if day_key:
            eod_equity[day_key] = eq

    bar_sharpe = 0.0
    if len(bar_rets) >= 2:
        mean_b = sum(bar_rets) / float(len(bar_rets))
        var_b = sum((r - mean_b) ** 2 for r in bar_rets) / float(len(bar_rets) - 1)
        std_b = math.sqrt(max(0.0, var_b))
        if std_b > 1e-12:
            bar_sharpe = (mean_b / std_b) * math.sqrt(bars_per_year)

    # Daily-resampled returns (end-of-day equity per calendar trading date)
    daily_rets: List[float] = []
    prev_d_eq = max(1.0, float(initial_capital))
    for d_key in sorted(eod_equity.keys()):
        d_eq = eod_equity[d_key]
        if prev_d_eq > 0:
            daily_rets.append((d_eq - prev_d_eq) / prev_d_eq)
        prev_d_eq = d_eq

    daily_sharpe = 0.0
    if len(daily_rets) >= 2:
        mean_d = sum(daily_rets) / float(len(daily_rets))
        var_d = sum((r - mean_d) ** 2 for r in daily_rets) / float(len(daily_rets) - 1)
        std_d = math.sqrt(max(0.0, var_d))
        if std_d > 1e-12:
            daily_sharpe = (mean_d / std_d) * math.sqrt(252.0)

    headline = daily_sharpe if len(daily_rets) >= 2 else bar_sharpe
    return {
        "sharpe_ratio": round(headline, 2),
        "daily_sharpe_ratio": round(daily_sharpe, 2),
        "bar_sharpe_ratio": round(bar_sharpe, 2),
        "sharpe_method": "daily_resampled_sqrt252" if len(daily_rets) >= 2 else "exact_session_bars",
        "sharpe_bars_per_year": round(bars_per_year, 2),
        "trading_days_in_curve": len(eod_equity),
    }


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
        }
        if adjustment_mode is not None:
            dl_kwargs["adjustment_mode"] = adjustment_mode
        dl_meta = self._hist.download(**dl_kwargs)
        rec_kwargs: Dict[str, Any] = {
            "symbol": dl_meta["symbol"],
            "exchange": dl_meta["exchange"],
            "timeframe": dl_meta["timeframe"],
            "from_date": from_date,
            "to_date": to_date,
            "view": "full",
        }
        if adjustment_mode is not None:
            rec_kwargs["adjustment_mode"] = adjustment_mode
        records = self._hist.get_records(**rec_kwargs)
        if "adjustment_mode" not in dl_meta:
            dl_meta["adjustment_mode"] = records.get("adjustment_mode", "raw")
        return records.get("rows", []), dl_meta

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
        slippage_bps: float = 0.0,
        spread_bps: float = 0.0,
        max_volume_participation_pct: float = 0.0,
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
        backend: str = "auto",
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
        collect_export: bool = False,
        fetcher: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        progress_cb: Optional[Callable[[int, int, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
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
        eff_spread_bps = max(0.0, float(spread_bps or 0.0))
        half_spread_rate = (eff_spread_bps / 2.0) / 10000.0
        vol_cap_pct = max(0.0, min(100.0, float(max_volume_participation_pct or 0.0)))
        cost_rate = max(0.0, (float(slippage_bps or 0.0) + float(fee_bps or 0.0)) / 10000.0)
        sl_pct = max(0.0, float(stop_loss_pct or 0.0))
        tp_pct = max(0.0, float(take_profit_pct or 0.0))
        tsl_pct = max(0.0, float(trailing_sl_pct or 0.0))
        eff_trail_trigger = max(0.0, float(trail_trigger_pct or 0.0))
        eff_trail_step = max(0.0, float(trail_step_pct or 0.0))
        use_step_trail = eff_trail_trigger > 0.0

        eff_profile = (charges_profile if charges_profile is not None else "zerodha")
        use_real_charges = True
        ov = dict(charges_overrides or {})
        if "slippage_bps" not in ov and slippage_bps is not None:
            ov["slippage_bps"] = float(slippage_bps)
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
        eff_provider = (provider or config.ACTIVE_DATA_CONNECTION or "yfinance").strip().lower()

        if progress_cb:
            progress_cb(10, 100, f"Loading OHLCV for {clean_sym} via {eff_provider.upper()}...")

        rows, dl_meta = self._load_candles(
            symbol=clean_sym,
            exchange=clean_exch,
            timeframe=tf,
            from_date=start_str,
            to_date=end_str,
            provider=eff_provider,
            fetcher=fetcher,
            instrument_type=instrument_type,
            instrument_key=instrument_key,
            adjustment_mode=adjustment_mode,
        )

        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelledError("Backtest cancelled by operator.")

        if len(rows) < 15:
            raise ValueError(
                f"Need at least 15 bars to run backtest on {dl_meta['symbol']} (found {len(rows)}). "
                "Expand the date range or verify provider connection."
            )

        if progress_cb:
            progress_cb(45, 100, f"Preparing {strat_inst.name} indicators on {len(rows)} bars...")

        warnings: List[str] = list(param_warnings)
        req_bars = int(strat_inst.required_bars(resolved_params)) if hasattr(strat_inst, "required_bars") else 0
        if req_bars > 0 and len(rows) < req_bars:
            warnings.append(
                f"Insufficient history for {strat_inst.name}: needs {req_bars} bars, only {len(rows)} available."
            )

        tk = IndicatorToolkit(rows, backend=backend)
        strat_inst.prepare(rows, resolved_params, tk)
        indicator_series = collect_strategy_indicators(strat_inst, tk, len(rows)) if collect_export else {}
        sr_zone_spans = tk.get_sr_zone_spans() if hasattr(tk, "get_sr_zone_spans") else []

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
            if pos_is_short:
                return cash + (shares * entry_price) + ((entry_price - close_px) * shares)
            return cash + (shares * close_px)

        def _open_trade(fill_px_raw: float, bar_ts: str, bar_i: int, open_side: str, bar_vol: int = 0) -> bool:
            nonlocal cash, shares, pos_is_short, entry_price, entry_date, entry_bar_idx, entry_cost
            nonlocal entry_leg_charges, extreme_since_entry, active_stop_lvl, trail_steps_armed
            if fill_px_raw <= 0 or cash <= 0:
                return False
            short_trade = open_side == "SELL"
            # Apply half-spread adversely (higher buy fill for LONG, lower sell fill for SHORT)
            fill_px = fill_px_raw * (1.0 - half_spread_rate) if short_trade else fill_px_raw * (1.0 + half_spread_rate)
            entry_side = "SELL" if short_trade else "BUY"
            max_vol_qty = (
                max(1, int(bar_vol * (vol_cap_pct / 100.0)))
                if (vol_cap_pct > 0 and bar_vol > 0)
                else 0
            )
            # Resolve F&O contract lot size & tick size if registered in local instrument master
            _lot_size = 1
            try:
                from core.instruments import instrument_index

                _c = instrument_index.get_contract(
                    dl_meta["symbol"],
                    exchange=clean_exch,
                    instrument_type=instrument_type,
                )
                if _c is not None:
                    _lot_size = _c.effective_lot_size
            except Exception:
                pass
            if _lot_size > 1 and max_vol_qty > 0:
                max_vol_qty = (max_vol_qty // _lot_size) * _lot_size

            if use_real_charges and charges_cfg is not None:
                from charges.calculator import charges_engine

                est_rate = (charges_cfg.slippage_bps / 10000.0) + charges_cfg.stt_buy_pct + charges_cfg.stamp_duty_buy_pct + 0.001
                qty = int(max(0.0, cash - charges_cfg.brokerage_flat_per_order * 1.2) // (fill_px * (1.0 + est_rate)))
                if max_vol_qty > 0:
                    qty = min(qty, max_vol_qty)
                if _lot_size > 1:
                    qty = (qty // _lot_size) * _lot_size
                if qty < _lot_size:
                    return False
                leg = charges_engine.calculate_leg(
                    side=entry_side, price=fill_px, quantity=qty, cfg=charges_cfg, include_slippage=True
                )
                total_outlay = (qty * fill_px) + leg.total_charges
                if total_outlay > cash and qty > _lot_size:
                    qty = int((cash - leg.total_charges) // fill_px)
                    if max_vol_qty > 0:
                        qty = min(qty, max_vol_qty)
                    if _lot_size > 1:
                        qty = (qty // _lot_size) * _lot_size
                    if qty < _lot_size:
                        return False
                    leg = charges_engine.calculate_leg(
                        side=entry_side, price=fill_px, quantity=qty, cfg=charges_cfg, include_slippage=True
                    )
                    total_outlay = (qty * fill_px) + leg.total_charges
                if qty < _lot_size or total_outlay > cash:
                    return False
                shares = qty
                pos_is_short = short_trade
                entry_price = fill_px
                entry_date = bar_ts
                entry_bar_idx = bar_i
                entry_cost = leg.total_charges
                entry_leg_charges = leg
                extreme_since_entry = fill_px
                active_stop_lvl = initial_stop_price(fill_px, short_trade, sl_pct)
                trail_steps_armed = -1
                cash -= total_outlay
            else:
                buy_eff = fill_px * (1.0 + cost_rate)
                qty = int(cash // buy_eff)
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
                entry_cost = gross * cost_rate
                extreme_since_entry = fill_px
                active_stop_lvl = initial_stop_price(fill_px, short_trade, sl_pct)
                trail_steps_armed = -1
                cash -= gross + entry_cost
            bar_order_action[bar_i] = entry_side
            bar_order_price[bar_i] = round(fill_px, 4)
            return True

        def _close_trade(exit_px_raw: float, exit_date_str: str, exit_bar_i: int, reason: str) -> None:
            nonlocal cash, shares, pos_is_short, entry_price, entry_date, entry_bar_idx, entry_cost
            nonlocal entry_leg_charges, extreme_since_entry, active_stop_lvl, trail_steps_armed, gross_pnl_total
            # Apply half-spread adversely on exit (higher buy-cover for SHORT, lower sell for LONG)
            exit_px_eff = exit_px_raw * (1.0 + half_spread_rate) if pos_is_short else exit_px_raw * (1.0 - half_spread_rate)
            gross_trade_pnl = (
                (entry_price - exit_px_eff) * shares if pos_is_short else (exit_px_eff - entry_price) * shares
            )
            gross_pnl_total += gross_trade_pnl
            exit_side = "BUY" if pos_is_short else "SELL"
            exit_px_raw = exit_px_eff
            if use_real_charges and charges_cfg is not None:
                from charges.calculator import ChargeBreakdown, charges_engine

                exit_leg = charges_engine.calculate_leg(
                    side=exit_side, price=exit_px_raw, quantity=shares, cfg=charges_cfg, include_slippage=True
                )
                trade_chg = ChargeBreakdown()
                if entry_leg_charges is not None:
                    trade_chg.add(entry_leg_charges)
                trade_chg.add(exit_leg)
                if total_charges_acc is not None:
                    total_charges_acc.add(trade_chg)
                net_trade_pnl = gross_trade_pnl - trade_chg.total_charges
                if pos_is_short:
                    proceeds = (shares * entry_price) + gross_trade_pnl - exit_leg.total_charges
                else:
                    proceeds = (shares * exit_px_raw) - exit_leg.total_charges
                cash += proceeds
                ret_pct = (net_trade_pnl / max(1.0, shares * entry_price)) * 100.0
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
                        "gross_pnl": round(gross_trade_pnl, 2),
                        "charges": round(trade_chg.total_charges, 2),
                        "pnl": round(net_trade_pnl, 2),
                        "return_pct": round(ret_pct, 2),
                        "exit_reason": reason,
                    }
                )
            else:
                exit_cost = (shares * exit_px_raw) * cost_rate
                pnl = gross_trade_pnl - entry_cost - exit_cost
                ret_pct = (pnl / max(1.0, shares * entry_price)) * 100.0
                cash += (shares * entry_price) + gross_trade_pnl - exit_cost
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
                        "gross_pnl": round(gross_trade_pnl, 2),
                        "charges": round(entry_cost + exit_cost, 2),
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
            ):
                bar_vol = int(float(bar.get("volume") or 0))
                entered_this_bar = _open_trade(bar_open, bar_ts, i, pending_entry_side, bar_vol=bar_vol)
            pending_entry_side = None

            # 3) Intrabar SL / Step-Trailing SL / TSL / TP / MIS EOD square-off
            if shares > 0:
                exit_reason = ""
                exit_px = bar_close
                if not pos_is_short:
                    tp_lvl = entry_price * (1.0 + tp_pct / 100.0)
                    if use_step_trail:
                        cur_stop = active_stop_lvl
                        if cur_stop is not None and bar_low <= cur_stop:
                            exit_px = min(bar_open, cur_stop) if (not entered_this_bar and bar_open < cur_stop) else cur_stop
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
                            )
                            active_stop_lvl = trail_st.active_stop
                            trail_steps_armed = trail_st.trail_steps
                    else:
                        if not entered_this_bar and bar_high > extreme_since_entry:
                            extreme_since_entry = bar_high
                        stop_lvl = entry_price * (1.0 - sl_pct / 100.0)
                        tsl_lvl = extreme_since_entry * (1.0 - tsl_pct / 100.0)
                        if sl_pct > 0 and bar_low <= stop_lvl:
                            exit_px = min(bar_open, stop_lvl) if (not entered_this_bar and bar_open < stop_lvl) else stop_lvl
                            exit_reason = f"STOP_LOSS (-{sl_pct:.1f}%)"
                        elif tsl_pct > 0 and (not entered_this_bar) and extreme_since_entry > entry_price and bar_low <= tsl_lvl:
                            exit_px = min(bar_open, tsl_lvl) if bar_open < tsl_lvl else tsl_lvl
                            exit_reason = f"TRAILING_SL (-{tsl_pct:.1f}%)"
                        elif tp_pct > 0 and bar_high >= tp_lvl:
                            exit_px = max(bar_open, tp_lvl) if (not entered_this_bar and bar_open > tp_lvl) else tp_lvl
                            exit_reason = f"TAKE_PROFIT (+{tp_pct:.1f}%)"
                        elif is_session_last_bar:
                            exit_px = bar_close
                            exit_reason = "MIS_EOD_SQUAREOFF"
                        elif entered_this_bar and bar_high > extreme_since_entry:
                            extreme_since_entry = bar_high
                else:
                    tp_lvl = entry_price * (1.0 - tp_pct / 100.0)
                    if use_step_trail:
                        cur_stop = active_stop_lvl
                        if cur_stop is not None and bar_high >= cur_stop:
                            exit_px = max(bar_open, cur_stop) if (not entered_this_bar and bar_open > cur_stop) else cur_stop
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
                            )
                            active_stop_lvl = trail_st.active_stop
                            trail_steps_armed = trail_st.trail_steps
                    else:
                        if not entered_this_bar and bar_low < extreme_since_entry:
                            extreme_since_entry = bar_low
                        stop_lvl = entry_price * (1.0 + sl_pct / 100.0)
                        tsl_lvl = extreme_since_entry * (1.0 + tsl_pct / 100.0)
                        if sl_pct > 0 and bar_high >= stop_lvl:
                            exit_px = max(bar_open, stop_lvl) if (not entered_this_bar and bar_open > stop_lvl) else stop_lvl
                            exit_reason = f"STOP_LOSS (-{sl_pct:.1f}%)"
                        elif tsl_pct > 0 and (not entered_this_bar) and extreme_since_entry < entry_price and bar_high >= tsl_lvl:
                            exit_px = max(bar_open, tsl_lvl) if bar_open > tsl_lvl else tsl_lvl
                            exit_reason = f"TRAILING_SL (-{tsl_pct:.1f}%)"
                        elif tp_pct > 0 and bar_low <= tp_lvl:
                            exit_px = min(bar_open, tp_lvl) if (not entered_this_bar and bar_open < tp_lvl) else tp_lvl
                            exit_reason = f"TAKE_PROFIT (+{tp_pct:.1f}%)"
                        elif is_session_last_bar:
                            exit_px = bar_close
                            exit_reason = "MIS_EOD_SQUAREOFF"
                        elif entered_this_bar and bar_low < extreme_since_entry:
                            extreme_since_entry = bar_low

                if exit_reason:
                    _close_trade(exit_px, bar_ts, i, exit_reason)

            # 4) Evaluate strategy signals at bar `i` close -> schedule for NEXT bar `i + 1` open!
            if has_custom_direction:
                raw_dir, exit_sig = strat_inst.signal_direction_at(i, bar)
                eff_entry_dir = resolve_effective_entry_side(
                    raw_dir,
                    eff_side,
                    tf,
                    short_intraday_only=short_intraday_only,
                )
            else:
                enter_flag, exit_sig = strat_inst.signal_at(i, bar)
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

        if shares > 0:
            last_idx = n_rows - 1
            last_close = float(rows[last_idx]["close"])
            last_ts = format_bar_timestamp(rows[last_idx], tf)
            _close_trade(last_close, last_ts, last_idx, "END_OF_WINDOW")

        final_equity = cash
        net_pnl = final_equity - cap
        total_return_pct = (net_pnl / cap) * 100.0

        start_d = date.fromisoformat(str(rows[0]["trade_date"])[:10])
        end_d = date.fromisoformat(str(rows[-1]["trade_date"])[:10])
        span_days = max(1, (end_d - start_d).days)
        years = max(span_days / 365.25, 1.0 / 252.0)
        if span_days >= 90:
            cagr_pct: Optional[float] = round(((max(final_equity, 1.0) / cap) ** (1.0 / years) - 1.0) * 100.0, 2)
            cagr_methodology = "compound_annualized_365_25"
            sample_warning: Optional[str] = (
                f"Low trade sample ({len(trades)} trades < 10); metrics may lack statistical significance."
                if len(trades) < 10
                else None
            )
        else:
            cagr_pct = None
            cagr_methodology = "suppressed_short_window_lt_90d"
            sample_warning = (
                f"Backtest duration is {span_days} days (< 90 days); CAGR is suppressed to avoid misleading annualization."
            )

        sharpe_metrics = compute_sharpe_metrics(raw_curve, cap, tf, exchange=clean_exch)
        sharpe = float(sharpe_metrics["sharpe_ratio"])
        trade_stats = compute_trade_summary_stats(trades, use_gross=False)
        trade_stats_gross = compute_trade_summary_stats(trades, use_gross=True)
        monthly_returns = compute_monthly_returns(raw_curve, trades, cap)
        if sample_warning:
            warnings.append(sample_warning)

        curve = raw_curve
        if len(raw_curve) > 160:
            step = max(1, len(raw_curve) // 160)
            sampled = [raw_curve[j] for j in range(0, len(raw_curve), step)]
            if sampled[-1]["date"] != raw_curve[-1]["date"]:
                sampled.append(raw_curve[-1])
            curve = sampled

        if progress_cb:
            progress_cb(100, 100, f"Backtest finished ({len(trades)} trades, Net PnL ₹{net_pnl:,.2f}).")

        storage_meta = self._hist.storage_info()
        charges_breakdown = total_charges_acc.to_dict()
        cost_model = {
            "profile": charges_cfg.profile,
            "segment": charges_cfg.segment,
            "segment_label": SEGMENT_LABELS.get(charges_cfg.segment, charges_cfg.segment),
            "holding_type": eff_holding,
            "slippage_bps": float(charges_cfg.slippage_bps),
            "spread_bps": eff_spread_bps,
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
            "adjustment_mode": str(dl_meta.get("adjustment_mode") or "raw"),
            "storage_backend": storage_meta["active_mode"],
            "ta_backends": available_backends(),
            "from_date": str(rows[0]["trade_date"])[:10],
            "to_date": str(rows[-1]["trade_date"])[:10],
            "bars_evaluated": len(rows),
            "api_calls_made": int(dl_meta.get("api_calls_made", 0)),
            "existing_days_skipped": int(dl_meta.get("existing_days_skipped", 0)),
            "initial_capital": round(cap, 2),
            "final_equity": round(final_equity, 2),
            "gross_pnl": round(gross_pnl_total, 2),
            "total_charges": round(float(charges_breakdown["total_charges"]), 2),
            "charges_profile": charges_cfg.profile,
            "segment": charges_cfg.segment,
            "cost_model": cost_model,
            "charges_breakdown": charges_breakdown,
            "net_pnl": round(net_pnl, 2),
            "total_return_pct": round(total_return_pct, 2),
            "cagr_pct": cagr_pct,
            "annualized_return_pct": cagr_pct,
            "duration_days": span_days,
            "cagr_methodology": cagr_methodology,
            "sample_warning": sample_warning,
            "warnings": warnings,
            "max_drawdown_pct": round(max_drawdown_pct, 2),
            "sharpe_ratio": round(sharpe, 2),
            "daily_sharpe_ratio": sharpe_metrics["daily_sharpe_ratio"],
            "bar_sharpe_ratio": sharpe_metrics["bar_sharpe_ratio"],
            "sharpe_method": sharpe_metrics["sharpe_method"],
            "execution_assumptions": {
                "fill_model": "next_bar_open",
                "no_same_bar_strategy_exit": True,
                "entry_bar_stop_checked": True,
                "intrabar_tiebreak": "stop_before_target",
                "gap_through_stops": True,
                "slippage_bps": float(charges_cfg.slippage_bps),
                "spread_bps": eff_spread_bps,
                "max_volume_participation_pct": vol_cap_pct,
                "sharpe_method": sharpe_metrics["sharpe_method"],
                "sharpe_bars_per_year": sharpe_metrics["sharpe_bars_per_year"],
            },
            **trade_stats,
            "stats_net": trade_stats,
            "stats_gross": trade_stats_gross,
            "monthly_returns": monthly_returns,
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
            },
            "sr_zones_count": len(sr_zone_spans),
            "generated_at_ist": datetime.now(tz=IST_TZ).isoformat(timespec="seconds"),
        }
        if export_payload is not None:
            out["_export"] = export_payload
        return out


backtest_engine = BacktestEngine()

__all__ = [
    "BacktestEngine",
    "backtest_engine",
    "collect_strategy_indicators",
    "compute_monthly_returns",
    "compute_sharpe_metrics",
    "compute_trade_summary_stats",
    "extract_hhmm",
    "format_bar_timestamp",
    "within_time_window",
]
