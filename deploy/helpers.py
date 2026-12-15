"""
deploy/helpers.py
-----------------
Pure deployment helpers: IST clock, deterministic OMS client order IDs,
fail-closed market-data freshness evaluation, and authoritative risk-input error
extracted from `deploy/manager.py` (C-21).
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from config import IST_TZ
from core.historical import normalize_timeframe


class RiskInputUnavailableError(RuntimeError):
    """Raised when an authoritative risk input (DB P&L, broker positions/funds/orders) fails to load (C-07)."""

    def __init__(self, message: str, *, failures: Optional[List[str]] = None) -> None:
        super().__init__(message)
        self.failures: List[str] = list(failures or [message])


def _now_ist() -> str:
    return datetime.now(tz=IST_TZ).isoformat(timespec="seconds")


def _deterministic_client_order_id(
    deployment_id: str,
    symbol: str,
    side: str,
    purpose: str,
    intent_key: str,
) -> str:
    """
    Build a deterministic, unique 20-char client_order_id per trading intent so
    repeated ticks or retries collapse cleanly in OMS & fit Zerodha's 20-char tag.
    """
    raw = f"{deployment_id}:{symbol.upper()}:{side.upper()}:{purpose.upper()}:{intent_key}"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return f"adk-{digest}"


_TIMEFRAME_MAX_LATENCY_SEC: Dict[str, float] = {
    "1minute": 15.0,
    "3minute": 30.0,
    "5minute": 30.0,
    "15minute": 60.0,
    "30minute": 90.0,
    "1hour": 120.0,
    "1day": 180.0,
}


MAX_FUTURE_CLOCK_SKEW_SEC: float = 10.0


def _quote_signed_age_seconds(quote: Dict[str, Any], now_ist: Optional[datetime] = None) -> Optional[float]:
    """
    Return signed `(now - quote_ts).total_seconds()` using authentic exchange/provider
    source timestamps. Positive = quote in the past; negative = quote timestamped in the future.
    Returns None when no valid source timestamp is present.
    """
    now = now_ist or datetime.now(tz=IST_TZ)
    for key in ("source_timestamp_ist", "exchange_timestamp", "ts_ist", "timestamp", "quote_ts", "updated_at_ist"):
        raw = quote.get(key)
        if not raw:
            continue
        if isinstance(raw, (int, float)):
            val = float(raw)
            if val > 1e12:
                val /= 1000.0
            dt = datetime.fromtimestamp(val, tz=timezone.utc).astimezone(IST_TZ)
            return (now - dt).total_seconds()
        text = str(raw).strip()
        if not text:
            continue
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST_TZ)
            return (now - dt.astimezone(IST_TZ)).total_seconds()
        except Exception:
            continue
    for key in ("epoch_ms", "ltt_ms"):
        raw_ms = quote.get(key)
        if raw_ms is not None:
            try:
                val = float(raw_ms)
                if val > 1e12:
                    val /= 1000.0
                dt = datetime.fromtimestamp(val, tz=timezone.utc).astimezone(IST_TZ)
                return (now - dt).total_seconds()
            except Exception:
                continue
    return None


def _quote_age_seconds(quote: Dict[str, Any], now_ist: Optional[datetime] = None) -> Optional[float]:
    """
    Return non-negative age in seconds of a live quote using its authentic exchange/provider
    source timestamp. Returns None when no valid source timestamp is present.
    """
    signed = _quote_signed_age_seconds(quote, now_ist=now_ist)
    if signed is None:
        return None
    return max(0.0, signed)


def _resolve_execution_grade_broker_sources() -> set[str]:
    """
    H-04: Build the canonical allowlist of execution-grade broker feed IDs from
    BrokerRegistry (brokers declaring `execution_grade_feed=True`).
    Never infers execution-grade status from an unknown/empty source.
    """
    allowed: set[str] = set()
    try:
        from broker.registry import BrokerRegistry

        for bid in BrokerRegistry.list_brokers():
            try:
                adapter = BrokerRegistry.get(bid)
                caps = getattr(adapter, "capabilities", None)
                if caps is not None and bool(getattr(caps, "execution_grade_feed", False)):
                    allowed.add(str(bid).strip().lower())
            except Exception:
                continue
    except Exception:
        pass
    if not allowed:
        allowed = {"upstox", "zerodha"}
    return allowed


_NON_EXECUTION_QUALITIES = {"delayed", "delayed_daily", "unsupported", "stale", "synthetic", "mock"}


def _evaluate_quote_freshness(
    quote: Dict[str, Any],
    *,
    timeframe: str = "5minute",
    exec_mode: str = "paper",
    max_quote_age_sec: Optional[float] = None,
    now_ist: Optional[datetime] = None,
    ws_feed_age_sec: Optional[float] = None,
    max_future_skew_sec: float = MAX_FUTURE_CLOCK_SKEW_SEC,
    allowed_sources: Optional[set[str]] = None,
) -> Dict[str, Any]:
    """
    Fail-closed market-data freshness, clock-skew & execution-grade allowlist gate (H-04 / H-05).
    - Never treats missing/unparseable timestamps (`signed_age is None`) as fresh.
    - Uses an explicit allowlist of registered execution-grade broker feeds for `live_auto`
      (unknown, empty, Yahoo, delayed, or unauthenticated sources fail closed).
    - Fails closed on significant future clock skew (`quote_ts > now + max_future_skew_sec`).
    - Enforces timeframe-aware maximum permissible feed latency.
    """
    tf_key = normalize_timeframe(timeframe or "5minute")
    default_limit = _TIMEFRAME_MAX_LATENCY_SEC.get(tf_key, 30.0)
    limit_sec = float(max_quote_age_sec) if max_quote_age_sec is not None else default_limit
    src = str(quote.get("source") or "").strip().lower()
    quality = str(quote.get("feed_quality") or quote.get("quality") or "").strip().lower()
    transport = str(quote.get("transport") or "").strip().lower()
    is_live_auto = str(exec_mode or "").strip().lower() == "live_auto"

    signed_age = _quote_signed_age_seconds(quote, now_ist=now_ist)
    if signed_age is None:
        return {
            "fresh": False,
            "status": "unknown",
            "age_sec": None,
            "max_age_sec": limit_sec,
            "reason": (
                "Quote is missing a verifiable exchange/source timestamp; "
                f"blocking new {exec_mode} entry (fail-closed)."
            ),
        }

    eff_allowed = (
        {str(s).strip().lower() for s in allowed_sources if s}
        if allowed_sources is not None
        else _resolve_execution_grade_broker_sources()
    )
    raw_exec_grade = quote.get("execution_grade")
    raw_auth = quote.get("authenticated")
    is_allowlisted_source = bool(src) and (src in eff_allowed)
    is_valid_quality = quality not in _NON_EXECUTION_QUALITIES
    explicitly_blocked = (raw_exec_grade is False) or (raw_auth is False)
    exec_grade_ok = is_allowlisted_source and is_valid_quality and (not explicitly_blocked)

    if is_live_auto and not exec_grade_ok:
        return {
            "fresh": False,
            "status": "delayed_non_execution_grade",
            "age_sec": round(max(0.0, signed_age), 2),
            "max_age_sec": limit_sec,
            "reason": (
                f"Feed source '{src or 'unknown'}' ({quality or 'unverified'}) is not in the execution-grade "
                f"broker allowlist ({', '.join(sorted(eff_allowed))}); live automated entries require an "
                "authenticated broker real-time feed."
            ),
        }

    skew_limit = max(1.0, float(max_future_skew_sec))
    if signed_age < -skew_limit:
        ahead_sec = abs(signed_age)
        return {
            "fresh": False,
            "status": "clock_skew",
            "age_sec": round(signed_age, 2),
            "max_age_sec": limit_sec,
            "reason": (
                f"Clock skew detected: quote timestamp is {int(ahead_sec)}s ahead of local IST clock "
                f"(max {int(skew_limit)}s); blocking new {exec_mode} entry (fail-closed)."
            ),
        }

    age = max(0.0, signed_age)
    if age > limit_sec:
        ws_live_healthy = (
            transport == "broker_websocket"
            and ws_feed_age_sec is not None
            and float(ws_feed_age_sec) <= max(limit_sec, 30.0)
            and age <= 900.0
        )
        if ws_live_healthy:
            return {
                "fresh": True,
                "status": "fresh_ws_quiet",
                "age_sec": round(float(ws_feed_age_sec), 2),
                "max_age_sec": limit_sec,
                "reason": "",
            }
        return {
            "fresh": False,
            "status": "stale",
            "age_sec": round(age, 2),
            "max_age_sec": limit_sec,
            "reason": f"Stale quote ({int(age)}s > {int(limit_sec)}s max latency for {tf_key}); blocking new entries.",
        }
    return {
        "fresh": True,
        "status": "fresh",
        "age_sec": round(age, 2),
        "max_age_sec": limit_sec,
        "reason": "",
    }
