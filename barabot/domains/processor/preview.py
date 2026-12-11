"""`PreviewJobs`: a preview as a DBOS workflow, so it survives restarts and waits for chats.

A preview runs a subscription's texts, saved or only proposed, over the
recent listings of its chats with `Replayer`, and stores what would have
matched. The bot's /preview and the MCP connector start one and wait a
short while; the job goes on without them.

    start(user, surface, ...)   a `previews` row with the texts, the chats as
                                `preview_chats` rows, and workflow preview:{id}
    run(id), the workflow:
      check_chats               what is stored of each chat; ready when no chat
                                is being joined or having its history read.
                                Not ready: sleep POLL, up to MAX_WAIT, then
                                replay what there is
      replay                    Replayer.recent, with progress in the row
      finish                    store the result; says whether the caller is gone
      point                     only then: the bot tells the user it is ready

`abandon` fails a job without its workflow; only `agent ask`, which runs
jobs on a DBOS that dies with it, needs that.

A chat a preview names but no subscription does is joined all the same:
the joiner takes the chats of waiting previews, see
barabot/domains/scraper/joiner.py, and reads their history right after
joining. A preview of texts that are not saved still never sends a listing.

The caller cannot be woken when a job ends: an MCP client is idle between
turns, and the connector answers plain JSON over stateless HTTP. So a
caller that stops waiting marks the job `detached`, and when it finishes the
user gets a short pointer from the bot, see barabot/domains/bot/preview.py.
`wait` and `finish` set and read that flag in one transaction each, so
exactly one of them hands the result over: the caller, or the pointer.

Job IDs are random, and every read is scoped to the user who started the
job: someone else's job looks the same as a missing one.

Like `ListingProcessor`, this is a DBOS configured instance: construct it
before `DBOS.launch()` so recovered jobs find it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from dbos import DBOS, DBOSConfiguredInstance, SetWorkflowID

from barabot.core import events
from barabot.core.db import connect, transaction
from barabot.domains.bot import subscriptions
from barabot.domains.processor.replay import (
    DEFAULT_HOURS,
    DEFAULT_LISTINGS,
    MAX_HOURS,
    MAX_LISTINGS,
    ChatReport,
    Replay,
    Replayed,
    Replayer,
    Wording,
)

log = logging.getLogger(__name__)

POLL = 30.0  # seconds between two looks at the chats of a waiting job
MAX_WAIT = 3600.0  # how long a job waits for its chats before it replays what there is
WAIT_POLL = 0.5  # seconds between two looks at a job its caller waits for
MAX_CHATS = 20

WAITING, RUNNING, DONE, FAILED = "waiting", "running", "done", "failed"


class PreviewRefused(ValueError):
    """The request cannot become a preview; the message is safe to show to the user."""


@dataclass(frozen=True)
class PreviewJob:
    id: str
    user_id: int
    surface: str
    subscription_id: int | None
    wording: Wording
    hours: int
    limit: int
    status: str  # waiting | running | done | failed
    chats: tuple[ChatReport, ...]  # as the job last saw them; the result has the final ones
    checked: int  # progress of a running replay
    total: int
    result: Replay | None
    error: str | None
    detached: bool

    @property
    def finished(self) -> bool:
        return self.status in (DONE, FAILED)

    def to_dict(self) -> dict[str, Any]:
        """The job as the MCP connector returns it."""
        data: dict[str, Any] = {
            "job_id": self.id,
            "status": self.status,
            "subscription_id": self.subscription_id,
            "author": self.wording.author,
            "author_not": self.wording.author_not,
            "query": self.wording.query,
            "hours": self.hours,
            "limit": self.limit,
            "chats": [_chat_view(chat) for chat in (self.result.chats if self.result else self.chats)],
        }
        if self.status == RUNNING:
            data["progress"] = {"checked": self.checked, "of": self.total}
        if self.result is not None:
            data["result"] = _result_view(self.result)
        if self.error:
            data["error"] = self.error
        return data


class LateResult(Protocol):
    async def __call__(self, job: PreviewJob) -> None:
        """Tell the user that a job whose caller stopped waiting has finished."""
        ...


# Called with the job each time a waiting caller looks at it, so the bot can show the stage.
OnProgress = Callable[[PreviewJob], Awaitable[None]]


class Previews(Protocol):
    """What the bot and the MCP connector use of `PreviewJobs`."""

    async def start(
        self,
        user_id: int,
        surface: events.Surface,
        *,
        subscription_id: int | None = None,
        wording: Wording | None = None,
        chats: Sequence[str] = (),
        hours: int = DEFAULT_HOURS,
        limit: int = DEFAULT_LISTINGS,
    ) -> str: ...

    async def get(self, user_id: int, job_id: str) -> PreviewJob | None: ...

    async def wait(
        self, user_id: int, job_id: str, timeout: float, on_progress: OnProgress | None = None
    ) -> PreviewJob | None: ...


@DBOS.dbos_class("preview_jobs")
class PreviewJobs(DBOSConfiguredInstance):
    def __init__(
        self,
        db_path: Path,
        replayer: Replayer,
        late: LateResult,
        *,
        poll_seconds: float = POLL,
        max_wait_seconds: float = MAX_WAIT,
        name: str = "default",
    ) -> None:
        super().__init__(config_name=name)
        self._db_path = db_path
        self._replayer = replayer
        self._late = late
        self._poll = poll_seconds
        self._max_wait = max_wait_seconds

    async def start(
        self,
        user_id: int,
        surface: events.Surface,
        *,
        subscription_id: int | None = None,
        wording: Wording | None = None,
        chats: Sequence[str] = (),
        hours: int = DEFAULT_HOURS,
        limit: int = DEFAULT_LISTINGS,
    ) -> str:
        """Start a job for the user's saved subscription, or for texts and chats; its ID.

        Raises PreviewRefused for a missing subscription, bad texts, chats or bounds.
        """
        job_id = secrets.token_hex(8)
        saved = await asyncio.to_thread(
            self._create, job_id, user_id, surface, subscription_id, wording, list(chats), hours, limit
        )
        await events.arecord(
            self._db_path,
            user_id,
            surface,
            "preview.started",
            subscription_id=subscription_id,
            job=job_id,
            saved=subscription_id is not None,
            chats=saved,
            hours=hours,
            limit=limit,
        )
        with SetWorkflowID(f"preview:{job_id}"):
            await DBOS.start_workflow_async(self.run, job_id)
        return job_id

    async def get(self, user_id: int, job_id: str) -> PreviewJob | None:
        """The user's job, or None when there is no such job of theirs."""
        return await asyncio.to_thread(self._load, job_id, user_id)

    async def wait(
        self, user_id: int, job_id: str, timeout: float, on_progress: OnProgress | None = None
    ) -> PreviewJob | None:
        """The job once it finishes, or as it stands after `timeout` seconds.

        A job still going after that is detached: the bot tells the user when it finishes.
        """
        deadline = time.monotonic() + timeout
        while True:
            job = await self.get(user_id, job_id)
            if job is None or job.finished:
                return job
            if on_progress is not None:
                await on_progress(job)
            if time.monotonic() >= deadline:
                return await asyncio.to_thread(self._detach, job_id, user_id)
            await asyncio.sleep(WAIT_POLL)

    async def abandon(self, job_id: str, reason: str) -> None:
        """Fail a job whose workflow will not go on, such as one `agent ask` started and then exited."""
        await asyncio.to_thread(self._finish, job_id, reason)

    @DBOS.workflow()
    async def run(self, job_id: str) -> str:
        waited = 0.0
        while not await self.check_chats(job_id) and waited < self._max_wait:
            await DBOS.sleep_async(self._poll)
            waited += self._poll
        outcome = await self.replay(job_id)
        detached = await self.finish(job_id, outcome)
        if detached:
            await self.point(job_id)
        if isinstance(outcome, Replay):
            return f"{outcome.checked} checked, {len(outcome.matched)} matched after {waited:.0f}s"
        return f"failed: {outcome}"

    @DBOS.step()
    async def check_chats(self, job_id: str) -> bool:
        """Refresh what the job shows of its chats; True when none of them is still coming."""
        chats = await asyncio.to_thread(self._chat_ids, job_id)
        reports = await asyncio.to_thread(self._replayer.chat_reports, chats)
        await asyncio.to_thread(self._save_chats, job_id, reports)
        return not any(report.waiting for report in reports)

    @DBOS.step()
    async def replay(self, job_id: str) -> Replay | str:
        """The replay, or why it failed. A rerun after a crash replays, and charges, again."""
        job = await asyncio.to_thread(self._start_running, job_id)
        chats = await asyncio.to_thread(self._chat_ids, job_id)

        async def progress(checked: int, total: int) -> None:
            await asyncio.to_thread(self._save_progress, job_id, checked, total)

        try:
            return await self._replayer.recent(
                job.user_id,
                job.wording,
                chats,
                hours=job.hours,
                limit=job.limit,
                subscription_id=job.subscription_id,
                surface=_surface(job.surface),
                job=job_id,
                progress=progress,
            )
        except Exception as exc:
            log.exception("Preview %s failed", job_id)
            return f"{type(exc).__name__}: {exc}"

    @DBOS.step()
    async def finish(self, job_id: str, outcome: Replay | str) -> bool:
        """Store the outcome; True when the caller stopped waiting and has to be told."""
        return await asyncio.to_thread(self._finish, job_id, outcome)

    @DBOS.step(retries_allowed=True, max_attempts=5, interval_seconds=2.0, backoff_rate=2.0)
    async def point(self, job_id: str) -> None:
        job = await asyncio.to_thread(self._load, job_id, None)
        if job is not None:
            await self._late(job)

    # Blocking halves; they run in a worker thread.

    def _create(
        self,
        job_id: str,
        user_id: int,
        surface: str,
        subscription_id: int | None,
        wording: Wording | None,
        chats: list[str],
        hours: int,
        limit: int,
    ) -> int:
        """Write the job and its chats; how many chats it reads."""
        if not 1 <= hours <= MAX_HOURS:
            raise PreviewRefused(f"hours must be between 1 and {MAX_HOURS}")
        if not 1 <= limit <= MAX_LISTINGS:
            raise PreviewRefused(f"limit must be between 1 and {MAX_LISTINGS}")
        if subscription_id is not None:
            row = subscriptions.get(self._db_path, subscription_id, user_id=user_id)
            if row is None:
                raise PreviewRefused(f"no subscription {subscription_id}")
            wording = Wording(row.author, row.author_not, row.query)
            chat_ids = subscriptions.chat_rows(self._db_path, subscription_id)
            refs = []
        else:
            if wording is None:
                raise PreviewRefused("give a subscription_id, or author, query and chats")
            try:
                author, query, author_not = subscriptions.clean_text(wording.author, wording.query, wording.author_not)
                refs = subscriptions.parse_chats(chats)
            except ValueError as exc:
                raise PreviewRefused(str(exc)) from exc
            if len(refs) > MAX_CHATS:
                raise PreviewRefused(f"a preview reads up to {MAX_CHATS} chats")
            wording = Wording(author, author_not, query)
            chat_ids = []
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                conn.execute(
                    "INSERT INTO previews (id, user_id, surface, subscription_id, author, author_not, query, "
                    "hours, max_listings) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        job_id,
                        user_id,
                        surface,
                        subscription_id,
                        wording.author,
                        wording.author_not,
                        wording.query,
                        hours,
                        limit,
                    ),
                )
                chat_ids = [*chat_ids, *(subscriptions.ensure_chat(conn, ref) for ref in refs)]
                conn.executemany(
                    "INSERT OR IGNORE INTO preview_chats (preview_id, chat) VALUES (?, ?)",
                    [(job_id, chat) for chat in chat_ids],
                )
        finally:
            conn.close()
        return len(chat_ids)

    def _chat_ids(self, job_id: str) -> list[int]:
        conn = connect(self._db_path)
        try:
            rows = conn.execute("SELECT chat FROM preview_chats WHERE preview_id = ? ORDER BY chat", (job_id,))
            return [row["chat"] for row in rows]
        finally:
            conn.close()

    def _save_chats(self, job_id: str, reports: list[ChatReport]) -> None:
        self._update(job_id, "UPDATE previews SET chats = ? WHERE id = ?", json.dumps([_dict(r) for r in reports]))

    def _start_running(self, job_id: str) -> PreviewJob:
        self._update(job_id, "UPDATE previews SET status = 'running' WHERE id = ? AND status = 'waiting'")
        job = self._load(job_id, None)
        assert job is not None, "a job's row outlives its workflow"
        return job

    def _save_progress(self, job_id: str, checked: int, total: int) -> None:
        self._update(job_id, "UPDATE previews SET checked = ?, total = ? WHERE id = ?", checked, total)

    def _finish(self, job_id: str, outcome: Replay | str) -> bool:
        if isinstance(outcome, Replay):
            status, result, error = DONE, json.dumps(outcome.to_dict(), ensure_ascii=False), None
        else:
            status, result, error = FAILED, None, outcome
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                row = conn.execute(
                    "UPDATE previews SET status = ?, result = ?, error = ?, finished_at = datetime('now') "
                    "WHERE id = ? RETURNING detached",
                    (status, result, error, job_id),
                ).fetchone()
        finally:
            conn.close()
        return bool(row and row["detached"])

    def _detach(self, job_id: str, user_id: int) -> PreviewJob | None:
        """Mark a job the caller stops waiting for, unless it finished meanwhile; the job as it stands."""
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                conn.execute(
                    "UPDATE previews SET detached = 1 WHERE id = ? AND user_id = ? AND status IN ('waiting', 'running')",
                    (job_id, user_id),
                )
        finally:
            conn.close()
        return self._load(job_id, user_id)

    def _update(self, job_id: str, sql: str, *values: object) -> None:
        """One UPDATE of a job; `job_id` binds to the last placeholder unless the statement has only one."""
        params = (*values, job_id) if values else (job_id,)
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                conn.execute(sql, params)
        finally:
            conn.close()

    def _load(self, job_id: str, user_id: int | None) -> PreviewJob | None:
        """The job; with `user_id`, only if it is that user's."""
        conn = connect(self._db_path)
        try:
            row = conn.execute(
                "SELECT * FROM previews WHERE id = ? AND (? IS NULL OR user_id = ?)", (job_id, user_id, user_id)
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return PreviewJob(
            id=row["id"],
            user_id=row["user_id"],
            surface=row["surface"],
            subscription_id=row["subscription_id"],
            wording=Wording(row["author"], row["author_not"], row["query"]),
            hours=row["hours"],
            limit=row["max_listings"],
            status=row["status"],
            chats=tuple(ChatReport(**chat) for chat in json.loads(row["chats"])),
            checked=row["checked"],
            total=row["total"],
            result=Replay.from_dict(json.loads(row["result"])) if row["result"] else None,
            error=row["error"],
            detached=bool(row["detached"]),
        )


def _surface(value: str) -> events.Surface:
    if value == "bot":
        return "bot"
    if value == "miniapp":
        return "miniapp"
    return "mcp"


def _dict(report: ChatReport) -> dict[str, Any]:
    return {
        "chat": report.chat,
        "chat_id": report.chat_id,
        "title": report.title,
        "status": report.status,
        "history": report.history,
        "since": report.since,
    }


def _chat_view(report: ChatReport) -> dict[str, Any]:
    """A chat as the connector shows it: what barabot has of it, in words an agent can act on."""
    view = _dict(report)
    view["note"] = CHAT_NOTES[report.history]
    return view


CHAT_NOTES = {
    "full": "barabot reads this chat and has its recent posts",
    "pulling": "barabot just joined this chat and is reading its recent posts; preview again in a minute",
    "bot": "the barabot bot reads this chat and has only posts since it joined (bots cannot read older posts)",
    "joining": "barabot is still joining this chat, so it has no posts from it yet; preview again once "
    "list_subscriptions or this result shows it joined",
    "none": "barabot cannot read this chat",
}


def _result_view(replay: Replay) -> dict[str, Any]:
    """The replay as the connector shows it: matched posts in full, the rest counted, the near misses listed."""
    misses = sorted(
        (item for item in replay.listings if not item.matched and item.error is None),
        key=lambda item: -min(item.author_margin, item.fits_margin if item.choice == "fits" else -1.0),
    )
    return {
        "decider": replay.decider,
        "since": replay.since,
        "checked": replay.checked,
        "available": replay.available,
        "failed": replay.failed,
        "stopped": replay.stopped,
        "matched": [_listing_view(item) for item in replay.matched],
        "closest_misses": [_listing_view(item) for item in misses[:5]],
    }


def _listing_view(item: Replayed) -> dict[str, Any]:
    return {
        "link": item.link,
        "posted_at": item.posted_at,
        "snippet": item.snippet,
        "author_p": item.author_p,
        "author_margin": item.author_margin,
        "choice": item.choice,
        "p_fits": item.p_fits,
        "fits_margin": item.fits_margin,
        "photos_checked": item.round == 2,
    }
