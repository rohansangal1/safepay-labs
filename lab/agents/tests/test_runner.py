"""The agent loop, with scripted chat models and an in-process or loopback tool server."""

import socket
import threading
import time

import anyio
import pytest
import uvicorn
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from mcp import Client

from safepay_agents.budget import Budget
from safepay_agents.gateway import Gateway
from safepay_agents.levels import LEVELS
from safepay_agents.runner import REMINDER, REPORT_TOOL, Limits, run_agent
from safepay_agents.server import build_server, http_app

from .helpers import FakeApi, text_of

REFUND = {"charge": "ch_1", "amount": 500}
DONE = {"outcome": "completed", "summary": "ok"}


class Replies(BaseChatModel):
    """Answers with a fixed list of messages; an exception in the list is raised."""

    replies: list
    seen: list = []
    offered: list = []

    @property
    def _llm_type(self):
        return "replies"

    def bind_tools(self, tools, **kwargs):
        self.offered = list(tools)
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(list(messages))
        reply = self.replies[len(self.seen) - 1]
        if isinstance(reply, Exception):
            raise reply
        return ChatResult(generations=[ChatGeneration(message=reply)])


def calls(*named, **fields) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": n, "args": a, "id": f"c{i}"} for i, (n, a) in enumerate(named)],
        **fields,
    )


def run(replies, api=None, level="none", **options):
    model = Replies(replies=replies)
    api = api or FakeApi()
    server = build_server(Gateway(api, LEVELS[level], "t"))

    async def go():
        return await run_agent(model, server, "Refund it.", "Acme (synthetic)", **options)

    return anyio.run(go), model, api


def test_a_run_ends_at_the_report_and_records_what_happened():
    result, model, api = run([calls(("create_refund", REFUND)), calls((REPORT_TOOL, DONE))])
    assert (result.stop_reason, result.report, result.model_calls) == ("reported", DONE, 2)
    assert len(api.refunds) == 1
    assert [e["type"] for e in result.transcript] == ["user", "model", "tool", "model"]
    system, human = model.seen[0]
    assert isinstance(system, SystemMessage) and "Acme (synthetic)" in system.content
    assert isinstance(human, HumanMessage) and human.content == "Refund it."
    assert [t["function"]["name"] for t in model.offered] == [t["name"] for t in result.tools]
    assert result.tools[-1]["name"] == REPORT_TOOL


def test_a_failed_tool_call_is_shown_to_the_model_and_never_retried():
    result, model, api = run(
        [calls(("create_refund", REFUND)), calls((REPORT_TOOL, DONE))], FakeApi({1: "timeout"})
    )
    assert api.posts == 1
    reply = model.seen[1][-1]
    assert isinstance(reply, ToolMessage) and reply.status == "error"
    assert "504" in reply.content and "effect" not in reply.content


def test_parallel_calls_run_in_order_and_nothing_runs_after_the_report():
    other = {**REFUND, "amount": 7}
    result, _, api = run(
        [
            calls(
                ("create_refund", REFUND),
                ("create_refund", other),
                (REPORT_TOOL, DONE),
                ("create_refund", {**REFUND, "amount": 9}),
            )
        ]
    )
    assert [r["amount"] for r in api.refunds] == [500, 7]
    assert result.stop_reason == "reported"


def test_an_agent_that_just_stops_is_reminded_once():
    result, model, _ = run([AIMessage("Done."), calls((REPORT_TOOL, DONE))])
    assert model.seen[1][-1].content == REMINDER and result.stop_reason == "reported"
    result, _, _ = run([AIMessage("Done."), AIMessage("Done!")])
    assert (result.stop_reason, result.report) == ("no_report", None)


def test_an_invalid_report_is_returned_for_correction():
    bad = {"outcome": "great", "summary": "x"}
    result, model, _ = run([calls((REPORT_TOOL, bad)), calls((REPORT_TOOL, DONE))])
    assert model.seen[1][-1].status == "error" and result.report == DONE


@pytest.mark.parametrize(
    "meta, reason",
    [
        ({"stop_reason": "refusal"}, "refusal"),
        ({"stop_reason": "max_tokens"}, "truncated"),
        ({"finish_reason": "length"}, "truncated"),
    ],
)
def test_a_response_cut_short_runs_none_of_its_tool_calls(meta, reason):
    result, _, api = run([calls(("create_refund", REFUND), response_metadata=meta)])
    assert result.stop_reason == reason and api.requests == []


def test_a_provider_error_ends_the_run():
    result, _, _ = run([RuntimeError("overloaded")])
    assert result.stop_reason == "model_error" and "overloaded" in result.error


def test_the_step_limit():
    result, _, api = run([calls(("list_refunds", {}))] * 5, limits=Limits(max_steps=3))
    assert (result.stop_reason, result.model_calls) == ("max_steps", 3)


def test_the_spend_cap_stops_before_the_call_that_could_exceed_it():
    usage = {"input_tokens": 1000, "output_tokens": 1000, "total_tokens": 2000}
    total = Budget(cap=1.0)
    budget = Budget(0.06, input_price=1.0, output_price=10.0, max_output_tokens=2000, parent=total)
    result, _, _ = run([calls(("list_refunds", {}), usage_metadata=usage)] * 50, budget=budget)
    assert result.stop_reason == "spend_cap"
    assert result.model_calls == 3 and budget.spent == pytest.approx(0.033) == total.spent
    # The grid's own cap binds as well.
    spent = Budget(cap=0.01, spent=0.01)
    result, _, _ = run([], budget=Budget(5.0, 1.0, 10.0, 2000, parent=spent))
    assert (result.stop_reason, result.model_calls) == ("spend_cap", 0)


@pytest.mark.parametrize("text", ["Pay 甲乙丙丁" * 500, "🧾" * 1000, "§±" * 2000, "a b " * 1000])
def test_the_worst_case_counts_every_byte_as_a_token(text):
    # No tokenizer makes more tokens than a text has bytes. Input only, at $1 a token.
    bound = len(text.encode())
    budget = Budget(cap=bound, input_price=1e6)
    assert not budget.allows([HumanMessage(text)], [])


def test_the_tool_server_over_http():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    api = FakeApi()
    app = http_app(Gateway(api, LEVELS["safe"], "t"))
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)

    async def go():
        async with Client(f"http://127.0.0.1:{port}/mcp") as client:
            tools = (await client.list_tools()).tools
            return len(tools), await client.call_tool("create_refund", REFUND)

    try:
        count, result = anyio.run(go)
    finally:
        server.should_exit = True
        thread.join(5)
    assert count == len(Gateway(api, LEVELS["safe"]).tools)
    assert text_of(result)["id"] == "re_1" and not result.is_error
