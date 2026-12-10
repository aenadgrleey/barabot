"""User events: the table, the catalog check, and what BarabotApi and reach record."""

import asyncio
import json
import logging
import re

import pytest

from barabot.api import BarabotApi
from barabot.core import events
from barabot.core.db import connect, migrate
from barabot.domains.bot import reach

USER = 42


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


def events_of(db, user_id=USER):
    """The user's events in order, as dicts with props parsed."""
    conn = connect(db)
    try:
        rows = conn.execute("SELECT * FROM events WHERE user_id = ? ORDER BY id", (user_id,)).fetchall()
    finally:
        conn.close()
    return [{**dict(row), "props": json.loads(row["props"])} for row in rows]


def names(db, user_id=USER):
    return [event["name"] for event in events_of(db, user_id)]


def test_an_event_keeps_milliseconds_surface_and_props(db):
    events.record(db, USER, "bot", "bot.command", command="addsub", arg=True)
    [event] = events_of(db)
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}", event["at"])
    assert (event["surface"], event["name"], event["subscription_id"]) == ("bot", "bot.command", None)
    assert event["props"] == {"command": "addsub", "arg": True}


def test_sqlite_reads_the_time_and_the_props(db):
    events.record(db, USER, "miniapp", "language.chosen", lang="ru")
    conn = connect(db)
    try:
        row = conn.execute("SELECT date(at) = date('now'), props ->> '$.lang' FROM events").fetchone()
    finally:
        conn.close()
    assert tuple(row) == (1, "ru")


def test_an_unknown_name_is_a_bug(db):
    with pytest.raises(ValueError, match="unknown event"):
        events.record(db, USER, "bot", "bot.typo")
    conn = connect(db)
    try:
        with pytest.raises(ValueError, match="unknown event"):
            events.insert(conn, USER, "bot", "bot.typo")
    finally:
        conn.close()


def test_a_failed_write_is_logged_not_raised(tmp_path, caplog):
    unmigrated = tmp_path / "empty.sqlite"
    with caplog.at_level(logging.WARNING):
        events.record(unmigrated, USER, "bot", "bot.text")
    assert "Could not record event bot.text" in caplog.text


def test_the_api_records_each_change_with_its_surface(db):
    api = BarabotApi(db, surface="mcp")
    row = asyncio.run(api.save_subscription(USER, author="продаёт", query="велосипед", chats=["@bikes", "@more"]))
    asyncio.run(api.save_subscription(USER, row.id, chats=["@bikes"]))
    asyncio.run(api.save_subscription(USER, row.id, query="шоссейный велосипед"))
    asyncio.run(api.remove_subscription(USER, row.id))
    assert [(e["surface"], e["name"], e["subscription_id"], e["props"]) for e in events_of(db)] == [
        ("mcp", "subscription.created", row.id, {"revision": 1, "chats": 2}),
        ("mcp", "subscription.updated", row.id, {"revision": 1, "chats": 1}),
        ("mcp", "subscription.updated", row.id, {"revision": 2, "chats": 1}),
        ("mcp", "subscription.removed", row.id, {}),
    ]


def test_a_failed_change_records_nothing(db):
    api = BarabotApi(db, surface="bot")
    with pytest.raises(Exception, match="no subscription 5"):
        asyncio.run(api.remove_subscription(USER, 5))
    with pytest.raises(Exception, match="at least one chat"):
        asyncio.run(api.save_subscription(USER, author="a", query="q", chats=[]))
    assert events_of(db) == []


def test_block_and_unblock_are_recorded_once_per_change(db):
    reach.mark_unreachable(db, USER, "UserIsBlockedError")
    reach.mark_unreachable(db, USER, "UserIsBlockedError")  # another failed send
    reach.mark_reachable(db, USER)
    reach.mark_reachable(db, USER)  # another delivered message
    assert names(db) == ["bot.blocked", "bot.unblocked"]


def test_every_event_name_in_the_code_is_in_the_catalog():
    """An unknown name raises at the moment it is recorded, so a typo or a missing entry breaks that path live."""
    import ast
    from pathlib import Path

    import barabot

    recorders = {"record", "arecord", "insert", "_record", "_event"}

    def called(node: ast.Call) -> str:
        return getattr(node.func, "attr", None) or getattr(node.func, "id", "")

    used = {
        arg.value
        for path in Path(barabot.__file__).parent.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and called(node) in recorders
        for arg in node.args
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and re.fullmatch(r"[a-z_]+\.[a-z_]+", arg.value)
    }
    assert "bot.picked" in used  # the scan sees the call sites
    assert used - set(events.EVENTS) == set()
