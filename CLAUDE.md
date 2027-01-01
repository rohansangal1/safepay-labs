# CLAUDE.md — agent knowledge base

Read this first. It orients any Claude Code session (new chat, another machine, or the cloud loop)
so work can continue without re-deriving context. It is committed, so it travels with the repo.
The working plan lives in [docs/PLAN.md](docs/PLAN.md); the roadmap is [site/data/milestones.json](site/data/milestones.json).

## What this project is
The project's name is **SafePay Labs**, in the UI and in the docs. Only machine identifiers keep the old
name: the GitHub repo and Vercel project (`payment-integration-lab`), the npm and Python package names,
and the `pil_session` cookie.

Research on **which payment-system designs prevent money-level harm**, in two tracks:

- **Track B (first): LLM agents operating payment tools.** They use MCP tools on a Django payments
  sandbox with a double-entry ledger. B1 covers tool faults, with the API design as the treatment.
  B2 covers manipulated tool descriptions and defenses, extending Faghih et al., EMNLP 2025.
- **Track A: payment integrations under forged, replayed, reordered and mismatched provider
  events.**

Track A uses (and Track B reuses the harm-oracle approach, evidence format and portal):
- **PIAS** — an evidence-aware assurance score (`packages/core`), with a `[lower, upper]` range,
  coverage, and a critical-control gate. Spec: [docs/METRIC.md](docs/METRIC.md).
- a **harm oracle** that measures money/state outcomes (underpayment, double fulfillment,
  cross-account, lost order, inconsistent refund), kept separate from the score ([ADR 002](docs/decisions/002-harm-oracle.md)).
- an owned **reference checkout** (`lab/`) on `node:sqlite` with a transactional fulfillment outbox,
  plus seeded defects that calibrate the checks.

### Research direction ([ADR 007](docs/decisions/007-rescope-architectures-and-testing-tool.md), accepted 2026-10-03)
The headline question: **which architectures and security layers prevent money-level payment
harm.** Primary subject = owned **architecture variants**, plus open-source shops run locally.
- **Coding agents:** evidence comes mostly from a literature review (`data/library.json`), not from
  running a large agent benchmark; the output is integration guidance for developers and their agents.
- **Isolation:** one sealed, disposable container per subject, driven from outside by the TypeScript
  checks through `SubjectAdapter`. Python is for orchestration, analysis and later ML; the harness is
  not rewritten in Python.
- **Portal:** stores and shows runs. Runs start locally or in CI and send evidence records to it; the
  hosted portal never launches attacks.
- **After the research:** an open-source tool for end-to-end payment testing without real card data.
- **ML:** wanted, undefined; build nothing for it until a concrete use is written down.

### Amended by [ADR 011](docs/decisions/011-agent-operators-django-sandbox-synthetic-data.md) (accepted 2026-11-12): Track B first
- **Agents as operators.** Agents call payment tools at run time. Coding agents stay a literature
  review.
- **Stack for Track B:**
  - `lab/sandbox/`: Django + Postgres sandbox (ledger, intents, refunds, payouts, idempotency, fault
    layer, test-control API, admin);
  - `lab/agents/`: MCP tool server, LangChain/LangGraph runner, agent harm oracle;
  - `lab/synth/`: seeded generator of worlds, tasks with expected ledger end states, fault schedules
    and tool manifests;
  - `lab/docker/`: a fresh compose stack per run.

  These form one uv workspace, with dependencies pinned in `uv.lock`.
- **Ledger rules:** integer minor units, never floats; immutable journal entries that sum to zero;
  cached balances updated in the same transaction under `select_for_update()`; a drift check.
- **Agent harms** (from the ledger vs the expected end state): duplicate payment, wrong amount,
  wrong payee, unauthorized action, lost payment, false report. Never an LLM judge.
- **Order of work:** Track B (B1 pilot by about week 7), then Track A at reduced scope: browser
  harness parked, 1–2 open-source shops.
- **Synthetic data only;** model API keys are the only secrets, with spend caps.

## Safety boundary (hard rule)
Everything runs against **software we own or open-source software we run locally** with our own
sandbox keys. **Never** scan, probe, or test live systems we don't own or hold written
authorization for. Findings in open-source software go through coordinated disclosure. The CLI/
harness will enforce a scope gate (loopback or signed scope file only; refuses live-mode keys).
Full rules: [docs/SAFETY.md](docs/SAFETY.md), [SECURITY.md](SECURITY.md).

## Working agreements (how agents should work here)
- **Branch per change.** Before creating a branch, `git fetch origin` and base it on the
  up-to-date remote (usually `origin/main`) — PRs are merged constantly, so local refs go stale.
- **The human runs all commits, pushes and merges.** An interactive agent proposes the exact
  `git add`/`commit`/`push` steps and a commit message; it does not commit. The cloud loop works on
  its own branch and opens a PR — never pushes to `main`.
- **Document every change, in the same branch.** A change isn't finished until its documentation is.
  Before handing over commit commands, go through this list and say what was updated:
  - **This file:** "Current state" always; layout, commands or rules if they changed.
  - **Roadmap:** `site/data/milestones.json` (status and detail; add a milestone for new work) and
    the status table and open decisions in `docs/PLAN.md`.
  - **Research:** anything learned goes in `docs/RESEARCH_LOG.md` (findings so far, open issues, what
    the paper still needs), failed runs and flaws in our own method included. If it changes the
    questions, methods, harms, exclusions or limits, update `docs/RESEARCH_PLAN.md` too.
  - **Decisions:** an ADR in `docs/decisions/` and its line in the index. A person accepts it.
  - **The README** of the package that changed, and `docs/README.md` for a new document.
  - Write only what was checked. Give a finding its record id and say how strong the evidence is.
    Correct a wrong entry with a dated note; never delete it.
- **Commit messages:** Conventional Commits with a scope tag — `feat(analysis): …`,
  `fix(lab): …`, `feat(ui): …`, `docs(research): …`. Scopes: `ui` (site), `analysis` (Python),
  `lab` (measurement core/harness), `research` (protocol/metric/data), `ci`, `infra`.
- **`packages/` has zero runtime dependencies** (auditable engine/checks/CLI). `lab/` may add
  pinned deps. See [ADR 003](docs/decisions/003-dependencies-and-layout.md).
- **Generated files are committed and must be current:** `data/runs/*.json`, `data/harm/*.json`,
  `site/score.js`, `site/data/*`. Regenerate with `npm run assess && npm run harm && npm run build:site`; `npm run check:generated`
  enforces it.
- **Metric changes are versioned** and need an ADR + a metric-version bump ([CONTRIBUTING.md](CONTRIBUTING.md)).
- **Every new check needs a failing case** on a subject lacking the control, and must pass on the reference.
- **Never commit** real card data, live keys, model API keys, raw HAR files, unredacted traces or
  raw agent transcripts.
- **Agent runs cost money.** Only a human starts paid model runs. The cloud loop and interactive
  agents build and test with a scripted or mock model, never a paid API.
- **Nothing from the portal goes in `public/`.** Research data and results stay under `site/`; the
  landing page shows no roadmap or results at all. Researcher passwords and `DATABASE_URL` never
  enter the repo.

## Layout
- `packages/core` — PIAS engine (TypeScript, zero deps), control catalog, tests.
- `packages/oracle` — harm oracle (zero deps): end-to-end scenarios judged from the provider ledger
  and fulfillment records. Shares only `SubjectAdapter` with the checks; never feeds the score.
- `lab/` — reference checkout, fake provider/signature emulator, assessment harness, seeded defects.
  Track B (ADR 011), one uv workspace rooted at `lab/pyproject.toml` (`lab/uv.lock`):
  `lab/sandbox` — Django + Postgres payments sandbox (double-entry ledger, intents, refunds,
  payouts, idempotency, read-only admin, the per-run fault layer in `faults/` and the harness's
  token-protected test-control API in `control/`, served as a separate control plane on port
  8001; see its README); `lab/docker` — the compose stack (no egress; the control plane on its
  own `control` network that the tool server never joins); `lab/synth` — seeded, versioned generator
  (standard library only) of worlds in the sandbox's seed format and tasks with expected ledger end
  states, `must_not` harm conditions and fault schedules, plus a scripted solver, a checker (the
  seed of the agent harm oracle) and an HTTP client and `synth solve` command for a running stack;
  see its README; `lab/agents` — MCP tool server at four design levels, LangGraph runner,
  one runner container per run behind an egress allowlist (`compose.runner.yml`), a live view
  (`demo`, `run --watch`), a browser for saved runs (`runs`), OpenRouter models by name
  (`--model openrouter:<id>`, free ones included), scripted calibration agents, agent harm oracle (on top of `synth.checker`) and schema 1.2
  evidence records; see its README.
- `scripts/` — `build-site.ts`, the daily library updater (`update-library.ts`, `library.ts`).
- `analysis/` — Python (uv, 3.12): reads `data/runs/` and `data/library.json`; PIAS run loaders,
  cluster bootstrap, and library exploratory analysis. Reads only; never writes into `data/`.
- `public/` — public landing page (static; idea and mission; cream and black theme, Instrument Serif headings over Inter). No results and
  no roadmap. Fonts and icons are vendored (illustrations are canvas line art in `public/scenes.js`) with sources in `public/assets/SOURCES.md`; the
  CSP in `vercel.json` blocks inline styles/scripts and every other origin.
- `site/` — researcher portal (built from `packages/core` + `data/`), in the landing page's theme
  without its motion; the sign-in page (`portal/signin.html`) and admin page (`portal/admin.py`) share
  it and load fonts from the public `/assets/`. **Not public**: served only
  through `api/portal.py` at `/devs/`, after sign-in (form + 90-day session cookie) ([ADR 008](docs/decisions/008-public-landing-and-researcher-portal.md)).
- `portal/` + `api/portal.py` — Python access layer (FastAPI, argon2-cffi, psycopg; root
  `pyproject.toml`/`uv.lock`): the gate, the admin page (`/devs/admin`), the researcher and session store (Neon Postgres) and the
  account CLI. Account changes go through `portal/accounts.py` so page and CLI stay identical.
- `data/` — `runs/` (assessment outputs), `harm/` (harm-oracle outputs), `agent-runs/` (agent sessions kept for the paper, without transcripts), `library.json` (knowledge base), `library-queries.json`. `evidence/` is git-ignored: full agent records and transcripts, on this machine only.
- `docs/` — research plan, **research log** (findings, sessions, open issues, what the paper needs), metric, safety, literature, dataset/tools, `reading/` (paper notes) and `decisions/` (ADRs).

## Commands
```sh
# Node (TypeScript, run directly via type stripping; Node 24, see .nvmrc)
npm ci
npm test                 # engine, lab and script tests
npm run typecheck
npm run assess           # reference checkout → data/runs/lab-reference.json
npm run evidence         # same run with commit and timestamps → data/evidence/*.jsonl (git-ignored)
npm run harm             # harm oracle on the reference checkout → data/harm/lab-reference.json
npm run build:site       # regenerate site/ from source + data
npm run site             # build + serve landing (/) and portal (/devs/) at http://127.0.0.1:4173
npm run researcher -- list   # terminal fallback for portal accounts; admins normally use /devs/admin (docs/PORTAL_ACCESS.md)
npm run test:portal      # ruff + pytest for portal/ and api/
npm run library:update   # daily related-work search (also in CI)
npm run library:abstracts # backfill arXiv abstracts into data/library.json

# Payments sandbox (Docker; lab/sandbox/README.md)
docker compose -f lab/docker/compose.yml up --build -d --wait   # fresh stack, no ports, no egress
docker compose -f lab/docker/compose.yml -f lab/docker/compose.inspect.yml up --build -d --wait
                                                    # + API on 127.0.0.1:8000, control/admin on :8001
docker compose -f lab/docker/compose.yml --profile agent up --build -d --wait   # + MCP tool server
docker compose -f lab/docker/compose.yml --profile test run --rm tests
docker compose -f lab/docker/compose.yml down   # add -f lab/docker/compose.inspect.yml after an inspect run

# Agents (uv; lab/agents/README.md). Scripted agents only: a person starts real models,
# free ones included.
lab/docker/check-runner.sh               # what the runner container can and can't reach
cd lab/agents
uv run python -m safepay_agents demo     # live view of scripted agents in containers
uv run python -m safepay_agents runs     # browse saved runs and their outputs
uv run python -m safepay_agents log FILE --as trial   # keep a session for the paper (docs/RESEARCH_LOG.md)
uv run ruff check && uv run ruff format --check && uv run pytest -q
uv run python -m safepay_agents run --api http://127.0.0.1:8000 --control http://127.0.0.1:8001 \
  --agent scripted:naive --seed 1 --out ../../data/evidence/agents.jsonl   # wipes that sandbox
cd ../..

# Python analysis (uv)
cd analysis
uv sync --locked
uv run ruff check
uv run pytest
uv run python -m piaslab.library_report   # → analysis/reports/library/ (git-ignored)
```

## Current state (update this as work lands)
- **On `main` (Phases 0–1):** TS restructure, CI, reference checkout (sqlite + outbox), daily
  library job with arXiv abstracts, Python analysis env (loaders, cluster bootstrap, library
  analysis), `SubjectAdapter`, evidence schema v1 ([ADR 009](docs/decisions/009-evidence-schema-v1.md)).
- **On `main` (checks):** 30 checks across 11 controls, 17 seeded defects, coverage 95 (PRs #17,
  #18). The reference checkout handles full refunds, reconciles dropped events, writes a log and an
  `audit` table. `SubjectAdapter` has optional `faults`, `artifacts` and `ledger`; evidence schema
  1.1 adds two oracles ([ADR 010](docs/decisions/010-evidence-schema-1-1-artifact-oracles.md)).
  Milestone 7 is done apart from browser integrity (parked with the browser harness).
- **On `main` (PR #19):** harm oracle (`packages/oracle`, 12 scenarios, `npm run harm`). Harm
  results are not in the portal or the Python loaders yet.
- **On `main` (PR #24):** ADR 011 (accepted 2026-11-12) adds Track B and runs it first; PLAN,
  RESEARCH_PLAN (draft 0.4), roadmap (milestones 27–38), SAFETY, LITERATURE and DATA_AND_TOOLS
  follow it.
- **On `main` (PR #25 and earlier):** public landing page (SafePay Labs, mission refresh) and the
  researcher-only portal ([ADR 008](docs/decisions/008-public-landing-and-researcher-portal.md)).
  Before the portal works in production: provision Neon, run `npm run researcher -- init`, and open
  production in Deployment Protection.
- **On `main` (PRs #28–#33, merged through #37):** the Track B sandbox, milestones 27–30 and
  39–41. `lab/sandbox`: Django + Postgres double-entry ledger (deferred journal-completeness
  triggers, locks in primary-key order), the per-run fault layer (timeout after commit, delayed
  visibility, partial success, stale conflict, duplicate delivery; seeded, logged with the
  object ids they created and changed) and the token-protected test-control API, served as a
  separate control plane (`SANDBOX_PLANE`, port 8001, `control` network; the merchant port
  returns 404 for `/control/` and `/admin/`). `lab/synth`: the seeded generator (nine task kinds,
  golden hashes), scripted solver, checker (ADR 011 harms; per-object fault attribution into
  `injected_fault`, `agent_after_fault`, `agent`), the urllib client for both planes and
  `python -m synth solve` with a canonical report. 253 sandbox and 467 synth tests; CI runs them
  against PostgreSQL 17 and builds the compose image with an egress check. Follow-up:
  milestone 42 (object ids for `partial_success` and `stale_conflict`).
- **In flight:** reading notes and reproduction of Faghih et al. (milestone 31, `docs/reading/`);
  Google sign-in for the portal (`feat/portal-google-signin`).
- **Next (Phase 2, Track B):**
  - `feat/agent-tool-server` adds milestones 32–34 (`lab/agents`, ADRs 012 and 013):
    the tool server and its container, runner, agent harm oracle and evidence schema 1.2. It also
    finishes 27: the runner's container, its egress allowlist and the live view. PR #41 contains
    all of it.
  - `feat/agent-run-loaders` adds `piaslab.agent_runs` and `agent_report` (harm rates, pass^k).
  - `feat/openrouter-and-run-browser` (stacked on `feat/agent-tool-server`) adds OpenRouter as a
    provider (free models rationed by request count, paid ones by price), the run browser and the
    research log (43). The first real-model trials ran on 2026-12-25 (UTC): 24 runs finished, 22
    right. The runner does its own retries and counts every request against the caps.
  - `feat/generator-room-for-duplicates` (stacked on it) adds milestone 44 with
    `fix/lost-reply-refused-requests`: [ADR 014](docs/decisions/014-faults-and-amounts-must-show-the-harm.md)
    (proposed), generator 0.2.0 (amounts leave room for a duplicate; tasks carry
    `room_for_duplicate`), RESEARCH_PLAN draft 0.5 and the documentation rule above.
  - **Every real-model session is logged** in `docs/RESEARCH_LOG.md`, failed ones included. It also
    lists the open issues with the study design; read it before changing tasks, tools or faults.
  - then the B1 pilot (35), started by a person. First settle the model list, the spend caps and the
    key wording (`docs/PLAN.md`, open decisions), and back up `data/evidence/`. Then: grouped harm
    tables in `analysis/`, and the Faghih et al. reproduction (31).

  The deferred Phase 1 items (mutation-based defects, metric v1, harm results in the portal and
  loaders) come back with Track A after the B1 results.

## Deployment
On **Vercel** (project `payment-integration-lab`, Node 24): `public/` is the static output, and
`/devs/*` is rewritten to the Python function `api/portal.py`, which reads researcher accounts
from Neon Postgres (`DATABASE_URL`). Production must be reachable without Vercel login so the
landing page is public; previews stay SSO-protected. Results stay private until public release per
[ADR 006](docs/decisions/006-public-site-and-publishing.md).
Connect the GitHub repo in the Vercel dashboard to get per-PR previews.
