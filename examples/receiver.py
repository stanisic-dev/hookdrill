"""An application that receives webhooks from Hookdrill and does everything right. Copy what you need.

Only the standard library. It checks the signature, does the work once per event although events can arrive more than
once, and does not let an old event overwrite a newer one. `make example` runs it next to Hookdrill; without Docker:

    HOOKDRILL_SECRET=whsec_... python3 examples/receiver.py

HOOKDRILL_SECRET is the secret of the destination, shown by `make connect`. Without it every request is refused.
"""

import base64
import hashlib
import hmac
import json
import os
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

SECRET = os.environ.get("HOOKDRILL_SECRET", "")
DATABASE = os.environ.get("DATABASE", "example.db")
MAX_BODY = 1024 * 1024  # Hookdrill sends at most this much


def signature_is_right(headers, body: bytes) -> bool:
    """The Standard Webhooks format. In a real project use a library, see standardwebhooks.com."""
    msg_id, timestamp = headers.get("webhook-id", ""), headers.get("webhook-timestamp", "")
    if not SECRET or not timestamp.isdigit() or abs(time.time() - int(timestamp)) > 300:
        return False  # older than 5 minutes: somebody may be repeating a recorded request
    key = base64.b64decode(SECRET.removeprefix("whsec_"))
    mac = hmac.new(key, f"{msg_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    expected = "v1," + base64.b64encode(mac).decode()
    return any(
        [hmac.compare_digest(expected.encode(), s.encode()) for s in headers.get("webhook-signature", "").split()]
    )


def database() -> sqlite3.Connection:
    db = sqlite3.connect(DATABASE, timeout=10, isolation_level=None)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE IF NOT EXISTS done (webhook_id TEXT PRIMARY KEY, times INT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, version INT NOT NULL)")
    return db


def handle(webhook_id: str, event: dict) -> str:
    db = database()
    try:
        # One transaction for "I have seen this id" and for the work. Either both are saved or neither: a crash in
        # between cannot leave an event that is marked as done but was not done.
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute("INSERT INTO done VALUES (?, 1)", (webhook_id,))
        except sqlite3.IntegrityError:
            db.execute("ROLLBACK")
            return "duplicate"
        # ---- your work starts here ----
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if isinstance(data.get("object_id"), str) and isinstance(data.get("version"), int):
            db.execute(
                "INSERT INTO orders VALUES (?, ?) ON CONFLICT (id) DO UPDATE SET version = excluded.version "
                "WHERE excluded.version > orders.version",  # events can arrive in the wrong order
                (data["object_id"], data["version"]),
            )
        # ---- and ends here. Something slow (an email, a call to another service)? Only write it down here, and let
        # another process do it after you have answered. ----
        db.execute("COMMIT")
        return "done"
    finally:
        db.close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 10  # a sender that stops in the middle of a request does not block this thread for longer

    def do_POST(self) -> None:
        length = self.headers.get("content-length", "")
        if not length.isdigit() or int(length) > MAX_BODY:
            self.close_connection = True  # the body was not read
            return self.answer(413, {"error": "body is too large or has no length"})
        body = self.rfile.read(int(length))
        if len(body) < int(length):
            self.close_connection = True  # the sender left in the middle; it will come back with the whole event
            return None
        if urlsplit(self.path).path != "/webhooks":
            return self.answer(404, {"error": "webhooks go to /webhooks"})
        if not signature_is_right(self.headers, body):
            return self.answer(401, {"error": "wrong signature"})
        try:
            event = json.loads(body)
            event = event if isinstance(event, dict) else {}
        except ValueError:
            return self.answer(400, {"error": "not JSON"})
        result = handle(self.headers["webhook-id"], event)
        source = self.headers.get("hookdrill-source", "-")
        print(
            f"{self.headers['webhook-id']} {source} {event.get('type', '-')}: {result}",
            flush=True,
        )
        return self.answer(200, {"result": result})

    def do_GET(self) -> None:
        """For the receiver check of Hookdrill: how often was the work of each event done? Not for production."""
        url = urlsplit(self.path)
        if url.path != "/webhook-effects":
            return self.answer(404, {"error": "not found"})
        prefix = parse_qs(url.query).get("prefix", [""])[0]
        db = database()
        try:
            done = db.execute(
                "SELECT webhook_id, times FROM done WHERE substr(webhook_id, 1, ?) = ?", (len(prefix), prefix)
            )
            effects = dict(done.fetchall())
            latest = db.execute("SELECT id, version FROM orders WHERE substr(id, 1, ?) = ?", (len(prefix), prefix))
            return self.answer(200, {"effects": effects, "latest": dict(latest.fetchall())})
        finally:
            db.close()

    def answer(self, status: int, content: dict) -> None:
        raw = json.dumps(content).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args) -> None:
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256  # the default of 5 refuses connections in a burst


if __name__ == "__main__":
    host, port = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "3000"))
    if not SECRET:
        print("HOOKDRILL_SECRET is not set: every webhook will be refused with 401", flush=True)
    print(f"listening on http://{host}:{port}/webhooks", flush=True)
    Server((host, port), Handler).serve_forever()
