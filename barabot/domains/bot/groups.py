"""The bot in group chats: it asks to be added where barabot cannot read, and decides what being added means.

A t.me/c/... link is a chat ID. Telegram lets nobody into a chat by ID, so
the joiner fails such a chat unless the scraper account is in it already.
A member can still add the bot. Whether bots are welcome in a chat is up
to its admins, so the bot asks the subscriber, who knows the chat and its
rules, and joins nothing on its own.

`GroupAsker` finds, every round, the active subscriptions with a failed
chat that it has not asked about, one named by ID or one the joiner left to
the bot (needs_bot, see barabot/domains/scraper/route.py), and sends each owner one
message for all such chats, each with the owner's subscriptions naming it.
A subscription saved later with a chat the owner was already asked about
joins that request quietly: the chat's line in it stays as it was, and the
"I'm in" message once the bot is added lists every subscription. Its button opens
t.me/<bot>?startgroup: Telegram lists the groups where the user may add
members and adds the bot to the one they pick. Members see only Telegram's
"X added the bot" line. The button stays until the bot is in every chat
the message names. `bot_asks` keeps what was asked, a row per subscription
and chat with the message, so a restart does not ask again. An owner the
bot cannot write to is recorded as asked too, without a message.

`GroupMembership` is the bot coming into and leaving groups:

    added       Telegram's participant update, or a /start a member sends in
                the group, whichever comes first. After Telegram confirms the bot is
                in, the chat's rows that active subscriptions name become
                joined_bot, with bot_added_by set, and each owner hears that
                the bot reads the chat now; their requests lose the button.
                A chat no subscription names, or one the scraper account
                reads already, is left, and whoever added the bot is told why.
    removed     the participant update. The rows go back to failed, and each
                owner gets the button again.

Reading the messages of a joined_bot chat is the scraper domain's work, see
barabot/domains/scraper/bot_scraper.py: `BotScraper` sits next to the
scraper account's reader and hands everything to the same classes. It
shares the lock that membership changes hold here.

The bot reads a group only with privacy mode off, which applies when it
joins, so barabot refuses to start until BotFather has it off and allows
groups, see `require_group_reading`.

All of this runs only next to the real scraper. On stage the mirror copies
what prod's bot reads, like any read chat, and the debug bot joins nothing.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from telethon import errors, events, functions, types, utils

from barabot.core import events as recorded
from barabot.core.chats import READ_SQL, ref_from_row
from barabot.core.db import connect, transaction
from barabot.domains.bot import language, reach
from barabot.domains.bot.addsub import Link, Screen
from barabot.domains.bot.auth import Verifier, verify_token
from barabot.domains.bot.client import UNREACHABLE, TelethonSender
from barabot.domains.bot.removesub import MAX_LABEL
from barabot.domains.bot.texts import Texts, texts
from barabot.domains.scraper.bot_scraper import START, save_details

log = logging.getLogger(__name__)

INTERVAL_SECONDS = 30.0
_CHANNEL_BASE = -1_000_000_000_000  # marked ID = _CHANNEL_BASE - channel ID
# Subscriptions still running that name a chats row `c`.
_ACTIVE = (
    "EXISTS (SELECT 1 FROM subscription_chats sc JOIN subscriptions s ON s.id = sc.subscription_id "
    "WHERE sc.chat = c.id AND s.active = 1)"
)


def channel_of(chat_id: int) -> int | None:
    """The channel ID in a marked one, as t.me/c links carry it; None for any other chat."""
    channel = _CHANNEL_BASE - chat_id
    return channel if channel > 0 else None


def chat_link(chat_id: int) -> str:
    """The chat as the user sent it, without the message number, which is not kept."""
    channel = channel_of(chat_id)
    return f"t.me/c/{channel}" if channel is not None else str(chat_id)


def add_url(bot_link: str) -> str:
    """The link that adds the bot to a group the user picks.

    It carries no parameter: the bot learns the chat from Telegram once it is in, and without
    a parameter the user's app posts no "/start@bot ..." in the group.
    """
    return f"{bot_link}?startgroup"


def handle(bot_link: str) -> str:
    """@username of the bot, from https://t.me/<username>."""
    return "@" + bot_link.rstrip("/").rpartition("/")[2]


@dataclass(frozen=True)
class Sub:
    """A subscription as a message names it: its number and what it looks for."""

    id: int
    query: str


def listed(subs: Sequence[Sub], t: Texts) -> str:
    """The subscriptions as a list, one per line, with the query cut as on a /removesub button."""
    return "\n".join(
        t.sub_line.format(
            id=sub.id, query=sub.query if len(sub.query) <= MAX_LABEL else sub.query[: MAX_LABEL - 1].rstrip() + "…"
        )
        for sub in subs
    )


@dataclass(frozen=True)
class Asked:
    """A chat in a request, with the owner's subscriptions naming it."""

    chat: int  # chats.id
    chat_id: int  # the marked Telegram ID the subscriptions name
    subs: tuple[Sub, ...]
    message_id: int | None = None  # the earlier request that covers the chat already; None for a new one
    label: str = ""  # how the request names the chat, as the user wrote it; empty means the t.me/c link


@dataclass(frozen=True)
class Ask:
    """What to ask one owner: chats for a new message, and subscriptions to add to earlier requests quietly."""

    user_id: int
    new: tuple[Asked, ...]
    known: tuple[Asked, ...]


@dataclass(frozen=True)
class Owner:
    """Someone whose active subscriptions name a chat the bot came into or left."""

    user_id: int
    subs: tuple[Sub, ...]
    requests: tuple[int, ...]  # the bot's requests about the chat that still may have a button


@dataclass(frozen=True)
class Claim:
    # added: the bot reads the chat now; reading: it did already; scraped: the scraper account
    # reads it, so the bot is not needed; unnamed: no active subscription names it
    result: Literal["added", "reading", "scraped", "unnamed"]
    owners: tuple[Owner, ...] = ()
    rows: tuple[int, ...] = ()  # chats.id of the rows the bot reads now


class GroupAsker:
    def __init__(
        self,
        db_path: Path,
        screen: Screen,
        bot_link: Callable[[], Awaitable[str]],
        *,
        lock: asyncio.Lock,
        interval_seconds: float = INTERVAL_SECONDS,
    ) -> None:
        """`lock` is the reader's: a request and the bot coming into or leaving its chat never interleave."""
        self._db_path = db_path
        self._screen = screen
        self._bot_link = bot_link
        self._lock = lock
        self._interval = interval_seconds

    async def start(self) -> None:
        pass

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._interval)
            except TimeoutError:
                try:
                    await self.ask_once()
                except Exception:
                    log.exception("Could not ask to add the bot to a chat")

    async def stop(self) -> None:
        pass

    async def ask_once(self) -> int:
        """Ask every owner about every chat they were not asked about; return how many messages that took."""
        due = await asyncio.to_thread(self._due)
        sent = 0
        for planned in due:
            async with self._lock:
                # The bot may have come into a chat since the list was read.
                ask = next(iter(await asyncio.to_thread(self._due, planned.user_id)), None)
                if ask is None:
                    continue
                message_id = None
                if ask.new:
                    message_id = await send_request(
                        self._db_path, self._screen, await self._bot_link(), ask.user_id, ask.new
                    )
                    sent += 1
                await asyncio.to_thread(self._record, ask, message_id)
            if message_id is not None:
                log.info("Asked user %s to add the bot to %d chat(s)", ask.user_id, len(ask.new))
        return sent

    def _due(self, user_id: int | None = None) -> list[Ask]:
        """What to ask, everyone or one user. Only a supergroup or a channel can take the bot this way.

        A chat counts as asked about when a request of the owner's names it for a subscription still running.
        """
        only = "" if user_id is None else "AND s.user_id = ? "
        conn = connect(self._db_path)
        try:
            rows = conn.execute(
                "SELECT s.id, s.query, s.user_id, c.id AS chat, c.kind, c.value, c.chat_id, e.message_id AS earlier, "
                "e.subscription_id IS NOT NULL AS asked FROM subscriptions s "
                "JOIN subscription_chats sc ON sc.subscription_id = s.id JOIN chats c ON c.id = sc.chat "
                "LEFT JOIN bot_asks e ON e.rowid = ("
                "  SELECT a.rowid FROM bot_asks a JOIN subscriptions o ON o.id = a.subscription_id "
                "  WHERE a.chat = c.id AND o.user_id = s.user_id AND o.active = 1 ORDER BY a.at DESC LIMIT 1) "
                "WHERE s.active = 1 AND (c.kind = 'id' OR c.needs_bot = 1) AND c.status = 'failed' AND c.chat_id < ? "
                f"AND NOT EXISTS (SELECT 1 FROM chats r WHERE r.chat_id = c.chat_id AND r.status IN {READ_SQL}) "
                "AND NOT EXISTS (SELECT 1 FROM bot_asks a WHERE a.subscription_id = s.id AND a.chat = c.id) "
                f"{only}ORDER BY s.id, c.id",
                (_CHANNEL_BASE, *(() if user_id is None else (user_id,))),
            ).fetchall()
        finally:
            conn.close()
        owners: dict[int, dict[int, Asked]] = {}
        for row in rows:
            by_chat = owners.setdefault(row["user_id"], {})
            earlier = row["earlier"] if row["asked"] else None
            label = "" if row["kind"] == "id" else str(ref_from_row(row["kind"], row["value"]))
            current = by_chat.get(row["chat"]) or Asked(row["chat"], row["chat_id"], (), earlier, label)
            by_chat[row["chat"]] = Asked(
                current.chat, current.chat_id, (*current.subs, Sub(row["id"], row["query"])), earlier, label
            )
        asked = {(row["user_id"], row["chat"]) for row in rows if row["asked"]}
        return [
            Ask(
                user_id,
                new=tuple(a for a in by_chat.values() if (user_id, a.chat) not in asked),
                known=tuple(a for a in by_chat.values() if (user_id, a.chat) in asked),
            )
            for user_id, by_chat in owners.items()
        ]

    def _record(self, ask: Ask, message_id: int | None) -> None:
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                for asked in ask.new:
                    for sub in asked.subs:
                        conn.execute(
                            "INSERT OR IGNORE INTO bot_asks (subscription_id, chat, message_id) VALUES (?, ?, ?)",
                            (sub.id, asked.chat, message_id),
                        )
                        if message_id is not None:
                            recorded.insert(conn, ask.user_id, "bot", "group.asked", subscription_id=sub.id)
                for asked in ask.known:
                    for sub in asked.subs:
                        conn.execute(
                            "INSERT OR IGNORE INTO bot_asks (subscription_id, chat, message_id) VALUES (?, ?, ?)",
                            (sub.id, asked.chat, asked.message_id),
                        )
        finally:
            conn.close()


def named(asked: Asked) -> str:
    return asked.label or chat_link(asked.chat_id)


async def send_request(
    db_path: Path, screen: Screen, bot_link: str, user_id: int, chats: Sequence[Asked]
) -> int | None:
    """Ask the owner to add the bot to these chats, in one message.

    The message ID, or None when the bot cannot write to the owner, who is then marked unreachable.
    """
    t = await _texts(db_path, user_id)
    bot = handle(bot_link)
    if len(chats) == 1:
        text = t.bot_request.format(link=named(chats[0]), subs=listed(chats[0].subs, t), bot=bot)
    else:
        blocks = "\n\n".join(f"{named(asked)}\n{listed(asked.subs, t)}" for asked in chats)
        text = t.bot_request_many.format(chats=blocks, bot=bot)
    return await _send(db_path, screen, bot_link, user_id, text, t)


async def send_removed(
    db_path: Path, screen: Screen, bot_link: str, user_id: int, title: str, subs: Sequence[Sub]
) -> int | None:
    """Tell the owner the bot was removed from a chat, with the button to add it back."""
    t = await _texts(db_path, user_id)
    text = t.bot_removed.format(title=title, subs=listed(subs, t), bot=handle(bot_link))
    return await _send(db_path, screen, bot_link, user_id, text, t)


async def _texts(db_path: Path, user_id: int) -> Texts:
    return texts(await asyncio.to_thread(language.get, db_path, user_id))


async def _send(db_path: Path, screen: Screen, bot_link: str, user_id: int, text: str, t: Texts) -> int | None:
    try:
        return await screen.send(user_id, text, [[Link(t.bot_button, add_url(bot_link))]])
    except (*UNREACHABLE, ValueError) as exc:  # ValueError: Telethon knows no such user
        reason = type(exc).__name__
        log.warning("Cannot ask user %s to add the bot: %s", user_id, reason)
        await asyncio.to_thread(reach.mark_unreachable, db_path, user_id, reason)
        return None


def require_group_reading(token: str, verifier: Verifier = verify_token) -> None:
    """Refuse to run a bot that BotFather keeps out of groups, or deaf in them.

    `__main__` calls it before the database migrates, so a refusal leaves everything as it was.
    """
    me = verifier(token)
    if not me.can_join_groups or not me.can_read_all_group_messages:
        raise RuntimeError(
            f"@{me.username} cannot read groups. In @BotFather turn privacy mode off "
            "(/setprivacy, Disable) and allow groups (/setjoingroups, Enable), then start barabot again"
        )


class GroupMembership:
    def __init__(
        self, db_path: Path, bot: TelethonSender, screen: Screen, chat_photos: Path, *, lock: asyncio.Lock
    ) -> None:
        self._db_path = db_path
        self._bot = bot
        self._client = bot.client
        self._screen = screen
        self._chat_photos = chat_photos
        self._me: Any = None
        # One join, leave or request at a time: Telegram reports an add twice. GroupAsker and BotScraper share it.
        self._lock = lock

    async def start(self) -> None:
        # Before BotService connects the client, so updates caught up on connect find the handlers.
        self._client.add_event_handler(self._on_participant, events.Raw(types.UpdateChannelParticipant))
        self._client.add_event_handler(self._on_start, events.NewMessage(func=lambda e: not e.is_private))

    async def run_forever(self, stop: asyncio.Event) -> None:
        await stop.wait()  # the handlers do the work; require_group_reading checked the bot before anything ran

    async def stop(self) -> None:
        pass

    # Telegram's side.

    async def _on_participant(self, update: types.UpdateChannelParticipant) -> None:
        try:
            if update.user_id != (await self._whoami()).id:
                return
            chat_id = utils.get_peer_id(types.PeerChannel(update.channel_id))
            was, now = _member(update.prev_participant), _member(update.new_participant)
            if now and not was:
                await self.added(chat_id, update.actor_id)
            elif was and not now:
                await self.removed(chat_id)
        except Exception:
            log.exception("Could not handle the bot's membership in channel %s", update.channel_id)

    async def _on_start(self, event: events.NewMessage.Event) -> None:
        """/start in a group: a member telling the bot it is there, if Telegram's update about the add went missing."""
        try:
            start = START.match(event.raw_text or "")
            if start is None:
                return
            named, chat_id, sender_id = start.group(1), event.chat_id, event.sender_id
            to_us = named is None or named.lower() == await self._username()
            if to_us and chat_id is not None and sender_id is not None:
                await self.added(chat_id, sender_id)
        except Exception:
            log.exception("Could not handle /start in chat %s", event.chat_id)

    # What being added or removed means; public for tests.

    async def added(self, chat_id: int, adder: int) -> None:
        async with self._lock:
            if channel_of(chat_id) is None:
                # A basic group: t.me/c links never lead to one, and it reports the bot's removal differently.
                log.info("Added to basic group %s; leaving", chat_id)
                await self._leave(chat_id, None)
                await self._tell(adder, lambda t: t.bot_unnamed.format(title=chat_link(chat_id)))
                return
            if not await self._in_chat(chat_id):
                return  # a late report: the bot was removed, or left, since
            claim = await asyncio.to_thread(self._claim, chat_id, adder)
            if claim.result == "reading":
                return  # the second report of the same add, or a /start in a chat the bot reads
            entity = await self._entity(chat_id)
            title = getattr(entity, "title", None) or chat_link(chat_id)
            if claim.result != "added":
                log.info("Added to chat %s (%s), which it need not read (%s); leaving", chat_id, title, claim.result)
                await self._leave(chat_id, entity)
                text = (lambda t: t.bot_unnamed) if claim.result == "unnamed" else (lambda t: t.bot_not_needed)
                await self._tell(adder, lambda t: text(t).format(title=title))
                return
            log.info("Added to chat %s (%s) by %s; reading it", chat_id, title, adder)
            await save_details(self._client, self._db_path, self._chat_photos, chat_id)
            for owner in claim.owners:
                await self._tell(
                    owner.user_id, lambda t, owner=owner: t.bot_added.format(title=title, subs=listed(owner.subs, t))
                )
                for message_id in owner.requests:
                    await self._screen.clear_keyboard(owner.user_id, message_id)

    async def removed(self, chat_id: int) -> None:
        async with self._lock:
            title, owners = await asyncio.to_thread(self._release, chat_id)
            if not owners:
                return
            log.info("Removed from chat %s (%s); it is not read any more", chat_id, title or "?")
            bot_link = await self._bot.link()
            for owner in owners:
                message_id = await send_removed(
                    self._db_path, self._screen, bot_link, owner.user_id, title or chat_link(chat_id), owner.subs
                )
                if message_id is not None:
                    await asyncio.to_thread(self._asked_again, chat_id, owner, message_id)

    # Helpers that talk to Telegram.

    async def _whoami(self) -> Any:
        if self._me is None:
            self._me = await self._client.get_me()
        return self._me

    async def _username(self) -> str:
        return ((await self._whoami()).username or "").lower()

    async def _in_chat(self, chat_id: int) -> bool:
        """Whether the bot is in the chat now, as Telegram says, not as the update that got here first says."""
        try:
            channel = utils.get_input_channel(await self._client.get_input_entity(chat_id))
            if channel is None:
                return False
            result = await self._client(functions.channels.GetParticipantRequest(channel, types.InputPeerSelf()))
        except (
            ValueError,
            TypeError,
            errors.UserNotParticipantError,
            errors.ChannelPrivateError,
            errors.ChannelInvalidError,
        ):
            return False
        return _member(getattr(result, "participant", None))

    async def _entity(self, chat_id: int) -> Any:
        try:
            return await self._client.get_entity(chat_id)
        except (ValueError, errors.RPCError) as exc:
            log.warning("Cannot look up chat %s for the bot: %s", chat_id, type(exc).__name__)
            return None

    async def _leave(self, chat_id: int, entity: Any) -> None:
        try:
            await self._client.kick_participant(entity if entity is not None else chat_id, "me")
        except (ValueError, errors.RPCError) as exc:
            log.warning("Cannot leave chat %s: %s", chat_id, type(exc).__name__)

    async def _tell(self, user_id: int, text: Callable[[Texts], str]) -> None:
        t = texts(await asyncio.to_thread(language.get, self._db_path, user_id))
        try:
            await self._screen.send(user_id, text(t))
        except (*UNREACHABLE, ValueError) as exc:
            log.warning("Cannot tell user %s about a group: %s", user_id, type(exc).__name__)

    # Blocking halves; they run in a worker thread.

    def _claim(self, chat_id: int, adder: int) -> Claim:
        """Turn the chat's unread rows that active subscriptions name into rows the bot reads."""
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                if conn.execute(
                    "SELECT 1 FROM chats WHERE chat_id = ? AND status = 'joined_scraper'", (chat_id,)
                ).fetchone():
                    return Claim("scraped")  # under another link; its other rows catch up when the joiner retries
                rows = tuple(
                    row["id"]
                    for row in conn.execute(
                        f"SELECT c.id FROM chats c WHERE c.chat_id = ? AND c.status NOT IN {READ_SQL} AND {_ACTIVE}",
                        (chat_id,),
                    )
                )
                if not rows:
                    found = conn.execute(
                        "SELECT max(status = 'joined_bot') AS bot, "
                        f"max(status = 'joined_scraper' AND {_ACTIVE}) AS scraped "
                        "FROM chats c WHERE c.chat_id = ?",
                        (chat_id,),
                    ).fetchone()
                    return Claim("reading" if found["bot"] else "scraped" if found["scraped"] else "unnamed")
                marks = ",".join("?" * len(rows))
                conn.execute(
                    "UPDATE chats SET status = 'joined_bot', bot_added_by = ?, updated_at = datetime('now') "
                    f"WHERE id IN ({marks})",
                    (adder, *rows),
                )
                owners = _owners(conn, rows)
                for owner in owners:
                    recorded.insert(conn, owner.user_id, "bot", "group.added", subscriptions=len(owner.subs))
                return Claim("added", owners, rows)
        finally:
            conn.close()

    def _release(self, chat_id: int) -> tuple[str | None, tuple[Owner, ...]]:
        """Mark the rows the bot read failed again; the chat's title and the owners to tell."""
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                found = conn.execute(
                    "SELECT id, title FROM chats WHERE chat_id = ? AND status = 'joined_bot'", (chat_id,)
                ).fetchall()
                if not found:
                    return None, ()
                rows = tuple(row["id"] for row in found)
                marks = ",".join("?" * len(rows))
                scraped = conn.execute(
                    "SELECT 1 FROM chats WHERE chat_id = ? AND status = 'joined_scraper'", (chat_id,)
                ).fetchone()
                if scraped:
                    # The scraper account reads the chat under another link, so nothing stops.
                    conn.execute(
                        "UPDATE chats SET status = 'joined_scraper', bot_added_by = NULL, updated_at = datetime('now') "
                        f"WHERE id IN ({marks})",
                        rows,
                    )
                    return None, ()
                conn.execute(
                    "UPDATE chats SET status = 'failed', bot_added_by = NULL, updated_at = datetime('now') "
                    f"WHERE id IN ({marks})",
                    rows,
                )
                owners = _owners(conn, rows)
                for owner in owners:
                    recorded.insert(conn, owner.user_id, "bot", "group.removed", subscriptions=len(owner.subs))
                return next((row["title"] for row in found if row["title"]), None), owners
        finally:
            conn.close()

    def _asked_again(self, chat_id: int, owner: Owner, message_id: int) -> None:
        """The removal message is the owner's request now: the bot does not ask again, and adding it clears it."""
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                marks = ",".join("?" * len(owner.subs))
                conn.execute(
                    "INSERT INTO bot_asks (subscription_id, chat, message_id) "
                    "SELECT sc.subscription_id, c.id, ? FROM subscription_chats sc JOIN chats c ON c.id = sc.chat "
                    f"WHERE c.chat_id = ? AND sc.subscription_id IN ({marks}) "
                    "ON CONFLICT (subscription_id, chat) DO UPDATE SET message_id = excluded.message_id",
                    (message_id, chat_id, *(sub.id for sub in owner.subs)),
                )
        finally:
            conn.close()


def _member(participant: object) -> bool:
    """Whether a participant record means being in the chat."""
    if isinstance(participant, types.ChannelParticipantBanned):
        return not participant.left and not participant.banned_rights.view_messages
    return isinstance(
        participant,
        (
            types.ChannelParticipant,
            types.ChannelParticipantSelf,
            types.ChannelParticipantAdmin,
            types.ChannelParticipantCreator,
        ),
    )


def _owners(conn: Any, rows: Sequence[int]) -> tuple[Owner, ...]:
    """The owners of active subscriptions naming these chats rows, with their requests about them."""
    marks = ",".join("?" * len(rows))
    subs: dict[int, dict[int, Sub]] = {}
    for row in conn.execute(
        "SELECT DISTINCT s.user_id, s.id, s.query FROM subscriptions s "
        "JOIN subscription_chats sc ON sc.subscription_id = s.id "
        f"WHERE s.active = 1 AND sc.chat IN ({marks}) ORDER BY s.id",
        rows,
    ):
        subs.setdefault(row["user_id"], {})[row["id"]] = Sub(row["id"], row["query"])
    requests: dict[int, list[int]] = {}
    # A request may name other chats too; its button stays while one of them is still not read.
    for row in conn.execute(
        "SELECT DISTINCT s.user_id, a.message_id FROM bot_asks a JOIN subscriptions s ON s.id = a.subscription_id "
        f"WHERE a.chat IN ({marks}) AND a.message_id IS NOT NULL AND NOT EXISTS ("
        "  SELECT 1 FROM bot_asks o JOIN subscriptions os ON os.id = o.subscription_id JOIN chats oc ON oc.id = o.chat "
        f"  WHERE o.message_id = a.message_id AND os.user_id = s.user_id AND os.active = 1 AND oc.status NOT IN {READ_SQL}"
        ") ORDER BY a.message_id",
        rows,
    ):
        requests.setdefault(row["user_id"], []).append(row["message_id"])
    return tuple(
        Owner(user_id, tuple(by_id.values()), tuple(requests.get(user_id, ()))) for user_id, by_id in subs.items()
    )
