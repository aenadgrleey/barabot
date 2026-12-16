"""`SystemOneDecider`: a `Decider` on a System One decision API.

TypeSafe Jev and SubQ Snap serve the same API: `POST /v1/systemone` with a
state, named `noul` and `choice` questions, and answers with probabilities.
`typesafe_sdk` speaks it to both; the providers differ in base URL, model,
how photos travel, and their limits. Those differences live in the
subclasses `jev.JevDecider` and `subq.SubqDecider`.

Every question is about the message alone, never about the subscriber:

- one `noul` per unique author role, AUTHOR_PROMPT. Its optional "false"
  description is the subscription's `author_not`, the mirror role; without
  it the model confuses roles that share a topic, such as landlord and
  tenant. Identical roles of different subscriptions are asked once.
- one `choice` per subscription, QUERY_PROMPT, with FITS / DOES_NOT_FIT /
  UNCLEAR.
- one `noul` per term a subscription names and the message contains,
  TERM_PROMPT: the subscription's role with the term as its thing, and
  `author_not` as the "false" description. Asked once per role and term.

Prompt templates are English; the subscription texts inside them stay in
the subscriber's language. English and Russian templates scored the same.

Answers map onto `Decision` directly: the author noul is `author_p`, the
query choice is `choice`, and its probabilities give `p_fits`.

The wording comes from the barabot-jev-spike bench in agent-home
.experiments: on 25 messages x 14 subscriptions Jev made no errors, and the
"false" description was what separated roles.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any, ClassVar, NamedTuple

from typesafe_sdk import (
    AsyncTypeSafeClient,
    Choice,
    Noul,
    NoulCriteria,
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
    UNCLEAR,
    DeciderUnavailable,
    Decision,
    PhotosRejected,
    Subscription,
    named_terms,
)

log = logging.getLogger(__name__)

# Prompts. "{author}" and "{query}" are the subscriber's own words.
AUTHOR_PROMPT = "The message author {author}"
QUERY_PROMPT = "The message fits this request: {query}"
# Names the term first and takes only the side from the role: on Jev, "does this, with {term} as the
# thing: {author}" got 0.5 on a buyer's "куплю аксикуб" against 0.77 here (bench/matching).
TERM_PROMPT = "The message is about {term}, and its author is on the same side of the deal as this role: {author}"

# Description of the unclear option of the query choice.
UNCLEAR_DESCRIPTION = "not enough information to decide"

# Changes whenever a prompt above does; part of every Decision.decider.
PROMPT_HASH = hashlib.sha256(
    f"{AUTHOR_PROMPT}\n{QUERY_PROMPT}\n{UNCLEAR_DESCRIPTION}\n{TERM_PROMPT}".encode()
).hexdigest()[:8]

# 429, 5xx and network failures; both providers say to retry them with backoff.
TRANSIENT_ERRORS = (TypeSafeRateLimitError, TypeSafeInternalServerError, TypeSafeAPIConnectionError)
REJECTED_IMAGES = (TypeSafeBadRequestError, TypeSafeUnprocessableEntityError)


class Questions(NamedTuple):
    questions: dict
    author_key: dict[int, str]  # subscription id -> its author question
    term_keys: dict[int, list[str]]  # subscription id -> its term questions, for the terms the message names


def build_questions(subscriptions: Sequence[Subscription], limit: int, text: str = "") -> Questions:
    """Questions for one request about `text`."""
    questions: dict = {}
    role_keys: dict[tuple[str, str | None], str] = {}
    author_key: dict[int, str] = {}
    term_question_keys: dict[tuple[str, str | None, str], str] = {}
    term_keys: dict[int, list[str]] = {}
    for sub in subscriptions:
        role = (sub.author, sub.author_not)
        if role not in role_keys:
            role_keys[role] = f"author_{len(role_keys)}"
            criteria: NoulCriteria | None = {"false": sub.author_not} if sub.author_not else None
            questions[role_keys[role]] = Noul(instructions=AUTHOR_PROMPT.format(author=sub.author), criteria=criteria)
        author_key[sub.id] = role_keys[role]
        questions[f"sub_{sub.id}"] = Choice(
            instructions=QUERY_PROMPT.format(query=sub.query),
            criteria={FITS: None, DOES_NOT_FIT: None, UNCLEAR: UNCLEAR_DESCRIPTION},
        )
        for term in named_terms(text, sub.terms):
            asked = (sub.author, sub.author_not, term)
            if asked not in term_question_keys:
                term_question_keys[asked] = f"term_{len(term_question_keys)}"
                criteria = {"false": sub.author_not} if sub.author_not else None
                questions[term_question_keys[asked]] = Noul(
                    instructions=TERM_PROMPT.format(term=term, author=sub.author), criteria=criteria
                )
            term_keys.setdefault(sub.id, []).append(term_question_keys[asked])
    if len(questions) > limit:
        raise ValueError(f"{len(questions)} questions exceed the limit of {limit} per request")
    return Questions(questions, author_key, term_keys)


def read_decisions(
    answers, subscriptions: Sequence[Subscription], asked: Questions, round: int, decider: str = ""
) -> list[Decision]:
    decisions = []
    for sub in subscriptions:
        choice = answers.choices[f"sub_{sub.id}"]
        p_fits = choice.probabilities.get(FITS, 0.0)  # {option: probability}
        decisions.append(
            Decision(
                subscription_id=sub.id,
                author_p=answers.nouls[asked.author_key[sub.id]].noul,
                choice=choice.choice,
                confidence=choice.confidence,
                round=round,
                p_fits=p_fits,
                decider=decider,
                term_p=max((answers.nouls[k].noul for k in asked.term_keys.get(sub.id, ())), default=0.0),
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
    images: ClassVar[ImageSpec]
    max_questions: ClassVar[int]

    def __init__(self, client: AsyncTypeSafeClient, budget: Budget, model: str) -> None:
        self._client = client
        self._budget = budget
        self._model = model

    @property
    def name(self) -> str:
        """source/model#prompt, such as jev/jev-latest#1a2b3c4d."""
        return f"{self.source}/{self._model}#{PROMPT_HASH}"

    def _request(self, text: str, photos: Sequence[Path]) -> dict[str, Any]:
        """Keyword arguments of `system_one` besides the questions and the model."""
        raise NotImplementedError

    async def decide(
        self, text: str, subscriptions: Sequence[Subscription], photos: Sequence[Path] = ()
    ) -> list[Decision]:
        if not subscriptions:
            return []
        asked = build_questions(subscriptions, self.max_questions, text)
        photos = list(photos)
        if len(photos) > self.images.max_images:
            # Counted in docs/tech-debt.md: how often albums exceed the limit.
            log.info("Sending %d of %d photos to %s", self.images.max_images, len(photos), self.source)
            photos = photos[: self.images.max_images]
        round = 2 if photos else 1
        request = self._request(text, photos)
        await self._budget.check_limit_async()  # raises BudgetExhausted
        try:
            answers = await self._client.system_one(questions=asked.questions, model=self._model, **request)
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
            len(asked.questions),
            len(photos),
            input_tokens,
        )
        await self._budget.record_request_async(
            source=self.source,
            subscription_ids=[sub.id for sub in subscriptions],
            round=round,
            questions=len(asked.questions),
            photos=len(photos),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
        return read_decisions(answers, subscriptions, asked, round=round, decider=self.name)

    async def aclose(self) -> None:
        await self._client.aclose()
