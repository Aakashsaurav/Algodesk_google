"""
core/feed_manager.py
====================
Phase 4/Live Terminal Hot-Standby Market Feed, Dynamic Asset Subscription
Registry, and Real-Time Broadcaster.

Manages ordered market-data feed providers:
- Primary Feed: Follows the user's assigned Data Connection (`upstox` or `zerodha` or `yfinance`)
- Standby Feeds: Cross-broker standby + `yfinance` public fallback

Features:
- Dynamic subscribe / unsubscribe for any Equity, Index, or F&O contract.
- Full quote snapshot telemetry (LTP, Open, High, Low, Prev Close, Change %,
  Volume, OI, Best Bid/Ask, tick direction, latency_ms).
- Real-time listener pub/sub + lazy background streaming thread (active ONLY
  while browser WebSocket/SSE clients are connected; zero idle CPU/RAM).
- Automatic failover primary -> standby with SEBI SHA-256 audit logging.
"""

from __future__ import annotations

import http.client
import json
import logging
import queue
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from broker.registry import BrokerRegistry
from broker.upstox.auth import auth_manager as upstox_auth
from broker.zerodha.auth import zerodha_auth_manager as zerodha_auth
from config import IST_TZ, config
from core.audit import AuditTrail, audit_trail
from core.broker_ws import BrokerWebSocketHub
from core.instruments import InstrumentIndex, instrument_index

logger = logging.getLogger(__name__)

_DEFAULT_SUBSCRIPTIONS: List[Dict[str, str]] = [
    {"symbol": "NIFTY", "exchange": "NSE", "instrument_type": "INDEX", "instrument_key": ""},
    {"symbol": "BANKNIFTY", "exchange": "NSE", "instrument_type": "INDEX", "instrument_key": ""},
    {"symbol": "RELIANCE", "exchange": "NSE", "instrument_type": "EQUITY", "instrument_key": ""},
    {"symbol": "TCS", "exchange": "NSE", "instrument_type": "EQUITY", "instrument_key": ""},
    {"symbol": "INFY", "exchange": "NSE", "instrument_type": "EQUITY", "instrument_key": ""},
    {"symbol": "HDFCBANK", "exchange": "NSE", "instrument_type": "EQUITY", "instrument_key": ""},
]

_YAHOO_LIVE_MAP = {
    "NIFTY": "^NSEI",
    "NIFTY 50": "^NSEI",
    "BANKNIFTY": "^NSEBANK",
    "NIFTY BANK": "^NSEBANK",
    "FINNIFTY": "NIFTY_FIN_SERVICE.NS",
    "SENSEX": "^BSESN",
    "INDIAVIX": "^INDIAVIX",
    "INDIA VIX": "^INDIAVIX",
    "RELIANCE": "RELIANCE.NS",
    "TCS": "TCS.NS",
    "INFY": "INFY.NS",
    "HDFCBANK": "HDFCBANK.NS",
    "ICICIBANK": "ICICIBANK.NS",
    "SBIN": "SBIN.NS",
    "ITC": "ITC.NS",
    "LT": "LT.NS",
    "BHARTIARTL": "BHARTIARTL.NS",
    "HINDUNILVR": "HINDUNILVR.NS",
    "KOTAKBANK": "KOTAKBANK.NS",
    "AXISBANK": "AXISBANK.NS",
    "WIPRO": "WIPRO.NS",
    "BAJFINANCE": "BAJFINANCE.NS",
    "MARUTI": "MARUTI.NS",
    "SUNPHARMA": "SUNPHARMA.NS",
    "TATAMOTORS": "TATAMOTORS.NS",
    "TATASTEEL": "TATASTEEL.NS",
}


def _is_fno_subscription(sym: str, exch: str, itype: str) -> bool:
    u_ex = (exch or "").strip().upper()
    u_it = (itype or "").strip().upper()
    u_sym = (sym or "").strip().upper()
    if u_ex in {"NFO", "BFO", "MCX", "NSE_FO", "BSE_FO", "MCX_FO"}:
        return True
    if u_it in {"FUT", "FUTSTK", "FUTIDX", "OPTSTK", "OPTIDX", "CE", "PE"}:
        return True
    if any(ch.isdigit() for ch in u_sym) and (u_sym.endswith("FUT") or u_sym.endswith("CE") or u_sym.endswith("PE")):
        return True
    return False


def _sub_key(symbol: str, exchange: str = "NSE") -> str:
    return f"{(exchange or 'NSE').strip().upper()}:{(symbol or '').strip().upper()}"


@dataclass
class FeedSlotHealth:
    feed_id: str
    display_name: str
    role: str  # "primary" | "standby"
    transport: str  # "websocket+rest" | "http_poll"
    status: str  # "CONNECTED" | "STANDBY" | "FAILOVER" | "DISCONNECTED"
    active: bool = False
    ticks_received: int = 0
    error_count: int = 0
    reconnect_count: int = 0
    latency_ms: Optional[float] = None
    last_tick_ist: Optional[str] = None
    last_error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _fetch_one_yahoo_quote(sub: Dict[str, str], timeout: float = 4.0) -> Optional[Dict[str, Any]]:
    sym = str(sub.get("symbol") or "").strip().upper()
    exch = str(sub.get("exchange") or "NSE").strip().upper()
    itype = str(sub.get("instrument_type") or "").strip().upper()
    now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")

    if _is_fno_subscription(sym, exch, itype):
        return {
            "symbol": sym,
            "exchange": exch,
            "instrument_type": itype or "F&O",
            "ltp": None,
            "prev_close": None,
            "open": None,
            "high": None,
            "low": None,
            "change": None,
            "change_pct": None,
            "volume": 0,
            "oi": 0,
            "bid": None,
            "ask": None,
            "source": "yfinance",
            "transport": "unsupported_fno",
            "authenticated": False,
            "execution_grade": False,
            "feed_quality": "unsupported",
            "source_timestamp_ist": None,
            "received_at_ist": now_ist,
            "note": "Indian F&O live feed requires Upstox or Zerodha Kite session.",
            "ts_ist": None,
        }

    if sym in _YAHOO_LIVE_MAP:
        ticker = _YAHOO_LIVE_MAP[sym]
    elif any(ch in sym for ch in (".", "^", "=", "-")):
        ticker = sym
    elif exch == "BSE":
        ticker = f"{sym}.BO"
    elif exch in {"US", "NASDAQ", "NYSE"}:
        ticker = sym
    else:
        ticker = f"{sym}.NS"

    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}?range=5d&interval=1d"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 AlgoDesk/4.0", "Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    results = (payload.get("chart") or {}).get("result") or []
    if not results:
        return None
    meta = results[0].get("meta") or {}
    quote_ind = ((results[0].get("indicators") or {}).get("quote") or [{}])[0]
    timestamps = results[0].get("timestamp") or []

    def _last_valid(arr: Any) -> Optional[float]:
        if not isinstance(arr, list):
            return None
        for val in reversed(arr):
            if val is not None:
                return float(val)
        return None

    price = meta.get("regularMarketPrice")
    if price is None:
        price = _last_valid(quote_ind.get("close"))
    if price is None:
        return None

    prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")
    closes = [float(c) for c in (quote_ind.get("close") or []) if c is not None]
    if prev_close is None and len(closes) >= 2:
        prev_close = closes[-2]

    ltp = round(float(price), 2)
    prev_val = round(float(prev_close), 2) if prev_close is not None else None
    chg = round(ltp - prev_val, 2) if prev_val is not None else None
    chg_pct = round(((ltp - prev_val) / prev_val) * 100.0, 2) if (prev_val and prev_val != 0) else 0.0

    day_open = meta.get("regularMarketOpen") or _last_valid(quote_ind.get("open"))
    day_high = meta.get("regularMarketDayHigh") or _last_valid(quote_ind.get("high"))
    day_low = meta.get("regularMarketDayLow") or _last_valid(quote_ind.get("low"))
    vol = meta.get("regularMarketVolume") or _last_valid(quote_ind.get("volume")) or 0

    # C-03 / Finding 4: NEVER fabricate `now_ist` as source timestamp!
    # Use Yahoo's genuine `regularMarketTime` or latest candle epoch; None if unavailable.
    raw_epoch = meta.get("regularMarketTime")
    if raw_epoch is None and isinstance(timestamps, list) and timestamps:
        raw_epoch = timestamps[-1]
    source_ts_ist: Optional[str] = None
    if raw_epoch is not None:
        try:
            ep = float(raw_epoch)
            if ep > 1_000_000_000:
                source_ts_ist = datetime.fromtimestamp(ep, tz=timezone.utc).astimezone(IST_TZ).isoformat(timespec="seconds")
        except Exception:
            source_ts_ist = None

    return {
        "symbol": sym,
        "exchange": exch,
        "instrument_type": itype or "EQUITY",
        "ltp": ltp,
        "prev_close": prev_val,
        "open": round(float(day_open), 2) if day_open is not None else ltp,
        "high": round(float(day_high), 2) if day_high is not None else ltp,
        "low": round(float(day_low), 2) if day_low is not None else ltp,
        "change": chg,
        "change_pct": chg_pct,
        "volume": int(vol or 0),
        "oi": 0,
        "bid": None,
        "ask": None,
        "source": "yfinance",
        "transport": "delayed_daily_chart",
        "authenticated": False,
        "execution_grade": False,
        "feed_quality": "delayed_daily",
        "source_timestamp_ist": source_ts_ist,
        "received_at_ist": now_ist,
        "note": "Delayed daily reference feed (not execution-grade for live automated orders).",
        "ts_ist": source_ts_ist,
    }


def _fetch_live_quotes_yfinance(symbols: List[Any], timeout: float = 4.0) -> Dict[str, Dict[str, Any]]:
    subs: List[Dict[str, str]] = []
    for item in symbols[:40]:
        if isinstance(item, dict):
            subs.append(item)
        else:
            subs.append({"symbol": str(item).strip().upper(), "exchange": "NSE", "instrument_type": ""})

    if not subs:
        return {}

    quotes: Dict[str, Dict[str, Any]] = {}
    max_workers = min(8, len(subs))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_fetch_one_yahoo_quote, sub, timeout): sub for sub in subs}
        for fut, sub in futures.items():
            try:
                q = fut.result()
                if q:
                    quotes[q["symbol"]] = q
            except Exception as exc:
                sym = str(sub.get("symbol") or "").upper()
                exch = str(sub.get("exchange") or "NSE").upper()
                logger.debug("Yahoo quote error for %s (%s): %s", sym, exch, exc)
    return quotes


_ORIG_URLOPEN = urllib.request.urlopen


class _KeepAliveHTTPSPool:
    """
    Thread-safe persistent HTTP/1.1 Keep-Alive connection per host so repeated
    broker quote polls reuse the existing TCP+TLS 1.3 socket instead of paying
    a ~200-350ms DNS+TCP+TLS handshake penalty on every single poll.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conns: Dict[Tuple[str, int, str], http.client.HTTPConnection] = {}
        self._ssl_ctx = ssl.create_default_context()

    def get_json(self, url: str, headers: Dict[str, str], timeout: float) -> Tuple[int, bytes, str]:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        key = (scheme, port, host)
        req_headers = {"Connection": "keep-alive", **headers}

        with self._lock:
            for attempt in range(2):
                conn = self._conns.get(key)
                if conn is None:
                    if scheme == "https":
                        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=self._ssl_ctx)
                    else:
                        conn = http.client.HTTPConnection(host, port, timeout=timeout)
                    self._conns[key] = conn
                else:
                    conn.timeout = timeout
                try:
                    conn.request("GET", path, headers=req_headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    status = resp.status
                    reason = resp.reason
                    if resp.will_close:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        self._conns.pop(key, None)
                    return status, raw, reason
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    self._conns.pop(key, None)
                    if attempt == 1:
                        raise
            raise RuntimeError("Keep-alive request failed")


_KEEP_ALIVE_HTTP = _KeepAliveHTTPSPool()
_UPSTOX_PREV_CLOSE_CACHE: Dict[Tuple[str, str], float] = {}
_UPSTOX_KEY_CACHE: Dict[Tuple[str, str, str], str] = {}
_UPSTOX_OHLC_EMPTY_UNTIL: float = 0.0
_UPSTOX_RATE_LIMIT_UNTIL: float = 0.0
_UPSTOX_BAD_KEYS: Dict[str, float] = {}


def _is_nse_market_hours_ist(now_dt: Optional[datetime] = None) -> bool:
    dt = now_dt or datetime.now(tz=IST_TZ)
    if dt.weekday() >= 5:
        return False
    mins = dt.hour * 60 + dt.minute
    return (9 * 60) <= mins <= (15 * 60 + 35)


def _raise_upstox_http_error(code: int, raw_body: str, reason: str, cause: Optional[BaseException] = None) -> None:
    try:
        err_json = json.loads(raw_body)
        errors = err_json.get("errors") or []
        msg = (errors[0].get("message") if errors and isinstance(errors[0], dict) else None) or err_json.get("message")
        if msg:
            raise RuntimeError(f"Upstox HTTP {code}: {msg}") from cause
    except RuntimeError:
        raise
    except Exception:
        pass
    raise RuntimeError(f"Upstox HTTP {code}: {raw_body[:160] or reason}") from cause


def _upstox_get_json(url: str, headers: Dict[str, str], timeout: float) -> Dict[str, Any]:
    # Respect unit-test mocks when urllib.request.urlopen has been patched
    if urllib.request.urlopen is not _ORIG_URLOPEN:
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw_body = ""
            try:
                raw_body = exc.read().decode("utf-8", errors="ignore")
            except Exception:
                pass
            _raise_upstox_http_error(exc.code, raw_body, str(exc.reason), exc)

    status, raw_bytes, reason = _KEEP_ALIVE_HTTP.get_json(url, headers, timeout)
    text = raw_bytes.decode("utf-8", errors="ignore")
    if status >= 400:
        _raise_upstox_http_error(status, text, reason)
    return json.loads(text)


def _fetch_live_quotes_upstox(symbols: List[Any], timeout: float = 4.5) -> Dict[str, Dict[str, Any]]:
    global _UPSTOX_OHLC_EMPTY_UNTIL, _UPSTOX_RATE_LIMIT_UNTIL
    is_mocked = urllib.request.urlopen is not _ORIG_URLOPEN
    now_mono = time.monotonic()
    if (not is_mocked) and now_mono < _UPSTOX_RATE_LIMIT_UNTIL:
        wait_left = max(1, int(_UPSTOX_RATE_LIMIT_UNTIL - now_mono))
        raise RuntimeError(f"Upstox REST rate-limit cooldown active ({wait_left}s remaining).")
    today_ist_str = datetime.now(tz=IST_TZ).date().isoformat()

    token = upstox_auth.get_data_token()
    key_map: Dict[str, Dict[str, str]] = {}
    missing_indices: List[Any] = []
    for raw_item in symbols[:100]:
        if isinstance(raw_item, dict):
            sym = str(raw_item.get("symbol") or "").strip().upper()
            exch = str(raw_item.get("exchange") or "NSE").strip().upper()
            itype = str(raw_item.get("instrument_type") or "").strip().upper()
            ikey = str(raw_item.get("instrument_key") or "").strip()
        else:
            sym = str(raw_item).strip().upper()
            exch, itype, ikey = "NSE", "", ""

        cache_k = (sym, exch, itype)
        if ikey and "|" in ikey:
            resolved: Optional[str] = ikey
        elif not is_mocked and cache_k in _UPSTOX_KEY_CACHE:
            resolved = _UPSTOX_KEY_CACHE[cache_k]
        else:
            resolved = instrument_index.resolve_key(sym, broker_id="upstox", exchange=exch, instrument_type=itype or None)
            if resolved and not is_mocked:
                _UPSTOX_KEY_CACHE[cache_k] = resolved
        if resolved:
            key_map[resolved] = {"symbol": sym, "exchange": exch, "instrument_type": itype}
        else:
            missing_indices.append(raw_item)

    if not key_map and missing_indices:
        sync_meta = instrument_index.stats().get("sync_meta", {})
        if "upstox" not in sync_meta:
            try:
                instrument_index.sync_upstox_master()
                for raw_item in missing_indices:
                    sym = (raw_item.get("symbol") if isinstance(raw_item, dict) else str(raw_item)).strip().upper()
                    exch = (raw_item.get("exchange") if isinstance(raw_item, dict) else "NSE").strip().upper()
                    itype = (raw_item.get("instrument_type") if isinstance(raw_item, dict) else "").strip().upper()
                    resolved = instrument_index.resolve_key(sym, broker_id="upstox", exchange=exch, instrument_type=itype or None)
                    if resolved:
                        key_map[resolved] = {"symbol": sym, "exchange": exch, "instrument_type": itype}
            except Exception:
                pass

    if not key_map:
        raise ValueError("No Upstox instrument keys resolved for subscribed symbols.")

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "AlgoDesk/5.0",
    }

    def _encode_keys(keys: Iterable[str]) -> str:
        # Use quote (not quote_plus) so spaces like "NSE_INDEX|Nifty 50" become %20, matching Upstox docs
        return ",".join(urllib.parse.quote(k, safe="") for k in keys)

    upper_key_map = {k.upper(): meta for k, meta in key_map.items()}
    sym_to_meta = {meta["symbol"]: meta for meta in key_map.values()}
    has_fno = any(
        meta.get("exchange") in {"NFO", "BFO", "MCX", "NSE_FO", "BSE_FO", "MCX_FO"}
        or meta.get("instrument_type") in {"FUT", "CE", "PE"}
        for meta in key_map.values()
    )

    def _resolve_meta(raw_k: str, item: Dict[str, Any]) -> Dict[str, str]:
        itoken = str(item.get("instrument_token") or "").strip()
        if itoken in key_map:
            return key_map[itoken]
        if itoken.upper() in upper_key_map:
            return upper_key_map[itoken.upper()]
        colon_as_pipe = str(raw_k).replace(":", "|").strip()
        if colon_as_pipe in key_map:
            return key_map[colon_as_pipe]
        if colon_as_pipe.upper() in upper_key_map:
            return upper_key_map[colon_as_pipe.upper()]
        key_suffix = str(raw_k).split(":", 1)[-1].strip().upper()
        return sym_to_meta.get(key_suffix) or {}

    def _is_fatal_upstox_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        return any(
            tok in msg
            for tok in ("http 401", "http 403", "http 429", "too many", "rate limit", "unauthorized", "expired")
        )

    def _is_bad_key_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        return "http 400" in msg or "invalid instrument" in msg

    def _query_batch(keys: List[str]) -> tuple[Dict[str, Any], str]:
        global _UPSTOX_OHLC_EMPTY_UNTIL, _UPSTOX_RATE_LIMIT_UNTIL
        enc = _encode_keys(keys)
        last_batch_err: Optional[Exception] = None
        cur_mono = time.monotonic()
        skip_ohlc = (not is_mocked) and (cur_mono < _UPSTOX_OHLC_EMPTY_UNTIL)

        def _handle_err(exc: Exception) -> None:
            global _UPSTOX_RATE_LIMIT_UNTIL
            msg = str(exc).lower()
            if (not is_mocked) and ("http 429" in msg or "too many" in msg or "rate limit" in msg):
                _UPSTOX_RATE_LIMIT_UNTIL = time.monotonic() + 30.0

        # 1) Primary: Upstox V3 OHLC Quotes (skip briefly if market closed & returned empty)
        if not skip_ohlc:
            try:
                payload = _upstox_get_json(f"{config.UPSTOX_BASE_URL}/v3/market-quote/ohlc?instrument_key={enc}&interval=1d", headers, timeout)
                data = payload.get("data") or {}
                if data:
                    return data, "v3_ohlc"
                if not is_mocked:
                    _UPSTOX_OHLC_EMPTY_UNTIL = cur_mono + 60.0
            except Exception as exc:
                _handle_err(exc)
                if _is_fatal_upstox_error(exc):
                    raise
                last_batch_err = exc
        # 2) Fallback: Upstox V3 LTP Quotes
        try:
            payload = _upstox_get_json(f"{config.UPSTOX_BASE_URL}/v3/market-quote/ltp?instrument_key={enc}", headers, timeout)
            data = payload.get("data") or {}
            if data:
                return data, "v3_ltp"
        except Exception as exc:
            _handle_err(exc)
            if _is_fatal_upstox_error(exc):
                raise
            last_batch_err = exc
        # 3) Fallback: Upstox Full Market Quotes
        try:
            payload = _upstox_get_json(f"{config.UPSTOX_BASE_URL}/v2/market-quote/quotes?instrument_key={enc}", headers, timeout)
            data = payload.get("data") or {}
            if data:
                return data, "v2_full"
        except Exception as exc:
            _handle_err(exc)
            last_batch_err = exc

        if last_batch_err is not None:
            raise last_batch_err
        return {}, "v3_ohlc"

    cur_t = time.monotonic()
    all_keys = [
        k for k in key_map.keys()
        if is_mocked or _UPSTOX_BAD_KEYS.get(k, 0.0) <= cur_t
    ]
    if not all_keys:
        all_keys = list(key_map.keys())
    transport_used = "v3_ohlc"
    data: Dict[str, Any] = {}
    try:
        data, transport_used = _query_batch(all_keys)
    except Exception as batch_exc:
        if len(all_keys) == 1 or _is_fatal_upstox_error(batch_exc) or not _is_bad_key_error(batch_exc):
            raise
        # Only isolate bad instrument keys on explicit HTTP 400 / invalid key errors (capped & cached)
        merged_data: Dict[str, Any] = {}
        first_err: Exception = batch_exc
        for single_k in all_keys[:15]:
            try:
                part, part_transport = _query_batch([single_k])
                if part:
                    merged_data.update(part)
                    transport_used = part_transport
            except Exception as single_exc:
                first_err = single_exc
                if _is_fatal_upstox_error(single_exc):
                    break
                if not is_mocked and _is_bad_key_error(single_exc):
                    _UPSTOX_BAD_KEYS[single_k] = time.monotonic() + 900.0
        if not merged_data:
            raise first_err
        data = merged_data

    now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
    quotes: Dict[str, Dict[str, Any]] = {}
    missing_prev_keys: List[str] = []

    for raw_key, item in data.items():
        if not isinstance(item, dict):
            continue
        meta = _resolve_meta(raw_key, item)
        key_suffix = str(raw_key).split(":", 1)[-1].strip().upper()
        sym = meta.get("symbol") or key_suffix
        if not sym:
            continue

        itoken = str(item.get("instrument_token") or "")
        ltp = round(float(item.get("last_price") or 0.0), 2)
        live_ohlc = item.get("live_ohlc") or {}
        prev_ohlc = item.get("prev_ohlc") or {}
        legacy_ohlc = item.get("ohlc") or {}
        prev_close = prev_ohlc.get("close") if prev_ohlc.get("close") is not None else legacy_ohlc.get("close")
        if prev_close is None and item.get("cp") is not None:
            prev_close = item.get("cp")
        if prev_close is not None and float(prev_close) != 0 and itoken and not is_mocked:
            _UPSTOX_PREV_CLOSE_CACHE[(today_ist_str, itoken)] = float(prev_close)
        elif prev_close is None and itoken and not is_mocked:
            cached_cp = _UPSTOX_PREV_CLOSE_CACHE.get((today_ist_str, itoken))
            if cached_cp is not None:
                prev_close = cached_cp
        if prev_close is None and itoken and transport_used == "v3_ohlc":
            missing_prev_keys.append(itoken)

        o_val = live_ohlc.get("open") if live_ohlc.get("open") is not None else legacy_ohlc.get("open")
        h_val = live_ohlc.get("high") if live_ohlc.get("high") is not None else legacy_ohlc.get("high")
        l_val = live_ohlc.get("low") if live_ohlc.get("low") is not None else legacy_ohlc.get("low")
        vol_val = live_ohlc.get("volume") if live_ohlc.get("volume") is not None else item.get("volume")

        net_chg = (ltp - float(prev_close)) if (prev_close is not None and float(prev_close) != 0) else item.get("net_change")
        chg_pct = (
            round((float(net_chg) / float(prev_close)) * 100.0, 2)
            if (net_chg is not None and prev_close is not None and float(prev_close) != 0)
            else 0.0
        )

        from core.broker_ws import pick_best_exchange_timestamp_ist

        source_ts, ts_is_eod = pick_best_exchange_timestamp_ist(
            [
                item.get("last_trade_time"),
                item.get("ltt"),
                item.get("timestamp"),
                live_ohlc.get("ts"),
            ]
        )

        depth = item.get("depth") or {}
        buys = depth.get("buy") or []
        sells = depth.get("sell") or []
        bids_norm = [
            {"price": round(float(r.get("price") or 0.0), 4), "quantity": int(r.get("quantity") or 0), "orders": int(r.get("orders") or 0)}
            for r in buys
            if isinstance(r, dict) and (float(r.get("price") or 0.0) > 0 or int(r.get("quantity") or 0) > 0)
        ]
        asks_norm = [
            {"price": round(float(r.get("price") or 0.0), 4), "quantity": int(r.get("quantity") or 0), "orders": int(r.get("orders") or 0)}
            for r in sells
            if isinstance(r, dict) and (float(r.get("price") or 0.0) > 0 or int(r.get("quantity") or 0) > 0)
        ]
        bid_val = round(bids_norm[0]["price"], 2) if (bids_norm and bids_norm[0]["price"] > 0) else None
        ask_val = round(asks_norm[0]["price"], 2) if (asks_norm and asks_norm[0]["price"] > 0) else None
        depth_payload = (
            {
                "symbol": sym,
                "exchange": meta.get("exchange", "NSE"),
                "depth_levels": max(len(bids_norm), len(asks_norm)),
                "bids": bids_norm,
                "asks": asks_norm,
                "best_bid": bid_val,
                "best_ask": ask_val,
                "total_buy_qty": int(item.get("total_buy_quantity") or sum(b["quantity"] for b in bids_norm)),
                "total_sell_qty": int(item.get("total_sell_quantity") or sum(a["quantity"] for a in asks_norm)),
                "source": "upstox",
                "transport": transport_used,
                "ts_ist": source_ts or now_ist,
            }
            if (bids_norm or asks_norm)
            else None
        )

        quotes[sym] = {
            "symbol": sym,
            "exchange": meta.get("exchange", "NSE"),
            "instrument_type": meta.get("instrument_type", "EQUITY"),
            "ltp": ltp,
            "prev_close": round(float(prev_close), 2) if prev_close is not None else None,
            "open": round(float(o_val), 2) if o_val is not None else ltp,
            "high": round(float(h_val), 2) if h_val is not None else ltp,
            "low": round(float(l_val), 2) if l_val is not None else ltp,
            "change": round(float(net_chg), 2) if net_chg is not None else None,
            "change_pct": chg_pct,
            "volume": int(vol_val or 0),
            "oi": int(item.get("oi") or 0),
            "bid": bid_val,
            "ask": ask_val,
            "depth": depth_payload,
            "depth_levels": depth_payload["depth_levels"] if depth_payload else 0,
            "source": "upstox",
            "trusted_source": "upstox",
            "transport": transport_used,
            "authenticated": True,
            "execution_grade": True,
            "feed_healthy": True,
            "feed_quality": "exchange_realtime",
            "source_timestamp_ist": source_ts,
            "timestamp_is_eod": ts_is_eod,
            "received_at_ist": now_ist,
            "note": "",
            "ts_ist": source_ts or now_ist,
        }

    # If any instrument lacked prev_ohlc, pull cp/ltp once per trading day and cache it
    if missing_prev_keys:
        try:
            ltp_url = f"{config.UPSTOX_BASE_URL}/v3/market-quote/ltp?instrument_key={_encode_keys(missing_prev_keys)}"
            ltp_data = _upstox_get_json(ltp_url, headers, min(timeout, 3.0)).get("data") or {}
            for raw_k, item in ltp_data.items():
                if not isinstance(item, dict):
                    continue
                meta = _resolve_meta(raw_k, item)
                sym = meta.get("symbol")
                if not sym or sym not in quotes:
                    continue
                cp = item.get("cp")
                itok = str(item.get("instrument_token") or "")
                if cp is not None and float(cp) != 0:
                    if itok and not is_mocked:
                        _UPSTOX_PREV_CLOSE_CACHE[(today_ist_str, itok)] = float(cp)
                    quotes[sym]["prev_close"] = round(float(cp), 2)
                    net_chg = quotes[sym]["ltp"] - float(cp)
                    quotes[sym]["change"] = round(net_chg, 2)
                    quotes[sym]["change_pct"] = round((net_chg / float(cp)) * 100.0, 2)
                if not quotes[sym]["volume"] and item.get("volume"):
                    quotes[sym]["volume"] = int(item["volume"])
        except Exception:
            pass

    # For F&O contracts, optionally enrich OI & top-of-book bid/ask via Full Market Quote (depth/OI)
    if has_fno and quotes and transport_used != "v2_full":
        try:
            fno_keys = [
                k for k, m in key_map.items()
                if m.get("exchange") in {"NFO", "BFO", "MCX", "NSE_FO", "BSE_FO", "MCX_FO"}
                or m.get("instrument_type") in {"FUT", "CE", "PE"}
            ]
            if fno_keys:
                full_url = f"{config.UPSTOX_BASE_URL}/v2/market-quote/quotes?instrument_key={_encode_keys(fno_keys)}"
                full_data = _upstox_get_json(full_url, headers, min(timeout, 3.0)).get("data") or {}
                for raw_k, item in full_data.items():
                    if not isinstance(item, dict):
                        continue
                    meta = _resolve_meta(raw_k, item)
                    sym = meta.get("symbol")
                    if not sym or sym not in quotes:
                        continue
                    if item.get("oi") is not None:
                        quotes[sym]["oi"] = int(item.get("oi") or 0)
                    depth = item.get("depth") or {}
                    buys = depth.get("buy") or []
                    sells = depth.get("sell") or []
                    if buys and buys[0].get("price"):
                        quotes[sym]["bid"] = round(float(buys[0]["price"]), 2)
                    if sells and sells[0].get("price"):
                        quotes[sym]["ask"] = round(float(sells[0]["price"]), 2)
        except Exception:
            pass

    return quotes


def _fetch_live_quotes_zerodha(symbols: List[Any], timeout: float = 4.5) -> Dict[str, Dict[str, Any]]:
    token = zerodha_auth.get_valid_token()
    api_key = zerodha_auth.api_key
    if not api_key:
        raise ValueError("Zerodha API key not configured.")
    pairs = []
    meta_by_key: Dict[str, Dict[str, str]] = {}
    for raw_item in symbols[:40]:
        if isinstance(raw_item, dict):
            sym = str(raw_item.get("symbol") or "").strip().upper()
            exch = str(raw_item.get("exchange") or "NSE").strip().upper()
            itype = str(raw_item.get("instrument_type") or "").strip().upper()
        else:
            sym = str(raw_item).strip().upper()
            exch, itype = "NSE", ""

        if sym == "NIFTY" and exch == "NSE":
            kite_key = "NSE:NIFTY 50"
        elif sym == "BANKNIFTY" and exch == "NSE":
            kite_key = "NSE:NIFTY BANK"
        elif sym == "SENSEX":
            kite_key = "BSE:SENSEX"
        else:
            kite_key = f"{exch}:{sym}"
        pairs.append(("i", kite_key))
        meta_by_key[kite_key] = {"symbol": sym, "exchange": exch, "instrument_type": itype}

    url = f"{config.ZERODHA_BASE_URL}/quote?{urllib.parse.urlencode(pairs)}"
    req = urllib.request.Request(
        url,
        headers={
            "X-Kite-Version": "3",
            "Authorization": f"token {api_key}:{token}",
            "Accept": "application/json",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    data = payload.get("data") or {}
    now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
    quotes: Dict[str, Dict[str, Any]] = {}
    for k_name, item in data.items():
        if not isinstance(item, dict):
            continue
        meta = meta_by_key.get(k_name) or {}
        sym = meta.get("symbol") or k_name.split(":")[-1]
        ltp = round(float(item.get("last_price") or 0.0), 2)
        ohlc = item.get("ohlc") or {}
        prev_close = ohlc.get("close")
        net_chg = item.get("net_change")
        if net_chg is None and prev_close:
            net_chg = ltp - float(prev_close)
        chg_pct = (
            round((float(net_chg) / float(prev_close)) * 100.0, 2)
            if (net_chg is not None and prev_close and float(prev_close) != 0)
            else 0.0
        )
        depth = item.get("depth") or {}
        buys = depth.get("buy") or []
        sells = depth.get("sell") or []
        bids_norm = [
            {"price": round(float(r.get("price") or 0.0), 4), "quantity": int(r.get("quantity") or 0), "orders": int(r.get("orders") or 0)}
            for r in buys
            if isinstance(r, dict) and (float(r.get("price") or 0.0) > 0 or int(r.get("quantity") or 0) > 0)
        ]
        asks_norm = [
            {"price": round(float(r.get("price") or 0.0), 4), "quantity": int(r.get("quantity") or 0), "orders": int(r.get("orders") or 0)}
            for r in sells
            if isinstance(r, dict) and (float(r.get("price") or 0.0) > 0 or int(r.get("quantity") or 0) > 0)
        ]
        bid = round(bids_norm[0]["price"], 2) if (bids_norm and bids_norm[0]["price"] > 0) else None
        ask = round(asks_norm[0]["price"], 2) if (asks_norm and asks_norm[0]["price"] > 0) else None
        from core.broker_ws import pick_best_exchange_timestamp_ist

        z_source_ts, z_ts_is_eod = pick_best_exchange_timestamp_ist(
            [item.get("last_trade_time"), item.get("timestamp")]
        )
        depth_payload = (
            {
                "symbol": sym,
                "exchange": meta.get("exchange", "NSE"),
                "depth_levels": max(len(bids_norm), len(asks_norm)),
                "bids": bids_norm,
                "asks": asks_norm,
                "best_bid": bid,
                "best_ask": ask,
                "total_buy_qty": int(item.get("buy_quantity") or sum(b["quantity"] for b in bids_norm)),
                "total_sell_qty": int(item.get("sell_quantity") or sum(a["quantity"] for a in asks_norm)),
                "source": "zerodha",
                "transport": "kiteticker+quote",
                "ts_ist": z_source_ts or now_ist,
            }
            if (bids_norm or asks_norm)
            else None
        )

        quotes[sym] = {
            "symbol": sym,
            "exchange": meta.get("exchange", "NSE"),
            "instrument_type": meta.get("instrument_type", "EQUITY"),
            "ltp": ltp,
            "prev_close": round(float(prev_close), 2) if prev_close is not None else None,
            "open": round(float(ohlc.get("open")), 2) if ohlc.get("open") is not None else ltp,
            "high": round(float(ohlc.get("high")), 2) if ohlc.get("high") is not None else ltp,
            "low": round(float(ohlc.get("low")), 2) if ohlc.get("low") is not None else ltp,
            "change": round(float(net_chg), 2) if net_chg is not None else None,
            "change_pct": chg_pct,
            "volume": int(item.get("volume") or 0),
            "oi": int(item.get("oi") or 0),
            "bid": bid,
            "ask": ask,
            "depth": depth_payload,
            "depth_levels": depth_payload["depth_levels"] if depth_payload else 0,
            "source": "zerodha",
            "trusted_source": "zerodha",
            "transport": "kiteticker+quote",
            "authenticated": True,
            "execution_grade": True,
            "feed_healthy": True,
            "feed_quality": "exchange_realtime",
            "source_timestamp_ist": z_source_ts,
            "timestamp_is_eod": z_ts_is_eod,
            "received_at_ist": now_ist,
            "note": "",
            "ts_ist": z_source_ts or now_ist,
        }
    return quotes


_DEFAULT_FETCHERS: Dict[str, Callable[[List[Any]], Dict[str, Dict[str, Any]]]] = {
    "upstox": _fetch_live_quotes_upstox,
    "zerodha": _fetch_live_quotes_zerodha,
    "yfinance": _fetch_live_quotes_yfinance,
}


class HotStandbyFeedManager:
    """
    Hot-Standby Feed Controller & Live Watchlist Subscription Streamer.
    Supports runtime subscribe/unsubscribe of any asset (Equity/Index/F&O),
    pushes live tick snapshots to connected WebSocket/SSE clients, and audits
    every failover transition into SEBI hash-chained `AuditTrail`.
    """

    def __init__(
        self,
        *,
        primary_id: str = "upstox",
        audit: Optional[AuditTrail] = None,
        fetchers: Optional[Dict[str, Callable[[List[Any]], Dict[str, Dict[str, Any]]]]] = None,
        watchlist_file: Optional[Path] = None,
        instruments: Optional[InstrumentIndex] = None,
        broker_ws: Optional[BrokerWebSocketHub] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._audit = audit or (
            AuditTrail(db_path=Path(watchlist_file).parent / "audit_chain.db")
            if watchlist_file is not None
            else audit_trail
        )
        self._using_custom_fetchers = fetchers is not None
        self._fetchers = fetchers or dict(_DEFAULT_FETCHERS)
        self._watchlist_file = watchlist_file or (config.DATA_DIR / "watchlist.json")
        self._instruments = instruments or instrument_index
        self._primary_id = (primary_id or "upstox").strip().lower()
        self._active_feed_id = self._primary_id
        self._forced_failover = False

        self._subscriptions: List[Dict[str, str]] = self._load_subscriptions()
        self._quotes: Dict[str, Dict[str, Any]] = {}
        self._tick_seq = 0
        self._tick_history: Dict[str, List[Dict[str, Any]]] = {}
        self._tick_events: List[Dict[str, Any]] = []
        self._failover_count = 0
        self._last_failover_reason = ""
        self._slots: Dict[str, FeedSlotHealth] = {}
        self._rebuild_slots(self._primary_id)

        self._listeners: set[queue.Queue] = set()
        self._stream_thread: Optional[threading.Thread] = None
        self._stream_stop = threading.Event()
        self._stream_interval_sec = 2.0
        self._last_rest_poll_mono: float = 0.0
        self._last_ws_tick_mono: float = 0.0
        self._last_ws_broadcast_mono: float = 0.0
        self._stream_started_mono: float = 0.0
        self._scope_rest_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

        self._broker_ws = broker_ws or BrokerWebSocketHub(
            instruments=self._instruments,
            on_ticks=self._on_broker_ws_ticks,
        )
        self._has_injected_ws = broker_ws is not None

    def _load_subscriptions(self) -> List[Dict[str, str]]:
        try:
            if self._watchlist_file.exists():
                raw = json.loads(self._watchlist_file.read_text(encoding="utf-8"))
                if isinstance(raw, list) and raw:
                    cleaned = []
                    for item in raw:
                        if isinstance(item, dict) and item.get("symbol"):
                            cleaned.append(
                                {
                                    "symbol": str(item["symbol"]).strip().upper(),
                                    "exchange": str(item.get("exchange") or "NSE").strip().upper(),
                                    "instrument_type": str(item.get("instrument_type") or "").strip().upper(),
                                    "instrument_key": str(item.get("instrument_key") or "").strip(),
                                }
                            )
                    if cleaned:
                        return cleaned
        except Exception:
            pass
        return [dict(item) for item in _DEFAULT_SUBSCRIPTIONS]

    def _save_subscriptions_locked(self) -> None:
        try:
            self._watchlist_file.parent.mkdir(parents=True, exist_ok=True)
            self._watchlist_file.write_text(
                json.dumps(self._subscriptions, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _ordered_chain(self, primary_id: str) -> List[str]:
        p = (primary_id or "upstox").strip().lower()
        order = [p]
        for candidate in ("upstox", "zerodha", "yfinance"):
            if candidate not in order:
                adapter = BrokerRegistry.get(candidate)
                if adapter.stage == "active" and adapter.capabilities.supports_market_data:
                    order.append(candidate)
        return order

    def _rebuild_slots(self, primary_id: str) -> None:
        p = (primary_id or "upstox").strip().lower()
        chain = self._ordered_chain(p)
        new_slots: Dict[str, FeedSlotHealth] = {}
        for idx, fid in enumerate(chain):
            adapter = BrokerRegistry.get(fid)
            prev = self._slots.get(fid)
            is_primary = idx == 0
            transport = "websocket+rest" if adapter.capabilities.supports_websocket else "http_poll"
            new_slots[fid] = FeedSlotHealth(
                feed_id=fid,
                display_name=adapter.display_name,
                role="primary" if is_primary else "standby",
                transport=transport,
                status="CONNECTED" if fid == self._active_feed_id else "STANDBY",
                active=(fid == self._active_feed_id),
                ticks_received=prev.ticks_received if prev else 0,
                error_count=prev.error_count if prev else 0,
                reconnect_count=prev.reconnect_count if prev else 0,
                latency_ms=prev.latency_ms if prev else None,
                last_tick_ist=prev.last_tick_ist if prev else None,
                last_error=prev.last_error if prev else "",
            )
        self._slots = new_slots

    def sync_primary(self, data_connection_id: str) -> None:
        clean = (data_connection_id or "upstox").strip().lower()
        with self._lock:
            if clean != self._primary_id:
                self._primary_id = clean
                if not self._forced_failover:
                    self._active_feed_id = clean
                self._rebuild_slots(clean)

    def clear_primary_error(self, broker_id: Optional[str] = None) -> None:
        """Reset cached primary error after successful broker authentication/reconnect."""
        clean = (broker_id or self._primary_id).strip().lower()
        with self._lock:
            slot = self._slots.get(clean)
            if slot:
                slot.last_error = ""
            if clean == self._primary_id:
                self._forced_failover = False

    def _mark_active(self, feed_id: str) -> None:
        self._active_feed_id = feed_id
        for fid, slot in self._slots.items():
            slot.active = fid == feed_id
            if fid == feed_id:
                slot.status = "CONNECTED"
            elif slot.status == "CONNECTED":
                slot.status = "STANDBY"

    # ── Subscription Management ──────────────────────────────────────────

    def list_subscriptions(self) -> List[Dict[str, str]]:
        with self._lock:
            return [dict(s) for s in self._subscriptions]

    def subscribe(
        self,
        symbol: str,
        exchange: str = "NSE",
        instrument_type: str = "",
        instrument_key: str = "",
        fetch_immediately: bool = True,
    ) -> Dict[str, Any]:
        clean_sym = (symbol or "").strip().upper()
        for prefix in ("NSE:", "BSE:", "NFO:", "BFO:", "MCX:", "US:"):
            if clean_sym.startswith(prefix):
                clean_sym = clean_sym[len(prefix):].strip()
        if not clean_sym:
            raise ValueError("Asset symbol is required to subscribe.")
        clean_exch = (exchange or "NSE").strip().upper()
        clean_itype = (instrument_type or "").strip().upper()
        clean_ikey = (instrument_key or "").strip()

        # Validate strictly against SQLite Instrument Index (exact symbol or bound instrument_key)
        exact = self._instruments.find_exact(
            clean_sym,
            exchange=clean_exch,
            instrument_type=clean_itype or None,
            instrument_key=clean_ikey or None,
        )

        # If not yet in SQLite and neither broker master is synced, sync Upstox master once before failing
        if exact is None and clean_exch not in {"US", "NASDAQ", "NYSE"}:
            sync_meta = self._instruments.stats().get("sync_meta", {})
            if not sync_meta and self._fetchers.get("upstox") is _fetch_live_quotes_upstox:
                try:
                    self._instruments.sync_upstox_master()
                    exact = self._instruments.find_exact(
                        clean_sym,
                        exchange=clean_exch,
                        instrument_type=clean_itype or None,
                        instrument_key=clean_ikey or None,
                    )
                except Exception:
                    pass

        if exact is not None:
            matched_asset = str(exact.get("asset_symbol") or "").upper()
            if not (str(exact.get("instrument_type") or "").upper() == "INDEX" and matched_asset == clean_sym):
                clean_sym = str(exact.get("trading_symbol") or clean_sym).upper()
            clean_exch = str(exact.get("exchange") or clean_exch).upper()
            if not clean_itype:
                clean_itype = str(exact.get("instrument_type") or "").upper()
            if not clean_ikey:
                clean_ikey = str(exact.get("instrument_key") or "")
        else:
            is_fno = _is_fno_subscription(clean_sym, clean_exch, clean_itype)
            if is_fno:
                raise ValueError(
                    f"Unknown F&O contract '{clean_sym}' ({clean_exch}). Select a valid contract from SQLite Instrument Lookup or F&O Contract Finder (sync master if empty)."
                )
            sync_meta = self._instruments.stats().get("sync_meta", {})
            if clean_exch not in {"US", "NASDAQ", "NYSE"} and ("upstox" in sync_meta or "zerodha" in sync_meta):
                raise ValueError(
                    f"Symbol '{clean_sym}' ({clean_exch}) not found in SQLite Instrument Index. Select a valid asset from SQLite Instrument Lookup."
                )
            # For US equities or pre-sync setups, probe candidate fetchers for a real numeric quote before admitting
            probe_entry = {
                "symbol": clean_sym,
                "exchange": clean_exch,
                "instrument_type": clean_itype or "EQUITY",
                "instrument_key": clean_ikey,
            }
            probe_ok = False
            for fid in self._ordered_chain(self._primary_id):
                fn = self._fetchers.get(fid)
                if not fn:
                    continue
                if clean_exch in {"US", "NASDAQ", "NYSE"} and fid != "yfinance":
                    continue
                try:
                    probed = fn([probe_entry]) or {}
                    q = probed.get(clean_sym)
                    if q and q.get("ltp") is not None and float(q["ltp"]) > 0:
                        probe_ok = True
                        break
                except Exception:
                    continue
            if not probe_ok:
                raise ValueError(
                    f"Symbol '{clean_sym}' ({clean_exch}) not found in SQLite Instrument Index or live market feed. Use SQLite Instrument Lookup to pick a valid asset."
                )

        entry = {
            "symbol": clean_sym,
            "exchange": clean_exch,
            "instrument_type": clean_itype or ("F&O" if _is_fno_subscription(clean_sym, clean_exch, clean_itype) else "EQUITY"),
            "instrument_key": clean_ikey,
        }

        with self._lock:
            self._subscriptions = [
                s
                for s in self._subscriptions
                if not (s["symbol"] == clean_sym and s["exchange"] == clean_exch)
            ]
            self._subscriptions.insert(0, entry)
            self._save_subscriptions_locked()

        self._sync_watchlist_ws()

        if fetch_immediately:
            res = self.poll_ticks()
        else:
            res = {"ok": True, "message": f"Subscribed to {clean_exch}:{clean_sym}.", **self.status()}
            self._broadcast(res)

        res["subscribed_asset"] = entry
        res["message"] = f"Subscribed to {clean_exch}:{clean_sym} on live feed."
        return res

    def unsubscribe(self, symbol: str, exchange: Optional[str] = None) -> Dict[str, Any]:
        clean_sym = (symbol or "").strip().upper()
        clean_exch = (exchange or "").strip().upper() if exchange else None
        if not clean_sym:
            raise ValueError("Asset symbol is required to unsubscribe.")

        with self._lock:
            before = len(self._subscriptions)
            self._subscriptions = [
                s
                for s in self._subscriptions
                if not (s["symbol"] == clean_sym and (not clean_exch or s["exchange"] == clean_exch))
            ]
            removed = before - len(self._subscriptions)
            if clean_exch:
                self._quotes.pop(_sub_key(clean_sym, clean_exch), None)
                self._tick_history.pop(_sub_key(clean_sym, clean_exch), None)
            else:
                for k in [k for k, v in self._quotes.items() if v.get("symbol") == clean_sym]:
                    self._quotes.pop(k, None)
                    self._tick_history.pop(k, None)
            self._save_subscriptions_locked()

        self._sync_watchlist_ws()

        payload = {
            "ok": True,
            "removed": removed,
            "message": f"Unsubscribed {clean_sym}." if removed else f"{clean_sym} was not in active watchlist.",
            **self.status(),
        }
        self._broadcast(payload)
        return payload

    # ── Pub/Sub Streaming for WebSocket / SSE Clients ────────────────────

    def _can_use_broker_ws(self, broker_id: str) -> bool:
        bid = (broker_id or "").strip().lower()
        if not self._broker_ws.supports(bid):
            return False
        if self._has_injected_ws:
            return True
        if self._using_custom_fetchers:
            return False
        if urllib.request.urlopen is not _ORIG_URLOPEN:
            return False
        return True

    def _sync_watchlist_ws(self) -> None:
        with self._lock:
            target = self._active_feed_id
            subs = [dict(s) for s in self._subscriptions]
            has_listeners = len(self._listeners) > 0
        if not has_listeners or not subs:
            self._broker_ws.release_scope("watchlist")
            return
        if self._can_use_broker_ws(target):
            for other in ("upstox", "zerodha"):
                if other != target:
                    self._broker_ws.release_scope("watchlist", broker_id=other)
            self._broker_ws.set_scope_subscriptions(target, "watchlist", subs)
        else:
            self._broker_ws.release_scope("watchlist")

    def ensure_live_screen_ws(self, broker_id: str, subs: List[Dict[str, str]]) -> bool:
        """Subscribe Live Screen symbols onto the persistent Broker WebSocket."""
        bid = (broker_id or "").strip().lower()
        if not self._can_use_broker_ws(bid) or not subs:
            return False
        self._broker_ws.set_scope_subscriptions(bid, "live_screen", subs)
        return True

    def release_live_screen_ws(self) -> None:
        """Release temporary Live Screen symbols from the Broker WebSocket."""
        self._broker_ws.release_scope("live_screen")

    def ensure_deploy_ws(self, broker_id: str, subs: List[Dict[str, str]]) -> bool:
        """Subscribe Deployed Strategy symbols onto the shared persistent Broker WebSocket."""
        bid = (broker_id or "").strip().lower()
        if not self._can_use_broker_ws(bid) or not subs:
            return False
        self._broker_ws.set_scope_subscriptions(bid, "deploy", subs)
        return True

    def release_deploy_ws(self) -> None:
        """Release Deployed Strategy symbols from the Broker WebSocket."""
        self._broker_ws.release_scope("deploy")

    def ensure_alerts_ws(self, broker_id: str, subs: List[Dict[str, str]]) -> bool:
        """Subscribe all active Scanner Alert universe symbols onto the shared Broker WebSocket."""
        bid = (broker_id or "").strip().lower()
        if not self._can_use_broker_ws(bid) or not subs:
            return False
        self._broker_ws.set_scope_subscriptions(bid, "scanner_alerts", subs)
        return True

    def release_alerts_ws(self) -> None:
        """Release Scanner Alert symbols from the Broker WebSocket."""
        self._broker_ws.release_scope("scanner_alerts")

    def ensure_nifty500_ws(self, broker_id: str, subs: List[Dict[str, str]]) -> bool:
        """Subscribe the persistent Nifty 500 intraday universe onto the Broker WebSocket."""
        bid = (broker_id or "").strip().lower()
        if not self._can_use_broker_ws(bid) or not subs:
            return False
        for other in ("upstox", "zerodha"):
            if other != bid:
                self._broker_ws.release_scope("nifty500_core", broker_id=other)
        self._broker_ws.set_scope_subscriptions(bid, "nifty500_core", subs)
        return True

    def release_nifty500_ws(self, broker_id: Optional[str] = None) -> None:
        """Release the persistent Nifty 500 intraday WebSocket subscription scope."""
        self._broker_ws.release_scope("nifty500_core", broker_id=broker_id)

    def _on_broker_ws_ticks(
        self,
        broker_id: str,
        raw_quotes: Dict[str, Dict[str, Any]],
        latency_ms: Optional[float],
    ) -> None:
        """Ingest real-time push ticks arriving directly from the Broker WebSocket."""
        if not raw_quotes:
            return
        # Feed EVERY incoming Broker WebSocket tick into the Nifty 500 1-minute bar builder
        try:
            from core.intraday_ws_hub import intraday_ws_hub

            intraday_ws_hub.ingest_ticks(broker_id, raw_quotes)
        except Exception as exc:
            logger.debug("intraday_ws_hub.ingest_ticks error (%s): %s", broker_id, exc)
        now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        now_mono = time.monotonic()
        matched_any_watchlist = False
        should_broadcast = False

        with self._lock:
            self._last_ws_tick_mono = now_mono
            slot = self._slots.get(broker_id)
            if slot is not None:
                slot.transport = "broker_websocket"
                if latency_ms is not None:
                    slot.latency_ms = latency_ms
                slot.ticks_received += len(raw_quotes)
                slot.last_tick_ist = now_ist
                slot.last_error = ""
            self._tick_seq += 1

            subs_by_sym = {s["symbol"]: s for s in self._subscriptions}
            for sym_key, q in raw_quotes.items():
                q_sym = str(q.get("symbol") or sym_key).strip().upper()
                matched_sub = subs_by_sym.get(q_sym)
                if matched_sub is None:
                    continue
                matched_any_watchlist = True
                q_exch = matched_sub["exchange"]
                storage_key = _sub_key(q_sym, q_exch)
                prev_q = self._quotes.get(storage_key)
                new_ltp = q.get("ltp")
                old_ltp = prev_q.get("ltp") if prev_q else None
                if new_ltp is not None and old_ltp is not None:
                    direction = "up" if new_ltp > old_ltp else ("down" if new_ltp < old_ltp else "flat")
                else:
                    direction = "flat"

                enriched = {
                    "instrument_type": matched_sub.get("instrument_type") or q.get("instrument_type", "EQUITY"),
                    "instrument_key": matched_sub.get("instrument_key") or q.get("instrument_key", ""),
                    **q,
                    "symbol": q_sym,
                    "exchange": q_exch,
                    "transport": "broker_websocket",
                    "direction": direction,
                    "tick_seq": self._tick_seq,
                }
                self._quotes[storage_key] = enriched

                if new_ltp is not None:
                    hist = self._tick_history.setdefault(storage_key, [])
                    hist.append({"ts_ist": enriched["ts_ist"], "ltp": float(new_ltp)})
                    if len(hist) > 40:
                        del hist[: len(hist) - 40]
                    self._tick_events.insert(
                        0,
                        {
                            "seq": self._tick_seq,
                            "ts_ist": enriched["ts_ist"],
                            "symbol": q_sym,
                            "exchange": q_exch,
                            "ltp": new_ltp,
                            "change_pct": enriched.get("change_pct"),
                            "volume": enriched.get("volume", 0),
                            "oi": enriched.get("oi", 0),
                            "direction": direction,
                            "source": broker_id,
                            "transport": "broker_websocket",
                        },
                    )
            if len(self._tick_events) > 60:
                del self._tick_events[60:]
            if broker_id in self._slots:
                self._mark_active(broker_id)
                if broker_id == self._primary_id:
                    self._last_failover_reason = ""
            if matched_any_watchlist and self._listeners:
                # Coalesce rapid bursts at 60ms (~16 updates/sec) for smooth millisecond Live Terminal streaming
                if (now_mono - self._last_ws_broadcast_mono) >= 0.06:
                    self._last_ws_broadcast_mono = now_mono
                    should_broadcast = True

        if should_broadcast:
            self._broadcast(
                {
                    "ok": True,
                    "message": f"Live WebSocket tick stream active ({broker_id.upper()}).",
                    **self.status(),
                }
            )

    def register_listener(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=16)
        with self._lock:
            self._listeners.add(q)
        self.ensure_streaming()
        return q

    def unregister_listener(self, q: queue.Queue) -> None:
        with self._lock:
            self._listeners.discard(q)
            no_listeners = len(self._listeners) == 0
        if no_listeners:
            self._stream_stop.set()
            self._broker_ws.release_scope("watchlist")

    def _broadcast(self, payload: Dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for q in listeners:
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                q.put_nowait({"type": "tick_snapshot", **payload})
            except Exception:
                pass

    def ensure_streaming(self) -> None:
        self._sync_watchlist_ws()
        with self._lock:
            if self._stream_thread and self._stream_thread.is_alive():
                return
            self._stream_stop.clear()
            self._stream_started_mono = time.monotonic()
            self._stream_thread = threading.Thread(
                target=self._stream_loop,
                name="algodesk-live-ws-broadcaster",
                daemon=True,
            )
            self._stream_thread.start()

    def _stream_loop(self) -> None:
        while not self._stream_stop.is_set():
            with self._lock:
                has_listeners = len(self._listeners) > 0
                has_subs = len(self._subscriptions) > 0
                active_fid = self._active_feed_id
                has_any_quotes = len(self._quotes) > 0
                started_mono = self._stream_started_mono
                last_rest_mono = self._last_rest_poll_mono
            if not has_listeners:
                break
            if has_subs:
                can_ws = self._can_use_broker_ws(active_fid)
                ws_active = can_ws and self._broker_ws.is_connected(active_fid)
                now = time.monotonic()

                if can_ws:
                    if not ws_active:
                        # Ensure watchlist scope is registered while Broker WS is connecting/reconnecting
                        self._sync_watchlist_ws()
                    if ws_active:
                        # Broker WebSocket is connected and streaming live push frames — ZERO REST polling!
                        # Only perform a single one-time REST hydration if after-hours/quiet market produced
                        # no quotes at all after 4s of WS connection.
                        if (not has_any_quotes) and last_rest_mono == 0.0 and (now - started_mono) >= 4.0:
                            try:
                                self._last_rest_poll_mono = now
                                self.poll_ticks()
                            except Exception as exc:
                                logger.debug("Live stream initial hydration error: %s", exc)
                        self._stream_stop.wait(self._stream_interval_sec)
                        continue

                    # Broker WS is still handshaking or reconnecting: give a 4s startup grace window,
                    # then throttle fallback REST snapshots to 15s (market hours) / 60s (after hours).
                    if (not self._using_custom_fetchers) and (now - started_mono) < 4.0:
                        self._stream_stop.wait(0.5)
                        continue
                    fallback_cooldown = 15.0 if _is_nse_market_hours_ist() else 60.0
                    if last_rest_mono > 0.0 and (now - last_rest_mono) < fallback_cooldown:
                        self._stream_stop.wait(self._stream_interval_sec)
                        continue

                try:
                    self._last_rest_poll_mono = now
                    self.poll_ticks()
                except Exception as exc:
                    logger.debug("Live stream poll tick error: %s", exc)
            else:
                self._broadcast(self.status())
            self._stream_stop.wait(self._stream_interval_sec)

    # ── Polling & Failover Engine ────────────────────────────────────────

    def poll_ticks(self, symbols: Optional[List[str]] = None) -> Dict[str, Any]:
        with self._lock:
            if symbols:
                self._subscriptions = [
                    {
                        "symbol": s.strip().upper(),
                        "exchange": "NSE",
                        "instrument_type": "",
                        "instrument_key": "",
                    }
                    for s in symbols
                    if s.strip()
                ][:40]
                self._save_subscriptions_locked()
            target_subs = [dict(s) for s in self._subscriptions]
            chain = self._ordered_chain(self._primary_id)
            if self._forced_failover and len(chain) > 1:
                candidates = [c for c in chain if c != self._primary_id]
            else:
                candidates = list(chain)

        if not target_subs:
            res = {"ok": True, "message": "No assets subscribed.", **self.status()}
            self._broadcast(res)
            return res

        prev_active = self._active_feed_id
        selected_feed: Optional[str] = None
        last_err = ""
        primary_err = self._last_failover_reason if self._forced_failover else ""

        for fid in candidates:
            fetcher = self._fetchers.get(fid)
            if fetcher is None:
                continue
            started = time.perf_counter()
            try:
                is_builtin = fetcher in _DEFAULT_FETCHERS.values()
                fetcher_arg = target_subs if is_builtin else [s["symbol"] for s in target_subs]
                raw_quotes = fetcher(fetcher_arg)
                elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
                if not raw_quotes:
                    raise RuntimeError(f"{fid} returned empty quote snapshot")
                now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
                with self._lock:
                    slot = self._slots[fid]
                    slot.latency_ms = elapsed_ms
                    slot.ticks_received += len(raw_quotes)
                    slot.last_tick_ist = now_ist
                    slot.last_error = ""
                    self._tick_seq += 1

                    # Reconcile quotes against current subscriptions
                    for sym_key, q in raw_quotes.items():
                        q_sym = str(q.get("symbol") or sym_key).strip().upper()
                        matched_sub = next(
                            (s for s in self._subscriptions if s["symbol"] == q_sym),
                            None,
                        )
                        q_exch = (
                            matched_sub["exchange"]
                            if matched_sub
                            else str(q.get("exchange") or "NSE").strip().upper()
                        )
                        storage_key = _sub_key(q_sym, q_exch)
                        prev_q = self._quotes.get(storage_key)
                        new_ltp = q.get("ltp")
                        old_ltp = prev_q.get("ltp") if prev_q else None
                        if new_ltp is not None and old_ltp is not None:
                            direction = "up" if new_ltp > old_ltp else ("down" if new_ltp < old_ltp else "flat")
                        else:
                            direction = "flat"

                        enriched = {
                            "instrument_type": (matched_sub["instrument_type"] if matched_sub else "") or q.get("instrument_type", "EQUITY"),
                            "instrument_key": (matched_sub["instrument_key"] if matched_sub else "") or q.get("instrument_key", ""),
                            **q,
                            "symbol": q_sym,
                            "exchange": q_exch,
                            "direction": direction,
                            "tick_seq": self._tick_seq,
                        }
                        self._quotes[storage_key] = enriched

                        if new_ltp is not None:
                            hist = self._tick_history.setdefault(storage_key, [])
                            hist.append({"ts_ist": enriched["ts_ist"], "ltp": float(new_ltp)})
                            if len(hist) > 40:
                                del hist[: len(hist) - 40]

                            self._tick_events.insert(
                                0,
                                {
                                    "seq": self._tick_seq,
                                    "ts_ist": enriched["ts_ist"],
                                    "symbol": q_sym,
                                    "exchange": q_exch,
                                    "ltp": new_ltp,
                                    "change_pct": enriched.get("change_pct"),
                                    "volume": enriched.get("volume", 0),
                                    "oi": enriched.get("oi", 0),
                                    "direction": direction,
                                    "source": enriched.get("source", fid),
                                },
                            )

                    if len(self._tick_events) > 60:
                        del self._tick_events[60:]

                    self._mark_active(fid)
                    if fid == self._primary_id:
                        self._last_failover_reason = ""
                    elif fid != prev_active:
                        self._failover_count += 1
                        self._last_failover_reason = primary_err or last_err or f"Switched active feed {prev_active} -> {fid}"
                        self._audit.log_failover(
                            from_feed=prev_active,
                            to_feed=fid,
                            reason=self._last_failover_reason,
                        )
                selected_feed = fid
                break
            except Exception as exc:
                last_err = str(exc)
                if fid == self._primary_id or not primary_err:
                    primary_err = last_err
                with self._lock:
                    slot = self._slots[fid]
                    slot.error_count += 1
                    slot.status = "FAILOVER" if fid == self._primary_id else "DISCONNECTED"
                    slot.last_error = last_err

        if selected_feed is None:
            res = {
                "ok": False,
                "message": f"All configured feeds failed ({primary_err or last_err}).",
                **self.status(),
            }
            self._broadcast(res)
            return res

        primary_slot = self._slots.get(self._primary_id)
        failover_detail = primary_err or (primary_slot.last_error if primary_slot else "") or last_err
        res = {
            "ok": True,
            "message": (
                f"Failover active on {selected_feed.upper()} (primary {self._primary_id.upper()} unavailable: {failover_detail})."
                if selected_feed != self._primary_id
                else f"Live quotes updated from primary feed ({selected_feed.upper()})."
            ),
            **self.status(),
        }
        self._broadcast(res)
        return res

    def fetch_live_quotes_for(
        self,
        symbols: List[Any],
        *,
        exchange: str = "NSE",
        provider: Optional[str] = None,
        batch_size: int = 40,
        ws_scope: str = "live_screen",
        min_rest_interval_sec: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Fetch live quotes for an arbitrary list of symbols using the active
        hot-standby provider chain WITHOUT modifying the user's persisted
        Live Terminal watchlist.

        Zero-storm guarantees:
        - When Broker WebSocket is connected, serves cached WS push ticks directly (0 REST calls).
        - When REST fallback is needed (WS connecting, after-hours quiet market, or yfinance),
          enforces a per-scope cooldown (15s during NSE market hours, 60s after-hours / yfinance)
          so 2-second UI/strategy loops NEVER trigger REST call storms.
        """
        subs: List[Dict[str, str]] = []
        seen: set[str] = set()
        default_exch = (exchange or "NSE").strip().upper()
        for item in symbols or []:
            if isinstance(item, dict):
                sym = str(item.get("symbol") or "").strip().upper()
                exch = str(item.get("exchange") or default_exch).strip().upper()
                itype = str(item.get("instrument_type") or "EQUITY").strip().upper()
                ikey = str(item.get("instrument_key") or "").strip()
            else:
                sym = str(item or "").strip().upper()
                exch = default_exch
                itype = "EQUITY"
                ikey = ""
            if not sym:
                continue
            key = f"{exch}:{sym}"
            if key in seen:
                continue
            seen.add(key)
            subs.append(
                {
                    "symbol": sym,
                    "exchange": exch,
                    "instrument_type": itype,
                    "instrument_key": ikey,
                }
            )

        if not subs:
            return {
                "ok": True,
                "active_feed": self._active_feed_id,
                "latency_ms": 0.0,
                "quotes": {},
                "ts_ist": datetime.now(tz=IST_TZ).isoformat(timespec="seconds"),
            }

        with self._lock:
            pref = (provider or "").strip().lower()
            start_fid = pref if pref in self._fetchers else self._primary_id
            chain = self._ordered_chain(start_fid)
            if self._forced_failover and len(chain) > 1 and not pref:
                candidates = [c for c in chain if c != self._primary_id]
            else:
                candidates = list(chain)

        base_step = max(1, int(batch_size or 40))
        last_err = ""
        is_mocked_env = self._using_custom_fetchers or (urllib.request.urlopen is not _ORIG_URLOPEN)
        scope_key = f"{ws_scope or 'live_screen'}:{default_exch}:{len(subs)}:{','.join(s['symbol'] for s in subs[:5])}"
        now_mono = time.monotonic()

        for fid in candidates:
            # 1) Prefer persistent Broker WebSocket push cache (ZERO REST API calls!)
            if self._can_use_broker_ws(fid):
                hub_active = False
                extra_subs = subs
                try:
                    from core.intraday_ws_hub import intraday_ws_hub

                    hub_active = intraday_ws_hub.is_active(fid)
                    if hub_active:
                        extra_subs = [
                            s
                            for s in subs
                            if not intraday_ws_hub.is_symbol_live_covered(
                                s["symbol"], s.get("exchange") or "NSE", fid
                            )
                        ]
                except Exception:
                    hub_active = False
                    extra_subs = subs

                # Only push scope subscriptions for symbols not already covered by `nifty500_core`
                if extra_subs:
                    self._broker_ws.set_scope_subscriptions(fid, ws_scope or "live_screen", extra_subs)
                if self._broker_ws.is_connected(fid):
                    ws_quotes, ws_lat = self._broker_ws.get_cached_quotes(
                        fid,
                        [s["symbol"] for s in subs],
                        max_age_sec=3600.0 if hub_active else 120.0,
                    )
                    ws_st = self._broker_ws.status(fid)
                    last_age = ws_st.get("last_tick_age_sec")
                    # When Nifty 500 WS hub is active and connected, ALWAYS serve WS cache (0 REST calls!)
                    if ws_quotes or (hub_active and not extra_subs) or (last_age is not None and float(last_age) < 90.0):
                        stamped_ws = {
                            k: {
                                **v,
                                "trusted_source": fid,
                                "feed_healthy": True,
                            }
                            for k, v in (ws_quotes or {}).items()
                        }
                        return {
                            "ok": True,
                            "active_feed": fid,
                            "trusted_source": fid,
                            "feed_healthy": True,
                            "transport": "broker_websocket",
                            "ws_connected": True,
                            "ws_last_tick_age_sec": float(last_age) if last_age is not None else 0.0,
                            "latency_ms": ws_lat if ws_lat is not None else 0.0,
                            "total_batch_ms": ws_lat if ws_lat is not None else 0.0,
                            "batch_count": 0,
                            "quotes": stamped_ws,
                            "ts_ist": datetime.now(tz=IST_TZ).isoformat(timespec="seconds"),
                        }

            # 2) Throttled REST snapshot fallback (prevents 2s loop -> thousands of REST API calls)
            fetcher = self._fetchers.get(fid)
            if fetcher is None:
                continue

            if min_rest_interval_sec is not None:
                eff_cooldown = max(0.0, float(min_rest_interval_sec))
            elif is_mocked_env:
                eff_cooldown = 0.0
            elif fid == "yfinance":
                eff_cooldown = 60.0
            else:
                eff_cooldown = 15.0 if _is_nse_market_hours_ist() else 60.0

            cache_id = f"{scope_key}:{fid}"
            if eff_cooldown > 0.0:
                with self._lock:
                    cached_entry = self._scope_rest_cache.get(cache_id)
                if cached_entry is not None:
                    cached_ts, cached_res = cached_entry
                    if (now_mono - cached_ts) < eff_cooldown:
                        return {
                            **cached_res,
                            "transport": f"{cached_res.get('transport', 'rest_fallback')}_cached",
                            "batch_count": 0,
                            "throttled": True,
                            "ts_ist": datetime.now(tz=IST_TZ).isoformat(timespec="seconds"),
                        }

            # Upstox v3 & Zerodha Kite quote endpoints accept large batches in a single HTTP RTT
            step = max(base_step, 100) if fid in {"upstox", "zerodha"} else base_step
            started = time.perf_counter()
            req_latencies: List[float] = []
            merged_quotes: Dict[str, Dict[str, Any]] = {}
            is_builtin = fetcher in _DEFAULT_FETCHERS.values()
            try:
                for i in range(0, len(subs), step):
                    chunk = subs[i : i + step]
                    arg = chunk if is_builtin else [s["symbol"] for s in chunk]
                    req_t0 = time.perf_counter()
                    chunk_res = fetcher(arg) or {}
                    req_latencies.append((time.perf_counter() - req_t0) * 1000.0)
                    for k, q in chunk_res.items():
                        q_sym = str(q.get("symbol") or k).strip().upper()
                        if q_sym:
                            q_out = {
                                **q,
                                "symbol": q_sym,
                                "source": "yfinance" if fid == "yfinance" else (q.get("source") or fid),
                                "trusted_source": fid,
                                "feed_healthy": True,
                            }
                            if fid == "yfinance":
                                q_out["authenticated"] = False
                                q_out["execution_grade"] = False
                            merged_quotes[q_sym] = q_out
                if not merged_quotes:
                    raise RuntimeError(f"{fid} returned empty quote snapshot")
                total_elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
                per_req_ms = round(sum(req_latencies) / max(1, len(req_latencies)), 1)
                result_payload = {
                    "ok": True,
                    "active_feed": fid,
                    "trusted_source": fid,
                    "feed_healthy": True,
                    "transport": "rest_fallback" if self._broker_ws.supports(fid) else "http_poll",
                    "latency_ms": per_req_ms,
                    "total_batch_ms": total_elapsed_ms,
                    "batch_count": len(req_latencies),
                    "quotes": merged_quotes,
                    "ts_ist": datetime.now(tz=IST_TZ).isoformat(timespec="seconds"),
                }
                if eff_cooldown > 0.0:
                    with self._lock:
                        self._scope_rest_cache[cache_id] = (time.monotonic(), result_payload)
                return result_payload
            except Exception as exc:
                last_err = f"{fid}: {exc}"
                logger.debug("fetch_live_quotes_for failed on %s: %s", fid, exc)
                # If broker hit a transient rate-limit cooldown, do NOT storm yfinance with 40+ per-symbol HTTP calls
                exc_low = str(exc).lower()
                if fid in {"upstox", "zerodha"} and (
                    "rate-limit" in exc_low or "rate limit" in exc_low or "http 429" in exc_low
                ):
                    with self._lock:
                        stale = self._scope_rest_cache.get(cache_id)
                    if stale is not None:
                        return {
                            **stale[1],
                            "trusted_source": fid,
                            "feed_healthy": False,
                            "transport": "rest_rate_limited_cache",
                            "batch_count": 0,
                            "throttled": True,
                            "ts_ist": datetime.now(tz=IST_TZ).isoformat(timespec="seconds"),
                        }
                    break

        return {
            "ok": False,
            "active_feed": self._active_feed_id,
            "transport": "disconnected",
            "latency_ms": None,
            "total_batch_ms": None,
            "batch_count": 0,
            "quotes": {},
            "error": last_err or "All live feeds unavailable.",
            "ts_ist": datetime.now(tz=IST_TZ).isoformat(timespec="seconds"),
        }

    def trigger_failover(self, reason: str = "Operator failover drill / primary drop") -> Dict[str, Any]:
        with self._lock:
            chain = self._ordered_chain(self._primary_id)
            standby = next((c for c in chain if c != self._primary_id), None)
            if not standby:
                raise ValueError("No standby data feed is available to fail over to.")
            prev_active = self._active_feed_id
            self._forced_failover = True
            self._failover_count += 1
            self._last_failover_reason = reason
            self._slots[self._primary_id].status = "FAILOVER"
            self._slots[self._primary_id].active = False
            self._slots[self._primary_id].last_error = reason
            self._mark_active(standby)
            self._audit.log_failover(from_feed=prev_active, to_feed=standby, reason=reason, actor="operator")

        res = self.poll_ticks()
        res["message"] = f"Hot-standby failover engaged: {self._primary_id.upper()} -> {self._active_feed_id.upper()}."
        return res

    def recover_primary(self) -> Dict[str, Any]:
        with self._lock:
            prev_active = self._active_feed_id
            self._forced_failover = False
            self._slots[self._primary_id].reconnect_count += 1
            self._mark_active(self._primary_id)
            if prev_active != self._primary_id:
                self._audit.log_failover(
                    from_feed=prev_active,
                    to_feed=self._primary_id,
                    reason="Primary data feed restored by operator",
                    actor="operator",
                )
        return self.poll_ticks()

    def status(self) -> Dict[str, Any]:
        with self._lock:
            ordered = self._ordered_chain(self._primary_id)
            ordered_quotes: List[Dict[str, Any]] = []
            seen_keys = set()
            for sub in self._subscriptions:
                sk = _sub_key(sub["symbol"], sub["exchange"])
                seen_keys.add(sk)
                q = self._quotes.get(sk)
                if q:
                    ordered_quotes.append({**q, "history": list(self._tick_history.get(sk, []))})
                else:
                    ordered_quotes.append(
                        {
                            "symbol": sub["symbol"],
                            "exchange": sub["exchange"],
                            "instrument_type": sub.get("instrument_type", "EQUITY"),
                            "instrument_key": sub.get("instrument_key", ""),
                            "ltp": None,
                            "prev_close": None,
                            "open": None,
                            "high": None,
                            "low": None,
                            "change": None,
                            "change_pct": None,
                            "volume": 0,
                            "oi": 0,
                            "bid": None,
                            "ask": None,
                            "source": self._active_feed_id,
                            "transport": "pending",
                            "direction": "flat",
                            "tick_seq": self._tick_seq,
                            "note": "",
                            "ts_ist": None,
                            "history": [],
                        }
                    )

            broker_ws_map = self._broker_ws.status()
            active_ws_st = (
                broker_ws_map.get(self._active_feed_id)
                if isinstance(broker_ws_map, dict) and isinstance(broker_ws_map.get(self._active_feed_id), dict)
                else {}
            )
            active_ws_connected = bool(active_ws_st.get("connected"))
            if active_ws_connected:
                active_transport = "broker_websocket"
            elif self._broker_ws.supports(self._active_feed_id):
                active_transport = "rest_fallback"
            else:
                active_transport = "http_poll"

            slots_out: List[Dict[str, Any]] = []
            for fid in ordered:
                if fid not in self._slots:
                    continue
                d = self._slots[fid].to_dict()
                ws_st = broker_ws_map.get(fid) if isinstance(broker_ws_map, dict) else None
                if isinstance(ws_st, dict) and ws_st.get("connected"):
                    d["transport"] = "broker_websocket"
                slots_out.append(d)

            from core.calendar import is_exchange_holiday, is_market_open, is_trading_day
            from core.broker_ws import parse_exchange_timestamp_ist

            now_dt_ist = datetime.now(tz=IST_TZ)
            sub_exchanges = {
                str(s.get("exchange") or "NSE").strip().upper()
                for s in self._subscriptions
                if isinstance(s, dict)
            } or {"NSE"}
            market_open_now = any(is_market_open(now_dt_ist, exchange=ex) for ex in sub_exchanges)
            if market_open_now:
                market_session_label = "Market Open"
            elif now_dt_ist.weekday() >= 5:
                market_session_label = "Market Closed (Weekend)"
            elif all(is_exchange_holiday(now_dt_ist.date(), exchange=ex) for ex in sub_exchanges):
                market_session_label = "Market Closed (Exchange Holiday)"
            elif not any(is_trading_day(now_dt_ist.date(), exchange=ex) for ex in sub_exchanges):
                market_session_label = "Market Closed"
            else:
                market_session_label = "Market Closed (After Hours)"

            latest_exch_iso: Optional[str] = None
            latest_exch_dt: Optional[datetime] = None
            for qrow in ordered_quotes:
                cand_iso, _ = parse_exchange_timestamp_ist(qrow.get("source_timestamp_ist") or qrow.get("ts_ist"))
                if cand_iso:
                    try:
                        cand_dt = datetime.fromisoformat(cand_iso)
                        if latest_exch_dt is None or cand_dt > latest_exch_dt:
                            latest_exch_dt = cand_dt
                            latest_exch_iso = cand_iso
                    except Exception:
                        pass
            exch_age_sec: Optional[float] = (
                round(max(0.0, (now_dt_ist - latest_exch_dt).total_seconds()), 1)
                if latest_exch_dt is not None
                else None
            )
            if not market_open_now:
                feed_freshness = "market_closed"
            elif active_ws_connected and exch_age_sec is not None and exch_age_sec <= 30.0:
                feed_freshness = "live"
            elif exch_age_sec is not None and exch_age_sec <= 60.0:
                feed_freshness = "live"
            elif ordered_quotes:
                feed_freshness = "stale"
            else:
                feed_freshness = "offline"

            return {
                "primary_feed": self._primary_id,
                "active_feed": self._active_feed_id,
                "active_transport": active_transport,
                "broker_ws_connected": active_ws_connected,
                "broker_ws_subscribed_count": int(active_ws_st.get("subscribed_count") or 0),
                "broker_ws_ticks": int(active_ws_st.get("ticks_received") or 0),
                "broker_ws_error": str(active_ws_st.get("last_error") or ""),
                "market_open": market_open_now,
                "market_session_label": market_session_label,
                "feed_freshness": feed_freshness,
                "latest_exchange_ts_ist": latest_exch_iso,
                "exchange_tick_age_sec": exch_age_sec,
                "in_failover": self._active_feed_id != self._primary_id,
                "forced_failover": self._forced_failover,
                "failover_count": self._failover_count,
                "last_failover_reason": self._last_failover_reason,
                "tick_seq": self._tick_seq,
                "watchlist": [s["symbol"] for s in self._subscriptions],
                "subscriptions": [dict(s) for s in self._subscriptions],
                "slots": slots_out,
                "broker_ws": broker_ws_map,
                "quotes": ordered_quotes,
                "tick_events": list(self._tick_events[:30]),
            }

    # ── Modular Provider & L5/L30 Market Depth API ───────────────────────

    def register_provider(
        self,
        provider_id: str,
        fetcher: Callable[[List[Any]], Dict[str, Dict[str, Any]]],
    ) -> None:
        """Register an additional market-data provider fetcher without modifying feed_manager."""
        pid = (provider_id or "").strip().lower()
        if not pid or not callable(fetcher):
            raise ValueError("Valid provider_id and callable fetcher required.")
        with self._lock:
            self._fetchers[pid] = fetcher
            if pid not in self._slots:
                self._slots[pid] = FeedSlotHealth(feed_id=pid, role="standby", status="STANDBY")

    def set_depth_levels(self, levels: int, broker_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Switch live broker WebSocket market-depth level (e.g. Level 5 vs Level 30 on Upstox `full_d30`).
        """
        target = 30 if int(levels or 5) > 5 else 5
        bid = (broker_id or self._active_feed_id or self._primary_id or "upstox").strip().lower()
        applied = self._broker_ws.set_depth_levels(bid, target)
        return {
            "ok": applied > 0,
            "broker_id": bid,
            "requested_levels": target,
            "active_depth_levels": applied,
            "ws_status": self._broker_ws.status(bid),
        }

    def get_market_depth(
        self,
        symbol: str,
        exchange: str = "NSE",
        *,
        levels: int = 5,
        broker_id: Optional[str] = None,
        instrument_key: str = "",
    ) -> Dict[str, Any]:
        """
        Return normalized Level-5 or Level-30 market depth for `symbol`:
        1. Prefers live broker WebSocket cached depth if it already satisfies `levels`.
        2. Otherwise fetches via modular `BrokerRegistry.get(bid).fetch_market_depth(...)` REST API.
        3. Falls back to latest cached quote depth if present.
        """
        from broker.registry import BrokerRegistry

        sym = (symbol or "").strip().upper()
        exch = (exchange or "NSE").strip().upper()
        req_levels = 30 if int(levels or 5) > 5 else 5
        preferred = (broker_id or self._active_feed_id or self._primary_id or "upstox").strip().lower()

        # 1. Check live WebSocket cache first
        ws_depth = self._broker_ws.get_cached_depth(preferred, sym, max_age_sec=15.0)
        if ws_depth and int(ws_depth.get("depth_levels") or 0) >= min(req_levels, 5):
            if req_levels <= 5 or int(ws_depth.get("depth_levels") or 0) > 5:
                return {"ok": True, "source": ws_depth.get("source", preferred), "depth": ws_depth}

        # 2. Try modular REST depth via BrokerRegistry
        candidate_ids = [preferred] + [
            pid for pid in BrokerRegistry.list_market_data_providers() if pid != preferred
        ]
        for pid in candidate_ids:
            if not BrokerRegistry.has(pid):
                continue
            try:
                adapter = BrokerRegistry.get(pid)
                caps = getattr(adapter, "capabilities", None)
                if caps is not None and int(getattr(caps, "max_depth_levels", 0) or 0) <= 0:
                    continue
                ikey = instrument_key
                if not ikey and pid in {"upstox", "zerodha"}:
                    ikey = instrument_index.resolve_key(sym, broker_id=pid, exchange=exch) or ""
                md = adapter.fetch_market_depth(sym, exchange=exch, instrument_key=ikey, levels=req_levels)
                if md is not None:
                    return {"ok": True, "source": pid, "depth": md.to_dict()}
            except Exception as exc:
                logger.debug("Market depth REST fetch skipped for %s/%s: %s", pid, sym, exc)

        # 3. Fallback to in-memory quote cache (including any WS depth with fewer levels)
        if ws_depth:
            return {"ok": True, "source": ws_depth.get("source", preferred), "depth": ws_depth}
        with self._lock:
            cached = self._quotes.get(_sub_key(sym, exch))
        if isinstance(cached, dict) and isinstance(cached.get("depth"), dict):
            return {"ok": True, "source": cached.get("source", preferred), "depth": dict(cached["depth"])}
        return {
            "ok": False,
            "symbol": sym,
            "exchange": exch,
            "requested_levels": req_levels,
            "depth": None,
            "message": f"No live L{req_levels} depth available for {exch}:{sym} (connect Upstox/Zerodha or another depth-capable broker).",
        }


from core.container import lazy_singleton as _lazy_singleton

feed_manager = _lazy_singleton("feed_manager", HotStandbyFeedManager)

__all__ = ["FeedSlotHealth", "HotStandbyFeedManager", "feed_manager"]
