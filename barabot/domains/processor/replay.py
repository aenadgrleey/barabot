"""`Replayer`: run a subscription's texts over stored listings, and notify nobody.

Every preview rests on this: the bot's /preview, the MCP connector's
preview_subscription, the admin CLI. Two modes:

    recent     the newest listings of some chats posted in the last `hours`,
               at most `limit` of them; a flea market posts hundreds a day
    versions   exact listing versions, read from `listing_versions`: the text
               and media the decider read then, not what the post says now

Each listing goes through the active decider, the one the processor uses,
with the processor's own match rule from `matching.py`: the text first,
then the photos for an answer that asks for them, when the photos are on
disk. The result keeps the probabilities and how far each is from its
threshold, since Jev answers some posts differently from run to run.

Replay only reads. It never writes `matches` or `deliveries`, so it cannot
send or change a notification. Its decider requests are charged to the
user who asked, whole, under the `preview` source of the spend ledger;
they count toward the decider's spend limit, and the mock decider is free.
Every run on a user surface records `replay.ran`, see barabot/core/events.py.

Only chats barabot reads have listings. Each `ChatReport` says what is
stored of a chat: the scraper reads it and pulled its recent history, it
is still pulling it, the bot reads it and has only what came after the bot
joined (bots cannot read history), or barabot is not in it yet.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, NamedTuple

from barabot.core import events
from barabot.core.chats import ChatStatus, message_link, ref_from_row
from barabot.core.db import connect
from barabot.domains.budget import BudgetExhausted
from barabot.domains.processor.matching import (
    AUTHOR_MIN,
    FITS_MIN,
    Decider,
    DeciderUnavailable,
    Decision,
    PhotosRejected,
    Subscription,
    merge_rounds,
    photo_round,
)

log = logging.getLogger(__name__)

DEFAULT_HOURS = 24
MAX_HOURS = 7 * 24
DEFAULT_LISTINGS = 50
MAX_LISTINGS = 200
SNIPPET = 200  # characters of a listing's text in a result
CONCURRENCY = 4  # decider requests in flight, for all replays of the process together

# (listings decided so far, listings to decide)
Progress = Callable[[int, int], Awaitable[None]]


@dataclass(frozen=True)
class Wording:
    """The three texts a decider reads, saved or not."""

    author: str
    author_not: str | None
    query: str


class VersionRef(NamedTuple):
    """One listing version, as `matches` and `listing_versions` key it."""

    chat_id: int
    album: bool
    ref: int
    version: int


class History(StrEnum):
    """What barabot has stored of a chat."""

    FULL = "full"  # the scraper reads it and stored its recent history
    PULLING = "pulling"  # the scraper joined it and is reading its recent history now
    BOT = "bot"  # the bot reads it: only what came after the bot joined, bots cannot read history
    JOINING = "joining"  # not read yet: barabot is joining it, or an admin has to approve
    NONE = "none"  # barabot cannot read it


@dataclass(frozen=True)
class ChatReport:
    chat: str  # as the user named it: @name, a link or an ID
    chat_id: int | None
    title: str | None
    status: str  # chats.status
    history: str  # a History value
    since: str | None  # UTC date of the oldest message stored for it; None when there is none

    @property
    def waiting(self) -> bool:
        """Whether its listings may still come: it is being joined or its history is being read."""
        return self.history in (History.PULLING, History.JOINING)


@dataclass(frozen=True)
class Replayed:
    """One listing's answer. `error` is set, and the answer fields empty, when the decider failed on it."""

    chat_id: int
    album: bool
    ref: int
    version: int
    matched: bool
    author_p: float
    author_margin: float  # author_p - AUTHOR_MIN: below zero the author role fails
    choice: str  # fits | does_not_fit | unclear
    p_fits: float
    fits_margin: float  # p_fits - FITS_MIN: below zero "fits" is too unsure to match
    round: int  # 1: text only, 2: text and photos
    posted_at: str | None
    snippet: str
    link: str | None
    error: str | None = None


@dataclass(frozen=True)
class Replay:
    mode: str  # recent | versions
    decider: str  # source/model#prompt of the decider that answered; '' when nothing was asked
    since: str | None  # recent: the start of the window, UTC
    available: int  # listings in the window, before `limit` cut them
    listings: tuple[Replayed, ...]  # newest first
    chats: tuple[ChatReport, ...]
    stopped: str | None = None  # "budget": the spend limit was reached, the rest went unchecked

    @property
    def checked(self) -> int:
        return sum(1 for item in self.listings if item.error is None)

    @property
    def failed(self) -> int:
        return sum(1 for item in self.listings if item.error is not None)

    @property
    def matched(self) -> list[Replayed]:
        return [item for item in self.listings if item.matched]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.update(checked=self.checked, matched=len(self.matched))
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Replay:
        return cls(
            mode=data["mode"],
            decider=data["decider"],
            since=data["since"],
            available=data["available"],
            listings=tuple(Replayed(**item) for item in data["listings"]),
            chats=tuple(ChatReport(**chat) for chat in data["chats"]),
            stopped=data.get("stopped"),
        )


@dataclass(frozen=True)
class _Stored:
    """A listing as the decider reads it, with what a result shows of it."""

    chat_id: int
    album: bool
    ref: int
    version: int
    text: str
    media: list[dict]
    posted_at: str | None
    link: str | None

    def photo_files(self) -> list[str]:
        return [m["file"] for m in self.media if m.get("type") == "photo" and m.get("file")]


class Replayer:
    """One instance per process: it holds the decider and the cap on requests in flight."""

    def __init__(self, db_path: Path, media_dir: Path, decider: Decider, *, concurrency: int = CONCURRENCY) -> None:
        self._db_path = db_path
        self._media_dir = media_dir
        self._decider = decider
        self._slots = asyncio.Semaphore(concurrency)

    async def recent(
        self,
        user_id: int,
        wording: Wording,
        chats: Sequence[int],
        *,
        hours: int,
        limit: int,
        subscription_id: int | None = None,
        surface: events.Surface | None = None,
        job: str | None = None,
        progress: Progress | None = None,
    ) -> Replay:
        """The newest listings of `chats`, `chats` rows by ID, posted in the last `hours`; at most `limit`.

        `surface` records `replay.ran` there; the admin CLI passes None and records nothing.
        """
        since = datetime.now(UTC) - timedelta(hours=hours)
        stored, available, reports = await asyncio.to_thread(self._recent_blocking, chats, since, limit)
        return await self._replay(
            "recent",
            user_id,
            wording,
            stored,
            available,
            reports,
            since=since.strftime("%Y-%m-%d %H:%M:%S"),
            subscription_id=subscription_id,
            surface=surface,
            job=job,
            progress=progress,
        )

    async def versions(
        self,
        user_id: int,
        wording: Wording,
        versions: Sequence[VersionRef],
        *,
        subscription_id: int | None = None,
        surface: events.Surface | None = None,
        job: str | None = None,
    ) -> Replay:
        """Exact listing versions as the decider read them; versions never decided are left out."""
        stored, reports = await asyncio.to_thread(self._versions_blocking, versions)
        return await self._replay(
            "versions",
            user_id,
            wording,
            stored,
            len(stored),
            reports,
            since=None,
            subscription_id=subscription_id,
            surface=surface,
            job=job,
            progress=None,
        )

    def chat_reports(self, chats: Sequence[int]) -> list[ChatReport]:
        """What is stored of each of `chats` rows, a folder as the chats it brought. Blocking."""
        conn = connect(self._db_path)
        try:
            return _reports(conn, _chat_rows(conn, chats))
        finally:
            conn.close()

    async def _replay(
        self,
        mode: str,
        user_id: int,
        wording: Wording,
        stored: list[_Stored],
        available: int,
        reports: list[ChatReport],
        *,
        since: str | None,
        subscription_id: int | None,
        surface: events.Surface | None,
        job: str | None,
        progress: Progress | None,
    ) -> Replay:
        subscription = Subscription(subscription_id or 0, wording.author, wording.author_not, wording.query)
        budget_out = asyncio.Event()
        answered_by: set[str] = set()
        done = 0

        async def one(listing: _Stored) -> Replayed | None:
            nonlocal done
            async with self._slots:
                if budget_out.is_set():
                    return None
                try:
                    decision = await self._decide(listing, subscription, user_id)
                except BudgetExhausted:
                    budget_out.set()
                    return None
                except DeciderUnavailable as exc:
                    log.warning("Decider unavailable for a preview of %s: %s", listing.link or listing.chat_id, exc)
                    replayed = _failed(listing, str(exc))
                else:
                    answered_by.add(decision.decider)
                    replayed = _replayed(listing, decision)
            done += 1
            if progress is not None:
                await progress(done, len(stored))
            return replayed

        answers = await asyncio.gather(*(one(listing) for listing in stored))
        listings = tuple(answer for answer in answers if answer is not None)
        replay = Replay(
            mode=mode,
            decider=", ".join(sorted(answered_by)),
            since=since,
            available=available,
            listings=listings,
            chats=tuple(reports),
            stopped="budget" if budget_out.is_set() else None,
        )
        if surface is not None:
            await events.arecord(
                self._db_path,
                user_id,
                surface,
                "replay.ran",
                subscription_id=subscription_id,
                job=job,
                mode=mode,
                checked=replay.checked,
                matched=len(replay.matched),
                available=available,
                failed=replay.failed,
                stopped=replay.stopped,
            )
        return replay

    async def _decide(self, listing: _Stored, subscription: Subscription, user_id: int) -> Decision:
        """The processor's rounds for one subscription: the text, then the photos if the answer asks for them."""
        first = await self._decider.decide(listing.text, [subscription], preview_user=user_id)
        photos = [self._media_dir / name for name in listing.photo_files()]
        photos = [path for path in photos if path.is_file()]
        if not photo_round(first) or not photos:
            return first[0]
        try:
            second = await self._decider.decide(listing.text, [subscription], photos, preview_user=user_id)
        except PhotosRejected as exc:
            log.warning("Decider rejected the photos of a preview listing: %s", exc)
            return first[0]
        return merge_rounds(first, second)[0]

    # Blocking reads; they run in a worker thread.

    def _recent_blocking(
        self, chats: Sequence[int], since: datetime, limit: int
    ) -> tuple[list[_Stored], int, list[ChatReport]]:
        conn = connect(self._db_path)
        try:
            rows = _chat_rows(conn, chats)
            reports = _reports(conn, rows)
            chat_ids = sorted({row["chat_id"] for row in rows if row["chat_id"] is not None})
            if not chat_ids:
                return [], 0, reports
            marks = ",".join("?" * len(chat_ids))
            found = conn.execute(
                "SELECT l.chat_id, l.album, l.ref, l.version, l.text, l.media, "
                "min(m.msg_id) AS msg_id, min(m.date) AS posted_at FROM listings l "
                "JOIN messages m ON m.chat_id = l.chat_id AND m.listing_album = l.album AND m.listing_ref = l.ref "
                f"WHERE l.chat_id IN ({marks}) AND l.version > 0 AND l.removed = 0 "
                "GROUP BY l.chat_id, l.album, l.ref HAVING min(m.date) >= ? ORDER BY posted_at DESC",
                # Messages store Telegram's whole seconds with the zone, as isoformat writes them.
                (*chat_ids, since.replace(microsecond=0).isoformat()),
            ).fetchall()
            names = _usernames(conn, chat_ids)
        finally:
            conn.close()
        stored = [_stored(row, row["text"] or "", row["media"] or "[]", names) for row in found[:limit]]
        return stored, len(found), reports

    def _versions_blocking(self, versions: Sequence[VersionRef]) -> tuple[list[_Stored], list[ChatReport]]:
        conn = connect(self._db_path)
        try:
            found = []
            for version in dict.fromkeys(versions):
                row = conn.execute(
                    "SELECT v.chat_id, v.album, v.ref, v.version, v.text, v.media, "
                    "(SELECT min(msg_id) FROM messages m WHERE m.chat_id = v.chat_id AND m.listing_album = v.album "
                    " AND m.listing_ref = v.ref) AS msg_id, "
                    "(SELECT min(date) FROM messages m WHERE m.chat_id = v.chat_id AND m.listing_album = v.album "
                    " AND m.listing_ref = v.ref) AS posted_at "
                    "FROM listing_versions v WHERE v.chat_id = ? AND v.album = ? AND v.ref = ? AND v.version = ?",
                    (version.chat_id, int(version.album), version.ref, version.version),
                ).fetchone()
                if row is not None:
                    found.append(row)
            chat_ids = sorted({row["chat_id"] for row in found})
            marks = ",".join("?" * len(chat_ids))
            rows = (
                conn.execute(f"SELECT * FROM chats WHERE chat_id IN ({marks}) ORDER BY id", chat_ids).fetchall()
                if chat_ids
                else []
            )
            reports = _reports(conn, _unique(rows))
            names = _usernames(conn, chat_ids)
        finally:
            conn.close()
        return [_stored(row, row["text"], row["media"], names) for row in found], reports


def _stored(row: sqlite3.Row, text: str, media: str, names: dict[int, str]) -> _Stored:
    msg_id = row["msg_id"]
    return _Stored(
        chat_id=row["chat_id"],
        album=bool(row["album"]),
        ref=row["ref"],
        version=row["version"],
        text=text,
        media=json.loads(media),
        posted_at=_utc(row["posted_at"]) if row["posted_at"] else None,
        link=message_link(row["chat_id"], msg_id, names.get(row["chat_id"])) if msg_id is not None else None,
    )


def _replayed(listing: _Stored, d: Decision) -> Replayed:
    return Replayed(
        chat_id=listing.chat_id,
        album=listing.album,
        ref=listing.ref,
        version=listing.version,
        matched=d.matched,
        author_p=round(d.author_p, 3),
        author_margin=round(d.author_p - AUTHOR_MIN, 3),
        choice=d.choice,
        p_fits=round(d.p_fits, 3),
        fits_margin=round(d.p_fits - FITS_MIN, 3),
        round=d.round,
        posted_at=listing.posted_at,
        snippet=snippet(listing.text),
        link=listing.link,
    )


def _failed(listing: _Stored, error: str) -> Replayed:
    return Replayed(
        chat_id=listing.chat_id,
        album=listing.album,
        ref=listing.ref,
        version=listing.version,
        matched=False,
        author_p=0.0,
        author_margin=-AUTHOR_MIN,
        choice="",
        p_fits=0.0,
        fits_margin=-FITS_MIN,
        round=0,
        posted_at=listing.posted_at,
        snippet=snippet(listing.text),
        link=listing.link,
        error=error,
    )


def snippet(text: str, limit: int = SNIPPET) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _chat_rows(conn: sqlite3.Connection, chats: Sequence[int]) -> list[sqlite3.Row]:
    """`chats` rows by ID, an expanded folder replaced by the chats it brought."""
    if not chats:
        return []
    marks = ",".join("?" * len(chats))
    rows = conn.execute(f"SELECT * FROM chats WHERE id IN ({marks}) ORDER BY id", list(chats)).fetchall()
    result: list[sqlite3.Row] = []
    for row in rows:
        if row["status"] == ChatStatus.EXPANDED:
            result.extend(conn.execute("SELECT * FROM chats WHERE parent_id = ? ORDER BY id", (row["id"],)))
        else:
            result.append(row)
    return _unique(result)


def _unique(rows: Sequence[sqlite3.Row]) -> list[sqlite3.Row]:
    """One row per chat: @name and the marked ID of one chat are two rows; the one barabot reads wins."""
    by_chat: dict[object, sqlite3.Row] = {}
    for row in rows:
        key = row["chat_id"] if row["chat_id"] is not None else ("row", row["id"])
        kept = by_chat.get(key)
        if kept is None or (_rank(row) < _rank(kept)):
            by_chat[key] = row
    return list(by_chat.values())


def _rank(row: sqlite3.Row) -> int:
    order = [History.FULL, History.BOT, History.PULLING, History.JOINING, History.NONE]
    return order.index(_history(row))


def _history(row: sqlite3.Row) -> History:
    match row["status"]:
        case ChatStatus.JOINED_SCRAPER:
            return History.FULL if row["history_at"] else History.PULLING
        case ChatStatus.JOINED_BOT:
            return History.BOT
        case ChatStatus.PENDING | ChatStatus.REQUESTED:
            return History.JOINING
        case _:
            return History.NONE


def _reports(conn: sqlite3.Connection, rows: Sequence[sqlite3.Row]) -> list[ChatReport]:
    reports = []
    for row in rows:
        since = None
        if row["chat_id"] is not None:
            oldest = conn.execute("SELECT min(date) FROM messages WHERE chat_id = ?", (row["chat_id"],)).fetchone()[0]
            since = _utc(oldest) if oldest else None
        reports.append(
            ChatReport(
                chat=str(ref_from_row(row["kind"], row["value"])),
                chat_id=row["chat_id"],
                title=row["title"],
                status=row["status"],
                history=_history(row).value,
                since=since,
            )
        )
    return reports


def _utc(stored: str) -> str:
    """A message date as stored, in ISO with its zone, as 'YYYY-MM-DD HH:MM:SS' in UTC."""
    moment = datetime.fromisoformat(stored)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _usernames(conn: sqlite3.Connection, chat_ids: Sequence[int]) -> dict[int, str]:
    """A public @username per chat, for links that open for anyone; as Telegram spells it, or as the user named it."""
    if not chat_ids:
        return {}
    marks = ",".join("?" * len(chat_ids))
    names: dict[int, str] = {}
    for row in conn.execute(
        f"SELECT chat_id, kind, value, username FROM chats WHERE chat_id IN ({marks}) ORDER BY id", list(chat_ids)
    ):
        name = row["username"] or (row["value"] if row["kind"] == "username" else None)
        if name and row["chat_id"] not in names:
            names[row["chat_id"]] = name
    return names
