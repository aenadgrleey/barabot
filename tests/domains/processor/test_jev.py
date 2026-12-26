"""System One questions and answers, and JevDecider, against real SDK response models."""

import asyncio
from pathlib import Path

import pytest
from typesafe_sdk import Image, SystemOneResponse

from barabot.core.db import migrate
from barabot.domains.budget import JEV, START, Budget, BudgetExhausted
from barabot.domains.processor.jev import IMAGES_HEADER, JEV_IMAGES, MAX_QUESTIONS, JevDecider
from barabot.domains.processor.matching import (
    DeciderUnavailable,
    Decision,
    PhotosRejected,
    Subscription,
    is_transient,
)
from barabot.domains.processor.systemone import PROMPT_HASH, build_questions

RENT = Subscription(1, "сдаёт жильё", "ищет жильё, продаёт что-то или пишет о другом", "квартира с балконом")
RENT_2 = Subscription(2, "сдаёт жильё", "ищет жильё, продаёт что-то или пишет о другом", "квартира у метро")
OUTAGE = Subscription(3, "сообщает об отключении", None, "вода на Žižkov")


def dump(question) -> dict:
    return question.model_dump(mode="json", exclude_none=True, exclude_unset=True)


def test_identical_author_roles_are_asked_once():
    questions, author_key, _ = build_questions([RENT, RENT_2, OUTAGE], MAX_QUESTIONS)
    assert list(questions) == ["author_0", "sub_1", "sub_2", "author_1", "sub_3"]
    assert author_key == {1: "author_0", 2: "author_0", 3: "author_1"}


def test_author_not_becomes_the_false_description_only_when_given():
    questions, _, _ = build_questions([RENT, OUTAGE], MAX_QUESTIONS)
    assert dump(questions["author_0"]) == {
        "instructions": "The message author сдаёт жильё",
        "criteria": {"false": "ищет жильё, продаёт что-то или пишет о другом"},
    }
    assert dump(questions["author_1"]) == {"instructions": "The message author сообщает об отключении"}


def test_subscription_question_is_the_query_with_three_options():
    questions, _, _ = build_questions([RENT], MAX_QUESTIONS)
    assert dump(questions["sub_1"]) == {
        "instructions": "The message fits this request: квартира с балконом",
        "criteria": {"fits": None, "does_not_fit": None, "unclear": "not enough information to decide"},
    }


GONIOMETER = Subscription(
    4, "продаёт угломер", "ищет или покупает угломер", "угломер", terms=("угломер", "Axicube", "аксикуб")
)
GONIOMETER_2 = Subscription(5, "продаёт угломер", "ищет или покупает угломер", "цифровой угломер", terms=("Axicube",))


def test_terms_are_asked_only_when_the_message_names_them():
    asked = build_questions([GONIOMETER], MAX_QUESTIONS, "Продам К03, Axicube Shift в комплекте")
    assert list(asked.questions) == ["author_0", "sub_4", "term_0"]
    assert dump(asked.questions["term_0"]) == {
        "instructions": "The message is about Axicube, and its author is on the same side of the deal as this role: "
        "продаёт угломер",
        "criteria": {"false": "ищет или покупает угломер"},
    }
    assert asked.term_keys == {4: ["term_0"]}
    assert build_questions([GONIOMETER], MAX_QUESTIONS, "Продам К03 с камнями").term_keys == {}


def test_a_term_shared_by_one_role_is_asked_once():
    asked = build_questions([GONIOMETER, GONIOMETER_2], MAX_QUESTIONS, "Продам аксикуб и Axicube")
    assert [k for k in asked.questions if k.startswith("term_")] == ["term_0", "term_1"]
    assert asked.term_keys == {4: ["term_0", "term_1"], 5: ["term_0"]}


def test_too_many_questions_are_refused_before_the_request():
    subs = [Subscription(i, f"роль {i}", None, "q") for i in range(MAX_QUESTIONS // 2 + 1)]
    with pytest.raises(ValueError, match="limit of 400"):
        build_questions(subs, MAX_QUESTIONS)


class FakeClient:
    def __init__(self):
        self.requests = []

    async def system_one(self, *, state, questions, model, extra_headers=None, extra_body=None):
        self.requests.append(
            {"state": state, "questions": questions, "model": model, "headers": extra_headers, "body": extra_body}
        )
        answers = {"author_0": {"type": "noul", "noul": 0.97}}
        for name in questions:
            if name.startswith("sub_"):
                answers[name] = {
                    "type": "choice",
                    "choice": "fits" if name == "sub_1" else "unclear",
                    "confidence": 0.8,
                    "probabilities": {"fits": 0.8, "does_not_fit": 0.1, "unclear": 0.1},
                }
        return SystemOneResponse.model_validate(
            {"model": "jev-1.14.0", "answers": answers, "usage": {"input_tokens": 500, "output_tokens": 0}}
        )

    async def aclose(self):
        pass


@pytest.fixture
def budget(tmp_path: Path) -> Budget:
    db = tmp_path / "barabot.sqlite"
    migrate(db)
    return Budget(db, active=JEV, limit_usd=1.0, prices={JEV: 1.0})


def test_every_request_is_charged_to_the_subscriptions_it_checked(budget):
    asyncio.run(JevDecider(FakeClient(), budget).decide("Сдаю 2+kk", [RENT, RENT_2]))
    charges = budget.charges(START, budget.mark())
    # FakeClient reports 500 input tokens: $0.0005 at $1 per million, half each
    assert sorted((c.subscription_id, c.nano_usd) for c in charges) == [(1, 250_000), (2, 250_000)]


def test_an_exhausted_budget_stops_requests(budget):
    budget.record_request(
        source=JEV, subscription_ids=[1], round=1, questions=1, photos=0, input_tokens=1_000_000, output_tokens=0
    )
    client = FakeClient()
    with pytest.raises(BudgetExhausted):
        asyncio.run(JevDecider(client, budget).decide("Сдаю", [RENT]))
    assert client.requests == []


def test_text_round_sends_text_only_and_reads_answers(budget):
    client = FakeClient()
    decisions = asyncio.run(JevDecider(client, budget).decide("Сдаю 2+kk", [RENT, RENT_2]))
    name = f"jev/jev-latest#{PROMPT_HASH}"
    assert decisions == [
        Decision(1, 0.97, "fits", 0.8, 1, p_fits=0.8, decider=name),
        Decision(2, 0.97, "unclear", 0.8, 1, p_fits=0.8, decider=name),
    ]
    request = client.requests[0]
    assert request["state"] == {"text": "Сдаю 2+kk"}
    assert request["headers"] is None


def test_photo_round_sends_images_with_the_opt_in_header(tmp_path: Path, budget):
    client = FakeClient()
    photo = tmp_path / "1-x.jpg"
    photo.write_bytes(b"jpeg")
    decisions = asyncio.run(JevDecider(client, budget).decide("Сдаю", [RENT_2], [photo]))
    assert decisions == [Decision(2, 0.97, "unclear", 0.8, 2, p_fits=0.8, decider=f"jev/jev-latest#{PROMPT_HASH}")]
    request = client.requests[0]
    assert request["headers"] == IMAGES_HEADER
    assert [type(p) for p in request["state"]["photos"]] == [Image]


def test_photos_beyond_the_jev_limit_are_not_sent(tmp_path: Path, budget):
    client = FakeClient()
    photos = []
    for i in range(JEV_IMAGES.max_images + 2):
        photos.append(tmp_path / f"{i}-x.jpg")
        photos[-1].write_bytes(b"jpeg")
    asyncio.run(JevDecider(client, budget).decide("Сдаю", [RENT], photos))
    assert len(client.requests[0]["state"]["photos"]) == JEV_IMAGES.max_images


def test_no_subscriptions_no_request(budget):
    client = FakeClient()
    assert asyncio.run(JevDecider(client, budget).decide("Сдаю", [])) == []
    assert client.requests == []


class FailingClient(FakeClient):
    def __init__(self, exc):
        super().__init__()
        self.exc = exc

    async def system_one(self, **request):
        raise self.exc


def test_transient_jev_errors_become_retryable(budget):
    import httpx2
    from typesafe_sdk import TypeSafeAuthenticationError, TypeSafeRateLimitError

    rate_limited = FailingClient(TypeSafeRateLimitError(429, None, httpx2.Headers()))
    with pytest.raises(DeciderUnavailable) as caught:
        asyncio.run(JevDecider(rate_limited, budget).decide("Сдаю", [RENT]))
    assert is_transient(caught.value)
    unauthorized = FailingClient(TypeSafeAuthenticationError(401, None, httpx2.Headers()))
    with pytest.raises(TypeSafeAuthenticationError) as caught:
        asyncio.run(JevDecider(unauthorized, budget).decide("Сдаю", [RENT]))
    assert not is_transient(caught.value)


def test_a_bad_request_with_photos_is_a_photo_rejection(tmp_path: Path, budget):
    import httpx2
    from typesafe_sdk import TypeSafeBadRequestError

    photo = tmp_path / "1-x.jpg"
    photo.write_bytes(b"jpeg")
    bad = TypeSafeBadRequestError(400, {"detail": "image rejected"}, httpx2.Headers())
    with pytest.raises(PhotosRejected):
        asyncio.run(JevDecider(FailingClient(bad), budget).decide("Сдаю", [RENT], [photo]))
    with pytest.raises(TypeSafeBadRequestError):
        asyncio.run(JevDecider(FailingClient(bad), budget).decide("Сдаю", [RENT]))
