"""The merchant plane (port 8000): the merchant API and nothing else.

The test-control API and the admin console are on the control plane (`sandbox/control_urls.py`,
port 8001), so `/control/` and `/admin/` are 404 here, whatever token is sent.
"""

from django.urls import include, path

from ledger.views import healthz

urlpatterns = [
    path("healthz", healthz),
    path("v1/", include("ledger.urls")),
]
