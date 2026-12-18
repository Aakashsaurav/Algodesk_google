"""
discover/catalog.py
===================
Streak-style Discover Marketplace Catalog mixing:
1. Visual Block Scanners & Strategies (editable in UI, 1-click Backtest / Deploy / Clone)
2. Advanced Custom Python `.py` Scanners & Strategies (MTF Support & Resistance,
   VCP Contraction, Supertrend, RSI Reversion, EMA Crossover)
3. Multi-Leg Options Templates (Iron Condor, Bull Call Spread, Short Strangle)
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional


_DISCOVER_ITEMS: List[Dict[str, Any]] = [
    {
        "id": "disc_py_rs_supertrend_rsi_horizontal_breakout",
        "category": "strategy",
        "mode": "python",
        "name": "RS_Supertrend_RSI_Horizontal_Breakout",
        "tagline": "Long-only breakout: RS(55) > 0 vs NIFTY 50, Wilder RSI(14) > 50, bullish Supertrend(10, HL2, 3), confirmed 10/3 swing-high resistance freeze & close breakout; exits when any 2 of 3 filters fail.",
        "timeframe": "1day",
        "segment": "equity_delivery",
        "tags": ["Relative Strength", "Horizontal Breakout", "Supertrend + RSI"],
        "target_id": "rs_supertrend_rsi_horizontal_breakout",
        "default_symbols": ["RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "SBIN", "LT", "BHARTIARTL"],
        "stop_loss_pct": 0.0,
        "take_profit_pct": 0.0,
        "max_open_positions": 1,
        "side": "BUY",
    },
    {
        "id": "disc_py_rs_supertrend_rsi_horizontal_breakout_2",
        "category": "strategy",
        "mode": "python",
        "name": "RS_Supertrend_RSI_Horizontal_Breakout_2",
        "tagline": "Long-only breakout v2: RS(55) > 0 vs NIFTY 50, Wilder RSI(14) > 50, bullish Supertrend(10, HL2, 3), enters whenever close is strictly above frozen 10/3 resistance (including already-above bars); exits when any 2 of 3 filters fail.",
        "timeframe": "1day",
        "segment": "equity_delivery",
        "tags": ["Relative Strength", "Horizontal Breakout", "Supertrend + RSI"],
        "target_id": "rs_supertrend_rsi_horizontal_breakout_2",
        "default_symbols": ["RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "SBIN", "LT", "BHARTIARTL"],
        "stop_loss_pct": 0.0,
        "take_profit_pct": 0.0,
        "max_open_positions": 1,
        "side": "BUY",
    },
    {
        "id": "disc_py_range_breakout_volume_surge",
        "category": "strategy",
        "mode": "python",
        "name": "Range Breakout (Volume Surge)",
        "tagline": "Volume > 3x SMA(15) breakout above 15-bar High or below 15-bar Low. 0.5% SL, 5% TP, +0.3% breakeven + 0.1% step-trail, 15:10 intraday open square-off.",
        "timeframe": "5minute",
        "segment": "equity_intraday",
        "tags": ["Volume Breakout", "Step-Trail SL", "Intraday & Swing"],
        "target_id": "range_breakout_volume_surge",
        "default_symbols": ["RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "SBIN", "LT", "BHARTIARTL"],
        "stop_loss_pct": 0.5,
        "take_profit_pct": 5.0,
        "trail_trigger_pct": 0.3,
        "trail_step_pct": 0.1,
        "intraday_square_off_time": "15:10",
        "allocation_mode": "fixed_capital",
        "capital_per_trade": 100000.0,
        "max_open_positions": 5,
        "side": "BOTH",
        "short_intraday_only": True,
    },
    {
        "id": "disc_ema_rsi_momentum",
        "category": "strategy",
        "mode": "visual",
        "name": "EMA 20/50 Crossover + RSI Momentum",
        "tagline": "Classic institutional trend follower using EMA(20) crossing above EMA(50) confirmed by RSI(14) > 55.",
        "timeframe": "1day",
        "segment": "equity_delivery",
        "tags": ["Trend Following", "Visual Blocks", "Swing"],
        "target_id": "vis_ema_rsi_momentum",
        "default_symbols": ["RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK"],
        "stop_loss_pct": 4.0,
        "take_profit_pct": 12.0,
    },
    {
        "id": "disc_supertrend_adx",
        "category": "strategy",
        "mode": "visual",
        "name": "Supertrend + ADX Intraday Directional",
        "tagline": "Captures intraday momentum surges on 15m bars only when ADX(14) confirms trend strength above 22.",
        "timeframe": "15minute",
        "segment": "equity_intraday",
        "tags": ["Intraday Breakout", "Visual Blocks", "ADX"],
        "target_id": "vis_supertrend_adx",
        "default_symbols": ["HDFCBANK", "ICICIBANK", "SBIN", "AXISBANK", "KOTAKBANK"],
        "stop_loss_pct": 1.5,
        "take_profit_pct": 3.5,
    },
    {
        "id": "disc_py_ema_crossover",
        "category": "strategy",
        "mode": "python",
        "name": "Fast/Slow EMA Crossover (Python Plugin)",
        "tagline": "Editable Python strategy plugin supporting custom fast/slow EMA periods and O(N) TA-Lib acceleration.",
        "timeframe": "1day",
        "segment": "equity_delivery",
        "tags": ["Trend Following", "Python (.py)", "Portfolio"],
        "target_id": "ema_crossover",
        "default_symbols": ["RELIANCE", "TCS", "INFY", "LT", "BHARTIARTL"],
        "stop_loss_pct": 5.0,
        "take_profit_pct": 12.0,
    },
    {
        "id": "disc_py_supertrend",
        "category": "strategy",
        "mode": "python",
        "name": "ATR Supertrend Flip (Python Plugin)",
        "tagline": "Python implementation of ATR-based Supertrend reversals with configurable period and band multiplier.",
        "timeframe": "15minute",
        "segment": "equity_intraday",
        "tags": ["Momentum", "Python (.py)", "ATR"],
        "target_id": "supertrend_trend",
        "default_symbols": ["SBIN", "ICICIBANK", "TATAMOTORS", "AXISBANK"],
        "stop_loss_pct": 2.0,
        "take_profit_pct": 5.0,
    },
    {
        "id": "disc_py_rsi_reversion",
        "category": "strategy",
        "mode": "python",
        "name": "RSI Oversold Rebound (Python Plugin)",
        "tagline": "Counter-trend mean reversion entering extreme RSI dips and exiting on mean recovery.",
        "timeframe": "1day",
        "segment": "equity_delivery",
        "tags": ["Mean Reversion", "Python (.py)", "RSI"],
        "target_id": "rsi_mean_reversion",
        "default_symbols": ["TCS", "INFY", "WIPRO", "HCLTECH", "TECHM"],
        "stop_loss_pct": 4.0,
        "take_profit_pct": 8.0,
    },
    {
        "id": "disc_scan_mtf_sr",
        "category": "screen",
        "mode": "python",
        "name": "Multi-Timeframe Support & Resistance Scanner",
        "tagline": "Advanced Python scanner using confirmed fractal pivots, ATR clustering, 0–100 zone strength scoring, and 5m–1w confluence.",
        "timeframe": "1day",
        "segment": "equity_delivery",
        "tags": ["Price Action", "Python (.py)", "MTF S&R"],
        "target_id": "support_resistance",
        "default_symbols": ["RELIANCE", "TCS", "HDFCBANK", "INFY"],
    },
    {
        "id": "disc_scan_vcp",
        "category": "screen",
        "mode": "python",
        "name": "VCP Volatility Contraction Scanner",
        "tagline": "Minervini-style volatility contraction detector identifying tight range squeezes near 50-day highs.",
        "timeframe": "1day",
        "segment": "equity_delivery",
        "tags": ["Breakout", "Python (.py)", "VCP"],
        "target_id": "vcp_contraction",
        "default_symbols": ["RELIANCE", "LT", "BHARTIARTL", "SUNPHARMA"],
    },
    {
        "id": "disc_scan_vis_rsi_vol",
        "category": "screen",
        "mode": "visual",
        "name": "RSI Momentum + 1.5x Volume Surge",
        "tagline": "Visual block scanner catching liquid equities above EMA(20) with RSI > 60 and institutional volume.",
        "timeframe": "1day",
        "segment": "equity_intraday",
        "tags": ["Breakout", "Visual Blocks", "Volume"],
        "target_id": "vis_scan_rsi_breakout",
        "default_symbols": ["RELIANCE", "TCS", "SBIN", "ITC"],
    },
    {
        "id": "disc_opt_iron_condor",
        "category": "options",
        "mode": "options",
        "name": "NIFTY Weekly Iron Condor (Defined Risk)",
        "tagline": "Sell OTM Call & Put (+200 / -200 pts) hedged with wings (+400 / -400 pts) for theta decay in rangebound regimes.",
        "timeframe": "15minute",
        "segment": "equity_options",
        "tags": ["Options Income", "Defined Risk", "NIFTY"],
        "target_id": "iron_condor",
        "default_spot": 24200,
        "default_step": 100,
        "default_lot_size": 75,
    },
    {
        "id": "disc_opt_bull_call",
        "category": "options",
        "mode": "options",
        "name": "BANKNIFTY Bull Call Spread",
        "tagline": "Buy ATM Call and sell OTM Call (+200 pts) to cap debit outlay while capturing upside breakouts.",
        "timeframe": "15minute",
        "segment": "equity_options",
        "tags": ["Options Directional", "Debit Spread", "BANKNIFTY"],
        "target_id": "bull_call_spread",
        "default_spot": 51800,
        "default_step": 100,
        "default_lot_size": 30,
    },
]


def list_discover_catalog(
    category: Optional[str] = None,
    mode: Optional[str] = None,
    kind: Optional[str] = None,
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for raw in _DISCOVER_ITEMS:
        name_l = str(raw.get("name") or "").strip().lower()
        if name_l in {"test strategy", "test", "dummy strategy", "untitled"}:
            continue
        item = dict(raw)
        item.setdefault("illustrative_template", True)
        item.setdefault("template_badge", "Illustrative Template · Backtest Only")
        item.setdefault(
            "disclaimer",
            "Educational template for historical research only — past backtest results do not guarantee future performance.",
        )
        items.append(item)
    eff_cat = (category or kind or "").strip().lower()
    if eff_cat and eff_cat != "all":
        items = [x for x in items if x["category"].lower() == eff_cat]
    eff_mode = (mode or "").strip().lower()
    if eff_mode and eff_mode != "all":
        items = [x for x in items if x["mode"].lower() == eff_mode]
    return items


__all__ = ["list_discover_catalog"]
