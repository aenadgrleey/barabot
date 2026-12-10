"""The mirror scraper and joiner: stage reads prod's database instead of Telegram."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from barabot.core.chats import ChatStatus
from barabot.core.db import ListingKey, connect, migrate, transaction
from barabot.domains.bot import subscriptions
from barabot.domains.scraper.ingest import MessageIngest
from barabot.domains.scraper.mirror import NOT_READ, MirrorJoiner, MirrorScraper, Source

USER = 4242
FLATS = -1001111111111
JOBS = -1002222222222
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[ListingKey, int]] = []

    async def __call__(self, key: ListingKey, rev: int) -> None:
        self.calls.append((key, rev))


@pytest.fixture
def prod(tmp_path: Path) -> Source:
    source = Source(tmp_path / "prod")
    migrate(source.db_path)
    return source


@pytest.fixture
def stage(tmp_path: Path) -> SimpleNamespace:
    root = tmp_path / "stage"
    cfg = SimpleNamespace(
        db_path=root / "data" / "barabot.sqlite",
        media_dir=root / "data" / "media",
        backfill_hours=6,
    )
    migrate(cfg.db_path)
    return cfg


def put_message(source: Source, chat_id: int, msg_id: int, *, hours_ago: float = 0, text="", media=(), deleted=0):
    conn = connect(source.db_path)
    try:
        with transaction(conn):
            conn.execute(
                "INSERT INTO messages (chat_id, msg_id, grouped_id, sender_id, date, text, media, deleted) "
                "VALUES (?, ?, NULL, 7, ?, ?, ?, ?) "
                "ON CONFLICT (chat_id, msg_id) DO UPDATE SET text = excluded.text, media = excluded.media, "
                "deleted = excluded.deleted",
                (
                    chat_id,
                    msg_id,
                    (NOW - timedelta(hours=hours_ago)).isoformat(),
                    text,
                    json.dumps(list(media)),
                    deleted,
                ),
            )
    finally:
        conn.close()


def put_chat(db: Path, kind: str, value: str, status: str, chat_id=None, **extra) -> int:
    conn = connect(db)
    try:
        with transaction(conn):
            cols = {"kind": kind, "value": value, "status": status, "chat_id": chat_id, **extra}
            cur = conn.execute(
                f"INSERT INTO chats ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", tuple(cols.values())
            )
            return int(cur.lastrowid or 0)
    finally:
        conn.close()


def mirror(stage, prod) -> tuple[MirrorScraper, Recorder]:
    scheduled = Recorder()
    return MirrorScraper(stage, prod, MessageIngest(stage.db_path, scheduled)), scheduled


def stage_messages(stage) -> dict[int, tuple[str, int]]:
    conn = connect(stage.db_path)
    try:
        return {row["msg_id"]: (row["text"], row["deleted"]) for row in conn.execute("SELECT * FROM messages")}
    finally:
        conn.close()


def test_copies_recent_messages_of_read_chats_only(stage, prod) -> None:
    put_chat(stage.db_path, "id", str(FLATS), "joined_scraper", FLATS)
    put_message(prod, FLATS, 1, hours_ago=1, text="flat for rent")
    put_message(prod, FLATS, 2, hours_ago=10, text="older than the backfill")
    put_message(prod, JOBS, 3, hours_ago=1, text="another chat")
    scraper, scheduled = mirror(stage, prod)

    asyncio.run(scraper.run_once(NOW))

    assert stage_messages(stage) == {1: ("flat for rent", 0)}
    assert scheduled.calls == [(ListingKey(FLATS, False, 1), 1)]


def test_follows_edits_and_deletes_and_ignores_what_is_unchanged(stage, prod) -> None:
    put_chat(stage.db_path, "id", str(FLATS), "joined_scraper", FLATS)
    put_message(prod, FLATS, 1, hours_ago=1, text="v1")
    put_message(prod, FLATS, 2, hours_ago=1, text="stays")
    scraper, scheduled = mirror(stage, prod)
    asyncio.run(scraper.run_once(NOW))

    put_message(prod, FLATS, 1, hours_ago=1, text="v2")
    put_message(prod, FLATS, 2, hours_ago=1, text="stays", deleted=1)
    put_message(prod, FLATS, 3, hours_ago=1, text="deleted before stage saw it", deleted=1)
    asyncio.run(scraper.run_once(NOW + timedelta(seconds=10)))
    asyncio.run(scraper.run_once(NOW + timedelta(seconds=20)))

    assert stage_messages(stage) == {1: ("v2", 0), 2: ("stays", 1)}
    assert scheduled.calls[2:] == [(ListingKey(FLATS, False, 1), 2), (ListingKey(FLATS, False, 2), 2)]


def test_a_chat_joined_later_is_read_from_backfill_hours_back_and_marked_read(stage, prod) -> None:
    scraper, _ = mirror(stage, prod)
    asyncio.run(scraper.run_once(NOW))
    put_message(prod, FLATS, 1, hours_ago=2, text="before the join")
    put_message(prod, FLATS, 2, hours_ago=-0.001, text="after the join")
    put_message(prod, FLATS, 3, hours_ago=8, text="older than the backfill")
    put_chat(stage.db_path, "id", str(FLATS), "joined_scraper", FLATS)

    asyncio.run(scraper.run_once(NOW + timedelta(seconds=10)))

    assert stage_messages(stage) == {1: ("before the join", 0), 2: ("after the join", 0)}
    conn = connect(stage.db_path)
    assert conn.execute("SELECT history_at FROM chats WHERE chat_id = ?", (FLATS,)).fetchone()[0] is not None
    conn.close()


def test_copies_photo_files_and_drops_the_file_prod_never_got(stage, prod) -> None:
    put_chat(stage.db_path, "id", str(FLATS), "joined_scraper", FLATS)
    prod.media_dir.mkdir(parents=True)
    (prod.media_dir / "5-x.jpg").write_bytes(b"jpeg")
    put_message(prod, FLATS, 1, hours_ago=1, media=[{"type": "photo", "id": 5, "file": "5-x.jpg", "w": 800, "h": 600}])
    put_message(prod, FLATS, 2, hours_ago=1, media=[{"type": "photo", "id": 6, "file": "6-x.jpg", "w": 800, "h": 600}])
    scraper, scheduled = mirror(stage, prod)

    asyncio.run(scraper.run_once(NOW))
    asyncio.run(scraper.run_once(NOW + timedelta(seconds=10)))

    assert (stage.media_dir / "5-x.jpg").read_bytes() == b"jpeg"
    conn = connect(stage.db_path)
    media = {row["msg_id"]: json.loads(row["media"]) for row in conn.execute("SELECT msg_id, media FROM messages")}
    conn.close()
    assert media == {
        1: [{"type": "photo", "id": 5, "file": "5-x.jpg", "w": 800, "h": 600}],
        2: [{"type": "photo", "id": 6}],
    }
    assert len(scheduled.calls) == 2


def stage_chats(stage) -> dict[str, tuple]:
    conn = connect(stage.db_path)
    try:
        rows = conn.execute("SELECT kind, value, status, chat_id, title, username, photo, parent_id FROM chats")
        return {
            f"{r['kind']}:{r['value']}": (r["status"], r["chat_id"], r["title"], r["username"], r["photo"])
            for r in rows
        }
    finally:
        conn.close()


def test_joins_the_chats_prod_reads_and_fails_the_rest(stage, prod, tmp_path) -> None:
    prod.chat_photos.mkdir(parents=True)
    (prod.chat_photos / "77.jpg").write_bytes(b"jpeg")
    put_chat(
        prod.db_path, "username", "flats", "joined_scraper", FLATS, title="Flats", username="Flats", photo="77.jpg"
    )
    put_chat(prod.db_path, "invite", "abc", "joined_scraper", JOBS, title="Jobs", username="praguejobs")
    put_chat(prod.db_path, "username", "pending", "requested")
    subscriptions.save(
        stage.db_path, user_id=USER, author="a", query="q", chats=["@flats", "@praguejobs", "@pending", "@unknown"]
    )
    photos = stage.media_dir / "chat-photos"
    joiner = MirrorJoiner(stage.db_path, prod, photos)

    asyncio.run(joiner.run_once())

    assert stage_chats(stage) == {
        "username:flats": ("joined_scraper", FLATS, "Flats", "Flats", "77.jpg"),
        "username:praguejobs": ("joined_scraper", JOBS, "Jobs", "praguejobs", None),
        "username:pending": ("requested", None, None, None, None),
        "username:unknown": ("failed", None, None, None, None),
    }
    assert (photos / "77.jpg").read_bytes() == b"jpeg"
    assert "add it to a prod subscription" in NOT_READ


def test_a_chat_prod_joins_later_is_joined_on_the_next_round(stage, prod) -> None:
    subscriptions.save(stage.db_path, user_id=USER, author="a", query="q", chats=["@flats"])
    joiner = MirrorJoiner(stage.db_path, prod, stage.media_dir / "chat-photos")
    asyncio.run(joiner.run_once())
    assert stage_chats(stage)["username:flats"][0] == "failed"

    put_chat(prod.db_path, "username", "flats", "joined_scraper", FLATS, title="Flats")
    conn = connect(stage.db_path)
    conn.execute("UPDATE chats SET updated_at = datetime('now', '-2 minutes')")
    conn.close()
    asyncio.run(joiner.run_once())

    assert stage_chats(stage)["username:flats"][:2] == ("joined_scraper", FLATS)


def test_a_folder_gets_the_children_prod_expanded(stage, prod) -> None:
    folder = put_chat(prod.db_path, "list", "slug1", "expanded", title="Prague")
    put_chat(prod.db_path, "username", "flats", "joined_scraper", FLATS, title="Flats", parent_id=folder)
    put_chat(prod.db_path, "id", str(JOBS), "joined_scraper", JOBS, title="Jobs", parent_id=folder)
    sub = subscriptions.save(stage.db_path, user_id=USER, author="a", query="q", chats=["t.me/addlist/slug1"]).id
    joiner = MirrorJoiner(stage.db_path, prod, stage.media_dir / "chat-photos")

    asyncio.run(joiner.run_once())

    chats = stage_chats(stage)
    assert chats["list:slug1"][:3] == ("expanded", None, "Prague")
    assert chats["username:flats"][:2] == ("joined_scraper", FLATS)
    assert chats[f"id:{JOBS}"][:2] == ("joined_scraper", JOBS)
    conn = connect(stage.db_path)
    named = conn.execute("SELECT count(*) FROM subscription_chats WHERE subscription_id = ?", (sub,)).fetchone()[0]
    conn.close()
    assert named == 3
    assert ChatStatus.EXPANDED == "expanded"


def test_a_chat_prod_stops_reading_is_dropped_on_the_next_round(stage, prod) -> None:
    put_chat(prod.db_path, "id", "-1000000000999", "joined_bot", -1000000000999, title="Flats", bot_added_by=USER)
    subscriptions.save(stage.db_path, user_id=USER, author="a", query="q", chats=["https://t.me/c/999/5"])
    joiner = MirrorJoiner(stage.db_path, prod, stage.media_dir / "chat-photos")
    asyncio.run(joiner.run_once())
    assert stage_chats(stage)["id:-1000000000999"][:3] == ("joined_bot", -1000000000999, "Flats")

    # Prod's bot was removed from the chat.
    conn = connect(prod.db_path)
    conn.execute("UPDATE chats SET status = 'failed', bot_added_by = NULL")
    conn.close()
    asyncio.run(joiner.run_once())

    assert stage_chats(stage)["id:-1000000000999"][0] == "failed"


def test_prod_before_its_migration_still_counts_as_reading(stage, prod) -> None:
    """Stage may start on the split statuses a minute before prod migrates its `joined` rows."""
    conn = connect(prod.db_path)
    conn.execute("DROP TABLE chats")
    conn.execute(
        "CREATE TABLE chats (id INTEGER PRIMARY KEY, kind TEXT, value TEXT, chat_id INTEGER, title TEXT, "
        "username TEXT, photo TEXT, details_at TEXT, parent_id INTEGER, status TEXT, updated_at TEXT)"
    )
    conn.execute(
        "INSERT INTO chats (kind, value, chat_id, title, username, status) "
        f"VALUES ('username', 'flats', {FLATS}, 'Flats', 'Flats', 'joined')"
    )
    conn.close()
    subscriptions.save(stage.db_path, user_id=USER, author="a", query="q", chats=["@flats"])
    joiner = MirrorJoiner(stage.db_path, prod, stage.media_dir / "chat-photos")

    asyncio.run(joiner.run_once())
    asyncio.run(joiner.run_once())  # the round that re-checks read chats against prod

    assert stage_chats(stage)["username:flats"][:3] == ("joined_scraper", FLATS, "Flats")
