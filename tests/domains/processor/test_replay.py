"""Replayer: subscription texts over stored listings, with the processor's rule, charged to the user, never notified."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typesafe_sdk import SystemOneResponse

from barabot.core.db import connect, migrate, transaction
from barabot.domains.budget import JEV, PREVIEW, Budget
from barabot.domains.processor.jev import JevDecider
from barabot.domains.processor.matching import Decision
from barabot.domains.processor.mock import MockDecider
from barabot.domains.processor.replay import History, Replay, Replayer, VersionRef, Wording
from tests.core.test_events import events_of

USER = 42
FLATS = -1001111111111
BIKES = -1002222222222
FLAT = Wording("сдаёт квартиру", "ищет квартиру", "квартира")


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


def sql(db: Path, statement: str, *params) -> int:
    conn = connect(db)
    try:
        with transaction(conn):
            return int(conn.execute(statement, params).lastrowid or 0)
    finally:
        conn.close()


def chat(db, value, chat_id=None, status="joined_scraper", kind="username", history=True, **extra) -> int:
    cols = {"kind": kind, "value": value, "chat_id": chat_id, "status": status, **extra}
    if history:
        cols["history_at"] = "2026-12-01 00:00:00"
    names = ", ".join(cols)
    return sql(db, f"INSERT INTO chats ({names}) VALUES ({', '.join('?' * len(cols))})", *cols.values())


def listing(db, chat_id, msg_id, text, *, hours_ago=1.0, version=1, removed=0, media=()):
    """A decided listing of one message, as the processor leaves it."""
    date = (datetime.now(UTC) - timedelta(hours=hours_ago)).replace(microsecond=0).isoformat()
    sql(
        db,
        "INSERT INTO messages (chat_id, msg_id, date, text, media) VALUES (?, ?, ?, ?, ?)",
        chat_id,
        msg_id,
        date,
        text,
        json.dumps(list(media)),
    )
    sql(
        db,
        "INSERT INTO listings (chat_id, album, ref, rev, text, media, version, removed, decided_version) "
        "VALUES (?, 0, ?, 1, ?, ?, ?, ?, ?)",
        chat_id,
        msg_id,
        text,
        json.dumps(list(media)),
        version,
        removed,
        version,
    )


def count(db, table) -> int:
    conn = connect(db)
    try:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def run(coro):
    return asyncio.run(coro)


def test_recent_listings_are_replayed_newest_first_and_nothing_is_written_that_notifies(db, tmp_path):
    flats = chat(db, "flats", FLATS, username="Flats_Prague", title="Flats")
    chat(db, "bikes", BIKES)
    listing(db, FLATS, 1, "Сдаю квартиру у метро", hours_ago=3)
    listing(db, FLATS, 2, "Продаю диван", hours_ago=2)
    listing(db, FLATS, 3, "Сдаю   квартиру\nс балконом", hours_ago=1)
    listing(db, FLATS, 4, "Сдаю квартиру, старое", hours_ago=30)
    listing(db, FLATS, 5, "Квартира, удалено", removed=1)
    listing(db, BIKES, 6, "Квартира в другом чате")

    replay = run(Replayer(db, tmp_path, MockDecider()).recent(USER, FLAT, [flats], hours=24, limit=50))

    assert [(item.ref, item.matched) for item in replay.listings] == [(3, True), (2, False), (1, True)]
    newest = replay.listings[0]
    assert newest.snippet == "Сдаю квартиру с балконом"
    assert newest.link == "https://t.me/Flats_Prague/3"
    assert (newest.author_p, newest.author_margin, newest.choice, newest.p_fits, newest.fits_margin) == (
        1.0,
        0.4,
        "fits",
        1.0,
        0.35,
    )
    assert (replay.checked, replay.available, len(replay.matched), replay.decider) == (3, 3, 2, "mock/keywords")
    assert [(c.chat, c.title, c.history) for c in replay.chats] == [("@flats", "Flats", History.FULL)]
    assert replay.chats[0].since is not None
    # A preview never touches what drives notifications.
    assert count(db, "matches") == 0 and count(db, "deliveries") == 0
    # The CLI passes no surface and records nothing.
    assert events_of(db, USER) == []


def test_the_newest_listings_are_capped_by_count_as_well_as_hours(db, tmp_path):
    flats = chat(db, "flats", FLATS)
    for n in range(1, 6):
        listing(db, FLATS, n, f"квартира {n}", hours_ago=6 - n)

    replay = run(Replayer(db, tmp_path, MockDecider()).recent(USER, FLAT, [flats], hours=24, limit=2))

    assert [item.ref for item in replay.listings] == [5, 4]
    assert (replay.checked, replay.available) == (2, 5)


def test_exact_versions_are_replayed_as_the_decider_read_them(db, tmp_path):
    chat(db, "flats", FLATS)
    listing(db, FLATS, 1, "Продаю диван", version=2)  # what the post says now
    sql(
        db,
        "INSERT INTO listing_versions (chat_id, album, ref, version, text, media) VALUES (?, 0, 1, 1, ?, '[]')",
        FLATS,
        "Сдаю квартиру",
    )

    replay = run(
        Replayer(db, tmp_path, MockDecider()).versions(
            USER, FLAT, [VersionRef(FLATS, False, 1, 1), VersionRef(FLATS, False, 1, 7)], surface="bot"
        )
    )

    assert [(item.ref, item.version, item.matched, item.snippet) for item in replay.listings] == [
        (1, 1, True, "Сдаю квартиру")
    ]
    assert replay.mode == "versions" and replay.since is None
    assert count(db, "matches") == 0
    [event] = events_of(db, USER)
    assert (event["surface"], event["name"]) == ("bot", "replay.ran")
    assert event["props"] == {
        "job": None,
        "mode": "versions",
        "checked": 1,
        "matched": 1,
        "available": 1,
        "failed": 0,
        "stopped": None,
    }


class FakeJev:
    """TypeSafe's client: the author passes, the query fits when its word is in the text; 1000 tokens a request."""

    def __init__(self):
        self.requests = 0

    async def system_one(self, *, state, questions, model, extra_headers=None, extra_body=None):
        self.requests += 1
        answers: dict = {"author_0": {"type": "noul", "noul": 0.9}}
        for name in questions:
            if name.startswith("sub_"):
                fits = "квартир" in state["text"]
                answers[name] = {
                    "type": "choice",
                    "choice": "fits" if fits else "does_not_fit",
                    "confidence": 0.9,
                    "probabilities": {"fits": 0.9 if fits else 0.05, "does_not_fit": 0.1, "unclear": 0.0},
                }
        return SystemOneResponse.model_validate(
            {"model": "jev-1", "answers": answers, "usage": {"input_tokens": 1000, "output_tokens": 0}}
        )

    async def aclose(self):
        pass


def test_the_user_pays_for_a_preview_and_it_counts_toward_the_deciders_limit(db, tmp_path):
    flats = chat(db, "flats", FLATS)
    listing(db, FLATS, 1, "Сдаю квартиру")
    listing(db, FLATS, 2, "Продаю диван", hours_ago=2)
    budget = Budget(db, active=JEV, limit_usd=None, prices={JEV: 0.042})
    decider = JevDecider(FakeJev(), budget)  # pyright: ignore[reportArgumentType]

    replay = run(
        Replayer(db, tmp_path, decider).recent(USER, FLAT, [flats], hours=24, limit=50, surface="mcp", job="j1")
    )

    assert [item.matched for item in replay.listings] == [True, False]
    assert replay.decider.startswith("jev/jev-latest#")
    conn = connect(db)
    spend = [tuple(row) for row in conn.execute("SELECT source, user_id, subscription_id, nano_usd FROM spend")]
    usage = conn.execute("SELECT count(*), min(source) FROM jev_usage").fetchone()
    conn.close()
    assert spend == [(PREVIEW, USER, None, 42_000), (PREVIEW, USER, None, 42_000)]
    assert tuple(usage) == (2, JEV)
    assert budget.decider_nano(JEV) == 84_000 and budget.spent_usd() == pytest.approx(84_000 / 1e9)
    assert budget.adopt_unledgered() == 0  # a preview's request is charged already
    assert [user.nano_usd for user in budget.by_user()] == [84_000]
    [event] = events_of(db, USER)
    assert (event["surface"], event["name"], event["props"]["job"], event["props"]["matched"]) == (
        "mcp",
        "replay.ran",
        "j1",
        1,
    )


def test_a_reached_spend_limit_stops_the_replay(db, tmp_path):
    flats = chat(db, "flats", FLATS)
    listing(db, FLATS, 1, "Сдаю квартиру")
    budget = Budget(db, active=JEV, limit_usd=0.00001, prices={JEV: 0.042})
    sql(db, "INSERT INTO spend (source, request_id, nano_usd) VALUES ('jev', 1, 20000)")

    replay = run(Replayer(db, tmp_path, JevDecider(FakeJev(), budget)).recent(USER, FLAT, [flats], hours=24, limit=5))  # pyright: ignore[reportArgumentType]

    assert (replay.checked, replay.stopped) == (0, "budget")


class UnclearUntilPhotos:
    """Answers "unclear" on the text and "fits" once it sees the photos, like the processor's photo round needs."""

    def __init__(self):
        self.calls: list[tuple[int, int | None]] = []

    async def decide(self, text, subscriptions, photos=(), *, preview_user=None):
        self.calls.append((len(photos), preview_user))
        choice = "fits" if photos else "unclear"
        return [Decision(s.id, 0.9, choice, 0.9, 2 if photos else 1, p_fits=0.8, decider="fake") for s in subscriptions]


def test_an_unclear_text_gets_the_photo_round_when_the_photos_are_on_disk(db, tmp_path):
    flats = chat(db, "flats", FLATS)
    (tmp_path / "1.jpg").write_bytes(b"jpeg")
    listing(db, FLATS, 1, "Смотрите фото", media=[{"type": "photo", "id": 1, "file": "1.jpg"}])
    listing(db, FLATS, 2, "Без файла", media=[{"type": "photo", "id": 2, "file": "2.jpg"}], hours_ago=2)
    decider = UnclearUntilPhotos()

    replay = run(Replayer(db, tmp_path, decider).recent(USER, FLAT, [flats], hours=24, limit=5))  # pyright: ignore[reportArgumentType]

    assert [(item.ref, item.round, item.matched) for item in replay.listings] == [(1, 2, True), (2, 1, False)]
    assert sorted(decider.calls) == [(0, USER), (0, USER), (1, USER)]


def test_each_chat_says_what_barabot_has_of_it(db, tmp_path):
    rows = [
        chat(db, "read", -1001, history=True),
        chat(db, "pulling", -1002, history=False),
        chat(db, "bot", -1003, status="joined_bot", history=False),
        chat(db, "new", status="pending", history=False),
        chat(db, "gone", status="failed", history=False),
    ]
    folder = chat(db, "slug", kind="list", status="expanded", history=False)
    chat(db, "child", -1006, parent_id=folder)
    listing(db, -1003, 1, "квартира")

    replay = run(Replayer(db, tmp_path, MockDecider()).recent(USER, FLAT, [*rows, folder], hours=24, limit=5))

    assert [(c.chat, c.history, c.waiting) for c in replay.chats] == [
        ("@read", "full", False),
        ("@pulling", "pulling", True),
        ("@bot", "bot", False),
        ("@new", "joining", True),
        ("@gone", "none", False),
        ("@child", "full", False),
    ]
    assert replay.chats[2].since is not None and replay.chats[0].since is None
    assert len(replay.listings) == 1


def test_a_replay_round_trips_through_json():
    replay = Replay("recent", "mock", "2026-12-10 00:00:00", 0, (), ())
    assert Replay.from_dict(json.loads(json.dumps(replay.to_dict()))) == replay
