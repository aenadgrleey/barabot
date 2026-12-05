"""New users, announced at NOTICE so the line reaches Telegram through aenaut-notify.

`events.insert` adds a `users` row with a person's first event on any
surface. Every interval this service counts the rows nobody was told
about, logs one line and marks them. A burst of arrivals makes one
message, a quiet period makes none. The mark lives in the table, so a
restart neither repeats an arrival nor loses one that was waiting.

The line names the surface each person came through, from their first
event, and ends with the total. The total also keeps two lines from
reading the same: aenaut-notify drops a repeated text for an hour.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from pathlib import Path

from barabot.core.db import connect, transaction
from barabot.core.logs import notice

log = logging.getLogger(__name__)

INTERVAL_SECONDS = 300.0


class NewUsersReporter:
    def __init__(self, db_path: Path, *, interval_seconds: float = INTERVAL_SECONDS) -> None:
        self._db_path = db_path
        self._interval = interval_seconds

    async def start(self) -> None:
        pass

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._interval)
            except TimeoutError:
                try:
                    await asyncio.to_thread(self.report)
                except Exception:
                    log.exception("Could not report new users")

    async def stop(self) -> None:
        pass

    def report(self) -> str | None:
        """Log who came since the last report and mark them announced. None when nobody came."""
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                surfaces = Counter(
                    row["surface"]
                    for row in conn.execute(
                        "SELECT (SELECT surface FROM events e WHERE e.user_id = u.user_id ORDER BY e.id LIMIT 1) "
                        "AS surface FROM users u WHERE u.announced_at IS NULL"
                    )
                )
                if not surfaces:
                    return None
                conn.execute(
                    "UPDATE users SET announced_at = strftime('%Y-%m-%d %H:%M:%f', 'now') WHERE announced_at IS NULL"
                )
                total = conn.execute("SELECT count(*) FROM users").fetchone()[0]
                through = ", ".join(f"{surface} {count}" for surface, count in sorted(surfaces.items()))
                text = f"{sum(surfaces.values())} new user(s): {through}; {total} in total"
                # Logged before the commit: a crash here repeats the line after the restart instead of losing it.
                notice(log, "%s", text)
        finally:
            conn.close()
        return text
