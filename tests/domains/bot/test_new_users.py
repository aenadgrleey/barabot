"""The new-users notice: who it counts, when it stays silent, and that it counts each person once."""

import asyncio

import pytest

from barabot.core import events
from barabot.core.db import connect, migrate
from barabot.core.logs import NOTICE
from barabot.domains.bot.new_users import NewUsersReporter


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


def notices(caplog):
    return [record.getMessage() for record in caplog.records if record.levelno == NOTICE]


def test_a_burst_of_arrivals_is_one_line_with_surfaces_and_the_total(db, caplog):
    reporter = NewUsersReporter(db)
    events.record(db, 1, "bot", "bot.command", command="start", arg=False)
    events.record(db, 1, "miniapp", "miniapp.opened")  # the same person again: still one user, who came through the bot
    events.record(db, 2, "bot", "bot.command", command="start", arg=False)
    events.record(db, 3, "mcp", "mcp.connected")
    with caplog.at_level(NOTICE):
        text = reporter.report()
    assert text == "3 new user(s): bot 2, mcp 1; 3 in total"
    assert notices(caplog) == [text]


def test_nobody_new_logs_nothing(db, caplog):
    reporter = NewUsersReporter(db)
    with caplog.at_level(NOTICE):
        assert reporter.report() is None
        events.record(db, 1, "bot", "bot.command", command="start", arg=False)
        assert reporter.report() == "1 new user(s): bot 1; 1 in total"
        events.record(db, 1, "bot", "bot.text")  # a known user acting is not an arrival
        assert reporter.report() is None
        events.record(db, 2, "miniapp", "miniapp.opened")
        assert reporter.report() == "1 new user(s): miniapp 1; 2 in total"
    assert len(notices(caplog)) == 2


def test_an_arrival_waiting_at_a_restart_is_reported_by_the_next_process(db):
    events.record(db, 1, "bot", "bot.command", command="start", arg=False)
    assert NewUsersReporter(db).report() == "1 new user(s): bot 1; 1 in total"
    events.record(db, 2, "bot", "bot.command", command="start", arg=False)
    assert NewUsersReporter(db).report() == "1 new user(s): bot 1; 2 in total"  # a new reporter, as after a restart


def test_the_service_reports_every_interval_until_stopped(db, caplog):
    async def run():
        stop = asyncio.Event()
        reporter = NewUsersReporter(db, interval_seconds=0.01)
        await reporter.start()
        task = asyncio.create_task(reporter.run_forever(stop))
        await asyncio.to_thread(events.record, db, 1, "bot", "bot.command", command="start", arg=False)
        for _ in range(200):
            if notices(caplog):
                break
            await asyncio.sleep(0.01)
        stop.set()
        await task
        await reporter.stop()

    with caplog.at_level(NOTICE):
        asyncio.run(run())
    assert notices(caplog) == ["1 new user(s): bot 1; 1 in total"]


def test_people_from_before_the_table_are_not_announced(tmp_path):
    path = tmp_path / "old.sqlite"
    migrate(path)
    conn = connect(path)
    conn.executescript(
        "DROP TABLE users;"
        "INSERT INTO subscriptions (user_id, author, query, created_at) VALUES (5, 'a', 'q', '2026-01-02 03:04:05');"
        "INSERT INTO events (user_id, surface, name, at) VALUES (5, 'bot', 'bot.text', '2026-12-01 10:00:00.000');"
        "INSERT INTO bot_language (user_id, lang) VALUES (6, 'ru');"
        "INSERT INTO oauth_tokens (token_hash, kind, grant_id, client_id, user_id, scopes, expires_at) "
        "VALUES ('h', 'access', 'g', 'c', 7, '[]', 0);"
    )
    conn.close()

    migrate(path)
    migrate(path)  # idempotent

    conn = connect(path)
    rows = {row["user_id"]: row for row in conn.execute("SELECT * FROM users")}
    conn.close()
    assert set(rows) == {5, 6, 7}
    assert rows[5]["first_seen_at"] == "2026-01-02 03:04:05"  # the earliest trace, not the first event
    assert all(row["announced_at"] for row in rows.values())
    assert NewUsersReporter(path).report() is None
    events.record(path, 5, "bot", "bot.text")  # an old user acting is not an arrival either
    events.record(path, 8, "bot", "bot.command", command="start", arg=False)
    assert NewUsersReporter(path).report() == "1 new user(s): bot 1; 4 in total"
