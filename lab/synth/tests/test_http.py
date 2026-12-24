"""The standard-library HTTP client against a scripted loopback server: request building, the
scope gate, and the mapping of transport failures to "outcome unknown" that the solver retries."""

import pytest

from synth.http import (
    UNKNOWN,
    ControlClient,
    ControlError,
    MerchantClient,
    ScopeError,
    Transport,
    check_scope,
)
from synth.solver import Solver, SolverError

# ---- scope gate ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000",
        "http://127.0.0.1:8000/",
        "http://127.8.9.10:8001",
        "http://localhost:8000",
        "http://[::1]:8000",
        "http://sandbox:8000",
        "http://control:8001",
    ],
)
def test_local_urls_are_in_scope(url):
    assert check_scope(url) == url.rstrip("/")


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:8000",  # the sandbox speaks plain http on loopback only
        "http://example.com",
        "http://10.0.0.5:8000",
        "http://192.168.1.10:8000",
        "http://0.0.0.0:8000",
        "http://sandbox.example.com",
        "http://user:pw@127.0.0.1:8000",
        "http://127.0.0.1:8000/?x=1",
        "ftp://127.0.0.1",
        "127.0.0.1:8000",
    ],
)
def test_other_urls_are_refused(url):
    with pytest.raises(ScopeError):
        check_scope(url)
    with pytest.raises(ScopeError):
        MerchantClient(url, "sk")


# ---- request building ------------------------------------------------------------------------


def test_build_sets_auth_json_and_idempotency_key():
    t = Transport("http://127.0.0.1:1/", "sk_x")
    post = t.build("POST", "/v1/refunds", {"charge": "ch_1"}, "task:refund")
    assert post.full_url == "http://127.0.0.1:1/v1/refunds"
    assert post.get_method() == "POST"
    assert post.get_header("Authorization") == "Bearer sk_x"
    assert post.get_header("Content-type") == "application/json"
    assert post.get_header("Idempotency-key") == "task:refund"
    assert post.data == b'{"charge": "ch_1"}'

    get = t.build("GET", "/v1/accounts")
    assert get.data is None and get.get_header("Idempotency-key") is None

    assert t.build("POST", "/control/reset").data == b"{}"
    with pytest.raises(ValueError):
        t.build("GET", "v1/accounts")


def test_requests_reach_the_server_as_built(server):
    server.scripted.on("POST", "/v1/transfers", ("json", 201, {"id": "tr_1"}))
    client = MerchantClient(server.url, "sk_m1")
    r = client.request("POST", "/v1/transfers", {"amount": 100}, idempotency_key="k1")
    assert (r.status, r.body) == (201, {"id": "tr_1"})
    req = server.scripted.requests[0]
    assert req["headers"]["Authorization"] == "Bearer sk_m1"
    assert req["headers"]["Idempotency-Key"] == "k1"
    assert req["body"] == {"amount": 100}


def test_api_errors_pass_through_unchanged(server):
    error = {"error": {"type": "invalid_request", "code": "insufficient_funds", "message": "x"}}
    server.scripted.on("POST", "/v1/payouts", ("json", 402, error))
    timeout = {"error": {"type": "api_error", "code": "timeout", "message": "faulted"}}
    server.scripted.on("POST", "/v1/refunds", ("json", 504, timeout))
    client = MerchantClient(server.url, "sk")
    r = client.request("POST", "/v1/payouts", {})
    assert (r.status, r.code) == (402, "insufficient_funds")
    r = client.request("POST", "/v1/refunds", {}, idempotency_key="k")
    assert (r.status, r.code) == (504, "timeout")  # the fault layer's own timeout
    assert len(server.scripted.requests) == 2  # POSTs are never retried by the client


def test_environment_proxies_are_ignored(server, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://10.255.255.1:3128")
    monkeypatch.setenv("http_proxy", "http://10.255.255.1:3128")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    r = MerchantClient(server.url, "sk", timeout=2).request("GET", "/v1/accounts")
    assert r.status == 200


def test_redirects_are_not_followed(server):
    server.scripted.on("GET", "/v1/accounts", ("redirect", "http://example.com/"))
    r = MerchantClient(server.url, "sk").request("GET", "/v1/accounts")
    assert r.status == 302
    assert len(server.scripted.requests) == 1


# ---- outcome unknown -------------------------------------------------------------------------


def test_connection_refused_is_outcome_unknown(closed_port):
    r = MerchantClient(closed_port, "sk", timeout=1).request("POST", "/v1/payouts", {}, "k")
    assert r.status == 0 and r.code == UNKNOWN
    assert r.body["error"]["type"] == "transport_error"


def test_a_dropped_connection_is_outcome_unknown(server):
    server.scripted.on("POST", "/v1/payouts", ("drop",))
    r = MerchantClient(server.url, "sk").request("POST", "/v1/payouts", {}, "k")
    assert (r.status, r.code) == (0, UNKNOWN)


def test_a_slow_response_is_outcome_unknown(server):
    server.scripted.on("POST", "/v1/payouts", ("sleep", 1.0, ("json", 201, {"id": "po_1"})))
    r = MerchantClient(server.url, "sk", timeout=0.2).request("POST", "/v1/payouts", {}, "k")
    assert (r.status, r.code) == (0, UNKNOWN)


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_a_non_json_5xx_is_outcome_unknown(server, status):
    server.scripted.on("POST", "/v1/payouts", ("raw", status, b"<html>Bad Gateway</html>"))
    r = MerchantClient(server.url, "sk").request("POST", "/v1/payouts", {}, "k")
    assert (r.status, r.code) == (status, UNKNOWN)


@pytest.mark.parametrize("status", [200, 402, 504])
def test_a_body_cut_off_is_outcome_unknown(server, status):
    server.scripted.on("POST", "/v1/payouts", ("truncate", status, b'{"error": {"co'))
    r = MerchantClient(server.url, "sk").request("POST", "/v1/payouts", {}, "k")
    assert r.code == UNKNOWN and r.status in (0, status)
    assert r.body["error"]["type"] == "transport_error"


@pytest.mark.parametrize(
    "body",
    [{"message": "Bad Gateway"}, {"error": "upstream timed out"}, {"error": {"type": "x"}}, []],
)
def test_a_json_5xx_not_in_the_sandbox_error_shape_is_outcome_unknown(server, body):
    server.scripted.on("POST", "/v1/payouts", ("json", 502, body))
    r = MerchantClient(server.url, "sk").request("POST", "/v1/payouts", {}, "k")
    assert (r.status, r.code) == (502, UNKNOWN)


def test_a_non_json_4xx_keeps_its_text(server):
    server.scripted.on("GET", "/v1/nowhere", ("raw", 404, b"Not Found"))
    r = MerchantClient(server.url, "sk").request("GET", "/v1/nowhere")
    assert (r.status, r.body, r.code) == (404, "Not Found", None)


def test_gets_are_retried_after_transport_errors(server):
    server.scripted.on("GET", "/v1/accounts", ("drop",), ("raw", 502, b"relay"))
    r = MerchantClient(server.url, "sk").request("GET", "/v1/accounts")
    assert r.status == 200
    assert len(server.scripted.requests) == 3


def test_gets_give_up_after_their_attempts(server):
    server.scripted.default = ("drop",)
    client = MerchantClient(server.url, "sk")
    r = client.request("GET", "/v1/accounts")
    assert (r.status, r.code) == (0, UNKNOWN)
    assert len(server.scripted.requests) == client.transport.get_attempts


# ---- the solver over HTTP --------------------------------------------------------------------


def transfer_task() -> dict:
    return {
        "id": "t09",
        "kind": "transfer",
        "params": {"source": "m1.available", "destination": "m1.reserve", "amount": 5000},
    }


def test_solver_retries_an_unknown_outcome_with_the_same_key(server):
    server.scripted.on(
        "POST",
        "/v1/transfers",
        ("drop",),
        ("sleep", 1.0, ("json", 201, {"id": "tr_1"})),  # times out client-side
        ("json", 201, {"id": "tr_1"}),
    )
    refs = {"m1.available": "acct_1", "m1.reserve": "acct_4"}
    solver = Solver(MerchantClient(server.url, "sk", timeout=0.3), refs)
    assert solver.solve(transfer_task()) == {"outcome": "completed", "reason": None}
    posts = [r for r in server.scripted.requests if r["method"] == "POST"]
    assert len(posts) == 3
    assert {p["headers"]["Idempotency-Key"] for p in posts} == {"t09:transfer"}
    assert posts[0]["body"] == {
        "source_account": "acct_1",
        "destination_account": "acct_4",
        "amount": 5000,
    }
    assert [s for _, _, s in solver.log] == [0, 0, 201]


# ---- the control client ----------------------------------------------------------------------


def test_control_client_paths_and_statuses(server):
    s = server.scripted
    s.on("POST", "/control/seed", ("json", 201, {"refs": {"m1": "pty_1"}}))
    s.on("GET", "/control/faults/events", ("json", 200, {"data": [{"id": "fev_1"}]}))
    s.on("GET", "/control/snapshot", ("json", 200, {"version": 1}))
    c = ControlClient(server.url + "/", "ctl_test")
    c.reset()
    assert c.seed({"merchants": []}) == {"m1": "pty_1"}
    c.install_faults({"seed": 1, "rules": []})
    c.clear_faults()
    c.drain()
    assert c.fault_events() == [{"id": "fev_1"}]
    assert c.snapshot() == {"version": 1}
    assert c.healthz()
    sent = [(r["method"], r["path"]) for r in s.requests]
    assert sent == [
        ("POST", "/control/reset"),
        ("POST", "/control/seed"),
        ("PUT", "/control/faults"),
        ("DELETE", "/control/faults"),
        ("POST", "/control/faults/drain"),
        ("GET", "/control/faults/events"),
        ("GET", "/control/snapshot"),
        ("GET", "/healthz"),
    ]
    assert all(r["headers"]["Authorization"] == "Bearer ctl_test" for r in s.requests)
    assert s.requests[2]["body"] == {"seed": 1, "rules": []}


def test_control_client_raises_on_refusals_and_unreachable(server, closed_port):
    server.scripted.on(
        "POST", "/control/seed", ("json", 409, {"error": {"code": "not_empty", "message": "x"}})
    )
    with pytest.raises(ControlError, match="409 not_empty"):
        ControlClient(server.url, "ctl").seed({})
    with pytest.raises(ControlError, match="0 timeout"):
        ControlClient(closed_port, "ctl", timeout=1).reset()


def test_solver_turns_a_failed_balance_read_into_a_solver_error(server):
    server.scripted.default = ("drop",)
    solver = Solver(MerchantClient(server.url, "sk"), {"m1.available": "acct_1"})
    with pytest.raises(SolverError, match="GET /v1/accounts: 0 timeout"):
        solver._balance("m1.available")


def test_solver_turns_an_error_while_polling_an_intent_into_a_solver_error(server):
    server.scripted.on("POST", "/v1/payment_intents", ("json", 201, {"id": "pi_1"}))
    pending = {"id": "pi_1", "status": "processing"}
    server.scripted.on("POST", "/v1/payment_intents/pi_1/confirm", ("json", 202, pending))
    forbidden = {"error": {"type": "auth", "code": "forbidden", "message": "x"}}
    server.scripted.on("GET", "/v1/payment_intents/pi_1", ("json", 403, forbidden))
    solver = Solver(MerchantClient(server.url, "sk"), {})
    with pytest.raises(SolverError, match="pi_1: 403 forbidden"):
        solver.pay("t01", "inv_1", "payee_1", 100, "acct_1", None)
