"""/addsub and /editsub: add a subscription by describing it, then picking chats, or change one the same way.

The flow, one draft per user (see `drafts.py`):

1. /addsub asks what the user is looking for.
2. Each message goes to the `Drafter` with the current draft. It answers
   with a proposal (author, author_not, query) or a question about the
   side of the deal. A message while a proposal is shown refines it.
3. Confirm moves to chats. The user sends @usernames and t.me links as
   text, several per message, or taps chats from earlier subscriptions.
   Links are found by regex and checked by `parse_chat`; whatever looks
   like a chat but does not parse is reported back. The prompt carries a
   reply keyboard: two buttons open Telegram's own chat picker, which lists
   the user's chats and hands the bot the one they choose, see `Picked`;
   a green Save and Cancel send their labels as messages. Cancel asks Yes
   or No first, since the picked chats would be lost. Telegram puts
   one keyboard on a message, so the inline buttons come in a second message,
   sent only once it has something: earlier chats to tap, or a picked chat.
   There is one such message at a time: each chat the user adds deletes it
   and sends it again under their message, and a tap on it edits it. A chat with a
   @username is named by it; a private group by its ID, which asks for the
   bot after saving, see groups.py; a private channel needs an invite link,
   since only an admin can add the bot there. The chats message is a
   checklist: a tap unchecks a picked chat, which stays in the list until
   Save, and another tap checks it again.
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
from typing import Literal, Protocol

from barabot.api import ApiError, BarabotApi, SubscriptionNotFound
from barabot.core import events
from barabot.core.chats import ChatId, Username, parse_chat
from barabot.domains.bot import drafts, language
from barabot.domains.bot.drafter import MAX_MESSAGE, Drafter, DraftFailed, Proposal, Question
from barabot.domains.bot.drafts import Draft, RecentChat, Turn
from barabot.domains.bot.subscriptions import named_chats
from barabot.domains.bot.texts import EN, RU, Texts, texts

log = logging.getLogger(__name__)

PREFIX = "addsub:"
CONFIRM = PREFIX + "confirm"
CANCEL = PREFIX + "cancel"
CANCEL_LABELS = frozenset({EN.cancel, RU.cancel})  # what tapping Cancel on the reply keyboard sends, in any language
SAVE = PREFIX + "save"  # an inline Save on chats messages sent before Save moved to the reply keyboard
SAVE_LABELS = frozenset({EN.save, RU.save})  # what tapping Save on the reply keyboard sends
CANCEL_YES = PREFIX + "drop:"  # + the draft's session: the user confirmed Cancel
CANCEL_NO = PREFIX + "keep:"  # + the draft's session
CHAT = PREFIX + "chat:"  # + chat_key() of a picked or a recent chat

MAX_CHATS = 50

# What might be a chat in free text. parse_chat decides; these only cut the candidates out.
_CANDIDATE = re.compile(
    r"(?:https?://)?(?:t|telegram)\.me/[^\s,;]+|tg://[^\s,;]+|(?<![\w.@])@\w+|(?<![\w-])-100\d+",
    re.IGNORECASE,
)
_TRAILING = ".,;:!?)]}>\"'»"


Style = Literal["primary", "success", "danger"]  # Telegram's button colours: blue, green, red


@dataclass(frozen=True)
class Callback:
    text: str
    data: str  # at most 64 bytes
    style: Style | None = None


@dataclass(frozen=True)
class WebApp:
    text: str
    url: str


@dataclass(frozen=True)
class Link:
    """A button that opens a t.me link, such as the one that adds the bot to a group."""

    text: str
    url: str
    style: Style | None = None


Keyboard = Sequence[Sequence[Callback | WebApp | Link]]

PICK_GROUP = 1  # ids of the picker buttons; Telegram sends back the one that was tapped
PICK_CHANNEL = 2


@dataclass(frozen=True)
class PickerLabels:
    """The reply keyboard of the chats stage: two buttons open Telegram's chat picker, two send their label."""

    group: str
    channel: str
    save: str
    cancel: str


@dataclass(frozen=True)
class Picked:
    """A chat the user chose in Telegram's picker."""

    chat_id: int  # marked
    title: str | None
    username: str | None  # without @, None for a private chat
    broadcast: bool  # chosen with the channel button
    basic_group: bool = False  # not a supergroup: no t.me/c link ever leads to it, and the bot cannot read it


class Screen(Protocol):
    """The bot's chat with one user."""

    async def send(self, user_id: int, text: str, keyboard: Keyboard | None = None) -> int:
        """Send a plain-text message; returns its ID."""
        ...

    async def edit(self, user_id: int, message_id: int, text: str, keyboard: Keyboard | None = None) -> None:
        """Replace the text and the buttons; None removes the buttons."""
        ...

    async def clear_keyboard(self, user_id: int, message_id: int) -> None: ...

    async def delete(self, user_id: int, message_id: int) -> None:
        """Delete a message the bot sent; one Telegram will not delete loses its buttons instead."""
        ...

    async def show_picker(self, user_id: int, text: str, labels: PickerLabels) -> None:
        """Send a message that puts buttons under the user's message box: the two that open Telegram's chat
        picker, then Save and Cancel, which send their labels as messages."""
        ...

    async def hide_picker(self, user_id: int) -> None: ...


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


def chat_key(chat: str) -> str:
    """A chat, str(ChatRef), in callback data: short enough for any link, and only a chat on the screen matches."""
    return hashlib.sha256(chat.encode()).hexdigest()[:12]


def proposal_text(proposal: Proposal, t: Texts, title: str | None = None) -> str:
    lines = [title or t.proposal_title, "", t.posts_from + proposal.author]
    if proposal.author_not:
        lines.append(t.not_from + proposal.author_not)
    lines.append(t.about + proposal.query)
    if proposal.terms:
        lines.append(t.terms + ", ".join(proposal.terms))
    return "\n".join(lines)


def chats_screen(
    draft: Draft,
    recent: Sequence[RecentChat],
    titles: dict[str, str],
    t: Texts,
    note: str = "",
) -> tuple[str, Keyboard]:
    """A checklist: the chats of this draft, picked ones with ✓, then the recent chats not listed yet.

    Each is a button that checks or unchecks it. Save and Cancel are on the reply keyboard.
    """
    labels = {**{str(chat.ref): chat.label for chat in recent}, **titles}
    shown = draft.shown
    if draft.chats:
        text = t.chats_label + ", ".join(labels.get(chat, chat) for chat in draft.chats) + "\n\n" + t.chats_more
    else:
        text = t.chats_recent if recent or shown else t.chats_empty
    if note:
        text = note + "\n\n" + text
    picked = set(draft.chats)
    rows: list[list[Callback | WebApp | Link]] = []
    for chat in shown:
        label = labels.get(chat, chat)
        rows.append([Callback("✓ " + label if chat in picked else label, CHAT + chat_key(chat))])
    for chat in recent:
        if str(chat.ref) not in shown:
            rows.append([Callback(chat.label, CHAT + chat_key(str(chat.ref)))])
    return text, rows


def _proposal(draft: Draft) -> Proposal | None:
    if draft.author and draft.query:
        return Proposal(draft.author, draft.author_not, draft.query, draft.terms)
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
            await self._replace(await self._get(user_id))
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
            await self._replace(await self._get(user_id))
            draft = Draft(
                user_id,
                "proposed",
                author=row.author,
                author_not=row.author_not,
                query=row.query,
                terms=row.terms,
                chats=tuple(str(ref) for ref in named_chats(row)),
                subscription_id=row.id,
                session=drafts.new_session(),
            )
            await self._event(draft, "draft.started", described=False)
            message_id = await self._screen.send(
                user_id,
                proposal_text(Proposal(row.author, row.author_not, row.query, row.terms), t, _title(draft, t))
                + "\n\n"
                + t.confirm_hint,
                [[Callback(t.confirm, CONFIRM), Callback(t.cancel, CANCEL)]],
            )
            await self._save(replace(draft, keyboard_msg_id=message_id))

    async def on_text(self, user_id: int, text: str) -> bool:
        """A message that is not a command. False when the user has no draft, so it is not for this flow."""
        async with self._locks[user_id]:
            draft = await self._get(user_id)
            cancel, save = text.strip() in CANCEL_LABELS, text.strip() in SAVE_LABELS
            if draft is None:
                if cancel or save:  # a reply keyboard left from a flow that is over: it goes, and nothing else happens
                    await self._screen.hide_picker(user_id)
                return cancel or save
            t = await self._texts(user_id)
            if cancel and draft.stage == "chats":
                # Picked chats would be lost, so Cancel asks first.
                await self._screen.send(
                    user_id,
                    t.cancel_ask
                    if draft.subscription_id is None
                    else t.edit_cancel_ask.format(id=draft.subscription_id),
                    [
                        [
                            Callback(t.cancel_yes, CANCEL_YES + draft.session, "danger"),
                            Callback(t.cancel_no, CANCEL_NO + draft.session),
                        ]
                    ],
                )
            elif cancel:  # the same word typed before the chats stage
                await self._cancel(draft, t)
            elif save and draft.stage == "chats":
                proposal = _proposal(draft)
                notice = await self._finish(draft, proposal, t) if proposal is not None else t.stale
                if notice:
                    await self._screen.send(user_id, notice)
            elif draft.stage == "chats":
                await self._add_chats(draft, text, t)
            else:
                await self._describe(draft, text.strip(), t)
            return True

    async def on_button(self, user_id: int, message_id: int, data: str) -> str | None:
        """A tap on one of the flow's buttons. Returns a short notice for the tap, if any."""
        async with self._locks[user_id]:
            t = await self._texts(user_id)
            draft = await self._get(user_id)
            if data.startswith((CANCEL_YES, CANCEL_NO)):
                return await self._answer_cancel(user_id, draft, message_id, data, t)
            if draft is None or draft.keyboard_msg_id != message_id:
                await self._stale(user_id)
                await self._screen.clear_keyboard(user_id, message_id)
                return t.stale
            if data == CANCEL:
                await self._cancel(draft, t)
                return None
            proposal = _proposal(draft)
            if data == CONFIRM and draft.stage == "proposed" and proposal is not None:
                await self._event(draft, "draft.confirmed")
                await self._screen.edit(
                    user_id, message_id, proposal_text(proposal, t, _title(draft, t)) + "\n\n" + t.confirmed
                )
                draft = replace(draft, stage="chats", dialog=())
                # One keyboard per message: the prompt carries the reply keyboard, the chats message the inline one.
                await self._screen.show_picker(
                    user_id,
                    f"{t.chats_ask} {t.pick_prompt}",
                    PickerLabels(t.pick_group, t.pick_channel, t.save, t.cancel),
                )
                text, keyboard = await self._chats_screen(draft, t)
                # Nothing to suggest, and so nothing to tap: no message until a chat is picked.
                chats_msg_id = await self._screen.send(user_id, text, keyboard) if keyboard else None
                await self._save(replace(draft, keyboard_msg_id=chats_msg_id))
                return None
            if data.startswith(CHAT) and draft.stage == "chats":
                return await self._toggle(draft, message_id, data.removeprefix(CHAT), t)
            if data == SAVE and draft.stage == "chats" and proposal is not None:
                return await self._finish(draft, proposal, t)
            await self._stale(user_id)
            await self._screen.clear_keyboard(user_id, message_id)
            return t.stale

    async def _cancel(self, draft: Draft, t: Texts, question_id: int | None = None) -> None:
        """Drop the draft. In the chats stage Cancel is a button of the reply keyboard, which goes with it.

        `question_id` is the message that asked to confirm; it becomes the answer instead of a new message.
        """
        user_id = draft.user_id
        await self._event(draft, "draft.cancelled", stage=draft.stage)
        await asyncio.to_thread(drafts.delete, self._db_path, user_id)
        await self._clear(draft)
        if draft.stage == "chats":
            await self._screen.hide_picker(user_id)
        cancelled = (t.cancelled if draft.subscription_id is None else t.edit_cancelled).format(
            id=draft.subscription_id
        )
        if question_id is None:
            await self._screen.send(user_id, cancelled)
        else:
            await self._screen.edit(user_id, question_id, cancelled)

    async def _answer_cancel(
        self, user_id: int, draft: Draft | None, message_id: int, data: str, t: Texts
    ) -> str | None:
        """Yes or No under the question Cancel asked. It acts only on the draft it asked about."""
        yes = data.startswith(CANCEL_YES)
        session = data.removeprefix(CANCEL_YES if yes else CANCEL_NO)
        if draft is None or draft.session != session:
            await self._stale(user_id)
            await self._screen.clear_keyboard(user_id, message_id)
            return t.stale
        if yes:
            await self._cancel(draft, t, message_id)
        else:
            await self._screen.delete(user_id, message_id)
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
                terms=answer.terms,
                dialog=(),
                keyboard_msg_id=message_id,
            )
        )

    async def on_picked(self, user_id: int, picks: Sequence[Picked]) -> None:
        """Chats the user chose with the picker buttons. Outside the chats stage there is nothing to add them to."""
        async with self._locks[user_id]:
            draft = await self._get(user_id)
            if draft is None or draft.stage != "chats":
                await self._screen.hide_picker(user_id)  # left from a flow that is over
                return
            t = await self._texts(user_id)
            found: list[str] = []
            notes: list[str] = []
            for pick in picks:
                title = pick.title or str(pick.chat_id)
                if pick.basic_group:
                    notes.append(t.pick_basic_group.format(title=title))
                    continue
                if pick.username:
                    ref = Username(pick.username.lower())
                elif pick.broadcast:
                    notes.append(t.pick_private_channel.format(title=title))
                    continue
                else:
                    ref = ChatId(pick.chat_id)
                await asyncio.to_thread(
                    drafts.remember_chat,
                    self._db_path,
                    ref,
                    pick.title,
                    pick.chat_id if isinstance(ref, ChatId) else None,
                )
                found.append(str(ref))
            await self._apply_chats(draft, found, [], t, notes, source="picker")

    async def _add_chats(self, draft: Draft, text: str, t: Texts) -> None:
        found, bad = extract_chats(text)
        notes = [t.unreadable.format(chats=", ".join(bad))] if bad else []
        await self._apply_chats(draft, found, bad, t, notes, source="text")

    async def _apply_chats(
        self, draft: Draft, found: list[str], bad: list[str], t: Texts, notes: list[str], *, source: str
    ) -> None:
        """Add chats the user sent or picked to the draft and show the chats screen again."""
        by_id = await self._unread_by_id(found)
        picked = len(dict.fromkeys([*draft.chats, *found]))
        await self._event(
            draft,
            "draft.chats_sent",
            found=len(found),
            unreadable=len(bad),
            bot_needed=len(by_id),
            chats=min(picked, MAX_CHATS),
            source=source,
        )
        if not found and not notes:
            await self._screen.send(draft.user_id, t.not_found)
            return
        chats = list(dict.fromkeys([*draft.chats, *found]))
        if by_id:
            notes.insert(0, t.bot_needed)
        if len(chats) > MAX_CHATS:
            chats = chats[:MAX_CHATS]
            notes.append(t.too_many.format(max=MAX_CHATS))
        draft = replace(draft, chats=tuple(chats), listed=tuple(dict.fromkeys([*draft.shown, *chats])))
        # One chats message at a time: the old one goes, and the new one lands under what the user just sent.
        if draft.keyboard_msg_id is not None:
            await self._screen.delete(draft.user_id, draft.keyboard_msg_id)
        text, keyboard = await self._chats_screen(draft, t, " ".join(notes))
        await self._save(replace(draft, keyboard_msg_id=await self._screen.send(draft.user_id, text, keyboard)))

    async def _unread_by_id(self, chats: Sequence[str]) -> set[str]:
        """The chats named by ID that barabot does not read yet.

        A t.me/c/... link carries only the chat's ID, and Telegram lets nobody into a chat
        by ID. The link is kept: once the subscription is saved and the joiner fails it,
        the owner gets a button that adds the bot to the chat, see groups.py.
        """
        ids = {ref.id: chat for chat in chats if isinstance(ref := parse_chat(chat), ChatId)}
        read = await asyncio.to_thread(drafts.read_chat_ids, self._db_path, list(ids))
        return {chat for chat_id, chat in ids.items() if chat_id not in read}

    async def _toggle(self, draft: Draft, message_id: int, key: str, t: Texts) -> str | None:
        """Uncheck a picked chat, or check a listed or recent one. An unchecked chat stays in the list."""
        shown = draft.shown
        listed = next((chat for chat in shown if chat_key(chat) == key), None)
        chat = listed or next(
            (str(c.ref) for c in await self._recent(draft.user_id) if chat_key(str(c.ref)) == key), None
        )
        if chat is None:
            await self._stale(draft.user_id)
            return t.stale
        picked = chat not in draft.chats
        if picked and len(draft.chats) >= MAX_CHATS:
            return t.too_many.format(max=MAX_CHATS)
        chats = (*draft.chats, chat) if picked else tuple(c for c in draft.chats if c != chat)
        await self._event(draft, "draft.chat_tapped", picked=picked)
        draft = replace(draft, chats=chats, listed=shown if listed else (*shown, chat))
        text, keyboard = await self._chats_screen(draft, t)
        await self._screen.edit(draft.user_id, message_id, text, keyboard)
        await self._save(draft)
        return None

    async def _finish(self, draft: Draft, proposal: Proposal, t: Texts) -> str | None:
        if not draft.chats:
            return t.no_chats
        user_id = draft.user_id
        message_id = draft.keyboard_msg_id
        open_app = [[WebApp(t.open_subscriptions, self._miniapp_url)]]
        try:
            row = await self._api.save_subscription(
                user_id,
                draft.subscription_id,
                author=proposal.author,
                author_not=proposal.author_not,
                query=proposal.query,
                terms=proposal.terms,
                chats=draft.chats,
            )
        except SubscriptionNotFound:
            # Removed while the user was changing it; the draft has nothing left to save into.
            await asyncio.to_thread(drafts.delete, self._db_path, user_id)
            await self._clear(draft)
            await self._screen.hide_picker(user_id)
            await self._screen.send(user_id, t.edit_missing.format(id=draft.subscription_id), open_app)
            return None
        except ApiError as exc:
            await self._screen.send(user_id, t.save_failed.format(error=exc))
            return None
        await self._event(draft, "draft.saved", subscription_id=row.id, chats=len(draft.chats))
        await asyncio.to_thread(drafts.link_turns, self._db_path, draft.session, row.id)
        await asyncio.to_thread(drafts.delete, self._db_path, user_id)
        if message_id is not None:
            await self._screen.clear_keyboard(user_id, message_id)
        await self._screen.hide_picker(user_id)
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
            fields = {
                "author": answer.author,
                "author_not": answer.author_not,
                "query": answer.query,
                "terms": answer.terms,
            }
        shown = None
        if current is not None:
            shown = {
                "author": current.author,
                "author_not": current.author_not,
                "query": current.query,
                "terms": list(current.terms),
            }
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
        titles = await asyncio.to_thread(drafts.titles, self._db_path, draft.shown)
        return chats_screen(draft, recent, titles, t, note)

    async def _replace(self, old: Draft | None) -> None:
        """Take the buttons off a draft a new one replaces, the reply keyboard of the chats stage included."""
        if old is None:
            return
        await self._clear(old)
        if old.stage == "chats":
            await self._screen.hide_picker(old.user_id)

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
