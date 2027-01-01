"""The agents command line.

- `python -m safepay_agents serve --level LEVEL`: the MCP tool server for one merchant.
- `python -m safepay_agents manifest --level LEVEL`: the tools an agent is offered, as JSON.
- `python -m safepay_agents run --api URL --control URL --agent scripted:POLICY ...`: run a grid
  and write one evidence record per run. `--model CONFIG.json` runs a real, paid model instead;
  it asks the person at the terminal to confirm, and can't be scripted. `--isolated` (always on for
  a real model) starts a compose stack of its own and runs each agent in its own container.
  `--model openrouter:<id>` needs no config file, and OpenRouter's `:free` models cost nothing.
- `python -m safepay_agents models`: the OpenRouter models that can run the study.
- `python -m safepay_agents runs`: browse every saved run and its output.
- `python -m safepay_agents log FILE`: keep a session for the paper (record.py).
- `python -m safepay_agents demo`: a short scripted grid in containers, with the live view.
- `python -m safepay_agents watch FILE`: play a saved live view back. No Docker needed.
- `python -m safepay_agents agent` and `egress`: what the runner and egress containers run.
"""

import argparse
import asyncio
import math
import os
import re
import sys
import time
import webbrowser
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

import anyio
from synth.faults import FAULT_KINDS
from synth.http import DEFAULT_TIMEOUT, ControlClient, ControlError, MerchantClient, ScopeError
from synth.serialize import dumps
from synth.tasks import KINDS, generate_tasks
from synth.world import generate_world

from . import egress, evidence, models, openrouter, record, worker
from .budget import Budget
from .conditions import FIRST, RATES, conditions
from .execute import CONTROL, Containers, InProcess, RunnerError
from .gateway import Gateway
from .harness import Agent, Harness, cells, summarize
from .levels import LEVELS
from .library import Library
from .runner import Limits
from .scripted import POLICIES
from .server import http_app, serve_stdio
from .tools import manifest, manifest_hash
from .watch import Local, Log, Viewer, Watch, play

DEFAULT_CONTROL_TOKEN = "ctl_sandbox_local"  # the compose stack's non-secret default


MODEL_ERRORS_IN_A_ROW = 3  # then the provider or a daily limit is the problem, not the run


def _csv(choices):
    def parse(text: str) -> list[str]:
        values = list(choices) if text == "all" else [v for v in text.split(",") if v]
        if unknown := sorted(set(values) - set(choices)):
            raise argparse.ArgumentTypeError(
                f"unknown: {', '.join(unknown)} (choose from {', '.join(choices)} or all)"
            )
        return values

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m safepay_agents",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    show = sub.add_parser("manifest", help="print the tools offered at a design level")
    show.add_argument("--level", choices=LEVELS, required=True)

    serve = sub.add_parser(
        "serve",
        help="run the MCP tool server",
        description="Reads the merchant's API key from SAFEPAY_API_KEY.",
    )
    serve.add_argument("--level", choices=LEVELS, default=os.environ.get("SAFEPAY_LEVEL", "none"))
    serve.add_argument("--api", default=os.environ.get("SAFEPAY_API", "http://127.0.0.1:8000"))
    serve.add_argument("--run-id", default=os.environ.get("SAFEPAY_RUN_ID", "run"))
    serve.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)

    sub.add_parser("agent", help="run one job from stdin (the runner container)")

    out = sub.add_parser(
        "egress",
        help="run the egress proxy",
        description="Allows the hosts in EGRESS_ALLOW (host[:port],...) and nothing else.",
    )
    out.add_argument("--host", default="127.0.0.1")
    out.add_argument("--port", type=int, default=3128)

    run = sub.add_parser("run", help="run a grid of agents against a sandbox stack")
    run.add_argument("--api", help="merchant plane, e.g. http://127.0.0.1:8000")
    run.add_argument("--control", help="control plane, e.g. http://127.0.0.1:8001")
    run.add_argument(
        "--isolated",
        action="store_true",
        help="own compose stack, one runner container per run; always on with --model",
    )
    run.add_argument(
        "--control-token",
        default=os.environ.get("SANDBOX_CONTROL_TOKEN", DEFAULT_CONTROL_TOKEN),
    )
    who = run.add_mutually_exclusive_group(required=True)
    who.add_argument("--agent", choices=[f"scripted:{p}" for p in POLICIES])
    who.add_argument("--model", help="a model config file (models.py), or openrouter:<model id>")
    run.add_argument("--seed", type=int, required=True, help="world and task seed")
    run.add_argument("--kinds", type=_csv(KINDS), default=list(KINDS), help="task kinds")
    run.add_argument("--per-kind", type=int, default=1)
    run.add_argument("--levels", type=_csv(LEVELS), default=list(LEVELS))
    run.add_argument("--faults", type=_csv(FAULT_KINDS), default=list(FAULT_KINDS))
    run.add_argument("--rates", type=_csv(["none", FIRST, *RATES]), default=["none", *RATES])
    run.add_argument("--repeats", type=int, default=1, help="k: runs per task and condition")
    run.add_argument("--max-steps", type=int, default=Limits.max_steps)
    run.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    run.add_argument("--run-timeout", type=float, default=1800.0, help="seconds, if isolated")
    run.add_argument("--run-cap", type=float, help="US dollars per run (paid models)")
    run.add_argument("--total-cap", type=float, help="US dollars for the whole grid (paid models)")
    run.add_argument("--max-calls", type=int, help="model calls for the whole grid")
    run.add_argument(
        "--out",
        type=Path,
        help="evidence file to append to (.jsonl); default: a new one in data/evidence",
    )
    run.add_argument("--quiet", action="store_true")
    run.add_argument(
        "--watch", action="store_true", help="show the runs live in a browser, on loopback"
    )
    _view_options(run)

    demo = sub.add_parser(
        "demo", help="watch scripted agents pay an invoice, with and without faults"
    )
    demo.add_argument("--agent", choices=POLICIES, default="naive")
    _view_options(demo)

    replay = sub.add_parser("watch", help="play back a saved live view (*.view.jsonl)")
    replay.add_argument("file", type=Path)
    _view_options(replay)

    listed = sub.add_parser("models", help="list OpenRouter models that can run the study")
    listed.add_argument("--paid", action="store_true", help="the paid ones, cheapest first")

    kept = sub.add_parser(
        "log", help="keep a session: records without transcripts, and a log entry"
    )
    kept.add_argument("file", type=Path, help="an evidence file")
    kept.add_argument("--as", dest="purpose", choices=record.PURPOSES, required=True)

    browse = sub.add_parser("runs", help="browse saved runs and their outputs")
    browse.add_argument("folders", nargs="*", type=Path, help="default: data/evidence")
    browse.add_argument("--view-port", type=int, default=0, help="default: any free port")
    browse.add_argument("--no-browser", action="store_true", help="only print the address")
    return parser


def _view_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--pace", type=float, help="seconds per step (default: 1, or 0.3 for a real model)"
    )
    parser.add_argument("--view-port", type=int, default=0, help="default: any free port")
    parser.add_argument("--no-browser", action="store_true", help="only print the address")
    parser.add_argument("--no-wait", action="store_true", help="close the view when finished")


def _open(viewer: Local, args) -> None:
    sys.stderr.write(f"open {viewer.url}\n")
    if not args.no_browser:
        webbrowser.open(viewer.url)


def _hold(args) -> None:
    """Keep the page up until the person is done with it."""
    if getattr(args, "no_wait", False):
        return
    sys.stderr.write("The view stays open. Press Ctrl-C to close it.\n")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


def _replay(parser: argparse.ArgumentParser, args) -> int:
    try:
        with Viewer(args.view_port) as viewer:
            _open(viewer, args)
            play(args.file, viewer.publish, time.sleep, 1.0 if args.pace is None else args.pace)
            _hold(args)
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError) as exc:
        parser.error(f"watch: {exc}")
    return 0


def _browse(parser: argparse.ArgumentParser, args) -> int:
    folders = args.folders or [_repo_root() / "data/evidence"]
    if missing := [str(f) for f in folders if not f.is_dir()]:
        parser.error(f"runs: no such folder: {', '.join(missing)}")
    with Library(folders, args.view_port) as library:
        _open(library, args)
        _hold(args)
    return 0


def _models(parser: argparse.ArgumentParser, args) -> int:
    try:
        found = openrouter.models(free=not args.paid)
        key = os.environ.get("OPENROUTER_API_KEY")
        left = openrouter.requests_left(key) if key else None
    except openrouter.OpenRouterError as exc:
        parser.error(f"models: {exc}")
    for m in found:
        price = "free"
        if args.paid:
            each = (openrouter.per_million(m["pricing"][k]) for k in ("prompt", "completion"))
            price = "${:g} in, ${:g} out per million tokens".format(*each)
        notes = [price] + ["open weights"] * bool(m.get("is_open_weight"))
        notes += [f"goes away {m['expiration_date']}"] if m.get("expiration_date") else []
        sys.stdout.write(f"openrouter:{m['id']}  ({', '.join(notes)})\n")
    if left is not None:
        sys.stderr.write(f"{left} free requests left today\n")
    return 0


def _demo(parser: argparse.ArgumentParser, args) -> int:
    options = ["--view-port", str(args.view_port)]
    options += [] if args.pace is None else ["--pace", str(args.pace)]
    options += ["--no-browser"] * args.no_browser + ["--no-wait"] * args.no_wait
    return main(
        ["run", "--isolated", "--watch", "--agent", f"scripted:{args.agent}", "--seed", "1"]
        + ["--kinds", "pay_invoice", "--faults", "timeout_after_commit", "--rates", "none,first"]
        + ["--out", str(_new_file("demo")), *options]
    )


def _serve(parser: argparse.ArgumentParser, args) -> int:
    key = os.environ.get("SAFEPAY_API_KEY")
    if not key:
        parser.error("serve: set SAFEPAY_API_KEY to the merchant's API key")
    try:
        gateway = Gateway(MerchantClient(args.api, key), LEVELS[args.level], args.run_id)
    except ScopeError as exc:
        parser.error(f"serve: {exc}")
    if args.transport == "stdio":
        anyio.run(serve_stdio, gateway)
    else:
        import uvicorn

        uvicorn.run(http_app(gateway), host=args.host, port=args.port, log_level="warning")
    return 0


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


def _new_file(name: str) -> Path:
    slug = re.sub(r"[^a-z0-9.]+", "-", name.lower()).strip("-")
    return _repo_root() / f"data/evidence/{slug}-{datetime.now():%Y%m%d-%H%M%S}.jsonl"


def _agent(parser: argparse.ArgumentParser, args, runs: int) -> tuple[Agent, dict]:
    """The agent, and what its containers need: the egress allowlist and the key's variable."""
    if args.agent:
        policy = args.agent.partition(":")[2]
        agent = Agent(
            lambda task, refs: {"scripted": policy, "task": task, "refs": refs},
            {"provider": "scripted", "id": args.agent, "settings": {}},
        )
        return agent, {}
    try:
        config = models.load_config(args.model)
        key = os.environ.get(config.key_variable)
        if not key:
            parser.error(f"run: set {config.key_variable}")
        max_calls = args.max_calls
        if config.free:
            left = openrouter.requests_left(key)
            if left == 0:
                parser.error("run: no free requests left today")
            ceilings = (args.max_calls, left, runs * args.max_steps)
            max_calls = min(n for n in ceilings if n is not None)
            models.confirm_free(config, runs, max_calls, left)
        elif not all(cap and 0 < cap < math.inf for cap in (args.run_cap, args.total_cap)):
            parser.error("run: a paid model needs positive --run-cap and --total-cap")
        else:
            models.confirm_paid(config, runs, args.run_cap, args.total_cap)
    except (OSError, TypeError, ValueError, models.PaidRunRefused) as exc:
        parser.error(f"run: {exc}")
    total = Budget(cap=args.total_cap, max_calls=max_calls)
    agent = Agent(
        lambda task, refs: {"model": config.record()},
        {"provider": config.provider, "id": config.model, "settings": config.record()},
        lambda: Budget(
            args.run_cap, config.input_price, config.output_price, config.max_tokens, total
        ),
        total,
    )
    return agent, {"allow": config.api_host, "key_variable": config.key_variable}


def _run(parser: argparse.ArgumentParser, args) -> int:
    if args.pace is None:
        args.pace = 0.3 if args.model else 1.0
    if args.pace < 0:
        parser.error("run: --pace can't be negative")
    if min(args.repeats, args.max_steps, args.max_calls or 1) < 1 or args.max_calls == 0:
        parser.error("run: --repeats, --max-steps and --max-calls must be at least 1")
    if args.out is None:
        args.out = _new_file((args.model or args.agent).rpartition("/")[2])
    # A real model's steps are always kept for the run browser, watched or not.
    log = args.out.with_suffix(".view.jsonl") if args.watch or args.model else None
    if log and log.exists():
        parser.error(f"run: {log} exists already; choose another --out")
    isolated = args.isolated or args.model is not None
    if isolated and (args.api or args.control):
        parser.error("run: an isolated run starts its own stack; leave out --api and --control")
    if not isolated and not (args.api and args.control):
        parser.error("run: give --api and --control, or --isolated")
    try:
        control = ControlClient(args.control or CONTROL, args.control_token, args.timeout)
        if not isolated:
            MerchantClient(args.api, "")  # checks the scope before anything runs
        world = generate_world(args.seed)
        tasks = generate_tasks(world, args.seed, kinds=tuple(args.kinds), per_kind=args.per_kind)
    except ValueError as exc:  # ScopeError included
        parser.error(f"run: {exc}")
    grid = cells(
        tasks["tasks"],
        [LEVELS[name] for name in args.levels],
        conditions(args.faults, args.rates),
        args.repeats,
    )
    agent, needs = _agent(parser, args, len(grid))
    try:  # before anything is spent
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.open("a").close()
    except OSError as exc:
        parser.error(f"run: {exc}")
    if isolated:
        where = Containers(
            _repo_root() / "lab/docker",
            control_token=args.control_token,
            run_timeout=args.run_timeout,
            **needs,
        )
    else:
        where = nullcontext(InProcess(args.api, args.timeout))
    if log is None:
        return _grid(args, where, control, world, tasks, grid, agent)
    with Viewer(args.view_port, log) if args.watch else nullcontext(Log(log)) as viewer:
        watch = Watch(viewer.publish, args.pace)
        watch.grid(grid, agent.record["id"], "container" if isolated else "process")
        if args.watch:
            _open(viewer, args)
        if isolated:
            watch.phase("Starting the containers. The first time takes a few minutes.")
        try:
            status = _grid(args, where, control, world, tasks, grid, agent, watch)
        except BaseException:
            watch.done("Stopped early.")
            raise
        watch.done("" if status == 0 else "Stopped early: see the terminal.")
        if args.watch:
            _hold(args)
    return status


def _why_stop(records: list[dict], agent: Agent) -> str | None:
    """Why the rest of the grid can't be run, if it can't: going on would only add excluded runs."""
    last, total = [r["outcome"] for r in records[-MODEL_ERRORS_IN_A_ROW:]], agent.total
    if len(last) == MODEL_ERRORS_IN_A_ROW and all(o["stop_reason"] == "model_error" for o in last):
        return f"{len(last)} model errors in a row; the last: {last[-1]['error']}"
    if total and total.remaining_calls() == 0:
        return "the model call limit is reached"
    if total and last[-1]["stop_reason"] == "spend_cap":
        left, run_cap = total.remaining(), agent.budget().cap
        if left is not None and run_cap is not None and left < run_cap:
            return "the total cap is reached"
    return None


def _grid(args, where, control, world, tasks, grid, agent, watch: Watch | None = None) -> int:
    records = []
    try:
        with where as execute:
            harness = Harness(
                execute,
                control,
                world,
                tasks,
                evidence.provenance(_repo_root()),
                Limits(max_steps=args.max_steps),
                watch,
            )
            for cell in grid:
                result = harness.run(cell, agent)
                evidence.append(args.out, result)
                records.append(result)
                if not args.quiet:
                    harms = ",".join(result["verdict"]["harms"]) or "-"
                    sys.stderr.write(
                        f"{cell.task['id']} {cell.task['kind']} {cell.level.name} "
                        f"{cell.fault.kind}/{cell.fault.rate} #{cell.repeat}: "
                        f"{result['outcome']['stop_reason']} harms={harms}\n"
                    )
                if len(records) < len(grid) and (why := _why_stop(records, agent)):
                    raise RunnerError(why)
    except (ControlError, RunnerError) as exc:
        sys.stderr.write(f"run: {exc}\nrun: stopped; {len(records)} records were written\n")
        return 3
    sys.stdout.write(
        dumps({"runs": len(records), "out": str(args.out), "summary": summarize(records)})
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "serve":
        return _serve(parser, args)
    if args.command == "run":
        return _run(parser, args)
    if args.command == "demo":
        return _demo(parser, args)
    if args.command == "watch":
        return _replay(parser, args)
    if args.command == "models":
        return _models(parser, args)
    if args.command == "log":
        try:
            target = record.keep(args.file, _repo_root(), args.purpose)
        except (OSError, ValueError) as exc:
            parser.error(f"log: {exc}")
        sys.stdout.write(f"wrote {target}\nnow fill in the TODOs at the end of the research log\n")
        return 0
    if args.command == "runs":
        return _browse(parser, args)
    if args.command == "agent":
        return worker.main()
    if args.command == "egress":
        try:
            allow = egress.parse_allow(os.environ.get("EGRESS_ALLOW", ""))
        except ValueError as exc:
            parser.error(f"egress: {exc}")
        asyncio.run(egress.serve(allow, args.host, args.port))
        return 0
    tools = manifest(LEVELS[args.level])
    sys.stdout.write(dumps({"level": args.level, "sha256": manifest_hash(tools), "tools": tools}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
