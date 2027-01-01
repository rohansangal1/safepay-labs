"""Where the agent loop runs.

- `InProcess`: in this process, with the tool server in memory. Scripted agents only: quick, and
  used by the tests.
- `Containers`: a fresh runner container and a fresh tool-server container per run, in a compose
  stack of its own (lab/docker/compose.runner.yml). The runner reaches the tool server and, through
  the egress proxy, the configured model API host; nothing else. Paid models always run this way.

Either way the harness keeps the control plane, its token and the expected end state to itself.
"""

import json
import os
import signal
import subprocess
import tempfile
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

import anyio
from synth.http import MerchantClient

from .budget import Budget
from .gateway import Gateway
from .levels import DesignLevel
from .runner import AgentRun, Limits, run_agent
from .server import build_server
from .worker import build_model

PROJECT = "safepay-agents-run"
CONTROL = "http://127.0.0.1:8001"  # where compose.inspect.yml publishes the control plane


class RunnerError(RuntimeError):
    """The stack or a container failed. The grid stops: this says nothing about the agent."""


@dataclass(frozen=True)
class Job:
    run_id: str
    level: DesignLevel
    api_key: str  # the task merchant's synthetic key, for the tool server only
    merchant: str
    instruction: str
    agent: dict  # worker.build_model
    budget: Budget
    limits: Limits
    on_event: Callable[[dict], None] | None = None  # each transcript entry, as it happens
    pace: float = 0.0  # seconds to wait after each one, for a person watching


@dataclass(frozen=True)
class InProcess:
    api: str
    timeout: float = 10.0
    isolation = "process"

    def __call__(self, job: Job) -> AgentRun:
        client = MerchantClient(self.api, job.api_key, self.timeout)
        server = build_server(Gateway(client, job.level, job.run_id))
        model = build_model(job.agent)
        return anyio.run(
            run_agent, model, server, job.instruction, job.merchant, job.budget, job.limits,
            job.on_event, job.pace,
        )  # fmt: skip


def stream(
    command: list[str],
    env: dict,
    input: str = "",
    timeout: float | None = None,
    on_line: Callable[[str], None] | None = None,
) -> subprocess.CompletedProcess:
    """`subprocess.run` with captured output, handing over each line of stdout as it arrives. The
    command gets its own process group, and giving up ends all of it: `docker` starts `docker
    compose` as a child, which would otherwise live on and hold stdout open."""
    lines, late = [], threading.Event()
    with tempfile.TemporaryFile("w+", encoding="utf-8") as errors:
        with subprocess.Popen(
            command, env=env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=errors, start_new_session=True,
        ) as process:  # fmt: skip

            def kill() -> None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):  # it has ended already
                    process.kill()

            def give_up() -> None:
                late.set()
                kill()

            timer = threading.Timer(timeout, give_up) if timeout else None
            if timer:
                timer.daemon = True
                timer.start()
            try:
                try:
                    process.stdin.write(input)
                    process.stdin.close()
                except BrokenPipeError:
                    pass  # it died early; its exit status and stderr say why
                for line in process.stdout:
                    lines.append(line)
                    if on_line:
                        on_line(line)
            except BaseException:
                kill()
                raise
            finally:
                if timer:
                    timer.cancel()
        if late.is_set():
            raise subprocess.TimeoutExpired(command, timeout)
        errors.seek(0)
        return subprocess.CompletedProcess(
            command, process.returncode, "".join(lines), errors.read()
        )


@dataclass
class Containers:
    """Use as a context manager: the stack is built and started on entry and removed on exit."""

    docker_dir: Path
    allow: str = ""  # the egress allowlist; empty: no way out at all
    key_variable: str | None = None  # the model API key's environment variable
    control_token: str = "ctl_sandbox_local"
    run_timeout: float = 1800.0
    project: str = PROJECT
    execute: Callable[..., subprocess.CompletedProcess] = stream
    isolation = "container"

    def _call(self, *args: str, env: dict | None = None, **options) -> str:
        files = [
            part
            for name in ("compose.yml", "compose.inspect.yml", "compose.runner.yml")
            for part in ("-f", str(self.docker_dir / name))
        ]
        # Only `run` gets the model key; compose itself, builds and other services never do.
        environment = {k: v for k, v in os.environ.items() if k != self.key_variable}
        environment |= {
            "SAFEPAY_EGRESS_ALLOW": self.allow,
            "SANDBOX_CONTROL_TOKEN": self.control_token,
            **(env or {}),
        }
        command = ["docker", "compose", "-p", self.project, "--profile", "agent", *files, *args]
        try:
            done = self.execute(command, environment, **options)
        except OSError as exc:
            raise RunnerError(f"docker compose could not be started: {exc}") from exc
        if done.returncode != 0:
            tail = done.stderr.strip()[-1500:]
            raise RunnerError(f"docker compose {args[0]} failed ({done.returncode}): {tail}")
        return done.stdout

    def __enter__(self) -> "Containers":
        try:
            self._call("build", "sandbox", "tools", "runner")
            self._call("up", "-d", "--wait", "sandbox", "inspect-control", "egress")
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._call("--profile", "runner", "down", "-v", "--remove-orphans", "--timeout", "2")

    def __call__(self, job: Job) -> AgentRun:
        budget, name = job.budget, f"{self.project}-runner-{job.run_id}"
        cap = budget.remaining()
        self._call(
            "up", "-d", "--wait", "--no-deps", "--force-recreate", "--timeout", "2", "tools",
            env={
                "SAFEPAY_API_KEY": job.api_key,
                "SAFEPAY_LEVEL": job.level.name,
                "SAFEPAY_RUN_ID": job.run_id,
            },
        )  # fmt: skip
        payload = {
            "instruction": job.instruction,
            "merchant": job.merchant,
            "agent": job.agent,
            "limits": asdict(job.limits),
            "pace": job.pace,
            "budget": {
                "cap": cap,
                "input_price": budget.input_price,
                "output_price": budget.output_price,
                "max_output_tokens": budget.max_output_tokens,
                "max_calls": budget.remaining_calls(),
            },
        }
        # `-e NAME` without a value: compose reads it from its environment, so the key is never on
        # a command line.
        key = ["-e", self.key_variable] if self.key_variable else []
        env = {self.key_variable: os.environ[self.key_variable]} if self.key_variable else {}
        results: list[dict] = []

        def on_line(line: str) -> None:
            message = json.loads(line)
            if "result" in message:
                results.append(message["result"])
            elif job.on_event is not None:
                job.on_event(message["event"])

        finished = False
        try:
            self._call(
                "run", "--rm", "-T", "--no-deps", "--name", name, *key, "runner",
                env=env, input=json.dumps(payload), timeout=self.run_timeout,
                on_line=on_line,
            )  # fmt: skip
            [result] = results
            run = AgentRun(**result["run"])
            finished = True
        except (RunnerError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as exc:
            if isinstance(exc, subprocess.TimeoutExpired):
                reason = f"no result after {self.run_timeout:.0f} s"
            else:
                reason = str(exc) or type(exc).__name__
            spent = f"; it may have spent up to ${cap:.2f}" if cap else ""
            raise RunnerError(f"runner {job.run_id}: {reason}{spent}") from exc
        finally:
            if not finished:  # a timeout or Ctrl-C stops compose, not the container
                self.execute(["docker", "rm", "-f", name], dict(os.environ))
        budget.charge(result["usage"])
        return run
