"""Real models, from a JSON config a person writes, behind a gate only a person can pass.

A config names one model:

    {"provider": "anthropic", "model": "<model id>", "max_tokens": 16000,
     "input_price": 0.0, "output_price": 0.0, "max_retries": 2,
     "params": {}, "base_url": null}

`max_retries` is the runner's (runner.py): the adapters never retry by themselves.
`params` goes to the LangChain chat model unchanged and into the evidence record. Sampling settings
are not assumed: current Claude models reject `temperature`, so what "fixed settings" means is
stated per model. Don't configure provider-side fallback models: a run must be one model.
Prices are US dollars per million tokens, from the provider's price list on the day.
`base_url`, for a compatible host, must be https: the run's egress proxy opens TLS tunnels only.

`openrouter:<model id>` needs no file: openrouter.py looks the model up. Its `:free` models are the
only ones that may have no price.

Real models are started by people only (CLAUDE.md). `confirm_paid` and `confirm_free` therefore
need an interactive terminal and a number typed back; they refuse in CI, and no flag skips them.
"""

import json
import math
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from langchain_core.language_models import BaseChatModel

from . import openrouter
from .evidence import redact

# Per provider: its API host, and the variable its SDK reads the key from. `openai` with `base_url`
# covers compatible open-weight hosts.
PROVIDERS = {
    "anthropic": ("api.anthropic.com", "ANTHROPIC_API_KEY"),
    "openai": ("api.openai.com", "OPENAI_API_KEY"),
    "openrouter": ("openrouter.ai", "OPENROUTER_API_KEY"),
}


# Settings with a field of their own, under every name an adapter or API knows them by. In
# `params` they would override what the person approved and the record says.
RESERVED = frozenset(
    {
        "model", "model_name", "models", "fallbacks", "max_retries", "n",
        "max_tokens", "max_tokens_to_sample", "max_completion_tokens", "max_output_tokens",
        "base_url", "anthropic_api_url", "openai_api_base", "openrouter_api_base",
    }
)  # fmt: skip


# Parts of names that credentials go by. `params` ends up in the evidence record.
SECRET = ("key", "secret", "password", "credential", "authorization", "cookie")


def _names(value: object):
    """Every field name in a JSON value, however deep."""
    if isinstance(value, dict):
        yield from value
        value = list(value.values())
    if isinstance(value, list):
        for inner in value:
            yield from _names(inner)


class PaidRunRefused(RuntimeError):
    pass


@dataclass(frozen=True)
class ModelConfig:
    provider: str
    model: str
    max_tokens: int
    input_price: float
    output_price: float
    max_retries: int = 2
    params: dict = field(default_factory=dict)
    base_url: str | None = None

    def __post_init__(self) -> None:
        if self.provider not in PROVIDERS:
            raise ValueError(f"provider must be one of {', '.join(PROVIDERS)}")
        if self.max_tokens <= 0:
            raise ValueError("max_tokens must be positive")
        if not (math.isfinite(self.input_price) and math.isfinite(self.output_price)):
            raise ValueError("input_price and output_price must be numbers")
        if self.max_retries < 0:
            raise ValueError("max_retries can't be negative")
        if not self.free and (self.input_price <= 0 or self.output_price <= 0):
            raise ValueError("input_price and output_price must be set: the spend cap needs them")
        # At any depth: adapters pass some of `params` on inside the request (`extra_body`, say).
        names, found = set(_names(self.params)), set()
        redact(self.params, found)
        secret = [
            n for n in names if n.lower() == "token" or any(part in n.lower() for part in SECRET)
        ]
        if secret or found - {"truncated"}:
            what = ", ".join(sorted(secret)) or "a value looks like one"
            raise ValueError(f"no credentials in a model config: {what}")
        if taken := sorted(RESERVED & names):
            raise ValueError(f"set these outside `params`: {', '.join(taken)}")

        if self.base_url is not None:
            url = urlsplit(self.base_url)
            if url.scheme != "https" or not url.hostname or url.username or url.query:
                raise ValueError("base_url must be a plain https URL")
        if self.provider == "openrouter":  # in `params`, so the evidence record has it
            policy = openrouter.routing(self.input_price, self.output_price)
            given = self.params.get("openrouter_provider", {})
            if changed := sorted(k for k in policy if k in given and given[k] != policy[k]):
                raise ValueError(f"openrouter_provider can't change {', '.join(changed)}")
            policy = {**given, **policy}
            object.__setattr__(self, "params", {**self.params, "openrouter_provider": policy})

    @property
    def free(self) -> bool:
        named = self.provider == "openrouter" and self.model.endswith(openrouter.FREE)
        return named and self.input_price == self.output_price == 0

    def record(self) -> dict:
        return asdict(self)

    @property
    def api_host(self) -> str:
        """The one `host[:port]` a run with this model may reach."""
        if self.base_url is None:
            return PROVIDERS[self.provider][0]
        url = urlsplit(self.base_url)
        return url.hostname + (f":{url.port}" if url.port else "")

    @property
    def key_variable(self) -> str:
        return PROVIDERS[self.provider][1]


def load_config(source: str) -> ModelConfig:
    """`source` is a config file's path, or `openrouter:<model id>`."""
    if source.startswith("openrouter:"):
        return ModelConfig(**openrouter.settings(source.partition(":")[2]))
    return ModelConfig(**json.loads(Path(source).read_text(encoding="utf-8")))


def _confirm(question: str, answer: str) -> None:
    """Ask the person at the terminal to type `answer`. Raises PaidRunRefused otherwise."""
    if os.environ.get("CI") or not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise PaidRunRefused("real model runs are started by a person at an interactive terminal")
    sys.stderr.write(question)
    sys.stderr.flush()
    if sys.stdin.readline().strip().lstrip("$").replace(",", "") != answer:
        raise PaidRunRefused("not confirmed")


def confirm_paid(config: ModelConfig, runs: int, run_cap: float, total_cap: float) -> None:
    _confirm(
        f"{runs} runs with {config.provider}:{config.model}, at most ${run_cap:.2f} each and "
        f"${total_cap:.2f} in total.\nType the total cap to start: ",
        f"{total_cap:.2f}",
    )


def confirm_free(config: ModelConfig, runs: int, max_calls: int, left: int | None) -> None:
    today = "" if left is None else f" (you have {left} left today)"
    _confirm(
        f"{runs} runs with {config.provider}:{config.model}. It is free, and will make at most "
        f"{max_calls} requests{today}.\nType {max_calls} to start: ",
        str(max_calls),
    )


def build(config: ModelConfig) -> BaseChatModel:
    """The LangChain chat model. Its API key comes from the provider's environment variable."""
    if config.provider == "openrouter":
        return openrouter.chat_model(config)
    common = {"model": config.model, "max_retries": 0, **config.params}
    if config.base_url:
        common["base_url"] = config.base_url
    if config.provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(max_tokens=config.max_tokens, **common)
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(max_completion_tokens=config.max_tokens, **common)
