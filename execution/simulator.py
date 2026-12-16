"""
execution/simulator.py
======================
Canonical execution cost, liquidity-tier slippage, stop-market slippage,
volume participation, and marketable-limit protection simulator shared by:
  - backtest/engine.py (single-symbol backtester)
  - backtest/portfolio.py (portfolio & multi-symbol backtester)
  - execution/oms.py (PaperExecutionAdapter)
  - deploy/manager.py (live marketable-limit & protective stop pricing)

Eliminates optimistic zero-cost backtest defaults (C-05) and ensures Paper
trading rehearses the exact same fill mechanics as Backtest and Live (C-06).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Set

from config import config


def _round_to_tick(price: float, tick_size: Optional[float] = None, mode: str = "nearest") -> float:
    px = float(price)
    if not math.isfinite(px) or px <= 0.0:
        return round(px, 2) if math.isfinite(px) else 0.0
    tick = float(tick_size if tick_size is not None else config.DEFAULT_TICK_SIZE)
    if tick <= 0.0 or not math.isfinite(tick):
        return round(px, 2)
    t = Decimal(str(tick))
    p = Decimal(str(round(px, 8)))
    ticks = p / t
    nearest_int = ticks.to_integral_value(rounding=ROUND_HALF_UP)
    if abs(ticks - nearest_int) <= Decimal("1e-6"):
        snapped = nearest_int * t
    elif mode == "floor":
        snapped = ticks.to_integral_value(rounding=ROUND_FLOOR) * t
    elif mode == "ceil":
        snapped = ticks.to_integral_value(rounding=ROUND_CEILING) * t
    else:
        snapped = nearest_int * t
    if snapped <= Decimal("0"):
        snapped = t
    return float(snapped)


def round_fill_price(price: float, side: str, tick_size: Optional[float] = None) -> float:
    s = str(side or "BUY").strip().upper()
    return _round_to_tick(price, tick_size=tick_size, mode="ceil" if s == "BUY" else "floor")

# Realistic NSE defaults (C-05 / C-06)
DEFAULT_EXECUTION_PROFILE = "realistic_nse"
DEFAULT_REALISTIC_SLIPPAGE_BPS = 3.0
DEFAULT_REALISTIC_SPREAD_BPS = 5.0
DEFAULT_REALISTIC_VOLUME_CAP_PCT = 2.0
DEFAULT_STOP_SLIPPAGE_MULTIPLIER = 1.5
DEFAULT_MIN_STOP_SLIPPAGE_BPS = 3.0

# Marketable limit protection bands for live orders (C-03)
DEFAULT_EQUITY_MARKET_PROTECTION_PCT = 0.5
DEFAULT_DERIVATIVE_MARKET_PROTECTION_PCT = 1.0
EMERGENCY_FLATTEN_PROTECTION_PCT = 2.0

EXECUTION_PROFILES: Dict[str, Dict[str, Any]] = {
    "realistic_nse": {
        "id": "realistic_nse",
        "label": "Realistic NSE (Default)",
        "slippage_bps": DEFAULT_REALISTIC_SLIPPAGE_BPS,
        "spread_bps": DEFAULT_REALISTIC_SPREAD_BPS,
        "max_volume_participation_pct": DEFAULT_REALISTIC_VOLUME_CAP_PCT,
        "stop_slippage_multiplier": DEFAULT_STOP_SLIPPAGE_MULTIPLIER,
        "min_stop_slippage_bps": DEFAULT_MIN_STOP_SLIPPAGE_BPS,
        "use_liquidity_tiers": True,
        "description": "3 bps large-cap / 8 bps mid-cap / 15 bps small-cap slippage, 5 bps spread, 2% bar volume cap, and adverse stop-market slippage.",
    },
    "conservative_intraday": {
        "id": "conservative_intraday",
        "label": "Conservative Intraday",
        "slippage_bps": 5.0,
        "spread_bps": 8.0,
        "max_volume_participation_pct": 1.0,
        "stop_slippage_multiplier": 2.0,
        "min_stop_slippage_bps": 5.0,
        "use_liquidity_tiers": True,
        "description": "5 bps base slippage, 8 bps spread, 1% bar volume cap, and 2x adverse stop slippage for fast intraday strategies.",
    },
    "zero": {
        "id": "zero",
        "label": "Zero Friction (Research Only)",
        "slippage_bps": 0.0,
        "spread_bps": 0.0,
        "max_volume_participation_pct": 0.0,
        "stop_slippage_multiplier": 1.0,
        "min_stop_slippage_bps": 0.0,
        "use_liquidity_tiers": False,
        "description": "Zero slippage, zero spread, and uncapped volume participation (idealized baseline only).",
    },
}

# Curated NSE NIFTY 50 large-cap liquid universe (3 bps baseline)
NIFTY_50_LARGE_CAP: Set[str] = {
    "ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK",
    "BAJAJ-AUTO", "BAJFINANCE", "BAJAJFINSV", "BEL", "BHARTIARTL",
    "BPCL", "BRITANNIA", "CIPLA", "COALINDIA", "DRREDDY",
    "EICHERMOT", "GRASIM", "HCLTECH", "HDFCBANK", "HDFCLIFE",
    "HEROMOTOCO", "HINDALCO", "HINDUNILVR", "ICICIBANK", "INDUSINDBK",
    "INFY", "ITC", "JSWSTEEL", "KOTAKBANK", "LT",
    "M&M", "MARUTI", "NESTLEIND", "NTPC", "ONGC",
    "POWERGRID", "RELIANCE", "SBILIFE", "SBIN", "SHRIRAMFIN",
    "SUNPHARMA", "TATACONSUM", "TATAMOTORS", "TATASTEEL", "TCS",
    "TECHM", "TITAN", "TRENT", "ULTRACEMCO", "WIPRO",
    # Major liquid index underlyings
    "NIFTY", "NIFTY50", "BANKNIFTY", "FINNIFTY", "SENSEX",
}

# Curated NSE NIFTY Next 50 / liquid mid-cap universe (8 bps baseline)
NSE_MID_CAP_LIQUID: Set[str] = {
    "ABB", "ADANIENSOL", "ADANIGREEN", "ADANIPOWER", "AMBUJACEM",
    "ATGL", "AUROPHARMA", "BAJAJHLDNG", "BANKBARODA", "BERGEPAINT",
    "BHEL", "BOSCHLTD", "CANBK", "CGPOWER", "CHOLAFIN",
    "COLPAL", "CONCOR", "CUMMINSIND", "DABUR", "DIVISLAB",
    "DLF", "DMART", "GAIL", "GODREJCP", "HAL",
    "HAVELLS", "ICICIGI", "ICICIPRULI", "INDHOTEL", "INDIGO",
    "IOC", "IRCTC", "IRFC", "JINDALSTEL", "JIOFIN",
    "LICI", "LODHA", "LTIM", "LUPIN", "MARICO",
    "MOTHERSON", "NAUKRI", "NHPC", "OFSS", "PAGEIND",
    "PFC", "PIDILITIND", "PNB", "POLYCAB", "RECLTD",
    "SBICARD", "SHREECEM", "SIEMENS", "SRF", "TORNTPHARM",
    "TRENT", "TVSMOTOR", "UNIONBANK", "UNITDSPR", "VBL",
    "VEDL", "ZOMATO", "ZYDUSLIFE",
}

LIQUIDITY_TIER_PARAMS: Dict[str, Dict[str, float]] = {
    "large_cap": {"slippage_bps": 3.0, "spread_bps": 5.0},
    "derivatives": {"slippage_bps": 5.0, "spread_bps": 8.0},
    "mid_cap": {"slippage_bps": 8.0, "spread_bps": 10.0},
    "small_cap": {"slippage_bps": 15.0, "spread_bps": 18.0},
}


@dataclass(frozen=True, slots=True)
class ExecutionSettings:
    profile: str
    slippage_bps: float
    spread_bps: float
    max_volume_participation_pct: float
    stop_slippage_multiplier: float
    min_stop_slippage_bps: float
    use_liquidity_tiers: bool
    liquidity_tier: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "profile": self.profile,
            "slippage_bps": round(float(self.slippage_bps), 2),
            "spread_bps": round(float(self.spread_bps), 2),
            "max_volume_participation_pct": round(float(self.max_volume_participation_pct), 2),
            "stop_slippage_multiplier": round(float(self.stop_slippage_multiplier), 2),
            "min_stop_slippage_bps": round(float(self.min_stop_slippage_bps), 2),
            "use_liquidity_tiers": bool(self.use_liquidity_tiers),
            "liquidity_tier": self.liquidity_tier,
        }


@dataclass(frozen=True, slots=True)
class SimulatedFillResult:
    filled_qty: int
    remaining_qty: int
    fill_price: float
    slippage_bps: float
    spread_bps: float
    total_adverse_bps: float
    liquidity_tier: str
    is_partial: bool


def classify_liquidity_tier(
    symbol: str,
    *,
    exchange: str = "NSE",
    segment: str = "EQUITY",
) -> str:
    """Classify an Indian exchange symbol into large_cap / mid_cap / small_cap / derivatives."""
    sym_u = (symbol or "").strip().upper()
    exch_u = (exchange or "NSE").strip().upper()
    seg_u = (segment or "EQUITY").strip().upper()
    if exch_u in {"NFO", "BFO", "MCX"} or seg_u in {"FUT", "OPT", "FO", "FNO", "FUTURES", "OPTIONS", "NSE_FO", "MCX_FO"}:
        return "derivatives"
    if sym_u in NIFTY_50_LARGE_CAP:
        return "large_cap"
    if sym_u in NSE_MID_CAP_LIQUID:
        return "mid_cap"
    return "small_cap"


def resolve_execution_settings(
    *,
    execution_profile: Optional[str] = None,
    charges_profile: Optional[str] = "zerodha",
    slippage_bps: Optional[float] = None,
    spread_bps: Optional[float] = None,
    max_volume_participation_pct: Optional[float] = None,
    symbol: str = "",
    exchange: str = "NSE",
    segment: str = "EQUITY",
) -> ExecutionSettings:
    """
    Resolve effective execution realism parameters.
    - Defaults to `realistic_nse` (3 bps large-cap / 8 bps mid-cap / 15 bps small-cap slippage,
      5 bps spread, 2% volume participation cap, adverse stop-market slippage).
    - When `charges_profile == 'zero'` and no explicit execution_profile or non-zero friction
      parameter is supplied, selects `zero` so zero-cost math verification stays deterministic.
    - Explicit numeric overrides (`slippage_bps=0.0`, etc.) are always honored.
    """
    prof_key = (execution_profile or "").strip().lower()
    chg_key = (charges_profile or "zerodha").strip().lower()

    if not prof_key:
        if (
            chg_key == "zero"
            and (slippage_bps is None or float(slippage_bps) == 0.0)
            and (spread_bps is None or float(spread_bps) == 0.0)
            and (max_volume_participation_pct is None or float(max_volume_participation_pct) == 0.0)
        ):
            prof_key = "zero"
        else:
            prof_key = DEFAULT_EXECUTION_PROFILE

    if prof_key not in EXECUTION_PROFILES:
        prof_key = DEFAULT_EXECUTION_PROFILE
    base = EXECUTION_PROFILES[prof_key]

    tier = classify_liquidity_tier(symbol, exchange=exchange, segment=segment)
    tier_cfg = LIQUIDITY_TIER_PARAMS.get(tier, LIQUIDITY_TIER_PARAMS["large_cap"])

    use_tiers = bool(base["use_liquidity_tiers"])
    if slippage_bps is not None:
        eff_slip = max(0.0, float(slippage_bps))
        # Explicit numeric slippage overrides liquidity-tier slippage
        tier_slip_applied = False
    else:
        scale = float(base["slippage_bps"]) / DEFAULT_REALISTIC_SLIPPAGE_BPS if DEFAULT_REALISTIC_SLIPPAGE_BPS > 0 else 1.0
        eff_slip = round(tier_cfg["slippage_bps"] * scale, 2) if (use_tiers and symbol) else float(base["slippage_bps"])
        tier_slip_applied = use_tiers and bool(symbol)

    if spread_bps is not None:
        eff_spread = max(0.0, float(spread_bps))
    else:
        scale = float(base["spread_bps"]) / DEFAULT_REALISTIC_SPREAD_BPS if DEFAULT_REALISTIC_SPREAD_BPS > 0 else 1.0
        eff_spread = round(tier_cfg["spread_bps"] * scale, 2) if (use_tiers and symbol) else float(base["spread_bps"])

    if max_volume_participation_pct is not None:
        eff_vol_cap = max(0.0, min(100.0, float(max_volume_participation_pct)))
    else:
        eff_vol_cap = float(base["max_volume_participation_pct"])

    # If user explicitly passed zero for both slippage and spread, also zero out stop slippage
    if slippage_bps is not None and float(slippage_bps) == 0.0 and (spread_bps is None or float(spread_bps) == 0.0):
        eff_stop_mult = 1.0
        eff_min_stop = 0.0
    else:
        eff_stop_mult = float(base["stop_slippage_multiplier"])
        eff_min_stop = float(base["min_stop_slippage_bps"]) if (eff_slip > 0.0 or eff_spread > 0.0) else 0.0

    return ExecutionSettings(
        profile=prof_key,
        slippage_bps=eff_slip,
        spread_bps=eff_spread,
        max_volume_participation_pct=eff_vol_cap,
        stop_slippage_multiplier=eff_stop_mult,
        min_stop_slippage_bps=eff_min_stop,
        use_liquidity_tiers=tier_slip_applied or (use_tiers and slippage_bps is None),
        liquidity_tier=tier,
    )


_TIER_DISPLAY_LABELS: Dict[str, str] = {
    "large_cap": "Large-Cap",
    "mid_cap": "Mid-Cap",
    "small_cap": "Small-Cap",
    "derivatives": "Derivatives",
}


def describe_trade_slippage(
    exec_settings: ExecutionSettings,
    *,
    entry_slippage_cost: float,
    exit_slippage_cost: float,
    exit_reason: str = "",
    pre_slipped: bool = False,
) -> Dict[str, Any]:
    """Build transparent per-trade slippage attribution fields and a human-readable explanation."""
    slip_bps = round(max(0.0, float(exec_settings.slippage_bps or 0.0)), 2)
    spr_bps = round(max(0.0, float(exec_settings.spread_bps or 0.0)), 2)
    ent_slip = round(max(0.0, float(entry_slippage_cost or 0.0)), 2)
    ext_slip = round(max(0.0, float(exit_slippage_cost or 0.0)), 2)
    prof = str(exec_settings.profile or DEFAULT_EXECUTION_PROFILE)
    tier = str(exec_settings.liquidity_tier or "large_cap")
    tier_lbl = _TIER_DISPLAY_LABELS.get(tier, tier.replace("_", " ").title())
    stop_mult = float(exec_settings.stop_slippage_multiplier or 1.0)
    stop_applied = bool(pre_slipped and (stop_mult > 1.0 or float(exec_settings.min_stop_slippage_bps or 0.0) > 0.0))

    if slip_bps <= 0.0 and spr_bps <= 0.0 and not stop_applied:
        reason = "0 bps (Zero Friction profile)" if prof == "zero" else "0 bps (Custom slippage disabled)"
    else:
        source_lbl = f"{tier_lbl} auto" if exec_settings.use_liquidity_tiers else ("Zero profile" if prof == "zero" else "Custom rate")
        parts: List[str] = []
        if slip_bps > 0.0:
            parts.append(f"{slip_bps:g} bps/leg ({source_lbl} · Entry ₹{ent_slip:,.2f} + Exit ₹{ext_slip:,.2f})")
        else:
            parts.append(f"0 bps impact ({source_lbl})")
        if spr_bps > 0.0:
            parts.append(f"{spr_bps / 2.0:g} bps/leg half-spread in fills")
        if stop_applied:
            reason_tag = str(exit_reason or "STOP").replace("_", " ")
            parts.append(f"{stop_mult:g}× stop-market exit slip ({reason_tag})")
        reason = " + ".join(parts)

    return {
        "entry_slippage_cost": ent_slip,
        "exit_slippage_cost": ext_slip,
        "slippage_bps": slip_bps,
        "spread_bps": spr_bps,
        "liquidity_tier": tier,
        "execution_profile": prof,
        "stop_slippage_applied": stop_applied,
        "slippage_reason": reason,
    }


def compute_stop_fill_price(
    trigger_price: float,
    exit_side: str,
    *,
    tick_size: float = config.DEFAULT_TICK_SIZE,
    slippage_bps: float = DEFAULT_REALISTIC_SLIPPAGE_BPS,
    spread_bps: float = DEFAULT_REALISTIC_SPREAD_BPS,
    stop_slippage_multiplier: float = DEFAULT_STOP_SLIPPAGE_MULTIPLIER,
    min_stop_slippage_bps: float = DEFAULT_MIN_STOP_SLIPPAGE_BPS,
    is_intraday: bool = False,
    bar_open: Optional[float] = None,
    bar_low: Optional[float] = None,
    bar_high: Optional[float] = None,
    entered_same_bar: bool = False,
) -> float:
    """
    Compute realistic stop-market exit fill price (C-05 / C-06):
    1. Respects opening gaps through the stop (never fills inside the gap).
    2. Applies adverse stop-market slippage (stop orders execute as market orders
       after trigger, so they slip through the trigger level rather than filling at
       exact trigger).
    3. Snaps adversely to exchange tick size via `round_fill_price`.
    """
    side_u = (exit_side or "SELL").strip().upper()
    is_buy_cover = side_u in {"BUY", "COVER"}
    base_px = float(trigger_price)
    if bar_open is not None and not entered_same_bar:
        if is_buy_cover and float(bar_open) > base_px:
            base_px = float(bar_open)
        elif (not is_buy_cover) and float(bar_open) < base_px:
            base_px = float(bar_open)

    raw_stop_bps = 0.0
    if float(slippage_bps or 0.0) > 0.0 or float(min_stop_slippage_bps or 0.0) > 0.0:
        scaled = max(float(min_stop_slippage_bps or 0.0), float(slippage_bps or 0.0) * float(stop_slippage_multiplier or 1.0))
        if is_intraday:
            scaled += 2.0
        raw_stop_bps = scaled
    half_spread_bps = max(0.0, float(spread_bps or 0.0)) / 2.0
    total_adverse_rate = (raw_stop_bps + half_spread_bps) / 10000.0

    if total_adverse_rate <= 0.0:
        return round_fill_price(base_px, side_u, tick_size=tick_size)

    slipped = base_px * (1.0 + total_adverse_rate) if is_buy_cover else base_px * (1.0 - total_adverse_rate)
    # Keep intraday/daily bar stop slippage bounded by a sensible bar-range cushion while ensuring adverse fill
    if is_buy_cover and bar_high is not None and float(bar_high) > base_px:
        # Don't artificially cap below trigger; allow up to bar_high + 1 tick if bar spiked right through
        slipped = min(slipped, max(float(bar_high), base_px + max(float(tick_size or 0.05), base_px * total_adverse_rate)))
    elif (not is_buy_cover) and bar_low is not None and float(bar_low) < base_px:
        slipped = max(slipped, min(float(bar_low), base_px - max(float(tick_size or 0.05), base_px * total_adverse_rate)))

    snapped = round_fill_price(max(float(tick_size or 0.05), slipped), side_u, tick_size=tick_size)
    # Guarantee at least 1 tick adverse movement when realistic stop slippage is active
    ts = float(tick_size or config.DEFAULT_TICK_SIZE)
    if raw_stop_bps > 0.0 and ts > 0:
        if is_buy_cover and snapped <= base_px:
            snapped = round_fill_price(base_px + ts, side_u, tick_size=ts)
        elif (not is_buy_cover) and snapped >= base_px:
            snapped = round_fill_price(max(ts, base_px - ts), side_u, tick_size=ts)
    return snapped


def compute_marketable_limit_price(
    side: str,
    reference_price: float,
    *,
    protection_pct: float = DEFAULT_EQUITY_MARKET_PROTECTION_PCT,
    tick_size: float = config.DEFAULT_TICK_SIZE,
) -> float:
    """
    Compute a tick-aligned marketable LIMIT price with protection band (C-03):
    - BUY / COVER: LTP * (1 + protection_pct / 100), rounded UP to exchange tick
    - SELL / SHORT: LTP * (1 - protection_pct / 100), rounded DOWN to exchange tick
    Prevents runaway fills from naked MARKET orders in illiquid stocks or F&O.
    """
    ref = float(reference_price or 0.0)
    if ref <= 0:
        return 0.0
    side_u = (side or "BUY").strip().upper()
    band = max(0.05, min(20.0, float(protection_pct or DEFAULT_EQUITY_MARKET_PROTECTION_PCT))) / 100.0
    raw = ref * (1.0 + band) if side_u in {"BUY", "COVER"} else max(float(tick_size or 0.05), ref * (1.0 - band))
    return round_fill_price(raw, side_u, tick_size=tick_size)


def simulate_order_fill(
    side: str,
    reference_price: float,
    quantity: int,
    *,
    symbol: str = "",
    exchange: str = "NSE",
    segment: str = "EQUITY",
    tick_size: float = config.DEFAULT_TICK_SIZE,
    lot_size: int = 1,
    slippage_bps: Optional[float] = None,
    spread_bps: Optional[float] = None,
    max_volume_participation_pct: float = DEFAULT_REALISTIC_VOLUME_CAP_PCT,
    bar_volume: int = 0,
    is_stop_trigger: bool = False,
    is_intraday: bool = False,
    stop_slippage_multiplier: float = DEFAULT_STOP_SLIPPAGE_MULTIPLIER,
    min_stop_slippage_bps: float = DEFAULT_MIN_STOP_SLIPPAGE_BPS,
    partial_fill_ratio: float = 1.0,
    depth: Optional[Any] = None,
) -> SimulatedFillResult:
    """
    Canonical fill simulation shared by PaperExecutionAdapter and backtest validation.
    Applies:
      - Market depth walk when L5/L30 depth is provided
      - Liquidity-tier slippage + half-spread + stop-market multiplier
      - Bar-volume participation cap & lot-size flooring
      - Exchange tick-size adverse rounding
    """
    side_u = (side or "BUY").strip().upper()
    is_buy = side_u in {"BUY", "COVER"}
    req_qty = max(0, int(quantity or 0))
    lot = max(1, int(lot_size or 1))
    ts = float(tick_size or config.DEFAULT_TICK_SIZE)
    tier = classify_liquidity_tier(symbol, exchange=exchange, segment=segment)
    tier_cfg = LIQUIDITY_TIER_PARAMS.get(tier, LIQUIDITY_TIER_PARAMS["large_cap"])

    eff_slip = float(slippage_bps) if slippage_bps is not None else float(tier_cfg["slippage_bps"])
    eff_spread = float(spread_bps) if spread_bps is not None else float(tier_cfg["spread_bps"])

    # Volume participation cap & partial fill ratio
    fill_qty = req_qty
    if bar_volume > 0 and max_volume_participation_pct > 0:
        vol_cap = max(lot, int(bar_volume * (float(max_volume_participation_pct) / 100.0)))
        if lot > 1:
            vol_cap = max(lot, (vol_cap // lot) * lot)
        fill_qty = min(fill_qty, vol_cap)
    if partial_fill_ratio < 0.999 and fill_qty > lot:
        fill_qty = max(lot, int(fill_qty * float(partial_fill_ratio)))
        if lot > 1:
            fill_qty = max(lot, (fill_qty // lot) * lot)

    if depth is not None and hasattr(depth, "walk_book"):
        try:
            walked = depth.walk_book(side_u, fill_qty)
            if int(walked.get("filled_qty") or 0) > 0 and float(walked.get("vwap") or 0.0) > 0:
                w_qty = int(walked["filled_qty"])
                if lot > 1:
                    w_qty = (w_qty // lot) * lot
                if w_qty > 0:
                    w_px = round_fill_price(float(walked["vwap"]), side_u, tick_size=ts)
                    w_slip = float(walked.get("slippage_bps") or 0.0)
                    return SimulatedFillResult(
                        filled_qty=w_qty,
                        remaining_qty=max(0, req_qty - w_qty),
                        fill_price=w_px,
                        slippage_bps=round(w_slip, 2),
                        spread_bps=round(float(getattr(depth, "spread_bps", 0.0) or 0.0), 2),
                        total_adverse_bps=round(w_slip, 2),
                        liquidity_tier=tier,
                        is_partial=w_qty < req_qty,
                    )
        except Exception:
            pass

    if is_stop_trigger:
        fill_px = compute_stop_fill_price(
            reference_price,
            side_u,
            tick_size=ts,
            slippage_bps=eff_slip,
            spread_bps=eff_spread,
            stop_slippage_multiplier=stop_slippage_multiplier,
            min_stop_slippage_bps=min_stop_slippage_bps,
            is_intraday=is_intraday,
        )
        adverse_bps = (
            ((fill_px - reference_price) / reference_price) * 10000.0
            if is_buy
            else ((reference_price - fill_px) / reference_price) * 10000.0
        ) if reference_price > 0 else 0.0
    else:
        adverse_bps = eff_slip + (eff_spread / 2.0)
        rate = adverse_bps / 10000.0
        raw_px = reference_price * (1.0 + rate) if is_buy else max(ts, reference_price * (1.0 - rate))
        fill_px = round_fill_price(raw_px, side_u, tick_size=ts)

    return SimulatedFillResult(
        filled_qty=fill_qty,
        remaining_qty=max(0, req_qty - fill_qty),
        fill_price=fill_px,
        slippage_bps=round(eff_slip, 2),
        spread_bps=round(eff_spread, 2),
        total_adverse_bps=round(max(0.0, adverse_bps), 2),
        liquidity_tier=tier,
        is_partial=fill_qty < req_qty,
    )
