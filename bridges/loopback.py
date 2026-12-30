"""Authenticated loopback transport. The desk owns permission checks and scheduling."""
import json
import os
import secrets
import tempfile
import threading

from shengsheng.body import canonical
from .desk_protocol import RelationshipError as DeskError, require
from shengsheng.rules import RuleError

LIMIT = 1024 * 1024


def listen(desk, port):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from metrics.pulse import ROOT, pulse_payload
    token = secrets.token_hex(32)
    stopped = threading.Event()
    connections = set()

    class DeskServer(ThreadingHTTPServer):
        request_queue_size = 32

        def verify_request(self, request, client_address):
            # The accept loop is the sole producer. Workers only discard sockets.
            if len(connections) >= 16:
                return False
            connections.add(request)
            return True

        def close_request(self, request):
            connections.discard(request)
            super().close_request(request)

        def server_close(self):
            if hasattr(self, "desk"):
                stopped.set()
                desk.stop()
            super().server_close()

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, fmt, *args):
            pass

        def reply(self, status, payload, stream=False):
            if stream:
                events = (dict(type="content_delta", delta=payload["content"]), dict(type="done", payload=payload))
                data = b"".join(b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n" for event in events)
            else:
                data = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8" if stream else "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if stream:
                # Both frames are already final. Incremental producers must omit this hint.
                self.send_header("X-Shengsheng-Delivery", "complete-v1")
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            try:
                auth = self.headers.get("Authorization", "").encode()
                require(secrets.compare_digest(auth, f"Bearer {token}".encode()), 403, "UNAUTHORIZED")
                require(self.path == "/environment/desk", 404, "NOT_FOUND")
                length = int(self.headers.get("Content-Length") or 0)
                require(0 < length <= LIMIT)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if body.get("op") == "work_note":
                    from .work_notes import work_note
                    payload = work_note(desk, body)
                else:
                    payload = desk.dispatch(body)
                op = body["op"]
                self.reply(200, pulse_payload(ROOT) if op == "pulse" else payload, stream=op == "turn")
            except DeskError as exc:
                self.reply(exc.status, {"error": exc.code})
            except (RuleError, ValueError, KeyError, TypeError):
                self.reply(400, {"error": "INVALID_REQUEST"})

    server = DeskServer(("127.0.0.1", port), Handler)
    server.desk, server.token, server.stopped = desk, token, stopped

    def schedule():
        while not stopped.wait(1):
            desk.schedule(stopped)

    threading.Thread(target=schedule, daemon=True).start()
    return server


def write_link(path, port, token):
    """Freestyle only accepts a 0600 regular file owned by the same user."""
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(path)), delete=False) as tmp:
        tmp.write(canonical({"port": port, "environment": "freestyle", "capabilities": ["desk"], "token": token}))
    os.replace(tmp.name, path)
