"""The Mini App: initData checks, the subscriptions API, and its place next to the MCP connector."""

import json
import time
from urllib.parse import urlencode

import pytest
from starlette.testclient import TestClient

from barabot.api import BarabotApi
from barabot.core.db import connect, migrate
from barabot.core.web import compose
from barabot.domains.bot import language, reach, subscriptions
from barabot.domains.mcp import server as mcp
from barabot.domains.mcp.telegram_login import TelegramLogin
from barabot.domains.miniapp import init_data
from barabot.domains.miniapp.routes import PATH, build_app, page_url
from tests.core.test_events import events_of
from tests.domains.bot.test_preview import FakePreviews

PUBLIC = "https://barabot.example"
TOKEN = "777000:bot-secret"
USER_ID = 4242


def make_init_data(user_id=USER_ID, *, token=TOKEN, auth_date=None, language_code=None, **extra):
    user = {"id": user_id, "first_name": "Nash"}
    if language_code:
        user["language_code"] = language_code
    fields = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "query_id": "AAH",
        "user": json.dumps(user),
        **extra,
    }
    return urlencode({**fields, "hash": init_data.sign(fields, token)})


def test_valid_init_data_gives_the_user():
    assert init_data.verify(make_init_data(), TOKEN) == init_data.WebAppUser(USER_ID, None)
    assert init_data.verify(make_init_data(language_code="ru"), TOKEN).language_code == "ru"


@pytest.mark.parametrize(
    "raw",
    [
        make_init_data(token="777000:other-bot"),
        make_init_data(auth_date=int(time.time()) - init_data.MAX_AGE_SECONDS - 60),
        make_init_data().replace("Nash", "Eve"),
        "user=%7B%22id%22%3A1%7D&auth_date=1",
        "",
    ],
    ids=["other-bot", "expired", "tampered", "unsigned", "empty"],
)
def test_bad_init_data_is_refused(raw):
    with pytest.raises(init_data.InvalidInitData):
        init_data.verify(raw, TOKEN)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


class BotLanguage:
    """The bot's side of the language menu, without Telegram: it records whose menu it redid."""

    def __init__(self, db):
        self.db = db
        self.menus = []

    async def follow_telegram(self, user_id, lang_code):
        lang, changed = language.seen(self.db, user_id, lang_code)
        if changed:
            self.menus.append((user_id, lang))
        return lang

    async def choose_language(self, user_id, lang):
        language.choose(self.db, user_id, lang)
        self.menus.append((user_id, lang))


@pytest.fixture
def bot_language(db):
    return BotLanguage(db)


@pytest.fixture
def client(db, bot_language):
    async def bot_link() -> str:
        return "https://t.me/barabot_test_bot"

    app = build_app(BarabotApi(db, surface="miniapp"), db, db.parent / "photos", TOKEN, bot_link, bot_language)
    with TestClient(app, base_url=PUBLIC) as test_client:
        yield test_client


def test_page_is_served_without_auth(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "telegram-web-app.js" in response.text
    assert "Add subscription" in response.text
    assert "?start=editsub-" in response.text  # the pencil opens /editsub in the bot


def test_lists_only_the_users_own_subscriptions(client, db):
    subscriptions.save(db, user_id=USER_ID, author="сдаёт квартиру", query="2 комнаты", chats=["@flats"])
    subscriptions.save(db, user_id=999, author="продаёт", query="велосипед", chats=["@bikes"])

    response = client.get("/api/subscriptions", headers={"Authorization": "tma " + make_init_data()})

    assert response.status_code == 200
    body = response.json()
    assert [s["query"] for s in body["subscriptions"]] == ["2 комнаты"]
    assert body["subscriptions"][0]["chats"] == [
        {"chat": "@flats", "title": None, "username": None, "photo": None, "status": "pending", "folder": None}
    ]
    assert body["notifications_blocked"] is False
    assert body["bot_link"] == "https://t.me/barabot_test_bot"
    assert body["language"] == "en"


def test_the_page_follows_the_telegram_app_until_the_user_picks_a_language(client, db, bot_language):
    russian_app = {"Authorization": "tma " + make_init_data(language_code="ru")}
    english_app = {"Authorization": "tma " + make_init_data(language_code="en")}
    assert client.get("/api/subscriptions", headers=russian_app).json()["language"] == "ru"
    assert bot_language.menus == [(USER_ID, "ru")]

    response = client.post("/api/language", headers=russian_app, json={"language": "en"})
    assert response.status_code == 200 and response.json() == {"language": "en"}
    assert [(e["surface"], e["name"], e["props"]) for e in events_of(db, USER_ID)] == [
        ("miniapp", "miniapp.opened", {}),
        ("miniapp", "language.chosen", {"lang": "en"}),
    ]
    assert language.get(db, USER_ID) == "en"
    assert bot_language.menus[-1] == (USER_ID, "en")
    assert client.get("/api/subscriptions", headers=russian_app).json()["language"] == "en"

    client.post("/api/language", headers=english_app, json={"language": "ru"})
    assert client.get("/api/subscriptions", headers=english_app).json()["language"] == "ru"


@pytest.mark.parametrize("body", [{"language": "de"}, {}, ["ru"], "ru"], ids=["unknown", "missing", "list", "string"])
def test_a_bad_language_is_refused(client, db, body):
    response = client.post("/api/language", headers={"Authorization": "tma " + make_init_data()}, json=body)
    assert response.status_code == 400
    assert language.get(db, USER_ID) == "en"


def test_the_language_needs_valid_init_data(client):
    assert client.post("/api/language", json={"language": "ru"}).status_code == 401


def test_removes_only_the_users_own_subscription(client, db):
    mine = subscriptions.save(db, user_id=USER_ID, author="a", query="mine", chats=["@flats"]).id
    theirs = subscriptions.save(db, user_id=999, author="b", query="theirs", chats=["@bikes"]).id
    auth = {"Authorization": "tma " + make_init_data()}

    assert client.delete(f"/api/subscriptions/{mine}").status_code == 401
    assert client.delete(f"/api/subscriptions/{theirs}", headers=auth).status_code == 404
    assert client.delete(f"/api/subscriptions/{mine}", headers=auth).status_code == 204
    assert client.delete(f"/api/subscriptions/{mine}", headers=auth).status_code == 404

    assert client.get("/api/subscriptions", headers=auth).json()["subscriptions"] == []
    assert [row.query for row in subscriptions.list_all(db, user_id=999, active_only=True)] == ["theirs"]


def test_removes_one_chat_from_the_users_own_subscription(client, db):
    mine = subscriptions.save(db, user_id=USER_ID, author="a", query="mine", chats=["@flats", "@rooms"]).id
    theirs = subscriptions.save(db, user_id=999, author="b", query="theirs", chats=["@flats", "@bikes"]).id
    auth = {"Authorization": "tma " + make_init_data()}
    path = f"/api/subscriptions/{mine}/chats"

    assert client.delete(path, params={"chat": "@flats"}).status_code == 401
    assert (
        client.delete(f"/api/subscriptions/{theirs}/chats", params={"chat": "@flats"}, headers=auth).status_code == 404
    )
    assert client.delete(path, params={"chat": "not a chat!"}, headers=auth).status_code == 400

    response = client.delete(path, params={"chat": "https://t.me/Flats"}, headers=auth)
    assert response.status_code == 200
    assert [chat["chat"] for chat in response.json()["subscription"]["chats"]] == ["@rooms"]
    # Already gone is what the user asked for.
    again = client.delete(path, params={"chat": "@flats"}, headers=auth)
    assert again.status_code == 200 and again.json()["subscription"]["id"] == mine
    # The last chat cannot go on its own; the page offers to remove the subscription instead.
    last = client.delete(path, params={"chat": "@rooms"}, headers=auth)
    assert last.status_code == 400 and "remove the subscription" in last.json()["error"]

    [row] = subscriptions.list_all(db, user_id=USER_ID, active_only=True)
    assert [str(chat.ref) for chat in row.chats] == ["@rooms"] and row.revision == 1
    [other] = subscriptions.list_all(db, user_id=999)
    assert [str(chat.ref) for chat in other.chats] == ["@flats", "@bikes"]


def test_a_removed_subscription_no_longer_opens_its_chat_photos(client, db):
    sub = subscriptions.save(db, user_id=USER_ID, author="a", query="q", chats=["@flats"]).id
    _give_photo(db, "flats", "11.jpg")
    auth = {"Authorization": "tma " + make_init_data()}
    assert client.get("/api/photos/11.jpg", headers=auth).status_code == 200

    client.delete(f"/api/subscriptions/{sub}", headers=auth)

    assert client.get("/api/photos/11.jpg", headers=auth).status_code == 404


def _give_photo(db, value, name):
    (db.parent / "photos").mkdir(exist_ok=True)
    (db.parent / "photos" / name).write_bytes(b"jpeg")
    conn = connect(db)
    conn.execute("UPDATE chats SET username = 'Flats', photo = ? WHERE value = ?", (name, value))
    conn.commit()
    conn.close()


def test_chat_photos_are_served_only_to_users_who_watch_the_chat(client, db):
    subscriptions.save(db, user_id=USER_ID, author="a", query="q", chats=["@flats"])
    subscriptions.save(db, user_id=999, author="b", query="q", chats=["@bikes"])
    _give_photo(db, "flats", "11.jpg")
    _give_photo(db, "bikes", "22.jpg")
    auth = {"Authorization": "tma " + make_init_data()}

    chat = client.get("/api/subscriptions", headers=auth).json()["subscriptions"][0]["chats"][0]
    assert (chat["username"], chat["photo"]) == ("Flats", "api/photos/11.jpg")

    response = client.get("/api/photos/11.jpg", headers=auth)
    assert response.status_code == 200
    assert response.content == b"jpeg"
    assert response.headers["content-type"] == "image/jpeg"
    assert client.get("/api/photos/11.jpg").status_code == 401
    assert client.get("/api/photos/22.jpg", headers=auth).status_code == 404  # someone else's chat
    assert client.get("/api/photos/33.jpg", headers=auth).status_code == 404
    assert client.get("/api/photos/..%2Fbarabot.sqlite", headers=auth).status_code == 404


def test_reports_when_the_bot_cannot_write(client, db):
    reach.mark_unreachable(db, USER_ID, "UserIsBlockedError")
    response = client.get("/api/subscriptions", headers={"Authorization": "tma " + make_init_data()})
    assert response.json()["notifications_blocked"] is True


@pytest.mark.parametrize(
    "header",
    [None, "Bearer abc", "tma ", "tma " + make_init_data(token="777000:other-bot")],
    ids=["none", "bearer", "empty", "other-bot"],
)
def test_api_refuses_requests_without_valid_init_data(client, header):
    headers = {"Authorization": header} if header else {}
    response = client.get("/api/subscriptions", headers=headers)
    assert response.status_code == 401
    assert "error" in response.json()


def test_served_under_app_next_to_the_mcp_connector(db):
    class Bot:
        async def send(self, user_id: int, text: str) -> int:
            raise AssertionError("not sent here")

        async def edit(self, user_id: int, message_id: int, text: str) -> None:
            raise AssertionError("not sent here")

        async def link(self) -> str:
            return "https://t.me/barabot_test_bot"

    login = TelegramLogin("777000", "secret", PUBLIC + mcp.CALLBACK_PATH)
    app = compose(
        [
            (
                PATH,
                build_app(
                    BarabotApi(db, surface="miniapp"), db, db.parent / "photos", TOKEN, Bot().link, BotLanguage(db)
                ),
            ),
            ("", mcp.build_app(db, login, Bot(), FakePreviews(db), PUBLIC, port=8765)),
        ]
    )
    with TestClient(app, base_url=PUBLIC, follow_redirects=False) as client:
        assert page_url(PUBLIC) == PUBLIC + "/app/"
        assert client.get("/app").headers["location"] == "/app/"
        assert "Add subscription" in client.get("/app/").text
        # The page fetches "api/subscriptions" relative to /app/.
        response = client.get("/app/api/subscriptions", headers={"Authorization": "tma " + make_init_data()})
        assert response.json()["subscriptions"] == []
        assert client.get("/.well-known/oauth-authorization-server").json()["issuer"].startswith(PUBLIC)
        assert client.post("/mcp", json={}).status_code == 401
