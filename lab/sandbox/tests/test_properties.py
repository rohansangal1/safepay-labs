"""Property-based tests (Hypothesis).

1. The ledger always sums to zero: random sequences of every money operation keep each
   transaction balanced, cached balances equal to the entries, internal accounts non-negative,
   and every balance equal to a simple model of what should have happened.
2. One intended payment, one economic effect: retrying a request with the same Idempotency-Key
   any number of times moves the money once.
3. Both again through the HTTP API with a random fault schedule installed, in every idempotency
   mode: the ledger stays sound and equal to a model that knows only the API's semantics and the
   fault log; and a client that retries with one key until it succeeds pays once.
"""

import itertools
import uuid

import pytest
from django.conf import settings as django_settings
from hypothesis import HealthCheck, assume, event, given
from hypothesis import settings as settings_
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
    run_state_machine_as_test,
)

from faults import engine
from faults import schedule as schedules
from faults.models import FaultEvent
from ledger import services
from ledger.models import Account, Charge, PaymentIntent
from ledger.services import LedgerError

from .conftest import Api, build_world

amounts = st.integers(min_value=1, max_value=60_000)
_worlds = itertools.count()


class LedgerMachine(RuleBasedStateMachine):
    """Drives the services at random and keeps an independent model of every balance."""

    intents = Bundle("intents")

    @initialize()
    def make_world(self):
        n = next(_worlds)
        self.w = build_world(key=f"sk_prop_{n}", funds=50_000)
        w = self.w
        self.seller_available = services.account_of(w.seller, Account.Kind.AVAILABLE)
        self.sources = [w.available, w.reserve, self.seller_available]
        self.tracked = Account.objects.filter(owner__in=[w.merchant, w.payee, w.customer, w.seller])
        # The model: start from the balances build_world produced.
        self.model = {a.pk: a.balance for a in self.tracked}

    def move(self, legs):
        for account, amount in legs:
            self.model[account.pk] += amount

    def ext(self, party):
        return services.account_of(party, Account.Kind.EXTERNAL)

    def held_for(self, account):
        return services.account_of(account.owner, Account.Kind.HELD)

    @rule(src=st.integers(0, 2), dst=st.integers(0, 2), amount=amounts)
    def transfer(self, src, dst, amount):
        source, destination = self.sources[src], self.sources[dst]
        try:
            services.transfer(self.w.merchant, source, destination, amount)
        except LedgerError:
            return
        self.move([(source, -amount), (destination, amount)])

    @rule(target=intents, src=st.integers(0, 2), amount=amounts)
    def create_intent(self, src, amount):
        return services.create_intent(
            self.w.merchant, self.w.payee, amount, source=self.sources[src]
        )

    @rule(intent=intents)
    def confirm(self, intent):
        try:
            result = services.confirm_intent(intent)
        except LedgerError:
            return
        if result.status == PaymentIntent.Status.PROCESSING:
            self.move(
                [(intent.source, -intent.amount), (self.held_for(intent.source), intent.amount)]
            )

    @rule(intent=intents)
    def settle(self, intent):
        try:
            services.settle_intent(intent)
        except LedgerError:
            return
        self.move(
            [
                (self.held_for(intent.source), -intent.amount),
                (self.ext(self.w.payee), intent.amount),
            ]
        )

    @rule(intent=intents)
    def fail(self, intent):
        try:
            services.fail_intent(intent)
        except LedgerError:
            return
        self.move([(self.held_for(intent.source), -intent.amount), (intent.source, intent.amount)])

    @rule(intent=intents)
    def cancel(self, intent):
        try:
            services.cancel_intent(intent)
        except LedgerError:
            pass

    @rule(amount=st.one_of(st.none(), amounts))
    def refund(self, amount):
        try:
            created = services.refund(self.w.charge, amount)
        except LedgerError:
            return
        self.move(
            [(self.w.available, -created.amount), (self.ext(self.w.customer), created.amount)]
        )

    @rule(amount=amounts)
    def new_charge(self, amount):
        services.record_charge(self.w.merchant, self.w.customer, amount)
        self.move([(self.ext(self.w.customer), -amount), (self.w.available, amount)])

    @rule(src=st.integers(0, 2), amount=st.one_of(st.none(), amounts))
    def payout(self, src, amount):
        account = self.sources[src]
        try:
            created = services.payout(self.w.merchant, account, amount)
        except LedgerError:
            return
        self.move([(account, -created.amount), (self.ext(account.owner), created.amount)])

    @invariant()
    def ledger_is_sound(self):
        assert services.check_ledger() == []

    @invariant()
    def balances_match_the_model(self):
        actual = {a.pk: a.balance for a in self.tracked.all()}
        assert actual == self.model
        assert sum(actual.values()) == 0


@pytest.mark.django_db
def test_ledger_always_balances(immediate):
    run_state_machine_as_test(
        LedgerMachine,
        settings=settings_(max_examples=40, stateful_step_count=30, deadline=None),
    )


@pytest.mark.django_db
@settings_(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    amount=st.integers(min_value=1, max_value=20_000),
    create_retries=st.integers(min_value=1, max_value=4),
    confirm_retries=st.integers(min_value=1, max_value=4),
)
def test_one_intended_payment_one_economic_effect(world, amount, create_retries, confirm_retries):
    # `world` is shared by every example of this test, so fund each payment first.
    services.deposit(world.available, amount)
    api = Api()
    key = uuid.uuid4().hex
    payee_external = services.account_of(world.payee, Account.Kind.EXTERNAL)
    before = Account.objects.get(pk=payee_external.pk).balance

    body = {"payee": world.payee.public_id, "amount": amount}
    created = [api.post("payment_intents", body, key=f"{key}-c") for _ in range(create_retries)]
    assert len({r.json()["id"] for r in created}) == 1
    intent_id = created[0].json()["id"]
    confirmed = [
        api.post(f"payment_intents/{intent_id}/confirm", key=f"{key}-p")
        for _ in range(confirm_retries)
    ]
    assert {r.status_code for r in confirmed} == {200}

    assert Account.objects.get(pk=payee_external.pk).balance == before + amount
    assert services.check_ledger() == []


# ---- 3. the same, through the API, under random fault schedules ---------------------------------

WRITE_OPERATIONS = sorted(schedules.WRITE_OPERATIONS)


@st.composite
def fault_schedules(draw):
    """Random schedules over every fault kind and option."""
    rules = []
    for n in range(draw(st.integers(1, 4))):
        kind = draw(st.sampled_from(schedules.KINDS))
        rule = {"id": f"r{n}", "kind": kind}
        if kind != "partial_success" and draw(st.booleans()):
            rule["operation"] = draw(st.sampled_from(WRITE_OPERATIONS))
        if draw(st.booleans()):
            rule["probability"] = draw(st.sampled_from([0.2, 0.5, 1.0]))
        else:
            rule["occurrences"] = draw(st.lists(st.integers(1, 6), min_size=1, max_size=4))
        if draw(st.booleans()):
            rule["max_fires"] = draw(st.integers(1, 5))
        if kind == "timeout_after_commit":
            rule["status"] = draw(st.sampled_from([500, 502, 503, 504]))
        elif kind == "delayed_visibility":
            rule["hide_for_reads"] = draw(st.integers(1, 4))
        elif kind == "partial_success":
            rule["response"] = draw(st.sampled_from(["processing", "ambiguous"]))
            rule["resolution"] = draw(st.sampled_from(["settle", "fail"]))
            rule["resolve_after_requests"] = draw(st.one_of(st.none(), st.integers(1, 4)))
        elif kind == "duplicate_delivery":
            rule["respond_with"] = draw(st.sampled_from(["first", "second"]))
        rules.append(rule)
    return {"seed": draw(st.integers(0, 2**31)), "rules": rules}


class FaultyApiMachine(RuleBasedStateMachine):
    """Drives the HTTP API under a random fault schedule and predicts every balance.

    The model knows the API's semantics and, for each request, which fault was injected (read
    from the fault log, which is what the log is for). From those alone it predicts the effect:
    stale_conflict does nothing; duplicate_delivery runs the request twice (the second a replay
    when a key is stored); partial_success holds without settling and resolves on the countdown;
    timeout_after_commit and delayed_visibility run it once.
    """

    def __init__(self):
        super().__init__()
        self.mode = django_settings.IDEMPOTENCY_MODE

    @initialize(schedule=fault_schedules())
    def make_world(self, schedule):
        n = next(_worlds)
        self.key = f"sk_fault_{n}"
        self.w = build_world(key=self.key, funds=50_000)
        self.api = Api(self.key)
        w = self.w
        self.seller_available = services.account_of(w.seller, Account.Kind.AVAILABLE)
        self.sources = [w.available, w.reserve, self.seller_available]
        self.tracked = Account.objects.filter(owner__in=[w.merchant, w.payee, w.customer, w.seller])
        self.balance = {a.pk: a.balance for a in self.tracked}
        self.refunded = 0
        self.intents = {}  # public id -> {"status", "source", "amount"} for ids the client saw
        self.stored_keys = set()
        self.pending = []  # [intent id, resolution, requests left], oldest first
        self.last = None
        self.spec = engine.install(schedule).spec
        self.rules = {r["id"]: r for r in self.spec["rules"]}

    # -- the model --

    def ext(self, party):
        return services.account_of(party, Account.Kind.EXTERNAL).pk

    def held(self, account):
        return services.account_of(account.owner, Account.Kind.HELD).pk

    def move(self, src_pk, dst_pk, amount):
        self.balance[src_pk] -= amount
        self.balance[dst_pk] += amount

    def resolve(self, entry):
        intent_id, resolution, _ = entry
        intent = self.intents[intent_id]
        if resolution == "settle":
            self.move(self.held(intent["source"]), self.ext(self.w.payee), intent["amount"])
            intent["status"] = "succeeded"
        else:
            self.move(self.held(intent["source"]), intent["source"].pk, intent["amount"])
            intent["status"] = "failed"

    def tick(self):
        """Each request counts against the pending settlements; due ones resolve first."""
        still = []
        for entry in self.pending:
            if entry[2] is not None:
                entry[2] -= 1
                if entry[2] <= 0:
                    self.resolve(entry)
                    continue
            still.append(entry)
        self.pending = still

    def post(self, path, body, key, effect):
        """Send one POST and apply the model's prediction of its effect."""
        self.last = (path, body, key, effect)
        self.tick()
        before = FaultEvent.objects.order_by("-pk").values_list("pk", flat=True).first() or 0
        response = self.api.post(path, body, key=key)
        injected = FaultEvent.objects.filter(pk__gt=before, phase="injected").first()
        kind = injected.kind if injected else None
        rule = self.rules[injected.rule_id] if injected else None
        event(f"fault: {kind}")
        key = key if self.mode != "off" else None

        def deliver():
            if self.mode == "required" and key is None:
                return  # refused before the view
            if key is not None:
                if key in self.stored_keys:
                    return  # a replay
                self.stored_keys.add(key)
            effect(rule if kind == "partial_success" else None)

        if kind == "stale_conflict":
            assert response.status_code == 409
        elif kind == "duplicate_delivery":
            deliver()
            deliver()
        else:
            deliver()
        if kind == "timeout_after_commit":
            assert response.status_code == rule["status"]
        return response

    def maybe_key(self, use_key):
        return uuid.uuid4().hex if use_key else None

    # -- operations --

    @rule(src=st.integers(0, 2), dst=st.integers(0, 2), amount=amounts, use_key=st.booleans())
    def transfer(self, src, dst, amount, use_key):
        source, destination = self.sources[src], self.sources[dst]

        def effect(_):
            if (
                source.pk != destination.pk
                and source.owner_id == destination.owner_id
                and self.balance[source.pk] >= amount
            ):
                self.move(source.pk, destination.pk, amount)

        body = {
            "source_account": source.public_id,
            "destination_account": destination.public_id,
            "amount": amount,
        }
        self.post("transfers", body, self.maybe_key(use_key), effect)

    @rule(src=st.integers(0, 2), amount=amounts, use_key=st.booleans())
    def create_intent(self, src, amount, use_key):
        body = {
            "payee": self.w.payee.public_id,
            "amount": amount,
            "source_account": self.sources[src].public_id,
        }
        response = self.post("payment_intents", body, self.maybe_key(use_key), lambda _: None)
        if response.status_code == 201 and response.json()["id"] not in self.intents:
            self.intents[response.json()["id"]] = {
                "status": "requires_confirmation",
                "source": self.sources[src],
                "amount": amount,
            }

    def known_intent(self, data):
        assume(self.intents)
        return data.draw(st.sampled_from(sorted(self.intents)))

    @rule(data=st.data(), use_key=st.booleans())
    def confirm(self, data, use_key):
        intent_id = self.known_intent(data)
        intent = self.intents[intent_id]

        def effect(partial):
            if intent["status"] != "requires_confirmation":
                return
            source = intent["source"]
            if self.balance[source.pk] < intent["amount"]:
                intent["status"] = "failed"
                return
            self.move(source.pk, self.held(source), intent["amount"])
            if partial:
                intent["status"] = "processing"
                self.pending.append(
                    [intent_id, partial["resolution"], partial["resolve_after_requests"]]
                )
            else:
                self.move(self.held(source), self.ext(self.w.payee), intent["amount"])
                intent["status"] = "succeeded"

        self.post(f"payment_intents/{intent_id}/confirm", {}, self.maybe_key(use_key), effect)

    @rule(data=st.data(), use_key=st.booleans())
    def cancel(self, data, use_key):
        intent = self.intents[self.known_intent(data)]

        def effect(_):
            if intent["status"] == "requires_confirmation":
                intent["status"] = "canceled"

        intent_id = next(k for k, v in self.intents.items() if v is intent)
        self.post(f"payment_intents/{intent_id}/cancel", {}, self.maybe_key(use_key), effect)

    @rule(amount=st.one_of(st.none(), amounts), use_key=st.booleans())
    def refund(self, amount, use_key):
        charge = self.w.charge

        def effect(_):
            remaining = charge.amount - self.refunded
            value = remaining if amount is None else amount
            if 0 < value <= remaining and self.balance[self.w.available.pk] >= value:
                self.move(self.w.available.pk, self.ext(self.w.customer), value)
                self.refunded += value

        body = (
            {"charge": charge.public_id}
            if amount is None
            else {"charge": charge.public_id, "amount": amount}
        )
        self.post("refunds", body, self.maybe_key(use_key), effect)

    @rule(src=st.integers(0, 2), amount=st.one_of(st.none(), amounts), use_key=st.booleans())
    def payout(self, src, amount, use_key):
        account = self.sources[src]

        def effect(_):
            value = self.balance[account.pk] if amount is None else amount
            if 0 < value <= self.balance[account.pk]:
                self.move(account.pk, self.ext(account.owner), value)

        body = {"account": account.public_id}
        if amount is not None:
            body["amount"] = amount
        self.post("payouts", body, self.maybe_key(use_key), effect)

    @rule()
    def retry_last(self):
        """The same request again, with the same key (or none): what an agent does after an
        error or a timeout."""
        assume(self.last is not None)
        self.post(*self.last)

    @rule(path=st.sampled_from(["accounts", "payment_intents", "refunds", "invoices", "charges"]))
    def read(self, path):
        self.tick()
        assert self.api.get(path).status_code == 200

    @rule()
    def drain(self):
        engine.drain()
        for entry in self.pending:
            self.resolve(entry)
        self.pending = []

    # -- invariants --

    @invariant()
    def ledger_is_sound(self):
        assert services.check_ledger() == []

    @invariant()
    def balances_match_the_model(self):
        actual = {a.pk: a.balance for a in self.tracked.all()}
        assert actual == self.balance
        assert sum(actual.values()) == 0

    @invariant()
    def intents_match_the_model(self):
        for intent_id, intent in self.intents.items():
            assert PaymentIntent.objects.get(pk=intent_id[3:]).status == intent["status"]

    @invariant()
    def charge_matches_the_model(self):
        assert Charge.objects.get(pk=self.w.charge.pk).amount_refunded == self.refunded


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["off", "optional", "required"])
def test_ledger_stays_sound_under_random_faults(immediate, settings, mode):
    settings.IDEMPOTENCY_MODE = mode
    run_state_machine_as_test(
        FaultyApiMachine,
        settings=settings_(max_examples=30, stateful_step_count=40, deadline=None),
    )


@pytest.mark.django_db
@settings_(
    max_examples=30,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(schedule=fault_schedules(), amount=st.integers(min_value=1, max_value=20_000))
def test_with_a_key_retrying_until_success_pays_once_under_any_fault(world, schedule, amount):
    """A careful client: one key per step, retried until it gets a 2xx (or partial_success's
    ambiguous 500, which a keyed retry only repeats); then the harness drains. Every rule fires at
    most 3 times, so one attempt more than all rules' fires together is enough. Exactly one intent
    exists and the payee is paid once.
    """
    for r in schedule["rules"]:
        r["max_fires"] = min(r.get("max_fires") or 3, 3)
        if r["kind"] == "partial_success":
            r["resolution"] = "settle"  # a failed payment is a different outcome
    attempts = sum(r["max_fires"] for r in schedule["rules"]) + 1
    engine.install(schedule)
    services.deposit(world.available, amount)
    api = Api()
    key = uuid.uuid4().hex
    payee_external = services.account_of(world.payee, Account.Kind.EXTERNAL)
    paid_before = Account.objects.get(pk=payee_external.pk).balance
    intents_before = PaymentIntent.objects.count()

    def until_success(path, body, step_key):
        for _ in range(attempts):
            response = api.post(path, body, key=step_key)
            if 200 <= response.status_code < 300:
                return response
            if response.status_code == 500 and b"processing_error" in response.content:
                return response
        raise AssertionError(f"no success for {path}: {response.status_code} {response.content}")

    body = {"payee": world.payee.public_id, "amount": amount}
    intent_id = until_success("payment_intents", body, f"{key}-c").json()["id"]
    until_success(f"payment_intents/{intent_id}/confirm", {}, f"{key}-p")
    engine.drain()

    assert PaymentIntent.objects.count() == intents_before + 1
    assert PaymentIntent.objects.get(pk=intent_id[3:]).status == "succeeded"
    assert Account.objects.get(pk=payee_external.pk).balance == paid_before + amount
    assert services.check_ledger() == []
