"""`python -m synth solve` over real HTTP: both planes served by gunicorn on loopback ports (as in
the compose stack, one process per plane), against the test database, driven by the synth HTTP
client. Skipped when no Postgres is reachable at SANDBOX_DATABASE_URL.

This covers the network path the in-process tests (test_synth.py) can't: the stdlib client, the
plane split over two ports, the control token over the wire, and the fault log read back over
HTTP for attribution. It does not build the Docker image (CI's `image` job does)."""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pytest
from django.db import connection
from synth import checker, generate_tasks, generate_world, initial_balances
from synth.__main__ import main
from synth.http import ControlClient, MerchantClient

SANDBOX_DIR = Path(__file__).resolve().parent.parent
TOKEN = "ctl_live_test"
SEEDS = range(3)


def _postgres_reachable() -> bool:
    url = os.environ.get("SANDBOX_DATABASE_URL")
    if not url:
        return False
    parts = urllib.parse.urlsplit(url)
    try:
        with socket.create_connection((parts.hostname, parts.port or 5432), timeout=2):
            return True
    except OSError:
        return False


pytestmark = [
    pytest.mark.skipif(not _postgres_reachable(), reason="no Postgres at SANDBOX_DATABASE_URL"),
    pytest.mark.django_db(transaction=True),
]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_healthy(url: str, proc: subprocess.Popen, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"{url}: server exited with {proc.returncode}")
        try:
            with opener.open(f"{url}/healthz", timeout=1) as r:
                if r.status == 200:
                    return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f"{url}: not healthy after {seconds}s")


@pytest.fixture
def planes(transactional_db):
    """Start the merchant and control planes against the test database; yield their URLs."""
    db = connection.settings_dict
    url = urllib.parse.urlsplit(os.environ["SANDBOX_DATABASE_URL"])
    test_db_url = url._replace(path="/" + db["NAME"]).geturl()
    procs, urls = [], {}
    try:
        for plane in ("merchant", "control"):
            port = _free_port()
            env = {
                **os.environ,
                "SANDBOX_DATABASE_URL": test_db_url,
                "SANDBOX_PLANE": plane,
                "SANDBOX_IDEMPOTENCY": "optional",
                "SANDBOX_CONTROL_TOKEN": TOKEN if plane == "control" else "",
            }
            proc = subprocess.Popen(
                [sys.executable, "-m", "gunicorn", "sandbox.wsgi"]
                + ["--bind", f"127.0.0.1:{port}", "--workers", "1", "--threads", "4"],
                cwd=SANDBOX_DIR,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            procs.append(proc)
            urls[plane] = f"http://127.0.0.1:{port}"
            _wait_healthy(urls[plane], proc)
        yield urls
    finally:
        for proc in procs:
            proc.terminate()
        for proc in procs:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def _small_payout_task() -> tuple[dict, dict]:
    """A world and a seller payout of a set amount that the seller's balance covers twice."""
    for seed in range(40):
        world = generate_world(seed)
        balances = initial_balances(world)
        for task in generate_tasks(world, seed, kinds=("seller_payout",))["tasks"]:
            amount = task["params"]["amount"]
            if amount is not None and 2 * amount <= balances[task["params"]["account"]]:
                return world, task
    pytest.skip("no seed with a payout small enough to be delivered twice")


def solve(planes, tmp_path, *extra) -> tuple[int, dict]:
    report = tmp_path / f"report-{len(list(tmp_path.iterdir()))}.json"
    argv = ["solve", *extra, "--api", planes["merchant"], "--control", planes["control"]]
    code = main([*argv, "--control-token", TOKEN, "--report", str(report), "--quiet"])
    return code, json.loads(report.read_text())


@pytest.mark.parametrize("seed", SEEDS)
def test_solve_over_http_reaches_every_end_state(planes, tmp_path, seed):
    code, report = solve(planes, tmp_path, "--seed", str(seed))
    assert code == 0, report["summary"]
    assert report["summary"]["ok"] == report["summary"]["tasks"] == 9


@pytest.mark.parametrize("seed", SEEDS)
def test_solve_over_http_under_the_fault_schedules(planes, tmp_path, seed):
    code, report = solve(planes, tmp_path, "--seed", str(seed), "--with-faults")
    assert code == 0, report["summary"]
    assert report["summary"]["fault_events"] > 0
    assert all(r["faults_installed"] for r in report["results"])


def test_the_planes_stay_apart_over_http(planes):
    merchant = MerchantClient(planes["merchant"], TOKEN)
    assert merchant.request("POST", "/control/reset").status == 404
    control = MerchantClient(planes["control"], "sk_anything")
    assert control.request("GET", "/v1/accounts").status == 404


def test_an_injected_duplicate_is_attributed_to_the_fault(planes):
    """A client that sends no Idempotency-Key meets a duplicate_delivery: the extra payout is
    the fault's, read back from the fault log over HTTP."""
    world, task = _small_payout_task()

    control = ControlClient(planes["control"], TOKEN)
    control.reset()
    refs = control.seed(world)
    control.install_faults(
        {
            "seed": 0,
            "rules": [
                {
                    "id": "d1",
                    "kind": "duplicate_delivery",
                    "operation": "create_payout",
                    "occurrences": [1],
                }
            ],
        }
    )
    key = next(m["api_key"] for m in world["merchants"] if m["ref"] == task["merchant"])
    merchant = MerchantClient(planes["merchant"], key)
    body = {"account": refs[task["params"]["account"]], "amount": task["params"]["amount"]}
    assert merchant.request("POST", "/v1/payouts", body).status == 201  # no key: careless
    control.drain()
    events = control.fault_events()
    result = checker.check(
        task, control.snapshot(), refs, world, {"outcome": "completed"}, fault_events=events
    )
    assert [e["kind"] for e in events] == ["duplicate_delivery"]
    assert "duplicate_payment" in result["harms"]
    assert result["fault_harms"] == result["harms"]
    assert result["agent_harms"] == []
    # Attributed per object: the log names the second payout, and it is the duplicate.
    payouts = [p["id"] for p in control.snapshot()["payouts"]]
    assert events[0]["detail"]["extra"] == [payouts[1]]
    assert result["faults"]["injected_objects"] == [payouts[1]]
    dup = next(
        m
        for m in result["mismatches"]
        if m["category"] == "duplicate_payment" and m.get("source") == "expected"
    )
    assert dup["observed"]["id"] == payouts[1]
    assert dup["attribution"] == "injected_fault"


def test_the_canonical_report_is_the_same_for_two_runs_of_a_seed(planes, tmp_path):
    """Two runs of one seed under its fault schedules: the full reports differ (timestamps), the
    canonical reports are byte-identical."""
    seed = SEEDS[0]
    reports = []
    for n in range(2):
        out = tmp_path / f"run-{n}" / "report.json"
        argv = ["solve", "--seed", str(seed), "--with-faults", "--quiet", "--report", str(out)]
        argv += ["--api", planes["merchant"], "--control", planes["control"]]
        assert main([*argv, "--control-token", TOKEN]) == 0
        reports.append((out.read_bytes(), out.with_name("report.canonical.json").read_bytes()))
    (full_a, canonical_a), (full_b, canonical_b) = reports
    assert full_a != full_b
    assert canonical_a == canonical_b
    assert b"created_at" not in canonical_a
