"""The counts the progress answer gives for a custom source, on each graph store: by connector id, so a record under no
record group is counted too.

Environment: as ``test_custom_source_writer``.
"""
from __future__ import annotations

# ruff: noqa: F811 - ``s`` is the imported fixture; each test names it as its argument
import asyncio
import contextvars
import uuid
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import ProgressStatus
from app.connectors.api import router as api
from app.connectors.core.registry.connector_registry import ConnectorRegistry
from app.connectors.core.sync import progress_view
from app.connectors.sources.custom_source import router
from app.connectors.sources.custom_source.connector import CustomSourceConnector
from app.connectors.sources.custom_source.model import SOURCE_TYPE, DeleteTarget
from app.core.org_context import for_org
from tests.integration.graph_db.test_custom_source_writer import (  # noqa: F401 - ``s`` is the fixture
    STORED,
    Source,
    answers,
    box,
    doc,
    s,
)

if TYPE_CHECKING:
    from collections.abc import Coroutine

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture(autouse=True)
def _nothing_cached() -> None:
    progress_view._cache.clear()


async def counted(s: Source) -> dict[str, Any]:
    progress_view._cache.clear()
    await s.set_source(type=SOURCE_TYPE)
    view = await progress_view.build_progress_view(s.provider, s.org, s.conn)
    return {key: view["recordCounts"][key] for key in ("total", "indexingStatus")}


async def push(s: Source, *changes: Any) -> None:  # noqa: ANN401
    assert answers(await s.writer.apply(s.ctx, list(changes))) == [STORED] * len(changes)


async def in_its_own_work(work: Coroutine[Any, Any, None]) -> None:
    """With no organisation bound, as another request or job starts: one bound block refuses a second organisation."""
    await asyncio.create_task(work, context=contextvars.Context())


async def set_status(s: Source, external_id: str, status: str) -> None:
    assert await s.provider.update_record_fields_for_ids([s.id("item", external_id)], {"indexingStatus": status}) == 1


async def test_an_empty_source_counts_nothing(s: Source) -> None:
    assert await counted(s) == {"total": 0, "indexingStatus": {}}


async def test_records_under_no_record_group_are_counted(s: Source) -> None:
    await push(s, doc("a", "ann", container=None), doc("b", "ann", container=None))
    assert await counted(s) == {"total": 2, "indexingStatus": {"QUEUED": 2}}


async def test_records_in_a_container_are_counted_and_the_container_is_not(s: Source) -> None:
    await push(s, box("box", "ann"), doc("a", "ann"), doc("b", "ann"))
    assert await counted(s) == {"total": 2, "indexingStatus": {"QUEUED": 2}}


async def test_records_in_and_outside_containers_are_counted_together(s: Source) -> None:
    await push(s, box("box", "ann"), doc("in", "ann"), doc("out", "ann", container=None))
    await set_status(s, "in", ProgressStatus.COMPLETED.value)
    assert await counted(s) == {"total": 2, "indexingStatus": {"COMPLETED": 1, "QUEUED": 1}}


async def test_every_status_is_counted_once_and_removed_and_stand_in_records_are_not(s: Source) -> None:
    statuses = [status.value for status in ProgressStatus]
    await push(s, *(doc(status, "ann", container=None) for status in statuses))
    for status in statuses:
        await set_status(s, status, status)
    # One item whose parent was never sent (a stand-in is stored for the parent), and one that is deleted again.
    await push(s, doc("child", "ann", container=None, parent="unsent"), doc("gone", "ann", container=None))
    await s.writer.delete(s.ctx, [DeleteTarget("item", "gone", 2)])
    counts = await counted(s)
    expected = dict.fromkeys(statuses, 1)
    expected[ProgressStatus.QUEUED.value] += 1  # "child", queued as the writer stored it
    assert counts == {"total": len(statuses) + 1, "indexingStatus": expected}
    assert counts["total"] == sum(counts["indexingStatus"].values())


class _Registry(ConnectorRegistry):
    """The product's read gate over this test's store."""

    def __init__(self, provider: Any) -> None:  # noqa: ANN401
        super().__init__(SimpleNamespace(logger=MagicMock))
        self._graph_provider = provider
        assert self.register_connector(CustomSourceConnector)


def _request(registry: _Registry, org_id: str, user_id: str, role: str) -> Any:  # noqa: ANN401
    request = MagicMock()
    request.state.user = {"userId": user_id, "orgId": org_id, "role": role}
    request.app.state.connector_registry = registry
    return request


async def _progress(s: Source, registry: _Registry, org_id: str, user_id: str, role: str) -> dict[str, Any]:
    progress_view._cache.clear()
    answer = await api.get_connector_progress_endpoint(_request(registry, org_id, user_id, role), s.conn, "summary", s.provider)
    return answer["data"]


async def test_only_who_may_read_the_stats_is_given_the_counts(s: Source) -> None:
    await push(s, doc("a", "ann", container=None))
    await s.set_source(type=SOURCE_TYPE)
    registry = _Registry(s.provider)
    ann = s.people["ann"][1]
    assert (await _progress(s, registry, s.org, "admin", "admin"))["recordCounts"]["total"] == 1

    with pytest.raises(HTTPException) as member:
        await _progress(s, registry, s.org, ann, "member")
    with pytest.raises(HTTPException) as stats:
        await api.get_connector_stats_endpoint(_request(registry, s.org, ann, "member"), s.conn, s.provider)
    assert (member.value.status_code, member.value.detail) == (stats.value.status_code, stats.value.detail)
    assert member.value.status_code == 404

    other_org = uuid.uuid4().hex[:24]

    async def from_elsewhere() -> None:
        with for_org(other_org, job="custom-source-test"):
            with pytest.raises(HTTPException) as elsewhere:
                await _progress(s, registry, other_org, "admin", "admin")
            assert elsewhere.value.status_code == 404

    await in_its_own_work(from_elsewhere())


# -- what GET /ingest tells the source's program ------------------------------------------------------------------


async def told(s: Source, state: router._Process) -> dict[str, int]:
    """The counts ``read_source`` answers with, through the same two calls, for the source ``s.ctx`` is bound to."""
    request = MagicMock()
    request.app.state.graph_provider = s.provider
    await router._source_doc(request, s.ctx)
    return (await router._counts(request, state, s.ctx)).values


async def test_the_program_is_told_of_records_in_and_outside_containers(s: Source) -> None:
    await push(s, box("box", "ann"), doc("in", "ann"), doc("out", "ann", container=None), doc("p", "ann", container=None),
               doc("bad", "ann", container=None))
    await set_status(s, "in", ProgressStatus.COMPLETED.value)
    await set_status(s, "p", ProgressStatus.PAUSED.value)
    await set_status(s, "bad", ProgressStatus.FAILED.value)
    assert await told(s, router._Process()) == {"indexed": 1, "indexing": 2, "failed": 1}


async def test_the_program_of_one_source_is_told_nothing_of_another(s: Source) -> None:
    other = Source(s.provider)
    state = router._Process()  # shared, as in the service: the counts are kept per source
    await push(s, doc("a", "ann", container=None))

    async def the_other_organisation() -> None:
        with for_org(other.org, job="custom-source-test"):
            try:
                await other.seed()
                await push(other, doc("b", "ann", container=None), doc("c", "ann", container=None))
                await set_status(other, "b", ProgressStatus.COMPLETED.value)
                assert await told(other, state) == {"indexed": 1, "indexing": 1, "failed": 0}
                # A source of one organisation asked for under another is refused before anything is counted.
                request = MagicMock()
                request.app.state.graph_provider = s.provider
                with pytest.raises(HTTPException) as refused:
                    await router._source_doc(request, replace(other.ctx, connector_id=s.conn))
                assert refused.value.status_code == 404
            finally:
                await other.clean()

    await in_its_own_work(the_other_organisation())
    assert await told(s, state) == {"indexed": 0, "indexing": 1, "failed": 0}
