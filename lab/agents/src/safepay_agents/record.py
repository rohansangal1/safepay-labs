"""Keep a session for the paper: `python -m safepay_agents log FILE --as trial|pilot|study`.

Evidence stays on the machine that made it (`data/evidence` is git-ignored: it holds transcripts).
This writes what may be committed:

- `data/agent-runs/<session>.jsonl`: the same records without their transcripts, each with its
  transcript's hash, so a quote can be traced to the evidence. `piaslab.agent_runs` reads them.
- an entry at the end of `docs/RESEARCH_LOG.md`: the facts, filled in from the records, and
  headings for what a person makes of them.

It never overwrites a record.
"""

import json
from pathlib import Path

from synth.serialize import content_hash

from .evidence import RECORD_TYPE
from .harness import summarize
from .library import read_lines

PURPOSES = {
    "trial": "trial: checks the setup; never pooled into results",
    "pilot": "pilot: sets rates and k; reported as a pilot only",
    "study": "study: counts towards the results",
}


def public(record: dict) -> dict:
    kept = {k: v for k, v in record.items() if k != "transcript"}
    return kept | {"transcript_sha256": content_hash(record["transcript"])}


def _each(records: list[dict], get) -> str:
    return ", ".join(dict.fromkeys(str(get(r)) for r in records))


def entry(name: str, records: list[dict], purpose: str) -> str:
    """The log entry's text."""
    usage = [r["usage"] for r in records]
    tokens = [sum(u[k] for u in usage) for k in ("input_tokens", "output_tokens")]
    dirty = any(r["provenance"]["source_dirty"] for r in records)
    lines = [
        f"### {records[0]['provenance']['started_at'][:10]}: {name}",
        "",
        f"- **Purpose:** {PURPOSES[purpose]}",
        f"- **Model:** {_each(records, lambda r: r['model']['id'])}",
        f"- **Tasks:** {_each(records, lambda r: r['task']['kind'])}; "
        f"seed {_each(records, lambda r: r['world']['seed'])}; "
        f"up to {max(r['repeat'] for r in records)} per condition",
        f"- **Used:** {sum(u['model_calls'] for u in usage)} model calls, {tokens[0]:,} tokens in, "
        f"{tokens[1]:,} out, ${sum(u['cost_usd'] for u in usage):.4f}",
        f"- **Code:** {_each(records, lambda r: r['provenance']['source_commit'][:7])}"
        + (", **with uncommitted changes**" if dirty else ""),
        f"- **Records:** `data/agent-runs/{name}.jsonl`",
        "",
        "| Design | Fault | Runs | Right result | Money harm | Left out |",
        "|---|---|---|---|---|---|",
    ]
    for row in summarize(records):
        harms = ", ".join(f"{h} {n}" for h, n in row["harms"].items())
        lines.append(
            f"| {row['level']} | {row['fault']} | {row['runs']} | {row['success']} | "
            f"{row['any_harm']}{f' ({harms})' if harms else ''} | {row['excluded']} |"
        )
    errors = dict.fromkeys(r["outcome"]["error"] for r in records if r["outcome"]["error"])
    for error in errors:
        lines += ["", f"Error: `{' '.join(error.split()).replace('`', chr(39))}`"]
    return "\n".join([*lines, "", "**What we saw.** TODO", "", "**What it means.** TODO", ""])


def keep(source: Path, root: Path, purpose: str) -> Path:
    records = [r for r in read_lines(source) if r.get("record_type") == RECORD_TYPE]
    if not records:
        raise ValueError(f"{source}: no agent runs")
    target = root / "data/agent-runs" / source.name
    text = entry(source.stem, records, purpose)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(public(r), sort_keys=True, ensure_ascii=False) + "\n")
    try:
        with (root / "docs/RESEARCH_LOG.md").open("a", encoding="utf-8") as f:
            f.write("\n" + text)
    except OSError:
        target.unlink()  # both or neither, so it can be tried again
        raise
    return target
