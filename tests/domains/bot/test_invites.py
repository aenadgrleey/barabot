"""The request for an invite link: who gets it, that they get it once, and what its button opens."""

import asyncio

import pytest
from telethon import errors

from barabot.core.db import connect, migrate
from barabot.domains.bot import language, reach, subscriptions
from barabot.domains.bot.addsub import CANCEL, SAVE, invite_data
from barabot.domains.bot.invites import InviteAsker
from barabot.domains.bot.texts import EN, RU
from tests.core.test_events import events_of
from tests.domains.bot.test_addsub import FLAT, USER, FakeScreen, make_flow, run, tap

BY_LINK = "https://t.me/c/999/5"
CHAT_ID = -1000000000999


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


def fail(db, value):
    """The joiner's verdict on a chat."""
    conn = connect(db)
    conn.execute("UPDATE chats SET status = 'failed' WHERE value = ?", (value,))
    conn.commit()
    conn.close()


def asks(db):
    conn = connect(db)
    try:
        return [tuple(row) for row in conn.execute("SELECT subscription_id, message_id FROM invite_asks ORDER BY 1")]
    finally:
        conn.close()


def test_the_owner_is_asked_once_for_each_subscription_with_a_link_nobody_can_join(db):
    first = subscriptions.save(db, user_id=USER, author="a", query="q", chats=[BY_LINK, "@flats_prague"]).id
    second = subscriptions.save(db, user_id=USER, author="b", query="q", chats=[BY_LINK]).id
    fail(db, str(CHAT_ID))
    screen = FakeScreen()
    asker = InviteAsker(db, screen)

    assert run(asker.ask_once()) == 2
    text, keyboard = screen.messages[1]
    assert text == EN.invite_request.format(id=first, link="t.me/c/999")
    assert [(button.text, button.data) for row in keyboard for button in row] == [
        (EN.invite_button, invite_data(first, CHAT_ID))
    ]
    assert asks(db) == [(first, 1), (second, 2)]
    assert [(e["name"], e["subscription_id"]) for e in events_of(db) if e["name"] == "invite.asked"] == [
        ("invite.asked", first),
        ("invite.asked", second),
    ]
    # Another instance after a restart finds nothing left to ask.
    assert run(InviteAsker(db, screen).ask_once()) == 0
    assert len(screen.sent) == 2


def test_only_a_failed_chat_named_by_id_in_an_active_subscription_is_asked_about(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=[BY_LINK])  # still pending
    subscriptions.save(db, user_id=USER, author="b", query="q", chats=["@nosuchchat"])
    gone = subscriptions.save(db, user_id=USER, author="c", query="q", chats=["https://t.me/c/888/1"]).id
    subscriptions.deactivate(db, gone, user_id=USER)
    fail(db, "nosuchchat")
    fail(db, "-1000000000888")
    screen = FakeScreen()

    assert run(InviteAsker(db, screen).ask_once()) == 0
    assert screen.sent == []


def test_the_request_is_in_the_owners_language(db):
    sub = subscriptions.save(db, user_id=USER, author="a", query="q", chats=[BY_LINK]).id
    fail(db, str(CHAT_ID))
    language.choose(db, USER, "ru")
    screen = FakeScreen()

    run(InviteAsker(db, screen).ask_once())
    assert screen.last()[0] == RU.invite_request.format(id=sub, link="t.me/c/999")


def test_an_owner_the_bot_cannot_write_to_is_not_tried_again(db):
    sub = subscriptions.save(db, user_id=USER, author="a", query="q", chats=[BY_LINK]).id
    fail(db, str(CHAT_ID))

    class Blocked(FakeScreen):
        async def send(self, user_id, text, keyboard=None):
            raise errors.UserIsBlockedError(None)

    asker = InviteAsker(db, Blocked())
    assert run(asker.ask_once()) == 1
    assert asks(db) == [(sub, None)]
    assert reach.unreachable_reason(db, USER) == "UserIsBlockedError"
    assert run(asker.ask_once()) == 0


def test_the_button_opens_the_chats_step_and_an_invite_link_replaces_the_chat(db):
    sub = subscriptions.save(db, user_id=USER, author=FLAT.author, query=FLAT.query, chats=[BY_LINK, "@flats_prague"])
    fail(db, str(CHAT_ID))
    flow, screen, _ = make_flow(db)
    run(InviteAsker(db, screen).ask_once())
    request = screen.sent[-1]

    assert tap(flow, screen, invite_data(sub.id, CHAT_ID), request) is None
    text, keyboard = screen.last()
    assert text.startswith(EN.invite_ask.format(id=sub.id))
    assert "Chats: @flats_prague" in text
    assert [button.data for button in keyboard[-1]] == [SAVE, CANCEL]

    run(flow.on_text(USER, "here: https://t.me/+AbCdEfGhIjKl"))
    assert tap(flow, screen, SAVE) is None
    assert screen.last()[0] == EN.updated.format(id=sub.id)
    [saved] = subscriptions.list_all(db, user_id=USER)
    assert [str(ref) for ref in subscriptions.named_chats(saved)] == ["@flats_prague", "https://t.me/+AbCdEfGhIjKl"]
    assert (saved.author, saved.query, saved.revision) == (sub.author, sub.query, sub.revision)
    started = [e["props"] for e in events_of(db) if e["name"] == "draft.started"]
    assert started[-1]["invite"] is True and started[-1]["mode"] == "edit"

    # The chat is out of the subscription, so the button under the request has nothing left to do.
    assert tap(flow, screen, invite_data(sub.id, CHAT_ID), request) == EN.stale
    assert screen.messages[request][1] == []


def test_the_button_opens_the_step_again_after_a_cancel_and_not_for_someone_elses_subscription(db):
    sub = subscriptions.save(db, user_id=USER, author="a", query="q", chats=[BY_LINK])
    other = subscriptions.save(db, user_id=7, author="a", query="q", chats=[BY_LINK])
    fail(db, str(CHAT_ID))
    flow, screen, _ = make_flow(db)
    run(InviteAsker(db, screen).ask_once())
    request = screen.sent[0]

    tap(flow, screen, invite_data(sub.id, CHAT_ID), request)
    text, keyboard = screen.last()
    assert text.startswith(EN.invite_ask.format(id=sub.id))
    assert [button.data for row in keyboard for button in row] == [CANCEL]  # no chat left, so nothing to save yet
    tap(flow, screen, CANCEL)
    assert tap(flow, screen, invite_data(sub.id, CHAT_ID), request) is None
    assert tap(flow, screen, invite_data(other.id, CHAT_ID), request) == EN.stale


def test_the_service_asks_every_interval_until_stopped(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=[BY_LINK])
    fail(db, str(CHAT_ID))
    screen = FakeScreen()

    async def scenario():
        asker = InviteAsker(db, screen, interval_seconds=0.01)
        stop = asyncio.Event()
        await asker.start()
        task = asyncio.create_task(asker.run_forever(stop))
        while not screen.sent:
            await asyncio.sleep(0.01)
        stop.set()
        await task
        await asker.stop()

    asyncio.run(asyncio.wait_for(scenario(), 5))
    assert len(screen.sent) == 1
