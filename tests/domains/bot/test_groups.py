"""The bot in group chats: who is asked to add it, what being added or removed does, and what BotScraper reads."""

import asyncio
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from telethon import errors, functions
from telethon.tl import types

from barabot.core.chats import ChatStatus
from barabot.core.db import connect, migrate
from barabot.domains.bot import language, reach, subscriptions
from barabot.domains.bot.addsub import Link
from barabot.domains.bot.auth import BotIdentity
from barabot.domains.bot.groups import GroupAsker, GroupMembership, require_group_reading
from barabot.domains.bot.texts import EN, RU
from barabot.domains.scraper.bot_scraper import BotScraper
from barabot.domains.scraper.joiner import ChatJoiner, Outcome
from barabot.domains.scraper.service import joined_chat_ids
from tests.core.test_events import events_of
from tests.domains.bot.test_addsub import FLAT, USER, FakeScreen, run
from tests.domains.scraper.test_joiner import channel

BY_LINK = "https://t.me/c/999/5"
CHAT_ID = -1000000000999
BOT_ID = 5000
BOT_LINK = "https://t.me/barrrrabot"
ADD_URL = BOT_LINK + "?startgroup"
OTHER = 7  # another subscriber
STRANGER = 8  # a chat member with no subscriptions


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


def fail(db, value):
    """The joiner's verdict on a chat."""
    conn = connect(db)
    conn.execute("UPDATE chats SET status = 'failed' WHERE value = ?", (value,))
    conn.commit()
    conn.close()


def asks(db):
    conn = connect(db)
    try:
        return [tuple(row) for row in conn.execute("SELECT subscription_id, message_id FROM bot_asks ORDER BY 1")]
    finally:
        conn.close()


def chat_row(db, value=str(CHAT_ID)):
    conn = connect(db)
    try:
        row = conn.execute(
            "SELECT status, bot_added_by, title, details_at IS NOT NULL AS looked_up FROM chats WHERE value = ?",
            (value,),
        ).fetchone()
        return tuple(row)
    finally:
        conn.close()


def save(db, *chats, user_id=USER):
    return subscriptions.save(db, user_id=user_id, author=FLAT.author, query=FLAT.query, chats=list(chats)).id


def bullets(*subscription_ids, sign="#"):
    return "\n".join(f"• {sign}{subscription_id} {FLAT.query}" for subscription_id in subscription_ids)


async def bot_link():
    return BOT_LINK


def make_asker(db, screen=None, lock=None):
    return GroupAsker(db, screen or FakeScreen(), bot_link, lock=lock or asyncio.Lock())


def names(db, *users, prefix="group."):
    return [e["name"] for user in users or (USER,) for e in events_of(db, user) if e["name"].startswith(prefix)]


# --- the request ----------------------------------------------------------


def test_one_request_covers_every_subscription_of_the_owner_with_that_chat(db):
    first = save(db, BY_LINK, "@flats_prague")
    second = save(db, BY_LINK)
    theirs = save(db, BY_LINK, user_id=OTHER)
    fail(db, str(CHAT_ID))
    screen = FakeScreen()

    assert run(make_asker(db, screen).ask_once()) == 2  # one for each owner
    text, keyboard = screen.messages[1]
    assert text == EN.bot_request.format(link="t.me/c/999", subs=bullets(first, second), bot="@barrrrabot")
    assert keyboard == [[Link(EN.bot_button, ADD_URL)]]
    assert screen.messages[2][0] == EN.bot_request.format(link="t.me/c/999", subs=bullets(theirs), bot="@barrrrabot")
    assert asks(db) == [(first, 1), (second, 1), (theirs, 2)]
    asked = [(e["user_id"], e["subscription_id"]) for e in [*events_of(db), *events_of(db, OTHER)]]
    assert asked == [(USER, first), (USER, second), (OTHER, theirs)]
    # Another instance after a restart finds nothing left to ask.
    assert run(make_asker(db, screen).ask_once()) == 0
    # A subscription saved later with the same link joins the request already sent, without a message.
    later = save(db, BY_LINK)
    assert run(make_asker(db, screen).ask_once()) == 0
    assert len(screen.sent) == 2
    assert asks(db) == [(first, 1), (second, 1), (theirs, 2), (later, 1)]


def test_one_request_covers_every_private_chat_of_the_owner(db, tmp_path):
    first = save(db, BY_LINK)
    second = save(db, "https://t.me/c/888/1", BY_LINK)
    fail(db, str(CHAT_ID))
    fail(db, "-1000000000888")
    reader, screen, _, client = make_reader(db, tmp_path)

    assert run(make_asker(db, screen).ask_once()) == 1
    text, keyboard = screen.last()
    blocks = f"t.me/c/999\n{bullets(first, second)}\n\nt.me/c/888\n{bullets(second)}"  # as the subscriptions name them
    assert text == EN.bot_request_many.format(chats=blocks, bot="@barrrrabot")
    assert keyboard == [[Link(EN.bot_button, ADD_URL)]]
    request = screen.sent[-1]
    # In one chat of two: the request keeps its button for the other.
    run(reader._on_participant(ADDED))
    assert screen.messages[request][1] != []
    client.chats[-1000000000888] = channel(888, "Bikes", megagroup=True)
    run(reader._on_participant(membership(None, ADDED.new_participant, chat=888)))
    assert screen.messages[request][1] == []
    # A new chat later gets a message of its own.
    third = save(db, "https://t.me/c/777/1")
    fail(db, "-1000000000777")
    assert run(make_asker(db, screen).ask_once()) == 1
    assert screen.last()[0] == EN.bot_request.format(link="t.me/c/777", subs=bullets(third), bot="@barrrrabot")


def test_a_request_about_a_chat_only_inactive_subscriptions_named_is_sent_again(db):
    old = save(db, BY_LINK)
    fail(db, str(CHAT_ID))
    screen = FakeScreen()
    run(make_asker(db, screen).ask_once())
    subscriptions.deactivate(db, old, user_id=USER)

    new = save(db, BY_LINK)
    assert run(make_asker(db, screen).ask_once()) == 1
    assert screen.last()[0] == EN.bot_request.format(link="t.me/c/999", subs=bullets(new), bot="@barrrrabot")


def test_a_long_query_is_cut_in_the_list(db):
    long = "used road bike with a carbon frame, size 56, up to 500 euros, in Prague"
    sub = subscriptions.save(db, user_id=USER, author="a", query=long, chats=[BY_LINK]).id
    fail(db, str(CHAT_ID))
    screen = FakeScreen()

    run(make_asker(db, screen).ask_once())
    assert f"• #{sub} used road bike with a carbon frame, size 56, up…\n" in screen.last()[0]


def test_only_a_failed_chat_named_by_id_in_an_active_subscription_is_asked_about(db):
    save(db, BY_LINK)  # still pending
    save(db, "@nosuchchat")
    gone = save(db, "https://t.me/c/888/1")
    subscriptions.deactivate(db, gone, user_id=USER)
    fail(db, "nosuchchat")
    fail(db, "-1000000000888")
    screen = FakeScreen()

    assert run(make_asker(db, screen).ask_once()) == 0
    assert screen.sent == []


def test_the_request_is_in_the_owners_language(db):
    sub = save(db, BY_LINK)
    fail(db, str(CHAT_ID))
    language.choose(db, USER, "ru")
    screen = FakeScreen()

    run(make_asker(db, screen).ask_once())
    text, keyboard = screen.last()
    assert text == RU.bot_request.format(link="t.me/c/999", subs=bullets(sub, sign="№"), bot="@barrrrabot")
    assert keyboard == [[Link(RU.bot_button, ADD_URL)]]


class Blocked(FakeScreen):
    async def send(self, user_id, text, keyboard=None):
        raise errors.UserIsBlockedError(None)


def test_an_owner_the_bot_cannot_write_to_is_not_tried_again(db):
    sub = save(db, BY_LINK)
    fail(db, str(CHAT_ID))

    asker = make_asker(db, Blocked())
    assert run(asker.ask_once()) == 1
    assert asks(db) == [(sub, None)]
    assert reach.unreachable_reason(db, USER) == "UserIsBlockedError"
    assert run(asker.ask_once()) == 0


def test_the_asker_asks_every_interval_until_stopped(db):
    save(db, BY_LINK)
    fail(db, str(CHAT_ID))
    screen = FakeScreen()

    async def scenario():
        asker = GroupAsker(db, screen, bot_link, lock=asyncio.Lock(), interval_seconds=0.01)
        stop = asyncio.Event()
        await asker.start()
        task = asyncio.create_task(asker.run_forever(stop))
        while not screen.sent:
            await asyncio.sleep(0.01)
        stop.set()
        await task
        await asker.stop()

    asyncio.run(asyncio.wait_for(scenario(), 5))
    assert len(screen.sent) == 1


# --- the reader -----------------------------------------------------------


class FakeBotClient:
    """Telegram as the bot sees it."""

    def __init__(self, *, privacy=False, groups=True):
        self.me = types.User(
            id=BOT_ID, bot=True, bot_chat_history=not privacy, bot_nochats=not groups, username="BarrrraBot"
        )
        self.chats = {CHAT_ID: channel(999, "Flats", megagroup=True)}
        self.handlers = []
        self.left = []
        self.inside = True  # what Telegram says when asked whether the bot is in the chat

    async def get_me(self):
        return self.me

    async def get_entity(self, chat_id):
        if chat_id not in self.chats:
            raise ValueError(f"no chat {chat_id}")
        return self.chats[chat_id]

    async def get_input_entity(self, chat_id):
        return types.InputPeerChannel(-chat_id - 10**12, 1)

    async def __call__(self, request):
        assert isinstance(request, functions.channels.GetParticipantRequest)
        if not self.inside:
            raise errors.UserNotParticipantError(None)
        return SimpleNamespace(participant=types.ChannelParticipantSelf(user_id=BOT_ID, inviter_id=USER, date=None))

    async def kick_participant(self, entity, user):
        assert user == "me"
        self.left.append(entity)
        self.inside = False

    def add_event_handler(self, callback, event):
        self.handlers.append((callback, event))


class FakeIngest:
    def __init__(self):
        self.saved = []
        self.deleted = []

    async def save_message(self, msg):
        self.saved.append((msg.chat_id, msg.msg_id, msg.text))

    async def mark_deleted(self, event):
        self.deleted.append((event.chat_id, event.msg_ids))


class BotInGroups:
    """The bot's two group services on one client, called the way Telethon calls every matching handler."""

    def __init__(self, membership, scraper):
        self.membership = membership
        self.scraper = scraper
        self._lock = membership._lock

    async def start(self):
        await self.membership.start()
        await self.scraper.start()

    async def _on_participant(self, update):
        await self.membership._on_participant(update)

    async def _on_new(self, event):
        await self.membership._on_start(event)
        await self.scraper._on_new(event)

    async def _on_edit(self, event):
        await self.scraper._on_edit(event)

    async def _on_deleted(self, event):
        await self.scraper._on_deleted(event)

    async def _on_action(self, event):
        await self.scraper._on_action(event)


def make_reader(db, tmp_path, client=None):
    client = client or FakeBotClient()
    screen = FakeScreen()
    ingest = FakeIngest()
    bot = SimpleNamespace(client=client, link=bot_link)
    lock = asyncio.Lock()
    photos = tmp_path / "chat-photos"
    membership = GroupMembership(db, bot, screen, photos, lock=lock)  # pyright: ignore[reportArgumentType]
    scraper = BotScraper(db, client, ingest, None, photos, lock=lock)  # pyright: ignore[reportArgumentType]
    return BotInGroups(membership, scraper), screen, ingest, client


def membership(prev, new, actor=USER, chat=999, user=BOT_ID):
    return types.UpdateChannelParticipant(
        channel_id=chat,
        date=datetime.now(UTC),
        actor_id=actor,
        user_id=user,
        qts=1,
        prev_participant=prev,
        new_participant=new,
    )


ADDED = membership(None, types.ChannelParticipant(user_id=BOT_ID, date=datetime.now(UTC)))
KICKED = membership(
    types.ChannelParticipant(user_id=BOT_ID, date=datetime.now(UTC)),
    types.ChannelParticipantBanned(
        peer=types.PeerUser(BOT_ID),
        kicked_by=STRANGER,
        date=datetime.now(UTC),
        banned_rights=types.ChatBannedRights(until_date=None, view_messages=True),
        left=True,
    ),
    actor=STRANGER,
)


def message(text, msg_id=10, chat=999, sender=STRANGER):
    return types.Message(
        id=msg_id,
        peer_id=types.PeerChannel(chat),
        date=datetime.now(UTC),
        message=text,
        from_id=types.PeerUser(sender),
    )


def new_message(text, msg_id=10, chat_id=CHAT_ID, sender=STRANGER):
    return SimpleNamespace(
        raw_text=text, chat_id=chat_id, sender_id=sender, message=message(text, msg_id, -chat_id - 10**12, sender)
    )


def test_being_added_reads_the_chat_and_tells_every_owner(db, tmp_path):
    first = save(db, BY_LINK)
    second = save(db, BY_LINK, "@flats_prague")
    theirs = save(db, BY_LINK, user_id=OTHER)
    fail(db, str(CHAT_ID))
    reader, screen, _, _ = make_reader(db, tmp_path)
    run(make_asker(db, screen).ask_once())
    requests = list(screen.sent)

    run(reader._on_participant(ADDED))
    assert chat_row(db) == ("joined_bot", USER, "Flats", 1)
    assert screen.messages[3][0] == EN.bot_added.format(title="Flats", subs=bullets(first, second))
    assert screen.messages[4][0] == EN.bot_added.format(title="Flats", subs=bullets(theirs))
    assert all(screen.messages[m][1] == [] for m in requests)  # the requests lose their button
    assert names(db, USER, OTHER) == ["group.asked", "group.asked", "group.added", "group.asked", "group.added"]
    added = [e["props"] for e in events_of(db) if e["name"] == "group.added"]
    assert added == [{"subscriptions": 2}]
    # The /start that the same add posts in the group is the second report of it.
    run(reader._on_new(new_message("/start@barrrrabot 999", sender=USER)))
    assert len(screen.sent) == 4
    # The joiner and the scraper's backfill leave the chat to the bot; everyone else counts it as read.
    assert CHAT_ID in joined_chat_ids(db)
    assert CHAT_ID not in joined_chat_ids(db, scraper_only=True)
    # A later subscription with the same link needs nothing.
    save(db, BY_LINK)
    assert run(make_asker(db, screen).ask_once()) == 0


def test_a_start_in_the_group_is_enough_when_the_participant_update_is_missed(db, tmp_path):
    sub = save(db, BY_LINK)
    fail(db, str(CHAT_ID))
    reader, screen, ingest, _ = make_reader(db, tmp_path)

    run(reader._on_new(new_message("/start@BarrrraBot 999", sender=USER)))
    assert chat_row(db)[:2] == ("joined_bot", USER)
    assert screen.last()[0] == EN.bot_added.format(title="Flats", subs=bullets(sub))
    assert ingest.saved == []  # the command is not a listing
    # A /start meant for another bot is not about this one.
    run(reader._on_new(new_message("/start@otherbot", sender=STRANGER)))
    assert len(screen.sent) == 1


def test_a_chat_no_subscription_names_is_left(db, tmp_path):
    gone = save(db, BY_LINK)
    subscriptions.deactivate(db, gone, user_id=USER)
    fail(db, str(CHAT_ID))
    reader, screen, _, client = make_reader(db, tmp_path)

    run(reader._on_participant(membership(None, ADDED.new_participant, actor=STRANGER)))
    assert [c.id for c in client.left] == [999]
    assert screen.last()[0] == EN.bot_unnamed.format(title="Flats")
    assert chat_row(db)[:2] == ("failed", None)


def test_updates_about_someone_else_are_ignored(db, tmp_path):
    save(db, BY_LINK)
    fail(db, str(CHAT_ID))
    reader, screen, _, _ = make_reader(db, tmp_path)

    run(reader._on_participant(membership(None, types.ChannelParticipant(user_id=STRANGER, date=None), user=STRANGER)))
    assert chat_row(db)[:2] == ("failed", None)
    assert screen.sent == []


def test_the_bot_reads_only_the_chats_it_was_added_for(db, tmp_path):
    save(db, BY_LINK)
    save(db, "@flats_prague")
    fail(db, str(CHAT_ID))
    conn = connect(db)
    conn.execute("UPDATE chats SET status = 'joined_scraper', chat_id = -1000000000777 WHERE value = 'flats_prague'")
    conn.commit()
    conn.close()
    reader, _, ingest, _ = make_reader(db, tmp_path)

    run(reader._on_new(new_message("before the add", 9)))
    assert ingest.saved == []
    run(reader._on_participant(ADDED))
    run(reader._on_new(new_message("a flat for rent", 10)))
    run(reader._on_edit(new_message("a flat for rent, edited", 10)))
    run(reader._on_new(new_message("the scraper reads this one", 11, chat_id=-1000000000777)))
    assert ingest.saved == [(CHAT_ID, 10, "a flat for rent"), (CHAT_ID, 10, "a flat for rent, edited")]
    run(reader._on_deleted(SimpleNamespace(chat_id=CHAT_ID, deleted_ids=[10])))
    run(reader._on_deleted(SimpleNamespace(chat_id=None, deleted_ids=[10])))  # a private chat's delete
    assert ingest.deleted == [(CHAT_ID, [10])]


def test_being_removed_stops_reading_and_asks_again(db, tmp_path):
    sub = save(db, BY_LINK)
    fail(db, str(CHAT_ID))
    reader, screen, ingest, _ = make_reader(db, tmp_path)
    run(make_asker(db, screen).ask_once())
    run(reader._on_participant(ADDED))

    run(reader._on_participant(KICKED))
    assert chat_row(db)[:2] == ("failed", None)
    text, keyboard = screen.last()
    assert text == EN.bot_removed.format(title="Flats", subs=bullets(sub), bot="@barrrrabot")
    assert keyboard == [[Link(EN.bot_button, ADD_URL)]]
    removal = screen.sent[-1]
    assert asks(db) == [(sub, removal)]
    assert run(make_asker(db, screen).ask_once()) == 0  # the removal message is the request now
    run(reader._on_new(new_message("not read any more", 12)))
    assert ingest.saved == []
    assert names(db) == ["group.asked", "group.added", "group.removed"]
    # A kick from a chat the bot does not read tells nobody.
    run(reader._on_participant(KICKED))
    assert screen.sent[-1] == removal
    # Added back, the removal message loses its button.
    run(reader._on_participant(ADDED))
    assert screen.messages[removal][1] == []
    assert chat_row(db)[:2] == ("joined_bot", USER)


def test_the_reader_registers_its_handlers_before_the_bot_connects(db, tmp_path):
    reader, _, _, client = make_reader(db, tmp_path)
    run(reader.start())
    assert len(client.handlers) == 6


@pytest.mark.parametrize("groups, reads", [(True, False), (False, True)], ids=["privacy", "groups"])
def test_barabot_refuses_to_start_while_botfather_keeps_the_bot_out_of_groups(groups, reads):
    def verifier(token):
        return BotIdentity(BOT_ID, "barrrrabot", can_join_groups=groups, can_read_all_group_messages=reads)

    with pytest.raises(RuntimeError, match="/setprivacy"):
        require_group_reading("token", verifier)
    require_group_reading("token", lambda token: BotIdentity(BOT_ID, "barrrrabot", True, True))


def test_no_request_for_a_chat_the_scraper_reads_under_another_link(db):
    save(db, BY_LINK)
    save(db, "@flats_prague", user_id=OTHER)
    fail(db, str(CHAT_ID))
    conn = connect(db)
    conn.execute(f"UPDATE chats SET status = 'joined_scraper', chat_id = {CHAT_ID} WHERE value = 'flats_prague'")
    conn.commit()
    conn.close()

    assert run(make_asker(db).ask_once()) == 0


def test_the_joiner_does_not_write_over_a_chat_the_bot_reads(db, tmp_path):
    save(db, BY_LINK)
    fail(db, str(CHAT_ID))
    reader, _, _, _ = make_reader(db, tmp_path)
    run(reader._on_participant(ADDED))
    joiner = ChatJoiner(db, None, tmp_path / "chat-photos", history=no_history)
    row_id = connect(db).execute("SELECT id FROM chats WHERE value = ?", (str(CHAT_ID),)).fetchone()[0]

    # The joiner tried the chat before the bot came in and writes its outcome after.
    joiner._save(row_id, Outcome(ChatStatus.FAILED, CHAT_ID, None, "CHAT_NOT_OWNED"), ChatStatus.FAILED)
    assert chat_row(db)[:2] == ("joined_bot", USER)
    assert joiner._stale() == []  # the bot looked the chat up itself


def test_requests_for_an_invite_link_are_dropped_by_the_migration(tmp_path):
    path = tmp_path / "barabot.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE invite_asks (subscription_id INTEGER, chat INTEGER, message_id INTEGER)")
    conn.commit()
    conn.close()

    migrate(path)
    conn = connect(path)
    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(chats)")}
    conn.close()
    assert "invite_asks" not in tables
    assert "bot_asks" in tables
    assert "bot_added_by" in columns


def test_a_report_that_comes_after_the_bot_was_removed_claims_nothing(db, tmp_path):
    save(db, BY_LINK)
    fail(db, str(CHAT_ID))
    reader, screen, _, client = make_reader(db, tmp_path)
    run(reader._on_participant(ADDED))
    run(reader._on_participant(KICKED))
    client.inside = False
    sent = len(screen.sent)

    # The /start of that add, handled last after a catch-up put it behind the removal.
    run(reader._on_new(new_message("/start@barrrrabot 999", sender=USER)))
    assert chat_row(db)[:2] == ("failed", None)
    assert len(screen.sent) == sent


def test_a_chat_no_subscription_names_is_left_once_for_both_reports(db, tmp_path):
    reader, screen, _, client = make_reader(db, tmp_path)
    run(reader._on_participant(membership(None, ADDED.new_participant, actor=STRANGER)))
    run(reader._on_new(new_message("/start@barrrrabot 999", sender=STRANGER)))
    assert len(client.left) == 1
    assert len(screen.sent) == 1


def test_a_chat_the_scraper_reads_needs_no_bot(db, tmp_path):
    save(db, "@flats_prague")
    conn = connect(db)
    conn.execute(f"UPDATE chats SET status = 'joined_scraper', chat_id = {CHAT_ID}")
    conn.commit()
    conn.close()
    reader, screen, _, client = make_reader(db, tmp_path)

    run(reader._on_participant(ADDED))
    assert [c.id for c in client.left] == [999]
    assert screen.last()[0] == EN.bot_not_needed.format(title="Flats")
    assert chat_row(db, "flats_prague")[:2] == ("joined_scraper", None)


def test_removal_from_a_chat_the_scraper_also_reads_stops_nothing(db, tmp_path):
    save(db, BY_LINK)
    other = save(db, "@flats_prague", user_id=OTHER)
    fail(db, str(CHAT_ID))
    reader, screen, _, _ = make_reader(db, tmp_path)
    run(reader._on_participant(ADDED))
    # Later the scraper joins the same chat through another subscription's link.
    conn = connect(db)
    conn.execute(f"UPDATE chats SET status = 'joined_scraper', chat_id = {CHAT_ID} WHERE value = 'flats_prague'")
    conn.commit()
    conn.close()
    sent = len(screen.sent)

    run(reader._on_participant(KICKED))
    assert chat_row(db)[:2] == ("joined_scraper", None)
    assert len(screen.sent) == sent
    assert other


def test_a_basic_group_is_left(db, tmp_path):
    save(db, "-4567")  # a raw ID, as MCP takes it
    fail(db, "-4567")
    reader, screen, _, client = make_reader(db, tmp_path)

    assert run(make_asker(db, screen).ask_once()) == 0  # no button that could not work
    run(reader._on_new(new_message("/start", chat_id=-4567, sender=USER)))
    assert client.left == [-4567]
    assert screen.last()[0] == EN.bot_unnamed.format(title="-4567")
    assert chat_row(db, "-4567")[:2] == ("failed", None)


def test_a_request_is_not_sent_for_a_chat_the_bot_came_into_meanwhile(db, tmp_path):
    save(db, BY_LINK)
    fail(db, str(CHAT_ID))
    reader, screen, _, _ = make_reader(db, tmp_path)
    asker = make_asker(db, screen, reader._lock)
    planned = asker._due()

    async def scenario():
        asker._due = lambda user_id=None: planned if user_id is None else GroupAsker._due(asker, user_id)
        await reader._on_participant(ADDED)
        return await asker.ask_once()

    assert run(scenario()) == 0
    assert [screen.messages[m][0] for m in screen.sent] == [EN.bot_added.format(title="Flats", subs=bullets(1))]


def test_a_message_that_arrives_while_the_add_is_in_flight_is_read(db, tmp_path):
    save(db, BY_LINK)
    fail(db, str(CHAT_ID))
    reader, _, ingest, client = make_reader(db, tmp_path)
    slow = client.get_entity

    async def get_entity(chat_id):
        await asyncio.sleep(0.05)
        return await slow(chat_id)

    client.get_entity = get_entity

    async def scenario():
        add = asyncio.create_task(reader._on_participant(ADDED))
        await asyncio.sleep(0.01)
        await reader._on_new(new_message("the first listing", 20))
        await add

    run(scenario())
    assert ingest.saved == [(CHAT_ID, 20, "the first listing")]


def test_a_new_title_of_a_chat_the_bot_reads_is_kept(db, tmp_path):
    save(db, BY_LINK)
    fail(db, str(CHAT_ID))
    reader, _, _, client = make_reader(db, tmp_path)
    run(reader._on_participant(ADDED))

    client.chats[CHAT_ID] = channel(999, "Flats in Prague", megagroup=True)
    run(reader._on_action(SimpleNamespace(chat_id=CHAT_ID, new_title="Flats in Prague", new_photo=False)))
    assert chat_row(db)[2] == "Flats in Prague"


def test_a_chat_the_joiner_left_to_the_bot_is_asked_about_by_the_name_the_user_gave(db, tmp_path):
    sub = save(db, "@flats_prague")
    conn = connect(db)
    conn.execute(
        "UPDATE chats SET status = 'failed', needs_bot = 1, chat_id = ? WHERE value = 'flats_prague'", (CHAT_ID,)
    )
    conn.commit()
    conn.close()
    screen = FakeScreen()

    assert run(make_asker(db, screen).ask_once()) == 1
    assert screen.messages[1][0] == EN.bot_request.format(link="@flats_prague", subs=bullets(sub), bot="@barrrrabot")
    # Once the bot is in, the chat is read under the name the user gave.
    reader, _, _, _ = make_reader(db, tmp_path)
    run(reader._on_participant(ADDED))
    assert chat_row(db, "flats_prague")[:2] == ("joined_bot", USER)


def test_a_failed_chat_nobody_left_to_the_bot_is_not_asked_about(db):
    save(db, "@flats_prague")
    fail(db, "flats_prague")  # the joiner failed it for another reason, such as a ban
    assert run(make_asker(db, FakeScreen()).ask_once()) == 0


async def no_history(chat_id):
    return 0
