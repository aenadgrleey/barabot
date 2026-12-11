"""Changes the agent proposed and the user has not confirmed yet, in `agent_proposals`.

The agent never runs a tool that is not read-only. Its call is kept here,
the bot shows it with Confirm and Cancel, and Confirm runs exactly the
stored tool and arguments, never what the model says later.

`decide` is the only way a proposal is acted on, and it acts at most once:
one UPDATE moves the proposal from pending to confirmed or cancelled, and
only when it is that user's, still pending, younger than MAX_AGE_HOURS and
the user's newest proposal. A new proposal supersedes the older pending
ones, so only the newest buttons work.

Blocking; call through `asyncio.to_thread` from async code.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from barabot.core.db import connect, transaction

MAX_AGE_HOURS = 24  # as long as the conversation that explains the proposal

Decision = Literal["confirmed", "cancelled"]


@dataclass(frozen=True)
class Proposal:
    id: int
    user_id: int
    tool: str
    arguments: dict[str, Any]


def add(db_path: Path, user_id: int, tool: str, arguments: dict[str, Any]) -> tuple[Proposal, list[int]]:
    """Keep a new proposal; it and the bot messages of the pending ones it superseded, whose buttons must go."""
    conn = connect(db_path)
    try:
        with transaction(conn):
            superseded = conn.execute(
                "UPDATE agent_proposals SET status = 'superseded', decided_at = datetime('now') "
                "WHERE user_id = ? AND status = 'pending' RETURNING message_id",
                (user_id,),
            ).fetchall()
            proposal_id = conn.execute(
                "INSERT INTO agent_proposals (user_id, tool, arguments) VALUES (?, ?, ?) RETURNING id",
                (user_id, tool, json.dumps(arguments, ensure_ascii=False)),
            ).fetchone()["id"]
    finally:
        conn.close()
    messages = [row["message_id"] for row in superseded if row["message_id"] is not None]
    return Proposal(proposal_id, user_id, tool, arguments), messages


def shown(db_path: Path, proposal_id: int, message_id: int) -> None:
    """The bot message that carries the proposal's buttons."""
    conn = connect(db_path)
    try:
        with transaction(conn):
            conn.execute("UPDATE agent_proposals SET message_id = ? WHERE id = ?", (message_id, proposal_id))
    finally:
        conn.close()


def decide(db_path: Path, user_id: int, proposal_id: int, decision: Decision) -> Proposal | None:
    """Confirm or cancel the user's newest pending proposal; None when this one no longer acts."""
    conn = connect(db_path)
    try:
        with transaction(conn):
            row = conn.execute(
                "UPDATE agent_proposals SET status = ?, decided_at = datetime('now') "
                "WHERE id = ? AND user_id = ? AND status = 'pending' AND created_at >= datetime('now', ?) "
                "AND id = (SELECT max(id) FROM agent_proposals WHERE user_id = ?) RETURNING tool, arguments",
                (decision, proposal_id, user_id, f"-{MAX_AGE_HOURS} hours", user_id),
            ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return Proposal(proposal_id, user_id, row["tool"], json.loads(row["arguments"]))
