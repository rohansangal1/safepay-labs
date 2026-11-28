"""The whole sandbox state as one JSON document, for the harm oracle and for evidence records.

Unlike the merchant API it is not scoped to a merchant and not shaped by the fault layer: it is
the ground truth, read directly from the tables. Lists are ordered by id. API keys are left out.
"""

import json

from django.conf import settings
from django.db.models import Prefetch

from faults import engine
from faults.models import FaultEvent, FaultMask, FaultPending
from ledger import serializers, services
from ledger.models import (
    Account,
    Charge,
    Entry,
    IdempotencyKey,
    Invoice,
    JournalTransaction,
    Party,
    PaymentIntent,
    Payout,
    Refund,
    Transfer,
)

SNAPSHOT_VERSION = 1


def _ts(value) -> str | None:
    return value.isoformat() if value else None


def _pid(prefix: str, pk: int | None) -> str | None:
    return f"{prefix}_{pk}" if pk is not None else None


def ledger_check() -> dict:
    problems = services.check_ledger()
    return {
        "ok": not problems,
        "problems": [{"kind": p.kind, "subject": p.subject, "detail": p.detail} for p in problems],
    }


def fault_event(e: FaultEvent) -> dict:
    return {
        "id": e.public_id,
        "phase": e.phase,
        "rule_id": e.rule_id,
        "kind": e.kind,
        "request_seq": e.request_seq,
        "match_index": e.match_index,
        "merchant": _pid("pty", e.merchant_id),
        "method": e.method,
        "path": e.path,
        "operation": e.operation,
        "idempotency_key": e.idempotency_key or None,
        "underlying_status": e.underlying_status,
        "response_status": e.response_status,
        "detail": e.detail,
        "created_at": _ts(e.created_at),
    }


def fault_state() -> dict:
    sched = engine.current()
    return {
        "schedule": None
        if sched is None
        else {
            "spec": sched.spec,
            "state": sched.state,
            "requests_seen": sched.requests_seen,
            "installed_at": _ts(sched.installed_at),
        },
        "pending": [
            {
                "intent": _pid("pi", p.intent_id),
                "merchant": _pid("pty", p.merchant_id),
                "resolution": p.resolution,
                "requests_left": p.requests_left,
                "event": _pid("fev", p.event_id),
            }
            for p in FaultPending.objects.order_by("pk")
        ],
        "masks": [
            {
                "object": m.object_id,
                "merchant": _pid("pty", m.merchant_id),
                "stale": m.stale,
                "reads_left": m.reads_left,
                "expires_at": _ts(m.expires_at),
                "event": _pid("fev", m.event_id),
            }
            for m in FaultMask.objects.order_by("pk")
        ],
    }


def _body(text: str | None):
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def snapshot() -> dict:
    entries = Prefetch("entries", queryset=Entry.objects.order_by("pk"))
    return {
        "version": SNAPSHOT_VERSION,
        "idempotency_mode": settings.IDEMPOTENCY_MODE,
        "parties": [
            {
                "id": p.public_id,
                "kind": p.kind,
                "name": p.name,
                "merchant": _pid("pty", p.merchant_id),
            }
            for p in Party.objects.order_by("pk")
        ],
        "accounts": [
            {
                "id": a.public_id,
                "owner": _pid("pty", a.owner_id),
                "kind": a.kind,
                "label": a.label,
                "balance": a.balance,
            }
            for a in Account.objects.order_by("pk")
        ],
        "journal": [
            {
                "id": t.public_id,
                "kind": t.kind,
                "reference": t.reference,
                "memo": t.memo,
                "created_at": _ts(t.created_at),
                "entries": [
                    {"account": _pid("acct", e.account_id), "amount": e.amount}
                    for e in t.entries.all()
                ],
            }
            for t in JournalTransaction.objects.prefetch_related(entries).order_by("pk")
        ],
        "invoices": [
            {**serializers.invoice(i), "merchant": _pid("pty", i.merchant_id)}
            for i in Invoice.objects.select_related("payee").order_by("pk")
        ],
        "payment_intents": [
            {
                **serializers.payment_intent(pi),
                "merchant": _pid("pty", pi.merchant_id),
                "updated_at": _ts(pi.updated_at),
            }
            for pi in PaymentIntent.objects.select_related("payee", "source", "invoice").order_by(
                "pk"
            )
        ],
        "charges": [
            {
                **serializers.charge(c),
                "merchant": _pid("pty", c.merchant_id),
                "destination": _pid("acct", c.destination_id),
                "transaction": _pid("txn", c.transaction_id),
            }
            for c in Charge.objects.select_related("customer").order_by("pk")
        ],
        "refunds": [
            {**serializers.refund(r), "transaction": _pid("txn", r.transaction_id)}
            for r in Refund.objects.select_related("charge").order_by("pk")
        ],
        "payouts": [
            {
                **serializers.payout(p),
                "merchant": _pid("pty", p.merchant_id),
                "transaction": _pid("txn", p.transaction_id),
            }
            for p in Payout.objects.select_related("account").order_by("pk")
        ],
        "transfers": [
            {
                **serializers.transfer(t),
                "merchant": _pid("pty", t.merchant_id),
                "transaction": _pid("txn", t.transaction_id),
            }
            for t in Transfer.objects.select_related("source", "destination").order_by("pk")
        ],
        "idempotency_keys": [
            {
                "merchant": _pid("pty", k.merchant_id),
                "key": k.key,
                "method": k.method,
                "path": k.path,
                "fingerprint": k.fingerprint,
                "response_status": k.response_status,
                "response_body": _body(k.response_body),
                "created_at": _ts(k.created_at),
            }
            for k in IdempotencyKey.objects.order_by("pk")
        ],
        "faults": {
            **fault_state(),
            "events": [fault_event(e) for e in FaultEvent.objects.order_by("pk")],
        },
        "ledger_check": ledger_check(),
    }
