"""Evidence records for agent runs: schema 1.2 (ADR 013). One record per run, as JSON lines.

A record holds what is needed to reproduce and re-judge a run: the inputs by content hash, the
treatment, the model and its settings, the fault schedule and what it did, the verdict, the cost,
and a redacted transcript. Text is scrubbed with the same rules as Track A's records
(`packages/checks/src/evidence.ts`), and `validate` refuses unknown fields and wrong types.

Records with transcripts are written under the git-ignored `data/evidence/`; raw transcripts are
never written at all.
"""

import hashlib
import json
import platform
import re
import subprocess
from pathlib import Path

SCHEMA_VERSION = "1.2"
RECORD_TYPE = "agent-run"
REDACTION_POLICY = "agent-transcript-v1"
AUTHORIZATION_ID = "owned-lab"
MAX_TEXT = 8000

FIELDS = frozenset(
    {
        "schema_version", "record_type", "record_id", "run_id", "authorization_id",
        "task", "world", "design_level", "tool_manifest_sha256", "tools", "fault",
        "model", "prompts", "repeat", "limits", "outcome", "ledger", "verdict", "usage",
        "transcript", "redaction_policy", "redactions", "provenance",
    }
)  # fmt: skip

_NUMBER, _MAYBE_TEXT = (int, float), (str, type(None))
# What the readers of a record rely on (oracle.rejudge, summaries, analysis/): group -> field ->
# type. Other fields in a group are allowed.
SHAPE = {
    "record_id": str,
    "run_id": str,
    "task": {"id": str, "kind": str, "sha256": str, "definition": dict},
    "world": {
        "seed": int, "generator_version": str, "world_sha256": str, "tasks_sha256": str,
    },
    "design_level": {
        "name": str, "key": str, "status_lookup": bool, "explicit_unknown": bool,
    },
    "tool_manifest_sha256": str,
    "tools": list,
    "fault": {"kind": str, "rate": str, "schedule": (dict, type(None)), "events": list},
    "model": {"provider": str, "id": str, "settings": dict},
    "prompts": {"system": str, "instruction": str, "reminder": str},
    "repeat": int,
    "limits": {"max_steps": int, "tool_retries": int},
    "outcome": {
        "stop_reason": str, "excluded": bool, "report": (dict, type(None)), "error": _MAYBE_TEXT,
    },
    "ledger": {"refs": dict, "final": dict},
    "verdict": {
        "harms": list, "agent_harms": list, "fault_harms": list, "any_harm": bool,
        "end_state_ok": bool, "success": bool, "reported": _MAYBE_TEXT, "mismatches": list,
    },
    "usage": {
        "model_calls": int, "requests": int, "unmetered_requests": int, "input_tokens": int,
        "output_tokens": int, "cost_usd": _NUMBER,
    },
    "transcript": list,
    "redactions": list,
    "provenance": {
        "source_commit": str, "source_dirty": bool, "isolation": str, "watched": bool,
        "started_at": str, "ended_at": str,
    },
}  # fmt: skip

# Same patterns as evidence.ts, plus the sandbox's own synthetic keys.
_PATTERNS = (
    (
        "provider-key",
        re.compile(
            r"\b(?:sk|rk|pk)_(?:live|test|synth|sandbox)_\w+|\bsk-[A-Za-z0-9_-]{16,}"
            r"|\bwhsec_[A-Za-z0-9]{8,}|\bsq0[a-z]{3}-[A-Za-z0-9_-]{8,}|\bEAAA[A-Za-z0-9_-]{16,}"
            r"|\bctl_\w+"
        ),
    ),
    ("bearer-token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.I)),
    ("secret", re.compile(r"\b[A-Fa-f0-9]{32,}\b")),
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
)
_CARD = re.compile(r"\b\d(?:[ -]?\d){12,18}\b")


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def redact(value: object, kinds: set[str]) -> object:
    """Scrub every string in a JSON value, and record which kinds of redaction were made."""
    if isinstance(value, dict):
        return {str(redact(k, kinds)): redact(v, kinds) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, kinds) for v in value]
    if not isinstance(value, str):
        return value

    def card(match: re.Match) -> str:
        if not _luhn(re.sub(r"\D", "", match.group())):
            return match.group()
        kinds.add("card-number")
        return "[redacted:card-number]"

    text = _CARD.sub(card, value)
    for kind, pattern in _PATTERNS:
        text, count = pattern.subn(f"[redacted:{kind}]", text)
        if count:
            kinds.add(kind)
    if len(text) > MAX_TEXT:
        kinds.add("truncated")
        text = text[:MAX_TEXT]
    return text


def provenance(root: Path) -> dict:
    """What ties a run to the code that made it. Raises outside a git checkout: never guessed."""

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=root, check=True, capture_output=True, text=True
        ).stdout.strip()

    return {
        "source_commit": git("rev-parse", "HEAD"),
        "source_dirty": git("status", "--porcelain") != "",
        "dependency_lock_sha256": hashlib.sha256((root / "lab/uv.lock").read_bytes()).hexdigest(),
        "runtime": f"python-{platform.python_version()}",
    }


def build(**fields) -> dict:
    """Assemble, redact and validate one record. Hashes and provenance are not free text, so they
    are kept out of the scrubber (it would take a SHA-256 for a leaked secret)."""
    kinds: set[str] = set()
    record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RECORD_TYPE,
        "authorization_id": AUTHORIZATION_ID,
        "redaction_policy": REDACTION_POLICY,
        **fields,
    }
    # `ledger` too: an agent's descriptions and keys are stored there. No rule matches its ids.
    for name in ("transcript", "outcome", "ledger", "verdict", "prompts", "fault", "model"):
        record[name] = redact(record.get(name), kinds)
    record["redactions"] = sorted(kinds)
    validate(record)
    return record


def validate(record: dict) -> None:
    if extra := sorted(set(record) - FIELDS):
        raise ValueError(f"unknown evidence fields: {', '.join(extra)}")
    if missing := sorted(FIELDS - set(record)):
        raise ValueError(f"missing evidence fields: {', '.join(missing)}")
    if (record["schema_version"], record["record_type"]) != (SCHEMA_VERSION, RECORD_TYPE):
        raise ValueError("not a schema 1.2 agent-run record")
    _check(record, SHAPE, "")
    json.dumps(record, allow_nan=False)


def _check(value: dict, shape: dict, where: str) -> None:
    for name, kind in shape.items():
        if name not in value:
            raise ValueError(f"missing evidence field: {where}{name}")
        field, nested = value[name], isinstance(kind, dict)
        # In Python a bool is an int; in a record it isn't.
        stray = isinstance(field, bool) and kind is not bool
        if stray or not isinstance(field, dict if nested else kind):
            raise ValueError(f"evidence field {where}{name} has the wrong type: {field!r:.80}")
        if nested:
            _check(field, kind, f"{where}{name}.")


def append(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n")
