"""
web/app.py
==========
Canonical FastAPI ASGI application for AlgoDesk's Broker & Data Connectivity Hub.

All JSON `/api/*` GET, POST, and DELETE routes delegate directly to the single
shared dispatcher in `web/api_dispatch.py` so there is zero route/default drift
between FastAPI and the stdlib transport fallback (`web/local_server.py`).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import html
import json
import queue
import threading
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

from config import install_log_redaction
from risk.schema import RiskLimitsUpdateRequest  # noqa: F401
from web.api_dispatch import dispatch_api_delete, dispatch_api_get, dispatch_api_post
from web.security import security_manager, validate_oauth_redirect_origin
from web.service import hub_service
from web.spa import ensure_spa_bundle, has_spa_bundle, render_spa_html, resolve_spa_asset

_SHUTDOWN_EVENT = threading.Event()


def request_shutdown() -> None:
    """Signal all open WebSocket and SSE streams to exit cleanly."""
    _SHUTDOWN_EVENT.set()


def reset_shutdown() -> None:
    """Clear the shutdown signal when starting a new server instance."""
    _SHUTDOWN_EVENT.clear()


def is_shutting_down() -> bool:
    return _SHUTDOWN_EVENT.is_set()


def _render_callback_page(
    title: str,
    detail: str,
    broker_id: str,
    success: bool,
    target_origin: Optional[str] = None,
) -> str:
    safe_title = html.escape(title)
    safe_detail = html.escape(detail)
    js_broker = json.dumps(broker_id)
    validated_origin = validate_oauth_redirect_origin(target_origin)
    js_origin = json.dumps(validated_origin)
    script = ""
    if success:
        script = (
            "<script>"
            "try {"
            f"  const targetOrigin = (window.location && window.location.origin && window.location.origin !== 'null') ? window.location.origin : {js_origin};"
            f"  if (window.opener) {{ window.opener.postMessage({{type: 'algodesk-oauth-captured', brokerId: {js_broker}}}, targetOrigin); }}"
            "} catch (e) {}"
            "setTimeout(() => {"
            "  if (window.opener) { window.close(); }"
            "  else { window.location.href = '/'; }"
            "}, 900);"
            "</script>"
        )
    return (
        "<!doctype html><html><body style='font-family:sans-serif;background:#0b1120;color:#f1f5f9;padding:2rem;'>"
        f"<h2 style='margin:0 0 0.75rem'>{safe_title}</h2>"
        f"<p style='color:#94a3b8;margin:0 0 1rem'>{safe_detail}</p>"
        "<a href='/' style='color:#38bdf8'>Return to AlgoDesk</a>"
        f"{script}"
        "</body></html>"
    )


def _missing_spa_html() -> str:
    return (
        "<!doctype html><html><body style='font-family:sans-serif;background:#0b1120;color:#f1f5f9;padding:2rem;'>"
        "<h2>AlgoDesk React SPA Not Built</h2>"
        "<p style='color:#94a3b8'>Run <code>npm install &amp;&amp; npm run build</code> to build the frontend bundle in <code>dist/</code>.</p>"
        "</body></html>"
    )


def _query_dict(request: Request) -> Dict[str, List[str]]:
    raw_qs = str(request.url.query or "")
    return parse_qs(raw_qs, keep_blank_values=False)


def create_app() -> FastAPI:
    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        reset_shutdown()
        install_log_redaction("", "uvicorn", "uvicorn.access", "uvicorn.error")
        ensure_spa_bundle(auto_build=True)
        hub_service.start_background_services()
        try:
            yield
        finally:
            hub_service.stop_background_services()
            request_shutdown()

    app = FastAPI(
        title="AlgoDesk Broker & Data Hub",
        description="Canonical FastAPI API & WebSocket server backed by shared web/api_dispatch.py.",
        version="2.0.0",
        lifespan=_lifespan,
    )

    def _ws_subprotocol(websocket: WebSocket) -> Optional[str]:
        raw_proto = websocket.headers.get("sec-websocket-protocol") or ""
        protos = [p.strip() for p in raw_proto.split(",") if p.strip()]
        return "algodesk.v1" if "algodesk.v1" in protos else None

    def _ws_authorized(websocket: WebSocket) -> bool:
        if not security_manager.is_auth_enforced():
            hub_service.on_operator_authenticated()
            return True
        auth_hdr = websocket.headers.get("authorization")
        if auth_hdr and security_manager.verify_bearer(auth_hdr):
            hub_service.on_operator_authenticated()
            return True
        raw_proto = websocket.headers.get("sec-websocket-protocol") or ""
        for item in raw_proto.split(","):
            part = item.strip()
            if part.startswith("bearer."):
                tok = part[7:].strip()
                if tok and security_manager.verify_raw_token(tok):
                    hub_service.on_operator_authenticated()
                    return True
        q_tok = websocket.query_params.get("token")
        if q_tok and security_manager.verify_raw_token(q_tok):
            hub_service.on_operator_authenticated()
            return True
        return False

    @app.middleware("http")
    async def _bearer_auth_middleware(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api/") and security_manager.is_auth_enforced():
            if security_manager.is_protected_request(request.method, path):
                auth_hdr = request.headers.get("authorization")
                q_tok = request.query_params.get("token") if path == "/api/live/stream" else None
                authorized = security_manager.verify_bearer(auth_hdr) or (
                    bool(q_tok) and security_manager.verify_raw_token(q_tok)
                )
                if not authorized:
                    return JSONResponse(
                        status_code=401,
                        content={
                            "detail": "Operator authentication required. Unlock AlgoDesk with your admin passcode.",
                            "auth_required": True,
                        },
                        headers={"Cache-Control": "no-store"},
                    )
                hub_service.on_operator_authenticated()
        elif path.startswith("/api/") and not security_manager.is_auth_enforced():
            hub_service.on_operator_authenticated()
        return await call_next(request)

    # ── React SPA HTML entrypoints ──────────────────────────────────────────

    @app.get("/", response_class=HTMLResponse)
    @app.get("/terminal", response_class=HTMLResponse)
    @app.get("/terminal/", response_class=HTMLResponse)
    def spa_index(request: Request) -> HTMLResponse:
        body = render_spa_html(request.url.path)
        if body is None:
            return HTMLResponse(_missing_spa_html(), status_code=503, headers={"Cache-Control": "no-store"})
        return HTMLResponse(body, headers={"Cache-Control": "no-store"})

    # ── Broker OAuth callback (HTML popup postMessage bridge) ───────────────

    @app.get("/auth/{broker_id}/callback", response_class=HTMLResponse)
    def auth_callback(broker_id: str, request: Request) -> HTMLResponse:
        params = dict(request.query_params)
        req_origin = f"{request.url.scheme}://{request.url.netloc}" if request.url.netloc else None
        err_param = params.get("error")
        status_param = params.get("status")
        if err_param or (status_param and status_param.lower() not in {"success", "ok"}):
            err_text = err_param or f"Broker returned status={status_param}"
            return HTMLResponse(
                _render_callback_page(
                    f"{broker_id.title()} Authorization Declined",
                    err_text,
                    broker_id,
                    success=False,
                    target_origin=req_origin,
                ),
                status_code=400,
            )
        code_or_token = (
            params.get("request_token")
            or params.get("code")
            or params.get("auth_code")
            or params.get("token")
        )
        if not code_or_token:
            return HTMLResponse(
                _render_callback_page(
                    f"{broker_id.title()} Callback Missing Code",
                    f"Callback parameters received: {list(params.keys())}. Please retry authorization.",
                    broker_id,
                    success=False,
                    target_origin=req_origin,
                ),
                status_code=400,
            )
        try:
            res = hub_service.complete_reconnect(
                broker_id=broker_id,
                code_or_url=code_or_token,
            )
            state = res.get("broker", {}).get("state") or "CONNECTED"
            detail = (
                f"{broker_id.title()} session verified and saved to secure local keychain. "
                f"State: {state}."
            )
            return HTMLResponse(
                _render_callback_page(
                    f"{broker_id.title()} Connected",
                    detail,
                    broker_id,
                    success=True,
                    target_origin=req_origin,
                )
            )
        except Exception as exc:
            return HTMLResponse(
                _render_callback_page(
                    f"{broker_id.title()} Token Exchange Failed",
                    str(exc),
                    broker_id,
                    success=False,
                    target_origin=req_origin,
                ),
                status_code=400,
            )

    # ── Non-JSON streaming & CSV endpoints ──────────────────────────────────

    @app.get("/api/data/export.csv")
    def api_data_export_csv(
        symbol: str = Query(...),
        exchange: str = Query(default="NSE"),
        timeframe: str = Query(default="1day"),
        from_date: Optional[str] = Query(default=None),
        to_date: Optional[str] = Query(default=None),
    ) -> Response:
        try:
            csv_text = hub_service.export_historical_csv(
                symbol=symbol,
                exchange=exchange,
                timeframe=timeframe,
                from_date=from_date,
                to_date=to_date,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        fname = f"{symbol.strip().upper()}_{exchange.strip().upper()}_{timeframe}.csv"
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    @app.get("/api/streak/backtest/{run_id}/ohlcv.csv")
    def api_backtest_ohlcv_csv(
        run_id: str,
        symbol: Optional[str] = Query(default=None),
    ) -> Response:
        try:
            filename, csv_body = hub_service.export_backtest_ohlcv_csv(run_id=run_id, symbol=symbol)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(
            content=csv_body,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/live/stream")
    async def api_live_stream(request: Request) -> StreamingResponse:
        async def _event_gen():
            listener_q = hub_service.register_live_listener()
            try:
                yield "retry: 3000\n\n"
                try:
                    initial = hub_service.get_live_status()["feeds"]
                    yield f"data: {json.dumps({'type': 'tick_snapshot', **initial})}\n\n"
                except Exception as exc:
                    yield f"data: {json.dumps({'type': 'error', 'detail': str(exc)})}\n\n"
                idle_ticks = 0
                while not is_shutting_down():
                    if await request.is_disconnected():
                        break
                    sent_any = False
                    while True:
                        try:
                            ev = listener_q.get_nowait()
                        except queue.Empty:
                            break
                        yield f"data: {json.dumps(ev)}\n\n"
                        sent_any = True
                        idle_ticks = 0
                    if not sent_any:
                        idle_ticks += 1
                        if idle_ticks >= 30:
                            yield ": ping\n\n"
                            idle_ticks = 0
                        await asyncio.sleep(0.15)
            finally:
                hub_service.unregister_live_listener(listener_q)

        return StreamingResponse(
            _event_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ── Canonical JSON API dispatch (single source of truth: web/api_dispatch.py) ──

    @app.get("/api/{api_path:path}")
    def api_get_dispatch(api_path: str, request: Request) -> JSONResponse:
        full_path = f"/api/{api_path}"
        dispatched = dispatch_api_get(
            full_path,
            _query_dict(request),
            hub_service,
            spa_available=has_spa_bundle(),
        )
        if dispatched is None:
            raise HTTPException(status_code=404, detail="Not Found")
        status_code, body = dispatched
        return JSONResponse(status_code=status_code, content=body, headers={"Cache-Control": "no-store"})

    @app.post("/api/{api_path:path}")
    async def api_post_dispatch(api_path: str, request: Request) -> JSONResponse:
        full_path = f"/api/{api_path}"
        raw = await request.body()
        if raw:
            try:
                payload = json.loads(raw.decode("utf-8"))
                if not isinstance(payload, dict):
                    payload = {}
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}") from exc
        else:
            payload = {}
        client_ip = request.client.host if request.client else "local"
        dispatched = dispatch_api_post(
            full_path,
            _query_dict(request),
            payload,
            hub_service,
            client_ip=client_ip,
            server_port=request.url.port,
        )
        if dispatched is None:
            raise HTTPException(status_code=404, detail="Not Found")
        status_code, body = dispatched
        return JSONResponse(status_code=status_code, content=body, headers={"Cache-Control": "no-store"})

    @app.delete("/api/{api_path:path}")
    def api_delete_dispatch(api_path: str) -> JSONResponse:
        full_path = f"/api/{api_path}"
        dispatched = dispatch_api_delete(full_path, hub_service)
        if dispatched is None:
            raise HTTPException(status_code=404, detail="Not Found")
        status_code, body = dispatched
        return JSONResponse(status_code=status_code, content=body, headers={"Cache-Control": "no-store"})

    # ── Real-time WebSocket channels ────────────────────────────────────────

    async def _run_ws_channel(
        websocket: WebSocket,
        *,
        register_fn,
        unregister_fn,
        initial_payload_fn,
        poll_sleep: float,
        on_message=None,
    ) -> None:
        if not _ws_authorized(websocket):
            await websocket.close(code=4401)
            return
        await websocket.accept(subprotocol=_ws_subprotocol(websocket))
        listener_q = register_fn()

        async def _sender() -> None:
            await websocket.send_text(json.dumps(initial_payload_fn()))
            while not is_shutting_down():
                try:
                    event = listener_q.get_nowait()
                except queue.Empty:
                    await asyncio.sleep(poll_sleep)
                    continue
                await websocket.send_text(json.dumps(event))

        async def _receiver() -> None:
            while not is_shutting_down():
                raw = await websocket.receive_text()
                if on_message is None:
                    continue
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    await on_message(msg)

        sender_task = asyncio.create_task(_sender())
        receiver_task = asyncio.create_task(_receiver())
        try:
            await asyncio.wait({sender_task, receiver_task}, return_when=asyncio.FIRST_COMPLETED)
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        finally:
            for task in (sender_task, receiver_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(sender_task, receiver_task, return_exceptions=True)
            unregister_fn(listener_q)
            if is_shutting_down():
                try:
                    await websocket.close(code=1001)
                except Exception:
                    pass

    @app.websocket("/ws/live")
    async def ws_live(websocket: WebSocket) -> None:
        async def _handle(msg: Dict[str, Any]) -> None:
            action = str(msg.get("action") or "").strip().lower()
            try:
                if action == "subscribe" and msg.get("symbol"):
                    res = hub_service.subscribe_asset(
                        symbol=str(msg["symbol"]),
                        exchange=str(msg.get("exchange") or "NSE"),
                        instrument_type=msg.get("instrument_type"),
                        instrument_key=msg.get("instrument_key"),
                    )
                    await websocket.send_text(json.dumps({"type": "ack", "action": "subscribe", **res}))
                elif action == "unsubscribe" and msg.get("symbol"):
                    res = hub_service.unsubscribe_asset(
                        symbol=str(msg["symbol"]),
                        exchange=msg.get("exchange"),
                    )
                    await websocket.send_text(json.dumps({"type": "ack", "action": "unsubscribe", **res}))
                elif action == "poll":
                    res = hub_service.poll_live_feeds()
                    await websocket.send_text(json.dumps({"type": "tick_snapshot", **res}))
                elif action == "ping":
                    await websocket.send_text(json.dumps({"type": "pong"}))
            except Exception as exc:
                await websocket.send_text(json.dumps({"type": "error", "detail": str(exc)}))

        await _run_ws_channel(
            websocket,
            register_fn=hub_service.register_live_listener,
            unregister_fn=hub_service.unregister_live_listener,
            initial_payload_fn=lambda: {"type": "tick_snapshot", **hub_service.get_live_status()["feeds"]},
            poll_sleep=0.05,
            on_message=_handle,
        )

    @app.websocket("/ws/live-screener")
    async def ws_live_screener(websocket: WebSocket) -> None:
        async def _handle(msg: Dict[str, Any]) -> None:
            action = str(msg.get("action") or "").strip().lower()
            try:
                if action == "start":
                    res = hub_service.start_live_screener(
                        symbols=msg.get("symbols") if isinstance(msg.get("symbols"), list) else None,
                        universe=str(msg.get("universe", "CUSTOM")),
                        exchange=str(msg.get("exchange", "NSE")),
                        timeframe=str(msg.get("timeframe", "1day")),
                        screen_id=msg.get("screen_id"),
                        preset=str(msg.get("preset", "all_metrics")),
                        params=msg.get("params") if isinstance(msg.get("params"), dict) else None,
                        provider=msg.get("provider"),
                        backend=str(msg.get("backend", "builtin")),
                        poll_interval_sec=float(msg.get("poll_interval_sec", 2.0) or 2.0),
                        closed_bars_only=bool(msg.get("closed_bars_only", True)),
                    )
                    await websocket.send_text(json.dumps({"type": "live_screen:state", **res}))
                elif action == "stop":
                    res = hub_service.stop_live_screener()
                    await websocket.send_text(json.dumps({"type": "live_screen:stopped", **res}))
                elif action == "status":
                    res = hub_service.get_live_screener_status()
                    await websocket.send_text(json.dumps({"type": "live_screen:state", **res}))
                elif action == "ping":
                    await websocket.send_text(json.dumps({"type": "pong"}))
            except Exception as exc:
                await websocket.send_text(json.dumps({"type": "error", "detail": str(exc)}))

        await _run_ws_channel(
            websocket,
            register_fn=hub_service.register_live_screener_listener,
            unregister_fn=hub_service.unregister_live_screener_listener,
            initial_payload_fn=lambda: {"type": "live_screen:state", **hub_service.get_live_screener_status()},
            poll_sleep=0.08,
            on_message=_handle,
        )

    @app.websocket("/ws/deployments")
    async def ws_deployments(websocket: WebSocket) -> None:
        await _run_ws_channel(
            websocket,
            register_fn=hub_service.register_deployments_listener,
            unregister_fn=hub_service.unregister_deployments_listener,
            initial_payload_fn=lambda: {"type": "deployments:state", **hub_service.list_deployments()},
            poll_sleep=0.2,
        )

    # ── Static React SPA assets & client-side route fallback ────────────────

    @app.get("/{full_path:path}")
    def spa_static_or_fallback(full_path: str) -> Response:
        if full_path.startswith(("api/", "ws/", "auth/")):
            raise HTTPException(status_code=404, detail="Not Found")
        if full_path in {"favicon.ico", "apple-touch-icon.png", "apple-touch-icon-precomposed.png"}:
            return Response(status_code=204)
        asset = resolve_spa_asset(full_path)
        if asset is not None:
            raw_bytes, content_type, cache_control = asset
            return Response(
                content=raw_bytes,
                media_type=content_type,
                headers={"Cache-Control": cache_control},
            )
        if not full_path.startswith("assets/") and "." not in full_path.rsplit("/", 1)[-1]:
            body_html = render_spa_html("/" + full_path)
            if body_html is not None:
                return HTMLResponse(body_html, headers={"Cache-Control": "no-store"})
            return HTMLResponse(_missing_spa_html(), status_code=503, headers={"Cache-Control": "no-store"})
        raise HTTPException(status_code=404, detail="Not Found")

    return app


app = create_app()
