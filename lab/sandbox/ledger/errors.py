"""The sandbox's one error shape, `{"error": {"type", "code", "message"}}`, shared by the API, the
fault layer and the test-control API."""

from django.http import JsonResponse


def error(status: int, code: str, message: str, **extra) -> JsonResponse:
    kind = "api_error" if status >= 500 else "invalid_request_error"
    if status == 402:
        kind = "payment_error"
    if status == 401:
        kind = "authentication_error"
    if code.startswith("idempotency"):
        kind = "idempotency_error"
    return JsonResponse(
        {"error": {"type": kind, "code": code, "message": message, **extra}}, status=status
    )
