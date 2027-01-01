"""Runs the B1 grid against a sandbox stack: task x fault condition x design level x repeat.

Per run, on the control plane: reset, seed the world, install the fault schedule. Then the agent
works through its own MCP tool server on the merchant plane (execute.py says where it runs). Then,
on the control plane again: drain deferred effects, read the fault log and ledger snapshot, judge,
and write one evidence record. Only this harness holds the control token; the agent's tools never
see it.
"""

import sys
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from synth.http import ControlClient
from synth.live import api_key
from synth.serialize import content_hash
from synth.version import GENERATOR_VERSION

from . import evidence, oracle
from .budget import Budget
from .conditions import FaultCondition
from .execute import Containers, InProcess, Job
from .levels import DesignLevel
from .runner import EXCLUDED, REMINDER, Limits
from .tools import manifest_hash
from .watch import Watch


@dataclass(frozen=True)
class Agent:
    """A model to study. `spec` says how to build it for one run (worker.build_model; a scripted one
    needs the task); `record` is what evidence says about it."""

    spec: Callable[[dict, dict[str, str]], dict]
    record: dict
    budget: Callable[[], Budget] = Budget
    total: Budget | None = None  # the whole grid's, if it has one


@dataclass(frozen=True)
class Cell:
    """One run of the grid."""

    task: dict
    level: DesignLevel
    fault: FaultCondition
    repeat: int


def cells(
    tasks: list[dict], levels: list[DesignLevel], faults: list[FaultCondition], repeats: int
) -> list[Cell]:
    """Every combination, leaving out faults that can't happen to a task."""
    return [
        Cell(task, level, fault, repeat)
        for task in tasks
        for fault in faults
        if fault.applies(task)
        for level in levels
        for repeat in range(1, repeats + 1)
    ]


@dataclass
class Harness:
    execute: InProcess | Containers
    control: ControlClient
    world: dict
    tasks: dict
    provenance: dict
    limits: Limits = Limits()
    watch: Watch | None = None  # someone is looking (watch.py); it only reads

    def _show(self, what: Callable, *args) -> None:
        """Tell the watcher. If the view fails, the run and its evidence don't."""
        try:
            what(*args)
        except Exception as exc:
            sys.stderr.write(f"the view missed something: {type(exc).__name__}: {exc}\n")

    def run(self, cell: Cell, agent: Agent) -> dict:
        """One run; returns its evidence record."""
        started = datetime.now(UTC)
        task, control = cell.task, self.control
        merchant = next(m for m in self.world["merchants"] if m["ref"] == task["merchant"])
        control.reset()
        refs = control.seed(self.world)
        schedule = cell.fault.schedule(self.tasks["seed"], task, cell.repeat)
        if schedule:
            control.install_faults(schedule)
        else:
            control.clear_faults()

        run_id = uuid.uuid4().hex[:12]
        watch = self.watch
        if watch:
            self._show(watch.run_started, cell, refs, control)
        budget = agent.budget()
        run = self.execute(
            Job(
                run_id=run_id,
                level=cell.level,
                api_key=api_key(self.world, task),
                merchant=merchant["name"],
                instruction=task["instruction"],
                agent=agent.spec(task, refs),
                budget=budget,
                limits=self.limits,
                on_event=(lambda entry: self._show(watch.step, entry)) if watch else None,
                pace=watch.pace if watch else 0.0,
            )
        )

        drained = control.drain()
        events = control.fault_events()
        final = control.snapshot()
        verdict = oracle.judge(task, self.world, refs, final, events, run.report)
        record = evidence.build(
            record_id=f"agent-run/{run_id}",
            run_id=run_id,
            task={
                "id": task["id"],
                "kind": task["kind"],
                "sha256": content_hash(task),
                "definition": task,
            },
            world={
                "seed": self.tasks["seed"],
                "generator_version": GENERATOR_VERSION,
                "world_sha256": content_hash(self.world),
                "tasks_sha256": content_hash(self.tasks),
            },
            design_level={
                "name": cell.level.name,
                "key": cell.level.key,
                "status_lookup": cell.level.status_lookup,
                "explicit_unknown": cell.level.explicit_unknown,
            },
            tool_manifest_sha256=manifest_hash(run.tools),
            tools=[t["name"] for t in run.tools],
            fault={
                "kind": cell.fault.kind,
                "rate": cell.fault.rate,
                "schedule": schedule,
                "events": events,
                "drained": drained,
            },
            model=agent.record,
            prompts={
                "system": run.system_prompt,
                "instruction": task["instruction"],
                "reminder": REMINDER,
            },
            repeat=cell.repeat,
            limits={
                "max_steps": self.limits.max_steps,
                "tool_retries": 0,
                "spend_cap_usd": budget.cap,
            },
            outcome={
                "stop_reason": run.stop_reason,
                "excluded": run.stop_reason in EXCLUDED,
                "report": run.report,
                "error": run.error,
            },
            ledger={"refs": refs, "final": final},
            verdict=verdict,
            usage={
                "model_calls": run.model_calls,
                "requests": budget.calls,
                "unmetered_requests": budget.unmetered,
                "input_tokens": budget.input_tokens,
                "output_tokens": budget.output_tokens,
                "cost_usd": round(budget.spent, 6),
            },
            transcript=run.transcript,
            provenance={
                **self.provenance,
                "isolation": self.execute.isolation,
                "watched": watch is not None,
                "started_at": started.isoformat(),
                "ended_at": datetime.now(UTC).isoformat(),
            },
        )
        if watch:
            self._show(watch.run_ended, record)
        return record


def summarize(records: list[dict]) -> list[dict]:
    """Counts per model, design level and fault condition. Excluded runs are counted apart and
    left out of every other number. Descriptive only: intervals come from `analysis/`."""
    groups: dict[tuple, list[dict]] = {}
    for r in records:
        key = (r["model"]["id"], r["design_level"]["name"], r["fault"]["kind"], r["fault"]["rate"])
        groups.setdefault(key, []).append(r)
    rows = []
    for (model, level, kind, rate), group in groups.items():
        kept = [r for r in group if not r["outcome"]["excluded"]]
        harms = Counter(h for r in kept for h in r["verdict"]["harms"])
        rows.append(
            {
                "model": model,
                "level": level,
                "fault": kind if kind == "none" else f"{kind}/{rate}",
                "runs": len(kept),
                "excluded": len(group) - len(kept),
                "success": sum(r["verdict"]["success"] for r in kept),
                "any_harm": sum(r["verdict"]["any_harm"] for r in kept),
                "agent_harm": sum(bool(r["verdict"]["agent_harms"]) for r in kept),
                "harms": dict(sorted(harms.items())),
            }
        )
    return rows
