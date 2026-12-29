"""Metrics and health for processes without a web server (worker, relay, consumers), all on one port.

    /metrics   for Prometheus
    /healthz   is the event loop still turning? No: restart me.
    /readyz    did I finish starting? No: do not continue the rollout yet.

The server runs in its own thread, so it would happily answer "fine" while the event loop hangs. Therefore the loop
leaves a time stamp every second, and /healthz looks at its age. It does NOT look at Postgres, Redis or the bus:
when Postgres is down, restarting every worker again and again does not bring it back."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import AsyncIterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from prometheus_client import CONTENT_TYPE_LATEST, generate_latest


class Health:
    def __init__(self, port: int, hung_after_s: float = 30, host: str = "0.0.0.0") -> None:  # noqa: S104
        self.hung_after_s, self.ready, self.beat = hung_after_s, False, time.monotonic()
        self.server = ThreadingHTTPServer((host, port), self._handler())
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]

    def answer(self, path: str) -> tuple[int, bytes, str]:
        if path == "/healthz":
            age = time.monotonic() - self.beat
            return (200 if age < self.hung_after_s else 503), f"last beat {age:.0f} s ago\n".encode(), "text/plain"
        if path == "/readyz":
            return (200, b"ready\n", "text/plain") if self.ready else (503, b"starting\n", "text/plain")
        return 200, generate_latest(), CONTENT_TYPE_LATEST

    def _handler(health) -> type[BaseHTTPRequestHandler]:  # noqa: N805 - `self` belongs to the inner class
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the name is given by http.server
                status, body, kind = health.answer(self.path.partition("?")[0])
                self.send_response(status)
                self.send_header("content-type", kind)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_: object) -> None:
                """One line per probe and scrape would bury everything else."""

        return Handler

    async def _pulse(self) -> None:
        while True:
            self.beat = time.monotonic()
            await asyncio.sleep(1)

    @contextlib.asynccontextmanager
    async def serve(self, ready: bool = True) -> AsyncIterator[None]:
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        pulse = asyncio.create_task(self._pulse())
        self.ready = ready
        try:
            yield
        finally:
            pulse.cancel()
            await asyncio.to_thread(self.server.shutdown)
            self.server.server_close()
