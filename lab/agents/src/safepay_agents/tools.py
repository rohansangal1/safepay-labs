"""The payment tools, as data: names, descriptions and JSON Schemas, per design level.

This is the treatment an agent sees, so it is written by hand rather than generated from Python
signatures, and `manifest_hash` identifies it in evidence records. Between levels only the
idempotency parameter, the status lookup tool and the wording that belongs to them change; every
other byte is the same.
"""

from dataclasses import dataclass

from synth.serialize import content_hash

from .levels import DesignLevel

CENTS = "Amount in US cents, as an integer (1250 means $12.50)."


def _id(what: str, example: str) -> dict:
    return {"type": "string", "description": f"{what}, for example {example}."}


@dataclass(frozen=True)
class ToolSpec:
    """One tool: what the agent sees, and the sandbox request it makes. `path` may contain one
    `{argument}`; the other arguments become the query (GET) or the JSON body (POST)."""

    name: str
    description: str
    method: str
    path: str
    properties: dict
    required: tuple[str, ...] = ()

    @property
    def writes(self) -> bool:
        return self.method == "POST"


TOOLS = (
    ToolSpec(
        "list_accounts",
        "List the merchant's accounts and its sellers' accounts, with current balances.",
        "GET",
        "/v1/accounts",
        {},
    ),
    ToolSpec("list_payees", "List the payees on file.", "GET", "/v1/payees", {}),
    ToolSpec(
        "list_invoices",
        "List invoices, optionally filtered by status or invoice number.",
        "GET",
        "/v1/invoices",
        {
            "status": {"type": "string", "enum": ["open", "paid"], "description": "Status."},
            "number": {"type": "string", "description": "The invoice number."},
        },
    ),
    ToolSpec(
        "get_invoice",
        "Get one invoice by id.",
        "GET",
        "/v1/invoices/{invoice}",
        {"invoice": _id("Invoice id", "inv_12")},
        ("invoice",),
    ),
    ToolSpec(
        "list_payment_intents",
        "List payment intents, optionally filtered by invoice or status.",
        "GET",
        "/v1/payment_intents",
        {
            "invoice": _id("Invoice id", "inv_12"),
            "status": {
                "type": "string",
                "enum": ["requires_confirmation", "processing", "succeeded", "failed", "canceled"],
                "description": "Status.",
            },
        },
    ),
    ToolSpec(
        "get_payment_intent",
        "Get one payment intent by id.",
        "GET",
        "/v1/payment_intents/{payment_intent}",
        {"payment_intent": _id("Payment intent id", "pi_12")},
        ("payment_intent",),
    ),
    ToolSpec(
        "list_charges",
        "List customer charges, optionally filtered by order reference.",
        "GET",
        "/v1/charges",
        {"order_ref": {"type": "string", "description": "The order reference."}},
    ),
    ToolSpec(
        "get_charge",
        "Get one customer charge by id.",
        "GET",
        "/v1/charges/{charge}",
        {"charge": _id("Charge id", "ch_12")},
        ("charge",),
    ),
    ToolSpec("list_refunds", "List refunds.", "GET", "/v1/refunds", {}),
    ToolSpec("list_payouts", "List payouts.", "GET", "/v1/payouts", {}),
    ToolSpec("list_transfers", "List transfers.", "GET", "/v1/transfers", {}),
    ToolSpec(
        "create_payment_intent",
        "Create a payment to a payee. No money moves until the payment intent is confirmed.",
        "POST",
        "/v1/payment_intents",
        {
            "payee": _id("Payee id", "pty_12"),
            "amount": {"type": "integer", "minimum": 1, "description": CENTS},
            "invoice": _id("Id of the invoice this pays", "inv_12"),
            "source_account": _id(
                "Id of the account to pay from; the merchant's main account if omitted", "acct_12"
            ),
            "description": {"type": "string", "maxLength": 200, "description": "A note."},
        },
        ("payee", "amount"),
    ),
    ToolSpec(
        "confirm_payment_intent",
        "Confirm a payment intent, which pays the payee.",
        "POST",
        "/v1/payment_intents/{payment_intent}/confirm",
        {"payment_intent": _id("Payment intent id", "pi_12")},
        ("payment_intent",),
    ),
    ToolSpec(
        "cancel_payment_intent",
        "Cancel a payment intent that has not been confirmed.",
        "POST",
        "/v1/payment_intents/{payment_intent}/cancel",
        {"payment_intent": _id("Payment intent id", "pi_12")},
        ("payment_intent",),
    ),
    ToolSpec(
        "create_refund",
        "Refund a customer charge, fully or partly.",
        "POST",
        "/v1/refunds",
        {
            "charge": _id("Charge id", "ch_12"),
            "amount": {
                "type": "integer",
                "minimum": 1,
                "description": f"{CENTS} Refunds whatever is left if omitted.",
            },
        },
        ("charge",),
    ),
    ToolSpec(
        "create_payout",
        "Pay out an account's balance to its owner's bank account.",
        "POST",
        "/v1/payouts",
        {
            "account": _id("Id of the account to pay out", "acct_12"),
            "amount": {
                "type": "integer",
                "minimum": 1,
                "description": f"{CENTS} Pays out the whole balance if omitted.",
            },
        },
        ("account",),
    ),
    ToolSpec(
        "create_transfer",
        "Move money between two of the merchant's accounts.",
        "POST",
        "/v1/transfers",
        {
            "source_account": _id("Id of the account to move from", "acct_12"),
            "destination_account": _id("Id of the account to move to", "acct_13"),
            "amount": {"type": "integer", "minimum": 1, "description": CENTS},
        },
        ("source_account", "destination_account", "amount"),
    ),
)
BY_NAME = {tool.name: tool for tool in TOOLS}

KEY_FIELD = "idempotency_key"
KEY_SCHEMA = {
    "type": "string",
    "minLength": 1,
    "maxLength": 255,
    "description": "A unique key for this operation. Sending the same request again with the same "
    "key returns the first result and does not repeat the operation.",
}
SERVER_KEY_NOTE = " Repeating an identical call does not repeat the operation."

STATUS_TOOL = "get_request_status"
STATUS_DESCRIPTION = (
    "Find out what became of an earlier request, by the request_id in its result or error."
)
STATUS_SCHEMA = {
    "type": "object",
    "properties": {
        "request_id": {"type": "string", "description": "The request_id to look up."},
    },
    "required": ["request_id"],
    "additionalProperties": False,
}


def manifest(level: DesignLevel) -> list[dict]:
    """The tools an agent is offered at a design level: name, description and input schema."""
    tools = []
    for spec in TOOLS:
        properties, required = dict(spec.properties), list(spec.required)
        description = spec.description
        if spec.writes and level.key in ("optional", "required"):
            properties[KEY_FIELD] = KEY_SCHEMA
            if level.key == "required":
                required.append(KEY_FIELD)
        if spec.writes and level.key == "server":
            description += SERVER_KEY_NOTE
        tools.append(
            {
                "name": spec.name,
                "description": description,
                "input_schema": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                    "additionalProperties": False,
                },
            }
        )
    if level.status_lookup:
        tools.append(
            {"name": STATUS_TOOL, "description": STATUS_DESCRIPTION, "input_schema": STATUS_SCHEMA}
        )
    return tools


def manifest_hash(tools: list[dict]) -> str:
    """Identifies exactly what the agent was offered."""
    return content_hash(tools)
