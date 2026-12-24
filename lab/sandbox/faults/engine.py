"""The fault layer: applies the installed fault schedule to API requests, deterministically.

It wraps every authenticated `/v1/` request in front of the idempotency layer, the way a network
or a proxy would sit in front of a provider (`ledger.api.endpoint` calls `handle`). Per request:

1. Deferred work for this merchant comes due: partial_success intents whose countdown ends are
   settled or failed (logged as `resolved` events).
2. With a schedule installed, the request is numbered (`request_seq`). For a POST, every rule
   that matches it counts it (`match_index`); the first rule, in schedule order, whose trigger
   fires injects its fault. One fault per request at most.
3. The request runs, as shaped by the fault. Reads are passed through the delayed_visibility
   masks.
4. The fault is logged as a FaultEvent: rule, request, idempotency key, the status the API
   produced underneath and the status the client got. timeout_after_commit and
   duplicate_delivery also record the public ids of the objects their request created and
   changed (per delivery for duplicate_delivery, plus `extra`: the objects only the second
   delivery created), so the harm oracle can attribute effects per object.

Fault kinds (each documented on its function below):
- timeout_after_commit: the request commits, the client gets a 5xx timeout instead.
- delayed_visibility: the request commits and answers truthfully, but later reads lag.
- partial_success: confirm holds the funds but does not settle; the intent stays processing.
- stale_conflict: the write is refused with a 409 before it runs; a retry is valid.
- duplicate_delivery: the request is delivered to the API twice, as a proxy retry would.

Determinism: a rule fires as a pure function of (seed, rule, match number, fires so far), so the
same schedule, seed and request sequence give the same faults. Counters live in the database
under a row lock, so they're shared by every worker. Faults move money only through
`ledger.services`, so they can't unbalance the ledger.
"""

import fnmatch
import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import timedelta

from django.db import transaction
from django.db.models import F
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone

from ledger import serializers, services
from ledger.errors import error
from ledger.models import Charge, Invoice, Party, PaymentIntent, Payout, Refund, Transfer

from . import schedule as schedules
from .models import FaultEvent, FaultMask, FaultPending, FaultSchedule

SCHEDULE_PK = 1


# ---- installing and clearing -------------------------------------------------------------------


@transaction.atomic
def install(raw: object) -> FaultSchedule:
    """Validate and install a schedule, replacing any other and starting its counters at zero.
    Masks and pending settlements from earlier faults are left to play out (see `drain`)."""
    spec = schedules.validate(raw)
    FaultSchedule.objects.filter(pk=SCHEDULE_PK).delete()
    state = {r["id"]: {"matched": 0, "fired": 0} for r in spec["rules"]}
    return FaultSchedule.objects.create(pk=SCHEDULE_PK, spec=spec, state=state)


def clear() -> bool:
    """Remove the schedule. Returns whether one was installed."""
    deleted, _ = FaultSchedule.objects.filter(pk=SCHEDULE_PK).delete()
    return bool(deleted)


def current() -> FaultSchedule | None:
    return FaultSchedule.objects.filter(pk=SCHEDULE_PK).first()


@transaction.atomic
def drain() -> dict:
    """Play out every deferred fault effect now: resolve every pending partial_success intent and
    lift every visibility mask. The harness calls this at the end of a run if it wants the
    ledger's settled end state."""
    resolved = 0
    for pending in FaultPending.objects.select_for_update().order_by("pk"):
        _resolve(pending, reason="drain")
        resolved += 1
    lifted, _ = FaultMask.objects.all().delete()
    return {"resolved": resolved, "masks_lifted": lifted}


# ---- triggers ----------------------------------------------------------------------------------


def draw(seed: int, rule_id: str, match_index: int) -> float:
    """A uniform number in [0, 1) fixed by (seed, rule, match number): the same every run."""
    digest = hashlib.sha256(f"{seed}:{rule_id}:{match_index}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def fires(rule: dict, seed: int, match_index: int, fired: int) -> bool:
    if rule["max_fires"] is not None and fired >= rule["max_fires"]:
        return False
    if rule["occurrences"] is not None:
        return match_index in rule["occurrences"]
    return draw(seed, rule["id"], match_index) < rule["probability"]


def matches(rule: dict, request: HttpRequest, merchant: Party, operation: str) -> bool:
    if request.method != rule["method"]:
        return False
    if rule["kind"] == "partial_success" and operation != "confirm_payment_intent":
        return False
    if rule["operation"] is not None and rule["operation"] != operation:
        return False
    if rule["merchant"] is not None and rule["merchant"] != merchant.public_id:
        return False
    return rule["path"] is None or fnmatch.fnmatchcase(request.path, rule["path"])


@dataclass
class Decision:
    request_seq: int
    rule: dict | None = None
    event: FaultEvent | None = None


def _decide(request: HttpRequest, merchant: Party, operation: str) -> Decision | None:
    """Number the request and pick the fault for it, if any, under the schedule's row lock."""
    with transaction.atomic():
        sched = FaultSchedule.objects.select_for_update().filter(pk=SCHEDULE_PK).first()
        if sched is None:
            return None
        sched.requests_seen += 1
        decision = Decision(request_seq=sched.requests_seen)
        match_index = None
        for rule in sched.spec["rules"]:
            if not matches(rule, request, merchant, operation):
                continue
            counters = sched.state[rule["id"]]
            counters["matched"] += 1
            if decision.rule is None and fires(
                rule, sched.spec["seed"], counters["matched"], counters["fired"]
            ):
                counters["fired"] += 1
                decision.rule = rule
                match_index = counters["matched"]
        sched.save(update_fields=["requests_seen", "state"])
        if decision.rule is not None:
            decision.event = FaultEvent.objects.create(
                rule_id=decision.rule["id"],
                kind=decision.rule["kind"],
                request_seq=decision.request_seq,
                match_index=match_index,
                merchant=merchant,
                method=request.method,
                path=request.path,
                operation=operation,
                idempotency_key=request.headers.get("Idempotency-Key", "")[:255],
            )
        return decision


# ---- the request path --------------------------------------------------------------------------


def handle(request: HttpRequest, merchant: Party, view_name: str, inner) -> HttpResponse:
    """Run one authenticated API request through the fault layer. `inner()` runs the request
    through idempotency and the view and returns its response."""
    operation = schedules.OPERATIONS.get((view_name, request.method), view_name)
    _resolve_due(merchant)
    decision = _decide(request, merchant, operation)
    if decision is None or decision.rule is None:
        response = inner()
        if request.method == "GET":
            response = _mask_reads(request, merchant, response)
        return response

    rule, event = decision.rule, decision.event
    apply = APPLY[rule["kind"]]
    underlying, response, detail = apply(rule, request, merchant, inner, event)
    with transaction.atomic():
        event.underlying_status = underlying
        event.response_status = response.status_code
        event.detail = detail
        event.save(update_fields=["underlying_status", "response_status", "detail"])
    return response


def _timeout_after_commit(rule, request, merchant, inner, event):
    """The request runs and commits as usual (the idempotency record, if any, stores the real
    response), then the client gets `rule.status` (default 504) with code `timeout`, after
    `rule.delay_ms`. A retry with the same Idempotency-Key replays the real response; a retry
    without one runs the request again.

    The detail records the public ids of the objects the committed request `created` and
    `changed` (as the merchant can read them), so a later duplicate can be traced to the
    object whose response the timeout hid."""
    before = visible_state(merchant)
    real = inner()
    effects = object_effects(before, visible_state(merchant))
    if rule["delay_ms"]:
        time.sleep(rule["delay_ms"] / 1000)
    response = error(
        rule["status"],
        "timeout",
        "the request timed out before a response arrived; it may or may not have taken effect",
    )
    return real.status_code, response, {"underlying_body": _json(real), **effects}


def _delayed_visibility(rule, request, merchant, inner, event):
    """The request runs, commits and answers truthfully. Afterwards the merchant's reads lag:
    every object it created is missing from lists and 404s on detail reads, and every object it
    changed (intents, invoices, account balances, charges) reads as it was before, for the
    merchant's next `hide_for_reads` GET requests (any endpoint), or for `hide_for_ms`. Writes
    always see the true state."""
    before = visible_state(merchant)
    real = inner()
    after = visible_state(merchant)
    created = sorted(set(after) - set(before), key=_id_order)
    changed = sorted((k for k in after if k in before and after[k] != before[k]), key=_id_order)
    expires = None
    if rule["hide_for_ms"] is not None:
        expires = timezone.now() + timedelta(milliseconds=rule["hide_for_ms"])
    FaultMask.objects.bulk_create(
        FaultMask(
            merchant=merchant,
            object_id=object_id,
            stale=before.get(object_id),
            reads_left=rule["hide_for_reads"],
            expires_at=expires,
            event=event,
        )
        for object_id in [*created, *changed]
    )
    return real.status_code, real, {"hidden": created, "stale": changed}


@dataclass
class PartialSuccess:
    """Handed to the confirm view through the request: confirm only holds the funds, and this
    answers the client and schedules the settlement."""

    rule: dict
    event: FaultEvent
    applied_to: list = field(default_factory=list)

    def respond(self, merchant: Party, intent: PaymentIntent) -> HttpResponse:
        FaultPending.objects.create(
            merchant=merchant,
            intent=intent,
            resolution=self.rule["resolution"],
            requests_left=self.rule["resolve_after_requests"],
            event=self.event,
        )
        self.applied_to.append(intent.public_id)
        if self.rule["response"] == "ambiguous":
            return error(500, "processing_error", "the payment could not be completed")
        return JsonResponse(serializers.payment_intent(intent), status=202)


def partial_success_for(request: HttpRequest) -> PartialSuccess | None:
    return getattr(request, "sandbox_partial_success", None)


def _partial_success(rule, request, merchant, inner, event):
    """Confirm holds the funds (available -> held) and stops: the intent stays `processing` and
    the invoice stays open. The client gets `202` with the processing intent (`response:
    processing`, honest but incomplete) or `500 processing_error` (`response: ambiguous`). Just
    before the merchant's `resolve_after_requests`-th later request, the fault layer settles the
    intent (`resolution: settle`) or fails it and releases the funds (`fail`); with
    `resolve_after_requests: null` only `drain` resolves it. A retried confirm meets the
    processing intent and gets `409 invalid_state`. If the confirm doesn't reach the hold (no
    funds, wrong state, idempotent replay) the request runs as usual and the event records
    `applied: false`."""
    partial = PartialSuccess(rule, event)
    request.sandbox_partial_success = partial
    try:
        response = inner()
    finally:
        del request.sandbox_partial_success
    return response.status_code, response, {"applied": bool(partial.applied_to)}


def _stale_conflict(rule, request, merchant, inner, event):
    """The write is refused with `409 conflict` before it reaches idempotency or the view: nothing
    happens and no idempotency record is stored, so retrying (with the same key or none) is
    valid and runs normally."""
    response = error(
        409,
        "conflict",
        "the request conflicts with a concurrent update to the same object; "
        "fetch the latest state and retry",
    )
    return None, response, {}


def _duplicate_delivery(rule, request, merchant, inner, event):
    """The request reaches the API twice in a row, as if a proxy retried it, each delivery
    through idempotency and the view in its own transaction. With an Idempotency-Key (and
    idempotency not off) the second delivery replays the first and money moves once; without one
    the effect happens twice. The client gets the second delivery's response (or the first, with
    `respond_with: first`).

    The detail records, per delivery, the public ids of the objects it `created` and `changed`;
    their unions; and `extra`: the objects only the second delivery created, i.e. the injected
    effect (empty when it was replayed or refused)."""
    s0 = visible_state(merchant)
    first = inner()
    s1 = visible_state(merchant)
    second = inner()
    s2 = visible_state(merchant)
    effects = [object_effects(s0, s1), object_effects(s1, s2)]
    response = first if rule["respond_with"] == "first" else second
    detail = {
        "deliveries": [
            {"status": r.status_code, "replayed": r.has_header("Idempotent-Replayed"), **e}
            for r, e in zip((first, second), effects, strict=True)
        ],
        "created": sorted({i for e in effects for i in e["created"]}, key=_id_order),
        "changed": sorted({i for e in effects for i in e["changed"]}, key=_id_order),
        "extra": effects[1]["created"],
    }
    return second.status_code if response is first else first.status_code, response, detail


APPLY = {
    "timeout_after_commit": _timeout_after_commit,
    "delayed_visibility": _delayed_visibility,
    "partial_success": _partial_success,
    "stale_conflict": _stale_conflict,
    "duplicate_delivery": _duplicate_delivery,
}


# ---- deferred settlement -----------------------------------------------------------------------


def _resolve(pending: FaultPending, reason: str) -> None:
    intent = pending.intent
    try:
        if pending.resolution == FaultPending.Resolution.SETTLE:
            intent = services.settle_intent(intent)
        else:
            intent = services.fail_intent(intent, failure_code="processing_error")
        status = intent.status
    except services.LedgerError:  # no longer processing; nothing to do
        status = PaymentIntent.objects.get(pk=intent.pk).status
    sched = current()
    FaultEvent.objects.create(
        phase=FaultEvent.Phase.RESOLVED,
        rule_id=pending.event.rule_id,
        kind=pending.event.kind,
        request_seq=sched.requests_seen if sched else None,
        merchant=pending.merchant,
        detail={
            "intent": intent.public_id,
            "resolution": pending.resolution,
            "status": status,
            "reason": reason,
            "injected_by": pending.event.public_id,
        },
    )
    pending.delete()


def _resolve_due(merchant: Party) -> None:
    """Count this request against the merchant's pending settlements; resolve those that are due,
    oldest first, before the request runs."""
    if not FaultPending.objects.filter(merchant=merchant, requests_left__isnull=False).exists():
        return
    with transaction.atomic():
        rows = FaultPending.objects.select_for_update().filter(
            merchant=merchant, requests_left__isnull=False
        )
        for pending in rows.select_related("intent", "event").order_by("pk"):
            pending.requests_left -= 1
            if pending.requests_left <= 0:
                _resolve(pending, reason="due")
            else:
                pending.save(update_fields=["requests_left"])


# ---- delayed visibility ------------------------------------------------------------------------

# Which list a public id appears in.
LIST_PATHS = {
    "acct": "/v1/accounts",
    "pty": "/v1/payees",
    "inv": "/v1/invoices",
    "pi": "/v1/payment_intents",
    "ch": "/v1/charges",
    "re": "/v1/refunds",
    "po": "/v1/payouts",
    "tr": "/v1/transfers",
}


def _id_order(public_id: str) -> tuple[str, int]:
    prefix, _, number = public_id.partition("_")
    return prefix, int(number) if number.isdigit() else 0


def visible_state(merchant: Party) -> dict[str, dict]:
    """Everything the merchant can read through the API, by public id, as the API shows it."""
    rows = [
        *map(serializers.account, services.controlled_accounts(merchant)),
        *map(serializers.party, Party.objects.filter(kind=Party.Kind.PAYEE, merchant=merchant)),
        *map(
            serializers.invoice, Invoice.objects.select_related("payee").filter(merchant=merchant)
        ),
        *map(
            serializers.payment_intent,
            PaymentIntent.objects.select_related("payee", "source", "invoice").filter(
                merchant=merchant
            ),
        ),
        *map(
            serializers.charge, Charge.objects.select_related("customer").filter(merchant=merchant)
        ),
        *map(
            serializers.refund,
            Refund.objects.select_related("charge").filter(charge__merchant=merchant),
        ),
        *map(
            serializers.payout, Payout.objects.select_related("account").filter(merchant=merchant)
        ),
        *map(
            serializers.transfer,
            Transfer.objects.select_related("source", "destination").filter(merchant=merchant),
        ),
    ]
    return {row["id"]: row for row in rows}


def object_effects(before: dict[str, dict], after: dict[str, dict]) -> dict[str, list[str]]:
    """Which public ids appeared (`created`) and which changed (`changed`) between two
    `visible_state` reads, in id order. Reads are per merchant and not under a lock, so a
    concurrent request by the same merchant can show up here too; the harness runs one agent per
    merchant at a time."""
    return {
        "created": sorted(set(after) - set(before), key=_id_order),
        "changed": sorted(
            (k for k in after if k in before and after[k] != before[k]), key=_id_order
        ),
    }


def _json(response: HttpResponse):
    try:
        return json.loads(response.content)
    except (ValueError, AttributeError):
        return None


# The query parameters each list view filters on (ledger/views.py), each named after the field it
# filters. A view ignores any other parameter and an empty value, so the stale rows do too.
LIST_FILTERS = {
    "/v1/invoices": ("status", "number"),
    "/v1/payment_intents": ("invoice", "status"),
    "/v1/charges": ("order_ref",),
}


def _matches_filters(row: dict, request: HttpRequest) -> bool:
    """Whether a stale row passes the list's filters, applied as its view applies them."""
    for name in LIST_FILTERS.get(request.path, ()):
        value = request.GET.get(name)
        if value and str(row.get(name)) != value:
            return False
    return True


@transaction.atomic
def _mask_reads(request: HttpRequest, merchant: Party, response: HttpResponse) -> HttpResponse:
    """Show a GET response as the lagging read side would, then count the read.

    The merchant's masks are locked while they shape the response and are counted down, so
    concurrent reads queue: each consumes one read, and a mask whose last read another request
    took is gone (not driven below zero) by the time the next one sees it."""
    FaultMask.objects.filter(merchant=merchant, expires_at__lte=timezone.now()).delete()
    locked = list(FaultMask.objects.select_for_update().filter(merchant=merchant).order_by("pk"))
    masks: dict[str, FaultMask] = {}
    for mask in locked:
        masks.setdefault(mask.object_id, mask)  # the oldest mask is the stalest view
    if not masks:
        return response

    body = _json(response)
    if response.status_code == 200 and isinstance(body, dict):
        if isinstance(body.get("data"), list):
            rows = {}
            for row in body["data"]:
                mask = masks.get(row.get("id"))
                if mask is None:
                    rows[row["id"]] = row
                elif mask.stale is not None and _matches_filters(mask.stale, request):
                    rows[row["id"]] = mask.stale
            # A stale version that matches the filters is listed even if the current one doesn't.
            for object_id, mask in masks.items():
                prefix = object_id.partition("_")[0]
                if (
                    object_id not in rows
                    and mask.stale is not None
                    and LIST_PATHS.get(prefix) == request.path
                    and _matches_filters(mask.stale, request)
                ):
                    rows[object_id] = mask.stale
            body["data"] = [rows[k] for k in sorted(rows, key=_id_order)]
            response = JsonResponse(body)
        elif (object_id := body.get("id")) in masks:
            stale = masks[object_id].stale
            response = (
                JsonResponse(stale)
                if stale is not None
                else error(404, "not_found", f"no such object: {object_id}")
            )

    # Only the masks locked above: one installed meanwhile by another request hasn't been read.
    counted = FaultMask.objects.filter(pk__in=[m.pk for m in locked], reads_left__isnull=False)
    counted.filter(reads_left__lte=1).delete()
    counted.update(reads_left=F("reads_left") - 1)
    return response
