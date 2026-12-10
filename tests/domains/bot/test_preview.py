"""/preview, /why and the late-result message in the bot, over fake preview jobs; the thinking draft.

The jobs themselves run on a real DBOS in tests/domains/processor/test_preview.py.
"""

import asyncio
import logging
from types import SimpleNamespace

import pytest
from telethon.tl.functions.messages import SetTypingRequest
from telethon.tl.types import InputSendMessageRichMessageDraftAction, PageBlockThinking, SendMessageStopDraftAction

from barabot.core.config import WebConfig
from barabot.core.db import connect, migrate, transaction
from barabot.domains.bot import subscriptions
from barabot.domains.bot.notifier import Undeliverable
from barabot.domains.bot.preview import MAX_MESSAGE, PreviewPointer, render_preview
from barabot.domains.bot.service import BotService
from barabot.domains.bot.texts import EN, RU
from barabot.domains.bot.thinking import TelethonDraft
from barabot.domains.processor.preview import DONE, WAITING, PreviewJob, PreviewRefused
from barabot.domains.processor.replay import MAX_HOURS, ChatReport, Replay, Replayed, Wording
from tests.core.test_events import events_of

USER = 42
CHAT = -1001234567890


def replayed(n: int, matched: bool = True) -> Replayed:
    return Replayed(
        chat_id=CHAT,
        album=False,
        ref=n,
        version=1,
        matched=matched,
        author_p=0.82,
        author_margin=0.22,
        choice="fits" if matched else "does_not_fit",
        p_fits=0.91 if matched else 0.1,
        fits_margin=0.26 if matched else -0.55,
        round=1,
        posted_at="2026-12-10 08:00:00",
        snippet=f"Сдаю квартиру номер {n}",
        link=f"https://t.me/flats/{n}",
    )


def chat(history: str = "full", **extra) -> ChatReport:
    values = {
        "chat": "@flats",
        "chat_id": CHAT,
        "title": "Flats",
        "status": "joined_scraper",
        "history": history,
        "since": "2026-12-09 10:00:00",
    }
    return ChatReport(**{**values, **extra})


def replay(*listings: Replayed, available: int | None = None, chats=(), stopped=None) -> Replay:
    return Replay(
        mode="recent",
        decider="mock/keywords",
        since="2026-12-09 12:00:00",
        available=len(listings) if available is None else available,
        listings=tuple(listings),
        chats=tuple(chats) or (chat(),),
        stopped=stopped,
    )


class FakePreviews:
    """Preview jobs without DBOS: each finishes at once with `result`, or stays waiting with `waiting`.

    Jobs are scoped to their user like the real ones, and a saved subscription must be the user's.
    """

    def __init__(self, db, result: Replay | None = None, *, waiting: bool = False):
        self.db = db
        self.result = result or replay(replayed(1), replayed(2, matched=False))
        self.waiting = waiting
        self.jobs: dict[str, PreviewJob] = {}
        self.started: list[dict] = []

    async def start(self, user_id, surface, *, subscription_id=None, wording=None, chats=(), hours=24, limit=50):
        if not 1 <= hours <= MAX_HOURS:
            raise PreviewRefused(f"hours must be between 1 and {MAX_HOURS}")
        if subscription_id is not None:
            row = subscriptions.get(self.db, subscription_id, user_id=user_id)
            if row is None:
                raise PreviewRefused(f"no subscription {subscription_id}")
            wording = Wording(row.author, row.author_not, row.query)
        assert wording is not None
        job_id = f"job{len(self.jobs) + 1}"
        self.started.append(
            {"user": user_id, "surface": surface, "subscription_id": subscription_id, "chats": list(chats)}
        )
        self.jobs[job_id] = PreviewJob(
            id=job_id,
            user_id=user_id,
            surface=surface,
            subscription_id=subscription_id,
            wording=wording,
            hours=hours,
            limit=limit,
            status=WAITING if self.waiting else DONE,
            chats=(chat("joining", status="pending", since=None),) if self.waiting else (),
            checked=0,
            total=0,
            result=None if self.waiting else self.result,
            error=None,
            detached=False,
        )
        return job_id

    async def get(self, user_id, job_id):
        job = self.jobs.get(job_id)
        return job if job is not None and job.user_id == user_id else None

    async def wait(self, user_id, job_id, timeout, on_progress=None):
        job = await self.get(user_id, job_id)
        if job is not None and not job.finished and on_progress is not None:
            await on_progress(job)
        return job


class Client:
    """The bot's client: messages it sends, and the drafts it sets with SetTypingRequest."""

    def __init__(self, refuse_drafts: bool = False):
        self.sent: list[str] = []
        self.requests: list[object] = []
        self.refuse_drafts = refuse_drafts

    async def send_message(self, user_id, text, **kwargs):
        self.sent.append(text)
        return SimpleNamespace(id=len(self.sent))

    async def get_input_entity(self, user_id):
        return SimpleNamespace(user_id=user_id)

    async def __call__(self, request):
        if self.refuse_drafts:
            raise RuntimeError("TYPING_ACTION_INVALID")
        self.requests.append(request)

    def thinking(self) -> list[str]:
        """The text of every draft sent, in order; '<stop>' for a draft taken away."""
        lines = []
        for request in self.requests:
            assert isinstance(request, SetTypingRequest)
            if isinstance(request.action, SendMessageStopDraftAction):
                lines.append("<stop>")
            else:
                assert isinstance(request.action, InputSendMessageRichMessageDraftAction)
                assert request.action.can_stop is False
                block = request.action.rich_message.blocks[0]
                assert isinstance(block, PageBlockThinking)
                lines.append(block.text.text)
        return lines


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


def make_service(db, previews=None, client=None):
    client = client or Client()
    previews = previews or FakePreviews(db)
    cfg = SimpleNamespace(db_path=db, web=WebConfig("https://barabot.example", 8765))
    service = BotService(cfg, SimpleNamespace(client=client), "https://barabot.example/app/", None, previews)  # pyright: ignore[reportArgumentType]
    return service, client, previews


def run(coro):
    return asyncio.run(coro)


def add(db, user_id=USER):
    return subscriptions.save(db, user_id=user_id, author="сдаёт квартиру", query="квартира", chats=["@flats"]).id


# --- /preview -------------------------------------------------------------


def test_preview_answers_with_chats_counts_and_the_matched_listings(db):
    sub = add(db)
    service, client, previews = make_service(db)

    run(service.handle(USER, f"/preview {sub} 48"))

    assert previews.started == [{"user": USER, "surface": "bot", "subscription_id": sub, "chats": []}]
    answer = client.sent[-1]
    assert answer.splitlines()[0] == f"Preview of #{sub}, last 48 h"
    assert "• Flats: read, posts since 2026-12-09 10:00 UTC" in answer
    assert "Checked 2 posts, 1 would have matched." in answer
    assert "1. Сдаю квартиру номер 1\nauthor 0.82, fits 0.91\nhttps://t.me/flats/1" in answer
    assert "номер 2" not in answer
    assert client.thinking() == [EN.step_subscription, "<stop>"]


def test_preview_says_what_the_limit_cut_and_why_posts_went_unchecked(db):
    sub = add(db)
    result = replay(*(replayed(n) for n in range(1, 13)), available=40, stopped="budget")
    service, client, _ = make_service(db, FakePreviews(db, result))

    run(service.handle(USER, f"/preview #{sub}"))

    answer = client.sent[-1]
    assert "Checked the newest 12 of 40 posts, 12 would have matched." in answer
    assert EN.preview_budget in answer
    assert "10. " in answer and "11. " not in answer
    assert answer.endswith("…and 2 more.")


def test_preview_fits_in_one_telegram_message():
    long = [replayed(n) for n in range(1, 11)]
    long = [Replayed(**{**item.__dict__, "snippet": "x" * 500, "link": "https://t.me/" + "y" * 400}) for item in long]
    many_chats = [chat(chat=f"@chat{n}", title=None) for n in range(40)]
    job = PreviewJob("j", USER, "bot", 3, Wording("a", None, "q"), 24, 50, DONE, (), 0, 0, None, None, False)
    text = render_preview(job.__class__(**{**job.__dict__, "result": replay(*long, chats=many_chats)}), EN)
    assert len(text) <= MAX_MESSAGE


def test_preview_without_a_subscription_of_the_user_is_refused(db):
    other = add(db, user_id=7)
    service, client, previews = make_service(db)

    run(service.handle(USER, "/preview"))
    assert client.sent[-1] == EN.preview_ask
    run(service.handle(USER, f"/preview {other}"))
    assert client.sent[-1] == f"I can't preview that: no subscription {other}"
    run(service.handle(USER, f"/preview {other} 1000"))
    assert client.sent[-1].startswith("I can't preview that: hours must be between")
    assert previews.started == []


def test_a_preview_still_waiting_for_chats_shows_the_stage_and_comes_later(db):
    sub = add(db)
    service, client, _ = make_service(db, FakePreviews(db, waiting=True))

    run(service.handle(USER, f"/preview {sub}"))

    assert client.sent[-1] == EN.preview_later
    assert client.thinking() == [
        EN.step_subscription,
        EN.step_subscription + "\n" + EN.step_waiting.format(chats="Flats"),
        "<stop>",
    ]


def test_the_command_answers_when_telegram_refuses_drafts(db, caplog):
    sub = add(db)
    TelethonDraft._warned = False
    service, client, _ = make_service(db, client=Client(refuse_drafts=True))

    with caplog.at_level(logging.DEBUG, logger="barabot.domains.bot.thinking"):
        run(service.handle(USER, f"/preview {sub}"))
        run(service.handle(USER, f"/preview {sub}"))

    assert client.sent[-1].startswith(f"Preview of #{sub}")
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "TYPING_ACTION_INVALID" in warnings[0].getMessage()


def test_preview_and_why_are_in_the_menu_and_recorded(db):
    sub = add(db)
    service, _, _ = make_service(db)
    run(service.handle(USER, f"/preview {sub}"))
    run(service.handle(USER, "/why"))
    assert [c for c, _ in EN.commands] == ["addsub", "removesub", "preview", "why", "mcp", "lang"]
    assert [c for c, _ in RU.commands] == ["addsub", "removesub", "preview", "why", "mcp", "lang"]
    commands = [e["props"]["command"] for e in events_of(db) if e["name"] == "bot.command"]
    assert commands == ["preview", "why"]


# --- /why -----------------------------------------------------------------


def delivered(db, message_id: int, matches: list[tuple[int, float, str, float, int]], version: int = 1):
    """A listing the bot sent USER as `message_id`, and the decisions on it: (subscription, author_p, choice,
    p_fits, round)."""
    conn = connect(db)
    try:
        with transaction(conn):
            conn.execute(
                "INSERT INTO deliveries (chat_id, album, ref, user_id, version, state, bot_message_id) "
                "VALUES (?, 0, 10, ?, ?, 'matched', ?)",
                (CHAT, USER, version, message_id),
            )
            for sub, author_p, choice, p_fits, round_ in matches:
                matched = author_p >= 0.6 and choice == "fits" and p_fits >= 0.65
                conn.execute(
                    "INSERT INTO matches (chat_id, album, ref, version, subscription_id, author_p, choice, confidence, "
                    "round, matched, p_fits) VALUES (?, 0, 10, ?, ?, ?, ?, 0.9, ?, ?, ?)",
                    (CHAT, version, sub, author_p, choice, round_, int(matched), p_fits),
                )
    finally:
        conn.close()


def test_why_explains_which_subscription_matched_and_why_others_did_not(db):
    flat = add(db)
    room = subscriptions.save(db, user_id=USER, author="сдаёт комнату", query="комната", chats=["@flats"]).id
    cheap = subscriptions.save(db, user_id=USER, author="сдаёт жильё", query="до 300€", chats=["@flats"]).id
    stranger = add(db, user_id=7)
    delivered(
        db,
        55,
        [
            (flat, 0.82, "fits", 0.91, 2),
            (room, 0.31, "fits", 0.9, 1),
            (cheap, 0.9, "fits", 0.5, 1),
            (stranger, 0.9, "fits", 0.9, 1),
        ],
    )
    subscriptions.save(db, user_id=USER, subscription_id=flat, query="квартира с балконом")
    service, client, _ = make_service(db)

    run(service.handle(USER, "/why", reply_to=55))

    assert client.sent[-1] == "\n\n".join(
        [
            EN.why_title,
            (
                f'#{flat} matched: the author looks like "сдаёт квартиру" (0.82, needs 0.60) and the post fits '
                '"квартира" (0.91, needs 0.65). I looked at the photos too. That was an earlier wording of the '
                "subscription."
            ),
            f'#{room} did not match: the author doesn\'t look like "сдаёт комнату" (0.31, needs 0.60).',
            f'#{cheap} did not match: it fits "до 300€" only 0.50, and needs 0.65.',
        ]
    )
    assert client.thinking() == [EN.step_post, EN.step_post + "\n" + EN.step_matches, "<stop>"]
    why = [e for e in events_of(db) if e["name"] == "why.answered"]
    assert why[0]["props"] == {"found": True, "matched": 1, "checked": 3}


def test_why_needs_a_reply_to_a_listing_message(db):
    delivered(db, 55, [])
    service, client, _ = make_service(db)
    run(service.handle(USER, "/why"))
    assert client.sent[-1] == EN.why_ask
    run(service.handle(USER, "/why", reply_to=99))
    assert client.sent[-1] == EN.why_unknown
    run(service.handle(USER, "/why", reply_to=55))
    assert client.sent[-1] == EN.why_gone


def test_a_plain_reply_to_a_listing_is_read_as_why_and_any_other_reply_gets_the_hint(db):
    sub = add(db)
    delivered(db, 55, [(sub, 0.9, "unclear", 0.4, 1)])
    service, client, _ = make_service(db)

    run(service.handle(USER, "почему это пришло?", reply_to=55))
    assert client.sent[-1].endswith(
        f'#{sub} did not match: the post doesn\'t say enough to tell whether it fits "квартира".'
    )
    run(service.handle(USER, "hello", reply_to=99))
    assert client.sent[-1] == EN.hint


# --- a preview that finished late -----------------------------------------


class Sender:
    def __init__(self, fail: bool = False):
        self.sent: list[tuple[int, str]] = []
        self.fail = fail

    async def send(self, user_id, text):
        if self.fail:
            raise Undeliverable("UserIsBlockedError")
        self.sent.append((user_id, text))
        return 1

    async def edit(self, user_id, message_id, text):
        raise AssertionError("the pointer only sends")


def finished(surface: str) -> PreviewJob:
    return PreviewJob(
        "j1", USER, surface, None, Wording("сдаёт", None, "квартира"), 24, 50, DONE, (), 2, 2, replay(replayed(1)),
        None, True,
    )  # fmt: skip


def test_a_late_preview_points_an_mcp_user_to_the_assistant_and_shows_a_bot_user_the_result(db):
    sender = Sender()
    pointer = PreviewPointer(db, sender)

    run(pointer(finished("mcp")))
    run(pointer(finished("bot")))

    assert sender.sent[0] == (
        USER,
        'The preview of "квартира" is ready: 1 of 1 posts would have matched. Ask your assistant to show it.',
    )
    assert sender.sent[1][1].startswith("Preview of #")
    assert [(e["surface"], e["name"], e["props"]) for e in events_of(db)] == [
        ("mcp", "preview.pointed", {"job": "j1", "matched": 1}),
        ("bot", "preview.pointed", {"job": "j1", "matched": 1}),
    ]


def test_a_late_preview_to_a_user_who_blocked_the_bot_is_dropped(db):
    run(PreviewPointer(db, Sender(fail=True))(finished("mcp")))
    assert events_of(db) == []
