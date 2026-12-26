"""What a decider answers, and what the processor needs from one.

A decider takes a message's text, optionally its photos, and the
subscriptions of its chat, and answers each subscription with a
`Decision`: how likely the author has the subscription's role, and
whether the message fits its query. `ListingProcessor` talks only to the
`Decider` protocol below; `__main__` picks the implementation, such as
`barabot.domains.processor.jev.JevDecider`.

A subscription matches when its author role is at least AUTHOR_MIN and its
query answer is "fits" with P(fits) at least FITS_MIN. "unclear" with a
passing role means the text was not enough; the processor asks again with
photos.

A subscription may also name terms: words the subscriber cares about that
the model may not know, such as a brand ("Axicube"). When a message names a
term, the decider asks whether the author does what the subscription's role
says with that term, and a yes of at least AUTHOR_MIN is a match whatever
the query answer. The model can judge "sells Axicube" without knowing what
Axicube is; it cannot judge "sells a goniometer" from it.

A decider reports failures through the two exceptions below, so the
processor never sees a provider's SDK errors:

- `DeciderUnavailable`: worth retrying, such as a rate limit or an outage.
- `PhotosRejected`: the provider refused the photos; the text answers stand.

`BudgetExhausted` from the budget passes through unchanged.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from barabot.core.images import ImageSpec

# Options of the query answer.
FITS = "fits"
DOES_NOT_FIT = "does_not_fit"
UNCLEAR = "unclear"

AUTHOR_MIN = 0.6  # author probability needed for a match
# Jev picks the most likely option even when it is unsure. On two real chats
# every match below 0.65 was false (adult trousers as kids' clothes, a T-shirt
# as headphones) and answers near 0.5 flip between runs. Matches store the raw
# probabilities, so this threshold can be re-tuned offline on collected data.
FITS_MIN = 0.65


@dataclass(frozen=True)
class Subscription:
    id: int
    author: str
    author_not: str | None
    query: str
    revision: int = 1  # of the text above; saved with each decision
    terms: tuple[str, ...] = ()


@dataclass(frozen=True)
class Decision:
    subscription_id: int
    author_p: float
    choice: str  # FITS | DOES_NOT_FIT | UNCLEAR
    confidence: float
    round: int  # 1: text only, 2: text and photos
    p_fits: float = 1.0  # probability of the FITS option; default for steps recorded before it existed
    # Which model answered, as source/model#prompt (see systemone.SystemOneDecider.name),
    # saved in matches.decider. Part of the step's output, so a run recovered after
    # a deploy keeps the name of the decider that actually answered.
    decider: str = ""
    # The highest answer to the term questions; 0 when the message names none of the terms.
    term_p: float = 0.0

    @property
    def matched(self) -> bool:
        by_query = self.author_p >= AUTHOR_MIN and self.choice == FITS and self.p_fits >= FITS_MIN
        return by_query or self.term_p >= AUTHOR_MIN

    @property
    def needs_photos(self) -> bool:
        return self.author_p >= AUTHOR_MIN and self.choice == UNCLEAR and not self.matched


class DeciderUnavailable(Exception):
    """A transient provider failure; the processor retries the step."""


class PhotosRejected(Exception):
    """The provider refused the photos of a request."""


class Decider(Protocol):
    @property
    def images(self) -> ImageSpec:
        """Which photo sizes the scraper should download for this decider, and how many it sends."""
        ...

    async def decide(
        self, text: str, subscriptions: Sequence[Subscription], photos: Sequence[Path] = ()
    ) -> list[Decision]:
        """One answer per subscription, in order. Raises DeciderUnavailable, PhotosRejected, BudgetExhausted."""
        ...

    async def aclose(self) -> None: ...


_ENDINGS = "аеёиоуыэюяйь"  # Russian endings that inflect away: "линза" is "линзой" in a message


def _norm(text: str) -> str:
    return text.lower().replace("ё", "е")


def named_terms(text: str, terms: Sequence[str]) -> list[str]:
    """The terms a message names, ignoring case and a Russian inflected ending."""
    found = _norm(text)
    named = []
    for term in terms:
        stem = _norm(term).strip()
        if len(stem) > 4 and stem[-1] in _ENDINGS:
            stem = stem[:-1]
        if stem and stem in found:
            named.append(term)
    return named


def is_transient(exc: BaseException) -> bool:
    return isinstance(exc, DeciderUnavailable)
