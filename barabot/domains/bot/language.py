"""The language the bot writes to each user in, English or Russian, in `bot_language`.

Until the user picks one with /lang, it follows their Telegram app:
Telegram sends a bot the user's `lang_code` with every message, and
`seen` records it. A code starting with "ru" means Russian, anything
else English. After /lang the choice sticks and `seen` leaves it alone.

Messages that answer nothing the user sent, match notifications and the
MCP welcome, read the stored language. A user the bot never heard from
gets English.

Blocking; call through `asyncio.to_thread` from async code.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Literal

from barabot.core.db import connect, transaction

Lang = Literal["en", "ru"]
LANGS: tuple[Lang, ...] = ("en", "ru")
DEFAULT: Lang = "en"


def from_telegram(lang_code: str | None) -> Lang:
    """The bot language for a Telegram `lang_code` such as "ru" or "en-US"."""
    return "ru" if lang_code and lang_code.lower().split("-")[0] == "ru" else DEFAULT


_NAMES: dict[str, Lang] = {"en": "en", "english": "en", "ru": "ru", "russian": "ru", "русский": "ru"}


def parse(text: str) -> Lang | None:
    """The language a /lang argument or button names, or None."""
    return _NAMES.get(text.strip().lower())


def read(conn: sqlite3.Connection, user_id: int) -> Lang:
    row = conn.execute("SELECT lang FROM bot_language WHERE user_id = ?", (user_id,)).fetchone()
    return row["lang"] if row else DEFAULT


def get(db_path: Path, user_id: int) -> Lang:
    conn = connect(db_path)
    try:
        return read(conn, user_id)
    finally:
        conn.close()


def seen(db_path: Path, user_id: int, lang_code: str | None) -> tuple[Lang, bool]:
    """Follow the Telegram language of a message the user sent, unless they chose one.

    Returns the user's language and whether it changed. Telegram may leave
    `lang_code` out; then nothing changes.
    """
    conn = connect(db_path)
    try:
        with transaction(conn):
            row = conn.execute("SELECT lang, chosen FROM bot_language WHERE user_id = ?", (user_id,)).fetchone()
            before: Lang = row["lang"] if row else DEFAULT
            if lang_code is None or (row is not None and row["chosen"]):
                return before, False
            lang = from_telegram(lang_code)
            if row is None or lang != before:
                _put(conn, user_id, lang, chosen=False)
            return lang, lang != before
    finally:
        conn.close()


def choose(db_path: Path, user_id: int, lang: Lang) -> None:
    """/lang: the user's own choice, which their Telegram language no longer overrides."""
    conn = connect(db_path)
    try:
        with transaction(conn):
            _put(conn, user_id, lang, chosen=True)
    finally:
        conn.close()


def _put(conn: sqlite3.Connection, user_id: int, lang: Lang, *, chosen: bool) -> None:
    conn.execute(
        "INSERT INTO bot_language (user_id, lang, chosen) VALUES (?, ?, ?) ON CONFLICT (user_id) DO UPDATE SET "
        "lang = excluded.lang, chosen = excluded.chosen, updated_at = datetime('now')",
        (user_id, lang, int(chosen)),
    )
