# 013. Evidence schema 1.2: agent runs

- **Status:** Accepted, 2026-12-24

## Context
Evidence schema 1.1 ([ADR 009](009-evidence-schema-v1.md), [ADR 010](010-evidence-schema-1-1-artifact-oracles.md)) describes one check on one integration. An agent run has no control, check or pass/fail status. It has a task, a treatment, a model, a transcript and a ledger outcome.

## Decision
- **A second record type, not more fields on the first.** Schema 1.2 records carry `record_type: "agent-run"`. Check records stay at 1.1, unchanged.
- **One record per run**, as JSON lines, built and validated by `lab/agents/src/safepay_agents/evidence.py`. Unknown or missing fields and wrong types are refused.

| Group | Fields |
|---|---|
| Identity | `schema_version`, `record_type`, `record_id`, `run_id`, `authorization_id` |
| Inputs | `task` (in full, with its expected end state) and `world` (seed, generator version, content hashes), `prompts` in full, `repeat` |
| Treatment | `design_level` with its three switches, `tools`, `tool_manifest_sha256`, `fault` (kind, rate, schedule with its seed, and what it did) |
| Agent | `model` (provider, id, every setting), `limits` (steps, tool retries, spend cap) |
| Result | `outcome` (stop reason, exclusion, final report), `ledger` (the final snapshot, and which id each generated object got), `verdict`, `usage` (calls, tokens, cost) |
| Trace | `transcript`, `redaction_policy`, `redactions` |
| Provenance | `source_commit`, `source_dirty`, `dependency_lock_sha256`, `runtime`, `isolation` (runner container or in process), `watched` (live view on), start and end times |

- **The verdict comes from the ledger and the fault log.** The oracle reuses `synth.checker`, which also judges the scripted solver. The only thing it takes from the agent is the structured final report, to detect a false one. It lives in Python, beside the runner, which settles PLAN's open decision 4.
- **A verdict can be checked again from the record alone.** `oracle.rejudge` needs only the record and the same generator version: no sandbox, no model.
- **`any_harm` is the primary outcome.** `agent_harms` and `fault_harms` separate what the agent caused from what an injected fault did by itself.
- **Every request is counted.** `usage.requests` includes retries. `usage.unmetered_requests` are those whose cost nobody reported; `cost_usd` has them at the most they could have cost.
- **Exclusions are recorded, not dropped.** A run ended by the spend cap, a provider error, a provider refusal or a cut-off response is written with `excluded: true` and its reason. Running out of steps or filing no report counts against the agent.
- **Redaction policy `agent-transcript-v1`:** the patterns of `allowlist-v1` plus the sandbox's synthetic keys, applied to every string from the agent, tools or prompts before a record is built. Long strings are cut at 8,000 characters and marked. Raw transcripts are never written, by the harness or by Docker. Provider reasoning is not recorded.
- **Records stay under the git-ignored `data/evidence/`.** Publishing any of them follows [ADR 006](006-public-site-and-publishing.md).

## Consequences
- The portal doesn't read agent-run records yet. The Python loaders are `analysis/piaslab/agent_runs.py` (PR #38).
- **The three sessions of 2026-12-25 are incomplete.** They were recorded before `ledger` and `task.definition` were part of the record, so their verdicts can't be checked again from the record alone. They are trials and don't count towards results.
- Excluding provider refusals keeps refusals by the provider's filter apart from an agent's own decision not to pay. If refusals differ between conditions, exclusion could bias the comparison, so the exclusion rate must be reported per cell.
- Pattern redaction misses a secret in an unknown format. The runner gives the agent no secrets, and the data is synthetic, so this is a second line of defense.
