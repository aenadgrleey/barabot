"""Bot service: own the bot's Telegram connection for the lifetime of the process.

It gets the bot as a `TelethonSender` from `__main__` and connects its
client; `Notifier` and the MCP connector send through the same object.
Every private message goes through `_on_message`, which routes it:

    /start            welcome and the commands; /start addsub (the Mini App's
                      "Add subscription" deep link) starts /addsub
    /addsub [text]    add a subscription, see `addsub.py`
    /editsub ID       change a subscription in the same flow; the Mini App's
                      pencil opens it as /start editsub-ID. Not in the command
                      list: without an ID it points to the Mini App
    /removesub [words]  find a subscription and remove it after a confirmation,
                      see `removesub.py`
    /preview ID [hours]  what a subscription would have found lately, see `preview.py`
    /why              as a reply to a listing message: which subscription matched
                      it and how sure the decider was, see `preview.py`
    /mcp              the connector address and how to add it
    /lang [en|ru]     switch between English and Russian; without an
                      argument, buttons for both
    other text        the user's /addsub or /editsub draft, if they have one;
                      otherwise the agent, with the message it replies to,
                      see `agent.py`

Commands stay available to every user in agent mode: the agent only takes
the text that no command and no draft claims. Button taps with the
`addsub:` prefix go to the flow, `rmsub:` taps to /removesub, `agent:`
taps (Confirm and Cancel on a change the agent proposed, and the answers
to its questions) to the agent flow, `lang:` taps to /lang. Chats picked
with Telegram's chat picker go to the /addsub draft, else to a question
of the agent's that showed the picker.

The bot answers in the user's language, see `language.py`. Every message
carries the user's Telegram language, which the bot follows until /lang.
The command list has a Russian version for Russian Telegram apps; the
menu button text cannot depend on the app language, so a user whose
language changes gets their own menu button and command list.

The menu button points at the Mini App URL that `__main__` passes in.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re

from telethon import Button, events, utils
from telethon.tl.functions.bots import SetBotCommandsRequest, SetBotMenuButtonRequest
from telethon.tl.types import (
    BotCommand,
    BotCommandScopeDefault,
    BotCommandScopePeer,
    BotMenuButton,
    ButtonTypeDefault,
    InlineButtonTypeCallback,
    InlineButtonTypeUrl,
    InlineButtonTypeWebView,
    InputButtonTypeRequestPeer,
    InputUserEmpty,
    KeyboardButton,
    KeyboardButtonRow,
    KeyboardButtonStyle,
    KeyboardInlineButton,
    KeyboardInlineButtonRow,
    MessageActionRequestedPeerSentMe,
    MessageService,
    PeerChannel,
    PeerChat,
    PeerUser,
    ReplyInlineMarkup,
    ReplyKeyboardMarkup,
    RequestedPeerChannel,
    RequestedPeerChat,
    RequestPeerTypeBroadcast,
    RequestPeerTypeChat,
    UpdateNewMessage,
)

from barabot.api import BarabotApi
from barabot.core.config import Config
from barabot.core.events import arecord
from barabot.domains.agent.agent import Agent
from barabot.domains.bot import language, reach
from barabot.domains.bot.addsub import (
    PICK_CHANNEL,
    PICK_GROUP,
    PREFIX,
    AddSubFlow,
    Callback,
    Keyboard,
    Link,
    Picked,
    PickerLabels,
    Style,
    WebApp,
)
from barabot.domains.bot.agent import PREFIX as AGENT_PREFIX
from barabot.domains.bot.agent import AgentFlow
from barabot.domains.bot.client import TelethonSender
from barabot.domains.bot.drafter import Drafter
from barabot.domains.bot.language import LANGS, Lang
from barabot.domains.bot.preview import PreviewFlow
from barabot.domains.bot.removesub import PREFIX as REMOVE_PREFIX
from barabot.domains.bot.removesub import RemoveSubFlow
from barabot.domains.bot.texts import EN, LANGUAGE_NAMES, Texts, texts
from barabot.domains.bot.thinking import telethon_drafts
from barabot.domains.processor.preview import Previews

log = logging.getLogger(__name__)

LANG_PREFIX = "lang:"  # + a language code

_COMMAND = re.compile(r"^/(\w+)(?:@\w+)?(?:\s+(.*))?$", re.DOTALL)
_EDIT_START = re.compile(r"editsub-(\d+)")
_SUBSCRIPTION_ID = re.compile(r"#?(\d+)")
_COMMANDS = ("start", "addsub", "editsub", "removesub", "preview", "why", "mcp", "lang")


def mcp_text(cfg: Config, t: Texts) -> str:
    """The /mcp reply in HTML. The connector link is inline code, which Telegram copies on tap."""
    return t.mcp.format(url=html.escape(cfg.web.mcp_url))


def commands(t: Texts) -> list[BotCommand]:
    return [BotCommand(command, description) for command, description in t.commands]


def language_keyboard(current: Lang) -> Keyboard:
    return [[Callback(("✓ " if lang == current else "") + LANGUAGE_NAMES[lang], LANG_PREFIX + lang) for lang in LANGS]]


def markup(keyboard: Keyboard | None) -> ReplyInlineMarkup | None:
    """Telethon inline buttons, or None for no keyboard.

    Telegram rejects an empty inline markup with REPLY_MARKUP_INVALID; a bot's edit without any markup
    removes the buttons instead.
    """
    if not keyboard:
        return None
    return ReplyInlineMarkup([KeyboardInlineButtonRow([_button(button) for button in row]) for row in keyboard])


def style(colour: Style | None) -> KeyboardButtonStyle | None:
    if colour is None:
        return None
    return KeyboardButtonStyle(
        bg_primary=colour == "primary" or None,
        bg_success=colour == "success" or None,
        bg_danger=colour == "danger" or None,
    )


def _button(button: Callback | WebApp | Link) -> KeyboardInlineButton:
    if isinstance(button, Callback):
        return KeyboardInlineButton(button.text, InlineButtonTypeCallback(button.data.encode()), style(button.style))
    if isinstance(button, Link):
        return KeyboardInlineButton(button.text, InlineButtonTypeUrl(button.url), style(button.style))
    return KeyboardInlineButton(button.text, InlineButtonTypeWebView(button.url))


MAX_PICKS = 10  # chats one tap of a picker button can bring


def picker(labels: PickerLabels) -> ReplyKeyboardMarkup:
    """Two keyboard buttons that open Telegram's chat picker, which lists the user's own groups or channels,
    then a green Save and a Cancel, which send their labels as messages, when the labels have them."""

    def button(label: str, button_id: int, peer_type) -> KeyboardButton:
        return KeyboardButton(
            label,
            InputButtonTypeRequestPeer(button_id, peer_type, MAX_PICKS, name_requested=True, username_requested=True),
        )

    rows = [
        KeyboardButtonRow(
            [
                button(labels.group, PICK_GROUP, RequestPeerTypeChat()),
                button(labels.channel, PICK_CHANNEL, RequestPeerTypeBroadcast()),
            ]
        )
    ]
    if labels.save and labels.cancel:
        rows.append(
            KeyboardButtonRow(
                [
                    KeyboardButton(labels.save, ButtonTypeDefault(), style("success")),
                    KeyboardButton(labels.cancel, ButtonTypeDefault()),
                ]
            )
        )
    return ReplyKeyboardMarkup(
        rows,
        resize=True,
        persistent=True,
    )


def picked(action: MessageActionRequestedPeerSentMe) -> list[Picked]:
    """The chats of a picker answer; a user or anything else the picker could return is left out."""
    chats: list[Picked] = []
    for peer in action.peers:
        broadcast = action.button_id == PICK_CHANNEL
        if isinstance(peer, RequestedPeerChannel):
            chat_id = utils.get_peer_id(PeerChannel(peer.channel_id))
            chats.append(Picked(chat_id, peer.title, peer.username, broadcast))
        elif isinstance(peer, RequestedPeerChat):
            chat_id = utils.get_peer_id(PeerChat(peer.chat_id))
            chats.append(Picked(chat_id, peer.title, None, broadcast, basic_group=True))
    return chats


def picker_answer(update: object) -> tuple[int, MessageActionRequestedPeerSentMe] | None:
    """The user and the action of a picker answer in a private chat; None for any other update."""
    if not isinstance(update, UpdateNewMessage):
        return None
    message = update.message
    if (
        not isinstance(message, MessageService)
        or message.out
        or not isinstance(message.peer_id, PeerUser)
        or not isinstance(message.action, MessageActionRequestedPeerSentMe)
    ):
        return None
    return message.peer_id.user_id, message.action


class TelethonScreen:
    """`Screen` over the bot's client: plain text, inline buttons, and the chat picker."""

    def __init__(self, bot: TelethonSender) -> None:
        self._client = bot.client

    async def send(self, user_id: int, text: str, keyboard: Keyboard | None = None) -> int:
        message = await self._client.send_message(
            user_id, text, parse_mode=None, link_preview=False, buttons=markup(keyboard)
        )
        return message.id

    async def edit(self, user_id: int, message_id: int, text: str, keyboard: Keyboard | None = None) -> None:
        await self._client.edit_message(
            user_id, message_id, text, parse_mode=None, link_preview=False, buttons=markup(keyboard)
        )

    async def show_picker(self, user_id: int, text: str, labels: PickerLabels) -> None:
        """Telegram puts one markup on a message, and a message with a reply keyboard cannot be edited to carry
        inline buttons (MESSAGE_ID_INVALID), so the reply keyboard has a message of its own."""
        await self._client.send_message(
            user_id,
            text,
            parse_mode=None,
            link_preview=False,
            buttons=picker(labels),
        )

    async def hide_picker(self, user_id: int) -> None:
        """Telegram removes a reply keyboard only with a message; this one goes at once."""
        try:
            message = await self._client.send_message(user_id, "…", buttons=Button.clear())
            await self._client.delete_messages(user_id, [message.id])
        except Exception as exc:
            log.debug("Could not hide the chat picker of user %d: %s", user_id, exc)

    async def delete(self, user_id: int, message_id: int) -> None:
        try:
            await self._client.delete_messages(user_id, [message_id])
        except Exception as exc:
            log.debug("Could not delete message %d of user %d: %s", message_id, user_id, exc)
            await self.clear_keyboard(user_id, message_id)

    async def clear_keyboard(self, user_id: int, message_id: int) -> None:
        try:
            await self._client.edit_message(user_id, message_id, buttons=None)
        except Exception as exc:  # gone, too old to edit, or already without buttons
            log.debug("Could not clear the buttons of message %d for user %d: %s", message_id, user_id, exc)


class BotService:
    def __init__(
        self, cfg: Config, bot: TelethonSender, menu_url: str, drafter: Drafter, previews: Previews, agent: Agent
    ) -> None:
        self.cfg = cfg
        self.client = bot.client
        self._menu_url = menu_url
        self._screen = TelethonScreen(bot)
        api = BarabotApi(cfg.db_path, surface="bot")
        drafts = telethon_drafts(self.client)
        self.addsub = AddSubFlow(cfg.db_path, api, drafter, self._screen, menu_url)
        self.removesub = RemoveSubFlow(cfg.db_path, api, self._screen, menu_url)
        self.preview = PreviewFlow(cfg.db_path, previews, self._screen, drafts)
        self.agent = AgentFlow(cfg.db_path, agent, self._screen, drafts, api)

    async def start(self) -> None:
        token = self.cfg.bot_token_path.read_text(encoding="utf-8").strip()
        await self.client.start(bot_token=token)  # pyright: ignore[reportGeneralTypeIssues]  # a coroutine inside a running loop
        self.client.add_event_handler(self._on_message, events.NewMessage(incoming=True, func=lambda e: e.is_private))
        # NewMessage drops every service message, and a picker answer is one, so it comes as a raw update.
        self.client.add_event_handler(self._on_picked, events.Raw(UpdateNewMessage))
        self.client.add_event_handler(
            self._on_button, events.CallbackQuery(data=re.compile(re.escape(PREFIX.encode()) + b".*"))
        )
        self.client.add_event_handler(
            self._on_remove_button,
            events.CallbackQuery(data=re.compile(re.escape(REMOVE_PREFIX.encode()) + b".*")),
        )
        self.client.add_event_handler(
            self._on_agent_button, events.CallbackQuery(data=re.compile(re.escape(AGENT_PREFIX.encode()) + b".*"))
        )
        self.client.add_event_handler(
            self._on_lang_button, events.CallbackQuery(data=re.compile(re.escape(LANG_PREFIX.encode()) + b".*"))
        )
        # The default menu button for every user opens the Mini App. Set on each start, so it follows PUBLIC_URL.
        await self.client(
            SetBotMenuButtonRequest(user_id=InputUserEmpty(), button=BotMenuButton(EN.menu_button, self._menu_url))
        )
        for lang in LANGS:
            # lang_code "" is the fallback for apps in any language other than the ones listed.
            await self.client(
                SetBotCommandsRequest(
                    scope=BotCommandScopeDefault(),
                    lang_code="" if lang == language.DEFAULT else lang,
                    commands=commands(texts(lang)),
                )
            )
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
            sender = await event.get_sender()
            reply_to = event.message.reply_to_msg_id if event.message else None
            replied = None
            if reply_to is not None and _COMMAND.match(text) is None:
                # The agent reads the bot message the user replies to; the user's own messages it knows already.
                message = await event.get_reply_message()
                replied = message.raw_text if message is not None and message.out else None
            await self.handle(user_id, text, getattr(sender, "lang_code", None), reply_to, replied)
        except Exception:
            log.exception("Could not handle a message from user %d", user_id)

    async def _on_picked(self, update: UpdateNewMessage) -> None:
        """The user chose chats with a picker button: Telegram sends them as a service message."""
        answer = picker_answer(update)
        if answer is None:
            return
        user_id, action = answer
        try:
            await self._record(user_id, "bot.picked", chats=len(action.peers))
            chats = picked(action)
            if not await self.addsub.on_picked(user_id, chats) and not await self.agent.on_picked(user_id, chats):
                await self._screen.hide_picker(user_id)  # left from a flow that is over
        except Exception:
            log.exception("Could not handle the chats picked by user %d", user_id)

    async def handle(
        self,
        user_id: int,
        text: str,
        lang_code: str | None = None,
        reply_to: int | None = None,
        replied: str | None = None,
    ) -> None:
        """One private message. `lang_code` is the user's Telegram language, when Telegram sent it;
        `reply_to` the message it replies to, and `replied` that message's text when the bot wrote it."""
        lang = await self.follow_telegram(user_id, lang_code)
        t = texts(lang)
        command = _COMMAND.match(text)
        if command is None:
            if not await self.addsub.on_text(user_id, text):
                await self.agent.on_text(user_id, text, reply_to, replied)
            return
        name, rest = command.group(1).lower(), (command.group(2) or "").strip()
        edit = _EDIT_START.fullmatch(rest) if name == "start" else None
        props: dict[str, object] = {"command": name if name in _COMMANDS else "other", "arg": bool(rest)}
        if name == "start" and rest:
            props["payload"] = "addsub" if rest == "addsub" else "editsub" if edit else "other"
        await self._record(user_id, "bot.command", **props)
        if name == "start":
            # Start (or unblocking and pressing Start) means the bot can write again.
            await asyncio.to_thread(reach.mark_reachable, self.cfg.db_path, user_id)
            if rest == "addsub":
                await self.addsub.start(user_id)
            elif edit:
                await self.addsub.start_edit(user_id, int(edit.group(1)))
            else:
                await self._send(user_id, t.welcome)
        elif name == "addsub":
            await self.addsub.start(user_id, rest)
        elif name == "editsub":
            subscription = _SUBSCRIPTION_ID.fullmatch(rest)
            if subscription:
                await self.addsub.start_edit(user_id, int(subscription.group(1)))
            else:
                await self._screen.send(user_id, t.edit_ask, [[WebApp(t.open_subscriptions, self._menu_url)]])
        elif name == "removesub":
            await self.removesub.start(user_id, rest)
        elif name == "preview":
            await self.preview.preview(user_id, rest)
        elif name == "why":
            await self.preview.why(user_id, reply_to)
        elif name == "mcp":
            await self.client.send_message(user_id, mcp_text(self.cfg, t), parse_mode="html", link_preview=False)
        elif name == "lang":
            chosen = language.parse(rest)
            if chosen is None:
                await self._screen.send(user_id, t.lang_ask, language_keyboard(lang))
            else:
                await self.choose_language(user_id, chosen)
                await self._record(user_id, "language.chosen", lang=chosen)
                await self._send(user_id, texts(chosen).lang_set)
        else:
            await self._send(user_id, t.welcome)

    async def on_lang_button(self, user_id: int, message_id: int, data: str) -> None:
        """A tap on a /lang button: switch, then turn the buttons into the answer."""
        chosen = language.parse(data.removeprefix(LANG_PREFIX))
        if chosen is None:
            await self._screen.clear_keyboard(user_id, message_id)
            return
        await self.choose_language(user_id, chosen)
        await self._record(user_id, "language.chosen", lang=chosen)
        await self._screen.edit(user_id, message_id, texts(chosen).lang_set)

    async def follow_telegram(self, user_id: int, lang_code: str | None) -> Lang:
        """The user's language, after following their Telegram app unless they chose one."""
        lang, changed = await asyncio.to_thread(language.seen, self.cfg.db_path, user_id, lang_code)
        if changed:
            await self._localize_menu(user_id, lang)
        return lang

    async def choose_language(self, user_id: int, lang: Lang) -> None:
        """/lang or the Mini App's language menu."""
        await asyncio.to_thread(language.choose, self.cfg.db_path, user_id, lang)
        await self._localize_menu(user_id, lang)

    async def _localize_menu(self, user_id: int, lang: Lang) -> None:
        """The user's own menu button and command list, in their language. Only a missing menu if it fails."""
        t = texts(lang)
        try:
            peer = await self.client.get_input_entity(user_id)
            await self.client(
                SetBotMenuButtonRequest(
                    user_id=utils.get_input_user(peer), button=BotMenuButton(t.menu_button, self._menu_url)
                )
            )
            await self.client(
                SetBotCommandsRequest(scope=BotCommandScopePeer(peer), lang_code="", commands=commands(t))
            )
        except Exception as exc:
            log.warning("Could not set the %s menu for user %d: %s", lang, user_id, exc)

    async def _on_button(self, event: events.CallbackQuery.Event) -> None:
        if event.sender_id is None or event.message_id is None:
            return
        try:
            notice = await self.addsub.on_button(event.sender_id, event.message_id, event.data.decode())
            await event.answer(notice or None)
        except Exception:
            log.exception("Could not handle a button from user %s", event.sender_id)
            await event.answer(await self._error_text(event.sender_id))

    async def _on_remove_button(self, event: events.CallbackQuery.Event) -> None:
        if event.sender_id is None or event.message_id is None:
            return
        try:
            notice = await self.removesub.on_button(event.sender_id, event.message_id, event.data.decode())
            await event.answer(notice or None)
        except Exception:
            log.exception("Could not handle a /removesub button from user %s", event.sender_id)
            await event.answer(await self._error_text(event.sender_id))

    async def _on_agent_button(self, event: events.CallbackQuery.Event) -> None:
        if event.sender_id is None or event.message_id is None:
            return
        try:
            notice = await self.agent.on_button(event.sender_id, event.message_id, event.data.decode())
            await event.answer(notice or None)
        except Exception:
            log.exception("Could not handle an agent button from user %s", event.sender_id)
            await event.answer(await self._error_text(event.sender_id))

    async def _on_lang_button(self, event: events.CallbackQuery.Event) -> None:
        if event.sender_id is None or event.message_id is None:
            return
        try:
            await self.on_lang_button(event.sender_id, event.message_id, event.data.decode())
            await event.answer()
        except Exception:
            log.exception("Could not switch the language for user %s", event.sender_id)
            await event.answer(await self._error_text(event.sender_id))

    async def _error_text(self, user_id: int) -> str:
        try:
            return texts(await asyncio.to_thread(language.get, self.cfg.db_path, user_id)).error
        except Exception:
            return EN.error

    async def _record(self, user_id: int, name: str, **props: object) -> None:
        await arecord(self.cfg.db_path, user_id, "bot", name, subscription_id=None, **props)

    async def _send(self, user_id: int, text: str) -> None:
        await self.client.send_message(user_id, text, parse_mode=None, link_preview=False)
