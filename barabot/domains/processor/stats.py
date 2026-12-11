"""Periodic digest of processing, logged at NOTICE so it reaches Telegram.

Runs as a service next to the scraper and the bot. Every interval it
reports what happened since the previous digest: messages stored,
listings decided, each decider's requests (and how many carried photos),
tokens and spend, the active decider's spend against its limit, then each user the spend was charged to, with their
subscriptions, chats and matches, and what drafting new subscriptions
in the bot, the bot's agent and previews cost them.

Spend comes from the injected `Budget`; messages, matches, subscriptions
and chats it reads from the app database itself.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from barabot.core.chats import ref_from_row
from barabot.core.db import connect
from barabot.core.logs import notice
from barabot.domains.budget import AGENT, DRAFT, START, Budget, Charge, DeciderRequests, Mark, to_usd

log = logging.getLogger(__name__)

SUBSCRIPTION_TEXT = 40  # characters of author and query shown per subscription


@dataclass(frozen=True)
class _Marks:
    """Where each log ends; rowids, not timestamps: datetime('now') has one-second resolution."""

    message_rowid: int
    match_rowid: int
    budget: Mark


_FIRST = _Marks(0, 0, START)


class StatsReporter:
    def __init__(self, db_path: Path, budget: Budget, *, interval_seconds: float) -> None:
        self._db_path = db_path
        self._budget = budget
        self._interval = interval_seconds
        self._since: _Marks | None = None

    async def start(self) -> None:
        self._since = await asyncio.to_thread(self._marks)

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._interval)
            except TimeoutError:
                try:
                    await asyncio.to_thread(self.report)
                except Exception:
                    log.exception("Could not build the digest")

    async def stop(self) -> None:
        pass

    def _marks(self) -> _Marks:
        conn = connect(self._db_path)
        try:
            messages = conn.execute("SELECT coalesce(max(rowid), 0) FROM messages").fetchone()[0]
            matches = conn.execute("SELECT coalesce(max(rowid), 0) FROM matches").fetchone()[0]
        finally:
            conn.close()
        return _Marks(messages, matches, self._budget.mark())

    def report(self) -> str:
        since = self._since or _FIRST
        now = self._marks()
        requests = self._budget.decider_requests(since.budget, now.budget)
        charges = self._budget.charges(since.budget, now.budget)
        conn = connect(self._db_path)
        try:
            messages = conn.execute(
                "SELECT count(*) FROM messages WHERE rowid > ? AND rowid <= ?",
                (since.message_rowid, now.message_rowid),
            ).fetchone()[0]
            decided = conn.execute(
                "SELECT count(DISTINCT chat_id || ':' || album || ':' || ref || ':' || version) AS listings, "
                "coalesce(sum(matched), 0) AS matches FROM matches WHERE rowid > ? AND rowid <= ?",
                (since.match_rowid, now.match_rowid),
            ).fetchone()
            users = _user_lines(conn, charges, since, now)
        finally:
            conn.close()
        self._since = now
        spent = self._budget.spent_usd()
        limit = self._budget.limit_usd
        budget = f"${spent:.3f} of ${limit:.2f}" if limit else f"${spent:.3f}, no limit"
        # Every decider that made requests in the period; the active one even without any.
        if self._budget.active not in {r.source for r in requests}:
            requests.append(DeciderRequests(self._budget.active, 0, 0, 0, 0, 0))
        text = (
            f"Digest: {messages} new message(s), {decided['listings']} listing(s) checked, "
            f"{decided['matches']} match(es); "
            + "".join(f"{_requests_part(r)}; " for r in requests)
            + f"{self._budget.active} spent {budget}"
        )
        # One journal line per user and per subscription: aenaut-notify cuts a single line at 700 characters.
        text = "\n".join([text, *users])
        notice(log, "%s", text)
        return text


def _requests_part(r: DeciderRequests) -> str:
    avg = r.input_tokens // r.requests if r.requests else 0
    return (
        f"{r.source} {r.requests} request(s), {r.photo_requests} with photos ({r.photos} photos), "
        f"{r.input_tokens} tokens (~{avg}/request, ${to_usd(r.nano_usd):.4f})"
    )


def _user_lines(conn: sqlite3.Connection, charges: Sequence[Charge], since: _Marks, now: _Marks) -> list[str]:
    """Who the period's spend was charged to: each user, then each of their subscriptions with its chats.

    A subscription is listed when the period charged it; its matches are the ones decided in the period.
    """
    if not charges:
        return []
    ids = [c.subscription_id for c in charges if c.subscription_id is not None]
    marks = ",".join("?" * len(ids))
    subs = {
        row["id"]: row
        for row in conn.execute(f"SELECT id, author, query, active FROM subscriptions WHERE id IN ({marks})", ids)
    }
    matches = dict(
        conn.execute(
            "SELECT subscription_id, sum(matched) FROM matches WHERE rowid > ? AND rowid <= ? GROUP BY subscription_id",
            (since.match_rowid, now.match_rowid),
        ).fetchall()
    )
    chats: dict[int, list[str]] = {}
    for row in conn.execute(
        "SELECT sc.subscription_id, c.kind, c.value, c.username, c.title FROM subscription_chats sc "
        f"JOIN chats c ON c.id = sc.chat WHERE sc.subscription_id IN ({marks}) ORDER BY c.id",
        ids,
    ):
        chats.setdefault(row["subscription_id"], []).append(_chat_label(row))

    by_user: dict[int | None, list[Charge]] = {}
    for charge in charges:
        by_user.setdefault(charge.user_id, []).append(charge)
    lines = []
    for user_id, own in sorted(by_user.items(), key=lambda item: (-sum(c.nano_usd for c in item[1]), str(item[0]))):
        who = f"user {user_id}" if user_id is not None else "no user"
        count = sum(c.subscription_id is not None for c in own)
        lines.append(f"{who}: ${to_usd(sum(c.nano_usd for c in own)):.4f}, {count} subscription(s)")
        for charge in sorted(own, key=lambda c: (-c.nano_usd, c.subscription_id or 0)):
            sub_id = charge.subscription_id
            label = f"#{sub_id}" if sub_id is not None else _outside_label(user_id, charge.source)
            head = f"  {label} ${to_usd(charge.nano_usd):.4f}, {charge.requests} request(s), "
            head += f"{matches.get(sub_id, 0)} match(es)"
            sub = subs.get(sub_id) if sub_id is not None else None
            if sub is None:
                lines.append(head if sub_id is None else head + ": subscription is gone")
                continue
            off = " (off)" if not sub["active"] else ""
            # dict.fromkeys: @name and the marked ID of one chat show the same label
            where = ", ".join(dict.fromkeys(chats.get(sub["id"], []))) or "no chats"
            lines.append(f'{head}{off}: "{_short(sub["author"])}" / "{_short(sub["query"])}" in {where}')
    return lines


def _outside_label(user_id: int | None, source: str | None) -> str:
    """A user's spend outside any subscription: drafting new ones in the bot, the bot's agent, or previews."""
    if user_id is None:
        return "no subscription"
    return {DRAFT: "drafts", AGENT: "agent"}.get(source or "", "previews")


def _chat_label(row: sqlite3.Row) -> str:
    """@username, else the title, else the chat as the user named it."""
    if row["username"]:
        return f"@{row['username']}"
    if row["title"]:
        return row["title"]
    return str(ref_from_row(row["kind"], row["value"]))


def _short(text: str, limit: int = SUBSCRIPTION_TEXT) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"
