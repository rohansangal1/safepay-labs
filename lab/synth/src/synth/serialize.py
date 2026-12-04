"""Stable JSON and content hashes.

`dumps` is the on-disk form: keys sorted, two-space indent, UTF-8, trailing newline, so the same
object always gives the same bytes. `content_hash` is the SHA-256 of the canonical compact form
(sorted keys, no whitespace), independent of the indentation used on disk.
"""

import hashlib
import json
from pathlib import Path

from .version import GENERATOR, GENERATOR_VERSION


def canonical(obj: object) -> bytes:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def content_hash(obj: object) -> str:
    return "sha256:" + hashlib.sha256(canonical(obj)).hexdigest()


def dumps(obj: object) -> str:
    return json.dumps(obj, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def write_bundle(out: Path, world: dict, tasks: dict) -> dict:
    """Write world.json (POSTable to /control/seed as-is), tasks.json and manifest.json."""
    out.mkdir(parents=True, exist_ok=True)
    (out / "world.json").write_text(dumps(world), encoding="utf-8")
    (out / "tasks.json").write_text(dumps(tasks), encoding="utf-8")
    manifest = {
        "generator": GENERATOR,
        "version": GENERATOR_VERSION,
        "seed": tasks["seed"],
        "world": tasks["world"],
        "files": {"world.json": content_hash(world), "tasks.json": content_hash(tasks)},
        "tasks": len(tasks["tasks"]),
    }
    (out / "manifest.json").write_text(dumps(manifest), encoding="utf-8")
    return manifest


def load(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))
