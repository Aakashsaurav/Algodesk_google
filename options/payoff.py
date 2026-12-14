"""
options/payoff.py
=================
Options Strategy Builder & Multi-Leg Payoff Engine tailored for NSE/BSE index & stock options:
- Forward-adjusted Black-Scholes-Merton / Black-76 pricing & Greeks (Delta, Gamma, Theta/day, Vega/1% IV)
  incorporating canonical Indian risk-free rate (`config.RISK_FREE_RATE_PCT`, default 6.5%) and index
  continuous dividend yield `q` (or explicit front futures forward price `F`).
- Dynamic lot-size resolution from local Instrument Master by `(underlying, expiry)` with updated
  2026 SEBI fallbacks (NIFTY 65, BANKNIFTY 30, FINNIFTY 60, MIDCPNIFTY 120, SENSEX 20, BANKEX 30).
- Live option-chain pricing integration (`pricing_source`: `live_chain` vs `theoretical_bsm_fallback`).
- Broker SPAN + Exposure margin API integration (`margin_source`: `broker_span_api` vs `estimated_heuristic`).
- Exact 2026 Indian options charges (STT on sell leg, flat ₹20/leg brokerage, NSE/BSE options txn fee, GST, SEBI, stamp).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from charges.calculator import ChargeBreakdown, charges_engine
from config import config

# Updated SEBI 2026 index option lot sizes — used ONLY when local instrument master is not synced yet.
SEBI_2026_FALLBACK_LOT_SIZES: Dict[str, int] = {
    "NIFTY": 65,
    "BANKNIFTY": 30,
    "FINNIFTY": 60,
    "MIDCPNIFTY": 120,
    "NIFTYNXT50": 25,
    "SENSEX": 20,
    "BANKEX": 30,
}

# Typical index dividend yields (%) for forward-adjusted index option BSM pricing (F = S * exp((r - q) * T))
INDEX_DIVIDEND_YIELD_PCT: Dict[str, float] = {
    "NIFTY": 1.2,
    "BANKNIFTY": 0.8,
    "FINNIFTY": 0.9,
    "MIDCPNIFTY": 0.7,
    "NIFTYNXT50": 1.0,
    "SENSEX": 1.1,
    "BANKEX": 0.8,
}

UNDERLYING_STRIKE_STEP: Dict[str, float] = {
    "NIFTY": 50.0,
    "BANKNIFTY": 100.0,
    "FINNIFTY": 50.0,
    "MIDCPNIFTY": 25.0,
    "NIFTYNXT50": 100.0,
    "SENSEX": 100.0,
    "BANKEX": 100.0,
}

UNDERLYING_UPSTOX_INDEX_KEY: Dict[str, str] = {
    "NIFTY": "NSE_INDEX|Nifty 50",
    "BANKNIFTY": "NSE_INDEX|Nifty Bank",
    "FINNIFTY": "NSE_INDEX|Nifty Fin Service",
    "MIDCPNIFTY": "NSE_INDEX|NIFTY MID SELECT",
    "SENSEX": "BSE_INDEX|SENSEX",
    "BANKEX": "BSE_INDEX|BANKEX",
}


def resolve_option_lot_size(
    underlying: str = "NIFTY",
    *,
    expiry: Optional[str] = None,
    exchange: Optional[str] = None,
    require_instrument_master: bool = False,
) -> Dict[str, Any]:
    """
    Resolve option lot size for `(underlying, expiry)` from the synced instrument master first.
    Falls back to 2026 SEBI index lot sizes only when `require_instrument_master=False` and the
    master has not been synced locally, always tagging `lot_size_source` transparently.
    """
    u = (underlying or "NIFTY").strip().upper()
    try:
        from core.instruments import instrument_index

        master_lot, src, resolved_exp = instrument_index.get_option_lot_size(
            u, expiry=expiry, exchange=exchange
        )
        if master_lot is not None and master_lot > 1:
            return {
                "underlying": u,
                "lot_size": int(master_lot),
                "lot_size_source": src,
                "expiry": resolved_exp or expiry,
                "strike_step": UNDERLYING_STRIKE_STEP.get(u, 50.0),
            }
    except Exception:
        pass

    if require_instrument_master:
        raise ValueError(
            f"Option lot size for '{u}' (expiry={expiry or 'any'}) is missing from the local instrument master. "
            "Sync the instrument master before running F&O backtests; refusing silent fallback."
        )

    fallback_lot = SEBI_2026_FALLBACK_LOT_SIZES.get(u, 65)
    return {
        "underlying": u,
        "lot_size": int(fallback_lot),
        "lot_size_source": "sebi_2026_fallback",
        "expiry": expiry,
        "strike_step": UNDERLYING_STRIKE_STEP.get(u, 50.0),
    }


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def black_scholes_greeks(
    *,
    spot: float,
    strike: float,
    t_years: Optional[float] = None,
    days_to_expiry: Optional[float] = None,
    iv_pct: float = 15.0,
    option_type: str = "CE",
    rate_pct: Optional[float] = None,
    dividend_yield_pct: float = 0.0,
    forward_price: Optional[float] = None,
) -> Dict[str, float]:
    """
    Forward-adjusted Black-Scholes-Merton / Black-76 price & Greeks for European NSE/BSE index options.
    - When `forward_price` (> 0) is supplied (e.g. front futures LTP), prices off `F = forward_price`.
    - Otherwise computes forward `F = S * exp((r - q) * T)` using continuous dividend yield `q`
      and canonical Indian risk-free rate `r = config.RISK_FREE_RATE_PCT` (default 6.5%).
    """
    s = max(1e-6, float(spot))
    k = max(1e-6, float(strike))
    if t_years is None:
        dte_val = float(days_to_expiry if days_to_expiry is not None else 7.0)
        t = max(1e-6, dte_val / 365.0)
    else:
        t = max(1e-6, float(t_years))
    sigma = max(0.01, float(iv_pct) / 100.0)
    eff_rate_pct = float(config.RISK_FREE_RATE_PCT if rate_pct is None else rate_pct)
    r = eff_rate_pct / 100.0
    q = max(0.0, float(dividend_yield_pct or 0.0)) / 100.0
    opt = (option_type or "CE").strip().upper()

    df = math.exp(-r * t)
    if forward_price is not None and float(forward_price) > 0.0:
        fwd = float(forward_price)
        # Implied continuous carry yield q_eff from forward vs spot for delta scaling
        q_eff = max(-0.25, min(0.25, r - (math.log(fwd / s) / t))) if t > 1e-6 else q
    else:
        fwd = s * math.exp((r - q) * t)
        q_eff = q

    sqrt_t = math.sqrt(t)
    d1 = (math.log(fwd / k) + 0.5 * sigma * sigma * t) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    pdf_d1 = _norm_pdf(d1)
    disc_q = math.exp(-q_eff * t)

    if opt == "CE":
        price = df * (fwd * _norm_cdf(d1) - k * _norm_cdf(d2))
        delta = disc_q * _norm_cdf(d1)
        theta_annual = (
            -(df * fwd * pdf_d1 * sigma) / (2.0 * sqrt_t)
            + q_eff * df * fwd * _norm_cdf(d1)
            - r * k * df * _norm_cdf(d2)
        )
    else:
        price = df * (k * _norm_cdf(-d2) - fwd * _norm_cdf(-d1))
        delta = disc_q * (_norm_cdf(d1) - 1.0)
        theta_annual = (
            -(df * fwd * pdf_d1 * sigma) / (2.0 * sqrt_t)
            - q_eff * df * fwd * _norm_cdf(-d1)
            + r * k * df * _norm_cdf(-d2)
        )

    gamma = (disc_q * pdf_d1) / (s * sigma * sqrt_t)
    vega_per_1pct = (df * fwd * pdf_d1 * sqrt_t) / 100.0
    theta_day = theta_annual / 365.0

    return {
        "price": round(max(0.0, price), 2),
        "delta": round(delta, 4),
        "gamma": round(gamma, 6),
        "theta": round(theta_day, 4),
        "theta_day": round(theta_day, 4),
        "vega": round(vega_per_1pct, 4),
        "forward_price": round(fwd, 2),
        "risk_free_rate_pct": round(eff_rate_pct, 4),
        "dividend_yield_pct": round(q_eff * 100.0, 4),
    }


@dataclass(frozen=True)
class OptionLeg:
    side: str          # "BUY" | "SELL"
    option_type: str   # "CE" | "PE"
    strike: float
    lots: int = 1
    lot_size: int = 65
    premium: float = 0.0
    iv_pct: float = 16.0
    pricing_source: str = "theoretical_bsm_fallback"
    instrument_key: str = ""
    trading_symbol: str = ""
    bid: float = 0.0
    ask: float = 0.0

    @property
    def quantity(self) -> int:
        return max(1, int(self.lots)) * max(1, int(self.lot_size))


STRATEGY_TEMPLATES: List[Dict[str, Any]] = [
    {"id": "bull_call_spread", "name": "Bull Call Spread", "outlook": "Moderately Bullish", "description": "Buy ATM Call + Sell OTM Call for capped upside & defined risk."},
    {"id": "bear_put_spread", "name": "Bear Put Spread", "outlook": "Moderately Bearish", "description": "Buy ATM Put + Sell OTM Put for defined-risk downside capture."},
    {"id": "iron_condor", "name": "Iron Condor", "outlook": "Rangebound / Neutral", "description": "Sell OTM Call & Put + Buy further OTM wings for high POP income."},
    {"id": "short_straddle", "name": "Short Straddle", "outlook": "Low Volatility / Theta", "description": "Sell ATM Call + ATM Put to capture maximum time decay near spot."},
    {"id": "short_strangle", "name": "Short Strangle", "outlook": "Neutral Range", "description": "Sell OTM Call + OTM Put for wider breakeven cushion."},
    {"id": "long_straddle", "name": "Long Straddle", "outlook": "Event / Breakout", "description": "Buy ATM Call + ATM Put to profit from large directional moves."},
    {"id": "iron_butterfly", "name": "Iron Butterfly", "outlook": "Pinned Expiry", "description": "Sell ATM Straddle + Buy protective OTM Call & Put wings."},
]


def _lookup_live_chain_leg(
    live_chain: Optional[List[Dict[str, Any]]],
    strike: float,
    opt_type: str,
) -> Optional[Dict[str, Any]]:
    if not live_chain:
        return None
    want_opt = (opt_type or "CE").strip().upper()
    best_side: Optional[Dict[str, Any]] = None
    best_strike = 0.0
    best_diff = float("inf")
    for row in live_chain:
        if not isinstance(row, dict):
            continue
        st = float(row.get("strike") or 0.0)
        if st <= 0.0:
            continue
        diff = abs(st - strike)
        if diff > 1.0 or diff >= best_diff:
            continue
        # Format A: grouped row {"strike": K, "CE": {...}, "PE": {...}}
        if isinstance(row.get(want_opt), dict):
            best_side = row[want_opt]
            best_strike = st
            best_diff = diff
        # Format B: flat row {"strike": K, "option_type": "CE"|"PE", "ltp": ...}
        elif str(row.get("option_type") or "").strip().upper() == want_opt:
            best_side = row
            best_strike = st
            best_diff = diff

    if best_side is None:
        return None
    ltp = float(best_side.get("ltp") or 0.0)
    bid = float(best_side.get("bid") or 0.0)
    ask = float(best_side.get("ask") or 0.0)
    if ltp <= 0 and bid > 0 and ask > 0:
        ltp = (bid + ask) / 2.0
    if ltp <= 0:
        return None
    return {
        "strike": best_strike,
        "ltp": round(ltp, 2),
        "bid": round(bid, 2),
        "ask": round(ask, 2),
        "iv_pct": best_side.get("iv_pct"),
        "instrument_key": str(best_side.get("instrument_key") or ""),
        "trading_symbol": str(best_side.get("trading_symbol") or best_side.get("tradingsymbol") or ""),
        "lot_size": best_side.get("lot_size"),
    }


def build_template_legs(
    template_id: str,
    spot: float,
    step: Optional[float] = None,
    lot_size: Optional[int] = None,
    dte_days: float = 7.0,
    iv_pct: float = 16.0,
    *,
    underlying: str = "NIFTY",
    expiry: Optional[str] = None,
    live_chain: Optional[List[Dict[str, Any]]] = None,
    rate_pct: Optional[float] = None,
    dividend_yield_pct: Optional[float] = None,
    forward_price: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """
    Generate multi-leg template strikes.
    Uses live option-chain LTP & IV whenever `live_chain` matches a strike; otherwise falls back to
    forward-adjusted Black-Scholes-Merton theoretical pricing and marks each leg's `pricing_source`.
    """
    u = (underlying or "NIFTY").strip().upper()
    lot_meta = resolve_option_lot_size(u, expiry=expiry)
    eff_lot = max(1, int(lot_size)) if (lot_size is not None and int(lot_size) > 0) else int(lot_meta["lot_size"])
    eff_step = max(1.0, float(step)) if (step is not None and float(step) > 0) else float(lot_meta["strike_step"])
    atm = round(float(spot) / eff_step) * eff_step
    t_yr = max(1.0, float(dte_days)) / 365.0
    eff_div = (
        float(dividend_yield_pct)
        if dividend_yield_pct is not None
        else float(INDEX_DIVIDEND_YIELD_PCT.get(u, 0.0))
    )

    def _leg(side: str, opt: str, strike: float, lots: int = 1) -> Dict[str, Any]:
        live_match = _lookup_live_chain_leg(live_chain, strike, opt)
        if live_match is not None:
            leg_iv = float(live_match["iv_pct"]) if live_match.get("iv_pct") else float(iv_pct)
            leg_lot = int(live_match["lot_size"]) if live_match.get("lot_size") else eff_lot
            return {
                "side": side,
                "option_type": opt,
                "strike": live_match["strike"],
                "lots": lots,
                "lot_size": leg_lot,
                "premium": live_match["ltp"],
                "bid": live_match["bid"],
                "ask": live_match["ask"],
                "iv_pct": round(leg_iv, 2),
                "pricing_source": "live_chain",
                "instrument_key": live_match["instrument_key"],
                "trading_symbol": live_match["trading_symbol"],
            }

        bs = black_scholes_greeks(
            spot=spot,
            strike=strike,
            t_years=t_yr,
            iv_pct=iv_pct,
            option_type=opt,
            rate_pct=rate_pct,
            dividend_yield_pct=eff_div,
            forward_price=forward_price,
        )
        return {
            "side": side,
            "option_type": opt,
            "strike": strike,
            "lots": lots,
            "lot_size": eff_lot,
            "premium": max(1.0, bs["price"]),
            "iv_pct": iv_pct,
            "pricing_source": "theoretical_bsm_fallback",
            "instrument_key": "",
            "trading_symbol": "",
        }

    tid = (template_id or "iron_condor").strip().lower()
    if tid == "bull_call_spread":
        return [_leg("BUY", "CE", atm), _leg("SELL", "CE", atm + 2 * eff_step)]
    if tid == "bear_put_spread":
        return [_leg("BUY", "PE", atm), _leg("SELL", "PE", atm - 2 * eff_step)]
    if tid == "short_straddle":
        return [_leg("SELL", "CE", atm), _leg("SELL", "PE", atm)]
    if tid == "long_straddle":
        return [_leg("BUY", "CE", atm), _leg("BUY", "PE", atm)]
    if tid == "short_strangle":
        return [_leg("SELL", "CE", atm + 3 * eff_step), _leg("SELL", "PE", atm - 3 * eff_step)]
    if tid == "iron_butterfly":
        return [
            _leg("BUY", "PE", atm - 4 * eff_step),
            _leg("SELL", "PE", atm),
            _leg("SELL", "CE", atm),
            _leg("BUY", "CE", atm + 4 * eff_step),
        ]
    # Default: iron_condor
    return [
        _leg("BUY", "PE", atm - 5 * eff_step),
        _leg("SELL", "PE", atm - 2 * eff_step),
        _leg("SELL", "CE", atm + 2 * eff_step),
        _leg("BUY", "CE", atm + 5 * eff_step),
    ]


def _leg_expiry_pnl(leg: OptionLeg, spot_exp: float) -> float:
    intrinsic = max(0.0, spot_exp - leg.strike) if leg.option_type == "CE" else max(0.0, leg.strike - spot_exp)
    if leg.side == "BUY":
        return (intrinsic - leg.premium) * leg.quantity
    return (leg.premium - intrinsic) * leg.quantity


def _leg_t0_pnl(
    leg: OptionLeg,
    spot_now: float,
    t_years: float,
    rate_pct: float,
    dividend_yield_pct: float = 0.0,
    forward_price: Optional[float] = None,
) -> float:
    bs = black_scholes_greeks(
        spot=spot_now,
        strike=leg.strike,
        t_years=t_years,
        iv_pct=leg.iv_pct,
        option_type=leg.option_type,
        rate_pct=rate_pct,
        dividend_yield_pct=dividend_yield_pct,
        forward_price=forward_price,
    )
    theo = bs["price"]
    if leg.side == "BUY":
        return (theo - leg.premium) * leg.quantity
    return (leg.premium - theo) * leg.quantity


def analyze_options_strategy(
    *,
    spot: float,
    legs: List[Dict[str, Any]],
    dte_days: float = 7.0,
    underlying: str = "NIFTY",
    expiry: Optional[str] = None,
    rate_pct: Optional[float] = None,
    risk_free_rate: Optional[float] = None,
    dividend_yield_pct: Optional[float] = None,
    forward_price: Optional[float] = None,
    broker_margin: Optional[Dict[str, Any]] = None,
    charges_profile: str = "zerodha",
    charges_overrides: Optional[Dict[str, Any]] = None,
    exchange: str = "NSE",
    points: int = 81,
    option_spread_bps: float = 30.0,
    is_stock_option: Optional[bool] = None,
    model_exercise_stt: bool = True,
) -> Dict[str, Any]:
    """
    Compute full multi-leg expiry & T+0 payoff curves, net Greeks, breakevens, POP,
    SPAN+Exposure or hedged heuristic margin, bid-ask liquidity impact, ITM exercise
    STT / physical settlement warnings, and exact 2026 Indian options charges.
    """
    s0 = max(1.0, float(spot))
    u = (underlying or "NIFTY").strip().upper()
    stock_opt_flag = (
        bool(is_stock_option)
        if is_stock_option is not None
        else (u not in INDEX_DIVIDEND_YIELD_PCT and u not in SEBI_2026_FALLBACK_LOT_SIZES)
    )
    dte = max(0.25, float(dte_days or 7.0))
    t_yr = dte / 365.0
    if rate_pct is not None:
        r_pct = float(rate_pct)
    elif risk_free_rate is not None:
        r_val = float(risk_free_rate)
        r_pct = r_val * 100.0 if r_val <= 1.0 else r_val
    else:
        r_pct = float(config.RISK_FREE_RATE_PCT)

    eff_div = (
        float(dividend_yield_pct)
        if dividend_yield_pct is not None
        else float(INDEX_DIVIDEND_YIELD_PCT.get(u, 0.0))
    )
    lot_meta = resolve_option_lot_size(u, expiry=expiry)
    default_lot = int(lot_meta["lot_size"])

    parsed: List[OptionLeg] = []
    for raw in legs or []:
        side = str(raw.get("side") or "BUY").strip().upper()
        if side not in {"BUY", "SELL"}:
            side = "BUY"
        opt = str(raw.get("option_type") or "CE").strip().upper()
        if opt not in {"CE", "PE"}:
            opt = "CE"
        strike = float(raw.get("strike") or s0)
        lots = max(1, int(raw.get("lots") or 1))
        lot_size = max(1, int(raw.get("lot_size") or default_lot))
        iv = max(2.0, float(raw.get("iv_pct") or 16.0))
        prem = raw.get("premium")
        src = str(raw.get("pricing_source") or "").strip()
        if prem in (None, ""):
            prem_val = black_scholes_greeks(
                spot=s0,
                strike=strike,
                t_years=t_yr,
                iv_pct=iv,
                option_type=opt,
                rate_pct=r_pct,
                dividend_yield_pct=eff_div,
                forward_price=forward_price,
            )["price"]
            src = src or "theoretical_bsm_fallback"
        else:
            prem_val = max(0.0, float(prem))
            src = src or "theoretical_bsm_fallback"
        parsed.append(
            OptionLeg(
                side=side,
                option_type=opt,
                strike=strike,
                lots=lots,
                lot_size=lot_size,
                premium=round(prem_val, 2),
                iv_pct=iv,
                pricing_source=src,
                instrument_key=str(raw.get("instrument_key") or ""),
                trading_symbol=str(raw.get("trading_symbol") or raw.get("tradingsymbol") or ""),
                bid=max(0.0, float(raw.get("bid") or 0.0)),
                ask=max(0.0, float(raw.get("ask") or 0.0)),
            )
        )

    if not parsed:
        raise ValueError("At least one option leg is required.")

    # Pricing source classification
    leg_sources = {lg.pricing_source for lg in parsed}
    if leg_sources == {"live_chain"}:
        overall_pricing_source = "live_chain"
        pricing_warning: Optional[str] = None
    elif "live_chain" in leg_sources:
        overall_pricing_source = "mixed_live_and_bsm"
        pricing_warning = "Some legs use live chain quotes while others use theoretical BSM estimates."
    else:
        overall_pricing_source = "theoretical_bsm_fallback"
        pricing_warning = (
            f"Premiums are theoretical forward-adjusted BSM estimates (r={r_pct:.2f}%, q={eff_div:.2f}%), "
            "not live option-chain market quotes."
        )

    # Exact 2026 Indian options charges (entry + estimated square-off exit)
    chg_cfg = charges_engine.resolve_config(
        profile=charges_profile or "zerodha",
        segment="equity_options",
        exchange=exchange,
        overrides=charges_overrides,
    )
    total_chg = ChargeBreakdown()
    net_delta = 0.0
    net_gamma = 0.0
    net_theta = 0.0
    net_vega = 0.0
    net_premium_flow = 0.0  # +ve = net credit received, -ve = net debit paid
    est_spread_cost = 0.0
    eff_spread_bps = max(0.0, float(option_spread_bps or 0.0)) if (charges_profile or "").lower() != "zero" else 0.0
    leg_details: List[Dict[str, Any]] = []
    resolved_fwd = None

    for lg in parsed:
        sign = 1.0 if lg.side == "BUY" else -1.0
        g = black_scholes_greeks(
            spot=s0,
            strike=lg.strike,
            t_years=t_yr,
            iv_pct=lg.iv_pct,
            option_type=lg.option_type,
            rate_pct=r_pct,
            dividend_yield_pct=eff_div,
            forward_price=forward_price,
        )
        resolved_fwd = g["forward_price"]
        net_delta += sign * g["delta"] * lg.quantity
        net_gamma += sign * g["gamma"] * lg.quantity
        net_theta += sign * g["theta_day"] * lg.quantity
        net_vega += sign * g["vega"] * lg.quantity
        net_premium_flow += (-sign) * lg.premium * lg.quantity

        # Bid-ask liquidity spread cost: use live quote half-spread when available, else option_spread_bps
        if lg.bid > 0.0 and lg.ask > lg.bid:
            leg_spread = ((lg.ask - lg.bid) * 0.5) * lg.quantity
        elif eff_spread_bps > 0.0 and lg.premium > 0.0:
            leg_spread = (lg.premium * (eff_spread_bps / 10000.0)) * lg.quantity
        else:
            leg_spread = 0.0
        est_spread_cost += leg_spread

        open_leg = charges_engine.calculate_leg(
            side=lg.side, price=lg.premium, quantity=lg.quantity, cfg=chg_cfg, include_slippage=True
        )
        close_side = "SELL" if lg.side == "BUY" else "BUY"
        close_leg = charges_engine.calculate_leg(
            side=close_side, price=lg.premium, quantity=lg.quantity, cfg=chg_cfg, include_slippage=False
        )
        leg_chg = ChargeBreakdown()
        leg_chg.add(open_leg)
        leg_chg.add(close_leg)
        total_chg.add(leg_chg)

        leg_details.append(
            {
                "side": lg.side,
                "option_type": lg.option_type,
                "strike": lg.strike,
                "lots": lg.lots,
                "lot_size": lg.lot_size,
                "qty": lg.quantity,
                "quantity": lg.quantity,
                "premium": lg.premium,
                "bid": lg.bid,
                "ask": lg.ask,
                "iv_pct": lg.iv_pct,
                "pricing_source": lg.pricing_source,
                "instrument_key": lg.instrument_key,
                "trading_symbol": lg.trading_symbol,
                "tradingsymbol": lg.trading_symbol,
                "bs_price": g["price"],
                "theoretical_price": g["price"],
                "delta": round(sign * g["delta"], 4),
                "gamma": round(sign * g["gamma"], 6),
                "theta": round(sign * g["theta"], 4),
                "theta_day": round(sign * g["theta_day"] * lg.quantity, 4),
                "vega": round(sign * g["vega"] * lg.quantity, 4),
                "estimated_charges": round(leg_chg.statutory_and_brokerage, 2),
                "estimated_spread_cost": round(leg_spread, 2),
            }
        )

    charges_inr = round(total_chg.statutory_and_brokerage, 2)
    spread_cost_inr = round(est_spread_cost, 2)
    total_friction_inr = round(total_chg.total_cost_including_slippage + est_spread_cost, 2)

    # ITM option exercise STT (0.15% on intrinsic value for exercised ITM long options)
    def _expiry_exercise_stt(spot_exp: float) -> float:
        if not model_exercise_stt or (charges_profile or "").lower() == "zero":
            return 0.0
        stt_ex = 0.0
        for lg in parsed:
            if lg.side != "BUY":
                continue
            intrinsic = max(0.0, spot_exp - lg.strike) if lg.option_type == "CE" else max(0.0, lg.strike - spot_exp)
            if intrinsic > 0.0:
                # 0.15% STT on intrinsic value on exercise (SEBI / Finance Act 2026)
                stt_ex += intrinsic * lg.quantity * 0.0015
        return stt_ex

    # Spot range spanning +/- 12% around spot & all strikes, ensuring all exact strikes are sampled
    strikes = [lg.strike for lg in parsed]
    low_s = min(s0 * 0.88, min(strikes) * 0.94)
    high_s = max(s0 * 1.12, max(strikes) * 1.06)
    n_pts = max(41, int(points))
    step_s = (high_s - low_s) / float(n_pts - 1)
    grid_spots = sorted(
        {round(low_s + idx * step_s, 4) for idx in range(n_pts)}
        | {round(float(k), 4) for k in strikes}
        | {round(s0, 4)}
    )

    curve: List[Dict[str, Any]] = []
    breakevens_net: List[float] = []
    breakevens_gross: List[float] = []
    prev_net = None
    prev_gross = None
    prev_x = None

    for x in grid_spots:
        exp_gross = sum(_leg_expiry_pnl(lg, x) for lg in parsed)
        ex_stt = _expiry_exercise_stt(x)
        exp_net = exp_gross - total_friction_inr - ex_stt
        # For T+0 curve, scale forward proportionally with hypothetical spot x if forward_price was supplied
        x_fwd = (forward_price * (x / s0)) if (forward_price is not None and forward_price > 0) else None
        t0_gross = sum(
            _leg_t0_pnl(lg, x, t_yr, r_pct, dividend_yield_pct=eff_div, forward_price=x_fwd)
            for lg in parsed
        )
        t0_net = t0_gross - (total_friction_inr * 0.5)
        curve.append(
            {
                "spot": round(x, 2),
                "expiry_pnl": round(exp_net, 2),
                "expiry_gross_pnl": round(exp_gross, 2),
                "expiry_net_pnl": round(exp_net, 2),
                "t0_pnl": round(t0_net, 2),
                "t0_net_pnl": round(t0_net, 2),
                "exercise_stt": round(ex_stt, 2),
            }
        )
        if prev_net is not None and prev_x is not None:
            if (prev_net < 0 <= exp_net) or (prev_net > 0 >= exp_net):
                frac = abs(prev_net) / max(1e-9, abs(exp_net - prev_net))
                be = prev_x + frac * (x - prev_x)
                breakevens_net.append(round(be, 2))
        if prev_gross is not None and prev_x is not None:
            if (prev_gross < 0 <= exp_gross) or (prev_gross > 0 >= exp_gross):
                frac = abs(prev_gross) / max(1e-9, abs(exp_gross - prev_gross))
                be_g = prev_x + frac * (x - prev_x)
                breakevens_gross.append(round(be_g, 2))
        prev_net = exp_net
        prev_gross = exp_gross
        prev_x = x

    # Detect unlimited tail risk from asymptotic slopes beyond extreme strikes
    far_high_slope = sum((1 if lg.side == "BUY" else -1) * lg.quantity for lg in parsed if lg.option_type == "CE")
    far_low_slope = sum((1 if lg.side == "BUY" else -1) * lg.quantity for lg in parsed if lg.option_type == "PE")
    unlimited_profit = far_high_slope > 0 or far_low_slope > 0
    unlimited_loss = far_high_slope < 0 or far_low_slope < 0

    max_profit_net = max(pt["expiry_net_pnl"] for pt in curve)
    max_loss_net = min(pt["expiry_net_pnl"] for pt in curve)
    max_profit_gross = max(pt["expiry_gross_pnl"] for pt in curve)
    max_loss_gross = min(pt["expiry_gross_pnl"] for pt in curve)

    rr_net = (
        round(abs(max_profit_net / max_loss_net), 2)
        if (not unlimited_profit and not unlimited_loss and max_loss_net < -1e-6)
        else None
    )
    rr_gross = (
        round(abs(max_profit_gross / max_loss_gross), 2)
        if (not unlimited_profit and not unlimited_loss and max_loss_gross < -1e-6)
        else None
    )

    # Approximate POP using log-normal forward distribution at expiry
    avg_iv = sum(lg.iv_pct for lg in parsed) / float(len(parsed))
    sigma_t = max(0.005, (avg_iv / 100.0) * math.sqrt(t_yr))
    mu = math.log(max(1e-6, resolved_fwd or s0)) - 0.5 * sigma_t * sigma_t
    profit_weight = 0.0
    total_weight = 0.0
    for pt in curve:
        x = max(1.0, pt["spot"])
        z = (math.log(x) - mu) / sigma_t
        w = _norm_pdf(z) / x
        total_weight += w
        if pt["expiry_net_pnl"] > 0:
            profit_weight += w
    pop_pct = (profit_weight / total_weight) * 100.0 if total_weight > 0 else 0.0

    # Margin: prefer authoritative broker SPAN + Exposure API; otherwise hedged SPAN + Exposure heuristic (C-12)
    short_ce_notional = sum(lg.strike * lg.quantity for lg in parsed if lg.side == "SELL" and lg.option_type == "CE")
    short_pe_notional = sum(lg.strike * lg.quantity for lg in parsed if lg.side == "SELL" and lg.option_type == "PE")
    buy_debit = sum(lg.premium * lg.quantity for lg in parsed if lg.side == "BUY")
    net_debit_paid = max(0.0, -net_premium_flow)
    has_short_legs = (short_ce_notional + short_pe_notional) > 0.0

    if not has_short_legs:
        est_span_heur = 0.0
        est_exp_heur = 0.0
        heuristic_margin = round(buy_debit, 2)
    elif not unlimited_loss:
        # Defined-risk hedged spread / Iron Condor / Iron Butterfly:
        # Only one wing (CE or PE) can expire ITM at settlement, so SPAN ≈ max_loss
        # and NSE Exposure margin (~2.0% index, ~3.5% stock) applies to the dominant short wing.
        exp_rate = 0.035 if stock_opt_flag else 0.02
        est_span_heur = abs(max_loss_net)
        est_exp_heur = max(short_ce_notional, short_pe_notional) * exp_rate
        heuristic_margin = round(est_span_heur + est_exp_heur + net_debit_paid, 2)
    else:
        # Naked short option / straddle / strangle:
        # Full SPAN on dominant wing + partial calendar/cross-wing margin + exposure on both short wings.
        span_rate = 0.16 if stock_opt_flag else 0.11
        exp_rate = 0.035 if stock_opt_flag else 0.02
        dom_short = max(short_ce_notional, short_pe_notional)
        sec_short = min(short_ce_notional, short_pe_notional)
        est_span_heur = (dom_short * span_rate) + (sec_short * 0.03)
        est_exp_heur = (short_ce_notional + short_pe_notional) * exp_rate
        heuristic_margin = round(est_span_heur + est_exp_heur + buy_debit, 2)

    if isinstance(broker_margin, dict) and float(broker_margin.get("total_margin") or 0.0) > 0:
        est_margin = round(float(broker_margin["total_margin"]), 2)
        final_margin = round(float(broker_margin.get("final_margin") or est_margin), 2)
        span_margin = round(float(broker_margin.get("span_margin") or 0.0), 2)
        exposure_margin = round(float(broker_margin.get("exposure_margin") or 0.0), 2)
        margin_source = "broker_span_api"
        margin_broker = str(broker_margin.get("broker") or "")
        margin_warning: Optional[str] = None
    else:
        est_margin = heuristic_margin
        final_margin = heuristic_margin
        span_margin = round(est_span_heur, 2)
        exposure_margin = round(est_exp_heur, 2)
        margin_source = "estimated_heuristic"
        margin_broker = ""
        margin_warning = (
            "Margin is an estimated SPAN+Exposure heuristic (no active broker SPAN/Exposure API connected). "
            "Verify exact broker basket margin before live position sizing."
        )

    # Stock-option physical settlement & ITM exercise STT audit
    spot_exercise_stt = round(_expiry_exercise_stt(s0), 2)
    physical_delivery_notional = (
        round(sum(lg.strike * lg.quantity for lg in parsed), 2) if stock_opt_flag else 0.0
    )
    physical_settlement_warning: Optional[str] = None
    if stock_opt_flag:
        physical_settlement_warning = (
            f"Stock option '{u}' is physically settled on NSE/BSE expiry (notional exposure ₹{physical_delivery_notional:,.0f}). "
            "ITM positions held into expiry incur physical delivery obligation and 0.15% exercise STT on intrinsic value for long ITM legs."
        )
    elif any(lg.side == "BUY" for lg in parsed) and model_exercise_stt:
        # Index options are cash-settled, still subject to 0.15% exercise STT on intrinsic value if exercised ITM
        pass

    charges_dict = total_chg.to_dict()
    net_prem_label = "Net Credit" if net_premium_flow >= 0 else "Net Debit"

    warnings_list: List[str] = []
    if pricing_warning:
        warnings_list.append(pricing_warning)
    if margin_warning:
        warnings_list.append(margin_warning)
    if physical_settlement_warning:
        warnings_list.append(physical_settlement_warning)

    return {
        "ok": True,
        "underlying": u,
        "is_stock_option": stock_opt_flag,
        "physical_settlement_required": stock_opt_flag,
        "physical_delivery_notional_inr": physical_delivery_notional,
        "physical_settlement_warning": physical_settlement_warning,
        "expiry": expiry or lot_meta.get("expiry"),
        "spot": round(s0, 2),
        "forward_price": resolved_fwd,
        "dte_days": dte,
        "risk_free_rate_pct": round(r_pct, 4),
        "dividend_yield_pct": round(eff_div, 4),
        "lot_size_default": default_lot,
        "lot_size_source": lot_meta["lot_size_source"],
        "pricing_source": overall_pricing_source,
        "pricing_warning": pricing_warning,
        "margin_source": margin_source,
        "margin_broker": margin_broker,
        "margin_warning": margin_warning,
        "span_margin_inr": span_margin,
        "exposure_margin_inr": exposure_margin,
        "final_margin_inr": final_margin,
        "charges_profile": chg_cfg.profile,
        "estimated_charges_inr": charges_inr,
        "estimated_spread_cost_inr": spread_cost_inr,
        "estimated_itm_exercise_stt_at_spot_inr": spot_exercise_stt,
        "total_friction_inr": total_friction_inr,
        "option_spread_bps": eff_spread_bps,
        "warnings": warnings_list,
        # Top-level fields consumed by OptionsStudio and API contracts
        "net_premium": round(net_premium_flow, 2),
        "net_premium_label": net_prem_label,
        "max_profit": round(max_profit_net, 2),
        "max_profit_net": round(max_profit_net, 2),
        "max_profit_gross": round(max_profit_gross, 2),
        "max_profit_unlimited": unlimited_profit,
        "max_loss": round(max_loss_net, 2),
        "max_loss_net": round(max_loss_net, 2),
        "max_loss_gross": round(max_loss_gross, 2),
        "max_loss_unlimited": unlimited_loss,
        "risk_reward": rr_net,
        "risk_reward_net": rr_net,
        "risk_reward_gross": rr_gross,
        "breakevens": breakevens_net,
        "breakevens_net": breakevens_net,
        "breakevens_gross": breakevens_gross,
        "estimated_margin_inr": est_margin,
        "charges": charges_dict,
        "charges_breakdown": charges_dict,
        "net_greeks": {
            "delta": round(net_delta, 4),
            "gamma": round(net_gamma, 6),
            "theta": round(net_theta, 4),
            "vega": round(net_vega, 4),
        },
        "legs": leg_details,
        "summary": {
            "net_premium_flow": round(net_premium_flow, 2),
            "estimated_charges": charges_inr,
            "estimated_spread_cost": spread_cost_inr,
            "total_friction_inr": total_friction_inr,
            "max_profit_net": None if unlimited_profit else round(max_profit_net, 2),
            "max_loss_net": None if unlimited_loss else round(max_loss_net, 2),
            "max_profit_gross": None if unlimited_profit else round(max_profit_gross, 2),
            "max_loss_gross": None if unlimited_loss else round(max_loss_gross, 2),
            "unlimited_profit": unlimited_profit,
            "unlimited_loss": unlimited_loss,
            "breakevens": breakevens_net,
            "breakevens_gross": breakevens_gross,
            "probability_of_profit_pct": round(pop_pct, 1),
            "estimated_margin_inr": est_margin,
            "final_margin_inr": final_margin,
            "span_margin_inr": span_margin,
            "exposure_margin_inr": exposure_margin,
            "margin_source": margin_source,
            "pricing_source": overall_pricing_source,
            "risk_reward_ratio": rr_net,
            "physical_settlement_required": stock_opt_flag,
        },
        "greeks": {
            "net_delta": round(net_delta, 4),
            "net_gamma": round(net_gamma, 6),
            "net_theta_day": round(net_theta, 4),
            "net_vega": round(net_vega, 4),
        },
        "payoff_curve": curve,
    }


OPTIONS_TEMPLATES = STRATEGY_TEMPLATES


def list_options_templates() -> List[Dict[str, Any]]:
    return [dict(item) for item in STRATEGY_TEMPLATES]


__all__ = [
    "INDEX_DIVIDEND_YIELD_PCT",
    "OPTIONS_TEMPLATES",
    "OptionLeg",
    "SEBI_2026_FALLBACK_LOT_SIZES",
    "STRATEGY_TEMPLATES",
    "UNDERLYING_STRIKE_STEP",
    "UNDERLYING_UPSTOX_INDEX_KEY",
    "analyze_options_strategy",
    "black_scholes_greeks",
    "build_template_legs",
    "list_options_templates",
    "resolve_option_lot_size",
]
