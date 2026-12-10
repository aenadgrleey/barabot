import asyncio

import pytest

from barabot.core.db import connect, migrate
from barabot.core.logs import NOTICE
from barabot.domains.bot import subscriptions
from barabot.domains.budget import JEV, Budget
from barabot.domains.processor.listing import message_link
from barabot.domains.processor.stats import StatsReporter

PRICE = 1.0  # $1 per million tokens keeps the arithmetic readable


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


def pay(budget, tokens, round=1, photos=0, subscription_ids=(1,)):
    budget.record_request(
        source=JEV,
        subscription_ids=subscription_ids,
        round=round,
        questions=5,
        photos=photos,
        input_tokens=tokens,
        output_tokens=0,
    )


def test_digest_counts_only_what_happened_since_the_previous_one(db, caplog):
    budget = Budget(db, active=JEV, limit_usd=1.0, prices={JEV: PRICE})
    reporter = StatsReporter(db, budget, interval_seconds=3600)
    pay(budget, 1_000)  # before start: not in the first digest
    asyncio.run(reporter.start())
    conn = connect(db)
    conn.execute("INSERT INTO messages (chat_id, msg_id, date) VALUES (-1, 1, 'x'), (-1, 2, 'x')")
    conn.close()
    flat = subscriptions.save(
        db,
        user_id=111,
        author="сдаёт квартиру",
        query="квартира от 2 комнат, до 20 000 Kč в месяц, рядом с метро",
        chats=["@prague_flats", "https://t.me/+AbCdEf"],
    ).id
    bike = subscriptions.save(db, user_id=222, author="продаёт велосипед", query="горный велосипед", chats=["-1001"]).id
    idle = subscriptions.save(db, user_id=222, author="продаёт стол", query="стол", chats=["-1001"]).id
    conn = connect(db)
    conn.execute("UPDATE chats SET username = 'Prague_Flats' WHERE value = 'prague_flats'")
    conn.execute("UPDATE chats SET title = 'Bikes CZ' WHERE value = '-1001'")
    conn.execute(
        "INSERT INTO matches (chat_id, album, ref, version, subscription_id, author_p, choice, confidence, round, matched) "
        f"VALUES (-1, 0, 1, 1, {bike}, 0.9, 'fits', 0.9, 2, 1), (-1, 0, 1, 1, {flat}, 0.1, 'fits', 0.9, 2, 0)"
    )
    conn.close()
    pay(budget, 2_000, subscription_ids=[flat, bike, idle])
    pay(budget, 4_000, round=2, photos=3, subscription_ids=[bike])
    subscriptions.deactivate(db, idle)
    with caplog.at_level(NOTICE):
        first = reporter.report()
        second = reporter.report()
    assert first.splitlines() == [
        (
            "Digest: 2 new message(s), 1 listing(s) checked, 1 match(es); jev 2 request(s), 1 with photos (3 photos), "
            "6000 tokens (~3000/request, $0.0060); jev spent $0.007 of $1.00"
        ),
        "user 222: $0.0053, 2 subscription(s)",
        f'  #{bike} $0.0047, 2 request(s), 1 match(es): "продаёт велосипед" / "горный велосипед" in Bikes CZ',
        f'  #{idle} $0.0007, 1 request(s), 0 match(es) (off): "продаёт стол" / "стол" in Bikes CZ',
        "user 111: $0.0007, 1 subscription(s)",
        (
            f'  #{flat} $0.0007, 1 request(s), 0 match(es): "сдаёт квартиру" / "квартира от 2 комнат, до 20 000 Kč в ме…" '
            "in @Prague_Flats, https://t.me/+AbCdEf"
        ),
    ]
    assert second == (
        "Digest: 0 new message(s), 0 listing(s) checked, 0 match(es); jev 0 request(s), 0 with photos (0 photos), "
        "0 tokens (~0/request, $0.0000); jev spent $0.007 of $1.00"
    )


def test_a_users_drafts_and_previews_are_listed_apart(db, caplog):
    budget = Budget(db, active=JEV, limit_usd=None, prices={JEV: PRICE})
    reporter = StatsReporter(db, budget, interval_seconds=3600)
    asyncio.run(reporter.start())
    budget.record_draft(user_id=111, model="m", input_tokens=1, output_tokens=1, nano_usd=200_000)
    budget.record_request(
        source=JEV, subscription_ids=[0], round=1, questions=2, photos=0, input_tokens=3_000, output_tokens=0,
        preview_user=111,
    )  # fmt: skip
    with caplog.at_level(NOTICE):
        lines = reporter.report().splitlines()
    assert "jev 1 request(s), 0 with photos (0 photos), 3000 tokens (~3000/request, $0.0030)" in lines[0]
    assert lines[1:] == [
        "user 111: $0.0032, 0 subscription(s)",
        "  previews $0.0030, 1 request(s), 0 match(es)",
        "  drafts $0.0002, 1 request(s), 0 match(es)",
    ]


def test_message_links():
    assert message_link(-1001234567890, 42) == "https://t.me/c/1234567890/42"
    assert message_link(-4567, 42) == "chat -4567 msg 42"
