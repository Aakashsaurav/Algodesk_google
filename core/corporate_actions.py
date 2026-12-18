"""
core/corporate_actions.py
=========================
Official NSE India corporate-actions ingestion, normalization, dividend-purpose
parsing, and daily scheduled synchronization for AlgoDesk.

Primary Authoritative Source:
  - Official NSE India Bhavcopy MCP Server (`https://mcp.nseindia.in/bhavcopy/cm/mcp`,
    tool `get_corporate_actions`), which returns exchange-published splits, bonuses,
    dividends, rights issues, and demergers with exact `exDate`, `actionType`,
    `purpose`, and `adjustmentFactor`.

Fallbacks (only if primary is unreachable):
  1. NSE India corporate-actions JSON endpoint (`https://www.nseindia.com/api/corporates-corporateActions`)
     with session cookie handshake.
  2. Yahoo Finance chart events feed (`https://query1.finance.yahoo.com/v8/finance/chart/...?events=div,splits`).

Mapping Convention:
  - Exchange `adjustmentFactor` is `old_shares / new_shares` (e.g., 1:1 bonus -> 0.5,
    10->1 split -> 0.1, 4:1 bonus -> 0.2).
  - AlgoDesk `ratio` is `new_shares / old_shares` = `1.0 / adjustmentFactor`
    (e.g., 1:1 bonus -> 2.0, 10->1 split -> 10.0, 4:1 bonus -> 5.0).
  - Cash dividends have `adjustmentFactor = 1.0`, `ratio = 1.0`, and cash amount
    parsed from NSE `purpose` text for `total_return` adjustment mode.
"""

from __future__ import annotations

import http.cookiejar
import json
import logging
import os
import re
import sys
import threading
import time as time_mod
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from config import IST_TZ
from core.api_usage import corporate_action_api_context, install_outbound_api_hooks

logger = logging.getLogger(__name__)

# Strictly allowlisted outbound HTTPS endpoints (no user-supplied URLs).
NSE_MCP_BHAVCOPY_URL = "https://mcp.nseindia.in/bhavcopy/cm/mcp"
NSE_WEB_HOME_URL = "https://www.nseindia.com"
NSE_WEB_CORP_ACTIONS_URL = "https://www.nseindia.com/api/corporates-corporateActions"
YAHOO_CHART_BASE_URL = "https://query1.finance.yahoo.com/v8/finance/chart"

MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MB cap on external JSON payloads
SYMBOL_RE = re.compile(r"^[A-Z0-9&._-]{1,32}$")

# Matches NSE dividend text such as:
#   "Dividend - Rs 8 Per Share"
#   "Annual General Meeting/Dividend - Rs  51 Per Share"
#   "Interim Dividend - Rs 10.50/- Per Share (Purpose Revised)"
#   "Special Dividend - Re. 1.50 Per Share"
#   "Interim Dividend - Rs 5 Per Share / Special Dividend - Rs 2 Per Share"
_DIVIDEND_AMT_RE = re.compile(
    r"(?:rs\.?|re\.?|inr|₹)\s*([0-9]+(?:\.[0-9]+)?)\s*(?:/-)?(?:\s*per\s+share|\b)",
    re.IGNORECASE,
)

# Fallback text parsers used ONLY when adjustmentFactor is missing/1.0 on split/bonus
_BONUS_RATIO_RE = re.compile(r"\bbonus\b[^0-9]{0,20}([0-9]+(?:\.[0-9]+)?)\s*:\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_SPLIT_FV_RE = re.compile(
    r"from\s+(?:rs\.?|re\.?|inr|₹)?\s*([0-9]+(?:\.[0-9]+)?)\s*(?:/-)?[^0-9]{0,40}to\s+(?:rs\.?|re\.?|inr|₹)?\s*([0-9]+(?:\.[0-9]+)?)",
    re.IGNORECASE,
)


def _is_test_runtime() -> bool:
    if os.environ.get("ALGODESK_DISABLE_BG_SCHEDULERS", "").strip().lower() in {"1", "true", "yes"}:
        return True
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    if "unittest" in sys.modules:
        argv0 = " ".join(sys.argv).lower()
        if "unittest" in argv0 or "pytest" in argv0 or "test_" in argv0:
            return True
    return False


def sanitize_symbol(symbol: str) -> str:
    clean = (symbol or "").strip().upper()
    if not clean or not SYMBOL_RE.match(clean):
        raise ValueError(f"Invalid symbol '{symbol}' for corporate action lookup.")
    return clean


def parse_dividend_amount_from_purpose(purpose: str) -> float:
    """
    Parse total cash dividend per share (INR) from NSE `purpose` text.
    Sums multiple dividends declared on the same ex-date (e.g., Interim + Special).
    Returns 0.0 if no valid cash dividend amount is found.
    """
    text = (purpose or "").strip()
    if not text:
        return 0.0
    lower = text.lower()
    if "dividend" not in lower and "distribution" not in lower:
        return 0.0
    # Strip any face-value split segment if NSE concatenated multiple purposes on one line
    cleaned = re.sub(
        r"face\s+value\s+split[^;/|]*",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"rights\s+[0-9]+:[0-9]+[^;/|]*",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    total = 0.0
    for match in _DIVIDEND_AMT_RE.finditer(cleaned):
        try:
            amt = float(match.group(1))
            if 0.0 < amt < 100000.0:
                total += amt
        except (TypeError, ValueError):
            continue
    return round(total, 4)


def normalize_action_type(raw_type: str, purpose: str = "") -> str:
    """
    Normalize exchange corporate action types into canonical AlgoDesk categories:
      split | bonus | dividend | rights | demerger | other
    """
    t = (raw_type or "").strip().lower()
    p = (purpose or "").strip().lower()

    if t in {"split", "sub-division", "subdivision", "face_value_split"}:
        return "split"
    if t == "bonus":
        return "bonus"
    if t == "dividend":
        return "dividend"
    if t == "rights":
        return "rights"
    if t in {"demerger", "spin-off", "spinoff"}:
        return "demerger"

    # Disambiguate NSE `OTHER` (or raw NSE web `subject` strings) via purpose text
    if "demerger" in p or "spin-off" in p or "spinoff" in p or "arrangement" in p:
        return "demerger"
    if "rights" in p:
        return "rights"
    if "bonus" in p:
        return "bonus"
    if "split" in p or "sub-division" in p or "subdivision" in p:
        return "split"
    if "dividend" in p or "distribution" in p:
        return "dividend"
    return "other"


def _parse_nse_date(raw: str) -> Optional[str]:
    text = (raw or "").strip()
    if not text or text == "-":
        return None
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        try:
            return date.fromisoformat(text[:10]).isoformat()
        except ValueError:
            pass
    for fmt in ("%d-%b-%Y", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%d %b %Y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def normalize_nse_action_record(
    raw: Dict[str, Any],
    *,
    symbol: str,
    exchange: str = "NSE",
    source: str = "nse_mcp",
) -> Optional[Dict[str, Any]]:
    """
    Convert a raw NSE corporate action item (from NSE MCP or NSE web API) into
    AlgoDesk's canonical corporate action record.

    Enforces:
      ratio = 1.0 / adjustmentFactor  (when adjustmentFactor is valid and != 1.0)
    so a 1:1 bonus (adjustmentFactor=0.5) maps to ratio=2.0 and a 10->1 split
    (adjustmentFactor=0.1) maps to ratio=10.0.
    """
    ex_iso = _parse_nse_date(str(raw.get("exDate") or raw.get("ex_date") or ""))
    if not ex_iso:
        return None

    purpose = str(raw.get("purpose") or raw.get("subject") or raw.get("corpActionDetails") or "").strip()
    raw_type = str(raw.get("actionType") or raw.get("action_type") or raw.get("eventType") or "")
    act_type = normalize_action_type(raw_type, purpose)

    adj_factor_raw = raw.get("adjustmentFactor")
    if adj_factor_raw is None:
        adj_factor_raw = raw.get("adjustment_factor")

    adj_factor = 1.0
    if adj_factor_raw not in (None, "", "-"):
        try:
            parsed_af = float(adj_factor_raw)
            if parsed_af > 0.0 and parsed_af == parsed_af:
                adj_factor = parsed_af
        except (TypeError, ValueError):
            adj_factor = 1.0

    ratio = 1.0
    if abs(adj_factor - 1.0) > 1e-9 and adj_factor > 0.0:
        ratio = round(1.0 / adj_factor, 6)
    elif act_type == "bonus":
        m = _BONUS_RATIO_RE.search(purpose)
        if m:
            new_sh = float(m.group(1))
            held_sh = float(m.group(2))
            if new_sh > 0 and held_sh > 0:
                ratio = round((new_sh + held_sh) / held_sh, 6)
                adj_factor = round(1.0 / ratio, 6)
    elif act_type == "split":
        m = _SPLIT_FV_RE.search(purpose)
        if m:
            old_fv = float(m.group(1))
            new_fv = float(m.group(2))
            if old_fv > 0 and new_fv > 0:
                ratio = round(old_fv / new_fv, 6)
                adj_factor = round(1.0 / ratio, 6)

    dividend_amount = 0.0
    if act_type == "dividend":
        dividend_amount = parse_dividend_amount_from_purpose(purpose)
        if dividend_amount <= 0.0 and raw.get("dividend_amount"):
            try:
                dividend_amount = max(0.0, float(raw["dividend_amount"]))
            except (TypeError, ValueError):
                dividend_amount = 0.0

    return {
        "symbol": symbol.strip().upper(),
        "exchange": (exchange or "NSE").strip().upper(),
        "ex_date": ex_iso,
        "action_type": act_type,
        "ratio": float(ratio),
        "adjustment_factor": float(round(adj_factor, 6)),
        "dividend_amount": float(dividend_amount),
        "purpose": purpose,
        "source": source,
    }


def fetch_nse_mcp_corporate_actions(
    symbol: str,
    *,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    exchange: str = "NSE",
    timeout: float = 12.0,
) -> Dict[str, Any]:
    """
    Fetch corporate actions directly from the official NSE India Bhavcopy MCP server
    (`https://mcp.nseindia.in/bhavcopy/cm/mcp`, tool `get_corporate_actions`).

    Returns:
      {
        "ok": bool,
        "source": "nse_mcp",
        "symbol": str,
        "from_date": str,
        "to_date": str,
        "as_of_date": str,
        "actions": List[Dict[str, Any]],
        "warning": Optional[str],
        "error": Optional[str],
      }
    """
    clean_sym = sanitize_symbol(symbol)
    today_d = datetime.now(tz=IST_TZ).date()
    end_d = min(to_date or today_d, today_d)
    start_d = from_date or (end_d - timedelta(days=3650))
    if start_d > end_d:
        start_d = end_d - timedelta(days=365)

    rpc_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "get_corporate_actions",
            "arguments": {
                "symbol": clean_sym,
                "fromDate": start_d.isoformat(),
                "toDate": end_d.isoformat(),
            },
        },
    }
    req = urllib.request.Request(
        NSE_MCP_BHAVCOPY_URL,
        data=json.dumps(rpc_body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "AlgoDesk/3.0",
        },
        method="POST",
    )
    if not _is_test_runtime():
        install_outbound_api_hooks()
    try:
        with corporate_action_api_context():
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw_bytes) > MAX_RESPONSE_BYTES:
                return {
                    "ok": False,
                    "source": "nse_mcp",
                    "symbol": clean_sym,
                    "from_date": start_d.isoformat(),
                    "to_date": end_d.isoformat(),
                    "as_of_date": today_d.isoformat(),
                    "actions": [],
                    "warning": None,
                    "error": "NSE MCP response exceeded maximum payload size.",
                }
            rpc_resp = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        return {
            "ok": False,
            "source": "nse_mcp",
            "symbol": clean_sym,
            "from_date": start_d.isoformat(),
            "to_date": end_d.isoformat(),
            "as_of_date": today_d.isoformat(),
            "actions": [],
            "warning": None,
            "error": f"NSE MCP request failed: {exc}",
        }

    if rpc_resp.get("error"):
        return {
            "ok": False,
            "source": "nse_mcp",
            "symbol": clean_sym,
            "from_date": start_d.isoformat(),
            "to_date": end_d.isoformat(),
            "as_of_date": today_d.isoformat(),
            "actions": [],
            "warning": None,
            "error": f"NSE MCP JSON-RPC error: {rpc_resp['error']}",
        }

    result_block = rpc_resp.get("result") or {}
    if result_block.get("isError"):
        return {
            "ok": False,
            "source": "nse_mcp",
            "symbol": clean_sym,
            "from_date": start_d.isoformat(),
            "to_date": end_d.isoformat(),
            "as_of_date": today_d.isoformat(),
            "actions": [],
            "warning": None,
            "error": f"NSE MCP tool returned error: {result_block}",
        }

    content = result_block.get("content") or []
    text_payload = ""
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text" and item.get("text"):
            text_payload = str(item["text"])
            break

    if not text_payload:
        return {
            "ok": False,
            "source": "nse_mcp",
            "symbol": clean_sym,
            "from_date": start_d.isoformat(),
            "to_date": end_d.isoformat(),
            "as_of_date": today_d.isoformat(),
            "actions": [],
            "warning": None,
            "error": "NSE MCP returned empty content payload.",
        }

    try:
        parsed = json.loads(text_payload)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "source": "nse_mcp",
            "symbol": clean_sym,
            "from_date": start_d.isoformat(),
            "to_date": end_d.isoformat(),
            "as_of_date": today_d.isoformat(),
            "actions": [],
            "warning": None,
            "error": f"NSE MCP content JSON parse failed: {exc}",
        }

    # Per NSE MCP specification: never treat an 'error' field as "no corporate actions".
    if isinstance(parsed, dict) and parsed.get("error"):
        return {
            "ok": False,
            "source": "nse_mcp",
            "symbol": clean_sym,
            "from_date": start_d.isoformat(),
            "to_date": end_d.isoformat(),
            "as_of_date": today_d.isoformat(),
            "actions": [],
            "warning": parsed.get("warning"),
            "error": str(parsed.get("error")),
        }

    raw_actions = parsed.get("actions") if isinstance(parsed, dict) else []
    normalized: List[Dict[str, Any]] = []
    for item in raw_actions or []:
        if not isinstance(item, dict):
            continue
        rec = normalize_nse_action_record(item, symbol=clean_sym, exchange=exchange, source="nse_mcp")
        if rec is not None:
            normalized.append(rec)

    return {
        "ok": True,
        "source": "nse_mcp",
        "symbol": clean_sym,
        "from_date": str(parsed.get("from") or start_d.isoformat()),
        "to_date": str(parsed.get("to") or end_d.isoformat()),
        "as_of_date": today_d.isoformat(),
        "actions": normalized,
        "warning": str(parsed["warning"]) if isinstance(parsed, dict) and parsed.get("warning") else None,
        "error": None,
    }


def fetch_nse_web_corporate_actions(
    symbol: str,
    *,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    exchange: str = "NSE",
    timeout: float = 10.0,
) -> Dict[str, Any]:
    """
    Secondary fallback using NSE India's public corporate-actions JSON endpoint
    with browser cookie handshake (`https://www.nseindia.com/api/corporates-corporateActions`).
    """
    clean_sym = sanitize_symbol(symbol)
    today_d = datetime.now(tz=IST_TZ).date()
    end_d = min(to_date or today_d, today_d)
    start_d = from_date or (end_d - timedelta(days=3650))

    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    base_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if not _is_test_runtime():
        install_outbound_api_hooks()
    try:
        with corporate_action_api_context():
            opener.open(urllib.request.Request(NSE_WEB_HOME_URL, headers=base_headers), timeout=timeout).close()
            params = urllib.parse.urlencode(
                {
                    "index": "equities",
                    "symbol": clean_sym,
                    "from_date": start_d.strftime("%d-%m-%Y"),
                    "to_date": end_d.strftime("%d-%m-%Y"),
                }
            )
            api_headers = dict(base_headers)
            api_headers["Accept"] = "application/json, text/plain, */*"
            api_headers["Referer"] = "https://www.nseindia.com/companies-listing/corporate-filings-actions"
            api_headers["X-Requested-With"] = "XMLHttpRequest"
            with opener.open(
                urllib.request.Request(f"{NSE_WEB_CORP_ACTIONS_URL}?{params}", headers=api_headers),
                timeout=timeout,
            ) as resp:
                raw_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw_bytes) > MAX_RESPONSE_BYTES:
                    raise RuntimeError("NSE web response exceeded max size.")
                payload = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        return {
            "ok": False,
            "source": "nse_web",
            "symbol": clean_sym,
            "from_date": start_d.isoformat(),
            "to_date": end_d.isoformat(),
            "as_of_date": today_d.isoformat(),
            "actions": [],
            "warning": None,
            "error": f"NSE web endpoint failed: {exc}",
        }

    rows = payload if isinstance(payload, list) else []
    normalized: List[Dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        rec = normalize_nse_action_record(item, symbol=clean_sym, exchange=exchange, source="nse_web")
        if rec is not None:
            normalized.append(rec)

    return {
        "ok": True,
        "source": "nse_web",
        "symbol": clean_sym,
        "from_date": start_d.isoformat(),
        "to_date": end_d.isoformat(),
        "as_of_date": today_d.isoformat(),
        "actions": normalized,
        "warning": None,
        "error": None,
    }


def fetch_yahoo_corporate_actions(
    symbol: str,
    *,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    exchange: str = "NSE",
    timeout: float = 8.0,
) -> Dict[str, Any]:
    """Tertiary fallback using Yahoo Finance chart events (splits & dividends)."""
    clean_sym = sanitize_symbol(symbol)
    clean_exch = (exchange or "NSE").strip().upper()
    today_d = datetime.now(tz=IST_TZ).date()
    end_d = min(to_date or today_d, today_d)
    start_d = from_date or (end_d - timedelta(days=3650))

    ticker = clean_sym if "." in clean_sym else f"{clean_sym}{'.BO' if clean_exch == 'BSE' else '.NS'}"
    p1_dt = datetime.combine(start_d, datetime.min.time(), tzinfo=IST_TZ)
    p2_dt = datetime.combine(end_d + timedelta(days=1), datetime.min.time(), tzinfo=IST_TZ)
    params = urllib.parse.urlencode(
        {
            "period1": str(int(p1_dt.timestamp())),
            "period2": str(int(p2_dt.timestamp())),
            "interval": "1d",
            "events": "div,splits",
        }
    )
    url = f"{YAHOO_CHART_BASE_URL}/{urllib.parse.quote(ticker)}?{params}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 AlgoDesk/3.0", "Accept": "application/json"},
        method="GET",
    )
    if not _is_test_runtime():
        install_outbound_api_hooks()
    try:
        with corporate_action_api_context():
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
                payload = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        return {
            "ok": False,
            "source": "yfinance",
            "symbol": clean_sym,
            "from_date": start_d.isoformat(),
            "to_date": end_d.isoformat(),
            "as_of_date": today_d.isoformat(),
            "actions": [],
            "warning": None,
            "error": f"Yahoo Finance events fetch failed: {exc}",
        }

    normalized: List[Dict[str, Any]] = []
    res_list = (payload.get("chart") or {}).get("result") or []
    if res_list:
        events_block = res_list[0].get("events") or {}
        for ev in (events_block.get("splits") or {}).values():
            if not isinstance(ev, dict):
                continue
            ev_ts = ev.get("date")
            num = float(ev.get("numerator") or 0.0)
            den = float(ev.get("denominator") or 0.0)
            if ev_ts and num > 0 and den > 0:
                from datetime import timezone

                ev_date = datetime.fromtimestamp(int(ev_ts), tz=timezone.utc).astimezone(IST_TZ).date().isoformat()
                ratio = round(num / den, 6)
                normalized.append(
                    {
                        "symbol": clean_sym,
                        "exchange": clean_exch,
                        "ex_date": ev_date,
                        "action_type": "split",
                        "ratio": ratio,
                        "adjustment_factor": round(1.0 / ratio, 6),
                        "dividend_amount": 0.0,
                        "purpose": f"Split/Bonus {ev.get('splitRatio') or f'{num:g}:{den:g}'}",
                        "source": "yfinance",
                    }
                )
        for ev in (events_block.get("dividends") or {}).values():
            if not isinstance(ev, dict):
                continue
            ev_ts = ev.get("date")
            amt = float(ev.get("amount") or 0.0)
            if ev_ts and amt > 0:
                from datetime import timezone

                ev_date = datetime.fromtimestamp(int(ev_ts), tz=timezone.utc).astimezone(IST_TZ).date().isoformat()
                normalized.append(
                    {
                        "symbol": clean_sym,
                        "exchange": clean_exch,
                        "ex_date": ev_date,
                        "action_type": "dividend",
                        "ratio": 1.0,
                        "adjustment_factor": 1.0,
                        "dividend_amount": round(amt, 4),
                        "purpose": f"Dividend - Rs {amt:g} Per Share",
                        "source": "yfinance",
                    }
                )

    return {
        "ok": True,
        "source": "yfinance",
        "symbol": clean_sym,
        "from_date": start_d.isoformat(),
        "to_date": end_d.isoformat(),
        "as_of_date": today_d.isoformat(),
        "actions": normalized,
        "warning": None,
        "error": None,
    }


def fetch_corporate_actions_with_fallback(
    symbol: str,
    *,
    exchange: str = "NSE",
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    preferred_source: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Fetch corporate actions using NSE MCP first (for NSE equities), falling back
    to NSE web API and Yahoo Finance if the primary source fails.
    """
    clean_exch = (exchange or "NSE").strip().upper()
    pref = (preferred_source or "").strip().lower()

    if pref == "yfinance" or clean_exch == "BSE":
        order = [fetch_yahoo_corporate_actions]
    elif pref == "nse_web":
        order = [fetch_nse_web_corporate_actions, fetch_nse_mcp_corporate_actions, fetch_yahoo_corporate_actions]
    else:
        order = [fetch_nse_mcp_corporate_actions, fetch_nse_web_corporate_actions, fetch_yahoo_corporate_actions]

    errors: List[str] = []
    for fn in order:
        res = fn(symbol, from_date=from_date, to_date=to_date, exchange=clean_exch)
        if res.get("ok"):
            return res
        if res.get("error"):
            errors.append(str(res["error"]))

    today_iso = datetime.now(tz=IST_TZ).date().isoformat()
    return {
        "ok": False,
        "source": "none",
        "symbol": (symbol or "").strip().upper(),
        "from_date": (from_date or (datetime.now(tz=IST_TZ).date() - timedelta(days=3650))).isoformat(),
        "to_date": (to_date or datetime.now(tz=IST_TZ).date()).isoformat(),
        "as_of_date": today_iso,
        "actions": [],
        "warning": None,
        "error": "; ".join(errors) or "All corporate action feeds failed.",
    }


class CorporateActionScheduler:
    """
    Background daily scheduler that keeps local `corporate_actions` synchronized
    with NSE India for every equity present in the local OHLCV catalog.
    """

    def __init__(
        self,
        *,
        sync_interval_sec: float = 3600.0,
        per_symbol_delay_sec: float = 0.15,
    ) -> None:
        self._sync_interval_sec = max(300.0, float(sync_interval_sec))
        self._per_symbol_delay_sec = max(0.0, float(per_symbol_delay_sec))
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_run_ist: Optional[str] = None
        self._last_summary: Dict[str, Any] = {}
        self._running = False

    def start(self) -> None:
        if _is_test_runtime():
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            t = threading.Thread(target=self._loop, name="algodesk-corp-actions-sync", daemon=True)
            self._thread = t
            t.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "active": bool(self._thread is not None and self._thread.is_alive()),
                "syncing_now": self._running,
                "last_run_ist": self._last_run_ist,
                "last_summary": dict(self._last_summary),
                "primary_source": "nse_mcp",
                "endpoint": NSE_MCP_BHAVCOPY_URL,
            }

    def sync_now(
        self,
        *,
        hist_manager: Any = None,
        symbols: Optional[Iterable[str]] = None,
        exchange: str = "NSE",
        force: bool = False,
        max_symbols: int = 150,
    ) -> Dict[str, Any]:
        """Synchronize corporate actions for requested symbols (or local catalog equities)."""
        if hist_manager is None:
            from core.historical import historical_data_manager

            hist_manager = historical_data_manager

        clean_exch = (exchange or "NSE").strip().upper()
        if symbols is not None:
            targets = [s.strip().upper() for s in symbols if str(s or "").strip()]
        else:
            targets = hist_manager.list_cached_symbols(exchange=clean_exch)

        today_iso = datetime.now(tz=IST_TZ).date().isoformat()
        synced = 0
        skipped_fresh = 0
        failed = 0
        total_actions = 0
        details: List[Dict[str, Any]] = []

        with self._lock:
            self._running = True
        try:
            for sym in targets[: max(1, int(max_symbols))]:
                if self._stop_event.is_set() and symbols is None:
                    break
                if not force:
                    log_row = hist_manager.get_corporate_action_sync_status(sym, clean_exch)
                    if log_row and log_row.get("as_of_date") == today_iso and log_row.get("status") == "ok":
                        skipped_fresh += 1
                        continue
                res = hist_manager.sync_corporate_actions_detailed(sym, clean_exch, force=force)
                if res.get("ok"):
                    synced += 1
                    total_actions += int(res.get("actions_count", 0))
                else:
                    failed += 1
                details.append(
                    {
                        "symbol": sym,
                        "ok": bool(res.get("ok")),
                        "source": res.get("source"),
                        "actions_count": int(res.get("actions_count", 0)),
                        "as_of_date": res.get("as_of_date"),
                        "error": res.get("error"),
                    }
                )
                if self._per_symbol_delay_sec > 0 and len(targets) > 1:
                    time_mod.sleep(self._per_symbol_delay_sec)
        finally:
            summary = {
                "ok": failed == 0 or synced > 0 or skipped_fresh > 0,
                "exchange": clean_exch,
                "as_of_date": today_iso,
                "targeted": len(targets[: max(1, int(max_symbols))]),
                "synced": synced,
                "skipped_fresh": skipped_fresh,
                "failed": failed,
                "total_actions": total_actions,
                "details": details[:50],
                "completed_at_ist": datetime.now(tz=IST_TZ).isoformat(timespec="seconds"),
            }
            with self._lock:
                self._running = False
                self._last_run_ist = summary["completed_at_ist"]
                self._last_summary = summary
        return summary

    def _loop(self) -> None:
        # Initial slight delay so server startup stays snappy
        if self._stop_event.wait(timeout=8.0):
            return
        while not self._stop_event.is_set():
            try:
                summary = self.sync_now(force=False, max_symbols=120)
                if summary.get("synced", 0) > 0:
                    logger.info(
                        "CorporateActionScheduler synced %d symbol(s) (%d actions) from NSE as of %s",
                        summary["synced"],
                        summary["total_actions"],
                        summary["as_of_date"],
                    )
            except Exception as exc:
                logger.debug("CorporateActionScheduler cycle note: %s", exc)
            if self._stop_event.wait(timeout=self._sync_interval_sec):
                return


corporate_action_scheduler = CorporateActionScheduler()

__all__ = [
    "CorporateActionScheduler",
    "NSE_MCP_BHAVCOPY_URL",
    "NSE_WEB_CORP_ACTIONS_URL",
    "corporate_action_scheduler",
    "fetch_corporate_actions_with_fallback",
    "fetch_nse_mcp_corporate_actions",
    "fetch_nse_web_corporate_actions",
    "fetch_yahoo_corporate_actions",
    "normalize_action_type",
    "normalize_nse_action_record",
    "parse_dividend_amount_from_purpose",
    "sanitize_symbol",
]
