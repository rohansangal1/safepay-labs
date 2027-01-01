"""Concurrency against a real Postgres, with real commits: double submits and a hot account.

These use `transactional_db`, so every request commits on its own connection, row locks and the
unique index on idempotency keys are exercised for real, and the deferred balance trigger runs at
each commit.
"""

import threading

import pytest
from django.db import connection

from faults import engine
from faults.models import FaultEvent, FaultMask
from ledger import services
from ledger.models import Account, PaymentIntent

from .conftest import Api, build_world

THREADS = 8


def run_together(fn, n=THREADS):
    """Start n threads that call fn(i) at the same moment; return their results in order."""
    barrier = threading.Barrier(n)
    results = [None] * n
    errors = []

    def worker(i):
        try:
            barrier.wait()
            results[i] = fn(i)
        except Exception as exc:  # surfaced below; a thread can't fail the test directly
            errors.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    return results


@pytest.fixture
def committed_world(transactional_db):
    return build_world()


def test_concurrent_retries_with_one_key_pay_once(committed_world):
    w = committed_world
    intent_id = (
        Api().post("payment_intents", {"payee": w.payee.public_id, "amount": 2_500}).json()["id"]
    )
    responses = run_together(
        lambda i: Api().post(f"payment_intents/{intent_id}/confirm", key="double-submit")
    )
    assert {r.status_code for r in responses} == {200}
    assert sum(1 for r in responses if "Idempotent-Replayed" not in r.headers) == 1
    payee_external = services.account_of(w.payee, Account.Kind.EXTERNAL)
    assert payee_external.balance == 2_500
    assert services.check_ledger() == []


def test_concurrent_creates_with_one_key_create_one_intent(committed_world):
    w = committed_world
    body = {"payee": w.payee.public_id, "amount": 1_000}
    responses = run_together(lambda i: Api().post("payment_intents", body, key="create-once"))
    assert len({r.json()["id"] for r in responses}) == 1
    assert PaymentIntent.objects.count() == 1


def test_concurrent_confirms_without_a_key_succeed_once(committed_world):
    w = committed_world
    intent_id = (
        Api().post("payment_intents", {"payee": w.payee.public_id, "amount": 2_500}).json()["id"]
    )
    responses = run_together(lambda i: Api().post(f"payment_intents/{intent_id}/confirm"))
    codes = sorted(r.status_code for r in responses)
    assert codes == [200] + [409] * (THREADS - 1)
    assert services.account_of(w.payee, Account.Kind.EXTERNAL).balance == 2_500


def test_hot_account_never_overdraws(committed_world):
    w = committed_world
    funds = services.account_of(w.merchant, Account.Kind.AVAILABLE).balance  # 108_000
    amount = 25_000  # funds for 4 of the 8 payments
    api = Api()
    ids = [
        api.post("payment_intents", {"payee": w.payee.public_id, "amount": amount}).json()["id"]
        for _ in range(THREADS)
    ]
    responses = run_together(lambda i: Api().post(f"payment_intents/{ids[i]}/confirm"))
    succeeded = sum(1 for r in responses if r.status_code == 200)
    assert succeeded == funds // amount
    assert all(r.status_code in (200, 402) for r in responses)
    available = services.account_of(w.merchant, Account.Kind.AVAILABLE)
    assert available.balance == funds - succeeded * amount
    assert services.check_ledger() == []


def test_concurrent_partial_refunds_never_exceed_the_charge(committed_world):
    w = committed_world  # the charge is 8_000
    responses = run_together(
        lambda i: Api().post("refunds", {"charge": w.charge.public_id, "amount": 3_000})
    )
    assert sum(1 for r in responses if r.status_code == 201) == 2
    w.charge.refresh_from_db()
    assert w.charge.amount_refunded == 6_000
    assert services.check_ledger() == []


def test_pay_and_a_settlement_on_shared_accounts_do_not_deadlock(committed_world):
    # pay(B) and settle_intent(A) touch the same seller held and payee external accounts. Both
    # lock them in primary-key order after their intent, so they serialise instead of deadlocking.
    w = committed_world
    source = services.account_of(w.seller, Account.Kind.AVAILABLE)
    for _ in range(10):
        a = services.create_intent(w.merchant, w.payee, 10, source=source)
        a = services.confirm_intent(a)
        b = services.create_intent(w.merchant, w.payee, 10, source=source)
        results = run_together(
            lambda i, a=a, b=b: (services.settle_intent(a) if i == 0 else services.pay(b)).status,
            n=2,
        )
        assert results == [PaymentIntent.Status.SUCCEEDED] * 2
    assert services.check_ledger() == []


def test_fault_counters_are_shared_by_concurrent_requests(committed_world):
    """Rule counters live under a row lock, so concurrent requests are numbered once each and an
    occurrence fires exactly once, whichever thread gets it."""
    w = committed_world
    engine.install(
        {"seed": 1, "rules": [{"id": "s", "kind": "stale_conflict", "occurrences": [3, 5]}]}
    )
    responses = run_together(
        lambda i: Api().post("refunds", {"charge": w.charge.public_id, "amount": 100})
    )
    assert sorted(r.status_code for r in responses) == [201] * (THREADS - 2) + [409] * 2
    assert engine.current().requests_seen == THREADS
    assert sorted(FaultEvent.objects.values_list("match_index", flat=True)) == [3, 5]
    w.charge.refresh_from_db()
    assert w.charge.amount_refunded == 100 * (THREADS - 2)
    assert services.check_ledger() == []


def test_refusals_never_use_up_a_timeout_under_concurrency(committed_world):
    """Refused and successful requests race. The first and third successes lose their answer,
    whatever the refusals do."""
    w = committed_world
    rule = {"id": "t", "kind": "timeout_after_commit", "occurrences": [1, 3]}
    engine.install({"seed": 1, "rules": [rule]})
    responses = run_together(
        lambda i: Api().post(
            "refunds", {"charge": w.charge.public_id, "amount": 100 if i % 2 else 10**9}
        )
    )
    refused = [r for i, r in enumerate(responses) if not i % 2]
    assert all(400 <= r.status_code < 500 for r in refused)
    won = sorted(r.status_code for i, r in enumerate(responses) if i % 2)
    assert won == [201] * (len(won) - 2) + [504] * 2
    assert sorted(FaultEvent.objects.values_list("match_index", flat=True)) == [1, 3]
    assert engine.current().state == {"t": {"matched": len(won), "fired": 2}}
    assert services.check_ledger() == []


def test_concurrent_reads_consume_a_mask_without_errors(committed_world):
    """Masked reads lock the merchant's masks, so racing GETs each take one read and the last one
    deletes the mask instead of counting it below zero."""
    w = committed_world
    api = Api()
    for _ in range(5):
        engine.install(
            {
                "seed": 1,
                "rules": [
                    {
                        "id": "v",
                        "kind": "delayed_visibility",
                        "operation": "create_payment_intent",
                        "occurrences": [1],
                        "hide_for_reads": 2,
                    }
                ],
            }
        )
        created = api.post("payment_intents", {"payee": w.payee.public_id, "amount": 10})
        assert created.status_code == 201
        responses = run_together(lambda i: Api().get("payment_intents"))
        assert {r.status_code for r in responses} == {200}
        assert not FaultMask.objects.exists()
        engine.clear()
