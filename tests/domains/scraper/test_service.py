import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telethon.tl import types

from barabot.core import telegram
from barabot.core.db import connect, migrate
from barabot.domains.bot import subscriptions
from barabot.domains.scraper import service


def test_gateway_uses_registered_name_and_propagates_refusal(monkeypatch):
    client = AsyncMock()
    client.connect.side_effect = ConnectionError("gateway refused")
    client.is_connected = Mock(return_value=True)
    shared = Mock(return_value=client)
    monkeypatch.setitem(sys.modules, "tgmux", SimpleNamespace(SharedClient=shared))
    cfg = SimpleNamespace(telegram=telegram.TelegramBackend.TGMUX.resolve())
    scraper = service.ScraperService(cfg, service.make_client(cfg), ingest=AsyncMock())

    async def scenario():
        with pytest.raises(ConnectionError, match="gateway refused"):
            await scraper.start()
        await scraper.stop()

    asyncio.run(scenario())
    shared.assert_called_once_with("barabot")
    client.disconnect.assert_awaited_once()


@pytest.mark.parametrize("module", [None, SimpleNamespace()], ids=["missing-package", "missing-client"])
def test_failed_optional_import_starts_local_telethon(monkeypatch, tmp_path, module):
    monkeypatch.setitem(sys.modules, "tgmux", module)

    session = tmp_path / "scraper.session"
    monkeypatch.setattr(service, "has_local_scraper_authorization", lambda path: path == session)
    client = AsyncMock()
    client.add_event_handler = Mock()
    client.is_connected = Mock(return_value=True)
    client.is_user_authorized.return_value = True
    constructor = Mock(return_value=client)
    monkeypatch.setattr(telegram, "TelegramClient", constructor)
    transport = telegram.TelegramBackend.TGMUX.resolve()
    assert transport.uses_local_session
    db = tmp_path / "barabot.sqlite"
    migrate(db)
    cfg = SimpleNamespace(
        telegram=transport,
        scraper_session_path=session,
        api_id=123,
        api_hash="a" * 32,
        db_path=db,
        backfill_hours=0,
    )
    scraper = service.ScraperService(cfg, service.make_client(cfg), ingest=AsyncMock())

    async def scenario():
        client.disconnected = asyncio.get_running_loop().create_future()
        await scraper.start()
        stop = asyncio.Event()
        stop.set()
        await scraper.run_forever(stop)
        await scraper.stop()

    asyncio.run(scenario())
    constructor.assert_called_once_with(str(session), cfg.api_id, cfg.api_hash)
    client.connect.assert_awaited_once()
    client.is_user_authorized.assert_awaited_once()
    assert client.add_event_handler.call_count == 3
    client.disconnect.assert_awaited_once()


def test_reads_a_chat_as_soon_as_the_database_marks_it_joined(tmp_path):
    db = tmp_path / "barabot.sqlite"
    migrate(db)
    subscriptions.save(db, user_id=1, author="a", query="q", chats=["@flats"])
    cfg = SimpleNamespace(db_path=db)
    ingest = AsyncMock()
    scraper = service.ScraperService(cfg, AsyncMock(), ingest=ingest)

    def message(chat_id):
        msg = types.Message(id=7, peer_id=types.PeerChannel(-chat_id - 1000000000000), message="сдаю", date=None)
        return SimpleNamespace(message=msg)

    async def scenario():
        await scraper._on_message(message(-1000000000111))  # not joined yet
        conn = connect(db)
        with conn:
            conn.execute("UPDATE chats SET status = 'joined_scraper', chat_id = -1000000000111")
        conn.close()
        await scraper._on_message(message(-1000000000111))
        await scraper._on_message(message(-1000000000999))  # a chat no subscription names

    asyncio.run(scenario())
    assert [call.args[0].chat_id for call in ingest.save_message.await_args_list] == [-1000000000111]


def test_empty_document_is_described_without_crashing():
    media = types.MessageMediaDocument(document=types.DocumentEmpty(id=7))

    assert service.describe_media(media) == [{"type": "MessageMediaDocument"}]


def test_history_puller_reads_back_to_backfill_hours_and_marks_the_chat(tmp_path):
    from datetime import UTC, datetime, timedelta

    db = tmp_path / "barabot.sqlite"
    migrate(db)
    conn = connect(db)
    with conn:
        conn.execute(
            "INSERT INTO chats (kind, value, chat_id, status) VALUES ('id', '-1000000000111', -1000000000111, 'joined_scraper')"
        )
    conn.close()
    now = datetime.now(UTC)

    def message(msg_id, hours_ago):
        return types.Message(
            id=msg_id, peer_id=types.PeerChannel(111), message=f"post {msg_id}", date=now - timedelta(hours=hours_ago)
        )

    class Client:
        def __init__(self, fail=False):
            self.fail = fail

        async def iter_messages(self, chat_id):
            assert chat_id == -1000000000111
            for msg in (message(3, 1), message(2, 5), message(1, 30)):
                if self.fail:
                    raise RuntimeError("FLOOD")
                yield msg

    def history_at():
        conn = connect(db)
        try:
            return conn.execute("SELECT history_at FROM chats").fetchone()[0]
        finally:
            conn.close()

    cfg = SimpleNamespace(db_path=db, backfill_hours=24)
    ingest = AsyncMock()
    failed = service.HistoryPuller(cfg, Client(fail=True), ingest, None)  # pyright: ignore[reportArgumentType]
    assert asyncio.run(failed.pull(-1000000000111)) == 0
    assert history_at() is None

    puller = service.HistoryPuller(cfg, Client(), ingest, None)  # pyright: ignore[reportArgumentType]
    assert asyncio.run(puller.pull(-1000000000111)) == 2
    assert [call.args[0].msg_id for call in ingest.save_message.await_args_list] == [3, 2]
    assert history_at() is not None
