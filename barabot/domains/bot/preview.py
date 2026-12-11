"""/preview and /why in the bot, and the message for a preview that finished late.

    /preview ID [hours]   run a preview job for the user's subscription
                          (barabot/domains/processor/preview.py), show its
                          stages in a thinking draft, and answer with what
                          barabot reads of each chat and the listings that
                          would have matched. A job that outlasts BOT_WAIT
                          (chats still being joined) goes on; its result
                          comes as a message of its own when it is done.
    /why, as a reply      which of the user's subscriptions matched the
    to a listing message  listing and with what probabilities, read from
                          `deliveries` (the bot's message to the listing)
                          and `matches` (the decisions on that version),
                          see barabot/domains/processor/explain.py. A plain
                          reply goes to the bot's agent instead, with the
                          post as context, see agent.py.

Both answer in plain text within Telegram's 4096 characters: at most
MAX_SHOWN listings, each a short snippet, its probabilities and its link.

`PreviewPointer` is the `LateResult` of preview jobs: when a job finishes
after its caller stopped waiting, a job the bot started (/preview, or the
bot's agent) comes as the full answer, and an MCP user gets a pointer to
ask their assistant, whose turn has ended.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

from barabot.core import events
from barabot.domains.bot import language
from barabot.domains.bot.addsub import Screen
from barabot.domains.bot.notifier import BotSender, Undeliverable
from barabot.domains.bot.texts import Texts, texts
from barabot.domains.bot.thinking import Drafts
from barabot.domains.processor.explain import Check, Reason, delivered_checks
from barabot.domains.processor.matching import AUTHOR_MIN, FITS_MIN
from barabot.domains.processor.preview import DONE, RUNNING, PreviewJob, PreviewRefused, Previews
from barabot.domains.processor.replay import DEFAULT_HOURS, ChatReport, History

log = logging.getLogger(__name__)

BOT_WAIT = 60.0  # seconds /preview waits for its job before the result comes later
MAX_SHOWN = 10  # matched listings listed in one answer
SNIPPET = 140
MAX_MESSAGE = 4000  # Telegram allows 4096 characters

_ARGS = re.compile(r"#?(\d+)(?:\s+(\d+))?")


def render_preview(job: PreviewJob, t: Texts) -> str:
    """A finished job as one message: the title, the chats, the count, then the matched listings."""
    if job.status != DONE or job.result is None:
        return t.preview_error
    result = job.result
    if job.subscription_id is None:
        title = t.preview_title_texts.format(query=job.wording.query, hours=job.hours)
    else:
        title = t.preview_title.format(id=job.subscription_id, hours=job.hours)
    lines = [title, ""]
    if result.chats:
        lines += [t.preview_chats, *(_chat_line(chat, t) for chat in result.chats), ""]
    matched = result.matched
    if result.available > len(result.listings):
        lines.append(t.preview_capped.format(checked=result.checked, available=result.available, matched=len(matched)))
    else:
        lines.append(t.preview_checked.format(checked=result.checked, matched=len(matched)))
    if result.failed:
        lines.append(t.preview_failed_posts.format(count=result.failed))
    if result.stopped == "budget":
        lines.append(t.preview_budget)
    for n, item in enumerate(matched[:MAX_SHOWN], 1):
        snippet = item.snippet if len(item.snippet) <= SNIPPET else item.snippet[: SNIPPET - 1] + "…"
        entry = t.preview_item.format(n=n, snippet=snippet or "…", author_p=item.author_p, p_fits=item.p_fits)
        lines += ["", entry + (f"\n{item.link}" if item.link else "")]
    if len(matched) > MAX_SHOWN:
        lines += ["", t.preview_more.format(count=len(matched) - MAX_SHOWN)]
    return _fit("\n".join(lines))


def _chat_line(chat: ChatReport, t: Texts) -> str:
    name = chat.title or chat.chat
    since = (chat.since or "")[:16] + " UTC" if chat.since else "?"
    match chat.history:
        case History.FULL:
            return t.chat_full.format(chat=name, since=since)
        case History.PULLING:
            return t.chat_pulling.format(chat=name)
        case History.BOT:
            return t.chat_bot.format(chat=name, since=since)
        case History.JOINING:
            return t.chat_joining.format(chat=name)
        case _:
            return t.chat_none.format(chat=name)


def _fit(text: str) -> str:
    return text if len(text) <= MAX_MESSAGE else text[: MAX_MESSAGE - 1] + "…"


def _stage(job: PreviewJob, t: Texts) -> str:
    """The step a running job is at, for the thinking draft."""
    if job.status == RUNNING:
        if job.total:
            return t.step_checking.format(checked=job.checked, total=job.total)
        return t.step_collecting
    waiting = [chat.title or chat.chat for chat in job.chats if chat.waiting]
    if waiting:
        return t.step_waiting.format(chats=", ".join(waiting))
    return t.step_collecting


# --- /why -----------------------------------------------------------------


def render_why(found: list[Check], t: Texts) -> str:
    if not found:
        return t.why_gone
    lines = [t.why_title]
    for check in found:
        values = {
            "id": check.subscription_id,
            "author": check.author,
            "query": check.query,
            "author_p": check.author_p,
            "p_fits": check.p_fits,
            "author_min": AUTHOR_MIN,
            "fits_min": FITS_MIN,
        }
        line = _why_line(check.reason, t).format(**values)
        if check.round == 2:
            line += t.why_photos
        if check.earlier_wording:
            line += t.why_old_wording
        lines.append(line)
    return _fit("\n\n".join(lines))


def _why_line(reason: Reason, t: Texts) -> str:
    match reason:
        case "matched":
            return t.why_matched
        case "author_low":
            return t.why_author_low
        case "unclear":
            return t.why_unclear
        case "not_fits":
            return t.why_not_fits
        case "unsure":
            return t.why_unsure


# --- the flow -------------------------------------------------------------


class PreviewFlow:
    def __init__(self, db_path: Path, previews: Previews, screen: Screen, drafts: Drafts) -> None:
        self._db_path = db_path
        self._previews = previews
        self._screen = screen
        self._drafts = drafts

    async def preview(self, user_id: int, rest: str) -> None:
        t = texts(await asyncio.to_thread(language.get, self._db_path, user_id))
        args = _ARGS.fullmatch(rest)
        if args is None:
            await self._screen.send(user_id, t.preview_ask)
            return
        subscription_id = int(args.group(1))
        hours = int(args.group(2)) if args.group(2) else DEFAULT_HOURS
        draft = self._drafts(user_id)
        await draft.step(t.step_subscription)
        try:
            job_id = await self._previews.start(user_id, "bot", subscription_id=subscription_id, hours=hours)
        except PreviewRefused as exc:
            await self._screen.send(user_id, t.preview_refused.format(error=exc))
            await draft.close()
            return

        async def progress(job: PreviewJob) -> None:
            await draft.step(_stage(job, t))

        job = await self._previews.wait(user_id, job_id, BOT_WAIT, progress)
        if job is None or not job.finished:
            await self._screen.send(user_id, t.preview_later)
        else:
            await self._screen.send(user_id, render_preview(job, t))
        await draft.close()

    async def why(self, user_id: int, reply_to: int | None) -> None:
        """Answer /why, a reply to a listing message."""
        t = texts(await asyncio.to_thread(language.get, self._db_path, user_id))
        if reply_to is None:
            await self._screen.send(user_id, t.why_ask)
            return
        draft = self._drafts(user_id)
        await draft.step(t.step_post)
        found = await asyncio.to_thread(delivered_checks, self._db_path, user_id, reply_to)
        if found is None:
            await self._screen.send(user_id, t.why_unknown)
        else:
            await draft.step(t.step_matches)
            await self._screen.send(user_id, render_why(found, t))
        await draft.close()
        await events.arecord(
            self._db_path,
            user_id,
            "bot",
            "why.answered",
            found=found is not None,
            matched=sum(check.matched for check in found or ()),
            checked=len(found or ()),
        )


class PreviewPointer:
    """Tells the user about a preview that finished after its caller stopped waiting."""

    def __init__(self, db_path: Path, sender: BotSender) -> None:
        self._db_path = db_path
        self._sender = sender

    async def __call__(self, job: PreviewJob) -> None:
        t = texts(await asyncio.to_thread(language.get, self._db_path, job.user_id))
        if job.surface == "bot":
            text = render_preview(job, t)
        elif job.result is None:
            text = t.preview_error
        else:
            text = t.preview_ready.format(
                query=job.wording.query, matched=len(job.result.matched), checked=job.result.checked
            )
        try:
            await self._sender.send(job.user_id, text)
        except Undeliverable as exc:
            log.warning("Cannot tell user %d that preview %s is ready: %s", job.user_id, job.id, exc)
            return
        await events.arecord(
            self._db_path,
            job.user_id,
            "bot" if job.surface == "bot" else "mcp",
            "preview.pointed",
            subscription_id=job.subscription_id,
            job=job.id,
            matched=len(job.result.matched) if job.result else 0,
        )
