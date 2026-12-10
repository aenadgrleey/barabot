from pathlib import Path

import pytest

from barabot.core.db import ListingKey, connect, migrate


@pytest.fixture
def conn(tmp_path: Path):
    path = tmp_path / "nested" / "barabot.sqlite"
    migrate(path)
    connection = connect(path)
    yield connection
    connection.close()


def _insert(conn, chat_id, msg_id, grouped_id=None):
    conn.execute(
        "INSERT INTO messages (chat_id, msg_id, grouped_id, date) VALUES (?, ?, ?, '2026-11-23')",
        (chat_id, msg_id, grouped_id),
    )


def test_schema_derives_listing_key(conn):
    _insert(conn, -100, 7)
    _insert(conn, -100, 8, grouped_id=555)
    rows = conn.execute("SELECT msg_id, listing_album, listing_ref FROM messages ORDER BY msg_id").fetchall()
    assert [tuple(r) for r in rows] == [(7, 0, 7), (8, 1, 555)]


def test_album_flag_keeps_grouped_and_msg_ids_apart(conn):
    _insert(conn, -100, 555)
    _insert(conn, -100, 9, grouped_id=555)
    keys = {ListingKey.from_row(*r) for r in conn.execute("SELECT chat_id, listing_album, listing_ref FROM messages")}
    assert keys == {ListingKey(-100, False, 555), ListingKey(-100, True, 555)}


def test_workflow_id_encodes_kind():
    assert ListingKey(-100, True, 5).workflow_id(3) == "listing:-100:a5:3"
    assert ListingKey(-100, False, 5).workflow_id(3) == "listing:-100:m5:3"


@pytest.mark.parametrize(
    ("query", "index"),
    [
        ("SELECT * FROM messages WHERE msg_id IN (1, 2) AND chat_id > -1000000000000", "messages_by_msg_id"),
        (
            (
                "SELECT text FROM messages WHERE chat_id = 1 AND listing_album = 1 AND listing_ref = 2 "
                "AND deleted = 0 ORDER BY msg_id"
            ),
            "messages_by_listing",
        ),
    ],
    ids=["delete-without-chat", "assembly"],
)
def test_hot_queries_use_their_index(conn, query, index):
    plan = " ".join(row["detail"] for row in conn.execute(f"EXPLAIN QUERY PLAN {query}"))
    assert f"USING INDEX {index}" in plan
    assert "TEMP B-TREE" not in plan


def test_migrate_adds_columns_to_tables_created_by_older_code(tmp_path: Path):
    path = tmp_path / "old.sqlite"
    old = connect(path)
    old.execute(
        "CREATE TABLE listings (chat_id INTEGER, album INTEGER, ref INTEGER, rev INTEGER, text TEXT, "
        "media TEXT, content_hash TEXT, version INTEGER NOT NULL DEFAULT 0, removed INTEGER NOT NULL DEFAULT 0, "
        "PRIMARY KEY (chat_id, album, ref))"
    )
    old.execute("INSERT INTO listings (chat_id, album, ref, rev, version) VALUES (1, 0, 5, 3, 2)")
    old.close()

    migrate(path)
    migrate(path)  # idempotent

    conn = connect(path)
    row = conn.execute("SELECT version, decided_version FROM listings").fetchone()
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    conn.close()
    assert tuple(row) == (2, 0)
    assert {"subscriptions", "subscription_chats", "matches"} <= tables


def test_migrate_marks_chats_the_scraper_read_before_history_at_as_read(tmp_path: Path):
    path = tmp_path / "old.sqlite"
    migrate(path)
    conn = connect(path)
    conn.execute("ALTER TABLE chats DROP COLUMN history_at")
    conn.execute(
        "INSERT INTO chats (kind, value, status, joined_at) VALUES ('username', 'read', 'joined_scraper', "
        "'2026-11-01 10:00:00'), ('username', 'bot', 'joined_bot', NULL), ('username', 'new', 'pending', NULL)"
    )
    conn.close()

    migrate(path)

    conn = connect(path)
    rows = dict(conn.execute("SELECT value, history_at FROM chats").fetchall())
    conn.close()
    assert rows == {"read": "2026-11-01 10:00:00", "bot": None, "new": None}


def test_migrate_seeds_the_history_tables_with_what_an_older_database_kept(tmp_path: Path):
    path = tmp_path / "old.sqlite"
    migrate(path)
    conn = connect(path)
    conn.executescript(
        "DROP TABLE listing_versions; DROP TABLE subscription_revisions; DROP TABLE draft_turns;"
        "INSERT INTO subscriptions (id, user_id, author, query, revision) VALUES (1, 5, 'a', 'q2', 2);"
        # decided with matches; decided without matches; a newer version not decided yet
        "INSERT INTO listings (chat_id, album, ref, rev, text, media, version, decided_version) VALUES "
        "(1, 0, 5, 1, 'decided', '[]', 3, 3), (1, 0, 6, 1, 'no subs', '[]', 1, 1), (1, 0, 7, 1, 'new', '[]', 2, 1);"
        "INSERT INTO matches (chat_id, album, ref, version, subscription_id, author_p, choice, confidence, round, "
        "matched) VALUES (1, 0, 5, 3, 1, 0.9, 'fits', 0.9, 1, 1), (1, 0, 7, 1, 1, 0.9, 'fits', 0.9, 1, 1);"
    )
    conn.close()

    migrate(path)
    migrate(path)  # idempotent

    conn = connect(path)
    versions = conn.execute("SELECT ref, version, text FROM listing_versions").fetchall()
    revisions = conn.execute("SELECT subscription_id, revision, query FROM subscription_revisions").fetchall()
    conn.close()
    assert [tuple(r) for r in versions] == [(5, 3, "decided")]
    assert [tuple(r) for r in revisions] == [(1, 2, "q2")]


def test_migrate_moves_old_subscription_chat_ids_into_chats(tmp_path: Path):
    path = tmp_path / "old.sqlite"
    old = connect(path)
    old.executescript(
        "CREATE TABLE subscriptions (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, author TEXT NOT NULL, "
        "author_not TEXT, query TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, "
        "created_at TEXT NOT NULL DEFAULT (datetime('now')));"
        "CREATE TABLE subscription_chats (subscription_id INTEGER NOT NULL REFERENCES subscriptions (id) "
        "ON DELETE CASCADE, chat_id INTEGER NOT NULL, PRIMARY KEY (subscription_id, chat_id));"
        "CREATE INDEX subscription_chats_by_chat ON subscription_chats (chat_id);"
        "INSERT INTO subscriptions (id, user_id, author, query) VALUES (1, 5, 'a', 'q'), (2, 6, 'a', 'q');"
        "INSERT INTO subscription_chats VALUES (1, -100), (1, -200), (2, -100);"
    )
    old.close()

    migrate(path)
    migrate(path)  # idempotent

    conn = connect(path)
    links = conn.execute(
        "SELECT sc.subscription_id, c.kind, c.value, c.chat_id, c.status, s.revision FROM subscription_chats sc "
        "JOIN chats c ON c.id = sc.chat JOIN subscriptions s ON s.id = sc.subscription_id "
        "ORDER BY sc.subscription_id, c.chat_id"
    ).fetchall()
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    conn.close()
    assert [tuple(r) for r in links] == [
        (1, "id", "-200", -200, "pending", 1),
        (1, "id", "-100", -100, "pending", 1),
        (2, "id", "-100", -100, "pending", 1),
    ]
    assert "subscription_chats_old" not in tables


def test_migrate_rebuilds_chats_for_folder_rows(tmp_path: Path):
    path = tmp_path / "old.sqlite"
    old = connect(path)
    old.executescript(
        "CREATE TABLE subscriptions (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, author TEXT NOT NULL, "
        "author_not TEXT, query TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, "
        "created_at TEXT NOT NULL DEFAULT (datetime('now')));"
        "CREATE TABLE chats ("
        " id INTEGER PRIMARY KEY,"
        " kind TEXT NOT NULL CHECK (kind IN ('username', 'invite', 'id')),"
        " value TEXT NOT NULL, chat_id INTEGER, title TEXT,"
        " status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'joined', 'requested', 'failed')),"
        " updated_at TEXT NOT NULL DEFAULT (datetime('now')), UNIQUE (kind, value));"
        "CREATE INDEX chats_by_chat_id ON chats (chat_id);"
        "CREATE TABLE subscription_chats (subscription_id INTEGER NOT NULL REFERENCES subscriptions (id) "
        "ON DELETE CASCADE, chat INTEGER NOT NULL REFERENCES chats (id), PRIMARY KEY (subscription_id, chat));"
        "INSERT INTO subscriptions (id, user_id, author, query) VALUES (1, 5, 'a', 'q');"
        "INSERT INTO chats (id, kind, value, chat_id, title, status) "
        "VALUES (7, 'username', 'flats', -100, 'Flats', 'joined');"
        "INSERT INTO subscription_chats VALUES (1, 7);"
    )
    old.close()

    migrate(path)
    migrate(path)  # idempotent

    conn = connect(path)
    row = conn.execute("SELECT id, kind, value, chat_id, title, status, parent_id FROM chats WHERE id = 7").fetchone()
    conn.execute("INSERT INTO chats (kind, value, status) VALUES ('list', 'Flats_2026', 'expanded')")
    parent_id = conn.execute("SELECT id FROM chats WHERE kind = 'list'").fetchone()["id"]
    conn.execute(
        "INSERT INTO chats (kind, value, status, parent_id) VALUES ('username', 'child', 'joined_scraper', ?)",
        (parent_id,),
    )
    links = conn.execute("SELECT subscription_id, chat FROM subscription_chats").fetchall()
    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.close()
    assert tuple(row) == (7, "username", "flats", -100, "Flats", "joined_scraper", None)
    assert [tuple(r) for r in links] == [(1, 7)]
    assert violations == []


def test_migrate_splits_joined_by_who_reads_the_chat_and_keeps_every_column(tmp_path: Path):
    """A database as prod has it before the bot read chats: `joined` meant the scraper account."""
    path = tmp_path / "prod.sqlite"
    old = connect(path)
    old.executescript(
        "CREATE TABLE subscriptions (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, author TEXT NOT NULL, "
        "author_not TEXT, query TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, "
        "created_at TEXT NOT NULL DEFAULT (datetime('now')));"
        "CREATE TABLE chats ("
        " id INTEGER PRIMARY KEY,"
        " kind TEXT NOT NULL CHECK (kind IN ('username', 'invite', 'id', 'list')),"
        " value TEXT NOT NULL, chat_id INTEGER, title TEXT, username TEXT, photo TEXT, details_at TEXT,"
        " parent_id INTEGER REFERENCES chats (id),"
        " status TEXT NOT NULL DEFAULT 'pending'"
        "  CHECK (status IN ('pending', 'joined', 'requested', 'failed', 'expanded')),"
        " updated_at TEXT NOT NULL DEFAULT (datetime('now')), UNIQUE (kind, value));"
        "CREATE TABLE subscription_chats (subscription_id INTEGER NOT NULL REFERENCES subscriptions (id) "
        "ON DELETE CASCADE, chat INTEGER NOT NULL REFERENCES chats (id), PRIMARY KEY (subscription_id, chat));"
        "CREATE TABLE invite_asks (subscription_id INTEGER NOT NULL REFERENCES subscriptions (id) ON DELETE CASCADE, "
        "chat INTEGER NOT NULL REFERENCES chats (id), message_id INTEGER, at TEXT, PRIMARY KEY (subscription_id, chat));"
        "INSERT INTO subscriptions (id, user_id, author, query) VALUES (1, 5, 'a', 'q');"
        "INSERT INTO chats (id, kind, value, chat_id, title, username, photo, details_at, status) VALUES "
        " (7, 'username', 'flats', -100, 'Flats', 'Flats', '77.jpg', '2026-12-01 10:00:00', 'joined'),"
        " (8, 'id', '-1001641822863', -1001641822863, NULL, NULL, NULL, NULL, 'failed');"
        "INSERT INTO subscription_chats VALUES (1, 7), (1, 8);"
        "INSERT INTO invite_asks VALUES (1, 8, 40, '2026-12-06 22:40:00');"
    )
    old.close()

    migrate(path)
    migrate(path)  # idempotent

    conn = connect(path)
    rows = [
        tuple(row)
        for row in conn.execute(
            "SELECT id, status, title, username, photo, details_at, bot_added_by FROM chats ORDER BY id"
        )
    ]
    links = [tuple(row) for row in conn.execute("SELECT subscription_id, chat FROM subscription_chats ORDER BY chat")]
    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.close()
    assert rows == [
        (7, "joined_scraper", "Flats", "Flats", "77.jpg", "2026-12-01 10:00:00", None),
        (8, "failed", None, None, None, None, None),
    ]
    assert links == [(1, 7), (1, 8)]
    assert "invite_asks" not in tables and "bot_asks" in tables
    assert violations == []


def test_migrate_keeps_a_chat_the_bot_read_as_the_bots(tmp_path: Path):
    """A database from a build where `joined` with bot_added_by set meant the bot read the chat."""
    path = tmp_path / "branch.sqlite"
    old = connect(path)
    old.executescript(
        "CREATE TABLE chats ("
        " id INTEGER PRIMARY KEY,"
        " kind TEXT NOT NULL CHECK (kind IN ('username', 'invite', 'id', 'list')),"
        " value TEXT NOT NULL, chat_id INTEGER, title TEXT, username TEXT, photo TEXT, details_at TEXT,"
        " parent_id INTEGER REFERENCES chats (id), bot_added_by INTEGER,"
        " status TEXT NOT NULL DEFAULT 'pending'"
        "  CHECK (status IN ('pending', 'joined', 'requested', 'failed', 'expanded')),"
        " updated_at TEXT NOT NULL DEFAULT (datetime('now')), UNIQUE (kind, value));"
        "INSERT INTO chats (id, kind, value, chat_id, bot_added_by, status) VALUES "
        " (1, 'id', '-1000000000999', -1000000000999, 42, 'joined'),"
        " (2, 'username', 'flats', -100, NULL, 'joined');"
    )
    old.close()

    migrate(path)

    conn = connect(path)
    rows = [tuple(row) for row in conn.execute("SELECT id, status, bot_added_by FROM chats ORDER BY id")]
    conn.close()
    assert rows == [(1, "joined_bot", 42), (2, "joined_scraper", None)]
