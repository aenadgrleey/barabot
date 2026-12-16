"""Questions the agent asked with buttons, in `agent_asks`, until the user answers.

The agent's ask_user tool ends its turn with a question. The bot shows it
with one button per option and, for a question about chats, the user's
earlier chats and Telegram's chat picker. What a tap sends the agent is
the option's `value`, stored here, so a button carries only the question's
ID and the option's index.

Only the user's newest pending question acts, for MAX_AGE_HOURS like a
proposal. `answer` and `answer_picked` act at most once: one UPDATE moves
the question from pending to answered. A message the user writes instead
closes the pending questions (`close`), so their buttons can go.

Blocking; call through `asyncio.to_thread` from async code.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from barabot.core.db import connect, transaction

MAX_AGE_HOURS = 24


@dataclass(frozen=True)
class Option:
    label: str  # the button text
    value: str  # what a tap sends the agent as the user's answer


@dataclass(frozen=True)
class Ask:
    id: int
    user_id: int
    question: str
    options: tuple[Option, ...]
    picker: bool  # Telegram's chat picker is shown for it
    message_id: int | None


def add(db_path: Path, user_id: int, question: str, options: Sequence[Option], picker: bool) -> tuple[Ask, list[Ask]]:
    """Keep a new question; it and the pending ones it closed, whose buttons must go."""
    conn = connect(db_path)
    try:
        with transaction(conn):
            closed = _close(conn, user_id)
            ask_id = conn.execute(
                "INSERT INTO agent_asks (user_id, question, options, picker) VALUES (?, ?, ?, ?) RETURNING id",
                (user_id, question, _dump(options), int(picker)),
            ).fetchone()["id"]
    finally:
        conn.close()
    return Ask(ask_id, user_id, question, tuple(options), picker, None), closed


def shown(db_path: Path, ask_id: int, message_id: int) -> None:
    """The bot message that carries the question's buttons."""
    conn = connect(db_path)
    try:
        with transaction(conn):
            conn.execute("UPDATE agent_asks SET message_id = ? WHERE id = ?", (message_id, ask_id))
    finally:
        conn.close()


def answer(db_path: Path, user_id: int, ask_id: int) -> Ask | None:
    """Mark the user's newest pending question answered; None when this one no longer acts."""
    return _answer(db_path, user_id, "id = ?", (ask_id,))


def answer_picked(db_path: Path, user_id: int) -> Ask | None:
    """Mark answered the user's newest pending question, when it showed the chat picker; None otherwise."""
    return _answer(db_path, user_id, "picker = 1", ())


def close(db_path: Path, user_id: int) -> list[Ask]:
    """Close the user's pending questions, which they answered by writing; the closed ones."""
    conn = connect(db_path)
    try:
        with transaction(conn):
            return _close(conn, user_id)
    finally:
        conn.close()


def _answer(db_path: Path, user_id: int, which: str, params: tuple[object, ...]) -> Ask | None:
    conn = connect(db_path)
    try:
        with transaction(conn):
            row = conn.execute(
                "UPDATE agent_asks SET status = 'answered', answered_at = datetime('now') "
                f"WHERE {which} AND user_id = ? AND status = 'pending' AND created_at >= datetime('now', ?) "
                "AND id = (SELECT max(id) FROM agent_asks WHERE user_id = ?) RETURNING *",
                (*params, user_id, f"-{MAX_AGE_HOURS} hours", user_id),
            ).fetchone()
    finally:
        conn.close()
    return None if row is None else _ask(row)


def _close(conn: sqlite3.Connection, user_id: int) -> list[Ask]:
    rows = conn.execute(
        "UPDATE agent_asks SET status = 'closed', answered_at = datetime('now') "
        "WHERE user_id = ? AND status = 'pending' RETURNING *",
        (user_id,),
    ).fetchall()
    return [_ask(row) for row in rows]


def _ask(row: sqlite3.Row) -> Ask:
    options = tuple(Option(option["label"], option["value"]) for option in json.loads(row["options"]))
    return Ask(row["id"], row["user_id"], row["question"], options, bool(row["picker"]), row["message_id"])


def _dump(options: Sequence[Option]) -> str:
    return json.dumps([{"label": o.label, "value": o.value} for o in options], ensure_ascii=False)
