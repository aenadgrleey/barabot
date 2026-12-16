"""Agent mode in the bot: a plain message goes to the agent, and a change waits for Confirm.

`BotService` hands `on_text` every message that is not a command and that
no /addsub or /editsub draft takes. A turn of the agent
(barabot/domains/agent) runs with a thinking draft whose lines are the
tools it calls ("Reading your subscriptions", "Checking recent posts in
@flats"), then its answer is sent as plain text.

A reply carries context. A reply to a listing notification gives the agent
the post's link and the notification's text, so "why did I get this?" or
"not this kind" reach explain_post and a rewording; a reply to any other
bot message gives that message's text.

Changes. When the agent called a tool that is not read-only, the turn
ends with a `PendingCall`. It is kept in `agent_proposals` and shown as a
card: what the subscription will be, or what changes from what to what,
with Confirm and Cancel. Confirm runs exactly the stored call through the
same in-process path as the agent's own calls, as the user who tapped;
the card then says what happened, and the agent reads it in its
conversation next turn. Only the user's newest proposal acts, for a day;
a newer one takes the buttons off the older cards. The flow keeps no
other state, like /removesub: the proposal ID travels in the callback data.

Questions. When the agent called ask_user, the turn ends with a
`Question`: its text with one button per option. A question about chats
also gets the user's earlier chats as buttons and Telegram's chat picker
under the message box. A tap, or a chat picked there, is the user's answer:
the question message shows it, and it goes to the agent as their next
message, with a note that it answers the question. A message the user
writes instead closes the question and takes its buttons off. Like a
proposal, only the newest question acts, for a day (`asks.py`). A tap
answers Telegram at once; the turn it starts runs after.

Everything the user reads comes from `texts.py`, except the agent's own
answer, which is in the user's language. A provider failure or a timeout
gets a short apology, never a traceback.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Coroutine, Sequence
from pathlib import Path
from typing import Any

from barabot.api import BarabotApi, SubscriptionNotFound, SubscriptionRow
from barabot.core import events
from barabot.core.chats import ChatId, Username
from barabot.domains.agent import asks, proposals
from barabot.domains.agent.agent import Agent, PendingCall, Question, TurnResult
from barabot.domains.bot import drafts, language
from barabot.domains.bot.addsub import Callback, Picked, PickerLabels, Screen
from barabot.domains.bot.removesub import full_text
from barabot.domains.bot.texts import Texts, texts
from barabot.domains.bot.thinking import Draft, Drafts
from barabot.domains.mcp.local import ToolOutcome
from barabot.domains.processor.explain import delivered_post

log = logging.getLogger(__name__)

PREFIX = "agent:"
CONFIRM = PREFIX + "ok:"  # + proposal ID
CANCEL = PREFIX + "no:"  # + proposal ID
ANSWER = PREFIX + "ask:"  # + question ID + ":" + the option's index
MAX_BUTTONS = 10  # options and earlier chats under a question

MAX_ANSWER = 4000  # Telegram allows 4096 characters
MAX_REPLIED = 1500  # characters of a replied-to message the agent reads
MAX_NOTE_RESULT = 1500  # characters of a confirmed tool's result the agent reads

# For the model, so in English whatever the user's language.
REPLY_TO_LISTING = """\
The user replies to the bot's notification about the post {link}. The notification said:
<<<
{text}
>>>
explain_post with that link tells which of their subscriptions matched the post and how surely."""
REPLY_TO_MESSAGE = """\
The user replies to this earlier bot message:
<<<
{text}
>>>"""
CONFIRMED = "(The user pressed Confirm on your proposed {tool} call. The bot ran it; the tool returned: {result})"
CONFIRM_FAILED = "(The user pressed Confirm on your proposed {tool} call. The bot ran it, and it failed: {result})"
CANCELLED = "(The user pressed Cancel on your proposed {tool} call. Nothing changed.)"
ANSWERED = 'The user answers your ask_user question "{question}" by tapping a button.'
PICKED = 'The user answers your ask_user question "{question}" by picking chats in Telegram\'s chat picker.'
BASIC_GROUP = "{title} (an old basic group: barabot cannot read it; it must be upgraded to a supergroup)"
PRIVATE_CHANNEL = "{title} (a private channel without a username: barabot needs its invite link)"


class _Steps:
    """The agent's tool calls as thinking steps in the draft."""

    def __init__(self, draft: Draft, t: Texts) -> None:
        self._draft = draft
        self._t = t
        self._started = False

    async def thinking(self) -> None:
        if not self._started:
            self._started = True
            await self._draft.step(self._t.step_agent_thinking)

    async def tool(self, name: str, arguments: dict[str, Any], read_only: bool) -> None:
        await self._draft.step(step(name, arguments, self._t))

    async def result(self, name: str, outcome: ToolOutcome) -> None:
        return None


def step(tool: str, arguments: dict[str, Any], t: Texts) -> str:
    """The thinking line for a tool call."""
    match tool:
        case "list_subscriptions":
            return t.step_agent_subscriptions
        case "list_recent_chats":
            return t.step_agent_recent_chats
        case "ask_user":
            return t.step_agent_ask
        case "preview_subscription":
            chats = arguments.get("chats")
            if isinstance(chats, list) and chats:
                return t.step_agent_preview.format(chats=", ".join(str(chat) for chat in chats[:3]))
            return t.step_agent_preview_saved.format(id=arguments.get("subscription_id", "?"))
        case "get_preview":
            return t.step_agent_get_preview
        case "explain_post":
            return t.step_matches
        case "add_subscription":
            return t.step_agent_add
        case "update_subscription":
            return t.step_agent_update
        case "remove_subscription":
            return t.step_agent_remove
        case _:
            return t.step_agent_tool.format(tool=tool)


def fit(text: str) -> str:
    return text if len(text) <= MAX_ANSWER else text[: MAX_ANSWER - 1] + "…"


def answer_text(result: TurnResult | None, t: Texts) -> str | None:
    """What the user reads after a turn: the agent's words, or why there are none; None when its question
    says it all."""
    if result is not None and result.answer:
        return fit(result.answer)
    if result is not None and result.question is not None:
        return None
    if result is None or result.outcome == "failed":
        return t.agent_failed
    if result.pending is not None:
        return t.agent_proposed
    if result.outcome == "round_cap":
        return t.agent_round_cap
    return t.agent_empty


def card(call: PendingCall, row: SubscriptionRow | None, t: Texts) -> str:
    """A proposed change as the user confirms it: the new subscription, or what changes in one."""
    args = call.arguments
    if call.tool == "add_subscription":
        lines = [t.agent_add_title, "", t.posts_from + str(args.get("author", ""))]
        if args.get("author_not"):
            lines.append(t.not_from + str(args["author_not"]))
        lines += [t.about + str(args.get("query", "")), t.chats_label + _chats(args.get("chats"))]
        return "\n".join(lines)
    subscription_id = args.get("subscription_id", "?")
    if call.tool == "remove_subscription":
        text = t.remove_confirm.format(id=subscription_id)
        if row is not None:
            text += "\n\n" + full_text(row, t)
        return text + "\n\n" + t.remove_warning
    if call.tool == "update_subscription":
        lines = [t.agent_update_title.format(id=subscription_id)]
        fields = (
            ("author", t.posts_from, row.author if row else None),
            ("author_not", t.not_from, row.author_not if row else None),
            ("query", t.about, row.query if row else None),
        )
        for name, label, old in fields:
            if name in args and args[name] is not None:
                new = str(args[name]) or t.agent_none
                lines += ["", label + new]
                if row is not None and (old or "") != str(args[name]):
                    lines.append(t.agent_was.format(value=old or t.agent_none))
        if args.get("chats") is not None:
            lines += ["", t.chats_label + _chats(args["chats"])]
            if row is not None:
                lines.append(t.agent_was.format(value=", ".join(chat.title or str(chat.ref) for chat in row.chats)))
        return "\n".join(lines)
    return f"{call.tool}\n{json.dumps(args, ensure_ascii=False, indent=1)}"


def _chats(chats: object) -> str:
    return ", ".join(str(chat) for chat in chats) if isinstance(chats, list) else ""


def question_options(question: Question, recent: Sequence[drafts.RecentChat]) -> list[asks.Option]:
    """The buttons of a question: its options, then the user's earlier chats when it asks about chats."""
    options = [asks.Option(option, option) for option in question.options]
    if question.chats:
        named = set(question.options)
        for chat in recent:
            ref = str(chat.ref)
            if ref not in named and chat.label not in named:
                options.append(asks.Option(chat.label, f"{ref} ({chat.title})" if chat.title else ref))
    return options[:MAX_BUTTONS]


def picked_answer(picks: Sequence[Picked]) -> tuple[list[str], list[str], list[tuple[ChatId | Username, Picked]]]:
    """What the agent reads of chats picked in Telegram's picker, their labels, and the chats barabot can name."""
    values: list[str] = []
    labels: list[str] = []
    usable: list[tuple[ChatId | Username, Picked]] = []
    for pick in picks:
        title = pick.title or str(pick.chat_id)
        labels.append(title)
        if pick.basic_group:
            values.append(BASIC_GROUP.format(title=title))
            continue
        if pick.username:
            ref: ChatId | Username = Username(pick.username.lower())
        elif pick.broadcast:
            values.append(PRIVATE_CHANNEL.format(title=title))
            continue
        else:
            ref = ChatId(pick.chat_id)
        usable.append((ref, pick))
        values.append(f"{ref} ({pick.title})" if pick.title else str(ref))
    return values, labels, usable


def done_text(call: PendingCall, outcome: ToolOutcome, t: Texts) -> str:
    """The line under a confirmed card."""
    if outcome.is_error:
        return t.agent_change_failed.format(error=outcome.text.removeprefix(f"Error executing tool {call.tool}: "))
    structured = outcome.structured or {}
    subscription_id = structured.get("id", call.arguments.get("subscription_id", "?"))
    if call.tool == "add_subscription":
        return t.saved.format(id=subscription_id)
    if call.tool == "update_subscription":
        return t.updated.format(id=subscription_id)
    if call.tool == "remove_subscription":
        return t.remove_done.format(id=call.arguments.get("subscription_id", "?"))
    return outcome.text


class AgentFlow:
    def __init__(self, db_path: Path, agent: Agent, screen: Screen, drafts: Drafts, api: BarabotApi) -> None:
        self._db_path = db_path
        self._agent = agent
        self._screen = screen
        self._drafts = drafts
        self._api = api
        self._tasks: set[asyncio.Task[None]] = set()

    async def on_text(self, user_id: int, text: str, reply_to: int | None = None, replied: str | None = None) -> None:
        """A plain message; `reply_to` the bot message it replies to and `replied` that message's text."""
        await self._close_questions(user_id)
        await self._turn(user_id, text, await self._context(user_id, reply_to, replied))

    async def on_picked(self, user_id: int, picks: Sequence[Picked]) -> bool:
        """Chats picked in Telegram's picker as the answer to the agent's question; False when no question of the
        user's showed the picker."""
        ask = await asyncio.to_thread(asks.answer_picked, self._db_path, user_id)
        if ask is None:
            return False
        await self._screen.hide_picker(user_id)
        values, labels, usable = picked_answer(picks)
        for ref, pick in usable:  # so the agent's subscription shows the chat by name
            chat_id = pick.chat_id if isinstance(ref, ChatId) else None
            await asyncio.to_thread(drafts.remember_chat, self._db_path, ref, pick.title, chat_id)
        await self._answered(user_id, ask, ", ".join(labels), ", ".join(values), PICKED, "picker")
        return True

    async def settled(self) -> None:
        """Wait for the turns that taps started."""
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _turn(self, user_id: int, text: str, context: str | None) -> None:
        t = await self._texts(user_id)
        draft = self._drafts(user_id)
        result: TurnResult | None
        try:
            result = await self._agent.turn(user_id, text, _Steps(draft, t), context=context)
        except Exception:
            log.exception("Agent turn for user %d failed", user_id)
            result = None
        answer = answer_text(result, t)
        if answer is not None:
            await self._screen.send(user_id, answer)
        if result is not None and result.pending is not None:
            await self._propose(user_id, result.pending, t)
        if result is not None and result.question is not None:
            await self._ask(user_id, result.question, t)
        await draft.close()

    async def on_button(self, user_id: int, message_id: int, data: str) -> str | None:
        """Confirm or Cancel on a proposal, or an answer to a question. Returns a short notice for the tap, if any.

        An answer starts the agent's turn in the background, so Telegram hears about the tap at once.
        """
        t = await self._texts(user_id)
        if data.startswith(ANSWER):
            return await self._on_answer(user_id, message_id, data, t)
        action, _, raw_id = data.removeprefix(PREFIX).partition(":")
        decision: proposals.Decision | None = "confirmed" if action == "ok" else "cancelled" if action == "no" else None
        decided = None
        if decision is not None and raw_id.isdigit():
            decided = await asyncio.to_thread(proposals.decide, self._db_path, user_id, int(raw_id), decision)
        if decided is None:
            await events.arecord(self._db_path, user_id, "bot", "bot.stale_button", flow="agent")
            await self._screen.clear_keyboard(user_id, message_id)
            return t.stale
        call = PendingCall(decided.tool, decided.arguments)
        shown = card(call, await self._row(user_id, call), t)
        if decision == "cancelled":
            await self._screen.edit(user_id, message_id, shown + "\n\n" + t.agent_cancelled)
            await self._agent.note(user_id, CANCELLED.format(tool=call.tool))
            await events.arecord(self._db_path, user_id, "bot", "agent.cancelled", tool=call.tool)
            return None
        outcome = await self._agent.tools.call(user_id, call.tool, call.arguments)
        await self._screen.edit(user_id, message_id, shown + "\n\n" + done_text(call, outcome, t))
        note = CONFIRM_FAILED if outcome.is_error else CONFIRMED
        await self._agent.note(user_id, note.format(tool=call.tool, result=outcome.text[:MAX_NOTE_RESULT]))
        await events.arecord(self._db_path, user_id, "bot", "agent.confirmed", tool=call.tool, ok=not outcome.is_error)
        return None

    async def _propose(self, user_id: int, call: PendingCall, t: Texts) -> None:
        proposal, superseded = await asyncio.to_thread(proposals.add, self._db_path, user_id, call.tool, call.arguments)
        for message_id in superseded:
            await self._screen.clear_keyboard(user_id, message_id)
        text = card(call, await self._row(user_id, call), t) + "\n\n" + t.agent_confirm_hint
        buttons = [
            [Callback(t.confirm, f"{CONFIRM}{proposal.id}", "success"), Callback(t.cancel, f"{CANCEL}{proposal.id}")]
        ]
        message_id = await self._screen.send(user_id, fit(text), buttons)
        await asyncio.to_thread(proposals.shown, self._db_path, proposal.id, message_id)

    async def _ask(self, user_id: int, question: Question, t: Texts) -> None:
        recent = await asyncio.to_thread(drafts.recent_chats, self._db_path, user_id) if question.chats else []
        options = question_options(question, recent)
        ask, closed = await asyncio.to_thread(asks.add, self._db_path, user_id, question.text, options, question.chats)
        await self._clear(user_id, closed, keep_picker=question.chats)
        buttons = [[Callback(option.label, f"{ANSWER}{ask.id}:{i}")] for i, option in enumerate(options)]
        message_id = await self._screen.send(user_id, fit(question.text), buttons or None)
        await asyncio.to_thread(asks.shown, self._db_path, ask.id, message_id)
        if question.chats:
            await self._screen.show_picker(user_id, t.agent_pick_hint, PickerLabels(t.pick_group, t.pick_channel))

    async def _on_answer(self, user_id: int, message_id: int, data: str, t: Texts) -> str | None:
        raw_id, _, raw_index = data.removeprefix(ANSWER).partition(":")
        ask = None
        if raw_id.isdigit() and raw_index.isdigit():
            ask = await asyncio.to_thread(asks.answer, self._db_path, user_id, int(raw_id))
        index = int(raw_index) if raw_index.isdigit() else -1
        if ask is None or index >= len(ask.options):
            await events.arecord(self._db_path, user_id, "bot", "bot.stale_button", flow="agent")
            await self._screen.clear_keyboard(user_id, message_id)
            return t.stale
        if ask.picker:
            await self._screen.hide_picker(user_id)
        option = ask.options[index]
        self._spawn(self._answered(user_id, ask, option.label, option.value, ANSWERED, "button"))
        return None

    async def _answered(self, user_id: int, ask: asks.Ask, label: str, value: str, note: str, via: str) -> None:
        """Show the answer under the question and hand it to the agent as the user's message."""
        t = await self._texts(user_id)
        if ask.message_id is not None:
            await self._screen.edit(
                user_id, ask.message_id, fit(ask.question + "\n\n" + t.agent_answer.format(answer=label))
            )
        await events.arecord(self._db_path, user_id, "bot", "agent.answered", via=via)
        await self._turn(user_id, value, note.format(question=ask.question[:200]))

    async def _close_questions(self, user_id: int) -> None:
        closed = await asyncio.to_thread(asks.close, self._db_path, user_id)
        await self._clear(user_id, closed)

    async def _clear(self, user_id: int, closed: Sequence[asks.Ask], *, keep_picker: bool = False) -> None:
        """Take the buttons off closed questions, and the picker unless a new question shows it again."""
        for ask in closed:
            if ask.message_id is not None:
                await self._screen.clear_keyboard(user_id, ask.message_id)
        if not keep_picker and any(ask.picker for ask in closed):
            await self._screen.hide_picker(user_id)

    def _spawn(self, work: Coroutine[None, None, None]) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("An agent turn after a tap failed", exc_info=task.exception())

    async def _row(self, user_id: int, call: PendingCall) -> SubscriptionRow | None:
        """The subscription a change or removal names, as it is now; None when it is not the user's."""
        raw = call.arguments.get("subscription_id")
        if not isinstance(raw, int):
            return None
        try:
            return await self._api.get_subscription(user_id, raw)
        except SubscriptionNotFound:
            return None

    async def _context(self, user_id: int, reply_to: int | None, replied: str | None) -> str | None:
        if reply_to is None:
            return None
        quoted = (replied or "").strip()[:MAX_REPLIED]
        post = await asyncio.to_thread(delivered_post, self._db_path, user_id, reply_to)
        if post is not None:
            return REPLY_TO_LISTING.format(link=post.link or "(deleted)", text=quoted or "(not available)")
        if quoted:
            return REPLY_TO_MESSAGE.format(text=quoted)
        return None

    async def _texts(self, user_id: int) -> Texts:
        return texts(await asyncio.to_thread(language.get, self._db_path, user_id))
