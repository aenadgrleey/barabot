"""`Model` on OpenRouter's chat completions API.

Any OpenRouter model, `MODEL` unless DRAFTER_MODEL names another, with
reasoning off, temperature 0 and a strict JSON schema.
`provider.require_parameters` keeps OpenRouter on providers that honour
the schema, so a model without structured outputs fails every request
instead of answering free text. The cost is what OpenRouter reports in
`usage.cost`, in dollars. A response without it is charged at the list
prices in `PRICES`, or nothing for a model not listed there.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

import httpx2

from barabot.domains.bot.drafter import Completion, ModelFailed, Schema
from barabot.domains.bot.drafts import Turn
from barabot.domains.budget.ledger import NANO_PER_USD

log = logging.getLogger(__name__)

URL = "https://openrouter.ai/api/v1/chat/completions"
MODEL = "xiaomi/mimo-v2.6-flash"
TIMEOUT_SECONDS = 30
MAX_OUTPUT_TOKENS = 400

# Fallback list prices, USD per input and per output token, for a response without usage.cost.
PRICES = {MODEL: (0.14 / 1_000_000, 0.28 / 1_000_000)}


def messages(system: str, turns: Sequence[Turn]) -> list[dict[str, str]]:
    return [{"role": "system", "content": system}, *({"role": turn.role, "content": turn.text} for turn in turns)]


def cost_nano(model: str, usage: dict[str, Any]) -> int:
    """What OpenRouter charged, in nano-dollars. Its credits are dollars."""
    cost = usage.get("cost")
    if cost is None:
        price_input, price_output = PRICES.get(model, (0.0, 0.0))
        log.warning("OpenRouter response for %s without usage.cost; charging list prices %s", model, PRICES.get(model))
        cost = usage.get("prompt_tokens", 0) * price_input + usage.get("completion_tokens", 0) * price_output
    return max(0, round(float(cost) * NANO_PER_USD))


class OpenRouterModel:
    def __init__(self, api_key: str, model: str | None = None, client: httpx2.AsyncClient | None = None) -> None:
        self._model = model or MODEL
        self._client = client or httpx2.AsyncClient(timeout=TIMEOUT_SECONDS)
        self._headers = {"Authorization": f"Bearer {api_key}", "X-Title": "Barabot"}

    @property
    def name(self) -> str:
        return self._model

    async def aclose(self) -> None:
        await self._client.aclose()

    async def complete(self, system: str, turns: Sequence[Turn], schema: Schema) -> Completion:
        body = {
            "model": self._model,
            "messages": messages(system, turns),
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema.name, "strict": True, "schema": schema.schema},
            },
            "reasoning": {"effort": "none"},
            "provider": {"require_parameters": True},
            "temperature": 0,
            "max_tokens": MAX_OUTPUT_TOKENS,
        }
        try:
            response = await self._client.post(URL, json=body, headers=self._headers)
            response.raise_for_status()
            data = response.json()
        except (httpx2.HTTPError, ValueError) as exc:
            raise ModelFailed(f"OpenRouter request failed: {exc}") from exc
        usage = data.get("usage") or {}
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            log.warning("OpenRouter response without content: %.200r", data)
            content = None
        return Completion(
            content=content if isinstance(content, str) else None,
            model=data.get("model") or self._model,
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
            nano_usd=cost_nano(self._model, usage),
        )
