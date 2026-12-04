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
