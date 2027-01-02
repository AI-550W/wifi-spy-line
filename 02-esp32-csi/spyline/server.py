"""本地 HTTP 服务：提供仪表盘页面与状态接口。"""
from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .core import Engine
from .notify import NOTIFY_PATH, normalize_webhook, save_webhook

_HTML_PATH = os.path.join(os.path.dirname(__file__), "dashboard.html")
_ALERT_PATH = os.path.join(os.path.dirname(__file__), "assets", "alert.mp3")  # 警报音（用户提供）


def make_handler(engine: Engine, runner=None, backend_name: str = "", notifier=None,
                 notify_path: str = NOTIFY_PATH):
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
                snap["webhook"] = bool(notifier and notifier.enabled)
                snap["webhook_error"] = (getattr(notifier, "last_error", None)
                                         if notifier and notifier.enabled else None)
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
                    backend = getattr(runner, "backend", None)
                    if backend is not None and hasattr(backend, "packet_count"):
                        snap["udp"] = {
                            "packets": backend.packet_count,
                            "fps": backend.recent_fps() if hasattr(backend, "recent_fps") else None,
                            "probes_sent": getattr(backend, "probes_sent", 0),
                            "probe_hz": getattr(backend, "probe_hz", 0),
                            "peer": getattr(backend, "_peer_ip", None),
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
            if path == "/api/notify":
                self._handle_notify()
                return
            self._send(404, b"not found", "text/plain; charset=utf-8")

        def _handle_notify(self) -> None:
            """页面「微信推送」开关：{key: "SCT…" 或完整地址} 开启；{key: "", enabled: false} 关闭。

            SendKey 只写本机 .notify.json（不入仓库），响应里不回显。
            """
            def reply(code: int, ok: bool, error: str | None = None, enabled: bool | None = None) -> None:
                d: dict = {"ok": ok}
                if error is not None:
                    d["error"] = error
                if enabled is not None:
                    d["enabled"] = enabled
                self._send(code, json.dumps(d, ensure_ascii=False).encode("utf-8"),
                           "application/json; charset=utf-8")

            if notifier is None:
                reply(400, False, "当前进程未启用通知组件")
                return
            try:
                n = int(self.headers.get("Content-Length", "0") or "0")
                if n <= 0 or n > 4096:
                    raise ValueError("请求内容为空或过长")
                data = json.loads(self.rfile.read(n).decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("请求格式不对")
                raw = str(data.get("key") or "").strip()
                enabled = data.get("enabled", True)
                url = None if (enabled is False or raw == "") else normalize_webhook(raw)
                with notifier._lock:
                    notifier.url = url
                    notifier.last_error = None
                    notifier._last = 0.0
                try:
                    save_webhook(url, notify_path)
                except OSError as e:
                    reply(500, False, f"设置未保存（本机写入失败：{e}）", url is not None)
                    return
                reply(200, True, enabled=url is not None)
            except ValueError as e:
                reply(400, False, str(e))
            except Exception as e:  # noqa: BLE001
                reply(500, False, f"保存失败：{e}")

        def log_message(self, fmt, *args):  # noqa: A003
            pass

    return Handler


class DashboardServer:
    def __init__(self, engine: Engine, host: str = "127.0.0.1", port: int = 8731, runner=None,
                 backend_name: str = "", notifier=None, notify_path: str = NOTIFY_PATH):
        self.engine = engine
        self.host = host
        self.port = port
        self.runner = runner
        self.backend_name = backend_name
        self.notifier = notifier
        self.notify_path = notify_path
        self.httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self.httpd = ThreadingHTTPServer(
            (self.host, self.port),
            make_handler(self.engine, self.runner, self.backend_name, self.notifier, self.notify_path),
        )
        self.httpd.daemon_threads = True
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="wifi-sense-http", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
