"""The MCP connector: a remote MCP server over `BarabotApi`, with login through Telegram.

A user adds `<PUBLIC_URL>/mcp` as a connector in Claude (or any MCP
client with OAuth), logs in with Telegram once and then manages
subscriptions by talking to their own agent. Notifications still arrive
from the bot; the login's `telegram:bot_access` scope lets the bot write
first, so /start is not needed. The login only completes once the bot's
welcome message is delivered: without it barabot cannot notify anyone.

    /mcp                      streamable HTTP, bearer token required
    /.well-known/...          OAuth metadata, served by the MCP SDK
    /register /authorize /token /revoke   OAuth, see `oauth.py`
    /telegram/callback        Telegram's redirect after login

`build_connector` returns the `MCPServer`; `connector_app` makes it the
Starlette app that `barabot.core.web` serves at the root of PUBLIC_URL,
next to other domains' apps. The bot's own agent calls the same server's
tools in-process, as the user it talks to, see `local.py`: one set of
tools, descriptions and instructions for both agents.

Tool descriptions are the product here: the user's agent writes the
subscription text, and Jev's results depend on how it is worded. So the
rules about the texts are the bot drafter's own (`DOMAIN_RULES` and the
examples in barabot/domains/bot/drafter), tuned on the bench, and only the
lines about chats, previews and notifications are the connector's.

`preview_subscription` lets the agent try a wording on real posts before
it saves: it starts a preview job (barabot/domains/processor/preview.py),
waits up to PREVIEW_WAIT and returns the result, or the job ID and what
barabot reads of each chat; `get_preview` fetches a job later. The agent
cannot be woken when a job ends, so the bot tells the user instead.
`preview_subscription` is marked read-only: it never changes a
subscription or notifies, so the bot's agent runs it without asking.

`explain_post` answers "why did I get this?" from the stored decisions on
a post, the same reading as the bot's /why (barabot/domains/processor/explain.py).

Every tool call records `mcp.tool` and a finished login `mcp.connected`,
see barabot/core/events.py. A call from the bot's agent records surface
`bot`, see `local.caller_surface`.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Annotated, Any, Protocol
from urllib.parse import urlsplit

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from barabot.api import UNSET, ApiError, BarabotApi, SubscriptionRow
from barabot.core import events
from barabot.core.config import Config
from barabot.core.events import Surface
from barabot.domains.bot import drafts, language, reach
from barabot.domains.bot.drafter import DOMAIN_RULES, EXAMPLES, Example
from barabot.domains.bot.notifier import BotSender
from barabot.domains.bot.texts import texts
from barabot.domains.mcp.local import caller_surface
from barabot.domains.mcp.oauth import BarabotOAuthProvider, LoginNotFound
from barabot.domains.mcp.telegram_login import TelegramLogin
from barabot.domains.processor.explain import NotAPost, post_checks
from barabot.domains.processor.preview import PreviewJob, PreviewRefused, Previews
from barabot.domains.processor.replay import DEFAULT_HOURS, DEFAULT_LISTINGS, MAX_HOURS, MAX_LISTINGS, Wording

log = logging.getLogger(__name__)

CALLBACK_PATH = "/telegram/callback"
PREVIEW_WAIT = 20.0  # seconds a preview tool call waits for its job before it returns the job ID

BOT_BLOCKED = (
    "VERY IMPORTANT: barabot cannot message this user in Telegram (they blocked the bot or never "
    "started it). Notifications are the whole point of barabot: without them no subscription does "
    "anything, so new or changed subscriptions are refused. Tell the user this before anything else "
    "and ask them to open {link}, press Start (or Unblock), and then try again."
)

BOT_UNREACHABLE_PAGE = """<!doctype html><meta charset="utf-8">
<title>Barabot cannot message you</title>
<h1>Very important: let the bot message you</h1>
<p>Barabot sends matching listings as Telegram messages. Without them it does nothing for you,
so you cannot connect until the bot can message you.</p>
<p>Open <a href="{link}">the bot</a>, press Start, then connect again from your assistant.</p>
"""


class ConnectorBot(BotSender, Protocol):
    async def link(self) -> str:
        """https://t.me/<bot username>."""
        ...


def login_bot_mismatch(token_path: Path, login_client_id: str) -> str | None:
    """Why the Telegram login belongs to another bot, or None when it is ours.

    telegram:bot_access lets the login's bot write to the user, so it must be the bot
    in config/bot.token. A missing token file is left to setup.
    """
    if not token_path.exists():
        return None
    bot_id = token_path.read_text(encoding="utf-8").strip().split(":", 1)[0]
    if bot_id == login_client_id:
        return None
    return (
        f"TELEGRAM_LOGIN_CLIENT_ID is bot {login_client_id}, but config/bot.token is bot {bot_id}. "
        "Set up the Login Widget on the bot itself in @BotFather and use its client ID and secret."
    )


def _example(example: Example) -> str:
    """A drafter example as an agent reads it: the request and the three texts."""
    answer = example.answer
    author_not = f'"{answer["author_not"]}"' if answer["author_not"] else "none"
    return f'- "{example.message}" → author "{answer["author"]}", author_not {author_not}, query "{answer["query"]}"'


INTRO = """\
Barabot watches Telegram chats (flea markets, rentals, job boards and city chats of Russian-speaking people \
abroad) and sends the user a bot message for every new post that matches one of their subscriptions. You manage \
those subscriptions. A subscription has three texts, and a classifier judges every post against each of them. The \
rules below are the ones barabot's own bot follows when it writes a subscription, tested on real requests:\
"""

# The bot drafter's rules about the texts and its examples, so a fix found on its bench reaches agents too.
RULES = "\n\n".join(part.strip() for part in DOMAIN_RULES)
AGENT_EXAMPLES = "Examples, a request and its texts (author_not none: leave it out):\n" + "\n".join(
    _example(example) for example in EXAMPLES if example.for_agent
)

CHATS = """\
Ask the user when their side (offering or seeking) is unclear. A subscription only sees the chats it lists; take \
them from the user as @username, t.me links or folder links (t.me/addlist/...); list_recent_chats has the chats \
of their earlier subscriptions to offer. A new subscription only gets posts that arrive after it is saved.\
"""

PREVIEW = """\
Preview before you add or change a subscription: call preview_subscription with the texts and chats, show the user \
the recent posts that would have matched, and reword when obvious posts are missed or wrong ones match. Each post \
comes with its probabilities and how far each is from the threshold; posts near a threshold can flip between runs, \
so judge a wording by several posts, not one. A preview never sends its posts to the user as notifications.
A chat barabot does not read yet gives an empty preview: barabot joins it and reads its recent posts first, which \
takes a minute or more. Preview again once the chat shows history "full" in the preview, or joined_scraper in \
list_subscriptions. A chat the barabot bot reads (joined_bot) has only posts since the bot joined it.\
"""

EXPLAIN = """\
When the user asks why a post was or was not sent to them, call explain_post with the post's t.me link: it \
says which of their subscriptions checked the post, with the probabilities and the thresholds. Reword the \
subscription from that, and preview the new wording before you change it.\
"""

NOTIFICATIONS = """\
VERY IMPORTANT: notifications are the whole product. If a tool result says the bot cannot message \
the user (an error, or notifications_blocked in list_subscriptions), tell the user right away and \
send them to the bot to press Start or Unblock. Do not continue as if their subscriptions work.\
"""

INSTRUCTIONS = f"{INTRO}\n\n{RULES}\n\n{AGENT_EXAMPLES}\n\n{CHATS}\n\n{PREVIEW}\n\n{EXPLAIN}\n\n{NOTIFICATIONS}"

NEW_SUBSCRIPTION_STEPS = """\
Before saving, work out with me:
1. Which side I am on: do I want posts from people who offer the thing, or from people who seek it?
2. author: the role of the post author I want, in a few words.
3. author_not: the opposite role in the same topic, so the other side is filtered out.
4. query: the item and my hard requirements, as the rules below say.
5. chats: which Telegram chats to watch, as @username or t.me links.
6. Preview the texts and chats with preview_subscription and show me what would have matched. Reword when \
obvious posts are missed or wrong ones match, and preview again.

Show me the three texts, the chats and the preview, then call add_subscription when I agree.\
"""


def new_subscription_prompt(request: str) -> str:
    """The `new_subscription` prompt: the request, the steps, then the same rules as the instructions."""
    return "\n\n".join(
        [f"Help me set up a Barabot subscription for this: {request}", NEW_SUBSCRIPTION_STEPS, RULES, AGENT_EXAMPLES]
    )


def _user_id() -> int:
    token = get_access_token()
    if token is None or token.subject is None:
        raise ToolError("not logged in")
    return int(token.subject)


@contextlib.contextmanager
def _api_errors() -> Iterator[None]:
    try:
        yield
    except ApiError as exc:
        raise ToolError(str(exc)) from exc


def subscription_view(row: SubscriptionRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "author": row.author,
        "author_not": row.author_not,
        "query": row.query,
        "chats": [
            {
                "chat": str(chat.ref),
                "title": chat.title,
                "username": chat.username,
                "status": chat.status.value,
                "folder": str(chat.folder) if chat.folder else None,
            }
            for chat in row.chats
        ],
    }


def preview_view(job: PreviewJob) -> dict[str, Any]:
    view = job.to_dict()
    if not job.finished:
        view["note"] = (
            "The preview is still running. Call get_preview with this job_id in a while; when it finishes, the "
            "user also gets a short bot message saying it is ready."
        )
    return view


def build_server(
    db_path: Path,
    provider: BarabotOAuthProvider,
    public_url: str,
    bot_blocked: Callable[[int], Awaitable[str | None]],
    previews: Previews,
) -> MCPServer:
    """`bot_blocked(user_id)` says why the bot cannot write to the user, or None when it can."""
    apis: dict[Surface, BarabotApi] = {surface: BarabotApi(db_path, surface=surface) for surface in ("mcp", "bot")}

    def api() -> BarabotApi:
        """The API for the caller's surface, so subscription.* events say where a change came from."""
        return apis[caller_surface()]

    async def called(tool: str) -> int:
        """The user calling the tool, after recording the call."""
        user_id = _user_id()
        await events.arecord(db_path, user_id, caller_surface(), "mcp.tool", tool=tool)
        return user_id

    async def require_bot(user_id: int) -> None:
        blocked = await bot_blocked(user_id)
        if blocked:
            raise ToolError(blocked)

    server = MCPServer(
        name="barabot",
        title="Barabot",
        instructions=INSTRUCTIONS,
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=public_url,  # pyright: ignore[reportArgumentType]  # pydantic parses the str
            resource_server_url=f"{public_url}/mcp",  # pyright: ignore[reportArgumentType]
            # One resource, one authorization server: every token we issue is for /mcp.
            validate_token_resource=False,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        ),
    )

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def list_subscriptions() -> dict[str, Any]:
        """List the user's subscriptions with the status of each chat.

        Chat status: pending (barabot has not joined yet), joined_scraper (watching, barabot's account is in the
        chat), joined_bot (watching, the user added the barabot bot to the chat), requested (waiting for a chat admin
        to approve), failed (no such chat or joining failed; for a private chat linked by t.me/c/..., the bot asks
        the user in Telegram to add it there).
        """
        user_id = await called("list_subscriptions")
        rows = await api().list_subscriptions(user_id)
        result: dict[str, Any] = {"subscriptions": [subscription_view(row) for row in rows]}
        blocked = await bot_blocked(user_id)
        if blocked:
            result["notifications_blocked"] = blocked
        return result

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def list_recent_chats() -> dict[str, Any]:
        """Chats the user named in their subscriptions, removed subscriptions included, the newest first.

        Offer them when the user has not said which chats to watch. Pass a chat's `chat` value to the other tools.
        """
        user_id = await called("list_recent_chats")
        recent = await asyncio.to_thread(drafts.recent_chats, db_path, user_id)
        return {"chats": [{"chat": str(chat.ref), "title": chat.title} for chat in recent]}

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False))
    async def add_subscription(
        author: Annotated[str, Field(description="Role of the wanted post's author, e.g. 'сдаёт квартиру'")],
        query: Annotated[str, Field(description="What the post must be about, with the user's constraints")],
        chats: Annotated[list[str], Field(description="Chats to watch: @username, t.me links or -100... IDs")],
        author_not: Annotated[
            str | None, Field(description="Mirror role that must not match, e.g. 'ищет квартиру'")
        ] = None,
    ) -> dict[str, Any]:
        """Create a subscription. Confirm the texts with the user first; see the server instructions."""
        user_id = await called("add_subscription")
        await require_bot(user_id)
        with _api_errors():
            row = await api().save_subscription(user_id, author=author, query=query, chats=chats, author_not=author_not)
        return subscription_view(row)

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
    async def update_subscription(
        subscription_id: int,
        author: str | None = None,
        query: str | None = None,
        author_not: Annotated[
            str | None, Field(description="New mirror role; an empty string removes it; omit to keep")
        ] = None,
        chats: Annotated[list[str] | None, Field(description="Replaces the whole chat list; omit to keep")] = None,
    ) -> dict[str, Any]:
        """Change some fields of a subscription; omitted fields stay as they are."""
        user_id = await called("update_subscription")
        await require_bot(user_id)
        with _api_errors():
            row = await api().save_subscription(
                user_id,
                subscription_id,
                author=UNSET if author is None else author,
                query=UNSET if query is None else query,
                author_not=UNSET if author_not is None else author_not,
                chats=UNSET if chats is None else chats,
            )
        return subscription_view(row)

    @server.tool(annotations=ToolAnnotations(destructive_hint=True))
    async def remove_subscription(subscription_id: int) -> str:
        """Delete a subscription. The user stops getting its notifications."""
        user_id = await called("remove_subscription")
        with _api_errors():
            await api().remove_subscription(user_id, subscription_id)
        return f"subscription {subscription_id} removed"

    # Read-only: it starts a job and joins chats it names, but never changes a subscription or notifies.
    @server.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=False))
    async def preview_subscription(
        author: Annotated[str | None, Field(description="Role of the wanted post's author")] = None,
        query: Annotated[str | None, Field(description="What the post must be about")] = None,
        chats: Annotated[
            list[str] | None, Field(description="Chats to read: @username, t.me links or -100... IDs")
        ] = None,
        author_not: Annotated[str | None, Field(description="Mirror role that must not match")] = None,
        subscription_id: Annotated[
            int | None, Field(description="Preview a saved subscription instead; leave the texts and chats out")
        ] = None,
        hours: Annotated[int, Field(description=f"How far back to look, 1 to {MAX_HOURS}")] = DEFAULT_HOURS,
        limit: Annotated[
            int, Field(description=f"Most posts to check, the newest first, 1 to {MAX_LISTINGS}")
        ] = DEFAULT_LISTINGS,
    ) -> dict[str, Any]:
        """Show which recent posts of the chats a subscription would have matched, without saving or notifying.

        Give author, query, chats (and author_not) to try a wording, or subscription_id for a saved one. Returns
        the result when it is ready within a few seconds, otherwise a job_id for get_preview. Either way it says,
        per chat, whether barabot reads it and how far back it has posts. It costs the user a little, like the
        subscription's own checks.
        """
        user_id = await called("preview_subscription")
        if subscription_id is not None and (author or query or chats or author_not):
            raise ToolError("give either subscription_id, or author, query and chats, not both")
        wording = None if subscription_id is not None else Wording(author or "", author_not, query or "")
        try:
            job_id = await previews.start(
                user_id,
                caller_surface(),
                subscription_id=subscription_id,
                wording=wording,
                chats=chats or [],
                hours=hours,
                limit=limit,
            )
        except PreviewRefused as exc:
            raise ToolError(str(exc)) from exc
        job = await previews.wait(user_id, job_id, PREVIEW_WAIT)
        assert job is not None, "the job was just started for this user"
        return preview_view(job)

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def get_preview(job_id: str) -> dict[str, Any]:
        """The status or the result of a preview that preview_subscription started."""
        user_id = await called("get_preview")
        job = await previews.get(user_id, job_id)
        if job is None:
            raise ToolError(f"no preview {job_id}")
        return preview_view(job)

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def explain_post(
        link: Annotated[str, Field(description="t.me link to the post, such as https://t.me/chatname/123")],
    ) -> dict[str, Any]:
        """Why a post was or was not sent to the user: each of their subscriptions that checked it, with the
        probabilities, the thresholds and the reason it matched or not.

        reason: matched; author_low (the author does not have the subscription's role); not_fits (the post is
        about something else); unclear (the post does not say enough); unsure (it fits, but not surely enough).
        earlier_wording: the check was on an older wording of the subscription.
        """
        user_id = await called("explain_post")
        try:
            post, found = await asyncio.to_thread(post_checks, db_path, user_id, link)
        except NotAPost as exc:
            raise ToolError(str(exc)) from exc
        result: dict[str, Any] = {"link": post.link or link, "checks": [check.to_dict() for check in found]}
        if not found:
            result["note"] = "none of the user's subscriptions checked this post"
        return result

    @server.prompt(title="New subscription")
    def new_subscription(request: str) -> str:
        """Walk through a new subscription: side, roles, query, chats and a preview."""
        return new_subscription_prompt(request)

    return server


def add_login_callback(server: MCPServer, provider: BarabotOAuthProvider, bot: ConnectorBot) -> None:
    @server.custom_route(CALLBACK_PATH, methods=["GET"])
    async def telegram_callback(request: Request) -> Response:
        params = request.query_params
        try:
            result = await provider.finish_login(params.get("state", ""), params.get("code"), params.get("error"))
        except LoginNotFound:
            return HTMLResponse(
                "<p>This login link has expired. Start connecting again from your assistant.</p>", status_code=400
            )
        if result.bot_unreachable:
            link = await bot.link()
            return HTMLResponse(BOT_UNREACHABLE_PAGE.format(link=html.escape(link)), status_code=403)
        return RedirectResponse(result.redirect_url, status_code=302)


def build_connector_server(
    db_path: Path, login: TelegramLogin, bot: ConnectorBot, previews: Previews, public_url: str
) -> MCPServer:
    """The connector's MCP server: the tools, OAuth through Telegram and the login callback."""

    async def greet(user_id: int) -> None:
        lang = await asyncio.to_thread(language.get, db_path, user_id)
        await bot.send(user_id, texts(lang).connected)
        await asyncio.to_thread(reach.mark_reachable, db_path, user_id)
        await events.arecord(db_path, user_id, "mcp", "mcp.connected")

    async def bot_blocked(user_id: int) -> str | None:
        if await asyncio.to_thread(reach.unreachable_reason, db_path, user_id) is None:
            return None
        return BOT_BLOCKED.format(link=await bot.link())

    provider = BarabotOAuthProvider(db_path, login, greet)
    server = build_server(db_path, provider, public_url, bot_blocked, previews)
    add_login_callback(server, provider, bot)
    return server


def connector_app(server: MCPServer, public_url: str, *, port: int) -> Starlette:
    """/mcp over streamable HTTP with bearer tokens, the OAuth endpoints and the Telegram callback."""
    return server.streamable_http_app(
        stateless_http=True,  # no session state to lose on restart
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[urlsplit(public_url).netloc, f"127.0.0.1:{port}", f"localhost:{port}"],
            allowed_origins=[public_url, "https://claude.ai"],
        ),
    )


def build_app(
    db_path: Path, login: TelegramLogin, bot: ConnectorBot, previews: Previews, public_url: str, *, port: int
) -> Starlette:
    """The connector's app: OAuth endpoints, the Telegram callback and /mcp."""
    return connector_app(build_connector_server(db_path, login, bot, previews, public_url), public_url, port=port)


def build_connector(cfg: Config, db_path: Path, bot: ConnectorBot, previews: Previews) -> MCPServer:
    """The connector's server from the configuration. The login must belong to the bot itself."""
    mismatch = login_bot_mismatch(Config.bot_token_path, cfg.mcp.login_client_id)
    if mismatch:
        raise RuntimeError(mismatch)
    login = TelegramLogin(cfg.mcp.login_client_id, cfg.mcp.login_client_secret, cfg.web.public_url + CALLBACK_PATH)
    return build_connector_server(db_path, login, bot, previews, cfg.web.public_url)
