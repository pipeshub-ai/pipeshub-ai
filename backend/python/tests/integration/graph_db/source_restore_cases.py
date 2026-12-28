"""Marking a custom source after a restore and opening it again, on whichever store the caller's harness holds, with the
real access writes and the real collection rules."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import PermissionModel
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.custom_source import restore
from app.connectors.sources.custom_source.connector import settle_sources
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from tests.integration.graph_db.ingest_rows_contract import Harness

LOG = logging.getLogger("source-restore-it")


async def _mark(h: Harness, monkeypatch: pytest.MonkeyPatch, not_finished: list[str] | None = None) -> list[str]:
    async def own_org_only(_graph, _job, work, _logger, **_kw) -> list[str]:
        # The test database is shared: the run visits only this test's organization.
        with h.scope(h.org):
            try:
                await work(h.org)
            except Exception:
                return [h.org]
        return []

    monkeypatch.setattr(restore, "for_each_org", own_org_only)
    return await restore.mark_restored(h.provider, lambda org: _processor(h, org), not_finished)


async def _processor(h: Harness, org: str) -> DataSourceEntitiesProcessor:
    processor = DataSourceEntitiesProcessor(LOG, GraphDataStore(LOG, h.provider), InMemoryConfigService())
    processor.org_id = org
    return processor


async def _open(h: Harness, connector: str) -> None:
    with h.scope(h.org):
        await restore.open_source(h.provider, await _processor(h, h.org), h.org, connector, rows=h.store)


async def a_restored_source_is_closed_and_opens_again(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    client = {"ingestCredentials": ["ingest-1"], "orgGrantsAllowed": True}
    source = await h.source(**client)
    theirs = await h.source(h.other_org, **client)
    untouched = await h.app(h.other_org, theirs)

    for _ in range(2):  # a run repeated after a failure closes it just the same
        assert await _mark(h, monkeypatch) == []
        app = await h.app(h.org, source)
        assert app["resyncRequired"] is True
        assert app["restoreId"]
        assert app["ingestCredentials"] == []
        assert app["orgGrantsAllowed"] is False
        assert app["closedForResync"] is True
        assert app["resyncReason"] == "restore"
        assert app["accessLimit"] == "NONE"
        assert not app.get("accessCheckPending")
    assert await h.app(h.other_org, theirs) == untouched

    await _open(h, source)
    app = await h.app(h.org, source)
    assert not app.get("resyncRequired")
    assert not app.get("closedForResync")
    assert not app.get("resyncReason")
    assert not app.get("accessLimit")
    assert app["ingestCredentials"] == [], "a client gets a new credential; an old one never works again"


async def a_source_closed_for_good_is_never_opened_by_a_restore(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    source = await h.source(accessLimit="NONE")

    assert await _mark(h, monkeypatch) == []
    app = await h.app(h.org, source)
    assert app["resyncRequired"] is True
    assert app["closedForResync"] is False

    await _open(h, source)
    app = await h.app(h.org, source)
    assert app["accessLimit"] == "NONE"
    assert not app.get("resyncRequired")


async def a_source_that_cannot_be_closed_keeps_no_other_one_from_its_turn(
    h: Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = {"ingestCredentials": ["ingest-1"], "orgGrantsAllowed": True}
    sources = [await h.source(**client), await h.source(**client)]
    close = DataSourceEntitiesProcessor.close_for_resync
    broken: list[str] = []

    async def first_one_fails(processor: DataSourceEntitiesProcessor, connector_id: str, marks: dict) -> bool:
        if not broken:
            broken.append(connector_id)
        if connector_id == broken[0]:
            raise ConnectionError("the store did not answer")
        return await close(processor, connector_id, marks)

    limit = DataSourceEntitiesProcessor.set_access_limit

    async def and_so_does_the_limit_alone(processor: DataSourceEntitiesProcessor, connector_id: str, value: str) -> None:
        if connector_id == broken[0]:
            raise ConnectionError("the store did not answer")
        await limit(processor, connector_id, value)

    not_finished: list[str] = []
    with monkeypatch.context() as m:
        m.setattr(DataSourceEntitiesProcessor, "set_access_limit", and_so_does_the_limit_alone)
        m.setattr(DataSourceEntitiesProcessor, "close_for_resync", first_one_fails)
        assert await _mark(h, monkeypatch, not_finished) == [h.org]

    assert not_finished == [f"{h.org}/{broken[0]}"]
    for source in sources:
        app = await h.app(h.org, source)
        assert (app.get("accessLimit"), bool(app.get("resyncRequired"))) == (
            (None, False) if source == broken[0] else ("NONE", True))

    assert await _mark(h, monkeypatch) == []
    for source in sources:
        assert (await h.app(h.org, source))["accessLimit"] == "NONE"
        await _open(h, source)
        assert not (await h.app(h.org, source)).get("accessLimit")


async def _start_up(h: Harness, source: str) -> None:
    with h.scope(h.org):
        assert await settle_sources(await _processor(h, h.org), h.provider, h.org, [await h.app(h.org, source)]) == []


async def _nobody_reads(h: Harness, source: str) -> None:
    app = await h.app(h.org, source)
    assert (app["accessLimit"], app["resyncRequired"], app["resyncReason"], app.get("accessCheckPending")) == (
        "NONE", True, "restore", None)
    assert (app["ingestCredentials"], app["orgGrantsAllowed"]) == ([], False)


async def a_source_whose_reason_cannot_be_stored_is_closed_all_the_same_until_it_is(
    h: Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = {"ingestCredentials": ["ingest-1"], "orgGrantsAllowed": True}
    sources = [await h.source(**client), await h.source(**client)]
    write = h.provider.update_node_fields_if_match
    broken: list[str] = []

    async def the_first_mark_is_refused(key: str, collection: str, updates: dict, *args: object, **kwargs: object) -> bool:
        if "restoreId" in updates:
            if not broken:
                broken.append(key)
            if key == broken[0]:
                raise ConnectionError("the store refused the write")
        return await write(key, collection, updates, *args, **kwargs)

    not_finished: list[str] = []
    with monkeypatch.context() as m:
        m.setattr(h.provider, "update_node_fields_if_match", the_first_mark_is_refused)
        assert await _mark(h, monkeypatch, not_finished) == [h.org]

    assert not_finished == [f"{h.org}/{broken[0]}"]
    for source in sources:
        await _start_up(h, source)
        if source != broken[0]:
            await _nobody_reads(h, source)
    app = await h.app(h.org, broken[0])
    assert (app["accessLimit"], app.get("accessCheckPending"), bool(app.get("resyncRequired"))) == ("NONE", None, False)
    with pytest.raises(restore.NotOpened):
        await _open(h, broken[0])

    assert await _mark(h, monkeypatch) == []
    for source in sources:
        await _start_up(h, source)
        await _nobody_reads(h, source)
        await _open(h, source)
        assert not (await h.app(h.org, source)).get("accessLimit")


class _Stopped(BaseException):
    """The process is gone: no handler runs what would have come next."""


async def a_stop_between_the_refused_write_and_the_fallback_leaves_the_rerun_to_close_it(
    h: Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = await h.source()

    async def refused_then_stopped(_processor: object, _id: str, marks: dict) -> bool:
        if "restoreId" in marks:
            raise ConnectionError("the store refused the write")
        raise _Stopped

    with monkeypatch.context() as m:
        m.setattr(DataSourceEntitiesProcessor, "close_for_resync", refused_then_stopped)
        with pytest.raises(_Stopped):
            await _mark(h, monkeypatch)

    await _start_up(h, source)
    # Nothing was written, so it is as it was restored; the command did not end without an error.
    assert not (await h.app(h.org, source)).get("accessLimit")
    with pytest.raises(restore.NotOpened):
        await _open(h, source)

    assert await _mark(h, monkeypatch) == []
    await _start_up(h, source)
    await _nobody_reads(h, source)


async def a_stop_right_after_the_write_leaves_the_source_closed_through_start_up(
    h: Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = await h.source()

    async def stops(*_args: object, **_kwargs: object) -> None:
        raise ConnectionError("stopped after the write")

    with monkeypatch.context() as m:
        m.setattr(h.provider, "kh_scope_mark_changed", stops)
        assert await _mark(h, monkeypatch) == [h.org]

    await _start_up(h, source)
    await _nobody_reads(h, source)


async def start_up_leaves_a_closed_source_it_does_not_know_the_reason_of(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    unknown = await h.source(accessLimit="NONE")
    other = await h.source(accessLimit="NONE", accessCheckPending=True, resyncReason="another")
    closed = await h.source(accessLimit="NONE", accessCheckPending=True, closedForResync=True)
    for source in (unknown, other, closed):
        await _start_up(h, source)
        assert (await h.app(h.org, source))["accessLimit"] == "NONE"
        processor = await _processor(h, h.org)
        with h.scope(h.org):
            assert not await processor.reopen_after_check(source, PermissionModel.RECORD_LEVEL, only_unshared=False)


# ``_start_up`` is what the connector service does with a source when it starts.
CASES = [
    a_restored_source_is_closed_and_opens_again, a_source_closed_for_good_is_never_opened_by_a_restore,
    a_source_that_cannot_be_closed_keeps_no_other_one_from_its_turn,
    a_source_whose_reason_cannot_be_stored_is_closed_all_the_same_until_it_is,
    a_stop_right_after_the_write_leaves_the_source_closed_through_start_up,
    a_stop_between_the_refused_write_and_the_fallback_leaves_the_rerun_to_close_it,
    start_up_leaves_a_closed_source_it_does_not_know_the_reason_of,
]
