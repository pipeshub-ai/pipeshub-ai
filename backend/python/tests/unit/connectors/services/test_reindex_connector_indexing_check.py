"""Every reindex asks the connector which records its saved filters keep out of the index, before any status changes.

``AUTO_INDEX_OFF`` marks both a record waiting for "Manual index" and one a filter keeps out, so the status alone cannot
tell them apart: the connector's ``records_excluded_by_indexing_filters`` does. What it names is left as it is.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.registry.filters import FilterSettingsUnavailableError
from app.connectors.services import event_service as es
from app.connectors.services.event_service import EventService
from tests.unit.connectors.services.coordinator_stub import installed_stub

if TYPE_CHECKING:
    from collections.abc import Iterator

MODES = ["record", "record_group", "connector", "manual_index", "stage_by_field", "requeue"]


@pytest.fixture(autouse=True)
def stub_lease_manager() -> Iterator[object]:
    with installed_stub() as stub:
        yield stub


def _record(record_id: str, status: str) -> MagicMock:
    return MagicMock(
        id=record_id, is_placeholder=False, is_deleted=False, mime_type="text/plain", org_id="org1",
        connector_id="c1", indexing_status=status, reason=None,
    )


class _Connector:
    """Says ``excluded`` are kept out by its filters, or raises ``fails``; records what it is handed to publish."""

    REQUEUE_PARKED = False

    def __init__(self, excluded: set[str], fails: Exception | None = None) -> None:
        self.excluded, self.fails = excluded, fails
        self.asked: list[list[str]] = []
        self.reindex_records = AsyncMock()
        self.requeue_records = AsyncMock()
        self.data_entities_processor = MagicMock(reindex_existing_records=AsyncMock())

    async def records_excluded_by_indexing_filters(self, records: list) -> set[str]:
        self.asked.append([r.id for r in records])
        if self.fails is not None:
            raise self.fails
        return {r.id for r in records if r.id in self.excluded}


class _Unchecked:
    """A connector without the check: every record is reindexed, and nothing is asked."""

    REQUEUE_PARKED = False

    def __init__(self) -> None:
        self.reindex_records = AsyncMock()
        self.requeue_records = AsyncMock()
        self.data_entities_processor = MagicMock(reindex_existing_records=AsyncMock())


def _service(records: list) -> EventService:
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"_key": "c1", "status": "IDLE"})
    graph.update_indexing_status_for_record_ids = AsyncMock()
    for fetch in ("get_records_by_parent_record", "get_records_by_record_group", "get_records_by_status"):
        setattr(graph, fetch, AsyncMock(return_value=records))
    graph.get_record_content_revs = AsyncMock(side_effect=lambda ids, **_: dict.fromkeys(ids, "rev"))
    graph.get_typed_records_batch = AsyncMock(return_value={r.id: r for r in records})
    return EventService(MagicMock(spec=logging.Logger), MagicMock(), graph)


async def _reindex(service: EventService, connector: object, mode: str, ids: list[str]) -> None:
    if mode == "requeue":
        await service._requeue_records(connector, "c1", "org1", ids)
        return
    await service._run_reindex(
        connector=connector, connector_name="box", connector_id="c1", org_id="org1",
        record_id="folder" if mode == "record" else None,
        record_group_id="group" if mode == "record_group" else None,
        depth=-1 if mode in ("record", "record_group") else 0, user_key=None,
        status_filters=[ProgressStatus.AUTO_INDEX_OFF.value if mode == "manual_index" else ProgressStatus.QUEUED.value],
        stages=["classify"] if mode == "stage_by_field" else None,
    )


def _sent(connector: object) -> list[str]:
    calls = [
        *connector.reindex_records.await_args_list,
        *connector.requeue_records.await_args_list,
        *connector.data_entities_processor.reindex_existing_records.await_args_list,
    ]
    return sorted(r.id for call in calls for r in call.args[0])


def _status_writes(service: EventService) -> list[str]:
    return sorted(i for call in service.graph_provider.update_indexing_status_for_record_ids.await_args_list
                  for i in call.args[0])


@pytest.mark.parametrize("mode", MODES)
async def test_what_the_filters_keep_out_is_neither_sent_nor_reset(mode: str) -> None:
    status = ProgressStatus.AUTO_INDEX_OFF.value if mode == "manual_index" else ProgressStatus.QUEUED.value
    service = _service([_record("kept", status), _record("filtered", status)])
    connector = _Connector(excluded={"filtered"})

    await _reindex(service, connector, mode, ["kept", "filtered"])

    assert connector.asked == [["kept", "filtered"]]
    assert _sent(connector) == ["kept"]
    assert "filtered" not in _status_writes(service)


@pytest.mark.parametrize("mode", MODES)
async def test_a_failed_read_of_the_filters_stops_the_reindex_before_anything_changes(mode: str) -> None:
    service = _service([_record("a", ProgressStatus.QUEUED.value)])
    connector = _Connector(set(), fails=FilterSettingsUnavailableError("saved filters unreadable"))

    with pytest.raises(FilterSettingsUnavailableError):
        await _reindex(service, connector, mode, ["a"])

    assert _sent(connector) == [] and _status_writes(service) == []


@pytest.mark.parametrize("mode", MODES)
async def test_a_connector_without_the_check_reindexes_every_record(mode: str) -> None:
    status = ProgressStatus.AUTO_INDEX_OFF.value if mode == "manual_index" else ProgressStatus.QUEUED.value
    service = _service([_record("a", status), _record("b", status)])
    connector = _Unchecked()

    await _reindex(service, connector, mode, ["a", "b"])

    assert _sent(connector) == ["a", "b"]


ALL_MODES = [*MODES, "stage_by_state"]


async def _reindex_any(service: EventService, connector: object, mode: str, ids: list[str]) -> None:
    if mode != "stage_by_state":
        return await _reindex(service, connector, mode, ids)
    records = await service.graph_provider.get_typed_records_batch(ids)
    service.graph_provider.get_stage_states_with_records = AsyncMock(
        side_effect=[[(f"vr-{r}:rev:entities", [r]) for r in records]]
    )
    return await service._run_reindex(
        connector=connector, connector_name="box", connector_id="c1", org_id="org1", record_id=None,
        record_group_id=None, depth=0, user_key=None, status_filters=[ProgressStatus.FAILED.value],
        stages=["entities"],
    )


@pytest.mark.parametrize("mode", ALL_MODES)
async def test_every_mode_including_stage_by_state_asks_before_sending(mode: str) -> None:
    status = ProgressStatus.AUTO_INDEX_OFF.value if mode == "manual_index" else ProgressStatus.QUEUED.value
    service = _service([_record("kept", status), _record("filtered", status)])
    connector = _Connector(excluded={"filtered"})
    await _reindex_any(service, connector, mode, ["kept", "filtered"])
    assert connector.asked, "the check was asked"
    assert "filtered" not in _sent(connector) and "filtered" not in _status_writes(service)


async def test_a_base_default_added_later_is_not_called(monkeypatch: pytest.MonkeyPatch) -> None:
    """Once BaseConnector gets a default records_excluded_by_indexing_filters, a subclass that does not override it
    is treated as having no check (no call)."""
    called = AsyncMock(return_value=set())
    monkeypatch.setattr(BaseConnector, "records_excluded_by_indexing_filters", called, raising=False)

    class Plain(BaseConnector):  # never instantiated through __init__
        REQUEUE_PARKED = False

    Plain.__abstractmethods__ = frozenset()
    c = Plain.__new__(Plain)
    c.reindex_records = AsyncMock()
    out = await es._records_to_reindex(AsyncMock(), c, "c1", [_record("a", "QUEUED")], MagicMock())
    assert [r.id for r in out] == ["a"] and not called.await_count


async def test_a_base_subclass_that_overrides_is_called(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(BaseConnector, "records_excluded_by_indexing_filters", AsyncMock(return_value=set()),
                        raising=False)

    class Over(BaseConnector):
        async def records_excluded_by_indexing_filters(self, records: list) -> set[str]:
            return {"a"}

    Over.__abstractmethods__ = frozenset()
    c = Over.__new__(Over)
    out = await es._records_to_reindex(AsyncMock(), c, "c1", [_record("a", "QUEUED"), _record("b", "QUEUED")],
                                       MagicMock())
    assert [r.id for r in out] == ["b"]


async def test_requeue_of_another_connectors_record_never_reaches_the_check() -> None:
    other = _record("x", ProgressStatus.QUEUED.value)
    other.connector_id = "c2"
    mine = _record("m", ProgressStatus.QUEUED.value)
    service = _service([other, mine])
    connector = _Connector(excluded=set())
    await service._requeue_records(connector, "c1", "org1", ["x", "m"])
    assert connector.asked == [["m"]] and _sent(connector) == ["m"]


async def test_a_check_answering_none_or_unknown_ids_changes_nothing() -> None:
    service = _service([_record("a", "QUEUED")])

    class Odd(_Connector):
        async def records_excluded_by_indexing_filters(self, records: list) -> set[str]:
            return {"not-in-batch"}

    c = Odd(set())
    await _reindex(service, c, "connector", ["a"])
    assert _sent(c) == ["a"]


async def test_check_runs_after_the_sync_filter_check_on_its_survivors(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []

    async def fake_scope(graph: object, connector: object, cid: str, records: list, logger: object) -> list:
        order.append("sync")
        return [r for r in records if r.id != "outside"]

    monkeypatch.setattr(es, "_records_in_scope", fake_scope)
    connector = _Connector(excluded={"both", "outside"})
    service = _service([_record(i, "QUEUED") for i in ("kept", "outside", "both")])
    await _reindex(service, connector, "connector", ["kept", "outside", "both"])
    assert order == ["sync"] and connector.asked == [["kept", "both"]] and _sent(connector) == ["kept"]
