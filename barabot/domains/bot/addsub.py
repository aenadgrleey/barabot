"""/addsub and /editsub: add a subscription by describing it, then picking chats, or change one the same way.

The flow, one draft per user (see `drafts.py`):

1. /addsub asks what the user is looking for.
2. Each message goes to the `Drafter` with the current draft. It answers
   with a proposal (author, author_not, query) or a question about the
   side of the deal. A message while a proposal is shown refines it.
3. Confirm moves to chats. The user sends @usernames and t.me links as
   text, several per message, or taps chats from earlier subscriptions.
   Links are found by regex and checked by `parse_chat`; whatever looks
   like a chat but does not parse is reported back. Every picked chat is
   a button too, and tapping it takes the chat out. Save appears once a
   chat is picked and goes away with the last one.
4. Save stores the subscription through `BarabotApi`, like every other
   interface, and offers the Mini App.

/editsub ID (the Mini App's pencil opens it as `/start editsub-ID`) makes
the subscription itself the draft: the flow starts at step 2 with its
texts proposed and its chats picked, and Save updates it. The user can
change the texts, add chats or tap chats away, the same as when adding.

Every request to the drafter is kept in `draft_turns`, and Save links the
session's turns to the subscription, so a finding the user dislikes can be
traced back to the words its subscription was drafted from. Each step
records a `draft.*` event with the same session, see barabot/core/events.py.

Only the newest bot message of a draft has working buttons: the flow
clears the previous keyboard whenever it sends a new one, and a button on
any other message answers "outdated". One lock per user keeps two
messages from the same user from racing on the draft.

The flow talks to Telegram through `Screen`, so tests drive it without
Telethon. Texts are plain, not HTML, because they quote the user's words,
and come from `texts.py` in the user's language, read once per update.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from barabot.api import ApiError, BarabotApi, SubscriptionNotFound
from barabot.core import events
from barabot.core.chats import ChatId, parse_chat
from barabot.domains.bot import drafts, language
from barabot.domains.bot.drafter import MAX_MESSAGE, Drafter, DraftFailed, Proposal, Question
from barabot.domains.bot.drafts import Draft, RecentChat, Turn
from barabot.domains.bot.subscriptions import named_chats
from barabot.domains.bot.texts import Texts, texts

log = logging.getLogger(__name__)

PREFIX = "addsub:"
CONFIRM = PREFIX + "confirm"
CANCEL = PREFIX + "cancel"
SAVE = PREFIX + "save"
CHAT = PREFIX + "chat:"  # + chat_key() of a picked or a recent chat
INVITE = PREFIX + "invite:"  # + invite_data(): the button under the bot's request for an invite link

MAX_CHATS = 50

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


def invite_data(subscription_id: int, chat_id: int) -> str:
    """Callback data that opens the subscription's chats step without the chat named by this marked ID."""
    return f"{INVITE}{subscription_id}:{chat_id}"


def chat_key(chat: str) -> str:
    """A chat, str(ChatRef), in callback data: short enough for any link, and only a chat on the screen matches."""
    return hashlib.sha256(chat.encode()).hexdigest()[:12]


def proposal_text(proposal: Proposal, t: Texts, title: str | None = None) -> str:
    lines = [title or t.proposal_title, "", t.posts_from + proposal.author]
    if proposal.author_not:
        lines.append(t.not_from + proposal.author_not)
    lines.append(t.about + proposal.query)
    return "\n".join(lines)


def chats_screen(
    draft: Draft, recent: Sequence[RecentChat], titles: dict[str, str], t: Texts, note: str = ""
) -> tuple[str, Keyboard]:
    """The picked chats first, each a button that takes it out, then the recent chats not picked yet."""
    labels = {**{str(chat.ref): chat.label for chat in recent}, **titles}
    if draft.chats:
        text = t.chats_label + ", ".join(labels.get(chat, chat) for chat in draft.chats) + "\n\n" + t.chats_more
    else:
        text = t.chats_ask + (t.chats_recent if recent else "")
    if note:
        text = note + "\n\n" + text
    picked = set(draft.chats)
    buttons = [("✓ " + labels.get(chat, chat), chat) for chat in draft.chats]
    buttons += [(chat.label, str(chat.ref)) for chat in recent if str(chat.ref) not in picked]
    rows: list[list[Callback | WebApp]] = [[Callback(label, CHAT + chat_key(chat))] for label, chat in buttons]
    # Save shows only with a chat picked: a subscription without chats reads nothing.
    rows.append([Callback(t.save, SAVE), Callback(t.cancel, CANCEL)] if draft.chats else [Callback(t.cancel, CANCEL)])
    return text, rows


def _proposal(draft: Draft) -> Proposal | None:
    if draft.author and draft.query:
        return Proposal(draft.author, draft.author_not, draft.query)
    return None


def _title(draft: Draft, t: Texts) -> str:
    return t.proposal_title if draft.subscription_id is None else t.edit_title.format(id=draft.subscription_id)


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
            t = await self._texts(user_id)
            old = await self._get(user_id)
            if old is not None and old.keyboard_msg_id is not None:
                await self._screen.clear_keyboard(user_id, old.keyboard_msg_id)
            draft = Draft(user_id, "describe", session=drafts.new_session())
            await self._event(draft, "draft.started", described=bool(text.strip()))
            if text.strip():
                await self._save(draft)  # a failed first request still leaves the draft to answer
                await self._describe(draft, text.strip(), t)
                return
            message_id = await self._screen.send(user_id, t.ask, [[Callback(t.cancel, CANCEL)]])
            await self._save(replace(draft, keyboard_msg_id=message_id))

    async def start_edit(self, user_id: int, subscription_id: int) -> None:
        """/editsub: the subscription becomes the user's draft, replacing any draft they had."""
        async with self._locks[user_id]:
            t = await self._texts(user_id)
            try:
                row = await self._api.get_subscription(user_id, subscription_id)
            except SubscriptionNotFound:
                await self._screen.send(
                    user_id,
                    t.edit_missing.format(id=subscription_id),
                    [[WebApp(t.open_subscriptions, self._miniapp_url)]],
                )
                return
            old = await self._get(user_id)
            if old is not None and old.keyboard_msg_id is not None:
                await self._screen.clear_keyboard(user_id, old.keyboard_msg_id)
            draft = Draft(
                user_id,
                "proposed",
                author=row.author,
                author_not=row.author_not,
                query=row.query,
                chats=tuple(str(ref) for ref in named_chats(row)),
                subscription_id=row.id,
                session=drafts.new_session(),
            )
            await self._event(draft, "draft.started", described=False)
            message_id = await self._screen.send(
                user_id,
                proposal_text(Proposal(row.author, row.author_not, row.query), t, _title(draft, t))
                + "\n\n"
                + t.confirm_hint,
                [[Callback(t.confirm, CONFIRM), Callback(t.cancel, CANCEL)]],
            )
            await self._save(replace(draft, keyboard_msg_id=message_id))

    async def on_text(self, user_id: int, text: str) -> bool:
        """A message that is not a command. False when the user has no draft, so it is not for this flow."""
        async with self._locks[user_id]:
            draft = await self._get(user_id)
            if draft is None:
                return False
            t = await self._texts(user_id)
            if draft.stage == "chats":
                await self._add_chats(draft, text, t)
            else:
                await self._describe(draft, text.strip(), t)
            return True

    async def on_button(self, user_id: int, message_id: int, data: str) -> str | None:
        """A tap on one of the flow's buttons. Returns a short notice for the tap, if any."""
        async with self._locks[user_id]:
            t = await self._texts(user_id)
            if data.startswith(INVITE):
                return await self._replace_link(user_id, message_id, data.removeprefix(INVITE), t)
            draft = await self._get(user_id)
            if draft is None or draft.keyboard_msg_id != message_id:
                await self._stale(user_id)
                await self._screen.clear_keyboard(user_id, message_id)
                return t.stale
            if data == CANCEL:
                await self._event(draft, "draft.cancelled", stage=draft.stage)
                await asyncio.to_thread(drafts.delete, self._db_path, user_id)
                await self._screen.clear_keyboard(user_id, message_id)
                cancelled = t.cancelled if draft.subscription_id is None else t.edit_cancelled
                await self._screen.send(user_id, cancelled.format(id=draft.subscription_id))
                return None
            proposal = _proposal(draft)
            if data == CONFIRM and draft.stage == "proposed" and proposal is not None:
                await self._event(draft, "draft.confirmed")
                await self._screen.edit(
                    user_id, message_id, proposal_text(proposal, t, _title(draft, t)) + "\n\n" + t.confirmed
                )
                draft = replace(draft, stage="chats", dialog=())
                text, keyboard = await self._chats_screen(draft, t)
                await self._save(replace(draft, keyboard_msg_id=await self._screen.send(user_id, text, keyboard)))
                return None
            if data.startswith(CHAT) and draft.stage == "chats":
                return await self._toggle(draft, message_id, data.removeprefix(CHAT), t)
            if data == SAVE and draft.stage == "chats" and proposal is not None:
                return await self._finish(draft, proposal, message_id, t)
            await self._stale(user_id)
            await self._screen.clear_keyboard(user_id, message_id)
            return t.stale

    async def _replace_link(self, user_id: int, message_id: int, target: str, t: Texts) -> str | None:
        """The button under a request for an invite link, see invites.py.

        The subscription becomes the user's draft at the chats step, without the chat that
        cannot be joined. The user sends an invite link and saves, as in /editsub. The button
        stays, so a cancelled draft can be opened again, until the chat is out of the subscription.
        """
        subscription_id, _, chat_id = target.partition(":")
        try:
            row = await self._api.get_subscription(user_id, int(subscription_id))
            named = named_chats(row)
            named.remove(ChatId(int(chat_id)))
        except (SubscriptionNotFound, ValueError):  # removed, or the chat is already replaced
            await self._stale(user_id)
            await self._screen.clear_keyboard(user_id, message_id)
            return t.stale
        old = await self._get(user_id)
        if old is not None and old.keyboard_msg_id is not None:
            await self._screen.clear_keyboard(user_id, old.keyboard_msg_id)
        draft = Draft(
            user_id,
            "chats",
            author=row.author,
            author_not=row.author_not,
            query=row.query,
            chats=tuple(str(ref) for ref in named),
            subscription_id=row.id,
            session=drafts.new_session(),
        )
        await self._event(draft, "draft.started", described=False, invite=True)
        text, keyboard = await self._chats_screen(draft, t, t.invite_ask.format(id=row.id))
        await self._save(replace(draft, keyboard_msg_id=await self._screen.send(user_id, text, keyboard)))
        return None

    async def _describe(self, draft: Draft, text: str, t: Texts) -> None:
        user_id = draft.user_id
        if len(text) > MAX_MESSAGE:
            await self._screen.send(user_id, t.too_long_message.format(max=MAX_MESSAGE))
            return
        current = _proposal(draft) if draft.stage == "proposed" else None
        try:
            answer = await self._drafter.draft(user_id, current, draft.dialog, text)
        except DraftFailed as exc:
            log.warning("Could not draft a subscription for user %d: %s", user_id, exc)
            await self._record(draft, text, current, None, error=str(exc))
            await self._screen.send(user_id, t.failed)
            return
        await self._record(draft, text, current, answer)
        if isinstance(answer, Proposal) and answer.too_long:
            await self._screen.send(user_id, t.too_long_result)
            return
        await self._clear(draft)
        if isinstance(answer, Question):
            message_id = await self._screen.send(user_id, answer.text, [[Callback(t.cancel, CANCEL)]])
            dialog = (*draft.dialog, Turn("user", text), Turn("assistant", answer.text))
            await self._save(replace(draft, dialog=dialog, keyboard_msg_id=message_id))
            return
        message_id = await self._screen.send(
            user_id,
            proposal_text(answer, t, _title(draft, t)) + "\n\n" + t.confirm_hint,
            [[Callback(t.confirm, CONFIRM), Callback(t.cancel, CANCEL)]],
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

    async def _add_chats(self, draft: Draft, text: str, t: Texts) -> None:
        found, bad = extract_chats(text)
        by_id = await self._unjoinable(found)
        found = [chat for chat in found if chat not in by_id]
        picked = len(dict.fromkeys([*draft.chats, *found]))
        await self._event(
            draft,
            "draft.chats_sent",
            found=len(found),
            unreadable=len(bad),
            invite_needed=len(by_id),
            chats=min(picked, MAX_CHATS),
        )
        if not found and not bad and not by_id:
            await self._screen.send(draft.user_id, t.not_found)
            return
        chats = list(dict.fromkeys([*draft.chats, *found]))
        notes = []
        if by_id:
            notes.append(t.invite_needed)
        if bad:
            notes.append(t.unreadable.format(chats=", ".join(bad)))
        if len(chats) > MAX_CHATS:
            chats = chats[:MAX_CHATS]
            notes.append(t.too_many.format(max=MAX_CHATS))
        draft = replace(draft, chats=tuple(chats))
        await self._clear(draft)
        text, keyboard = await self._chats_screen(draft, t, " ".join(notes))
        await self._save(replace(draft, keyboard_msg_id=await self._screen.send(draft.user_id, text, keyboard)))

    async def _unjoinable(self, chats: Sequence[str]) -> set[str]:
        """The chats named by ID that barabot does not read yet.

        A t.me/c/... link carries only the chat's ID, and Telegram lets nobody into a chat
        by ID. So the link works for a chat the scraper has already joined, and for any
        other chat the user is asked for an invite link while still picking chats.
        """
        ids = {ref.id: chat for chat in chats if isinstance(ref := parse_chat(chat), ChatId)}
        read = await asyncio.to_thread(drafts.read_chat_ids, self._db_path, list(ids))
        return {chat for chat_id, chat in ids.items() if chat_id not in read}

    async def _toggle(self, draft: Draft, message_id: int, key: str, t: Texts) -> str | None:
        """Take a picked chat out, or pick a recent one."""
        picked = next((chat for chat in draft.chats if chat_key(chat) == key), None)
        if picked is not None:
            chats = tuple(chat for chat in draft.chats if chat != picked)
        else:
            recent = next((str(c.ref) for c in await self._recent(draft.user_id) if chat_key(str(c.ref)) == key), None)
            if recent is None:
                await self._stale(draft.user_id)
                return t.stale
            if len(draft.chats) >= MAX_CHATS:
                return t.too_many.format(max=MAX_CHATS)
            chats = (*draft.chats, recent)
        await self._event(draft, "draft.chat_tapped", picked=picked is None)
        draft = replace(draft, chats=chats)
        text, keyboard = await self._chats_screen(draft, t)
        await self._screen.edit(draft.user_id, message_id, text, keyboard)
        await self._save(draft)
        return None

    async def _finish(self, draft: Draft, proposal: Proposal, message_id: int, t: Texts) -> str | None:
        if not draft.chats:
            return t.no_chats
        user_id = draft.user_id
        open_app = [[WebApp(t.open_subscriptions, self._miniapp_url)]]
        try:
            row = await self._api.save_subscription(
                user_id,
                draft.subscription_id,
                author=proposal.author,
                author_not=proposal.author_not,
                query=proposal.query,
                chats=draft.chats,
            )
        except SubscriptionNotFound:
            # Removed while the user was changing it; the draft has nothing left to save into.
            await asyncio.to_thread(drafts.delete, self._db_path, user_id)
            await self._screen.clear_keyboard(user_id, message_id)
            await self._screen.send(user_id, t.edit_missing.format(id=draft.subscription_id), open_app)
            return None
        except ApiError as exc:
            await self._screen.send(user_id, t.save_failed.format(error=exc))
            return None
        await self._event(draft, "draft.saved", subscription_id=row.id, chats=len(draft.chats))
        await asyncio.to_thread(drafts.link_turns, self._db_path, draft.session, row.id)
        await asyncio.to_thread(drafts.delete, self._db_path, user_id)
        await self._screen.clear_keyboard(user_id, message_id)
        done = t.saved if draft.subscription_id is None else t.updated
        await self._screen.send(user_id, done.format(id=row.id), open_app)
        return None

    async def _record(
        self,
        draft: Draft,
        text: str,
        current: Proposal | None,
        answer: Proposal | Question | None,
        error: str | None = None,
    ) -> None:
        """Keep the request in `draft_turns`. `answer` None means the drafter failed with `error`."""
        fields: dict = {}
        if answer is None:
            outcome = "failed"
        elif isinstance(answer, Question):
            outcome, fields = "question", {"question": answer.text}
        else:
            outcome = "too_long" if answer.too_long else "proposal"
            fields = {"author": answer.author, "author_not": answer.author_not, "query": answer.query}
        shown = None
        if current is not None:
            shown = {"author": current.author, "author_not": current.author_not, "query": current.query}
        await asyncio.to_thread(
            drafts.record_turn,
            self._db_path,
            draft,
            text,
            self._drafter.name,
            outcome,
            current=shown,
            error=error,
            **fields,
        )

    async def _event(self, draft: Draft, name: str, *, subscription_id: int | None = None, **props: object) -> None:
        """A draft.* event, with the draft's session and whether it adds or edits."""
        await events.arecord(
            self._db_path,
            draft.user_id,
            "bot",
            name,
            subscription_id=subscription_id or draft.subscription_id,
            session=draft.session,
            mode="add" if draft.subscription_id is None else "edit",
            **props,
        )

    async def _stale(self, user_id: int) -> None:
        await events.arecord(self._db_path, user_id, "bot", "bot.stale_button", flow="addsub")

    async def _chats_screen(self, draft: Draft, t: Texts, note: str = "") -> tuple[str, Keyboard]:
        recent = await self._recent(draft.user_id)
        titles = await asyncio.to_thread(drafts.titles, self._db_path, draft.chats)
        return chats_screen(draft, recent, titles, t, note)

    async def _clear(self, draft: Draft) -> None:
        if draft.keyboard_msg_id is not None:
            await self._screen.clear_keyboard(draft.user_id, draft.keyboard_msg_id)

    async def _texts(self, user_id: int) -> Texts:
        return texts(await asyncio.to_thread(language.get, self._db_path, user_id))

    async def _get(self, user_id: int) -> Draft | None:
        return await asyncio.to_thread(drafts.get, self._db_path, user_id)

    async def _save(self, draft: Draft) -> None:
        await asyncio.to_thread(drafts.save, self._db_path, draft)

    async def _recent(self, user_id: int) -> list[RecentChat]:
        return await asyncio.to_thread(drafts.recent_chats, self._db_path, user_id)
