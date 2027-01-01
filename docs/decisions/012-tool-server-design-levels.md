# 012. What the four tool-server design levels change

- **Status:** Accepted, 2026-12-24

## Context
Study B1 treats the payment API's design as the treatment ([ADR 011](011-agent-operators-django-sandbox-synthetic-data.md) point 9): no idempotency, optional key, required key, and server-side dedupe with a status lookup and an explicit "outcome unknown" error. Building it raised questions the plan leaves open: what an agent sees when a write times out, who enforces a required key, how the server recognizes a repeat, and what "fixed sampling settings" means for models that no longer accept them.

## Decision
1. **A level is three switches:** `key` (absent, optional, required, server), `status_lookup` and `explicit_unknown`. The four study levels are named combinations: `none`, `optional`, `required` and `safe`. Tool names, descriptions and the sandbox are otherwise identical across levels.
2. **The tool server applies the level; the sandbox stays in one mode** (`optional`). One implementation of the ledger serves every column, so a difference between columns can't come from the sandbox.
3. **Below `safe`, a timeout is a bare `504 Gateway Timeout`.** The sandbox's own error says the request may have taken effect. That sentence is part of the treatment, so the server withholds it where the level doesn't include it.
4. **At `safe`, the server derives the key** from the tool and its arguments. An identical repeated call replays the first result. After a definite failure (a 4xx), or once the created payment has failed or been canceled, the next identical call gets a new key.
5. **`get_request_status`** answers `completed`, `failed`, `processing` or `not_received` for a request id. It reads a new merchant endpoint, `GET /v1/requests?idempotency_key=`, that returns the stored response without repeating the request. *Clarified 2026-12-30:* `not_received` means the API has no record of the request yet. It does not promise that a request still on its way will have no effect.
6. **Manifests are pinned by hash.** A changed description is a changed treatment, and a test fails until the new hash is accepted.
7. **The runner never retries a tool call.** Model calls may be retried; the number is recorded.
8. **Model settings are fixed and recorded per model.** This replaces "fixed sampling settings": some current models reject `temperature`, so one setting can't be shared by all. Provider-side fallback models stay off, because a run must be one model.

## Consequences
- `safe` bundles three changes, so B1 alone can't say which one helps. The switches allow an ablation; whether to run it is a pilot decision.
- At `safe`, two deliberately identical payments in one run collapse into one. No generated task asks for that. The write-up must state it as a cost of the design.
- The levels compare tool designs as an agent meets them, not payment providers.
- Calibration with scripted agents (seed 1, `pay_invoice` and `refund_partial`) gives the expected pattern: the naive agent pays twice after a timeout at `none`, `optional` and `required`, and not at `safe`. A required key doesn't help an agent that makes a new one for each attempt. This shows the instrument works; it says nothing about real models.
