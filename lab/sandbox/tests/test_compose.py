"""Static checks on the compose stack's network topology (lab/docker/compose*.yml).

No Docker needed: the files are parsed as YAML. The rules: every network in the base file is
internal (no egress), the base file publishes no ports, the control plane is reachable only on the
`control` network, and nothing that can join the merchant network also joins `control`.
"""

from pathlib import Path

import pytest
import yaml

DOCKER = Path(__file__).resolve().parents[2] / "docker"
pytestmark = pytest.mark.skipif(
    not (DOCKER / "compose.yml").exists(), reason="lab/docker/compose.yml is not present"
)


def load(name: str) -> dict:
    return yaml.safe_load((DOCKER / name).read_text())


@pytest.fixture(scope="module")
def base() -> dict:
    return load("compose.yml")


@pytest.fixture(scope="module")
def inspect() -> dict:
    return load("compose.inspect.yml")


@pytest.fixture(scope="module")
def runner() -> dict:
    return load("compose.runner.yml")


def networks_of(service: dict) -> set[str]:
    nets = service.get("networks", [])
    return set(nets if isinstance(nets, list) else nets.keys())


def test_every_base_network_is_internal(base):
    assert set(base["networks"]) == {"sandbox", "control", "data", "tools"}
    for name, network in base["networks"].items():
        assert network.get("internal") is True, name


def test_every_service_names_its_networks(base):
    # Without an explicit list a service lands on the project's default (non-internal) network.
    for name, service in base["services"].items():
        assert networks_of(service), name
        assert networks_of(service) <= set(base["networks"]), name


def test_base_file_publishes_no_ports(base):
    for name, service in base["services"].items():
        assert "ports" not in service, name
        assert service.get("network_mode") is None, name


def test_both_planes_get_the_same_idempotency_mode(base):
    # The control plane's snapshot reports the mode; it must be the one the merchant API uses.
    services = base["services"]
    merchant = services["sandbox"]["environment"]["SANDBOX_IDEMPOTENCY"]
    assert services["control"]["environment"].get("SANDBOX_IDEMPOTENCY") == merchant


def test_planes_sit_on_separate_networks(base):
    services = base["services"]
    assert networks_of(services["sandbox"]) == {"sandbox", "data"}
    assert networks_of(services["control"]) == {"control", "data"}
    assert networks_of(services["db"]) == {"data"}
    assert networks_of(services["tests"]) == {"data"}


def test_the_tool_server_reaches_only_the_merchant_plane(base):
    tools = base["services"]["tools"]
    assert networks_of(tools) == {"sandbox", "tools"}
    assert tools["environment"]["SAFEPAY_API"] == "http://sandbox:8000"
    assert tools["profiles"] == ["agent"]
    # An agent on the `tools` network reaches the tool server and nothing else in the stack.
    assert {n for n, s in base["services"].items() if "tools" in networks_of(s)} == {"tools"}


def test_only_the_egress_proxy_has_a_way_out(runner):
    services = runner["services"]
    assert set(services) == {"runner", "egress"}
    assert runner["networks"] == {"model": {"internal": True}, "internet": {}}
    assert networks_of(services["runner"]) == {"tools", "model"}
    assert networks_of(services["egress"]) == {"model", "internet"}


def test_the_runner_holds_no_control_token_and_keeps_no_logs(runner):
    service = runner["services"]["runner"]
    assert not [k for k in service["environment"] if "CONTROL" in k or "KEY" in k]
    assert service["logging"] == {"driver": "none"}
    assert service["environment"]["HTTPS_PROXY"] == "http://egress:3128"


def test_nothing_is_allowed_out_by_default(runner):
    assert runner["services"]["egress"]["environment"] == {
        "EGRESS_ALLOW": "${SAFEPAY_EGRESS_ALLOW:-}"
    }


def test_agent_containers_are_locked_down(base, runner):
    for service in (base["services"]["tools"], *runner["services"].values()):
        assert service["read_only"] is True
        assert service["cap_drop"] == ["ALL"]
        assert "ports" not in service


def test_only_the_control_service_is_on_the_control_network(base):
    on_control = {name for name, s in base["services"].items() if "control" in networks_of(s)}
    assert on_control == {"control"}


def test_no_service_bridges_the_merchant_and_control_networks(base, inspect):
    for services in (base["services"], inspect["services"]):
        for name, service in services.items():
            assert not {"sandbox", "control"} <= networks_of(service), name


def test_control_token_only_on_the_control_plane(base):
    for name, service in base["services"].items():
        has_token = "SANDBOX_CONTROL_TOKEN" in service.get("environment", {})
        assert has_token == (name == "control"), name


def test_plane_commands_and_ports(base):
    services = base["services"]
    assert services["sandbox"]["command"] == ["serve"]
    assert services["control"]["command"] == ["control"]
    assert "8000/healthz" in " ".join(services["sandbox"]["healthcheck"]["test"])
    assert "8001/healthz" in " ".join(services["control"]["healthcheck"]["test"])


def test_inspect_publishes_only_loopback_one_relay_per_plane(inspect):
    services = inspect["services"]
    published = {name: service["ports"] for name, service in services.items() if "ports" in service}
    assert published == {
        "inspect": ["127.0.0.1:8000:8000"],
        "inspect-control": ["127.0.0.1:8001:8001"],
    }
    assert services["inspect"]["entrypoint"][-1] == "sandbox:8000"
    assert services["inspect-control"]["entrypoint"][-1] == "control:8001"
    assert networks_of(services["inspect"]) == {"sandbox", "inspect"}
    assert networks_of(services["inspect-control"]) == {"control", "inspect-control"}
    # The relays' own bridge networks are the only non-internal ones, one per relay.
    assert set(inspect["networks"]) == {"inspect", "inspect-control"}
