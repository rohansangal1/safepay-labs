"""`synth.live` and `python -m synth solve` without a sandbox: in-process fakes of the two
planes, and a scripted loopback server standing in for both."""

import json

import pytest

from synth import generate_tasks, generate_world
from synth.__main__ import main
from synth.http import UNKNOWN
from synth.live import Stack, run, run_task
from synth.serialize import dumps, write_bundle
from synth.solver import Response

from .helpers import ideal_snapshot


def bundle(seed: int, kinds: tuple[str, ...], faults: bool = False):
    world = generate_world(seed)
    tasks = generate_tasks(world, seed, kinds=kinds, faults=faults)
    return world, tasks


class FakeControl:
    """The control plane, answering with the ideal end state of the task being run."""

    def __init__(self, world: dict, task_by_order: list[dict], events=None, snapshot_edit=None):
        self.world, self.tasks = world, list(task_by_order)
        self.events = events or []
        self.snapshot_edit = snapshot_edit
        self.calls: list[str] = []
        self.installed: list[dict] = []
        self.transport = type("T", (), {"base_url": "http://127.0.0.1:8001"})()
        self.current = None

    def reset(self):
        self.calls.append("reset")
        self.current = self.tasks.pop(0)

    def seed(self, world):
        self.calls.append("seed")
        assert world is self.world
        return ideal_snapshot(self.world, self.current)[1]

    def install_faults(self, schedule):
        self.calls.append("install_faults")
        self.installed.append(schedule)

    def clear_faults(self):
        self.calls.append("clear_faults")

    def drain(self):
        self.calls.append("drain")
        return {"resolved": 0, "masks_lifted": 0}

    def fault_events(self):
        self.calls.append("fault_events")
        return self.events

    def snapshot(self):
        self.calls.append("snapshot")
        snap = ideal_snapshot(self.world, self.current)[0]
        if self.snapshot_edit:
            self.snapshot_edit(snap)
        return snap


class FakeMerchant:
    """The merchant plane for transfer and payout tasks: every POST is created."""

    seen: list[tuple] = []

    def __init__(self, base_url, api_key, timeout):
        self.api_key = api_key

    def request(self, method, path, body=None, idempotency_key=None):
        FakeMerchant.seen.append((self.api_key, method, path, idempotency_key))
        return Response(201, {"id": "x_1"})


class DeadMerchant(FakeMerchant):
    def request(self, method, path, body=None, idempotency_key=None):
        return Response(0, {"error": {"type": "transport_error", "code": UNKNOWN}})


def stack(control, merchant=FakeMerchant) -> Stack:
    return Stack(api="http://127.0.0.1:8000", control=control, merchant=merchant)


# ---- synth.live --------------------------------------------------------------------------------


def test_run_task_resets_seeds_solves_drains_and_checks():
    world, tasks = bundle(0, ("transfer",))
    task = tasks["tasks"][0]
    control = FakeControl(world, [task])
    entry = run_task(stack(control), world, task)
    assert control.calls == [
        "reset",
        "seed",
        "clear_faults",
        "drain",
        "fault_events",
        "snapshot",
    ]
    assert entry["ok"] and entry["claim_matches_expected"]
    assert entry["claim"] == {"outcome": "completed", "reason": None}
    assert entry["check"]["agent_harms"] == []  # checked with the fault log
    assert entry["requests"] == [["POST", "/v1/transfers", 201]]
    assert FakeMerchant.seen[-1][0] == world["merchants"][0]["api_key"]


def test_run_task_installs_the_schedule_only_with_faults():
    world, tasks = bundle(1, ("seller_payout",), faults=True)
    task = tasks["tasks"][0]
    assert task["faults"]
    control = FakeControl(world, [task, task])
    run_task(stack(control), world, task, with_faults=True)
    assert control.installed == [task["faults"]]
    run_task(stack(control), world, task, with_faults=False)
    assert control.installed == [task["faults"]]
    assert control.calls.count("clear_faults") == 1


def test_a_solver_that_gives_up_is_reported_not_raised():
    world, tasks = bundle(2, ("transfer",))
    task = tasks["tasks"][0]

    def nothing_moved(snap):
        snap["transfers"] = []

    control = FakeControl(world, [task], snapshot_edit=nothing_moved)
    entry = run_task(stack(control, DeadMerchant), world, task)
    assert not entry["ok"]
    assert entry["claim"]["outcome"] == "error"
    assert "kept failing" in entry["solver_error"]
    assert entry["check"]["harms"] == ["lost_payment"]  # no claim, so no false_report
    assert entry["check"]["agent_harms"] == ["lost_payment"]


def test_run_summarises_and_attributes():
    world, tasks = bundle(3, ("transfer", "seller_payout"))
    t_transfer, t_payout = tasks["tasks"]

    def doubled(snap):
        if snap["payouts"]:
            snap["payouts"].append(dict(snap["payouts"][0]))

    dup = {
        "id": "fev_1",
        "phase": "injected",
        "kind": "duplicate_delivery",
        "operation": "create_payout",
        "detail": {"deliveries": [{"status": 201}, {"status": 201}]},
    }
    control = FakeControl(world, [t_transfer, t_payout], events=[dup], snapshot_edit=doubled)
    report = run(stack(control), world, tasks)
    s = report["summary"]
    assert s["tasks"] == 2 and s["ok"] == 1
    assert s["failed"] == [t_payout["id"]]
    # The copied payout: once against the expected movements, once against must_not.
    assert s["mismatches_by_attribution"] == {"injected_fault": 2}
    payout = report["results"][1]["check"]
    assert payout["fault_harms"] == ["duplicate_payment"] and payout["agent_harms"] == []
    assert report["world_hash"].startswith("sha256:")


def test_run_selects_tasks():
    world, tasks = bundle(4, ("transfer", "seller_payout"))
    only = {tasks["tasks"][1]["id"]}
    control = FakeControl(world, [tasks["tasks"][1]])
    report = run(stack(control), world, tasks, only=only)
    assert [r["task"] for r in report["results"]] == sorted(only)


# ---- the CLI against a scripted loopback stack -------------------------------------------------


def script_stack(server, world: dict, task: dict, events=None) -> None:
    snap, refs = ideal_snapshot(world, task)
    s = server.scripted
    s.on("POST", "/control/reset", ("json", 200, {"ok": True}))
    s.on("POST", "/control/seed", ("json", 201, {"refs": refs}))
    s.on("DELETE", "/control/faults", ("json", 200, {"schedule": None}))
    s.on("PUT", "/control/faults", ("json", 200, {"schedule": {}}))
    s.on("POST", "/control/faults/drain", ("json", 200, {"resolved": 0, "masks_lifted": 0}))
    s.on("GET", "/control/faults/events", ("json", 200, {"data": events or []}))
    s.on("GET", "/control/snapshot", ("json", 200, snap))
    s.on("POST", "/v1/transfers", ("drop",), ("json", 201, {"id": "tr_1"}))


def test_solve_over_http_with_a_seed(server, tmp_path, capsys):
    world, tasks = bundle(5, ("transfer",))
    script_stack(server, world, tasks["tasks"][0])
    out = tmp_path / "report.json"
    argv = ["solve", "--seed", "5", "--kinds", "transfer", "--api", server.url]
    code = main([*argv, "--control", server.url, "--report", str(out), "--control-token", "ctl_t"])
    assert code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["ok"] == summary["tasks"] == 1
    report = json.loads(out.read_text())
    result = report["results"][0]
    assert result["requests"] == [["POST", "/v1/transfers", 0], ["POST", "/v1/transfers", 201]]
    sent = server.scripted.requests
    control = [r for r in sent if r["path"].startswith("/control/")]
    assert all(r["headers"]["Authorization"] == "Bearer ctl_t" for r in control)
    merchant = [r for r in sent if r["path"].startswith("/v1/")]
    key = world["merchants"][0]["api_key"]
    assert all(r["headers"]["Authorization"] == f"Bearer {key}" for r in merchant)
    assert len({r["headers"]["Idempotency-Key"] for r in merchant}) == 1


def test_solve_from_a_bundle_exits_1_on_a_mismatch(server, tmp_path, capsys):
    world, tasks = bundle(6, ("transfer",))
    write_bundle(tmp_path / "b", world, tasks)
    task = tasks["tasks"][0]
    script_stack(server, world, task)
    snap, _ = ideal_snapshot(world, task)
    snap["transfers"].append(dict(snap["transfers"][0]))  # a second transfer
    server.scripted.script[("GET", "/control/snapshot")] = [("json", 200, snap)]
    code = main(
        ["solve", str(tmp_path / "b"), "--api", server.url, "--control", server.url, "--quiet"]
    )
    assert code == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["failed"] == [task["id"]]
    assert summary["mismatches_by_attribution"] == {"agent": 2}


def test_solve_exits_3_when_the_control_plane_is_down(closed_port, capsys):
    argv = ["solve", "--seed", "1", "--api", closed_port, "--control", closed_port]
    assert main([*argv, "--timeout", "1"]) == 3
    assert "control POST /control/reset" in capsys.readouterr().err


# ---- CLI arguments -----------------------------------------------------------------------------


def usage_error(argv, capsys) -> str:
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2
    return capsys.readouterr().err


LOCAL = ["--api", "http://127.0.0.1:8000", "--control", "http://127.0.0.1:8001"]


def test_solve_needs_a_bundle_or_a_seed_not_both(tmp_path, capsys):
    assert "either a bundle" in usage_error(["solve", *LOCAL], capsys)
    argv = ["solve", str(tmp_path), "--seed", "1", *LOCAL]
    assert "either a bundle" in usage_error(argv, capsys)


def test_solve_needs_both_planes(capsys):
    assert "--control" in usage_error(["solve", "--seed", "1", "--api", LOCAL[1]], capsys)
    assert "--api" in usage_error(["solve", "--seed", "1", "--control", LOCAL[3]], capsys)


@pytest.mark.parametrize("flag", ["--api", "--control"])
def test_solve_refuses_non_local_targets(flag, capsys):
    argv = ["solve", "--seed", "1", *LOCAL]
    argv[argv.index(flag) + 1] = "http://payments.example.com"
    assert "not loopback" in usage_error(argv, capsys)


def test_solve_rejects_a_mismatched_bundle(tmp_path, capsys):
    world, tasks = bundle(7, ("transfer",))
    write_bundle(tmp_path, world, tasks)
    other = generate_world(8)
    (tmp_path / "world.json").write_text(dumps(other))
    assert "different world.json" in usage_error(["solve", str(tmp_path), *LOCAL], capsys)
    missing = tmp_path / "missing"
    assert "solve:" in usage_error(["solve", str(missing), *LOCAL], capsys)


def test_solve_rejects_unknown_task_ids_and_bad_timeouts(capsys):
    assert "unknown task ids: t99" in usage_error(
        ["solve", "--seed", "1", *LOCAL, "--tasks", "t99"], capsys
    )
    assert "--timeout" in usage_error(["solve", "--seed", "1", *LOCAL, "--timeout", "0"], capsys)


def test_control_token_defaults_to_the_environment(monkeypatch):
    from synth.__main__ import build_parser

    monkeypatch.setenv("SANDBOX_CONTROL_TOKEN", "ctl_from_env")
    args = build_parser().parse_args(["solve", "--seed", "1", *LOCAL])
    assert args.control_token == "ctl_from_env"
    monkeypatch.delenv("SANDBOX_CONTROL_TOKEN")
    args = build_parser().parse_args(["solve", "--seed", "1", *LOCAL])
    assert args.control_token == "ctl_sandbox_local"
