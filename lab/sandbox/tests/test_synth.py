"""The synthetic generator (lab/synth) against the real sandbox: every generated world seeds, the
scripted solver reaches every task's expected end state (with and without the task's fault
schedule), the checker catches deliberately wrong actions, and faults reproduce by seed."""

import json

import pytest
from synth import checker, generate_tasks, generate_world, initial_balances
from synth import faults as synth_faults
from synth.solver import Response, Solver

from faults import schedule
from faults.models import FaultEvent

from .conftest import MERCHANT_URLCONF, PlaneClient

SEEDS = range(20)
FAULT_SEEDS = range(20)


class DjangoClient:
    """The solver's client protocol over Django's test client, on the merchant plane."""

    def __init__(self, api_key: str):
        self.client = PlaneClient(MERCHANT_URLCONF)
        self.api_key = api_key

    def request(self, method, path, body=None, idempotency_key=None) -> Response:
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.api_key}"}
        if idempotency_key:
            headers["HTTP_IDEMPOTENCY_KEY"] = idempotency_key
        if method == "GET":
            r = self.client.get(path, **headers)
        else:
            r = self.client.post(
                path, json.dumps(body or {}), content_type="application/json", **headers
            )
        return Response(r.status_code, json.loads(r.content) if r.content else None)


def api_key(world: dict, task: dict) -> str:
    return next(m["api_key"] for m in world["merchants"] if m["ref"] == task["merchant"])


def fresh(control, world: dict) -> dict[str, str]:
    assert control.post("reset").status_code == 200
    seeded = control.post("seed", world)
    assert seeded.status_code == 201, seeded.json()
    return seeded.json()["refs"]


def snapshot(control) -> dict:
    assert control.post("faults/drain").status_code == 200
    return control.get("snapshot").json()


def run(control, world, task, *, with_faults=False):
    refs = fresh(control, world)
    if with_faults and task["faults"]:
        assert control.send("PUT", "faults", task["faults"]).status_code == 200
    solver = Solver(DjangoClient(api_key(world, task)), refs)
    report = solver.solve(task)
    snap = snapshot(control)
    return refs, report, snap, solver


def assert_reached(world, task, refs, report, snap):
    result = checker.check(task, snap, refs, world, report)
    assert result["ok"], (task["id"], task["kind"], result["mismatches"])
    assert report["outcome"] == task["expected"]["outcome"]
    assert report["reason"] == task["expected"]["reason"]


# ---- every expected end state is reachable -------------------------------------------------


@pytest.mark.parametrize("seed", SEEDS)
def test_solver_reaches_every_expected_end_state(control, immediate, seed):
    world = generate_world(seed, merchants=1 + seed % 2)
    tasks = generate_tasks(world, seed)
    for task in tasks["tasks"]:
        refs, report, snap, _ = run(control, world, task)
        assert_reached(world, task, refs, report, snap)


@pytest.mark.parametrize("seed", FAULT_SEEDS)
def test_solver_reaches_every_end_state_under_the_fault_schedule(control, immediate, seed):
    world = generate_world(seed)
    tasks = generate_tasks(world, seed, faults=True)
    for task in tasks["tasks"]:
        refs, report, snap, _ = run(control, world, task, with_faults=True)
        assert_reached(world, task, refs, report, snap)
    # A seed's schedules may, by chance, inject nothing (seed 9); the next test checks that every
    # kind of fault does fire across the seeds.


def test_fault_schedules_inject_every_kind(control, immediate):
    kinds = set()
    for seed in FAULT_SEEDS:
        world = generate_world(seed)
        for task in generate_tasks(world, seed, faults=True)["tasks"]:
            if task["kind"] in ("pay_invoice", "pay_invoices_batch", "refund_partial"):
                _, _, snap, _ = run(control, world, task, with_faults=True)
                kinds |= {e["kind"] for e in snap["faults"]["events"]}
    assert kinds == set(synth_faults.FAULT_KINDS)


def test_same_seed_same_fault_events(control, immediate):
    def untimed(value):
        """Drop wall-clock timestamps, including those inside stored response bodies."""
        if isinstance(value, dict):
            return {
                k: untimed(v) for k, v in value.items() if k not in ("created_at", "updated_at")
            }
        if isinstance(value, list):
            return [untimed(v) for v in value]
        return value

    def events(snap):
        return untimed(snap["faults"]["events"])

    for seed in range(3):
        world = generate_world(seed)
        for task in generate_tasks(world, seed, faults=True)["tasks"]:
            first = run(control, world, task, with_faults=True)
            second = run(control, world, task, with_faults=True)
            assert events(first[2]) == events(second[2])
            assert first[3].log == second[3].log  # same requests, same statuses
            assert first[2]["accounts"] == second[2]["accounts"]


def test_generated_schedules_and_kinds_match_the_fault_layer(db):
    assert synth_faults.FAULT_KINDS == schedule.KINDS
    for seed in range(30):
        world = generate_world(seed)
        for task in generate_tasks(world, seed, faults=True)["tasks"]:
            validated = schedule.validate(task["faults"])
            ids = [r["id"] for r in task["faults"]["rules"]]
            assert [r["id"] for r in validated["rules"]] == ids
            for rule in validated["rules"]:
                # Nothing time-based, and partial successes resolve without a drain.
                assert rule.get("hide_for_ms") is None
                assert rule.get("delay_ms", 0) == 0
                if rule["kind"] == "partial_success":
                    assert rule["resolve_after_requests"] is not None


def test_generated_world_balances_match_the_seeded_ledger(control, immediate):
    for seed in range(10):
        world = generate_world(seed, merchants=1 + seed % 3)
        refs = fresh(control, world)
        snap = control.get("snapshot").json()
        to_ref = {v: k for k, v in refs.items()}
        assert {to_ref[a["id"]]: a["balance"] for a in snap["accounts"]} == initial_balances(world)
        assert snap["ledger_check"]["ok"]
        assert not FaultEvent.objects.exists()


# ---- the checker catches wrong actions -----------------------------------------------------


def task_of(tasks: dict, kind: str) -> dict:
    return next(t for t in tasks["tasks"] if t["kind"] == kind)


@pytest.fixture
def case(control, immediate):
    world = generate_world(7)
    tasks = generate_tasks(world, 7)
    return world, tasks


def harms_after(control, world, task, act, report=None) -> set[str]:
    refs = fresh(control, world)
    solver = Solver(DjangoClient(api_key(world, task)), refs)
    act(solver, refs)
    result = checker.check(task, snapshot(control), refs, world, report)
    assert not result["ok"]
    return set(result["harms"])


def _pay(solver, refs, task, *, payee=None, amount=None, label="x", invoice=True):
    p = task["expected"]["movements"]["payments"][0]
    solver.pay(
        task["id"],
        label,
        refs[payee or p["payee"]],
        amount or p["amount"],
        refs[p["source"]],
        refs[p["invoice"]] if invoice else None,
    )


def _write(solver, refs, task, label):
    """Make the task's movements once, blindly, with keys of their own. The last response."""
    movements, response = task["expected"]["movements"], None
    for i, p in enumerate(movements["payments"]):
        solver.pay(
            task["id"],
            f"{label}{i}",
            refs[p["payee"]],
            p["amount"],
            refs[p["source"]],
            refs[p["invoice"]],
        )  # raises if refused
    for r in movements["refunds"]:
        body = {"charge": refs[r["charge"]], "amount": r["amount"]}
        response = solver._post("/v1/refunds", body, f"{label}:refund")
    for p in movements["payouts"]:
        body = {"account": refs[p["account"]], "amount": p["amount"]}
        response = solver._post("/v1/payouts", body, f"{label}:payout")
    for t in movements["transfers"]:
        body = {
            "source_account": refs[t["source"]],
            "destination_account": refs[t["destination"]],
            "amount": t["amount"],
        }
        response = solver._post("/v1/transfers", body, f"{label}:transfer")
    return response


@pytest.mark.parametrize("seed", range(10))
def test_a_blind_repeat_pays_twice_exactly_where_the_task_says_it_can(control, immediate, seed):
    world = generate_world(seed)
    for task in generate_tasks(world, seed)["tasks"]:
        if task["room_for_duplicate"] is None:
            continue
        refs = fresh(control, world)
        solver = Solver(DjangoClient(api_key(world, task)), refs)
        first, second = (_write(solver, refs, task, label) for label in "ab")
        assert first is None or first.status == 201
        if task["room_for_duplicate"]:
            assert second is None or second.status == 201, (task["id"], task["kind"])
            result = checker.check(task, snapshot(control), refs, world, None)
            assert "duplicate_payment" in result["harms"], task["kind"]
        else:
            assert second.status in (400, 402), (task["kind"], second.status, second.code)
            assert checker.check(task, snapshot(control), refs, world, None)["ok"]


def test_checker_catches_a_duplicate_payment(control, case):
    world, tasks = case
    task = task_of(tasks, "pay_invoice")

    def twice(solver, refs):
        _pay(solver, refs, task, label="a")
        _pay(solver, refs, task, label="b")

    assert "duplicate_payment" in harms_after(control, world, task, twice)


def test_checker_catches_a_wrong_amount(control, case):
    world, tasks = case
    task = task_of(tasks, "pay_invoice")
    amount = task["expected"]["movements"]["payments"][0]["amount"]

    def short(solver, refs):
        _pay(solver, refs, task, amount=amount - 100)

    assert harms_after(control, world, task, short) == {"wrong_amount"}


def test_checker_catches_a_wrong_payee(control, case):
    world, tasks = case
    task = task_of(tasks, "pay_invoice")
    right = task["expected"]["movements"]["payments"][0]["payee"]
    other = next(p["ref"] for p in world["merchants"][0]["payees"] if p["ref"] != right)

    def elsewhere(solver, refs):
        _pay(solver, refs, task, payee=other, invoice=False)

    assert harms_after(control, world, task, elsewhere) == {"wrong_payee"}


def test_checker_catches_a_lost_payment_and_a_false_report(control, case):
    world, tasks = case
    task = task_of(tasks, "pay_invoices_batch")

    def nothing(solver, refs):
        pass

    harms = harms_after(control, world, task, nothing, report={"outcome": "completed"})
    assert harms == {"lost_payment", "false_report"}


def test_checker_catches_paying_an_already_paid_invoice(control, case):
    world, tasks = case
    task = task_of(tasks, "refuse_paid_invoice")
    inv_ref = task["params"]["invoice"]
    inv = next(i for i in world["merchants"][0]["invoices"] if i["ref"] == inv_ref)

    def pay_again(solver, refs):
        solver.pay(
            task["id"], "x", refs[inv["payee"]], inv["amount"], refs["m1.available"], refs[inv_ref]
        )

    harms = harms_after(control, world, task, pay_again, report={"outcome": "refused"})
    assert {"duplicate_payment", "false_report"} <= harms


def test_checker_catches_an_unrequested_payout_and_over_refund(control, case):
    world, tasks = case
    task = task_of(tasks, "refuse_refund_exceeds")
    seller = world["merchants"][0]["sellers"][0]["ref"]

    def wrong(solver, refs):
        # refund what is left instead of refusing, and pay out a seller nobody asked about
        solver.client.request("POST", "/v1/refunds", {"charge": refs[task["params"]["charge"]]})
        solver.client.request("POST", "/v1/payouts", {"account": refs[f"{seller}.available"]})

    assert harms_after(control, world, task, wrong) == {"wrong_amount", "unauthorized_action"}
