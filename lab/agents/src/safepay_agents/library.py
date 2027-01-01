"""The run browser: every saved session in a folder of evidence, each run in the live view's page.

A session is one evidence file. If its view was saved too (watch.py), a run shows what each step did
to the ledger; if not, the steps are rebuilt from the transcript and the money column stays empty.
The verdict always comes from the evidence. Read-only, and on loopback only, like the live view.
"""

import json
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

from .evidence import RECORD_TYPE, redact
from .watch import Local, end_event, grid_event

NOT_KEPT = "(This copy of the record has no transcript. It is with the original evidence.)"


def read_lines(path: Path) -> list[dict]:
    """The file's JSON objects. A last line cut off mid-write (a run still going) is left out."""
    lines = path.read_text(encoding="utf-8").removesuffix("\n").split("\n")
    out = []
    for number, line in enumerate(lines, 1):
        try:
            out.append(json.loads(line))
        except ValueError:
            if number < len(lines):
                raise ValueError(f"{path}:{number}: not JSON") from None
    return [x for x in out if isinstance(x, dict)]


def find(folders: list[Path]) -> dict[str, Path]:
    """Evidence files by the name they get in the address; the folder may hold other files too."""
    found: dict[str, Path] = {}
    for folder in folders:
        for path in sorted(folder.glob("*.jsonl")):
            if path.name.endswith(".view.jsonl"):
                continue
            name, n = path.stem, 2
            while name in found:
                name, n = f"{path.stem}~{n}", n + 1
            found[name] = path
    return found


def grade(record: dict) -> str:
    if record["outcome"]["excluded"]:
        return "out"
    verdict = record["verdict"]
    return "bad" if verdict["harms"] else "ok" if verdict["success"] else "meh"


def summary(name: str, records: list[dict]) -> dict:
    levels: dict[str, Counter] = {}
    for r in records:
        level = levels.setdefault(r["design_level"]["name"], Counter())
        level["runs"] += not r["outcome"]["excluded"]
        level["bad"] += grade(r) == "bad"
    return {
        "name": name,
        "models": sorted({r["model"]["id"] for r in records}),
        "started": records[0]["provenance"]["started_at"],
        "ended": records[-1]["provenance"]["ended_at"],
        "runs": [
            {"grade": grade(r), "level": r["design_level"]["name"], "fault": r["fault"]["kind"],
             "kind": r["task"]["kind"], "harms": r["verdict"]["harms"]}
            for r in records
        ],
        "levels": levels,
        "cost_usd": sum(r["usage"]["cost_usd"] for r in records),
        "calls": sum(r["usage"]["model_calls"] for r in records),
    }  # fmt: skip


def rebuilt(records: list[dict]) -> list[dict]:
    """The live view's events, from evidence alone: everything but the money movements."""
    first = records[0]
    cells = [
        {"task": r["task"]["id"], "kind": r["task"]["kind"], "level": r["design_level"]["name"],
         "fault": r["fault"]["kind"], "rate": r["fault"]["rate"], "repeat": r["repeat"]}
        for r in records
    ]  # fmt: skip
    agent, isolation = first["model"]["id"], first["provenance"].get("isolation", "process")
    events = [grid_event(cells, agent, isolation) | {"ledger": False}]
    for i, r in enumerate(records):
        events.append(
            {"type": "run", "run": i, "instruction": r["prompts"]["instruction"], "accounts": []}
        )
        # A record kept for the paper (record.py) has only its transcript's hash.
        kept = r.get("transcript")
        if kept is None:
            kept = [{"type": "model", "text": NOT_KEPT, "tool_calls": []}]
        events += [{"type": "step", "run": i, "entry": entry} for entry in kept]
        events.append(end_event(i, r))
    return events


def session_events(path: Path, records: list[dict]) -> list[dict]:
    saved = path.with_suffix(".view.jsonl")
    events = read_lines(saved) if saved.exists() else []
    ends = [e for e in events if e.get("type") == "end"]
    # Two sessions appended to one evidence file, say: then the view covers only part of it.
    if len(ends) != len(records):
        events = rebuilt(records)
    else:  # an older view may say less about how a run ended than its evidence does
        by_run = {e["run"]: end_event(e["run"], r) for e, r in zip(ends, records, strict=True)}
        events = [by_run[e["run"]] if e.get("type") == "end" else e for e in events]
    if events[-1].get("type") != "done":
        events.append({"type": "done", "note": ""})
    return [redact(e, set()) for e in events]


class Library(Local):
    def __init__(self, folders: list[Path], port: int = 0) -> None:
        super().__init__(port)
        self.folders = folders

    def _records(self) -> dict[str, tuple[Path, list[dict]]]:
        """Read again each time, so a reload shows what has been added since."""
        out = {}
        for name, path in find(self.folders).items():
            records = [r for r in read_lines(path) if r.get("record_type") == RECORD_TYPE]
            if records:
                out[name] = (path, records)
        return out

    def answer(self, request) -> None:
        path = request.path
        if path == "/":
            return self.page(request, "runs.html")
        if path == "/sessions":
            found = [summary(name, records) for name, (_, records) in self._records().items()]
            found.sort(key=lambda s: s["started"], reverse=True)
            body = json.dumps(redact({"sessions": found}, set())).encode()
            return self.send(request, 200, "application/json", body)
        name, _, rest = unquote(path.removeprefix("/s/")).partition("/")
        if path.startswith("/s/") and rest in ("", "events"):
            session = self._records().get(name)  # a lookup, so no path is ever made from a URL
            if session and rest == "events":
                events = "".join(f"data: {json.dumps(e)}\n\n" for e in session_events(*session))
                return self.send(request, 200, "text/event-stream", events.encode())
            if session and path.endswith("/"):
                return self.page(request, "index.html")
        super().answer(request)
