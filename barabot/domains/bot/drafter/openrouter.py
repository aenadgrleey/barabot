"""`Model` and the agent's `ToolModel` on OpenRouter's chat completions API.

Any OpenRouter model, `MODEL` unless DRAFTER_MODEL names another, with
reasoning at DRAFTER_REASONING, `REASONING` by default, at most
DRAFTER_MAX_TOKENS output tokens, `MAX_OUTPUT_TOKENS` by default,
temperature 0 and a strict JSON schema. On mimo, minimal reasoning passed 2 to 3 more of the
66 bench cases than none, at about 0.6 s more per draft; higher efforts
think no longer and do no better.
`provider.require_parameters` keeps OpenRouter on providers that honour
the schema, so a model without structured outputs fails every request
instead of answering free text. The cost is what OpenRouter reports in
`usage.cost`, in dollars. A response without it is charged at the list
prices in `PRICES`, or nothing for a model not listed there.

`respond` is the agent's request (barabot/domains/agent): the same
client, key, reasoning, token cap and `require_parameters`, with the MCP
connector's tools instead of a schema, so OpenRouter only picks providers
that support tool calling. The agent's instance is a second
`OpenRouterModel` with AGENT_MODEL, AGENT_REASONING and AGENT_MAX_TOKENS.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

import httpx2

from barabot.domains.agent.model import Message, Reply, ToolCall, ToolSpec
from barabot.domains.bot.drafter import Completion, ModelFailed, Schema
from barabot.domains.bot.drafts import Turn
from barabot.domains.budget.ledger import NANO_PER_USD

log = logging.getLogger(__name__)

URL = "https://openrouter.ai/api/v1/chat/completions"
MODEL = "xiaomi/mimo-v2.6-flash"
TIMEOUT_SECONDS = 30
REASONING = "minimal"
MAX_OUTPUT_TOKENS = 2000  # reasoning counts too; mimo at any effort writes about 110 tokens in all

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
    def __init__(
        self,
        api_key: str,
        model: str | None = None,
        client: httpx2.AsyncClient | None = None,
        *,
        reasoning: str | None = None,
        max_tokens: int | None = None,
    ) -> None:
        self._model = model or MODEL
        self._reasoning = reasoning or REASONING
        self._max_tokens = max_tokens or MAX_OUTPUT_TOKENS
        self._client = client or httpx2.AsyncClient(timeout=TIMEOUT_SECONDS)
        self._headers = {"Authorization": f"Bearer {api_key}", "X-Title": "Barabot"}

    @property
    def name(self) -> str:
        return self._model

    async def aclose(self) -> None:
        await self._client.aclose()

    def body(self, system: str, turns: Sequence[Turn], schema: Schema) -> dict[str, Any]:
        """The request. Every parameter here is required of the provider, see the module docstring."""
        return {
            "model": self._model,
            "messages": messages(system, turns),
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema.name, "strict": True, "schema": schema.schema},
            },
            "reasoning": {"effort": self._reasoning},
            "provider": {"require_parameters": True},
            "temperature": 0,
            "max_tokens": self._max_tokens,
        }

    async def complete(self, system: str, turns: Sequence[Turn], schema: Schema) -> Completion:
        data = await self._post(self.body(system, turns, schema))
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

    def tools_body(self, system: str, history: Sequence[Message], tools: Sequence[ToolSpec]) -> dict[str, Any]:
        """The agent's request: the conversation and the tools, the model decides whether to call one."""
        return {
            "model": self._model,
            "messages": [{"role": "system", "content": system}, *history],
            "tools": [
                {
                    "type": "function",
                    "function": {"name": tool.name, "description": tool.description, "parameters": tool.parameters},
                }
                for tool in tools
            ],
            "tool_choice": "auto",
            "reasoning": {"effort": self._reasoning},
            "provider": {"require_parameters": True},
            "temperature": 0,
            "max_tokens": self._max_tokens,
        }

    async def respond(self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Reply:
        data = await self._post(self.tools_body(system, messages, tools))
        usage = data.get("usage") or {}
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            log.warning("OpenRouter response without a message: %.200r", data)
            message = {}
        content = message.get("content") if isinstance(message, dict) else None
        calls = message.get("tool_calls") if isinstance(message, dict) else None
        return Reply(
            content=content if isinstance(content, str) and content.strip() else None,
            tool_calls=tuple(call for call in map(_tool_call, calls if isinstance(calls, list) else ()) if call),
            model=data.get("model") or self._model,
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
            nano_usd=cost_nano(self._model, usage),
        )

    async def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await self._client.post(URL, json=body, headers=self._headers)
            response.raise_for_status()
            data = response.json()
        except (httpx2.HTTPError, ValueError) as exc:
            raise ModelFailed(f"OpenRouter request failed: {exc}") from exc
        if not isinstance(data, dict):
            raise ModelFailed(f"OpenRouter answered {type(data).__name__}, not an object")
        return data


def _tool_call(raw: object) -> ToolCall | None:
    """A tool call in the chat completions format; None for anything malformed."""
    if not isinstance(raw, dict):
        return None
    function = raw.get("function")
    if not isinstance(function, dict) or not isinstance(function.get("name"), str):
        return None
    arguments = function.get("arguments")
    return ToolCall(
        id=str(raw.get("id") or function["name"]),
        name=function["name"],
        arguments=arguments if isinstance(arguments, str) else "{}",
    )
