"""A standard-library HTTP client for a running sandbox: the merchant plane and the control plane.

`MerchantClient` speaks the solver's client protocol (`request(method, path, body,
idempotency_key) -> Response`), so `synth.solver.Solver` drives a real compose stack exactly as it
drives Django's test client in `lab/sandbox/tests/test_synth.py`. `ControlClient` wraps the
test-control API (reset, seed, fault schedules, drain, snapshot, fault log) on its own base URL,
since the control plane is a separate process and port (8001) from the merchant API (8000).

"Outcome unknown" is mapped the way the solver's retry logic expects. When a POST gets no answer
(a socket timeout, a refused or reset connection, a response cut off) or a 5xx that isn't the
sandbox's JSON error shape (a relay's 502 or 504 page), the request may or may not have taken
effect, so the client returns a `Response` with status 0 (or the relay's status) and error code
`timeout`, the code the fault layer's `timeout_after_commit` uses. The solver then retries with the
same Idempotency-Key, which replays the committed result instead of repeating it. GETs are safe to
repeat, so the client retries them itself a few times before reporting the same `timeout`.

Scope gate (docs/SAFETY.md): only `http://` URLs whose host is loopback or one of the compose
service names are accepted, and environment proxy settings are ignored, so a request can never
leave the machine or the stack's own networks.

Standard library only (`urllib`), like the rest of `synth`.
"""

import ipaddress
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.client import HTTPException

from .solver import Response

# Compose service names the harness may reach from inside the stack (lab/docker/compose.yml).
COMPOSE_HOSTS = frozenset({"sandbox", "control"})
DEFAULT_TIMEOUT = 10.0
GET_ATTEMPTS = 3
UNKNOWN = "timeout"  # the error code the solver retries with the same key


class ScopeError(ValueError):
    """A base URL outside the local scope (not loopback, not a compose service)."""


class ControlError(RuntimeError):
    """The control plane refused a request or could not be reached."""

    def __init__(self, method: str, path: str, response: Response):
        self.response = response
        super().__init__(f"control {method} {path}: {response.status} {response.code}")


def check_scope(base_url: str) -> str:
    """Return the base URL without a trailing slash, or raise ScopeError."""
    parts = urllib.parse.urlsplit(base_url)
    if parts.scheme != "http":
        raise ScopeError(f"{base_url!r}: only http:// URLs to a local sandbox are allowed")
    host = parts.hostname or ""
    if parts.query or parts.fragment or parts.username or parts.password:
        raise ScopeError(f"{base_url!r}: no query, fragment or credentials in the base URL")
    if host == "localhost" or host in COMPOSE_HOSTS:
        return base_url.rstrip("/")
    try:
        if ipaddress.ip_address(host).is_loopback:
            return base_url.rstrip("/")
    except ValueError:
        pass
    raise ScopeError(
        f"{base_url!r}: host {host!r} is not loopback or a compose service "
        f"({', '.join(sorted(COMPOSE_HOSTS))}); synth only talks to a local sandbox"
    )


def unknown(detail: str, status: int = 0) -> Response:
    """A response whose outcome is unknown: the request may or may not have taken effect."""
    return Response(
        status,
        {"error": {"type": "transport_error", "code": UNKNOWN, "message": detail}},
    )


@dataclass
class Transport:
    """JSON over HTTP to one base URL, with a bearer token. No proxies, no redirects."""

    base_url: str
    token: str
    timeout: float = DEFAULT_TIMEOUT
    get_attempts: int = GET_ATTEMPTS
    sent: list[tuple[str, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.base_url = check_scope(self.base_url)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def build(
        self, method: str, path: str, body: dict | None = None, idempotency_key: str | None = None
    ) -> urllib.request.Request:
        if not path.startswith("/"):
            raise ValueError(f"path must start with '/': {path!r}")
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        data = None
        if method != "GET":
            data = json.dumps(body if body is not None else {}).encode()
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method
        )

    def _once(self, request: urllib.request.Request) -> Response:
        try:
            with self._opener.open(request, timeout=self.timeout) as r:
                return _response(r.status, r.read())
        except urllib.error.HTTPError as exc:
            # The status line arrived but the body may not: reading it can fail like any read.
            with exc:
                try:
                    raw = exc.read()
                except (HTTPException, OSError) as read_exc:
                    return unknown(f"{exc.code} response cut off: {read_exc!r}", exc.code)
            return _response(exc.code, raw)
        except TimeoutError as exc:
            return unknown(f"no response within {self.timeout}s ({exc})")
        except urllib.error.URLError as exc:
            return unknown(f"connection failed: {exc.reason}")
        except (ConnectionError, HTTPException, OSError) as exc:
            return unknown(f"connection lost: {exc!r}")

    def request(
        self, method: str, path: str, body: dict | None = None, idempotency_key: str | None = None
    ) -> Response:
        request = self.build(method, path, body, idempotency_key)
        attempts = self.get_attempts if method == "GET" else 1
        for _ in range(max(1, attempts)):
            self.sent.append((method, path))
            response = self._once(request)
            if response.code != UNKNOWN or response.status not in (0, 502, 503, 504):
                return response
        return response


def _response(status: int, raw: bytes) -> Response:
    """Decode a response. A 5xx that isn't the sandbox's JSON error shape (`{"error": {"code":
    ...}}`) came from something in front of the sandbox (a relay, a crashed worker), whether or
    not its body is JSON: its outcome is unknown."""
    body: object = None
    if raw:
        try:
            body = json.loads(raw)
        except ValueError:
            if status >= 500:
                return unknown(f"non-JSON {status} response", status)
            body = raw.decode("utf-8", "replace")
    elif status >= 500:
        return unknown(f"empty {status} response", status)
    if status >= 500 and not _sandbox_error(body):
        return unknown(f"{status} response not from the sandbox", status)
    return Response(status, body)


def _sandbox_error(body: object) -> bool:
    error = body.get("error") if isinstance(body, dict) else None
    return isinstance(error, dict) and isinstance(error.get("code"), str)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: the sandbox API doesn't send them, and following one could leave
    the scope the base URL was checked against."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class MerchantClient:
    """The solver's client protocol over HTTP, as one merchant, on the merchant plane."""

    def __init__(self, base_url: str, api_key: str, timeout: float = DEFAULT_TIMEOUT):
        self.transport = Transport(base_url, api_key, timeout)

    def request(
        self, method: str, path: str, body: dict | None = None, idempotency_key: str | None = None
    ) -> Response:
        return self.transport.request(method, path, body, idempotency_key)


class ControlClient:
    """The test-control API (`/control/`) on the control plane. Every call raises ControlError
    unless the sandbox answers with the expected status."""

    def __init__(self, base_url: str, token: str, timeout: float = DEFAULT_TIMEOUT):
        self.transport = Transport(base_url, token, timeout)

    def _call(self, method: str, path: str, body: dict | None = None, ok: int = 200) -> object:
        full = f"/control/{path}" if path else "/control/"
        if method == "GET":
            response = self.transport.request("GET", full)
        else:
            # Control writes are never retried: reset and seed are not idempotent by key.
            response = self.transport.request(method, full, body)
        if response.status != ok:
            raise ControlError(method, full, response)
        return response.body

    def healthz(self) -> bool:
        return self.transport.request("GET", "/healthz").status == 200

    def reset(self) -> None:
        self._call("POST", "reset")

    def seed(self, world: dict) -> dict[str, str]:
        return self._call("POST", "seed", world, ok=201)["refs"]

    def install_faults(self, schedule: dict) -> dict:
        return self._call("PUT", "faults", schedule)

    def clear_faults(self) -> dict:
        return self._call("DELETE", "faults")

    def drain(self) -> dict:
        return self._call("POST", "faults/drain")

    def fault_events(self) -> list[dict]:
        return self._call("GET", "faults/events")["data"]

    def snapshot(self) -> dict:
        return self._call("GET", "snapshot")
