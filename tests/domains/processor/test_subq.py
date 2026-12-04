"""SubqDecider: what goes over the wire to SubQ Snap, and what it costs."""

import asyncio
import base64
import json
from pathlib import Path

import httpx2
import pytest

from barabot.core.db import migrate
from barabot.domains.budget import JEV, START, SUBQ, Budget
from barabot.domains.processor.matching import Decision, Subscription
from barabot.domains.processor.subq import BASE_URL, MAX_QUESTIONS, MODEL, SUBQ_IMAGES, SubqDecider, make_client
from barabot.domains.processor.systemone import PROMPT_HASH
from tests.domains.processor.test_jev import RENT, RENT_2, FakeClient

NAME = f"subq/{MODEL}#{PROMPT_HASH}"


@pytest.fixture
def budget(tmp_path: Path) -> Budget:
    db = tmp_path / "barabot.sqlite"
    migrate(db)
    return Budget(db, active=SUBQ, limit_usd=1.0, prices={JEV: 1.0, SUBQ: 0.5})


def test_text_round_sends_text_only_and_is_charged_at_the_subq_price(budget):
    client = FakeClient()
    decisions = asyncio.run(SubqDecider(client, budget).decide("Сдаю 2+kk", [RENT, RENT_2]))
    assert decisions[0] == Decision(1, 0.97, "fits", 0.8, 1, p_fits=0.8, decider=NAME)
    request = client.requests[0]
    assert (request["state"], request["model"], request["body"]) == ({"text": "Сдаю 2+kk"}, MODEL, None)
    # FakeClient reports 500 input tokens: $0.00025 at $0.5 per million, half each
    charges = budget.charges(START, budget.mark())
    assert sorted((c.subscription_id, c.nano_usd) for c in charges) == [(1, 125_000), (2, 125_000)]


def test_photos_go_as_base64_images_beside_the_state(tmp_path: Path, budget):
    client = FakeClient()
    photos = []
    for i in range(SUBQ_IMAGES.max_images + 1):
        photos.append(tmp_path / f"{i}-x.jpg")
        photos[-1].write_bytes(b"jpeg %d" % i)
    asyncio.run(SubqDecider(client, budget).decide("Сдаю", [RENT_2], photos))
    request = client.requests[0]
    assert request["state"] == {"text": "Сдаю"}
    images = request["body"]["images"]
    assert len(images) == SUBQ_IMAGES.max_images
    assert images[0] == {"mediaType": "image/jpeg", "base64": base64.b64encode(b"jpeg 0").decode()}


def test_more_questions_than_subq_takes_are_refused_before_the_request(budget):
    client = FakeClient()
    subs = [Subscription(i, f"роль {i}", None, "q") for i in range(MAX_QUESTIONS // 2 + 1)]
    with pytest.raises(ValueError, match="limit of 128"):
        asyncio.run(SubqDecider(client, budget).decide("Сдаю", subs))
    assert client.requests == []


def test_the_client_posts_uncompressed_json_to_subq(tmp_path: Path):
    """The real SDK client: the URL, auth and body SubQ's Decisions API documents."""
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        answers = {
            "author_0": {"type": "noul", "noul": 0.9},
            "sub_1": {
                "type": "choice",
                "choice": "fits",
                "confidence": 0.9,
                "probabilities": {"fits": 0.9, "does_not_fit": 0.05, "unclear": 0.05},
            },
        }
        body = {"model": MODEL, "answers": answers, "usage": {"input_tokens": 300, "output_tokens": 0}}
        return httpx2.Response(200, json=body)

    client = make_client("subq-key", transport=httpx2.MockTransport(handler))
    db = tmp_path / "barabot.sqlite"
    migrate(db)
    photo = tmp_path / "1-x.jpg"
    photo.write_bytes(b"jpeg")
    decisions = asyncio.run(
        SubqDecider(client, Budget(db, active=SUBQ, limit_usd=None, prices={SUBQ: 0.04})).decide(
            "Сдаю", [RENT], [photo]
        )
    )
    assert decisions == [Decision(1, 0.9, "fits", 0.9, 2, p_fits=0.9, decider=NAME)]
    request = seen[0]
    assert str(request.url) == f"{BASE_URL}/v1/systemone"
    assert request.headers["Authorization"] == "Bearer subq-key"
    assert "Content-Encoding" not in request.headers
    body = json.loads(request.content)
    assert body["model"] == MODEL
    assert body["state"] == {"text": "Сдаю"}
    assert body["images"] == [{"mediaType": "image/jpeg", "base64": base64.b64encode(b"jpeg").decode()}]
    assert set(body["questions"]) == {"author_0", "sub_1"}
