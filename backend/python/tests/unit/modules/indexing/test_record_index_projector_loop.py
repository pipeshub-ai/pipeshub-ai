"""The indexing service's start of the record-index projector: off, it reads and waits for nothing; on, it starts only for a
store that serves a reader and accepted its collection."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.indexing import record_index_projector_loop as loop_module
from app.modules.record_index import projector as projector_module
from app.services.graph_db import attr_rev
from app.services.vector_db.record_index import StartupCheck
from tests.unit.modules.record_index.test_projector import CountingWriter


@pytest.mark.parametrize(("attr_rev_on", "v2_on"), [(False, True), (True, False), (False, False)])
async def test_with_either_switch_off_the_service_reads_nothing_and_does_not_wait(
        monkeypatch: pytest.MonkeyPatch, attr_rev_on: bool, v2_on: bool) -> None:
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", attr_rev_on)
    monkeypatch.setattr(projector_module, "RECORD_INDEX_V2_WRITE", v2_on)
    container, graph, orgs, sleep = MagicMock(), MagicMock(), AsyncMock(), AsyncMock()
    resolve = AsyncMock()
    monkeypatch.setattr(loop_module, "_resolve_indexing_pipeline", resolve)
    await loop_module.run_record_index_projector_loop(container, graph, orgs, sleep=sleep)
    assert container.mock_calls == [] and graph.mock_calls == [] and orgs.await_count == 0
    assert sleep.await_count == 0 and resolve.await_count == 0


def _on(monkeypatch: pytest.MonkeyPatch, writer: CountingWriter) -> None:
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    monkeypatch.setattr(projector_module, "RECORD_INDEX_V2_WRITE", True)
    pipeline = SimpleNamespace(vector_db_service=SimpleNamespace(record_index_writer=lambda: writer))
    monkeypatch.setattr(loop_module, "_resolve_indexing_pipeline", AsyncMock(return_value=pipeline))


async def test_a_store_with_no_reader_gets_no_collection_and_no_projector(monkeypatch: pytest.MonkeyPatch) -> None:
    writer = CountingWriter()
    writer.reader = False
    _on(monkeypatch, writer)
    graph, orgs = MagicMock(), AsyncMock(return_value=["o1"])
    await loop_module.run_record_index_projector_loop(MagicMock(), graph, orgs, sleep=AsyncMock())
    assert writer.ensured == 0 and orgs.await_count == 0 and graph.mock_calls == []


async def test_a_store_that_refused_its_collection_gets_no_projector(monkeypatch: pytest.MonkeyPatch) -> None:
    writer = CountingWriter()
    writer.startup = StartupCheck(ok=False, reason="refused")
    _on(monkeypatch, writer)
    graph, orgs = MagicMock(), AsyncMock(return_value=["o1"])
    await loop_module.run_record_index_projector_loop(MagicMock(), graph, orgs, sleep=AsyncMock())
    assert writer.ensured == 1 and orgs.await_count == 0 and graph.mock_calls == []


async def test_a_pipeline_that_does_not_resolve_at_first_is_asked_for_again(monkeypatch: pytest.MonkeyPatch) -> None:
    writer = CountingWriter()
    writer.reader = False
    _on(monkeypatch, writer)
    pipeline = await loop_module._resolve_indexing_pipeline(MagicMock())
    resolve = AsyncMock(side_effect=[None, None, pipeline])
    monkeypatch.setattr(loop_module, "_resolve_indexing_pipeline", resolve)
    sleep = AsyncMock()
    await loop_module.run_record_index_projector_loop(MagicMock(), MagicMock(), AsyncMock(), sleep=sleep)
    assert resolve.await_count == 3
    assert [c.args[0] for c in sleep.await_args_list] == [
        loop_module.STARTUP_DELAY_SECONDS, loop_module.RESOLVE_RETRY_SECONDS, loop_module.RESOLVE_RETRY_SECONDS]
    assert writer.ensured == 0
