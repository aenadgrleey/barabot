"""The MCP connector end to end: OAuth with a fake Telegram, then tools over /mcp."""

import asyncio
import base64
import gzip
import hashlib
import io
import json
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from starlette.testclient import TestClient

from barabot.core.db import migrate
from barabot.domains.bot import reach, subscriptions
from barabot.domains.bot.notifier import Undeliverable
from barabot.domains.mcp.server import CALLBACK_PATH, build_app, login_bot_mismatch
from barabot.domains.mcp.telegram_login import ISSUER, JWKS_URI, TelegramLogin, TelegramLoginError, TelegramUser
from tests.core.test_events import events_of
from tests.domains.bot.test_preview import FakePreviews

PUBLIC = "https://barabot.example"
BOT_ID = "777000"
CLIENT_REDIRECT = "http://localhost:6274/callback"
USER_ID = 4242
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def id_token(**claims):
    now = int(time.time())
    body = {"iss": ISSUER, "aud": BOT_ID, "sub": "9" * 19, "iat": now, "exp": now + 600, "id": USER_ID}
    return jwt.encode({**body, **claims}, KEY, algorithm="RS256", headers={"kid": "k1"})


class FakeTelegram:
    """Stands in for oauth.telegram.org: the token endpoint and its keys."""

    def __init__(self):
        self.token = id_token()
        self.requests = []
        self.gzip = False  # oauth.telegram.org gzips responses to some servers unasked

    def opener(self, request, timeout):
        self.requests.append(request)
        if request.full_url == JWKS_URI:
            jwk = {**RSAAlgorithm.to_jwk(KEY.public_key(), as_dict=True), "kid": "k1", "alg": "RS256", "use": "sig"}
            body = {"keys": [jwk]}
        else:
            body = {"access_token": "tg", "token_type": "Bearer", "id_token": self.token}
        raw = json.dumps(body).encode()
        return io.BytesIO(gzip.compress(raw) if self.gzip else raw)


@pytest.fixture
def telegram():
    return FakeTelegram()


@pytest.fixture
def login(telegram):
    return TelegramLogin(BOT_ID, "secret", PUBLIC + CALLBACK_PATH, opener=telegram.opener)


@pytest.fixture
def greeted():
    return []


@pytest.fixture
def unreachable():
    """Set to True to make the bot fail to write, as for a user who never allowed it."""
    return SimpleNamespace(on=False)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


@pytest.fixture
def previews(db):
    return FakePreviews(db)


@pytest.fixture
def client(db, login, greeted, unreachable, previews):
    class Bot:
        async def send(self, user_id: int, text: str) -> int:
            if unreachable.on:
                raise Undeliverable("PeerIdInvalidError")
            greeted.append(user_id)
            return 1

        async def link(self) -> str:
            return "https://t.me/barabot_test_bot"

        async def edit(self, user_id: int, message_id: int, text: str) -> None:
            raise AssertionError("the connector only sends")

    app = build_app(db, login, Bot(), previews, PUBLIC, port=8765)
    with TestClient(app, base_url=PUBLIC, follow_redirects=False) as test_client:
        yield test_client


def pkce():
    verifier = "v" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def query(url):
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def connect(client):
    """Register, log in through Telegram and get tokens, as Claude would."""
    reg = client.post("/register", json={"redirect_uris": [CLIENT_REDIRECT], "token_endpoint_auth_method": "none"})
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]
    verifier, challenge = pkce()

    auth = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CLIENT_REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "client-state",
        },
    )
    assert auth.status_code == 302, auth.text
    to_telegram = auth.headers["location"]
    assert to_telegram.startswith("https://oauth.telegram.org/auth?")
    tg = query(to_telegram)
    assert tg["client_id"] == BOT_ID
    assert tg["redirect_uri"] == PUBLIC + CALLBACK_PATH
    assert set(tg["scope"].split()) == {"openid", "profile", "telegram:bot_access"}

    back = client.get(CALLBACK_PATH, params={"code": "telegram-code", "state": tg["state"]})
    assert back.status_code == 302, back.text
    to_client = query(back.headers["location"])
    assert back.headers["location"].startswith(CLIENT_REDIRECT)
    assert to_client["state"] == "client-state"

    tokens = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": to_client["code"],
            "redirect_uri": CLIENT_REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert tokens.status_code == 200, tokens.text
    return client_id, tokens.json(), to_client["code"], verifier


def rpc(client, token, method, params=None, id_=1):
    response = client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
        },
        json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}},
    )
    return response


def call_tool(client, token, name, arguments):
    response = rpc(client, token, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200, response.text
    return response.json()["result"]


def test_mcp_requires_a_token_and_points_to_metadata(client):
    response = rpc(client, "nope", "tools/list")
    assert response.status_code == 401
    assert "oauth-protected-resource" in response.headers["www-authenticate"]
    meta = client.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"] == PUBLIC
    assert meta["registration_endpoint"] == PUBLIC + "/register"


def test_full_flow_logs_in_through_telegram_and_manages_own_subscriptions(client, db, telegram, greeted):
    _, tokens, _, _ = connect(client)
    assert greeted == [USER_ID]
    # Telegram got our PKCE verifier and the bot's credentials.
    sent = parse_qs(telegram.requests[0].data.decode())
    assert sent["code"] == ["telegram-code"] and "code_verifier" in sent
    assert telegram.requests[0].headers["Authorization"].startswith("Basic ")

    access = tokens["access_token"]
    names = {tool["name"] for tool in rpc(client, access, "tools/list").json()["result"]["tools"]}
    assert names == {
        "list_subscriptions",
        "list_recent_chats",
        "add_subscription",
        "update_subscription",
        "remove_subscription",
        "preview_subscription",
        "get_preview",
        "explain_post",
    }

    added = call_tool(
        client,
        access,
        "add_subscription",
        {"author": "сдаёт квартиру", "author_not": "ищет квартиру", "query": "2 комнаты", "chats": ["@prague_flats"]},
    )
    sub = added["structuredContent"]
    assert sub["chats"] == [
        {"chat": "@prague_flats", "title": None, "username": None, "status": "pending", "folder": None}
    ]

    updated = call_tool(client, access, "update_subscription", {"subscription_id": sub["id"], "author_not": ""})
    assert updated["structuredContent"]["author_not"] is None
    assert updated["structuredContent"]["query"] == "2 комнаты"

    listed = call_tool(client, access, "list_subscriptions", {})["structuredContent"]["subscriptions"]
    assert [s["id"] for s in listed] == [sub["id"]]

    # The subscription belongs to the Telegram user from the ID token.
    assert [row.user_id for row in subscriptions.list_all(db)] == [USER_ID]

    bad = call_tool(client, access, "add_subscription", {"author": "x", "query": "y", "chats": ["https://example.com"]})
    assert bad["isError"] is True
    assert "not a Telegram chat" in bad["content"][0]["text"]

    call_tool(client, access, "remove_subscription", {"subscription_id": sub["id"]})
    gone = call_tool(client, access, "remove_subscription", {"subscription_id": sub["id"]})
    assert gone["isError"] is True

    # Every call is an event; only the writes that went through add subscription.*.
    assert [(e["surface"], e["name"], e["props"].get("tool")) for e in events_of(db, USER_ID)] == [
        ("mcp", "mcp.connected", None),
        ("mcp", "mcp.tool", "add_subscription"),
        ("mcp", "subscription.created", None),
        ("mcp", "mcp.tool", "update_subscription"),
        ("mcp", "subscription.updated", None),
        ("mcp", "mcp.tool", "list_subscriptions"),
        ("mcp", "mcp.tool", "add_subscription"),
        ("mcp", "mcp.tool", "remove_subscription"),
        ("mcp", "subscription.removed", None),
        ("mcp", "mcp.tool", "remove_subscription"),
    ]


def test_code_is_single_use_and_refresh_rotates(client):
    client_id, tokens, code, verifier = connect(client)
    again = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CLIENT_REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert again.status_code == 400

    refresh = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id}
    fresh = client.post("/token", data=refresh)
    assert fresh.status_code == 200, fresh.text
    assert client.post("/token", data=refresh).status_code == 400
    # The old access token died with its grant; the new one works.
    assert rpc(client, tokens["access_token"], "tools/list").status_code == 401
    assert rpc(client, fresh.json()["access_token"], "tools/list").status_code == 200


def test_declined_or_failed_login_returns_an_error_to_the_client(client, telegram, greeted):
    reg = client.post("/register", json={"redirect_uris": [CLIENT_REDIRECT], "token_endpoint_auth_method": "none"})
    client_id = reg.json()["client_id"]
    _, challenge = pkce()
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CLIENT_REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "s",
    }
    state = query(client.get("/authorize", params=params).headers["location"])["state"]
    declined = client.get(CALLBACK_PATH, params={"error": "access_denied", "state": state})
    assert query(declined.headers["location"]) == {"error": "access_denied", "state": "s"}

    telegram.token = id_token(aud="someone-else")
    state = query(client.get("/authorize", params=params).headers["location"])["state"]
    failed = client.get(CALLBACK_PATH, params={"code": "c", "state": state})
    assert query(failed.headers["location"])["error"] == "access_denied"
    assert greeted == []

    # A state is used once.
    assert client.get(CALLBACK_PATH, params={"code": "c", "state": state}).status_code == 400


@pytest.mark.parametrize(
    ("claims", "nonce"),
    [({"aud": "other"}, "n"), ({"iss": "https://evil"}, "n"), ({"nonce": "x"}, "n"), ({"id": None}, "n")],
)
def test_id_token_checks(login, claims, nonce):
    with pytest.raises(TelegramLoginError):
        login.verify_id_token(id_token(**claims), nonce=nonce)


def test_id_token_gives_the_numeric_user_id_not_sub(login):
    user = login.verify_id_token(id_token(name="Nash", preferred_username="nash"), nonce="n")
    assert user == TelegramUser(id=USER_ID, name="Nash", username="nash")


def test_gzipped_telegram_responses_are_unpacked(login, telegram):
    telegram.gzip = True
    user = login.exchange_code("c", verifier="v", nonce="n")
    assert user.id == USER_ID
    assert [r.full_url for r in telegram.requests][-1] == JWKS_URI


def test_id_token_signed_by_another_key_is_rejected(login):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": BOT_ID, "iat": now, "exp": now + 600, "id": USER_ID}
    forged = jwt.encode(claims, other, algorithm="RS256", headers={"kid": "k1"})
    with pytest.raises(TelegramLoginError):
        login.verify_id_token(forged, nonce="n")


def test_expired_id_token_is_rejected(login):
    with pytest.raises(TelegramLoginError):
        login.verify_id_token(id_token(exp=int(time.time()) - 60), nonce="n")


def test_no_code_when_the_bot_cannot_write_to_the_user(client, unreachable, greeted):
    unreachable.on = True
    reg = client.post("/register", json={"redirect_uris": [CLIENT_REDIRECT], "token_endpoint_auth_method": "none"})
    _, challenge = pkce()
    params = {
        "response_type": "code",
        "client_id": reg.json()["client_id"],
        "redirect_uri": CLIENT_REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "s",
    }
    state = query(client.get("/authorize", params=params).headers["location"])["state"]
    page = client.get(CALLBACK_PATH, params={"code": "c", "state": state})
    assert page.status_code == 403
    assert "https://t.me/barabot_test_bot" in page.text
    assert "location" not in page.headers
    assert greeted == []


def test_login_must_belong_to_the_bot_itself(tmp_path):
    token = tmp_path / "bot.token"
    assert login_bot_mismatch(token, "123") is None  # missing token: setup reports it
    token.write_text("123:abc\n")
    assert login_bot_mismatch(token, "123") is None
    assert "TELEGRAM_LOGIN_CLIENT_ID is bot 456, but config/bot.token is bot 123" in (
        login_bot_mismatch(token, "456") or ""
    )


def test_tools_refuse_new_work_while_the_bot_cannot_write(client, db):
    _, tokens, _, _ = connect(client)
    access = tokens["access_token"]
    reach.mark_unreachable(db, USER_ID, "UserIsBlockedError")

    added = call_tool(client, access, "add_subscription", {"author": "a", "query": "q", "chats": ["@flats"]})
    assert added["isError"] is True
    assert "https://t.me/barabot_test_bot" in added["content"][0]["text"]
    listed = call_tool(client, access, "list_subscriptions", {})
    assert "notifications_blocked" in listed["structuredContent"]

    reach.mark_reachable(db, USER_ID)  # the user pressed Start
    assert (
        call_tool(client, access, "add_subscription", {"author": "a", "query": "q", "chats": ["@flats"]})["isError"]
        is False
    )


def test_every_tool_declares_whether_it_writes(client):
    _, tokens, _, _ = connect(client)
    tools = {
        t["name"]: t.get("annotations") or {}
        for t in rpc(client, tokens["access_token"], "tools/list").json()["result"]["tools"]
    }
    assert tools["list_subscriptions"]["readOnlyHint"] is True
    for name in ("add_subscription", "update_subscription"):
        assert tools[name]["readOnlyHint"] is False
        assert tools[name]["destructiveHint"] is False
    assert tools["remove_subscription"]["destructiveHint"] is True
    assert tools["get_preview"]["readOnlyHint"] is True
    # A preview never changes a subscription or notifies, so the bot's agent runs it without a Confirm.
    assert tools["preview_subscription"]["readOnlyHint"] is True
    assert tools["explain_post"]["readOnlyHint"] is True


def test_preview_tools_start_jobs_for_the_caller_and_show_only_their_own(client, db, previews):
    _, tokens, _, _ = connect(client)
    access = tokens["access_token"]
    mine = subscriptions.save(db, user_id=USER_ID, author="сдаёт", query="квартира", chats=["@flats"]).id
    theirs = subscriptions.save(db, user_id=7, author="сдаёт", query="квартира", chats=["@flats"]).id

    tried = call_tool(
        client,
        access,
        "preview_subscription",
        {"author": "сдаёт квартиру", "query": "квартира", "chats": ["@flats"], "hours": 12},
    )["structuredContent"]
    assert tried["status"] == "done" and tried["hours"] == 12
    assert [item["link"] for item in tried["result"]["matched"]] == ["https://t.me/flats/1"]
    assert tried["result"]["checked"] == 2
    saved = call_tool(client, access, "preview_subscription", {"subscription_id": mine})["structuredContent"]
    assert saved["query"] == "квартира" and saved["subscription_id"] == mine
    assert previews.started == [
        {"user": USER_ID, "surface": "mcp", "subscription_id": None, "chats": ["@flats"]},
        {"user": USER_ID, "surface": "mcp", "subscription_id": mine, "chats": []},
    ]

    refused = call_tool(client, access, "preview_subscription", {"subscription_id": theirs})
    assert refused["isError"] is True and f"no subscription {theirs}" in refused["content"][0]["text"]
    both = call_tool(client, access, "preview_subscription", {"subscription_id": mine, "query": "x"})
    assert both["isError"] is True

    assert call_tool(client, access, "get_preview", {"job_id": tried["job_id"]})["structuredContent"] == tried
    # Someone else's job looks the same as a missing one.
    asyncio.run(previews.start(7, "mcp", subscription_id=theirs))
    other = call_tool(client, access, "get_preview", {"job_id": "job3"})
    assert other["isError"] is True and "no preview job3" in other["content"][0]["text"]

    tools = [e["props"]["tool"] for e in events_of(db, USER_ID) if e["name"] == "mcp.tool"]
    assert tools[-6:] == [
        "preview_subscription",
        "preview_subscription",
        "preview_subscription",
        "preview_subscription",
        "get_preview",
        "get_preview",
    ]


def test_a_preview_still_waiting_returns_the_job_and_its_chats(client, db, previews):
    _, tokens, _, _ = connect(client)
    previews.waiting = True
    waiting = call_tool(
        client,
        tokens["access_token"],
        "preview_subscription",
        {"author": "сдаёт квартиру", "query": "квартира", "chats": ["@new_chat"]},
    )["structuredContent"]
    assert waiting["status"] == "waiting" and "result" not in waiting
    assert waiting["chats"][0]["history"] == "joining"
    assert "get_preview" in waiting["note"] and "joined" in waiting["chats"][0]["note"]


def test_the_instructions_carry_the_drafters_rules_and_examples():
    from barabot.domains.bot.drafter import DOMAIN_RULES, EXAMPLES
    from barabot.domains.mcp.server import INSTRUCTIONS, new_subscription_prompt

    for rule in DOMAIN_RULES:
        assert rule.strip() in INSTRUCTIONS
    assert '- "велосипед" → author "продаёт велосипед"' in INSTRUCTIONS
    # The drafter's JSON answers and its rule-breaking example are for the drafter only.
    assert '"kind"' not in INSTRUCTIONS and "любой человек" not in INSTRUCTIONS
    assert sum(example.for_agent for example in EXAMPLES) == INSTRUCTIONS.count('" → author "')
    prompt = new_subscription_prompt("ищу велосипед {not a placeholder}")
    assert prompt.startswith("Help me set up a Barabot subscription for this: ищу велосипед {not a placeholder}")
    assert "preview_subscription" in prompt and DOMAIN_RULES[0].strip() in prompt


def test_explain_post_reads_the_users_checks_on_a_post_link(client, db):
    from barabot.core.db import connect as db_connect
    from barabot.core.db import transaction

    _, tokens, _, _ = connect(client)
    access = tokens["access_token"]
    chat = -1001234567890
    mine = subscriptions.save(db, user_id=USER_ID, author="сдаёт квартиру", query="квартира", chats=["@flats"]).id
    low = subscriptions.save(db, user_id=USER_ID, author="сдаёт комнату", query="комната", chats=["@flats"]).id
    theirs = subscriptions.save(db, user_id=7, author="сдаёт", query="квартира", chats=["@flats"]).id
    conn = db_connect(db)
    try:
        with transaction(conn):
            conn.execute("UPDATE chats SET chat_id = ? WHERE value = 'flats'", (chat,))
            conn.execute(
                "INSERT INTO messages (chat_id, msg_id, date, text) VALUES (?, 10, '2026-12-10', 'x')", (chat,)
            )
            for sub, author_p, matched in ((mine, 0.82, 1), (low, 0.3, 0), (theirs, 0.9, 1)):
                conn.execute(
                    "INSERT INTO matches (chat_id, album, ref, version, subscription_id, author_p, choice, confidence, "
                    "round, matched, p_fits) VALUES (?, 0, 10, 1, ?, ?, 'fits', 0.9, 1, ?, 0.91)",
                    (chat, sub, author_p, matched),
                )
    finally:
        conn.close()

    found = call_tool(client, access, "explain_post", {"link": "https://t.me/Flats/10?single"})["structuredContent"]

    assert found["link"] == "https://t.me/flats/10"
    assert [(c["subscription_id"], c["matched"], c["reason"]) for c in found["checks"]] == [
        (mine, True, "matched"),
        (low, False, "author_low"),
    ]
    assert found["checks"][0]["author_min"] == 0.6 and found["checks"][0]["fits_min"] == 0.65
    by_id = call_tool(client, access, "explain_post", {"link": "t.me/c/1234567890/10"})["structuredContent"]
    assert [c["subscription_id"] for c in by_id["checks"]] == [mine, low]

    for link, error in (
        ("https://example.com/1", "not a link to a Telegram post"),
        ("https://t.me/unknownchat/10", "barabot does not read that chat"),
        ("https://t.me/flats/11", "barabot has no such post"),
    ):
        result = call_tool(client, access, "explain_post", {"link": link})
        assert result["isError"] is True and error in result["content"][0]["text"]
    assert [e["props"]["tool"] for e in events_of(db, USER_ID) if e["name"] == "mcp.tool"] == ["explain_post"] * 5
