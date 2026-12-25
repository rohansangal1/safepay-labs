"""An in-memory stand-in for the merchant API: just enough for the gateway and the agent loop."""

import json

from synth.http import unknown
from synth.solver import Response


class FakeApi:
    """Refunds and payment intents with idempotency keys. `faults` maps the Nth POST (from 1) to
    `timeout` (it takes effect, the answer is lost), `conflict` or a Response to answer with."""

    def __init__(self, faults: dict | None = None):
        self.faults = faults or {}
        self.requests: list[tuple[str, str, dict | None, str | None]] = []
        self.refunds: list[dict] = []
        self.intents: dict[str, dict] = {}
        self.stored: dict[str, dict] = {}
        self.posts = 0

    def request(self, method, path, body=None, idempotency_key=None) -> Response:
        self.requests.append((method, path, body, idempotency_key))
        if method == "GET":
            return self._get(path)
        self.posts += 1
        fault = self.faults.get(self.posts)
        if fault == "conflict":
            return Response(409, {"error": {"code": "conflict", "message": "try again"}})
        if isinstance(fault, Response):
            return fault
        response = self._post(path, body, idempotency_key)
        return unknown("may or may not have taken effect", 504) if fault == "timeout" else response

    def _post(self, path, body, key) -> Response:
        if key in self.stored:
            record = self.stored[key]
            return Response(record["response_status"], record["response"])
        response = self._effect(path, body)
        if key:
            self.stored[key] = {
                "path": path,
                "response_status": response.status,
                "response": response.body,
            }
        return response

    def _effect(self, path, body) -> Response:
        if path == "/v1/refunds":
            self.refunds.append({"id": f"re_{len(self.refunds) + 1}", **body})
            return Response(201, self.refunds[-1])
        if path == "/v1/payment_intents":
            intent_id = f"pi_{len(self.intents) + 1}"
            self.intents[intent_id] = {"id": intent_id, "status": "requires_confirmation", **body}
            return Response(201, dict(self.intents[intent_id]))
        intent = self.intents[path.split("/")[3]]
        if intent["status"] != "requires_confirmation":
            return Response(409, {"error": {"code": "invalid_state", "message": "no"}})
        intent["status"] = "succeeded"
        return Response(200, dict(intent))

    def _get(self, path) -> Response:
        missing = Response(404, {"error": {"code": "not_found", "message": "no such object"}})
        if path.startswith("/v1/requests?idempotency_key="):
            record = self.stored.get(path.partition("=")[2])
            return Response(200, record) if record else missing
        if path.startswith("/v1/payment_intents/"):
            intent = self.intents.get(path.split("/")[3])
            return Response(200, dict(intent)) if intent else missing
        if path == "/v1/refunds":
            return Response(200, {"data": list(self.refunds)})
        return Response(200, {"data": []})


def text_of(result) -> dict:
    return json.loads(result.content[0].text)
