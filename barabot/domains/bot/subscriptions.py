"""Subscription storage. The bot domain owns writes; processing only reads.

Users reach these functions through `barabot.api.BarabotApi`: bot commands,
the agent, MCP and the Mini App. The `python -m barabot subscription` CLI
calls them directly as an admin tool. Blocking; call through
`asyncio.to_thread` from async code.

Chats are stored as the user named them, as a `ChatRef` in `chats` (see
barabot/core/chats.py). Saving a subscription never talks to Telegram:
the scraper resolves new chats, joins them and updates their status on
its own schedule. A chat row stays when no subscription points to it any
more.

The scraper reads a folder link once and links the chats it extracted to
every subscription that named the folder by then. Naming a folder that is
already read links its chats here, so a new subscription and a changed
chat list both keep them. `named_chats` is the list the user wrote: the
chats a folder brought in are left out.

`revision` counts changes to the text the decider reads: author,
author_not, query and terms. Changing only the chats keeps it. Every revision's
text is also kept in `subscription_revisions`, since matches name the
revision they decided.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from barabot.core.chats import ChatId, ChatRef, ChatStatus, parse_chat, ref_from_row, ref_to_row
from barabot.core.db import connect, transaction
from barabot.core.unset import UNSET, Unset

_T = TypeVar("_T")

MAX_TERMS = 10
MAX_TERM = 40  # characters


@dataclass(frozen=True)
class SubscriptionChat:
    ref: ChatRef
    chat_id: int | None  # Telegram chat ID once resolved
    title: str | None
    status: ChatStatus
    folder: ChatRef | None = None  # the folder link this chat was extracted from
    username: str | None = None  # public @username without @, once the joiner looked it up
    photo: str | None = None  # file name of the chat photo, once the joiner downloaded it


@dataclass(frozen=True)
class SubscriptionRow:
    id: int
    user_id: int
    author: str
    author_not: str | None
    query: str
    active: bool
    revision: int
    chats: tuple[SubscriptionChat, ...]
    # Words the subscriber names that the decider may not know, see barabot/domains/processor/matching.py
    terms: tuple[str, ...] = ()


def clean_text(author: str, query: str, author_not: str | None) -> tuple[str, str, str | None]:
    """Strip the texts; an empty author_not means none."""
    author, query = author.strip(), query.strip()
    if not author or not query:
        raise ValueError("author and query are required")
    return author, query, (author_not or "").strip() or None


def clean_terms(terms: Sequence[str]) -> tuple[str, ...]:
    """Strip, drop empty ones and repeats in any case, keep the order."""
    cleaned: dict[str, str] = {}
    for term in terms:
        term = " ".join(term.split())
        if term:
            cleaned.setdefault(term.casefold(), term)
    if len(cleaned) > MAX_TERMS:
        raise ValueError(f"at most {MAX_TERMS} terms")
    if any(len(term) > MAX_TERM for term in cleaned.values()):
        raise ValueError(f"a term is at most {MAX_TERM} characters")
    return tuple(cleaned.values())


def parse_chats(chats: Sequence[str | int]) -> list[ChatRef]:
    """Parse and deduplicate, keeping the user's order."""
    if not chats:
        raise ValueError("a subscription needs at least one chat")
    return list(dict.fromkeys(parse_chat(raw) for raw in chats))


def save(
    db_path: Path,
    *,
    user_id: int,
    subscription_id: int | None = None,
    author: str | Unset = UNSET,
    author_not: str | None | Unset = UNSET,
    query: str | Unset = UNSET,
    chats: Sequence[str | int] | Unset = UNSET,
    terms: Sequence[str] | Unset = UNSET,
) -> SubscriptionRow | None:
    """Create a subscription, or change the user's active one with `subscription_id`.

    The only way to write a subscription, so a new one and a changed one go
    through the same checks. A new subscription needs author, query and chats.
    For an existing one UNSET keeps a field and `chats` replaces the whole
    list. Returns None if `subscription_id` is missing, removed or someone else's.
    """
    refs = None if chats is UNSET else parse_chats(chats)
    conn = connect(db_path)
    try:
        with transaction(conn):
            current = None
            if subscription_id is not None:
                rows = _select(conn, "id = ? AND user_id = ? AND active = 1", (subscription_id, user_id))
                if not rows:
                    return None
                current = rows[0]
            text = clean_text(
                _keep(author, current.author if current else ""),
                _keep(query, current.query if current else ""),
                _keep(author_not, current.author_not if current else None),
            )
            kept_terms = clean_terms(_keep(terms, current.terms if current else ()))
            stored_terms = json.dumps(list(kept_terms), ensure_ascii=False)
            if current is None:
                if refs is None:
                    raise ValueError("a subscription needs at least one chat")
                sub_id = int(
                    conn.execute(
                        "INSERT INTO subscriptions (user_id, author, query, author_not, terms) "
                        "VALUES (?, ?, ?, ?, ?) RETURNING id",
                        (user_id, *text, stored_terms),
                    ).fetchone()["id"]
                )
                _keep_revision(conn, sub_id)
            else:
                sub_id = current.id
                if (*text, kept_terms) != (current.author, current.query, current.author_not, current.terms):
                    conn.execute(
                        "UPDATE subscriptions SET author = ?, query = ?, author_not = ?, terms = ?, "
                        "revision = revision + 1 WHERE id = ?",
                        (*text, stored_terms, sub_id),
                    )
                    _keep_revision(conn, sub_id)
            if refs is not None:
                conn.execute("DELETE FROM subscription_chats WHERE subscription_id = ?", (sub_id,))
                _link_chats(conn, sub_id, refs)
            return _select(conn, "id = ?", (sub_id,))[0]
    finally:
        conn.close()


def get(db_path: Path, subscription_id: int, *, user_id: int) -> SubscriptionRow | None:
    """The user's active subscription, or None if it is missing, removed or someone else's."""
    conn = connect(db_path)
    try:
        rows = _select(conn, "id = ? AND user_id = ? AND active = 1", (subscription_id, user_id))
    finally:
        conn.close()
    return rows[0] if rows else None


def list_all(db_path: Path, *, user_id: int | None = None, active_only: bool = False) -> list[SubscriptionRow]:
    conn = connect(db_path)
    try:
        return _select(conn, "(? IS NULL OR user_id = ?) AND (? = 0 OR active = 1)", (user_id, user_id, active_only))
    finally:
        conn.close()


def named_chats(row: SubscriptionRow) -> list[ChatRef]:
    """The chats the user named, without the ones extracted from a folder this subscription names."""
    refs = {chat.ref for chat in row.chats}
    return [chat.ref for chat in row.chats if chat.folder is None or chat.folder not in refs]


def _keep_revision(conn: sqlite3.Connection, subscription_id: int) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO subscription_revisions (subscription_id, revision, author, author_not, query, terms) "
        "SELECT id, revision, author, author_not, query, terms FROM subscriptions WHERE id = ?",
        (subscription_id,),
    )


def deactivate(db_path: Path, subscription_id: int, *, user_id: int | None = None) -> bool:
    """Turn the subscription off. With user_id, only that user's subscription."""
    conn = connect(db_path)
    try:
        with transaction(conn):
            row = conn.execute(
                "UPDATE subscriptions SET active = 0 WHERE id = ? AND active = 1 AND (? IS NULL OR user_id = ?) "
                "RETURNING id",
                (subscription_id, user_id, user_id),
            ).fetchone()
    finally:
        conn.close()
    return row is not None


def _keep(value: _T | Unset, current: _T) -> _T:
    return current if isinstance(value, Unset) else value


def _link_chats(conn: sqlite3.Connection, subscription_id: int, refs: Sequence[ChatRef]) -> None:
    for ref in refs:
        kind, value = ref_to_row(ref)
        chat_id = ref.id if isinstance(ref, ChatId) else None
        conn.execute("INSERT OR IGNORE INTO chats (kind, value, chat_id) VALUES (?, ?, ?)", (kind, value, chat_id))
        # A chat can come both by name and from a folder, hence OR IGNORE.
        conn.execute(
            "INSERT OR IGNORE INTO subscription_chats (subscription_id, chat) "
            "SELECT ?, id FROM chats WHERE kind = ? AND value = ?",
            (subscription_id, kind, value),
        )
        # The chats of a folder the scraper has already read; for any other chat this links nothing.
        conn.execute(
            "INSERT OR IGNORE INTO subscription_chats (subscription_id, chat) "
            "SELECT ?, c.id FROM chats c JOIN chats p ON p.id = c.parent_id "
            "WHERE p.kind = ? AND p.value = ? AND p.status = ?",
            (subscription_id, kind, value, ChatStatus.EXPANDED.value),
        )


def _select(conn: sqlite3.Connection, where: str, params: Sequence[object]) -> list[SubscriptionRow]:
    """Subscriptions matching `where`, a condition on `subscriptions` written in this module."""
    subs = conn.execute(
        f"SELECT id, user_id, author, author_not, query, active, revision, terms FROM subscriptions "
        f"WHERE {where} ORDER BY id",
        params,
    ).fetchall()
    if not subs:
        return []
    chats: dict[int, list[SubscriptionChat]] = {row["id"]: [] for row in subs}
    marks = ",".join("?" * len(chats))
    for row in conn.execute(
        "SELECT sc.subscription_id, c.kind, c.value, c.chat_id, c.title, c.status, c.username, c.photo, "
        "p.kind AS folder_kind, p.value AS folder_value FROM subscription_chats sc "
        "JOIN chats c ON c.id = sc.chat LEFT JOIN chats p ON p.id = c.parent_id "
        f"WHERE sc.subscription_id IN ({marks}) ORDER BY c.id",
        list(chats),
    ):
        chats[row["subscription_id"]].append(
            SubscriptionChat(
                ref_from_row(row["kind"], row["value"]),
                row["chat_id"],
                row["title"],
                ChatStatus(row["status"]),
                ref_from_row(row["folder_kind"], row["folder_value"]) if row["folder_kind"] else None,
                row["username"],
                row["photo"],
            )
        )
    return [
        SubscriptionRow(
            id=row["id"],
            user_id=row["user_id"],
            author=row["author"],
            author_not=row["author_not"],
            query=row["query"],
            active=bool(row["active"]),
            revision=row["revision"],
            chats=tuple(chats[row["id"]]),
            terms=tuple(json.loads(row["terms"])),
        )
        for row in subs
    ]
