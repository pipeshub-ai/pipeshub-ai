"""An item deleted and sent again, with the same text, while its first run is still going. The record under the id is a new
one: the run of the deleted one finishes nothing on it, whatever it did to the points, and the new one's own run still
indexes it."""
from __future__ import annotations

import contextvars
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import EventTypes
from app.core.org_context import for_org
from app.exceptions.indexing_exceptions import SupersededRun
from app.modules.indexing import run_copy
from app.modules.indexing.connector_off_events import (
    already_indexed,
    begin_run_revision,
)
from app.modules.indexing.replaced_content import write_end
from app.modules.transformers.sink_orchestrator import SinkOrchestrator
from tests.integration.graph_db.test_custom_source_doors import (
    d,  # noqa: F401 - the fixture
)
from tests.integration.graph_db.test_custom_source_old_text import (  # noqa: F401 - p: the fixture
    Pushed,
    access,
    logger,
    p,
)
from tests.integration.graph_db.test_custom_source_push_routes import (
    source,  # noqa: F401 - the fixture
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


class FirstRun:
    """The run of an item's new record: what it read when it began, and the write that ends it later."""

    def __init__(self, p: Pushed, record: dict) -> None:  # noqa: F811
        self.p, self.read, self.key = p, record, p.id("late")
        self.context = contextvars.copy_context()
        self.context.run(begin_run_revision, {**record, "_key": self.key})
        self.context.run(run_copy.begin, self.key, record)
        self.sink = SinkOrchestrator(MagicMock(), MagicMock(), MagicMock(), p.provider, logger, MagicMock())
        self.sink.release_abandoned_virtual_record = AsyncMock()
        self.sink._tell_record_indexed = AsyncMock()

    def _enter(self) -> None:
        for variable, value in self.context.items():
            variable.set(value)

    async def ends(self) -> bool:
        record = SimpleNamespace(
            id=self.key, virtual_record_id=f"first-{self.key}", connector_name=self.read["connectorName"],
            connector_id=self.p.world.conn, external_record_group_id=None, org_id=self.p.world.org,
            external_revision_id=self.read["externalRevisionId"], is_vlm_ocr_processed=False,
        )
        self._enter()
        with for_org(self.p.world.org, job="quick-restore-test"), patch(
            "app.modules.transformers.sink_orchestrator.notify_record_indexed", AsyncMock(),
        ):
            return await self.sink._update_indexing_status(SimpleNamespace(record=record, settings={}, indexed_at_ms=None))

    async def fails(self) -> bool:
        self._enter()
        with for_org(self.p.world.org, job="quick-restore-test"):
            return await write_end(self.p.provider, self.key, {"indexingStatus": "FAILED", "reason": "unreadable"})


async def _pushed(p: Pushed, version: int, **more: object) -> None:  # noqa: F811
    await p.item(version, "the same text", id="late", container="box", access=access(version, "ann"), **more)


async def _started(p: Pushed) -> FirstRun:  # noqa: F811
    await _pushed(p, 1)
    return FirstRun(p, await p.record("late"))


async def _sent_again(p: Pushed) -> dict:  # noqa: F811
    await p.send("/delete", deletes=[{"entity": "item", "id": "late", "version": 2}])
    assert await p.record("late") is None
    await _pushed(p, 3, restoreOf=2)
    record = await p.record("late")
    assert record is not None and record["indexingStatus"] != "COMPLETED"
    return record


async def test_the_run_of_the_deleted_item_does_not_finish_the_one_sent_again(p: Pushed) -> None:  # noqa: F811
    run = await _started(p)
    again = await _sent_again(p)
    assert again["externalRevisionId"] == run.read["externalRevisionId"], "the same text has the same revision"

    with pytest.raises(SupersededRun):
        await run.ends()

    run.sink.release_abandoned_virtual_record.assert_awaited_once_with(p.world.org, f"first-{p.id('late')}")
    stored = await p.record("late")
    assert stored["indexingStatus"] == again["indexingStatus"]
    assert not stored.get("virtualRecordId")
    assert not already_indexed(EventTypes.NEW_RECORD.value, {}, stored), "the new record's own run is skipped"


async def test_nor_does_its_failure(p: Pushed) -> None:  # noqa: F811
    run = await _started(p)
    again = await _sent_again(p)

    assert not await run.fails()

    assert (await p.record("late"))["indexingStatus"] == again["indexingStatus"]


async def test_a_run_of_an_item_that_stayed_finishes_it(p: Pushed) -> None:  # noqa: F811
    run = await _started(p)
    await _pushed(p, 2)  # the same text again: the same record

    assert await run.ends()

    stored = await p.record("late")
    assert (stored["indexingStatus"], stored["virtualRecordId"]) == ("COMPLETED", f"first-{p.id('late')}")
    assert await p.world.readers(p.id("late")) == {"ann"}
    assert (await p.provider.get_document(p.id("late"), C.RECORDS.value))["createdAtTimestamp"] == run.read["createdAtTimestamp"]
