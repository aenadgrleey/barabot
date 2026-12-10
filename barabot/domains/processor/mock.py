"""`MockDecider`: answers from the query's words, with no model and no spend.

Stage mirrors prod's chats, so a real decider there would decide every
listing a second time and pay for it. With `DECIDER=mock` (develop only)
stage still runs the whole pipeline: listings, matches, notifications.
Only the answers are fake.

A subscription fits when every word of its query appears in the text,
compared by the first STEM letters, so "коляска" also finds "коляску".
The author role is not checked: every author passes. Photos are never asked
for, so the answer is always round 1.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from barabot.domains.processor.jev import JEV_IMAGES
from barabot.domains.processor.matching import DOES_NOT_FIT, FITS, Decision, Subscription

SOURCE = "mock"
NAME = "mock/keywords"
STEM = 5  # letters of a query word that must appear in the text
_WORD = re.compile(r"\w+")


def _stems(query: str) -> list[str]:
    return [w[:STEM] for w in _WORD.findall(query.casefold()) if len(w) >= 3]


def fits(text: str, query: str) -> bool:
    stems = _stems(query)
    folded = text.casefold()
    return bool(stems) and all(s in folded for s in stems)


def _decision(s: Subscription, fit: bool) -> Decision:
    return Decision(
        subscription_id=s.id,
        author_p=1.0,
        choice=FITS if fit else DOES_NOT_FIT,
        confidence=1.0,
        round=1,
        p_fits=1.0 if fit else 0.0,
        decider=NAME,
    )


class MockDecider:
    source = SOURCE
    price_per_m_input = 0.0
    images = JEV_IMAGES  # unused: stage mirrors photos, and this decider never looks at them

    async def decide(
        self,
        text: str,
        subscriptions: Sequence[Subscription],
        photos: Sequence[Path] = (),
        *,
        preview_user: int | None = None,
    ) -> list[Decision]:
        """Free, so a preview costs its user nothing either."""
        return [_decision(s, fits(text, s.query)) for s in subscriptions]

    async def aclose(self) -> None:
        return None
