"""/addsub: chats in free text, the draft store, the drafter and its OpenRouter model, the flow and the bot's routing."""

import asyncio
import json
from types import SimpleNamespace

import httpx2
import pytest
from telethon.tl.functions.bots import SetBotMenuButtonRequest
from telethon.tl.types import InputPeerUser

from barabot.api import BarabotApi
from barabot.core.config import WebConfig
from barabot.core.db import connect, migrate
from barabot.domains.bot import drafts, language, reach, subscriptions
from barabot.domains.bot.addsub import (
    CANCEL,
    CANCEL_NO,
    CANCEL_YES,
    CHAT,
    CONFIRM,
    SAVE,
    AddSubFlow,
    Callback,
    Picked,
    PickerLabels,
    WebApp,
    chat_key,
    extract_chats,
)
from barabot.domains.bot.drafter import (
    MAX_MESSAGE,
    MAX_QUERY,
    PROMPT,
    SCHEMA,
    Completion,
    DraftFailed,
    ModelDrafter,
    ModelFailed,
    Proposal,
    Question,
    parse_answer,
    turns,
)
from barabot.domains.bot.drafter.openrouter import MODEL, OpenRouterModel, messages
from barabot.domains.bot.drafts import Draft, Turn
from barabot.domains.bot.service import LANG_PREFIX, BotService
from barabot.domains.bot.texts import EN, RU
from barabot.domains.budget import JEV, Budget, BudgetExhausted
from tests.core.test_events import events_of

USER = 42
FLAT = Proposal("сдаёт квартиру", "ищет квартиру", "2 комнаты до 20 000 Kč")


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


# --- chats in free text ---------------------------------------------------


def test_extract_chats_finds_every_kind_and_reports_what_does_not_parse():
    found, bad = extract_chats(
        "Watch @Flats_Prague, https://t.me/bazar_cz/123 and t.me/+AbC-12, "
        "also t.me/addlist/xYz and -1001234567890. Mail me at a@b.cz!"
    )
    assert found == [
        "@flats_prague",
        "@bazar_cz",
        "https://t.me/+AbC-12",
        "https://t.me/addlist/xYz",
        "-1001234567890",
    ]
    assert bad == []


def test_extract_chats_reports_candidates_that_are_not_chats():
    found, bad = extract_chats("@ok_chat @abc t.me/+")
    assert found == ["@ok_chat"]
    assert bad == ["@abc", "t.me/+"]


def test_extract_chats_ignores_plain_words():
    assert extract_chats("here are my chats") == ([], [])


# --- the draft store ------------------------------------------------------


def test_a_draft_round_trips_and_keeps_only_the_last_turns(db):
    dialog = tuple(Turn("user" if i % 2 == 0 else "assistant", f"t{i}") for i in range(6))
    drafts.save(db, Draft(USER, "proposed", "a", None, "q", dialog, ("@x",), 7))
    draft = drafts.get(db, USER)
    assert draft == Draft(USER, "proposed", "a", None, "q", dialog[-drafts.MAX_DIALOG :], ("@x",), 7)
    drafts.delete(db, USER)
    assert drafts.get(db, USER) is None


def test_an_old_draft_is_gone(db):
    drafts.save(db, Draft(USER, "describe"))
    conn = connect(db)
    conn.execute("UPDATE drafts SET updated_at = datetime('now', '-25 hours')")
    conn.close()
    assert drafts.get(db, USER) is None


def test_recent_chats_are_the_users_own_newest_first_without_failed_or_folder_children(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@old_chat"])
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@new_chat", "@dead_chat", "t.me/addlist/f1"])
    subscriptions.save(db, user_id=7, author="a", query="q", chats=["@someone_elses"])
    conn = connect(db)
    conn.execute("UPDATE chats SET status = 'failed' WHERE value = 'dead_chat'")
    conn.execute("UPDATE chats SET title = 'New chat' WHERE value = 'new_chat'")
    folder = conn.execute("SELECT id FROM chats WHERE kind = 'list'").fetchone()[0]
    conn.execute("INSERT INTO chats (kind, value, parent_id) VALUES ('username', 'from_folder', ?)", (folder,))
    conn.close()
    recent = drafts.recent_chats(db, USER)
    assert [chat.label for chat in recent] == ["New chat", "https://t.me/addlist/f1", "@old_chat"]


# --- the drafter ----------------------------------------------------------

PROPOSAL_JSON = json.dumps({"kind": "proposal", "question": None, "author": "a", "author_not": None, "query": "q"})


class FakeModel:
    """Any provider: the drafter only sees the Model protocol."""

    name = "fake"

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    async def complete(self, system, turns, schema):
        self.calls.append((system, tuple(turns), schema))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def aclose(self):
        pass


class NoBudget:
    async def record_draft_async(self, **_):
        pass


def test_the_model_sees_the_draft_and_the_dialog_since_the_last_proposal():
    model = FakeModel(Completion(PROPOSAL_JSON, "m", 1, 1, 0))
    dialog = [Turn("user", "квартира"), Turn("assistant", "Снять или сдать?")]
    asyncio.run(ModelDrafter(model, NoBudget()).draft(USER, FLAT, dialog, "снять"))
    [(system, sent, schema)] = model.calls
    assert system == PROMPT
    [draft, *rest] = sent
    assert (
        draft.role == "user" and draft.text.startswith("Current draft: ") and '"author": "сдаёт квартиру"' in draft.text
    )
    assert rest == [*dialog, Turn("user", "снять")]
    assert schema == SCHEMA
    assert turns(None, dialog, "снять") == (*dialog, Turn("user", "снять"))


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (
            '{"kind": "proposal", "question": null, "author": " продаёт велосипед ", "author_not": "", "query": "шоссейный"}',
            Proposal("продаёт велосипед", None, "шоссейный"),
        ),
        (
            '{"kind": "question", "question": "Buy or sell?", "author": null, "author_not": null, "query": null}',
            Question("Buy or sell?"),
        ),
    ],
)
def test_parse_answer(content, expected):
    assert parse_answer(content) == expected


@pytest.mark.parametrize(
    "content",
    ["not json", "[]", '{"kind": "proposal", "author": "a", "query": ""}', '{"kind": "question", "question": " "}'],
)
def test_parse_answer_refuses_unusable_answers(content):
    with pytest.raises(DraftFailed):
        parse_answer(content)


def test_a_long_proposal_is_too_long():
    assert Proposal("a", None, "q" * (MAX_QUERY + 1)).too_long
    assert not FLAT.too_long


def test_the_drafter_charges_what_the_model_reports_even_for_an_unusable_answer(db):
    budget = Budget(db, active=JEV, limit_usd=None, prices={JEV: 1.0})
    drafter = ModelDrafter(
        FakeModel(Completion(PROPOSAL_JSON, "m", 10, 5, 227_000), Completion("oops", "m", 1, 1, 100_000)), budget
    )
    assert asyncio.run(drafter.draft(USER, None, [], "bike")) == Proposal("a", None, "q")
    with pytest.raises(DraftFailed):
        asyncio.run(drafter.draft(USER, None, [], "bike"))
    [user] = budget.by_user()
    assert (user.user_id, user.nano_usd, user.requests) == (USER, 327_000, 2)
    conn = connect(db)
    rows = conn.execute("SELECT source, subscription_id FROM spend").fetchall()
    conn.close()
    assert [tuple(row) for row in rows] == [("draft", None), ("draft", None)]


def test_a_model_failure_is_draft_failed_and_costs_nothing(db):
    budget = Budget(db, active=JEV, limit_usd=None, prices={JEV: 1.0})
    with pytest.raises(DraftFailed):
        asyncio.run(ModelDrafter(FakeModel(ModelFailed("down")), budget).draft(USER, None, [], "bike"))
    assert budget.total_nano() == 0


def test_an_answer_without_content_is_charged_and_draft_failed(db):
    budget = Budget(db, active=JEV, limit_usd=None, prices={JEV: 1.0})
    with pytest.raises(DraftFailed):
        asyncio.run(ModelDrafter(FakeModel(Completion(None, "m", 1, 0, 5)), budget).draft(USER, None, [], "bike"))
    assert budget.total_nano() == 5


def test_drafting_does_not_count_toward_the_decider_limit(db):
    budget = Budget(db, active=JEV, limit_usd=0.001, prices={JEV: 1.0})
    drafter = ModelDrafter(FakeModel(Completion(PROPOSAL_JSON, "m", 1, 1, 5_000_000)), budget)
    asyncio.run(drafter.draft(USER, None, [], "bike"))
    assert budget.total_nano() == 5_000_000  # $0.005, over the $0.001 limit
    budget.check_limit()  # matching goes on: the limit counts the active decider only
    budget.record_request(
        source=JEV, subscription_ids=[999], round=1, questions=1, photos=0, input_tokens=1_000, output_tokens=0
    )
    with pytest.raises(BudgetExhausted):
        budget.check_limit()


def openrouter(handler):
    return OpenRouterModel("or-key", client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))


def test_openrouter_asks_for_the_schema_and_reports_the_cost():
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        assert request.headers["authorization"] == "Bearer or-key"
        return httpx2.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": {"content": PROPOSAL_JSON}}],
                "usage": {"prompt_tokens": 1500, "completion_tokens": 60, "cost": 0.000227},
            },
        )

    turns = [Turn("user", "квартира"), Turn("assistant", "Снять или сдать?"), Turn("user", "снять")]
    completion = asyncio.run(openrouter(handler).complete("system", turns, SCHEMA))
    assert completion == Completion(PROPOSAL_JSON, MODEL, 1500, 60, 227_000)
    [body] = requests
    assert body["model"] == MODEL
    assert body["messages"] == messages("system", turns)
    assert body["messages"][0] == {"role": "system", "content": "system"}
    assert body["messages"][-1] == {"role": "user", "content": "снять"}
    assert body["reasoning"] == {"effort": "minimal"}
    assert body["provider"] == {"require_parameters": True}
    assert body["response_format"]["json_schema"] == {"name": SCHEMA.name, "strict": True, "schema": SCHEMA.schema}


def test_openrouter_failures_are_model_failed():
    with pytest.raises(ModelFailed):
        asyncio.run(openrouter(lambda request: httpx2.Response(502)).complete("s", [Turn("user", "x")], SCHEMA))


def test_openrouter_without_content_still_reports_the_cost():
    def handler(request):
        return httpx2.Response(200, json={"choices": [], "usage": {"cost": 0.0001}})

    completion = asyncio.run(openrouter(handler).complete("s", [Turn("user", "x")], SCHEMA))
    assert (completion.content, completion.nano_usd) == (None, 100_000)


def test_openrouter_asks_for_the_configured_model_and_prices_only_known_ones():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        content = {"message": {"content": PROPOSAL_JSON}}
        return httpx2.Response(200, json={"choices": [content], "usage": {"prompt_tokens": 1_000_000}})

    other = OpenRouterModel(
        "k",
        "google/gemini-3-flash",
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        reasoning="low",
        max_tokens=4000,
    )
    assert other.name == "google/gemini-3-flash"
    completion = asyncio.run(other.complete("s", [Turn("user", "x")], SCHEMA))
    assert bodies[0]["model"] == completion.model == "google/gemini-3-flash"
    assert bodies[0]["reasoning"] == {"effort": "low"}
    assert bodies[0]["max_tokens"] == 4000
    assert completion.nano_usd == 0  # no usage.cost and no list price for this model
    default = asyncio.run(openrouter(handler).complete("s", [Turn("user", "x")], SCHEMA))
    assert (default.model, default.nano_usd) == (MODEL, 140_000_000)


# --- the flow -------------------------------------------------------------


class FakeScreen:
    def __init__(self):
        self.messages: dict[int, tuple[str, list]] = {}
        self.sent: list[int] = []
        self.deleted: list[int] = []
        self.picker: tuple[str, PickerLabels] | None = None  # prompt and button labels while the picker shows

    async def send(self, user_id, text, keyboard=None):
        message_id = len(self.sent) + 1
        self.sent.append(message_id)
        self.messages[message_id] = (text, [list(row) for row in keyboard or ()])
        return message_id

    async def edit(self, user_id, message_id, text, keyboard=None):
        self.messages[message_id] = (text, [list(row) for row in keyboard or ()])

    async def clear_keyboard(self, user_id, message_id):
        text, _ = self.messages[message_id]
        self.messages[message_id] = (text, [])

    async def delete(self, user_id, message_id):
        del self.messages[message_id]
        self.deleted.append(message_id)

    async def show_picker(self, user_id, text, labels):
        self.picker = (text, labels)

    async def hide_picker(self, user_id):
        self.picker = None

    def last(self):
        return self.messages[self.sent[-1]]

    def with_buttons(self):
        return [message_id for message_id, (_, keyboard) in self.messages.items() if keyboard]


class FakeDrafter:
    name = "fake#00000000"

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    async def draft(self, user_id, current, dialog, message):
        self.calls.append((current, tuple(dialog), message))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def make_flow(db, *answers):
    screen, drafter = FakeScreen(), FakeDrafter(*answers)
    return (
        AddSubFlow(db, BarabotApi(db, surface="bot"), drafter, screen, "https://barabot.example/app/"),
        screen,
        drafter,
    )


def run(coro):
    return asyncio.run(coro)


def tap(flow, screen, data, message_id=None):
    return run(flow.on_button(USER, message_id or screen.sent[-1], data))


def save(flow):
    """Save on the reply keyboard sends its label."""
    assert run(flow.on_text(USER, EN.save))


def cancel_chats(flow, screen, label=EN.cancel):
    """Cancel on the reply keyboard asks first; Yes drops the draft."""
    assert run(flow.on_text(USER, label))
    yes = screen.last()[1][0][0]
    assert yes.data.startswith(CANCEL_YES) and yes.style == "danger"
    assert tap(flow, screen, yes.data) is None


def test_the_whole_flow_saves_a_subscription(db):
    flow, screen, drafter = make_flow(db, Question("Rent or rent out?"), FLAT)
    run(flow.start(USER))
    assert run(flow.on_text(USER, "flat in Prague"))
    assert screen.last()[0] == "Rent or rent out?"
    run(flow.on_text(USER, "I want to rent one"))
    # The answer reaches the model with the question it answers.
    assert drafter.calls[1] == (
        None,
        (Turn("user", "flat in Prague"), Turn("assistant", "Rent or rent out?")),
        "I want to rent one",
    )
    text, keyboard = screen.last()
    assert "Posts from: сдаёт квартиру" in text and "Not from: ищет квартиру" in text
    assert [b.data for b in keyboard[0]] == [CONFIRM, CANCEL]
    before = len(screen.sent)
    assert tap(flow, screen, CONFIRM) is None
    assert "Which chats" in screen.picker[0]  # pyright: ignore[reportOptionalSubscript]
    assert screen.picker[1] == PickerLabels(EN.pick_group, EN.pick_channel, EN.save, EN.cancel)  # pyright: ignore[reportOptionalSubscript]
    assert len(screen.sent) == before  # nothing to suggest, so no message of buttons yet
    run(flow.on_text(USER, "@flats_prague and https://t.me/+Inv1te, also @no"))
    text, keyboard = screen.last()
    assert text.startswith("I couldn't read @no.")
    assert "Chats: @flats_prague, https://t.me/+Inv1te" in text
    assert all(b.data != SAVE for row in keyboard for b in row)  # Save and Cancel are on the reply keyboard
    save(flow)
    [row] = subscriptions.list_all(db, user_id=USER)
    assert (row.author, row.author_not, row.query) == (FLAT.author, FLAT.author_not, FLAT.query)
    assert [str(chat.ref) for chat in row.chats] == ["@flats_prague", "https://t.me/+Inv1te"]
    text, keyboard = screen.last()
    assert text.startswith(f"Subscription #{row.id} saved")
    assert keyboard == [[WebApp("Open subscriptions", "https://barabot.example/app/")]]
    assert drafts.get(db, USER) is None
    assert screen.with_buttons() == [screen.sent[-1]]


def turns_of(db):
    conn = connect(db)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM draft_turns ORDER BY id")]
    finally:
        conn.close()


def test_every_drafter_turn_is_kept_and_linked_to_the_saved_subscription(db):
    flow, screen, _ = make_flow(db, DraftFailed("down"), Question("Rent or rent out?"), FLAT, FLAT)
    run(flow.start(USER, "flat"))
    run(flow.on_text(USER, "flat in Prague"))
    run(flow.on_text(USER, "I want to rent one"))
    run(flow.on_text(USER, "same, but cheaper"))
    tap(flow, screen, CONFIRM)
    run(flow.on_text(USER, "@flats_prague"))
    save(flow)
    [sub] = subscriptions.list_all(db, user_id=USER)

    turns = turns_of(db)
    assert [(t["message"], t["outcome"]) for t in turns] == [
        ("flat", "failed"),
        ("flat in Prague", "question"),
        ("I want to rent one", "proposal"),
        ("same, but cheaper", "proposal"),
    ]
    assert {t["subscription_id"] for t in turns} == {sub.id}
    assert len({t["session"] for t in turns}) == 1 and turns[0]["session"]
    assert {t["drafter"] for t in turns} == {"fake#00000000"}
    failed, question, answered, refined = turns
    assert failed["error"] == "down"
    assert question["question"] == "Rent or rent out?"
    # What the model got: the question in the dialog, then the proposal as the current draft.
    assert json.loads(answered["dialog"]) == [
        {"role": "user", "text": "flat in Prague"},
        {"role": "assistant", "text": "Rent or rent out?"},
    ]
    assert (answered["author"], answered["author_not"], answered["query"]) == (FLAT.author, FLAT.author_not, FLAT.query)
    assert answered["current"] is None
    assert json.loads(refined["current"]) == {
        "author": FLAT.author,
        "author_not": FLAT.author_not,
        "query": FLAT.query,
        "terms": [],
    }


def test_turns_of_an_abandoned_draft_stay_unlinked_and_apart_from_the_next(db):
    flow, _, _ = make_flow(db, FLAT, Proposal("a" * 200, None, "q"), FLAT)
    run(flow.start(USER, "flat"))
    run(flow.start(USER, "bike"))
    run(flow.on_text(USER, "used bike"))
    turns = turns_of(db)
    assert [(t["message"], t["outcome"], t["subscription_id"]) for t in turns] == [
        ("flat", "proposal", None),
        ("bike", "too_long", None),
        ("used bike", "proposal", None),
    ]
    assert turns[0]["session"] != turns[1]["session"] == turns[2]["session"]


def test_a_message_after_a_proposal_refines_it_and_only_the_newest_buttons_work(db):
    cheaper = Proposal(FLAT.author, FLAT.author_not, "2 комнаты до 15 000 Kč")
    flow, screen, drafter = make_flow(db, FLAT, cheaper)
    run(flow.start(USER, "flat in Prague"))
    first = screen.sent[-1]
    run(flow.on_text(USER, "cheaper, up to 15 000"))
    assert drafter.calls[1] == (FLAT, (), "cheaper, up to 15 000")
    assert "15 000" in screen.last()[0]
    assert screen.with_buttons() == [screen.sent[-1]]
    assert tap(flow, screen, CONFIRM, first) == EN.stale
    assert drafts.get(db, USER).query == cheaper.query  # pyright: ignore[reportOptionalMemberAccess]


def test_long_input_and_long_output_do_not_change_the_draft(db):
    flow, screen, drafter = make_flow(db, Proposal("a" * 200, None, "q"))
    run(flow.start(USER))
    run(flow.on_text(USER, "x" * 501))
    assert screen.last()[0] == EN.too_long_message.format(max=MAX_MESSAGE)
    assert drafter.calls == []
    run(flow.on_text(USER, "bike"))
    assert screen.last()[0] == EN.too_long_result
    assert drafts.get(db, USER).stage == "describe"  # pyright: ignore[reportOptionalMemberAccess]


def test_a_model_failure_keeps_the_draft(db):
    flow, screen, _ = make_flow(db, DraftFailed("down"), FLAT)
    run(flow.start(USER, "flat"))
    assert "try again" in screen.last()[0]
    run(flow.on_text(USER, "flat"))
    assert "Posts from" in screen.last()[0]


def test_recent_chats_are_buttons_that_toggle(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats_prague", "@bazar_cz"])
    flow, screen, _ = make_flow(db, FLAT)
    run(flow.start(USER, "flat"))
    tap(flow, screen, CONFIRM)
    text, keyboard = screen.last()
    assert EN.chats_recent in text
    labels = [row[0].text for row in keyboard]  # nothing picked, so no Save row
    assert labels == ["@flats_prague", "@bazar_cz"]
    flats = keyboard[0][0]
    assert isinstance(flats, Callback) and flats.data.startswith(CHAT)
    assert tap(flow, screen, flats.data) is None
    text, keyboard = screen.last()
    assert keyboard[0][0].text == "✓ @flats_prague"
    assert "Chats: @flats_prague" in text
    tap(flow, screen, flats.data)
    assert screen.last()[1][0][0].text == "@flats_prague"
    tap(flow, screen, flats.data)
    save(flow)
    rows = subscriptions.list_all(db, user_id=USER)
    assert [str(chat.ref) for chat in rows[-1].chats] == ["@flats_prague"]


def test_someone_elses_chat_id_is_refused(db):
    subscriptions.save(db, user_id=7, author="a", query="q", chats=["@private_one"])
    flow, screen, _ = make_flow(db, FLAT)
    run(flow.start(USER, "flat"))
    tap(flow, screen, CONFIRM)
    assert tap(flow, screen, f"{CHAT}1") == EN.stale
    assert drafts.get(db, USER).chats == ()  # pyright: ignore[reportOptionalMemberAccess]


def test_cancel_and_a_new_addsub_drop_the_draft(db):
    flow, screen, _ = make_flow(db, FLAT)
    run(flow.start(USER))
    first = screen.sent[-1]
    run(flow.start(USER))
    assert screen.with_buttons() == [screen.sent[-1]]
    assert tap(flow, screen, CANCEL, first) == EN.stale
    tap(flow, screen, CANCEL)
    assert drafts.get(db, USER) is None
    assert not run(flow.on_text(USER, "flat"))


def test_a_typed_chat_is_a_button_that_unchecks_it(db):
    flow, screen, _ = make_flow(db, FLAT)
    run(flow.start(USER, "flat"))
    tap(flow, screen, CONFIRM)
    run(flow.on_text(USER, "@flats_prague @bazar_cz"))
    _, keyboard = screen.last()
    assert [row[0].text for row in keyboard] == ["✓ @flats_prague", "✓ @bazar_cz"]
    assert tap(flow, screen, keyboard[0][0].data) is None
    text, keyboard = screen.last()
    assert "Chats: @bazar_cz" in text
    assert [row[0].text for row in keyboard] == ["@flats_prague", "✓ @bazar_cz"]
    assert drafts.get(db, USER).chats == ("@bazar_cz",)  # pyright: ignore[reportOptionalMemberAccess]


def test_a_link_into_a_private_chat_nobody_reads_is_kept_with_a_note_about_the_bot(db):
    # Someone's subscription got the scraper into chat 777. Nobody reads chat 999.
    subscriptions.save(db, user_id=7, author="a", query="q", chats=["@flats_prague"])
    conn = connect(db)
    conn.execute("UPDATE chats SET status = 'joined_scraper', chat_id = -1000000000777")
    conn.commit()
    conn.close()
    flow, screen, _ = make_flow(db, FLAT)
    run(flow.start(USER, "flat"))
    tap(flow, screen, CONFIRM)

    run(flow.on_text(USER, "https://t.me/c/999/5"))
    text, _ = screen.last()
    assert text.startswith(EN.bot_needed)  # the bot asks to be added once the subscription is saved
    assert drafts.get(db, USER).chats == ("-1000000000999",)  # pyright: ignore[reportOptionalMemberAccess]

    run(flow.on_text(USER, "t.me/c/777/12"))
    assert not screen.last()[0].startswith(EN.bot_needed)
    assert drafts.get(db, USER).chats == ("-1000000000999", "-1000000000777")  # pyright: ignore[reportOptionalMemberAccess]
    sent = events_of(db)[-1]["props"]
    assert (sent["found"], sent["bot_needed"], sent["chats"]) == (1, 0, 2)


def _expand(db, slug, *children):
    """The joiner's work on a folder link: expanded, with its chats linked to every subscription naming it."""
    conn = connect(db)
    folder = conn.execute("SELECT id FROM chats WHERE kind = 'list' AND value = ?", (slug,)).fetchone()[0]
    conn.execute("UPDATE chats SET status = 'expanded', title = 'Prague folder' WHERE id = ?", (folder,))
    for child in children:
        conn.execute("INSERT INTO chats (kind, value, parent_id) VALUES ('username', ?, ?)", (child, folder))
        conn.execute(
            "INSERT INTO subscription_chats (subscription_id, chat) SELECT sc.subscription_id, c.id "
            "FROM subscription_chats sc, chats c WHERE sc.chat = ? AND c.value = ?",
            (folder, child),
        )
    conn.close()


def test_editsub_makes_the_subscription_the_draft_and_saves_into_it(db):
    sub = subscriptions.save(
        db,
        user_id=USER,
        author="продаёт велосипед",
        query="шоссейный",
        chats=["@bikes", "@bazar_cz", "t.me/addlist/f1"],
    ).id
    _expand(db, "f1", "from_folder")
    cheaper = Proposal("продаёт велосипед", None, "шоссейный до 500 €")
    flow, screen, drafter = make_flow(db, cheaper)
    run(flow.start_edit(USER, sub))
    text, keyboard = screen.last()
    assert text.startswith(f"Subscription #{sub}:") and "About: шоссейный" in text
    assert [b.data for b in keyboard[0]] == [CONFIRM, CANCEL]
    # The chats a folder brought in are not the user's to pick: the folder is.
    draft = drafts.get(db, USER)
    assert draft is not None and draft.subscription_id == sub
    assert draft.chats == ("@bikes", "@bazar_cz", "https://t.me/addlist/f1")

    run(flow.on_text(USER, "up to 500 euro"))
    assert drafter.calls == [(Proposal("продаёт велосипед", None, "шоссейный"), (), "up to 500 euro")]
    assert screen.last()[0].startswith(f"Subscription #{sub}:")
    tap(flow, screen, CONFIRM)
    text, keyboard = screen.last()
    assert "Chats: @bikes, @bazar_cz, Prague folder" in text
    assert [row[0].text for row in keyboard] == ["✓ @bikes", "✓ @bazar_cz", "✓ Prague folder"]
    tap(flow, screen, keyboard[1][0].data)
    save(flow)

    [row] = subscriptions.list_all(db, user_id=USER)
    assert (row.id, row.query, row.author_not, row.revision) == (sub, cheaper.query, None, 2)
    assert {str(chat.ref) for chat in row.chats} == {"@bikes", "https://t.me/addlist/f1", "@from_folder"}
    text, keyboard = screen.last()
    assert text == EN.updated.format(id=sub)
    assert keyboard == [[WebApp("Open subscriptions", "https://barabot.example/app/")]]
    assert drafts.get(db, USER) is None
    # The refinement is traced to the subscription it changed, and both texts are kept.
    assert [(t["message"], t["subscription_id"]) for t in turns_of(db)] == [("up to 500 euro", sub)]
    conn = connect(db)
    try:
        revisions = conn.execute("SELECT revision, query FROM subscription_revisions WHERE subscription_id = ?", (sub,))
        assert [tuple(r) for r in revisions] == [(1, "шоссейный"), (2, cheaper.query)]
    finally:
        conn.close()


def test_editsub_cancel_keeps_the_subscription_and_another_users_subscription_is_missing(db):
    sub = subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@bikes"]).id
    theirs = subscriptions.save(db, user_id=7, author="a", query="q", chats=["@bikes"]).id
    flow, screen, _ = make_flow(db)
    run(flow.start_edit(USER, theirs))
    assert screen.last()[0] == EN.edit_missing.format(id=theirs)
    assert drafts.get(db, USER) is None
    run(flow.start_edit(USER, sub))
    tap(flow, screen, CONFIRM)
    tap(flow, screen, screen.last()[1][0][0].data)  # the only chat goes
    assert [b.text for row in screen.last()[1] for b in row] == ["@bikes"]  # back to a suggestion
    save(flow)
    assert screen.last()[0] == EN.no_chats
    cancel_chats(flow, screen)
    assert screen.last()[0] == EN.edit_cancelled.format(id=sub)
    assert screen.picker is None
    [row] = subscriptions.list_all(db, user_id=USER)
    assert [str(chat.ref) for chat in row.chats] == ["@bikes"] and row.revision == 1


def test_a_subscription_removed_while_editing_drops_the_draft(db):
    sub = subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@bikes"]).id
    flow, screen, _ = make_flow(db)
    run(flow.start_edit(USER, sub))
    tap(flow, screen, CONFIRM)
    subscriptions.deactivate(db, sub)
    save(flow)
    assert screen.last()[0] == EN.edit_missing.format(id=sub)
    assert drafts.get(db, USER) is None
    assert screen.with_buttons() == [screen.sent[-1]]  # only the Mini App button


def test_addsub_after_editsub_adds_a_new_subscription(db):
    sub = subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@bikes"]).id
    flow, screen, _ = make_flow(db, FLAT)
    run(flow.start_edit(USER, sub))
    run(flow.start(USER, "flat"))
    tap(flow, screen, CONFIRM)
    run(flow.on_text(USER, "@flats_prague"))
    save(flow)
    assert [row.query for row in subscriptions.list_all(db, user_id=USER)] == ["q", FLAT.query]


def test_every_step_of_a_draft_is_an_event_with_its_session(db):
    flow, screen, _ = make_flow(db, Question("Rent or rent out?"), FLAT)
    run(flow.start(USER, "flat"))
    run(flow.on_text(USER, "I want to rent one"))
    tap(flow, screen, CONFIRM)
    run(flow.on_text(USER, "@flats_prague @rooms and @no"))
    tap(flow, screen, screen.last()[1][1][0].data)  # @rooms goes
    tap(flow, screen, CONFIRM, message_id=1)  # an old message
    save(flow)
    [sub] = subscriptions.list_all(db, user_id=USER)

    log = events_of(db)
    assert [(e["name"], e["subscription_id"]) for e in log] == [
        ("draft.started", None),
        ("draft.confirmed", None),
        ("draft.chats_sent", None),
        ("draft.chat_tapped", None),
        ("bot.stale_button", None),
        ("subscription.created", sub.id),
        ("draft.saved", sub.id),
    ]
    drafted = [e for e in log if e["name"].startswith("draft.")]
    assert {e["props"]["session"] for e in drafted} == {turns_of(db)[0]["session"]}
    assert {e["props"]["mode"] for e in drafted} == {"add"}
    assert {e["surface"] for e in log} == {"bot"}
    started, _, sent, tapped, stale, _, saved = (e["props"] for e in log)
    assert started["described"] is True
    assert (sent["found"], sent["unreadable"], sent["chats"]) == (2, 1, 2)
    assert tapped["picked"] is False
    assert stale == {"flow": "addsub"}
    assert saved["chats"] == 1


def test_an_edit_names_its_subscription_and_cancel_its_stage(db):
    sub = subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@bikes"]).id
    flow, screen, _ = make_flow(db)
    run(flow.start_edit(USER, sub))
    tap(flow, screen, CANCEL)
    assert [(e["name"], e["subscription_id"], e["props"]["mode"]) for e in events_of(db)] == [
        ("draft.started", sub, "edit"),
        ("draft.cancelled", sub, "edit"),
    ]
    assert events_of(db)[1]["props"]["stage"] == "proposed"


# --- the bot's routing ----------------------------------------------------


class FakeClient:
    def __init__(self):
        self.sent = []

    async def send_message(self, user_id, text, **kwargs):
        self.sent.append(text)
        return SimpleNamespace(id=len(self.sent))

    async def edit_message(self, *args, **kwargs):
        pass


def make_service(db, *answers):
    client = FakeClient()
    cfg = SimpleNamespace(db_path=db, web=WebConfig("https://barabot.example", 8765))
    service = BotService(cfg, SimpleNamespace(client=client), "https://barabot.example/app/", FakeDrafter(*answers))  # pyright: ignore[reportArgumentType]
    return service, client


def test_start_welcomes_and_clears_the_unreachable_mark(db):
    reach.mark_unreachable(db, USER, "UserIsBlockedError")
    service, client = make_service(db)
    run(service.handle(USER, "/start"))
    assert client.sent == [EN.welcome]
    assert reach.unreachable_reason(db, USER) is None


def test_commands_and_text_are_routed(db):
    service, client = make_service(db, FLAT)
    run(service.handle(USER, "a flat please"))
    assert client.sent[-1] == EN.hint
    run(service.handle(USER, "/mcp"))
    assert "<code>https://barabot.example/mcp</code>" in client.sent[-1]
    run(service.handle(USER, "/start addsub"))
    assert client.sent[-1].startswith("What should I look for?")
    run(service.handle(USER, "a flat please"))
    assert "Posts from" in client.sent[-1]
    run(service.handle(USER, "/whatever"))
    assert client.sent[-1] == EN.welcome


def test_commands_text_and_language_are_events(db):
    service, _ = make_service(db)
    run(service.handle(USER, "hello"))
    run(service.handle(USER, "/start"))
    run(service.handle(USER, "/start addsub"))
    run(service.handle(USER, "/whatever now"))
    run(service.handle(USER, "/lang ru"))
    commands = [
        (e["name"], e["props"].get("command"), e["props"].get("arg"), e["props"].get("payload"))
        for e in events_of(db)
        if e["name"] in ("bot.text", "bot.command")
    ]
    assert commands == [
        ("bot.text", None, None, None),
        ("bot.command", "start", False, None),
        ("bot.command", "start", True, "addsub"),
        ("bot.command", "other", True, None),
        ("bot.command", "lang", True, None),
    ]
    assert events_of(db)[-1]["name"] == "language.chosen" and events_of(db)[-1]["props"] == {"lang": "ru"}


def test_editsub_is_routed_from_the_command_and_the_mini_app_link(db):
    sub = subscriptions.save(db, user_id=USER, author="a", query="bikes", chats=["@bikes"]).id
    service, client = make_service(db)
    run(service.handle(USER, f"/start editsub-{sub}"))
    assert client.sent[-1].startswith(f"Subscription #{sub}:")
    run(service.handle(USER, f"/editsub #{sub}"))
    assert client.sent[-1].startswith(f"Subscription #{sub}:")
    run(service.handle(USER, "/editsub"))
    assert client.sent[-1] == EN.edit_ask
    run(service.handle(USER, "/start editsub-x"))
    assert client.sent[-1] == EN.welcome


def test_addsub_with_text_starts_with_that_description(db):
    service, _ = make_service(db, FLAT)
    run(service.handle(USER, "/addsub@barabot_bot flat in Prague"))
    assert service.addsub._drafter.calls == [(None, (), "flat in Prague")]  # pyright: ignore[reportAttributeAccessIssue]


# --- the bot's language ---------------------------------------------------


class MenuClient(FakeClient):
    """Also records the menu requests and the buttons of sent messages."""

    def __init__(self):
        super().__init__()
        self.requests = []
        self.buttons = []
        self.edits = []

    async def send_message(self, user_id, text, **kwargs):
        self.buttons.append(kwargs.get("buttons"))
        return await super().send_message(user_id, text, **kwargs)

    async def edit_message(self, user_id, message_id, text=None, **kwargs):
        self.edits.append((message_id, text))

    async def get_input_entity(self, user_id):
        return InputPeerUser(user_id, 1)

    async def __call__(self, request):
        self.requests.append(request)


def make_lang_service(db):
    service, _ = make_service(db)
    client = MenuClient()
    service.client = client
    service._screen._client = client  # pyright: ignore[reportAttributeAccessIssue]
    service.addsub._screen._client = client  # pyright: ignore[reportAttributeAccessIssue]
    return service, client


def menu_text(client):
    return [r.button.text for r in client.requests if isinstance(r, SetBotMenuButtonRequest)]


def test_telegram_language_code_picks_the_language():
    assert language.from_telegram("ru") == "ru"
    assert language.from_telegram("RU-ru") == "ru"
    assert language.from_telegram("en") == "en"
    assert language.from_telegram("uk") == "en"
    assert language.from_telegram(None) == "en"


def test_language_follows_telegram_until_chosen(db):
    assert language.get(db, USER) == "en"
    assert language.seen(db, USER, "ru") == ("ru", True)
    assert language.seen(db, USER, "ru") == ("ru", False)
    assert language.seen(db, USER, None) == ("ru", False)
    assert language.seen(db, USER, "en") == ("en", True)
    language.choose(db, USER, "ru")
    assert language.seen(db, USER, "en") == ("ru", False)
    assert language.get(db, USER) == "ru"


def test_a_russian_telegram_app_gets_russian_and_a_russian_menu(db):
    service, client = make_lang_service(db)
    run(service.handle(USER, "/start", "ru"))
    assert client.sent == [RU.welcome]
    assert menu_text(client) == [RU.menu_button]
    run(service.handle(USER, "/start", "ru"))
    assert menu_text(client) == [RU.menu_button]  # set once, not on every message


def test_an_english_telegram_app_keeps_the_default_menu(db):
    service, client = make_lang_service(db)
    run(service.handle(USER, "/start", "en"))
    assert client.sent == [EN.welcome]
    assert client.requests == []


def test_lang_with_an_argument_switches_and_sticks(db):
    service, client = make_lang_service(db)
    run(service.handle(USER, "/lang ru", "en"))
    assert client.sent[-1] == RU.lang_set
    assert menu_text(client) == [RU.menu_button]
    run(service.handle(USER, "flat", "en"))
    assert client.sent[-1] == RU.hint
    run(service.handle(USER, "/addsub", "en"))
    assert client.sent[-1] == RU.ask


def test_lang_without_an_argument_offers_buttons(db):
    service, client = make_lang_service(db)
    run(service.handle(USER, "/lang", "en"))
    assert client.sent[-1] == EN.lang_ask
    [row] = client.buttons[-1].rows
    english, russian = row.buttons
    assert english.text == "✓ English" and russian.text == "Русский"
    assert russian.type.data == (LANG_PREFIX + "ru").encode()

    run(service.on_lang_button(USER, 1, LANG_PREFIX + "ru"))
    assert client.edits[-1] == (1, RU.lang_set)
    assert language.get(db, USER) == "ru"
    assert menu_text(client) == [RU.menu_button]


def test_addsub_speaks_the_users_language(db):
    language.choose(db, USER, "ru")
    flow, screen, _ = make_flow(db, FLAT)
    run(flow.start(USER))
    text, keyboard = screen.last()
    assert text == RU.ask
    assert keyboard[0][0].text == RU.cancel
    run(flow.on_text(USER, "flat"))
    text, keyboard = screen.last()
    assert "Кто пишет: сдаёт квартиру" in text and "Не подходит: ищет квартиру" in text
    assert [b.text for b in keyboard[0]] == [RU.confirm, RU.cancel]


# --- the chat picker --------------------------------------------------------


def chats_stage(db):
    flow, screen, _ = make_flow(db, FLAT)
    run(flow.start(USER, "flat"))
    tap(flow, screen, CONFIRM)
    return flow, screen


def test_the_picker_shows_with_the_chats_and_goes_when_the_flow_ends(db):
    flow, screen = chats_stage(db)
    prompt, labels = screen.picker  # pyright: ignore[reportGeneralTypeIssues]
    assert labels == PickerLabels(EN.pick_group, EN.pick_channel, EN.save, EN.cancel)
    assert prompt == f"{EN.chats_ask} {EN.pick_prompt}"  # the prompt says what the buttons do
    assert len(screen.sent) == 1  # the proposal; with no earlier chats to suggest there is no chats message
    run(flow.on_text(USER, "@flats_prague"))
    save(flow)
    assert screen.picker is None

    flow, screen = chats_stage(db)
    assert screen.picker is not None
    cancel_chats(flow, screen)
    assert screen.picker is None


def test_cancel_on_the_reply_keyboard_drops_the_draft_in_either_language(db):
    for label in (EN.cancel, RU.cancel):
        flow, screen = chats_stage(db)
        run(flow.on_text(USER, "@flats_prague"))
        assert drafts.get(db, USER) is not None
        cancel_chats(flow, screen, f" {label} ")
        assert drafts.get(db, USER) is None
        assert screen.picker is None
        assert screen.last()[0] == EN.cancelled
        assert [e["name"] for e in events_of(db)].count("draft.cancelled") >= 1
        assert not subscriptions.list_all(db, user_id=USER)
        assert screen.with_buttons() == []  # the chats message lost its buttons too


def test_a_public_chat_from_the_picker_is_named_by_its_username(db):
    flow, screen = chats_stage(db)
    run(flow.on_picked(USER, [Picked(-1001, "Flats Prague", "Flats_Prague", broadcast=False)]))
    text, _ = screen.last()
    assert text.startswith("Chats: Flats Prague")  # by the title Telegram gave, as the scraper's titles would be
    assert drafts.get(db, USER).chats == ("@flats_prague",)  # pyright: ignore[reportOptionalMemberAccess]
    assert events_of(db)[-1]["props"]["source"] == "picker"


def test_a_private_group_from_the_picker_is_kept_by_id_and_the_bot_is_promised(db):
    flow, screen = chats_stage(db)
    run(flow.on_picked(USER, [Picked(-1000000000999, "Secret flats", None, broadcast=False)]))
    text, _ = screen.last()
    assert text.startswith(EN.bot_needed)
    assert "Chats: Secret flats" in text
    assert drafts.get(db, USER).chats == ("-1000000000999",)  # pyright: ignore[reportOptionalMemberAccess]
    run(flow.on_text(USER, "@flats_prague"))
    save(flow)
    [row] = subscriptions.list_all(db, user_id=USER)
    assert [str(chat.ref) for chat in row.chats] == ["-1000000000999", "@flats_prague"]


def test_a_private_channel_from_the_picker_asks_for_an_invite_link(db):
    flow, screen = chats_stage(db)
    run(flow.on_picked(USER, [Picked(-1000000000888, "Closed", None, broadcast=True)]))
    assert screen.last()[0].startswith(EN.pick_private_channel.format(title="Closed"))
    assert drafts.get(db, USER).chats == ()  # pyright: ignore[reportOptionalMemberAccess]


def test_a_basic_group_from_the_picker_is_refused_with_a_reason(db):
    flow, screen = chats_stage(db)
    run(flow.on_picked(USER, [Picked(-555, "Old group", None, broadcast=False, basic_group=True)]))
    assert screen.last()[0].startswith(EN.pick_basic_group.format(title="Old group"))
    assert drafts.get(db, USER).chats == ()  # pyright: ignore[reportOptionalMemberAccess]


def test_several_picked_chats_are_added_in_one_go_and_a_pick_outside_the_chats_stage_is_ignored(db):
    flow, screen = chats_stage(db)
    run(
        flow.on_picked(
            USER,
            [Picked(-1001, "A", "chat_a", broadcast=False), Picked(-1002, "B", "chat_b", broadcast=True)],
        )
    )
    assert drafts.get(db, USER).chats == ("@chat_a", "@chat_b")  # pyright: ignore[reportOptionalMemberAccess]
    tap(flow, screen, CANCEL)
    before = len(screen.sent)
    run(flow.on_picked(USER, [Picked(-1003, "C", "chat_c", broadcast=False)]))
    assert len(screen.sent) == before


def test_a_new_addsub_or_editsub_takes_the_reply_keyboard_off_a_draft_in_the_chats_stage(db):
    sub = subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@bikes"]).id
    for restart in (lambda flow: flow.start(USER), lambda flow: flow.start_edit(USER, sub)):
        flow, screen = chats_stage(db)
        assert screen.picker is not None
        run(restart(flow))
        assert screen.picker is None
        drafts.delete(db, USER)  # the next round starts with a fresh screen


def test_a_subscription_removed_while_editing_takes_the_reply_keyboard_too(db):
    sub = subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@bikes"]).id
    flow, screen, _ = make_flow(db)
    run(flow.start_edit(USER, sub))
    tap(flow, screen, CONFIRM)
    assert screen.picker is not None
    subscriptions.deactivate(db, sub)
    save(flow)
    assert screen.picker is None


def test_cancel_typed_before_the_chats_stage_drops_the_draft_without_asking_the_drafter(db):
    flow, screen, drafter = make_flow(db)
    run(flow.start(USER))
    assert run(flow.on_text(USER, RU.cancel))
    assert drafts.get(db, USER) is None
    assert drafter.calls == []
    assert screen.last()[0] == EN.cancelled


def test_a_reply_keyboard_left_without_a_draft_goes_on_its_next_tap(db):
    flow, screen = chats_stage(db)
    run(flow.on_text(USER, "@flats_prague"))
    drafts.delete(db, USER)  # as if the flow ended without taking the keyboard off
    before = len(screen.sent)
    assert run(flow.on_text(USER, EN.cancel))  # swallowed: no hint about /addsub
    assert screen.picker is None
    assert len(screen.sent) == before

    flow, screen = chats_stage(db)
    drafts.delete(db, USER)
    run(flow.on_picked(USER, [Picked(-1003, "C", "chat_c", broadcast=False)]))
    assert screen.picker is None


def test_the_chats_stage_keeps_one_chats_message_that_moves_under_each_addition(db):
    flow, screen = chats_stage(db)
    run(flow.on_picked(USER, [Picked(-1001, "A", "chat_a", broadcast=False)]))
    first = screen.sent[-1]
    run(flow.on_text(USER, "@chat_b"))
    second = screen.sent[-1]
    run(flow.on_picked(USER, [Picked(-1003, "C", "chat_c", broadcast=False)]))
    third = screen.sent[-1]
    assert screen.deleted == [first, second]
    chats_messages = [m for m in screen.messages.values() if m[0].startswith(EN.chats_label)]
    assert chats_messages == [screen.messages[third]]
    assert "A, @chat_b, C" in screen.messages[third][0]  # the chats the subscription will read
    tap(flow, screen, CHAT + chat_key("@chat_b"))  # taps edit the same message
    assert screen.sent[-1] == third and "@chat_b" not in screen.messages[third][0]


def test_the_chats_message_is_a_checklist_and_an_unchecked_chat_stays_in_it(db):
    flow, screen = chats_stage(db)
    run(flow.on_text(USER, "@chat_a @chat_b"))
    a, b = (row[0].data for row in screen.last()[1])
    assert tap(flow, screen, a) is None  # one tap, no question
    assert [row[0].text for row in screen.last()[1]] == ["@chat_a", "✓ @chat_b"]  # in place, without the check
    assert drafts.get(db, USER).chats == ("@chat_b",)  # pyright: ignore[reportOptionalMemberAccess]
    tap(flow, screen, b)
    assert screen.last()[0] == EN.chats_recent  # nothing picked, but there is still something to tap
    assert [row[0].text for row in screen.last()[1]] == ["@chat_a", "@chat_b"]
    tap(flow, screen, a)
    assert [row[0].text for row in screen.last()[1]] == ["✓ @chat_a", "@chat_b"]
    assert drafts.get(db, USER).chats == ("@chat_a",)  # pyright: ignore[reportOptionalMemberAccess]


def test_cancel_in_the_chats_stage_asks_and_no_keeps_the_draft(db):
    flow, screen = chats_stage(db)
    run(flow.on_text(USER, "@chat_a"))
    assert run(flow.on_text(USER, EN.cancel))
    text, keyboard = screen.last()
    assert text == EN.cancel_ask
    yes, no = keyboard[0]
    assert (yes.text, yes.style, no.text, no.data.startswith(CANCEL_NO)) == (
        EN.cancel_yes,
        "danger",
        EN.cancel_no,
        True,
    )
    question = screen.sent[-1]
    assert tap(flow, screen, no.data) is None
    assert question in screen.deleted and drafts.get(db, USER) is not None and screen.picker is not None
    run(flow.on_text(USER, EN.cancel))  # asked again, then left unanswered
    unanswered = screen.sent[-1]
    run(flow.start(USER))  # a new draft: the old question no longer acts
    assert tap(flow, screen, yes.data, unanswered) == EN.stale
    assert drafts.get(db, USER).stage == "describe"  # pyright: ignore[reportOptionalMemberAccess]


def test_save_on_the_reply_keyboard_saves_and_a_leftover_one_only_goes(db):
    flow, screen = chats_stage(db)
    save(flow)
    assert screen.last()[0] == EN.no_chats  # nothing picked yet
    run(flow.on_text(USER, "@chat_a"))
    save(flow)
    assert [str(c.ref) for c in subscriptions.list_all(db, user_id=USER)[0].chats] == ["@chat_a"]
    assert screen.picker is None
    before = len(screen.sent)
    assert run(flow.on_text(USER, RU.save))  # no draft: swallowed, no hint
    assert len(screen.sent) == before


GONIOMETER = Proposal(
    "продаёт угломер", "ищет или покупает угломер", "угломер для заточного станка", ("угломер", "SKATA", "аксикуб")
)


def test_terms_are_parsed_cleaned_and_capped():
    content = json.dumps(
        {
            "kind": "proposal",
            "author": "продаёт угломер",
            "author_not": None,
            "query": "угломер",
            "terms": [" SKATA ", "skata", "", 7, "x" * 41, *[f"t{i}" for i in range(12)]],
            "question": "",
        }
    )
    assert parse_answer(content).terms == ("SKATA", *[f"t{i}" for i in range(9)])  # pyright: ignore[reportAttributeAccessIssue]
    no_terms = '{"kind": "proposal", "author": "a", "author_not": null, "query": "q", "terms": "SKATA"}'
    assert parse_answer(no_terms) == Proposal("a", None, "q")


def test_the_current_draft_shows_the_model_its_terms():
    first, *_ = turns(GONIOMETER, (), "дешевле")
    assert json.loads(first.text.removeprefix("Current draft: "))["terms"] == ["угломер", "SKATA", "аксикуб"]


def test_terms_are_proposed_kept_through_refinement_and_saved(db):
    flow, screen, _ = make_flow(db, GONIOMETER, GONIOMETER)
    run(flow.start(USER))
    run(flow.on_text(USER, "угломер, SKATA или аксикуб"))
    assert "Also when they name: угломер, SKATA, аксикуб" in screen.last()[0]
    run(flow.on_text(USER, "для К03"))
    assert tap(flow, screen, CONFIRM) is None
    run(flow.on_text(USER, "@knives"))
    save(flow)
    [row] = subscriptions.list_all(db, user_id=USER)
    assert row.terms == GONIOMETER.terms
    turns_logged = turns_of(db)
    assert [json.loads(t["terms"]) for t in turns_logged] == [list(GONIOMETER.terms)] * 2
    assert json.loads(turns_logged[1]["current"])["terms"] == list(GONIOMETER.terms)


def test_editsub_shows_and_keeps_the_terms(db):
    sub = subscriptions.save(
        db, user_id=USER, author="продаёт угломер", query="угломер", chats=["@knives"], terms=["SKATA"]
    )
    flow, screen, _ = make_flow(db)
    run(flow.start_edit(USER, sub.id))
    assert "Also when they name: SKATA" in screen.last()[0]
    assert drafts.get(db, USER).terms == ("SKATA",)  # pyright: ignore[reportOptionalMemberAccess]
