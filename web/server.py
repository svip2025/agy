"""Zero-dependency HTTP + SSE server for the read-only agy dashboard."""
from __future__ import annotations

import base64
import hmac
import json
import mimetypes
import os
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from bot.paths import CONFIG_DIR, DATA_DIR, DOCS_DIR, RUNTIME_DIR
from web import data as D

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
CSP_POLICY = (
    "default-src 'self'; "
    "img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; "
    "connect-src 'self'; "
    "font-src 'self' data:; "
    "manifest-src 'self'; "
    "frame-ancestors 'none'"
)


class DashboardServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    MAX_SSE_CLIENTS = 16

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        runtime_dir: str = RUNTIME_DIR,
        config_dir: str = CONFIG_DIR,
        data_dir: str = DATA_DIR,
        docs_dir: str = DOCS_DIR,
        static_dir: str = STATIC_DIR,
        hide_backtests: bool | None = None,
        auth_token: str | None = None,
    ) -> None:
        self.runtime_dir = runtime_dir
        self.config_dir = config_dir
        self.data_dir = data_dir
        self.docs_dir = docs_dir
        self.static_dir = static_dir
        self.hide_backtests = hide_backtests
        resolved_tok = os.environ.get("WEB_AUTH_TOKEN", "") if auth_token is None else auth_token
        self.auth_token = resolved_tok.strip()
        self.stop_event = threading.Event()
        self.sse_sem = threading.BoundedSemaphore(self.MAX_SSE_CLIENTS)
        super().__init__(server_address, DashboardHandler)

    def shutdown(self) -> None:
        self.stop_event.set()
        super().shutdown()

    def server_close(self) -> None:
        self.stop_event.set()
        super().server_close()


class DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress noisy per-request stdout spam unless DEBUG env is set
        if os.environ.get("WEB_DEBUG"):
            super().log_message(format, *args)

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP_POLICY)
        self.send_header("Cache-Control", "no-store")

    def _check_authorized(self) -> bool:
        expected = getattr(self.server, "auth_token", "")
        if not expected:
            return True
        hdr = (self.headers.get("Authorization") or "").strip()
        candidate = ""
        if hdr.lower().startswith("bearer "):
            candidate = hdr[7:].strip()
        elif hdr.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(hdr[6:].strip()).decode("utf-8", errors="strict")
                if ":" in decoded:
                    _, candidate = decoded.split(":", 1)
                else:
                    candidate = decoded
            except Exception:
                candidate = ""
        if candidate and hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8")):
            return True
        body = json.dumps({"error": "Unauthorized"}, ensure_ascii=False).encode("utf-8")
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header('WWW-Authenticate', 'Basic realm="AGY Monitor"')
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)
        return False

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, body: bytes, content_type: str, status: int = HTTPStatus.OK, cache: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP_POLICY)
        self.send_header("Cache-Control", "public, max-age=60" if cache else "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _reject_mutation(self) -> None:
        self._send_json(
            {"error": "Read-only dashboard: write methods are disabled."},
            status=HTTPStatus.METHOD_NOT_ALLOWED,
        )

    def do_POST(self) -> None:
        self._reject_mutation()

    def do_PUT(self) -> None:
        self._reject_mutation()

    def do_PATCH(self) -> None:
        self._reject_mutation()

    def do_DELETE(self) -> None:
        self._reject_mutation()

    def do_GET(self) -> None:
        if not self._check_authorized():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

        if path == "/api/health":
            self._send_json({"ok": True, "mode": "read-only"})
            return

        if path == "/api/status":
            self._send_json(
                D.get_system_status(
                    runtime_dir=self.server.runtime_dir,
                    config_dir=self.server.config_dir,
                    data_dir=self.server.data_dir,
                    hide_backtests=self.server.hide_backtests,
                )
            )
            return

        if path == "/api/live":
            self._send_json(D.get_live_data(runtime_dir=self.server.runtime_dir))
            return

        if path == "/api/live/equity":
            inst_id = (qs.get("instance") or ["all"])[0]
            range_key = (qs.get("range") or ["all"])[0]
            max_points = max(40, min(1500, self._int_param(qs, "max_points", 500)))
            self._send_json(
                D.get_live_equity_series(
                    runtime_dir=self.server.runtime_dir,
                    instance_id=inst_id,
                    range_key=range_key,
                    max_points=max_points,
                )
            )
            return

        if path == "/api/h3":
            self._send_json(D.get_h3_live_data(runtime_dir=self.server.runtime_dir))
            return

        if path == "/api/h3/equity":
            inst_id = (qs.get("instance") or ["all"])[0]
            range_key = (qs.get("range") or ["all"])[0]
            max_points = max(40, min(1500, self._int_param(qs, "max_points", 500)))
            self._send_json(
                D.get_h3_equity_series(
                    runtime_dir=self.server.runtime_dir,
                    instance_id=inst_id,
                    range_key=range_key,
                    max_points=max_points,
                )
            )
            return

        if path == "/api/logs":
            self._send_json({"files": D.list_log_files(runtime_dir=self.server.runtime_dir)})
            return

        if path == "/api/logs/tail":
            filename = (qs.get("file") or [""])[0]
            lines = self._int_param(qs, "lines", 250)
            query = (qs.get("q") or [""])[0]
            level = (qs.get("level") or ["all"])[0]
            regex = (qs.get("regex") or ["0"])[0] in ("1", "true", "yes")
            res = D.tail_log_file(
                filename,
                runtime_dir=self.server.runtime_dir,
                lines=lines,
                query=query,
                level=level,
                regex=regex,
            )
            status = HTTPStatus.NOT_FOUND if res.get("error") == "Log file not found" else HTTPStatus.OK
            self._send_json(res, status=status)
            return

        if path == "/api/logs/stream":
            filename = (qs.get("file") or [""])[0]
            self._handle_log_stream(filename)
            return

        if path == "/api/backtests":
            runs = D.list_backtests(data_dir=self.server.data_dir)
            self._send_json({"runs": runs, "count": len(runs)})
            return

        if path.startswith("/api/backtests/"):
            run_id = urllib.parse.unquote(path[len("/api/backtests/") :]).strip("/")
            book = (qs.get("book") or ["combined"])[0]
            max_points = max(50, min(2000, self._int_param(qs, "max_points", D.MAX_EQUITY_POINTS)))
            include_events = (qs.get("events") or ["0"])[0] in ("1", "true", "yes")
            detail = D.get_backtest_detail(
                run_id,
                book=book,
                max_points=max_points,
                include_events=include_events,
                data_dir=self.server.data_dir,
            )
            if detail is None:
                self._send_json({"error": "Backtest run not found", "id": run_id}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_json(detail)
            return

        if path == "/api/klines":
            symbol = (qs.get("symbol") or [""])[0]
            interval = (qs.get("interval") or ["1h"])[0]
            start_ms = self._opt_int_param(qs, "start_ms")
            end_ms = self._opt_int_param(qs, "end_ms")
            pad_bars = max(5, min(200, self._int_param(qs, "pad_bars", 36)))
            res = D.get_klines_slice(
                symbol,
                interval=interval,
                start_ms=start_ms,
                end_ms=end_ms,
                pad_bars=pad_bars,
                data_dir=self.server.data_dir,
            )
            status = HTTPStatus.NOT_FOUND if res.get("error") else HTTPStatus.OK
            self._send_json(res, status=status)
            return

        if path == "/api/docs":
            self._send_json({"rules": D.list_rules_docs(docs_dir=self.server.docs_dir)})
            return

        if path.startswith("/api/"):
            self._send_json({"error": "Unknown API endpoint"}, status=HTTPStatus.NOT_FOUND)
            return

        self._serve_static(path)

    def _int_param(self, qs: dict[str, list[str]], key: str, default: int) -> int:
        raw = (qs.get(key) or [""])[0]
        try:
            return int(raw)
        except (TypeError, ValueError):
            return default

    def _opt_int_param(self, qs: dict[str, list[str]], key: str) -> int | None:
        raw = (qs.get(key) or [""])[0]
        if not raw:
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def _handle_log_stream(self, filename: str) -> None:
        log_path = D.resolve_log_path(filename, runtime_dir=self.server.runtime_dir)
        if log_path is None:
            self._send_json({"error": "Log file not found", "file": filename}, status=HTTPStatus.NOT_FOUND)
            return

        if not self.server.sse_sem.acquire(blocking=False):
            self._send_json({"error": "Too many concurrent log stream connections"}, status=HTTPStatus.SERVICE_UNAVAILABLE)
            return

        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self._send_security_headers()
            self.end_headers()

            def emit(event: str, payload: dict[str, Any]) -> bool:
                msg = f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
                try:
                    self.wfile.write(msg)
                    self.wfile.flush()
                    return True
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return False

            try:
                st = os.stat(log_path)
                pos = st.st_size
                ino = st.st_ino
            except OSError:
                return

            if not emit("connected", {"file": filename, "size": pos}):
                return

            last_ping = time.monotonic()
            while not self.server.stop_event.wait(0.5):
                try:
                    st = os.stat(log_path)
                except OSError:
                    if not emit("heartbeat", {"ts": time.time()}):
                        return
                    continue

                # Handle rotation or truncation
                if st.st_ino != ino or st.st_size < pos:
                    ino = st.st_ino
                    pos = 0
                    if not emit("rotated", {"file": filename}):
                        return

                if st.st_size > pos:
                    try:
                        with open(log_path, "rb") as f:
                            f.seek(pos)
                            chunk = f.read(min(256 * 1024, st.st_size - pos))
                            pos = f.tell()
                    except OSError:
                        continue
                    for line in chunk.decode("utf-8", errors="replace").splitlines():
                        if not emit("line", {"level": D.classify_log_line(line), "text": line}):
                            return
                    last_ping = time.monotonic()
                elif time.monotonic() - last_ping >= 15.0:
                    if not emit("heartbeat", {"ts": time.time()}):
                        return
                    last_ping = time.monotonic()
        finally:
            self.server.sse_sem.release()

    def _serve_static(self, req_path: str) -> None:
        rel = req_path.lstrip("/") or "index.html"
        root = os.path.realpath(self.server.static_dir)
        target = os.path.realpath(os.path.join(root, rel))
        try:
            if os.path.commonpath([root, target]) != root:
                self._send_json({"error": "Forbidden"}, status=HTTPStatus.FORBIDDEN)
                return
        except ValueError:
            self._send_json({"error": "Forbidden"}, status=HTTPStatus.FORBIDDEN)
            return

        if not os.path.isfile(target):
            # SPA fallback for non-asset routes
            if "." not in os.path.basename(rel):
                target = os.path.join(root, "index.html")
            else:
                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
                return

        ctype, _ = mimetypes.guess_type(target)
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype = f"{ctype}; charset=utf-8"

        try:
            with open(target, "rb") as f:
                body = f.read()
        except OSError:
            self._send_json({"error": "Failed to read asset"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        self._send_bytes(body, ctype, cache=False)


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    runtime_dir: str = RUNTIME_DIR,
    config_dir: str = CONFIG_DIR,
    data_dir: str = DATA_DIR,
    docs_dir: str = DOCS_DIR,
    hide_backtests: bool | None = None,
    auth_token: str | None = None,
) -> DashboardServer:
    return DashboardServer(
        (host, port),
        runtime_dir=runtime_dir,
        config_dir=config_dir,
        data_dir=data_dir,
        docs_dir=docs_dir,
        hide_backtests=hide_backtests,
        auth_token=auth_token,
    )
