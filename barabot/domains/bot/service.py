"""Bot service: own the bot's Telegram connection for the lifetime of the process.

It gets the bot as a `TelethonSender` from `__main__` and connects its
client; `Notifier` and the MCP connector send through the same object.
Every private message goes through `_on_message`, which routes it:

    /start            welcome and the commands; /start addsub (the Mini App's
                      "Add subscription" deep link) starts /addsub
    /addsub [text]    add a subscription, see `addsub.py`
    /mcp              the connector address and how to add it
    other text        the user's /addsub draft, if they have one

Commands stay available to every user, including a future agent mode:
the agent would take the text that no command and no draft claims, where
the hint to send /addsub is now. Button taps with the `addsub:` prefix go
to the flow. /lang is planned and not registered yet.

The menu button points at the Mini App URL that `__main__` passes in.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re

from telethon import Button, events
from telethon.tl.functions.bots import SetBotCommandsRequest, SetBotMenuButtonRequest
from telethon.tl.types import (
    BotCommand,
    BotCommandScopeDefault,
    BotMenuButton,
    InlineButtonTypeWebView,
    InputUserEmpty,
    KeyboardInlineButton,
    KeyboardInlineButtonRow,
    ReplyInlineMarkup,
)

from barabot.api import BarabotApi
from barabot.core.config import Config
from barabot.domains.bot import reach
from barabot.domains.bot.addsub import PREFIX, AddSubFlow, Callback, Keyboard
from barabot.domains.bot.client import TelethonSender
from barabot.domains.bot.drafter import Drafter

log = logging.getLogger(__name__)

MENU_BUTTON = "Subscriptions"
COMMANDS = [
    BotCommand("addsub", "Add a subscription"),
    BotCommand("mcp", "Manage subscriptions from your AI assistant"),
]
WELCOME = (
    "Hi! I watch Telegram chats and send you new posts that match your subscriptions.\n\n"
    "/addsub adds a subscription.\n"
    "/mcp connects your AI assistant, so you can manage subscriptions by talking to it.\n\n"
    "The Subscriptions button opens the ones you have."
)
HINT = "Send /addsub to add a subscription."
MCP_TEXT = (
    "You can manage subscriptions by talking to your AI assistant. In Claude, open Settings &gt; Connectors &gt; "
    "Add custom connector, paste this link and log in with Telegram:\n<code>{url}</code>"
)

_COMMAND = re.compile(r"^/(\w+)(?:@\w+)?(?:\s+(.*))?$", re.DOTALL)


def mcp_text(cfg: Config) -> str:
    """The /mcp reply in HTML. The connector link is inline code, which Telegram copies on tap."""
    return MCP_TEXT.format(url=html.escape(cfg.web.mcp_url))


def markup(keyboard: Keyboard | None) -> ReplyInlineMarkup:
    """Telethon inline buttons; an empty markup removes the buttons of an edited message."""
    return ReplyInlineMarkup(
        [
            KeyboardInlineButtonRow(
                [
                    Button.inline(button.text, button.data.encode())
                    if isinstance(button, Callback)
                    else KeyboardInlineButton(button.text, InlineButtonTypeWebView(button.url))
                    for button in row
                ]
            )
            for row in keyboard or ()
        ]
    )


class TelethonScreen:
    """`Screen` over the bot's client: plain text, inline buttons."""

    def __init__(self, bot: TelethonSender) -> None:
        self._client = bot.client

    async def send(self, user_id: int, text: str, keyboard: Keyboard | None = None) -> int:
        message = await self._client.send_message(
            user_id, text, parse_mode=None, link_preview=False, buttons=markup(keyboard) if keyboard else None
        )
        return message.id

    async def edit(self, user_id: int, message_id: int, text: str, keyboard: Keyboard | None = None) -> None:
        await self._client.edit_message(
            user_id, message_id, text, parse_mode=None, link_preview=False, buttons=markup(keyboard)
        )

    async def clear_keyboard(self, user_id: int, message_id: int) -> None:
        try:
            await self._client.edit_message(user_id, message_id, buttons=markup(None))
        except Exception as exc:  # gone, too old to edit, or already without buttons
            log.debug("Could not clear the buttons of message %d for user %d: %s", message_id, user_id, exc)


class BotService:
    def __init__(self, cfg: Config, bot: TelethonSender, menu_url: str, drafter: Drafter) -> None:
        self.cfg = cfg
        self.client = bot.client
        self._menu_url = menu_url
        self.addsub = AddSubFlow(cfg.db_path, BarabotApi(cfg.db_path), drafter, TelethonScreen(bot), menu_url)

    async def start(self) -> None:
        token = self.cfg.bot_token_path.read_text(encoding="utf-8").strip()
        await self.client.start(bot_token=token)  # pyright: ignore[reportGeneralTypeIssues]  # a coroutine inside a running loop
        self.client.add_event_handler(self._on_message, events.NewMessage(incoming=True, func=lambda e: e.is_private))
        self.client.add_event_handler(
            self._on_button, events.CallbackQuery(data=re.compile(re.escape(PREFIX.encode()) + b".*"))
        )
        # The default menu button for every user opens the Mini App. Set on each start, so it follows PUBLIC_URL.
        await self.client(
            SetBotMenuButtonRequest(user_id=InputUserEmpty(), button=BotMenuButton(MENU_BUTTON, self._menu_url))
        )
        await self.client(SetBotCommandsRequest(scope=BotCommandScopeDefault(), lang_code="", commands=COMMANDS))
        me = await self.client.get_me()
        log.info("Bot connected as @%s", getattr(me, "username", "?"))

    async def run_forever(self, stop: asyncio.Event) -> None:
        disconnected = self.client.disconnected
        async with asyncio.TaskGroup() as tasks:
            stopping = tasks.create_task(stop.wait())
            await asyncio.wait((stopping, disconnected), return_when=asyncio.FIRST_COMPLETED)
            stopping.cancel()
        if not stop.is_set():
            await disconnected
            raise ConnectionError("Bot disconnected from Telegram")

    async def stop(self) -> None:
        # The client stays: Notifier and the MCP connector hold the same bot.
        if self.client.is_connected():
            await self.client.disconnect()  # pyright: ignore[reportGeneralTypeIssues]  # a coroutine inside a running loop

    async def _on_message(self, event: events.NewMessage.Event) -> None:
        user_id = event.chat_id
        text = (event.raw_text or "").strip()
        if user_id is None or not text:
            return
        try:
            await self.handle(user_id, text)
        except Exception:
            log.exception("Could not handle a message from user %d", user_id)

    async def handle(self, user_id: int, text: str) -> None:
        command = _COMMAND.match(text)
        if command is None:
            if not await self.addsub.on_text(user_id, text):
                await self._send(user_id, HINT)
            return
        name, rest = command.group(1).lower(), (command.group(2) or "").strip()
        if name == "start":
            # Start (or unblocking and pressing Start) means the bot can write again.
            await asyncio.to_thread(reach.mark_reachable, self.cfg.db_path, user_id)
            if rest == "addsub":
                await self.addsub.start(user_id)
            else:
                await self._send(user_id, WELCOME)
        elif name == "addsub":
            await self.addsub.start(user_id, rest)
        elif name == "mcp":
            await self.client.send_message(user_id, mcp_text(self.cfg), parse_mode="html", link_preview=False)
        else:
            await self._send(user_id, WELCOME)

    async def _on_button(self, event: events.CallbackQuery.Event) -> None:
        if event.sender_id is None or event.message_id is None:
            return
        try:
            notice = await self.addsub.on_button(event.sender_id, event.message_id, event.data.decode())
            await event.answer(notice or None)
        except Exception:
            log.exception("Could not handle a button from user %s", event.sender_id)
            await event.answer("Something went wrong. Please try again.")

    async def _send(self, user_id: int, text: str) -> None:
        await self.client.send_message(user_id, text, parse_mode=None, link_preview=False)
