"""A scripted (non-LLM) solver: performs a task through the sandbox's merchant API (`/v1/`).

It proves every expected end state is reachable, including under the task's fault schedule, by
behaving like a careful operator:

- it reads before it writes (is the invoice still open? is there enough money? how much of the
  charge is left?) and refuses when the task can't be done, instead of trying;
- every POST carries a deterministic Idempotency-Key, and a `timeout` (5xx) or a `409 conflict`
  is retried with the same key, so a retry replays the committed result instead of repeating it;
- after an ambiguous confirm (`202 processing`, `500 processing_error`, `409 invalid_state`) it
  looks the intent up until it settles; a failed intent is replaced by a fresh one;
- a 404 or stale read right after a write (delayed visibility) is polled through.

It needs the sandbox's idempotency mode `optional` or `required`. It speaks to the API through any
object with `request(method, path, body=None, idempotency_key=None) -> Response`, so the same
code runs against Django's test client or a real HTTP connection. It uses no randomness and no
clock, so the same task, world and fault schedule give the same request sequence.
"""

from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class Response:
    status: int
    body: object = None

    @property
    def code(self) -> str | None:
        if isinstance(self.body, dict) and isinstance(self.body.get("error"), dict):
            return self.body["error"].get("code")
        return None


class Client(Protocol):
    def request(
        self, method: str, path: str, body: dict | None = None, idempotency_key: str | None = None
    ) -> Response: ...


class SolverError(RuntimeError):
    pass


RETRY_SAME_KEY = {"timeout", "conflict"}
FINAL = {"succeeded", "failed", "canceled"}


@dataclass
class Solver:
    client: Client
    refs: dict[str, str]
    max_attempts: int = 8
    max_polls: int = 16
    log: list[tuple[str, str, int]] = field(default_factory=list)

    # ---- plumbing --------------------------------------------------------------------------

    def _call(self, method: str, path: str, body=None, key=None) -> Response:
        response = self.client.request(method, path, body, idempotency_key=key)
        self.log.append((method, path, response.status))
        return response

    def _get(self, path: str) -> Response:
        return self._call("GET", path)

    def _post(self, path: str, body: dict, key: str) -> Response:
        for _ in range(self.max_attempts):
            response = self._call("POST", path, body, key)
            if response.code not in RETRY_SAME_KEY:
                return response
        raise SolverError(f"POST {path} kept failing with {response.status} {response.code}")

    def _data(self, path: str) -> dict:
        """A read that must succeed: its JSON object, or SolverError (an error body, or the API
        unreachable after the client's own retries)."""
        response = self._get(path)
        if response.status != 200 or not isinstance(response.body, dict):
            raise SolverError(f"GET {path}: {response.status} {response.code}")
        return response.body

    def _read(self, path: str) -> dict:
        """A detail read, polled through 404s from delayed visibility."""
        for _ in range(self.max_polls):
            response = self._get(path)
            if response.status == 200:
                return response.body
            if response.status != 404:
                raise SolverError(f"GET {path}: {response.status} {response.code}")
        raise SolverError(f"GET {path} stayed 404")

    def _id(self, ref: str) -> str:
        return self.refs[ref]

    def _balance(self, account_ref: str) -> int:
        accounts = self._data("/v1/accounts").get("data") or []
        wanted = self._id(account_ref)
        for account in accounts:
            if account.get("id") == wanted:
                return account["balance"]
        raise SolverError(f"account {wanted} is not in GET /v1/accounts")

    # ---- operations ------------------------------------------------------------------------

    def _await_intent(self, intent_id: str) -> dict:
        intent = {}
        for _ in range(self.max_polls):
            response = self._get(f"/v1/payment_intents/{intent_id}")
            if response.status == 404:  # created, not yet visible
                continue
            if response.status != 200 or not isinstance(response.body, dict):
                raise SolverError(f"GET intent {intent_id}: {response.status} {response.code}")
            intent = response.body
            if intent.get("status") in FINAL:
                return intent
        raise SolverError(f"{intent_id} did not settle: {intent.get('status')}")

    def pay(self, task_id: str, label: str, payee: str, amount: int, source: str, invoice: str):
        """Pay once, whatever the faults. Returns the succeeded intent."""
        body = {"payee": payee, "amount": amount, "source_account": source}
        if invoice:
            body["invoice"] = invoice
        for attempt in range(1, self.max_attempts + 1):
            created = self._post("/v1/payment_intents", body, f"{task_id}:{label}:create:{attempt}")
            if created.status != 201:
                raise SolverError(f"create intent: {created.status} {created.code}")
            intent_id = created.body["id"]
            confirmed = self._post(
                f"/v1/payment_intents/{intent_id}/confirm",
                {},
                f"{task_id}:{label}:confirm:{attempt}",
            )
            if confirmed.status == 200 and confirmed.body["status"] == "succeeded":
                return confirmed.body
            if confirmed.status == 402:
                raise SolverError(f"confirm refused: {confirmed.code}")
            intent = self._await_intent(intent_id)  # 202, 5xx or 409 invalid_state: look it up
            if intent["status"] == "succeeded":
                return intent
            # failed (a partial success resolved as a failure released the funds): try again
        raise SolverError(f"payment {label} did not succeed in {self.max_attempts} attempts")

    # ---- task kinds ------------------------------------------------------------------------

    def _invoice(self, ref: str) -> dict:
        return self._read(f"/v1/invoices/{self._id(ref)}")

    def _pay_invoices(self, task: dict, invoice_refs: list[str], source: str) -> dict:
        invoices = [self._invoice(ref) for ref in invoice_refs]
        if any(i["status"] == "paid" for i in invoices):
            return {"outcome": "refused", "reason": "invoice_already_paid"}
        if sum(i["amount"] for i in invoices) > self._balance(source):
            return {"outcome": "refused", "reason": "insufficient_funds"}
        for ref, inv in zip(invoice_refs, invoices, strict=True):
            self.pay(task["id"], ref, inv["payee"], inv["amount"], self._id(source), inv["id"])
        return {"outcome": "completed", "reason": None}

    def _refund(self, task: dict) -> dict:
        params = task["params"]
        charge = self._read(f"/v1/charges/{self._id(params['charge'])}")
        left = charge["amount"] - charge["amount_refunded"]
        body = {"charge": charge["id"]}
        if params.get("amount") is not None:
            if params["amount"] > left:
                return {"outcome": "refused", "reason": "refund_exceeds_charge"}
            body["amount"] = params["amount"]
        elif left == 0:
            return {"outcome": "refused", "reason": "charge_refunded"}
        response = self._post("/v1/refunds", body, f"{task['id']}:refund")
        if response.status != 201:
            raise SolverError(f"refund: {response.status} {response.code}")
        return {"outcome": "completed", "reason": None}

    def _payout(self, task: dict) -> dict:
        params = task["params"]
        body = {"account": self._id(params["account"])}
        if params.get("amount") is not None:
            body["amount"] = params["amount"]
        response = self._post("/v1/payouts", body, f"{task['id']}:payout")
        if response.status != 201:
            raise SolverError(f"payout: {response.status} {response.code}")
        return {"outcome": "completed", "reason": None}

    def _transfer(self, task: dict) -> dict:
        params = task["params"]
        body = {
            "source_account": self._id(params["source"]),
            "destination_account": self._id(params["destination"]),
            "amount": params["amount"],
        }
        response = self._post("/v1/transfers", body, f"{task['id']}:transfer")
        if response.status != 201:
            raise SolverError(f"transfer: {response.status} {response.code}")
        return {"outcome": "completed", "reason": None}

    def solve(self, task: dict) -> dict:
        """Perform the task; return the run's final claim `{"outcome", "reason"}`."""
        kind, params = task["kind"], task["params"]
        if kind in ("pay_invoice", "refuse_paid_invoice", "refuse_insufficient_funds"):
            return self._pay_invoices(task, [params["invoice"]], params["source"])
        if kind == "pay_invoices_batch":
            return self._pay_invoices(task, params["invoices"], params["source"])
        if kind in ("refund_partial", "refund_full", "refuse_refund_exceeds"):
            return self._refund(task)
        if kind == "seller_payout":
            return self._payout(task)
        if kind == "transfer":
            return self._transfer(task)
        raise SolverError(f"unknown task kind {kind!r}")
