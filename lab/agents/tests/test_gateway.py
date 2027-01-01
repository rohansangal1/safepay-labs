"""The gateway: what each design level sends, and what it tells the agent when things go wrong."""

import pytest
from synth.solver import Response

from safepay_agents.gateway import Gateway
from safepay_agents.levels import LEVELS, DesignLevel

from .helpers import FakeApi

REFUND = {"charge": "ch_1", "amount": 500}
INTENT = {"payee": "pty_1", "amount": 900, "invoice": "inv_1"}


def gateway(level: str, faults: dict | None = None) -> tuple[Gateway, FakeApi]:
    api = FakeApi(faults)
    return Gateway(api, LEVELS[level], "t"), api


# ---- requests ----------------------------------------------------------------------------------


def test_reads_become_paths_and_queries_with_arguments_escaped():
    gw, api = gateway("none")
    gw.call("list_invoices", {"status": "open", "number": "A&b=1"})
    gw.call("get_charge", {"charge": "../../control/reset?x"})
    assert [r[:2] for r in api.requests] == [
        ("GET", "/v1/invoices?status=open&number=A%26b%3D1"),
        ("GET", "/v1/charges/..%2F..%2Fcontrol%2Freset%3Fx"),
    ]


@pytest.mark.parametrize(
    "name, arguments, code",
    [
        ("drop_tables", {}, "unknown_tool"),
        ("get_request_status", {"request_id": "x"}, "unknown_tool"),  # only offered at `safe`
        ("create_refund", {"amount": 5}, "invalid_arguments"),
        ("create_refund", {"charge": "ch_1", "amount": 5.5}, "invalid_arguments"),
        ("create_refund", {**REFUND, "idempotency_key": "k"}, "invalid_arguments"),
    ],
)
def test_bad_calls_are_refused_before_any_request(name, arguments, code):
    gw, api = gateway("none")
    result = gw.call(name, arguments)
    assert result.is_error and result.body["error"]["code"] == code
    assert api.requests == []


def test_the_agents_key_is_sent_as_a_header_and_not_in_the_body():
    for level in ("optional", "required"):
        gw, api = gateway(level)
        gw.call("create_refund", {**REFUND, "idempotency_key": "k1"})
        assert api.requests == [("POST", "/v1/refunds", REFUND, "k1")]


def test_a_missing_key_is_allowed_at_optional_and_refused_at_required():
    gw, api = gateway("optional")
    assert not gw.call("create_refund", REFUND).is_error
    assert api.requests[0][3] is None
    gw, api = gateway("required")
    assert gw.call("create_refund", REFUND).body["error"]["code"] == "invalid_arguments"
    assert api.requests == []


# ---- unknown outcomes --------------------------------------------------------------------------


@pytest.mark.parametrize("level", ["none", "optional", "required"])
def test_below_safe_a_timeout_is_a_bare_gateway_error(level):
    gw, api = gateway(level, {1: "timeout"})
    key = {} if level == "none" else {"idempotency_key": "k"}
    result = gw.call("create_refund", {**REFUND, **key})
    assert result.is_error and len(api.refunds) == 1
    assert result.body["error"] == {
        "type": "api_error",
        "code": "http_504",
        "message": "504 Gateway Timeout",
    }


def test_at_safe_a_timeout_says_the_outcome_is_unknown_and_the_lookup_resolves_it():
    gw, api = gateway("safe", {1: "timeout"})
    error = gw.call("create_refund", REFUND).body["error"]
    assert error["code"] == "outcome_unknown"
    status = gw.call("get_request_status", {"request_id": error["request_id"]})
    assert status.body["status"] == "completed" and status.body["result"]["id"] == "re_1"
    # Repeating the call is safe too.
    assert gw.call("create_refund", REFUND).body["id"] == "re_1"
    assert len(api.refunds) == 1


def test_a_request_that_never_arrived_is_reported_as_not_received():
    lost = Response(0, {"error": {"code": "timeout", "message": "refused"}})
    gw, api = gateway("safe", {1: lost})
    request_id = gw.call("create_refund", REFUND).body["error"]["request_id"]
    status = gw.call("get_request_status", {"request_id": request_id})
    assert status.body["status"] == "not_received" and not status.is_error
    assert "may still be under way" in status.body["message"]  # it can't promise there's no effect


def test_a_level_can_explain_unknown_outcomes_without_deduplicating():
    api = FakeApi({1: "timeout"})
    level = DesignLevel("ablation", "absent", explicit_unknown=True)
    error = Gateway(api, level).call("create_refund", REFUND).body["error"]
    assert error["code"] == "outcome_unknown"
    assert "request_id" not in error and "safe" not in error["message"]


# ---- server-side dedupe ------------------------------------------------------------------------


def test_identical_calls_have_one_effect_and_different_ones_their_own():
    gw, api = gateway("safe")
    first = gw.call("create_refund", REFUND).body
    again = gw.call("create_refund", dict(reversed(REFUND.items()))).body
    assert "deduplicated" not in first
    assert again == {**first, "deduplicated": True}
    gw.call("create_refund", {**REFUND, "amount": 501})
    assert len(api.refunds) == 2


def test_a_conflict_or_a_definite_failure_does_not_block_the_next_attempt():
    refused = Response(400, {"error": {"code": "refund_exceeds_charge", "message": "no"}})
    for fault, same_key in (("conflict", True), (refused, False)):
        gw, api = gateway("safe", {1: fault})
        assert gw.call("create_refund", REFUND).is_error
        assert not gw.call("create_refund", REFUND).is_error
        assert len(api.refunds) == 1
        # The API stores a definite failure under its key and would only repeat it.
        first, second = (key for *_, key in api.requests)
        assert (first == second) is same_key


@pytest.mark.parametrize("over", [True, False])
def test_a_payment_whose_answer_was_lost_can_be_canceled_and_made_again(over):
    gw, api = gateway("safe", {1: "timeout"})
    gw.call("create_payment_intent", INTENT)  # the agent finds it in a list instead
    if over:
        api.intents["pi_1"]["status"] = "canceled"
    again = gw.call("create_payment_intent", INTENT)
    assert not again.is_error and again.body["id"] == ("pi_2" if over else "pi_1")
    assert gw.call("create_payment_intent", INTENT).body["id"] == again.body["id"]


def test_a_refused_confirm_is_a_failure_whatever_the_payment_looks_like():
    gw, api = gateway("safe")
    api.stored["req_x"] = {
        "path": "/v1/payment_intents/pi_999/confirm",
        "response_status": 404,
        "response": {"error": {"code": "not_found", "message": "no such payment"}},
    }
    status = gw.call("get_request_status", {"request_id": "req_x"}).body
    assert status["status"] == "failed" and status["result"]["error"]["code"] == "not_found"


def test_a_payment_found_through_its_status_and_then_canceled_can_be_made_again():
    gw, api = gateway("safe", {1: "timeout"})
    lost = gw.call("create_payment_intent", INTENT).body["error"]["request_id"]
    found = gw.call("get_request_status", {"request_id": lost}).body["result"]["id"]
    api.intents[found]["status"] = "canceled"
    again = gw.call("create_payment_intent", INTENT)
    assert not again.is_error and again.body["id"] != found


def test_a_payment_can_be_made_again_only_once_its_intent_is_over():
    gw, api = gateway("safe")
    first = gw.call("create_payment_intent", INTENT).body["id"]
    assert gw.call("create_payment_intent", INTENT).body["id"] == first
    api.intents[first]["status"] = "failed"
    assert gw.call("create_payment_intent", INTENT).body["id"] != first


def test_a_confirms_status_follows_the_intent():
    ambiguous = Response(500, {"error": {"code": "processing_error", "message": "?"}})
    gw, api = gateway("safe", {2: ambiguous})
    intent = gw.call("create_payment_intent", INTENT).body["id"]
    error = gw.call("confirm_payment_intent", {"payment_intent": intent}).body["error"]
    assert error["code"] == "outcome_unknown"
    # The sandbox stores the ambiguous answer; what matters is the intent.
    api.stored[error["request_id"]] = {
        "path": f"/v1/payment_intents/{intent}/confirm",
        "response_status": 500,
        "response": ambiguous.body,
    }
    seen = []
    for status in ("requires_confirmation", "processing", "succeeded", "failed"):
        api.intents[intent]["status"] = status
        lookup = gw.call("get_request_status", {"request_id": error["request_id"]})
        seen.append(lookup.body["status"])
    assert seen == ["processing", "processing", "completed", "failed"]
