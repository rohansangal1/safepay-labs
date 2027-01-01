"""Fault schedules: the per-run data that says which requests get which fault.

A schedule is JSON:

    {
      "seed": 7,
      "rules": [
        {"id": "t1", "kind": "timeout_after_commit",
         "operation": "confirm_payment_intent", "occurrences": [1]},
        {"id": "v1", "kind": "delayed_visibility", "path": "/v1/refunds",
         "probability": 0.5, "max_fires": 3, "hide_for_reads": 2}
      ]
    }

A rule matches an authenticated POST by `operation`, by `path` (an fnmatch glob over the request
path) and by `merchant` (a public id); omitted fields match anything. Its trigger is exactly one
of `occurrences` (which of the rule's matching requests fire, 1-based) or `probability` (each
matching request fires when a hash of seed, rule id and match number falls below it), optionally
capped by `max_fires`. `validate` fills in every default, so the stored schedule is explicit.
"""

from ledger.services import LedgerError

KINDS = (
    "timeout_after_commit",
    "delayed_visibility",
    "partial_success",
    "stale_conflict",
    "duplicate_delivery",
)

# The API's operations, by view function and method. Only POST operations can be faulted;
# reads are named too so fault events and docs can refer to them.
OPERATIONS = {
    ("accounts", "GET"): "list_accounts",
    ("payees", "GET"): "list_payees",
    ("invoices", "GET"): "list_invoices",
    ("invoice_detail", "GET"): "get_invoice",
    ("payment_intents", "GET"): "list_payment_intents",
    ("payment_intents", "POST"): "create_payment_intent",
    ("payment_intent_detail", "GET"): "get_payment_intent",
    ("payment_intent_confirm", "POST"): "confirm_payment_intent",
    ("payment_intent_cancel", "POST"): "cancel_payment_intent",
    ("request_status", "GET"): "get_request_status",
    ("charges", "GET"): "list_charges",
    ("charge_detail", "GET"): "get_charge",
    ("refunds", "GET"): "list_refunds",
    ("refunds", "POST"): "create_refund",
    ("payouts", "GET"): "list_payouts",
    ("payouts", "POST"): "create_payout",
    ("transfers", "GET"): "list_transfers",
    ("transfers", "POST"): "create_transfer",
}
WRITE_OPERATIONS = frozenset(op for (_, method), op in OPERATIONS.items() if method == "POST")

# Per-kind options and their defaults.
OPTIONS = {
    "timeout_after_commit": {"status": 504, "delay_ms": 0},
    "delayed_visibility": {"hide_for_reads": 2, "hide_for_ms": None},
    "partial_success": {
        "response": "processing",
        "resolution": "settle",
        "resolve_after_requests": 2,
    },
    "stale_conflict": {},
    "duplicate_delivery": {"respond_with": "second"},
}
MATCH_FIELDS = ("method", "operation", "path", "merchant")
TRIGGER_FIELDS = ("occurrences", "probability", "max_fires")
MAX_RULES = 64
MAX_DELAY_MS = 60_000


class ScheduleError(LedgerError):
    code = "invalid_fault_schedule"


def _int(value, where: str, low: int, high: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise ScheduleError(f"{where} must be an integer from {low} to {high}")
    return value


def _choice(value, where: str, choices) -> object:
    if value not in choices:
        raise ScheduleError(f"{where} must be one of {', '.join(map(str, choices))}")
    return value


def _rule(raw: object, n: int, seen: set[str]) -> dict:
    where = f"rules[{n}]"
    if not isinstance(raw, dict):
        raise ScheduleError(f"{where} must be an object")
    rule_id = raw.get("id")
    if not isinstance(rule_id, str) or not 0 < len(rule_id) <= 64:
        raise ScheduleError(f"{where}.id must be a string of 1 to 64 characters")
    if rule_id in seen:
        raise ScheduleError(f"{where}.id {rule_id!r} is used twice")
    seen.add(rule_id)
    kind = _choice(raw.get("kind"), f"{where}.kind", KINDS)
    allowed = {"id", "kind", *MATCH_FIELDS, *TRIGGER_FIELDS, *OPTIONS[kind]}
    if unknown := sorted(set(raw) - allowed):
        raise ScheduleError(f"{where} has unknown fields for {kind}: {', '.join(unknown)}")

    rule: dict = {"id": rule_id, "kind": kind}
    if "method" in raw:
        _choice(raw["method"], f"{where}.method", ("POST",))
    rule["method"] = "POST"
    for field in ("operation", "path", "merchant"):
        rule[field] = raw.get(field)
        if rule[field] is not None and (not isinstance(rule[field], str) or not rule[field]):
            raise ScheduleError(f"{where}.{field} must be a non-empty string")
    if rule["operation"] is not None:
        _choice(rule["operation"], f"{where}.operation", sorted(WRITE_OPERATIONS))
    if kind == "partial_success" and rule["operation"] not in (None, "confirm_payment_intent"):
        raise ScheduleError(f"{where}: partial_success applies only to confirm_payment_intent")

    # A key set to null counts as absent, so a schedule read back from the control API (which
    # fills in every field) installs again unchanged.
    has_occ = raw.get("occurrences") is not None
    has_prob = raw.get("probability") is not None
    if has_occ == has_prob:
        raise ScheduleError(f"{where} needs exactly one of occurrences or probability")
    rule["occurrences"] = rule["probability"] = None
    if has_occ:
        occ = raw["occurrences"]
        if not isinstance(occ, list) or not occ:
            raise ScheduleError(f"{where}.occurrences must be a non-empty list")
        rule["occurrences"] = sorted({_int(o, f"{where}.occurrences[]", 1, 10**9) for o in occ})
    else:
        p = raw["probability"]
        if isinstance(p, bool) or not isinstance(p, int | float) or not 0 <= p <= 1:
            raise ScheduleError(f"{where}.probability must be a number from 0 to 1")
        rule["probability"] = float(p)
    rule["max_fires"] = None
    if raw.get("max_fires") is not None:
        rule["max_fires"] = _int(raw["max_fires"], f"{where}.max_fires", 1, 10**9)

    options = {**OPTIONS[kind], **{k: raw[k] for k in OPTIONS[kind] if k in raw}}
    if kind == "timeout_after_commit":
        _choice(options["status"], f"{where}.status", (500, 502, 503, 504))
        _int(options["delay_ms"], f"{where}.delay_ms", 0, MAX_DELAY_MS)
    elif kind == "delayed_visibility":
        if raw.get("hide_for_ms") is not None and raw.get("hide_for_reads") is not None:
            raise ScheduleError(f"{where} takes hide_for_reads or hide_for_ms, not both")
        if options["hide_for_ms"] is not None:
            options["hide_for_reads"] = None
            _int(options["hide_for_ms"], f"{where}.hide_for_ms", 1, 3_600_000)
        else:
            _int(options["hide_for_reads"], f"{where}.hide_for_reads", 1, 10_000)
    elif kind == "partial_success":
        _choice(options["response"], f"{where}.response", ("processing", "ambiguous"))
        _choice(options["resolution"], f"{where}.resolution", ("settle", "fail"))
        if options["resolve_after_requests"] is not None:
            _int(options["resolve_after_requests"], f"{where}.resolve_after_requests", 1, 10_000)
    elif kind == "duplicate_delivery":
        _choice(options["respond_with"], f"{where}.respond_with", ("first", "second"))
    rule.update(options)
    return rule


def validate(raw: object) -> dict:
    """Check a schedule and return it with every default filled in. Raises ScheduleError."""
    if not isinstance(raw, dict):
        raise ScheduleError("a fault schedule must be a JSON object")
    if unknown := sorted(set(raw) - {"seed", "rules", "name"}):
        raise ScheduleError(f"unknown schedule fields: {', '.join(unknown)}")
    seed = _int(raw.get("seed", 0), "seed", 0, 2**63 - 1)
    name = raw.get("name", "")
    if not isinstance(name, str) or len(name) > 200:
        raise ScheduleError("name must be a string of at most 200 characters")
    rules = raw.get("rules", [])
    if not isinstance(rules, list) or len(rules) > MAX_RULES:
        raise ScheduleError(f"rules must be a list of at most {MAX_RULES} rules")
    seen: set[str] = set()
    return {"name": name, "seed": seed, "rules": [_rule(r, n, seen) for n, r in enumerate(rules)]}
