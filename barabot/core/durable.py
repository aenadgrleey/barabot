"""DBOS lifecycle: workflow state lives in data/dbos.sqlite.

DBOS is process-global. `launch` must run before any service starts so
the scraper can enqueue from its first event, and `shutdown` runs after
every service has stopped.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from dbos import DBOS, DBOSConfig
from dbos._error import DBOSAwaitedWorkflowCancelledError

log = logging.getLogger(__name__)


class _CancelNoise(logging.Filter):
    """Drop the WARNING and ERROR traceback DBOS logs on every cancel.

    Cancelling a running workflow is how the debounce works, so these
    fire on every edit that lands while a listing is processing.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info and isinstance(record.exc_info[1], DBOSAwaitedWorkflowCancelledError):
            return False
        return "is no longer owned by this execution" not in record.getMessage()


def launch(system_db: Path, *, log_level: str = "WARNING") -> None:
    system_db.parent.mkdir(parents=True, exist_ok=True)
    config: DBOSConfig = {
        "name": "barabot",
        "system_database_url": f"sqlite:///{system_db}",
        "log_level": log_level,
    }
    dbos_log = logging.getLogger("dbos")
    if not any(isinstance(f, _CancelNoise) for f in dbos_log.filters):
        dbos_log.addFilter(_CancelNoise())
    DBOS(config=config)
    DBOS.launch()


def shutdown() -> None:
    DBOS.destroy(workflow_completion_timeout_sec=0)


# Finished runs, kept for a week for debugging.
KEEP_WORKFLOWS = timedelta(days=7)
PRUNE_INTERVAL_SECONDS = 3600.0
_FINISHED = ["SUCCESS", "CANCELLED", "ERROR"]
_BATCH = 1000


class WorkflowPruner:
    """Delete finished DBOS workflows older than KEEP_WORKFLOWS.

    DBOS keeps every workflow with its input, output and step results
    forever. On prod that is about 8,500 runs a day; over a third of them are
    cancelled, because every listing edit cancels the run of the previous
    revision.

    The history is safe to delete because no workflow ID is used twice.
    Listing runs are named after the revision, and ingest bumps the
    revision before each schedule; notify runs share that revision.
    Cancelling `rev - 1` after its row was deleted updates nothing.
    Pending and enqueued runs are never deleted, so recovery after a
    restart still finds them.

    SQLite reuses the freed pages: the file stops growing but does not
    shrink until a VACUUM.
    """

    def __init__(self, *, keep: timedelta = KEEP_WORKFLOWS, interval_seconds: float = PRUNE_INTERVAL_SECONDS) -> None:
        self._keep = keep
        self._interval = interval_seconds

    async def start(self) -> None:
        pass

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.prune(stop=stop)
            except Exception:
                log.exception("Could not delete old workflows")
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._interval)
            except TimeoutError:
                pass

    async def stop(self) -> None:
        pass

    async def prune(self, *, now: datetime | None = None, stop: asyncio.Event | None = None) -> int:
        """Delete finished workflows completed before the keep window; return how many."""
        cutoff = ((now or datetime.now(UTC)) - self._keep).isoformat()
        deleted = 0
        while stop is None or not stop.is_set():
            old = await DBOS.list_workflows_async(
                status=_FINISHED,
                completed_before=cutoff,
                limit=_BATCH,
                load_input=False,
                load_output=False,
            )
            if not old:
                break
            await DBOS.delete_workflows_async([w.workflow_id for w in old])
            deleted += len(old)
        if deleted:
            log.info("Deleted %d finished workflow(s) older than %s", deleted, self._keep)
        return deleted
