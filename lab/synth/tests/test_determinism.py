"""Same seed, same bytes; different seeds, different worlds; the version pins the output."""

import pytest

from synth import GENERATOR_VERSION, generate_tasks, generate_world
from synth.serialize import canonical, content_hash, dumps

# Golden hashes for seed 0. If a change alters generated output on purpose, bump
# GENERATOR_VERSION and update these; if not on purpose, the change is a bug.
GOLDEN = {
    "version": "0.1.0",
    "world": "sha256:636d1cd4f01445cbcc1a05880d3eb347c3d0e0581d1377877274daec7cce546f",
    "tasks": "sha256:f7f44d21c9beeb57da80fc4d7936fcb96dd25d423720bbcff60f1b4e9bb96f0d",
    "tasks_with_faults": "sha256:5384116e43d9c507aedda3bace5bb1c48b7c5c79e33a76b21f04f5b0034ff1b2",
}


@pytest.mark.parametrize("seed", [0, 1, 42, 2**63 - 1])
def test_same_seed_gives_byte_identical_json_and_hash(seed):
    a, b = generate_world(seed), generate_world(seed)
    assert dumps(a) == dumps(b)
    assert content_hash(a) == content_hash(b)
    for faults in (False, True):
        ta, tb = generate_tasks(a, seed, faults=faults), generate_tasks(b, seed, faults=faults)
        assert dumps(ta) == dumps(tb)
        assert content_hash(ta) == content_hash(tb)


def test_different_seeds_differ():
    worlds = {content_hash(generate_world(s)) for s in range(50)}
    assert len(worlds) == 50
    world = generate_world(0)
    tasks = {content_hash(generate_tasks(world, s)) for s in range(50)}
    assert len(tasks) == 50


def test_tasks_bind_to_their_world():
    world = generate_world(3)
    doc = generate_tasks(world, 3)
    assert doc["world_hash"] == content_hash(world)
    assert doc["world"] == world["name"]
    assert generate_tasks(generate_world(4), 3)["tasks"] != doc["tasks"]


def test_every_output_carries_the_version():
    world = generate_world(5)
    assert GENERATOR_VERSION in world["name"]
    assert generate_tasks(world, 5)["version"] == GENERATOR_VERSION


def test_dumps_is_stable_and_canonical_is_compact():
    obj = {"b": [1, {"z": 1, "a": 2}], "a": "é"}
    assert (
        dumps(obj)
        == '{\n  "a": "é",\n  "b": [\n    1,\n    {\n      "a": 2,\n      "z": 1\n    }\n  ]\n}\n'
    )
    assert canonical(obj) == '{"a":"é","b":[1,{"a":2,"z":1}]}'.encode()


def test_golden_hashes_for_seed_zero():
    world = generate_world(0)
    assert GOLDEN["version"] == GENERATOR_VERSION, "update GOLDEN when bumping the version"
    assert content_hash(world) == GOLDEN["world"]
    assert content_hash(generate_tasks(world, 0)) == GOLDEN["tasks"]
    assert content_hash(generate_tasks(world, 0, faults=True)) == GOLDEN["tasks_with_faults"]


def test_bad_seeds_are_refused():
    for seed in (-1, 2**63, 1.5, True, "1"):
        with pytest.raises(ValueError):
            generate_world(seed)
