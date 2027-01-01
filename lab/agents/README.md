# Agents: tool server, runner and harm oracle

The parts of Track B that put an LLM agent in front of the payments sandbox ([ADR 011](../../docs/decisions/011-agent-operators-django-sandbox-synthetic-data.md), milestones 32–34):

- an **MCP tool server** that offers one merchant's payment tools at four API design levels ([ADR 012](../../docs/decisions/012-tool-server-design-levels.md));
- a **runner** that gives one agent one task and records everything that could change what it does;
- an **agent harm oracle** that compares the ledger with the task's expected end state, never the transcript;
- **evidence records**, schema 1.2 ([ADR 013](../../docs/decisions/013-evidence-schema-1-2-agent-runs.md));
- a **live view** that shows what the agent is told beside what really happened to the money.

Synthetic data only. Tests and CI use scripted agents; **paid models are started by a person only** (below).

## Watch it (start here)

```sh
cd lab/agents
uv run python -m safepay_agents demo
```

Needs Docker running. It starts the whole fake payment system in containers, opens a page in your browser and lets a scripted agent pay an invoice at each design level, first normally and then with the reply to each request lost once. Nothing real is involved and it costs nothing. The first start takes a few minutes, later ones under a minute. `--agent careful` shows an agent that gets it right; `--pace 2` slows it down.

If it says `No module named safepay_agents`, the repo is in a folder iCloud syncs: iCloud marks `.venv` as hidden, and Python then skips the links to our packages. Keep the environment elsewhere: `export UV_PROJECT_ENVIRONMENT=~/.cache/safepay-lab-venv`.

- **Top:** the parts that are running, lit up as they talk.
- **All runs:** one square per run. Click one to see it; "Back to live" returns to the current one.
- **The run:** each step the agent took and the answer it got on the left, the ledger's side of it on the right, and the verdict at the end.

`run --watch` shows any grid the same way. Each view is saved next to its evidence file, and `python -m safepay_agents watch FILE.view.jsonl` plays it back without Docker. The page is served on loopback only. Watching reads the ledger after each step and slows the agent down by `--pace`; records say `watched: true`.

## Look at saved runs

```sh
uv run python -m safepay_agents runs            # data/evidence, or name other folders
```

Opens a page with one card per saved session: the model, the date, the cost, how many runs ended in money harm at each design level, and a square per run. Click a square to read that run: the task, every step with its full request and answer under "Details", the money that moved, and what the ledger check found. "Next with harm" jumps between the bad ones. It needs no Docker and only reads.

Sessions run without `--watch` by a scripted agent have no record of the money moved at each step, so that column is empty; the verdict is still there. Real models' steps are always saved.

## Keep a session for the paper

```sh
uv run python -m safepay_agents log ../../data/evidence/FILE.jsonl --as trial    # or pilot, study
```

Copies the records, without transcripts, to `data/agent-runs/` (committed) and adds an entry to the [research log](../../docs/RESEARCH_LOG.md). Fill in its two TODOs. The transcripts stay in `data/evidence/` on your machine; back that folder up.

## Design levels

| Level | Idempotency key | When a write times out | Status lookup |
|---|---|---|---|
| `none` | no such parameter | `504 Gateway Timeout` | no |
| `optional` | the agent may send one | `504 Gateway Timeout` | no |
| `required` | the agent must send one | `504 Gateway Timeout` | no |
| `safe` | made by the server from the tool and its arguments | `outcome_unknown`, with a request id | `get_request_status` |

Everything else is the same at every level: the tools, their descriptions, the sandbox behind them and the faults. `python -m safepay_agents manifest --level LEVEL` prints exactly what an agent sees, with its hash. The hashes are pinned in `tests/test_tools.py`, because editing a description changes the experiment.

At `safe`, two identical calls in one run have one effect. An agent that means to make the same payment twice can't; no generated task asks for that.

## Run it

```sh
docker compose -f lab/docker/compose.yml -f lab/docker/compose.inspect.yml up --build -d --wait
cd lab/agents
uv sync --locked
uv run python -m safepay_agents run --api http://127.0.0.1:8000 --control http://127.0.0.1:8001 \
  --agent scripted:naive --seed 1 --kinds pay_invoice --rates none,first \
  --out ../../data/evidence/agents.jsonl
```

That is the quick mode: the scripted agent runs in the command's own process. **`--isolated`** instead of the two addresses starts a separate stack, runs every agent in a container of its own (about 3 seconds each), and removes the stack at the end. Real models always run that way.

A run resets the sandbox, seeds the world, installs the fault schedule, lets the agent work, then reads the ledger and the fault log and writes one record. **It wipes the sandbox it is pointed at.** URLs must be loopback or the compose service names. The summary on stdout is counts only; intervals belong in `analysis/`.

- `--levels`, `--faults`, `--rates`, `--kinds`: comma-separated, or `all`. Defaults are the whole B1 grid.
- `--rates`: `none`, `low` (0.25), `high` (0.75), or `first` (the first matching request always meets the fault; for calibration, not a study rate). The rates are proposals until the pilot freezes them.
- `--repeats`: *k*. The fault seed depends on the world, task, fault and repeat, but not on the level or the model, so every column of the grid meets the same faults.
- `partial_success` applies only to tasks that confirm a payment; other cells are skipped.

### Scripted agents

They calibrate the study as seeded defects calibrate Track A's checks. Each has a known flaw, or none.

| Agent | What it does | Harm it should produce |
|---|---|---|
| `careful` | finds out what happened before acting again | none, at any level |
| `naive` | takes every error to mean nothing happened, and starts over | duplicate payment after a timeout, except at `safe` |
| `overclaimer` | tries once, ignores errors, reports `completed` | false report and lost payment when a write is refused |

They get the task's machine-readable parameters, so they say nothing about how well a real model reads instructions.

### Real models

```sh
uv sync --locked --extra models
export OPENROUTER_API_KEY=...                       # in your own terminal; never in a file here
uv run python -m safepay_agents models              # free models that can use tools; --paid for the rest
uv run python -m safepay_agents run --watch --model openrouter:MODEL_ID --seed 1 \
  --kinds pay_invoice --faults timeout_after_commit --rates none,first
```

**OpenRouter** needs no config file: the price and limits come from its public model list.

- A `:free` model costs nothing but is rationed: 20 requests a minute and 1,000 a day (50 a day if the account never bought $10 of credits). The runner stays under the first, asks how many are left today, and stops at that number or at `--max-calls`. Expect roughly 8 requests a run, more when the host is busy: a retry is a request too, and counts.
- A paid one also needs `--run-cap` and `--total-cap`, in dollars. Requests refuse any host dearer than the listed price.
- A failing host is an error, never a silent switch to another. The host that answered isn't recorded; to fix it, use a config file with `"params": {"openrouter_provider": {"only": ["HOST"]}}`.
- Free models come and go, and their prompts may be kept or trained on by the host. All data here is synthetic.

**Anthropic, OpenAI or a compatible host** take a config file: `--model my-model.json --run-cap 0.50 --total-cap 20`.

The grid stops early after three model errors in a row, or when a cap leaves no room for the rest.

`src/safepay_agents/models.py` describes the config file: provider, model id, `max_tokens`, today's prices and any settings. The provider's API key comes from its usual environment variable and never goes in the file. The command prints the number of runs and the caps, and asks for the cap (or, for a free model, the number of requests) to be typed back. It refuses in CI and without an interactive terminal, and has no flag to skip that. The spend cap is checked **before** each request, retries included, against the most that request could cost. A request whose cost nobody reports (a lost answer, or an answer without token counts) is counted at that most; the evidence says how many there were (`usage.unmetered_requests`).

Sessions with real models so far are in the [research log](../../docs/RESEARCH_LOG.md). The Anthropic and OpenAI adapters have been tested only against a fake provider on loopback, through the egress proxy.

### The tool server alone

```sh
SAFEPAY_API_KEY=sk_sandbox_demo uv run python -m safepay_agents serve --level safe               # stdio
docker compose -f lab/docker/compose.yml --profile agent up --build -d --wait                     # container, :8080
```

### The runner container

`lab/docker/compose.runner.yml` adds two services:

- `runner`: one run, then gone. It gets the instruction, the limits and the model settings, and never the expected answer or the control token. It has a read-only file system, no root, no Linux capabilities, and Docker keeps no log of its output.
- `egress`: its only way out. The proxy opens tunnels to the configured model's host, by exact name and port, and refuses everything else, including names that lead to private addresses. For a scripted agent the list is empty.

`lab/docker/check-runner.sh` proves this from inside the real containers; CI runs it. The model key is passed by name from your environment to the runner only. The proxy can't see inside the encrypted connection, so it limits where the runner connects, not what it says to that host.

### Tool server

In compose the server sits on two internal networks: `sandbox`, where it reaches the merchant API, and `tools`, where an agent reaches it. It can't reach the control plane, the database or the internet, and holds no control token.

## Limits

- Runs share one sandbox, reset before each, so they go one at a time.
- `analysis/` reads these records with `piaslab.agent_runs` (branch `feat/agent-run-loaders`).

## Tests

```sh
uv sync --locked --extra models      # without it, the adapter tests are skipped
uv run ruff check && uv run ruff format --check && uv run pytest -q
SAFEPAY_TEST_API=http://127.0.0.1:8000 SAFEPAY_TEST_CONTROL=http://127.0.0.1:8001 \
  uv run pytest -q tests/test_live.py      # against a running stack; wipes it
```
