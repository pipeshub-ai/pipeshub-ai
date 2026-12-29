"""A token of one family pages, resumes and filters the Knowledge Hub inside that family.

Runs the real ``KnowledgeHubService`` through ``_handle_get_nodes`` with the stubbed
graph of ``test_connection_limit_listing``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.agents.actions.knowledge_graph.navigator import cursor_keeps_origins
from app.connectors.sources.localKB.api.knowledge_hub_router import _handle_get_nodes
from tests.unit.api.test_connection_limit_listing import (  # noqa: F401  (the fixture clears the selection memo)
    CORPUS,
    FOLDER,
    _fresh_selection_memo,
    _service,
)
from tests.unit.api.test_connection_limit_listing import _graph as _listing_graph

if TYPE_CHECKING:
    from app.connectors.sources.localKB.api.knowledge_hub_models import (
        KnowledgeHubNodesResponse,
    )

SESSION: dict[str, Any] = {"userId": "user-1", "orgId": "org-1", "role": "member"}
KB_TOKEN: dict[str, Any] = {**SESSION, "isOAuth": True, "oauthScopes": ["kb:read"]}
CONNECTOR_TOKEN: dict[str, Any] = {**SESSION, "isOAuth": True, "oauthScopes": ["connector:read"]}


def _graph() -> MagicMock:
    """The listing graph, whose documents say which family each node is of: every one here is a collection's."""
    graph = _listing_graph()
    ids = {row["id"] for rows in CORPUS.values() for row in rows}

    def document(key: str, collection: str, **_: object) -> dict[str, Any] | None:
        if collection == "records" and key in ids:
            return {"_key": key, "connectorName": "KB"}
        if collection == "apps" and key in CORPUS:
            return {"_key": key, "type": "KB"}
        return None

    graph.get_document.side_effect = document
    return graph


def _request(graph: MagicMock, user: dict[str, Any]) -> MagicMock:
    request = MagicMock()
    request.state.user = dict(user)
    request.app.state.graph_provider = graph
    return request


async def _nodes(graph: MagicMock, user: dict[str, Any], **overrides: object) -> KnowledgeHubNodesResponse:
    kwargs: dict[str, Any] = {
        "parent_id": None, "parent_type": None, "only_containers": False, "page": 1, "limit": 50,
        "sort_by": "name", "sort_order": "asc", "q": None, "node_types": None, "record_types": None,
        "origins": None, "connector_ids": None, "indexing_status": None, "created_at": None,
        "updated_at": None, "size": None, "flattened": None, "include": None, "cursor": None,
    }
    kwargs.update(overrides)
    return await _handle_get_nodes(request=_request(graph, user), knowledge_hub_service=_service(graph), **kwargs)


class TestACursorKeepsToTheTokensFamily:
    async def test_a_cursor_of_a_listing_of_every_origin_is_refused(self) -> None:
        graph = _graph()
        first = await _nodes(graph, SESSION, q="budget", limit=2)
        assert first.pagination.nextCursor

        with pytest.raises(HTTPException) as refused:
            await _nodes(graph, KB_TOKEN, q="budget", limit=2, cursor=first.pagination.nextCursor)

        assert refused.value.status_code == 400

    async def test_the_tokens_own_cursor_resumes(self) -> None:
        graph = _graph()
        first = await _nodes(graph, KB_TOKEN, q="budget", limit=2)
        assert first.pagination.nextCursor

        second = await _nodes(graph, KB_TOKEN, q="budget", limit=2, cursor=first.pagination.nextCursor)

        assert second.items
        assert not {i.id for i in first.items} & {i.id for i in second.items}

    async def test_a_collection_cursor_does_not_resume_a_connector_listing(self) -> None:
        graph = _graph()
        first = await _nodes(graph, KB_TOKEN, q="budget", limit=2)

        with pytest.raises(HTTPException) as refused:
            await _nodes(graph, CONNECTOR_TOKEN, q="budget", limit=2, cursor=first.pagination.nextCursor)

        assert refused.value.status_code == 400


class TestTheFilterOptionsKeepToTheFamily:
    async def test_a_collection_token_is_offered_only_the_collection_origin(self) -> None:
        graph = _graph()

        result = await _nodes(graph, KB_TOKEN, q="budget", limit=2, include="availableFilters")

        assert result.filters is not None and result.filters.available is not None
        assert {o.id for o in result.filters.available.origins} <= {"COLLECTION"}
        assert {c.id for c in result.filters.available.connectors} <= set(CORPUS)


class TestAFolderOfTheOtherFamily:
    async def test_is_refused_once_it_opened(self) -> None:
        graph = _graph()

        with pytest.raises(HTTPException) as refused:
            await _nodes(graph, CONNECTOR_TOKEN, parent_id=FOLDER, parent_type="folder")

        assert refused.value.status_code == 403


def _view(origins: list[str] | None) -> SimpleNamespace:
    return SimpleNamespace(filters=SimpleNamespace(applied=SimpleNamespace(origins=origins)))


class TestCursorKeepsOrigins:
    def test_a_page_inside_the_origins_keeps_to_them(self) -> None:
        assert cursor_keeps_origins(_view(["COLLECTION"]), ["COLLECTION"]) is True

    def test_a_page_of_every_origin_does_not(self) -> None:
        assert cursor_keeps_origins(_view(None), ["COLLECTION"]) is False
        assert cursor_keeps_origins(_view([]), ["COLLECTION"]) is False

    def test_a_page_of_the_other_origin_does_not(self) -> None:
        assert cursor_keeps_origins(_view(["COLLECTION", "CONNECTOR"]), ["COLLECTION"]) is False


class TestCursorOrigins:
    async def test_no_cursor_and_a_forged_one_read_as_none(self) -> None:
        service = _service(_graph())
        assert await service.cursor_origins(None, "user-1", "org-1") is None
        assert await service.cursor_origins("not-a-cursor", "user-1", "org-1") is None
