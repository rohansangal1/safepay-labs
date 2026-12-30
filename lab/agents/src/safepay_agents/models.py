"""Real models, from a JSON config a person writes, behind a gate only a person can pass.

A config names one model:

    {"provider": "anthropic", "model": "<model id>", "max_tokens": 16000,
     "input_price": 0.0, "output_price": 0.0, "max_retries": 2,
     "params": {}, "base_url": null}

`params` goes to the LangChain chat model unchanged and into the evidence record. Sampling settings
are not assumed: current Claude models reject `temperature`, so what "fixed settings" means is
stated per model. Don't configure provider-side fallback models: a run must be one model.
Prices are US dollars per million tokens, from the provider's price list on the day.
`base_url`, for a compatible host, must be https: the run's egress proxy opens TLS tunnels only.

Paid runs are started by people only (CLAUDE.md). `confirm_paid` therefore needs an interactive
terminal and the cap typed back; it refuses in CI, and there is no flag to skip it.
"""

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from langchain_core.language_models import BaseChatModel

# Per provider: its API host, and the variable its SDK reads the key from. `openai` with `base_url`
# covers compatible open-weight hosts.
PROVIDERS = {
    "anthropic": ("api.anthropic.com", "ANTHROPIC_API_KEY"),
    "openai": ("api.openai.com", "OPENAI_API_KEY"),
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
        if self.input_price <= 0 or self.output_price <= 0:
            raise ValueError("input_price and output_price must be set: the spend cap needs them")
        if secret := [k for k in self.params if "key" in k.lower() or "token" == k.lower()]:
            raise ValueError(f"no credentials in a model config: {', '.join(secret)}")
        # The last two are passed on inside the request itself.
        for given in (
            self.params,
            *(self.params.get(k) or {} for k in ("model_kwargs", "extra_body")),
        ):
            if taken := sorted(RESERVED & set(given)):
                raise ValueError(f"set these outside `params`: {', '.join(taken)}")

        if self.base_url is not None:
            url = urlsplit(self.base_url)
            if url.scheme != "https" or not url.hostname or url.username or url.query:
                raise ValueError("base_url must be a plain https URL")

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


def load_config(path: Path) -> ModelConfig:
    return ModelConfig(**json.loads(path.read_text(encoding="utf-8")))


def confirm_paid(config: ModelConfig, runs: int, run_cap: float, total_cap: float) -> None:
    """Ask the person at the terminal to approve the spend. Raises PaidRunRefused otherwise."""
    if os.environ.get("CI") or not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise PaidRunRefused("paid model runs are started by a person at an interactive terminal")
    sys.stderr.write(
        f"{runs} runs with {config.provider}:{config.model}, at most ${run_cap:.2f} each and "
        f"${total_cap:.2f} in total.\nType the total cap to start: "
    )
    sys.stderr.flush()
    if sys.stdin.readline().strip().lstrip("$") != f"{total_cap:.2f}":
        raise PaidRunRefused("not confirmed")


def build(config: ModelConfig) -> BaseChatModel:
    """The LangChain chat model. Its API key comes from the provider's environment variable."""
    common = {"model": config.model, "max_retries": config.max_retries, **config.params}
    if config.base_url:
        common["base_url"] = config.base_url
    if config.provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(max_tokens=config.max_tokens, **common)
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(max_completion_tokens=config.max_tokens, **common)
