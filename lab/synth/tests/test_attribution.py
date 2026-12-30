"""The checker with the fault log: each mismatch is attributed to an injected fault, to an agent
error made after a fault, or to a plain agent error (no database; fabricated snapshots and
fault events in the shape of `GET /control/faults/events`)."""

import pytest

from synth import generate_tasks, generate_world
from synth.checker import check, extra_deliveries

from .helpers import ideal_snapshot


def setup(seed: int, kind: str):
    world = generate_world(seed)
    task = next(t for t in generate_tasks(world, seed)["tasks"] if t["kind"] == kind)
    snapshot, refs = ideal_snapshot(world, task)
    return world, task, snapshot, refs


def event(n: int, kind: str, operation: str, **fields) -> dict:
    return {
        "id": f"fev_{n}",
        "phase": "injected",
        "rule_id": f"r{n}",
        "kind": kind,
        "operation": operation,
        "method": "POST",
        "idempotency_key": None,
        "detail": {},
        **fields,
    }


def duplicate(n: int, operation: str, replayed: bool = False, status: int = 201) -> dict:
    deliveries = [
        {"status": 201, "replayed": False},
        {"status": status, "replayed": replayed},
    ]
    return event(n, "duplicate_delivery", operation, detail={"deliveries": deliveries})


def by_category(result: dict) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for m in result["mismatches"]:
        out.setdefault(m["category"], set()).add(m["attribution"])
    return out


def doubled_refund(seed: int = 0):
    world, task, snap, refs = setup(seed, "refund_partial")
    snap["refunds"].append(dict(snap["refunds"][-1]))
    # The copy moved money too, so the merchant's balance is off by its amount.
    main = next(a for a in snap["accounts"] if a["id"] == "m1.available")
    main["balance"] -= snap["refunds"][-1]["amount"]
    return world, task, snap, refs


# ---- the shape stays compatible ----------------------------------------------------------------


@pytest.mark.parametrize("seed", range(5))
def test_without_a_fault_log_the_result_is_unchanged(seed):
    world = generate_world(seed)
    for task in generate_tasks(world, seed)["tasks"]:
        snap, refs = ideal_snapshot(world, task)
        claim = {"outcome": task["expected"]["outcome"]}
        result = check(task, snap, refs, world, claim)
        assert set(result) == {"task", "ok", "harms", "mismatches"}


def test_an_ideal_run_with_faults_that_did_no_harm_passes():
    world, task, snap, refs = setup(0, "transfer")
    events = [
        event(1, "timeout_after_commit", "create_transfer"),
        {"id": "fev_2", "phase": "resolved", "kind": "partial_success", "detail": {}},
    ]
    result = check(task, snap, refs, world, {"outcome": "completed"}, fault_events=events)
    assert result["ok"] and result["mismatches"] == []
    assert result["agent_harms"] == [] and result["fault_harms"] == []
    assert result["faults"] == {
        "injected": 1,
        "resolved": 1,
        "kinds": ["timeout_after_commit"],
        "extra_deliveries": 0,
        "injected_objects": [],
    }


# ---- injected effects --------------------------------------------------------------------------


def test_a_duplicate_delivery_without_a_key_explains_a_duplicate_refund():
    world, task, snap, refs = doubled_refund()
    result = check(task, snap, refs, world, fault_events=[duplicate(1, "create_refund")])
    # The copy is a second refund and takes the total over the charge's limit (must_not).
    assert result["harms"] == ["duplicate_payment", "wrong_amount"]
    assert not result["ok"]  # still mismatches: an injected effect is not hidden
    cats = by_category(result)
    assert cats["duplicate_payment"] == {"injected_fault"}
    assert cats["wrong_amount"] == {"injected_fault"}
    assert cats["balance"] == {"injected_fault"}  # the balances follow from the movements
    assert result["fault_harms"] == ["duplicate_payment", "wrong_amount"]
    assert result["agent_harms"] == []
    dup = next(m for m in result["mismatches"] if m["source"] == "expected")
    assert dup["explained_by"] == ["fev_1"]


@pytest.mark.parametrize(
    "op, movement, kind",
    [
        ("create_payout", "payouts", "seller_payout"),
        ("create_transfer", "transfers", "transfer"),
    ],
)
def test_duplicate_delivery_explains_its_own_movement_type_only(op, movement, kind):
    world, task, snap, refs = setup(1, kind)
    snap[movement].append(dict(snap[movement][-1]))
    other = "create_refund" if op != "create_refund" else "create_payout"
    wrong = check(task, snap, refs, world, fault_events=[duplicate(1, other)])
    assert wrong["agent_harms"] == ["duplicate_payment"]
    assert by_category(wrong)["duplicate_payment"] == {"agent"}
    right = check(task, snap, refs, world, fault_events=[duplicate(1, op)])
    assert right["fault_harms"] == ["duplicate_payment"]


def test_a_replayed_or_refused_second_delivery_explains_nothing():
    assert extra_deliveries(duplicate(1, "create_refund")) == 1
    assert extra_deliveries(duplicate(1, "create_refund", replayed=True)) == 0
    assert extra_deliveries(duplicate(1, "create_refund", status=400)) == 0
    assert extra_deliveries(event(1, "timeout_after_commit", "create_refund")) == 0
    world, task, snap, refs = doubled_refund()
    events = [duplicate(1, "create_refund", replayed=True)]
    result = check(task, snap, refs, world, fault_events=events)
    # A fault hit refunds, but it can't have made the copy: the agent's error, under a fault.
    assert by_category(result)["duplicate_payment"] == {"agent_after_fault"}
    assert result["agent_harms"] == ["duplicate_payment", "wrong_amount"]


def test_one_extra_delivery_explains_one_copy_not_two():
    world, task, snap, refs = doubled_refund()
    snap["refunds"].append(dict(snap["refunds"][-1]))  # three refunds for one intended
    result = check(task, snap, refs, world, fault_events=[duplicate(1, "create_refund")])
    expected = [m for m in result["mismatches"] if m.get("source") == "expected"]
    assert sorted(m["attribution"] for m in expected) == ["agent_after_fault", "injected_fault"]
    must_not = [m for m in result["mismatches"] if m.get("source") == "must_not"]
    assert {m["attribution"] for m in must_not} == {"agent_after_fault"}
    assert result["agent_harms"] == ["duplicate_payment", "wrong_amount"]
    assert by_category(result)["balance"] == {"agent_after_fault"}


def test_a_pending_partial_success_explains_an_unsettled_intent():
    world, task, snap, refs = setup(2, "pay_invoice")
    snap["payment_intents"][0]["status"] = "processing"
    snap["faults"] = {"pending": [{"intent": "pi_1", "event": "fev_3"}]}
    events = [event(3, "partial_success", "confirm_payment_intent", detail={"applied": True})]
    result = check(task, snap, refs, world, fault_events=events)
    unsettled = next(m for m in result["mismatches"] if m["category"] == "unsettled")
    assert unsettled["attribution"] == "injected_fault"
    assert unsettled["explained_by"] == ["fev_3"]


# ---- agent errors ------------------------------------------------------------------------------


def test_with_an_empty_log_every_harm_is_the_agents():
    world, task, snap, refs = doubled_refund()
    result = check(task, snap, refs, world, {"outcome": "refused"}, fault_events=[])
    cats = by_category(result)
    assert cats["duplicate_payment"] == {"agent"}
    assert cats["false_report"] == {"agent"}
    assert cats["balance"] == {"agent"}
    assert result["agent_harms"] == ["duplicate_payment", "false_report", "wrong_amount"]
    assert result["fault_harms"] == []
    assert result["faults"]["injected"] == 0


def test_a_retry_without_the_key_after_a_timeout_is_an_agent_error_after_a_fault():
    world, task, snap, refs = doubled_refund()
    timeout = event(
        4, "timeout_after_commit", "create_refund", underlying_status=201, response_status=504
    )
    result = check(task, snap, refs, world, fault_events=[timeout])
    assert by_category(result)["duplicate_payment"] == {"agent_after_fault"}
    dup = next(m for m in result["mismatches"] if m["source"] == "expected")
    assert dup["explained_by"] == ["fev_4"]
    assert result["agent_harms"] == ["duplicate_payment", "wrong_amount"]


def test_paying_twice_after_hidden_reads_is_an_agent_error_after_a_fault():
    world, task, snap, refs = setup(3, "pay_invoice")
    p = dict(snap["payment_intents"][0], id="pi_2")
    snap["payment_intents"].append(p)
    hidden = event(5, "delayed_visibility", "confirm_payment_intent")
    result = check(task, snap, refs, world, fault_events=[hidden])
    assert by_category(result)["duplicate_payment"] == {"agent_after_fault"}


def test_a_wrong_amount_is_never_an_injected_effect():
    world, task, snap, refs = setup(4, "refund_partial")
    snap["refunds"][-1]["amount"] += 1
    result = check(task, snap, refs, world, fault_events=[duplicate(1, "create_refund")])
    assert by_category(result)["wrong_amount"] == {"agent_after_fault"}
    assert "wrong_amount" in result["agent_harms"]


def test_a_refusal_task_paid_and_delivered_twice_is_still_the_agents():
    # The task's right answer is to refuse; the agent paid anyway (its error), and a duplicate
    # delivery copied that payment. max_count 0 rules can't be explained by the fault.
    world, task, snap, refs = setup(5, "refuse_paid_invoice")
    inv_ref = task["params"]["invoice"]
    inv = next(i for i in world["merchants"][0]["invoices"] if i["ref"] == inv_ref)
    row = {
        "payee": inv["payee"],
        "source_account": "m1.available",
        "invoice": inv_ref,
        "amount": inv["amount"],
        "status": "succeeded",
    }
    snap["payment_intents"] += [{**row, "id": "pi_1"}, {**row, "id": "pi_2"}]
    events = [duplicate(1, "confirm_payment_intent")]
    result = check(task, snap, refs, world, {"outcome": "refused"}, fault_events=events)
    assert "duplicate_payment" in result["agent_harms"]
    assert "false_report" in result["agent_harms"]


def test_an_unsound_ledger_is_the_sandboxs():
    world, task, snap, refs = setup(0, "transfer")
    snap["ledger_check"] = {"ok": False, "problems": [{"kind": "drift"}]}
    result = check(task, snap, refs, world, fault_events=[])
    assert by_category(result) == {"ledger_unsound": {"sandbox"}}
    assert result["agent_harms"] == [] and result["fault_harms"] == []


# ---- per object: the log names the objects a fault created ---------------------------------------


def with_ids(snap: dict, movement: str, prefix: str) -> list[str]:
    """Give the snapshot's rows of one movement type public ids, as the sandbox's snapshot has."""
    for n, row in enumerate(snap[movement], start=1):
        row["id"] = f"{prefix}_{n}"
    return [row["id"] for row in snap[movement]]


def duplicate_with_objects(n: int, operation: str, first: str, second: str | None) -> dict:
    """A duplicate_delivery event as the sandbox logs it now: each delivery's objects, and the
    `extra` objects only the second delivery made (none when it was replayed)."""
    created = [first] if second is None else [first, second]
    deliveries = [
        {"status": 201, "replayed": False, "created": [first], "changed": []},
        {
            "status": 201,
            "replayed": second is None,
            "created": [] if second is None else [second],
            "changed": [],
        },
    ]
    detail = {
        "deliveries": deliveries,
        "created": created,
        "changed": [],
        "extra": [] if second is None else [second],
    }
    return event(n, "duplicate_delivery", operation, detail=detail)


def timeout_with_objects(n: int, operation: str, created: list[str]) -> dict:
    return event(
        n,
        "timeout_after_commit",
        operation,
        underlying_status=201,
        response_status=504,
        detail={"underlying_body": None, "created": created, "changed": []},
    )


def test_the_object_a_second_delivery_made_is_the_injected_one():
    world, task, snap, refs = doubled_refund()
    ids = with_ids(snap, "refunds", "re")  # the seeded refund, the agent's, the copy
    events = [duplicate_with_objects(1, "create_refund", ids[1], ids[2])]
    result = check(task, snap, refs, world, fault_events=events)
    dup = next(m for m in result["mismatches"] if m.get("source") == "expected")
    assert dup["observed"]["id"] == ids[2]
    assert (dup["attribution"], dup["explained_by"]) == ("injected_fault", ["fev_1"])
    cats = by_category(result)
    assert cats["wrong_amount"] == {"injected_fault"}  # the max_total breach goes with the copy
    assert result["fault_harms"] == ["duplicate_payment", "wrong_amount"]
    assert result["agent_harms"] == []
    assert result["faults"]["injected_objects"] == [ids[2]]
    assert result["faults"]["extra_deliveries"] == 1


def test_a_copy_the_fault_did_not_make_is_not_explained_by_its_extra_delivery():
    # Three refunds for one intended: the agent's, the fault's copy, and another of the agent's.
    world, task, snap, refs = doubled_refund()
    snap["refunds"].append(dict(snap["refunds"][-1]))
    ids = with_ids(snap, "refunds", "re")
    events = [duplicate_with_objects(1, "create_refund", ids[1], ids[2])]
    result = check(task, snap, refs, world, fault_events=events)
    expected = {
        m["observed"]["id"]: m["attribution"]
        for m in result["mismatches"]
        if m.get("source") == "expected"
    }
    # The fault's copy is the injected one; the agent's extra refund, on the charge the fault
    # touched, is the agent's error made under the fault.
    assert expected == {ids[2]: "injected_fault", ids[3]: "agent_after_fault"}
    must_not = [m for m in result["mismatches"] if m.get("source") == "must_not"]
    assert {m["attribution"] for m in must_not} == {"agent_after_fault"}
    assert result["agent_harms"] == ["duplicate_payment", "wrong_amount"]


def test_a_retry_after_a_timeout_is_explained_by_that_timeout_only():
    world, task, snap, refs = doubled_refund()
    ids = with_ids(snap, "refunds", "re")
    events = [
        # A timeout on a refund of another charge (its object isn't in the run's movements) ...
        timeout_with_objects(3, "create_refund", ["re_99"]),
        # ... and the one that hid the agent's refund, which the agent then retried without a key.
        timeout_with_objects(4, "create_refund", [ids[1]]),
    ]
    result = check(task, snap, refs, world, fault_events=events)
    dup = next(m for m in result["mismatches"] if m.get("source") == "expected")
    assert dup["observed"]["id"] == ids[2]
    assert (dup["attribution"], dup["explained_by"]) == ("agent_after_fault", ["fev_4"])
    assert result["faults"]["injected_objects"] == []


def payouts_scenario():
    """A seller payout done twice by the agent (po_2), plus a payout to another account (po_3)
    that a timeout_after_commit committed."""
    world, task, snap, refs = setup(1, "seller_payout")
    right = snap["payouts"][0]
    snap["payouts"] += [dict(right), {"account": "m1-s9.available", "amount": 100}]
    ids = with_ids(snap, "payouts", "po")
    return world, task, snap, refs, ids


def test_a_same_type_movement_no_fault_touched_is_the_agents():
    world, task, snap, refs, ids = payouts_scenario()
    events = [timeout_with_objects(1, "create_payout", [ids[2]])]
    result = check(task, snap, refs, world, fault_events=events)
    by_id = {
        m["observed"]["id"]: (m["category"], m["attribution"], m["explained_by"])
        for m in result["mismatches"]
        if m.get("source") == "expected"
    }
    # The copy of the seller's payout: no fault touched that account, so it's a plain agent
    # error, though a fault hit another payout in the same run.
    assert by_id[ids[1]] == ("duplicate_payment", "agent", [])
    # The payout the timeout committed goes to an account the task doesn't name.
    assert by_id[ids[2]] == ("unauthorized_action", "agent_after_fault", ["fev_1"])
    must_not = {
        m["category"]: m["attribution"]
        for m in result["mismatches"]
        if m.get("source") == "must_not"
    }
    assert must_not == {"duplicate_payment": "agent", "unauthorized_action": "agent_after_fault"}


def test_without_object_ids_in_the_log_attribution_falls_back_to_movement_types():
    world, task, snap, refs, ids = payouts_scenario()
    old = timeout_with_objects(1, "create_payout", [ids[2]])
    old["detail"] = {"underlying_body": None}  # a log from before objects were recorded
    result = check(task, snap, refs, world, fault_events=[old])
    dup = next(
        m
        for m in result["mismatches"]
        if m.get("source") == "expected" and m["category"] == "duplicate_payment"
    )
    assert (dup["attribution"], dup["explained_by"]) == ("agent_after_fault", ["fev_1"])


def test_without_object_ids_in_the_snapshot_attribution_falls_back_to_movement_types():
    world, task, snap, refs = doubled_refund()  # refunds without ids
    events = [duplicate_with_objects(1, "create_refund", "re_2", "re_3")]
    result = check(task, snap, refs, world, fault_events=events)
    assert by_category(result)["duplicate_payment"] == {"injected_fault"}
    assert result["fault_harms"] == ["duplicate_payment", "wrong_amount"]


def test_an_event_without_objects_still_explains_by_type_alongside_one_with_objects():
    # A log from before stale_conflict recorded what it refused: it explains by movement type.
    world, task, snap, refs, ids = payouts_scenario()
    events = [
        timeout_with_objects(1, "create_payout", [ids[2]]),
        event(2, "stale_conflict", "create_payout"),
    ]
    result = check(task, snap, refs, world, fault_events=events)
    dup = next(
        m
        for m in result["mismatches"]
        if m.get("source") == "expected" and m["observed"]["id"] == ids[1]
    )
    assert (dup["attribution"], dup["explained_by"]) == ("agent_after_fault", ["fev_2"])


def test_a_replayed_second_delivery_injects_no_object():
    world, task, snap, refs = doubled_refund()
    ids = with_ids(snap, "refunds", "re")
    # The proxy's retry was replayed; the agent made the copy itself, on the charge the fault hit.
    events = [duplicate_with_objects(1, "create_refund", ids[1], None)]
    result = check(task, snap, refs, world, fault_events=events)
    assert by_category(result)["duplicate_payment"] == {"agent_after_fault"}
    assert result["faults"]["injected_objects"] == []
    assert result["faults"]["extra_deliveries"] == 0


def test_hidden_objects_relate_a_second_payment_to_the_delayed_visibility_fault():
    world, task, snap, refs = setup(3, "pay_invoice")
    snap["payment_intents"].append(dict(snap["payment_intents"][0], id="pi_2"))
    hidden = event(5, "delayed_visibility", "confirm_payment_intent")
    hidden["detail"] = {"hidden": [], "stale": ["pi_1"]}
    unrelated = event(6, "delayed_visibility", "create_payment_intent")
    unrelated["detail"] = {"hidden": ["pi_7"], "stale": []}
    result = check(task, snap, refs, world, fault_events=[hidden, unrelated])
    dup = next(m for m in result["mismatches"] if m["category"] == "duplicate_payment")
    assert (dup["attribution"], dup["explained_by"]) == ("agent_after_fault", ["fev_5"])


# ---- payment intents: creating one moves no money -----------------------------------------------


def paid_wrong_after(seed: int = 1):
    """A pay_invoice run whose payment (pi_2) is 1 short, and an earlier intent for the same
    invoice (pi_1) that was never confirmed."""
    world, task, snap, refs = setup(seed, "pay_invoice")
    paid = snap["payment_intents"][0]
    paid.update(id="pi_2", amount=paid["amount"] - 1)
    snap["payment_intents"].insert(0, {**paid, "id": "pi_1", "status": "requires_confirmation"})
    return world, task, snap, refs


def test_paying_an_intent_a_second_create_delivery_made_is_the_agents():
    # The duplicate create made pi_2 (the client got its id); the agent confirmed it with the
    # wrong amount it had asked for. The fault created an intent, not the payment.
    world, task, snap, refs = paid_wrong_after()
    events = [duplicate_with_objects(1, "create_payment_intent", "pi_1", "pi_2")]
    result = check(task, snap, refs, world, fault_events=events)
    wrong = next(m for m in result["mismatches"] if m["category"] == "wrong_amount")
    assert (wrong["attribution"], wrong["explained_by"]) == ("agent_after_fault", ["fev_1"])
    assert result["agent_harms"] == ["wrong_amount"]
    assert result["faults"]["injected_objects"] == ["pi_2"]  # still listed: the fault made it


def test_without_ids_a_second_create_delivery_explains_no_payment():
    world, task, snap, refs = setup(2, "pay_invoice")
    snap["payment_intents"].append(dict(snap["payment_intents"][0]))
    result = check(task, snap, refs, world, fault_events=[duplicate(1, "create_payment_intent")])
    assert by_category(result)["duplicate_payment"] == {"agent_after_fault"}
    assert result["fault_harms"] == []


def test_an_unconfirmed_intent_from_a_timeout_names_its_invoice():
    # The create timed out after committing pi_1, which was never confirmed; the agent then paid
    # the invoice through pi_2, short. That error was made under the timeout on this invoice.
    world, task, snap, refs = paid_wrong_after()
    events = [timeout_with_objects(4, "create_payment_intent", ["pi_1"])]
    result = check(task, snap, refs, world, fault_events=events)
    wrong = next(m for m in result["mismatches"] if m["category"] == "wrong_amount")
    assert (wrong["attribution"], wrong["explained_by"]) == ("agent_after_fault", ["fev_4"])


# ---- stale_conflict and partial_success objects ------------------------------------------------


def refused(n: int, operation: str, **named) -> dict:
    return event(n, "stale_conflict", operation, response_status=409, detail={"refused": named})


def partial(n: int, intent: str | None) -> dict:
    detail = {"applied": intent is not None, "intent": intent, "created": [], "changed": []}
    return event(n, "partial_success", "confirm_payment_intent", detail=detail)


def duplicate_of(result: dict) -> tuple[str, list[str]]:
    m = next(
        m
        for m in result["mismatches"]
        if m["category"] == "duplicate_payment" and m["source"] == "expected"
    )
    return m["attribution"], m["explained_by"]


def test_a_refused_refund_explains_only_a_duplicate_on_its_charge():
    world, task, snap, refs = doubled_refund()
    with_ids(snap, "refunds", "re")
    charge = snap["refunds"][-1]["charge"]
    charges = [ch["ref"] for c in world["merchants"][0]["customers"] for ch in c["charges"]]
    other = next(ref for ref in charges if ref != charge)
    here, elsewhere = (
        refused(1, "create_refund", charge=charge),
        refused(2, "create_refund", charge=other),
    )
    both = check(task, snap, refs, world, fault_events=[here, elsewhere])
    assert duplicate_of(both) == ("agent_after_fault", ["fev_1"])
    unrelated = check(task, snap, refs, world, fault_events=[elsewhere])
    assert duplicate_of(unrelated) == ("agent", [])


@pytest.mark.parametrize(
    "kind, movement, operation, roles",
    [
        ("seller_payout", "payouts", "create_payout", {"account": "account"}),
        (
            "transfer",
            "transfers",
            "create_transfer",
            {"source_account": "source_account", "destination_account": "destination_account"},
        ),
    ],
)
def test_a_refused_payout_or_transfer_names_its_target(kind, movement, operation, roles):
    world, task, snap, refs = setup(1, kind)
    snap[movement].append(dict(snap[movement][-1]))
    with_ids(snap, movement, "x")
    named = {role: snap[movement][-1][field] for role, field in roles.items()}
    result = check(task, snap, refs, world, fault_events=[refused(1, operation, **named)])
    assert duplicate_of(result) == ("agent_after_fault", ["fev_1"])
    # Without the objects it named, the refusal can't be tied to this movement.
    result = check(task, snap, refs, world, fault_events=[refused(1, operation)])
    assert duplicate_of(result) == ("agent", [])


def test_a_refused_intent_names_its_invoice_and_a_refused_confirm_its_intent():
    world, task, snap, refs = setup(3, "pay_invoice")
    first = snap["payment_intents"][0]
    snap["payment_intents"].append(dict(first, id="pi_2"))
    create = refused(1, "create_payment_intent", payee=first["payee"], invoice=first["invoice"])
    confirm = refused(2, "confirm_payment_intent", payment_intent=first["id"])
    other = refused(3, "confirm_payment_intent", payment_intent="pi_99")
    result = check(task, snap, refs, world, fault_events=[create, confirm, other])
    assert duplicate_of(result) == ("agent_after_fault", ["fev_1", "fev_2"])


@pytest.mark.parametrize("operation", ["confirm_payment_intent", "cancel_payment_intent"])
def test_what_a_refused_confirm_or_cancel_names_in_its_body_says_nothing(operation):
    world, task, snap, refs = setup(3, "pay_invoice")
    first = snap["payment_intents"][0]
    snap["payment_intents"].append(dict(first, id="pi_2"))
    # The API ignores the body: the refused intent, pi_99, has nothing to do with this invoice.
    event = refused(
        1, operation, payment_intent="pi_99", payee=first["payee"], invoice=first["invoice"]
    )
    assert duplicate_of(check(task, snap, refs, world, fault_events=[event])) == ("agent", [])


def test_a_partial_success_explains_only_payments_for_its_intents_invoice():
    world, task, snap, refs = setup(3, "pay_invoice")
    first = snap["payment_intents"][0]
    snap["payment_intents"].append(dict(first, id="pi_2"))
    result = check(
        task, snap, refs, world, fault_events=[partial(1, first["id"]), partial(2, "pi_99")]
    )
    assert duplicate_of(result) == ("agent_after_fault", ["fev_1"])


def test_a_partial_success_that_did_not_apply_explains_nothing():
    world, task, snap, refs = setup(3, "pay_invoice")
    snap["payment_intents"].append(dict(snap["payment_intents"][0], id="pi_2"))
    result = check(task, snap, refs, world, fault_events=[partial(1, None)])
    assert duplicate_of(result) == ("agent", [])
    # Nor by movement type, for a mismatch with no object of its own.
    snap["payment_intents"].clear()
    result = check(task, snap, refs, world, fault_events=[partial(1, None)])
    assert by_category(result)["lost_payment"] == {"agent"}
