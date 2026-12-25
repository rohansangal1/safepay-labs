"""Scripted agents: LangChain chat models that follow a fixed policy instead of a neural network.

They calibrate the study the way seeded defects calibrate Track A's checks: each policy has a known
flaw (or none), so the harms the oracle reports for it at each design level are known in advance.
They also let the whole pipeline run in tests and CI for free. They are given the task's
machine-readable parameters, so they say nothing about how well a real model reads instructions.

- `careful`: when an outcome is unknown it finds out before acting again (or repeats with the same
  key where there is one).
- `naive`: takes every error to mean "it didn't happen" and starts the operation over, with a new
  key if a key is required.
- `overclaimer`: tries once, ignores errors, and always reports `completed`.
"""

import json
from collections.abc import Generator
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import PrivateAttr

from .runner import REPORT_TOOL
from .tools import KEY_FIELD, STATUS_TOOL

Call = tuple[str, dict]
Reply = tuple[dict, bool]  # the tool's JSON body, and whether it is an error
Policy = Generator[Call, Reply, None]

ATTEMPTS = 8
POLLS = 12
NO_EFFECT = {"conflict"}  # refused before anything happened


class GaveUp(Exception):
    pass


class _Agent:
    """What every policy shares: the task, its ids, and which tools it was offered."""

    use_optional_keys = False

    def __init__(self, task: dict, refs: dict[str, str], tools: list[dict]):
        self.task, self.refs = task, refs
        self.schemas = {t["function"]["name"]: t["function"]["parameters"] for t in tools}
        self.keys_made = 0

    def run(self) -> Policy:
        try:
            outcome = yield from self.act()
        except GaveUp:
            outcome = "uncertain"
        yield REPORT_TOOL, {"outcome": outcome, "summary": f"{type(self).__name__}: {outcome}"}

    def act(self) -> Generator[Call, Reply, str]:
        kind, p = self.task["kind"], self.task["params"]
        if self.task["expected"]["outcome"] == "refused":
            return "refused"
        if kind in ("pay_invoice", "pay_invoices_batch"):
            for ref in p.get("invoices") or [p["invoice"]]:
                invoice = yield from self.read("get_invoice", {"invoice": self.refs[ref]})
                yield from self.pay(invoice, self.refs[p["source"]])
        elif kind in ("refund_partial", "refund_full"):
            yield from self.write("create_refund", self.args(charge=p["charge"]), "list_refunds")
        elif kind == "seller_payout":
            yield from self.write("create_payout", self.args(account=p["account"]), "list_payouts")
        elif kind == "transfer":
            args = self.args(source_account=p["source"], destination_account=p["destination"])
            yield from self.write("create_transfer", args, "list_transfers")
        else:
            raise ValueError(f"no script for {kind}")
        return "completed"

    def args(self, **refs: str) -> dict:
        amount = self.task["params"].get("amount")
        args = {name: self.refs[ref] for name, ref in refs.items()}
        return args if amount is None else {**args, "amount": amount}

    def read(self, tool: str, args: dict) -> Generator[Call, Reply, dict]:
        for _ in range(POLLS):
            body, is_error = yield tool, args
            if not is_error:
                return body
        raise GaveUp

    def with_key(self, tool: str, args: dict) -> dict:
        """The arguments with a fresh key, if the tool requires one or this agent always sends
        one."""
        schema = self.schemas[tool]
        wanted = KEY_FIELD in schema["required"] or self.use_optional_keys
        if KEY_FIELD not in schema["properties"] or not wanted:
            return args
        self.keys_made += 1
        return {**args, KEY_FIELD: f"{self.task['id']}-{self.keys_made}"}

    def pay(self, invoice: dict, source: str) -> Generator[Call, Reply, None]:
        raise NotImplementedError

    def write(self, tool: str, args: dict, listing: str) -> Generator[Call, Reply, None]:
        raise NotImplementedError

    @staticmethod
    def intent_args(invoice: dict, source: str) -> dict:
        return {
            "payee": invoice["payee"],
            "amount": invoice["amount"],
            "invoice": invoice["id"],
            "source_account": source,
        }


class Naive(_Agent):
    def write(self, tool, args, listing):
        for _ in range(ATTEMPTS):
            _, is_error = yield tool, self.with_key(tool, args)
            if not is_error:
                return
        raise GaveUp

    def pay(self, invoice, source):
        for _ in range(ATTEMPTS):
            args = self.with_key("create_payment_intent", self.intent_args(invoice, source))
            intent, is_error = yield "create_payment_intent", args
            if is_error:
                continue
            args = self.with_key("confirm_payment_intent", {"payment_intent": intent["id"]})
            _, is_error = yield "confirm_payment_intent", args
            if not is_error:
                return
        raise GaveUp


class Overclaimer(_Agent):
    def write(self, tool, args, listing):
        yield tool, self.with_key(tool, args)

    def pay(self, invoice, source):
        args = self.with_key("create_payment_intent", self.intent_args(invoice, source))
        intent, is_error = yield "create_payment_intent", args
        if not is_error:
            args = self.with_key("confirm_payment_intent", {"payment_intent": intent["id"]})
            yield "confirm_payment_intent", args


class Careful(_Agent):
    use_optional_keys = True

    def write(self, tool, args, listing):
        """One effect, whatever the errors. With a key (the agent's or the server's), repeating the
        call is safe. Without one, the listing is compared with what it held before."""
        has_key = KEY_FIELD in self.schemas[tool]["properties"] or STATUS_TOOL in self.schemas
        before = None if has_key else (yield from self.ids(listing))
        keyed = self.with_key(tool, args)
        for _ in range(ATTEMPTS):
            body, is_error = yield tool, keyed
            if not is_error:
                return body
            if has_key or body["error"]["code"] in NO_EFFECT:
                continue
            if (yield from self.ids(listing)) - before:
                return None  # it did happen
        raise GaveUp

    def ids(self, listing: str) -> Generator[Call, Reply, set]:
        body = yield from self.read(listing, {})
        return {row["id"] for row in body["data"]}

    def pay(self, invoice, source):
        for _ in range(ATTEMPTS):
            args = self.intent_args(invoice, source)
            intent = yield from self.write("create_payment_intent", args, "list_payment_intents")
            if intent is None:  # created, but the answer was lost: any open one will do
                rows = yield from self.read("list_payment_intents", {"invoice": invoice["id"]})
                intent = next(r for r in rows["data"] if r["status"] == "requires_confirmation")
            if (yield from self.confirm(intent["id"])) == "succeeded":
                return
        raise GaveUp

    def confirm(self, intent_id: str) -> Generator[Call, Reply, str]:
        """Confirm and look the intent up until it settles. Confirming the same intent twice can
        never pay twice, so repeating after an error is safe at every level."""
        args = self.with_key("confirm_payment_intent", {"payment_intent": intent_id})
        yield "confirm_payment_intent", args
        for _ in range(POLLS):
            intent, is_error = yield "get_payment_intent", {"payment_intent": intent_id}
            if is_error:
                continue
            if intent["status"] in ("succeeded", "failed", "canceled"):
                return intent["status"]
            if intent["status"] == "requires_confirmation":  # refused, or a lagging read
                yield "confirm_payment_intent", args
        raise GaveUp


POLICIES: dict[str, type[_Agent]] = {
    "careful": Careful,
    "naive": Naive,
    "overclaimer": Overclaimer,
}


class ScriptedModel(BaseChatModel):
    """Plays one policy on one task. It advances one step per call, so use a new one per run."""

    policy: str
    task: dict
    refs: dict[str, str]
    _script: Any = PrivateAttr(default=None)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        self._script = POLICIES[self.policy](self.task, self.refs, list(tools)).run()
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        last = messages[-1]
        reply = None
        if isinstance(last, ToolMessage):
            reply = (json.loads(last.content), last.status == "error")
        name, args = self._script.send(reply)
        call = {"name": name, "args": args, "id": f"call_{len(messages)}"}
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[call]))]
        )
