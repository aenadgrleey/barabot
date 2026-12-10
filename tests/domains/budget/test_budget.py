import logging

import pytest

from barabot.core.db import connect, migrate
from barabot.core.logs import NOTICE
from barabot.domains.budget import DRAFT, JEV, PREVIEW, START, SUBQ, Budget, BudgetExhausted

PRICE = 1.0  # $1 per million tokens keeps the arithmetic readable


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


def subscribe(db, user_id):
    conn = connect(db)
    try:
        return conn.execute(
            "INSERT INTO subscriptions (user_id, author, query) VALUES (?, 'a', 'q') RETURNING id", (user_id,)
        ).fetchone()["id"]
    finally:
        conn.close()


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


def test_budget_blocks_once_the_limit_is_reached_and_survives_restarts(db, caplog):
    budget = Budget(db, active=JEV, limit_usd=1.0, prices={JEV: PRICE})
    budget.check_limit()
    pay(budget, 600_000)
    budget.check_limit()
    pay(budget, 400_000)
    with caplog.at_level(logging.ERROR), pytest.raises(BudgetExhausted):
        budget.check_limit()
    assert "budget exhausted" in caplog.text
    # a new process sees the same spend
    with pytest.raises(BudgetExhausted):
        Budget(db, active=JEV, limit_usd=1.0, prices={JEV: PRICE}).check_limit()
    Budget(db, active=JEV, limit_usd=2.0, prices={JEV: PRICE}).check_limit()  # raising the limit resumes


def test_budget_announces_every_tenth_of_the_limit(db, caplog):
    budget = Budget(db, active=JEV, limit_usd=1.0, prices={JEV: PRICE})
    with caplog.at_level(NOTICE):
        pay(budget, 50_000)  # 5%: nothing
        pay(budget, 60_000)  # 11%: crosses 10%
        pay(budget, 250_000)  # 36%: crosses 20% and 30%, one line
    lines = [r.getMessage() for r in caplog.records if r.levelno == NOTICE]
    assert lines == ["jev spend: $0.110 of $1.00 (11%)", "jev spend: $0.360 of $1.00 (36%)"]


def test_no_limit_never_blocks(db):
    budget = Budget(db, active=JEV, limit_usd=None, prices={JEV: PRICE})
    pay(budget, 10_000_000)
    budget.check_limit()


def test_a_request_is_split_equally_between_the_subscriptions_it_checked(db):
    alice_flat, alice_bike, bob_flat = subscribe(db, 111), subscribe(db, 111), subscribe(db, 222)
    budget = Budget(db, active=JEV, limit_usd=None, prices={JEV: PRICE})
    pay(budget, 1_000, subscription_ids=[alice_flat, alice_bike, bob_flat])  # $0.001 = 1_000_000 nano-dollars
    pay(budget, 2_000, round=2, subscription_ids=[bob_flat])  # the photo round: only bob was unclear
    users = {row.user_id: row for row in budget.by_user()}
    assert users[111].nano_usd == 666_667  # two shares of three: 333_334 + 333_333
    assert users[222].nano_usd == 333_333 + 2_000_000
    assert (users[111].requests, users[222].requests) == (1, 2)
    assert budget.spent_usd() == pytest.approx(0.003)  # the shares add up to the requests exactly


def test_the_limit_counts_only_the_active_deciders_spend(db):
    prices = {JEV: 1.0, SUBQ: 0.5}
    budget = Budget(db, active=JEV, limit_usd=1.0, prices=prices)
    pay(budget, 1_000_000)  # Jev: $1 at $1 per million, the whole limit
    with pytest.raises(BudgetExhausted):
        budget.check_limit()
    subq = Budget(db, active=SUBQ, limit_usd=1.0, prices=prices)
    subq.check_limit()  # switching to SubQ starts from SubQ's own spend: none
    subq.record_request(
        source=SUBQ, subscription_ids=[1], round=2, questions=3, photos=1, input_tokens=1_000_000, output_tokens=0
    )
    assert subq.spent_usd() == pytest.approx(0.5)  # SubQ's own price
    assert subq.total_nano() == 1_500_000_000  # the ledger still holds both
    with pytest.raises(BudgetExhausted):
        Budget(db, active=JEV, limit_usd=1.0, prices=prices).check_limit()  # switching back finds Jev's spend


def test_period_requests_are_counted_per_decider(db):
    budget = Budget(db, active=SUBQ, limit_usd=None, prices={JEV: 1.0, SUBQ: 0.5})
    pay(budget, 1_000)
    for photos in (0, 2):
        budget.record_request(
            source=SUBQ,
            subscription_ids=[1],
            round=2 if photos else 1,
            questions=3,
            photos=photos,
            input_tokens=2_000,
            output_tokens=0,
        )
    jev, subq = budget.decider_requests(START, budget.mark())
    assert (jev.source, jev.requests, jev.input_tokens, jev.nano_usd) == (JEV, 1, 1_000, 1_000_000)
    assert (subq.source, subq.requests, subq.photo_requests, subq.photos, subq.nano_usd) == (SUBQ, 2, 1, 2, 2_000_000)


def test_a_new_price_applies_to_new_requests_only(db):
    pay(Budget(db, active=JEV, limit_usd=None, prices={JEV: 1.0}), 1_000_000)
    budget = Budget(db, active=JEV, limit_usd=None, prices={JEV: 3.0})
    assert budget.spent_usd() == pytest.approx(1.0)
    pay(budget, 1_000_000)
    assert budget.spent_usd() == pytest.approx(4.0)


def test_requests_from_before_the_ledger_count_toward_the_limit_once(db):
    conn = connect(db)
    conn.execute(
        "INSERT INTO jev_usage (at, round, questions, photos, input_tokens, output_tokens) "
        "VALUES ('2026-11-01 10:00:00', 1, 3, 0, 700000, 0), ('2026-11-02 10:00:00', 2, 1, 2, 300000, 0)"
    )
    conn.close()
    budget = Budget(db, active=JEV, limit_usd=1.0, prices={JEV: PRICE})
    assert budget.adopt_unledgered() == 2
    assert budget.adopt_unledgered() == 0
    with pytest.raises(BudgetExhausted):
        budget.check_limit()
    assert [(row.user_id, row.nano_usd) for row in budget.by_user()] == [(None, 1_000_000_000)]
    assert budget.by_user(since="2026-11-02 00:00:00")[0].nano_usd == 300_000_000


def test_a_preview_is_its_users_and_counts_as_its_deciders_request(db):
    budget = Budget(db, active=JEV, limit_usd=None, prices={JEV: 1.0})
    sub = subscribe(db, 42)
    pay(budget, 1_000, subscription_ids=(sub,))
    budget.record_request(
        source=JEV, subscription_ids=[0], round=1, questions=2, photos=0, input_tokens=3_000, output_tokens=0,
        preview_user=42,
    )  # fmt: skip
    budget.record_draft(user_id=42, model="m", input_tokens=1, output_tokens=1, nano_usd=7)

    [jev] = budget.decider_requests(START, budget.mark())
    assert (jev.requests, jev.nano_usd) == (2, 4_000_000)
    assert budget.decider_nano(JEV) == 4_000_000 and budget.total_nano(JEV) == 1_000_000
    assert budget.total_nano(PREVIEW) == 3_000_000
    charges = {(c.subscription_id, c.source): c.nano_usd for c in budget.charges(START, budget.mark())}
    assert charges == {(sub, None): 1_000_000, (None, PREVIEW): 3_000_000, (None, DRAFT): 7}
    assert budget.adopt_unledgered() == 0
