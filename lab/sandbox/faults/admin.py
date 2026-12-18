"""Fault state in the read-only inspection console."""

from django.contrib import admin

from ledger.admin import ReadOnlyAdmin

from .models import FaultEvent, FaultMask, FaultPending, FaultSchedule


@admin.register(FaultSchedule)
class FaultScheduleAdmin(ReadOnlyAdmin):
    list_display = ("pk", "__str__", "requests_seen", "installed_at")


@admin.register(FaultEvent)
class FaultEventAdmin(ReadOnlyAdmin):
    list_display = (
        "public_id",
        "phase",
        "kind",
        "rule_id",
        "request_seq",
        "method",
        "path",
        "underlying_status",
        "response_status",
        "created_at",
    )
    list_filter = ("kind", "phase")


@admin.register(FaultMask)
class FaultMaskAdmin(ReadOnlyAdmin):
    list_display = ("object_id", "merchant", "reads_left", "expires_at", "event")


@admin.register(FaultPending)
class FaultPendingAdmin(ReadOnlyAdmin):
    list_display = ("intent", "merchant", "resolution", "requests_left", "event")
