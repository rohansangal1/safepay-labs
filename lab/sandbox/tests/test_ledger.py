"""The ledger core: balanced postings, cached balances, immutability and the drift check."""

import pytest
from django.db import IntegrityError, InternalError, connection, transaction

from ledger import services
from ledger.models import Account, Entry, JournalTransaction
from ledger.services import InsufficientFunds, InvalidAmount, LedgerError

from .conftest import balance, build_world


def test_post_moves_money_and_updates_cached_balances(world):
    services.post("transfer", [(world.available, -1_000), (world.reserve, 1_000)])
    assert balance(world.available) == 100_000 + 8_000 - 1_000
    assert balance(world.reserve) == 1_000
    assert services.check_ledger() == []


@pytest.mark.parametrize(
    "legs",
    [
        [(0, -100), (1, 99)],  # unbalanced
        [(0, -100)],  # one leg
        [(0, 100), (0, -100)],  # nets to nothing
    ],
)
def test_post_rejects_bad_legs(world, legs):
    accounts = [world.available, world.reserve]
    with pytest.raises(LedgerError):
        services.post("transfer", [(accounts[i], amount) for i, amount in legs])
    assert JournalTransaction.objects.filter(kind="transfer").count() == 0


@pytest.mark.parametrize("amount", [1.5, "100", True, None])
def test_post_rejects_non_integer_amounts(world, amount):
    with pytest.raises(InvalidAmount):
        services.post("transfer", [(world.available, amount), (world.reserve, 1)])


@pytest.mark.parametrize("amount", [0, -5, 10**12 + 1, 2.0, False])
def test_check_amount_rejects(amount):
    with pytest.raises(InvalidAmount):
        services.check_amount(amount)


def test_internal_account_cannot_go_negative(world):
    with pytest.raises(InsufficientFunds):
        services.post("transfer", [(world.reserve, -1), (world.available, 1)])
    assert balance(world.reserve) == 0


def test_external_account_may_go_negative(world):
    external = services.account_of(world.customer, Account.Kind.EXTERNAL)
    assert balance(external) == -8_000


def test_database_refuses_negative_internal_balance(world):
    with pytest.raises(IntegrityError), transaction.atomic():
        Account.objects.filter(pk=world.reserve.pk).update(balance=-1)


def test_entries_are_immutable(world):
    entry = Entry.objects.first()
    with pytest.raises(IntegrityError), transaction.atomic():
        Entry.objects.filter(pk=entry.pk).update(amount=entry.amount + 1)
    with pytest.raises(IntegrityError), transaction.atomic():
        Entry.objects.filter(pk=entry.pk).delete()
    with pytest.raises(IntegrityError), transaction.atomic():
        JournalTransaction.objects.filter(pk=entry.transaction_id).update(memo="edited")


def defer_completeness():
    """Let a test write a journal header before its entries under the `immediate` fixture, as
    `post()` does."""
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ledger_journal_complete DEFERRED")


# Django checks deferred constraints when a test ends, so these tests roll back the incomplete
# headers they write (the savepoint in `transaction.atomic()`).


def test_database_refuses_an_unbalanced_transaction(world):
    with pytest.raises((IntegrityError, InternalError)), transaction.atomic():
        defer_completeness()
        txn = JournalTransaction.objects.create(kind="transfer")
        Entry.objects.create(transaction=txn, account=world.available, amount=-5)


def test_database_refuses_a_transaction_with_too_few_entries(world):
    with pytest.raises(IntegrityError), transaction.atomic():
        defer_completeness()
        txn = JournalTransaction.objects.create(kind="transfer")
        Entry.objects.create(transaction=txn, account=world.available, amount=5)
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ledger_journal_complete IMMEDIATE")


def test_ledger_triggers_are_deferred_to_commit_by_default(transactional_db):
    # A fresh transaction with no SET CONSTRAINTS: the header and the entries one by one, then
    # commit. Were either trigger INITIALLY IMMEDIATE, the header or the first entry would fail.
    world = build_world()
    with transaction.atomic():
        txn = JournalTransaction.objects.create(kind="transfer")
        Entry.objects.create(transaction=txn, account=world.reserve, amount=5)
        Entry.objects.create(transaction=txn, account=world.available, amount=-5)
    assert txn.entries.count() == 2


def test_database_refuses_an_empty_transaction_at_commit(transactional_db):
    with pytest.raises(IntegrityError), transaction.atomic():
        JournalTransaction.objects.create(kind="transfer")
    assert not JournalTransaction.objects.filter(kind="transfer").exists()


def test_database_refuses_new_entries_on_a_committed_transaction(transactional_db):
    world = build_world()
    txn = services.post("transfer", [(world.available, -10), (world.reserve, 10)])
    with pytest.raises(IntegrityError), transaction.atomic():
        Entry.objects.bulk_create(
            [
                Entry(transaction=txn, account=world.available, amount=-7),
                Entry(transaction=txn, account=world.reserve, amount=7),
            ]
        )
    assert txn.entries.count() == 2


def test_check_ledger_reports_drift(world):
    Account.objects.filter(pk=world.reserve.pk).update(balance=77)
    problems = services.check_ledger()
    assert [(p.kind, p.subject) for p in problems] == [("drift", world.reserve.public_id)]


def test_check_ledger_reports_an_empty_transaction(world):
    savepoint = transaction.savepoint()
    defer_completeness()
    txn = JournalTransaction.objects.create(kind="transfer")
    problems = services.check_ledger()
    transaction.savepoint_rollback(savepoint)
    assert ("empty", txn.public_id) in [(p.kind, p.subject) for p in problems]


def test_all_balances_sum_to_zero(world):
    assert sum(Account.objects.values_list("balance", flat=True)) == 0
