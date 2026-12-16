"""What users do, one row per action in `events`, kept forever for analytics.

The table answers "how is Barabot used": funnels, active users, which
surface people use. It holds actions only. What Barabot did on its own is
in the tables that already record it, and a query joins them by user,
subscription or draft session:

    matches        every decision on a listing version and subscription
    deliveries     what the bot last showed a user about a listing
    draft_turns    every /addsub message to the drafter and its outcome,
                   by `session`, the same value as the draft.* events carry
    spend          what each user cost
    previews       every preview job, its texts and its result
    agent_*        the bot agent's recent conversations, proposals and model
                   requests, kept for a day (the requests for good)

A row:

    at               UTC, 'YYYY-MM-DD HH:MM:SS.SSS', so SQLite date functions
                     work on it and events in one second keep their order
    user_id          the Telegram user who acted
    surface          bot | mcp | miniapp; the bot's agent is the bot, also when it
                     calls the connector's tools in-process
    name             one of EVENTS
    subscription_id  the subscription the action is about, when there is one
    props            JSON object, the event's details as EVENTS lists them

No event stores what the user typed. The drafts tables keep that, linked
by session, for as long as they keep it.

A user's first event also adds their row to `users`, which is how
barabot/domains/bot/new_users.py knows someone new came.

Recording an event never fails the action: `record` logs and moves on.
An unknown name is a bug and raises, so tests catch it. `insert` writes
inside the caller's transaction, for an event that must land together
with the state it describes.

Blocking calls; use `arecord` from async code.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from pathlib import Path
from typing import Literal

from barabot.core.db import connect, transaction

log = logging.getLogger(__name__)

Surface = Literal["bot", "mcp", "miniapp"]

# name -> what happened, then its props. Add a name here before recording it.
EVENTS: dict[str, str] = {
    # Every surface; recorded by BarabotApi.
    "subscription.created": "A subscription was saved for the first time. props: revision, chats (named chats)",
    "subscription.updated": (
        "A subscription was changed, including a chat removed in the Mini App. "
        "props: revision (bumped only when the texts changed), chats (named chats)"
    ),
    "subscription.removed": "A subscription was removed",
    # The bot.
    "bot.command": (
        "A command. props: command (start, addsub, editsub, removesub, preview, why, mcp, lang or other), "
        "arg (text came after it), payload (only on a start deep link: addsub, editsub or other)"
    ),
    "bot.picked": "The user chose chats with the chat picker's buttons. props: chats (how many came)",
    "bot.text": (
        "A message that is not a command and no draft takes; the bot answered with the /addsub hint. "
        "Not recorded since agent mode, which takes such messages: see agent.turn"
    ),
    "bot.stale_button": "A tap on a button that no longer acts. props: flow (addsub, removesub or agent)",
    "bot.blocked": "The bot could not write to the user: they blocked it or never pressed Start",
    "bot.unblocked": "The bot reached the user again after bot.blocked",
    "language.chosen": "The user picked the bot's language. props: lang (en or ru)",
    # Every draft.* event also carries session (shared with draft_turns) and mode (add or edit);
    # an edit's events name the subscription.
    "draft.started": (
        "/addsub or /editsub opened a draft. props: described (the first description came with the command)"
    ),
    "draft.confirmed": "Confirm on a proposal; the draft moves to chats",
    "draft.chats_sent": (
        "A message while picking chats. props: found (chats taken), "
        "unreadable (candidates that are not chats), bot_needed (t.me/c links and IDs of chats "
        "barabot does not read yet, taken with a note that the bot will ask to be added), chats (picked after it), "
        "source (text: typed or pasted, picker: chosen with the chat picker)"
    ),
    "draft.chat_tapped": "A tap on a chat button. props: picked (true: checked a chat, false: unchecked one)",
    "draft.cancelled": "Cancel on a draft. props: stage (describe, proposed or chats)",
    "draft.saved": "Save stored the draft, after the API recorded subscription.*. props: chats",
    # The bot in group chats, see barabot/domains/bot/groups.py.
    "group.asked": (
        "The bot asked the owner to add it to a chat named by ID that the joiner could not enter. "
        "One message covers every subscription of theirs with that chat; there is an event per subscription"
    ),
    "group.added": (
        "The bot was added to a chat the owner's subscriptions name and reads it from now on; "
        "an event per owner. props: subscriptions (theirs naming it)"
    ),
    "group.removed": (
        "The bot was removed from a chat it read, and the owner got the button again; "
        "an event per owner. props: subscriptions (theirs naming it)"
    ),
    "why.answered": (
        "/why answered which subscriptions matched a listing message (before agent mode, a plain reply too). "
        "props: found (the reply was to a listing message the bot sent), matched (the user's subscriptions "
        "that matched that version), checked (theirs that were checked on it)"
    ),
    "removesub.listed": "/removesub answered. props: search (words came with it), found (subscriptions shown)",
    "removesub.picked": "A subscription tapped in the /removesub list; the confirmation is shown",
    "removesub.kept": "Cancel on a /removesub confirmation",
    "removesub.closed": "Cancel on the /removesub list",
    # Previews, see barabot/domains/processor/preview.py and replay.py; surface bot (/preview or the bot's agent)
    # or mcp.
    "preview.started": (
        "A preview job started. props: job, saved (true: a saved subscription's texts, which the event names), "
        "chats (chats it reads), hours, limit (most listings it checks)"
    ),
    "replay.ran": (
        "Texts were run through the decider over stored listings for a preview; nothing was notified. "
        "props: job, mode (recent: the newest listings of chats; versions: exact listing versions), "
        "checked (listings decided), matched, available (listings in the window before the limit cut them), "
        "failed (listings the decider could not answer), stopped (budget: the spend limit cut the replay short)"
    ),
    "preview.pointed": (
        "A preview finished after its caller stopped waiting, and the bot told the user. props: job, matched"
    ),
    # The bot's agent, see barabot/domains/agent and barabot/domains/bot/agent.py.
    "agent.turn": (
        "The agent answered a message that no command and no draft took. props: rounds (model requests), "
        "tools (the tools it called, in order; a tool that waits for Confirm included), outcome (answered, "
        "proposed: a change waits for Confirm, asked: a question with buttons waits for the user, round_cap: it ran out of tool rounds, failed: the model could not "
        "be reached or the turn timed out), reply (the message replied to a bot message), cli (run from "
        "`python -m barabot agent ask`)"
    ),
    "agent.confirmed": (
        "Confirm on a change the agent proposed; the bot ran the tool. props: tool, ok (the tool succeeded)"
    ),
    "agent.cancelled": "Cancel on a change the agent proposed. props: tool",
    "agent.answered": (
        "The user answered a question the agent asked with buttons; the agent's turn on it follows. props: via "
        "(button: tapped an option or an earlier chat, picker: picked chats in Telegram's chat picker)"
    ),
    # MCP.
    "mcp.connected": "The user finished the connector's Telegram login",
    "mcp.tool": (
        "A tool call, before it runs; subscription.* tells whether a write went through. Surface mcp: a user's "
        "own agent over /mcp; surface bot: the bot's agent, in-process. props: tool (list_subscriptions, "
        "add_subscription, update_subscription, remove_subscription, preview_subscription, get_preview or "
        "explain_post)"
    ),
    # The Mini App.
    "miniapp.opened": "The Mini App loaded the user's subscriptions, on open and on every refresh",
}


def insert(
    conn: sqlite3.Connection,
    user_id: int,
    surface: Surface,
    name: str,
    *,
    subscription_id: int | None = None,
    **props: object,
) -> None:
    """Write one event with the caller's connection, inside its transaction if it has one."""
    if name not in EVENTS:
        raise ValueError(f"unknown event {name!r}; add it to EVENTS")
    conn.execute(
        "INSERT INTO events (user_id, surface, name, subscription_id, props) VALUES (?, ?, ?, ?, ?)",
        (user_id, surface, name, subscription_id, json.dumps(props, ensure_ascii=False, sort_keys=True)),
    )
    conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))


def record(
    db_path: Path,
    user_id: int,
    surface: Surface,
    name: str,
    *,
    subscription_id: int | None = None,
    **props: object,
) -> None:
    """Write one event in its own transaction. Logs instead of raising, except for an unknown name."""
    if name not in EVENTS:
        raise ValueError(f"unknown event {name!r}; add it to EVENTS")
    try:
        conn = connect(db_path)
        try:
            with transaction(conn):
                insert(conn, user_id, surface, name, subscription_id=subscription_id, **props)
        finally:
            conn.close()
    except Exception as exc:
        log.warning("Could not record event %s for user %d: %s", name, user_id, exc)


async def arecord(
    db_path: Path,
    user_id: int,
    surface: Surface,
    name: str,
    *,
    subscription_id: int | None = None,
    **props: object,
) -> None:
    await asyncio.to_thread(record, db_path, user_id, surface, name, subscription_id=subscription_id, **props)
