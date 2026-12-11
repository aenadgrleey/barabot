"""PreviewJobs on a real DBOS with SQLite in tmp_path and the mock decider: waiting for chats, results, pointers."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from barabot.core import durable
from barabot.core.db import connect, migrate, transaction
from barabot.domains.bot import subscriptions
from barabot.domains.processor.mock import MockDecider
from barabot.domains.processor.preview import DONE, WAITING, PreviewJob, PreviewJobs, PreviewRefused
from barabot.domains.processor.replay import Replayer, Wording
from barabot.domains.scraper.joiner import ChatJoiner
from tests.core.test_events import names

USER = 42
FLATS = -1001111111111


class Late:
    """The bot's pointer: records each job it is told about."""

    def __init__(self):
        self.jobs: list[PreviewJob] = []

    async def __call__(self, job):
        self.jobs.append(job)


def sql(db: Path, statement: str, *params) -> None:
    conn = connect(db)
    try:
        with transaction(conn):
            conn.execute(statement, params)
    finally:
        conn.close()


def listing(db, chat_id, msg_id, text, hours_ago=1.0):
    date = (datetime.now(UTC) - timedelta(hours=hours_ago)).replace(microsecond=0).isoformat()
    sql(db, "INSERT INTO messages (chat_id, msg_id, date, text) VALUES (?, ?, ?, ?)", chat_id, msg_id, date, text)
    sql(
        db,
        "INSERT INTO listings (chat_id, album, ref, rev, text, media, version, decided_version) "
        "VALUES (?, 0, ?, 1, ?, '[]', 1, 1)",
        chat_id,
        msg_id,
        text,
    )


def joined(db, value, chat_id):
    """What the joiner leaves after it joined a chat and read its history."""
    sql(
        db,
        "UPDATE chats SET status = 'joined_scraper', chat_id = ?, history_at = datetime('now') WHERE value = ?",
        chat_id,
        value,
    )


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


def run(tmp_path: Path, db: Path, scenario, *, max_wait=5.0):
    late = Late()
    jobs = PreviewJobs(
        db, Replayer(db, tmp_path, MockDecider()), late, poll_seconds=0.2, max_wait_seconds=max_wait, name=tmp_path.name
    )

    async def main():
        durable.launch(tmp_path / "dbos.sqlite")
        try:
            return await scenario(jobs, late)
        finally:
            durable.shutdown()

    return asyncio.run(main())


async def until(condition, timeout=10.0):
    for _ in range(int(timeout / 0.05)):
        if condition():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("timed out")


def test_a_saved_subscription_on_read_chats_is_previewed_at_once(tmp_path, db):
    sub = subscriptions.save(db, user_id=USER, author="сдаёт", query="квартира", chats=["@flats"]).id
    joined(db, "flats", FLATS)
    listing(db, FLATS, 1, "Сдаю квартиру")
    listing(db, FLATS, 2, "Продаю диван", hours_ago=2)

    async def scenario(jobs, late):
        job_id = await jobs.start(USER, "bot", subscription_id=sub, hours=24, limit=10)
        return await jobs.wait(USER, job_id, 10.0), late.jobs

    job, pointed = run(tmp_path, db, scenario)

    assert job.status == DONE and not job.detached
    assert (job.subscription_id, job.wording, job.hours, job.limit) == (sub, Wording("сдаёт", None, "квартира"), 24, 10)
    assert [(item.ref, item.matched) for item in job.result.listings] == [(1, True), (2, False)]
    assert [chat.chat for chat in job.result.chats] == ["@flats"]
    assert job.to_dict()["result"]["matched"][0]["link"] == "https://t.me/flats/1"
    assert pointed == []
    assert names(db) == ["preview.started", "replay.ran"]
    conn = connect(db)
    assert conn.execute("SELECT count(*) FROM matches").fetchone()[0] == 0
    conn.close()


def test_a_job_waits_for_its_new_chat_and_points_the_user_to_the_result(tmp_path, db):
    async def scenario(jobs, late):
        job_id = await jobs.start(
            USER, "mcp", wording=Wording("сдаёт квартиру", None, "квартира"), chats=["@new_flats"], hours=24
        )
        first = await jobs.wait(USER, job_id, 0.5)
        # The joiner takes the chats of waiting previews like those of subscriptions.
        due = await asyncio.to_thread(ChatJoiner(db, None, tmp_path, history=lambda chat_id: None)._due)
        listing(db, FLATS, 1, "Сдаю квартиру")
        joined(db, "new_flats", FLATS)
        await until(lambda: late.jobs)
        return first, [str(chat.ref) for chat in due], late.jobs, await jobs.get(USER, job_id)

    first, due, pointed, final = run(tmp_path, db, scenario)

    assert first.status == WAITING and first.detached
    assert [(c.chat, c.history, c.waiting) for c in first.chats] == [("@new_flats", "joining", True)]
    assert first.to_dict()["chats"][0]["note"].startswith("barabot is still joining this chat")
    assert due == ["@new_flats"]
    [job] = pointed
    assert job.status == DONE and job.surface == "mcp"
    assert [item.ref for item in job.result.matched] == [1]
    assert final.status == DONE
    assert names(db) == ["preview.started", "replay.ran"]


def test_a_job_replays_what_there_is_once_it_waited_long_enough(tmp_path, db):
    async def scenario(jobs, late):
        job_id = await jobs.start(USER, "mcp", wording=Wording("сдаёт", None, "квартира"), chats=["@never"])
        return await jobs.wait(USER, job_id, 10.0)

    job = run(tmp_path, db, scenario, max_wait=0.4)

    assert job.status == DONE
    assert job.result.checked == 0 and [c.history for c in job.result.chats] == ["joining"]


def test_jobs_belong_to_their_user(tmp_path, db):
    theirs = subscriptions.save(db, user_id=7, author="сдаёт", query="квартира", chats=["@flats"]).id

    async def scenario(jobs, late):
        refused = []
        for kwargs in (
            {"subscription_id": theirs},
            {"wording": Wording("сдаёт", None, "квартира"), "chats": ["https://example.com"]},
            {"wording": Wording("", None, "квартира"), "chats": ["@flats"]},
            {"wording": Wording("сдаёт", None, "квартира"), "chats": ["@flats"], "hours": 0},
            {"wording": Wording("сдаёт", None, "квартира"), "chats": ["@flats"], "limit": 1000},
            {},
        ):
            with pytest.raises(PreviewRefused) as error:
                await jobs.start(USER, "mcp", **kwargs)
            refused.append(str(error.value))
        job_id = await jobs.start(7, "mcp", subscription_id=theirs)
        mine, waited = await jobs.get(USER, job_id), await jobs.wait(USER, job_id, 0.1)
        # Let the job finish before DBOS shuts down, or its workflow outlives the launch.
        return refused, mine, waited, await jobs.wait(7, job_id, 10.0)

    refused, mine, waited, own = run(tmp_path, db, scenario, max_wait=0.4)

    assert refused[0] == f"no subscription {theirs}"
    assert "not a Telegram chat" in refused[1]
    assert refused[2] == "author and query are required"
    assert refused[3].startswith("hours must be between 1 and")
    assert refused[4].startswith("limit must be between 1 and")
    assert mine is None and waited is None and own is not None
    conn = connect(db)
    stored = conn.execute("SELECT user_id, chats FROM previews").fetchall()
    conn.close()
    assert [(row["user_id"], json.loads(row["chats"])[0]["chat"]) for row in stored] == [(7, "@flats")]
