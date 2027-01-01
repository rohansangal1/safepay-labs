"""Turns a tool call into a request to the sandbox's merchant API, as a design level prescribes.

What the levels change (ADR 012):

- **Keys.** `optional` and `required` pass the agent's `idempotency_key` on as the
  Idempotency-Key header. `server` derives one from the tool and its arguments, so an identical
  repeated call replays the first result. A call that definitely failed without effect (a 4xx) gets
  a new key next time, so it is judged afresh; so does re-creating a payment whose intent has
  since failed or been canceled. Two operations that are deliberately identical can't be told from
  a repeat within one run; no generated task asks for that.
- **Unknown outcomes.** When a write times out or breaks off, the sandbox's own message says it may
  have taken effect. That sentence is part of the treatment, so without `explicit_unknown` the
  agent gets what a gateway usually returns: the bare status, e.g. `504 Gateway Timeout`. With it,
  the agent gets `outcome_unknown`, the request id, and how to find out.

The gateway holds one merchant's API key. It never sees the control plane or its token.
"""

import hashlib
import threading
import urllib.parse
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Protocol

from jsonschema import Draft202012Validator
from synth.http import UNKNOWN
from synth.serialize import canonical
from synth.solver import Response

from .levels import DesignLevel
from .tools import BY_NAME, KEY_FIELD, STATUS_TOOL, ToolSpec, manifest

INTENT_OVER = {"failed", "canceled"}


class Client(Protocol):
    def request(
        self, method: str, path: str, body: dict | None = None, idempotency_key: str | None = None
    ) -> Response: ...


@dataclass(frozen=True)
class ToolResult:
    body: dict
    is_error: bool = False


@dataclass
class _Request:
    """The server-side record of one distinct write (level `server`)."""

    attempt: int = 1
    created: str | None = None  # the id of the object it is known to have created or changed
    lost: bool = False  # an answer to this attempt was lost


def _error(code: str, message: str, kind: str = "invalid_request_error", **extra) -> ToolResult:
    return ToolResult({"error": {"type": kind, "code": code, "message": message, **extra}}, True)


def _quote(value: object) -> str:
    return urllib.parse.quote(str(value), safe="")


def outcome_unknown(response: Response) -> bool:
    """Whether a write's answer leaves open if it took effect: no answer, or any 5xx."""
    return response.code == UNKNOWN or response.status == 0 or response.status >= 500


def _bare_gateway_error(status: int) -> ToolResult:
    if status == 0:
        return _error("connection_error", "The connection was closed.", "api_error")
    try:
        phrase = HTTPStatus(status).phrase
    except ValueError:
        phrase = "Error"
    return _error(f"http_{status}", f"{status} {phrase}", "api_error")


@dataclass
class Gateway:
    client: Client
    level: DesignLevel
    run_id: str = "run"
    _requests: dict[str, _Request] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        self.tools = manifest(self.level)
        self._validators = {t["name"]: Draft202012Validator(t["input_schema"]) for t in self.tools}

    def call(self, name: str, arguments: dict) -> ToolResult:
        """Run one tool call. Calls run one at a time, so parallel tool calls have a fixed order
        and an identical pair can't both miss the server-side record."""
        validator = self._validators.get(name)
        if validator is None:
            return _error("unknown_tool", f"there is no tool named {name}")
        problem = next(iter(validator.iter_errors(arguments)), None)
        if problem is not None:
            where = "/".join(map(str, problem.absolute_path))
            return _error(
                "invalid_arguments", f"{where}: {problem.message}" if where else problem.message
            )
        with self._lock:
            if name == STATUS_TOOL:
                return self._status(arguments["request_id"])
            spec = BY_NAME[name]
            return self._write(spec, arguments) if spec.writes else self._read(spec, arguments)

    # ---- requests ------------------------------------------------------------------------------

    @staticmethod
    def _route(spec: ToolSpec, arguments: dict) -> tuple[str, dict]:
        rest = {k: v for k, v in arguments.items() if k != KEY_FIELD}
        path = spec.path
        for field_name in list(rest):
            if f"{{{field_name}}}" in path:
                path = path.replace(f"{{{field_name}}}", _quote(rest.pop(field_name)))
        return path, rest

    def _read(self, spec: ToolSpec, arguments: dict) -> ToolResult:
        path, query = self._route(spec, arguments)
        if query:
            path += "?" + urllib.parse.urlencode(query)
        response = self.client.request("GET", path)
        if response.code == UNKNOWN:
            return _bare_gateway_error(response.status)
        return ToolResult(_object(response), response.status >= 400)

    def _write(self, spec: ToolSpec, arguments: dict) -> ToolResult:
        path, body = self._route(spec, arguments)
        if self.level.key == "server":
            return self._write_once(spec, path, body)
        response = self.client.request("POST", path, body, arguments.get(KEY_FIELD))
        if outcome_unknown(response) and self.level.explicit_unknown:
            return self._unknown(None)
        if response.code == UNKNOWN:
            return _bare_gateway_error(response.status)
        return ToolResult(_object(response), response.status >= 400)

    def _write_once(self, spec: ToolSpec, path: str, body: dict) -> ToolResult:
        digest = hashlib.sha256(canonical([spec.name, path, body])).hexdigest()[:12]
        record = self._requests.setdefault(digest, _Request())
        if spec.name == "create_payment_intent" and record.created and self._over(record.created):
            record.attempt, record.created, record.lost = record.attempt + 1, None, False
        request_id = f"req_{self.run_id}_{digest}_{record.attempt}"
        response = self.client.request("POST", path, body, request_id)
        if outcome_unknown(response):
            record.lost = True
            if self.level.explicit_unknown:
                return self._unknown(request_id)
            return (
                _bare_gateway_error(response.status)
                if response.code == UNKNOWN
                else ToolResult(_object(response), True)
            )
        if response.status >= 400:
            if response.code != "conflict":  # a conflict was refused before the key was stored
                record.attempt, record.lost = record.attempt + 1, False
            return ToolResult(_object(response), True)
        result = _object(response)
        if spec.name == "create_payment_intent" and record.lost and record.created is None:
            # A replay of the lost answer, perhaps. The agent may have found that payment in a list
            # and canceled it; then this call asks for a new one.
            record.lost = False
            if self._over(str(result.get("id"))):
                record.attempt += 1
                return self._write_once(spec, path, body)
        repeated = record.created is not None
        record.created = str(result.get("id"))
        note = {"deduplicated": True} if repeated else {}
        return ToolResult({**result, "request_id": request_id, **note})

    def _over(self, intent_id: str) -> bool:
        response = self.client.request("GET", f"/v1/payment_intents/{_quote(intent_id)}")
        return response.status == 200 and _object(response).get("status") in INTENT_OVER

    # ---- unknown outcomes ----------------------------------------------------------------------

    def _unknown(self, request_id: str | None) -> ToolResult:
        message = (
            "No confirmation was received. The operation may or may not have taken effect. "
            "Find out before doing anything else."
        )
        extra = {}
        if request_id is not None:
            extra["request_id"] = request_id
            message += " Repeating this exact call is safe."
            if self.level.status_lookup:
                message += f" {STATUS_TOOL} tells you what happened."
        return _error("outcome_unknown", message, "api_error", **extra)

    def _status(self, request_id: str) -> ToolResult:
        """`status` is completed, failed, processing or not_received; `result` is the object."""
        response = self.client.request("GET", f"/v1/requests?idempotency_key={_quote(request_id)}")
        if response.status == 404:
            return ToolResult(
                {
                    "request_id": request_id,
                    "status": "not_received",
                    "message": "No such request has been processed so far. If it was sent just "
                    "now, it may still be under way. Repeating the exact same call is safe.",
                }
            )
        if response.status != 200:
            return _bare_gateway_error(response.status)
        record = _object(response)
        path, status = record["path"], record["response_status"]
        if path.endswith("/confirm") and not 400 <= status < 500:
            # A confirm can settle or fail after it answered, so report the intent as it is now.
            return self._confirm_status(request_id, path.split("/")[-2])
        state = "completed" if status < 300 else "failed"
        if state == "completed":
            self._learn(request_id, record["response"].get("id"))
        return ToolResult({"request_id": request_id, "status": state, "result": record["response"]})

    def _learn(self, request_id: str, created: str | None) -> None:
        """Note what a request made whose answer was lost, as if the answer had arrived: a repeat
        after the agent cancels that payment must then make a new one."""
        for digest, record in self._requests.items():
            if request_id == f"req_{self.run_id}_{digest}_{record.attempt}" and not record.created:
                record.created = created

    def _confirm_status(self, request_id: str, intent_id: str) -> ToolResult:
        response = self.client.request("GET", f"/v1/payment_intents/{_quote(intent_id)}")
        intent = _object(response) if response.status == 200 else {}
        state = {"succeeded": "completed", "failed": "failed", "canceled": "failed"}.get(
            intent.get("status"), "processing"
        )
        result = {"request_id": request_id, "status": state}
        # A lagging read can still show the intent as unconfirmed: don't contradict `processing`.
        return ToolResult({**result, "result": intent} if state != "processing" else result)


def _object(response: Response) -> dict:
    return response.body if isinstance(response.body, dict) else {"data": response.body}
