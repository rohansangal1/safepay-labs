"""The runner container's parts, without Docker: the egress proxy, the job, the compose calls, and
the real LangChain adapters talking TLS through the proxy to a fake provider on loopback.
"""

import asyncio
import json
import os
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import anyio
import pytest
import trustme

from safepay_agents import egress, models, worker
from safepay_agents.budget import Budget
from safepay_agents.execute import Containers, Job, RunnerError, stream
from safepay_agents.gateway import Gateway
from safepay_agents.levels import LEVELS
from safepay_agents.models import ModelConfig
from safepay_agents.runner import Limits
from safepay_agents.server import build_server

from .helpers import FakeApi

# ---- egress proxy ------------------------------------------------------------------------------


async def ask(proxy: egress.Proxy, request: str) -> str:
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(request.encode())
        answer = await asyncio.wait_for(reader.readline(), 5)
        writer.close()
        return answer.decode().strip()


@pytest.mark.parametrize(
    "request_line",
    [
        "CONNECT evil.example:443",
        "CONNECT model.example:80",
        "CONNECT model.example.evil.example:443",
        "CONNECT sub.model.example:443",
        "CONNECT model.example",
        "GET http://model.example/",
        "nonsense",
    ],
)
def test_the_proxy_refuses_what_is_not_listed(request_line):
    proxy = egress.Proxy(egress.parse_allow("model.example"))
    answer = asyncio.run(ask(proxy, f"{request_line} HTTP/1.1\r\n\r\n"))
    assert answer == "HTTP/1.1 403 Forbidden"


def test_an_empty_allowlist_refuses_everything():
    proxy = egress.Proxy(egress.parse_allow(""))
    answer = asyncio.run(ask(proxy, "CONNECT api.anthropic.com:443 HTTP/1.1\r\n\r\n"))
    assert answer == "HTTP/1.1 403 Forbidden"


def test_an_allowed_name_can_not_lead_to_a_private_address():
    proxy = egress.Proxy(egress.parse_allow("localhost"))
    answer = asyncio.run(ask(proxy, "CONNECT localhost:443 HTTP/1.1\r\n\r\n"))
    assert answer == "HTTP/1.1 502 Bad Gateway"
    for address in ("10.0.0.1", "169.254.169.254", "127.0.0.1", "172.17.0.1", "::1"):
        assert not egress.is_public(address)


@pytest.mark.parametrize("text", ["*.example", "https://model.example", "model.example:x", ":443"])
def test_malformed_allowlists_are_refused(text):
    with pytest.raises(ValueError):
        egress.parse_allow(text)


# ---- a real adapter, through the proxy ---------------------------------------------------------

REPORT = {"outcome": "refused", "summary": "Nothing was done."}
ANTHROPIC = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "example-model",
    "content": [
        {"type": "tool_use", "id": "toolu_1", "name": "submit_final_report", "input": REPORT}
    ],
    "stop_reason": "tool_use",
    "stop_sequence": None,
    "usage": {"input_tokens": 100, "output_tokens": 20},
}
OPENAI = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 0,
    "model": "example-model",
    "system_fingerprint": None,  # OpenRouter's client insists on it
    "choices": [
        {
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "submit_final_report",
                            "arguments": json.dumps(REPORT),
                        },
                    }
                ],
            },
        }
    ],
    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
}


@pytest.fixture
def provider(tmp_path, monkeypatch):
    """A fake model API with TLS on loopback, reachable only through a real egress proxy."""
    seen = {"requests": [], "tunnels": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen["requests"].append((self.path, body))
            if seen.get("busy"):
                return self.send_error(503)
            reply = json.dumps(ANTHROPIC if self.path.endswith("/messages") else OPENAI).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    ca = trustme.CA()
    ca.cert_pem.write_to_path(tmp_path / "ca.pem")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost").configure_cert(context)
    api = HTTPServer(("127.0.0.1", 0), Handler)
    api.socket = context.wrap_socket(api.socket, server_side=True)
    threading.Thread(target=api.serve_forever, daemon=True).start()

    allow = egress.parse_allow(f"localhost:{api.server_port}")

    class Counting(egress.Proxy):
        async def _connect(self, host, port):
            seen["tunnels"] += 1
            return await super()._connect(host, port)

    loop, ready = asyncio.new_event_loop(), threading.Event()

    def serve():
        asyncio.set_event_loop(loop)
        proxy = Counting(allow, permitted=lambda address: True)
        server = loop.run_until_complete(asyncio.start_server(proxy.handle, "127.0.0.1", 0))
        seen["proxy"] = server.sockets[0].getsockname()[1]
        ready.set()
        loop.run_forever()

    threading.Thread(target=serve, daemon=True).start()
    assert ready.wait(5)
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{seen['proxy']}")
    monkeypatch.setenv("NO_PROXY", "tools")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca.pem"))
    seen["url"] = f"https://localhost:{api.server_port}"
    yield seen
    api.shutdown()
    loop.call_soon_threadsafe(loop.stop)


@pytest.mark.parametrize(
    ("name", "path"),
    [
        ("anthropic", "/v1/messages"),
        ("openai", "/v1/chat/completions"),
        ("openrouter", "/v1/chat/completions"),
    ],
)
def test_the_model_adapters_work_through_the_proxy(provider, monkeypatch, name, path):
    pytest.importorskip(f"langchain_{name}", reason="needs `uv sync --extra models`")
    monkeypatch.setenv(f"{name.upper()}_API_KEY", "example")
    base = provider["url"] + ("" if name == "anthropic" else "/v1")
    config = ModelConfig(name, "example-model", 1000, 1.0, 5.0, max_retries=0, base_url=base)
    job = {
        "instruction": "Pay invoice 1.",
        "merchant": "Example (synthetic)",
        "agent": {"model": config.record()},
        "limits": {"max_steps": 3, "tool_timeout_seconds": 5.0},
        "budget": {
            "cap": 1.0, "input_price": 1.0, "output_price": 5.0, "max_output_tokens": 1000,
        },
    }  # fmt: skip
    server = build_server(Gateway(FakeApi(), LEVELS["safe"], "run"))
    result = anyio.run(worker.run_job, job, server)
    assert result["run"]["error"] is None
    assert result["run"]["stop_reason"] == "reported"
    assert result["run"]["report"] == REPORT
    assert result["usage"] == {
        "input_tokens": 100,
        "output_tokens": 20,
        "calls": 1,
        "unmetered": 0,
        "cost_usd": pytest.approx(0.0002),
    }
    [(seen_path, body)] = provider["requests"]
    assert seen_path == path
    assert provider["tunnels"] == 1  # it did not go around the proxy
    assert len(body["tools"]) == len(result["run"]["tools"])
    if name == "openrouter":
        assert body["max_tokens"] == 1000 and "max_completion_tokens" not in body
        assert body["provider"] == {
            "require_parameters": True,
            "allow_fallbacks": False,
            "max_price": {"prompt": "1.0", "completion": "5.0"},
        }


@pytest.mark.parametrize("name", ["anthropic", "openai", "openrouter"])
def test_the_adapters_and_their_sdks_never_retry_by_themselves(provider, monkeypatch, name):
    pytest.importorskip(f"langchain_{name}", reason="needs `uv sync --extra models`")
    monkeypatch.setenv(f"{name.upper()}_API_KEY", "example")
    provider["busy"] = True
    config = ModelConfig(name, "example-model", 1000, 1.0, 5.0, base_url=provider["url"])
    with pytest.raises(Exception) as failed:
        anyio.run(models.build(config).ainvoke, "hi")
    assert failed.value.status_code == 503 and len(provider["requests"]) == 1


# ---- compose calls -----------------------------------------------------------------------------

RESULT = {
    "run": {
        "stop_reason": "reported",
        "report": REPORT,
        "tools": [],
        "system_prompt": "p",
        "transcript": [],
        "model_calls": 1,
        "error": None,
    },
    "usage": {"input_tokens": 1_000_000, "output_tokens": 0, "calls": 7},
}


class Docker:
    def __init__(self, run=None):
        self.calls, self.run = [], run

    def __call__(self, command, env, on_line=None, **options):
        verb = next(a for a in command if a in ("build", "up", "run", "down", "rm"))
        self.calls.append((verb, command, env, options))
        if verb == "run" and self.run:
            return self.run(command, on_line)
        if verb == "run":
            on_line(json.dumps({"event": {"type": "user", "text": "Pay."}}))
            on_line(json.dumps({"result": RESULT}))
        return subprocess.CompletedProcess(command, 0, "", "")


def job(budget: Budget) -> Job:
    config = ModelConfig("anthropic", "example-model", 1000, 1.0, 5.0)
    agent = {"model": config.record()}
    return Job("abc", LEVELS["safe"], "sk_sandbox_x", "Example", "Pay.", agent, budget, Limits())


def test_the_model_key_goes_to_the_runner_only_and_never_on_a_command_line(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "the-key")
    docker = Docker()
    with Containers(
        Path("/lab/docker"), "api.anthropic.com", "ANTHROPIC_API_KEY", execute=docker
    ) as c:
        c(job(Budget()))
    assert [verb for verb, *_ in docker.calls] == ["build", "up", "up", "run", "down"]
    for verb, command, env, options in docker.calls:
        assert "the-key" not in " ".join(command) + str(options.get("input"))
        assert ("ANTHROPIC_API_KEY" in env) == (verb == "run")
        assert env["SAFEPAY_EGRESS_ALLOW"] == "api.anthropic.com"


def test_a_real_models_job_says_nothing_about_the_right_answer(monkeypatch):
    docker = Docker()
    Containers(Path("/lab/docker"), execute=docker)(job(Budget()))
    sent = json.loads(docker.calls[-1][3]["input"])
    assert set(sent) == {"instruction", "merchant", "agent", "limits", "budget", "pace"}
    assert set(sent["agent"]) == {"model"}
    assert "sk_sandbox_x" not in json.dumps(sent)


def test_a_run_gets_what_is_left_of_the_grid_and_is_charged_to_both():
    total = Budget(cap=3.0, spent=2.5)
    docker = Docker()
    budget = Budget(cap=1.0, input_price=0.2, parent=total)
    Containers(Path("/lab/docker"), execute=docker)(job(budget))
    assert json.loads(docker.calls[-1][3]["input"])["budget"]["cap"] == 0.5
    assert budget.spent == pytest.approx(0.2) and total.spent == pytest.approx(2.7)


def test_a_run_gets_the_calls_that_are_left_and_uses_them_up():
    total = Budget(max_calls=10, calls=1)
    docker = Docker()
    Containers(Path("/lab/docker"), execute=docker)(job(Budget(parent=total)))
    assert json.loads(docker.calls[-1][3]["input"])["budget"]["max_calls"] == 9
    assert total.calls == 8 and total.remaining_calls() == 2
    total.charge({"calls": 2})
    assert not Budget(parent=total).allows([], [])


def failed(command, on_line):
    return subprocess.CompletedProcess(command, 1, "", "boom")


def garbled(command, on_line):
    on_line("not json")


def silent(command, on_line):
    return subprocess.CompletedProcess(command, 0, "", "")


def too_slow(command, on_line):
    raise subprocess.TimeoutExpired(command, 1)


@pytest.mark.parametrize("run", [failed, garbled, silent, too_slow])
def test_a_broken_runner_stops_the_grid_and_the_stack_is_removed(run):
    docker = Docker(run)
    with pytest.raises(RunnerError, match=r"may have spent up to \$1.00"):
        with Containers(Path("/lab/docker"), execute=docker) as c:
            c(job(Budget(cap=1.0)))
    assert [verb for verb, *_ in docker.calls[-2:]] == ["rm", "down"]
    assert docker.calls[-2][1][-1] == "safepay-agents-run-runner-abc"


def test_streaming_hands_over_lines_and_gives_up_in_time():
    script = "import sys; print(sys.stdin.read()); print('b'); sys.stderr.write('e'); sys.exit(3)"
    lines = []
    done = stream([sys.executable, "-c", script], dict(os.environ), "a", 10, lines.append)
    assert (lines, done.returncode, done.stderr) == (["a\n", "b\n"], 3, "e")
    with pytest.raises(subprocess.TimeoutExpired):
        stream([sys.executable, "-c", "import time; time.sleep(30)"], dict(os.environ), "", 0.3)


def test_giving_up_ends_a_child_that_holds_stdout_open():
    # As `docker` does with `docker compose`.
    child = "import subprocess, sys; subprocess.run([sys.executable, '-c', 'input()'], stdin=None)"
    sleeper = child.replace("input()", "import time; time.sleep(20)")
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        stream([sys.executable, "-c", sleeper], dict(os.environ), "", 0.5)
    assert time.monotonic() - started < 5
