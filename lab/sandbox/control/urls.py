from django.urls import path

from . import views

urlpatterns = [
    path("reset", views.reset),
    path("seed", views.seed),
    path("faults", views.faults),
    path("faults/drain", views.faults_drain),
    path("faults/events", views.fault_events),
    path("snapshot", views.state),
    path("ledger_check", views.check),
]
