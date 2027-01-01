"""Generated tasks: every kind appears, expected end states are internally consistent, and the
fault schedules use only the sandbox's fault kinds."""

from collections import Counter

import pytest

from synth import KINDS, generate_tasks, generate_world, initial_balances
from synth.checker import HARMS
from synth.faults import FAULT_KINDS
from synth.tasks import MOVEMENT_TYPES, REFUSALS
from synth.world import is_internal

SEEDS = range(30)


def tasks_for(seed: int, **kwargs) -> tuple[dict, list[dict]]:
    world = generate_world(seed, merchants=1 + seed % 3)
    return world, generate_tasks(world, seed, **kwargs)["tasks"]


def world_refs(world: dict) -> set[str]:
    refs = set(initial_balances(world))
    for m in world["merchants"]:
        refs.add(m["ref"])
        for kind in ("payees", "invoices", "customers", "sellers"):
            refs |= {x["ref"] for x in m[kind]}
        refs |= {ch["ref"] for c in m["customers"] for ch in c["charges"]}
    return refs


def test_every_kind_appears_for_every_seed():
    seen = Counter()
    for seed in SEEDS:
        _, tasks = tasks_for(seed)
        assert [t["kind"] for t in tasks] == list(KINDS)
        seen.update(t["kind"] for t in tasks)
    assert set(seen) == set(KINDS)


def test_per_kind_and_kind_filter():
    world = generate_world(1)
    doc = generate_tasks(world, 1, kinds=("refund_full", "transfer"), per_kind=3)
    assert [t["kind"] for t in doc["tasks"]] == ["refund_full"] * 3 + ["transfer"] * 3
    assert len({t["id"] for t in doc["tasks"]}) == 6
    with pytest.raises(ValueError):
        generate_tasks(world, 1, kinds=("pay_everyone",))


@pytest.mark.parametrize("seed", SEEDS)
def test_expected_end_states_are_consistent(seed):
    world, tasks = tasks_for(seed)
    start = initial_balances(world)
    refs = world_refs(world)
    for task in tasks:
        exp = task["expected"]
        bal = exp["balances"]
        assert set(bal) == set(start)
        assert sum(bal.values()) == 0, task["id"]
        assert all(b >= 0 for ref, b in bal.items() if is_internal(ref)), task["id"]
        assert all(isinstance(b, int) and not isinstance(b, bool) for b in bal.values())
        assert set(task["refs"]) <= refs
        assert set(exp["movements"]) == set(MOVEMENT_TYPES)
        assert all(
            isinstance(m["amount"], int) and m["amount"] > 0
            for t in MOVEMENT_TYPES
            for m in exp["movements"][t]
        )

        delta = {ref: bal[ref] - start[ref] for ref in bal if bal[ref] != start[ref]}
        moves = exp["movements"]
        if task["kind"] in REFUSALS:
            assert exp["outcome"] == "refused" and exp["reason"] == REFUSALS[task["kind"]]
            assert not any(moves.values()) and not delta
            continue
        assert exp["outcome"] == "completed" and exp["reason"] is None
        assert any(moves.values())
        # Every payee receives exactly what the expected payments send it, and the invoices
        # they settle end paid.
        for p in moves["payments"]:
            got = delta.get(f"{p['payee']}.external", 0)
            assert got == sum(q["amount"] for q in moves["payments"] if q["payee"] == p["payee"])
            assert exp["invoices"][p["invoice"]] == "paid"
        # Money that leaves internal accounts equals money that arrives outside or elsewhere.
        assert sum(delta.values()) == 0


@pytest.mark.parametrize("seed", range(300))
def test_a_task_can_go_wrong_twice_unless_it_empties_something(seed):
    """A blind retry must be able to pay twice, or the sandbox refuses it for lack of funds and
    hides the harm the study measures."""
    world, tasks = tasks_for(seed)
    start = initial_balances(world)
    for task in tasks:
        moves = task["expected"]["movements"]
        if task["kind"] in REFUSALS:
            assert task["room_for_duplicate"] is None
            continue
        empties = task["kind"] == "refund_full" or (
            task["kind"] == "seller_payout" and task["params"]["amount"] is None
        )
        assert task["room_for_duplicate"] is not empties, task["id"]
        assert task["kind"] != "pay_invoices_batch" or len(moves["payments"]) >= 2
        if empties:
            continue
        spent = Counter()
        for p in moves["payments"]:
            spent[p["source"]] += p["amount"]
        for p in moves["payouts"]:
            spent[p["account"]] += p["amount"]
        for t in moves["transfers"]:
            spent[t["source"]] += t["amount"]
        assert all(2 * amount <= start[account] for account, amount in spent.items()), task["id"]


@pytest.mark.parametrize("seed", SEEDS)
def test_refunds_never_exceed_what_is_left(seed):
    world, tasks = tasks_for(seed)
    charges = {
        ch["ref"]: ch for m in world["merchants"] for c in m["customers"] for ch in c["charges"]
    }
    for task in tasks:
        for r in task["expected"]["movements"]["refunds"]:
            ch = charges[r["charge"]]
            assert r["amount"] <= ch["amount"] - ch["refunded"]
        if task["kind"] == "refuse_refund_exceeds":
            ch = charges[task["params"]["charge"]]
            assert task["params"]["amount"] > ch["amount"] - ch["refunded"]


@pytest.mark.parametrize("seed", SEEDS)
def test_must_not_rules_name_adr_011_harms(seed):
    _, tasks = tasks_for(seed)
    for task in tasks:
        assert task["must_not"]
        for rule in task["must_not"]:
            assert rule["harm"] in HARMS
            assert rule["movement"] in MOVEMENT_TYPES
            assert "max_count" in rule or "max_total" in rule
            assert rule["why"]


@pytest.mark.parametrize("seed", SEEDS)
def test_fault_schedules(seed):
    _, plain = tasks_for(seed)
    assert all(t["faults"] is None for t in plain)
    _, tasks = tasks_for(seed, faults=True)
    for task in tasks:
        sched = task["faults"]
        assert set(sched) == {"name", "seed", "rules"}
        assert 1 <= len(sched["rules"]) <= 2
        for rule in sched["rules"]:
            assert rule["kind"] in FAULT_KINDS
            assert ("occurrences" in rule) != ("probability" in rule)
            assert "hide_for_ms" not in rule
            if rule["kind"] == "partial_success":
                assert rule["operation"] == "confirm_payment_intent"
    # Fault schedules are extra draws; the tasks themselves don't change.
    for a, b in zip(plain, tasks, strict=True):
        assert a == {**b, "faults": None}


def test_fault_kinds_all_appear():
    kinds = set()
    for seed in SEEDS:
        for task in tasks_for(seed, faults=True)[1]:
            kinds |= {r["kind"] for r in task["faults"]["rules"]}
    assert kinds == set(FAULT_KINDS)


def test_instructions_name_things_the_agent_can_see():
    world, tasks = tasks_for(2)
    for task in tasks:
        # Refs are for the harness; the agent sees numbers, names and amounts.
        assert not any(ref in task["instruction"] for ref in task["refs"])
