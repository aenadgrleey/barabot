"""`JevDecider`: the System One decider on TypeSafe Jev.

Photos travel inside the state as SDK `Image`s, sent as multipart parts,
behind TypeSafe's opt-in header for images.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from typesafe_sdk import AsyncTypeSafeClient, Image

from barabot.core.images import ImageSpec
from barabot.domains.budget import JEV, Budget
from barabot.domains.processor.systemone import Prompts, SystemOneDecider

MODEL = "jev-latest"
IMAGES_HEADER = {"TypeSafe-Danger-Zone-Images": "true"}
MAX_QUESTIONS = 400  # Jev limit per request
# From public reports, not TypeSafe's docs; compare with the console now and then.
PRICE_PER_M_INPUT = 0.042

# On 25 hand-written messages x 14 subscriptions (barabot-jev-spike in agent-home
# .experiments) Jev made no errors with this wording. Not run on bench/matcher yet.
JEV_PROMPTS = Prompts(
    author="The message author {author}",
    query="The message fits this request: {query}",
    unclear="not enough information to decide",
)

# Jev's hard image limits (docs.typesafe.ai/images), and what we choose to send.
# 800 px is the size Telegram keeps as "x"; it measured ~1300 input tokens and
# was enough to read a printed ad. Both choices are open to experiment.
# JevDecider.images exposes it; barabot.__main__ hands it to the scraper's
# photo downloader, so the scraper fetches what this decider wants without
# knowing about it.
JEV_IMAGES = ImageSpec(
    min_side=280,
    max_side=1568,
    min_pixels=78_400,
    max_pixels=2_458_624,
    target_long_side=800,
    max_images=4,
)


class JevDecider(SystemOneDecider):
    source = JEV
    price_per_m_input = PRICE_PER_M_INPUT
    image_price_per_m_input = PRICE_PER_M_INPUT
    images = JEV_IMAGES
    max_questions = MAX_QUESTIONS
    prompts = JEV_PROMPTS

    def __init__(self, client: AsyncTypeSafeClient, budget: Budget, model: str = MODEL) -> None:
        super().__init__(client, budget, model)

    def _request(self, text: str, photos: Sequence[Path]) -> dict[str, Any]:
        if not photos:
            return {"state": {"text": text}, "extra_headers": None}
        return {"state": {"text": text, "photos": [Image(path) for path in photos]}, "extra_headers": IMAGES_HEADER}
