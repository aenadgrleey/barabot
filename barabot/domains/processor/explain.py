"""Why a post reached a user, or did not: the stored decisions on it, per subscription of theirs.

Every surface explains the same way:

    /why in the bot        a reply to a listing message: `deliveries` names the
                           listing and the version the message shows
    explain_post (MCP)     a t.me link to the post: `messages` names the
                           listing; the version is the one the bot showed the
                           user, else the newest one decided
    the bot's agent        the same tool, with the link of the notification
                           the user replies to (`delivered_post`)

Nothing is decided again here: the answer is read from `matches`, the
decisions processing saved for that listing version, joined with the
subscription text each was made on (`subscription_revisions`). Only the
user's own active subscriptions are shown.

`reason` names why a check matched or not with the processor's own rule
(`matching.py`), so the bot's sentences and the connector's JSON say the
same thing.

Blocking; call through `asyncio.to_thread` from async code.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from barabot.core.chats import message_link
from barabot.core.db import ListingKey, connect
from barabot.domains.processor.matching import AUTHOR_MIN, FITS, FITS_MIN, UNCLEAR

Reason = Literal["matched", "author_low", "unclear", "not_fits", "unsure"]

# t.me/name/123, t.me/name/7/123 (a topic), t.me/c/1234567890/123, with or without https:// and a ?query
_POST_LINK = re.compile(
    r"(?:https?://)?(?:t|telegram)\.me/(?:s/)?(?:(?P<c>c)/(?P<internal>\d+)|(?P<username>[A-Za-z][A-Za-z0-9_]{3,31}))"
    r"(?:/\d+)?/(?P<msg_id>\d+)/?(?:[?#].*)?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Check:
    """One subscription of the user checked on one listing version."""

    subscription_id: int
    author: str
    query: str
    author_p: float
    choice: str
    p_fits: float
    matched: bool
    round: int
    earlier_wording: bool  # decided on an older revision of the subscription's texts

    @property
    def reason(self) -> Reason:
        """Why it matched or not, by the processor's rule."""
        if self.matched:
            return "matched"
        if self.author_p < AUTHOR_MIN:
            return "author_low"
        if self.choice == UNCLEAR:
            return "unclear"
        if self.choice != FITS:
            return "not_fits"
        return "unsure"

    def to_dict(self) -> dict[str, Any]:
        """The check as the connector returns it."""
        return {
            "subscription_id": self.subscription_id,
            "matched": self.matched,
            "reason": self.reason,
            "author": self.author,
            "author_p": self.author_p,
            "author_min": AUTHOR_MIN,
            "query": self.query,
            "choice": self.choice,
            "p_fits": self.p_fits,
            "fits_min": FITS_MIN,
            "photos_checked": self.round == 2,
            "earlier_wording": self.earlier_wording,
        }


@dataclass(frozen=True)
class DeliveredPost:
    """A listing a bot message showed the user: what the bot's agent gets with a reply to that message."""

    key: ListingKey
    version: int
    link: str | None  # None once every message of the post is deleted


class NotAPost(ValueError):
    """The link does not lead to a post barabot has; the message is safe to show."""


def delivered_checks(db_path: Path, user_id: int, message_id: int) -> list[Check] | None:
    """The checks behind a bot message; None when the message is not a listing the bot sent this user."""
    conn = connect(db_path)
    try:
        shown = _delivery(conn, user_id, message_id)
        if shown is None:
            return None
        return _checks(
            conn, user_id, ListingKey.from_row(shown["chat_id"], shown["album"], shown["ref"]), shown["version"]
        )
    finally:
        conn.close()


def delivered_post(db_path: Path, user_id: int, message_id: int) -> DeliveredPost | None:
    """The listing a bot message shows, or None when the message is not a listing the bot sent this user."""
    conn = connect(db_path)
    try:
        shown = _delivery(conn, user_id, message_id)
        if shown is None:
            return None
        key = ListingKey.from_row(shown["chat_id"], shown["album"], shown["ref"])
        return DeliveredPost(key, shown["version"], listing_link(conn, key))
    finally:
        conn.close()


def post_checks(db_path: Path, user_id: int, link: str) -> tuple[DeliveredPost, list[Check]]:
    """The post a t.me link leads to and the user's checks on it. Raises NotAPost."""
    found = _POST_LINK.fullmatch(link.strip())
    if found is None:
        raise NotAPost("not a link to a Telegram post; give one such as https://t.me/chatname/123")
    msg_id = int(found["msg_id"])
    conn = connect(db_path)
    try:
        if found["internal"]:
            chat_ids = [-1_000_000_000_000 - int(found["internal"])]
        else:
            name = found["username"].lower()
            rows = conn.execute(
                "SELECT DISTINCT chat_id FROM chats WHERE chat_id IS NOT NULL "
                "AND ((kind = 'username' AND value = ?) OR lower(username) = ?)",
                (name, name),
            ).fetchall()
            chat_ids = [row["chat_id"] for row in rows]
        if not chat_ids:
            raise NotAPost("barabot does not read that chat")
        marks = ",".join("?" * len(chat_ids))
        message = conn.execute(
            f"SELECT chat_id, listing_album, listing_ref FROM messages WHERE chat_id IN ({marks}) AND msg_id = ?",
            (*chat_ids, msg_id),
        ).fetchone()
        if message is None:
            raise NotAPost("barabot has no such post: it arrived before barabot read the chat, or is not a listing")
        key = ListingKey.from_row(message["chat_id"], message["listing_album"], message["listing_ref"])
        version = _shown_version(conn, user_id, key)
        if version is None:
            return DeliveredPost(key, 0, listing_link(conn, key)), []
        return DeliveredPost(key, version, listing_link(conn, key)), _checks(conn, user_id, key, version)
    finally:
        conn.close()


def listing_link(conn: sqlite3.Connection, key: ListingKey) -> str | None:
    """Link to the listing's first live message, by username when the chat has a public one."""
    msg = conn.execute(
        "SELECT min(msg_id) AS msg_id FROM messages "
        "WHERE chat_id = ? AND listing_album = ? AND listing_ref = ? AND deleted = 0",
        key,
    ).fetchone()
    if msg is None or msg["msg_id"] is None:
        return None
    chat = conn.execute(
        "SELECT value FROM chats WHERE chat_id = ? AND kind = 'username' ORDER BY id LIMIT 1", (key.chat_id,)
    ).fetchone()
    return message_link(key.chat_id, msg["msg_id"], chat["value"] if chat else None)


def _delivery(conn: sqlite3.Connection, user_id: int, message_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT chat_id, album, ref, version FROM deliveries WHERE user_id = ? AND bot_message_id = ?",
        (user_id, message_id),
    ).fetchone()


def _shown_version(conn: sqlite3.Connection, user_id: int, key: ListingKey) -> int | None:
    """The version the bot showed the user, else the newest one any subscription of theirs was checked on."""
    delivered = conn.execute(
        "SELECT version FROM deliveries WHERE chat_id = ? AND album = ? AND ref = ? AND user_id = ?",
        (*key, user_id),
    ).fetchone()
    if delivered is not None:
        return delivered["version"]
    newest = conn.execute(
        "SELECT max(m.version) AS version FROM matches m JOIN subscriptions s ON s.id = m.subscription_id "
        "WHERE m.chat_id = ? AND m.album = ? AND m.ref = ? AND s.user_id = ? AND s.active = 1",
        (*key, user_id),
    ).fetchone()
    return newest["version"] if newest is not None else None


def _checks(conn: sqlite3.Connection, user_id: int, key: ListingKey, version: int) -> list[Check]:
    rows = conn.execute(
        "SELECT m.subscription_id, m.author_p, m.choice, m.p_fits, m.matched, m.round, "
        "m.subscription_revision, s.revision, coalesce(r.author, s.author) AS author, "
        "coalesce(r.query, s.query) AS query FROM matches m "
        "JOIN subscriptions s ON s.id = m.subscription_id "
        "LEFT JOIN subscription_revisions r ON r.subscription_id = m.subscription_id "
        "AND r.revision = m.subscription_revision "
        "WHERE m.chat_id = ? AND m.album = ? AND m.ref = ? AND m.version = ? AND s.user_id = ? AND s.active = 1 "
        "ORDER BY m.matched DESC, s.id",
        (*key, version, user_id),
    ).fetchall()
    return [
        Check(
            subscription_id=row["subscription_id"],
            author=row["author"],
            query=row["query"],
            author_p=row["author_p"],
            choice=row["choice"],
            p_fits=row["p_fits"],
            matched=bool(row["matched"]),
            round=row["round"],
            earlier_wording=row["subscription_revision"] != row["revision"],
        )
        for row in rows
    ]
