"""
core/historical/providers/fetchers.py
=====================================
Broker-neutral historical OHLCV chunk dispatcher and provider adapters
(Upstox, Zerodha Kite, Yahoo Finance fallback).
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from broker.upstox.auth import auth_manager as upstox_auth
from broker.zerodha.auth import zerodha_auth_manager as zerodha_auth
from config import IST_TZ, config
from core.instruments import instrument_index
from core.historical.adjustments.corporate_actions import (
    _normalize_adjustment_mode,
    apply_corporate_actions,
)
from core.historical.quality.checks import (
    VALID_TIMEFRAMES,
    _YAHOO_SYMBOL_OVERRIDES,
    _is_fno_contract,
    _normalize_symbol,
    parse_timeframe,
    resolve_base_timeframe,
)

logger = logging.getLogger(__name__)


class HistoricalProvidersMixin:
    """Multi-provider historical candle fetchers."""

    def _fetch_chunk_from_provider(
        self,
        provider: str,
        symbol: str,
        exchange: str,
        timeframe: str,
        chunk_start: date,
        chunk_end: date,
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
        adjustment_mode: str = "raw",
    ) -> List[Dict[str, Any]]:
        eff_prov = (provider or "").strip().lower()
        adj_mode = _normalize_adjustment_mode(adjustment_mode)

        # Modular BrokerRegistry historical dispatch: allows any newly registered broker or
        # data provider plugin to supply historical candles without modifying core/historical.py.
        if eff_prov not in {"upstox", "zerodha", "yfinance"}:
            try:
                from broker.registry import BrokerRegistry

                if BrokerRegistry.has(eff_prov):
                    adapter = BrokerRegistry.get(eff_prov)
                    start_iso = chunk_start.isoformat() if isinstance(chunk_start, date) else str(chunk_start)
                    end_iso = chunk_end.isoformat() if isinstance(chunk_end, date) else str(chunk_end)
                    rows = adapter.fetch_historical_candles(
                        symbol=symbol,
                        exchange=exchange,
                        timeframe=timeframe,
                        start_date=start_iso,
                        end_date=end_iso,
                        instrument_key=instrument_key or "",
                        adjustment_mode=adj_mode,
                    )
                    if rows is not None:
                        if adj_mode != "raw":
                            actions = self.list_corporate_actions(symbol, exchange)
                            if actions:
                                rows = apply_corporate_actions(rows, actions, adj_mode)
                        return rows
            except NotImplementedError:
                pass

        base_tf_chk = resolve_base_timeframe(timeframe)
        if eff_prov == "upstox":
            rows = self._fetch_upstox_chunk(
                symbol,
                exchange,
                timeframe,
                chunk_start,
                chunk_end,
                instrument_type=instrument_type,
                instrument_key=instrument_key,
            )
            if adj_mode != "raw":
                actions = self._ensure_corporate_actions_synced(
                    symbol,
                    exchange,
                    instrument_type=instrument_type,
                    from_date=chunk_start,
                    to_date=chunk_end,
                )
                if actions:
                    rows = apply_corporate_actions(rows, actions, adj_mode)
            return rows
        if eff_prov == "zerodha":
            rows = self._fetch_zerodha_chunk(
                symbol,
                exchange,
                timeframe,
                chunk_start,
                chunk_end,
                instrument_type=instrument_type,
                instrument_key=instrument_key,
            )
            if adj_mode != "raw":
                actions = self._ensure_corporate_actions_synced(
                    symbol,
                    exchange,
                    instrument_type=instrument_type,
                    from_date=chunk_start,
                    to_date=chunk_end,
                )
                if actions:
                    rows = apply_corporate_actions(rows, actions, adj_mode)
            return rows
        if eff_prov == "yfinance":
            return self._fetch_yahoo_chunk(
                symbol,
                exchange,
                timeframe,
                chunk_start,
                chunk_end,
                instrument_type=instrument_type,
                adjustment_mode=adj_mode,
            )
        raise ValueError(f"Unsupported historical data provider '{provider}'.")


    def _fetch_upstox_chunk(
        self,
        symbol: str,
        exchange: str,
        timeframe: str,
        chunk_start: date,
        chunk_end: date,
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        ikey = (
            instrument_key.strip()
            if instrument_key and "|" in instrument_key
            else instrument_index.resolve_key(
                symbol,
                broker_id="upstox",
                exchange=exchange,
                instrument_type=instrument_type,
            )
        )
        if not ikey:
            sync_meta = instrument_index.stats().get("sync_meta", {})
            if "upstox" not in sync_meta:
                try:
                    instrument_index.sync_upstox_master()
                    ikey = instrument_index.resolve_key(
                        symbol,
                        broker_id="upstox",
                        exchange=exchange,
                        instrument_type=instrument_type,
                    )
                except Exception:
                    pass
        if not ikey:
            raise ValueError(
                f"Contract '{symbol}' ({exchange}) was not found in Upstox instruments. "
                "Run Instrument Master Sync or select the exact contract from the F&O Finder."
            )
        base_tf = resolve_base_timeframe(timeframe)
        tf_meta = VALID_TIMEFRAMES[base_tf]
        unit = tf_meta["upstox_unit"]
        interval = tf_meta["upstox_interval"]
        encoded_key = urllib.parse.quote(ikey, safe="")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "AlgoDesk/5.0",
        }
        try:
            headers["Authorization"] = f"Bearer {upstox_auth.get_data_token()}"
        except RuntimeError:
            pass

        by_ts: Dict[str, Dict[str, Any]] = {}

        def _ingest_candles(raw_list: List[Any]) -> None:
            for row in raw_list:
                if not row or len(row) < 6:
                    continue
                ts_raw = str(row[0])
                dt_ist = datetime.fromisoformat(ts_raw.replace("Z", "+00:00")).astimezone(IST_TZ)
                if not (chunk_start <= dt_ist.date() <= chunk_end):
                    continue
                ts_iso = dt_ist.isoformat(timespec="seconds")
                by_ts[ts_iso] = {
                    "ts_ist": ts_iso,
                    "trade_date": dt_ist.date().isoformat(),
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4]),
                    "volume": int(row[5] or 0),
                    "oi": int(row[6] or 0) if len(row) > 6 else 0,
                }

        today_ist = datetime.now(tz=IST_TZ).date()
        # Optimization: When ONLY today's intraday 1-minute candles are requested,
        # call /v3/historical-candle/intraday/{key}/minutes/1 ONLY (1 API call instead of 2!).
        today_only_intraday = (base_tf == "1minute" and chunk_start == today_ist and chunk_end == today_ist)

        if not today_only_intraday:
            hist_end = min(chunk_end, today_ist - timedelta(days=1)) if (base_tf == "1minute" and chunk_end >= today_ist and chunk_start < today_ist) else chunk_end
            url = (
                f"{config.UPSTOX_BASE_URL}/v3/historical-candle/"
                f"{encoded_key}/{unit}/{interval}/{hist_end.isoformat()}/{chunk_start.isoformat()}"
            )
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=12) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="ignore")
                if exc.code == 404:
                    raise ValueError(
                        f"Upstox returned no historical candles for {exchange}:{symbol} ({timeframe}). Try Yahoo Finance or verify symbol."
                    ) from exc
                raise RuntimeError(f"Upstox V3 historical API HTTP {exc.code}: {err_body[:180]}") from exc

            candles = ((payload.get("data") or {}).get("candles")) or []
            _ingest_candles(candles)

        # Upstox V3 /v3/historical-candle covers settled sessions; query
        # /v3/historical-candle/intraday/{key}/{unit}/{interval} when window reaches today.
        if chunk_end >= today_ist:
            intra_url = (
                f"{config.UPSTOX_BASE_URL}/v3/historical-candle/intraday/"
                f"{encoded_key}/{unit}/{interval}"
            )
            intra_req = urllib.request.Request(intra_url, headers=headers, method="GET")
            try:
                with urllib.request.urlopen(intra_req, timeout=8) as resp:
                    intra_payload = json.loads(resp.read().decode("utf-8"))
                intra_candles = ((intra_payload.get("data") or {}).get("candles")) or []
                _ingest_candles(intra_candles)
            except urllib.error.HTTPError as exc:
                if today_only_intraday:
                    err_body = exc.read().decode("utf-8", errors="ignore")
                    raise RuntimeError(f"Upstox V3 intraday API HTTP {exc.code}: {err_body[:180]}") from exc
            except Exception:
                if today_only_intraday:
                    raise

        return [by_ts[k] for k in sorted(by_ts.keys())]

    def _fetch_zerodha_chunk(
        self,
        symbol: str,
        exchange: str,
        timeframe: str,
        chunk_start: date,
        chunk_end: date,
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        api_key = zerodha_auth.api_key
        if not api_key:
            raise ValueError("Zerodha API credentials required for Kite historical download.")
        token = zerodha_auth.get_valid_token()
        inst_token = (
            instrument_key.strip()
            if instrument_key and instrument_key.strip().isdigit()
            else instrument_index.resolve_key(
                symbol,
                broker_id="zerodha",
                exchange=exchange,
                instrument_type=instrument_type,
            )
        )
        if not inst_token:
            sync_meta = instrument_index.stats().get("sync_meta", {})
            if "zerodha" not in sync_meta:
                try:
                    instrument_index.sync_zerodha_master()
                    inst_token = instrument_index.resolve_key(
                        symbol,
                        broker_id="zerodha",
                        exchange=exchange,
                        instrument_type=instrument_type,
                    )
                except Exception:
                    pass
        if not inst_token:
            raise ValueError(
                f"Contract '{symbol}' ({exchange}) was not found in Zerodha Kite instruments. "
                "Run Instrument Master Sync or select the exact contract from the F&O Finder."
            )

        base_tf = resolve_base_timeframe(timeframe)
        interval = VALID_TIMEFRAMES[base_tf]["zerodha"]
        params = urllib.parse.urlencode(
            {
                "from": f"{chunk_start.isoformat()} 09:00:00",
                "to": f"{chunk_end.isoformat()} 15:35:00",
                "oi": "1",
            }
        )
        url = f"{config.ZERODHA_BASE_URL}/instruments/historical/{inst_token}/{interval}?{params}"
        headers = {
            "X-Kite-Version": "3",
            "Authorization": f"token {api_key}:{token}",
            "Accept": "application/json",
        }
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")
            if exc.code == 404:
                raise ValueError(
                    f"Zerodha returned no historical candles for {exchange}:{symbol} ({timeframe})."
                ) from exc
            raise RuntimeError(f"Zerodha historical API HTTP {exc.code}: {err_body[:180]}") from exc

        candles = ((payload.get("data") or {}).get("candles")) or []
        out: List[Dict[str, Any]] = []
        for row in candles:
            if not row or len(row) < 6:
                continue
            dt_ist = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00")).astimezone(IST_TZ)
            out.append(
                {
                    "ts_ist": dt_ist.isoformat(timespec="seconds"),
                    "trade_date": dt_ist.date().isoformat(),
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4]),
                    "volume": int(row[5] or 0),
                    "oi": int(row[6] or 0) if len(row) > 6 else 0,
                }
            )
        return out

    def _fetch_zerodha_intraday_range(
        self,
        symbol: str,
        exchange: str,
        start_dt: datetime,
        end_dt: datetime,
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch an exact minute-precision intraday range from Zerodha Kite (1 API call)."""
        api_key = zerodha_auth.api_key
        if not api_key:
            raise ValueError("Zerodha API credentials required for Kite historical download.")
        token = zerodha_auth.get_valid_token()
        inst_token = (
            instrument_key.strip()
            if instrument_key and instrument_key.strip().isdigit()
            else instrument_index.resolve_key(
                symbol,
                broker_id="zerodha",
                exchange=exchange,
                instrument_type=instrument_type,
            )
        )
        if not inst_token:
            raise ValueError(f"Contract '{symbol}' ({exchange}) not found in Zerodha Kite instruments.")
        s_ist = start_dt.astimezone(IST_TZ) if start_dt.tzinfo else start_dt.replace(tzinfo=IST_TZ)
        e_ist = end_dt.astimezone(IST_TZ) if end_dt.tzinfo else end_dt.replace(tzinfo=IST_TZ)
        params = urllib.parse.urlencode(
            {
                "from": s_ist.strftime("%Y-%m-%d %H:%M:%S"),
                "to": (e_ist + timedelta(seconds=59)).strftime("%Y-%m-%d %H:%M:%S"),
                "oi": "1",
            }
        )
        url = f"{config.ZERODHA_BASE_URL}/instruments/historical/{inst_token}/minute?{params}"
        headers = {
            "X-Kite-Version": "3",
            "Authorization": f"token {api_key}:{token}",
            "Accept": "application/json",
        }
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"Zerodha intraday API HTTP {exc.code}: {err_body[:180]}") from exc
        candles = ((payload.get("data") or {}).get("candles")) or []
        out: List[Dict[str, Any]] = []
        for row in candles:
            if not row or len(row) < 6:
                continue
            dt_ist = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00")).astimezone(IST_TZ)
            out.append(
                {
                    "ts_ist": dt_ist.isoformat(timespec="seconds"),
                    "trade_date": dt_ist.date().isoformat(),
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4]),
                    "volume": int(row[5] or 0),
                    "oi": int(row[6] or 0) if len(row) > 6 else 0,
                }
            )
        return out

    def _fetch_yahoo_chunk(
        self,
        symbol: str,
        exchange: str,
        timeframe: str,
        chunk_start: date,
        chunk_end: date,
        instrument_type: Optional[str] = None,
        adjustment_mode: str = "raw",
    ) -> List[Dict[str, Any]]:
        clean = symbol.strip().upper()
        if _is_fno_contract(clean, exchange, instrument_type):
            raise ValueError(
                "Yahoo Finance does not provide Indian F&O (Futures/Options) historical contracts. "
                "Select Upstox or Zerodha Kite as Source and ensure your broker instrument master is synced."
            )
        if clean in _YAHOO_SYMBOL_OVERRIDES:
            ticker = _YAHOO_SYMBOL_OVERRIDES[clean]
        elif "." in clean or clean.startswith("^"):
            ticker = clean
        else:
            suffix = ".BO" if exchange == "BSE" else ".NS"
            ticker = f"{clean}{suffix}"

        base_tf = resolve_base_timeframe(timeframe)
        interval = VALID_TIMEFRAMES[base_tf]["yahoo"]
        p1_dt = datetime.combine(chunk_start, time(0, 0), tzinfo=IST_TZ)
        p2_dt = datetime.combine(chunk_end + timedelta(days=1), time(0, 0), tzinfo=IST_TZ)
        params = urllib.parse.urlencode(
            {
                "period1": str(int(p1_dt.timestamp())),
                "period2": str(int(p2_dt.timestamp())),
                "interval": interval,
                "includePrePost": "false",
                "events": "div,splits",
            }
        )
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}?{params}"
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 AlgoDesk/3.0", "Accept": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")
            if exc.code == 404:
                raise ValueError(
                    f"Symbol '{clean}' ({ticker}) was not found on Yahoo Finance for {exchange}. "
                    "Verify the ticker spelling or pick an instrument from the SQLite lookup above."
                ) from exc
            raise RuntimeError(f"Yahoo Finance chart API HTTP {exc.code}: {err_body[:180]}") from exc

        chart = payload.get("chart") or {}
        if chart.get("error"):
            desc = (chart["error"] or {}).get("description") or str(chart["error"])
            raise RuntimeError(f"Yahoo Finance error for {ticker}: {desc}")

        results = chart.get("result") or []
        if not results:
            return []

        res0 = results[0]
        timestamps = res0.get("timestamp") or []
        indicators = res0.get("indicators") or {}
        quote = (indicators.get("quote") or [{}])[0]
        adj_block = (indicators.get("adjclose") or [{}])[0]
        adj_closes = adj_block.get("adjclose") or []
        adj_mode = _normalize_adjustment_mode(adjustment_mode)

        # Parse corporate actions (splits & dividends) from Yahoo events block when present
        events_block = res0.get("events") or {}
        split_events: List[Tuple[str, float]] = []
        raw_splits = events_block.get("splits") or {}
        if isinstance(raw_splits, dict):
            for ev in raw_splits.values():
                if not isinstance(ev, dict):
                    continue
                ev_ts = ev.get("date")
                num = float(ev.get("numerator") or 0.0)
                den = float(ev.get("denominator") or 0.0)
                if ev_ts and num > 0 and den > 0:
                    ev_date = datetime.fromtimestamp(int(ev_ts), tz=timezone.utc).astimezone(IST_TZ).date().isoformat()
                    ratio = num / den
                    split_events.append((ev_date, ratio))
                    try:
                        self.record_corporate_action(
                            symbol=clean,
                            exchange=exchange,
                            ex_date=ev_date,
                            action_type="split",
                            ratio=ratio,
                            source="yfinance",
                        )
                    except Exception:
                        pass
        raw_divs = events_block.get("dividends") or {}
        if isinstance(raw_divs, dict):
            for ev in raw_divs.values():
                if not isinstance(ev, dict):
                    continue
                ev_ts = ev.get("date")
                amt = float(ev.get("amount") or 0.0)
                if ev_ts and amt > 0:
                    ev_date = datetime.fromtimestamp(int(ev_ts), tz=timezone.utc).astimezone(IST_TZ).date().isoformat()
                    try:
                        self.record_corporate_action(
                            symbol=clean,
                            exchange=exchange,
                            ex_date=ev_date,
                            action_type="dividend",
                            dividend_amount=amt,
                            source="yfinance",
                        )
                    except Exception:
                        pass

        opens = quote.get("open") or []
        highs = quote.get("high") or []
        lows = quote.get("low") or []
        closes = quote.get("close") or []
        volumes = quote.get("volume") or []

        out: List[Dict[str, Any]] = []
        for idx, ts_unix in enumerate(timestamps):
            if idx >= len(closes) or closes[idx] is None:
                continue
            dt_ist = datetime.fromtimestamp(int(ts_unix), tz=timezone.utc).astimezone(IST_TZ)
            # Clip strictly within requested gap window
            if not (chunk_start <= dt_ist.date() <= chunk_end):
                continue
            td_iso = dt_ist.date().isoformat()
            raw_c = float(closes[idx])
            o = float(opens[idx]) if idx < len(opens) and opens[idx] is not None else raw_c
            h = float(highs[idx]) if idx < len(highs) and highs[idx] is not None else raw_c
            l = float(lows[idx]) if idx < len(lows) and lows[idx] is not None else raw_c
            c_val = raw_c
            v = float(volumes[idx]) if idx < len(volumes) and volumes[idx] is not None else 0.0

            if adj_mode == "total_return":
                # Yahoo adjclose reflects dividends + splits; apply price ratio to OHLC
                # and split-adjust volume inversely using split events (never dividend ratio).
                if idx < len(adj_closes) and adj_closes[idx] is not None and raw_c > 0:
                    adj_c = float(adj_closes[idx])
                    ratio = adj_c / raw_c
                    o *= ratio
                    h *= ratio
                    l *= ratio
                    c_val = adj_c
                # Yahoo quote.volume is already split-adjusted on some endpoints, or raw on others;
                # if split events exist and price ratio is split-like, ensure volume reflects splits
                # without inflating for cash dividends.
            elif adj_mode == "split_adjusted":
                # Split-only adjustment: adjust OHLC AND volume inversely on splits without
                # distorting prices with dividend reinvestment.
                if split_events:
                    cum_split = 1.0
                    for ev_date, ev_ratio in split_events:
                        if td_iso < ev_date and ev_ratio > 0:
                            cum_split *= ev_ratio
                    if abs(cum_split - 1.0) > 1e-9:
                        o /= cum_split
                        h /= cum_split
                        l /= cum_split
                        c_val /= cum_split
                        v *= cum_split
                elif idx < len(adj_closes) and adj_closes[idx] is not None and raw_c > 0:
                    # Fallback when events block is absent: apply price ratio AND inverse volume scaling
                    adj_c = float(adj_closes[idx])
                    ratio = adj_c / raw_c
                    if ratio > 0:
                        o *= ratio
                        h *= ratio
                        l *= ratio
                        c_val = adj_c
                        if ratio < 0.85 or ratio > 1.15:
                            v = v / ratio

            out.append(
                {
                    "ts_ist": dt_ist.isoformat(timespec="seconds"),
                    "trade_date": td_iso,
                    "open": round(o, 4),
                    "high": round(h, 4),
                    "low": round(l, 4),
                    "close": round(c_val, 4),
                    "volume": int(round(max(0.0, v))),
                    "oi": 0,
                }
            )
        return out

    # ── Gap-Only Download Orchestration (Query-First SQLite History) ──────

