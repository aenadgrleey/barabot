"""The Telethon screen: edits without a keyboard send no markup, since Telegram rejects an empty one."""

import asyncio
from types import SimpleNamespace

from telethon.tl.types import ReplyInlineMarkup

from barabot.domains.bot.addsub import Callback
from barabot.domains.bot.service import TelethonScreen, markup


class RecordingClient:
    def __init__(self):
        self.edits = []

    async def edit_message(self, *args, **kwargs):
        self.edits.append(kwargs)


def test_no_keyboard_is_no_markup():
    assert markup(None) is None
    assert markup([]) is None
    assert isinstance(markup([[Callback("ok", "x")]]), ReplyInlineMarkup)


def test_edit_and_clear_without_keyboard_send_no_markup():
    client = RecordingClient()
    screen = TelethonScreen(SimpleNamespace(client=client))
    asyncio.run(screen.edit(1, 2, "confirmed"))
    asyncio.run(screen.clear_keyboard(1, 2))
    assert [edit["buttons"] for edit in client.edits] == [None, None]


def test_a_link_button_opens_its_url():
    from telethon.tl.types import InlineButtonTypeUrl

    from barabot.domains.bot.addsub import Link

    rows = markup([[Link("Add the bot", "https://t.me/barrrrabot?startgroup=999")]]).rows  # pyright: ignore[reportOptionalMemberAccess]
    button = rows[0].buttons[0]
    assert isinstance(button.type, InlineButtonTypeUrl)
    assert (button.text, button.type.url) == ("Add the bot", "https://t.me/barrrrabot?startgroup=999")


def test_the_picker_buttons_open_telegrams_chat_picker_and_serialise():
    from telethon.tl.types import (
        ButtonTypeDefault,
        InputButtonTypeRequestPeer,
        MessageActionRequestedPeerSentMe,
        RequestedPeerChannel,
        RequestedPeerChat,
        RequestPeerTypeBroadcast,
        RequestPeerTypeChat,
    )

    from barabot.domains.bot.addsub import PICK_CHANNEL, PICK_GROUP, Picked, PickerLabels
    from barabot.domains.bot.service import picked, picker

    markup_ = picker(PickerLabels("Pick a group", "Pick a channel", "Save", "Cancel"))
    assert bytes(markup_)  # Telethon can send it
    group, channel = markup_.rows[0].buttons
    save, cancel = markup_.rows[1].buttons
    assert save.text == "Save" and isinstance(save.type, ButtonTypeDefault) and save.style.bg_success
    assert cancel.text == "Cancel" and isinstance(cancel.type, ButtonTypeDefault) and cancel.style is None
    assert [b.text for b in (group, channel)] == ["Pick a group", "Pick a channel"]
    assert all(isinstance(b.type, InputButtonTypeRequestPeer) for b in (group, channel))
    assert (group.type.button_id, type(group.type.peer_type)) == (PICK_GROUP, RequestPeerTypeChat)
    assert (channel.type.button_id, type(channel.type.peer_type)) == (PICK_CHANNEL, RequestPeerTypeBroadcast)
    assert group.type.username_requested and group.type.name_requested

    action = MessageActionRequestedPeerSentMe(
        PICK_GROUP, [RequestedPeerChannel(5, "Flats", "flats"), RequestedPeerChat(6, "Old")]
    )
    assert picked(action) == [
        Picked(-1000000000005, "Flats", "flats", False),
        Picked(-6, "Old", None, False, basic_group=True),
    ]
    channel_action = MessageActionRequestedPeerSentMe(PICK_CHANNEL, [RequestedPeerChannel(7, "News")])
    assert picked(channel_action) == [Picked(-1000000000007, "News", None, True)]


def test_hiding_the_picker_sends_a_message_that_clears_it_and_deletes_it():
    from telethon.tl.types import ReplyKeyboardHide

    class Client:
        def __init__(self):
            self.sent = []
            self.deleted = []

        async def send_message(self, *args, **kwargs):
            self.sent.append(kwargs["buttons"])
            return SimpleNamespace(id=77)

        async def delete_messages(self, entity, message_ids):
            self.deleted.append((entity, message_ids))

    client = Client()
    asyncio.run(TelethonScreen(SimpleNamespace(client=client)).hide_picker(1))  # pyright: ignore[reportArgumentType]
    assert [isinstance(b, ReplyKeyboardHide) for b in client.sent] == [True]
    assert client.deleted == [(1, [77])]


def test_the_picker_goes_out_on_a_message_with_a_reply_keyboard_of_its_own():
    from telethon.tl.types import ReplyKeyboardMarkup

    class Client:
        def __init__(self):
            self.calls = []

        async def send_message(self, user_id, text, **kwargs):
            self.calls.append((text, kwargs["buttons"]))

    client = Client()
    screen = TelethonScreen(SimpleNamespace(client=client))  # pyright: ignore[reportArgumentType]
    from barabot.domains.bot.addsub import PickerLabels

    asyncio.run(screen.show_picker(1, "Which chats?", PickerLabels("Group", "Channel", "Save", "Cancel")))
    [(text, reply)] = client.calls
    assert (text, isinstance(reply, ReplyKeyboardMarkup)) == ("Which chats?", True)


def test_a_picker_answer_is_read_from_the_raw_update_since_new_message_drops_it():
    from datetime import UTC, datetime

    from telethon import events
    from telethon.tl.types import (
        Message,
        MessageActionRequestedPeerSentMe,
        MessageService,
        PeerChat,
        PeerUser,
        RequestedPeerChannel,
        UpdateNewMessage,
    )

    from barabot.domains.bot.addsub import PICK_GROUP
    from barabot.domains.bot.service import picker_answer

    action = MessageActionRequestedPeerSentMe(PICK_GROUP, [RequestedPeerChannel(5, "Flats")])
    now = datetime.now(UTC)
    answer = UpdateNewMessage(MessageService(1, PeerUser(42), now, action=action), pts=1, pts_count=1)
    assert events.NewMessage.build(answer) is None  # why the bot listens with events.Raw
    assert picker_answer(answer) == (42, action)

    outgoing = UpdateNewMessage(MessageService(1, PeerUser(42), now, action=action, out=True), pts=1, pts_count=1)
    in_group = UpdateNewMessage(MessageService(1, PeerChat(7), now, action=action), pts=1, pts_count=1)
    text = UpdateNewMessage(Message(1, PeerUser(42), now, "hi"), pts=1, pts_count=1)
    assert [picker_answer(u) for u in (outgoing, in_group, text, object())] == [None, None, None, None]


def test_a_button_carries_its_colour_and_a_plain_one_none():
    from barabot.domains.bot.addsub import Link

    rows = markup(  # pyright: ignore[reportOptionalMemberAccess]
        [[Callback("Remove?", "x", "danger"), Callback("plain", "y")], [Link("Add me", "https://t.me/b", "primary")]]
    ).rows
    danger, plain = rows[0].buttons
    [add] = rows[1].buttons
    assert danger.style.bg_danger and not danger.style.bg_success and plain.style is None
    assert add.style.bg_primary
    assert bytes(ReplyInlineMarkup(rows))  # Telethon can send it


def test_the_agents_picker_has_no_save_and_cancel():
    from barabot.domains.bot.addsub import PickerLabels
    from barabot.domains.bot.service import picker

    rows = picker(PickerLabels("Pick a group", "Pick a channel")).rows
    assert [[button.text for button in row.buttons] for row in rows] == [["Pick a group", "Pick a channel"]]
