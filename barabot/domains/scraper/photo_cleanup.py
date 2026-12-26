"""Delete old listing photos so the media directory stops filling the disk.

Listing photos are only read while a listing is decided: right after
ingest, and again when backfill re-reads the last BACKFILL_HOURS of a
chat. Past that window nothing opens the file. Prod gains about 180 MB
of photos a day, so this service deletes files older than KEEP, or the
backfill window if it is longer.

The database keeps every message's chat_id, msg_id and photo file name,
so a deleted photo can be fetched from Telegram again. The downloader
does that by itself when backfill meets a message whose file is gone.

Chat avatars live in the chat-photos subdirectory, which the Mini App
serves. Only regular files directly under the media directory are
deleted, so the avatars stay.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from pathlib import Path

log = logging.getLogger(__name__)

KEEP = timedelta(days=3)
INTERVAL_SECONDS = 3600.0
_SUFFIXES = (".jpg", ".jpg.part")


class PhotoCleaner:
    def __init__(
        self,
        media_dir: Path,
        *,
        backfill_hours: int,
        keep: timedelta = KEEP,
        interval_seconds: float = INTERVAL_SECONDS,
    ) -> None:
        self._media_dir = media_dir
        self._keep = max(keep, timedelta(hours=backfill_hours))
        self._interval = interval_seconds

    async def start(self) -> None:
        pass

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.to_thread(self.clean)
            except Exception:
                log.exception("Could not delete old listing photos")
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._interval)
            except TimeoutError:
                pass

    async def stop(self) -> None:
        pass

    def clean(self, *, now: float | None = None) -> int:
        """Delete listing photos last written before the keep window; return how many."""
        if not self._media_dir.is_dir():
            return 0
        cutoff = (time.time() if now is None else now) - self._keep.total_seconds()
        deleted = 0
        freed = 0
        for path in self._media_dir.iterdir():
            if not path.name.endswith(_SUFFIXES):
                continue
            try:
                stat = path.stat()
                if not path.is_file() or stat.st_mtime >= cutoff:
                    continue
                path.unlink()
            except FileNotFoundError:
                continue
            deleted += 1
            freed += stat.st_size
        if deleted:
            log.info("Deleted %d listing photo(s) older than %s, %.0f MB", deleted, self._keep, freed / 1048576)
        return deleted
