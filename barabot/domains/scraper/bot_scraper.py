"""Read the chats the bot is in, next to `ScraperService`, which reads the scraper account's.

Barabot has two readers on Telegram, and both hand every message to the
same classes: `to_seen` makes a `SeenMessage`, `with_photo` downloads the
photo with the reader's own client, and the one `MessageIngest` saves it
and starts processing. Supergroup message IDs are the chat's, not the
reader's, so the same message from both readers is one row.

    ScraperService   the scraper account, through tgmux; chats marked
                     joined_scraper; live events plus a backfill
    BotScraper       the bot, straight to Telegram; chats marked
                     joined_bot; live events only

The bot reads only what Telegram sends it: messages from the moment a user
added it, none by other bots, and no history, since bots cannot page
through one. Which chats it reads is decided in the bot domain: users add
the bot, and `GroupMembership` (barabot/domains/bot/groups.py) marks the
chat joined_bot or takes the mark away. That decision and this reader share
a lock, so the first messages of a chat being claimed wait for the claim
instead of being dropped. A /start in a group is the bot's command, never a
listing.

`BotService` owns and connects the bot's client. This reader only adds
handlers, before the client connects, so updates fetched on connect find
them. It also keeps a bot-read chat's title and photo current, as the joiner
does for the scraper's chats.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any

from telethon import TelegramClient, errors, events, utils

from barabot.core.db import connect, transaction
from barabot.domains.scraper.ingest import MessageIngest
from barabot.domains.scraper.joiner import download_chat_photo
from barabot.domains.scraper.model.event import DeletedMessages
from barabot.domains.scraper.photos import PhotoDownloader
from barabot.domains.scraper.service import to_seen, with_photo

log = logging.getLogger(__name__)

START = re.compile(r"^/start(?:@(\w+))?(?:\s|$)", re.IGNORECASE)  # the bot's command; a member may send it in a group


class BotScraper:
    def __init__(
        self,
        db_path: Path,
        client: TelegramClient,
        ingest: MessageIngest,
        photos: PhotoDownloader | None,
        chat_photos: Path,
        *,
        lock: asyncio.Lock,
    ) -> None:
        """`lock` is the one `GroupMembership` holds while the bot comes into or leaves a chat."""
        self._db_path = db_path
        self._client = client
        self._ingest = ingest
        self._photos = photos
        self._chat_photos = chat_photos
        self._lock = lock

    async def start(self) -> None:
        not_private = events.NewMessage(func=lambda e: not e.is_private)
        self._client.add_event_handler(self._on_new, not_private)
        self._client.add_event_handler(self._on_edit, events.MessageEdited(func=lambda e: not e.is_private))
        self._client.add_event_handler(self._on_deleted, events.MessageDeleted())
        self._client.add_event_handler(self._on_action, events.ChatAction(func=lambda e: e.new_title or e.new_photo))

    async def run_forever(self, stop: asyncio.Event) -> None:
        await stop.wait()  # the handlers do the work

    async def stop(self) -> None:
        pass

    async def _on_new(self, event: events.NewMessage.Event) -> None:
        if START.match(event.raw_text or ""):
            return
        await self._read(event)

    async def _on_edit(self, event: events.MessageEdited.Event) -> None:
        await self._read(event)

    async def _read(self, event: Any) -> None:
        try:
            message = event.message
            seen = to_seen(message)
            if seen is not None and await self.reading(seen.chat_id):
                await self._ingest.save_message(await with_photo(self._photos, self._client, message, seen))
        except Exception:
            log.exception("Could not read a message in chat %s", event.chat_id)

    async def _on_deleted(self, event: events.MessageDeleted.Event) -> None:
        # Deletes without a chat are from private chats and basic groups, which the bot never reads.
        if event.chat_id is None or not await self.reading(event.chat_id):
            return
        await self._ingest.mark_deleted(DeletedMessages(event.chat_id, list(event.deleted_ids)))

    async def _on_action(self, event: events.ChatAction.Event) -> None:
        """A new title or photo of a chat the bot reads."""
        try:
            chat_id = event.chat_id
            if chat_id is not None and await self.reading(chat_id):
                await save_details(self._client, self._db_path, self._chat_photos, chat_id)
        except Exception:
            log.exception("Could not update the details of chat %s", event.chat_id)

    async def reading(self, chat_id: int) -> bool:
        """Whether the bot reads the chat. While a claim is in flight, after it: a chat's first messages count."""
        if await asyncio.to_thread(_reads, self._db_path, chat_id):
            return True
        if not self._lock.locked():
            return False
        async with self._lock:
            return await asyncio.to_thread(_reads, self._db_path, chat_id)


async def save_details(client: TelegramClient, db_path: Path, chat_photos: Path, chat_id: int) -> Any:
    """Look a bot-read chat up with the bot and keep its title, @username and photo; the entity, or None."""
    try:
        entity = await client.get_entity(chat_id)
    except (ValueError, errors.RPCError) as exc:
        log.warning("Cannot look up chat %s for the bot: %s", chat_id, type(exc).__name__)
        return None
    try:
        photo = await download_chat_photo(client, entity, chat_photos)
    except errors.RPCError as exc:
        log.warning("Cannot download the photo of chat %s: %s", utils.get_peer_id(entity), type(exc).__name__)
        photo = None
    await asyncio.to_thread(_save_details, db_path, chat_id, entity, photo)
    return entity


def _reads(db_path: Path, chat_id: int) -> bool:
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT 1 FROM chats WHERE chat_id = ? AND status = 'joined_bot' LIMIT 1", (chat_id,))
        return row.fetchone() is not None
    finally:
        conn.close()


def _save_details(db_path: Path, chat_id: int, entity: Any, photo: str | None) -> None:
    conn = connect(db_path)
    try:
        with transaction(conn):
            conn.execute(
                "UPDATE chats SET title = COALESCE(?, title), username = ?, photo = ?, details_at = datetime('now') "
                "WHERE chat_id = ? AND status = 'joined_bot'",
                (getattr(entity, "title", None), getattr(entity, "username", None), photo, chat_id),
            )
    finally:
        conn.close()
