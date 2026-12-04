"""HTTP JSON API over service.Service. Standard library only."""

import json
import os
import re
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from service import ApiError, Service


class Handler(BaseHTTPRequestHandler):
    server_version = "booking/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # -- plumbing

    def _send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 64 * 1024:
            raise ApiError(413, "body too large")
        if length == 0:
            return {}
        try:
            body = json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ApiError(400, "body must be JSON")
        if not isinstance(body, dict):
            raise ApiError(400, "body must be a JSON object")
        return body

    def _user(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            raise ApiError(401, "not signed in")
        return self.server.service.user_for_token(auth[7:].strip())

    def _dispatch(self, method):
        try:
            path = urlparse(self.path).path.rstrip("/") or "/"
            status, body = self._route(method, path)
            self._send(status, body)
        except ApiError as e:
            self._send(e.status, {"error": e.message})
        except Exception:
            traceback.print_exc()
            self._send(500, {"error": "internal error"})

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    # -- routes

    def _route(self, method, path):
        s = self.server.service

        if method == "POST" and path == "/signup":
            b = self._json_body()
            return 201, s.signup(b.get("email"), b.get("password"))

        if method == "POST" and path == "/login":
            b = self._json_body()
            return 200, {"token": s.login(b.get("email"), b.get("password"))}

        uid = self._user()

        if path == "/events":
            if method == "GET":
                return 200, {"events": s.list_events()}
            if method == "POST":
                b = self._json_body()
                return 201, s.create_event(uid, b.get("name"), b.get("capacity"))

        if method == "GET" and path == "/me":
            return 200, s.my_activity(uid)

        m = re.fullmatch(r"/events/(\d+)", path)
        if m and method == "GET":
            return 200, s.get_event(int(m.group(1)))

        m = re.fullmatch(r"/events/(\d+)/holds", path)
        if m and method == "POST":
            b = self._json_body()
            return 201, s.hold(uid, int(m.group(1)), b.get("seats"))

        m = re.fullmatch(r"/holds/(\d+)/confirm", path)
        if m and method == "POST":
            key = self.headers.get("Idempotency-Key")
            return 200, s.confirm(uid, int(m.group(1)), key)

        m = re.fullmatch(r"/holds/(\d+)/cancel", path)
        if m and method == "POST":
            return 200, s.cancel_hold(uid, int(m.group(1)))

        m = re.fullmatch(r"/bookings/(\d+)/cancel", path)
        if m and method == "POST":
            return 200, s.cancel_booking(uid, int(m.group(1)))

        raise ApiError(404, "no such route")


def make_server(service, host="127.0.0.1", port=0):
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.service = service
    return srv


def main():
    db_path = os.environ.get("DB_PATH", "booking.db")
    port = int(os.environ.get("PORT", "8000"))
    service = Service(db_path)

    def sweeper():
        while True:
            time.sleep(5)
            try:
                service.sweep_expired()
            except Exception:
                traceback.print_exc()

    threading.Thread(target=sweeper, daemon=True).start()
    srv = make_server(service, host="0.0.0.0", port=port)
    print(f"listening on :{port}, db={db_path}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
