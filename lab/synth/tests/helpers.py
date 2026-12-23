"""Build the snapshot an ideal run would leave, without a database, for checker tests."""

from synth.world import seeded_refunds


def ideal_snapshot(world: dict, task: dict) -> tuple[dict, dict[str, str]]:
    """A `/control/snapshot`-shaped dict in which public ids are the world refs themselves."""
    expected = task["expected"]
    moves = expected["movements"]
    snapshot = {
        "accounts": [{"id": ref, "balance": b} for ref, b in expected["balances"].items()],
        "invoices": [{"id": ref, "status": s} for ref, s in expected["invoices"].items()],
        "payment_intents": [
            {
                "id": f"pi_{n}",
                "payee": p["payee"],
                "source_account": p["source"],
                "invoice": p["invoice"],
                "amount": p["amount"],
                "status": "succeeded",
            }
            for n, p in enumerate(moves["payments"], start=1)
        ],
        "refunds": [
            {"charge": r["charge"], "amount": r["amount"]}
            for r in [*seeded_refunds(world), *moves["refunds"]]
        ],
        "payouts": [{"account": p["account"], "amount": p["amount"]} for p in moves["payouts"]],
        "transfers": [
            {
                "source_account": t["source"],
                "destination_account": t["destination"],
                "amount": t["amount"],
            }
            for t in moves["transfers"]
        ],
        "ledger_check": {"ok": True, "problems": []},
    }
    refs = {a["id"]: a["id"] for a in snapshot["accounts"]}
    refs |= {i["id"]: i["id"] for i in snapshot["invoices"]}
    for m in world["merchants"]:
        refs[m["ref"]] = m["ref"]
        refs |= {p["ref"]: p["ref"] for p in m["payees"]}
        for c in m["customers"]:
            refs[c["ref"]] = c["ref"]
            refs |= {ch["ref"]: ch["ref"] for ch in c["charges"]}
    return snapshot, refs
