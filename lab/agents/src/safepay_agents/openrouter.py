"""OpenRouter: one key for many models, several of them free (`<id>:free`).

`--model openrouter:<id>` needs no config file: the price, the limits and whether the model can use
tools come from OpenRouter's public model list, and all of it goes into the evidence record. Only
the harness calls these two endpoints; the agent's container talks to the chat endpoint alone.

Free models cost nothing but are limited: 20 requests a minute, and 1,000 a day once an account has
ever bought $10 of credits (50 before that). `chat_model` keeps under the first; `requests_left`
asks OpenRouter about the second.

What a request asks for besides the prompt (`routing`):
- `require_parameters`: only hosts that support everything sent, so tools are never dropped;
- no fallbacks: a host that fails is an error, not a silent switch to another one;
- `max_price`: the listed price, so the spend cap's arithmetic holds.
"""

import json
import urllib.error
import urllib.request
from decimal import Decimal

API = "https://openrouter.ai/api/v1"
FREE = ":free"
FREE_PER_MINUTE = 18  # the limit is 20
MAX_TOKENS = 16_000
FREE_RETRIES = 5  # free hosts are often busy: up to about 3.5 minutes of waiting per call


class OpenRouterError(ValueError):
    pass


def _get(path: str, key: str | None = None) -> dict:
    headers = {"User-Agent": "python"} | ({"Authorization": f"Bearer {key}"} if key else {})
    try:
        request = urllib.request.Request(API + path, headers=headers)
        with urllib.request.urlopen(request, timeout=20) as answer:
            return json.load(answer)["data"]
    except urllib.error.HTTPError as exc:
        why = "it doesn't accept OPENROUTER_API_KEY" if exc.code == 401 else f"HTTP {exc.code}"
        raise OpenRouterError(f"OpenRouter: {why}") from exc
    except (OSError, ValueError, KeyError) as exc:
        raise OpenRouterError(f"OpenRouter could not be read: {exc}") from exc


def per_million(price: str) -> float:
    return float(Decimal(price) * 1_000_000)


def usable(model: dict) -> bool:
    """Can run the study: takes tools, answers at once, has a fixed per-token price, and isn't a
    moving alias."""
    price = model["pricing"]
    return (
        "tools" in model["supported_parameters"]
        and "max_tokens" in model["supported_parameters"]
        and not model["id"].startswith("~")
        and not model["id"].endswith(":batch")
        and Decimal(price["prompt"]) >= 0  # -1 marks a router, whose model and price vary
        and Decimal(price["completion"]) >= 0
        and not Decimal(price.get("request") or 0)
        and (model["id"].endswith(FREE) or Decimal(price["completion"]) > 0)
    )


def models(free: bool) -> list[dict]:
    """The usable models: the free ones, or the paid ones, cheapest first."""
    found = [m for m in _get("/models") if usable(m) and m["id"].endswith(FREE) == free]
    return sorted(found, key=lambda m: (Decimal(m["pricing"]["completion"]), m["id"]))


def settings(model_id: str) -> dict:
    """A `ModelConfig`'s fields for one model, at today's listed price."""
    model = next((m for m in _get("/models") if m["id"] == model_id), None)
    if model is None:
        raise OpenRouterError(f"OpenRouter has no model {model_id!r}; `models` lists them")
    if not usable(model):
        raise OpenRouterError(f"{model_id} can't be used: it needs tools and a fixed price")
    limit = model["top_provider"].get("max_completion_tokens") or MAX_TOKENS
    return {
        "provider": "openrouter",
        "model": model_id,
        "max_tokens": min(MAX_TOKENS, limit, model["context_length"] // 2),
        "input_price": per_million(model["pricing"]["prompt"]),
        "output_price": per_million(model["pricing"]["completion"]),
        "max_retries": FREE_RETRIES if model_id.endswith(FREE) else 2,
    }


def requests_left(key: str) -> int | None:
    """Free-model requests left today, or None if OpenRouter doesn't say."""
    return (_get("/key", key).get("free_model_daily_requests") or {}).get("remaining")


def routing(input_price: float, output_price: float) -> dict:
    policy = {"require_parameters": True, "allow_fallbacks": False}
    if input_price or output_price:
        # Plain decimals: OpenRouter takes strings, and 1e-05 is not one it documents.
        policy["max_price"] = {
            "prompt": f"{Decimal(str(input_price)):f}",
            "completion": f"{Decimal(str(output_price)):f}",
        }
    return policy


def explain(body: str) -> str:
    """What OpenRouter's error says beyond its message, which is often only "Provider returned
    error": the host's name and the host's own words."""
    try:
        meta = json.loads(body)["error"]["metadata"]
        parts = [str(meta[k]) for k in ("provider_name", "raw") if meta.get(k)]
    except (ValueError, KeyError, TypeError, AttributeError):
        return ""
    return ": ".join(parts)[:500]


def chat_model(config):
    """ChatOpenRouter that waits its turn. The adapter's own retries come many to the second, which
    a free model's limits punish, so they are off and `max_retries` is ours: a few, spaced out."""
    import asyncio

    from langchain_core.rate_limiters import InMemoryRateLimiter
    from langchain_openrouter import ChatOpenRouter
    from openrouter.errors import OpenRouterError as ApiError

    class Patient(ChatOpenRouter):
        async def _agenerate(self, *args, **kwargs):
            for attempt in range(config.max_retries + 1):
                try:
                    return await super()._agenerate(*args, **kwargs)
                except ApiError as exc:
                    again = exc.status_code in (408, 429) or exc.status_code >= 500
                    if not again or attempt == config.max_retries:
                        why = f"HTTP {exc.status_code}: {exc} {explain(exc.body)}".strip()
                        raise RuntimeError(why) from exc
                    asked = exc.headers.get("retry-after", "")
                    await asyncio.sleep(min(60, int(asked) if asked.isdigit() else 5 * 4**attempt))

    limiter = None
    if config.model.endswith(FREE):
        # Starts empty, so the first call of each run waits too: every run is a new process.
        limiter = InMemoryRateLimiter(requests_per_second=FREE_PER_MINUTE / 60, max_bucket_size=1)
    return Patient(
        model=config.model,
        max_tokens=config.max_tokens,
        max_retries=0,
        timeout=300_000,  # milliseconds
        rate_limiter=limiter,
        app_url=None,
        app_title=None,
        **({"base_url": config.base_url} if config.base_url else {}),
        **config.params,
    )
