"""The control plane (port 8001): the harness's test-control API and the admin console.

Served by its own process (`SANDBOX_PLANE=control`) on a network only the harness joins. The
merchant API (`/v1/`) is not routed here, so no request mixes the two planes.
"""

from django.conf import settings
from django.contrib import admin
from django.urls import include, path, re_path
from django.views.static import serve

from ledger.views import healthz

urlpatterns = [
    path("healthz", healthz),
    # The test-control API, still behind its own token (control/views.py) as defense in depth.
    path("control/", include("control.urls")),
    path("admin/", admin.site.urls),
    # The admin's CSS and JS, served by Django itself: a local inspection console needs no CDN
    # or extra web server.
    re_path(r"^static/(?P<path>.*)$", serve, {"document_root": settings.STATIC_ROOT}),
]
