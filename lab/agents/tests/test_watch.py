"""The live view: what it says about the ledger, what it serves, and to whom."""

import json
import re
import urllib.error
import urllib.request

import pytest

from safepay_agents import watch
from safepay_agents.watch import FILES, PAGE, Viewer, Watch, moves, play


def snapshot(paid: int, journal: list[dict]) -> dict:
    return {
        "parties": [
            {"id": "pty_1", "name": "Shop (synthetic)"},
            {"id": "pty_2", "name": "Supplier (synthetic)"},
        ],
        "accounts": [
            {"id": "acct_1", "owner": "pty_1", "kind": "available", "label": "", "balance": -paid},
            {"id": "acct_2", "owner": "pty_1", "kind": "held", "label": "", "balance": 0},
            {"id": "acct_3", "owner": "pty_2", "kind": "external", "label": "", "balance": paid},
        ],
        "journal": journal,
    }


def payment(number: int, amount: int = 500) -> dict:
    entries = [{"account": "acct_1", "amount": -amount}, {"account": "acct_3", "amount": amount}]
    return {"id": f"txn_{number}", "kind": "payment", "entries": entries}


class Control:
    """A control plane that shows one more payment, and one more fault, each time it's asked."""

    def __init__(self):
        self.looks = 0

    def snapshot(self):
        paid, self.looks = self.looks, self.looks + 1
        return snapshot(500 * paid, [payment(n) for n in range(paid)])

    def fault_events(self):
        event = {"kind": "timeout_after_commit", "phase": "injected", "operation": "x"}
        return [event] * (self.looks - 1)


class Cell:
    task = {
        "instruction": "Pay $5.00. Contact someone@example.com",
        "expected": {"outcome": "completed", "balances": {"shop": -500, "supplier": 500}},
    }


def test_moves_are_only_the_new_ones():
    assert moves(snapshot(500, [payment(0)]), snapshot(1000, [payment(0), payment(1)])) == [
        {
            "kind": "payment",
            "from": ["Shop: main"],
            "to": ["Supplier: outside bank"],
            "amount": 500,
        }
    ]


def test_each_tool_call_is_followed_by_what_it_did_to_the_ledger():
    seen = []
    view = Watch(seen.append)
    view.run_started(Cell, {"shop": "acct_1", "supplier": "acct_3"}, Control())
    view.step({"type": "model", "text": "", "tool_calls": []})
    view.step({"type": "tool", "name": "pay", "result": "{}", "is_error": True})
    view.step({"type": "tool", "name": "pay", "result": "{}", "is_error": False})
    assert [e["type"] for e in seen] == ["run", "step", "step", "truth", "step", "truth"]
    assert "someone@example.com" not in json.dumps(seen)
    first, second = seen[3], seen[5]
    assert len(first["moves"]) == len(first["faults"]) == 1
    assert len(second["moves"]) == len(second["faults"]) == 1
    supplier = {"name": "Supplier: outside bank", "start": 0, "goal": 500}
    assert supplier | {"now": 500} in first["accounts"]
    assert supplier | {"now": 1000} in second["accounts"]  # paid twice


def get(url: str, host: str | None = None):
    request = urllib.request.Request(url, headers={"Host": host} if host else {})
    return urllib.request.urlopen(request, timeout=5)


def test_the_viewer_serves_the_page_and_every_event_so_far(tmp_path):
    log = tmp_path / "runs.view.jsonl"
    with Viewer(log=log) as viewer:
        viewer.publish({"type": "phase", "text": "one"})
        viewer.publish({"type": "phase", "text": "two"})
        for path in ("", *FILES):
            with get(viewer.url + path) as answer:
                assert (
                    answer.status == 200
                    and "script-src 'self'" in answer.headers["Content-Security-Policy"]
                )
        with get(viewer.url + "events") as stream:
            lines = [stream.readline().decode().strip() for _ in range(5)]
        assert lines[0].endswith("-0") and lines[1] == 'data: {"type": "phase", "text": "one"}'
        # A tab says where it was; a number from another viewer means nothing here.
        for at, first in ((lines[0].removeprefix("id: "), "two"), ("0", "one"), ("ab-0", "one")):
            request = urllib.request.Request(viewer.url + "events", headers={"Last-Event-ID": at})
            with urllib.request.urlopen(request, timeout=5) as stream:
                assert first in [stream.readline().decode() for _ in range(2)][1]
        assert lines[4] == 'data: {"type": "phase", "text": "two"}'
        for path, host, status in (("events", "evil.example", 403), ("../evidence.py", None, 404)):
            with pytest.raises(urllib.error.HTTPError) as refused:
                get(viewer.url + path, host)
            assert refused.value.code == status
    assert [json.loads(line)["text"] for line in log.read_text().splitlines()] == ["one", "two"]


def test_a_saved_view_plays_back(tmp_path):
    saved = tmp_path / "x.view.jsonl"
    events = [{"type": "run"}, {"type": "step"}, {"type": "truth"}, {"type": "end"}]
    saved.write_text("".join(json.dumps(e) + "\n" for e in events))
    seen, waits = [], []
    play(saved, seen.append, waits.append, 0.5)
    assert seen == events and waits == [0.5, 0.5]
    saved.write_text('{"schema_version": "1.2"}\n')
    with pytest.raises(ValueError, match="not a saved view"):
        play(saved, seen.append, waits.append, 0)


def test_the_page_never_turns_text_into_html():
    unsafe = r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\("
    for script in PAGE.glob("*.js"):
        assert not re.search(unsafe, script.read_text())
    for page in PAGE.glob("*.html"):  # the CSP would block these
        assert not re.search(r"\sstyle=|\son\w+=", page.read_text())


def test_the_page_names_every_fault_level_harm_and_task():
    from synth.faults import FAULT_KINDS
    from synth.tasks import KINDS

    from safepay_agents.levels import LEVELS

    script = (PAGE / "common.js").read_text()
    for name in (*FAULT_KINDS, *KINDS, *LEVELS):
        assert re.search(rf"\b{name}: ", script), name
    assert watch.CSP.startswith("default-src 'none'")
