"""/removesub: find a subscription, see it in full, and remove it after a confirmation.

    /removesub          every subscription of the user as a button
    /removesub words    only the subscriptions whose texts or chats contain all
                        the words; a single match, or an ID such as #3, goes
                        straight to the confirmation

A tap on a subscription turns the list into the confirmation: the full
texts, the chats the user named, and Delete and Cancel. The flow keeps no
state. The subscription ID travels in the callback data and `BarabotApi`
checks that it is the user's on every tap, so a button on an old message
acts on what is in the database now.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path

from barabot.api import BarabotApi, SubscriptionNotFound, SubscriptionRow
from barabot.core import events
from barabot.domains.bot import language
from barabot.domains.bot.addsub import Callback, Keyboard, Screen, WebApp
from barabot.domains.bot.subscriptions import named_chats
from barabot.domains.bot.texts import Texts, texts

PREFIX = "rmsub:"
PICK = PREFIX + "pick:"  # + subscription ID
DELETE = PREFIX + "del:"  # + subscription ID
KEEP = PREFIX + "keep:"  # + subscription ID
CLOSE = PREFIX + "close"

MAX_LABEL = 48  # characters of a query on a list button


def matches(row: SubscriptionRow, words: Sequence[str]) -> bool:
    """Whether every word is somewhere in the texts or the chats, ignoring case."""
    chats = [str(chat.ref) for chat in row.chats] + [chat.title or "" for chat in row.chats]
    haystack = " ".join([row.author, row.author_not or "", row.query, *row.terms, *chats]).casefold()
    return all(word.casefold() in haystack for word in words)


def label(row: SubscriptionRow) -> str:
    query = row.query if len(row.query) <= MAX_LABEL else row.query[: MAX_LABEL - 1].rstrip() + "…"
    return f"#{row.id} {query}"


def full_text(row: SubscriptionRow, t: Texts) -> str:
    """The subscription as the user wrote it: texts, then the chats they named."""
    titles = {chat.ref: chat.title for chat in row.chats}
    chats = ", ".join(titles.get(ref) or str(ref) for ref in named_chats(row))
    lines = [t.posts_from + row.author]
    if row.author_not:
        lines.append(t.not_from + row.author_not)
    lines.append(t.about + row.query)
    if row.terms:
        lines.append(t.terms + ", ".join(row.terms))
    lines.append(t.chats_label + chats)
    return "\n".join(lines)


def confirmation(row: SubscriptionRow, t: Texts) -> tuple[str, Keyboard]:
    text = t.remove_confirm.format(id=row.id) + "\n\n" + full_text(row, t) + "\n\n" + t.remove_warning
    return text, [[Callback(t.delete, f"{DELETE}{row.id}"), Callback(t.cancel, f"{KEEP}{row.id}")]]


class RemoveSubFlow:
    def __init__(self, db_path: Path, api: BarabotApi, screen: Screen, miniapp_url: str) -> None:
        self._db_path = db_path
        self._api = api
        self._screen = screen
        self._miniapp_url = miniapp_url

    async def start(self, user_id: int, search: str = "") -> None:
        t = await self._texts(user_id)
        rows = await self._api.list_subscriptions(user_id)
        search = search.strip()
        if search:
            by_id = [row for row in rows if search.removeprefix("#") == str(row.id)]
            rows = by_id or [row for row in rows if matches(row, search.split())]
        await self._event(user_id, "removesub.listed", search=bool(search), found=len(rows))
        if not rows:
            text = t.remove_no_match.format(search=search) if search else t.remove_none
            await self._screen.send(user_id, text, [[WebApp(t.open_subscriptions, self._miniapp_url)]])
            return
        if search and len(rows) == 1:
            await self._screen.send(user_id, *confirmation(rows[0], t))
            return
        text = t.remove_found.format(search=search) if search else t.remove_ask
        keyboard: list[list[Callback | WebApp]] = [[Callback(label(row), f"{PICK}{row.id}")] for row in rows]
        keyboard.append([Callback(t.cancel, CLOSE)])
        await self._screen.send(user_id, text, keyboard)

    async def on_button(self, user_id: int, message_id: int, data: str) -> str | None:
        """A tap on a list or a confirmation. Returns a short notice for the tap, if any."""
        t = await self._texts(user_id)
        if data == CLOSE:
            await self._event(user_id, "removesub.closed")
            await self._screen.edit(user_id, message_id, t.remove_closed)
            return None
        action, _, raw_id = data.removeprefix(PREFIX).partition(":")
        if not raw_id.isdigit() or action not in ("pick", "del", "keep"):
            await self._event(user_id, "bot.stale_button", flow="removesub")
            await self._screen.clear_keyboard(user_id, message_id)
            return t.stale
        subscription_id = int(raw_id)
        if action == "keep":
            await self._event(user_id, "removesub.kept", subscription_id=subscription_id)
            await self._screen.edit(user_id, message_id, t.remove_kept.format(id=subscription_id))
            return None
        try:
            if action == "pick":
                row = await self._api.get_subscription(user_id, subscription_id)
                await self._event(user_id, "removesub.picked", subscription_id=subscription_id)
                await self._screen.edit(user_id, message_id, *confirmation(row, t))
                return None
            await self._api.remove_subscription(user_id, subscription_id)
        except SubscriptionNotFound:
            await self._screen.edit(user_id, message_id, t.remove_gone.format(id=subscription_id))
            return None
        await self._screen.edit(user_id, message_id, t.remove_done.format(id=subscription_id))
        return None

    async def _event(self, user_id: int, name: str, *, subscription_id: int | None = None, **props: object) -> None:
        await events.arecord(self._db_path, user_id, "bot", name, subscription_id=subscription_id, **props)

    async def _texts(self, user_id: int) -> Texts:
        return texts(await asyncio.to_thread(language.get, self._db_path, user_id))
