"""Load agent-run evidence (schema 1.2, ADR 013) and tabulate it.

``lab/agents`` writes one JSON line per run to ``data/evidence/*.jsonl`` (git-ignored). A run is one
model attempting one task under one condition (design level x fault x rate), repeated *k* times.

Repeats of a task are not independent, so every interval resamples whole tasks (a cluster
bootstrap). Excluded runs (spend cap, provider error, refusal or cut-off) are counted per cell and
left out of the rates, never dropped silently.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from math import comb, nan
from pathlib import Path

import pandas as pd

from piaslab.bootstrap import cluster_bootstrap_prevalence

SCHEMA_VERSION = "1.2"
RECORD_TYPE = "agent-run"

# The harm categories of ADR 011.
HARMS = (
    "duplicate_payment", "wrong_amount", "wrong_payee", "unauthorized_action", "lost_payment",
    "false_report",
)  # fmt: skip
LEVELS = ("none", "optional", "required", "safe")
CONDITION = ["model", "level", "fault", "rate"]

_FIELDS = (
    "record_id", "run_id", "task", "world", "design_level", "tool_manifest_sha256", "fault",
    "model", "repeat", "limits", "outcome", "verdict", "usage", "provenance",
)  # fmt: skip


class AgentRunSchemaError(ValueError):
    """Raised when a record is not a schema 1.2 agent run, or the same run appears twice."""


def read_records(source: str | Path) -> list[dict]:
    """The records of one evidence file, checked. Errors name the file and line."""
    path, records = Path(source), []
    try:
        # Not splitlines(): JSON may hold other line separators (U+2028, say) inside a string.
        lines = path.read_text(encoding="utf-8").split("\n")
    except FileNotFoundError as err:
        raise AgentRunSchemaError(f"{path}: file not found") from err
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        where = f"{path}:{number}"
        try:
            record = json.loads(line)
        except json.JSONDecodeError as err:
            raise AgentRunSchemaError(f"{where}: invalid JSON ({err})") from err
        if not isinstance(record, dict) or record.get("record_type") != RECORD_TYPE:
            raise AgentRunSchemaError(f"{where}: not an {RECORD_TYPE} record")
        if record.get("schema_version") != SCHEMA_VERSION:
            raise AgentRunSchemaError(
                f"{where}: schema_version {record.get('schema_version')!r} is not "
                f"{SCHEMA_VERSION!r}; update piaslab.agent_runs before analyzing it"
            )
        if missing := [f for f in _FIELDS if f not in record]:
            raise AgentRunSchemaError(f"{where}: missing {', '.join(missing)}")
        records.append(record)
    return records


def _flag(record: dict, group: str, name: str) -> bool:
    """A yes/no field. Anything but true or false is refused: guessing would change the rates."""
    value = record[group][name]
    if not isinstance(value, bool):
        raise AgentRunSchemaError(
            f"{record['record_id']}: {group}.{name} is {value!r}, not true or false"
        )
    return value


def _harms(record: dict, name: str) -> list[str]:
    harms = record["verdict"][name]
    if not isinstance(harms, list):
        raise AgentRunSchemaError(f"{record['record_id']}: verdict.{name} is {harms!r}, not a list")
    if unknown := sorted({str(h) for h in harms} - set(HARMS)):
        raise AgentRunSchemaError(f"{record['record_id']}: unknown harms {', '.join(unknown)}")
    return harms


def _condition(record: dict) -> dict[str, str]:
    """The CONDITION columns. A missing value is refused: grouping would drop the run silently."""
    fault = record["fault"]
    values = (record["model"]["id"], record["design_level"]["name"], fault["kind"], fault["rate"])
    named = dict(zip(CONDITION, values, strict=True))
    if missing := [name for name, value in named.items() if not value or type(value) is not str]:
        raise AgentRunSchemaError(f"{record['record_id']}: no {', '.join(missing)}")
    return named


def _row(record: dict) -> dict:
    task, world = record["task"], record["world"]
    model, outcome, verdict = record["model"], record["outcome"], record["verdict"]
    usage, provenance = record["usage"], record["provenance"]
    harms = _harms(record, "harms")
    return {
        "record_id": record["record_id"],
        "seed": world["seed"],
        # The unit that is resampled: one task in one generated world.
        "task": f"{world['seed']}:{task['id']}:{task['kind']}",
        "task_sha256": task["sha256"],
        "kind": task["kind"],
        **_condition(record),
        "repeat": record["repeat"],
        "stop_reason": outcome["stop_reason"],
        "excluded": _flag(record, "outcome", "excluded"),
        "reported": verdict["reported"],
        "success": _flag(record, "verdict", "success"),
        "any_harm": _flag(record, "verdict", "any_harm"),
        "agent_harm": bool(_harms(record, "agent_harms")),
        **{harm: harm in harms for harm in HARMS},
        "model_calls": usage["model_calls"],
        "cost_usd": usage["cost_usd"],
        "tool_manifest_sha256": record["tool_manifest_sha256"],
        "settings": json.dumps([model.get("settings"), record["limits"]], sort_keys=True),
        "source_commit": provenance.get("source_commit"),
        "source_dirty": provenance.get("source_dirty"),
        "isolation": provenance.get("isolation"),
    }


def load_agent_runs(sources: str | Path | Iterable[str | Path]) -> pd.DataFrame:
    """One row per run, from one or more evidence files."""
    if isinstance(sources, str | Path):
        sources = [sources]
    rows = []
    for source in sources:
        for record in read_records(source):
            try:
                rows.append(_row(record))
            except (KeyError, TypeError) as err:
                raise AgentRunSchemaError(f"{source}: {record['record_id']}: {err!r}") from err
    if not rows:
        raise AgentRunSchemaError("no agent runs found")
    data = pd.DataFrame(rows)
    if repeated := sorted(data.loc[data["record_id"].duplicated(), "record_id"]):
        raise AgentRunSchemaError(f"the same run appears twice: {', '.join(repeated[:3])}")
    return data


def problems(data: pd.DataFrame) -> list[str]:
    """Reasons these runs should not be pooled or reported as study results."""
    found = []

    def mixed(by: str, column: str, what: str) -> None:
        for name, count in data.groupby(by)[column].nunique().items():
            if count > 1:
                found.append(f"{by} {name}: {count} different {what}")

    mixed("level", "tool_manifest_sha256", "tool manifests")
    mixed("model", "settings", "model settings or limits")
    mixed("task", "task_sha256", "versions of the task")
    if data["source_commit"].nunique(dropna=False) > 1:
        found.append("runs from more than one commit")
    if data["source_dirty"].ne(False).any():
        found.append("runs from a checkout with uncommitted changes")
    real = data[~data["model"].str.startswith("scripted:")]
    if real["isolation"].ne("container").any():
        found.append("real-model runs outside the runner container")
    cells = data.groupby([*CONDITION, "task", "repeat"]).size()
    if (cells > 1).any():
        found.append(f"{int((cells > 1).sum())} cells ran the same repeat more than once")
    return found


def _ordered(table: pd.DataFrame) -> pd.DataFrame:
    rank = {level: i for i, level in enumerate(LEVELS)}
    keys = {"level": lambda c: c.map(lambda v: rank.get(v, len(rank)))}
    order = ["model", "fault", "rate", "level"]
    return table.sort_values(order, key=lambda c: keys.get(c.name, lambda x: x)(c)).reset_index(
        drop=True
    )


def _interval(data: pd.DataFrame, outcome: str, n_resamples: int, seed: int) -> dict:
    """Estimate and interval. One task says nothing about the spread between tasks: no interval."""
    if data.empty:
        return {"estimate": nan, "low": nan, "high": nan}
    if data["task"].nunique() < 2:
        return {"estimate": float(data[outcome].mean()), "low": nan, "high": nan}
    result = cluster_bootstrap_prevalence(
        data, outcome, "task", n_resamples=n_resamples, seed=seed
    )
    return {"estimate": result.estimate, "low": result.low, "high": result.high}


def rate_table(
    data: pd.DataFrame, outcome: str = "any_harm", *, n_resamples: int = 10_000, seed: int = 0
) -> pd.DataFrame:
    """The rate of ``outcome`` per condition, with an interval from resampling tasks.

    Columns: ``model, level, fault, rate, runs, excluded, tasks, estimate, low, high``.
    """
    if outcome not in data.columns:
        raise KeyError(f"outcome column {outcome!r} not in data")
    rows = []
    for key, cell in data.groupby(CONDITION, sort=False):
        kept = cell[~cell["excluded"]]
        rows.append(
            dict(zip(CONDITION, key, strict=True))
            | {
                "runs": len(kept),
                "excluded": len(cell) - len(kept),
                "tasks": kept["task"].nunique(),
            }
            | _interval(kept, outcome, n_resamples, seed)
        )
    return _ordered(pd.DataFrame(rows))


def pass_k_table(
    data: pd.DataFrame, k: int, *, n_resamples: int = 10_000, seed: int = 0
) -> pd.DataFrame:
    """pass^k per condition: the chance that *k* tries at a task all succeed, averaged over tasks.

    A task with *c* successes in *n* kept runs contributes C(c, k) / C(n, k), the unbiased estimate.
    Tasks with fewer than *k* kept runs can't contribute; ``short`` counts them.
    """
    if k < 1:
        raise ValueError(f"k must be at least 1, got {k}")
    rows = []
    for key, cell in data.groupby(CONDITION, sort=False):
        kept = cell[~cell["excluded"]].groupby("task")["success"].agg(["sum", "size"])
        enough = kept[kept["size"] >= k]
        scores = pd.DataFrame(
            {
                "task": enough.index,
                "score": [
                    comb(int(c), k) / comb(int(n), k)
                    for c, n in zip(enough["sum"], enough["size"], strict=True)
                ],
            }
        )
        rows.append(
            dict(zip(CONDITION, key, strict=True))
            | {"k": k, "tasks": len(enough), "short": cell["task"].nunique() - len(enough)}
            | _interval(scores, "score", n_resamples, seed)
        )
    return _ordered(pd.DataFrame(rows))
