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

Everything the user reads comes from `texts.py`, except the agent's own
answer, which is in the user's language. A provider failure or a timeout
gets a short apology, never a traceback.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from barabot.api import BarabotApi, SubscriptionNotFound, SubscriptionRow
from barabot.core import events
from barabot.domains.agent import proposals
from barabot.domains.agent.agent import Agent, PendingCall, TurnResult
from barabot.domains.bot import language
from barabot.domains.bot.addsub import Callback, Screen
from barabot.domains.bot.removesub import full_text
from barabot.domains.bot.texts import Texts, texts
from barabot.domains.bot.thinking import Draft, Drafts
from barabot.domains.mcp.local import ToolOutcome
from barabot.domains.processor.explain import delivered_post

log = logging.getLogger(__name__)

PREFIX = "agent:"
CONFIRM = PREFIX + "ok:"  # + proposal ID
CANCEL = PREFIX + "no:"  # + proposal ID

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


def answer_text(result: TurnResult | None, t: Texts) -> str:
    """What the user reads after a turn: the agent's words, or why there are none."""
    if result is not None and result.answer:
        return fit(result.answer)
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

    async def on_text(self, user_id: int, text: str, reply_to: int | None = None, replied: str | None = None) -> None:
        """A plain message; `reply_to` the bot message it replies to and `replied` that message's text."""
        t = await self._texts(user_id)
        draft = self._drafts(user_id)
        context = await self._context(user_id, reply_to, replied)
        result: TurnResult | None
        try:
            result = await self._agent.turn(user_id, text, _Steps(draft, t), context=context)
        except Exception:
            log.exception("Agent turn for user %d failed", user_id)
            result = None
        await self._screen.send(user_id, answer_text(result, t))
        if result is not None and result.pending is not None:
            await self._propose(user_id, result.pending, t)
        await draft.close()

    async def on_button(self, user_id: int, message_id: int, data: str) -> str | None:
        """Confirm or Cancel on a proposal. Returns a short notice for the tap, if any."""
        t = await self._texts(user_id)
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
