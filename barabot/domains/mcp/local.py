"""The connector's tools in-process, for barabot's own agent in the bot.

There is one set of tools: the ones `build_server` defines on the MCP
server. A user's agent reaches them over /mcp with OAuth; the bot's agent
(barabot/domains/agent) calls the same `MCPServer` object directly:

    tools()        `MCPServer.list_tools()`: name, description, input schema
                   and annotations, exactly what tools/list sends a client
    instructions   the server's INSTRUCTIONS, part of the agent's prompt
    call(...)      `MCPServer.call_tool(name, arguments)`, the public SDK call
                   that tools/call also ends in: argument validation against
                   the input schema, the tool body, result conversion

So a change to a tool, its schema or its description reaches both agents.

Identity. Every tool reads the user from `get_access_token()`, which the
SDK fills from `auth_context_var` after its bearer middleware checked a
token on /mcp. `acting_as` sets that context variable to an AccessToken
whose subject is the Telegram user the bot is talking to, for the duration
of one call and in the calling task only (context variables are copied per
task), then resets it. Nothing on the HTTP side changes: /mcp still needs
a valid token, and this path is only reachable from inside the process.

Surface. `acting_as` also sets `caller_surface()`, which the tools use for
their events and for the `BarabotApi` and preview jobs they act through:
"mcp" over HTTP (the default), "bot" for the bot's agent. So `mcp.tool`
and `subscription.*` events say where a call came from, and a preview the
bot's agent started that finishes late is sent to the user in full, like
/preview's.

Errors come back the way tools/call reports them: a `ToolError` is an
error result with its message for the model; anything else is logged and
reported without details.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from barabot.core.events import Surface

log = logging.getLogger(__name__)

_surface: ContextVar[Surface] = ContextVar("barabot_mcp_surface", default="mcp")

IN_PROCESS_CLIENT = "barabot-agent"  # the client_id of the in-process token; no OAuth client has it


def caller_surface() -> Surface:
    """Where the running tool call came from: "mcp" over HTTP, "bot" from the bot's agent."""
    return _surface.get()


@contextlib.contextmanager
def acting_as(user_id: int, surface: Surface) -> Iterator[None]:
    """Run tool calls in this block as the Telegram user, for the surface; see the module docstring."""
    token = AccessToken(token="in-process", client_id=IN_PROCESS_CLIENT, scopes=[], subject=str(user_id))
    auth = auth_context_var.set(AuthenticatedUser(token))
    surface_token = _surface.set(surface)
    try:
        yield
    finally:
        _surface.reset(surface_token)
        auth_context_var.reset(auth)


@dataclass(frozen=True)
class LocalTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool  # annotations.read_only_hint; a tool that is not read-only waits for the user's Confirm


@dataclass(frozen=True)
class ToolOutcome:
    text: str  # what tools/call would put in its text content: the result as JSON, or the error message
    is_error: bool
    structured: dict[str, Any] | None = None


class LocalTools:
    def __init__(self, server: MCPServer, *, surface: Surface = "bot") -> None:
        self._server = server
        self._surface: Surface = surface

    @property
    def instructions(self) -> str:
        return self._server.instructions or ""

    async def tools(self) -> list[LocalTool]:
        listed = await self._server.list_tools()
        return [
            LocalTool(
                name=tool.name,
                description=tool.description or "",
                input_schema=tool.input_schema,
                read_only=bool(tool.annotations and tool.annotations.read_only_hint),
            )
            for tool in listed
        ]

    async def call(self, user_id: int, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        with acting_as(user_id, self._surface):
            try:
                result = await self._server.call_tool(name, arguments)
            except ToolError as exc:
                return ToolOutcome(str(exc), is_error=True)
            except Exception:
                log.exception("Tool %s failed for user %d", name, user_id)
                return ToolOutcome(f"Error executing tool {name}", is_error=True)
        if not isinstance(result, CallToolResult):  # an input_required round; no barabot tool asks for input
            return ToolOutcome(f"tool {name} asked for input, which this client cannot give", is_error=True)
        text = "\n".join(part.text for part in result.content if isinstance(part, TextContent))
        structured = result.structured_content
        if not text and structured is not None:
            text = json.dumps(structured, ensure_ascii=False)
        return ToolOutcome(text, is_error=bool(result.is_error), structured=structured)
