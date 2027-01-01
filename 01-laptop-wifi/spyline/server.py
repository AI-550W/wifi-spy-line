"""本地 HTTP 服务：提供仪表盘页面与状态接口。"""
from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .core import Engine

_HTML_PATH = os.path.join(os.path.dirname(__file__), "dashboard.html")
_ALERT_PATH = os.path.join(os.path.dirname(__file__), "assets", "alert.mp3")  # 警报音（用户提供）


def make_handler(engine: Engine, runner=None, backend_name: str = ""):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _send_alert(self) -> None:
            """提供警报音文件，支持单段 Range（<audio> 拖动/循环更稳）。"""
            try:
                with open(_ALERT_PATH, "rb") as f:
                    data = f.read()
            except OSError:
                self._send(404, b"alert.mp3 missing", "text/plain; charset=utf-8")
                return
            size = len(data)
            start, end, partial = 0, size - 1, False
            rng = self.headers.get("Range", "")
            if rng.startswith("bytes=") and "-" in rng:
                a, _, b = rng[6:].split(",", 1)[0].partition("-")
                try:
                    if a == "":
                        start = max(0, size - int(b))
                    else:
                        start = int(a)
                        if b:
                            end = min(size - 1, int(b))
                    partial = 0 <= start <= end < size
                except ValueError:
                    partial = False
            if not partial:
                start, end = 0, size - 1
            body = data[start:end + 1]
            try:
                self.send_response(206 if partial else 200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Accept-Ranges", "bytes")
                if partial:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):  # noqa: N802
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                try:
                    with open(_HTML_PATH, "rb") as f:
                        self._send(200, f.read(), "text/html; charset=utf-8")
                except OSError:
                    self._send(500, b"dashboard.html missing", "text/plain; charset=utf-8")
                return
            if path in ("/assets/alert.mp3", "/alert.mp3"):
                self._send_alert()
                return
            if path == "/api/state":
                snap = engine.snapshot()
                snap["aps"] = None
                snap["scan_at"] = None
                if runner is not None:
                    snap["aps"] = list(runner.scan_aps) if runner.scan_supported else None
                    snap["scan_at"] = runner.scan_at
                    snap["runner"] = {
                        "backend": backend_name,
                        "error": runner.last_error,
                        "last_sample_at": runner.last_sample_at,
                        "no_link_since": runner.no_link_since,
                        "stale_seconds": runner.stale_seconds,
                    }
                body = json.dumps(snap, ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
                return
            self._send(404, b"not found", "text/plain; charset=utf-8")

        def do_POST(self):  # noqa: N802
            path = urlparse(self.path).path
            if path == "/api/recalibrate":
                engine.start_calibration()
                self._send(200, b'{"ok":true}', "application/json")
                return
            self._send(404, b"not found", "text/plain; charset=utf-8")

        def log_message(self, fmt, *args):  # noqa: A003
            pass

    return Handler


class DashboardServer:
    def __init__(self, engine: Engine, host: str = "127.0.0.1", port: int = 8731, runner=None,
                 backend_name: str = ""):
        self.engine = engine
        self.host = host
        self.port = port
        self.runner = runner
        self.backend_name = backend_name
        self.httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self.httpd = ThreadingHTTPServer(
            (self.host, self.port),
            make_handler(self.engine, self.runner, self.backend_name),
        )
        self.httpd.daemon_threads = True
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="wifi-sense-http", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
