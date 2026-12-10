"""Who joins a chat, the scraper account or the bot, from what Telegram shows about it."""

import pytest
from telethon import types

from barabot.domains.scraper.route import Probe, Route, probe, route


@pytest.mark.parametrize(
    ("chat", "expected"),
    [
        (Probe(group=True, needs_approval=False), Route.SCRAPER),
        (Probe(group=False, needs_approval=False), Route.SCRAPER),
        (Probe(group=True, needs_approval=True), Route.BOT),
        (Probe(group=False, needs_approval=True), Route.SCRAPER),  # the bot reads a channel only as an admin
    ],
)
def test_route(chat, expected):
    assert route(chat) is expected


def test_probe_reads_a_channel_and_nothing_else():
    channel = types.Channel(id=1, title="t", photo=types.ChatPhotoEmpty(), date=None, megagroup=True, join_request=True)
    assert probe(channel) == Probe(group=True, needs_approval=True)
    broadcast = types.Channel(id=2, title="t", photo=types.ChatPhotoEmpty(), date=None, broadcast=True)
    assert probe(broadcast) == Probe(group=False, needs_approval=False)
    assert probe(types.User(id=3)) is None
