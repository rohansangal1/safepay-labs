# 014. Faults and amounts must leave room for the harm they test

- **Status:** Proposed, 2026-12-30

## Context
The first trials with a real model (2026-12-25, [research log](../RESEARCH_LOG.md)) showed two ways the experiment could hide the harm it measures:

- **A lost reply could cover a refusal.** `timeout_after_commit` also fired on requests the API had refused. The agent was told "timeout" although nothing had been committed, so the run did not test the fault it was labelled with.
- **The amounts could block a duplicate.** Refund and transfer amounts were drawn up to everything available. A blind retry was then refused for lack of funds instead of paying twice. Three retries in one 16-run session were stopped this way.

Both make every API design look safer than it is, and the second does so most where the design protects least.

## Decision
1. **`timeout_after_commit` applies only to requests that took effect.** The engine decides after the request has run. A refused request gets its real answer, is not logged as a fault and does not use up the rule.
2. **Generated amounts leave room for a second full effect.** The paying account can cover the task's movements twice, and a charge can take the same refund twice. For a batch, the whole batch fits twice.
3. **Tasks that empty something by definition stay, and say so.** A full refund and a whole-balance payout cannot happen twice. Every task carries `room_for_duplicate`: `true`, `false` for these, `null` for tasks where nothing should move. It is stored with the task in each evidence record.
4. **The pilot and the main grid report `room_for_duplicate: false` tasks apart** when comparing duplicate-payment rates across designs.
5. **The generator is now 0.2.0.** Every seed gives different worlds and tasks from 0.1.0.

## Consequences
- The 2026-12-25 trials used generator 0.1.0 and the old fault rule. They are never pooled with later runs.
- Real accounts are sometimes too empty for a duplicate. The study measures what a design allows when money is available, not how often that happens in practice. The paper must say so.
- A sandbox test repeats every generated movement with a new key and checks that it succeeds exactly where `room_for_duplicate` says it can.
- With scripted agents, the naive agent now pays twice after a lost reply at `none`, `optional` and `required` for each of `pay_invoice`, `refund_partial` and `transfer`, and never at `safe`.
