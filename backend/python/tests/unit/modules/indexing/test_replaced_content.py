"""A refused run releases the copy it wrote only for a record of the organization the job is bound to."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import for_org
from app.modules.indexing.replaced_content import settle_refused_run

RECORD = {"_key": "rec-1", "orgId": "org-1", "storageDocumentId": None}


async def _settle(record: dict) -> tuple[MagicMock, AsyncMock]:
    graph, release = MagicMock(), AsyncMock()
    graph.get_document = AsyncMock(return_value=record)
    graph.update_node_fields_if = AsyncMock(return_value=True)
    with for_org("org-1", job="test"):
        assert await settle_refused_run(graph, "rec-1", "vrid-1", release) is True
    return graph, release


async def test_the_copy_of_an_emptied_record_is_released_for_its_organization() -> None:
    graph, release = await _settle(RECORD)

    release.assert_awaited_once_with("org-1", "vrid-1")
    graph.update_node_fields_if.assert_awaited_once()


@pytest.mark.parametrize(
    "record",
    [{key: value for key, value in RECORD.items() if key != "orgId"}, {**RECORD, "orgId": ""}, {**RECORD, "orgId": "org-2"}],
    ids=["no-organization", "empty-organization", "another-organization"],
)
async def test_nothing_is_changed_or_released_for_a_record_of_no_or_another_organization(record: dict) -> None:
    graph, release = await _settle(record)

    release.assert_not_awaited()
    graph.update_node_fields_if.assert_not_awaited()


async def test_nothing_is_released_where_no_organization_is_bound() -> None:
    graph, release = MagicMock(), AsyncMock()
    graph.get_document = AsyncMock(return_value=RECORD)
    graph.update_node_fields_if = AsyncMock(return_value=True)

    assert await settle_refused_run(graph, "rec-1", "vrid-1", release) is True

    release.assert_not_awaited()
    graph.update_node_fields_if.assert_not_awaited()
