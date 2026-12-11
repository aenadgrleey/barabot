from types import SimpleNamespace

from barabot.__main__ import _announce_start
from barabot.core.db import connect, migrate
from barabot.core.logs import NOTICE
from barabot.domains.budget import JEV, SUBQ, Budget


def test_start_counts_the_chats_the_scraper_reads(tmp_path, caplog):
    db = tmp_path / "barabot.sqlite"
    migrate(db)
    conn = connect(db)
    conn.execute(
        "INSERT INTO chats (kind, value, chat_id, status) VALUES "
        "('id', '-1001', -1001, 'joined_scraper'), ('username', 'flats', -1002, 'joined_scraper'), "
        "('username', 'bikes', -1003, 'pending'), ('list', 'slug', NULL, 'expanded')"
    )
    conn.close()
    cfg = SimpleNamespace(db_path=db, decider=SimpleNamespace(name="jev", model=None))
    with caplog.at_level(NOTICE):
        _announce_start(cfg, Budget(db, active=JEV, limit_usd=None, prices={JEV: 1.0}))
    # -1001 and -1002 are joined; the pending chat and the folder are not read
    assert "watching 2 chat(s)" in caplog.text


def test_spend_command_prints_the_ledger_through_the_budget(tmp_path, monkeypatch, capsys):
    import argparse

    from barabot import __main__ as entry

    db = tmp_path / "barabot.sqlite"
    migrate(db)
    conn = connect(db)
    sub = conn.execute("INSERT INTO subscriptions (user_id, author, query) VALUES (42, 'a', 'q') RETURNING id")
    sub_id = sub.fetchone()["id"]
    conn.close()
    cfg = SimpleNamespace(db_path=db, budget_usd=1.0, decider=SimpleNamespace(name="subq"))
    monkeypatch.setattr(entry, "_load_config_or_exit", lambda: cfg)
    entry._build_budget(cfg).record_request(
        source=SUBQ, subscription_ids=[sub_id], round=1, questions=1, photos=0, input_tokens=5_000_000, output_tokens=0
    )
    assert entry._spend_command(argparse.Namespace(days=7)) == 0
    out = capsys.readouterr().out
    # SubQ Snap's own price: 5 million tokens at $0.04
    assert "total $0.2000\n  jev $0.0000\n  subq $0.2000 of $1.00, active\n" in out
    assert "42  $0.2000  1 request(s)" in out


def test_subscription_preview_prints_what_would_have_matched_and_sends_nothing(tmp_path, monkeypatch, capsys):
    from datetime import UTC, datetime, timedelta

    from barabot import __main__ as entry
    from barabot.domains.bot import subscriptions

    db = tmp_path / "barabot.sqlite"
    migrate(db)
    sub = subscriptions.save(db, user_id=42, author="сдаёт", query="квартира", chats=["@flats"]).id
    date = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0).isoformat()
    conn = connect(db)
    conn.execute("UPDATE chats SET status = 'joined_scraper', chat_id = -1001, history_at = datetime('now')")
    conn.execute("INSERT INTO messages (chat_id, msg_id, date, text) VALUES (-1001, 7, ?, 'Сдаю квартиру')", (date,))
    conn.execute(
        "INSERT INTO listings (chat_id, album, ref, rev, text, media, version, decided_version) "
        "VALUES (-1001, 0, 7, 1, 'Сдаю квартиру', '[]', 1, 1)"
    )
    conn.close()
    cfg = SimpleNamespace(
        db_path=db,
        media_dir=tmp_path / "media",
        budget_usd=None,
        decider=SimpleNamespace(name="mock", model=None, api_key=""),
    )
    monkeypatch.setattr(entry, "_load_config_or_exit", lambda: cfg)

    assert entry.main(["subscription", "preview", str(sub), "--hours", "6"]) == 0

    out = capsys.readouterr().out
    assert "@flats (?): joined_scraper, history full" in out
    assert "checked 1 of 1, 1 matched, 0 failed" in out
    assert "MATCH" in out and "https://t.me/flats/7" in out
    conn = connect(db)
    assert conn.execute("SELECT count(*) FROM matches").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 0
    conn.close()
    assert entry.main(["subscription", "preview", "999"]) == 1


def test_agent_ask_parses_the_user_the_text_and_the_flags(monkeypatch):
    import barabot.__main__ as main_module

    seen = []

    async def fake_ask(args):
        seen.append((args.user, args.text, args.new, args.wait))
        return 0

    monkeypatch.setattr(main_module, "_agent_ask", fake_ask)
    assert main_module.main(["agent", "ask", "--user", "42", "--new", "what am I subscribed to?"]) == 0
    assert seen == [(42, "what am I subscribed to?", True, 90.0)]


def test_agent_ask_never_sends_a_bot_message():
    import asyncio

    import pytest

    from barabot.__main__ import _CliBot

    with pytest.raises(RuntimeError, match="sends no bot messages"):
        asyncio.run(_CliBot().send(42, "hi"))
