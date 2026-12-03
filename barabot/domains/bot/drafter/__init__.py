"""Turn a user's own words into subscription texts, with a language model.

/addsub asks the user what they are looking for. A `Drafter` takes that
message, the current draft and the dialog since the last proposal, and
returns either a `Proposal` (author, author_not, query) or a `Question`
when the side of the deal is unclear. The model never sees older
messages: a proposal clears the dialog, so a request costs about the same
on the tenth refinement as on the first.

Two layers, so the model can move to another provider without touching
the flow:

    Drafter        what /addsub calls. `ModelDrafter` is the one in use;
                   anything else that turns words into a Proposal fits too.
    Model          one provider's API: send a system prompt and turns,
                   get back JSON that follows a schema and what it cost.
                   `openrouter.OpenRouterModel` is the one in use.

`__main__._build_drafter` picks the Model from config/drafter.env:
DRAFTER names the provider, DRAFTER_MODEL the model on it.

`ModelDrafter` owns everything that does not depend on the provider: the
prompt, the schema, reading the answer and charging the user. The prompt
says what the MCP connector's instructions say, because the same
classifier reads the result. The schema does not bound lengths, so the
bot checks them (`MAX_AUTHOR`, `MAX_QUERY`) before showing a proposal.

Every response is charged to the user in the spend ledger with the cost
the provider reports, including responses the bot then rejects.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from barabot.domains.bot.drafts import Turn
from barabot.domains.budget import Budget

log = logging.getLogger(__name__)

MAX_MESSAGE = 500  # characters of one user message the bot sends to the model
MAX_AUTHOR = 100  # also for author_not
MAX_QUERY = 300
MAX_QUESTION = 300

PROMPT = """\
You turn a user's request into a Barabot subscription. Barabot watches Telegram chats \
(flea markets, rentals, job boards) and notifies the user about every new post that matches. \
A classifier judges each post against three texts:

- author: what the author of a wanted post does, as a role. "сдаёт квартиру", "продаёт велосипед".
- author_not: the mirror role in the same topic that must NOT match. "ищет квартиру для аренды", \
"ищет или покупает велосипед". Write it whenever the topic has two sides (rent out / look for, \
sell / buy, offer / seek work); otherwise null. Without it the classifier confuses the sides.
- query: what the post must be about, with the user's constraints. "квартира от 2 комнат, до 20 000 Kč в месяц".

The user says what they want to find. Work out the side of the post's author: a user who wants \
to rent a flat wants posts from people who rent one out.

Write the texts in the language of the user's request, short and literal, one role per field. \
Put conditions on the item into query, never into author. author and author_not must be at most \
100 characters, query at most 300.

If a current draft is given, the user's message changes it. Return the whole updated draft: \
rewrite the fields that change, keep the others, never paste the message into a field.

Answer with kind "proposal" and the three texts. If you cannot tell whether the user wants posts \
from people who offer or who seek, or the message is not a request for posts at all, answer with \
kind "question" and one short question in the language of the user's message, other fields null.\
"""


@dataclass(frozen=True)
class Schema:
    """The JSON the model must answer with. Providers that support strict schemas enforce it."""

    name: str
    schema: dict[str, Any]


SCHEMA = Schema(
    name="subscription_draft",
    schema={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "kind": {"type": "string", "enum": ["proposal", "question"]},
            "question": {"type": ["string", "null"]},
            "author": {"type": ["string", "null"]},
            "author_not": {"type": ["string", "null"]},
            "query": {"type": ["string", "null"]},
        },
        "required": ["kind", "question", "author", "author_not", "query"],
    },
)


@dataclass(frozen=True)
class Proposal:
    author: str
    author_not: str | None
    query: str

    @property
    def too_long(self) -> bool:
        return len(self.author) > MAX_AUTHOR or len(self.author_not or "") > MAX_AUTHOR or len(self.query) > MAX_QUERY


@dataclass(frozen=True)
class Question:
    text: str


class DraftFailed(Exception):
    """The model could not be reached or answered something unusable."""


class Drafter(Protocol):
    async def draft(
        self, user_id: int, current: Proposal | None, dialog: Sequence[Turn], message: str
    ) -> Proposal | Question: ...


# --- the provider ---------------------------------------------------------


class ModelFailed(Exception):
    """The provider could not be reached or refused the request. Nothing was charged."""


@dataclass(frozen=True)
class Completion:
    """One answer and what it cost. `content` is None when the provider charged but sent no text."""

    content: str | None
    model: str  # the model that answered, as the provider names it
    input_tokens: int
    output_tokens: int
    nano_usd: int


class Model(Protocol):
    """A chat model behind one provider's API."""

    @property
    def name(self) -> str:
        """The model, as the provider names it."""
        ...

    async def complete(self, system: str, turns: Sequence[Turn], schema: Schema) -> Completion:
        """Answer the last user turn with JSON that follows `schema`. Raises ModelFailed."""
        ...

    async def aclose(self) -> None: ...


# --- the drafter ----------------------------------------------------------


def system_prompt(current: Proposal | None) -> str:
    """The prompt, with the current draft when there is one."""
    if current is None:
        return PROMPT
    fields = {"author": current.author, "author_not": current.author_not, "query": current.query}
    return PROMPT + "\n\nCurrent draft:\n" + json.dumps(fields, ensure_ascii=False)


def parse_answer(content: str) -> Proposal | Question:
    try:
        answer = json.loads(content)
    except (TypeError, json.JSONDecodeError) as exc:
        raise DraftFailed(f"not JSON: {content!r:.200}") from exc
    if not isinstance(answer, dict):
        raise DraftFailed(f"not an object: {content!r:.200}")

    def text(name: str) -> str | None:
        value = answer.get(name)
        return value.strip() or None if isinstance(value, str) else None

    question, author, query = text("question"), text("author"), text("query")
    if answer.get("kind") == "question" and question:
        return Question(question[:MAX_QUESTION])
    if answer.get("kind") == "proposal" and author and query:
        return Proposal(author, text("author_not"), query)
    raise DraftFailed(f"unusable answer: {content!r:.200}")


class ModelDrafter:
    """`Drafter` over any `Model`: the prompt, the schema, the answer and the charge."""

    def __init__(self, model: Model, budget: Budget) -> None:
        self._model = model
        self._budget = budget

    async def aclose(self) -> None:
        await self._model.aclose()

    async def draft(
        self, user_id: int, current: Proposal | None, dialog: Sequence[Turn], message: str
    ) -> Proposal | Question:
        turns = (*dialog, Turn("user", message))
        try:
            completion = await self._model.complete(system_prompt(current), turns, SCHEMA)
        except ModelFailed as exc:
            raise DraftFailed(str(exc)) from exc
        await self._budget.record_draft_async(
            user_id=user_id,
            model=completion.model,
            input_tokens=completion.input_tokens,
            output_tokens=completion.output_tokens,
            nano_usd=completion.nano_usd,
        )
        if completion.content is None:
            raise DraftFailed(f"{completion.model} answered without content")
        return parse_answer(completion.content)
