"""`InviteAsker`: ask for an invite link when a subscription names a chat nobody can join by ID.

A t.me/c/... link is a chat ID. The joiner marks such a chat `failed` unless
the scraper is already in it, and trying again does not help: Telegram lets
nobody into a chat by ID. /addsub refuses these links while they are typed,
so the rows found here were saved before that, or came through MCP.

Every round the asker takes each active subscription with a failed chat
named by ID that it has not asked about, and sends the owner one message
with a button. The button opens the subscription's chats step without that
chat, see `AddSubFlow.on_button`; the owner sends an invite link and saves.
`invite_asks` keeps what was asked, so a restart does not ask again. An
owner the bot cannot write to is recorded as asked too, without a message.

It runs only next to the real joiner. On stage the mirror fails a chat
because prod does not read it, and an invite link would not help.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

from barabot.core import events
from barabot.core.db import connect, transaction
from barabot.domains.bot import language, reach
from barabot.domains.bot.addsub import Callback, Screen, invite_data
from barabot.domains.bot.client import UNREACHABLE
from barabot.domains.bot.texts import texts

log = logging.getLogger(__name__)

INTERVAL_SECONDS = 30.0


@dataclass(frozen=True)
class Ask:
    subscription_id: int
    user_id: int
    chat: int  # chats.id
    chat_id: int  # the marked Telegram ID the subscription names


def chat_link(chat_id: int) -> str:
    """The chat as the user sent it, without the message number, which is not kept."""
    channel = -chat_id - 1_000_000_000_000
    return f"t.me/c/{channel}" if channel > 0 else str(chat_id)


class InviteAsker:
    def __init__(self, db_path: Path, screen: Screen, *, interval_seconds: float = INTERVAL_SECONDS) -> None:
        self._db_path = db_path
        self._screen = screen
        self._interval = interval_seconds

    async def start(self) -> None:
        pass

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._interval)
            except TimeoutError:
                try:
                    await self.ask_once()
                except Exception:
                    log.exception("Could not ask for invite links")

    async def stop(self) -> None:
        pass

    async def ask_once(self) -> int:
        """Ask every owner who has not been asked; return how many subscriptions that was."""
        due = await asyncio.to_thread(self._due)
        for ask in due:
            t = texts(await asyncio.to_thread(language.get, self._db_path, ask.user_id))
            text = t.invite_request.format(id=ask.subscription_id, link=chat_link(ask.chat_id))
            keyboard = [[Callback(t.invite_button, invite_data(ask.subscription_id, ask.chat_id))]]
            message_id: int | None = None
            try:
                message_id = await self._screen.send(ask.user_id, text, keyboard)
            except (*UNREACHABLE, ValueError) as exc:  # ValueError: Telethon knows no such user
                reason = type(exc).__name__
                log.warning("Cannot ask user %s for an invite link: %s", ask.user_id, reason)
                await asyncio.to_thread(reach.mark_unreachable, self._db_path, ask.user_id, reason)
            await asyncio.to_thread(self._record, ask, message_id)
            if message_id is not None:
                log.info("Asked user %s for an invite link to chat %s", ask.user_id, ask.chat_id)
        return len(due)

    def _due(self) -> list[Ask]:
        conn = connect(self._db_path)
        try:
            rows = conn.execute(
                "SELECT s.id, s.user_id, c.id AS chat, c.value FROM subscriptions s "
                "JOIN subscription_chats sc ON sc.subscription_id = s.id JOIN chats c ON c.id = sc.chat "
                "WHERE s.active = 1 AND c.kind = 'id' AND c.status = 'failed' "
                "AND NOT EXISTS (SELECT 1 FROM invite_asks a WHERE a.subscription_id = s.id AND a.chat = c.id) "
                "ORDER BY s.id, c.id"
            ).fetchall()
        finally:
            conn.close()
        return [Ask(row["id"], row["user_id"], row["chat"], int(row["value"])) for row in rows]

    def _record(self, ask: Ask, message_id: int | None) -> None:
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                conn.execute(
                    "INSERT OR IGNORE INTO invite_asks (subscription_id, chat, message_id) VALUES (?, ?, ?)",
                    (ask.subscription_id, ask.chat, message_id),
                )
                if message_id is not None:
                    events.insert(conn, ask.user_id, "bot", "invite.asked", subscription_id=ask.subscription_id)
        finally:
            conn.close()
