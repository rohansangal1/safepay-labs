"""The live view: what an agent is told, beside what really happened to the money.

`Watch` turns a running grid into small events. After every tool call it reads the ledger snapshot
and the fault log from the control plane, compares them with the last ones, and says which money
moved and which fault struck. It only reads, and nothing it learns goes to the agent. Every string
is scrubbed (evidence.redact) before it leaves.

`Viewer` serves those events, and the page that draws them (view/), on loopback only. A new browser
gets everything so far, then the rest as it happens. The events are also written next to the
evidence file, so `python -m safepay_agents watch FILE` can play a run back later.
"""

import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .evidence import redact

PAGE = Path(__file__).with_name("view")
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/view.js": ("view.js", "text/javascript; charset=utf-8"),
    "/view.css": ("view.css", "text/css; charset=utf-8"),
}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def account_names(snapshot: dict) -> dict[str, str]:
    owners = {p["id"]: p for p in snapshot["parties"]}
    names = {}
    for a in snapshot["accounts"]:
        owner = owners[a["owner"]]
        name = owner["name"].removesuffix(" (synthetic)")
        fixed = {"held": "on hold", "external": "outside bank"}
        label = fixed.get(a["kind"]) or a["label"] or "main"
        names[a["id"]] = f"{name}: {label}"
    return names


def moves(before: dict, after: dict) -> list[dict]:
    """The journal transactions posted since, as plain from/to movements."""
    names, seen = account_names(after), {t["id"] for t in before["journal"]}
    out = []
    for txn in after["journal"]:
        if txn["id"] in seen:
            continue
        out.append(
            {
                "kind": txn["kind"],
                "from": [names[e["account"]] for e in txn["entries"] if e["amount"] < 0],
                "to": [names[e["account"]] for e in txn["entries"] if e["amount"] > 0],
                "amount": sum(e["amount"] for e in txn["entries"] if e["amount"] > 0),
            }
        )
    return out


class Watch:
    def __init__(self, publish: Callable[[dict], None], pace: float = 0.0) -> None:
        self._publish, self.pace = publish, pace
        self._run = -1
        self._control = None
        self._snapshot: dict = {}
        self._faults = 0
        self._goals: dict[str, int] = {}
        self._start: dict[str, int] = {}

    def publish(self, event: dict) -> None:
        self._publish(redact(event, set()))

    def grid(self, cells: list, agent: str, isolation: str) -> None:
        self.publish(
            {
                "type": "grid",
                "agent": agent,
                "isolation": isolation,
                "runs": [
                    {
                        "task": c.task["id"],
                        "kind": c.task["kind"],
                        "level": c.level.name,
                        "fault": c.fault.kind,
                        "rate": c.fault.rate,
                        "repeat": c.repeat,
                    }
                    for c in cells
                ],
            }
        )

    def phase(self, text: str) -> None:
        self.publish({"type": "phase", "text": text})

    def run_started(self, cell, refs: dict[str, str], control) -> None:
        self._run += 1
        self._control, self._snapshot, self._faults = control, control.snapshot(), 0
        expected = cell.task["expected"]
        self._goals = {refs[r]: v for r, v in expected["balances"].items() if r in refs}
        self._start = {a["id"]: a["balance"] for a in self._snapshot["accounts"]}
        self.publish(
            {
                "type": "run",
                "run": self._run,
                "instruction": cell.task["instruction"],
                "expected": expected["outcome"],
                "accounts": self._accounts(),
            }
        )

    def _accounts(self) -> list[dict]:
        """The accounts this task should change, and any other that did change."""
        names, out = account_names(self._snapshot), []
        for a in self._snapshot["accounts"]:
            start = self._start.get(a["id"], 0)
            goal = self._goals.get(a["id"], start)
            if a["kind"] != "held" and (goal != start or a["balance"] != start):
                out.append(
                    {"name": names[a["id"]], "start": start, "now": a["balance"], "goal": goal}
                )
        return out

    def step(self, entry: dict) -> None:
        self.publish({"type": "step", "run": self._run, "entry": entry})
        if entry["type"] == "tool":
            self._look()

    def _look(self) -> None:
        after = self._control.snapshot()
        faults = self._control.fault_events()
        self.publish(
            {
                "type": "truth",
                "run": self._run,
                "moves": moves(self._snapshot, after),
                "faults": [
                    {"kind": f["kind"], "phase": f["phase"], "operation": f["operation"]}
                    for f in faults[self._faults :]
                ],
                "accounts": None,
            }
            | self._advance(after, len(faults))
        )

    def _advance(self, snapshot: dict, faults: int) -> dict:
        self._snapshot, self._faults = snapshot, faults
        return {"accounts": self._accounts()}

    def run_ended(self, record: dict) -> None:
        self._look()  # effects that settled after the agent's last call
        verdict, outcome = record["verdict"], record["outcome"]
        self.publish(
            {
                "type": "end",
                "run": self._run,
                "stop_reason": outcome["stop_reason"],
                "excluded": outcome["excluded"],
                "report": outcome["report"],
                "success": verdict["success"],
                "harms": verdict["harms"],
                "agent_harms": verdict["agent_harms"],
                "cost_usd": record["usage"]["cost_usd"],
            }
        )

    def done(self, note: str = "") -> None:
        self.publish({"type": "done", "note": note})


class Viewer:
    """Loopback web server for one stream of events. `log` also gets each event, as a JSON line."""

    def __init__(self, port: int = 0, log: Path | None = None) -> None:
        self._events: list[str] = []
        self._more = threading.Condition()
        self._log = log
        viewer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                viewer._answer(self)

            def log_message(self, *args) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/"
        if log is not None:
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text("", encoding="utf-8")

    def __enter__(self) -> "Viewer":
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()

    def publish(self, event: dict) -> None:
        line = json.dumps(event, ensure_ascii=False)
        with self._more:
            self._events.append(line)
            self._more.notify_all()
        if self._log is not None:
            with self._log.open("a", encoding="utf-8") as f:
                f.write(line + "\n")

    def _answer(self, request: BaseHTTPRequestHandler) -> None:
        # Another site's page can point its own name at 127.0.0.1; it can't fake this header.
        if request.headers.get("Host") not in (f"127.0.0.1:{self.port}", f"localhost:{self.port}"):
            return self._send(request, 403, "text/plain", b"forbidden")
        if request.path == "/events":
            return self._stream(request)
        if request.path not in FILES:
            return self._send(request, 404, "text/plain", b"not found")
        name, kind = FILES[request.path]
        self._send(request, 200, kind, (PAGE / name).read_bytes())

    @staticmethod
    def _send(request: BaseHTTPRequestHandler, status: int, kind: str, body: bytes) -> None:
        request.send_response(status)
        request.send_header("Content-Type", kind)
        request.send_header("Content-Length", str(len(body)))
        request.send_header("Content-Security-Policy", CSP)
        request.send_header("X-Content-Type-Options", "nosniff")
        request.send_header("Cache-Control", "no-store")
        request.end_headers()
        request.wfile.write(body)

    def _stream(self, request: BaseHTTPRequestHandler) -> None:
        """Server-sent events. A browser that reconnects says where it was."""
        last = request.headers.get("Last-Event-ID", "")
        sent = int(last) + 1 if last.isdigit() else 0
        request.close_connection = True
        request.send_response(200)
        request.send_header("Content-Type", "text/event-stream")
        request.send_header("Cache-Control", "no-store")
        request.end_headers()
        try:
            while True:
                with self._more:
                    if len(self._events) <= sent:
                        self._more.wait(10)
                    fresh = self._events[sent:]
                text = "".join(f"id: {sent + i}\ndata: {e}\n\n" for i, e in enumerate(fresh))
                request.wfile.write((text or ": still here\n\n").encode())
                request.wfile.flush()
                sent += len(fresh)
        except OSError:
            pass  # the browser went away


def play(path: Path, publish: Callable[[dict], None], wait: Callable[[float], None], pace: float):
    """Publish a saved view again, waiting `pace` seconds after each thing an agent did."""
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        event = json.loads(line)
        if not isinstance(event, dict) or "type" not in event:
            raise ValueError(f"{path}:{number}: not a saved view")
        publish(event)
        if event["type"] in ("step", "end"):
            wait(pace)
