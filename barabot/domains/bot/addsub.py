"""/addsub: add a subscription by describing it, then picking chats.

The flow, one draft per user (see `drafts.py`):

1. /addsub asks what the user is looking for.
2. Each message goes to the `Drafter` with the current draft. It answers
   with a proposal (author, author_not, query) or a question about the
   side of the deal. A message while a proposal is shown refines it.
3. Confirm moves to chats. The user sends @usernames and t.me links as
   text, several per message, or taps chats from earlier subscriptions.
   Links are found by regex and checked by `parse_chat`; whatever looks
   like a chat but does not parse is reported back.
4. Save stores the subscription through `BarabotApi`, like every other
   interface, and offers the Mini App.

Only the newest bot message of a draft has working buttons: the flow
clears the previous keyboard whenever it sends a new one, and a button on
any other message answers "outdated". One lock per user keeps two
messages from the same user from racing on the draft.

The flow talks to Telegram through `Screen`, so tests drive it without
Telethon. Texts are plain, not HTML, because they quote the user's words.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from barabot.api import ApiError, BarabotApi
from barabot.core.chats import parse_chat
from barabot.domains.bot import drafts
from barabot.domains.bot.drafter import MAX_MESSAGE, Drafter, DraftFailed, Proposal, Question
from barabot.domains.bot.drafts import Draft, RecentChat, Turn

log = logging.getLogger(__name__)

PREFIX = "addsub:"
CONFIRM = PREFIX + "confirm"
CANCEL = PREFIX + "cancel"
SAVE = PREFIX + "save"
CHAT = PREFIX + "chat:"  # + chats.id of a recent chat

MAX_CHATS = 50

ASK = (
    "What should I look for? Describe it in your own words, for example "
    '"rent a 2-room flat in Prague up to 20 000 Kč" or "buy a used road bike".'
)
TOO_LONG_MESSAGE = f"That's too long for me. Please keep it under {MAX_MESSAGE} characters."
TOO_LONG_RESULT = "That came out too long. Please describe it more briefly."
FAILED = "I couldn't process that right now. Please try again in a minute."
CONFIRM_HINT = "Confirm it, or send a message to change something."
CONFIRMED = "Confirmed."
CHATS_ASK = (
    "Which chats should I watch? Send @usernames, t.me links or folder links, several in one message if you like."
)
CHATS_RECENT = " Or tap chats from your earlier subscriptions."
CHATS_MORE = "Send more chats, or press Save."
NOT_FOUND = "I found no chats in that. Send @usernames or t.me links."
TOO_MANY = f"A subscription takes up to {MAX_CHATS} chats; I kept the first {MAX_CHATS}."
NO_CHATS = "Add at least one chat first."
STALE = "This button is outdated."
CANCELLED = "Cancelled. Send /addsub to start again."
SAVED = "Subscription #{id} saved. Matching new posts will arrive in this chat."
OPEN_SUBSCRIPTIONS = "Open subscriptions"

# What might be a chat in free text. parse_chat decides; these only cut the candidates out.
_CANDIDATE = re.compile(
    r"(?:https?://)?(?:t|telegram)\.me/[^\s,;]+|tg://[^\s,;]+|(?<![\w.@])@\w+|(?<![\w-])-100\d+",
    re.IGNORECASE,
)
_TRAILING = ".,;:!?)]}>\"'»"


@dataclass(frozen=True)
class Callback:
    text: str
    data: str  # at most 64 bytes


@dataclass(frozen=True)
class WebApp:
    text: str
    url: str


Keyboard = Sequence[Sequence[Callback | WebApp]]


class Screen(Protocol):
    """The bot's chat with one user."""

    async def send(self, user_id: int, text: str, keyboard: Keyboard | None = None) -> int:
        """Send a plain-text message; returns its ID."""
        ...

    async def edit(self, user_id: int, message_id: int, text: str, keyboard: Keyboard | None = None) -> None:
        """Replace the text and the buttons; None removes the buttons."""
        ...

    async def clear_keyboard(self, user_id: int, message_id: int) -> None: ...


def extract_chats(text: str) -> tuple[list[str], list[str]]:
    """Chats named in free text, as str(ChatRef) without repeats, and the candidates that are not chats."""
    found: dict[str, None] = {}
    bad: dict[str, None] = {}
    for match in _CANDIDATE.finditer(text):
        raw = match.group().rstrip(_TRAILING)
        try:
            found[str(parse_chat(raw))] = None
        except ValueError:
            bad[raw] = None
    return list(found), list(bad)


def proposal_text(proposal: Proposal) -> str:
    lines = ["Here's the subscription:", "", f"Posts from: {proposal.author}"]
    if proposal.author_not:
        lines.append(f"Not from: {proposal.author_not}")
    lines.append(f"About: {proposal.query}")
    return "\n".join(lines)


def chats_screen(draft: Draft, recent: Sequence[RecentChat], note: str = "") -> tuple[str, Keyboard]:
    titles = {str(chat.ref): chat.label for chat in recent}
    if draft.chats:
        text = "Chats: " + ", ".join(titles.get(chat, chat) for chat in draft.chats) + "\n\n" + CHATS_MORE
    else:
        text = CHATS_ASK + (CHATS_RECENT if recent else "")
    if note:
        text = note + "\n\n" + text
    picked = set(draft.chats)
    rows: list[list[Callback | WebApp]] = [
        [Callback(("✓ " if str(chat.ref) in picked else "") + chat.label, f"{CHAT}{chat.id}")] for chat in recent
    ]
    rows.append([Callback("Save", SAVE), Callback("Cancel", CANCEL)])
    return text, rows


def _proposal(draft: Draft) -> Proposal | None:
    if draft.author and draft.query:
        return Proposal(draft.author, draft.author_not, draft.query)
    return None


class AddSubFlow:
    def __init__(self, db_path: Path, api: BarabotApi, drafter: Drafter, screen: Screen, miniapp_url: str) -> None:
        self._db_path = db_path
        self._api = api
        self._drafter = drafter
        self._screen = screen
        self._miniapp_url = miniapp_url
        self._locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def start(self, user_id: int, text: str = "") -> None:
        """/addsub, replacing any draft the user had. Text after the command is the first description."""
        async with self._locks[user_id]:
            old = await self._get(user_id)
            if old is not None and old.keyboard_msg_id is not None:
                await self._screen.clear_keyboard(user_id, old.keyboard_msg_id)
            draft = Draft(user_id, "describe")
            if text.strip():
                await self._save(draft)  # a failed first request still leaves the draft to answer
                await self._describe(draft, text.strip())
                return
            message_id = await self._screen.send(user_id, ASK, [[Callback("Cancel", CANCEL)]])
            await self._save(replace(draft, keyboard_msg_id=message_id))

    async def on_text(self, user_id: int, text: str) -> bool:
        """A message that is not a command. False when the user has no draft, so it is not for this flow."""
        async with self._locks[user_id]:
            draft = await self._get(user_id)
            if draft is None:
                return False
            if draft.stage == "chats":
                await self._add_chats(draft, text)
            else:
                await self._describe(draft, text.strip())
            return True

    async def on_button(self, user_id: int, message_id: int, data: str) -> str | None:
        """A tap on one of the flow's buttons. Returns a short notice for the tap, if any."""
        async with self._locks[user_id]:
            draft = await self._get(user_id)
            if draft is None or draft.keyboard_msg_id != message_id:
                await self._screen.clear_keyboard(user_id, message_id)
                return STALE
            if data == CANCEL:
                await asyncio.to_thread(drafts.delete, self._db_path, user_id)
                await self._screen.clear_keyboard(user_id, message_id)
                await self._screen.send(user_id, CANCELLED)
                return None
            proposal = _proposal(draft)
            if data == CONFIRM and draft.stage == "proposed" and proposal is not None:
                await self._screen.edit(user_id, message_id, proposal_text(proposal) + "\n\n" + CONFIRMED)
                draft = replace(draft, stage="chats", dialog=())
                text, keyboard = chats_screen(draft, await self._recent(user_id))
                await self._save(replace(draft, keyboard_msg_id=await self._screen.send(user_id, text, keyboard)))
                return None
            if data.startswith(CHAT) and draft.stage == "chats":
                return await self._toggle(draft, message_id, data.removeprefix(CHAT))
            if data == SAVE and draft.stage == "chats" and proposal is not None:
                return await self._finish(draft, proposal, message_id)
            await self._screen.clear_keyboard(user_id, message_id)
            return STALE

    async def _describe(self, draft: Draft, text: str) -> None:
        user_id = draft.user_id
        if len(text) > MAX_MESSAGE:
            await self._screen.send(user_id, TOO_LONG_MESSAGE)
            return
        current = _proposal(draft) if draft.stage == "proposed" else None
        try:
            answer = await self._drafter.draft(user_id, current, draft.dialog, text)
        except DraftFailed as exc:
            log.warning("Could not draft a subscription for user %d: %s", user_id, exc)
            await self._screen.send(user_id, FAILED)
            return
        if isinstance(answer, Proposal) and answer.too_long:
            await self._screen.send(user_id, TOO_LONG_RESULT)
            return
        await self._clear(draft)
        if isinstance(answer, Question):
            message_id = await self._screen.send(user_id, answer.text, [[Callback("Cancel", CANCEL)]])
            dialog = (*draft.dialog, Turn("user", text), Turn("assistant", answer.text))
            await self._save(replace(draft, dialog=dialog, keyboard_msg_id=message_id))
            return
        message_id = await self._screen.send(
            user_id,
            proposal_text(answer) + "\n\n" + CONFIRM_HINT,
            [[Callback("Confirm", CONFIRM), Callback("Cancel", CANCEL)]],
        )
        await self._save(
            replace(
                draft,
                stage="proposed",
                author=answer.author,
                author_not=answer.author_not,
                query=answer.query,
                dialog=(),
                keyboard_msg_id=message_id,
            )
        )

    async def _add_chats(self, draft: Draft, text: str) -> None:
        found, bad = extract_chats(text)
        if not found and not bad:
            await self._screen.send(draft.user_id, NOT_FOUND)
            return
        chats = list(dict.fromkeys([*draft.chats, *found]))
        notes = []
        if bad:
            notes.append("I couldn't read " + ", ".join(bad) + ".")
        if len(chats) > MAX_CHATS:
            chats = chats[:MAX_CHATS]
            notes.append(TOO_MANY)
        draft = replace(draft, chats=tuple(chats))
        await self._clear(draft)
        text, keyboard = chats_screen(draft, await self._recent(draft.user_id), " ".join(notes))
        await self._save(replace(draft, keyboard_msg_id=await self._screen.send(draft.user_id, text, keyboard)))

    async def _toggle(self, draft: Draft, message_id: int, raw_id: str) -> str | None:
        recent = await self._recent(draft.user_id)
        chat = next((chat for chat in recent if str(chat.id) == raw_id), None)
        if chat is None:
            return STALE
        ref = str(chat.ref)
        if ref in draft.chats:
            chats = tuple(c for c in draft.chats if c != ref)
        elif len(draft.chats) >= MAX_CHATS:
            return TOO_MANY
        else:
            chats = (*draft.chats, ref)
        draft = replace(draft, chats=chats)
        text, keyboard = chats_screen(draft, recent)
        await self._screen.edit(draft.user_id, message_id, text, keyboard)
        await self._save(draft)
        return None

    async def _finish(self, draft: Draft, proposal: Proposal, message_id: int) -> str | None:
        if not draft.chats:
            return NO_CHATS
        try:
            row = await self._api.add_subscription(
                draft.user_id,
                author=proposal.author,
                author_not=proposal.author_not,
                query=proposal.query,
                chats=draft.chats,
            )
        except ApiError as exc:
            await self._screen.send(draft.user_id, f"Couldn't save the subscription: {exc}")
            return None
        await asyncio.to_thread(drafts.delete, self._db_path, draft.user_id)
        await self._screen.clear_keyboard(draft.user_id, message_id)
        await self._screen.send(
            draft.user_id, SAVED.format(id=row.id), [[WebApp(OPEN_SUBSCRIPTIONS, self._miniapp_url)]]
        )
        return None

    async def _clear(self, draft: Draft) -> None:
        if draft.keyboard_msg_id is not None:
            await self._screen.clear_keyboard(draft.user_id, draft.keyboard_msg_id)

    async def _get(self, user_id: int) -> Draft | None:
        return await asyncio.to_thread(drafts.get, self._db_path, user_id)

    async def _save(self, draft: Draft) -> None:
        await asyncio.to_thread(drafts.save, self._db_path, draft)

    async def _recent(self, user_id: int) -> list[RecentChat]:
        return await asyncio.to_thread(drafts.recent_chats, self._db_path, user_id)
