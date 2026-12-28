"""A delete the message broker did not take is sent by the clean-up run, over a real graph store.

Environment: NEO4J_IT_URI, ARANGO_IT_URL, PG_CORE_URL, as for the writer's tests.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.custom_source.cleanup import CustomSourceCleanupTask
from app.connectors.sources.custom_source.model import DeleteTarget
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import JanitorContext
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.graph_db.test_custom_source_writer import (
    Source,
    box,
    doc,
    s,  # noqa: F401 - one source over one store
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def _run(source: Source) -> None:
    container_store = GraphDataStore(logging.getLogger("test"), source.provider)

    async def data_store() -> GraphDataStore:
        return container_store

    task = CustomSourceCleanupTask()
    cursor: dict = {}
    now = get_epoch_timestamp_in_ms()
    while True:
        result = await task.run_batch(JanitorContext(
            app_container=SimpleNamespace(config_service=lambda: SimpleNamespace(), data_store=data_store), graph_provider=source.provider,
            config_service=SimpleNamespace(), raw_config_service=None, settings=None,
            task=SimpleNamespace(dry_run=False), cursor=cursor, attempts=AttemptLedger(TaskState(), now_ms=now),
            now_ms=now, logger=logging.getLogger("test"),
        ))
        if not result.more:
            if task._writer is not None:      # it sent something: with the store of the container, not one of its own
                assert task._writer._processor.data_store_provider is container_store
            return
        cursor = result.cursor


async def test_a_delete_the_broker_did_not_take_is_sent_once_by_the_clean_up_run(
    s: Source, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    pushed = await s.writer.apply(s.ctx, [box("box", "ann"), doc("doc", "ann")])
    assert [o.error for o in pushed] == [None, None], pushed
    record_id = s.id("item", "doc")
    await s.provider.batch_update_nodes(
        [{"_key": record_id, "id": record_id, "virtualRecordId": "vr-1"}], "records",
    )
    broker = s.processor.messaging_producer
    broker.send_messages.side_effect = lambda _topic, messages: [False] * len(messages)  # down
    await s.writer.delete(s.ctx, [DeleteTarget("item", "doc", 2)])
    assert await s.record("doc") is None
    assert (await s.row("item", "doc")).retry_at is not None, "the delete is owed"

    async def connected(self: DataSourceEntitiesProcessor, **_: object) -> None:
        self.messaging_producer = broker

    monkeypatch.setattr(DataSourceEntitiesProcessor, "initialize", connected)

    async def only_this_org(_: object) -> list[str]:
        return [s.org]  # the run walks every org of the store, which other tests share

    monkeypatch.setattr("app.connectors.sources.custom_source.cleanup.org_ids", only_this_org)
    await _run(s)  # still down: it stays owed
    assert (await s.row("item", "doc")).retry_at is not None

    broker.send_messages.reset_mock()
    broker.send_messages.side_effect = lambda _topic, messages: [True] * len(messages)
    await _run(s)
    await _run(s)

    batches = {call.args[0]: call.args[1] for call in broker.send_messages.await_args_list}
    assert len(batches) == len(broker.send_messages.await_args_list) == 2, "each once"
    [(_, title)] = batches["record-title-events"]
    assert (title["payload"]["eventType"], title["payload"]["recordId"]) == ("delete", record_id)
    [(_, event)] = batches["record-events"]
    assert event["eventType"] == "deleteRecord"
    assert (event["payload"]["recordId"], event["payload"]["virtualRecordId"]) == (record_id, "vr-1")
    assert (await s.row("item", "doc")).retry_at is None
