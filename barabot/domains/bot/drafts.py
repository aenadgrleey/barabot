"""The subscription a user is adding with /addsub or changing with /editsub, one per user, in `drafts`.

A draft goes through three stages:

    describe   the user describes what they want; nothing proposed yet
    proposed   the model proposed author, author_not, query and terms; the user
               confirms them or sends a change
    chats      the texts are confirmed; the user picks the chats

A draft with `subscription_id` changes that subscription: it starts as
`proposed` with the subscription's texts and the chats the user named,
and saving updates the subscription instead of adding one.

`dialog` keeps the turns since the last proposal, so an answer to the
model's question reaches the model together with that question. It holds
at most `MAX_DIALOG` turns and is cleared by every proposal, so what the
model sees stays small however long the user keeps refining. A draft not
touched for `MAX_AGE_HOURS` is gone: the next text is not a refinement of
something the user forgot about.

Only the message in `keyboard_msg_id` has buttons that act on the draft.

`session` identifies one /addsub. Every request to the drafter is kept in
`draft_turns` under it (`record_turn`), and saving the draft links those
turns to the new subscription (`link_turns`). The turns outlive the draft,
so a subscription can be traced back to the words it was drafted from.

Blocking; call through `asyncio.to_thread` from async code.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from barabot.core.chats import READ_SQL, ChatRef, ChatStatus, parse_chat, ref_from_row, ref_to_row
from barabot.core.db import connect, transaction

Stage = Literal["describe", "proposed", "chats"]
Role = Literal["user", "assistant"]

MAX_AGE_HOURS = 24
MAX_DIALOG = 4  # two questions and their answers
RECENT_CHATS = 8


@dataclass(frozen=True)
class Turn:
    role: Role  # assistant: a question the model asked
    text: str


@dataclass(frozen=True)
class Draft:
    user_id: int
    stage: Stage
    author: str | None = None
    author_not: str | None = None
    query: str | None = None
    dialog: tuple[Turn, ...] = ()
    chats: tuple[str, ...] = ()  # str(ChatRef), in the order the user added them
    keyboard_msg_id: int | None = None
    subscription_id: int | None = None  # the subscription being changed; None adds a new one
    session: str = ""  # see new_session; '' for drafts started before sessions existed
    listed: tuple[str, ...] = ()  # chats shown as buttons in this draft, picked or unchecked, in order; see shown
    terms: tuple[str, ...] = ()

    @property
    def shown(self) -> tuple[str, ...]:
        """The chats the chats message lists, picked or not. A picked chat is listed even when `listed` misses
        it, as with a subscription being changed."""
        return tuple(dict.fromkeys([*self.listed, *self.chats]))


def new_session() -> str:
    return secrets.token_hex(8)


@dataclass(frozen=True)
class RecentChat:
    """A chat the user named for an earlier subscription, offered as a button."""

    id: int  # chats.id, small enough for callback data
    ref: ChatRef
    title: str | None

    @property
    def label(self) -> str:
        return self.title or str(self.ref)


def get(db_path: Path, user_id: int) -> Draft | None:
    """The user's draft, or None when there is none or it is older than MAX_AGE_HOURS."""
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM drafts WHERE user_id = ? AND updated_at >= datetime('now', ?)",
            (user_id, f"-{MAX_AGE_HOURS} hours"),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return Draft(
        user_id=row["user_id"],
        stage=row["stage"],
        author=row["author"],
        author_not=row["author_not"],
        query=row["query"],
        dialog=tuple(Turn(turn["role"], turn["text"]) for turn in json.loads(row["dialog"])),
        chats=tuple(json.loads(row["chats"])),
        listed=tuple(json.loads(row["listed"])),
        keyboard_msg_id=row["keyboard_msg_id"],
        subscription_id=row["subscription_id"],
        session=row["session"],
        terms=tuple(json.loads(row["terms"])),
    )


def save(db_path: Path, draft: Draft) -> None:
    """Write the draft, replacing the user's previous one. The dialog keeps its last MAX_DIALOG turns."""
    dialog = [{"role": turn.role, "text": turn.text} for turn in draft.dialog[-MAX_DIALOG:]]
    conn = connect(db_path)
    try:
        with transaction(conn):
            conn.execute(
                "INSERT OR REPLACE INTO drafts "
                "(user_id, stage, author, author_not, query, dialog, chats, listed, keyboard_msg_id, "
                "subscription_id, session, terms, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))",
                (
                    draft.user_id,
                    draft.stage,
                    draft.author,
                    draft.author_not,
                    draft.query,
                    json.dumps(dialog, ensure_ascii=False),
                    json.dumps(list(draft.chats), ensure_ascii=False),
                    json.dumps(list(draft.listed), ensure_ascii=False),
                    draft.keyboard_msg_id,
                    draft.subscription_id,
                    draft.session,
                    json.dumps(list(draft.terms), ensure_ascii=False),
                ),
            )
    finally:
        conn.close()


def record_turn(
    db_path: Path,
    draft: Draft,
    message: str,
    drafter: str,
    outcome: Literal["proposal", "question", "too_long", "failed"],
    *,
    current: dict[str, object] | None = None,
    author: str | None = None,
    author_not: str | None = None,
    query: str | None = None,
    question: str | None = None,
    error: str | None = None,
    terms: Sequence[str] | None = None,
) -> None:
    """Keep one request to the drafter: what it got from `draft` and `message`, and what came back."""
    dialog = [{"role": turn.role, "text": turn.text} for turn in draft.dialog]
    conn = connect(db_path)
    try:
        with transaction(conn):
            conn.execute(
                "INSERT INTO draft_turns (user_id, session, message, current, dialog, drafter, outcome, "
                "author, author_not, query, question, error, terms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    draft.user_id,
                    draft.session,
                    message,
                    None if current is None else json.dumps(current, ensure_ascii=False),
                    json.dumps(dialog, ensure_ascii=False),
                    drafter,
                    outcome,
                    author,
                    author_not,
                    query,
                    question,
                    error,
                    None if terms is None else json.dumps(list(terms), ensure_ascii=False),
                ),
            )
    finally:
        conn.close()


def link_turns(db_path: Path, session: str, subscription_id: int) -> None:
    """Point the session's turns at the subscription it saved."""
    if not session:
        return
    conn = connect(db_path)
    try:
        with transaction(conn):
            conn.execute(
                "UPDATE draft_turns SET subscription_id = ? WHERE session = ? AND subscription_id IS NULL",
                (subscription_id, session),
            )
    finally:
        conn.close()


def delete(db_path: Path, user_id: int) -> None:
    conn = connect(db_path)
    try:
        with transaction(conn):
            conn.execute("DELETE FROM drafts WHERE user_id = ?", (user_id,))
    finally:
        conn.close()


def read_chat_ids(db_path: Path, chat_ids: Sequence[int]) -> set[int]:
    """Which of these Telegram chats barabot reads, through the scraper or the bot, for anyone's subscription."""
    if not chat_ids:
        return set()
    conn = connect(db_path)
    try:
        marks = ",".join("?" * len(chat_ids))
        rows = conn.execute(
            f"SELECT DISTINCT chat_id FROM chats WHERE status IN {READ_SQL} AND chat_id IN ({marks})",
            chat_ids,
        ).fetchall()
    finally:
        conn.close()
    return {row["chat_id"] for row in rows}


def recent_chats(db_path: Path, user_id: int, limit: int = RECENT_CHATS) -> list[RecentChat]:
    """Chats the user named in their subscriptions, removed ones included, newest subscription first.

    Chats extracted from a folder are left out: the folder itself is offered.
    Failed chats are left out: picking one again would not help.
    """
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT c.id, c.kind, c.value, c.title, max(s.id) AS latest FROM chats c "
            "JOIN subscription_chats sc ON sc.chat = c.id JOIN subscriptions s ON s.id = sc.subscription_id "
            "WHERE s.user_id = ? AND c.parent_id IS NULL AND c.status != ? "
            "GROUP BY c.id ORDER BY latest DESC, c.id LIMIT ?",
            (user_id, ChatStatus.FAILED.value, limit),
        ).fetchall()
    finally:
        conn.close()
    return [RecentChat(row["id"], ref_from_row(row["kind"], row["value"]), row["title"]) for row in rows]


def remember_chat(db_path: Path, ref: ChatRef, title: str | None, chat_id: int | None = None) -> None:
    """Keep the title Telegram gave for a chat the user picked, so the draft can show it by name.

    A row no subscription names is never joined or read. Saving the subscription finds it, and
    a title the scraper looked up earlier wins over this one.
    """
    kind, value = ref_to_row(ref)
    conn = connect(db_path)
    try:
        with transaction(conn):
            conn.execute(
                "INSERT INTO chats (kind, value, chat_id, title) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (kind, value) DO UPDATE SET title = COALESCE(chats.title, excluded.title)",
                (kind, value, chat_id, title),
            )
    finally:
        conn.close()


def titles(db_path: Path, chats: Sequence[str]) -> dict[str, str]:
    """Titles of the given chats, str(ChatRef), that the scraper has looked up."""
    refs = {ref_to_row(parse_chat(chat)): chat for chat in chats}
    if not refs:
        return {}
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT kind, value, title FROM chats WHERE title IS NOT NULL AND (kind, value) IN "
            f"(VALUES {','.join(['(?, ?)'] * len(refs))})",
            [part for row in refs for part in row],
        ).fetchall()
    finally:
        conn.close()
    return {refs[(row["kind"], row["value"])]: row["title"] for row in rows}
