import asyncio
from datetime import UTC, datetime, timedelta

from dbos import DBOS, SetEnqueueOptions, SetWorkflowID

from barabot.core import durable

QUEUE = "pruner_test_queue"


@DBOS.workflow()
async def finish(value: int) -> int:
    return value


@DBOS.workflow()
async def wait_a_while() -> str:
    await DBOS.sleep_async(3600)
    return "done"


def test_deletes_finished_workflows_and_keeps_unfinished_ones(tmp_path):
    async def main():
        durable.launch(tmp_path / "dbos.sqlite")
        try:
            queue = await DBOS.register_queue_async(QUEUE, polling_interval_sec=0.05)
            for i in range(3):
                with SetWorkflowID(f"done:{i}"):
                    await (await DBOS.start_workflow_async(finish, i)).get_result()
            with SetWorkflowID("delayed"), SetEnqueueOptions(delay_seconds=3600):
                await queue.enqueue_async(finish, 9)
            with SetWorkflowID("sleeping"):
                await DBOS.start_workflow_async(wait_a_while)

            pruner = durable.WorkflowPruner(keep=timedelta(days=7))
            assert await pruner.prune() == 0  # all of them are newer than a week
            later = datetime.now(UTC) + timedelta(days=8)
            assert await pruner.prune(now=later) == 3

            left = {w.workflow_id for w in await DBOS.list_workflows_async(load_input=False, load_output=False)}
            assert left == {"delayed", "sleeping"}
            # Cancelling a deleted run, as an edit to an old listing does, is a no-op.
            await DBOS.cancel_workflow_async("done:0", cancel_children=True)
        finally:
            durable.shutdown()

    asyncio.run(main())
