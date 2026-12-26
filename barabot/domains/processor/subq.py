"""`SubqDecider`: the System One decider on Subquadratic's SubQ Snap.

SubQ's Decisions API (docs.subq.ai/endpoints/decisions-api) is the same
`POST /v1/systemone` as Jev, with Bearer auth and the same question and
answer shapes, so the TypeSafe SDK talks to it with SubQ's base URL.
Four differences matter here:

- Each subscription gets a request of its own. Snap's answer to one question
  depends on the others in the request and on their order: one post selling
  jeans was "unclear" (P(fits) 0.17) for "ножницы" asked alone and "fits"
  (0.75) asked after "монитор 4K". On 324 listings of 2 or 3 subscriptions
  that changed 2 of 816 answers and cost 1.6 to 1.8 times the tokens; Snap
  has no cached input price. Jev does not need this.
- Photos go in a top-level `images` array as base64 with a media type, not
  in the state. The SDK has no field for that, so they travel in
  `extra_body`.
- Tokens of photos cost twice as much as text. The response counts them in
  `usage.input_tokens_details.multimodal_tokens.image`, which the SDK's
  `Usage` drops, so they are read from the raw response. Most responses leave
  the count out (2026-12-26); then the whole request is charged as photos,
  which overstates it by its text, about a tenth of a 4-photo request.
- At most 128 questions per request, against Jev's 400.

Request compression is off: SubQ does not document zstd bodies.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import mimetypes
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx2
from typesafe_sdk import AsyncTypeSafeClient, SystemOneResponse

from barabot.core.images import ImageSpec
from barabot.domains.budget import SUBQ, Budget
from barabot.domains.processor.matching import Decision, Subscription
from barabot.domains.processor.systemone import Prompts, SystemOneDecider

log = logging.getLogger(__name__)

BASE_URL = "https://api.subq.ai"  # the SDK appends /v1/systemone
MODEL = "subq-snap-1.3"  # pinned; the alias subq-snap-latest moves. SubQ deprecated 1.2, shutdown date 2026-12-07
MAX_QUESTIONS = 128
# Lower than Jev's FITS_MIN: on the real posts of bench/matcher 0.65 misses 2 of 30 matches,
# 0.5 misses 1, and both let the same 3 wrong ones through.
SNAP_FITS_MIN = 0.5
# Tuned on bench/matcher. With Jev's shorter query prompt Snap doubted an item sold inside a set: scissors in a
# sewing kit got P(fits) 0.53 from the text and 0.32 "does_not_fit" from the photos.
# This wording gives 0.95 and 0.79.
SNAP_PROMPTS = Prompts(
    author="The message author {author}",
    query="The message fits this request, even if the item is one of several or part of a set: {query}",
    unclear="not enough information to decide",
)
# USD, list prices from the docs.subq.ai models page; output is free. SubQ halves
# both until 2026-12-27 23:59 PST, so spend recorded before then is overstated.
PRICE_PER_M_INPUT = 0.04
IMAGE_PRICE_PER_M_INPUT = 0.08

# SubQ states no side or pixel minimum, only bytes: 4 MiB per image, 8 MiB in
# total, 4 images; it suggests downscaling above about 1.6 megapixels. The
# 800 px target is Jev's, kept so the two models see the same photos.
SUBQ_IMAGES = ImageSpec(
    min_side=1,
    max_side=4096,
    min_pixels=1,
    max_pixels=1_600_000,
    target_long_side=800,
    max_images=4,
)

MEDIA_TYPES = {"image/jpeg", "image/png", "image/webp"}


def make_client(api_key: str, transport: httpx2.AsyncBaseTransport | None = None) -> AsyncTypeSafeClient:
    """`transport` replaces the network, for tests."""
    return AsyncTypeSafeClient(api_key=api_key, base_url=BASE_URL, compression=False, transport=transport)


def encode_image(path: Path) -> dict[str, str]:
    media_type = mimetypes.guess_type(path.name)[0] or "image/jpeg"  # Telegram photos are JPEG
    if media_type not in MEDIA_TYPES:
        raise ValueError(f"SubQ accepts PNG, JPEG or WebP, not {media_type} ({path.name})")
    return {"mediaType": media_type, "base64": base64.b64encode(path.read_bytes()).decode("ascii")}


class SubqDecider(SystemOneDecider):
    source = SUBQ
    price_per_m_input = PRICE_PER_M_INPUT
    image_price_per_m_input = IMAGE_PRICE_PER_M_INPUT
    images = SUBQ_IMAGES
    max_questions = MAX_QUESTIONS
    prompts = SNAP_PROMPTS
    fits_min = SNAP_FITS_MIN

    def __init__(self, client: AsyncTypeSafeClient, budget: Budget, model: str = MODEL) -> None:
        super().__init__(client, budget, model)

    async def decide(
        self, text: str, subscriptions: Sequence[Subscription], photos: Sequence[Path] = ()
    ) -> list[Decision]:
        """One request per subscription, at the same time.

        If one fails the others still finish and are charged, then the first
        error is raised and the processor's retry asks all of them again.
        """
        ask = super().decide
        answers = await asyncio.gather(*(ask(text, [sub], photos) for sub in subscriptions), return_exceptions=True)
        decisions: list[Decision] = []
        for answer in answers:
            if isinstance(answer, BaseException):
                raise answer
            decisions += answer
        return decisions

    def _request(self, text: str, photos: Sequence[Path]) -> dict[str, Any]:
        if not photos:
            return {"state": {"text": text}}
        return {"state": {"text": text}, "extra_body": {"images": [encode_image(path) for path in photos]}}

    def _image_tokens(self, answers: SystemOneResponse) -> int:
        usage = answers.raw_http_response.json()["usage"]
        try:
            return int(usage["input_tokens_details"]["multimodal_tokens"]["image"])
        except (KeyError, TypeError):  # SubQ documents the breakdown as optional
            log.info("subq photo response without an image token count; charging all of it at the image price")
            return answers.usage.input_tokens or 0
