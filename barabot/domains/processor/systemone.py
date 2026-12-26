"""`SystemOneDecider`: a `Decider` on a System One decision API.

TypeSafe Jev and SubQ Snap serve the same API: `POST /v1/systemone` with a
state, named `noul` and `choice` questions, and answers with probabilities.
`typesafe_sdk` speaks it to both; the providers differ in base URL, model,
how photos travel, their limits and their prompts. Those differences live in the
subclasses `jev.JevDecider` and `subq.SubqDecider`.

Every question is about the message alone, never about the subscriber:

- one `noul` per unique author role, `Prompts.author`. Its optional "false"
  description is the subscription's `author_not`, the mirror role; without
  it the model confuses roles that share a topic, such as landlord and
  tenant. Identical roles of different subscriptions are asked once.
- one `choice` per subscription, `Prompts.query`, with FITS / DOES_NOT_FIT /
  UNCLEAR.

Each model has its own `Prompts`, tuned on that model and kept in its module:
`jev.JEV_PROMPTS`, `subq.SNAP_PROMPTS`. There is no shared default, so tuning
one model never changes another. Prompt templates are English; the subscription texts inside them stay in
the subscriber's language. English and Russian templates scored the same.

Answers map onto `Decision` directly: the author noul is `author_p`, the
query choice is `choice`, and its probabilities give `p_fits`.

In the barabot-jev-spike bench (agent-home .experiments) the "false"
description was what separated roles.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from typesafe_sdk import (
    AsyncTypeSafeClient,
    Choice,
    Noul,
    NoulCriteria,
    SystemOneResponse,
    TypeSafeAPIConnectionError,
    TypeSafeBadRequestError,
    TypeSafeInternalServerError,
    TypeSafeRateLimitError,
    TypeSafeUnprocessableEntityError,
)

from barabot.core.images import ImageSpec
from barabot.domains.budget import Budget
from barabot.domains.processor.matching import (
    DOES_NOT_FIT,
    FITS,
    FITS_MIN,
    UNCLEAR,
    DeciderUnavailable,
    Decision,
    PhotosRejected,
    Subscription,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Prompts:
    """The wording of one model's questions."""

    author: str  # template with "{author}", the subscriber's own words
    query: str  # template with "{query}", the subscriber's own words
    unclear: str  # description of the UNCLEAR option of the query choice

    @property
    def hash(self) -> str:
        """Changes whenever a prompt does; part of every Decision.decider."""
        return hashlib.sha256(f"{self.author}\n{self.query}\n{self.unclear}".encode()).hexdigest()[:8]


# 429, 5xx and network failures; both providers say to retry them with backoff.
TRANSIENT_ERRORS = (TypeSafeRateLimitError, TypeSafeInternalServerError, TypeSafeAPIConnectionError)
REJECTED_IMAGES = (TypeSafeBadRequestError, TypeSafeUnprocessableEntityError)


def build_questions(subscriptions: Sequence[Subscription], limit: int, prompts: Prompts) -> tuple[dict, dict[int, str]]:
    """Questions for one request, and the author question each subscription uses."""
    questions: dict = {}
    role_keys: dict[tuple[str, str | None], str] = {}
    author_key: dict[int, str] = {}
    for sub in subscriptions:
        role = (sub.author, sub.author_not)
        if role not in role_keys:
            role_keys[role] = f"author_{len(role_keys)}"
            criteria: NoulCriteria | None = {"false": sub.author_not} if sub.author_not else None
            questions[role_keys[role]] = Noul(instructions=prompts.author.format(author=sub.author), criteria=criteria)
        author_key[sub.id] = role_keys[role]
        questions[f"sub_{sub.id}"] = Choice(
            instructions=prompts.query.format(query=sub.query),
            criteria={FITS: None, DOES_NOT_FIT: None, UNCLEAR: prompts.unclear},
        )
    if len(questions) > limit:
        raise ValueError(f"{len(questions)} questions exceed the limit of {limit} per request")
    return questions, author_key


def read_decisions(
    answers,
    subscriptions: Sequence[Subscription],
    author_key: dict[int, str],
    round: int,
    decider: str = "",
    fits_min: float = FITS_MIN,
) -> list[Decision]:
    decisions = []
    for sub in subscriptions:
        choice = answers.choices[f"sub_{sub.id}"]
        p_fits = choice.probabilities.get(FITS, 0.0)  # {option: probability}
        decisions.append(
            Decision(
                subscription_id=sub.id,
                author_p=answers.nouls[author_key[sub.id]].noul,
                choice=choice.choice,
                confidence=choice.confidence,
                round=round,
                p_fits=p_fits,
                decider=decider,
                fits_min=fits_min,
            )
        )
    return decisions


class SystemOneDecider:
    """One request per call: text only, or text with photos (at most `images.max_images`).

    Every request passes the budget's limit first and is charged to the subscriptions it checked after,
    under the subclass's `source`.
    """

    source: ClassVar[str]  # the spend ledger's source, also the name in logs
    price_per_m_input: ClassVar[float]  # USD per million input tokens; neither provider bills output
    image_price_per_m_input: ClassVar[float]  # the same for the input tokens of photos
    images: ClassVar[ImageSpec]
    max_questions: ClassVar[int]
    prompts: ClassVar[Prompts]
    fits_min: ClassVar[float] = FITS_MIN  # P(fits) a match needs

    def __init__(self, client: AsyncTypeSafeClient, budget: Budget, model: str) -> None:
        self._client = client
        self._budget = budget
        self._model = model

    @property
    def name(self) -> str:
        """source/model#prompt, such as jev/jev-latest#1a2b3c4d."""
        return f"{self.source}/{self._model}#{self.prompts.hash}"

    def _request(self, text: str, photos: Sequence[Path]) -> dict[str, Any]:
        """Keyword arguments of `system_one` besides the questions and the model."""
        raise NotImplementedError

    def _image_tokens(self, answers: SystemOneResponse) -> int:
        """How many of a photo request's input tokens came from the photos; 0 when they cost the same as text."""
        return 0

    async def decide(
        self, text: str, subscriptions: Sequence[Subscription], photos: Sequence[Path] = ()
    ) -> list[Decision]:
        if not subscriptions:
            return []
        questions, author_key = build_questions(subscriptions, self.max_questions, self.prompts)
        photos = list(photos)
        if len(photos) > self.images.max_images:
            # Counted in docs/tech-debt.md: how often albums exceed the limit.
            log.info("Sending %d of %d photos to %s", self.images.max_images, len(photos), self.source)
            photos = photos[: self.images.max_images]
        round = 2 if photos else 1
        request = self._request(text, photos)
        await self._budget.check_limit_async()  # raises BudgetExhausted
        try:
            answers = await self._client.system_one(questions=questions, model=self._model, **request)
        except TRANSIENT_ERRORS as exc:
            raise DeciderUnavailable(f"{self.source}: {exc}") from exc
        except REJECTED_IMAGES as exc:
            if not photos:
                raise
            raise PhotosRejected(f"{self.source}: {exc}") from exc
        usage = answers.usage
        # The SDK types token counts as optional; a missing count must not
        # break matching, but the spend limit would undercount, so say so.
        input_tokens, output_tokens = usage.input_tokens or 0, usage.output_tokens or 0
        if usage.input_tokens is None:
            log.warning("%s response without input token count; the spend limit misses this request", self.source)
        log.info(
            "%s round %d: %d questions, %d photos, %d input tokens",
            self.source,
            round,
            len(questions),
            len(photos),
            input_tokens,
        )
        await self._budget.record_request_async(
            source=self.source,
            subscription_ids=[sub.id for sub in subscriptions],
            round=round,
            questions=len(questions),
            photos=len(photos),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            image_tokens=self._image_tokens(answers) if photos else 0,
        )
        return read_decisions(
            answers, subscriptions, author_key, round=round, decider=self.name, fits_min=self.fits_min
        )

    async def aclose(self) -> None:
        await self._client.aclose()
