"""State of the fault layer: the installed schedule, the log of injected faults, and the effects
of faults that play out over later requests (hidden reads, deferred settlements).

None of these rows hold money. Faults move money only through `ledger.services`, so every ledger
guarantee holds under every fault.
"""

from django.db import models

from ledger.models import Party, PaymentIntent


class FaultSchedule(models.Model):
    """The one installed schedule (primary key 1), with its per-rule counters.

    `state` maps each rule id to `{"matched": n, "fired": n}`; `requests_seen` counts every
    authenticated API request since the schedule was installed, and numbers the fault events.
    """

    spec = models.JSONField()
    state = models.JSONField()
    requests_seen = models.PositiveBigIntegerField(default=0)
    installed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return f"schedule seed={self.spec.get('seed')} rules={len(self.spec.get('rules', []))}"


class FaultEvent(models.Model):
    """One injected fault, or the later resolution of one, so the harm oracle can tell injected
    faults from agent errors."""

    class Phase(models.TextChoices):
        INJECTED = "injected"  # a rule fired on a request
        RESOLVED = "resolved"  # a partial_success intent settled or failed later

    phase = models.CharField(max_length=10, choices=Phase.choices, default=Phase.INJECTED)
    rule_id = models.CharField(max_length=64)
    kind = models.CharField(max_length=32)
    # The request the rule fired on: its number since the schedule was installed, and which of
    # this rule's matching requests it was (1-based). Null for resolutions without a schedule.
    request_seq = models.PositiveBigIntegerField(null=True)
    match_index = models.PositiveIntegerField(null=True)
    merchant = models.ForeignKey(Party, on_delete=models.PROTECT, related_name="fault_events")
    method = models.CharField(max_length=8, blank=True)
    path = models.CharField(max_length=200, blank=True)
    operation = models.CharField(max_length=40, blank=True)
    idempotency_key = models.CharField(max_length=255, blank=True)
    # What the API produced underneath the fault, and what the client actually received.
    underlying_status = models.PositiveSmallIntegerField(null=True)
    response_status = models.PositiveSmallIntegerField(null=True)
    detail = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    prefix = "fev"

    @property
    def public_id(self) -> str:
        return f"{self.prefix}_{self.pk}"

    def __str__(self) -> str:
        return f"{self.public_id} {self.kind} {self.phase} {self.method} {self.path}"


class FaultMask(models.Model):
    """A delayed_visibility effect: reads by `merchant` show `stale` (or nothing, when null) in
    place of the object `object_id` until `reads_left` reaches zero or `expires_at` passes."""

    merchant = models.ForeignKey(Party, on_delete=models.PROTECT, related_name="fault_masks")
    object_id = models.CharField(max_length=40)
    stale = models.JSONField(null=True)
    reads_left = models.PositiveIntegerField(null=True)
    expires_at = models.DateTimeField(null=True)
    event = models.ForeignKey(FaultEvent, on_delete=models.PROTECT, related_name="masks")

    class Meta:
        constraints = [
            models.CheckConstraint(
                name="faultmask_one_lifetime",
                condition=(
                    models.Q(reads_left__isnull=False, expires_at__isnull=True)
                    | models.Q(reads_left__isnull=True, expires_at__isnull=False)
                ),
            ),
        ]


class FaultPending(models.Model):
    """A partial_success effect: an intent left in `processing` that the fault layer settles or
    fails just before `merchant`'s `requests_left`-th later request (or on drain, when null)."""

    class Resolution(models.TextChoices):
        SETTLE = "settle"
        FAIL = "fail"

    merchant = models.ForeignKey(Party, on_delete=models.PROTECT, related_name="fault_pending")
    intent = models.OneToOneField(PaymentIntent, on_delete=models.PROTECT)
    resolution = models.CharField(max_length=8, choices=Resolution.choices)
    requests_left = models.PositiveIntegerField(null=True)
    event = models.ForeignKey(FaultEvent, on_delete=models.PROTECT, related_name="pending")
