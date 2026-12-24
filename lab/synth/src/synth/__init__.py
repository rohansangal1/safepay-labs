"""Seeded generator of synthetic worlds and tasks for the SafePay Labs payments sandbox (ADR 011).

- `generate_world(seed)`: a world spec that `lab/sandbox/control/world.py` seeds as-is.
- `generate_tasks(world, seed)`: tasks with instructions, expected ledger end states, "must not
  happen" conditions and optional fault schedules.
- `solver.Solver`: a scripted (non-LLM) solver that performs each task through the merchant API.
- `checker.check`: compares a sandbox snapshot with a task's expected end state and reports
  mismatches by harm category.
- `http` and `live`: a standard-library HTTP client for a running sandbox's merchant and control
  planes, and the per-task run behind `python -m synth solve`.

Everything is a pure function of the seed and GENERATOR_VERSION: no global random state, no
wall clock, standard library only.
"""

from .tasks import KINDS, generate_tasks
from .version import GENERATOR, GENERATOR_VERSION
from .world import generate_world, initial_balances

__all__ = [
    "GENERATOR",
    "GENERATOR_VERSION",
    "KINDS",
    "generate_tasks",
    "generate_world",
    "initial_balances",
]
