"""The synth command line.

- `python -m synth generate --seed N --out DIR`: write world.json, tasks.json and manifest.json.
- `python -m synth solve (DIR | --seed N) --api URL --control URL [--with-faults]`: run the
  scripted solver over every task against a running sandbox stack and check each end state.
  `--report PATH` writes the full report and, next to it, `<stem>.canonical.json`: the
  canonical, timestamp- and host-free report for evidence records (`--canonical` to move it).
"""

import argparse
import os
import sys
from pathlib import Path

from .http import DEFAULT_TIMEOUT, ControlClient, ControlError, ScopeError, check_scope
from .serialize import content_hash, dumps, load, write_bundle
from .tasks import KINDS, generate_tasks
from .world import generate_world

DEFAULT_CONTROL_TOKEN = "ctl_sandbox_local"  # the compose stack's non-secret default


def _generation_options(p: argparse.ArgumentParser, *, seed_required: bool) -> None:
    p.add_argument("--seed", type=int, required=seed_required, help="world seed (0 to 2**63-1)")
    p.add_argument("--task-seed", type=int, help="task seed (defaults to --seed)")
    p.add_argument("--merchants", type=int, default=1, choices=(1, 2, 3))
    p.add_argument("--per-kind", type=int, default=1, help="tasks per kind (1 to 20)")
    p.add_argument("--kinds", default=",".join(KINDS), help="comma-separated task kinds")


def _generate(args, faults: bool) -> tuple[dict, dict]:
    world = generate_world(args.seed, merchants=args.merchants)
    tasks = generate_tasks(
        world,
        args.seed if args.task_seed is None else args.task_seed,
        kinds=tuple(k for k in args.kinds.split(",") if k),
        per_kind=args.per_kind,
        faults=faults,
    )
    return world, tasks


def _load_bundle(directory: Path) -> tuple[dict, dict]:
    world, tasks = load(directory / "world.json"), load(directory / "tasks.json")
    if tasks.get("world_hash") != content_hash(world):
        raise ValueError(f"{directory}: tasks.json was generated for a different world.json")
    return world, tasks


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m synth", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="generate one world and its tasks")
    _generation_options(gen, seed_required=True)
    gen.add_argument("--out", type=Path, required=True, help="output directory")
    gen.add_argument("--faults", action="store_true", help="add a fault schedule to every task")

    solve = sub.add_parser(
        "solve",
        help="run the scripted solver against a running sandbox and check every task",
        description="Per task: reset and seed the world through the control plane, install the "
        "task's fault schedule (--with-faults), run the scripted solver through the merchant "
        "plane, drain, then check the ledger snapshot with the fault log. Exits 1 if any task "
        "mismatches, 2 on usage errors, 3 if the stack can't be reached.",
    )
    solve.add_argument("bundle", nargs="?", type=Path, help="a directory from `synth generate`")
    _generation_options(solve, seed_required=False)
    solve.add_argument(
        "--api", required=True, help="merchant plane base URL, e.g. http://127.0.0.1:8000"
    )
    solve.add_argument(
        "--control", required=True, help="control plane base URL, e.g. http://127.0.0.1:8001"
    )
    solve.add_argument(
        "--control-token",
        default=os.environ.get("SANDBOX_CONTROL_TOKEN", DEFAULT_CONTROL_TOKEN),
        help="control token (default: $SANDBOX_CONTROL_TOKEN, else the compose default)",
    )
    solve.add_argument(
        "--with-faults",
        action="store_true",
        help="install each task's fault schedule (with --seed, generates schedules)",
    )
    solve.add_argument("--tasks", help="comma-separated task ids to run (default: all)")
    solve.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT, help="seconds per HTTP request"
    )
    solve.add_argument("--report", type=Path, help="write the JSON report here")
    solve.add_argument(
        "--canonical",
        type=Path,
        help="write the canonical (timestamp- and host-free) report here; defaults to "
        "REPORT's name with .canonical.json, next to it, when --report is given",
    )
    solve.add_argument("--quiet", action="store_true", help="no per-task lines on stderr")
    return parser


def _solve(parser: argparse.ArgumentParser, args) -> int:
    from .live import Stack, canonical_report, run

    if (args.bundle is None) == (args.seed is None):
        parser.error("solve: give either a bundle directory or --seed, not both")
    if args.timeout <= 0:
        parser.error("solve: --timeout must be positive")
    try:
        api = check_scope(args.api)
        control = ControlClient(args.control, args.control_token, args.timeout)
    except ScopeError as exc:
        parser.error(f"solve: {exc}")
    try:
        if args.bundle is not None:
            world, tasks = _load_bundle(args.bundle)
        else:
            world, tasks = _generate(args, faults=args.with_faults)
    except (OSError, ValueError) as exc:
        parser.error(f"solve: {exc}")
    only = {t for t in args.tasks.split(",") if t} if args.tasks else None
    if only is not None:
        unknown = only - {t["id"] for t in tasks["tasks"]}
        if unknown:
            parser.error(f"solve: unknown task ids: {', '.join(sorted(unknown))}")

    def progress(entry: dict) -> None:
        if not args.quiet:
            mark = "ok  " if entry["ok"] else "FAIL"
            harms = ",".join(entry["check"]["harms"]) or "-"
            sys.stderr.write(
                f"{mark} {entry['task']} {entry['kind']} faults={len(entry['fault_events'])} "
                f"harms={harms}\n"
            )

    stack = Stack(api=api, control=control, timeout=args.timeout)
    try:
        report = run(
            stack, world, tasks, with_faults=args.with_faults, only=only, progress=progress
        )
    except ControlError as exc:
        sys.stderr.write(f"synth solve: {exc}\n")
        return 3
    canonical_path = args.canonical
    if canonical_path is None and args.report:
        canonical_path = args.report.with_name(args.report.stem + ".canonical.json")
    for path, obj in ((args.report, report), (canonical_path, canonical_report(report))):
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(dumps(obj), encoding="utf-8")
    summary = report["summary"]
    sys.stdout.write(
        dumps(
            {
                "report": str(args.report) if args.report else None,
                "canonical": str(canonical_path) if canonical_path else None,
                "canonical_hash": report["canonical_hash"],
                **summary,
            }
        )
    )
    return 0 if not summary["failed"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "solve":
        return _solve(parser, args)

    try:
        world, tasks = _generate(args, faults=args.faults)
    except ValueError as exc:
        parser.error(str(exc))
    manifest = write_bundle(args.out, world, tasks)
    sys.stdout.write(dumps(manifest))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
