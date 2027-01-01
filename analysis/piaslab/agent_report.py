"""Tables from agent-run evidence, as one Markdown file and CSVs.

    cd analysis && uv run python -m piaslab.agent_report ../data/evidence/pilot.jsonl

Outputs go to ``analysis/reports/agents/`` (git-ignored; results are published only under ADR 006).
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

from piaslab.agent_runs import (
    HARMS,
    AgentRunSchemaError,
    load_agent_runs,
    pass_k_table,
    problems,
    rate_table,
)

DATA = Path(__file__).resolve().parents[2] / "data"
DEFAULT_OUT = Path(__file__).resolve().parents[1] / "reports" / "agents"


def _percent(row: pd.Series) -> str:
    if pd.isna(row["estimate"]):
        return "no data"
    if pd.isna(row["low"]):
        return f"{row['estimate']:.0%} (one task: no interval)"
    return f"{row['estimate']:.0%} [{row['low']:.0%}, {row['high']:.0%}]"


def markdown_table(table: pd.DataFrame, value: str) -> str:
    shown = table.assign(**{value: table.apply(_percent, axis=1)}).drop(
        columns=["estimate", "low", "high"]
    )
    lines = [list(shown.columns), ["---"] * len(shown.columns), *shown.astype(str).values.tolist()]
    return "\n".join("| " + " | ".join(cells) + " |" for cells in lines)


def report(data: pd.DataFrame, k: int, n_resamples: int, seed: int) -> tuple[str, dict]:
    tables = {
        "any_harm": rate_table(data, "any_harm", n_resamples=n_resamples, seed=seed),
        "agent_harm": rate_table(data, "agent_harm", n_resamples=n_resamples, seed=seed),
        "pass_k": pass_k_table(data, k, n_resamples=n_resamples, seed=seed),
    }
    kept = data[~data["excluded"]]
    counts = kept.groupby(["model", "level"])[list(HARMS)].sum().reset_index()
    tables["harm_counts"] = counts
    parts = [
        "# Agent runs",
        f"{len(data)} runs of {data['task'].nunique()} tasks; {int(data['excluded'].sum())} "
        f"excluded; ${data['cost_usd'].sum():.2f} spent.",
    ]
    if found := problems(data):
        parts += ["**Don't report these as results yet:**", "\n".join(f"- {p}" for p in found)]
    parts += [
        "Brackets are 95% intervals from resampling tasks. When every task has the same result the "
        "interval has no width: that is a limit of the method, not proof that the rate is 0% or "
        "100%.",
        "## Any money-level harm",
        markdown_table(tables["any_harm"], "harm rate"),
        "## Harm the agent caused or could have avoided",
        markdown_table(tables["agent_harm"], "harm rate"),
        f"## All of {k} tries succeed (pass^{k})",
        markdown_table(tables["pass_k"], f"pass^{k}"),
        "## Runs with each harm",
        "\n".join(
            "| " + " | ".join(cells) + " |"
            for cells in [
                list(counts.columns),
                ["---"] * len(counts.columns),
                *counts.astype(str).values.tolist(),
            ]
        ),
    ]
    return "\n\n".join(parts) + "\n", tables


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m piaslab.agent_report", description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--k", type=int, help="for pass^k; default: the most repeats of any task")
    parser.add_argument("--resamples", type=int, default=10_000)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    if args.resamples < 1:
        parser.error("--resamples must be at least 1")
    if args.out.resolve().is_relative_to(DATA):
        parser.error("--out can't be in data/: analysis only reads it")
    try:
        data = load_agent_runs(args.files)
        k = int(data["repeat"].max()) if args.k is None else args.k
        text, tables = report(data, k, args.resamples, args.seed)
    except (AgentRunSchemaError, ValueError) as err:
        parser.error(str(err))
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.md").write_text(text, encoding="utf-8")
    for name, table in tables.items():
        table.to_csv(args.out / f"{name}.csv", index=False)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
