"""`python -m synth generate` writes the bundle, byte-identically per seed."""

import json
import subprocess
import sys

from synth.__main__ import main
from synth.serialize import content_hash, load


def test_generate_writes_world_tasks_and_manifest(tmp_path, capsys):
    assert main(["generate", "--seed", "3", "--out", str(tmp_path / "a"), "--faults"]) == 0
    manifest = json.loads(capsys.readouterr().out)
    world, tasks = load(tmp_path / "a" / "world.json"), load(tmp_path / "a" / "tasks.json")
    assert manifest["files"] == {
        "world.json": content_hash(world),
        "tasks.json": content_hash(tasks),
    }
    assert manifest["tasks"] == len(tasks["tasks"]) == 9
    assert tasks["world_hash"] == content_hash(world)
    assert all(t["faults"] for t in tasks["tasks"])

    main(["generate", "--seed", "3", "--out", str(tmp_path / "b"), "--faults"])
    for name in ("world.json", "tasks.json", "manifest.json"):
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()


def test_generate_as_a_module(tmp_path):
    out = tmp_path / "bundle"
    subprocess.run(
        [sys.executable, "-m", "synth", "generate", "--seed", "9", "--out", str(out)],
        check=True,
        capture_output=True,
    )
    assert load(out / "tasks.json")["seed"] == 9


def test_bad_arguments_exit_with_usage(tmp_path, capsys):
    try:
        main(["generate", "--seed", "-1", "--out", str(tmp_path)])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("expected a usage error")
