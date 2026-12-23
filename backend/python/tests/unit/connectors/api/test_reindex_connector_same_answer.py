"""POST /connectors/{id}/reindex and the stats read answer a collection the caller holds no role on as an unknown id."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.connectors.api.connector_resolvers import authorize_connector_stats
from app.connectors.api.router import reindex_connector

COLLECTION = {"_key": "kb-1", "type": "KB", "isActive": True, "name": "Private notes", "orgId": "org-1"}


def _graph(doc: dict | None, *, user: dict | None, role: str | None) -> AsyncMock:
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value=doc)
    graph.get_user_by_user_id = AsyncMock(return_value=user)
    graph.get_user_kb_permission = AsyncMock(return_value=role)
    return graph


def _request(graph: AsyncMock, *, own_org: bool = True) -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "user-1", "orgId": "org-1", "role": "member"}
    request.headers = {}
    request.json = AsyncMock(return_value={})
    request.app.state.graph_provider = graph
    request.app.state.connector_registry = MagicMock(
        get_connector_instance=AsyncMock(return_value=None), belongs_to_org=AsyncMock(return_value=own_org),
    )
    return request


async def _refusal(
    route: str, doc: dict | None, *, user: dict | None, role: str | None = None, own_org: bool = True,
) -> tuple[int, object]:
    graph = _graph(doc, user=user, role=role)
    request, kafka = _request(graph, own_org=own_org), AsyncMock()
    with pytest.raises(HTTPException) as refused:
        if route == "reindex":
            await reindex_connector(connector_id="kb-1", request=request, kafka_service=kafka)
        else:
            await authorize_connector_stats(request, graph, request.app.state.connector_registry, "kb-1", "org-1")
    kafka.publish_event.assert_not_awaited()
    if not own_org:
        graph.get_user_kb_permission.assert_not_awaited()
    return refused.value.status_code, refused.value.detail


@pytest.mark.parametrize("route", ["reindex", "stats"])
@pytest.mark.parametrize("user", [{"_key": "user-key"}, None], ids=["no role", "no user in the graph"])
async def test_a_collection_without_a_role_answers_as_an_unknown_id(route: str, user: dict | None) -> None:
    missing = await _refusal(route, None, user=user)
    assert missing[0] == 404
    assert await _refusal(route, COLLECTION, user=user) == missing


@pytest.mark.parametrize("route", ["reindex", "stats"])
async def test_a_collection_of_another_organization_answers_as_an_unknown_id(route: str) -> None:
    """Decided before the role is read, so a role found by mistake opens nothing."""
    user = {"_key": "user-key"}
    missing = await _refusal(route, None, user=user)
    assert await _refusal(route, {**COLLECTION, "orgId": "org-2"}, user=user, role="OWNER", own_org=False) == missing


@pytest.mark.parametrize("route", ["reindex", "stats"])
async def test_a_role_that_is_too_low_stays_403(route: str) -> None:
    status, _ = await _refusal(route, COLLECTION, user={"_key": "user-key"}, role="COMMENTER")
    assert status == 403
