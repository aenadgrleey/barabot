"""Agent mode in the bot: routing, thinking steps, reply context, and changes that wait for Confirm."""

import asyncio
import json

import pytest

from barabot.api import BarabotApi
from barabot.core.db import connect, migrate, transaction
from barabot.domains.agent import history, proposals
from barabot.domains.bot import language, subscriptions
from barabot.domains.bot.addsub import Callback, Picked, PickerLabels
from barabot.domains.bot.agent import ANSWER, CANCEL, CONFIRM, AgentFlow
from barabot.domains.bot.drafter import ModelFailed
from barabot.domains.bot.texts import EN, RU
from tests.core.test_events import events_of
from tests.domains.agent.test_agent import Steps, call, make_agent, reply
from tests.domains.bot.test_addsub import FLAT, FakeScreen, make_service
from tests.domains.bot.test_preview import CHAT, delivered

USER = 42
OTHER = 7

ADD = call(
    "add_subscription",
    {
        "author": "сдаёт квартиру",
        "author_not": "ищет квартиру",
        "query": "2 комнаты, до 600€",
        "chats": ["@nsbaraholka"],
    },
)


class FakeDraft:
    def __init__(self, log):
        self.log = log

    async def step(self, line):
        if not self.log or self.log[-1] != line:
            self.log.append(line)

    async def close(self):
        self.log.append("<stop>")


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


def run(coro):
    return asyncio.run(coro)


def make_flow(db, *replies):
    agent = make_agent(db, *replies)
    screen = FakeScreen()
    steps: list[str] = []
    flow = AgentFlow(db, agent, screen, lambda user_id: FakeDraft(steps), BarabotApi(db, surface="bot"))
    return flow, screen, steps, agent


def add(db, user_id=USER, query="квартира", author_not=None):
    return subscriptions.save(
        db, user_id=user_id, author="сдаёт квартиру", author_not=author_not, query=query, chats=["@flats"]
    ).id


def buttons(screen, message_id):
    return [button.data for row in screen.messages[message_id][1] for button in row]


def names(db, user_id=USER):
    return [(e["surface"], e["name"]) for e in events_of(db, user_id)]


def test_an_answer_with_thinking_steps(db):
    add(db)
    flow, screen, steps, _ = make_flow(db, reply(None, call("list_subscriptions")), reply("One: квартира."))
    run(flow.on_text(USER, "what am I subscribed to?"))
    assert screen.last() == ("One: квартира.", [])
    assert steps == [EN.step_agent_thinking, EN.step_agent_subscriptions, "<stop>"]


def test_a_proposal_runs_only_on_confirm_by_its_user(db):
    flow, screen, steps, _agent = make_flow(db, reply(None, ADD), reply("I prepared it; press Confirm."))

    run(flow.on_text(USER, "find me a 2-room flat in @nsbaraholka under 600€"))

    assert screen.messages[1][0] == "I prepared it; press Confirm."
    text, keyboard = screen.messages[2]
    assert text == "\n".join(
        [
            EN.agent_add_title,
            "",
            EN.posts_from + "сдаёт квартиру",
            EN.not_from + "ищет квартиру",
            EN.about + "2 комнаты, до 600€",
            EN.chats_label + "@nsbaraholka",
            "",
            EN.agent_confirm_hint,
        ]
    )
    proposal_id = int(keyboard[0][0].data.removeprefix(CONFIRM))
    assert keyboard == [
        [Callback(EN.confirm, f"{CONFIRM}{proposal_id}", "success"), Callback(EN.cancel, f"{CANCEL}{proposal_id}")]
    ]
    assert steps[1] == EN.step_agent_add
    assert subscriptions.list_all(db) == []

    # Someone else's tap does nothing.
    assert run(flow.on_button(OTHER, 2, f"{CONFIRM}{proposal_id}")) == EN.stale
    assert subscriptions.list_all(db) == []

    assert run(flow.on_button(USER, 2, f"{CONFIRM}{proposal_id}")) is None
    [row] = subscriptions.list_all(db)
    assert (row.user_id, row.query, row.author_not) == (USER, "2 комнаты, до 600€", "ищет квартиру")
    text, keyboard = screen.messages[2]
    assert text.endswith(EN.saved.format(id=row.id)) and keyboard == []
    # A second tap acts no more.
    assert run(flow.on_button(USER, 2, f"{CONFIRM}{proposal_id}")) == EN.stale
    assert len(subscriptions.list_all(db)) == 1

    note = history.load(db, USER)[-1]
    assert note["role"] == "user" and note["content"].startswith(
        "(The user pressed Confirm on your proposed add_subscription"
    )
    assert f'"id": {row.id}' in note["content"]
    assert names(db) == [
        ("bot", "agent.turn"),
        ("bot", "mcp.tool"),
        ("bot", "subscription.created"),
        ("bot", "agent.confirmed"),
        ("bot", "bot.stale_button"),
    ]
    assert events_of(db)[0]["props"]["outcome"] == "proposed"
    assert events_of(db)[3]["props"] == {"tool": "add_subscription", "ok": True}
    assert ("bot", "bot.stale_button") in names(db, OTHER)


def test_only_the_newest_proposal_acts_and_cancel_changes_nothing(db):
    sub = add(db, author_not="ищет квартиру")
    remove = call("remove_subscription", {"subscription_id": sub})
    update = call("update_subscription", {"subscription_id": sub, "query": "квартира с балконом", "author_not": ""})
    flow, screen, _, _ = make_flow(db, reply(None, remove), reply("ok"), reply(None, update), reply("ok"))

    run(flow.on_text(USER, "stop sending me flats"))
    first = int(buttons(screen, 2)[0].removeprefix(CONFIRM))
    assert screen.messages[2][0].startswith(EN.remove_confirm.format(id=sub))
    run(flow.on_text(USER, "no wait, just flats with a balcony"))
    second = int(buttons(screen, 4)[0].removeprefix(CONFIRM))
    assert buttons(screen, 2) == []  # the older card lost its buttons
    assert screen.messages[4][0].split("\n\n")[:3] == [
        EN.agent_update_title.format(id=sub),
        EN.not_from + EN.agent_none + "\n" + EN.agent_was.format(value="ищет квартиру"),
        EN.about + "квартира с балконом\n" + EN.agent_was.format(value="квартира"),
    ]

    assert run(flow.on_button(USER, 2, f"{CONFIRM}{first}")) == EN.stale
    assert run(flow.on_button(USER, 4, f"{CANCEL}{second}")) is None
    assert screen.messages[4][0].endswith(EN.agent_cancelled)
    [row] = subscriptions.list_all(db)
    assert (row.active, row.query) == (True, "квартира")
    assert history.load(db, USER)[-1]["content"] == (
        "(The user pressed Cancel on your proposed update_subscription call. Nothing changed.)"
    )
    assert events_of(db)[-1]["name"] == "agent.cancelled"


def test_a_proposal_expires_with_the_day(db):
    flow, screen, _, _ = make_flow(db, reply(None, ADD), reply("ok"))
    run(flow.on_text(USER, "add it"))
    proposal_id = int(buttons(screen, 2)[0].removeprefix(CONFIRM))
    conn = connect(db)
    try:
        with transaction(conn):
            conn.execute("UPDATE agent_proposals SET created_at = datetime('now', '-25 hours')")
    finally:
        conn.close()
    assert run(flow.on_button(USER, 2, f"{CONFIRM}{proposal_id}")) == EN.stale
    assert proposals.decide(db, USER, proposal_id, "cancelled") is None
    assert subscriptions.list_all(db) == []


def test_a_failed_change_says_why(db):
    sub = add(db, user_id=OTHER)
    flow, screen, _, _ = make_flow(db, reply(None, call("remove_subscription", {"subscription_id": sub})), reply("ok"))
    run(flow.on_text(USER, "remove it"))
    proposal_id = int(buttons(screen, 2)[0].removeprefix(CONFIRM))
    run(flow.on_button(USER, 2, f"{CONFIRM}{proposal_id}"))
    assert screen.messages[2][0].endswith(EN.agent_change_failed.format(error=f"no subscription {sub}"))
    assert events_of(db)[-1]["props"] == {"tool": "remove_subscription", "ok": False}
    assert subscriptions.list_all(db)[0].active


def test_a_reply_to_a_notification_gives_the_agent_the_post(db):
    sub = add(db)
    delivered(db, 55, [(sub, 0.9, "fits", 0.9, 1)])
    conn = connect(db)
    try:
        with transaction(conn):
            conn.execute(
                "INSERT INTO messages (chat_id, msg_id, date, text) VALUES (?, 10, '2026-12-10', 'x')", (CHAT,)
            )
            conn.execute("UPDATE chats SET chat_id = ? WHERE value = 'flats'", (CHAT,))
    finally:
        conn.close()
    flow, _, _, agent = make_flow(db, reply("It matched #1."))

    run(flow.on_text(USER, "why did I get this?", reply_to=55, replied="New listing for «квартира»"))

    _, messages, _ = agent.fake.requests[0]
    content = messages[-1]["content"]
    assert "notification about the post https://t.me/flats/10" in content
    assert "New listing for «квартира»" in content
    assert content.endswith("The user's message:\nwhy did I get this?")

    run(flow.on_text(USER, "and this?", reply_to=99, replied="Your earlier answer"))
    _, messages, _ = agent.fake.requests[1]
    assert messages[-1]["content"].startswith("The user replies to this earlier bot message:\n<<<\nYour earlier answer")


def test_a_provider_failure_gets_an_apology_in_the_users_language(db):
    language.choose(db, USER, "ru")
    flow, screen, steps, _ = make_flow(db, ModelFailed("503"))
    run(flow.on_text(USER, "привет"))
    assert screen.last()[0] == RU.agent_failed
    assert steps[-1] == "<stop>"


def test_plain_text_goes_to_the_agent_only_when_no_draft_takes_it(db):
    service, client = make_service(db, FLAT)
    agent = service.agent._agent
    agent.fake.replies = [reply("Hi! What are you looking for?")]

    run(service.handle(USER, "a flat please"))
    assert client.sent[-1] == "Hi! What are you looking for?"
    assert len(agent.fake.requests) == 1

    run(service.handle(USER, "/addsub"))
    run(service.handle(USER, "a flat please"))  # the draft takes it
    assert "Posts from" in client.sent[-1]
    assert len(agent.fake.requests) == 1
    commands = [e["props"]["command"] for e in events_of(db) if e["name"] == "bot.command"]
    assert commands == ["addsub"]
    assert [e["name"] for e in events_of(db)].count("agent.turn") == 1


def test_a_preview_started_by_the_agent_reaches_the_user_in_full_later(db):
    from barabot.domains.bot.preview import PreviewPointer
    from barabot.domains.processor.preview import DONE
    from tests.domains.bot.test_preview import FakePreviews, Sender, replay, replayed

    previews = FakePreviews(db, waiting=True)
    agent = make_agent(
        db,
        reply(None, call("preview_subscription", {"author": "сдаёт квартиру", "query": "квартира", "chats": ["@a"]})),
        reply("The result will come as a separate message."),
        previews=previews,
    )
    run(agent.turn(USER, "show what would have matched", Steps()))
    _, messages, _ = agent.fake.requests[1]
    assert json.loads(messages[-1]["content"])["status"] == "waiting"
    job = previews.jobs["job1"]
    assert job.surface == "bot"
    sender = Sender()
    finished = job.__class__(**{**job.__dict__, "status": DONE, "result": replay(replayed(1))})
    run(PreviewPointer(db, sender)(finished))
    assert sender.sent[0][1].startswith('Preview of "квартира", last 24 h')


# --- questions ------------------------------------------------------------

ASK_CHATS = call("ask_user", {"question": "Which chats should I watch?", "options": ["@nsbaraholka"], "chats": True})


def tap_and_wait(flow, message_id, data, user_id=USER):
    async def tap():
        notice = await flow.on_button(user_id, message_id, data)
        await flow.settled()
        return notice

    return run(tap())


def test_a_question_offers_its_options_earlier_chats_and_the_picker_and_a_tap_answers_it(db):
    add(db)  # @flats, an earlier chat
    flow, screen, steps, agent = make_flow(db, reply(None, ASK_CHATS), reply("Watching @flats then."))

    run(flow.on_text(USER, "find me a flat"))

    question_id = screen.sent[-1]
    text, keyboard = screen.messages[question_id]
    assert len(screen.sent) == 1  # no empty answer before the question
    assert text == "Which chats should I watch?"
    assert [[button.text for button in row] for row in keyboard] == [["@nsbaraholka"], ["@flats"]]
    assert screen.picker == (EN.agent_pick_hint, PickerLabels(EN.pick_group, EN.pick_channel))
    assert steps == [EN.step_agent_thinking, EN.step_agent_ask, "<stop>"]

    assert tap_and_wait(flow, question_id, keyboard[1][0].data, OTHER) == EN.stale
    assert tap_and_wait(flow, question_id, keyboard[1][0].data) is None

    assert screen.messages[question_id] == (text + "\n\n" + EN.agent_answer.format(answer="@flats"), [])
    assert screen.picker is None
    assert screen.last() == ("Watching @flats then.", [])
    answer = agent.fake.requests[1][1][-1]["content"]
    assert "by tapping a button" in answer and answer.endswith("The user's message:\n@flats")
    assert tap_and_wait(flow, question_id, keyboard[0][0].data) == EN.stale
    assert [e["props"] for e in events_of(db) if e["name"] == "agent.answered"] == [{"via": "button"}]


def test_writing_instead_of_tapping_closes_the_question(db):
    flow, screen, _, agent = make_flow(db, reply(None, ASK_CHATS), reply("ok"))
    run(flow.on_text(USER, "find me a flat"))
    question_id = screen.sent[-1]
    data = screen.messages[question_id][1][0][0].data
    assert data == f"{ANSWER}1:0"

    run(flow.on_text(USER, "@other_chat"))

    assert screen.messages[question_id][1] == []
    assert screen.picker is None
    assert agent.fake.requests[1][1][-1]["content"] == "@other_chat"
    assert tap_and_wait(flow, question_id, data) == EN.stale


def test_chats_picked_in_telegrams_picker_answer_the_question(db):
    flow, screen, _, agent = make_flow(db, reply(None, ASK_CHATS), reply("Got it."))
    run(flow.on_text(USER, "find me a flat"))
    question_id = screen.sent[-1]
    picks = [
        Picked(-1001, "Flats Prague", "Flats_Prague", broadcast=False),
        Picked(-1000000000888, "Closed", None, broadcast=True),
    ]

    assert run(flow.on_picked(USER, picks))

    assert screen.picker is None
    assert screen.messages[question_id][0].endswith(EN.agent_answer.format(answer="Flats Prague, Closed"))
    answer = agent.fake.requests[1][1][-1]["content"]
    assert "Telegram's chat picker" in answer
    assert answer.endswith(
        "@flats_prague (Flats Prague), Closed (a private channel without a username: barabot needs its invite link)"
    )
    assert screen.last() == ("Got it.", [])
    assert not run(flow.on_picked(USER, picks))  # nothing asks any more
