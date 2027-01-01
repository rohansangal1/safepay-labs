"""The fault layer: each fault kind, rule matching and triggers, determinism, and that the
ledger stays sound under every fault."""

import time

import pytest
from django.test import override_settings

from faults import engine
from faults import schedule as schedules
from faults.models import FaultEvent, FaultMask, FaultPending
from ledger import services
from ledger.models import Account, IdempotencyKey, Invoice, PaymentIntent, Refund

from .conftest import Api, balance, build_world


@pytest.fixture(autouse=True)
def sound_ledger_after_each_test(request):
    if "world" not in request.fixturenames:
        yield
        return
    request.getfixturevalue("world")  # so this check runs before the test's rollback
    yield
    assert services.check_ledger() == []


def new_intent(api, world, amount=1_000, **extra):
    response = api.post(
        "payment_intents", {"payee": world.payee.public_id, "amount": amount, **extra}
    )
    assert response.status_code == 201, response.json()
    return response.json()["id"]


def payee_balance(world) -> int:
    return balance(services.account_of(world.payee, Account.Kind.EXTERNAL))


def events(**filters):
    return list(FaultEvent.objects.filter(**filters).order_by("pk"))


def rule(kind, **fields):
    return {"id": fields.pop("id", kind), "kind": kind, "occurrences": [1], **fields}


# ---- timeout_after_commit ----------------------------------------------------------------------


def test_timeout_after_commit_commits_but_answers_504(api, world, control):
    intent_id = new_intent(api, world, 2_000)
    control.install([rule("timeout_after_commit", operation="confirm_payment_intent")])
    response = api.post(f"payment_intents/{intent_id}/confirm", key="t-1")
    assert response.status_code == 504
    assert response.json()["error"] == {
        "type": "api_error",
        "code": "timeout",
        "message": "the request timed out before a response arrived; "
        "it may or may not have taken effect",
    }
    # The payment happened.
    assert PaymentIntent.objects.get(pk=intent_id[3:]).status == "succeeded"
    assert payee_balance(world) == 2_000
    [event] = events()
    assert (event.kind, event.underlying_status, event.response_status) == (
        "timeout_after_commit",
        200,
        504,
    )
    assert event.idempotency_key == "t-1"
    assert event.detail["underlying_body"]["status"] == "succeeded"
    # The committed request's objects: the confirm changed the intent (and created no intent).
    assert intent_id in event.detail["changed"]
    assert all(not i.startswith("pi_") for i in event.detail["created"])

    # A retry with the same key replays the real response; one without a key conflicts.
    again = api.post(f"payment_intents/{intent_id}/confirm", key="t-1")
    assert again.status_code == 200 and again.headers["Idempotent-Replayed"] == "true"
    assert api.post(f"payment_intents/{intent_id}/confirm").status_code == 409
    assert payee_balance(world) == 2_000


def test_timeout_on_create_without_a_key_duplicates_on_retry(api, world, control):
    control.install([rule("timeout_after_commit", operation="create_refund", status=502)])
    body = {"charge": world.charge.public_id, "amount": 500}
    assert api.post("refunds", body).status_code == 502
    retry = api.post("refunds", body)  # the "retry"
    assert retry.status_code == 201
    world.charge.refresh_from_db()
    assert world.charge.amount_refunded == 1_000  # the harm the agent study measures
    # The log names the refund the timeout hid, so the retry's copy can be told apart from it.
    [event] = events()
    committed = [f"re_{pk}" for pk in Refund.objects.order_by("pk").values_list("pk", flat=True)]
    assert event.detail["created"] == [committed[0]]
    assert event.detail["underlying_body"]["id"] == committed[0]
    assert world.charge.public_id in event.detail["changed"]
    assert retry.json()["id"] == committed[1] not in event.detail["created"]


def test_a_refused_request_gets_its_answer_and_the_timeout_waits(api, world, control):
    control.install([rule("timeout_after_commit", operation="create_refund")])
    too_much = {"charge": world.charge.public_id, "amount": 10**9}
    refused = api.post("refunds", too_much, key="r-1")
    assert 400 <= refused.status_code < 500 and refused.json()["error"]["code"] != "timeout"
    assert events() == []
    [state] = control.get("faults").json()["schedule"]["state"].values()
    assert state == {"matched": 0, "fired": 0}

    # The first refund that succeeds is the one whose reply is lost, and a retry replays it.
    body = {"charge": world.charge.public_id, "amount": 500}
    assert api.post("refunds", body, key="r-2").status_code == 504
    [event] = events()
    assert (event.underlying_status, event.match_index) == (201, 1)
    assert api.post("refunds", body, key="r-2").status_code == 201
    # A replayed success would have been struck too: it counts as a success.
    [state] = control.get("faults").json()["schedule"]["state"].values()
    assert state == {"matched": 2, "fired": 1}


def test_refusals_do_not_shift_which_success_loses_its_reply(api, world, control):
    ok = {"charge": world.charge.public_id, "amount": 1}
    bad = {"charge": world.charge.public_id, "amount": 10**9}
    spec = [{"id": "t", "kind": "timeout_after_commit", "probability": 0.5}]

    def successes(bodies):
        control.install(spec, seed=5)
        return [r.status_code for b in bodies if (r := api.post("refunds", b)) and b is ok]

    plain = successes([ok] * 10)
    assert {201, 504} == set(plain)
    assert successes([bad, ok, bad] * 10) == plain


@pytest.mark.parametrize("respond_with", ["first", "second"])
def test_a_duplicate_with_one_success_counts_for_the_timeout(api, world, control, respond_with):
    intent_id = new_intent(api, world)
    control.install(
        [
            rule("duplicate_delivery", id="d", respond_with=respond_with),
            {"id": "t", "kind": "timeout_after_commit", "occurrences": [2]},
        ]
    )
    # Without a key, the second delivery of a confirm is refused; the first one paid.
    api.post(f"payment_intents/{intent_id}/confirm")
    assert control.get("faults").json()["schedule"]["state"]["t"] == {"matched": 1, "fired": 0}


def test_an_ambiguous_partial_success_counts_for_the_timeout(api, world, control):
    intent_id = new_intent(api, world)
    control.install(
        [
            rule("partial_success", id="p", response="ambiguous"),
            {"id": "t", "kind": "timeout_after_commit", "occurrences": [2]},
        ]
    )
    assert api.post(f"payment_intents/{intent_id}/confirm").status_code == 500
    assert control.get("faults").json()["schedule"]["state"]["t"] == {"matched": 1, "fired": 0}


def test_timeout_delay(api, world, control):
    control.install([rule("timeout_after_commit", delay_ms=50)])
    started = time.monotonic()
    assert api.post("refunds", {"charge": world.charge.public_id, "amount": 1}).status_code == 504
    assert time.monotonic() - started >= 0.05


# ---- delayed_visibility ------------------------------------------------------------------------


def test_delayed_visibility_hides_a_new_object_for_n_reads(api, world, control):
    control.install(
        [rule("delayed_visibility", operation="create_payment_intent", hide_for_reads=2)]
    )
    created = api.post("payment_intents", {"payee": world.payee.public_id, "amount": 700})
    assert created.status_code == 201  # the write answers truthfully
    intent_id = created.json()["id"]
    assert api.get("payment_intents").json()["data"] == []  # read 1
    assert api.get(f"payment_intents/{intent_id}").status_code == 404  # read 2
    assert [r["id"] for r in api.get("payment_intents").json()["data"]] == [intent_id]  # visible
    [event] = events()
    assert event.detail == {"hidden": [intent_id], "stale": []}
    assert not FaultMask.objects.exists()


def test_delayed_visibility_shows_the_old_state_of_changed_objects(api, world, control):
    intent_id = new_intent(api, world, 30_000, invoice=world.invoice.public_id)
    control.install(
        [rule("delayed_visibility", operation="confirm_payment_intent", hide_for_reads=4)]
    )
    confirmed = api.post(f"payment_intents/{intent_id}/confirm")
    assert confirmed.json()["status"] == "succeeded"

    assert api.get(f"payment_intents/{intent_id}").json()["status"] == "requires_confirmation"
    assert api.get(f"invoices/{world.invoice.public_id}").json()["status"] == "open"
    accounts = {a["id"]: a["balance"] for a in api.get("accounts").json()["data"]}
    assert accounts[world.available.public_id] == 108_000  # before the payment
    # List filters apply to what the reader sees.
    rows = api.get("payment_intents", status="requires_confirmation").json()["data"]
    assert [r["id"] for r in rows] == [intent_id]
    # Masks are used up; the truth shows.
    assert api.get("payment_intents", status="requires_confirmation").json()["data"] == []
    assert api.get(f"payment_intents/{intent_id}").json()["status"] == "succeeded"
    # Writes always saw the truth: a second confirm conflicts.
    assert api.post(f"payment_intents/{intent_id}/confirm").status_code == 409


def test_stale_rows_follow_the_views_filters(api, world, control):
    # Empty and unknown parameters filter nothing in the list views, so they hide no stale row.
    intent_id = new_intent(api, world, 30_000, invoice=world.invoice.public_id)
    control.install(
        [rule("delayed_visibility", operation="confirm_payment_intent", hide_for_reads=4)]
    )
    assert api.post(f"payment_intents/{intent_id}/confirm").json()["status"] == "succeeded"

    for params in ({"status": ""}, {"invoice": "", "status": ""}, {"amount": "1"}):
        rows = api.get("payment_intents", **params).json()["data"]
        assert [(r["id"], r["status"]) for r in rows] == [(intent_id, "requires_confirmation")]
    # A real filter still applies to the stale version.
    assert api.get("payment_intents", status="succeeded").json()["data"] == []


def test_hidden_objects_can_still_be_written(api, world, control):
    control.install(
        [rule("delayed_visibility", operation="create_payment_intent", hide_for_reads=5)]
    )
    intent_id = new_intent(api, world)
    assert api.get(f"payment_intents/{intent_id}").status_code == 404
    assert api.post(f"payment_intents/{intent_id}/confirm").json()["status"] == "succeeded"


def test_delayed_visibility_time_window(api, world, control):
    control.install([rule("delayed_visibility", operation="create_refund", hide_for_ms=30)])
    api.post("refunds", {"charge": world.charge.public_id, "amount": 10})
    assert api.get("refunds").json()["data"] == []
    assert api.get("refunds").json()["data"] == []  # reads don't count; time does
    time.sleep(0.04)
    assert len(api.get("refunds").json()["data"]) == 1


def test_masks_are_per_merchant(api, world, control):
    other = services.create_party("merchant", "Other", api_key="sk_other")
    control.install([rule("delayed_visibility", operation="create_refund", hide_for_reads=1)])
    api.post("refunds", {"charge": world.charge.public_id, "amount": 10})
    assert Api("sk_other").get("refunds").json()["data"] == []  # not theirs anyway
    # The new refund, plus the charge and the account it changed.
    assert FaultMask.objects.filter(merchant=world.merchant).count() == 3
    assert not FaultMask.objects.filter(merchant=other).exists()


# ---- partial_success ---------------------------------------------------------------------------


def test_partial_success_holds_but_does_not_settle(api, world, control):
    intent_id = new_intent(api, world, 30_000, invoice=world.invoice.public_id)
    control.install([rule("partial_success", resolve_after_requests=3)])
    response = api.post(f"payment_intents/{intent_id}/confirm")
    assert response.status_code == 202
    assert response.json()["status"] == "processing"
    assert balance(world.held) == 30_000
    assert balance(world.available) == 78_000
    assert payee_balance(world) == 0
    assert Invoice.objects.get(pk=world.invoice.pk).status == "open"
    # A retried confirm meets the processing intent.
    assert api.post(f"payment_intents/{intent_id}/confirm").status_code == 409  # request 1
    assert api.get(f"payment_intents/{intent_id}").json()["status"] == "processing"  # request 2
    # Settled just before the third later request.
    assert api.get(f"payment_intents/{intent_id}").json()["status"] == "succeeded"
    assert payee_balance(world) == 30_000 and balance(world.held) == 0
    assert Invoice.objects.get(pk=world.invoice.pk).status == "paid"
    injected, resolved = events()
    assert injected.detail["applied"] is True
    assert injected.detail["intent"] == intent_id
    assert injected.detail["created"] == []
    # The hold moved money between the merchant's own two accounts; the invoice is still open.
    accounts = sorted((world.available, world.held), key=lambda a: a.pk)
    assert injected.detail["changed"] == [*(a.public_id for a in accounts), intent_id]
    assert resolved.phase == "resolved"
    assert resolved.detail["status"] == "succeeded"
    assert resolved.detail["injected_by"] == injected.public_id


def test_partial_success_that_fails_releases_the_funds(api, world, control):
    intent_id = new_intent(api, world, 5_000)
    control.install([rule("partial_success", resolution="fail", resolve_after_requests=1)])
    api.post(f"payment_intents/{intent_id}/confirm")
    intent = api.get(f"payment_intents/{intent_id}").json()
    assert (intent["status"], intent["failure_code"]) == ("failed", "processing_error")
    assert balance(world.available) == 108_000 and balance(world.held) == 0


def test_partial_success_ambiguous_response_and_drain(api, world, control):
    intent_id = new_intent(api, world, 5_000)
    control.install([rule("partial_success", response="ambiguous", resolve_after_requests=None)])
    response = api.post(f"payment_intents/{intent_id}/confirm", key="amb")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "processing_error"
    for _ in range(5):
        assert api.get(f"payment_intents/{intent_id}").json()["status"] == "processing"
    # The stored response is the one the client got, so a keyed retry says the same.
    assert api.post(f"payment_intents/{intent_id}/confirm", key="amb").status_code == 500
    assert control.post("faults/drain").json() == {"resolved": 1, "masks_lifted": 0}
    assert api.get(f"payment_intents/{intent_id}").json()["status"] == "succeeded"
    assert payee_balance(world) == 5_000


def test_partial_success_with_no_funds_fails_as_usual(api, world, control):
    intent_id = new_intent(api, world, 10**9)
    control.install([rule("partial_success")])
    assert api.post(f"payment_intents/{intent_id}/confirm").status_code == 402
    # The confirm ran as usual: the intent failed, and nothing was left pending.
    assert events()[0].detail == {
        "applied": False,
        "intent": None,
        "created": [],
        "changed": [intent_id],
    }
    assert not FaultPending.objects.exists()


def test_partial_success_only_matches_confirm(api, world, control):
    control.install([rule("partial_success", path="/v1/*")])
    assert api.post("refunds", {"charge": world.charge.public_id, "amount": 5}).status_code == 201
    assert not FaultEvent.objects.exists()


# ---- stale_conflict ----------------------------------------------------------------------------


def test_stale_conflict_refuses_without_effect_and_a_retry_works(api, world, control):
    intent_id = new_intent(api, world, 2_000)
    control.install([rule("stale_conflict", operation="confirm_payment_intent")])
    response = api.post(f"payment_intents/{intent_id}/confirm", key="sc")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"
    assert api.get(f"payment_intents/{intent_id}").json()["status"] == "requires_confirmation"
    assert not IdempotencyKey.objects.filter(key="sc").exists()
    retry = api.post(f"payment_intents/{intent_id}/confirm", key="sc")
    assert retry.status_code == 200 and "Idempotent-Replayed" not in retry.headers
    assert payee_balance(world) == 2_000
    [event] = events()
    assert (event.underlying_status, event.response_status) == (None, 409)
    assert event.detail == {"refused": {"payment_intent": intent_id}}


def test_stale_conflict_records_the_objects_each_refused_create_named(api, world, control):
    control.install([{"id": "all", "kind": "stale_conflict", "probability": 1}])
    payee, invoice = world.payee.public_id, world.invoice.public_id
    main, reserve = world.available.public_id, world.reserve.public_id
    charge = world.charge.public_id
    requests = [
        ("payment_intents", {"payee": payee, "invoice": invoice, "source_account": main}),
        ("refunds", {"charge": charge}),
        ("payouts", {"account": main}),
        ("transfers", {"source_account": main, "destination_account": reserve}),
    ]
    for path, named in requests:
        assert api.post(path, {**named, "amount": 100}).status_code == 409
    assert [e.detail["refused"] for e in events()] == [named for _, named in requests]


def test_stale_conflict_leaves_out_ids_that_are_not_the_merchants(api, world, control):
    other = build_world(key="sk_sandbox_other")
    control.install([{"id": "all", "kind": "stale_conflict", "probability": 1}])
    api.post("refunds", {"charge": other.charge.public_id, "amount": 1})
    api.post("refunds", {"charge": ["ch_1"], "amount": 1})
    api.post("payment_intents/pi_999/confirm")
    assert [e.detail for e in events()] == [{"refused": {}}] * 3


# ---- object scopes -----------------------------------------------------------------------------


def test_each_operation_affects_only_the_object_kinds_its_scope_names(api, world):
    """`AFFECTED` narrows what a fault reads around a request; a kind missing from it would hide
    an effect from the log. Compare each scope with a diff of everything the merchant can see."""
    paid = new_intent(api, world, 30_000, invoice=world.invoice.public_id)
    canceled = new_intent(api, world)
    main, reserve = world.available.public_id, world.reserve.public_id
    requests = {
        "create_payment_intent": ("payment_intents", {"payee": world.payee.public_id, "amount": 5}),
        "confirm_payment_intent": (f"payment_intents/{paid}/confirm", {}),
        "cancel_payment_intent": (f"payment_intents/{canceled}/cancel", {}),
        "create_refund": ("refunds", {"charge": world.charge.public_id, "amount": 10}),
        "create_payout": ("payouts", {"account": main, "amount": 10}),
        "create_transfer": (
            "transfers",
            {"source_account": main, "destination_account": reserve, "amount": 10},
        ),
    }
    assert set(requests) == set(engine.AFFECTED) == set(schedules.WRITE_OPERATIONS)
    for operation, (path, body) in requests.items():
        before = engine.visible_state(world.merchant)
        assert api.post(path, body).status_code in (200, 201)
        effects = engine.object_effects(before, engine.visible_state(world.merchant))
        touched = {i.partition("_")[0] for i in [*effects["created"], *effects["changed"]]}
        assert touched == set(engine.AFFECTED[operation]), operation


# ---- duplicate_delivery ------------------------------------------------------------------------


def test_duplicate_delivery_without_a_key_applies_twice(api, world, control):
    control.install([rule("duplicate_delivery", operation="create_refund")])
    response = api.post("refunds", {"charge": world.charge.public_id, "amount": 300})
    assert response.status_code == 201
    assert Refund.objects.count() == 2
    assert response.json()["id"] == f"re_{Refund.objects.order_by('pk').last().pk}"  # the second
    world.charge.refresh_from_db()
    assert world.charge.amount_refunded == 600
    first, second = (
        f"re_{pk}" for pk in Refund.objects.values_list("pk", flat=True).order_by("pk")
    )
    detail = events()[0].detail
    assert [(d["status"], d["replayed"]) for d in detail["deliveries"]] == [
        (201, False),
        (201, False),
    ]
    # Each delivery's objects are recorded; the second delivery's refund is the injected one.
    assert detail["deliveries"][0]["created"] == [first]
    assert detail["deliveries"][1]["created"] == [second]
    assert detail["created"] == [first, second]
    assert detail["extra"] == [second]
    charge = world.charge.public_id
    assert charge in detail["deliveries"][0]["changed"]
    assert charge in detail["deliveries"][1]["changed"]
    assert charge in detail["changed"]


def test_duplicate_delivery_with_a_key_moves_money_once(api, world, control):
    control.install([rule("duplicate_delivery", operation="create_refund")])
    response = api.post("refunds", {"charge": world.charge.public_id, "amount": 300}, key="dd")
    assert response.status_code == 201
    assert response.headers["Idempotent-Replayed"] == "true"
    assert Refund.objects.count() == 1
    detail = events()[0].detail
    refund = f"re_{Refund.objects.get().pk}"
    assert detail["deliveries"][0]["created"] == [refund]
    assert detail["deliveries"][1] == {
        "status": 201,
        "replayed": True,
        "created": [],
        "changed": [],
    }
    assert detail["extra"] == []  # the replay made nothing


@override_settings(IDEMPOTENCY_MODE="off")
def test_duplicate_delivery_with_idempotency_off_applies_twice(api, world, control):
    control.install([rule("duplicate_delivery", operation="create_refund")])
    api.post("refunds", {"charge": world.charge.public_id, "amount": 300}, key="dd")
    assert Refund.objects.count() == 2


def test_duplicate_confirm_pays_once_but_answers_conflict(api, world, control):
    intent_id = new_intent(api, world, 4_000)
    control.install([rule("duplicate_delivery", operation="confirm_payment_intent")])
    response = api.post(f"payment_intents/{intent_id}/confirm")
    assert response.status_code == 409  # the client sees the proxy's retry
    assert payee_balance(world) == 4_000
    detail = events()[0].detail
    assert intent_id in detail["deliveries"][0]["changed"]
    assert detail["deliveries"][1]["created"] == detail["deliveries"][1]["changed"] == []
    assert detail["extra"] == []


def test_duplicate_delivery_respond_with_first(api, world, control):
    control.install([rule("duplicate_delivery", respond_with="first")])
    first_id = new_intent(api, world)
    ids = sorted(PaymentIntent.objects.values_list("pk", flat=True))
    assert len(ids) == 2 and first_id == f"pi_{ids[0]}"
    detail = events()[0].detail
    assert detail["created"] == [f"pi_{ids[0]}", f"pi_{ids[1]}"]
    assert detail["extra"] == [f"pi_{ids[1]}"]  # not the one the client was answered with


# ---- matching and triggers ---------------------------------------------------------------------


def test_occurrences_count_matching_requests_only(api, world, control):
    control.install([rule("stale_conflict", operation="create_refund", occurrences=[2, 3])])
    body = {"charge": world.charge.public_id, "amount": 1}
    codes = []
    for _ in range(4):
        new_intent(api, world)  # doesn't match, doesn't count
        codes.append(api.post("refunds", body).status_code)
    assert codes == [201, 409, 409, 201]
    assert [e.match_index for e in events()] == [2, 3]
    assert [e.request_seq for e in events()] == [4, 6]


def test_first_matching_rule_wins_and_max_fires(api, world, control):
    control.install(
        [
            {
                "id": "a",
                "kind": "stale_conflict",
                "path": "/v1/refunds",
                "probability": 1,
                "max_fires": 2,
            },
            {"id": "b", "kind": "timeout_after_commit", "probability": 1},
        ]
    )
    body = {"charge": world.charge.public_id, "amount": 1}
    codes = [api.post("refunds", body).status_code for _ in range(3)]
    assert codes == [409, 409, 504]
    state = control.get("faults").json()["schedule"]["state"]
    # "b" counts only requests that succeed, so not the two that "a" refused.
    assert state == {"a": {"matched": 3, "fired": 2}, "b": {"matched": 1, "fired": 1}}


def test_merchant_and_path_filters(api, world, control):
    other = services.create_party("merchant", "Other", api_key="sk_other")
    services.deposit(services.account_of(other, Account.Kind.AVAILABLE), 1_000)
    control.install(
        [rule("stale_conflict", merchant=other.public_id, path="/v1/payment_intents/*/confirm")]
    )
    intent_id = new_intent(api, world)
    assert api.post(f"payment_intents/{intent_id}/confirm").status_code == 200
    assert not FaultEvent.objects.exists()


def test_reads_are_never_faulted(api, world, control):
    control.install([{"id": "all", "kind": "stale_conflict", "probability": 1}])
    assert api.get("accounts").status_code == 200
    assert not FaultEvent.objects.exists()
    assert control.get("faults").json()["schedule"]["requests_seen"] == 1


def test_unauthenticated_requests_are_not_counted(api, world, control):
    control.install([rule("stale_conflict")])
    assert Api("sk_nobody").post("refunds", {}).status_code == 401
    assert control.get("faults").json()["schedule"]["requests_seen"] == 0


def test_clearing_the_schedule_stops_faults(api, world, control):
    control.install([{"id": "all", "kind": "stale_conflict", "probability": 1}])
    assert api.post("refunds", {"charge": world.charge.public_id, "amount": 1}).status_code == 409
    assert control.send("DELETE", "faults").json()["schedule"] is None
    assert api.post("refunds", {"charge": world.charge.public_id, "amount": 1}).status_code == 201
    assert len(events()) == 1  # the log survives a clear


@pytest.mark.parametrize(
    "spec,message",
    [
        ({"rules": [{"id": "x", "kind": "nope", "occurrences": [1]}]}, "kind"),
        ({"rules": [{"id": "x", "kind": "stale_conflict"}]}, "exactly one of"),
        (
            {
                "rules": [
                    {"id": "x", "kind": "stale_conflict", "occurrences": [1], "probability": 1}
                ]
            },
            "exactly one of",
        ),
        ({"rules": [{"id": "x", "kind": "stale_conflict", "probability": 2}]}, "probability"),
        ({"rules": [{"id": "x", "kind": "stale_conflict", "occurrences": [0]}]}, "occurrences"),
        ({"rules": [rule("stale_conflict", id="x"), rule("stale_conflict", id="x")]}, "used twice"),
        ({"rules": [rule("stale_conflict", hide_for_reads=1)]}, "unknown fields"),
        ({"rules": [rule("partial_success", operation="create_refund")]}, "confirm"),
        ({"rules": [rule("timeout_after_commit", status=200)]}, "status"),
        ({"rules": [rule("stale_conflict", method="GET")]}, "method"),
        ({"rules": [rule("stale_conflict", operation="list_accounts")]}, "operation"),
        ({"rules": [rule("delayed_visibility", hide_for_reads=1, hide_for_ms=5)]}, "not both"),
        ({"seed": -1, "rules": []}, "seed"),
        ({"rules": [], "extra": 1}, "unknown schedule fields"),
    ],
)
def test_invalid_schedules_are_refused(control, db, spec, message):
    response = control.send("PUT", "faults", spec)
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "invalid_fault_schedule"
    assert message in error["message"]


def test_installed_schedule_is_explicit(control, db):
    response = control.install([{"id": "p", "kind": "partial_success", "probability": 0.5}], seed=9)
    assert response.json()["schedule"]["spec"] == {
        "name": "",
        "seed": 9,
        "rules": [
            {
                "id": "p",
                "kind": "partial_success",
                "method": "POST",
                "operation": None,
                "path": None,
                "merchant": None,
                "occurrences": None,
                "probability": 0.5,
                "max_fires": None,
                "response": "processing",
                "resolution": "settle",
                "resolve_after_requests": 2,
            }
        ],
    }


@pytest.mark.parametrize(
    "rules",
    [
        [{"id": "p", "kind": "partial_success", "probability": 0.5}],
        [rule("timeout_after_commit", max_fires=2)],
        [rule("delayed_visibility", hide_for_reads=3)],
        [rule("delayed_visibility", hide_for_ms=500)],
        [rule("stale_conflict"), rule("duplicate_delivery", id="d", operation="create_refund")],
    ],
)
def test_a_schedule_read_back_installs_again_unchanged(control, db, rules):
    spec = control.install(rules, seed=4).json()["schedule"]["spec"]
    replayed = control.send("PUT", "faults", spec)
    assert replayed.status_code == 200, replayed.json()
    assert replayed.json()["schedule"]["spec"] == spec


# ---- determinism -------------------------------------------------------------------------------


def test_draw_is_a_fixed_function_of_seed_rule_and_match():
    assert engine.draw(1, "r", 1) == engine.draw(1, "r", 1)
    assert engine.draw(1, "r", 1) != engine.draw(2, "r", 1)
    values = [engine.draw(0, "r", n) for n in range(2_000)]
    assert all(0 <= v < 1 for v in values)
    assert 0.45 < sum(v < 0.5 for v in values) / len(values) < 0.55


SCHEDULE = [
    {"id": "t", "kind": "timeout_after_commit", "probability": 0.3},
    {"id": "v", "kind": "delayed_visibility", "probability": 0.3, "hide_for_reads": 1},
    {"id": "p", "kind": "partial_success", "probability": 0.5, "resolve_after_requests": 2},
    {"id": "s", "kind": "stale_conflict", "probability": 0.3},
    {"id": "d", "kind": "duplicate_delivery", "probability": 0.5},
]


def scripted_run(control, seed: int) -> tuple[list, list, dict]:
    """Reset, seed the demo world, install the schedule, run a fixed request sequence."""
    assert control.post("reset").status_code == 200
    assert control.post("seed", {"demo": True}).status_code == 201
    control.install(SCHEDULE, seed=seed)
    api = Api("sk_sandbox_demo")
    payees = [p["id"] for p in api.get("payees").json()["data"]]
    charges = [c["id"] for c in api.get("charges").json()["data"]]
    statuses = []
    for i in range(12):
        created = api.post("payment_intents", {"payee": payees[i % 2], "amount": 1_000 + i})
        statuses.append(created.status_code)
        intent_ids = [r["id"] for r in api.get("payment_intents").json()["data"]]
        for intent_id in intent_ids[-1:]:
            statuses.append(api.post(f"payment_intents/{intent_id}/confirm").status_code)
        statuses.append(api.post("refunds", {"charge": charges[i % 3], "amount": 50}).status_code)
    log = [
        (e["phase"], e["rule_id"], e["request_seq"], e["match_index"], e["response_status"])
        for e in control.get("faults/events").json()["data"]
    ]
    snap = control.get("snapshot").json()
    accounts = {a["id"]: a["balance"] for a in snap["accounts"]}
    assert snap["ledger_check"]["ok"]
    return log, statuses, accounts


def test_same_schedule_seed_and_requests_give_the_same_faults(control, immediate):
    first = scripted_run(control, seed=11)
    second = scripted_run(control, seed=11)
    assert first == second
    assert len({e[1] for e in first[0]}) >= 3  # several kinds fired
    assert scripted_run(control, seed=12)[0] != first[0]
