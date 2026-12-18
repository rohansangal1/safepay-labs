"""The two planes: the merchant URLconf (port 8000) never routes the control plane, and the
control URLconf (port 8001) never routes the merchant API. Token auth stays as a second layer."""

import os
import subprocess
import sys

import pytest
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model

from ledger.models import Party

from .conftest import (
    CONTROL_TOKEN,
    CONTROL_URLCONF,
    MERCHANT_KEY,
    MERCHANT_URLCONF,
    Api,
    Control,
    PlaneClient,
)
from .test_control import ENDPOINTS

MERCHANT_GETS = ["accounts", "payees", "invoices", "payment_intents", "charges", "refunds"]


class ControlOnMerchantPlane(Control):
    """The harness's client, pointed at the merchant port by mistake (or by a tool server)."""

    urlconf = MERCHANT_URLCONF


class ApiOnControlPlane(Api):
    urlconf = CONTROL_URLCONF


@pytest.mark.parametrize("method,path", ENDPOINTS)
def test_merchant_plane_has_no_control_routes(world, control, method, path):
    # A valid control token changes nothing: the path doesn't exist on this plane.
    for token in (CONTROL_TOKEN, MERCHANT_KEY, None):
        response = ControlOnMerchantPlane(token).send(method, path, {})
        assert response.status_code == 404, (token, response.content)
    assert Party.objects.exists()  # nothing was reset


def test_merchant_plane_has_no_control_root_or_admin(world, control):
    client = PlaneClient(MERCHANT_URLCONF)
    auth = {"HTTP_AUTHORIZATION": f"Bearer {CONTROL_TOKEN}"}
    for path in ("/control/", "/control", "/admin/", "/admin/login/", "/static/admin/css/base.css"):
        assert client.get(path, **auth).status_code == 404, path


def test_control_plane_has_no_merchant_routes(world, control):
    for path in MERCHANT_GETS:
        response = ApiOnControlPlane().get(path)
        assert response.status_code == 404, path
    response = ApiOnControlPlane().post("refunds", {"charge": world.charge.public_id})
    assert response.status_code == 404
    world.charge.refresh_from_db()
    assert not world.charge.refunds.exists()


def test_each_plane_serves_its_own_routes(world, control):
    assert Api().get("accounts").status_code == 200
    assert control.get("ledger_check").status_code == 200
    for urlconf in (MERCHANT_URLCONF, CONTROL_URLCONF):
        assert PlaneClient(urlconf).get("/healthz").json() == {"ok": True}


def test_admin_is_on_the_control_plane(db):
    get_user_model().objects.create_superuser("admin", password="pw-test")
    client = PlaneClient(CONTROL_URLCONF)
    assert client.get("/admin/login/").status_code == 200
    assert client.login(username="admin", password="pw-test")
    assert client.get("/admin/").status_code == 200


def test_default_plane_is_merchant():
    assert django_settings.ROOT_URLCONF == MERCHANT_URLCONF
    assert django_settings.PLANE_URLCONFS == {
        "merchant": MERCHANT_URLCONF,
        "control": CONTROL_URLCONF,
    }


def _settings_with(plane: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "SANDBOX_PLANE": plane}
    code = "from sandbox import settings; print(settings.ROOT_URLCONF)"
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=django_settings.BASE_DIR,
        env=env,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("plane", ["merchant", "control"])
def test_plane_switch_picks_the_urlconf(plane):
    result = _settings_with(plane)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == django_settings.PLANE_URLCONFS[plane]


def test_unknown_plane_is_refused():
    result = _settings_with("both")
    assert result.returncode != 0
    assert "SANDBOX_PLANE must be merchant or control" in result.stderr
