"""Read listings from another barabot installation instead of Telegram.

Stage runs this way (`MIRROR_FROM=/opt/barabot` in config/.env). It has
its own bot, database and subscriptions, but no Telegram user session:
prod's scraper already stores every message of the chats it reads, so
stage copies them out of prod's database. Stage never joins a chat and
never talks to the user account.

`MirrorScraper` replaces `ScraperService`. Every round it reads prod's
messages of the chats stage watches and hands each difference to
`MessageIngest`, the same entry point the Telegram scraper uses: a message
stage has not seen, a changed text or media, or a delete. Photos are
copied from prod's media directory under the same file name. Like the
Telegram backfill and the joiner's history pull, every chat is read from
BACKFILL_HOURS back the first round it is watched, whether it was watched
at start or joined later, and then `chats.history_at` is set, which
previews wait for. Edits are followed for EDIT_WINDOW.

`MirrorJoiner` replaces the Telegram joiner. It resolves a subscription's
chats against prod's `chats` table: a chat prod has joined is joined here
with its ID, title, @username and photo; a folder prod has expanded gets
the same children. A chat prod does not read fails with a reason the Mini
App shows. Lookups are local, so failed and requested chats are tried
again every round instead of once a day. A joined chat is looked up every
round too: prod stops reading a chat when its bot is removed from one.

Prod's database is opened read-only. SQLite still writes the shared-memory
index of a WAL database for its read locks, which is why the stage unit
may write to prod's data directory.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from barabot.core.chats import READ_SQL, ChatId, ChatList, ChatRef, ChatStatus, Username, ref_from_row, ref_to_row
from barabot.core.config import Config
from barabot.core.db import connect
from barabot.domains.scraper.ingest import MessageIngest
from barabot.domains.scraper.joiner import ChatJoiner, Child, Details, Outcome
from barabot.domains.scraper.model.event import DeletedMessages, SeenMessage
from barabot.domains.scraper.service import joined_chat_ids, mark_history

log = logging.getLogger(__name__)

POLL_INTERVAL = 10.0  # seconds between rounds
EDIT_WINDOW = timedelta(hours=24)  # how far back edits and deletes are followed
RETRY_NOW = "-1 minutes"  # failed and requested chats are due again after a minute

# Prod's statuses that mean it reads a chat. 'joined' is how prod said it before the bot read chats:
# stage and prod deploy one after the other, so for a minute prod may not have migrated yet.
_PROD_READS = "('joined_scraper', 'joined_bot', 'joined')"
NOT_READ = "prod barabot does not read this chat; add it to a prod subscription first"


@dataclass(frozen=True)
class Source:
    """The installation stage reads: its database and media directories."""

    root: Path

    @property
    def db_path(self) -> Path:
        return self.root / "data" / "barabot.sqlite"

    @property
    def media_dir(self) -> Path:
        return self.root / "data" / "media"

    @property
    def chat_photos(self) -> Path:
        return self.media_dir / "chat-photos"

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn


def _copy(source_dir: Path, target_dir: Path, name: str) -> bool:
    """Copy one file under the same name unless it is already there; False when the source has none."""
    target = target_dir / name
    if target.exists():
        return True
    origin = source_dir / name
    if not origin.is_file():
        return False
    target_dir.mkdir(parents=True, exist_ok=True)
    part = target_dir / f"{name}.part"
    shutil.copyfile(origin, part)
    part.replace(target)
    return True


@dataclass(frozen=True)
class _Seen:
    """What stage already stored for a message."""

    text: str
    media: str
    deleted: bool


class MirrorScraper:
    """Copies prod's messages of the watched chats into stage through `MessageIngest`."""

    def __init__(self, cfg: Config, source: Source, ingest: MessageIngest, *, interval: float = POLL_INTERVAL) -> None:
        self.cfg = cfg
        self._source = source
        self._ingest = ingest
        self._interval = interval
        self._since: dict[int, datetime] = {}  # per chat: the oldest message date to copy
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        log.info("Mirroring listings from %s instead of Telegram", self._source.root)
        self._task = asyncio.create_task(self._loop(), name="mirror")

    async def run_forever(self, stop: asyncio.Event) -> None:
        assert self._task is not None, "start() runs first"
        stopping = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait((stopping, self._task), return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopping.cancel()
        if not stop.is_set():
            self._task.result()  # rounds catch errors, so only something fatal ends the task
            raise RuntimeError("Mirror stopped")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Mirror round failed; trying again next round")
            await asyncio.sleep(self._interval)

    async def run_once(self, now: datetime | None = None) -> int:
        """Copy what changed in prod since the last round; return how many events were ingested."""
        now = now or datetime.now(UTC)
        chats = await asyncio.to_thread(joined_chat_ids, self.cfg.db_path)
        start = now - timedelta(hours=self.cfg.backfill_hours)
        count = 0
        for chat_id in sorted(chats):
            new = chat_id not in self._since
            since = max(self._since.setdefault(chat_id, start), now - EDIT_WINDOW)
            saved, deleted = await asyncio.to_thread(self._changes, chat_id, since)
            for msg in saved:
                await self._ingest.save_message(msg)
            if deleted:
                await self._ingest.mark_deleted(DeletedMessages(chat_id, deleted))
            if new:
                await asyncio.to_thread(mark_history, self.cfg.db_path, chat_id)
            count += len(saved) + bool(deleted)
            if saved or deleted:
                log.info("Mirrored chat %s: %d message(s), %d delete(s)", chat_id, len(saved), len(deleted))
        return count

    def _changes(self, chat_id: int, since: datetime) -> tuple[list[SeenMessage], list[int]]:
        """Prod's messages that stage lacks or stores differently, and prod's deletes of messages stage has."""
        bound = since.replace(microsecond=0).isoformat()  # messages store Telegram's whole seconds
        conn = self._source.connect()
        try:
            rows = conn.execute(
                "SELECT msg_id, grouped_id, sender_id, date, text, media, deleted FROM messages "
                "WHERE chat_id = ? AND date >= ? ORDER BY msg_id",
                (chat_id, bound),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            return [], []
        seen = self._seen(chat_id, bound)
        saved: list[SeenMessage] = []
        deleted: list[int] = []
        for row in rows:
            mine = seen.get(row["msg_id"])
            if row["deleted"]:
                if mine is not None and not mine.deleted:
                    deleted.append(row["msg_id"])
                continue
            media = self._media(json.loads(row["media"]))
            if mine is not None and mine.text == row["text"] and mine.media == json.dumps(media):
                continue
            saved.append(
                SeenMessage(
                    chat_id=chat_id,
                    msg_id=row["msg_id"],
                    grouped_id=row["grouped_id"],
                    sender_id=row["sender_id"],
                    date=datetime.fromisoformat(row["date"]),
                    text=row["text"],
                    media=media,
                )
            )
        return saved, deleted

    def _seen(self, chat_id: int, bound: str) -> dict[int, _Seen]:
        conn = connect(self.cfg.db_path)
        try:
            rows = conn.execute(
                "SELECT msg_id, text, media, deleted FROM messages WHERE chat_id = ? AND date >= ?", (chat_id, bound)
            ).fetchall()
        finally:
            conn.close()
        return {row["msg_id"]: _Seen(row["text"], row["media"], bool(row["deleted"])) for row in rows}

    def _media(self, media: list[dict]) -> list[dict]:
        """Copy downloaded photos; a photo prod has no file for stays a descriptor, as when a download fails."""
        result = []
        for item in media:
            name = item.get("file")
            if name and not _copy(self._source.media_dir, self.cfg.media_dir, name):
                item = {key: value for key, value in item.items() if key not in ("file", "w", "h")}
            result.append(item)
        return result


class MirrorJoiner(ChatJoiner):
    """Resolves stage's chats against the chats prod has joined; never touches Telegram."""

    _DETAILED = READ_SQL  # stage copies the details of every chat prod reads, whoever reads it there

    def __init__(self, db_path: Path, source: Source, photos_dir: Path, *, interval: float = POLL_INTERVAL) -> None:
        super().__init__(
            db_path,
            None,
            photos_dir,
            history=_copied_by_the_mirror,
            pause=0.0,
            interval=interval,
            retry=(RETRY_NOW, RETRY_NOW),
        )
        self._source = source

    async def run_once(self) -> int:
        due = await asyncio.to_thread(self._due)
        for chat in due:
            if isinstance(chat.ref, ChatList):
                await asyncio.to_thread(self._expand_from_source, chat.id, chat.ref, chat.status)
                continue
            outcome = await asyncio.to_thread(self._resolve, chat.ref)
            if outcome.status is chat.status:
                continue  # still not readable; not worth a write and a log line every round
            await asyncio.to_thread(self._save, chat.id, outcome, chat.status)
            if outcome.status.read:
                log.info("Joined %s (%s) as chat %s from prod", chat.ref, outcome.title or "?", outcome.chat_id)
            else:
                log.info("Cannot read %s yet: %s", chat.ref, outcome.reason or outcome.status)
        # Prod can stop reading a chat, when its bot is removed from one, or read it another way. Stage follows.
        changed = 0
        for row_id, ref, status in await asyncio.to_thread(self._read_here):
            outcome = await asyncio.to_thread(self._resolve, ref)
            if outcome.status is not status:
                await asyncio.to_thread(self._save, row_id, outcome, status)
                log.info("Prod reads %s differently now: %s", ref, outcome.reason or outcome.status)
                changed += 1
        stale = await asyncio.to_thread(self._stale)
        for row_id, chat_id in stale:
            await asyncio.to_thread(self._save_details, row_id, self._details(chat_id))
        return len(due) + changed + len(stale)

    def _read_here(self) -> list[tuple[int, ChatRef, ChatStatus]]:
        """Stage's read chats that active subscriptions name, folder rows aside."""
        conn = connect(self._db_path)
        try:
            rows = conn.execute(
                f"SELECT c.id, c.kind, c.value, c.status FROM chats c WHERE c.status IN {READ_SQL} AND c.kind != 'list' "
                "AND EXISTS (SELECT 1 FROM subscription_chats sc JOIN subscriptions s ON s.id = sc.subscription_id "
                "            WHERE sc.chat = c.id AND s.active = 1)"
            ).fetchall()
        finally:
            conn.close()
        return [(row["id"], ref_from_row(row["kind"], row["value"]), ChatStatus(row["status"])) for row in rows]

    def _find(self, conn: sqlite3.Connection, ref) -> sqlite3.Row | None:
        kind, value = ref_to_row(ref)
        row = conn.execute("SELECT * FROM chats WHERE kind = ? AND value = ?", (kind, value)).fetchone()
        if row is not None:
            return row
        # Prod may know the chat under another reference: a folder child, or a link instead of a name.
        match ref:
            case Username(name):
                return conn.execute(
                    f"SELECT * FROM chats WHERE lower(username) = ? AND status IN {_PROD_READS} LIMIT 1", (name,)
                ).fetchone()
            case ChatId(chat_id):
                return conn.execute(
                    f"SELECT * FROM chats WHERE chat_id = ? AND status IN {_PROD_READS} LIMIT 1", (chat_id,)
                ).fetchone()
        return None

    def _resolve(self, ref) -> Outcome:
        conn = self._source.connect()
        try:
            row = self._find(conn, ref)
        finally:
            conn.close()
        return _outcome(row)

    def _expand_from_source(self, row_id: int, ref: ChatList, status: ChatStatus) -> None:
        conn = self._source.connect()
        try:
            folder = self._find(conn, ref)
            children = (
                conn.execute("SELECT * FROM chats WHERE parent_id = ? ORDER BY id", (folder["id"],)).fetchall()
                if folder is not None and folder["status"] == ChatStatus.EXPANDED
                else []
            )
        finally:
            conn.close()
        if folder is None or folder["status"] != ChatStatus.EXPANDED:
            outcome = _outcome(folder) if folder is None or folder["status"] == ChatStatus.FAILED else _waiting()
            if outcome.status is status:
                return
            self._save(row_id, outcome, status)
            log.info("Cannot read folder %s yet: %s", ref, outcome.reason)
            return
        joined = self._save_expansion(
            row_id, folder["title"], [Child(row["kind"], row["value"], _outcome(row)) for row in children]
        )
        log.info("Expanded folder %s from prod: %d chat(s) joined", ref, len(joined))

    def _details(self, chat_id: int) -> Details | None:
        conn = self._source.connect()
        try:
            row = conn.execute(
                f"SELECT title, username, photo FROM chats WHERE chat_id = ? AND status IN {_PROD_READS} "
                "ORDER BY details_at IS NULL, details_at DESC LIMIT 1",
                (chat_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        photo = row["photo"]
        if photo and not _copy(self._source.chat_photos, self._photos_dir, photo):
            photo = None
        return Details(row["title"], row["username"], photo)


async def _copied_by_the_mirror(chat_id: int) -> int:
    """MirrorJoiner never joins through Telegram; MirrorScraper copies a new chat's history on its next round."""
    return 0


def _waiting() -> Outcome:
    return Outcome(ChatStatus.REQUESTED, reason="prod has not joined it yet")


def _outcome(row: sqlite3.Row | None) -> Outcome:
    """What stage records for a chat, given prod's row for it."""
    if row is None:
        return Outcome(ChatStatus.FAILED, reason=NOT_READ)
    match row["status"]:
        case ChatStatus.JOINED_SCRAPER | ChatStatus.JOINED_BOT:
            # Stage keeps prod's status, so its Mini App shows who reads the chat on prod.
            return Outcome(ChatStatus(row["status"]), row["chat_id"], row["title"])
        case "joined":  # prod before its migration, see _PROD_READS
            return Outcome(ChatStatus.JOINED_SCRAPER, row["chat_id"], row["title"])
        case ChatStatus.FAILED:
            return Outcome(ChatStatus.FAILED, row["chat_id"], row["title"], reason="prod could not join it either")
        case _:
            return _waiting()
