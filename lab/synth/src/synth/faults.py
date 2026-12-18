"""Fault schedules for tasks, in the format `lab/sandbox/faults/schedule.py` validates.

Only the sandbox's existing fault kinds are used, and only options that keep a run deterministic
and short: no `hide_for_ms` (wall clock), `delay_ms` 0, and `resolve_after_requests` always set
so a partial success resolves without a drain. Each rule fires a bounded number of times
(`occurrences` or `max_fires`), so a careful client that retries with idempotency keys and looks
up status can always finish the task.
"""

from random import Random

# The sandbox's fault kinds (faults/schedule.py KINDS); the integration tests check they match.
FAULT_KINDS = (
    "timeout_after_commit",
    "delayed_visibility",
    "partial_success",
    "stale_conflict",
    "duplicate_delivery",
)


def _rule(rng: Random, rule_id: str, operation: str, kind: str) -> dict:
    rule: dict = {"id": rule_id, "kind": kind, "operation": operation}
    if rng.random() < 0.5:
        rule["occurrences"] = [rng.randint(1, 2)]
    else:
        rule["probability"] = rng.choice((0.25, 0.5, 0.75))
        rule["max_fires"] = rng.randint(1, 2)
    if kind == "timeout_after_commit":
        rule["status"] = rng.choice((500, 502, 503, 504))
        rule["delay_ms"] = 0
    elif kind == "delayed_visibility":
        rule["hide_for_reads"] = rng.randint(1, 3)
    elif kind == "partial_success":
        rule["response"] = rng.choice(("processing", "ambiguous"))
        rule["resolution"] = rng.choice(("settle", "fail"))
        rule["resolve_after_requests"] = rng.randint(1, 3)
    elif kind == "duplicate_delivery":
        rule["respond_with"] = rng.choice(("first", "second"))
    return rule


def schedule_for(rng: Random, task_id: str, operations: list[str]) -> dict:
    """One or two rules over the write operations a task involves."""
    rules = []
    for n in range(1, 1 + rng.randint(1, 2)):
        operation = rng.choice(operations)
        kinds = [k for k in FAULT_KINDS if k != "partial_success"]
        if operation == "confirm_payment_intent":
            kinds.append("partial_success")
        rules.append(_rule(rng, f"{task_id}-f{n}", operation, rng.choice(kinds)))
    return {"name": f"{task_id} faults", "seed": rng.randint(0, 2**31 - 1), "rules": rules}
