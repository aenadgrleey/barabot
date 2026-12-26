"""`BarabotApi`: everything a user can do, for every interface.

Bot commands, the agent, MCP and the Mini App are adapters over this
class. Each authenticates the user its own way and passes the Telegram
user ID; every method acts only on that user's subscriptions, and someone
else's subscription looks the same as a missing one. Adapters catch
`ApiError` and show its message.

Saving a subscription only writes the database. Chats come in as
@usernames, t.me links or marked IDs and come back as a typed `ChatRef`
with a `ChatStatus`; adapters decide how to show them. A new chat starts
`pending`; the scraper resolves, joins and reports it later, so an
unknown chat shows up as `failed` in `list_subscriptions`, not as an
error here.

`save_subscription` both creates and changes, so every interface saves the
same way. Changes use `UNSET` for "keep this field". `None` is a value only
for `author_not`, where it removes the mirror role; an empty `terms` list
removes the terms.

Each adapter makes its own instance with its `surface`, and every change
that goes through records a `subscription.*` event for it, see
barabot/core/events.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from barabot.core import events
from barabot.core.chats import ChatId, ChatRef, ChatStatus, Invite, Username, parse_chat
from barabot.core.unset import UNSET, Unset
from barabot.domains.bot import subscriptions
from barabot.domains.bot.subscriptions import SubscriptionChat, SubscriptionRow

__all__ = [
    "UNSET",
    "ApiError",
    "BarabotApi",
    "ChatId",
    "ChatRef",
    "ChatStatus",
    "InvalidRequest",
    "Invite",
    "SubscriptionChat",
    "SubscriptionNotFound",
    "SubscriptionRow",
    "Unset",
    "Username",
]


class ApiError(Exception):
    """A failure whose message is safe to show to the user."""


class InvalidRequest(ApiError):
    """Missing or malformed input, such as an empty query or a link that is not a chat."""


class SubscriptionNotFound(ApiError):
    def __init__(self, subscription_id: int) -> None:
        super().__init__(f"no subscription {subscription_id}")
        self.subscription_id = subscription_id


class BarabotApi:
    def __init__(self, db_path: Path, *, surface: events.Surface) -> None:
        self._db_path = db_path
        self._surface: events.Surface = surface

    async def list_subscriptions(self, user_id: int) -> list[SubscriptionRow]:
        """The user's active subscriptions, oldest first, with the status of each chat."""
        return await asyncio.to_thread(subscriptions.list_all, self._db_path, user_id=user_id, active_only=True)

    async def get_subscription(self, user_id: int, subscription_id: int) -> SubscriptionRow:
        row = await asyncio.to_thread(subscriptions.get, self._db_path, subscription_id, user_id=user_id)
        if row is None:
            raise SubscriptionNotFound(subscription_id)
        return row

    async def save_subscription(
        self,
        user_id: int,
        subscription_id: int | None = None,
        *,
        author: str | Unset = UNSET,
        author_not: str | None | Unset = UNSET,
        query: str | Unset = UNSET,
        chats: Sequence[str] | Unset = UNSET,
        terms: Sequence[str] | Unset = UNSET,
    ) -> SubscriptionRow:
        """Create a subscription, or change the one with `subscription_id`.

        A new subscription needs author, query and chats: @usernames, t.me
        links or marked chat IDs. For an existing one UNSET keeps a field and
        `chats` and `terms` replace the whole list. A changed author,
        author_not, query or terms bumps `revision`; chats alone do not.
        """
        with _invalid_request():
            row = await asyncio.to_thread(
                subscriptions.save,
                self._db_path,
                user_id=user_id,
                subscription_id=subscription_id,
                author=author,
                author_not=author_not,
                query=query,
                chats=chats,
                terms=terms,
            )
        if row is None:
            assert subscription_id is not None, "only a change can miss its subscription"
            raise SubscriptionNotFound(subscription_id)
        await self._record(
            user_id,
            "subscription.created" if subscription_id is None else "subscription.updated",
            row.id,
            revision=row.revision,
            chats=len(subscriptions.named_chats(row)),
        )
        return row

    async def remove_chat(self, user_id: int, subscription_id: int, chat: str) -> SubscriptionRow:
        """Stop reading one chat the user named, with the chats its folder brought in.

        A chat that is not in the subscription is already removed. The last chat cannot go:
        remove the subscription instead.
        """
        row = await self.get_subscription(user_id, subscription_id)
        with _invalid_request():
            ref = parse_chat(chat)
        named = subscriptions.named_chats(row)
        if ref not in named:
            return row
        if len(named) == 1:
            raise InvalidRequest("a subscription needs at least one chat; remove the subscription instead")
        return await self.save_subscription(
            user_id, subscription_id, chats=[str(other) for other in named if other != ref]
        )

    async def remove_subscription(self, user_id: int, subscription_id: int) -> None:
        removed = await asyncio.to_thread(subscriptions.deactivate, self._db_path, subscription_id, user_id=user_id)
        if not removed:
            raise SubscriptionNotFound(subscription_id)
        await self._record(user_id, "subscription.removed", subscription_id)

    async def _record(self, user_id: int, name: str, subscription_id: int, **props: object) -> None:
        await events.arecord(self._db_path, user_id, self._surface, name, subscription_id=subscription_id, **props)


@contextmanager
def _invalid_request() -> Iterator[None]:
    """Turn the storage layer's ValueError into InvalidRequest."""
    try:
        yield
    except ValueError as exc:
        raise InvalidRequest(str(exc)) from exc
