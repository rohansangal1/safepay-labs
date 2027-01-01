"""One agent run inside the runner container: a job as JSON on stdin; on stdout, one JSON line per
transcript entry as it happens (`{"event": ...}`) and a last one with the result.

A job holds what the agent needs and nothing that would help it cheat: the instruction, the
merchant's name, the limits, the budget and the model's settings. The expected end state stays with
the harness. (A scripted agent does get its task's parameters: that is how it works.)
"""

import json
import sys
from collections.abc import Callable
from dataclasses import asdict

import anyio
from langchain_core.language_models import BaseChatModel

from . import models
from .budget import Budget
from .runner import Limits, run_agent
from .scripted import ScriptedModel

SERVER = "http://tools:8080/mcp"


def build_model(spec: dict) -> BaseChatModel:
    if "scripted" in spec:
        return ScriptedModel(policy=spec["scripted"], task=spec["task"], refs=spec["refs"])
    return models.build(models.ModelConfig(**spec["model"]))


async def run_job(job: dict, server=SERVER, on_event: Callable[[dict], None] | None = None) -> dict:
    budget = Budget(**job["budget"])
    run = await run_agent(
        build_model(job["agent"]),
        server,
        job["instruction"],
        job["merchant"],
        budget,
        Limits(**job["limits"]),
        on_event,
        job.get("pace", 0.0),
        job["agent"].get("model", {}).get("max_retries", 0),
    )
    usage = {
        "input_tokens": budget.input_tokens,
        "output_tokens": budget.output_tokens,
        "calls": budget.calls,
        "unmetered": budget.unmetered,
        "cost_usd": budget.spent,
    }
    return {"run": asdict(run), "usage": usage}


def main() -> int:
    out, sys.stdout = sys.stdout, sys.stderr  # stdout carries the result and nothing else

    def send(line: dict) -> None:
        out.write(json.dumps(line) + "\n")
        out.flush()

    job = json.load(sys.stdin)
    send({"result": anyio.run(run_job, job, SERVER, lambda entry: send({"event": entry}))})
    return 0
