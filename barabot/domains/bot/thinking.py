"""Thinking steps: a rich message draft with a thinking block, shown while a command works.

Bot API 10.2 added message drafts with a thinking block; the bot talks
MTProto through Telethon, whose layer 233 has the same thing as
`InputSendMessageRichMessageDraftAction`, sent with `messages.setTyping`.
The draft carries `InputRichMessage` with one `PageBlockThinking`, whose
text is the steps so far, one per line. Every step resends the draft with
the same `random_id`, so the client replaces it; the answer itself is an
ordinary message, and `SendMessageStopDraftAction` clears the draft after it.

The steps are real pipeline stages ("Finding the subscription", "Checking
12 of 40 posts"), never model reasoning. Drafts work in private chats only.
Layer 233 has a Stop button (`can_stop`) but no update for a press of it,
so `can_stop` stays off.

A draft is decoration: if Telegram refuses one, the command answers all
the same. The first failure of the process logs a warning, later ones a
debug line, and a draft that failed stops trying for the rest of its command.

(`SendMessageRichMessageDraftAction` is the server's form of the action,
with a `RichMessage` of resolved photos and documents; a client sends the
`Input...` form.)
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from typing import Protocol

from telethon import TelegramClient
from telethon.tl.functions.messages import SetTypingRequest
from telethon.tl.types import (
    InputPeerUser,
    InputRichMessage,
    InputSendMessageRichMessageDraftAction,
    PageBlockThinking,
    SendMessageStopDraftAction,
    TextPlain,
)

log = logging.getLogger(__name__)


class Draft(Protocol):
    """The thinking steps of one command's run in one private chat."""

    async def step(self, line: str) -> None:
        """Add a step and show the steps so far; a step equal to the last one is not sent again."""
        ...

    async def close(self) -> None:
        """Take the draft away, after the answer is sent."""
        ...


Drafts = Callable[[int], Draft]  # a new draft for a user


class TelethonDraft:
    _warned = False  # once per process

    def __init__(self, client: TelegramClient, user_id: int) -> None:
        self._client = client
        self._user_id = user_id
        self._random_id = int.from_bytes(os.urandom(8), "big", signed=True) or 1
        self._lines: list[str] = []
        self._broken = False

    async def step(self, line: str) -> None:
        if self._lines and self._lines[-1] == line:
            return
        self._lines.append(line)
        message = InputRichMessage(blocks=[PageBlockThinking(text=TextPlain("\n".join(self._lines)))])
        await self._send(
            InputSendMessageRichMessageDraftAction(
                rich_message=message, can_stop=False, keep_on_stop=False, random_id=self._random_id
            )
        )

    async def close(self) -> None:
        if self._lines:
            await self._send(SendMessageStopDraftAction(random_id=self._random_id))

    async def _send(self, action: InputSendMessageRichMessageDraftAction | SendMessageStopDraftAction) -> None:
        if self._broken:
            return
        try:
            try:
                peer = await self._client.get_input_entity(self._user_id)
            except ValueError:  # Telethon has no access hash for a user who only logged in through the connector
                peer = InputPeerUser(self._user_id, 0)
            await self._client(SetTypingRequest(peer=peer, action=action))
        except Exception as exc:
            self._broken = True
            if TelethonDraft._warned:
                log.debug("Thinking draft for user %d failed: %s", self._user_id, exc)
            else:
                TelethonDraft._warned = True
                log.warning("Thinking drafts do not work, answering without them: %s", exc)


def telethon_drafts(client: TelegramClient) -> Drafts:
    return lambda user_id: TelethonDraft(client, user_id)
