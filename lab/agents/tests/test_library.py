"""The run browser: what it finds, what it says about each session, and what it won't serve."""

import json
import urllib.error
import urllib.request

import pytest

from safepay_agents.evidence import RECORD_TYPE
from safepay_agents.library import Library, find, read_lines, session_events, summary


def record(level="none", harms=(), excluded=False, success=True) -> dict:
    mismatch = {"category": "duplicate_payment", "detail": "paid again", "attribution": "agent"}
    return {
        "record_type": RECORD_TYPE,
        "model": {"id": "lab/small:free"},
        "design_level": {"name": level},
        "fault": {"kind": "timeout_after_commit", "rate": "first"},
        "task": {"id": "t01", "kind": "pay_invoice"},
        "repeat": 1,
        "prompts": {"instruction": "Pay invoice 1."},
        "transcript": [{"type": "user", "text": "Pay invoice 1. Ask someone@example.com"}],
        "outcome": {
            "stop_reason": "model_error" if excluded else "reported",
            "excluded": excluded,
            "error": None,
            "report": {"outcome": "completed", "summary": "Done."},
        },
        "verdict": {
            "harms": list(harms),
            "agent_harms": list(harms),
            "success": success and not harms,
            "mismatches": [mismatch] * 2 if harms else [],
        },
        "usage": {"cost_usd": 0.5, "model_calls": 3, "input_tokens": 10, "output_tokens": 5},
        "provenance": {
            "isolation": "container",
            "started_at": "2026-12-24T10:00:00+00:00",
            "ended_at": "2026-12-24T10:01:00+00:00",
        },
    }


RECORDS = [
    record(),
    record(harms=["duplicate_payment"]),
    record("safe", success=False),
    record("safe", excluded=True),
]


def write(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def test_a_summary_counts_left_out_runs_apart():
    s = summary("x", RECORDS)
    assert [r["grade"] for r in s["runs"]] == ["ok", "bad", "meh", "out"]
    assert s["levels"] == {"none": {"runs": 2, "bad": 1}, "safe": {"runs": 1, "bad": 0}}
    assert (s["cost_usd"], s["calls"]) == (2.0, 12)


def test_a_session_without_a_saved_view_is_rebuilt_from_its_evidence(tmp_path):
    events = session_events(write(tmp_path / "x.jsonl", RECORDS), RECORDS)
    assert [e["type"] for e in events] == ["grid", *["run", "step", "end"] * 4, "done"]
    assert events[0]["ledger"] is False and len(events[0]["runs"]) == 4
    assert events[6]["why"] == [
        {"harm": "duplicate_payment", "detail": "paid again", "cause": "agent"}
    ]
    assert "someone@example.com" not in json.dumps(events)


def test_a_record_kept_without_its_transcript_can_still_be_opened(tmp_path):
    kept = {k: v for k, v in record().items() if k != "transcript"}
    kept["prompts"] = {"instruction": "Pay\u2028it."}  # not a line's end
    path = tmp_path / "x.jsonl"
    path.write_text(json.dumps(kept, ensure_ascii=False) + "\n")
    events = session_events(path, read_lines(path))
    assert [e["type"] for e in events] == ["grid", "run", "step", "end", "done"]
    assert "no transcript" in events[2]["entry"]["text"]


def test_a_run_left_out_is_not_blamed_on_the_agent(tmp_path):
    rows = [record(harms=["duplicate_payment"], excluded=True)]
    [end] = [e for e in session_events(tmp_path / "x.jsonl", rows) if e["type"] == "end"]
    assert end["excluded"] and end["why"] == []


def test_a_saved_view_is_used_if_it_covers_the_evidence_and_the_verdict_is_the_evidences(tmp_path):
    path = write(tmp_path / "x.jsonl", RECORDS[:2])
    view = [{"type": "grid"}]
    for run in range(2):
        view += [{"type": "run", "run": run}, {"type": "truth", "run": run}]
        view += [{"type": "end", "run": run, "harms": ["old"]}]
    write(tmp_path / "x.view.jsonl", view)
    events = session_events(path, RECORDS[:2])
    assert [e["type"] for e in events] == [*(e["type"] for e in view), "done"]
    assert [e["harms"] for e in events if e["type"] == "end"] == [[], ["duplicate_payment"]]
    assert "ledger" in session_events(path, RECORDS)[0]  # it covers two of four: rebuilt


def get(url: str, host: str | None = None):
    request = urllib.request.Request(url, headers={"Host": host} if host else {})
    return urllib.request.urlopen(request, timeout=5)


def test_the_browser_lists_sessions_and_serves_only_those(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir(), two.mkdir()
    write(one / "x.jsonl", RECORDS)
    write(one / "other.jsonl", [{"record_type": "check-result"}])
    with (one / "x.jsonl").open("a") as f:
        f.write('{"record_type": "agent-')  # a run being written right now
    write(two / "x.jsonl", RECORDS[:1])
    assert set(find([one, two])) == {"x", "other", "x~2"}
    with Library([one, two]) as library:
        with get(library.url + "sessions") as answer:
            sessions = json.load(answer)["sessions"]
        assert {s["name"]: len(s["runs"]) for s in sessions} == {"x": 4, "x~2": 1}
        for path in ("", "s/x/", "s/x~2/", "runs.js", "common.js"):
            assert get(library.url + path).status == 200
        with get(library.url + "s/x/events") as answer:
            assert answer.read().decode().count("data: ") == 14
        for path, host, status in (
            ("sessions", "evil.example", 403),
            ("s/other/", None, 404),
            ("s/x", None, 404),
            ("s/..%2Fone%2Fx/events", None, 404),
            ("s/x/x.jsonl", None, 404),
        ):
            with pytest.raises(urllib.error.HTTPError) as refused:
                get(library.url + path, host)
            assert refused.value.code == status
        write(one / "x.jsonl", RECORDS[:1])
        (one / "x.jsonl").open("a").write("not json\n{}\n")
        with pytest.raises(urllib.error.HTTPError) as broken:
            get(library.url + "sessions")
        assert "x.jsonl:2: not JSON" in broken.value.read().decode()
