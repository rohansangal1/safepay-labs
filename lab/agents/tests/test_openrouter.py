"""OpenRouter without OpenRouter: the model list, the request limits, and who may start a run."""

import asyncio
import io
import json

import httpx
import pytest

from safepay_agents import __main__ as cli
from safepay_agents import models, openrouter
from safepay_agents.budget import Budget
from safepay_agents.harness import Agent


def listed(model_id, prompt="0.00000001", completion="0.00000012", **change):
    return {
        "id": model_id,
        "context_length": 100_000,
        "pricing": {"prompt": prompt, "completion": completion},
        "top_provider": {"max_completion_tokens": 8000},
        "supported_parameters": ["tools", "max_tokens"],
    } | change


FREE = listed("lab/small:free", "0", "0")
LIST = [
    listed("lab/dear", completion="0.00001"),
    listed("lab/cheap"),
    FREE,
    listed("~lab/latest"),
    listed("lab/cheap:batch"),
    listed("lab/router", "-1", "-1"),
    listed("lab/odd", "0", "0"),
    listed("lab/no-tools:free", "0", "0", supported_parameters=["max_tokens"]),
]


@pytest.fixture
def site(monkeypatch):
    state = {"left": 1000}

    def get(path, key=None):
        if path == "/models":
            return LIST
        assert (path, key) == ("/key", "example")
        return {"free_model_daily_requests": {"remaining": state["left"]}}

    monkeypatch.setattr(openrouter, "_get", get)
    monkeypatch.setenv("OPENROUTER_API_KEY", "example")
    return state


def test_only_models_that_can_run_the_study_are_offered(site):
    assert [m["id"] for m in openrouter.models(free=True)] == ["lab/small:free"]
    assert [m["id"] for m in openrouter.models(free=False)] == ["lab/cheap", "lab/dear"]
    for unknown in ("lab/none", "~lab/latest", "lab/no-tools:free"):
        with pytest.raises(openrouter.OpenRouterError):
            openrouter.settings(unknown)


def test_a_model_name_is_enough_and_its_listed_price_is_the_most_it_may_cost(site):
    config = models.load_config("openrouter:lab/cheap")
    assert (config.input_price, config.output_price, config.max_tokens) == (0.01, 0.12, 8000)
    assert config.record()["params"]["openrouter_provider"] == {
        "require_parameters": True,
        "allow_fallbacks": False,
        "max_price": {"prompt": "0.01", "completion": "0.12"},
    }
    assert models.ModelConfig(**config.record()) == config  # as the runner container rebuilds it
    assert config.api_host == "openrouter.ai" and not config.free
    assert openrouter.routing(0.00001, 5.0)["max_price"]["prompt"] == "0.00001"


def test_only_openrouters_free_models_may_have_no_price(site):
    config = models.load_config("openrouter:lab/small:free")
    assert config.free and config.max_retries == openrouter.FREE_RETRIES
    for provider, name in (("openrouter", "lab/small"), ("openai", "lab/small:free")):
        with pytest.raises(ValueError, match="price"):
            models.ModelConfig(provider, name, 1000, 0.0, 0.0)


BUSY = {"error": {"metadata": {"provider_name": "Example Host", "raw": "try later"}}}


def patient(monkeypatch, statuses, name="lab/cheap", price=1.0):
    pytest.importorskip("langchain_openrouter", reason="needs `uv sync --extra models`")
    from langchain_openrouter import ChatOpenRouter
    from openrouter.errors import OpenRouterError

    waits, statuses = [], iter(statuses)

    async def answer(self, *args, **kwargs):
        status, headers = next(statuses)
        if status != 200:
            raise OpenRouterError("no", httpx.Response(status, headers=headers, json=BUSY))
        return "answer"

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setenv("OPENROUTER_API_KEY", "example")
    monkeypatch.setattr(ChatOpenRouter, "_agenerate", answer)
    model = models.build(models.ModelConfig("openrouter", name, 1000, price, price))
    monkeypatch.setattr(asyncio, "sleep", sleep)
    return model, waits


def test_a_busy_provider_is_retried_a_few_times_and_slowly(monkeypatch):
    busy = [(429, {}), (503, {"retry-after": "7"}), (200, {})]
    model, waits = patient(monkeypatch, busy)
    assert asyncio.run(model._agenerate([])) == "answer"
    assert waits == [5, 7]


@pytest.mark.parametrize(("status", "tries"), [(429, 3), (401, 1), (402, 1)])
def test_retries_end_and_a_refusal_is_not_retried(monkeypatch, status, tries):
    model, waits = patient(monkeypatch, [(status, {})] * 5)
    with pytest.raises(RuntimeError, match=f"HTTP {status}: no Example Host: try later"):
        asyncio.run(model._agenerate([]))
    assert len(waits) == tries - 1


def test_an_unexpected_error_body_is_no_problem():
    for body in ("", "<html>", "[]", '{"error": "x"}', '{"error": {"metadata": null}}'):
        assert openrouter.explain(body) == ""


def test_free_models_are_kept_under_the_limit_per_minute(monkeypatch):
    model, *_ = patient(monkeypatch, [], "lab/small:free", 0.0)
    assert model.rate_limiter.requests_per_second * 60 < 20
    assert not model.rate_limiter.acquire(blocking=False)  # even the first call waits its turn
    model, *_ = patient(monkeypatch, [])
    assert model.rate_limiter is None


class Terminal(io.StringIO):
    def isatty(self):
        return True


def start(monkeypatch, typed, *more):
    """The CLI's `_agent`, with a person typing `typed`; returns the agent and what was asked."""
    screen = Terminal()
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr("sys.stderr", screen)
    monkeypatch.setattr("sys.stdin", typed)
    parser = cli.build_parser()
    args = parser.parse_args(["run", "--model", "openrouter:lab/small:free", "--seed", "1", *more])
    try:
        return cli._agent(parser, args, 5)[0], screen.getvalue()
    except SystemExit:
        return None, screen.getvalue()


def test_a_free_run_still_needs_a_person_and_never_plans_past_the_daily_limit(site, monkeypatch):
    agent, asked = start(monkeypatch, Terminal("200\n"))  # 5 runs of at most 40 calls
    assert "you have 1000 left today" in asked
    assert agent.total.max_calls == 200 and agent.budget().remaining_calls() == 200
    site["left"] = 30
    assert start(monkeypatch, Terminal("30\n"))[0].total.max_calls == 30
    assert start(monkeypatch, Terminal("20\n"), "--max-calls", "20")[0].total.max_calls == 20
    assert start(monkeypatch, Terminal("yes\n"))[0] is None
    assert "interactive terminal" in start(monkeypatch, io.StringIO("30\n"))[1]
    site["left"] = 0
    assert "no free requests left" in start(monkeypatch, Terminal("0\n"))[1]


def ended(reason):
    return {"outcome": {"stop_reason": reason, "error": "Limit exceeded"}}


def test_the_grid_stops_when_the_rest_could_only_be_left_out():
    def agent(total, cap=None):
        return Agent(lambda *a: {}, {}, lambda: Budget(cap, parent=total), total)

    fine = agent(Budget(max_calls=10))
    assert cli._why_stop([ended("model_error")] * 2, fine) is None
    assert "Limit exceeded" in cli._why_stop([ended("model_error")] * 3, fine)
    assert cli._why_stop([ended("model_error")] * 2 + [ended("reported")], fine) is None
    assert "call limit" in cli._why_stop([ended("reported")], agent(Budget(max_calls=9, calls=9)))
    total = Budget(cap=3.0, spent=1.0)
    assert cli._why_stop([ended("spend_cap")], agent(total, 1.0)) is None  # only that run's own cap
    total.spent = 2.5
    assert "total cap" in cli._why_stop([ended("spend_cap")], agent(total, 1.0))


def test_the_key_goes_to_openrouter_in_a_header_and_nothing_names_the_project(monkeypatch):
    seen = []

    def urlopen(request, timeout):
        seen.append(request)
        return io.BytesIO(json.dumps({"data": {}}).encode())

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    assert openrouter.requests_left("example") is None
    [request] = seen
    assert request.full_url == "https://openrouter.ai/api/v1/key"
    assert dict(request.header_items()) == {
        "User-agent": "python",
        "Authorization": "Bearer example",
    }
