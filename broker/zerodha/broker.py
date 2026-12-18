"""
broker/zerodha/broker.py
========================
Phase 2 Active Zerodha Kite Connect v3 adapter implementing BrokerBase with:
- Live profile verification via `/user/profile` (`X-Kite-Version: 3`).
- SHA-256 OAuth checksum reconnect & IST 06:00 AM daily boundary validation.
- Lazy-loaded KiteConnect SDK + KiteTicker WebSocket data-feed creation.
"""

from __future__ import annotations

import importlib
import json
import logging
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, List, Optional, Sequence

from broker.base import (
    AccountBalance,
    AmbiguousSubmissionError,
    BrokerBase,
    BrokerCapabilities,
    BrokerError,
    BrokerHealthSnapshot,
    BrokerHttpError,
    BrokerOrder,
    BrokerPosition,
    ConnectionState,
    DepthLevel,
    ExecutionFill,
    MarketDepth,
    OrderRequest,
    OrderStatus,
    TokenBucketRateLimiter,
    _ist_iso_now,
    make_broker_tag,
)
from broker.zerodha.auth import current_zerodha_session_bounds, zerodha_auth_manager
from broker.zerodha.feed import KiteTickerAdapter
from config import config

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


def _mask_client_id(value: str) -> str:
    clean = (value or "").strip()
    if len(clean) <= 4:
        return clean
    return f"{clean[:2]}{'•' * max(2, len(clean) - 4)}{clean[-2:]}"


def _normalize_kite_product(product: str) -> str:
    value = (product or "").strip().upper()
    if value in {"MIS", "INTRADAY", "DAY", "I"}:
        return "MIS"
    if value in {"CNC", "DELIVERY", "D"}:
        return "CNC"
    if value in {"NRML", "POSITIONAL", "POS"}:
        return "NRML"
    raise ValueError(f"Unsupported Kite product value: {product!r}")


class ZerodhaBroker(BrokerBase):
    """Active Phase 2 Zerodha Kite Connect v3 broker & market-data adapter."""

    name = "zerodha"
    display_name = "Zerodha Kite"
    stage = "active"
    capabilities = BrokerCapabilities(
        supports_trading=True,
        supports_market_data=True,
        supports_websocket=True,
        requires_oauth=True,
        supports_historical=True,
        supports_instrument_master=True,
        max_depth_levels=5,
        execution_grade_feed=True,
    )

    def __init__(
        self,
        product: str = "MIS",
        access_token: Optional[str] = None,
        initial_balance: Optional[float] = None,
    ) -> None:
        self.product = _normalize_kite_product(product)
        self.access_token = access_token
        self._connected = False
        self._kite: Any = None
        starting_cash = (
            float(initial_balance)
            if initial_balance is not None
            else float(config.TOTAL_CAPITAL)
        )
        self._balance = AccountBalance(cash=starting_cash)
        self._orders: List[BrokerOrder] = []
        self._positions: Dict[str, BrokerPosition] = {}
        self._holdings: Dict[str, BrokerPosition] = {}
        self._last_verified_at_mono: Optional[float] = None
        self._last_verified_at_ist: Optional[str] = None
        self._verified_user_id: str = ""
        self._session_invalidated: bool = False
        self._snapshot_meta: Dict[str, Dict[str, Any]] = {}
        self._last_read_err_ts: Dict[str, float] = {}
        self._rate_limiter = TokenBucketRateLimiter(rate_per_sec=8.0, capacity=12.0)

    def _mark_session_expired(self, *, reason: str = "") -> None:
        self._connected = False
        self._session_invalidated = True
        self._last_verified_at_mono = None
        self._verified_user_id = ""
        self.access_token = None
        self._kite = None
        try:
            zerodha_auth_manager.invalidate_local()
        except Exception:
            pass
        if reason:
            logger.warning("Zerodha Kite session marked expired/invalid: %s", reason)

    def _probe_profile(self, token: str, timeout: float = 3.5) -> tuple[bool, int, Dict[str, Any], str]:
        """Verify Kite token against /user/profile with strict timeout."""
        api_key = zerodha_auth_manager.api_key
        headers = {
            "X-Kite-Version": "3",
            "Authorization": f"token {api_key}:{token}",
            "Accept": "application/json",
        }
        url = config.ZERODHA_PROFILE_URL
        if requests is not None:
            try:
                resp = requests.get(url, headers=headers, timeout=timeout)
                data: Dict[str, Any] = {}
                try:
                    data = resp.json().get("data", {}) if resp.content else {}
                except Exception:
                    data = {}
                if resp.status_code == 200:
                    return True, 200, data, ""
                return False, resp.status_code, data, f"HTTP {resp.status_code}"
            except requests.exceptions.Timeout:
                return False, 0, {}, "Profile probe timed out"
            except Exception as exc:
                return False, 0, {}, f"Network error: {exc.__class__.__name__}"

        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                return True, resp.status, payload.get("data", {}), ""
        except urllib.error.HTTPError as exc:
            return False, exc.code, {}, f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return False, 0, {}, f"Network error: {exc.__class__.__name__}"

    def health_check(self, timeout: float = 3.5) -> BrokerHealthSnapshot:
        """Probe Zerodha Kite live reachability without downloading instruments."""
        has_creds = zerodha_auth_manager.has_credentials()
        _, next_expiry = current_zerodha_session_bounds()
        expiry_iso = next_expiry.isoformat(timespec="seconds")

        token = self.access_token
        if not token:
            try:
                token = zerodha_auth_manager.get_valid_token()
            except RuntimeError:
                token = None

        if not token:
            self._connected = False
            if not has_creds:
                return BrokerHealthSnapshot(
                    broker_id=self.name,
                    display_name=self.display_name,
                    stage=self.stage,
                    state=ConnectionState.UNCONFIGURED,
                    capabilities=self.capabilities,
                    token_expires_at_ist=expiry_iso,
                    message="API key & secret required before Zerodha Kite OAuth login.",
                    can_reconnect=True,
                    has_credentials=False,
                    auth_mode="kite_oauth",
                )
            return BrokerHealthSnapshot(
                broker_id=self.name,
                display_name=self.display_name,
                stage=self.stage,
                state=ConnectionState.DISCONNECTED,
                capabilities=self.capabilities,
                token_expires_at_ist=expiry_iso,
                message="No active Kite session for today (06:00 IST boundary). Reconnect required.",
                can_reconnect=True,
                has_credentials=True,
                auth_mode="kite_oauth",
            )

        started = time.perf_counter()
        ok, status_code, profile, err_msg = self._probe_profile(token, timeout=timeout)
        latency_ms = (time.perf_counter() - started) * 1000.0

        if ok:
            self._connected = True
            self.access_token = token
            self._session_invalidated = False
            self._last_verified_at_mono = time.monotonic()
            self._last_verified_at_ist = _ist_iso_now()
            token_info = zerodha_auth_manager.get_token_info()
            user_name = str(profile.get("user_name") or token_info.get("user_name") or "Kite Trader")
            user_id = str(profile.get("user_id") or token_info.get("user_id") or "")
            self._verified_user_id = user_id
            return BrokerHealthSnapshot(
                broker_id=self.name,
                display_name=self.display_name,
                stage=self.stage,
                state=ConnectionState.CONNECTED,
                capabilities=self.capabilities,
                latency_ms=latency_ms,
                account_name=user_name,
                client_id=_mask_client_id(user_id) if user_id else "Verified",
                token_expires_at_ist=token_info.get("expires_at_ist") or expiry_iso,
                message="Live session verified against Zerodha Kite profile API.",
                can_reconnect=False,
                has_credentials=has_creds or True,
                auth_mode="kite_oauth",
            )

        self._connected = False
        if status_code in (401, 403):
            self._mark_session_expired(reason=f"profile probe returned HTTP {status_code}")
            return BrokerHealthSnapshot(
                broker_id=self.name,
                display_name=self.display_name,
                stage=self.stage,
                state=ConnectionState.EXPIRED,
                capabilities=self.capabilities,
                latency_ms=latency_ms,
                token_expires_at_ist=expiry_iso,
                message="Kite session expired or revoked (HTTP 401/403). Reconnect required.",
                can_reconnect=True,
                has_credentials=has_creds,
                auth_mode="kite_oauth",
            )

        return BrokerHealthSnapshot(
            broker_id=self.name,
            display_name=self.display_name,
            stage=self.stage,
            state=ConnectionState.DISCONNECTED,
            capabilities=self.capabilities,
            latency_ms=latency_ms,
            token_expires_at_ist=expiry_iso,
            message=f"Unable to verify Zerodha Kite session ({err_msg}).",
            can_reconnect=True,
            has_credentials=has_creds,
            auth_mode="kite_oauth",
        )

    def get_login_url(self, redirect_uri: Optional[str] = None) -> str:
        return zerodha_auth_manager.get_login_url(redirect_uri=redirect_uri)

    def complete_auth(self, code_or_url: str, redirect_uri: Optional[str] = None) -> BrokerHealthSnapshot:
        token_data = zerodha_auth_manager.generate_token_from_url(code_or_url, redirect_uri=redirect_uri)
        self.access_token = token_data.get("access_token")
        self._session_invalidated = False
        self._last_verified_at_mono = None
        return self.health_check()

    def connect(self) -> bool:
        snapshot = self.health_check()
        if not snapshot.is_connected:
            return False

        try:
            kc = importlib.import_module("kiteconnect")
            kite_cls = getattr(kc, "KiteConnect", None)
            if kite_cls is not None:
                try:
                    kite = kite_cls(api_key=zerodha_auth_manager.api_key, timeout=6)
                except TypeError:
                    kite = kite_cls(api_key=zerodha_auth_manager.api_key)
                kite.set_access_token(self.access_token)
                self._kite = kite
        except Exception:
            # REST probes/auth still operate even when optional kiteconnect SDK is absent
            self._kite = None
        return True

    def disconnect(self) -> bool:
        self._connected = False
        self.access_token = None
        self._kite = None
        return zerodha_auth_manager.logout()

    def create_ticker_feed(self) -> KiteTickerAdapter:
        token = self.access_token or zerodha_auth_manager.get_valid_token()
        return KiteTickerAdapter(api_key=zerodha_auth_manager.api_key, access_token=token)

    @staticmethod
    def _kite_status(raw_status: Any, filled_qty: int = 0, total_qty: int = 0) -> OrderStatus:
        text = str(raw_status or "").strip().upper()
        if text in {"COMPLETE", "FILLED"}:
            return OrderStatus.FILLED
        if text in {"REJECTED", "FAILED"}:
            return OrderStatus.REJECTED
        if text in {"CANCELLED", "CANCELED"}:
            return OrderStatus.CANCELLED
        if text in {"EXPIRED"}:
            return OrderStatus.EXPIRED
        if filled_qty > 0 and total_qty > 0 and filled_qty < total_qty:
            return OrderStatus.PARTIALLY_FILLED
        if text in {"OPEN", "TRIGGER PENDING"}:
            return OrderStatus.OPEN
        return OrderStatus.PENDING

    def _log_read_warning(self, bucket: str, message: str, exc: Exception) -> None:
        now = time.monotonic()
        last = self._last_read_err_ts.get(bucket, 0.0)
        if now - last >= 60.0:
            self._last_read_err_ts[bucket] = now
            logger.warning("%s: %s", message, exc)

    def _rest_request_json(
        self,
        url: str,
        *,
        method: str = "GET",
        form_data: Optional[Dict[str, Any]] = None,
        json_body: Optional[Any] = None,
        timeout: float = 6.0,
    ) -> Dict[str, Any]:
        import urllib.parse

        token = self.access_token or zerodha_auth_manager.get_valid_token()
        api_key = zerodha_auth_manager.api_key
        method_u = method.upper()
        headers = {
            "X-Kite-Version": "3",
            "Authorization": f"token {api_key}:{token}",
            "Accept": "application/json",
            "User-Agent": "AlgoDesk/4.0",
        }
        clean_form = (
            {k: str(v) for k, v in form_data.items() if v is not None}
            if form_data is not None
            else None
        )
        urlopen_mocked = getattr(urllib.request.urlopen, "__module__", "") != "urllib.request"
        max_attempts = 3 if method_u == "GET" else 1

        for attempt in range(max_attempts):
            self._rate_limiter.acquire(timeout=3.0)
            if requests is not None and not urlopen_mocked:
                req_kwargs: Dict[str, Any] = {
                    "method": method_u,
                    "url": url,
                    "headers": headers,
                    "timeout": timeout,
                }
                if json_body is not None:
                    req_kwargs["json"] = json_body
                elif clean_form is not None:
                    req_kwargs["data"] = clean_form
                resp = requests.request(**req_kwargs)
                if resp.status_code >= 400:
                    detail = f"HTTP {resp.status_code}"
                    try:
                        err_body = resp.json()
                        if err_body.get("message"):
                            detail = f"HTTP {resp.status_code}: {err_body['message']}"
                    except Exception:
                        pass
                    if method_u == "GET" and resp.status_code in {429, 500, 502, 503, 504} and attempt < max_attempts - 1:
                        time.sleep(0.15 * (2 ** attempt))
                        continue
                    if resp.status_code in (401, 403):
                        self._mark_session_expired(reason=detail)
                    raise BrokerHttpError(resp.status_code, detail)
                # I-02: Isolate HTTP 2xx JSON decoding from transport errors
                try:
                    return resp.json() if resp.content else {}
                except Exception as parse_exc:
                    if method_u != "GET":
                        raise AmbiguousSubmissionError(
                            f"Zerodha HTTP 2xx received for {method_u} {url}, but JSON parse failed: {parse_exc}"
                        ) from parse_exc
                    raise BrokerError(f"Zerodha response JSON parse failed for {url}: {parse_exc}") from parse_exc

            req_headers = dict(headers)
            data_bytes = None
            if json_body is not None:
                data_bytes = json.dumps(json_body).encode("utf-8")
                req_headers["Content-Type"] = "application/json"
            elif clean_form is not None:
                data_bytes = urllib.parse.urlencode(clean_form).encode("utf-8")
                req_headers["Content-Type"] = "application/x-www-form-urlencoded"
            req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method_u)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                if method_u == "GET" and exc.code in {429, 500, 502, 503, 504} and attempt < max_attempts - 1:
                    time.sleep(0.05 * (2 ** attempt))
                    continue
                detail = f"HTTP {exc.code}: {exc.reason}"
                try:
                    raw_err = exc.read().decode("utf-8", errors="ignore")
                    if raw_err.strip():
                        err_body = json.loads(raw_err)
                        if err_body.get("message"):
                            detail = f"HTTP {exc.code}: {err_body['message']}"
                except Exception:
                    pass
                if exc.code in (401, 403):
                    self._mark_session_expired(reason=detail)
                raise BrokerHttpError(exc.code, detail) from exc

            try:
                return json.loads(raw) if raw.strip() else {}
            except Exception as parse_exc:
                if method_u != "GET":
                    raise AmbiguousSubmissionError(
                        f"Zerodha HTTP 2xx received for {method_u} {url}, but JSON parse failed: {parse_exc}"
                    ) from parse_exc
                raise BrokerError(f"Zerodha response JSON parse failed for {url}: {parse_exc}") from parse_exc
        raise BrokerError("Zerodha Kite HTTP request exhausted retry budget without response.")

    @staticmethod
    def _is_ambiguous_exception(exc: Exception) -> bool:
        if isinstance(exc, AmbiguousSubmissionError):
            return True
        if isinstance(exc, BrokerHttpError):
            return exc.status_code >= 500 or exc.status_code == 429
        if isinstance(exc, (TimeoutError, ConnectionError, OSError, urllib.error.URLError)):
            return not isinstance(exc, urllib.error.HTTPError)
        if requests is not None and isinstance(
            exc,
            (
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
                requests.exceptions.ChunkedEncodingError,
            ),
        ):
            return True
        code_attr = getattr(exc, "code", None) or getattr(exc, "status_code", None)
        if isinstance(code_attr, int) and (code_attr >= 500 or code_attr == 429):
            return True
        return False

    def place_order(self, order: OrderRequest) -> Optional[BrokerOrder]:
        try:
            exchange = order.require_exchange()
            normalized_product = _normalize_kite_product(order.product or self.product)
        except ValueError as exc:
            return BrokerOrder(
                order_id=order.client_order_id or uuid.uuid4().hex[:16],
                request=order,
                status=OrderStatus.REJECTED,
                rejection_reason=str(exc),
            )

        if not self._connected and not self.connect():
            return BrokerOrder(
                order_id=order.client_order_id or uuid.uuid4().hex[:16],
                request=order,
                status=OrderStatus.REJECTED,
                rejection_reason="Zerodha Kite is not connected",
            )

        # Canonical direction mapping: BUY/COVER -> BUY, SELL/SHORT -> SELL
        txn_type = "BUY" if order.side in {"BUY", "COVER"} else "SELL"
        kite_tag = make_broker_tag(order.client_order_id, max_len=20) or (order.tag or "")[:20] or None
        if kite_tag:
            order.tag = kite_tag

        mp_val = (
            order.market_protection
            if order.market_protection is not None
            else (order.metadata or {}).get("market_protection")
        )

        if self._kite is not None:
            self._rate_limiter.acquire(timeout=3.0)
            sdk_kwargs: Dict[str, Any] = {
                "variety": self._kite.VARIETY_REGULAR,
                "exchange": exchange,
                "tradingsymbol": order.symbol,
                "transaction_type": txn_type,
                "quantity": int(order.quantity),
                "product": normalized_product,
                "order_type": order.order_type,
                "price": float(order.price) if order.price is not None else None,
                "trigger_price": float(order.trigger_price) if order.trigger_price is not None else None,
                "validity": order.validity,
                "tag": kite_tag,
            }
            if mp_val is not None:
                sdk_kwargs["market_protection"] = float(mp_val)
            try:
                try:
                    raw_oid = self._kite.place_order(**sdk_kwargs)
                except TypeError:
                    sdk_kwargs.pop("market_protection", None)
                    raw_oid = self._kite.place_order(**sdk_kwargs)
            except Exception as exc:
                if self._is_ambiguous_exception(exc):
                    raise AmbiguousSubmissionError(
                        f"Zerodha order submission uncertain for {order.client_order_id}: {exc}"
                    ) from exc
                return BrokerOrder(
                    order_id=order.client_order_id,
                    request=order,
                    status=OrderStatus.REJECTED,
                    rejection_reason=str(exc),
                )

            try:
                if isinstance(raw_oid, dict):
                    oid = str(raw_oid.get("order_id") or (raw_oid.get("data") or {}).get("order_id") or order.client_order_id)
                elif raw_oid is None or not str(raw_oid).strip():
                    raise ValueError(f"Unexpected empty SDK order_id response: {raw_oid!r}")
                else:
                    oid = str(raw_oid).strip()
                placed = BrokerOrder(
                    order_id=oid,
                    request=order,
                    status=OrderStatus.SUBMITTED,
                    raw={
                        "exchange": exchange,
                        "transaction_type": txn_type,
                        "product": normalized_product,
                        "tag": kite_tag,
                        "market_protection": float(mp_val) if mp_val is not None else None,
                    },
                )
            except Exception as parse_exc:
                raise AmbiguousSubmissionError(
                    f"Zerodha SDK response parse failed after dispatch for {order.client_order_id} (tag={kite_tag}): {parse_exc}"
                ) from parse_exc
            self._orders.append(placed)
            return placed

        # Direct Kite REST v3 fallback when optional kiteconnect SDK is absent
        form_payload: Dict[str, Any] = {
            "exchange": exchange,
            "tradingsymbol": order.symbol,
            "transaction_type": txn_type,
            "quantity": int(order.quantity),
            "product": normalized_product,
            "order_type": order.order_type,
            "price": float(order.price) if order.price is not None else None,
            "trigger_price": float(order.trigger_price) if order.trigger_price is not None else None,
            "validity": order.validity,
            "tag": kite_tag,
        }
        if mp_val is not None:
            form_payload["market_protection"] = float(mp_val)
        try:
            raw_resp = self._rest_request_json(
                f"{config.ZERODHA_BASE_URL}/orders/regular",
                method="POST",
                form_data=form_payload,
                timeout=6.0,
            )
        except Exception as exc:
            if self._is_ambiguous_exception(exc):
                raise AmbiguousSubmissionError(
                    f"Zerodha order submission uncertain for {order.client_order_id}: {exc}"
                ) from exc
            return BrokerOrder(
                order_id=order.client_order_id,
                request=order,
                status=OrderStatus.REJECTED,
                rejection_reason=str(exc),
            )

        try:
            oid = str(((raw_resp.get("data") or {}).get("order_id")) or order.client_order_id)
            placed = BrokerOrder(
                order_id=oid,
                request=order,
                status=OrderStatus.SUBMITTED,
                raw={"response": raw_resp, "payload": form_payload, "tag": kite_tag},
            )
        except Exception as parse_exc:
            raise AmbiguousSubmissionError(
                f"Zerodha REST response parse failed after dispatch for {order.client_order_id} (tag={kite_tag}): {parse_exc}"
            ) from parse_exc
        self._orders.append(placed)
        return placed

    def modify_order(
        self,
        order_id: str,
        *,
        quantity: Optional[int] = None,
        price: Optional[float] = None,
        trigger_price: Optional[float] = None,
        order_type: Optional[str] = None,
        validity: Optional[str] = None,
    ) -> bool:
        """Modify an open Zerodha Kite order via SDK or REST v3."""
        if not order_id:
            logger.warning("Zerodha modify_order rejected: empty order_id")
            return False
        if not self._connected and not self.access_token and not self.connect():
            logger.warning("Zerodha modify_order failed for order_id=%s: broker not connected", order_id)
            return False
        form_payload: Dict[str, Any] = {}
        if quantity is not None:
            form_payload["quantity"] = int(quantity)
        if price is not None:
            form_payload["price"] = float(price)
        if trigger_price is not None:
            form_payload["trigger_price"] = float(trigger_price)
        if order_type is not None:
            form_payload["order_type"] = order_type
        if validity is not None:
            form_payload["validity"] = validity

        if self._kite is not None:
            try:
                self._kite.modify_order(
                    variety=self._kite.VARIETY_REGULAR,
                    order_id=order_id,
                    **form_payload,
                )
                return True
            except Exception as exc:
                logger.error(
                    "Zerodha SDK modify_order failed for order_id=%s (payload=%s): %s",
                    order_id,
                    form_payload,
                    exc,
                    exc_info=True,
                )
                return False

        try:
            self._rest_request_json(
                f"{config.ZERODHA_BASE_URL}/orders/regular/{order_id}",
                method="PUT",
                form_data=form_payload,
                timeout=6.0,
            )
            return True
        except Exception as exc:
            logger.error(
                "Zerodha REST modify_order failed for order_id=%s (payload=%s): %s",
                order_id,
                form_payload,
                exc,
                exc_info=True,
            )
            return False

    def cancel_order(self, order_id: str) -> bool:
        if not order_id:
            logger.warning("Zerodha cancel_order rejected: empty order_id")
            return False
        cancelled = False
        if self._kite is not None:
            try:
                self._kite.cancel_order(variety=self._kite.VARIETY_REGULAR, order_id=order_id)
                cancelled = True
            except Exception as exc:
                logger.error(
                    "Zerodha SDK cancel_order failed for order_id=%s: %s",
                    order_id,
                    exc,
                    exc_info=True,
                )
                cancelled = False
        elif self._connected or self.access_token:
            try:
                self._rest_request_json(
                    f"{config.ZERODHA_BASE_URL}/orders/regular/{order_id}",
                    method="DELETE",
                    timeout=6.0,
                )
                cancelled = True
            except Exception as exc:
                logger.error(
                    "Zerodha REST cancel_order failed for order_id=%s: %s",
                    order_id,
                    exc,
                    exc_info=True,
                )
                cancelled = False
        if cancelled:
            for o in self._orders:
                if o.order_id == order_id and o.status.is_active:
                    o.status = OrderStatus.CANCEL_PENDING
        return cancelled

    def _resolve_session_token(self) -> Optional[str]:
        if self._session_invalidated:
            return None
        if self.access_token:
            return self.access_token
        try:
            return zerodha_auth_manager.get_valid_token()
        except Exception:
            return None

    def get_funds(self, segment: str = "equity") -> Dict[str, Any]:
        """Authoritative Kite Connect v3 margins read (`/user/margins?segment=...`). Raises on failure."""
        seg = "commodity" if str(segment or "").strip().lower() in {"com", "commodity", "mcx"} else "equity"
        if not self._resolve_session_token():
            raise BrokerError("Zerodha Kite session is not authenticated; cannot fetch authoritative funds.")
        try:
            if self._kite is not None and hasattr(self._kite, "margins"):
                data = self._kite.margins(segment=seg)
            else:
                raw = self._rest_request_json(
                    f"{config.ZERODHA_BASE_URL}/user/margins?segment={seg}",
                    method="GET",
                    timeout=4.0,
                )
                if not isinstance(raw, dict):
                    raise BrokerError("Zerodha live funds response was malformed (expected JSON object).")
                data = raw.get("data")
        except BrokerError:
            raise
        except Exception as exc:
            self._log_read_warning("funds", "Zerodha live funds read failed", exc)
            raise BrokerError(f"Zerodha live funds read failed: {exc}") from exc

        if not isinstance(data, dict):
            raise BrokerError("Zerodha live funds response missing authoritative margin object.")
        avail_block = data.get("available") if isinstance(data.get("available"), dict) else {}
        avail_raw = avail_block.get("live_balance") if avail_block.get("live_balance") is not None else data.get("net")
        if avail_raw is None:
            raise BrokerError(f"Zerodha live funds response missing 'live_balance'/'net' for segment {seg}.")
        try:
            avail = float(avail_raw)
            used = float(((data.get("utilised") or {}).get("debits")) or 0.0)
        except (TypeError, ValueError) as exc:
            raise BrokerError(f"Zerodha live funds response contained non-numeric margin values: {exc}") from exc

        now_ist = _ist_iso_now()
        meta = {
            "source": "zerodha_live",
            "retrieved_at_ist": now_ist,
            "retrieved_at_mono": time.monotonic(),
            "fresh": True,
            "cached": False,
        }
        self._snapshot_meta["funds"] = dict(meta)
        self._balance = AccountBalance(
            cash=avail + used,
            available_cash=avail,
            margin_used=used,
            metadata={"segment": seg, **meta},
        )
        return {
            "available": round(avail, 2),
            "used": round(used, 2),
            "total": round(avail + used, 2),
            "segment": seg,
            "source": "zerodha_live",
            "retrieved_at_ist": now_ist,
            "fresh": True,
            "cached": False,
        }

    def get_cached_funds(self, segment: str = "equity") -> Dict[str, Any]:
        """Explicit cached funds snapshot for UI/diagnostics (never treated as authoritative)."""
        seg = "commodity" if str(segment or "").strip().lower() in {"com", "commodity", "mcx"} else "equity"
        last_ts = (self._snapshot_meta.get("funds") or {}).get("retrieved_at_ist")
        return {
            "available": round(float(self._balance.available_cash), 2),
            "used": round(float(self._balance.margin_used), 2),
            "total": round(float(self._balance.cash), 2),
            "segment": seg,
            "source": "zerodha_cache",
            "retrieved_at_ist": last_ts,
            "fresh": False,
            "cached": True,
        }

    def get_positions(self) -> Sequence[BrokerPosition]:
        """Authoritative Kite Connect v3 positions read (`/portfolio/positions`). Raises on failure."""
        if not self._resolve_session_token():
            raise BrokerError("Zerodha Kite session is not authenticated; cannot fetch authoritative positions.")
        try:
            if self._kite is not None and hasattr(self._kite, "positions"):
                data = self._kite.positions()
            else:
                raw = self._rest_request_json(
                    f"{config.ZERODHA_BASE_URL}/portfolio/positions",
                    method="GET",
                    timeout=5.0,
                )
                if not isinstance(raw, dict):
                    raise BrokerError("Zerodha live positions response was malformed (expected JSON object).")
                data = raw.get("data")
        except BrokerError:
            raise
        except Exception as exc:
            self._log_read_warning("positions", "Zerodha live positions read failed", exc)
            raise BrokerError(f"Zerodha live positions read failed: {exc}") from exc

        if not isinstance(data, dict) or not isinstance(data.get("net"), list):
            raise BrokerError("Zerodha live positions response missing authoritative 'net' list.")
        net_items = data["net"]
        now_ist = _ist_iso_now()
        snap_meta = {
            "source": "zerodha_live",
            "retrieved_at_ist": now_ist,
            "retrieved_at_mono": time.monotonic(),
            "fresh": True,
            "cached": False,
        }
        parsed: Dict[str, BrokerPosition] = {}
        for item in net_items:
            if not isinstance(item, dict):
                continue
            net_qty = int(item.get("quantity") or 0)
            if net_qty == 0:
                continue
            sym = str(item.get("tradingsymbol") or "").strip().upper()
            if not sym:
                continue
            avg_px = float(item.get("average_price") or item.get("last_price") or 1.0)
            if avg_px <= 0:
                avg_px = 1.0
            ltp = float(item.get("last_price") or avg_px)
            exch = str(item.get("exchange") or "NSE").strip().upper()
            prod = str(item.get("product") or "MIS").strip().upper()
            pos = BrokerPosition(
                symbol=sym,
                quantity=abs(net_qty),
                direction=1 if net_qty > 0 else -1,
                average_price=avg_px,
                exchange=exch,
                instrument_key=str(item.get("instrument_token") or ""),
                product=prod,
                realized_pnl=float(item.get("realised") or 0.0),
                unrealized_pnl=float(item.get("unrealised") or item.get("pnl") or 0.0),
                market_price=ltp,
                metadata={"raw": item, "snapshot": {"source": "zerodha_live", "retrieved_at_ist": now_ist, "fresh": True, "cached": False}},
            )
            parsed[f"{exch}:{sym}:{prod}"] = pos
        self._snapshot_meta["positions"] = snap_meta
        self._positions = parsed
        return list(parsed.values())

    def get_cached_positions(self) -> Dict[str, Any]:
        """Explicit cached positions snapshot for UI/diagnostics."""
        last_ts = (self._snapshot_meta.get("positions") or {}).get("retrieved_at_ist")
        return {
            "positions": list(self._positions.values()),
            "source": "zerodha_cache",
            "retrieved_at_ist": last_ts,
            "fresh": False,
            "cached": True,
        }

    def get_holdings(self) -> Sequence[BrokerPosition]:
        """Authoritative Kite Connect v3 CNC demat holdings read (`/portfolio/holdings`). Raises on failure."""
        if not self._resolve_session_token():
            raise BrokerError("Zerodha Kite session is not authenticated; cannot fetch authoritative holdings.")
        try:
            if self._kite is not None and hasattr(self._kite, "holdings"):
                items = self._kite.holdings()
            else:
                raw = self._rest_request_json(
                    f"{config.ZERODHA_BASE_URL}/portfolio/holdings",
                    method="GET",
                    timeout=5.0,
                )
                if not isinstance(raw, dict):
                    raise BrokerError("Zerodha live holdings response was malformed (expected JSON object).")
                items = raw.get("data")
        except BrokerError:
            raise
        except Exception as exc:
            self._log_read_warning("holdings", "Zerodha live holdings read failed", exc)
            raise BrokerError(f"Zerodha live holdings read failed: {exc}") from exc

        if not isinstance(items, list):
            raise BrokerError("Zerodha live holdings response missing authoritative list.")
        now_ist = _ist_iso_now()
        snap_meta = {
            "source": "zerodha_live",
            "retrieved_at_ist": now_ist,
            "retrieved_at_mono": time.monotonic(),
            "fresh": True,
            "cached": False,
        }
        parsed: Dict[str, BrokerPosition] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            qty_settled = int(item.get("quantity") or 0)
            t1_qty = int(item.get("t1_quantity") or 0)
            total_qty = qty_settled + t1_qty
            if total_qty <= 0:
                continue
            sym = str(item.get("tradingsymbol") or "").strip().upper()
            if not sym:
                continue
            avg_px = float(item.get("average_price") or item.get("last_price") or item.get("close_price") or 1.0)
            if avg_px <= 0:
                avg_px = 1.0
            ltp = float(item.get("last_price") or item.get("close_price") or avg_px)
            exch = str(item.get("exchange") or "NSE").strip().upper()
            ikey = str(item.get("instrument_token") or item.get("isin") or "")
            pos = BrokerPosition(
                symbol=sym,
                quantity=total_qty,
                direction=1,
                average_price=avg_px,
                exchange=exch,
                instrument_key=ikey,
                product="CNC",
                realized_pnl=0.0,
                unrealized_pnl=float(item.get("pnl") or ((ltp - avg_px) * total_qty)),
                market_price=ltp,
                metadata={
                    "holding": True,
                    "isin": str(item.get("isin") or ""),
                    "settled_quantity": qty_settled,
                    "t1_quantity": t1_qty,
                    "raw": item,
                    "snapshot": {"source": "zerodha_live", "retrieved_at_ist": now_ist, "fresh": True, "cached": False},
                },
            )
            parsed[f"{exch}:{sym}:CNC"] = pos
        self._snapshot_meta["holdings"] = snap_meta
        self._holdings = parsed
        return list(parsed.values())

    def get_balance(self) -> AccountBalance:
        self.get_funds(segment="equity")
        return self._balance

    def get_orders(self) -> Sequence[BrokerOrder]:
        """Authoritative Kite Connect v3 order book read (`/orders`). Raises on failure."""
        if not self._resolve_session_token():
            raise BrokerError("Zerodha Kite session is not authenticated; cannot fetch authoritative orders.")
        try:
            if self._kite is not None and hasattr(self._kite, "orders"):
                items = self._kite.orders()
            else:
                raw = self._rest_request_json(
                    f"{config.ZERODHA_BASE_URL}/orders",
                    method="GET",
                    timeout=5.0,
                )
                if not isinstance(raw, dict):
                    raise BrokerError("Zerodha live order book response was malformed (expected JSON object).")
                items = raw.get("data")
        except BrokerError:
            raise
        except Exception as exc:
            self._log_read_warning("orders", "Zerodha live order book read failed", exc)
            raise BrokerError(f"Zerodha live order book read failed: {exc}") from exc

        if not isinstance(items, list):
            raise BrokerError("Zerodha live order book response missing authoritative order list.")
        now_ist = _ist_iso_now()
        snap_meta = {
            "source": "zerodha_live",
            "retrieved_at_ist": now_ist,
            "retrieved_at_mono": time.monotonic(),
            "fresh": True,
            "cached": False,
        }
        out: List[BrokerOrder] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            oid = str(item.get("order_id") or "").strip()
            sym = str(item.get("tradingsymbol") or "").strip().upper()
            qty = max(1, int(item.get("quantity") or 1))
            filled = max(0, int(item.get("filled_quantity") or 0))
            avg_px_raw = float(item.get("average_price") or 0.0)
            txn = str(item.get("transaction_type") or "BUY").strip().upper()
            exch = str(item.get("exchange") or "NSE").strip().upper()
            prod = str(item.get("product") or "MIS").strip().upper()
            req = OrderRequest(
                symbol=sym or "UNKNOWN",
                side="BUY" if txn == "BUY" else "SELL",
                quantity=qty,
                exchange=exch,
                order_type=str(item.get("order_type") or "MARKET").strip().upper(),
                product=prod,
                price=float(item.get("price")) if float(item.get("price") or 0.0) > 0 else None,
                tag=str(item.get("tag") or ""),
            )
            out.append(
                BrokerOrder(
                    order_id=oid or req.client_order_id,
                    request=req,
                    status=self._kite_status(item.get("status"), filled, qty),
                    filled_quantity=filled,
                    average_fill_price=avg_px_raw if avg_px_raw > 0 else None,
                    rejection_reason=str(item.get("status_message") or ""),
                    raw=item,
                )
            )
        self._snapshot_meta["orders"] = snap_meta
        self._orders = out
        return list(out)

    def get_cached_orders(self) -> Dict[str, Any]:
        """Explicit cached orders snapshot for UI/diagnostics."""
        last_ts = (self._snapshot_meta.get("orders") or {}).get("retrieved_at_ist")
        return {
            "orders": list(self._orders),
            "source": "zerodha_cache",
            "retrieved_at_ist": last_ts,
            "fresh": False,
            "cached": True,
        }

    def get_trades(self) -> Sequence[ExecutionFill]:
        """Authoritative Kite Connect v3 trade book read (`/trades`)."""
        if not self._resolve_session_token():
            raise BrokerError("Zerodha Kite session is not authenticated; cannot fetch authoritative trades.")
        try:
            if self._kite is not None and hasattr(self._kite, "trades"):
                items = self._kite.trades()
            else:
                raw = self._rest_request_json(
                    f"{config.ZERODHA_BASE_URL}/trades",
                    method="GET",
                    timeout=5.0,
                )
                if not isinstance(raw, dict):
                    raise BrokerError("Zerodha live trade book response was malformed (expected JSON object).")
                items = raw.get("data")
        except BrokerError:
            raise
        except Exception as exc:
            self._log_read_warning("trades", "Zerodha live trade book read failed", exc)
            raise BrokerError(f"Zerodha live trade book read failed: {exc}") from exc

        if not isinstance(items, list):
            raise BrokerError("Zerodha live trade book response missing authoritative trade list.")
        fills: List[ExecutionFill] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            qty = int(item.get("quantity") or 0)
            px = float(item.get("average_price") or item.get("price") or 0.0)
            if qty <= 0 or px <= 0:
                continue
            fills.append(
                ExecutionFill(
                    fill_id=str(item.get("trade_id") or item.get("exchange_order_id") or uuid.uuid4().hex[:12]),
                    order_id=str(item.get("order_id") or ""),
                    symbol=str(item.get("tradingsymbol") or "").strip().upper(),
                    exchange=str(item.get("exchange") or "NSE").strip().upper(),
                    side=str(item.get("transaction_type") or "BUY").strip().upper(),
                    quantity=qty,
                    price=px,
                    product=str(item.get("product") or "MIS").strip().upper(),
                    raw=item,
                )
            )
        return fills

    def is_authenticated(self, *, verify_live: bool = True, max_age_sec: float = 15.0) -> bool:
        """
        Verify Zerodha Kite OAuth session authentication.
        Does NOT accept an unverified stored token string when `verify_live=True` unless
        recently verified against `/user/profile` within `max_age_sec`.
        """
        token = self._resolve_session_token()
        if not token:
            return False
        if not verify_live:
            return True
        if (
            self._connected
            and self._last_verified_at_mono is not None
            and (time.monotonic() - self._last_verified_at_mono) <= max(0.0, float(max_age_sec))
        ):
            return True
        ok, status_code, profile, err_msg = self._probe_profile(token, timeout=3.0)
        if ok:
            self._connected = True
            self.access_token = token
            self._session_invalidated = False
            self._last_verified_at_mono = time.monotonic()
            self._last_verified_at_ist = _ist_iso_now()
            self._verified_user_id = str(profile.get("user_id") or self._verified_user_id or "")
            return True
        if status_code in (401, 403):
            self._mark_session_expired(reason=f"is_authenticated probe HTTP {status_code}")
        else:
            self._connected = False
            self._last_verified_at_mono = None
            logger.warning("Zerodha Kite live session verification failed: %s", err_msg)
        return False

    def fetch_market_depth(
        self,
        symbol: str,
        exchange: str = "NSE",
        instrument_key: str = "",
        levels: int = 5,
    ) -> Optional[MarketDepth]:
        """
        Fetch Level-5 market depth from Zerodha Kite Connect REST API (`/quote?i=EXCH:SYMBOL`).
        """
        from urllib.parse import quote as url_quote

        sym = (symbol or "").strip().upper()
        exch = (exchange or "NSE").strip().upper()
        if not sym or not self.is_authenticated(verify_live=False):
            return None
        query_key = f"{exch}:{sym}"
        try:
            if self._kite is not None and hasattr(self._kite, "quote"):
                data_map = self._kite.quote([query_key]) or {}
            else:
                raw = self._rest_request_json(
                    f"{config.ZERODHA_BASE_URL}/quote?i={url_quote(query_key, safe=':')}",
                    method="GET",
                    timeout=5.0,
                )
                data_map = raw.get("data") or {}
            item = data_map.get(query_key) or next(iter(data_map.values()), None)
            if not isinstance(item, dict):
                return None
            depth_obj = item.get("depth") or {}
            req_levels = max(1, min(int(levels or 5), 5))
            bids: List[DepthLevel] = []
            asks: List[DepthLevel] = []
            for row in (depth_obj.get("buy") or [])[:req_levels]:
                px = float(row.get("price") or 0.0)
                qty = int(row.get("quantity") or 0)
                if px > 0 or qty > 0:
                    bids.append(DepthLevel(price=px, quantity=qty, orders=int(row.get("orders") or 0)))
            for row in (depth_obj.get("sell") or [])[:req_levels]:
                px = float(row.get("price") or 0.0)
                qty = int(row.get("quantity") or 0)
                if px > 0 or qty > 0:
                    asks.append(DepthLevel(price=px, quantity=qty, orders=int(row.get("orders") or 0)))
            if not bids and not asks:
                return None
            ts_raw = item.get("timestamp") or item.get("last_trade_time")
            return MarketDepth(
                symbol=sym,
                exchange=exch,
                bids=bids,
                asks=asks,
                total_buy_qty=int(item.get("buy_quantity") or 0),
                total_sell_qty=int(item.get("sell_quantity") or 0),
                depth_levels=max(len(bids), len(asks)),
                source="zerodha",
                transport="rest",
                ts_ist=str(ts_raw) if ts_raw else None,
            )
        except Exception as exc:
            self._log_read_warning("depth", "Zerodha depth fetch failed", exc)
            return None

    def create_ws_client(
        self,
        *,
        on_tick: Any = None,
        on_status: Any = None,
        depth_levels: int = 5,
    ) -> Optional[Any]:
        from core.broker_ws import ZerodhaWSFeedClient

        return ZerodhaWSFeedClient(
            on_tick=on_tick,
            on_status=on_status,
        )

    def fetch_option_quotes(
        self,
        symbols: List[str],
        *,
        exchange: str = "NFO",
        timeout: float = 6.0,
    ) -> Dict[str, Dict[str, Any]]:
        """Fetch live option quotes (LTP, bid, ask, OI, volume) from Zerodha Kite `/quote`."""
        from urllib.parse import quote as url_quote

        if not symbols or not self.is_authenticated(verify_live=False):
            return {}
        exch = (exchange or "NFO").strip().upper()
        keys = [f"{exch}:{s.strip().upper()}" for s in symbols if s and s.strip()][:80]
        if not keys:
            return {}
        try:
            if self._kite is not None and hasattr(self._kite, "quote"):
                data_map = self._kite.quote(keys) or {}
            else:
                q_str = "&".join(f"i={url_quote(k, safe=':')}" for k in keys)
                raw = self._rest_request_json(
                    f"{config.ZERODHA_BASE_URL}/quote?{q_str}",
                    method="GET",
                    timeout=timeout,
                )
                data_map = raw.get("data") or {}
            out: Dict[str, Dict[str, Any]] = {}
            for k, item in data_map.items():
                if not isinstance(item, dict):
                    continue
                sym = k.split(":", 1)[-1].upper()
                depth = item.get("depth") or {}
                buys = depth.get("buy") or []
                sells = depth.get("sell") or []
                out[sym] = {
                    "ltp": round(float(item.get("last_price") or 0.0), 2),
                    "bid": round(float(buys[0].get("price") or 0.0), 2) if buys else 0.0,
                    "ask": round(float(sells[0].get("price") or 0.0), 2) if sells else 0.0,
                    "oi": int(item.get("oi") or 0),
                    "volume": int(item.get("volume") or 0),
                }
            return out
        except Exception as exc:
            self._log_read_warning("option_quotes", "Zerodha live option quotes fetch failed", exc)
            return {}

    def calculate_margin(
        self,
        orders: List[Dict[str, Any]],
        *,
        timeout: float = 6.0,
    ) -> Optional[Dict[str, Any]]:
        """
        Compute live SPAN + Exposure margin via Zerodha Kite `/margins/basket` (or `/margins/orders`).
        Each item should include: exchange, tradingsymbol, transaction_type, variety, product, order_type, quantity.
        """
        if not orders or not self.is_authenticated(verify_live=False):
            return None
        kite_orders: List[Dict[str, Any]] = []
        for o in orders:
            sym = str(o.get("tradingsymbol") or o.get("trading_symbol") or "").strip().upper()
            qty = int(o.get("quantity") or 0)
            if not sym or qty <= 0:
                continue
            kite_orders.append(
                {
                    "exchange": str(o.get("exchange") or "NFO").strip().upper(),
                    "tradingsymbol": sym,
                    "transaction_type": str(o.get("transaction_type") or o.get("side") or "BUY").strip().upper(),
                    "variety": str(o.get("variety") or "regular").strip().lower(),
                    "product": _normalize_kite_product(str(o.get("product") or "NRML")),
                    "order_type": str(o.get("order_type") or "MARKET").strip().upper(),
                    "quantity": qty,
                    "price": float(o.get("price") or 0.0),
                    "trigger_price": float(o.get("trigger_price") or 0.0),
                }
            )
        if not kite_orders:
            return None
        try:
            use_basket = len(kite_orders) > 1
            if self._kite is not None and use_basket and hasattr(self._kite, "basket_order_margins"):
                data = self._kite.basket_order_margins(kite_orders, consider_positions=True) or {}
            elif self._kite is not None and not use_basket and hasattr(self._kite, "order_margins"):
                data = self._kite.order_margins(kite_orders) or []
            else:
                endpoint = (
                    f"{config.ZERODHA_BASE_URL}/margins/basket?consider_positions=true"
                    if use_basket
                    else f"{config.ZERODHA_BASE_URL}/margins/orders"
                )
                raw = self._rest_request_json(endpoint, method="POST", json_body=kite_orders, timeout=timeout)
                data = raw.get("data")
            if isinstance(data, dict):
                init_block = data.get("initial") or {}
                final_block = data.get("final") or init_block
                span = float(final_block.get("span") or init_block.get("span") or 0.0)
                exposure = float(final_block.get("exposure") or init_block.get("exposure") or 0.0)
                total = float(init_block.get("total") or final_block.get("total") or (span + exposure))
                final_m = float(final_block.get("total") or total)
                return {
                    "source": "broker_span_api",
                    "broker": "zerodha",
                    "total_margin": round(total, 2),
                    "final_margin": round(final_m, 2),
                    "span_margin": round(span, 2),
                    "exposure_margin": round(exposure, 2),
                    "raw": data,
                }
            if isinstance(data, list) and data:
                span = sum(float(item.get("span") or 0.0) for item in data if isinstance(item, dict))
                exposure = sum(float(item.get("exposure") or 0.0) for item in data if isinstance(item, dict))
                total = sum(float(item.get("total") or 0.0) for item in data if isinstance(item, dict))
                return {
                    "source": "broker_span_api",
                    "broker": "zerodha",
                    "total_margin": round(total, 2),
                    "final_margin": round(total, 2),
                    "span_margin": round(span, 2),
                    "exposure_margin": round(exposure, 2),
                    "raw": data,
                }
            return None
        except Exception as exc:
            self._log_read_warning("margin", "Zerodha margin API call failed", exc)
            return None

    def sync_instruments(self, store: Any, **kwargs: Any) -> Optional[Dict[str, Any]]:
        if hasattr(store, "sync_zerodha"):
            return store.sync_zerodha(**kwargs)
        return None


__all__ = ["ZerodhaBroker"]


