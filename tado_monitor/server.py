"""Local web server: dashboard page plus a small JSON API."""

from __future__ import annotations

import csv
import io
import json
import logging
import time
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .auth import AuthError, TadoAuth
from .collector import Collector
from .config import Config
from .dashboard import DEFAULT_RANGE, RANGES, build_dashboard
from .storage import Storage

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/static/style.css": ("style.css", "text/css; charset=utf-8"),
}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class App:
    """Everything the request handler needs. `collector` is None in demo mode."""

    def __init__(self, cfg: Config, storage: Storage, auth: TadoAuth | None, collector: Collector | None):
        self.cfg = cfg
        self.storage = storage
        self.auth = auth
        self.collector = collector

    def status(self) -> dict:
        now = time.time()
        rate = self.storage.get_meta("rate_limit") or {}
        limit = rate.get("limit") or self.cfg.daily_request_limit
        if self.collector:
            remaining = self.collector.remaining_requests(now)
            limit = self.collector.daily_limit()
            history = self.collector.history_progress(now)
            collector = {
                "last_live_at": _ms(self.storage.get_meta("last_live_at")),
                "last_error": self.collector.last_error,
                "last_error_at": _ms(self.collector.last_error_at),
                "blocked_until": _ms(self.collector.blocked_until) if self.collector.blocked_until > now else None,
            }
        else:
            remaining, history = rate.get("remaining"), {"enabled": False, "done": 0, "total": 0}
            collector = {"last_live_at": _ms(self.storage.get_meta("last_live_at"))}
        return {
            "auth": self.auth.status() if self.auth else {"state": "demo"},
            "home": self.storage.get_meta("home"),
            "collector": collector,
            "quota": {"remaining": remaining, "limit": limit},
            "history": history,
            "poll_interval_minutes": self.cfg.poll_interval_minutes,
            "thresholds": {
                "dry": self.cfg.humidity_dry,
                "elevated": self.cfg.humidity_elevated,
                "high": self.cfg.humidity_high,
            },
        }


def _ms(seconds: float | None) -> int | None:
    return int(seconds * 1000) if seconds else None


def make_handler(app: App) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "TadoMonitor/0.1"

        def do_GET(self) -> None:
            if not self._host_allowed():
                return
            url = urlparse(self.path)
            query = parse_qs(url.query)
            range_key = query.get("range", [DEFAULT_RANGE])[0]
            if url.path in STATIC_FILES:
                self._static(*STATIC_FILES[url.path])
            elif url.path == "/api/status":
                self._json(app.status())
            elif url.path == "/api/dashboard":
                self._json(build_dashboard(app.storage, app.cfg, range_key))
            elif url.path == "/api/export.csv":
                self._csv(range_key)
            else:
                self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            if not self._host_allowed():
                return
            if urlparse(self.path).path != "/api/auth/start":
                self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
                return
            if app.auth is None:
                self._json({"error": "login is not available in demo mode"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                self._json(app.auth.start_login())
            except (AuthError, OSError) as exc:
                logger.warning("Could not start login: %s", exc)
                self._json({"error": str(exc)}, HTTPStatus.BAD_GATEWAY)

        def _host_allowed(self) -> bool:
            # DNS-rebinding guard: when bound to loopback, only accept loopback Host headers.
            if app.cfg.host not in LOOPBACK_HOSTS:
                return True
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
            if host in LOOPBACK_HOSTS:
                return True
            self._json({"error": "forbidden host"}, HTTPStatus.FORBIDDEN)
            return False

        def _static(self, name: str, content_type: str) -> None:
            self._send(HTTPStatus.OK, (STATIC_DIR / name).read_bytes(), content_type)

        def _json(self, payload, status: HTTPStatus = HTTPStatus.OK) -> None:
            self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

        def _csv(self, range_key: str) -> None:
            end = int(time.time()) + 1
            start = end - RANGES.get(range_key, RANGES[DEFAULT_RANGE])
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            writer.writerow(["timestamp", "room", "temperature_c", "humidity_pct", "source"])
            for row in app.storage.raw_readings(start, end):
                writer.writerow([
                    datetime.fromtimestamp(row["ts"]).isoformat(timespec="minutes"),
                    row["zone"] or row["zone_id"],
                    row["temperature"],
                    row["humidity"],
                    row["source"],
                ])
            self._send(
                HTTPStatus.OK,
                buffer.getvalue().encode("utf-8"),
                "text/csv; charset=utf-8",
                {"Content-Disposition": f'attachment; filename="tado-climate-{range_key}.csv"'},
            )

        def _send(self, status: HTTPStatus, body: bytes, content_type: str, extra: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args) -> None:
            logger.debug("%s - %s", self.address_string(), fmt % args)

    return Handler


def serve(app: App) -> None:
    server = ThreadingHTTPServer((app.cfg.host, app.cfg.port), make_handler(app))
    host = "localhost" if app.cfg.host in LOOPBACK_HOSTS else app.cfg.host
    logger.info("Dashboard: http://%s:%d/", host, app.cfg.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Stopping")
    finally:
        server.server_close()
