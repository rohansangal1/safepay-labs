"""`python -m synth generate --seed N --out DIR`: write world.json, tasks.json and manifest.json."""

import argparse
import sys
from pathlib import Path

from .serialize import dumps, write_bundle
from .tasks import KINDS, generate_tasks
from .world import generate_world


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m synth", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("generate", help="generate one world and its tasks")
    gen.add_argument("--seed", type=int, required=True, help="world seed (0 to 2**63-1)")
    gen.add_argument("--task-seed", type=int, help="task seed (defaults to --seed)")
    gen.add_argument("--out", type=Path, required=True, help="output directory")
    gen.add_argument("--merchants", type=int, default=1, choices=(1, 2, 3))
    gen.add_argument("--per-kind", type=int, default=1, help="tasks per kind (1 to 20)")
    gen.add_argument("--kinds", default=",".join(KINDS), help="comma-separated task kinds")
    gen.add_argument("--faults", action="store_true", help="add a fault schedule to every task")
    args = parser.parse_args(argv)

    try:
        world = generate_world(args.seed, merchants=args.merchants)
        tasks = generate_tasks(
            world,
            args.seed if args.task_seed is None else args.task_seed,
            kinds=tuple(k for k in args.kinds.split(",") if k),
            per_kind=args.per_kind,
            faults=args.faults,
        )
    except ValueError as exc:
        parser.error(str(exc))
    manifest = write_bundle(args.out, world, tasks)
    sys.stdout.write(dumps(manifest))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
