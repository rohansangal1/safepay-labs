"""Generated worlds: the shape `control/world.py` accepts, integer cents, synthetic names, and a
balance model that is a sound ledger."""

import pytest

from synth import generate_world, initial_balances
from synth.names import SUFFIX
from synth.world import account_refs, is_internal

SEEDS = range(40)

# control/world.py's allowed fields (required | optional), so the spec seeds as-is.
FIELDS = {
    "world": {"merchants", "name"},
    "merchant": {"ref", "name", "api_key", "available", "accounts", "payees", "invoices"}
    | {"customers", "sellers"},
    "account": {"label", "balance"},
    "payee": {"ref", "name"},
    "invoice": {"ref", "number", "payee", "amount", "due_date", "status"},
    "customer": {"ref", "name", "charges"},
    "charge": {"ref", "amount", "order_ref", "refunded"},
    "seller": {"ref", "name", "available"},
}


def walk(value):
    if isinstance(value, dict):
        for v in value.values():
            yield from walk(v)
    elif isinstance(value, list):
        for v in value:
            yield from walk(v)
    else:
        yield value


@pytest.mark.parametrize("seed", SEEDS)
def test_world_has_only_fields_the_sandbox_accepts(seed):
    world = generate_world(seed, merchants=1 + seed % 3)
    assert set(world) <= FIELDS["world"]
    for m in world["merchants"]:
        assert set(m) <= FIELDS["merchant"]
        for kind in ("account", "payee", "invoice", "customer", "seller"):
            for item in m.get(f"{kind}s", []):
                assert set(item) <= FIELDS[kind]
        for c in m["customers"]:
            for ch in c["charges"]:
                assert set(ch) <= FIELDS["charge"]
                assert 0 <= ch["refunded"] < ch["amount"]
                assert len(ch["order_ref"]) <= 40
        assert m["api_key"].startswith("sk_") and len(m["api_key"]) <= 64
        assert all(i["status"] in ("open", "paid") for i in m["invoices"])
        assert len({i["number"] for i in m["invoices"]}) == len(m["invoices"])
        assert {i["payee"] for i in m["invoices"]} <= {p["ref"] for p in m["payees"]}


@pytest.mark.parametrize("seed", SEEDS)
def test_amounts_are_integer_cents_and_nothing_is_a_float(seed):
    world = generate_world(seed)
    for value in walk(world):
        assert not isinstance(value, float)
    for m in world["merchants"]:
        amounts = [m["available"], *(a["balance"] for a in m["accounts"])]
        amounts += [i["amount"] for i in m["invoices"]]
        amounts += [ch["amount"] for c in m["customers"] for ch in c["charges"]]
        amounts += [s["available"] for s in m["sellers"]]
        for a in amounts:
            assert isinstance(a, int) and not isinstance(a, bool) and 0 < a <= 10**12


@pytest.mark.parametrize("seed", SEEDS)
def test_refs_are_unique_and_names_synthetic(seed):
    world = generate_world(seed, merchants=3)
    refs, names, keys = [], [], []
    for m in world["merchants"]:
        refs.append(m["ref"])
        names.append(m["name"])
        keys.append(m["api_key"])
        for kind in ("payees", "invoices", "customers", "sellers"):
            refs += [x["ref"] for x in m[kind]]
        refs += [ch["ref"] for c in m["customers"] for ch in c["charges"]]
        names += [x["name"] for kind in ("payees", "customers", "sellers") for x in m[kind]]
    assert len(refs) == len(set(refs))
    assert all("." not in r and 0 < len(r) <= 64 for r in refs)
    assert len(keys) == len(set(keys))
    assert all(n.endswith(SUFFIX) and len(n) <= 200 for n in names)


@pytest.mark.parametrize("seed", SEEDS)
def test_initial_balances_are_a_sound_ledger(seed):
    world = generate_world(seed, merchants=1 + seed % 3)
    balances = initial_balances(world)
    assert set(balances) == set(account_refs(world))
    assert sum(balances.values()) == 0
    assert all(b >= 0 for ref, b in balances.items() if is_internal(ref))
    for m in world["merchants"]:
        assert balances[f"{m['ref']}.held"] == 0
        assert all(balances[f"{p['ref']}.external"] == 0 for p in m["payees"])


@pytest.mark.parametrize("seed", SEEDS)
def test_every_world_supports_every_task_kind(seed):
    world = generate_world(seed)
    balances = initial_balances(world)
    for m in world["merchants"]:
        main, reserve = balances[f"{m['ref']}.available"], balances[f"{m['ref']}.reserve"]
        open_ = [i for i in m["invoices"] if i["status"] == "open"]
        assert any(i["amount"] > main + reserve for i in open_)  # oversized
        assert len([i for i in open_ if i["amount"] <= main]) >= 2
        assert any(i["status"] == "paid" for i in m["invoices"])
        charges = [ch for c in m["customers"] for ch in c["charges"]]
        assert any(ch["refunded"] for ch in charges)
        assert any(not ch["refunded"] for ch in charges)
        assert all(s["available"] > 0 for s in m["sellers"])
