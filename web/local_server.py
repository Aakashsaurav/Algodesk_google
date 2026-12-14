"""
web/local_server.py
===================
Single-command local Python launcher for MacBook Air M2 (8GB RAM).

Canonical Runtime:
- Launches the canonical FastAPI + Uvicorn application (`web/app.py`) whenever
  `fastapi` and `uvicorn` are installed (recommended & required for production).
- `_StdlibBrokerHandler` below is a minimal stdlib compatibility fallback ONLY
  for bare-Python environments without FastAPI/Uvicorn installed.
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import queue
import signal
import socket
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from config import install_log_redaction, setup_logging
from core.ws_protocol import (
    OPCODE_CLOSE,
    OPCODE_PING,
    OPCODE_TEXT,
    perform_handshake,
    read_ws_frame,
    send_ws_close,
    send_ws_pong,
    send_ws_text,
)
from web.api_dispatch import dispatch_api_delete, dispatch_api_get, dispatch_api_post
from web.security import security_manager
from web.service import hub_service
from web.spa import ensure_spa_bundle, has_spa_bundle, render_spa_html, resolve_spa_asset

logger = logging.getLogger(__name__)
TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "index.html"
TERMINAL_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "terminal.html"


class _StdlibBrokerHandler(BaseHTTPRequestHandler):
    """Lightweight stdlib HTTP fallback matching FastAPI routes 1-to-1."""

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, status: int, body: str) -> None:
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw) if raw.strip() else {}

    def _enforce_auth(self, method: str, path: str, query: Optional[Dict[str, List[str]]] = None) -> bool:
        """Enforce deny-by-default Bearer auth across all HTTP verbs and WebSocket/SSE routes."""
        is_ws = path.startswith("/ws/")
        if not is_ws and not security_manager.is_protected_request(method, path):
            return True
        if is_ws and not security_manager.is_auth_enforced():
            hub_service.on_operator_authenticated()
            return True
        if security_manager.verify_bearer(self.headers.get("Authorization")):
            hub_service.on_operator_authenticated()
            return True
        if is_ws:
            raw_proto = self.headers.get("Sec-WebSocket-Protocol") or ""
            for item in raw_proto.split(","):
                part = item.strip()
                if part.startswith("bearer."):
                    tok = part[7:].strip()
                    if tok and security_manager.verify_raw_token(tok):
                        hub_service.on_operator_authenticated()
                        return True
        if (is_ws or path == "/api/live/stream") and query:
            raw_tok = (query.get("token") or [""])[0]
            if raw_tok and security_manager.verify_raw_token(raw_tok):
                hub_service.on_operator_authenticated()
                return True
        self._send_json(
            401,
            {
                "detail": "Operator authentication required. Sign in with your admin passcode or ALGODESK_API_TOKEN.",
                "auth_required": True,
            },
        )
        return False

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if not self._enforce_auth("GET", path, query=query):
            return

        if path in {"/", "/terminal", "/terminal/"}:
            body_html = render_spa_html(path)
            if body_html is None:
                self._send_json(500, {"detail": "Frontend SPA bundle and fallback template are missing"})
                return
            self._send_html(200, body_html)
            return

        if path == "/legacy":
            if not TEMPLATE_PATH.exists():
                self._send_json(404, {"detail": "Legacy template not found"})
                return
            self._send_html(200, TEMPLATE_PATH.read_text(encoding="utf-8"))
            return

        if path.startswith("/api/"):
            if path == "/api/data/export.csv":
                symbol = query.get("symbol", [""])[0]
                timeframe = query.get("timeframe", ["1day"])[0]
                csv_text = hub_service.export_historical_csv(
                    symbol=symbol,
                    exchange=query.get("exchange", ["NSE"])[0],
                    timeframe=timeframe,
                    from_date=query.get("from_date", [None])[0],
                    to_date=query.get("to_date", [None])[0],
                )
                raw = csv_text.encode("utf-8")
                safe_sym = (symbol.strip().upper() or "DATA")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Content-Disposition", f'attachment; filename="{safe_sym}_{timeframe}.csv"')
                self.end_headers()
                self.wfile.write(raw)
                return

            parts_csv = path.strip("/").split("/")
            if (
                len(parts_csv) == 5
                and parts_csv[0] == "api"
                and parts_csv[1] == "streak"
                and parts_csv[2] == "backtest"
                and parts_csv[4] == "ohlcv.csv"
            ):
                try:
                    sym = query.get("symbol", [None])[0]
                    filename, csv_body = hub_service.export_backtest_ohlcv_csv(run_id=parts_csv[3], symbol=sym)
                    raw = csv_body.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except KeyError as exc:
                    self._send_json(404, {"detail": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"detail": str(exc)})
                return

            if path != "/api/live/stream":
                dispatched = dispatch_api_get(path, query, hub_service, spa_available=has_spa_bundle())
                if dispatched is not None:
                    status_code, payload = dispatched
                    self._send_json(status_code, payload)
                    return
                self._send_json(404, {"detail": "Not Found"})
                return


        if path == "/api/live/stream":
            listener_q = hub_service.register_live_listener()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            try:
                initial = hub_service.get_live_status()["feeds"]
                self.wfile.write(f"data: {json.dumps({'type': 'tick_snapshot', **initial})}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        ev = listener_q.get(timeout=5.0)
                        self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                hub_service.unregister_live_listener(listener_q)
            return

        if path == "/ws/live":
            if not perform_handshake(self):
                self._send_json(400, {"detail": "Expected WebSocket Upgrade header"})
                return
            self.close_connection = True
            listener_q = hub_service.register_live_listener()
            send_lock = threading.Lock()
            stop_event = threading.Event()
            sock: socket.socket = self.connection

            def _ws_writer() -> None:
                try:
                    initial = hub_service.get_live_status()["feeds"]
                    send_ws_text(sock, json.dumps({"type": "tick_snapshot", **initial}), send_lock)
                    while not stop_event.is_set():
                        try:
                            ev = listener_q.get(timeout=1.0)
                            send_ws_text(sock, json.dumps(ev), send_lock)
                        except queue.Empty:
                            continue
                except OSError:
                    stop_event.set()

            writer_thread = threading.Thread(target=_ws_writer, daemon=True)
            writer_thread.start()
            try:
                sock.settimeout(1.0)
                while not stop_event.is_set():
                    try:
                        frame = read_ws_frame(sock)
                    except socket.timeout:
                        continue
                    if frame is None:
                        break
                    opcode, raw_payload = frame
                    if opcode == OPCODE_CLOSE:
                        send_ws_close(sock, send_lock)
                        break
                    if opcode == OPCODE_PING:
                        send_ws_pong(sock, raw_payload, send_lock)
                        continue
                    if opcode == OPCODE_TEXT:
                        try:
                            cmd = json.loads(raw_payload.decode("utf-8"))
                        except Exception:
                            cmd = {}
                        action = str(cmd.get("action") or "").strip().lower()
                        try:
                            if action == "subscribe":
                                res = hub_service.subscribe_asset(
                                    symbol=str(cmd.get("symbol") or ""),
                                    exchange=str(cmd.get("exchange") or "NSE"),
                                    instrument_type=cmd.get("instrument_type"),
                                    instrument_key=cmd.get("instrument_key"),
                                )
                                send_ws_text(sock, json.dumps({"type": "ack", **res}), send_lock)
                            elif action == "unsubscribe":
                                res = hub_service.unsubscribe_asset(
                                    symbol=str(cmd.get("symbol") or ""),
                                    exchange=cmd.get("exchange"),
                                )
                                send_ws_text(sock, json.dumps({"type": "ack", **res}), send_lock)
                            elif action == "poll":
                                res = hub_service.poll_live_feeds()
                                send_ws_text(sock, json.dumps({"type": "tick_snapshot", **res}), send_lock)
                        except Exception as exc:
                            send_ws_text(sock, json.dumps({"type": "error", "detail": str(exc)}), send_lock)
            except OSError:
                pass
            finally:
                stop_event.set()
                hub_service.unregister_live_listener(listener_q)
            return

        if path == "/ws/live-screener":
            if not perform_handshake(self):
                self._send_json(400, {"detail": "Expected WebSocket Upgrade header"})
                return
            self.close_connection = True
            listener_q = hub_service.register_live_screener_listener()
            send_lock = threading.Lock()
            stop_event = threading.Event()
            sock: socket.socket = self.connection

            def _lsc_writer() -> None:
                try:
                    initial = hub_service.get_live_screener_status()
                    send_ws_text(sock, json.dumps({"type": "live_screen:state", **initial}), send_lock)
                    while not stop_event.is_set():
                        try:
                            ev = listener_q.get(timeout=1.0)
                            send_ws_text(sock, json.dumps(ev), send_lock)
                        except queue.Empty:
                            continue
                except OSError:
                    stop_event.set()

            writer_thread = threading.Thread(target=_lsc_writer, daemon=True)
            writer_thread.start()
            try:
                sock.settimeout(1.0)
                while not stop_event.is_set():
                    try:
                        frame = read_ws_frame(sock)
                    except socket.timeout:
                        continue
                    if frame is None:
                        break
                    opcode, raw_payload = frame
                    if opcode == OPCODE_CLOSE:
                        send_ws_close(sock, send_lock)
                        break
                    if opcode == OPCODE_PING:
                        send_ws_pong(sock, raw_payload, send_lock)
                        continue
                    if opcode == OPCODE_TEXT:
                        try:
                            cmd = json.loads(raw_payload.decode("utf-8"))
                        except Exception:
                            cmd = {}
                        action = str(cmd.get("action") or "").strip().lower()
                        try:
                            if action == "start":
                                res = hub_service.start_live_screener(
                                    symbols=cmd.get("symbols") if isinstance(cmd.get("symbols"), list) else None,
                                    universe=str(cmd.get("universe", "CUSTOM")),
                                    exchange=str(cmd.get("exchange", "NSE")),
                                    timeframe=str(cmd.get("timeframe", "1day")),
                                    screen_id=cmd.get("screen_id"),
                                    preset=str(cmd.get("preset", "all_metrics")),
                                    params=cmd.get("params") if isinstance(cmd.get("params"), dict) else None,
                                    provider=cmd.get("provider"),
                                    backend=str(cmd.get("backend", "builtin")),
                                    poll_interval_sec=float(cmd.get("poll_interval_sec", 2.0) or 2.0),
                                    closed_bars_only=bool(cmd.get("closed_bars_only", True)),
                                )
                                send_ws_text(sock, json.dumps({"type": "live_screen:state", **res}), send_lock)
                            elif action == "stop":
                                res = hub_service.stop_live_screener()
                                send_ws_text(sock, json.dumps({"type": "live_screen:stopped", **res}), send_lock)
                            elif action == "status":
                                res = hub_service.get_live_screener_status()
                                send_ws_text(sock, json.dumps({"type": "live_screen:state", **res}), send_lock)
                        except Exception as exc:
                            send_ws_text(sock, json.dumps({"type": "error", "detail": str(exc)}), send_lock)
            except OSError:
                pass
            finally:
                stop_event.set()
                hub_service.unregister_live_screener_listener(listener_q)
            return


        if path == "/ws/deployments":
            if not perform_handshake(self):
                self._send_json(400, {"detail": "Expected WebSocket upgrade request."})
                return
            self.close_connection = True
            listener_q = hub_service.register_deployments_listener()
            send_lock = threading.Lock()
            stop_event = threading.Event()
            sock = self.connection

            def _dep_writer() -> None:
                try:
                    initial = hub_service.list_deployments()
                    send_ws_text(sock, json.dumps({"type": "deployments:state", **initial}), send_lock)
                    while not stop_event.is_set():
                        try:
                            ev = listener_q.get(timeout=1.0)
                            send_ws_text(sock, json.dumps(ev), send_lock)
                        except queue.Empty:
                            continue
                except OSError:
                    stop_event.set()

            threading.Thread(target=_dep_writer, daemon=True).start()
            try:
                sock.settimeout(1.0)
                while not stop_event.is_set():
                    try:
                        frame = read_ws_frame(sock)
                    except socket.timeout:
                        continue
                    if frame is None:
                        break
                    opcode, raw_payload = frame
                    if opcode == OPCODE_CLOSE:
                        send_ws_close(sock, send_lock)
                        break
                    if opcode == OPCODE_PING:
                        send_ws_pong(sock, raw_payload, send_lock)
                        continue
            except OSError:
                pass
            finally:
                stop_event.set()
                hub_service.unregister_deployments_listener(listener_q)
            return

        parts = path.strip("/").split("/")
        if path.startswith("/auth/") and path.endswith("/callback"):
            broker_id = parts[1] if len(parts) >= 3 else "upstox"
            error = query.get("error", [None])[0]
            status = query.get("status", [None])[0]
            code = query.get("code", [None])[0]
            request_token = query.get("request_token", [None])[0]
            auth_token = request_token or code
            if error or (status and status.lower() not in {"success", "ok"}):
                err_text = error or f"Broker returned status={status}"
                self._send_html(
                    400,
                    f"<!doctype html><html><body style='font-family:sans-serif;background:#0b1120;color:#f1f5f9;padding:2rem'>"
                    f"<h2>Authorization declined</h2><p style='color:#94a3b8'>{html.escape(err_text)}</p>"
                    f"<a href='/' style='color:#38bdf8'>Return to AlgoDesk</a></body></html>",
                )
                return
            if not auth_token:
                self._send_html(
                    400,
                    "<!doctype html><html><body style='font-family:sans-serif;background:#0b1120;color:#f1f5f9;padding:2rem'>"
                    "<h2>Missing authorization token</h2>"
                    "<a href='/' style='color:#38bdf8'>Return to AlgoDesk</a></body></html>",
                )
                return
            try:
                result = hub_service.complete_reconnect(broker_id=broker_id, code_or_url=auth_token)
                state = result.get("broker", {}).get("state", "UNKNOWN")
                js_broker = json.dumps(broker_id)
                self._send_html(
                    200,
                    f"<!doctype html><html><body style='font-family:sans-serif;background:#0b1120;color:#f1f5f9;padding:2rem'>"
                    f"<h2>{html.escape(broker_id.title())} connection updated: {html.escape(state)}</h2>"
                    f"<p style='color:#94a3b8'>Session token captured automatically and saved securely. Returning to AlgoDesk...</p>"
                    f"<a href='/' style='color:#38bdf8'>Return to AlgoDesk</a>"
                    f"<script>"
                    f"try {{ const targetOrigin = (window.location && window.location.origin && window.location.origin !== 'null') ? window.location.origin : 'http://127.0.0.1:8000'; if (window.opener) {{ window.opener.postMessage({{type: 'algodesk-oauth-captured', brokerId: {js_broker}}}, targetOrigin); }} }} catch (e) {{}}"
                    f"setTimeout(() => {{ if (window.opener) {{ window.close(); }} else {{ window.location.href = '/'; }} }}, 900);"
                    f"</script></body></html>",
                )
            except Exception as exc:
                self._send_html(
                    400,
                    f"<!doctype html><html><body style='font-family:sans-serif;background:#0b1120;color:#f1f5f9;padding:2rem'>"
                    f"<h2>Token exchange failed</h2><p style='color:#94a3b8'>{html.escape(str(exc))}</p>"
                    f"<a href='/' style='color:#38bdf8'>Return to AlgoDesk</a></body></html>",
                )
            return

        if path in {"/favicon.ico", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"}:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        asset = resolve_spa_asset(path)
        if asset is not None:
            raw_bytes, content_type, cache_control = asset
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw_bytes)))
            self.send_header("Cache-Control", cache_control)
            self.end_headers()
            self.wfile.write(raw_bytes)
            return

        # Client-side SPA route fallback (never hijack /api, /ws, /auth, or missing /assets)
        if (
            not path.startswith(("/api/", "/ws/", "/auth/", "/assets/"))
            and "." not in path.rsplit("/", 1)[-1]
        ):
            body_html = render_spa_html(path)
            if body_html is not None:
                self._send_html(200, body_html)
                return

        self._send_json(404, {"detail": "Not Found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if not self._enforce_auth("POST", path):
            return

        try:
            body = self._read_json_body()
        except json.JSONDecodeError:
            self._send_json(400, {"detail": "Invalid JSON body"})
            return

        client_ip = str(self.client_address[0] if self.client_address else "local")
        server_port = self.server.server_address[1] if getattr(self, "server", None) else None
        dispatched = dispatch_api_post(
            path,
            parse_qs(parsed.query),
            body,
            hub_service,
            client_ip=client_ip,
            server_port=server_port,
        )
        if dispatched is not None:
            status_code, payload = dispatched
            self._send_json(status_code, payload)
            return
        self._send_json(404, {"detail": "Not Found"})

    def do_PUT(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if not self._enforce_auth("PUT", parsed.path):
            return
        self._send_json(405, {"detail": "Method Not Allowed"})

    def do_PATCH(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if not self._enforce_auth("PATCH", parsed.path):
            return
        self._send_json(405, {"detail": "Method Not Allowed"})

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if not self._enforce_auth("DELETE", parsed.path):
            return
        dispatched = dispatch_api_delete(parsed.path, hub_service)
        if dispatched is not None:
            status_code, payload = dispatched
            self._send_json(status_code, payload)
            return
        self._send_json(404, {"detail": "Not Found"})


class _AlgoDeskHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def run_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    open_browser: bool = True,
    skip_spa_build: bool = False,
) -> None:
    setup_logging()
    env_skip = str(os.environ.get("ALGODESK_SKIP_SPA_BUILD", "")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if not skip_spa_build and not env_skip:
        ensure_spa_bundle(auto_build=True)
    url = f"http://{host}:{port}"
    logger.info("Starting AlgoDesk Broker & Data Hub at %s", url)

    try:
        import uvicorn  # type: ignore
        from web.app import app, request_shutdown, reset_shutdown

        class _GracefulUvicornServer(uvicorn.Server):
            def handle_exit(self, sig: int, frame: Any) -> None:
                request_shutdown()
                super().handle_exit(sig, frame)

        reset_shutdown()
        if open_browser:
            webbrowser.open(url)
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level="info",
            timeout_graceful_shutdown=2,
        )
        config.configure_logging()
        install_log_redaction("", "uvicorn", "uvicorn.access", "uvicorn.error")
        server = _GracefulUvicornServer(config)
        try:
            server.run()
        except KeyboardInterrupt:
            request_shutdown()
        return
    except ImportError:
        logger.info("FastAPI/Uvicorn not installed; running lightweight Python stdlib server.")

    server = _AlgoDeskHTTPServer((host, port), _StdlibBrokerHandler)
    threading.Thread(
        target=hub_service.start_background_services,
        name="algodesk-bg-startup",
        daemon=True,
    ).start()
    prev_sigterm = None
    if threading.current_thread() is threading.main_thread():
        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            threading.Thread(target=server.shutdown, daemon=True).start()

        try:
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
        except Exception:
            prev_sigterm = None
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except Exception:
                pass
        hub_service.stop_background_services()
        server.server_close()


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Run AlgoDesk local Python Broker Hub")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Listen port (default 8000)")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser")
    parser.add_argument(
        "--skip-spa-build",
        action="store_true",
        help="Skip automatic frontend SPA rebuild (used when Node/Vite serves the frontend)",
    )
    args = parser.parse_args(argv)
    run_server(
        host=args.host,
        port=args.port,
        open_browser=not args.no_browser,
        skip_spa_build=bool(args.skip_spa_build),
    )


if __name__ == "__main__":
    main(sys.argv[1:])
