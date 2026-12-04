"""/removesub: find a subscription with buttons or words, see it in full, confirm."""

import asyncio

import pytest

from barabot.api import BarabotApi
from barabot.core.db import connect, migrate
from barabot.domains.bot import language, subscriptions
from barabot.domains.bot.addsub import Callback, WebApp
from barabot.domains.bot.removesub import CLOSE, DELETE, KEEP, PICK, RemoveSubFlow
from barabot.domains.bot.texts import EN, RU
from tests.core.test_events import events_of
from tests.domains.bot.test_addsub import FakeScreen, make_service

USER = 42


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


def run(coro):
    return asyncio.run(coro)


def make_flow(db):
    screen = FakeScreen()
    return RemoveSubFlow(db, BarabotApi(db, surface="bot"), screen, "https://barabot.example/app/"), screen


def tap(flow, screen, data):
    return run(flow.on_button(USER, screen.sent[-1], data))


def add(db, query, chats, user_id=USER, author="продаёт", author_not=None):
    return subscriptions.save(db, user_id=user_id, author=author, author_not=author_not, query=query, chats=chats).id


def test_pick_from_the_list_see_it_in_full_and_delete(db):
    flat = add(db, "квартира 2 комнаты", ["@flats", "@rooms"], author="сдаёт квартиру", author_not="ищет квартиру")
    bike = add(db, "шоссейный велосипед " + "очень лёгкий " * 6, ["@bikes"])
    add(db, "чужая", ["@other"], user_id=7)
    conn = connect(db)
    conn.execute("UPDATE chats SET title = 'Flats in Prague' WHERE value = 'flats'")
    conn.close()
    flow, screen = make_flow(db)

    run(flow.start(USER))
    text, keyboard = screen.last()
    assert text == EN.remove_ask
    assert [[b.data for b in row] for row in keyboard] == [[f"{PICK}{flat}"], [f"{PICK}{bike}"], [CLOSE]]
    assert keyboard[0][0].text == f"#{flat} квартира 2 комнаты"
    assert keyboard[1][0].text.endswith("…") and len(keyboard[1][0].text) <= len(f"#{bike} ") + 48

    assert tap(flow, screen, f"{PICK}{flat}") is None
    text, keyboard = screen.last()
    assert text == (
        f"Remove subscription #{flat}?\n\n"
        "Posts from: сдаёт квартиру\nNot from: ищет квартиру\nAbout: квартира 2 комнаты\n"
        "Chats: Flats in Prague, @rooms\n\n" + EN.remove_warning
    )
    assert [[b.text for b in row] for row in keyboard] == [["Delete", "Cancel"]]
    assert tap(flow, screen, f"{DELETE}{flat}") is None
    assert screen.last() == (EN.remove_done.format(id=flat), [])
    assert [row.id for row in subscriptions.list_all(db, user_id=USER, active_only=True)] == [bike]
    # A button on an old message acts on what is there now.
    tap(flow, screen, f"{DELETE}{flat}")
    assert screen.last()[0] == EN.remove_gone.format(id=flat)


def test_cancel_keeps_it_and_someone_elses_subscription_is_gone(db):
    mine = add(db, "велосипед", ["@bikes"])
    theirs = add(db, "чужая", ["@other"], user_id=7)
    flow, screen = make_flow(db)
    run(flow.start(USER))
    tap(flow, screen, f"{PICK}{theirs}")
    assert screen.last()[0] == EN.remove_gone.format(id=theirs)
    tap(flow, screen, f"{DELETE}{theirs}")
    assert subscriptions.get(db, theirs, user_id=7) is not None
    tap(flow, screen, f"{PICK}{mine}")
    tap(flow, screen, f"{KEEP}{mine}")
    assert screen.last() == (EN.remove_kept.format(id=mine), [])
    tap(flow, screen, CLOSE)
    assert screen.last() == (EN.remove_closed, [])
    assert tap(flow, screen, "rmsub:pick:x") == EN.stale
    assert subscriptions.get(db, mine, user_id=USER) is not None


def test_words_narrow_the_list_and_a_single_match_goes_to_the_confirmation(db):
    flat = add(db, "квартира в Праге", ["@flats"])
    room = add(db, "комната в Праге", ["@rooms"])
    bike = add(db, "велосипед", ["@bikes"])
    flow, screen = make_flow(db)

    run(flow.start(USER, "праге"))
    text, keyboard = screen.last()
    assert text == EN.remove_found.format(search="праге")
    assert [row[0].data for row in keyboard[:-1]] == [f"{PICK}{flat}", f"{PICK}{room}"]

    run(flow.start(USER, "Велосипед"))
    assert screen.last()[0].startswith(f"Remove subscription #{bike}?")
    run(flow.start(USER, "@rooms"))  # chats count too
    assert screen.last()[0].startswith(f"Remove subscription #{room}?")
    run(flow.start(USER, f"#{flat}"))
    assert screen.last()[0].startswith(f"Remove subscription #{flat}?")

    run(flow.start(USER, "самокат"))
    text, keyboard = screen.last()
    assert text == EN.remove_no_match.format(search="самокат")
    assert keyboard == [[WebApp("Open subscriptions", "https://barabot.example/app/")]]


def test_no_subscriptions_and_russian(db):
    flow, screen = make_flow(db)
    run(flow.start(USER))
    assert screen.last()[0] == EN.remove_none
    language.choose(db, USER, "ru")
    sub = add(db, "велосипед", ["@bikes"])
    run(flow.start(USER, "велосипед"))
    text, keyboard = screen.last()
    assert text.startswith(f"Удалить подписку №{sub}?") and "О чём: велосипед" in text
    assert keyboard == [[Callback(RU.delete, f"{DELETE}{sub}"), Callback(RU.cancel, f"{KEEP}{sub}")]]


def test_the_bot_routes_removesub(db):
    sub = add(db, "велосипед", ["@bikes"])
    service, client = make_service(db)
    run(service.handle(USER, "/removesub велосипед"))
    assert client.sent[-1].startswith(f"Remove subscription #{sub}?")
    run(service.handle(USER, "/removesub"))
    assert client.sent[-1] == EN.remove_ask
    assert ("removesub", "Remove a subscription") in EN.commands


def test_each_tap_is_an_event_and_the_delete_comes_from_the_api(db):
    flat = add(db, "квартира", ["@flats"])
    add(db, "велосипед", ["@bikes"])
    flow, screen = make_flow(db)
    run(flow.start(USER))
    tap(flow, screen, f"{PICK}{flat}")
    tap(flow, screen, f"{KEEP}{flat}")
    run(flow.start(USER, "квартира"))
    tap(flow, screen, f"{DELETE}{flat}")
    run(flow.start(USER))
    tap(flow, screen, CLOSE)
    tap(flow, screen, "rmsub:nope")
    assert [(e["name"], e["subscription_id"], e["props"]) for e in events_of(db)] == [
        ("removesub.listed", None, {"search": False, "found": 2}),
        ("removesub.picked", flat, {}),
        ("removesub.kept", flat, {}),
        ("removesub.listed", None, {"search": True, "found": 1}),
        ("subscription.removed", flat, {}),
        ("removesub.listed", None, {"search": False, "found": 1}),
        ("removesub.closed", None, {}),
        ("bot.stale_button", None, {"flow": "removesub"}),
    ]
