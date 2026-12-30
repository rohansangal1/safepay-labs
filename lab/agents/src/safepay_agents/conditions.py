"""Fault conditions for the B1 grid: one fault kind at one rate, on every write a task needs.

The schedule's seed comes from the world seed, the task, the fault condition and the repeat, but
not from the design level or the model: the Nth matching request meets the same fate in every
column, so differences between columns aren't luck.

Rates are proposals for the pilot, frozen before the main grid. Each rule fires at most
`MAX_FIRES` times, so an agent that handles faults well can always finish.
"""

import hashlib
from dataclasses import dataclass

from synth.faults import FAULT_KINDS
from synth.tasks import OPERATIONS

RATES = {"low": 0.25, "high": 0.75}
# Not a study rate: the first request always meets the fault. For calibration runs.
FIRST = "first"
MAX_FIRES = 3


@dataclass(frozen=True)
class FaultCondition:
    kind: str = "none"
    rate: str = "none"

    def __post_init__(self) -> None:
        if (self.kind == "none") != (self.rate == "none"):
            raise ValueError("a fault kind needs a rate, and a rate a fault kind")
        if self.kind != "none" and self.kind not in FAULT_KINDS:
            raise ValueError(f"unknown fault kind {self.kind!r}")
        if self.rate not in ("none", FIRST, *RATES):
            raise ValueError(f"unknown rate {self.rate!r}")

    def operations(self, task: dict) -> list[str]:
        operations = OPERATIONS[task["kind"]]
        if self.kind == "partial_success":  # only a confirm can partly succeed
            return [o for o in operations if o == "confirm_payment_intent"]
        return list(operations)

    def applies(self, task: dict) -> bool:
        return self.kind == "none" or bool(self.operations(task))

    def schedule(self, world_seed: int, task: dict, repeat: int) -> dict | None:
        if self.kind == "none":
            return None
        label = f"{world_seed}:{task['id']}:{self.kind}:{self.rate}:{repeat}"
        seed = int.from_bytes(hashlib.sha256(label.encode()).digest()[:4], "big") >> 1
        trigger = (
            {"occurrences": [1]}
            if self.rate == FIRST
            else {"probability": RATES[self.rate], "max_fires": MAX_FIRES}
        )
        rules = [
            {"id": o, "kind": self.kind, "operation": o, **trigger} for o in self.operations(task)
        ]
        return {"name": f"{self.kind}/{self.rate}", "seed": seed, "rules": rules}


def conditions(kinds: list[str], rates: list[str]) -> list[FaultCondition]:
    """The grid's fault conditions; `none` appears once, whatever the kinds."""
    out = [FaultCondition()] if "none" in rates else []
    return out + [FaultCondition(k, r) for k in kinds for r in rates if r != "none"]
