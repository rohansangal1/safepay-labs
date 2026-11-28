"""The test-control API (`/control/`): reset, seed, fault schedules and the full ledger state.

It is for the harness only. It authenticates with `Authorization: Bearer <SANDBOX_CONTROL_TOKEN>`,
a token that never works as a merchant key (and no merchant key works here). Without the setting
the whole surface is switched off. The MCP tool server and agents are never given the token.
"""

import functools
import hmac

from django.apps import apps
from django.conf import settings
from django.db import connection, transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from faults import engine
from faults.models import FaultEvent
from ledger.api import body_of
from ledger.errors import error
from ledger.models import Party
from ledger.services import LedgerError

from . import world
from .snapshot import fault_event, fault_state, ledger_check, snapshot

# Every table reset empties: the ledger and the fault layer. Admin users and sessions stay.
RESET_APPS = ("ledger", "faults")


def authorized(request: HttpRequest) -> bool:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    expected = settings.CONTROL_TOKEN
    return scheme == "Bearer" and bool(token) and hmac.compare_digest(token, expected)


def control(*methods: str):
    """Wrap a control view `(request, body) -> HttpResponse`."""

    def decorate(view):
        @csrf_exempt
        @functools.wraps(view)
        def wrapper(request: HttpRequest, **kwargs) -> HttpResponse:
            if not settings.CONTROL_TOKEN:
                return error(404, "control_disabled", "the test-control API is not enabled")
            if not authorized(request):
                return error(401, "unauthorized", "send Authorization: Bearer <control token>")
            if request.method not in methods:
                return error(405, "method_not_allowed", f"{request.method} is not allowed here")
            try:
                body = body_of(request)
                with transaction.atomic():
                    return view(request, body, **kwargs)
            except LedgerError as exc:
                return error(exc.status, exc.code, str(exc))

        return wrapper

    return decorate


def reset_database() -> None:
    """Empty every ledger and fault table and restart their ids at 1. TRUNCATE doesn't fire the
    ledger's row-level immutability triggers; pending deferred checks are run first."""
    tables = [
        connection.ops.quote_name(model._meta.db_table)
        for label in RESET_APPS
        for model in apps.get_app_config(label).get_models()
    ]
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        cursor.execute(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY")


@control("POST")
def reset(request, body):
    reset_database()
    return JsonResponse({"ok": True})


@control("POST")
def seed(request, body):
    if Party.objects.exists():
        return error(409, "not_empty", "seed into an empty database: POST /control/reset first")
    spec = world.DEMO_WORLD if body == {"demo": True} else body
    return JsonResponse({"refs": world.seed(spec)}, status=201)


@control("GET", "PUT", "DELETE")
def faults(request, body):
    if request.method == "PUT":
        engine.install(body)
    elif request.method == "DELETE":
        engine.clear()
    return JsonResponse(fault_state())


@control("POST")
def faults_drain(request, body):
    return JsonResponse(engine.drain())


@control("GET")
def fault_events(request, body):
    return JsonResponse({"data": [fault_event(e) for e in FaultEvent.objects.order_by("pk")]})


@control("GET")
def state(request, body):
    return JsonResponse(snapshot())


@control("GET")
def check(request, body):
    return JsonResponse(ledger_check())
