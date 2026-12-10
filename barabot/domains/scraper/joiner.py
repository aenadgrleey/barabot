"""Join the chats that subscriptions name, so the scraper can read them.

Saving a subscription only stores its chats as `pending` (see
barabot/domains/bot/subscriptions.py). `JoinerService` runs `ChatJoiner`
as its own service on the scraper's Telegram client, which `__main__`
hands to both: through tgmux, a join made by the barabot integration is
also what assigns the chat to barabot. Each round
it takes the chats that an active subscription or a waiting preview
(barabot/domains/processor/preview.py) points to and that are

    pending     not tried yet
    requested   a join request waits for an admin; tried again every REQUESTED_RETRY
    failed      tried again every FAILED_RETRY, in case the chat changed

joins them one at a time and writes back the status, `joined_scraper` on
success, the chat ID and the title. Right after a join it reads the chat's
last BACKFILL_HOURS through the scraper's `HistoryPuller`, the loop the
startup backfill runs, so a chat joined later does not start empty and a
preview can replay it. Then every joined chat whose details were never looked up, or not
for DETAILS_REFRESH, gets its title, @username and small photo from
Telegram; the photo goes to the chat photos directory, where the Mini App
reads it. A new column with no details_at is how all chats get them once.
The database is the only link to the scraper: it reads every chat
marked joined_scraper. The scraper connects the client, so it starts before the
joiner and stops after it.

A chat named by ID can only fail here, unless the scraper is in it already.
Its owner is asked to add the bot instead, see barabot/domains/bot/groups.py,
and the bot then reads it, as `joined_bot`. The joiner leaves such a chat
alone: it does not write its status and does not look it up. A write
happens only if the row still has the status the round read.

A folder link (`t.me/addlist/<slug>`) is read once: its channels are
joined like any other chat, each becomes a `chats` row whose `parent_id`
is the folder row, and the folder row becomes `expanded`. Later edits to
the folder are not followed.

Before it joins a group by @username, the joiner asks Telegram what the chat looks like and
`route` decides who should come in, see route.py. A group whose joins need an admin's approval
is left for the bot: the row fails with needs_bot set, the chat's ID is stored, and the bot
asks the owner to add it, see barabot/domains/bot/groups.py. The joiner never tries such a
row again.

A joined chat stays on probation for PROBATION: the joiner checks that the scraper account
is still a member after each of those delays. Anti-spam bots in a group ask a new member to
prove they are human and remove whoever does not. The joiner does not answer them. A chat
that dropped the account fails the same way, with needs_bot set when it is a group, so the
bot is asked for instead of the same join being tried again.

Telegram limits joins, so there is a pause between them, randomised so that
it does not look like a timer, and a FloodWait ends the round and waits as
long as Telegram asks. Any other answer nobody expected is about one chat:
that chat stays as it was, the chats behind it still get their turn, and the
round raises the error once it is through.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from telethon import TelegramClient, errors, functions, types, utils

from barabot.core.chats import ChatId, ChatList, ChatRef, ChatStatus, Invite, Username, ref_from_row
from barabot.core.db import connect, transaction
from barabot.domains.scraper.route import Route, probe, route

log = logging.getLogger(__name__)

ROUND_INTERVAL = 30.0  # seconds between rounds when there is nothing to do
JOIN_PAUSE = 10.0  # seconds between two joins
MAX_LIST_CHATS = 50  # channels taken from one folder link
REQUESTED_RETRY = "-15 minutes"  # SQLite datetime modifiers
FAILED_RETRY = "-1 day"
PAUSE_SPREAD = 0.5  # a pause lasts between 1 - PAUSE_SPREAD and 1 + PAUSE_SPREAD of JOIN_PAUSE
PROBATION = (30, 300, 1800)  # seconds after a join when the joiner checks that the account is still in
DETAILS_REFRESH = "-7 days"

# Reads a newly joined chat's recent messages, by its chat ID; see service.HistoryPuller.
PullHistory = Callable[[int], Awaitable[int]]

# Telegram's answers that mean this reference will not get us into a chat.
_GONE = (
    errors.UsernameNotOccupiedError,
    errors.UsernameInvalidError,
    errors.InviteHashExpiredError,
    errors.InviteHashInvalidError,
    errors.InviteHashEmptyError,
    errors.ChannelPrivateError,
    errors.ChannelInvalidError,
    errors.ChatInvalidError,
    errors.UserBannedInChannelError,
)

# Telethon 1.46 has no classes for a dead folder link, so the RPC message is
# all we get. Without this, such a link would raise every round forever.
_SLUG_GONE = ("INVITE_SLUG_EXPIRED", "INVITE_SLUG_EMPTY")

# The tgmux gateway's answers about a chat that is not barabot's. They arrive as
# Telethon's ForbiddenError and are told apart by message, because tgmux is an
# optional extra. CHAT_NOT_OWNED is what looking a chat up by ID gets unless
# barabot already owns it, so a t.me/c/... link cannot bring in a new chat.
_NOT_OURS = {
    "CHAT_NOT_OWNED": "tgmux has not given barabot this chat, and a chat cannot be joined by ID: "
    "its owner is asked to add the bot",
    "CHAT_OWNED_BY_OTHER": "another tgmux integration owns this chat",
}


@dataclass(frozen=True)
class Outcome:
    status: ChatStatus
    chat_id: int | None = None
    title: str | None = None
    reason: str | None = None  # why it failed, for the log
    needs_bot: bool = False  # the bot should be added to this chat instead, see route.py


@dataclass(frozen=True)
class Due:
    """A `chats` row to try."""

    id: int
    ref: ChatRef
    status: ChatStatus


@dataclass(frozen=True)
class Child:
    """A chat extracted from a folder link, before its row is written."""

    kind: str
    value: str
    outcome: Outcome


def _for_bot(entity: Any, reason: str) -> Outcome:
    return Outcome(ChatStatus.FAILED, utils.get_peer_id(entity), getattr(entity, "title", None), reason, True)


def _joined(entity: Any) -> Outcome:
    return Outcome(ChatStatus.JOINED_SCRAPER, utils.get_peer_id(entity), getattr(entity, "title", None))


@dataclass(frozen=True)
class Details:
    """What a joined chat looks like in Telegram now."""

    title: str | None
    username: str | None  # without @, as Telegram spells it
    photo: str | None  # file name in the chat photos directory


def _username(entity: Any) -> str | None:
    if getattr(entity, "username", None):
        return entity.username
    # Chats with collectible usernames list them here instead.
    for name in getattr(entity, "usernames", None) or []:
        if name.active:
            return name.username
    return None


def _child(channel: types.Channel, outcome: Outcome) -> Child:
    chat_id = utils.get_peer_id(channel)
    if channel.username:
        return Child("username", channel.username.lower(), outcome)
    return Child("id", str(chat_id), outcome)


def _unusable_slug(exc: errors.RPCError) -> bool:
    """True when Telegram says this folder link will never work."""
    if isinstance(exc, _GONE):
        return True
    return any((exc.message or "").startswith(code) for code in _SLUG_GONE)


def _reason(exc: errors.RPCError) -> str:
    if isinstance(exc, _GONE):
        return type(exc).__name__
    return exc.message or type(exc).__name__


def _not_ours(exc: errors.ForbiddenError) -> str | None:
    """Why the gateway keeps this chat from barabot; None for any other refusal."""
    return _NOT_OURS.get(exc.message or "")


async def is_member(client: Any, chat: Any) -> bool:
    """Whether the scraper account is in the chat now. A chat the client has never seen raises ValueError."""
    try:
        channel = utils.get_input_channel(await client.get_input_entity(chat))
        result = await client(functions.channels.GetParticipantRequest(channel, types.InputPeerSelf()))  # pyright: ignore[reportArgumentType]  # get_input_channel raises TypeError rather than return None
    except (
        TypeError,
        errors.UserNotParticipantError,
        errors.ChannelPrivateError,
        errors.ChannelInvalidError,
        errors.UserBannedInChannelError,
    ):
        return False
    return not isinstance(result.participant, (types.ChannelParticipantBanned, types.ChannelParticipantLeft))


async def _bot_instead(client: Any, entity: Any) -> bool:
    """Whether the bot, not the scraper, should come into this chat, as route.py decides."""
    found = probe(entity)
    return found is not None and route(found) is Route.BOT and not await is_member(client, entity)


async def join(client: Any, ref: ChatRef) -> Outcome:
    """Join one chat on the scraper's client. FloodWaitError and unknown errors propagate."""
    try:
        match ref:
            case ChatId(chat_id):
                try:
                    entity = await client.get_entity(chat_id)
                except ValueError:
                    return Outcome(
                        ChatStatus.FAILED,
                        reason="not a member, and a chat cannot be joined by ID: its owner is asked to add the bot",
                    )
                if getattr(entity, "left", False):
                    await client(functions.channels.JoinChannelRequest(entity))
                return _joined(entity)
            case Username(name):
                try:
                    entity = await client.get_entity(name)
                except ValueError:
                    return Outcome(ChatStatus.FAILED, reason=f"no chat @{name}")
                if not isinstance(entity, types.Channel):
                    return Outcome(ChatStatus.FAILED, reason=f"@{name} is not a group or channel")
                if await _bot_instead(client, entity):
                    return _for_bot(entity, "joining needs an admin's approval; the bot is asked to come in instead")
                try:
                    await client(functions.channels.JoinChannelRequest(entity))  # pyright: ignore[reportArgumentType]  # Telethon converts the entity
                except errors.UserAlreadyParticipantError:
                    pass
                return _joined(entity)
            case Invite(hash_):
                try:
                    updates = await client(functions.messages.ImportChatInviteRequest(hash_))
                    return _joined(updates.chats[0])
                except errors.UserAlreadyParticipantError:
                    info = await client(functions.messages.CheckChatInviteRequest(hash_))
                    chat = getattr(info, "chat", None)
                    if chat is None:
                        return Outcome(ChatStatus.FAILED, reason="invite says we are a member but shows no chat")
                    return _joined(chat)
    except errors.InviteRequestSentError:
        return Outcome(ChatStatus.REQUESTED)
    except _GONE as exc:
        return Outcome(ChatStatus.FAILED, reason=type(exc).__name__)
    except errors.ForbiddenError as exc:
        reason = _not_ours(exc)
        if reason is None:
            raise
        return Outcome(ChatStatus.FAILED, reason=reason)
    raise AssertionError(f"unknown chat reference {ref!r}")


class ChatJoiner:
    # The chats whose details this joiner keeps: the scraper's. The bot keeps those of the chats it reads.
    _DETAILED = "('joined_scraper')"

    def __init__(
        self,
        db_path: Path,
        client: Any,
        photos_dir: Path,
        *,
        history: PullHistory,
        pause: float = JOIN_PAUSE,
        interval: float = ROUND_INTERVAL,
        retry: tuple[str, str] = (REQUESTED_RETRY, FAILED_RETRY),
    ) -> None:
        self._db_path = db_path
        self._client = client
        self._photos_dir = photos_dir
        self._history = history
        self._pause = pause
        self._interval = interval
        self._retry = retry  # when requested and failed chats are due again, as SQLite datetime modifiers

    async def run_forever(self) -> None:
        while True:
            try:
                await self.run_once()
                delay = self._interval
            except errors.FloodWaitError as exc:
                log.warning("Telegram asks to wait %ss before joining more chats", exc.seconds)
                delay = max(float(exc.seconds), self._interval)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Joining chats failed; trying again next round")
                delay = self._interval
            await asyncio.sleep(delay)

    async def run_once(self) -> int:
        """Try every due chat once, then look up stale details; return how many chats were tried.

        An RPC error no step expects leaves its chat as it was, and the round goes on. The
        first such error is raised at the end, so the caller still hears about it.
        """
        unexpected: list[errors.RPCError] = []
        due = await asyncio.to_thread(self._due)
        for n, chat in enumerate(due):
            if n:
                await self._wait()
            try:
                await self._try(chat)
            except errors.FloodWaitError:
                raise
            except errors.RPCError as exc:
                log.warning("Joining %s raised %s; it stays %s", chat.ref, exc, chat.status.value)
                unexpected.append(exc)
        checks = await asyncio.to_thread(self._probation_due)
        for n, (chat_id, left) in enumerate(checks):
            if n or due:
                await self._wait()
            try:
                await self._verify(chat_id, left)
            except errors.FloodWaitError:
                raise
            except errors.RPCError as exc:
                log.warning("Checking that we are still in chat %s raised %s", chat_id, exc)
                unexpected.append(exc)
        stale = await asyncio.to_thread(self._stale)
        for n, (row_id, chat_id) in enumerate(stale):
            if n or due or checks:
                await self._wait()
            try:
                await self._fill_details(row_id, chat_id)
            except errors.FloodWaitError:
                raise
            except errors.RPCError as exc:
                log.warning("Looking up chat %s raised %s", chat_id, exc)
                unexpected.append(exc)
        if unexpected:
            raise unexpected[0]
        return len(due) + len(checks) + len(stale)

    async def _wait(self) -> None:
        await asyncio.sleep(self._pause * random.uniform(1 - PAUSE_SPREAD, 1 + PAUSE_SPREAD))

    async def _try(self, chat: Due) -> None:
        if isinstance(chat.ref, ChatList):
            await self._expand(chat.id, chat.ref, chat.status)
            return
        outcome = await join(self._client, chat.ref)
        await asyncio.to_thread(self._save, chat.id, outcome, chat.status)
        if outcome.status is ChatStatus.JOINED_SCRAPER and outcome.chat_id is not None:
            log.info("Joined %s (%s) as chat %s", chat.ref, outcome.title or "?", outcome.chat_id)
            await self._history(outcome.chat_id)
        elif outcome.status is ChatStatus.REQUESTED:
            log.info("Asked to join %s; waiting for an admin", chat.ref)
        elif outcome.needs_bot:
            log.info("Not joining %s: %s", chat.ref, outcome.reason)
        else:
            log.warning("Cannot join %s: %s", chat.ref, outcome.reason)

    async def _verify(self, chat_id: int, left: int) -> None:
        """One probation check: still a member, or out. `left` counts the checks due, this one included."""
        try:
            member = await is_member(self._client, chat_id)
        except ValueError:
            log.warning("Cannot check that we are still in chat %s: the client does not know it", chat_id)
            return
        if member:
            await asyncio.to_thread(self._probation_passed, chat_id, left - 1)
            return
        group = await self._is_group(chat_id)
        await asyncio.to_thread(self._dropped, chat_id, group)
        log.warning(
            "The scraper account is no longer in chat %s, probably removed by an anti-spam bot; %s",
            chat_id,
            "the bot is asked to come in" if group else "the chat is not read",
        )

    async def _is_group(self, chat_id: int) -> bool:
        """Whether the bot could come into this chat; a chat Telegram will not show counts as a group."""
        try:
            entity = await self._client.get_entity(chat_id)
        except (ValueError, errors.RPCError):
            return True
        return bool(getattr(entity, "megagroup", True))

    async def _fill_details(self, row_id: int, chat_id: int) -> None:
        """Look up a joined chat. A failed lookup keeps the chat joined, since the scraper reads it, and waits."""
        try:
            entity = await self._client.get_entity(chat_id)
        except (ValueError, *_GONE, errors.ForbiddenError) as exc:
            if isinstance(exc, errors.ForbiddenError):
                if _not_ours(exc) is None:
                    raise
                why = exc.message
            else:
                why = type(exc).__name__
            log.warning("Cannot look up chat %s: %s", chat_id, why)
            await asyncio.to_thread(self._save_details, row_id, None)
            return
        details = Details(getattr(entity, "title", None), _username(entity), await self._photo(entity))
        await asyncio.to_thread(self._save_details, row_id, details)
        log.info("Chat %s is %s (@%s)", chat_id, details.title or "?", details.username or "-")

    async def _photo(self, entity: Any) -> str | None:
        return await download_chat_photo(self._client, entity, self._photos_dir)

    async def _expand(self, row_id: int, ref: ChatList, status: ChatStatus) -> None:
        """Read a folder once, join its channels, and write them in one transaction."""
        try:
            result = await self._client(functions.chatlists.CheckChatlistInviteRequest(ref.slug))
        except errors.RPCError as exc:
            if not _unusable_slug(exc):
                raise
            outcome = Outcome(ChatStatus.FAILED, reason=_reason(exc))
            await asyncio.to_thread(self._save, row_id, outcome, status)
            log.warning("Cannot read folder %s: %s", ref, outcome.reason)
            return
        title = await self._folder_title(result)
        found = [chat for chat in result.chats if isinstance(chat, types.Channel)]
        channels = found[:MAX_LIST_CHATS]
        if len(found) > MAX_LIST_CHATS:
            log.warning(
                "Folder %s has more than %s channels; reading only the first %s", ref, MAX_LIST_CHATS, MAX_LIST_CHATS
            )
        if not channels:
            outcome = Outcome(ChatStatus.FAILED, title=title, reason="the folder contains no channels")
            await asyncio.to_thread(self._save, row_id, outcome, status)
            log.warning("Cannot expand %s: %s", ref, outcome.reason)
            return
        children: list[Child] = []
        for n, channel in enumerate(channels):
            if n:
                await self._wait()
            children.append(_child(channel, await self._join_channel(channel)))
        joined = await asyncio.to_thread(self._save_expansion, row_id, title, children)
        for chat_id in joined:
            log.info("Joined chat %s from folder %s", chat_id, ref)
            await self._history(chat_id)

    async def _folder_title(
        self, result: types.chatlists.ChatlistInvite | types.chatlists.ChatlistInviteAlready
    ) -> str | None:
        """A new folder carries its title; one the account has already added keeps it in the account's folders."""
        if isinstance(result, types.chatlists.ChatlistInvite):
            return result.title.text
        try:
            filters = await self._client(functions.messages.GetDialogFiltersRequest())
        except errors.RPCError as exc:
            log.warning("Cannot read the account's folders: %s", type(exc).__name__)
            return None
        for item in filters.filters:
            if isinstance(item, (types.DialogFilter, types.DialogFilterChatlist)) and item.id == result.filter_id:
                return item.title.text
        return None

    async def _join_channel(self, channel: types.Channel) -> Outcome:
        """Join one channel extracted from a folder. FloodWait and unknown errors propagate."""
        if await _bot_instead(self._client, channel):
            return _for_bot(channel, "joining needs an admin's approval; the bot is asked to come in instead")
        try:
            await self._client(functions.channels.JoinChannelRequest(channel))  # pyright: ignore[reportArgumentType]  # Telethon converts the entity
        except errors.UserAlreadyParticipantError:
            return _joined(channel)
        except errors.InviteRequestSentError:
            return Outcome(ChatStatus.REQUESTED, utils.get_peer_id(channel), channel.title)
        except _GONE as exc:
            return Outcome(ChatStatus.FAILED, utils.get_peer_id(channel), channel.title, type(exc).__name__)
        except errors.ForbiddenError as exc:
            reason = _not_ours(exc)
            if reason is None:
                raise
            return Outcome(ChatStatus.FAILED, utils.get_peer_id(channel), channel.title, reason)
        return _joined(channel)

    def _due(self) -> list[Due]:
        conn = connect(self._db_path)
        try:
            rows = conn.execute(
                "SELECT c.id, c.kind, c.value, c.status FROM chats c "
                "WHERE (EXISTS (SELECT 1 FROM subscription_chats sc JOIN subscriptions s ON s.id = sc.subscription_id "
                "               WHERE sc.chat = c.id AND s.active = 1) "
                "       OR EXISTS (SELECT 1 FROM preview_chats pc JOIN previews p ON p.id = pc.preview_id "
                "                  WHERE pc.chat = c.id AND p.status = 'waiting')) "
                "AND c.needs_bot = 0 "
                "AND (c.status = 'pending' "
                "     OR (c.status = 'requested' AND c.updated_at <= datetime('now', ?)) "
                "     OR (c.status = 'failed' AND c.updated_at <= datetime('now', ?))) "
                "ORDER BY c.status = 'pending' DESC, c.id",
                self._retry,
            ).fetchall()
            return [Due(row["id"], ref_from_row(row["kind"], row["value"]), ChatStatus(row["status"])) for row in rows]
        finally:
            conn.close()

    def _stale(self) -> list[tuple[int, int]]:
        """Joined chats of active subscriptions due a details lookup, never looked up first, as (row ID, chat ID).

        The bot fills in the chats it reads itself; the scraper account is not in them.
        """
        conn = connect(self._db_path)
        try:
            rows = conn.execute(
                "SELECT c.id, c.chat_id FROM chats c "
                "WHERE EXISTS (SELECT 1 FROM subscription_chats sc JOIN subscriptions s ON s.id = sc.subscription_id "
                "              WHERE sc.chat = c.id AND s.active = 1) "
                f"AND c.status IN {self._DETAILED} AND c.chat_id IS NOT NULL "
                "AND (c.details_at IS NULL OR c.details_at <= datetime('now', ?)) "
                "ORDER BY c.details_at IS NOT NULL, c.details_at, c.id",
                (DETAILS_REFRESH,),
            ).fetchall()
            return [(row["id"], row["chat_id"]) for row in rows]
        finally:
            conn.close()

    def _save_details(self, row_id: int, details: Details | None) -> None:
        """Write what the lookup found; None, a failed lookup, only marks the attempt."""
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                if details is None:
                    conn.execute("UPDATE chats SET details_at = datetime('now') WHERE id = ?", (row_id,))
                else:
                    conn.execute(
                        "UPDATE chats SET title = COALESCE(?, title), username = ?, photo = ?, "
                        "details_at = datetime('now') WHERE id = ?",
                        (details.title, details.username, details.photo, row_id),
                    )
        finally:
            conn.close()

    def _save(self, row_id: int, outcome: Outcome, was: ChatStatus) -> None:
        """Write a join's outcome, unless the row changed while the joiner tried it: the bot may have come in."""
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                # joined_at marks where history ends and news begins, see notifier.py; it is set for the
                # stage mirror's joined_bot too. Only the scraper account is on probation.
                joined = outcome.status.read
                probation = outcome.status is ChatStatus.JOINED_SCRAPER
                conn.execute(
                    "UPDATE chats SET status = ?, chat_id = COALESCE(?, chat_id), title = COALESCE(?, title), "
                    "needs_bot = needs_bot OR ?, "
                    "joined_at = CASE WHEN ? THEN datetime('now') ELSE joined_at END, "
                    "probation = CASE WHEN ? THEN ? ELSE probation END, "
                    "updated_at = datetime('now') WHERE id = ? AND status = ?",
                    (
                        outcome.status.value,
                        outcome.chat_id,
                        outcome.title,
                        outcome.needs_bot,
                        joined,
                        probation,
                        len(PROBATION),
                        row_id,
                        was.value,
                    ),
                )
        finally:
            conn.close()

    def _probation_due(self) -> list[tuple[int, int]]:
        """Joined chats whose next membership check has come, as (chat ID, checks due including that one)."""
        conn = connect(self._db_path)
        try:
            rows = conn.execute(
                "SELECT chat_id, MAX(probation) AS probation, "
                "MIN(CAST(strftime('%s', 'now') AS INTEGER) - CAST(strftime('%s', joined_at) AS INTEGER)) AS age "
                "FROM chats WHERE status = 'joined_scraper' AND probation > 0 AND chat_id IS NOT NULL "
                "AND joined_at IS NOT NULL GROUP BY chat_id ORDER BY MIN(joined_at)"
            ).fetchall()
            return [
                (row["chat_id"], row["probation"])
                for row in rows
                if row["age"] >= PROBATION[len(PROBATION) - row["probation"]]
            ]
        finally:
            conn.close()

    def _probation_passed(self, chat_id: int, left: int) -> None:
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                conn.execute(
                    "UPDATE chats SET probation = ? WHERE chat_id = ? AND status = 'joined_scraper'", (left, chat_id)
                )
        finally:
            conn.close()

    def _dropped(self, chat_id: int, group: bool) -> None:
        """The account is out of the chat: its rows fail, and for a group the bot is asked instead."""
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                conn.execute(
                    "UPDATE chats SET status = 'failed', needs_bot = ?, probation = 0, updated_at = datetime('now') "
                    "WHERE chat_id = ? AND status = 'joined_scraper'",
                    (group, chat_id),
                )
        finally:
            conn.close()

    def _save_expansion(self, parent_id: int, title: str | None, children: list[Child]) -> list[int]:
        """Write the folder row and its children in one transaction; return joined chat IDs."""
        conn = connect(self._db_path)
        joined: list[int] = []
        try:
            with transaction(conn):
                conn.execute(
                    "UPDATE chats SET status = ?, title = COALESCE(?, title), updated_at = datetime('now') "
                    "WHERE id = ?",
                    (ChatStatus.EXPANDED.value, title, parent_id),
                )
                for child in children:
                    conn.execute(
                        "INSERT OR IGNORE INTO chats (kind, value, chat_id, title, parent_id, status) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            child.kind,
                            child.value,
                            child.outcome.chat_id,
                            child.outcome.title,
                            parent_id,
                            child.outcome.status.value,
                        ),
                    )
                    joined_now = child.outcome.status.read
                    probation = child.outcome.status is ChatStatus.JOINED_SCRAPER
                    conn.execute(
                        "UPDATE chats SET title = ?, parent_id = COALESCE(parent_id, ?), chat_id = ?, status = ?, "
                        "needs_bot = needs_bot OR ?, "
                        "joined_at = CASE WHEN ? THEN datetime('now') ELSE joined_at END, "
                        "probation = CASE WHEN ? THEN ? ELSE probation END, "
                        "updated_at = datetime('now') WHERE kind = ? AND value = ? AND status != 'joined_bot'",
                        (
                            child.outcome.title,
                            parent_id,
                            child.outcome.chat_id,
                            child.outcome.status.value,
                            child.outcome.needs_bot,
                            joined_now,
                            probation,
                            len(PROBATION),
                            child.kind,
                            child.value,
                        ),
                    )
                    child_id = conn.execute(
                        "SELECT id FROM chats WHERE kind = ? AND value = ?", (child.kind, child.value)
                    ).fetchone()["id"]
                    # Every subscription that named the folder also names the extracted chat.
                    conn.execute(
                        "INSERT OR IGNORE INTO subscription_chats (subscription_id, chat) "
                        "SELECT sc.subscription_id, ? FROM subscription_chats sc WHERE sc.chat = ?",
                        (child_id, parent_id),
                    )
                    if child.outcome.status is ChatStatus.JOINED_SCRAPER and child.outcome.chat_id is not None:
                        joined.append(child.outcome.chat_id)
        finally:
            conn.close()
        return joined


async def download_chat_photo(client: TelegramClient, entity: Any, photos_dir: Path) -> str | None:
    """Download a chat's small photo once per photo; its file name, or None without one.

    The joiner calls it with the scraper's client, the bot with its own for the chats it reads.
    """
    photo = getattr(entity, "photo", None)
    if not isinstance(photo, types.ChatPhoto):
        return None
    name = f"{photo.photo_id}.jpg"
    path = photos_dir / name
    if path.exists():
        return name
    photos_dir.mkdir(parents=True, exist_ok=True)
    part = photos_dir / f"{name}.part"
    try:
        saved = await client.download_profile_photo(entity, file=str(part), download_big=False)
    except errors.FloodWaitError:
        raise
    except errors.RPCError as exc:
        log.warning("Cannot download the photo of chat %s: %s", utils.get_peer_id(entity), type(exc).__name__)
        return None
    if not saved:
        return None
    Path(saved).replace(path)
    return name


class JoinerService:
    """`ChatJoiner` as a service: rounds run in a task from start() until stop()."""

    def __init__(self, joiner: ChatJoiner) -> None:
        self._joiner = joiner
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._joiner.run_forever(), name="joiner")

    async def run_forever(self, stop: asyncio.Event) -> None:
        assert self._task is not None, "start() runs first"
        stopping = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait((stopping, self._task), return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopping.cancel()
        if not stop.is_set():
            self._task.result()  # rounds catch errors, so only something fatal ends the task
            raise RuntimeError("Joiner stopped")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
