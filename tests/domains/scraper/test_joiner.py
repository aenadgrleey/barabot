import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon import errors, functions, types, utils

from barabot.core.chats import ChatStatus
from barabot.core.db import connect, migrate
from barabot.domains.bot import subscriptions
from barabot.domains.scraper.joiner import ChatJoiner, JoinerService
from barabot.domains.scraper.service import joined_chat_ids

USER = 4242


def channel(id_, title, photo=None, **flags):
    photo = types.ChatPhoto(photo_id=photo, dc_id=2) if photo else types.ChatPhotoEmpty()
    return types.Channel(id=id_, title=title, photo=photo, date=None, access_hash=1, **flags)


def folder(title, *chats):
    return types.chatlists.ChatlistInvite(
        title=types.TextWithEntities(text=title, entities=[]), peers=[], chats=list(chats), users=[]
    )


class FakeClient:
    """Telegram as the scraper account sees it."""

    def __init__(self):
        self.usernames = {"flats": channel(111, "Flats", megagroup=True)}
        self.ids = {-1000000000333: channel(333, "Old", megagroup=True, left=True)}
        self.invites = {"abc": channel(222, "Private", megagroup=True)}
        self.folders = {}
        self.dialog_filters = []
        self.folder_error = None
        self.member = set()
        self.kicked = set()  # channel IDs that dropped the account after it joined
        self.approval_needed = set()
        self.flood = False
        self.not_ours = set()  # marked chat IDs the tgmux gateway keeps from barabot
        self.broken = set()  # channel IDs whose join gets an answer nobody expects
        self.requests = []
        self.downloads = []
        self.histories = []  # chat IDs whose recent history the joiner read

    async def pull_history(self, chat_id):
        self.histories.append(chat_id)
        return 0

    async def get_entity(self, target):
        if target in self.not_ours:
            raise errors.ForbiddenError(None, "CHAT_NOT_OWNED")
        if isinstance(target, int):
            known = {utils.get_peer_id(c): c for c in [*self.usernames.values(), *self.invites.values()]}
            known.update(self.ids)
            if target not in known:
                raise ValueError("Could not find the input entity")
            return known[target]
        if target not in self.usernames:
            raise ValueError(f'No user has "{target}" as username')
        return self.usernames[target]

    async def get_input_entity(self, target):
        return target if isinstance(target, types.Channel) else await self.get_entity(target)

    async def download_profile_photo(self, entity, file, download_big=True):
        assert not download_big
        self.downloads.append(entity.photo.photo_id)
        Path(file).write_bytes(b"jpeg")
        return file

    async def __call__(self, request):
        self.requests.append(request)
        if self.flood:
            raise errors.FloodWaitError(request, capture=42)
        if isinstance(request, functions.channels.GetParticipantRequest):
            if request.channel.channel_id in self.kicked or request.channel.channel_id not in self.member:
                raise errors.UserNotParticipantError(request)
            return SimpleNamespace(participant=types.ChannelParticipant(user_id=1, date=None))
        if isinstance(request, functions.chatlists.CheckChatlistInviteRequest):
            result = self.folders.get(request.slug)
            if result is None:
                raise self.folder_error or errors.RPCError(request, "INVITE_SLUG_EXPIRED")
            return result
        if isinstance(request, functions.messages.GetDialogFiltersRequest):
            return types.messages.DialogFilters(filters=self.dialog_filters)
        if isinstance(request, functions.channels.JoinChannelRequest):
            chat_id = request.channel.id
            if utils.get_peer_id(request.channel) in self.not_ours:
                raise errors.ForbiddenError(request, "CHAT_OWNED_BY_OTHER")
            if chat_id in self.broken:
                raise errors.RPCError(request, "INTERNAL")
            if chat_id in self.approval_needed:
                raise errors.InviteRequestSentError(request)
            if chat_id in self.member:
                raise errors.UserAlreadyParticipantError(request)
            self.member.add(chat_id)
            return types.Updates(updates=[], users=[], chats=[request.channel], date=None, seq=0)
        if isinstance(request, functions.messages.ImportChatInviteRequest):
            chat = self.invites.get(request.hash)
            if chat is None:
                raise errors.InviteHashExpiredError(request)
            if utils.get_peer_id(chat) in self.not_ours:
                raise errors.ForbiddenError(request, "CHAT_OWNED_BY_OTHER")
            if chat.id in self.member:
                raise errors.UserAlreadyParticipantError(request)
            self.member.add(chat.id)
            return types.Updates(updates=[], users=[], chats=[chat], date=None, seq=0)
        if isinstance(request, functions.messages.CheckChatInviteRequest):
            return types.ChatInviteAlready(chat=self.invites[request.hash])
        raise AssertionError(request)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "barabot.sqlite"
    migrate(path)
    return path


def chats(db):
    conn = connect(db)
    try:
        rows = conn.execute("SELECT kind, value, chat_id, title, status FROM chats ORDER BY id").fetchall()
        return {f"{r['kind']}:{r['value']}": (r["status"], r["chat_id"], r["title"]) for r in rows}
    finally:
        conn.close()


def run(db, client):
    """One round; returns how many chats it tried and every chat the database now marks joined."""
    joiner = ChatJoiner(db, client, db.parent / "photos", history=client.pull_history, pause=0)
    tried = asyncio.run(joiner.run_once())
    return tried, sorted(joined_chat_ids(db))


def test_joins_every_kind_of_chat_and_watches_it(db):
    subscriptions.save(
        db,
        user_id=USER,
        author="a",
        query="q",
        chats=["@flats", "https://t.me/+abc", "-1000000000333", "-1000000000444"],
    )
    client = FakeClient()
    client.ids[-1000000000444] = channel(444, "Watched", megagroup=True)  # a member already
    tried, joined = run(db, client)

    assert tried == 8  # four joins, then four details lookups
    assert sorted(joined) == [-1000000000444, -1000000000333, -1000000000222, -1000000000111]
    assert chats(db) == {
        "username:flats": ("joined_scraper", -1000000000111, "Flats"),
        "invite:abc": ("joined_scraper", -1000000000222, "Private"),
        "id:-1000000000333": ("joined_scraper", -1000000000333, "Old"),
        # A member already: looked up, not joined again.
        "id:-1000000000444": ("joined_scraper", -1000000000444, "Watched"),
    }
    assert {type(r).__name__ for r in client.requests} == {"JoinChannelRequest", "ImportChatInviteRequest"}
    # Each chat's recent history is read right after it is joined, so it does not start empty.
    assert sorted(client.histories) == sorted(joined)

    # Nothing left to do on the next round.
    assert run(db, client)[0] == 0
    assert len(client.histories) == 4


def test_already_a_member_counts_as_joined(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats", "https://t.me/+abc"])
    client = FakeClient()
    client.member = {111, 222}
    run(db, client)
    assert chats(db)["username:flats"][0] == chats(db)["invite:abc"][0] == "joined_scraper"
    assert chats(db)["invite:abc"][1] == -1000000000222


def test_missing_chats_fail_and_requests_wait(db):
    subscriptions.save(
        db, user_id=USER, author="a", query="q", chats=["@nosuchchat", "https://t.me/+gone", "-1000000000999"]
    )
    subscriptions.save(db, user_id=USER, author="b", query="q", chats=["@flats"])
    client = FakeClient()
    client.approval_needed = {111}
    tried, joined = run(db, client)

    assert tried == 4
    assert joined == []
    state = chats(db)
    assert state["username:nosuchchat"][0] == "failed"
    assert state["invite:gone"][0] == "failed"
    assert state["id:-1000000000999"][0] == "failed"
    assert state["username:flats"][0] == "requested"
    # Requested and failed chats wait before the next try.
    assert run(db, client)[0] == 0


def test_chat_the_gateway_keeps_from_barabot_fails_and_the_chats_behind_it_are_joined(db, caplog):
    # A t.me/c/... link is a chat ID, and tgmux answers CHAT_NOT_OWNED to a lookup by ID.
    subscriptions.save(
        db, user_id=USER, author="a", query="q", chats=["https://t.me/c/999/5", "@taken", "https://t.me/+abc", "@flats"]
    )
    client = FakeClient()
    client.usernames["taken"] = channel(444, "Taken", megagroup=True)
    client.not_ours = {-1000000000999, -1000000000444, -1000000000222}

    with caplog.at_level(logging.WARNING):
        _, joined = run(db, client)

    assert joined == [-1000000000111]
    state = chats(db)
    assert state["id:-1000000000999"][0] == state["username:taken"][0] == state["invite:abc"][0] == "failed"
    assert "cannot be joined by ID: its owner is asked to add the bot" in caplog.text
    assert "another tgmux integration owns this chat" in caplog.text
    assert run(db, client)[0] == 0  # failed chats wait for FAILED_RETRY


def test_unexpected_answer_about_one_chat_does_not_keep_the_others_out(db, caplog):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@oddchat", "@flats"])
    client = FakeClient()
    client.usernames["oddchat"] = channel(555, "Odd", megagroup=True)
    client.broken = {555}

    with caplog.at_level(logging.WARNING), pytest.raises(errors.RPCError, match="INTERNAL"):
        run(db, client)

    state = chats(db)
    assert state["username:oddchat"][0] == "pending"  # tried again next round
    assert state["username:flats"][0] == "joined_scraper"
    assert "Joining @oddchat raised" in caplog.text


def test_requested_chat_is_joined_once_approved(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats"])
    client = FakeClient()
    client.approval_needed = {111}
    run(db, client)
    conn = connect(db)
    conn.execute("UPDATE chats SET updated_at = datetime('now', '-1 hour')")
    conn.close()

    client.approval_needed = set()
    client.member = {111}  # the admin approved
    _, joined = run(db, client)
    assert joined == [-1000000000111]
    assert chats(db)["username:flats"][0] == "joined_scraper"


def test_only_chats_of_active_subscriptions_are_joined(db):
    sub_id = subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats"]).id
    subscriptions.deactivate(db, sub_id, user_id=USER)
    assert run(db, FakeClient())[0] == 0
    assert chats(db)["username:flats"][0] == "pending"


def test_flood_wait_stops_the_round_and_keeps_the_chat_pending(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats"])
    client = FakeClient()
    client.flood = True
    with pytest.raises(errors.FloodWaitError):
        run(db, client)
    assert chats(db)["username:flats"][0] == ChatStatus.PENDING


def test_joined_chats_are_watched_after_a_restart(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats"])
    run(db, FakeClient())
    assert joined_chat_ids(db) == {-1000000000111}


def test_folder_link_expands_into_its_channels_once(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["https://t.me/addlist/Flats_2026"])
    subscriptions.save(db, user_id=USER + 1, author="b", query="q", chats=["t.me/addlist/Flats_2026"])
    client = FakeClient()
    client.folders["Flats_2026"] = folder(
        "Flats folder",
        channel(111, "Flats", megagroup=True, username="flats"),
        channel(444, "NoUsername", megagroup=True),
        types.ChannelForbidden(id=555, access_hash=1, title="Secret"),
    )
    tried, joined = run(db, client)

    assert tried == 3  # the folder, then a details lookup for each joined channel
    assert sorted(joined) == [-1000000000444, -1000000000111]
    conn = connect(db)
    parent = conn.execute("SELECT id, status, title FROM chats WHERE kind = 'list'").fetchone()
    children = conn.execute(
        "SELECT kind, value, chat_id, title, status, parent_id FROM chats WHERE parent_id IS NOT NULL ORDER BY id"
    ).fetchall()
    links = conn.execute(
        "SELECT c.kind, c.value, count(*) FROM subscription_chats sc JOIN chats c ON c.id = sc.chat GROUP BY c.id"
    ).fetchall()
    conn.close()

    assert (parent["status"], parent["title"]) == ("expanded", "Flats folder")
    assert [tuple(r) for r in children] == [
        ("username", "flats", -1000000000111, "Flats", "joined_scraper", parent["id"]),
        ("id", "-1000000000444", -1000000000444, "NoUsername", "joined_scraper", parent["id"]),
    ]
    # Both subscriptions that named the folder name each extracted chat.
    assert {tuple(r) for r in links} == {
        ("list", "Flats_2026", 2),
        ("username", "flats", 2),
        ("id", "-1000000000444", 2),
    }
    assert client.histories == [-1000000000111, -1000000000444]

    # Nothing left to do on the next round, and no duplicated rows.
    assert run(db, client)[0] == 0
    conn = connect(db)
    assert conn.execute("SELECT count(*) FROM chats").fetchone()[0] == 3
    conn.close()


def test_folder_the_account_already_added_takes_its_title_from_the_accounts_folders(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["https://t.me/addlist/Mine"])
    client = FakeClient()
    client.folders["Mine"] = types.chatlists.ChatlistInviteAlready(
        filter_id=7, missing_peers=[], already_peers=[], chats=[channel(111, "Flats", megagroup=True)], users=[]
    )
    client.dialog_filters = [
        types.DialogFilterDefault(),
        types.DialogFilterChatlist(
            id=7, title=types.TextWithEntities(text="My flats", entities=[]), pinned_peers=[], include_peers=[]
        ),
    ]
    run(db, client)
    assert chats(db)["list:Mine"] == ("expanded", None, "My flats")


def test_folder_telegram_rejects_fails_without_raising(db, caplog):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["t.me/addlist/Gone"])

    with caplog.at_level(logging.WARNING):
        tried, joined = run(db, FakeClient())

    assert (tried, joined) == (1, [])
    assert chats(db)["list:Gone"] == ("failed", None, None)
    assert "INVITE_SLUG_EXPIRED" in caplog.text
    # The failed folder waits for FAILED_RETRY like any other failed chat.
    assert run(db, FakeClient())[0] == 0


def test_folder_unexpected_error_propagates(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["t.me/addlist/Busy"])
    client = FakeClient()
    client.folder_error = errors.RPCError(None, "INTERNAL")

    with pytest.raises(errors.RPCError):
        run(db, client)

    # The folder stays pending, so the next round reads it again.
    assert chats(db)["list:Busy"] == ("pending", None, None)


def test_folder_without_channels_fails(db, caplog):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["t.me/addlist/Empty"])
    client = FakeClient()
    client.folders["Empty"] = folder("Empty folder", types.ChannelForbidden(id=555, access_hash=1, title="Secret"))

    with caplog.at_level(logging.WARNING):
        run(db, client)

    assert chats(db)["list:Empty"] == ("failed", None, "Empty folder")
    assert "no channels" in caplog.text
    assert run(db, client)[0] == 0


def test_service_joins_until_stopped(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats"])
    client = FakeClient()
    joiner = JoinerService(ChatJoiner(db, client, db.parent / "photos", history=client.pull_history))

    async def scenario():
        await joiner.start()
        while not joined_chat_ids(db):
            await asyncio.sleep(0.01)
        stop = asyncio.Event()
        stop.set()
        await joiner.run_forever(stop)
        await joiner.stop()

    asyncio.run(asyncio.wait_for(scenario(), 5))
    assert chats(db)["username:flats"][0] == ChatStatus.JOINED_SCRAPER


def _mark_joined_without_title(db, value, days_ago):
    conn = connect(db)
    try:
        conn.execute(
            "UPDATE chats SET status = 'joined_scraper', chat_id = CAST(value AS INTEGER), title = NULL, "
            "updated_at = datetime('now', ?) WHERE kind = 'id' AND value = ?",
            (f"-{days_ago} days", value),
        )
        conn.commit()
    finally:
        conn.close()


def test_joined_chat_without_details_gets_them_looked_up(db):
    # Older code marked chats joined without asking Telegram, so they had no title.
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["-1000000000333"])
    _mark_joined_without_title(db, "-1000000000333", days_ago=3)
    client = FakeClient()

    tried, joined = run(db, client)

    assert tried == 1
    assert joined == [-1000000000333]
    assert chats(db)["id:-1000000000333"] == ("joined_scraper", -1000000000333, "Old")
    assert client.requests == []  # looked up, not joined
    assert run(db, client)[0] == 0


def test_failed_details_lookup_keeps_the_chat_joined_and_waits(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["-1000000000555"])
    _mark_joined_without_title(db, "-1000000000555", days_ago=3)
    client = FakeClient()  # does not know chat 555

    assert run(db, client) == (1, [-1000000000555])
    assert chats(db)["id:-1000000000555"] == ("joined_scraper", -1000000000555, None)
    assert run(db, client)[0] == 0  # not asked again for DETAILS_REFRESH


def test_details_of_a_chat_the_gateway_took_away_wait_and_the_next_chat_is_looked_up(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["-1000000000555", "-1000000000333"])
    _mark_joined_without_title(db, "-1000000000555", days_ago=3)
    _mark_joined_without_title(db, "-1000000000333", days_ago=3)
    client = FakeClient()
    client.not_ours = {-1000000000555}

    assert run(db, client)[0] == 2
    assert chats(db)["id:-1000000000555"] == ("joined_scraper", -1000000000555, None)
    assert chats(db)["id:-1000000000333"] == ("joined_scraper", -1000000000333, "Old")
    assert run(db, client)[0] == 0


def details(db, value):
    conn = connect(db)
    try:
        row = conn.execute("SELECT username, photo FROM chats WHERE value = ?", (value,)).fetchone()
        return row["username"], row["photo"]
    finally:
        conn.close()


def test_details_bring_the_username_and_the_photo(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["https://t.me/+abc", "-1000000000333"])
    client = FakeClient()
    client.invites["abc"] = channel(222, "Private", photo=9001, megagroup=True, username="Private_Flats")
    # Collectible usernames come as a list; the active one is shown.
    client.ids[-1000000000333] = channel(
        333,
        "Old",
        megagroup=True,
        usernames=[types.Username("gone", active=False), types.Username("old_flats", active=True)],
    )

    run(db, client)

    assert details(db, "abc") == ("Private_Flats", "9001.jpg")
    assert details(db, "-1000000000333") == ("old_flats", None)
    assert (db.parent / "photos" / "9001.jpg").read_bytes() == b"jpeg"
    assert not list((db.parent / "photos").glob("*.part"))


def test_details_are_refreshed_and_a_photo_is_downloaded_once(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats"])
    client = FakeClient()
    client.usernames["flats"] = channel(111, "Flats", photo=7, megagroup=True, username="flats")
    run(db, client)
    assert client.downloads == [7]

    conn = connect(db)
    conn.execute("UPDATE chats SET details_at = datetime('now', '-8 days')")
    conn.commit()
    conn.close()
    client.usernames["flats"] = channel(111, "Flats renamed", photo=7, megagroup=True)

    assert run(db, client)[0] == 1
    assert chats(db)["username:flats"] == ("joined_scraper", -1000000000111, "Flats renamed")
    assert details(db, "flats") == (None, "7.jpg")
    assert client.downloads == [7]  # the same photo is not fetched again


def test_adding_a_folder_later_links_the_chats_already_watched(db):
    # The chats were named one by one before; the folder link names the same chats.
    sub_id = subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats"]).id
    client = FakeClient()
    client.usernames["flats"] = channel(111, "Flats", megagroup=True, username="flats")
    run(db, client)
    client.folders["Flats_2026"] = folder("Flats folder", channel(111, "Flats", megagroup=True, username="flats"))
    subscriptions.save(db, subscription_id=sub_id, user_id=USER, chats=["@flats", "t.me/addlist/Flats_2026"])

    run(db, client)

    [row] = subscriptions.list_all(db, user_id=USER)
    assert [(str(c.ref), c.status.value, str(c.folder) if c.folder else None) for c in row.chats] == [
        ("@flats", "joined_scraper", "https://t.me/addlist/Flats_2026"),
        ("https://t.me/addlist/Flats_2026", "expanded", None),
    ]


# --- who joins: the scraper, or the bot (route.py) ---------------------------


def row(db, value):
    conn = connect(db)
    try:
        return dict(conn.execute("SELECT * FROM chats WHERE value = ?", (value,)).fetchone())
    finally:
        conn.close()


def age(db, seconds):
    """Make every join `seconds` older."""
    conn = connect(db)
    conn.execute("UPDATE chats SET joined_at = datetime('now', ?)", (f"-{seconds} seconds",))
    conn.commit()
    conn.close()


def test_a_group_that_needs_approval_is_left_to_the_bot_and_never_tried_again(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats"])
    client = FakeClient()
    client.usernames["flats"] = channel(111, "Flats", megagroup=True, join_request=True)
    tried, joined = run(db, client)

    assert (tried, joined) == (1, [])
    assert not [r for r in client.requests if isinstance(r, functions.channels.JoinChannelRequest)]
    flats = row(db, "flats")
    assert (flats["status"], flats["chat_id"], flats["title"], flats["needs_bot"]) == (
        "failed",
        -1000000000111,
        "Flats",
        1,
    )
    conn = connect(db)
    conn.execute("UPDATE chats SET updated_at = datetime('now', '-3 days')")
    conn.close()
    assert run(db, client)[0] == 0  # not even a day later


def test_a_channel_that_needs_approval_still_asks_the_scraper_to_join(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats"])
    client = FakeClient()
    client.usernames["flats"] = channel(111, "Flats", broadcast=True, join_request=True)
    client.approval_needed = {111}
    run(db, client)
    assert (row(db, "flats")["status"], row(db, "flats")["needs_bot"]) == ("requested", 0)


def test_a_group_that_needs_approval_is_joined_when_the_scraper_is_in_already(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats"])
    client = FakeClient()
    client.usernames["flats"] = channel(111, "Flats", megagroup=True, join_request=True)
    client.member = {111}
    _, joined = run(db, client)
    assert joined == [-1000000000111]
    assert row(db, "flats")["needs_bot"] == 0


def test_a_folder_child_that_needs_approval_is_left_to_the_bot(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["https://t.me/addlist/xyz"])
    client = FakeClient()
    client.folders["xyz"] = folder(
        "Flats", channel(111, "Open", megagroup=True), channel(112, "Gated", megagroup=True, join_request=True)
    )
    run(db, client)
    assert (row(db, "-1000000000111")["status"], row(db, "-1000000000111")["needs_bot"]) == ("joined_scraper", 0)
    assert (row(db, "-1000000000112")["status"], row(db, "-1000000000112")["needs_bot"]) == ("failed", 1)


def test_a_joined_chat_is_checked_after_30_seconds_5_minutes_and_30_minutes(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats"])
    client = FakeClient()
    run(db, client)
    assert (row(db, "flats")["probation"], row(db, "flats")["joined_at"] is not None) == (3, True)

    def checks():
        return len([r for r in client.requests if isinstance(r, functions.channels.GetParticipantRequest)])

    assert run(db, client)[0] == 0 and checks() == 0  # too early
    for passed, (seconds, left) in enumerate([(31, 2), (301, 1), (1801, 0)], start=1):
        age(db, seconds)
        assert run(db, client)[0] == 1
        assert (checks(), row(db, "flats")["probation"]) == (passed, left)
    age(db, 99999)
    assert run(db, client)[0] == 0  # probation is over
    assert row(db, "flats")["status"] == "joined_scraper"


def test_a_group_that_removed_the_scraper_fails_and_is_left_to_the_bot(db, caplog):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats"])
    client = FakeClient()
    run(db, client)
    client.kicked = {111}  # a captcha bot removed the account
    age(db, 31)
    with caplog.at_level(logging.WARNING):
        _, joined = run(db, client)
    assert joined == []
    flats = row(db, "flats")
    assert (flats["status"], flats["needs_bot"], flats["probation"]) == ("failed", 1, 0)
    assert "anti-spam" in caplog.text
    conn = connect(db)
    conn.execute("UPDATE chats SET updated_at = datetime('now', '-3 days')")
    conn.close()
    assert run(db, client)[0] == 0  # no second try into the same captcha


def test_a_channel_that_removed_the_scraper_just_fails(db):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats"])
    client = FakeClient()
    client.usernames["flats"] = channel(111, "Flats", broadcast=True)
    run(db, client)
    client.kicked = {111}
    age(db, 31)
    run(db, client)
    assert (row(db, "flats")["status"], row(db, "flats")["needs_bot"]) == ("failed", 0)


def test_a_chat_the_client_cannot_check_stays_on_probation(db, caplog):
    subscriptions.save(db, user_id=USER, author="a", query="q", chats=["@flats"])
    client = FakeClient()
    run(db, client)
    del client.usernames["flats"]  # nothing left in the client's cache
    age(db, 31)
    with caplog.at_level(logging.WARNING):
        run(db, client)
    assert (row(db, "flats")["status"], row(db, "flats")["probation"]) == ("joined_scraper", 3)
    assert "does not know it" in caplog.text


def test_chats_of_a_waiting_preview_are_joined_though_no_subscription_names_them(db):
    conn = connect(db)
    conn.execute("INSERT INTO chats (kind, value) VALUES ('username', 'flats'), ('username', 'old')")
    conn.execute(
        "INSERT INTO previews (id, user_id, surface, author, query, hours, max_listings, status) VALUES "
        "('p1', 1, 'mcp', 'a', 'q', 24, 50, 'waiting'), ('p2', 1, 'mcp', 'a', 'q', 24, 50, 'done')"
    )
    conn.execute("INSERT INTO preview_chats (preview_id, chat) SELECT 'p1', id FROM chats WHERE value = 'flats'")
    conn.execute("INSERT INTO preview_chats (preview_id, chat) SELECT 'p2', id FROM chats WHERE value = 'old'")
    conn.close()
    client = FakeClient()
    client.usernames["old"] = channel(666, "Old preview", megagroup=True)

    _, joined = run(db, client)

    assert joined == [-1000000000111]  # a finished preview no longer brings its chats in
    assert client.histories == [-1000000000111]
