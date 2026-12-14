"""
charges/calculator.py
=====================
Authentic Indian Equity & F&O Trading Charges Engine (NSE / BSE, April 2026 rules).

Models exact broker + statutory deductions for:
- Zerodha (Equity Delivery, Equity Intraday, Equity Futures, Equity Options)
- Upstox  (Equity Delivery, Equity Intraday, Equity Futures, Equity Options)
- Zero Cost (benchmark gross-only mode)
- Custom user overrides (brokerage cap/pct, STT, exchange txn, IPFT, clearing,
  SEBI, GST, stamp duty, delivery DP charges, and optional execution slippage bps).

C-09 separation guarantee:
- `statutory_and_brokerage` (and `total_charges`) strictly contain REAL contract-note
  charges (brokerage + STT + exchange_txn + ipft + clearing_charges + sebi_fee + GST
  + stamp_duty + dp_charges).
- `slippage_cost` is modeled and tracked SEPARATELY; `total_cost_including_slippage`
  equals `statutory_and_brokerage + slippage_cost`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional


VALID_PROFILES = (
    "zerodha",
    "upstox",
    "zero",
    "custom",
)

VALID_SEGMENTS = (
    "equity_delivery",
    "equity_intraday",
    "equity_futures",
    "equity_options",
)

SEGMENT_LABELS = {
    "equity_delivery": "Equity Delivery (CNC)",
    "equity_intraday": "Equity Intraday (MIS)",
    "equity_futures": "Equity Futures (NFO)",
    "equity_options": "Equity Options (NFO)",
}


def infer_segment_and_holding(
    timeframe: str = "1day",
    *,
    segment: Optional[str] = None,
    holding_type: Optional[str] = None,
) -> tuple[str, str]:
    """
    Infer default `(segment, holding_type)` from timeframe unless explicitly overridden:
    - Daily / weekly / monthly swing timeframes default to `equity_delivery` / `CNC`.
    - Intraday timeframes (`1m`, `5m`, `15m`, `30m`, `60m`, etc.) default to `equity_intraday` / `MIS`.
    """
    tf = (timeframe or "1day").strip().lower()
    is_intraday = tf not in {"1day", "1week", "1month"}

    raw_seg = (segment or "").strip().lower()
    if raw_seg == "auto":
        raw_seg = ""
    raw_hold = (holding_type or "").strip().upper()

    if raw_seg:
        if raw_seg not in VALID_SEGMENTS:
            raise ValueError(
                f"Unknown segment '{segment}'. Valid segments: {', '.join(VALID_SEGMENTS)}."
            )
        eff_seg = raw_seg
        if raw_hold:
            eff_hold = raw_hold
            if eff_hold == "CNC" and eff_seg == "equity_intraday":
                eff_seg = "equity_delivery"
            elif eff_hold == "MIS" and eff_seg == "equity_delivery":
                eff_seg = "equity_intraday"
        else:
            eff_hold = "MIS" if eff_seg == "equity_intraday" else "CNC"
        return eff_seg, eff_hold

    if raw_hold:
        eff_hold = raw_hold
        eff_seg = "equity_intraday" if eff_hold == "MIS" else "equity_delivery"
        return eff_seg, eff_hold

    if is_intraday:
        return "equity_intraday", "MIS"
    return "equity_delivery", "CNC"


@dataclass(frozen=True)
class ChargesConfig:
    profile: str = "zerodha"
    segment: str = "equity_intraday"
    exchange: str = "NSE"
    # Brokerage: either flat per order or min(cap, pct * turnover)
    brokerage_flat_per_order: float = 20.0
    brokerage_pct: float = 0.0003  # 0.03% (set 0.0 for flat-only or free delivery)
    brokerage_is_flat_only: bool = False
    # Statutory rates (decimal fractions of turnover)
    stt_buy_pct: float = 0.0
    stt_sell_pct: float = 0.00025  # 0.025% equity intraday sell
    exchange_txn_pct: float = 0.0000297  # 0.00297% NSE cash (true-to-label flat slab)
    ipft_pct: float = 0.000001  # NSE IPFT: ₹10/cr (0.0001%) on EQ/FUT, ₹50/cr (0.0005%) on Options, 0 on BSE
    clearing_pct: float = 0.0  # Optional clearing-member fee (0% for retail Zerodha/Upstox)
    sebi_pct: float = 0.000001  # ₹10 per crore = 0.0001%
    gst_pct: float = 0.18  # 18% strictly on (brokerage + exchange_txn + ipft + clearing + sebi)
    stamp_duty_buy_pct: float = 0.00003  # 0.003% buy-side only
    dp_charge_per_sell_scrip: float = 0.0  # Delivery sell DP fee (GST-inclusive)
    slippage_bps: float = 0.0  # Optional execution slippage in bps per leg (tracked separately from charges)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# Official exchange transaction charges by exchange and segment (SEBI true-to-label flat slabs)
EXCHANGE_TXN_RATES: Dict[str, Dict[str, float]] = {
    "NSE": {
        "equity_delivery": 0.0000297,  # 0.00297%
        "equity_intraday": 0.0000297,  # 0.00297%
        "equity_futures": 0.0000173,   # 0.00173%
        "equity_options": 0.0003503,   # 0.03503% (on premium)
    },
    "NFO": {
        "equity_delivery": 0.0000297,
        "equity_intraday": 0.0000297,
        "equity_futures": 0.0000173,
        "equity_options": 0.0003503,
    },
    "BSE": {
        "equity_delivery": 0.0000375,  # 0.00375%
        "equity_intraday": 0.0000375,  # 0.00375%
        "equity_futures": 0.0,
        "equity_options": 0.000325,    # 0.0325% (on premium)
    },
    "BFO": {
        "equity_delivery": 0.0000375,
        "equity_intraday": 0.0000375,
        "equity_futures": 0.0,
        "equity_options": 0.000325,
    },
}

# Official NSE Investor Protection Fund Trust (IPFT) charges by exchange and segment
# NSE Cash & Futures: ₹10 per crore (0.0001%); NSE Options: ₹50 per crore (0.0005% on premium); BSE: 0.
IPFT_RATES: Dict[str, Dict[str, float]] = {
    "NSE": {
        "equity_delivery": 0.000001,
        "equity_intraday": 0.000001,
        "equity_futures": 0.000001,
        "equity_options": 0.000005,
    },
    "NFO": {
        "equity_delivery": 0.000001,
        "equity_intraday": 0.000001,
        "equity_futures": 0.000001,
        "equity_options": 0.000005,
    },
    "BSE": {
        "equity_delivery": 0.0,
        "equity_intraday": 0.0,
        "equity_futures": 0.0,
        "equity_options": 0.0,
    },
    "BFO": {
        "equity_delivery": 0.0,
        "equity_intraday": 0.0,
        "equity_futures": 0.0,
        "equity_options": 0.0,
    },
}


# Built-in schedules matching official Zerodha & Upstox schedules + NSE IPFT + revised April 2026 STT
PRESET_SCHEDULES: Dict[str, Dict[str, ChargesConfig]] = {
    "zerodha": {
        "equity_delivery": ChargesConfig(
            profile="zerodha",
            segment="equity_delivery",
            brokerage_flat_per_order=0.0,
            brokerage_pct=0.0,
            brokerage_is_flat_only=True,
            stt_buy_pct=0.001,        # 0.1% both sides
            stt_sell_pct=0.001,
            exchange_txn_pct=0.0000297,  # 0.00297% NSE cash
            ipft_pct=0.000001,        # ₹10/cr NSE IPFT
            clearing_pct=0.0,
            sebi_pct=0.000001,
            gst_pct=0.18,
            stamp_duty_buy_pct=0.00015,  # 0.015% buy-side
            dp_charge_per_sell_scrip=15.34,  # ₹13 + 18% GST per scrip sold
            slippage_bps=0.0,
        ),
        "equity_intraday": ChargesConfig(
            profile="zerodha",
            segment="equity_intraday",
            brokerage_flat_per_order=20.0,
            brokerage_pct=0.0003,     # 0.03% or ₹20 per order, whichever is lower
            brokerage_is_flat_only=False,
            stt_buy_pct=0.0,
            stt_sell_pct=0.00025,     # 0.025% sell-side
            exchange_txn_pct=0.0000297,  # 0.00297% NSE cash
            ipft_pct=0.000001,        # ₹10/cr NSE IPFT
            clearing_pct=0.0,
            sebi_pct=0.000001,
            gst_pct=0.18,
            stamp_duty_buy_pct=0.00003,  # 0.003% buy-side
            dp_charge_per_sell_scrip=0.0,
            slippage_bps=0.0,
        ),
        "equity_futures": ChargesConfig(
            profile="zerodha",
            segment="equity_futures",
            brokerage_flat_per_order=20.0,
            brokerage_pct=0.0003,
            brokerage_is_flat_only=False,
            stt_buy_pct=0.0,
            stt_sell_pct=0.0005,      # 0.05% sell-side (revised April 2026)
            exchange_txn_pct=0.0000173,  # 0.00173% NSE futures
            ipft_pct=0.000001,        # ₹10/cr NSE IPFT
            clearing_pct=0.0,
            sebi_pct=0.000001,
            gst_pct=0.18,
            stamp_duty_buy_pct=0.00002,
            dp_charge_per_sell_scrip=0.0,
            slippage_bps=0.0,
        ),
        "equity_options": ChargesConfig(
            profile="zerodha",
            segment="equity_options",
            brokerage_flat_per_order=20.0,
            brokerage_pct=0.0,
            brokerage_is_flat_only=True,  # Flat ₹20 per order
            stt_buy_pct=0.0,
            stt_sell_pct=0.0015,      # 0.15% sell-side on premium (revised April 2026)
            exchange_txn_pct=0.0003503,  # 0.03503% NSE options premium txn charge
            ipft_pct=0.000005,        # ₹50/cr NSE options IPFT
            clearing_pct=0.0,
            sebi_pct=0.000001,
            gst_pct=0.18,
            stamp_duty_buy_pct=0.00003,
            dp_charge_per_sell_scrip=0.0,
            slippage_bps=0.0,
        ),
    },
    "upstox": {
        "equity_delivery": ChargesConfig(
            profile="upstox",
            segment="equity_delivery",
            brokerage_flat_per_order=20.0,
            brokerage_pct=0.025,      # Up to ₹20 or 2.5% per order, whichever is lower
            brokerage_is_flat_only=False,
            stt_buy_pct=0.001,        # 0.1% both sides
            stt_sell_pct=0.001,
            exchange_txn_pct=0.0000297,  # 0.00297% NSE cash
            ipft_pct=0.000001,
            clearing_pct=0.0,
            sebi_pct=0.000001,
            gst_pct=0.18,
            stamp_duty_buy_pct=0.00015,  # 0.015% buy-side
            dp_charge_per_sell_scrip=23.60,  # ₹20 + 18% GST per scrip sold
            slippage_bps=0.0,
        ),
        "equity_intraday": ChargesConfig(
            profile="upstox",
            segment="equity_intraday",
            brokerage_flat_per_order=20.0,
            brokerage_pct=0.001,      # 0.1% or ₹20 per order, whichever is lower
            brokerage_is_flat_only=False,
            stt_buy_pct=0.0,
            stt_sell_pct=0.00025,     # 0.025% sell-side
            exchange_txn_pct=0.0000297,  # 0.00297% NSE cash
            ipft_pct=0.000001,
            clearing_pct=0.0,
            sebi_pct=0.000001,
            gst_pct=0.18,
            stamp_duty_buy_pct=0.00003,  # 0.003% buy-side
            dp_charge_per_sell_scrip=0.0,
            slippage_bps=0.0,
        ),
        "equity_futures": ChargesConfig(
            profile="upstox",
            segment="equity_futures",
            brokerage_flat_per_order=20.0,
            brokerage_pct=0.0005,     # 0.05% or ₹20 per order, whichever is lower
            brokerage_is_flat_only=False,
            stt_buy_pct=0.0,
            stt_sell_pct=0.0005,      # 0.05% sell-side (revised April 2026)
            exchange_txn_pct=0.0000173,  # 0.00173% NSE futures
            ipft_pct=0.000001,
            clearing_pct=0.0,
            sebi_pct=0.000001,
            gst_pct=0.18,
            stamp_duty_buy_pct=0.00002,
            dp_charge_per_sell_scrip=0.0,
            slippage_bps=0.0,
        ),
        "equity_options": ChargesConfig(
            profile="upstox",
            segment="equity_options",
            brokerage_flat_per_order=20.0,
            brokerage_pct=0.0,
            brokerage_is_flat_only=True,  # Flat ₹20 per order
            stt_buy_pct=0.0,
            stt_sell_pct=0.0015,      # 0.15% sell-side on premium (revised April 2026)
            exchange_txn_pct=0.0003503,  # 0.03503% NSE options premium
            ipft_pct=0.000005,
            clearing_pct=0.0,
            sebi_pct=0.000001,
            gst_pct=0.18,
            stamp_duty_buy_pct=0.00003,
            dp_charge_per_sell_scrip=0.0,
            slippage_bps=0.0,
        ),
    },
    "zero": {
        seg: ChargesConfig(
            profile="zero",
            segment=seg,
            brokerage_flat_per_order=0.0,
            brokerage_pct=0.0,
            brokerage_is_flat_only=True,
            stt_buy_pct=0.0,
            stt_sell_pct=0.0,
            exchange_txn_pct=0.0,
            ipft_pct=0.0,
            clearing_pct=0.0,
            sebi_pct=0.0,
            gst_pct=0.0,
            stamp_duty_buy_pct=0.0,
            dp_charge_per_sell_scrip=0.0,
            slippage_bps=0.0,
        )
        for seg in VALID_SEGMENTS
    },
}


@dataclass
class ChargeBreakdown:
    turnover: float = 0.0
    brokerage: float = 0.0
    stt: float = 0.0
    exchange_txn: float = 0.0
    ipft: float = 0.0
    clearing_charges: float = 0.0
    sebi_fee: float = 0.0
    gst: float = 0.0
    stamp_duty: float = 0.0
    dp_charges: float = 0.0
    slippage_cost: float = 0.0

    @property
    def statutory_and_brokerage(self) -> float:
        """Pure contract-note statutory + brokerage charges (NEVER includes simulated slippage)."""
        return (
            self.brokerage
            + self.stt
            + self.exchange_txn
            + self.ipft
            + self.clearing_charges
            + self.sebi_fee
            + self.gst
            + self.stamp_duty
            + self.dp_charges
        )

    @property
    def total_charges(self) -> float:
        """C-09: Strictly statutory + brokerage charges (excludes simulated slippage)."""
        return self.statutory_and_brokerage

    @property
    def total_cost_including_slippage(self) -> float:
        """Combined execution cost: statutory + brokerage charges PLUS simulated slippage."""
        return self.statutory_and_brokerage + self.slippage_cost

    def add(self, other: "ChargeBreakdown") -> None:
        self.turnover += other.turnover
        self.brokerage += other.brokerage
        self.stt += other.stt
        self.exchange_txn += other.exchange_txn
        self.ipft += other.ipft
        self.clearing_charges += other.clearing_charges
        self.sebi_fee += other.sebi_fee
        self.gst += other.gst
        self.stamp_duty += other.stamp_duty
        self.dp_charges += other.dp_charges
        self.slippage_cost += other.slippage_cost

    def to_dict(self) -> Dict[str, float]:
        return {
            "turnover": round(self.turnover, 2),
            "brokerage": round(self.brokerage, 2),
            "stt": round(self.stt, 2),
            "exchange_txn": round(self.exchange_txn, 2),
            "ipft": round(self.ipft, 2),
            "clearing_charges": round(self.clearing_charges, 2),
            "sebi_fee": round(self.sebi_fee, 2),
            "gst": round(self.gst, 2),
            "stamp_duty": round(self.stamp_duty, 2),
            "dp_charges": round(self.dp_charges, 2),
            "slippage_cost": round(self.slippage_cost, 2),
            "statutory_and_brokerage": round(self.statutory_and_brokerage, 2),
            "total_charges": round(self.total_charges, 2),
            "total_cost_including_slippage": round(self.total_cost_including_slippage, 2),
        }


class ChargesEngine:
    """Stateless, zero-allocation Indian brokerage & statutory charges calculator."""

    def resolve_config(
        self,
        *,
        profile: str = "zerodha",
        segment: str = "equity_intraday",
        exchange: str = "NSE",
        overrides: Optional[Dict[str, Any]] = None,
    ) -> ChargesConfig:
        prof = (profile or "zerodha").strip().lower()
        if prof not in VALID_PROFILES:
            raise ValueError(
                f"Unknown charges_profile '{profile}'. Valid profiles: {', '.join(VALID_PROFILES)}."
            )
        seg = (segment or "equity_intraday").strip().lower()
        if seg not in VALID_SEGMENTS:
            raise ValueError(
                f"Unknown segment '{segment}'. Valid segments: {', '.join(VALID_SEGMENTS)}."
            )
        overrides = overrides or {}
        eff_exch = str(overrides.get("exchange") or exchange or "NSE").strip().upper() or "NSE"

        base_map = PRESET_SCHEDULES["zerodha"] if prof == "custom" else PRESET_SCHEDULES[prof]
        base = base_map[seg]
        if not overrides and prof != "custom" and eff_exch == base.exchange:
            return base
        data = base.to_dict()
        data["profile"] = prof
        data["segment"] = seg
        data["exchange"] = eff_exch
        if prof != "zero" and eff_exch in EXCHANGE_TXN_RATES and seg in EXCHANGE_TXN_RATES[eff_exch]:
            data["exchange_txn_pct"] = EXCHANGE_TXN_RATES[eff_exch][seg]
        if prof != "zero" and eff_exch in IPFT_RATES and seg in IPFT_RATES[eff_exch]:
            data["ipft_pct"] = IPFT_RATES[eff_exch][seg]
        for key in (
            "brokerage_flat_per_order",
            "brokerage_pct",
            "stt_buy_pct",
            "stt_sell_pct",
            "exchange_txn_pct",
            "ipft_pct",
            "clearing_pct",
            "sebi_pct",
            "gst_pct",
            "stamp_duty_buy_pct",
            "dp_charge_per_sell_scrip",
            "slippage_bps",
        ):
            if key in overrides and overrides[key] is not None:
                data[key] = max(0.0, float(overrides[key]))
        if "brokerage_is_flat_only" in overrides and overrides["brokerage_is_flat_only"] is not None:
            data["brokerage_is_flat_only"] = bool(overrides["brokerage_is_flat_only"])
        return ChargesConfig(**data)

    def _leg_brokerage(self, turnover: float, cfg: ChargesConfig) -> float:
        if turnover <= 0:
            return 0.0
        if cfg.brokerage_is_flat_only:
            return float(cfg.brokerage_flat_per_order)
        if cfg.brokerage_pct <= 0:
            return float(cfg.brokerage_flat_per_order)
        pct_brok = turnover * cfg.brokerage_pct
        if cfg.brokerage_flat_per_order > 0:
            return min(float(cfg.brokerage_flat_per_order), pct_brok)
        return pct_brok

    def calculate_leg(
        self,
        *,
        side: str,
        price: float,
        quantity: int,
        cfg: ChargesConfig,
        include_slippage: bool = True,
    ) -> ChargeBreakdown:
        qty = max(0, int(quantity))
        px = max(0.0, float(price))
        turnover = px * qty
        if turnover <= 0:
            return ChargeBreakdown()

        is_buy = (side or "BUY").strip().upper() == "BUY"
        brokerage = self._leg_brokerage(turnover, cfg)
        stt = turnover * (cfg.stt_buy_pct if is_buy else cfg.stt_sell_pct)
        exchange_txn = turnover * cfg.exchange_txn_pct
        ipft = turnover * cfg.ipft_pct
        clearing = turnover * cfg.clearing_pct
        sebi_fee = turnover * cfg.sebi_pct
        gst = (brokerage + exchange_txn + ipft + clearing + sebi_fee) * cfg.gst_pct
        stamp_duty = turnover * cfg.stamp_duty_buy_pct if is_buy else 0.0
        dp_charges = cfg.dp_charge_per_sell_scrip if (not is_buy and cfg.dp_charge_per_sell_scrip > 0) else 0.0
        slippage = turnover * (cfg.slippage_bps / 10000.0) if (include_slippage and cfg.slippage_bps > 0) else 0.0

        return ChargeBreakdown(
            turnover=turnover,
            brokerage=brokerage,
            stt=stt,
            exchange_txn=exchange_txn,
            ipft=ipft,
            clearing_charges=clearing,
            sebi_fee=sebi_fee,
            gst=gst,
            stamp_duty=stamp_duty,
            dp_charges=dp_charges,
            slippage_cost=slippage,
        )

    def calculate_round_trip(
        self,
        *,
        entry_price: float,
        exit_price: float,
        quantity: int,
        cfg: ChargesConfig,
        direction: str = "LONG",
        include_slippage: bool = True,
    ) -> Dict[str, Any]:
        is_long = (direction or "LONG").strip().upper() != "SHORT"
        buy_px = entry_price if is_long else exit_price
        sell_px = exit_price if is_long else entry_price
        buy_leg = self.calculate_leg(side="BUY", price=buy_px, quantity=quantity, cfg=cfg, include_slippage=include_slippage)
        sell_leg = self.calculate_leg(side="SELL", price=sell_px, quantity=quantity, cfg=cfg, include_slippage=include_slippage)
        combined = ChargeBreakdown()
        combined.add(buy_leg)
        combined.add(sell_leg)

        gross_pnl = (sell_px - buy_px) * max(0, int(quantity))
        net_pnl_before_slippage = gross_pnl - combined.statutory_and_brokerage
        net_pnl = gross_pnl - combined.total_cost_including_slippage
        breakeven_pts = (combined.total_cost_including_slippage / max(1, int(quantity))) if quantity > 0 else 0.0

        return {
            "gross_pnl": round(gross_pnl, 2),
            "net_pnl_before_slippage": round(net_pnl_before_slippage, 2),
            "net_pnl": round(net_pnl, 2),
            "breakeven_points": round(breakeven_pts, 4),
            "charges": combined.to_dict(),
        }


def list_charge_presets() -> Dict[str, Any]:
    return {
        "segments": [{"id": s, "label": SEGMENT_LABELS[s]} for s in VALID_SEGMENTS],
        "profiles": {
            prof: {seg: cfg.to_dict() for seg, cfg in seg_map.items()}
            for prof, seg_map in PRESET_SCHEDULES.items()
        },
    }


from core.container import lazy_singleton as _lazy_singleton

charges_engine = _lazy_singleton("charges_engine", ChargesEngine)

__all__ = [
    "ChargeBreakdown",
    "ChargesConfig",
    "ChargesEngine",
    "EXCHANGE_TXN_RATES",
    "IPFT_RATES",
    "PRESET_SCHEDULES",
    "SEGMENT_LABELS",
    "VALID_PROFILES",
    "VALID_SEGMENTS",
    "charges_engine",
    "infer_segment_and_holding",
    "list_charge_presets",
]
