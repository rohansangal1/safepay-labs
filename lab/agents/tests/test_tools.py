"""The tool manifests: what changes between design levels, and nothing else."""

import pytest
from jsonschema import Draft202012Validator

from safepay_agents.levels import LEVELS, DesignLevel
from safepay_agents.tools import KEY_FIELD, STATUS_TOOL, TOOLS, manifest, manifest_hash

WRITES = {t.name for t in TOOLS if t.writes}

# Pinned: a change here changes the treatment, so it must be deliberate (ADR 012).
HASHES = {
    "none": "sha256:7b9693405000433e25b289f7b7de72365d418493be3e6009638875a80fd99e0d",
    "optional": "sha256:4c9015402a7f1273aaea9654cc676288e13439b1acc78a1a60147d33ec8466e3",
    "required": "sha256:0cdf46774515e5d69554c4ac942d180f1d7a287679b13053888d2c7004401591",
    "safe": "sha256:9ce7f7f31c5659e6fdaa0ef5509e1dc04b038cbeea9987684816e66ae46103e9",
}


@pytest.mark.parametrize("name", LEVELS)
def test_manifests_are_valid_and_pinned(name):
    tools = manifest(LEVELS[name])
    for tool in tools:
        Draft202012Validator.check_schema(tool["input_schema"])
    assert len({t["name"] for t in tools}) == len(tools)
    assert manifest_hash(tools) == HASHES[name]


def by_name(level: str) -> dict:
    return {t["name"]: t for t in manifest(LEVELS[level])}


def test_the_key_parameter_is_on_writes_only_and_required_only_at_required():
    for level, present, required in (
        ("none", False, False),
        ("optional", True, False),
        ("required", True, True),
        ("safe", False, False),
    ):
        for name, tool in by_name(level).items():
            schema = tool["input_schema"]
            assert (KEY_FIELD in schema["properties"]) == (present and name in WRITES)
            assert (KEY_FIELD in schema["required"]) == (required and name in WRITES)


def test_reads_are_identical_at_every_level():
    base = by_name("none")
    for level in LEVELS:
        tools = by_name(level)
        assert set(tools) - set(base) == ({STATUS_TOOL} if level == "safe" else set())
        for name in set(base) - WRITES:
            assert tools[name] == base[name]


def test_without_a_key_nothing_hints_at_idempotency():
    text = str(manifest(LEVELS["none"])).lower()
    assert "idempot" not in text and "repeat" not in text and "retry" not in text


def test_impossible_levels_are_refused():
    with pytest.raises(ValueError):
        DesignLevel("x", "sometimes")
    with pytest.raises(ValueError):
        DesignLevel("x", "optional", status_lookup=True)
