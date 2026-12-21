"""The test-control API: auth isolation, reset, seed, snapshot and ledger check."""

import pytest
from django.core.management import call_command

from faults.models import FaultEvent
from ledger import services
from ledger.models import Account, Party

from .conftest import CONTROL_TOKEN, MERCHANT_KEY, Api, Control

ENDPOINTS = [
    ("POST", "reset"),
    ("POST", "seed"),
    ("GET", "faults"),
    ("PUT", "faults"),
    ("DELETE", "faults"),
    ("POST", "faults/drain"),
    ("GET", "faults/events"),
    ("GET", "snapshot"),
    ("GET", "ledger_check"),
]

WORLD = {
    "merchants": [
        {
            "ref": "m",
            "name": "Synthetic Merchant",
            "api_key": "sk_world_1",
            "available": 50_000,
            "accounts": [{"label": "reserve", "balance": 1_000}],
            "payees": [{"ref": "p", "name": "Synthetic Payee"}],
            "invoices": [
                {"ref": "i1", "number": "INV-1", "payee": "p", "amount": 2_000},
                {"number": "INV-2", "payee": "p", "amount": 300, "status": "paid"},
            ],
            "customers": [
                {
                    "ref": "c",
                    "name": "Synthetic Customer",
                    "charges": [
                        {"ref": "ch", "amount": 4_000, "order_ref": "O-1", "refunded": 500}
                    ],
                }
            ],
            "sellers": [{"ref": "s", "name": "Synthetic Seller", "available": 700}],
        },
        {"ref": "m2", "name": "Second Merchant", "api_key": "sk_world_2"},
    ]
}


# ---- auth isolation ----------------------------------------------------------------------------


@pytest.mark.parametrize("method,path", ENDPOINTS)
def test_control_refuses_merchant_keys_and_no_token(world, control, method, path):
    for token in (MERCHANT_KEY, None, "ctl_wrong"):
        response = Control(token).send(method, path, {})
        assert response.status_code == 401, (token, response.content)
        assert response.json()["error"]["type"] == "authentication_error"
    assert Party.objects.exists()  # nothing was reset


def test_control_token_is_not_a_merchant_key(world, control):
    # Even a merchant whose key equals the control token can't use it on the API.
    Party.objects.filter(pk=world.merchant.pk).update(api_key=CONTROL_TOKEN)
    for path in ("accounts", "payment_intents"):
        assert Api(CONTROL_TOKEN).get(path).status_code == 401
    assert Api(CONTROL_TOKEN).post("refunds", {"charge": world.charge.public_id}).status_code == 401


def test_control_is_off_without_a_token(world, settings):
    settings.CONTROL_TOKEN = ""
    for token in ("", "ctl_test", MERCHANT_KEY):
        response = Control(token or None).post("reset")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "control_disabled"
    assert Party.objects.exists()


def test_control_wrong_method(control, db):
    assert control.get("reset").status_code == 405


def test_a_world_cannot_claim_the_control_token_as_a_merchant_key(control, db):
    bad = {"merchants": [{"ref": "m", "name": "M", "api_key": CONTROL_TOKEN}]}
    assert control.post("seed", bad).status_code == 400  # must start with sk_


# ---- reset, seed, snapshot ---------------------------------------------------------------------


def test_reset_seed_snapshot_round_trip(control, immediate):
    assert control.post("reset").status_code == 200  # ids restart at 1
    seeded = control.post("seed", WORLD)
    assert seeded.status_code == 201
    refs = seeded.json()["refs"]
    assert refs["m"] == "pty_1"
    assert {"m.available", "m.held", "m.external", "m.reserve", "p", "i1", "c", "ch", "s"} <= set(
        refs
    )

    api = Api("sk_world_1")
    accounts = {a["id"]: a["balance"] for a in api.get("accounts").json()["data"]}
    assert accounts[refs["m.available"]] == 50_000 + 4_000 - 500
    assert accounts[refs["m.reserve"]] == 1_000
    assert accounts[refs["s.available"]] == 700
    assert api.get(f"charges/{refs['ch']}").json()["amount_refunded"] == 500
    assert [i["status"] for i in api.get("invoices").json()["data"]] == ["open", "paid"]
    # Make some history, then read it all back.
    intent_id = api.post("payment_intents", {"payee": refs["p"], "amount": 2_000}, key="k").json()[
        "id"
    ]
    api.post(f"payment_intents/{intent_id}/confirm")

    snap = control.get("snapshot").json()
    assert snap["ledger_check"] == {"ok": True, "problems": []}
    assert {a["id"]: a["balance"] for a in snap["accounts"]}[refs["p.external"]] == 2_000
    assert sum(a["balance"] for a in snap["accounts"]) == 0
    for txn in snap["journal"]:
        assert sum(e["amount"] for e in txn["entries"]) == 0 and len(txn["entries"]) >= 2
    assert [t["kind"] for t in snap["journal"]][-2:] == ["hold", "payment"]
    assert snap["payment_intents"][0]["status"] == "succeeded"
    assert snap["payment_intents"][0]["merchant"] == refs["m"]
    assert snap["idempotency_keys"][0]["key"] == "k"
    assert snap["idempotency_keys"][0]["response_body"]["id"] == intent_id
    assert len(snap["refunds"]) == 1 and len(snap["charges"]) == 1
    assert snap["faults"] == {"schedule": None, "pending": [], "masks": [], "events": []}
    assert "api_key" not in str(snap)
    assert {p["id"] for p in snap["parties"]} >= {refs["m"], refs["m2"]}

    # Reset empties everything and restarts ids, so the same spec gets the same ids.
    assert control.post("reset").json() == {"ok": True}
    empty = control.get("snapshot").json()
    assert all(empty[k] == [] for k in ("parties", "accounts", "journal", "payment_intents"))
    assert control.post("seed", WORLD).json()["refs"] == refs


def test_seed_needs_an_empty_database(control, world):
    response = control.post("seed", WORLD)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "not_empty"


def test_demo_world_matches_seed_demo(control, immediate):
    control.post("reset")
    call_command("seed_demo")
    by_command = control.get("snapshot").json()
    control.post("reset")
    assert control.post("seed", {"demo": True}).status_code == 201
    by_api = control.get("snapshot").json()

    def shape(snap):
        return (
            [(p["id"], p["kind"], p["name"]) for p in snap["parties"]],
            [(a["id"], a["balance"]) for a in snap["accounts"]],
            [(t["kind"], t["memo"], t["entries"]) for t in snap["journal"]],
            [(i["number"], i["amount"]) for i in snap["invoices"]],
        )

    assert shape(by_api) == shape(by_command)
    assert Api("sk_sandbox_demo").get("accounts").status_code == 200


@pytest.mark.parametrize(
    "world_spec,message",
    [
        ({}, "missing merchants"),
        ({"merchants": [{"ref": "m", "name": "M"}]}, "missing api_key"),
        ({"merchants": [{"ref": "m", "name": "M", "api_key": "sk_a", "extra": 1}]}, "unknown"),
        ({"merchants": [{"ref": "m", "name": "M", "api_key": "sk_a", "available": 1.5}]}, "cents"),
        (
            {
                "merchants": [
                    {"ref": "m", "name": "M", "api_key": "sk_a"},
                    {"ref": "m", "name": "N", "api_key": "sk_b"},
                ]
            },
            "used twice",
        ),
        (
            {
                "merchants": [
                    {
                        "ref": "m",
                        "name": "M",
                        "api_key": "sk_a",
                        "invoices": [{"number": "I", "payee": "x", "amount": 1}],
                    }
                ]
            },
            "not a payee",
        ),
        (
            {
                "merchants": [
                    {
                        "ref": "m",
                        "name": "M",
                        "api_key": "sk_a",
                        "customers": [
                            {"ref": "c", "name": "C", "charges": [{"amount": 5, "refunded": 6}]}
                        ],
                    }
                ]
            },
            "exceeds",
        ),
        (
            {
                "merchants": [
                    {
                        "ref": "m",
                        "name": "M",
                        "api_key": "sk_a",
                        "accounts": [{"label": "reserve"}, {"label": "reserve"}],
                    }
                ]
            },
            "used twice",
        ),
        (
            {
                "merchants": [
                    {
                        "ref": "m",
                        "name": "M",
                        "api_key": "sk_a",
                        "payees": [{"ref": "p", "name": "P"}],
                        "invoices": [{"number": "I", "payee": [], "amount": 1}],
                    }
                ]
            },
            "not a payee",
        ),
    ],
)
def test_invalid_worlds_are_refused_whole(control, immediate, world_spec, message):
    response = control.post("seed", world_spec)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_world"
    assert message in response.json()["error"]["message"]
    assert not Party.objects.exists()  # all or nothing


def test_reset_clears_the_fault_layer(control, world, api):
    control.install([{"id": "s", "kind": "stale_conflict", "probability": 1}])
    api.post("refunds", {"charge": world.charge.public_id, "amount": 1})
    assert FaultEvent.objects.count() == 1
    control.post("reset")
    assert not FaultEvent.objects.exists()
    assert control.get("faults").json()["schedule"] is None


def test_snapshot_records_faults(control, world, api):
    control.install([{"id": "t", "kind": "timeout_after_commit", "occurrences": [1]}], seed=3)
    api.post("refunds", {"charge": world.charge.public_id, "amount": 1}, key="x")
    snap = control.get("snapshot").json()
    [event] = snap["faults"]["events"]
    assert event["rule_id"] == "t" and event["kind"] == "timeout_after_commit"
    assert (event["underlying_status"], event["response_status"]) == (201, 504)
    assert event["idempotency_key"] == "x"
    assert event["merchant"] == world.merchant.public_id
    assert snap["faults"]["schedule"]["spec"]["seed"] == 3
    assert control.get("faults/events").json()["data"] == [event]


def test_ledger_check_endpoint_reports_drift(control, world):
    assert control.get("ledger_check").json() == {"ok": True, "problems": []}
    Account.objects.filter(pk=world.reserve.pk).update(balance=5)  # corrupt the cache
    report = control.get("ledger_check").json()
    assert report["ok"] is False
    assert report["problems"][0]["kind"] == "drift"
    assert services.check_ledger()  # same answer as the service
    Account.objects.filter(pk=world.reserve.pk).update(balance=0)
