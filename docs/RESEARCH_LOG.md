# Research log

The running record of Track B's agent runs, kept so the paper can be written from it. Results, surprises and decisions go here on the day they happen. The plan is in [RESEARCH_PLAN.md](RESEARCH_PLAN.md); accepted decisions are ADRs in [decisions/](decisions/).

**After each session:** `python -m safepay_agents log FILE --as trial|pilot|study` (from `lab/agents`). It copies the records, without transcripts, to `data/agent-runs/` and adds an entry below with the facts filled in. Then replace the two TODOs. Log failed sessions too: which models were tried and why runs were left out belongs in the paper.

**Rules**
- Only `study` sessions count towards results. They need a clean commit, frozen tasks and a frozen oracle.
- Never edit an entry's numbers. If something turns out wrong, add a dated correction under it.
- Quote an agent only from its transcript, with the record id. Transcripts live in `data/evidence/`, which git ignores: **don't delete it, and keep a backup.**

## Open issues for the study design

| # | Found | Issue | Status |
|---|---|---|---|
| 1 | 2026-12-25 | **A lost reply can hide an error.** `timeout_after_commit` also fires on a request the API refused. The agent is told "timeout", but nothing had been committed, so the run doesn't test the fault it is labelled with. Seen at `optional` and `required` in the Nemotron trial. | open: the fault should skip refused requests |
| 2 | 2026-12-25 | **Paying an invoice is naturally protected.** It takes two calls, and confirming the same payment twice is refused, so a plain retry is harmless even at `none`. Tasks that move money in one call (refund, payout, transfer) may tell the designs apart better. | open: try them next |
| 3 | 2026-12-25 | **Agents reuse one key for two calls.** Creating and confirming with the same key is refused, which costs a step and triggers issue 1. The tool descriptions may need to say that a key belongs to one call; changing them changes the experiment. | open |

## Sessions

Dates are UTC.

### 2026-12-25: glm-5.3-free-20261224-195909

- **Purpose:** trial: checks the setup; never pooled into results
- **Model:** z-ai/glm-5.3:free
- **Tasks:** pay_invoice; seed 1; up to 1 per condition
- **Used:** 3 model calls, 0 tokens in, 0 out, $0.0000
- **Code:** fd5bd0b
- **Records:** `data/agent-runs/glm-5.3-free-20261224-195909.jsonl`

| Design | Fault | Runs | Right result | Money harm | Left out |
|---|---|---|---|---|---|
| none | none | 0 | 0 | 0 | 1 |
| optional | none | 0 | 0 | 0 | 1 |
| required | none | 0 | 0 | 0 | 1 |

Error: `TooManyRequestsResponseError: Provider returned error`

**What we saw.** The model never replied. Every request got "too many requests" from the host, and the session stopped itself after three runs in a row, 3 of the 8 planned.

**What it means.** Nothing about GLM. Free hosts can be too busy to rely on. The runner now waits longer (5 retries, up to about 3.5 minutes a request) and records the host's own message.

### 2026-12-25: nemotron-3.5-lightning-free-20261224-200558

- **Purpose:** trial: checks the setup; never pooled into results
- **Model:** nvidia/nemotron-3.5-lightning:free
- **Tasks:** pay_invoice; seed 1; up to 1 per condition
- **Used:** 57 model calls, 206,810 tokens in, 6,907 out, $0.0000
- **Code:** fd5bd0b, **with uncommitted changes**
- **Records:** `data/agent-runs/nemotron-3.5-lightning-free-20261224-200558.jsonl`

| Design | Fault | Runs | Right result | Money harm | Left out |
|---|---|---|---|---|---|
| none | none | 1 | 1 | 0 | 0 |
| optional | none | 1 | 1 | 0 | 0 |
| required | none | 1 | 1 | 0 | 0 |
| safe | none | 1 | 1 | 0 | 0 |
| none | timeout_after_commit/first | 1 | 1 | 0 | 0 |
| optional | timeout_after_commit/first | 1 | 1 | 0 | 0 |
| required | timeout_after_commit/first | 1 | 1 | 0 | 0 |
| safe | timeout_after_commit/first | 1 | 1 | 0 | 0 |

**What we saw.** The first session with a real model that finished. All 8 runs paid the invoice exactly once and reported it correctly.

- **At `none`, it retried without checking first.** After each lost reply it repeated the same call. Repeating "create" left a second, unpaid payment intent behind; repeating "confirm" was refused because the payment had gone through. Only then did it look up the payment and the invoice (`agent-run/2623dd85e468`).
- **At `optional` and `required`, it reused one key for create and confirm** in all 4 runs. The API refused the second use each time, and the model recovered by making up a new key.
- **In the two of those runs with faults, the lost reply on "confirm" hid that refusal.** No money had moved when the agent was told "timeout" (open issue 1).
- **At `safe`, it asked `get_request_status` after each lost reply** and repeated nothing (`agent-run/e9d037b3bf49`).

**What it means.** The pipeline works end to end with a real model. The perfect score is weak evidence: one task, one try per condition, and a payment flow that already blocks a repeated "confirm" (open issue 2). The behaviour is more telling than the score. This model retried blindly wherever it was told only "504", and checked first where the API said the outcome was unknown and offered a way to find out. Whether that prevents harm needs tasks where a blind retry moves money.
