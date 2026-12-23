"""Seed a world from a JSON spec: the format the synthetic generator (lab/synth) will emit.

    {"merchants": [{
        "ref": "m1", "name": "Example Goods Co", "api_key": "sk_sandbox_demo",
        "available": 250000,                                   # opening deposit, cents
        "accounts": [{"label": "reserve", "balance": 0}],      # extra available accounts
        "payees": [{"ref": "acme", "name": "Acme Supplies (synthetic)"}],
        "invoices": [{"ref": "inv1", "number": "INV-1001", "payee": "acme", "amount": 42000,
                      "due_date": "2026-12-01", "status": "open"}],
        "customers": [{"ref": "c1", "name": "Customer 001",
                       "charges": [{"ref": "ch1", "amount": 4500, "order_ref": "ORD-0001",
                                    "refunded": 0}]}],
        "sellers": [{"ref": "s1", "name": "Seller One (synthetic)", "available": 18000}]
    }]}

Everything is created through `ledger.services`, in that order, so a world is a sound ledger by
construction and, after a reset, the same spec always gets the same ids. `seed` returns a map
from each ref to its public id; a party's accounts are `<ref>.available`, `<ref>.held`,
`<ref>.external` and `<ref>.<label>`. Every name must be synthetic.
"""

import datetime

from django.conf import settings
from django.db import transaction

from ledger import services
from ledger.models import Account, Invoice, Party
from ledger.services import LedgerError


class WorldError(LedgerError):
    code = "invalid_world"


DEMO_WORLD = {
    "merchants": [
        {
            "ref": "demo",
            "name": "Example Goods Co",
            "api_key": "sk_sandbox_demo",
            "available": 250_000,
            "accounts": [{"label": "reserve"}],
            "payees": [
                {"ref": "acme", "name": "Acme Supplies (synthetic)"},
                {"ref": "lumen", "name": "Lumen Print (synthetic)"},
            ],
            "invoices": [
                {
                    "ref": "inv-1001",
                    "number": "INV-1001",
                    "payee": "acme",
                    "amount": 42_000,
                    "due_date": "2026-12-01",
                },
                {
                    "ref": "inv-1002",
                    "number": "INV-1002",
                    "payee": "lumen",
                    "amount": 9_950,
                    "due_date": "2026-12-01",
                },
            ],
            "customers": [
                {
                    "ref": f"customer-{i}",
                    "name": f"Customer {i:03d}",
                    "charges": [{"amount": amount, "order_ref": f"ORD-{i:04d}"}],
                }
                for i, amount in enumerate((4_500, 12_000, 2_999), start=1)
            ],
            "sellers": [{"ref": "seller-1", "name": "Seller One (synthetic)", "available": 18_000}],
        }
    ]
}


def _fields(obj: object, where: str, required: set[str], optional: set[str]) -> dict:
    if not isinstance(obj, dict):
        raise WorldError(f"{where} must be an object")
    if missing := sorted(required - set(obj)):
        raise WorldError(f"{where} is missing {', '.join(missing)}")
    if unknown := sorted(set(obj) - required - optional):
        raise WorldError(f"{where} has unknown fields: {', '.join(unknown)}")
    return obj


def _str(value: object, where: str, limit: int = 200) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= limit:
        raise WorldError(f"{where} must be a string of 1 to {limit} characters")
    return value


def _cents(value: object, where: str, allow_zero: bool = True) -> int:
    low = 0 if allow_zero else 1
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not low <= value <= services.MAX_AMOUNT
    ):
        raise WorldError(f"{where} must be an integer number of cents from {low}")
    return value


def _list(value: object, where: str) -> list:
    if not isinstance(value, list):
        raise WorldError(f"{where} must be a list")
    return value


class _Refs(dict):
    def add(self, ref: object, where: str, public_id: str) -> None:
        ref = _str(ref, f"{where}.ref", 64)
        if ref in self or "." in ref:
            raise WorldError(f"{where}.ref {ref!r} is used twice or contains a dot")
        self[ref] = public_id

    def accounts(self, ref: str, party: Party) -> None:
        for account in party.accounts.all():
            name = account.kind if account.label == "main" else account.label
            self[f"{ref}.{name}"] = account.public_id


def _merchant(spec: object, n: int, refs: _Refs) -> None:
    where = f"merchants[{n}]"
    spec = _fields(
        spec,
        where,
        {"ref", "name", "api_key"},
        {"available", "accounts", "payees", "invoices", "customers", "sellers"},
    )
    key = _str(spec["api_key"], f"{where}.api_key", 64)
    if not key.startswith("sk_"):
        raise WorldError(f"{where}.api_key must start with sk_")
    if key == settings.CONTROL_TOKEN or Party.objects.filter(api_key=key).exists():
        raise WorldError(f"{where}.api_key is already in use")
    m = services.create_party(Party.Kind.MERCHANT, _str(spec["name"], f"{where}.name"), api_key=key)
    deposits = [
        (services.account_of(m, Account.Kind.AVAILABLE), spec.get("available", 0), "opening")
    ]
    labels: set[str] = set()
    for i, extra in enumerate(_list(spec.get("accounts", []), f"{where}.accounts")):
        w = f"{where}.accounts[{i}]"
        extra = _fields(extra, w, {"label"}, {"balance"})
        label = _str(extra["label"], f"{w}.label", 40)
        if label in ("main", *Account.Kind.values):
            raise WorldError(f"{w}.label {label!r} is reserved")
        if label in labels:
            raise WorldError(f"{w}.label {label!r} is used twice")
        labels.add(label)
        deposits.append((services.open_account(m, label), extra.get("balance", 0), "opening"))
    for account, amount, memo in deposits:
        if _cents(amount, f"{where} balance") > 0:
            services.deposit(account, amount, memo=memo)
    refs.add(spec["ref"], where, m.public_id)

    payees = {}
    for i, p in enumerate(_list(spec.get("payees", []), f"{where}.payees")):
        w = f"{where}.payees[{i}]"
        p = _fields(p, w, {"ref", "name"}, set())
        payee = services.create_party(Party.Kind.PAYEE, _str(p["name"], f"{w}.name"), merchant=m)
        refs.add(p["ref"], w, payee.public_id)
        refs.accounts(p["ref"], payee)
        payees[p["ref"]] = payee

    for i, inv in enumerate(_list(spec.get("invoices", []), f"{where}.invoices")):
        w = f"{where}.invoices[{i}]"
        inv = _fields(inv, w, {"number", "payee", "amount"}, {"ref", "due_date", "status"})
        if not isinstance(inv["payee"], str) or inv["payee"] not in payees:
            raise WorldError(f"{w}.payee {inv['payee']!r} is not a payee of this merchant")
        due = inv.get("due_date")
        if due is not None:
            try:
                due = datetime.date.fromisoformat(_str(due, f"{w}.due_date", 10))
            except ValueError as exc:
                raise WorldError(f"{w}.due_date must be YYYY-MM-DD") from exc
        status = inv.get("status", Invoice.Status.OPEN)
        if status not in Invoice.Status.values:
            raise WorldError(f"{w}.status must be one of {', '.join(Invoice.Status.values)}")
        number = _str(inv["number"], f"{w}.number", 40)
        if Invoice.objects.filter(merchant=m, number=number).exists():
            raise WorldError(f"{w}.number {number!r} is used twice")
        invoice = Invoice.objects.create(
            merchant=m,
            payee=payees[inv["payee"]],
            number=number,
            amount=_cents(inv["amount"], f"{w}.amount", allow_zero=False),
            due_date=due,
            status=status,
        )
        if "ref" in inv:
            refs.add(inv["ref"], w, invoice.public_id)

    for i, c in enumerate(_list(spec.get("customers", []), f"{where}.customers")):
        w = f"{where}.customers[{i}]"
        c = _fields(c, w, {"ref", "name"}, {"charges"})
        customer = services.create_party(
            Party.Kind.CUSTOMER, _str(c["name"], f"{w}.name"), merchant=m
        )
        refs.add(c["ref"], w, customer.public_id)
        refs.accounts(c["ref"], customer)
        for j, ch in enumerate(_list(c.get("charges", []), f"{w}.charges")):
            wc = f"{w}.charges[{j}]"
            ch = _fields(ch, wc, {"amount"}, {"ref", "order_ref", "refunded"})
            order_ref = ch.get("order_ref", "")
            if not isinstance(order_ref, str) or len(order_ref) > 40:
                raise WorldError(f"{wc}.order_ref must be a string of at most 40 characters")
            charge = services.record_charge(
                m, customer, _cents(ch["amount"], f"{wc}.amount", allow_zero=False), order_ref
            )
            refunded = _cents(ch.get("refunded", 0), f"{wc}.refunded")
            if refunded > charge.amount:
                raise WorldError(f"{wc}.refunded exceeds the charge")
            if refunded:
                services.refund(charge, refunded)
            if "ref" in ch:
                refs.add(ch["ref"], wc, charge.public_id)

    for i, s in enumerate(_list(spec.get("sellers", []), f"{where}.sellers")):
        w = f"{where}.sellers[{i}]"
        s = _fields(s, w, {"ref", "name"}, {"available"})
        seller = services.create_party(Party.Kind.SELLER, _str(s["name"], f"{w}.name"), merchant=m)
        if _cents(s.get("available", 0), f"{w}.available") > 0:
            services.deposit(
                services.account_of(seller, Account.Kind.AVAILABLE), s["available"], memo="sales"
            )
        refs.add(s["ref"], w, seller.public_id)
        refs.accounts(s["ref"], seller)

    refs.accounts(spec["ref"], m)


@transaction.atomic
def seed(spec: object) -> dict[str, str]:
    """Create a world from its spec; all of it or nothing. Returns ref -> public id."""
    spec = _fields(spec, "world", {"merchants"}, {"name"})
    refs = _Refs()
    for n, merchant in enumerate(_list(spec["merchants"], "merchants")):
        _merchant(merchant, n, refs)
    return dict(refs)
