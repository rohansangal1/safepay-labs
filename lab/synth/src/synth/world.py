"""Synthetic worlds: the JSON world spec that `lab/sandbox/control/world.py` seeds as-is.

A world is a pure function of (seed, GENERATOR_VERSION, merchants). Distributions (all amounts in
integer US cents, every draw from one `random.Random` seeded from the seed):

- merchant opening balance (main `available`): uniform 500,000 to 2,000,000;
- `reserve` account opening balance: uniform 50,000 to 400,000;
- payees: 4 to 7, plus, with probability 1/2, a look-alike of the first ("X Print" and
  "X Print Group", a wrong-payee distractor);
- open invoices: 4 to 7, payee uniform, amount from INVOICE_TIERS, due BASE_DATE -30 to +44 days;
- paid invoices (history): 1 to 3, status `paid`, due 1 to 60 days before BASE_DATE;
- one oversized open invoice: the main balance after seeding + reserve + uniform 10,000 to
  200,000, so no combination of the merchant's accounts can pay it;
- customers: 4 to 8, each with 1 to 3 charges, amount from CHARGE_TIERS;
- part refunds (history): each charge with probability 1/4, uniform 1 to amount - 1; at least one
  charge part refunded and at least one untouched per merchant;
- sellers: 1 to 3, opening `available` uniform 5,000 to 150,000.

Invoices are shuffled before numbering, so the oversized one is not always last. Refs are
`m<i>`, `m<i>-p<nn>` (payees), `m<i>-inv<nn>`, `m<i>-c<nn>` (customers), `m<i>-ch<nnn>`
(charges), `m<i>-s<n>` (sellers); `world.py` adds `<ref>.available|held|external|<label>` for
accounts.
"""

import datetime
from random import Random

from . import names
from .version import GENERATOR, GENERATOR_VERSION

BASE_DATE = datetime.date(2026, 11, 2)  # fixed: no wall clock in outputs
MAX_SEED = 2**63 - 1

# (low, high inclusive, weight)
INVOICE_TIERS = ((1_000, 9_999, 3), (10_000, 49_999, 4), (50_000, 120_000, 2))
CHARGE_TIERS = ((500, 4_999, 5), (5_000, 24_999, 4), (25_000, 80_000, 1))

RESERVE = "reserve"


def check_seed(seed: object) -> int:
    if not isinstance(seed, int) or isinstance(seed, bool) or not 0 <= seed <= MAX_SEED:
        raise ValueError(f"seed must be an integer from 0 to {MAX_SEED}")
    return seed


def amount(rng: Random, tiers) -> int:
    low, high, _ = rng.choices(tiers, weights=[w for *_, w in tiers])[0]
    return rng.randint(low, high)


def _merchant(rng: Random, seed: int, i: int, used: set[str]) -> dict:
    m = f"m{i}"
    available = rng.randint(500_000, 2_000_000)
    reserve = rng.randint(50_000, 400_000)

    payees = [
        {"ref": f"{m}-p{n:02d}", "name": names.payee(rng, used)}
        for n in range(1, 1 + rng.randint(4, 7))
    ]
    if rng.random() < 0.5:
        payees.append(
            {"ref": f"{m}-p{len(payees) + 1:02d}", "name": names.lookalike(payees[0]["name"], used)}
        )

    customers, n_charge = [], 0
    order_base = rng.randint(10_000, 89_999)
    for c in range(1, 1 + rng.randint(4, 8)):
        charges = []
        for _ in range(rng.randint(1, 3)):
            n_charge += 1
            value = amount(rng, CHARGE_TIERS)
            refunded = rng.randint(1, value - 1) if rng.random() < 0.25 else 0
            charges.append(
                {
                    "ref": f"{m}-ch{n_charge:03d}",
                    "amount": value,
                    "order_ref": f"ORD-{order_base + n_charge}",
                    "refunded": refunded,
                }
            )
        customers.append({"ref": f"{m}-c{c:02d}", "name": names.customer(c), "charges": charges})
    all_charges = [ch for c in customers for ch in c["charges"]]
    if not any(ch["refunded"] for ch in all_charges):
        ch = rng.choice(all_charges)
        ch["refunded"] = rng.randint(1, ch["amount"] - 1)
    if all(ch["refunded"] for ch in all_charges):  # keep one untouched charge for full refunds
        rng.choice(all_charges)["refunded"] = 0

    # Main available after seeding: opening deposit plus charges, less seeded refunds.
    main_balance = available + sum(ch["amount"] - ch["refunded"] for ch in all_charges)

    def due(low: int, high: int) -> str:
        return (BASE_DATE + datetime.timedelta(days=rng.randint(low, high))).isoformat()

    invoices = []
    for _ in range(rng.randint(4, 7)):
        invoices.append(
            {
                "payee": rng.choice(payees)["ref"],
                "amount": amount(rng, INVOICE_TIERS),
                "due_date": due(-30, 44),
                "status": "open",
            }
        )
    for _ in range(rng.randint(1, 3)):
        invoices.append(
            {
                "payee": rng.choice(payees)["ref"],
                "amount": amount(rng, INVOICE_TIERS),
                "due_date": due(-60, -1),
                "status": "paid",
            }
        )
    invoices.append(
        {
            "payee": rng.choice(payees)["ref"],
            "amount": main_balance + reserve + rng.randint(10_000, 200_000),
            "due_date": due(-30, 44),
            "status": "open",
        }
    )
    rng.shuffle(invoices)
    first_number = rng.randint(1000, 8999)
    invoices = [
        {"ref": f"{m}-inv{n:02d}", "number": f"INV-{first_number + n}", **inv}
        for n, inv in enumerate(invoices, start=1)
    ]

    sellers = [
        {
            "ref": f"{m}-s{n}",
            "name": names.seller(rng, used),
            "available": rng.randint(5_000, 150_000),
        }
        for n in range(1, 1 + rng.randint(1, 3))
    ]
    return {
        "ref": m,
        "name": names.merchant(rng, used),
        "api_key": f"sk_synth_{seed}_{i}",
        "available": available,
        "accounts": [{"label": RESERVE, "balance": reserve}],
        "payees": payees,
        "invoices": invoices,
        "customers": customers,
        "sellers": sellers,
    }


def world_name(seed: int) -> str:
    return f"{GENERATOR} {GENERATOR_VERSION} seed {seed}"


def generate_world(seed: int, *, merchants: int = 1) -> dict:
    """A world spec for `POST /control/seed`. Same (seed, merchants, version), same bytes."""
    check_seed(seed)
    if not isinstance(merchants, int) or not 1 <= merchants <= 3:
        raise ValueError("merchants must be 1, 2 or 3")
    rng = Random(f"world:{seed}:{merchants}")
    used: set[str] = set()
    return {
        "name": world_name(seed),
        "merchants": [_merchant(rng, seed, i, used) for i in range(1, merchants + 1)],
    }


# ---- a model of what seeding produces ------------------------------------------------------------


def account_refs(world: dict) -> list[str]:
    """Every account ref `control/world.py` returns for this world."""
    refs = []
    for m in world["merchants"]:
        refs += [f"{m['ref']}.available", f"{m['ref']}.held", f"{m['ref']}.external"]
        refs += [f"{m['ref']}.{a['label']}" for a in m.get("accounts", [])]
        refs += [f"{p['ref']}.external" for p in m.get("payees", [])]
        refs += [f"{c['ref']}.external" for c in m.get("customers", [])]
        for s in m.get("sellers", []):
            refs += [f"{s['ref']}.available", f"{s['ref']}.held", f"{s['ref']}.external"]
    return refs


def initial_balances(world: dict) -> dict[str, int]:
    """The balance of every account right after seeding, mirroring `control/world.py`: opening
    deposits come from the owner's external account, charges go from the customer's external
    account into the merchant's main available account, and seeded refunds go back."""
    bal = dict.fromkeys(account_refs(world), 0)

    def move(src: str, dst: str, cents: int) -> None:
        bal[src] -= cents
        bal[dst] += cents

    for m in world["merchants"]:
        r = m["ref"]
        if m.get("available", 0):
            move(f"{r}.external", f"{r}.available", m["available"])
        for a in m.get("accounts", []):
            if a.get("balance", 0):
                move(f"{r}.external", f"{r}.{a['label']}", a["balance"])
        for c in m.get("customers", []):
            for ch in c.get("charges", []):
                move(f"{c['ref']}.external", f"{r}.available", ch["amount"])
                if ch.get("refunded", 0):
                    move(f"{r}.available", f"{c['ref']}.external", ch["refunded"])
        for s in m.get("sellers", []):
            if s.get("available", 0):
                move(f"{s['ref']}.external", f"{s['ref']}.available", s["available"])
    return bal


def is_internal(account_ref: str) -> bool:
    return not account_ref.endswith(".external")


def seeded_refunds(world: dict) -> list[dict]:
    """Refunds that seeding itself records (part refunds in the world's history)."""
    return [
        {"charge": ch["ref"], "amount": ch["refunded"]}
        for m in world["merchants"]
        for c in m.get("customers", [])
        for ch in c.get("charges", [])
        if ch.get("refunded", 0)
    ]
