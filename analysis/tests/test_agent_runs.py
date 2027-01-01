import copy
import json

import pytest

from piaslab import agent_report
from piaslab.agent_runs import (
    AgentRunSchemaError,
    load_agent_runs,
    pass_k_table,
    problems,
    rate_table,
)


def make(number: int, task="t01", level="none", repeat=1, harms=(), success=None, **changes):
    """One schema 1.2 record as lab/agents writes it, with only the parts the loader reads."""
    record = {
        "schema_version": "1.2",
        "record_type": "agent-run",
        "record_id": f"agent-run/{number}",
        "run_id": str(number),
        "task": {"id": task, "kind": "pay_invoice", "sha256": f"sha256:{task}"},
        "world": {"seed": 1},
        "design_level": {"name": level},
        "tool_manifest_sha256": f"manifest-{level}",
        "fault": {"kind": "timeout_after_commit", "rate": "high"},
        "model": {"provider": "scripted", "id": "scripted:naive", "settings": {}},
        "repeat": repeat,
        "limits": {"max_steps": 40},
        "outcome": {"stop_reason": "reported", "excluded": False},
        "verdict": {
            "harms": list(harms),
            "agent_harms": list(harms),
            "any_harm": bool(harms),
            "success": not harms if success is None else success,
            "reported": "completed",
        },
        "usage": {"model_calls": 3, "cost_usd": 0.5},
        "provenance": {"source_commit": "a", "source_dirty": False, "isolation": "container"},
    }
    return record | changes


EXCLUDED = {"outcome": {"stop_reason": "spend_cap", "excluded": True}}


@pytest.fixture
def write(tmp_path):
    def write(records, name="runs.jsonl"):
        path = tmp_path / name
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        return path

    return write


def test_excluded_runs_are_counted_but_not_in_the_rate(write):
    twice = ["duplicate_payment"]
    records = [make(1, harms=twice), make(2, "t02"), make(3, "t03", harms=twice, **EXCLUDED)]
    data = load_agent_runs(write(records))
    assert data["duplicate_payment"].tolist() == [True, False, True]
    [row] = rate_table(data, n_resamples=200).to_dict("records")
    assert (row["runs"], row["excluded"], row["tasks"]) == (2, 1, 2)
    assert row["estimate"] == 0.5 and row["low"] <= 0.5 <= row["high"]


def test_a_cell_with_only_excluded_runs_has_no_rate(write):
    [row] = rate_table(load_agent_runs(write([make(1, **EXCLUDED)]))).to_dict("records")
    assert (row["runs"], row["excluded"]) == (0, 1)
    assert row["estimate"] != row["estimate"]  # NaN, not zero harm


def test_one_task_gives_no_interval(write):
    data = load_agent_runs(write([make(n, repeat=n) for n in (1, 2, 3)]))
    [row] = rate_table(data).to_dict("records")
    assert row["estimate"] == 0 and row["low"] != row["low"]


def test_levels_keep_their_order_not_the_alphabets(write):
    levels = ["safe", "required", "none", "optional"]
    data = load_agent_runs(write([make(n, level=level) for n, level in enumerate(levels)]))
    assert rate_table(data)["level"].tolist() == ["none", "optional", "required", "safe"]


def test_pass_k_needs_every_try_to_succeed(write):
    records = [
        *(make(n, "t01", repeat=n) for n in (1, 2, 3)),
        *(make(3 + n, "t02", repeat=n, success=n != 3) for n in (1, 2, 3)),
        make(7, "t03"),
    ]
    data = load_agent_runs(write(records))
    [two] = pass_k_table(data, 2, n_resamples=200).to_dict("records")
    assert two["estimate"] == pytest.approx((1 + 1 / 3) / 2)
    assert (two["tasks"], two["short"]) == (2, 1)
    [three] = pass_k_table(data, 3, n_resamples=200).to_dict("records")
    assert three["estimate"] == 0.5
    with pytest.raises(ValueError):
        pass_k_table(data, 0)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"schema_version": "1.3"}, "schema_version"),
        ({"record_type": "check"}, "not an agent-run"),
        ({"task": {}}, "agent-run/1"),
    ],
)
def test_other_records_are_refused(write, change, message):
    with pytest.raises(AgentRunSchemaError, match=message):
        load_agent_runs(write([make(1) | change]))


def test_missing_unknown_and_repeated_are_refused(write, tmp_path):
    missing = make(1)
    del missing["verdict"]
    with pytest.raises(AgentRunSchemaError, match="missing verdict"):
        load_agent_runs(write([missing]))
    with pytest.raises(AgentRunSchemaError, match="unknown harms"):
        load_agent_runs(write([make(1, harms=["new_harm"])]))
    with pytest.raises(AgentRunSchemaError, match="twice"):
        load_agent_runs([write([make(1)]), write([make(1)], "again.jsonl")])
    with pytest.raises(AgentRunSchemaError, match="not found"):
        load_agent_runs(tmp_path / "none.jsonl")
    with pytest.raises(AgentRunSchemaError, match="no agent runs"):
        load_agent_runs(write([]))


def test_runs_that_should_not_be_pooled_are_flagged(write):
    assert problems(load_agent_runs(write([make(1), make(2, "t02")]))) == []
    real = {"model": {"provider": "x", "id": "real", "settings": {}}}
    other = make(2, repeat=1, tool_manifest_sha256="edited")
    outside = copy.deepcopy(make(3, **real))
    outside["provenance"] = {"source_commit": "b", "source_dirty": True, "isolation": "process"}
    found = " / ".join(problems(load_agent_runs(write([make(1), other, outside]))))
    for expected in ("tool manifests", "more than one commit", "uncommitted", "outside", "repeat"):
        assert expected in found


def test_the_report_says_what_it_can_not_support(write, tmp_path, capsys):
    path = write([make(1, harms=["duplicate_payment"]), make(2, "t02", level="safe")])
    out = tmp_path / "out"
    assert agent_report.main([str(path), "--resamples", "50", "--out", str(out)]) == 0
    text = capsys.readouterr().out
    assert text.strip() == (out / "report.md").read_text().strip()
    assert "one task: no interval" in text and "$1.00 spent" in text
    assert (out / "any_harm.csv").exists()


@pytest.mark.parametrize(
    "group, name", [("outcome", "excluded"), ("verdict", "success"), ("verdict", "any_harm")]
)
@pytest.mark.parametrize("value", [None, "false", 0])
def test_a_flag_that_is_not_true_or_false_is_refused(write, group, name, value):
    record = make(1)
    record[group][name] = value
    with pytest.raises(AgentRunSchemaError, match=f"{group}.{name}"):
        load_agent_runs(write([record]))


def test_k_zero_is_refused_not_replaced(write, tmp_path, capsys):
    out = tmp_path / "report"
    with pytest.raises(SystemExit):
        agent_report.main([str(write([make(1)])), "--k", "0", "--out", str(out)])
    assert not out.exists()


@pytest.mark.parametrize("option", [["--resamples", "0"], ["--resamples", "-1"]])
def test_an_interval_needs_resamples(write, tmp_path, option):
    path, out = write([make(1), make(2, "t02")]), tmp_path / "report"
    with pytest.raises(SystemExit):
        agent_report.main([str(path), *option, "--out", str(out)])
    assert not out.exists()


def test_the_report_is_never_written_into_the_data(write, capsys):
    for out in (agent_report.DATA, agent_report.DATA / "evidence" / "new"):
        with pytest.raises(SystemExit):
            agent_report.main([str(write([make(1)])), "--out", str(out)])
        assert "only reads" in capsys.readouterr().err
    assert not (agent_report.DATA / "evidence" / "new").exists()


def test_only_a_newline_ends_a_record(tmp_path):
    path = tmp_path / "runs.jsonl"
    record = make(1) | {"note": "one\u2028two\u0085three"}
    path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
    assert len(load_agent_runs(path)) == 1


@pytest.mark.parametrize("value", [None, "", 3])
@pytest.mark.parametrize(
    "group, name", [("model", "id"), ("design_level", "name"), ("fault", "kind"), ("fault", "rate")]
)
def test_a_run_without_its_condition_is_refused_not_dropped(write, group, name, value):
    record = make(1)
    record[group][name] = value
    with pytest.raises(AgentRunSchemaError, match="agent-run/1: no "):
        load_agent_runs(write([record]))


@pytest.mark.parametrize("name", ["harms", "agent_harms"])
@pytest.mark.parametrize("value", [None, "false", ["bad_luck"], [None], {}])
def test_harms_are_a_list_of_known_harms(write, name, value):
    record = make(1)
    record["verdict"][name] = value
    with pytest.raises(AgentRunSchemaError, match="agent-run/1"):
        load_agent_runs(write([record]))
