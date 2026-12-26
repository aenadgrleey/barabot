import sqlite3

import pytest

from barabot.__main__ import main
from barabot.core.chats import ChatId, ChatList, ChatStatus, Invite, Username, parse_chat, ref_from_row, ref_to_row
from barabot.core.db import connect, migrate
from barabot.domains.bot import subscriptions


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


def test_add_list_deactivate(db):
    sub_id = subscriptions.save(
        db, user_id=5, author=" сдаёт жильё ", author_not="", query="квартира с балконом", chats=[-100, -200, -100]
    ).id
    [row] = subscriptions.list_all(db)
    assert (row.id, row.user_id, row.author, row.author_not, row.active) == (sub_id, 5, "сдаёт жильё", None, True)
    assert [(c.ref, c.chat_id, c.status) for c in row.chats] == [
        (ChatId(-100), -100, ChatStatus.PENDING),
        (ChatId(-200), -200, ChatStatus.PENDING),
    ]
    assert subscriptions.deactivate(db, sub_id)
    assert not subscriptions.deactivate(db, sub_id)
    assert not subscriptions.list_all(db)[0].active


@pytest.mark.parametrize(
    "kwargs",
    [
        {"author": "", "query": "q", "chats": [1]},
        {"author": "a", "query": " ", "chats": [1]},
        {"author": "a", "query": "q", "chats": []},
        {"author": "a", "query": "q", "chats": ["not a chat!"]},
        {"author": "a", "query": "q", "chats": [42]},
        {"author": "a", "query": "q"},
        {"query": "q", "chats": [1]},
    ],
)
def test_add_rejects_incomplete_subscriptions(db, kwargs):
    with pytest.raises(ValueError):
        subscriptions.save(db, user_id=1, **kwargs)


@pytest.mark.parametrize(
    ("raw", "ref"),
    [
        ("@NSbaraholka", Username("nsbaraholka")),
        ("nsbaraholka", Username("nsbaraholka")),
        ("https://t.me/NSbaraholka", Username("nsbaraholka")),
        ("t.me/nsbaraholka/12345", Username("nsbaraholka")),
        ("https://t.me/s/nsbaraholka", Username("nsbaraholka")),
        ("https://t.me/+AbC-12_x", Invite("AbC-12_x")),
        ("https://t.me/joinchat/AbC12", Invite("AbC12")),
        ("https://t.me/nsbaraholka/77/12345?single", Username("nsbaraholka")),
        ("https://t.me/c/1234567890/42", ChatId(-1001234567890)),
        ("t.me/c/1234567890/5/42#x", ChatId(-1001234567890)),
        ("tg://resolve?domain=NSbaraholka&post=5", Username("nsbaraholka")),
        ("https://t.me/addlist/AbC-12_x", ChatList("AbC-12_x")),
        ("t.me/addlist/Flats_2026?ref=x#top", ChatList("Flats_2026")),
        ("telegram.me/addlist/Flats", ChatList("Flats")),
        ("tg://addlist?slug=AbC-12_x&ref=x", ChatList("AbC-12_x")),
        (" -1001234567890 ", ChatId(-1001234567890)),
        (-1001234567890, ChatId(-1001234567890)),
    ],
)
def test_parse_chat(raw, ref):
    assert parse_chat(raw) == ref


@pytest.mark.parametrize("raw", ["t.me/addlist/", "t.me/addlist/bad.slug", "tg://addlist?slug="])
def test_parse_chat_rejects_a_malformed_folder_slug(raw):
    with pytest.raises(ValueError):
        parse_chat(raw)


@pytest.mark.parametrize(
    "ref", [Username("chat_one"), Invite("AbC-12_x"), ChatId(-1001234567890), ChatList("AbC-12_x")]
)
def test_chat_ref_round_trips_through_its_row(ref):
    assert ref_from_row(*ref_to_row(ref)) == ref


def test_chats_reject_a_kind_or_status_outside_the_schema(db):
    conn = connect(db)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO chats (kind, value) VALUES ('link', 'x')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO chats (kind, value, status) VALUES ('username', 'x', 'done')")
    conn.close()


def test_every_text_revision_is_kept(db):
    sub = subscriptions.save(db, user_id=5, author="сдаёт жильё", query="квартира", chats=[-100])
    assert sub is not None
    sub_id = sub.id
    subscriptions.save(db, user_id=5, subscription_id=sub_id, chats=[-200])  # chats alone: same revision
    subscriptions.save(db, user_id=5, subscription_id=sub_id, query="квартира с балконом", author_not="ищет жильё")
    conn = connect(db)
    try:
        rows = conn.execute(
            "SELECT revision, author, author_not, query FROM subscription_revisions WHERE subscription_id = ? "
            "ORDER BY revision",
            (sub_id,),
        ).fetchall()
    finally:
        conn.close()
    assert [tuple(r) for r in rows] == [
        (1, "сдаёт жильё", None, "квартира"),
        (2, "сдаёт жильё", "ищет жильё", "квартира с балконом"),
    ]


def test_one_chat_named_twice_is_linked_once(db):
    sub_id = subscriptions.save(db, user_id=1, author="a", query="q", chats=["@Chat_one", "https://t.me/chat_one"]).id
    other = subscriptions.save(db, user_id=2, author="a", query="q", chats=["chat_one"]).id
    [row] = subscriptions.list_all(db, user_id=1)
    assert [c.ref for c in row.chats] == [Username("chat_one")]
    conn = connect(db)
    assert conn.execute("SELECT count(*) FROM chats").fetchone()[0] == 1
    conn.close()
    assert sub_id != other


def test_cli_round_trip(tmp_path, monkeypatch, capsys):
    # Patch by path: other tests re-import barabot.core.config, and the CLI
    # imports DATA_DIR from whatever module object is current.
    monkeypatch.setattr("barabot.core.config.DATA_DIR", tmp_path)
    assert (
        main(
            [
                "subscription",
                "add",
                "--user",
                "5",
                "--chat",
                "-100",
                "--chat",
                "@prague_flats",
                "--author",
                "ищет жильё, чтобы снять",
                "--author-not",
                "сдаёт или продаёт жильё",
                "--query",
                "квартира 2+kk в Праге",
            ]
        )
        == 0
    )
    assert main(["subscription", "list"]) == 0
    out = capsys.readouterr().out
    assert "subscription 1 created" in out
    assert "chats=-100(pending),@prague_flats(pending)" in out
    assert "not: сдаёт или продаёт жильё" in out and "query: квартира 2+kk в Праге" in out
    assert main(["subscription", "remove", "1"]) == 0
    assert main(["subscription", "remove", "1"]) == 1
    assert (tmp_path / "barabot.sqlite").exists()


def test_redecide_marks_listings_undecided(tmp_path, monkeypatch, capsys):

    monkeypatch.setattr("barabot.core.config.DATA_DIR", tmp_path)
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    conn = connect(path)
    conn.execute(
        "INSERT INTO listings (chat_id, album, ref, rev, version, decided_version) VALUES (-1, 0, 1, 1, 1, 1), (-1, 0, 2, 1, 0, 0)"
    )
    conn.close()
    assert main(["processor", "redecide"]) == 0
    assert "1 listing(s) marked undecided" in capsys.readouterr().out
    conn = connect(path)
    assert conn.execute("SELECT max(decided_version) FROM listings").fetchone()[0] == 0
    conn.close()


def test_mcp_gives_the_connector():
    from types import SimpleNamespace

    from barabot.core.config import WebConfig
    from barabot.domains.bot.service import mcp_text
    from barabot.domains.bot.texts import EN

    cfg = SimpleNamespace(web=WebConfig("https://barabot.example", 8765))
    text = mcp_text(cfg, EN)  # pyright: ignore[reportArgumentType]
    assert "<code>https://barabot.example/mcp</code>" in text
    assert "Settings &gt; Connectors" in text


def test_start_points_the_menu_button_at_the_mini_app(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from telethon.tl.functions.bots import SetBotCommandsRequest, SetBotMenuButtonRequest

    from barabot.core.config import WebConfig
    from barabot.domains.bot.service import BotService

    token = tmp_path / "bot.token"
    token.write_text("1:abc")
    requests = []

    class Client:
        async def start(self, bot_token):
            assert bot_token == "1:abc"

        def add_event_handler(self, handler, event):
            pass

        async def __call__(self, request):
            requests.append(request)

        async def get_me(self):
            return SimpleNamespace(username="barabot_test_bot")

    cfg = SimpleNamespace(
        bot_token_path=token, db_path=tmp_path / "barabot.sqlite", web=WebConfig("https://barabot.example", 8765)
    )
    service = BotService(cfg, SimpleNamespace(client=Client()), "https://barabot.example/app/", drafter=None)  # pyright: ignore[reportArgumentType]
    asyncio.run(service.start())
    menu, commands, russian = requests
    assert isinstance(menu, SetBotMenuButtonRequest)
    assert menu.button.url == "https://barabot.example/app/"
    assert isinstance(commands, SetBotCommandsRequest) and commands.lang_code == ""
    assert [c.command for c in commands.commands] == ["addsub", "removesub", "mcp", "lang"]
    assert isinstance(russian, SetBotCommandsRequest) and russian.lang_code == "ru"
    assert russian.commands[0].description == "Описать, что искать"


def _read_folder(db, slug, *children, title="Folder"):
    """What the joiner does with a folder link: mark it expanded and link its chats to every subscription naming it."""
    conn = connect(db)
    folder = conn.execute("SELECT id FROM chats WHERE kind = 'list' AND value = ?", (slug,)).fetchone()[0]
    conn.execute("UPDATE chats SET status = 'expanded', title = ? WHERE id = ?", (title, folder))
    for child in children:
        conn.execute(
            "INSERT OR IGNORE INTO chats (kind, value, parent_id, status) VALUES ('username', ?, ?, 'joined_scraper')",
            (child, folder),
        )
        conn.execute(
            "UPDATE chats SET parent_id = COALESCE(parent_id, ?) WHERE kind = 'username' AND value = ?", (folder, child)
        )
        conn.execute(
            "INSERT OR IGNORE INTO subscription_chats (subscription_id, chat) SELECT sc.subscription_id, c.id "
            "FROM subscription_chats sc, chats c WHERE sc.chat = ? AND c.kind = 'username' AND c.value = ?",
            (folder, child),
        )
    conn.commit()
    conn.close()


def test_a_folder_that_was_already_read_brings_its_chats_to_new_and_changed_chat_lists(db):
    first = subscriptions.save(db, user_id=1, author="a", query="q", chats=["t.me/addlist/f1", "@own_chat"]).id
    _read_folder(db, "f1", "from_folder", "own_chat")
    second = subscriptions.save(db, user_id=2, author="a", query="q", chats=["t.me/addlist/f1"]).id
    [row] = subscriptions.list_all(db, user_id=2)
    assert {str(c.ref) for c in row.chats} == {"https://t.me/addlist/f1", "@from_folder", "@own_chat"}

    # Changing the chats relinks them; the folder's chats stay.
    row = subscriptions.save(db, subscription_id=first, user_id=1, chats=["t.me/addlist/f1", "@own_chat", "@new_chat"])
    assert row is not None
    assert {str(c.ref) for c in row.chats} == {
        "https://t.me/addlist/f1",
        "@from_folder",
        "@own_chat",
        "@new_chat",
    }
    # @own_chat is in the folder too, so the folder is what keeps it.
    assert [str(ref) for ref in subscriptions.named_chats(row)] == ["https://t.me/addlist/f1", "@new_chat"]
    row = subscriptions.save(db, subscription_id=first, user_id=1, chats=["@new_chat"])
    assert row is not None
    assert [str(c.ref) for c in row.chats] == ["@new_chat"]
    assert second != first


def test_a_chat_from_a_folder_this_subscription_does_not_name_is_named(db):
    subscriptions.save(db, user_id=1, author="a", query="q", chats=["t.me/addlist/f1"])
    _read_folder(db, "f1", "shared_chat")
    sub = subscriptions.save(db, user_id=2, author="a", query="q", chats=["@shared_chat"]).id
    row = subscriptions.get(db, sub, user_id=2)
    assert row is not None
    assert [str(ref) for ref in subscriptions.named_chats(row)] == ["@shared_chat"]


def test_terms_are_cleaned_stored_and_change_the_revision(db):
    sub = subscriptions.save(
        db,
        user_id=5,
        author="продаёт угломер",
        query="угломер",
        chats=[-100],
        terms=[" SKATA ", "skata", "", "аксикуб"],
    )
    assert sub is not None and sub.terms == ("SKATA", "аксикуб") and sub.revision == 1
    same = subscriptions.save(db, user_id=5, subscription_id=sub.id, chats=[-200])
    assert same is not None and same.terms == ("SKATA", "аксикуб") and same.revision == 1
    changed = subscriptions.save(db, user_id=5, subscription_id=sub.id, terms=["Neoteck"])
    assert changed is not None and changed.terms == ("Neoteck",) and changed.revision == 2
    cleared = subscriptions.save(db, user_id=5, subscription_id=sub.id, terms=[])
    assert cleared is not None and cleared.terms == () and cleared.revision == 3
    conn = connect(db)
    try:
        kept = [r[0] for r in conn.execute("SELECT terms FROM subscription_revisions ORDER BY revision")]
    finally:
        conn.close()
    assert kept == ['["SKATA", "аксикуб"]', '["Neoteck"]', "[]"]


@pytest.mark.parametrize(
    "terms", [[f"t{i}" for i in range(subscriptions.MAX_TERMS + 1)], ["x" * (subscriptions.MAX_TERM + 1)]]
)
def test_too_many_or_too_long_terms_are_refused(db, terms):
    with pytest.raises(ValueError, match="term"):
        subscriptions.save(db, user_id=5, author="a", query="q", chats=[-100], terms=terms)


def test_cli_sets_and_lists_terms(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("barabot.core.config.DATA_DIR", tmp_path)
    args = ["subscription", "add", "--user", "5", "--chat", "-100", "--author", "продаёт угломер", "--query", "угломер"]
    assert main([*args, "--term", "SKATA"]) == 0
    assert main(["subscription", "terms", "1", "угломер", "аксикуб"]) == 0
    assert main(["subscription", "list"]) == 0
    out = capsys.readouterr().out
    assert "subscription 1 revision 2, terms: угломер, аксикуб" in out
    assert "terms: угломер, аксикуб" in out.split("query: угломер")[1]
    assert main(["subscription", "terms", "1"]) == 0
    assert "terms: none" in capsys.readouterr().out
    assert main(["subscription", "terms", "9", "x"]) == 1
