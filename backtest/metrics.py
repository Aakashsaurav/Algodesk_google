"""
backtest/metrics.py
===================
Single authoritative backtest performance & risk metrics module (C-10).

Shared identically by single-symbol (`backtest/engine.py`), multi-symbol portfolio
(`backtest/portfolio.py`), walk-forward optimizer, and API consumers so every screen
uses ONE capital base and ONE set of definitions:

- Minimum-sample suppression for CAGR (< 90 calendar days), Sharpe, and Sortino
  (< 60 trading days OR < 30 trades when trade count is provided).
- Canonical Indian risk-free rate (`config.RISK_FREE_RATE_PCT`, default 6.5% p.a.).
- No sentinel `99.0` for Profit Factor: returns `None` + `profit_factor_infinite=True`
  + `profit_factor_display="∞"` whenever gross_win > 0 and gross_loss == 0.
- Weekday equity summary preserves Mon-Fri AND automatically includes Saturday /
  Sunday rows whenever special NSE sessions (e.g. Diwali Muhurat / Budget Day) occur.
- Reconciles MTM equity-curve max drawdown (`max_drawdown_pct`) with closed-trade
  realized drawdown (`realized_max_drawdown_pct`) and preserves global peak & trough
  indices when downsampling equity curves for charting.
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any, Dict, List, Optional

from config import config
from core.calendar import session_minutes
from core.historical import parse_timeframe

MIN_CAGR_CALENDAR_DAYS = 90
MIN_SHARPE_TRADING_DAYS = 60
MIN_SHARPE_TRADES = 30

_ALL_WEEKDAY_NAMES = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)


def compute_daily_weekday_summary(
    raw_curve: Optional[List[Dict[str, Any]]],
    initial_capital: float,
) -> List[Dict[str, Any]]:
    """
    Compute authoritative IST trading-day portfolio equity returns grouped by weekday.
    Always includes Monday–Friday; automatically appends Saturday / Sunday when special
    NSE sessions (e.g. Diwali Muhurat Trading or Budget Day Saturday) appear in `raw_curve`.
    """
    day_buckets: Dict[int, List[float]] = {i: [] for i in range(7)}

    if raw_curve:
        eod_equity: Dict[str, float] = {}
        for pt in raw_curve:
            day_key = str(pt.get("date") or "")[:10]
            if len(day_key) == 10 and day_key[4] == "-":
                eod_equity[day_key] = float(pt.get("equity", initial_capital))

        prev_eq = max(1.0, float(initial_capital))
        for d_key in sorted(eod_equity.keys()):
            d_eq = eod_equity[d_key]
            day_ret_pct = ((d_eq - prev_eq) / prev_eq) * 100.0 if prev_eq > 0 else 0.0
            prev_eq = d_eq
            try:
                dow = date.fromisoformat(d_key).weekday()
                if dow in day_buckets:
                    day_buckets[dow].append(day_ret_pct)
            except ValueError:
                pass

    out: List[Dict[str, Any]] = []
    for idx, name in enumerate(_ALL_WEEKDAY_NAMES):
        arr = day_buckets[idx]
        # Always include Mon-Fri; include Sat/Sun only if special trading sessions occurred
        if idx >= 5 and not arr:
            continue
        if not arr:
            out.append(
                {
                    "day": name,
                    "avg": 0.0,
                    "max_profit": 0.0,
                    "max_loss": 0.0,
                    "count": 0,
                    "days": 0,
                    "source": "daily_portfolio_equity_ist",
                }
            )
        else:
            out.append(
                {
                    "day": name,
                    "avg": round(sum(arr) / float(len(arr)), 2),
                    "max_profit": round(max(0.0, max(arr)), 2),
                    "max_loss": round(min(0.0, min(arr)), 2),
                    "count": len(arr),
                    "days": len(arr),
                    "source": "daily_portfolio_equity_ist",
                }
            )
    return out


def compute_trade_summary_stats(
    trades: List[Dict[str, Any]],
    *,
    use_gross: bool = False,
    raw_curve: Optional[List[Dict[str, Any]]] = None,
    initial_capital: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Authoritative backend trade & daily-equity summary statistics.
    - Wins strictly pnl > 0, losses strictly pnl < 0.
    - Never uses a `99.0` sentinel for profit factor: when gross_loss == 0 and gross_win > 0,
      returns `profit_factor = None`, `profit_factor_infinite = True`, `profit_factor_display = "∞"`.
    """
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

    if gross_loss > 0.0:
        pf_val: Optional[float] = round(gross_win / gross_loss, 2)
        pf_inf = False
        pf_display = f"{pf_val:.2f}"
    elif gross_win > 0.0:
        pf_val = None
        pf_inf = True
        pf_display = "∞"
    else:
        pf_val = 0.0
        pf_inf = False
        pf_display = "0.00"

    max_win_streak = 0
    max_loss_streak = 0
    cur_win = 0
    cur_loss = 0
    max_gain = 0.0
    max_loss = 0.0

    cap = max(1.0, float(initial_capital) if initial_capital is not None else float(config.TOTAL_CAPITAL))
    realized_eq = cap
    realized_peak = cap
    realized_max_dd_pct = 0.0
    realized_max_dd_inr = 0.0

    for pnl in vals:
        realized_eq += pnl
        if realized_eq > realized_peak:
            realized_peak = realized_eq
        dd_inr = max(0.0, realized_peak - realized_eq)
        dd_pct = (dd_inr / realized_peak) * 100.0 if realized_peak > 0 else 0.0
        if dd_pct > realized_max_dd_pct:
            realized_max_dd_pct = dd_pct
        if dd_inr > realized_max_dd_inr:
            realized_max_dd_inr = dd_inr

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

    weekday_summary = compute_daily_weekday_summary(raw_curve, cap)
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
        "profit_factor": pf_val,
        "profit_factor_infinite": pf_inf,
        "profit_factor_display": pf_display,
        "max_winning_streak": max_win_streak,
        "max_losing_streak": max_loss_streak,
        "max_gain": round(max_gain, 2),
        "max_loss": round(max_loss, 2),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "avg_trade_pnl": round(avg_trade, 2),
        "realized_max_drawdown_pct": round(realized_max_dd_pct, 2),
        "realized_max_drawdown_inr": round(realized_max_dd_inr, 2),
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


def compute_drawdown_stats(
    raw_curve: List[Dict[str, Any]],
    initial_capital: float,
) -> Dict[str, Any]:
    """Compute exact peak-to-trough MTM drawdown on the full un-downsampled equity curve."""
    cap = max(1.0, float(initial_capital))
    peak_eq = cap
    peak_idx = -1
    max_dd_pct = 0.0
    max_dd_inr = 0.0
    best_peak_eq = cap
    best_trough_eq = cap
    best_peak_idx = -1
    best_trough_idx = -1

    for idx, pt in enumerate(raw_curve):
        eq = float(pt.get("equity", cap))
        if eq > peak_eq:
            peak_eq = eq
            peak_idx = idx
        dd_inr = max(0.0, peak_eq - eq)
        dd_pct = (dd_inr / peak_eq) * 100.0 if peak_eq > 0 else 0.0
        if dd_pct > max_dd_pct:
            max_dd_pct = dd_pct
            max_dd_inr = dd_inr
            best_peak_eq = peak_eq
            best_trough_eq = eq
            best_peak_idx = peak_idx
            best_trough_idx = idx

    return {
        "max_drawdown_pct": round(max_dd_pct, 2),
        "max_drawdown_inr": round(max_dd_inr, 2),
        "max_drawdown_peak_equity": round(best_peak_eq, 2),
        "max_drawdown_trough_equity": round(best_trough_eq, 2),
        "max_drawdown_peak_idx": best_peak_idx,
        "max_drawdown_trough_idx": best_trough_idx,
        "max_drawdown_method": "mtm_equity_curve_peak_to_trough",
    }


def downsample_curve_preserving_extrema(
    raw_curve: List[Dict[str, Any]],
    max_points: int = 180,
    *,
    initial_capital: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """
    Downsample an equity curve for charting while ALWAYS preserving the first point,
    last point, global equity peak, global equity trough, and max-drawdown peak/trough
    indices so the plotted chart reconciles visually with reported Max DD.
    """
    n = len(raw_curve)
    if n <= max_points:
        return list(raw_curve)
    step = max(1, n // max_points)
    keep = set(range(0, n, step))
    keep.add(0)
    keep.add(n - 1)

    # Preserve global max/min equity points
    max_i = max(range(n), key=lambda idx: float(raw_curve[idx].get("equity", 0.0)))
    min_i = min(range(n), key=lambda idx: float(raw_curve[idx].get("equity", 0.0)))
    keep.add(max_i)
    keep.add(min_i)

    # Preserve exact max-drawdown peak and trough points
    cap = float(initial_capital) if initial_capital is not None else float(raw_curve[0].get("equity", 1.0))
    dd_info = compute_drawdown_stats(raw_curve, cap)
    if dd_info["max_drawdown_peak_idx"] >= 0:
        keep.add(dd_info["max_drawdown_peak_idx"])
    if dd_info["max_drawdown_trough_idx"] >= 0:
        keep.add(dd_info["max_drawdown_trough_idx"])

    return [raw_curve[idx] for idx in sorted(keep)]


def compute_sharpe_metrics(
    raw_curve: List[Dict[str, Any]],
    initial_capital: float,
    timeframe: str,
    exchange: str = "NSE",
    *,
    risk_free_rate_pct: Optional[float] = None,
    min_trading_days: int = MIN_SHARPE_TRADING_DAYS,
    trades_count: Optional[int] = None,
    min_trades: int = MIN_SHARPE_TRADES,
) -> Dict[str, Any]:
    """
    Compute statistically sound excess-return Sharpe & Sortino ratios across all timeframes:
    - Uses canonical Indian risk-free rate (`config.RISK_FREE_RATE_PCT`, default 6.5% p.a.).
    - `daily_sharpe_ratio` / `daily_sortino_ratio`: End-of-day resampled excess equity
      returns annualized by `sqrt(252)` (comparable across 1m, 5m, 15m, 1d).
    - `bar_sharpe_ratio`: Bar-frequency excess Sharpe annualized by exact bars per year.
    - Enforces minimum sample guard (`min_trading_days=60` AND, when `trades_count` is
      supplied, `min_trades=30`): suppresses Sharpe & Sortino to `None` with explicit warning.
    """
    rf_pct = float(config.RISK_FREE_RATE_PCT if risk_free_rate_pct is None else risk_free_rate_pct)
    rf_annual = rf_pct / 100.0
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

    # Bar-level returns + EOD resampling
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

    rf_bar = rf_annual / max(1.0, bars_per_year)
    bar_sharpe = 0.0
    if len(bar_rets) >= 2:
        excess_b = [r - rf_bar for r in bar_rets]
        mean_b = sum(excess_b) / float(len(excess_b))
        var_b = sum((r - mean_b) ** 2 for r in excess_b) / float(len(excess_b) - 1)
        std_b = math.sqrt(max(0.0, var_b))
        if std_b > 1e-12:
            bar_sharpe = (mean_b / std_b) * math.sqrt(bars_per_year)

    # Daily-resampled returns (end-of-day equity per trading date)
    daily_rets: List[float] = []
    prev_d_eq = max(1.0, float(initial_capital))
    for d_key in sorted(eod_equity.keys()):
        d_eq = eod_equity[d_key]
        if prev_d_eq > 0:
            daily_rets.append((d_eq - prev_d_eq) / prev_d_eq)
        prev_d_eq = d_eq

    rf_daily = rf_annual / 252.0
    daily_sharpe = 0.0
    daily_sortino: Optional[float] = None
    if len(daily_rets) >= 2:
        excess_d = [r - rf_daily for r in daily_rets]
        mean_d = sum(excess_d) / float(len(excess_d))
        var_d = sum((r - mean_d) ** 2 for r in excess_d) / float(len(excess_d) - 1)
        std_d = math.sqrt(max(0.0, var_d))
        if std_d > 1e-12:
            daily_sharpe = (mean_d / std_d) * math.sqrt(252.0)
        downside_sq = [min(0.0, r) ** 2 for r in excess_d]
        downside_dev = math.sqrt(sum(downside_sq) / float(len(excess_d)))
        if downside_dev > 1e-12:
            daily_sortino = (mean_d / downside_dev) * math.sqrt(252.0)

    trading_days_count = len(eod_equity)
    min_days = max(2, int(min_trading_days))
    min_tr = max(0, int(min_trades))

    suppress_reasons: List[str] = []
    if trading_days_count < min_days:
        suppress_reasons.append(f"{trading_days_count} trading days (< {min_days})")
    if trades_count is not None and min_tr > 0 and int(trades_count) < min_tr:
        suppress_reasons.append(f"{int(trades_count)} trades (< {min_tr})")

    if suppress_reasons:
        reason_text = " and ".join(suppress_reasons)
        warn_msg = (
            f"Backtest sample has {reason_text}; "
            "Sharpe & Sortino ratios are suppressed to avoid small-sample noise."
        )
        return {
            "sharpe_ratio": None,
            "daily_sharpe_ratio": None,
            "bar_sharpe_ratio": None,
            "sortino_ratio": None,
            "daily_sortino_ratio": None,
            "sharpe_suppressed": True,
            "sortino_suppressed": True,
            "sharpe_warning": warn_msg,
            "sharpe_method": f"suppressed_short_sample_lt_{min_days}d_{min_tr}t",
            "sharpe_bars_per_year": round(bars_per_year, 2),
            "trading_days_in_curve": trading_days_count,
            "risk_free_rate_pct": round(rf_pct, 4),
            "min_sharpe_trading_days": min_days,
            "min_sharpe_trades": min_tr,
        }

    headline = daily_sharpe if len(daily_rets) >= 2 else bar_sharpe
    return {
        "sharpe_ratio": round(headline, 2),
        "daily_sharpe_ratio": round(daily_sharpe, 2),
        "bar_sharpe_ratio": round(bar_sharpe, 2),
        "sortino_ratio": round(daily_sortino, 2) if daily_sortino is not None else None,
        "daily_sortino_ratio": round(daily_sortino, 2) if daily_sortino is not None else None,
        "sharpe_suppressed": False,
        "sortino_suppressed": daily_sortino is None,
        "sharpe_warning": None,
        "sharpe_method": "daily_resampled_sqrt252" if len(daily_rets) >= 2 else "exact_session_bars",
        "sharpe_bars_per_year": round(bars_per_year, 2),
        "trading_days_in_curve": trading_days_count,
        "risk_free_rate_pct": round(rf_pct, 4),
        "min_sharpe_trading_days": min_days,
        "min_sharpe_trades": min_tr,
    }


def compute_canonical_backtest_metrics(
    *,
    initial_capital: float,
    final_equity: float,
    raw_curve: List[Dict[str, Any]],
    trades: List[Dict[str, Any]],
    timeframe: str,
    exchange: str = "NSE",
    raw_curve_gross: Optional[List[Dict[str, Any]]] = None,
    risk_free_rate_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Single canonical computation for all backtest summary KPIs (C-10):
    returns CAGR, Sharpe, Sortino, MTM & realized Max DD, trade stats (net & gross),
    monthly equity returns (net & gross), and weekday equity summaries.
    """
    cap = max(1.0, float(initial_capital))
    net_pnl = float(final_equity) - cap
    total_return_pct = (net_pnl / cap) * 100.0

    span_days = 0
    cagr_pct: Optional[float] = None
    cagr_methodology = f"suppressed_short_window_lt_{MIN_CAGR_CALENDAR_DAYS}d"
    sample_warning: Optional[str] = None
    if len(raw_curve) >= 2:
        try:
            start_d = date.fromisoformat(str(raw_curve[0]["date"])[:10])
            end_d = date.fromisoformat(str(raw_curve[-1]["date"])[:10])
            span_days = max(1, (end_d - start_d).days)
            years = max(span_days / 365.25, 1.0 / 252.0)
            if span_days >= MIN_CAGR_CALENDAR_DAYS:
                cagr_pct = round(((max(float(final_equity), 1.0) / cap) ** (1.0 / years) - 1.0) * 100.0, 2)
                cagr_methodology = "compound_annualized_365_25"
            else:
                sample_warning = (
                    f"Backtest duration is {span_days} days (< {MIN_CAGR_CALENDAR_DAYS} days); "
                    "CAGR is suppressed to avoid misleading annualization."
                )
        except Exception:
            cagr_pct = None
            sample_warning = "Could not determine backtest date span; CAGR suppressed."
    else:
        sample_warning = "Insufficient equity curve points to annualize CAGR."

    if sample_warning is None and len(trades) < MIN_SHARPE_TRADES:
        sample_warning = (
            f"Low trade sample ({len(trades)} trades < {MIN_SHARPE_TRADES}); "
            "statistical metrics may lack significance."
        )

    dd_meta = compute_drawdown_stats(raw_curve, cap)
    gross_curve_eff = raw_curve_gross if raw_curve_gross is not None else raw_curve
    sharpe_meta = compute_sharpe_metrics(
        raw_curve,
        cap,
        timeframe,
        exchange=exchange,
        risk_free_rate_pct=risk_free_rate_pct,
        trades_count=len(trades),
    )
    trade_stats = compute_trade_summary_stats(trades, use_gross=False, raw_curve=raw_curve, initial_capital=cap)
    trade_stats_gross = compute_trade_summary_stats(
        trades, use_gross=True, raw_curve=gross_curve_eff, initial_capital=cap
    )
    monthly_returns = compute_monthly_returns(raw_curve, trades, cap)
    monthly_returns_gross = compute_monthly_returns(gross_curve_eff, trades, cap)

    return {
        "final_equity": round(float(final_equity), 2),
        "net_pnl": round(net_pnl, 2),
        "total_return_pct": round(total_return_pct, 2),
        "cagr_pct": cagr_pct,
        "annualized_return_pct": cagr_pct,
        "duration_days": span_days,
        "cagr_methodology": cagr_methodology,
        "sample_warning": sample_warning,
        "max_drawdown_pct": dd_meta["max_drawdown_pct"],
        "max_drawdown_inr": dd_meta["max_drawdown_inr"],
        "max_drawdown_peak_equity": dd_meta["max_drawdown_peak_equity"],
        "max_drawdown_trough_equity": dd_meta["max_drawdown_trough_equity"],
        "max_drawdown_method": dd_meta["max_drawdown_method"],
        "sharpe_ratio": sharpe_meta["sharpe_ratio"],
        "daily_sharpe_ratio": sharpe_meta["daily_sharpe_ratio"],
        "bar_sharpe_ratio": sharpe_meta["bar_sharpe_ratio"],
        "sortino_ratio": sharpe_meta["sortino_ratio"],
        "daily_sortino_ratio": sharpe_meta["daily_sortino_ratio"],
        "sharpe_method": sharpe_meta["sharpe_method"],
        "sharpe_suppressed": sharpe_meta["sharpe_suppressed"],
        "sortino_suppressed": sharpe_meta["sortino_suppressed"],
        "sharpe_warning": sharpe_meta["sharpe_warning"],
        "sharpe_bars_per_year": sharpe_meta["sharpe_bars_per_year"],
        "trading_days_in_curve": sharpe_meta["trading_days_in_curve"],
        "risk_free_rate_pct": sharpe_meta["risk_free_rate_pct"],
        **trade_stats,
        "stats_net": trade_stats,
        "stats_gross": trade_stats_gross,
        "monthly_returns": monthly_returns,
        "monthly_returns_gross": monthly_returns_gross,
    }


__all__ = [
    "MIN_CAGR_CALENDAR_DAYS",
    "MIN_SHARPE_TRADES",
    "MIN_SHARPE_TRADING_DAYS",
    "compute_canonical_backtest_metrics",
    "compute_daily_weekday_summary",
    "compute_drawdown_stats",
    "compute_monthly_returns",
    "compute_sharpe_metrics",
    "compute_trade_summary_stats",
    "downsample_curve_preserving_extrema",
]
