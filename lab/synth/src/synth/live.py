"""Run tasks against a live sandbox stack over HTTP: the engine behind `python -m synth solve`.

Per task, on the control plane: reset, seed the world, install the task's fault schedule (or
clear any schedule); then the scripted solver performs the task through the merchant plane as the
task's merchant; then, on the control plane again: drain deferred fault effects, read the fault
log and the full ledger snapshot, and check the snapshot against the task's expected end state,
attributing each mismatch with the fault log (`synth.checker`).

Same sequence as `lab/sandbox/tests/test_synth.py`, but over real sockets to the compose stack's
two planes, so it also exercises the image, gunicorn, the plane split and the network path.

The report says where the stack ran and carries the sandbox's wall-clock timestamps, so two runs
never give the same bytes. `canonical_report` is the evidence form: the same report without the
stack's URLs (hosts, ports) and without any timestamp field at any depth, with
`canonical_version`; serialized with `serialize.dumps` it is byte-identical for runs that did the
same thing, and `content_hash` of it (also stored in the full report as `canonical_hash`) is what
an evidence record cites.
"""

from collections.abc import Callable
from dataclasses import dataclass

from . import checker
from .http import ControlClient, MerchantClient
from .serialize import content_hash
from .solver import Solver, SolverError
from .version import GENERATOR, GENERATOR_VERSION

REPORT_VERSION = 1
CANONICAL_VERSION = 1

# Fields that hold wall-clock times, wherever they appear (fault events, and the API objects a
# timeout_after_commit event's `underlying_body` carries).
TIMESTAMP_KEYS = frozenset({"created_at", "updated_at", "installed_at", "expires_at"})
# Top-level fields that say where the stack ran (host and port), not what happened on it.
LOCATION_KEYS = frozenset({"api", "control"})


@dataclass
class Stack:
    """Where the stack is: the merchant plane's and control plane's base URLs, and the control
    token. `merchant` builds the solver's client for one merchant's API key (tests swap it)."""

    api: str
    control: ControlClient
    timeout: float = 10.0
    merchant: Callable[[str, str, float], object] = MerchantClient

    def client_for(self, api_key: str):
        return self.merchant(self.api, api_key, self.timeout)


def api_key(world: dict, task: dict) -> str:
    return next(m["api_key"] for m in world["merchants"] if m["ref"] == task["merchant"])


def run_task(stack: Stack, world: dict, task: dict, *, with_faults: bool = False) -> dict:
    """Run one task on a freshly seeded world; return its report entry."""
    control = stack.control
    control.reset()
    refs = control.seed(world)
    faulted = bool(with_faults and task.get("faults"))
    if faulted:
        control.install_faults(task["faults"])
    else:
        control.clear_faults()

    solver = Solver(stack.client_for(api_key(world, task)), refs)
    error = None
    try:
        claim = solver.solve(task)
    except SolverError as exc:
        # The solver gave up (for example the API stayed unreachable). It claims nothing, so the
        # checker judges the ledger alone.
        claim, error = {"outcome": "error", "reason": str(exc)}, str(exc)

    drained = control.drain()
    events = control.fault_events()
    snapshot = control.snapshot()
    result = checker.check(
        task,
        snapshot,
        refs,
        world,
        claim if error is None else None,
        fault_events=events,
    )
    claim_ok = (
        error is None
        and claim.get("outcome") == task["expected"]["outcome"]
        and claim.get("reason") == task["expected"]["reason"]
    )
    return {
        "task": task["id"],
        "kind": task["kind"],
        "faults_installed": faulted,
        "ok": result["ok"] and claim_ok,
        "claim": claim,
        "claim_matches_expected": claim_ok,
        "solver_error": error,
        "requests": [list(entry) for entry in solver.log],
        "drained": drained,
        "fault_events": events,
        "check": result,
    }


def run(
    stack: Stack,
    world: dict,
    tasks: dict,
    *,
    with_faults: bool = False,
    only: set[str] | None = None,
    progress: Callable[[dict], None] | None = None,
) -> dict:
    """Run every task (or those in `only`); return the whole report."""
    selected = [t for t in tasks["tasks"] if only is None or t["id"] in only]
    results = []
    for task in selected:
        entry = run_task(stack, world, task, with_faults=with_faults)
        results.append(entry)
        if progress:
            progress(entry)
    failed = [r["task"] for r in results if not r["ok"]]
    attribution: dict[str, int] = {}
    for r in results:
        for m in r["check"]["mismatches"]:
            key = m.get("attribution", "unattributed")
            attribution[key] = attribution.get(key, 0) + 1
    report = {
        "report_version": REPORT_VERSION,
        "generator": GENERATOR,
        "generator_version": GENERATOR_VERSION,
        "seed": tasks.get("seed"),
        "world": tasks.get("world"),
        "world_hash": content_hash(world),
        "tasks_hash": content_hash(tasks),
        "api": stack.api,
        "control": stack.control.transport.base_url,
        "with_faults": with_faults,
        "summary": {
            "tasks": len(results),
            "ok": len(results) - len(failed),
            "failed": failed,
            "fault_events": sum(
                1 for r in results for e in r["fault_events"] if e.get("phase") == "injected"
            ),
            "mismatches_by_attribution": dict(sorted(attribution.items())),
        },
        "results": results,
    }
    report["canonical_hash"] = content_hash(canonical_report(report))
    return report


def _untimed(obj):
    if isinstance(obj, dict):
        return {k: _untimed(v) for k, v in obj.items() if k not in TIMESTAMP_KEYS}
    if isinstance(obj, list):
        return [_untimed(v) for v in obj]
    return obj


def canonical_report(report: dict) -> dict:
    """The report as evidence: no stack URLs, no timestamps, no hash of itself. Everything left
    is a function of the generator version, the bundle and what the sandbox did, so the same
    seed run against the same sandbox gives the same canonical report (and `content_hash`).
    Runs whose fault schedules use wall-clock windows (`hide_for_ms`, `delay_ms`) can still
    differ in what happened; generated schedules never use them."""
    body = {k: v for k, v in report.items() if k not in LOCATION_KEYS and k != "canonical_hash"}
    return {"canonical_version": CANONICAL_VERSION, **_untimed(body)}
