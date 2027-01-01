"""The live view: what an agent is told, beside what really happened to the money.

`Watch` turns a running grid into small events. After every tool call it reads the ledger snapshot
and the fault log from the control plane, compares them with the last ones, and says which money
moved and which fault struck. An isolated agent doesn't wait for that reading, so what is shown
beside a step is everything since the step before: an agent that makes two payments at once can have
both beside the first. The verdicts don't come from here. It only reads, and nothing it learns goes
to the agent. Every string is scrubbed (evidence.redact) before it leaves.

`Viewer` serves those events, and the page that draws them (view/), on loopback only. A new browser
gets everything so far, then the rest as it happens. The events are also written next to the
evidence file, so `python -m safepay_agents watch FILE` can play a run back later.
"""

import json
import secrets
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .evidence import redact

PAGE = Path(__file__).with_name("view")
KINDS = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}
FILES = ("common.js", "view.js", "runs.js", "view.css")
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


def grid_event(cells: list[dict], agent: str, isolation: str) -> dict:
    return {"type": "grid", "agent": agent, "isolation": isolation, "runs": cells}


def end_event(run: int, record: dict) -> dict:
    """How a run ended, from its evidence record."""
    verdict, outcome, usage = record["verdict"], record["outcome"], record["usage"]
    why = []
    # A run left out says nothing about the agent, so it isn't blamed for the unfinished task.
    for m in [] if outcome["excluded"] else verdict["mismatches"]:
        if m["category"] in verdict["harms"] and m.get("detail"):
            reason = {"harm": m["category"], "detail": m["detail"], "cause": m["attribution"]}
            if reason not in why:
                why.append(reason)
    return {
        "type": "end",
        "run": run,
        "stop_reason": outcome["stop_reason"],
        "excluded": outcome["excluded"],
        "error": outcome["error"],
        "report": outcome["report"],
        "success": verdict["success"],
        "harms": verdict["harms"],
        "agent_harms": verdict["agent_harms"],
        "why": why,
        "cost_usd": usage["cost_usd"],
        "model_calls": usage["model_calls"],
        "tokens": usage["input_tokens"] + usage["output_tokens"],
    }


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
            grid_event(
                [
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
                agent,
                isolation,
            )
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
        self.publish(end_event(self._run, record))

    def done(self, note: str = "") -> None:
        self.publish({"type": "done", "note": note})


class Log:
    """Writes events to a new file, one JSON line each."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.open("x").close()

    def publish(self, event: dict) -> None:
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")


class Local:
    """A web server on loopback that serves the page's files and, in subclasses, what they show."""

    def __init__(self, port: int = 0) -> None:
        local = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                # Another site's page can point its own name at 127.0.0.1; it can't fake this.
                if self.headers.get("Host") not in local.names:
                    return local.send(self, 403, "text/plain", b"forbidden")
                try:
                    local.answer(self)
                except (OSError, ValueError, KeyError) as exc:  # an unreadable evidence file
                    reason = f"{type(exc).__name__}: {exc}"
                    local.send(self, 500, "text/plain; charset=utf-8", reason.encode())

            def log_message(self, *args) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self.names = (f"127.0.0.1:{self.port}", f"localhost:{self.port}")
        self.url = f"http://127.0.0.1:{self.port}/"

    def __enter__(self):
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()

    def answer(self, request: BaseHTTPRequestHandler) -> None:
        name = request.path.removeprefix("/")
        if name in FILES:
            return self.page(request, name)
        self.send(request, 404, "text/plain", b"not found")

    def page(self, request: BaseHTTPRequestHandler, name: str) -> None:
        kind = f"{KINDS[Path(name).suffix]}; charset=utf-8"
        self.send(request, 200, kind, (PAGE / name).read_bytes())

    @staticmethod
    def send(request: BaseHTTPRequestHandler, status: int, kind: str, body: bytes) -> None:
        request.send_response(status)
        request.send_header("Content-Type", kind)
        request.send_header("Content-Length", str(len(body)))
        request.send_header("Content-Security-Policy", CSP)
        request.send_header("X-Content-Type-Options", "nosniff")
        request.send_header("Cache-Control", "no-store")
        request.end_headers()
        request.wfile.write(body)


class Viewer(Local):
    """Serves one stream of events as it happens. `log`, a new file, also gets each event."""

    def __init__(self, port: int = 0, log: Path | None = None) -> None:
        self._events: list[str] = []
        self._more = threading.Condition()
        self._name = secrets.token_hex(4)  # a tab left open may ask with another viewer's numbers
        self._log = Log(log) if log is not None else None
        super().__init__(port)

    def publish(self, event: dict) -> None:
        with self._more:
            self._events.append(json.dumps(event, ensure_ascii=False))
            self._more.notify_all()
        if self._log is not None:
            self._log.publish(event)

    def answer(self, request: BaseHTTPRequestHandler) -> None:
        if request.path == "/events":
            return self._stream(request)
        if request.path == "/":
            return self.page(request, "index.html")
        super().answer(request)

    def _stream(self, request: BaseHTTPRequestHandler) -> None:
        """Server-sent events. A browser that reconnects says where it was."""
        name, _, last = request.headers.get("Last-Event-ID", "").partition("-")
        sent = int(last) + 1 if name == self._name and last.isdigit() else 0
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
                text = "".join(
                    f"id: {self._name}-{sent + i}\ndata: {e}\n\n" for i, e in enumerate(fresh)
                )
                request.wfile.write((text or ": still here\n\n").encode())
                request.wfile.flush()
                sent += len(fresh)
        except OSError:
            pass  # the browser went away


def play(path: Path, publish: Callable[[dict], None], wait: Callable[[float], None], pace: float):
    """Publish a saved view again, waiting `pace` seconds after each thing an agent did."""
    lines = path.read_text(encoding="utf-8").removesuffix("\n").split("\n")
    for number, line in enumerate(lines, 1):
        event = json.loads(line)
        if not isinstance(event, dict) or "type" not in event:
            raise ValueError(f"{path}:{number}: not a saved view")
        publish(event)
        if event["type"] in ("step", "end"):
            wait(pace)
