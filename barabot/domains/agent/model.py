"""What the agent needs from a chat model: one request with tools, one reply.

Messages are in the chat completions format every provider on OpenRouter
speaks, as plain dicts, because that is also how the conversation is
stored (`history.py`):

    {"role": "user", "content": "..."}
    {"role": "assistant", "content": "..." | None, "tool_calls": [{"id", "type": "function",
        "function": {"name", "arguments": "<JSON text>"}}]}
    {"role": "tool", "tool_call_id": "...", "content": "..."}

`barabot.domains.bot.drafter.openrouter.OpenRouterModel` implements
`ToolModel` next to the drafter's `Model`, on the same client and key.
A provider failure raises the drafter's `ModelFailed`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

Message = dict[str, Any]


@dataclass(frozen=True)
class ToolSpec:
    """A tool as the model sees it: the MCP server's own name, description and input schema."""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str  # JSON text, as the model wrote it

    def to_message(self) -> dict[str, Any]:
        return {"id": self.id, "type": "function", "function": {"name": self.name, "arguments": self.arguments}}


@dataclass(frozen=True)
class Reply:
    """One answer of the model and what it cost: text, tool calls, or both."""

    content: str | None
    tool_calls: tuple[ToolCall, ...]
    model: str  # the model that answered, as the provider names it
    input_tokens: int
    output_tokens: int
    nano_usd: int

    def to_message(self) -> Message:
        message: Message = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            message["tool_calls"] = [call.to_message() for call in self.tool_calls]
        return message


class ToolModel(Protocol):
    @property
    def name(self) -> str: ...

    async def respond(self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Reply:
        """The next assistant message after `messages`. Raises ModelFailed."""
        ...

    async def aclose(self) -> None: ...
