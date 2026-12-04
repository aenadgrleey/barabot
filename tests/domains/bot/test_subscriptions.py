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
    sub_id = subscriptions.add(
        db, user_id=5, author=" сдаёт жильё ", author_not="", query="квартира с балконом", chats=[-100, -200, -100]
    )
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
    ],
)
def test_add_rejects_incomplete_subscriptions(db, kwargs):
    with pytest.raises(ValueError):
        subscriptions.add(db, user_id=1, **kwargs)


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
    sub_id = subscriptions.add(db, user_id=5, author="сдаёт жильё", query="квартира", chats=[-100])
    subscriptions.update(db, sub_id, user_id=5, chats=[-200])  # chats alone: same revision
    subscriptions.update(db, sub_id, user_id=5, query="квартира с балконом", author_not="ищет жильё")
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
    sub_id = subscriptions.add(db, user_id=1, author="a", query="q", chats=["@Chat_one", "https://t.me/chat_one"])
    other = subscriptions.add(db, user_id=2, author="a", query="q", chats=["chat_one"])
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
    assert [c.command for c in commands.commands] == ["addsub", "mcp", "lang"]
    assert isinstance(russian, SetBotCommandsRequest) and russian.lang_code == "ru"
    assert russian.commands[0].description == "Добавить подписку"
