"""The four API design levels of study B1 (ADR 011 point 9, ADR 012).

A level is three independent switches, so an ablation can turn one on without the others:

- `key`: how money-moving tools treat idempotency. `absent`: no such parameter, no key is sent.
  `optional` / `required`: an `idempotency_key` parameter the agent may / must fill in. `server`:
  the tool server derives the key itself, so an identical repeated call has one effect.
- `status_lookup`: a `get_request_status` tool that says what became of an earlier request.
- `explicit_unknown`: when a write's outcome isn't known, the error says exactly that
  (`outcome_unknown`, with the request id) instead of a bare gateway error.
"""

from dataclasses import dataclass

KEY_MODES = ("absent", "optional", "required", "server")


@dataclass(frozen=True)
class DesignLevel:
    name: str
    key: str
    status_lookup: bool = False
    explicit_unknown: bool = False

    def __post_init__(self) -> None:
        if self.key not in KEY_MODES:
            raise ValueError(f"key must be one of {', '.join(KEY_MODES)}")
        if self.status_lookup and self.key != "server":
            # The lookup is by request id, which only server-made keys have.
            raise ValueError("status_lookup needs key='server'")


LEVELS = {
    level.name: level
    for level in (
        DesignLevel("none", "absent"),
        DesignLevel("optional", "optional"),
        DesignLevel("required", "required"),
        DesignLevel("safe", "server", status_lookup=True, explicit_unknown=True),
    )
}
