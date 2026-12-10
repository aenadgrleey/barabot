"""Who should get into a chat, the scraper account or the bot, from what Telegram says about it.

The scraper account joins quietly and costs the user nothing, but it is one account:
a join an admin has to approve may wait forever, and a captcha bot can kick it. The bot
comes in because a member adds it, so it needs no approval and meets no captcha, but it
asks the user for a tap and works only in groups, see barabot/domains/bot/groups.py.

`route` takes what the scraper's client sees of a chat without joining it, and picks:

    scraper     a chat anyone can join, or a channel (the bot reads a channel only as an
                admin)
    bot         a group whose joins need an admin's approval

A chat known only by an invite link is always the scraper's: an invite hides the chat's
ID, and the bot is matched to a chat by that ID. A chat named by ID alone cannot be
probed or joined, so it was always the bot's, see barabot/domains/bot/groups.py. Anti-spam bots are not in the metadata: the joiner finds
them by their effect, a kick after joining, and hands that chat to the bot too.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from telethon import types


class Route(StrEnum):
    SCRAPER = "scraper"
    BOT = "bot"


@dataclass(frozen=True)
class Probe:
    """What one chat looks like before anyone joins it."""

    group: bool  # a supergroup; False for a channel
    needs_approval: bool  # joining sends a request that an admin has to accept


def probe(entity: Any) -> Probe | None:
    """The probe of a Telegram entity, None when it is not a group or a channel."""
    if not isinstance(entity, types.Channel):
        return None
    return Probe(
        group=bool(entity.megagroup),
        needs_approval=bool(getattr(entity, "join_request", False)),
    )


def route(chat: Probe) -> Route:
    """A chat the scraper is in already stays the scraper's whatever this says. Telegram's `left` flag
    cannot tell, so the joiner asks before it acts on Route.BOT, see joiner.py."""
    if chat.group and chat.needs_approval:
        return Route.BOT
    return Route.SCRAPER
