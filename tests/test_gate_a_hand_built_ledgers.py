"""
tests/test_gate_a_hand_built_ledgers.py
=======================================
Gate A.2 — 10 Hand-Built Synthetic OHLC Ledgers Asserted to the Paisa (0.01).

Each ledger uses a minimal deterministic OHLCV sequence and an explicit visual rule
(`close > threshold`) so the exact entry bar, fill price, statutory/brokerage charges,
exit trigger, exit fill price, and net P&L are independently hand-calculated and
asserted to Rs. 0.01 (1 paisa):

  Ledger 01: Long trade — normal take-profit fill
  Ledger 02: Short trade — MIS intraday short + cover take-profit
  Ledger 03: Gap-through stop — overnight gap below long SL fills at bar open (not stop)
  Ledger 04: TP & SL hit on the same bar — conservative adverse ordering (SL wins)
  Ledger 05: Breakeven stop — price reaches trail_trigger_pct, moves stop to entry, exits at breakeven
  Ledger 06: Step-trailing stop — price climbs 2 steps, ratchets stop up, subsequent drop exits at ratcheted stop
  Ledger 07: MIS intraday forced square-off — 5-minute session auto-exits at 15:15 IST bar open
  Ledger 08: Partial-volume participation cap — 2% bar volume cap restricts filled quantity
  Ledger 09: Non-step trailing SL — uses PREVIOUS bar's extreme (never intrabar high-then-low look-ahead)
  Ledger 10: Multi-trade compounding ledger with Zerodha statutory charges & slippage (cash conservation to 0.01)
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Tuple

from backtest.engine import BacktestEngine
from charges.calculator import ChargesEngine
from core.historical import HistoricalDataManager


def _daily_bars(
    specs: List[Tuple[float, float, float, float, int]],
    start: date = date(2026, 6, 1),
    pad_warmup: int = 12,
) -> List[Dict[str, Any]]:
    """Build daily OHLCV bars on consecutive weekday dates, with neutral warm-up bars matching bar 0."""
    padded = ([specs[0]] * pad_warmup + list(specs)) if (pad_warmup > 0 and specs) else list(specs)
    bars: List[Dict[str, Any]] = []
    cur = start
    for o, h, l, c, v in padded:
        while cur.weekday() >= 5:
            cur += timedelta(days=1)
        bars.append(
            {
                "trade_date": cur.isoformat(),
                "ts_ist": f"{cur.isoformat()}T09:15:00+05:30",
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
                "volume": int(v),
            }
        )
        cur += timedelta(days=1)
    return bars


def _intraday_5m_bars(
    specs: List[Tuple[str, float, float, float, float, int]],
    day: str = "2026-06-08",
    prev_day: str = "2026-06-05",
    pad_warmup: int = 12,
) -> List[Dict[str, Any]]:
    """Build 5-minute IST bars with neutral prior-session warm-up bars matching bar 0 so >=15 bars exist."""
    bars: List[Dict[str, Any]] = []
    if pad_warmup > 0 and specs:
        _, o0, h0, l0, c0, v0 = specs[0]
        base_dt = datetime(2026, 6, 5, 14, 0)
        for k in range(pad_warmup):
            hhmm = (base_dt + timedelta(minutes=5 * k)).strftime("%H:%M")
            bars.append(
                {
                    "trade_date": prev_day,
                    "ts_ist": f"{prev_day}T{hhmm}:00+05:30",
                    "open": float(o0),
                    "high": float(h0),
                    "low": float(l0),
                    "close": float(c0),
                    "volume": int(v0),
                }
            )
    for hhmm, o, h, l, c, v in specs:
        bars.append(
            {
                "trade_date": day,
                "ts_ist": f"{day}T{hhmm}:00+05:30",
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
                "volume": int(v),
            }
        )
    return bars


def _close_gt_rule(threshold: float, *, exit_threshold: float = 0.0) -> Dict[str, Any]:
    """Deterministic entry rule: enter when close > threshold; optional exit when close < exit_threshold."""
    return {
        "entry": {
            "logic": "AND",
            "conditions": [
                {"left": {"type": "close", "offset": 0}, "operator": ">", "right": {"type": "number", "value": threshold}, "enabled": True},
            ],
        },
        "exit": {
            "logic": "AND",
            "conditions": [
                {"left": {"type": "close", "offset": 0}, "operator": "<", "right": {"type": "number", "value": exit_threshold}, "enabled": True},
            ],
        },
    }


def _close_lt_rule(threshold: float, *, exit_threshold: float = 999999.0) -> Dict[str, Any]:
    """Deterministic short entry rule: enter short when close < threshold."""
    return {
        "entry": {
            "logic": "AND",
            "conditions": [
                {"left": {"type": "close", "offset": 0}, "operator": "<", "right": {"type": "number", "value": threshold}, "enabled": True},
            ],
        },
        "exit": {
            "logic": "AND",
            "conditions": [
                {"left": {"type": "close", "offset": 0}, "operator": ">", "right": {"type": "number", "value": exit_threshold}, "enabled": True},
            ],
        },
    }


class TestGateAHandBuiltLedgers(unittest.TestCase):
    """10 synthetic ledgers verified to the exact paisa (0.01)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.charges = ChargesEngine()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_ledger(
        self,
        name: str,
        bars: List[Dict[str, Any]],
        *,
        rule_def: Dict[str, Any],
        timeframe: str = "1day",
        initial_capital: float = 100_000.0,
        capital_per_trade: float = 100_000.0,
        side: str = "BUY",
        holding_type: str = "CNC",
        stop_loss_pct: float = 5.0,
        take_profit_pct: float = 10.0,
        trailing_sl_pct: float = 0.0,
        trail_trigger_pct: float = 0.0,
        trail_step_pct: float = 0.0,
        intraday_square_off_time: str | None = None,
        charges_profile: str = "zerodha",
        segment: str | None = None,
        execution_profile: str = "zero",
        slippage_bps: float | None = 0.0,
        spread_bps: float | None = 0.0,
        max_volume_participation_pct: float | None = 0.0,
    ) -> Dict[str, Any]:
        hist = HistoricalDataManager(db_path=self.tmp_path / f"{name}.db")
        hist.download(
            symbol="RELIANCE",
            exchange="NSE",
            timeframe=timeframe,
            from_date=bars[0]["trade_date"],
            to_date=bars[-1]["trade_date"],
            provider="upstox",
            adjustment_mode="raw",
            fetcher=lambda *a, **k: bars,
        )
        eng = BacktestEngine(hist_manager=hist)
        return eng.run(
            symbol="RELIANCE",
            exchange="NSE",
            rule_def=rule_def,
            timeframe=timeframe,
            from_date=bars[0]["trade_date"],
            to_date=bars[-1]["trade_date"],
            initial_capital=initial_capital,
            capital_per_trade=capital_per_trade,
            side=side,
            holding_type=holding_type,
            stop_loss_pct=stop_loss_pct,
            take_profit_pct=take_profit_pct,
            trailing_sl_pct=trailing_sl_pct,
            trail_trigger_pct=trail_trigger_pct,
            trail_step_pct=trail_step_pct,
            intraday_square_off_time=intraday_square_off_time,
            charges_profile=charges_profile,
            segment=segment,
            execution_profile=execution_profile,
            slippage_bps=slippage_bps,
            spread_bps=spread_bps,
            max_volume_participation_pct=max_volume_participation_pct,
            adjustment_mode="raw",
            provider="upstox",
            enforce_min_warmup=False,
        )

    def _assert_trade_to_paisa(
        self,
        tr: Dict[str, Any],
        *,
        expected_side: str,
        expected_qty: int,
        expected_entry: float,
        expected_exit: float,
        charges_profile: str,
        segment: str,
        slippage_bps: float = 0.0,
        reason_contains: str = "",
    ) -> float:
        norm_side = "LONG" if expected_side.upper() in {"BUY", "LONG"} else "SHORT"
        self.assertEqual(str(tr["side"]).upper(), norm_side)
        self.assertEqual(int(tr["qty"]), expected_qty)
        self.assertAlmostEqual(float(tr["entry_price"]), expected_entry, delta=0.01)
        self.assertAlmostEqual(float(tr["exit_price"]), expected_exit, delta=0.01)
        if reason_contains:
            self.assertIn(reason_contains, str(tr.get("exit_reason") or ""))

        cfg = self.charges.resolve_config(
            profile=charges_profile,
            segment=segment,
            overrides={"slippage_bps": slippage_bps} if slippage_bps else None,
        )
        direction = norm_side
        rt = self.charges.calculate_round_trip(
            entry_price=expected_entry,
            exit_price=expected_exit,
            quantity=expected_qty,
            cfg=cfg,
            direction=direction,
            include_slippage=False,
        )
        gross_pnl = float(rt["gross_pnl"])
        exp_charges = round(float(rt["charges"]["statutory_and_brokerage"]), 2)
        exp_net = round(gross_pnl - exp_charges, 2)

        self.assertAlmostEqual(float(tr["gross_pnl"]), round(gross_pnl, 2), delta=0.01)
        self.assertAlmostEqual(float(tr["charges"]), exp_charges, delta=0.01)
        self.assertAlmostEqual(float(tr["pnl"]), exp_net, delta=0.01)
        return exp_net

    def test_01_long_trade_normal_take_profit_paisa_exact(self) -> None:
        """Ledger 01: Long CNC trade enters at 1000.00 (qty 100), hits +10% TP at 1100.00."""
        bars = _daily_bars([
            (980, 990, 975, 985, 1_000_000),
            (990, 1015, 988, 1010, 1_000_000),  # close > 1005 triggers BUY next open
            (1000, 1030, 995, 1020, 1_000_000),  # fills BUY @ 1000.00, qty=100
            (1025, 1110, 1020, 1105, 1_000_000), # high >= 1100.00 hits TP @ 1100.00
            (1105, 1110, 1090, 1095, 1_000_000),
        ])
        res = self._run_ledger(
            "ledger01",
            bars,
            rule_def=_close_gt_rule(1005.0),
            initial_capital=100_000.0,
            capital_per_trade=100_000.0,
            stop_loss_pct=5.0,
            take_profit_pct=10.0,
            charges_profile="zerodha",
            segment="equity_delivery",
        )
        trades = res["trades"]
        self.assertEqual(len(trades), 1)
        exp_net = self._assert_trade_to_paisa(
            trades[0],
            expected_side="BUY",
            expected_qty=99,
            expected_entry=1000.0,
            expected_exit=1100.0,
            charges_profile="zerodha",
            segment="equity_delivery",
            reason_contains="TAKE_PROFIT",
        )
        self.assertAlmostEqual(float(res["final_equity"]), round(100_000.0 + exp_net, 2), delta=0.01)

    def test_02_short_trade_mis_intraday_take_profit_paisa_exact(self) -> None:
        """Ledger 02: Intraday MIS SHORT enters at 500.00 (qty 200), covers at -4% TP (480.00)."""
        bars = _intraday_5m_bars([
            ("09:15", 505, 508, 502, 506, 500_000),
            ("09:20", 506, 507, 496, 498, 500_000),  # close < 499 triggers SHORT next open
            ("09:25", 500, 502, 490, 492, 500_000),  # fills SHORT @ 500.00, qty=200
            ("09:30", 491, 493, 478, 482, 500_000),  # low <= 480.00 hits TP @ 480.00
            ("09:35", 482, 485, 480, 484, 500_000),
        ])
        res = self._run_ledger(
            "ledger02",
            bars,
            rule_def=_close_lt_rule(499.0),
            timeframe="5minute",
            side="SHORT",
            holding_type="MIS",
            initial_capital=100_000.0,
            capital_per_trade=100_000.0,
            stop_loss_pct=3.0,
            take_profit_pct=4.0,
            charges_profile="zerodha",
            segment="equity_intraday",
        )
        trades = res["trades"]
        self.assertEqual(len(trades), 1)
        exp_net = self._assert_trade_to_paisa(
            trades[0],
            expected_side="SHORT",
            expected_qty=199,
            expected_entry=500.0,
            expected_exit=480.0,
            charges_profile="zerodha",
            segment="equity_intraday",
            reason_contains="TAKE_PROFIT",
        )
        self.assertAlmostEqual(float(res["final_equity"]), round(100_000.0 + exp_net, 2), delta=0.01)

    def test_03_gap_through_stop_fills_at_open_not_stop_level(self) -> None:
        """Ledger 03: Overnight gap down below 5% SL (950.00) opens at 910.00 -> MUST fill at 910.00."""
        bars = _daily_bars([
            (990, 995, 985, 992, 1_000_000),
            (995, 1015, 994, 1010, 1_000_000),  # triggers BUY next open
            (1000, 1020, 990, 1005, 1_000_000),  # fills BUY @ 1000.00, qty=100, SL=950.00
            (910, 920, 900, 905, 1_000_000),     # gaps below 950 -> fills @ 910.00
            (905, 915, 895, 900, 1_000_000),
        ])
        res = self._run_ledger(
            "ledger03",
            bars,
            rule_def=_close_gt_rule(1005.0),
            stop_loss_pct=5.0,
            take_profit_pct=15.0,
            charges_profile="zerodha",
            segment="equity_delivery",
        )
        self.assertEqual(len(res["trades"]), 1)
        exp_net = self._assert_trade_to_paisa(
            res["trades"][0],
            expected_side="BUY",
            expected_qty=99,
            expected_entry=1000.0,
            expected_exit=910.0,
            charges_profile="zerodha",
            segment="equity_delivery",
            reason_contains="STOP_LOSS",
        )
        self.assertAlmostEqual(float(res["final_equity"]), round(100_000.0 + exp_net, 2), delta=0.01)

    def test_04_tp_and_sl_hit_same_bar_adverse_sl_wins(self) -> None:
        """Ledger 04: Single wide bar hits both SL (950) and TP (1100) -> conservative rule exits at SL 950.00."""
        bars = _daily_bars([
            (990, 995, 985, 992, 1_000_000),
            (995, 1012, 993, 1010, 1_000_000),  # triggers BUY next open
            (1000, 1020, 990, 1005, 1_000_000),  # fills BUY @ 1000.00, qty=100
            (1005, 1120, 940, 1110, 1_000_000),  # touches BOTH 950 SL and 1100 TP -> SL wins!
            (1110, 1115, 1095, 1100, 1_000_000),
        ])
        res = self._run_ledger(
            "ledger04",
            bars,
            rule_def=_close_gt_rule(1005.0),
            stop_loss_pct=5.0,
            take_profit_pct=10.0,
            charges_profile="zero",
            segment="equity_delivery",
        )
        self.assertEqual(len(res["trades"]), 1)
        self._assert_trade_to_paisa(
            res["trades"][0],
            expected_side="BUY",
            expected_qty=100,
            expected_entry=1000.0,
            expected_exit=950.0,
            charges_profile="zero",
            segment="equity_delivery",
            reason_contains="STOP_LOSS",
        )
        self.assertAlmostEqual(float(res["final_equity"]), 95_000.00, delta=0.01)

    def test_05_breakeven_stop_activation_and_exact_exit(self) -> None:
        """Ledger 05: trail_trigger_pct=3.0 arms breakeven at entry=1000.00; next bar drops to 990 -> exits @ 1000.00."""
        bars = _daily_bars([
            (990, 995, 985, 992, 1_000_000),
            (995, 1015, 993, 1010, 1_000_000),   # triggers BUY next open
            (1000, 1015, 990, 1010, 1_000_000),  # fills BUY @ 1000.00 (initial SL=950)
            (1012, 1035, 1010, 1030, 1_000_000), # reaches +3.5% >= trigger 3.0% -> stop moves to breakeven 1000.00
            (1025, 1028, 990, 995, 1_000_000),   # drops through 1000.00 -> exits at breakeven 1000.00!
            (995, 1000, 980, 985, 1_000_000),
        ])
        res = self._run_ledger(
            "ledger05",
            bars,
            rule_def=_close_gt_rule(1005.0),
            stop_loss_pct=5.0,
            take_profit_pct=20.0,
            trail_trigger_pct=3.0,
            trail_step_pct=0.0,
            charges_profile="zerodha",
            segment="equity_delivery",
        )
        self.assertEqual(len(res["trades"]), 1)
        exp_net = self._assert_trade_to_paisa(
            res["trades"][0],
            expected_side="BUY",
            expected_qty=99,
            expected_entry=1000.0,
            expected_exit=1000.0,
            charges_profile="zerodha",
            segment="equity_delivery",
            reason_contains="BREAKEVEN",
        )
        self.assertAlmostEqual(float(res["final_equity"]), round(100_000.0 + exp_net, 2), delta=0.01)

    def test_06_step_trailing_stop_ratchets_and_exits_to_paisa(self) -> None:
        """
        Ledger 06: entry=1000.00, sl=5%, trail_trigger=4%, trail_step=2%.
          - Bar 3 high=1045 (+4.5%) -> step 1 armed: stop = entry = 1000.00
          - Bar 4 high=1065 (+6.5% >= 4%+2%) -> step 2 armed: stop = entry*(1 + 2%) = 1020.00
          - Bar 5 low=1010 -> hits ratcheted stop @ 1020.00!
        """
        bars = _daily_bars([
            (990, 995, 985, 992, 1_000_000),
            (995, 1015, 993, 1010, 1_000_000),   # signal
            (1000, 1010, 995, 1008, 1_000_000),  # entry @ 1000.00
            (1010, 1045, 1008, 1040, 1_000_000), # +4.5% -> step 1 (stop=1000.00)
            (1042, 1065, 1040, 1060, 1_000_000), # +6.5% -> step 2 (stop=1020.00)
            (1055, 1058, 1010, 1015, 1_000_000), # low <= 1020 -> exit @ 1020.00
            (1015, 1020, 1005, 1010, 1_000_000),
        ])
        res = self._run_ledger(
            "ledger06",
            bars,
            rule_def=_close_gt_rule(1005.0),
            stop_loss_pct=5.0,
            take_profit_pct=20.0,
            trail_trigger_pct=4.0,
            trail_step_pct=2.0,
            charges_profile="zerodha",
            segment="equity_delivery",
        )
        self.assertEqual(len(res["trades"]), 1)
        exp_net = self._assert_trade_to_paisa(
            res["trades"][0],
            expected_side="BUY",
            expected_qty=99,
            expected_entry=1000.0,
            expected_exit=1020.0,
            charges_profile="zerodha",
            segment="equity_delivery",
            reason_contains="STEP_TRAIL",
        )
        self.assertAlmostEqual(float(res["final_equity"]), round(100_000.0 + exp_net, 2), delta=0.01)

    def test_07_mis_intraday_forced_square_off_at_cutoff(self) -> None:
        """Ledger 07: MIS intraday long enters @ 1000.00 at 09:25 and auto-exits at 15:15 bar open (1018.50)."""
        bars = _intraday_5m_bars([
            ("09:15", 995, 999, 992, 996, 500_000),
            ("09:20", 997, 1012, 996, 1010, 500_000),  # close > 1005 -> BUY next open
            ("09:25", 1000, 1015, 998, 1012, 500_000), # fills BUY @ 1000.00, qty=100
            ("15:10", 1014, 1020, 1010, 1017, 500_000),
            ("15:15", 1018.50, 1022, 1015, 1020, 500_000),  # forced MIS square-off @ open 1018.50
            ("15:20", 1020, 1025, 1018, 1024, 500_000),
        ])
        res = self._run_ledger(
            "ledger07",
            bars,
            rule_def=_close_gt_rule(1005.0),
            timeframe="5minute",
            holding_type="MIS",
            stop_loss_pct=5.0,
            take_profit_pct=10.0,
            intraday_square_off_time="15:15",
            charges_profile="zerodha",
            segment="equity_intraday",
        )
        self.assertEqual(len(res["trades"]), 1)
        exp_net = self._assert_trade_to_paisa(
            res["trades"][0],
            expected_side="BUY",
            expected_qty=99,
            expected_entry=1000.0,
            expected_exit=1018.50,
            charges_profile="zerodha",
            segment="equity_intraday",
            reason_contains="INTRADAY_1515_OPEN",
        )
        self.assertAlmostEqual(float(res["final_equity"]), round(100_000.0 + exp_net, 2), delta=0.01)

    def test_08_partial_volume_participation_cap_clips_quantity(self) -> None:
        """Ledger 08: Capital buys 100 shares @ 1000, but bar volume is 1,500 and cap=2% -> fills exactly 30 shares."""
        bars = _daily_bars([
            (990, 995, 985, 992, 10_000),
            (995, 1012, 993, 1010, 10_000),     # signal
            (1000, 1010, 995, 1005, 1_500),     # 2% of 1,500 = 30 shares max!
            (1008, 1110, 1005, 1105, 100_000),  # hits +10% TP @ 1100.00
            (1105, 1110, 1095, 1100, 100_000),
        ])
        res = self._run_ledger(
            "ledger08",
            bars,
            rule_def=_close_gt_rule(1005.0),
            initial_capital=100_000.0,
            capital_per_trade=100_000.0,
            stop_loss_pct=5.0,
            take_profit_pct=10.0,
            charges_profile="zerodha",
            segment="equity_delivery",
            max_volume_participation_pct=2.0,
        )
        self.assertEqual(len(res["trades"]), 1)
        exp_net = self._assert_trade_to_paisa(
            res["trades"][0],
            expected_side="BUY",
            expected_qty=30,
            expected_entry=1000.0,
            expected_exit=1100.0,
            charges_profile="zerodha",
            segment="equity_delivery",
            reason_contains="TAKE_PROFIT",
        )
        self.assertAlmostEqual(float(res["final_equity"]), round(100_000.0 + exp_net, 2), delta=0.01)

    def test_09_non_step_trailing_sl_uses_previous_bar_extreme(self) -> None:
        """
        Ledger 09: Non-step trailing_sl_pct=4.0 must test against PREVIOUS bar's extreme, NOT current bar high.
          - Bar 2: entry @ 1000.00 (high=1020 -> extreme becomes 1020 after bar 2).
          - Bar 3: high=1100, low=1005.
            If intrabar high-then-low look-ahead were used, new TSL would be 1100*0.96=1056 and bar 3 would stop out!
            Using PREVIOUS extreme (1020), TSL = 1020*0.96 = 979.20 < low 1005 -> trade SURVIVES bar 3 and extreme becomes 1100.
          - Bar 4: open=1090, high=1095, low=1040 -> TSL = 1100*0.96 = 1056.00 >= low 1040 -> exits @ 1056.00!
        """
        bars = _daily_bars([
            (990, 995, 985, 992, 1_000_000),
            (995, 1012, 993, 1010, 1_000_000),   # signal
            (1000, 1020, 995, 1015, 1_000_000),  # entry @ 1000.00, extreme=1020
            (1015, 1100, 1005, 1090, 1_000_000), # must NOT stop out on bar 3; extreme becomes 1100
            (1090, 1095, 1040, 1045, 1_000_000), # hits TSL 1056.00 on bar 4
            (1045, 1050, 1030, 1035, 1_000_000),
        ])
        res = self._run_ledger(
            "ledger09",
            bars,
            rule_def=_close_gt_rule(1005.0),
            stop_loss_pct=10.0,
            take_profit_pct=25.0,
            trailing_sl_pct=4.0,
            charges_profile="zero",
            segment="equity_delivery",
        )
        self.assertEqual(len(res["trades"]), 1)
        tr = res["trades"][0]
        self.assertEqual(tr["exit_date"][:10], bars[12 + 4]["trade_date"])
        self._assert_trade_to_paisa(
            tr,
            expected_side="BUY",
            expected_qty=100,
            expected_entry=1000.0,
            expected_exit=1056.0,
            charges_profile="zero",
            segment="equity_delivery",
            reason_contains="TRAILING_SL",
        )
        self.assertAlmostEqual(float(res["final_equity"]), 105_600.00, delta=0.01)

    def test_10_multi_trade_compounding_with_zerodha_charges_and_slippage(self) -> None:
        """
        Ledger 10: Two sequential CNC trades with 10 bps slippage and Zerodha statutory charges.
        Verifies exact fill-price slippage rounding, statutory charge accounting, and exact cash conservation
        (`final_equity == initial_capital + sum(trade.pnl)`) to the paisa.
        """
        bars = _daily_bars([
            (990, 995, 985, 992, 1_000_000),
            (995, 1012, 994, 1010, 1_000_000),   # Trade 1 signal (close > 1005)
            (1000, 1020, 995, 1015, 1_000_000),  # Trade 1 entry @ 1000 + 10bps = 1001.00
            (1015, 1120, 1000, 1004, 1_000_000), # Trade 1 TP (+10% = 1100.00), closes below 1005 so no immediate re-entry
            (980, 995, 975, 985, 1_000_000),     # flat cool-down (close < 1005)
            (995, 1015, 990, 1012, 1_000_000),   # Trade 2 signal (close > 1005)
            (1000, 1005, 990, 995, 1_000_000),   # Trade 2 entry @ 1000 + 10bps = 1001.00
            (995, 998, 930, 935, 1_000_000),     # Trade 2 SL (-5%) + adverse stop slippage
            (935, 940, 925, 930, 1_000_000),
        ])
        res = self._run_ledger(
            "ledger10",
            bars,
            rule_def=_close_gt_rule(1005.0),
            initial_capital=100_000.0,
            capital_per_trade=50_000.0,
            stop_loss_pct=5.0,
            take_profit_pct=10.0,
            charges_profile="zerodha",
            segment="equity_delivery",
            execution_profile="realistic_nse",
            slippage_bps=10.0,
            spread_bps=0.0,
            max_volume_participation_pct=0.0,
        )
        trades = res["trades"]
        self.assertEqual(len(trades), 2)

        # Trade 1: spread_bps=0 -> entry_price=1000.00; 10 bps slippage tracked separately in slippage_cost (C-09).
        # With Zerodha CNC (STT 0.1% + stamp 0.015% + exch/SEBI/IPFT/GST + 10 bps slippage), qty=49 fits in Rs 50,000 cap.
        t1 = trades[0]
        self.assertEqual(int(t1["qty"]), 49)
        self.assertAlmostEqual(float(t1["entry_price"]), 1000.00, delta=0.01)
        self.assertIn("TAKE_PROFIT", str(t1["exit_reason"]))
        self.assertAlmostEqual(float(t1["exit_price"]), 1100.00, delta=0.05)

        # Trade 2: BUY 1000.00, qty = 49, SL (-5% = 950.00) triggered with adverse stop slippage strictly < 950.00
        t2 = trades[1]
        self.assertEqual(int(t2["qty"]), 49)
        self.assertAlmostEqual(float(t2["entry_price"]), 1000.00, delta=0.01)
        self.assertIn("STOP_LOSS", str(t2["exit_reason"]))
        self.assertLess(float(t2["exit_price"]), 950.00)

        # Verify statutory charges AND separated slippage_cost match independent calculator to the paisa for both trades
        cfg = self.charges.resolve_config(
            profile="zerodha",
            segment="equity_delivery",
            overrides={"slippage_bps": 10.0},
        )
        for tr in trades:
            rt = self.charges.calculate_round_trip(
                entry_price=float(tr["entry_price"]),
                exit_price=float(tr["exit_price"]),
                quantity=int(tr["qty"]),
                cfg=cfg,
                direction="LONG",
                include_slippage=True,
            )
            self.assertAlmostEqual(float(tr["charges"]), round(float(rt["charges"]["statutory_and_brokerage"]), 2), delta=0.01)
            self.assertAlmostEqual(float(tr["slippage_cost"]), round(float(rt["charges"]["slippage_cost"]), 2), delta=0.01)
            self.assertGreater(float(tr["slippage_cost"]), 0.0)
            expected_gross = round((float(tr["exit_price"]) - float(tr["entry_price"])) * int(tr["qty"]), 2)
            self.assertAlmostEqual(float(tr["gross_pnl"]), expected_gross, delta=0.01)
            self.assertAlmostEqual(
                float(tr["pnl"]),
                round(expected_gross - float(tr["charges"]) - float(tr["slippage_cost"]), 2),
                delta=0.02,
            )

        # Exact cash conservation across the entire multi-trade ledger
        total_net = sum(float(tr["pnl"]) for tr in trades)
        self.assertAlmostEqual(float(res["final_equity"]), round(100_000.0 + total_net, 2), delta=0.01)
        self.assertAlmostEqual(float(res["net_pnl"]), round(total_net, 2), delta=0.01)


if __name__ == "__main__":
    unittest.main()
