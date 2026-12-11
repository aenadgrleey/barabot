"""The agent's recent conversation with each user, in `agent_messages`, so follow-ups work.

"and in @another_chat too" only makes sense next to the subscription the
agent proposed a minute ago, so every turn starts with the user's recent
messages: their words, the agent's answers and tool calls, and the tool
results, in the chat completions format (see `model.py`).

It stays small, like the /addsub dialog:

    MAX_AGE_HOURS   older messages are gone: the next message is not a
                    follow-up to something the user forgot about
    MAX_MESSAGES    only the newest are kept
    MAX_STORED_TOOL_RESULT   a tool result is cut to this many characters
                    when stored; the turn that called the tool saw it whole

What is loaded always starts at a user message, so a tool result never
comes without the assistant message that called it.

Blocking; call through `asyncio.to_thread` from async code.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

from barabot.core.db import connect, transaction
from barabot.domains.agent.model import Message

MAX_AGE_HOURS = 24
MAX_MESSAGES = 40
MAX_STORED_TOOL_RESULT = 2000


def load(db_path: Path, user_id: int) -> list[Message]:
    """The user's recent conversation, oldest first, starting at a user message."""
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT message FROM (SELECT id, message FROM agent_messages WHERE user_id = ? "
            "AND at >= datetime('now', ?) ORDER BY id DESC LIMIT ?) ORDER BY id",
            (user_id, f"-{MAX_AGE_HOURS} hours", MAX_MESSAGES),
        ).fetchall()
    finally:
        conn.close()
    messages = [json.loads(row["message"]) for row in rows]
    first_user = next((i for i, message in enumerate(messages) if message.get("role") == "user"), len(messages))
    return messages[first_user:]


def append(db_path: Path, user_id: int, messages: Sequence[Message]) -> None:
    """Add a turn's messages, then drop what is too old or beyond MAX_MESSAGES."""
    conn = connect(db_path)
    try:
        with transaction(conn):
            conn.executemany(
                "INSERT INTO agent_messages (user_id, message) VALUES (?, ?)",
                [(user_id, json.dumps(_stored(message), ensure_ascii=False)) for message in messages],
            )
            conn.execute(
                "DELETE FROM agent_messages WHERE user_id = ? AND (at < datetime('now', ?) OR id NOT IN "
                "(SELECT id FROM agent_messages WHERE user_id = ? ORDER BY id DESC LIMIT ?))",
                (user_id, f"-{MAX_AGE_HOURS} hours", user_id, MAX_MESSAGES),
            )
    finally:
        conn.close()


def clear(db_path: Path, user_id: int) -> None:
    """Forget the user's conversation: the next message starts a new one."""
    conn = connect(db_path)
    try:
        with transaction(conn):
            conn.execute("DELETE FROM agent_messages WHERE user_id = ?", (user_id,))
    finally:
        conn.close()


def _stored(message: Message) -> Message:
    content = message.get("content")
    if message.get("role") == "tool" and isinstance(content, str) and len(content) > MAX_STORED_TOOL_RESULT:
        return {**message, "content": content[:MAX_STORED_TOOL_RESULT] + "… (cut)"}
    return message
