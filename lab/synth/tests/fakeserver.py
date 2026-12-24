"""A scripted HTTP server on loopback, in a thread, for the HTTP client tests (no sandbox)."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Scripted:
    """Answers each request with the next scripted action for its (method, path), or with the
    `default` action. An action is one of:
    ("json", status, body) | ("raw", status, bytes) | ("drop",) | ("sleep", seconds, action) |
    ("redirect", location) | ("truncate", status, bytes): headers promising more body than is
    sent, then the connection closes."""

    def __init__(self):
        self.script: dict[tuple[str, str], list[tuple]] = {}
        self.default: tuple = ("json", 200, {"ok": True})
        self.requests: list[dict] = []
        self.lock = threading.Lock()

    def on(self, method: str, path: str, *actions: tuple) -> None:
        self.script.setdefault((method, path), []).extend(actions)

    def next_action(self, method: str, path: str) -> tuple:
        with self.lock:
            queue = self.script.get((method, path))
            return queue.pop(0) if queue else self.default


def _handler(scripted: Scripted):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep test output quiet
            pass

        def _serve(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            with scripted.lock:
                scripted.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": dict(self.headers.items()),
                        "body": json.loads(raw) if raw else None,
                    }
                )
            self._act(scripted.next_action(self.command, self.path))

        def _act(self, action: tuple) -> None:
            kind = action[0]
            if kind == "sleep":
                time.sleep(action[1])
                return self._act(action[2])
            if kind == "drop":
                self.close_connection = True
                self.connection.close()
                return None
            if kind == "redirect":
                self.send_response(302)
                self.send_header("Location", action[1])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            status = action[1]
            data = json.dumps(action[2]).encode() if kind == "json" else action[2]
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data) + (100 if kind == "truncate" else 0)))
            self.end_headers()
            self.wfile.write(data)
            if kind == "truncate":
                self.wfile.flush()
                self.close_connection = True
                self.connection.close()
            return None

        do_GET = do_POST = do_PUT = do_DELETE = _serve

    return Handler


class FakeServer:
    def __init__(self):
        self.scripted = Scripted()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self.scripted))
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def __enter__(self) -> "FakeServer":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
