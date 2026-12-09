"""The delete path's seam to a connector's cache: an accepted delete leaves a stop mark; a reverted one clears it."""

import logging
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.services.event_service import EventService
from tests.unit.connectors.services.coordinator_stub import installed_stub

PAYLOAD = {"orgId": "org1", "connectorId": "c1", "previousIsActive": True}


@pytest.fixture(autouse=True)
def _coordinator() -> Iterator[object]:
    with installed_stub() as stub:
        yield stub


def _service(marks, *, delete_result: dict, revert_error: Exception | None = None, app: dict | None = None) -> EventService:
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value=app if app is not None else {"_key": "c1", "status": "DELETING"})
    graph.delete_connector_instance = AsyncMock(return_value=delete_result)
    graph.batch_upsert_nodes = AsyncMock(side_effect=revert_error)
    container = MagicMock()
    container.config_service.return_value = AsyncMock()
    container.messaging_producer = AsyncMock()
    return EventService(MagicMock(spec=logging.Logger), container, graph, cache_marks=marks)


FAILED = {"success": False, "error": "DB error"}


async def test_a_reverted_delete_clears_the_caches_delete_marks() -> None:
    marks = MagicMock(clear_delete_marks=AsyncMock())
    service = _service(marks, delete_result=FAILED)
    assert await service._handle_delete("github", PAYLOAD) is False
    service.graph_provider.batch_upsert_nodes.assert_awaited()
    marks.clear_delete_marks.assert_awaited_once_with("org1", "c1")


async def test_a_delete_that_goes_through_leaves_the_marks() -> None:
    marks = MagicMock(clear_delete_marks=AsyncMock())
    ok = {"success": True, "virtual_record_ids": [], "deleted_records_count": 0}
    service = _service(marks, delete_result=ok)
    assert await service._handle_delete("github", PAYLOAD) is True
    marks.clear_delete_marks.assert_not_awaited()


async def test_a_failed_revert_does_not_clear_the_marks() -> None:
    """The connector may still be going away: the marks stay until a revert succeeds."""
    marks = MagicMock(clear_delete_marks=AsyncMock())
    service = _service(marks, delete_result=FAILED, revert_error=Exception("revert failed"))
    assert await service._handle_delete("github", PAYLOAD) is False
    marks.clear_delete_marks.assert_not_awaited()


async def test_a_connector_missing_from_the_graph_is_not_reverted_and_its_marks_stay() -> None:
    marks = MagicMock(clear_delete_marks=AsyncMock())
    service = _service(marks, delete_result=FAILED)
    seen: list[int] = []

    async def get_document(*_args: object, **_kwargs: object) -> dict | None:
        # The delete path reads the app first; after its failure the revert reads it again and finds nothing.
        seen.append(1)
        return {"_key": "c1", "status": "DELETING"} if len(seen) == 1 else None

    service.graph_provider.get_document = get_document
    service.graph_provider.delete_connector_instance = AsyncMock(side_effect=RuntimeError("store down"))
    assert await service._handle_delete("github", PAYLOAD) is False
    marks.clear_delete_marks.assert_not_awaited()


async def test_an_unreachable_cache_never_fails_the_revert() -> None:
    marks = MagicMock(clear_delete_marks=AsyncMock(side_effect=OSError("stale file handle")))
    service = _service(marks, delete_result=FAILED)
    assert await service._handle_delete("github", PAYLOAD) is False
    service.graph_provider.batch_upsert_nodes.assert_awaited()
    service.logger.warning.assert_called()
    logged = " ".join(str(c.args[0]) for c in service.logger.warning.call_args_list)
    assert "stale file handle" not in logged  # error text is content: only its class is logged


async def test_without_a_cache_the_revert_is_as_before() -> None:
    service = _service(None, delete_result=FAILED)
    assert await service._handle_delete("github", PAYLOAD) is False
    service.graph_provider.batch_upsert_nodes.assert_awaited()


def _marks(**kw) -> object:
    return MagicMock(write_delete_marks=AsyncMock(), clear_delete_marks=AsyncMock(), **kw)


async def test_an_accepted_delete_writes_the_stop_mark_before_it_stops_anything() -> None:
    marks = _marks()
    ok = {"success": True, "virtual_record_ids": [], "deleted_records_count": 0}
    service = _service(marks, delete_result=ok)
    order: list[str] = []
    marks.write_delete_marks.side_effect = lambda *_a: order.append("mark")
    service.graph_provider.delete_connector_instance = AsyncMock(side_effect=lambda *_a, **_k: order.append("delete") or ok)
    assert await service._handle_delete("github", PAYLOAD) is True
    marks.write_delete_marks.assert_awaited_once_with("org1", "c1")
    assert order[:2] == ["mark", "delete"]


async def test_a_cache_that_cannot_write_its_mark_never_fails_the_delete() -> None:
    marks = _marks()
    marks.write_delete_marks.side_effect = OSError("read-only volume")
    ok = {"success": True, "virtual_record_ids": [], "deleted_records_count": 0}
    service = _service(marks, delete_result=ok)
    assert await service._handle_delete("github", PAYLOAD) is True
    service.logger.warning.assert_called()


async def test_a_delete_refused_for_another_org_leaves_no_mark() -> None:
    marks = _marks()
    service = _service(marks, delete_result=FAILED, app={"_key": "c1", "orgId": "someone-else"})
    assert await service._handle_delete("github", PAYLOAD) is False
    marks.write_delete_marks.assert_not_awaited()
