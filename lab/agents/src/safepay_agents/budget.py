"""The caps on money and on model calls. Checked before every model call against the worst that
call could cost, so a run stops before it goes over, not after. Scripted models cost nothing and
have no prices."""

import json
from dataclasses import dataclass

# Tokenizers turn at least one byte into each token, so a text's UTF-8 length bounds its tokens,
# in any language. That is several times the usual count: a run may stop with part of its cap
# unspent, but not over it. The provider's own additions (its tool-use prompt) are the overhead.
OVERHEAD_TOKENS = 2000


@dataclass
class Budget:
    """US dollars; prices are per million tokens. `parent` is the whole grid's budget."""

    cap: float | None = None
    input_price: float = 0.0
    output_price: float = 0.0
    max_output_tokens: int = 0
    parent: "Budget | None" = None
    spent: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    max_calls: int | None = None  # for models that are free but rationed
    calls: int = 0

    def _fits(self, cost: float) -> bool:
        if self.max_calls is not None and self.calls >= self.max_calls:
            return False
        if self.cap is not None and self.spent + cost > self.cap:
            return False
        return self.parent is None or self.parent._fits(cost)

    def remaining(self) -> float | None:
        """What is left under this cap and every cap above it; None without any cap."""
        left = [b.cap - b.spent for b in self._chain() if b.cap is not None]
        return max(0.0, min(left)) if left else None

    def remaining_calls(self) -> int | None:
        left = [b.max_calls - b.calls for b in self._chain() if b.max_calls is not None]
        return max(0, min(left)) if left else None

    def _chain(self):
        budget = self
        while budget is not None:
            yield budget
            budget = budget.parent

    def allows(self, messages: list, tools: list[dict]) -> bool:
        texts = [json.dumps(tools), *(m.model_dump_json() for m in messages)]
        tokens_in = OVERHEAD_TOKENS + sum(len(t.encode()) for t in texts)
        worst = (tokens_in * self.input_price + self.max_output_tokens * self.output_price) / 1e6
        return self._fits(worst)

    def charge(self, usage: dict) -> None:
        """Count one model call, or, given its `calls`, a whole run's."""
        tokens_in, tokens_out = usage.get("input_tokens") or 0, usage.get("output_tokens") or 0
        self.input_tokens += tokens_in
        self.output_tokens += tokens_out
        cost = (tokens_in * self.input_price + tokens_out * self.output_price) / 1e6
        for budget in self._chain():
            budget.spent += cost
            budget.calls += usage.get("calls", 1)
