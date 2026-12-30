"""The agents command line.

- `python -m safepay_agents serve --level LEVEL`: the MCP tool server for one merchant.
- `python -m safepay_agents manifest --level LEVEL`: the tools an agent is offered, as JSON.
- `python -m safepay_agents run --api URL --control URL --agent scripted:POLICY ...`: run a grid
  and write one evidence record per run. `--model CONFIG.json` runs a real, paid model instead;
  it asks the person at the terminal to confirm, and can't be scripted. `--isolated` (always on for
  a real model) starts a compose stack of its own and runs each agent in its own container.
- `python -m safepay_agents demo`: a short scripted grid in containers, with the live view.
- `python -m safepay_agents watch FILE`: play a saved live view back. No Docker needed.
- `python -m safepay_agents agent` and `egress`: what the runner and egress containers run.
"""

import argparse
import asyncio
import os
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

from . import egress, evidence, models, worker
from .budget import Budget
from .conditions import FIRST, RATES, conditions
from .execute import CONTROL, Containers, InProcess, RunnerError
from .gateway import Gateway
from .harness import Agent, Harness, cells, summarize
from .levels import LEVELS
from .runner import Limits
from .scripted import POLICIES
from .server import http_app, serve_stdio
from .tools import manifest, manifest_hash
from .watch import Viewer, Watch, play

DEFAULT_CONTROL_TOKEN = "ctl_sandbox_local"  # the compose stack's non-secret default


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
    who.add_argument("--model", type=Path, help="a model config (models.py); paid")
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
    run.add_argument("--out", type=Path, required=True, help="evidence file to append to (.jsonl)")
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
    return parser


def _view_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--pace", type=float, default=1.0, help="seconds per step, for watching")
    parser.add_argument("--view-port", type=int, default=0, help="default: any free port")
    parser.add_argument("--no-browser", action="store_true", help="only print the address")
    parser.add_argument("--no-wait", action="store_true", help="close the view when finished")


def _open(viewer: Viewer, args) -> None:
    sys.stderr.write(f"live view: {viewer.url}\n")
    if not args.no_browser:
        webbrowser.open(viewer.url)


def _hold(args) -> None:
    """Keep the page up until the person is done with it."""
    if args.no_wait:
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
            play(args.file, viewer.publish, time.sleep, args.pace)
            _hold(args)
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError) as exc:
        parser.error(f"watch: {exc}")
    return 0


def _demo(parser: argparse.ArgumentParser, args) -> int:
    out = _repo_root() / f"data/evidence/demo-{datetime.now():%Y%m%d-%H%M%S}.jsonl"
    options = ["--pace", str(args.pace), "--view-port", str(args.view_port)]
    options += ["--no-browser"] * args.no_browser + ["--no-wait"] * args.no_wait
    return main(
        ["run", "--isolated", "--watch", "--agent", f"scripted:{args.agent}", "--seed", "1"]
        + ["--kinds", "pay_invoice", "--faults", "timeout_after_commit", "--rates", "none,first"]
        + ["--out", str(out), *options]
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


def _agent(parser: argparse.ArgumentParser, args, runs: int) -> tuple[Agent, dict]:
    """The agent, and what its containers need: the egress allowlist and the key's variable."""
    if args.agent:
        policy = args.agent.partition(":")[2]
        agent = Agent(
            lambda task, refs: {"scripted": policy, "task": task, "refs": refs},
            {"provider": "scripted", "id": args.agent, "settings": {}},
        )
        return agent, {}
    if not args.run_cap or not args.total_cap or args.run_cap <= 0 or args.total_cap <= 0:
        parser.error("run: a paid model needs positive --run-cap and --total-cap")
    try:
        config = models.load_config(args.model)
        if not os.environ.get(config.key_variable):
            parser.error(f"run: set {config.key_variable}")
        models.confirm_paid(config, runs, args.run_cap, args.total_cap)
    except (OSError, TypeError, ValueError, models.PaidRunRefused) as exc:
        parser.error(f"run: {exc}")
    total = Budget(cap=args.total_cap)
    agent = Agent(
        lambda task, refs: {"model": config.record()},
        {"provider": config.provider, "id": config.model, "settings": config.record()},
        lambda: Budget(
            args.run_cap, config.input_price, config.output_price, config.max_tokens, total
        ),
    )
    return agent, {"allow": config.api_host, "key_variable": config.key_variable}


def _run(parser: argparse.ArgumentParser, args) -> int:
    if args.pace < 0:
        parser.error("run: --pace can't be negative")
    if args.repeats < 1 or args.max_steps < 1:
        parser.error("run: --repeats and --max-steps must be at least 1")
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
    if isolated:
        where = Containers(
            _repo_root() / "lab/docker",
            control_token=args.control_token,
            run_timeout=args.run_timeout,
            **needs,
        )
    else:
        where = nullcontext(InProcess(args.api, args.timeout))
    if not args.watch:
        return _grid(args, where, control, world, tasks, grid, agent)
    with Viewer(args.view_port, args.out.with_suffix(".view.jsonl")) as viewer:
        watch = Watch(viewer.publish, args.pace)
        watch.grid(grid, agent.record["id"], "container" if isolated else "process")
        _open(viewer, args)
        if isolated:
            watch.phase("Starting the containers. The first time takes a few minutes.")
        try:
            status = _grid(args, where, control, world, tasks, grid, agent, watch)
        except BaseException:
            watch.done("Stopped early.")
            raise
        watch.done("" if status == 0 else "Stopped early: see the terminal.")
        _hold(args)
    return status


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
                record = harness.run(cell, agent)
                evidence.append(args.out, record)
                records.append(record)
                if not args.quiet:
                    harms = ",".join(record["verdict"]["harms"]) or "-"
                    sys.stderr.write(
                        f"{cell.task['id']} {cell.task['kind']} {cell.level.name} "
                        f"{cell.fault.kind}/{cell.fault.rate} #{cell.repeat}: "
                        f"{record['outcome']['stop_reason']} harms={harms}\n"
                    )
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
